# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The classification instrument, against known answers it must get right."""

from __future__ import annotations

import json
import math
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, get_args

import numpy as np
import pytest

from jasper.audio_measurement.response import excess_phase as ep
from jasper.audio_measurement.response.deconv import magnitude_response
from jasper.audio_measurement.evidence_reasons import (
    NO_KEPT_TAKES,
    REASON_NO_REPEATS,
    REASON_TOO_FEW_POSITIONS,
    TAKE_CURVES_NOT_BANKED,
    EvidenceUnavailable,
)
from jasper.audio_measurement.response.gating import f_trusted_floor_hz
from jasper.audio_measurement.stimulus.program import DEFAULT_VERIFY_TAIL_S, build_verify_program, render_program_pcm
from jasper.audio_measurement.program_analysis.dispatch import analyze_program_capture
from jasper.audio_measurement.stimulus.excitation import DECONV_PRE_GUARD_S
from jasper.audio_measurement.program_analysis import dispatch as analysis_dispatch
from jasper.audio_measurement.program_analysis.response import recorded_impulse
from jasper.audio_measurement.response.quality_model import TrustLevel
from jasper.audio_measurement.response.recorded_impulse import RecordedImpulse
from jasper.audio_measurement.mic.wired_capture import decode_wav_to_mono

from jasper.audio_measurement.bundles import BUNDLE_SCHEMA_VERSION
from jasper.active_speaker.diagnosis import features as fx
from jasper.active_speaker.diagnosis.features import captures as fx_captures
from jasper.active_speaker.diagnosis.features import classify as fx_classify
from jasper.active_speaker.diagnosis.features import compose as fx_compose
from jasper.active_speaker.diagnosis.features import controls as fx_controls
from jasper.audio_measurement import evidence_reasons as fx_evidence_reasons
from jasper.active_speaker.diagnosis import feature_verdicts as fx_feature_classification
from jasper.active_speaker.diagnosis import feature_optics as fx_feature_optics
from jasper.active_speaker.diagnosis import gate_sweep as fx_gate_sweep
from jasper.audio_measurement.response import gating as fx_gating
from jasper.active_speaker.plan import phases as fx_journey
from jasper.active_speaker.diagnosis.features import ladders as fx_ladders
from jasper.active_speaker.diagnosis.features import takes as fx_takes
from jasper.active_speaker.plan.vocabulary import POSITION_EVIDENCE_KIND
from jasper.active_speaker.takes.round_inputs import CLASSIFICATION_ARTIFACT
from jasper.active_speaker.rounds.evidence.document import build_crossover_evidence_packet
from jasper.active_speaker.rounds.evidence.readers import packet_feature_classifications
from jasper.active_speaker.diagnosis.feature_verdicts import (
    CLASSIFICATIONS,
    DEFECT_BOOSTABLE,
    DEFECT_CUTTABLE,
    EGD_AMBIGUOUS,
    EGD_MIN_PHASE,
    EGD_NON_MIN_PHASE,
    GATE_STABLE,
    INTERFERENCE_BARRED,
    LAB_ROW_FIELDS,
    LAB_ROW_NOT_AN_UNCERTAINTY,
    LAB_ROW_UNCERTAINTY,
    ROOM,
    UNCERTAINTY_KINDS,
    UNRESOLVED,
    read_feature_verdicts,
)
from jasper.active_speaker.diagnosis.gate_sweep import (
    DEFAULT_RUNGS_MS,
    NULL_INSUFFICIENT_VALID_RUNGS,
    ROUTE_CENTRE_SHIFT,
    ROUTE_DEPTH_DELTA,
    ROUTE_SIGMA_GROWTH,
    WINDOW_MOVED,
    WINDOW_STABLE,
    WINDOW_UNRESOLVED,
    frame_descriptor,
)
from jasper.active_speaker.diagnosis.gate_sweep import analysis_grid as sweep_grid
from jasper.active_speaker.takes.impulses import IMPULSES_KEY, write_take_impulses
from jasper.active_speaker.plan.programs import PURPOSE_ROOM, PURPOSE_SPEAKER
from jasper.cli._refusal import EXIT_OK, EXIT_REFUSED, EXIT_UNREADABLE
from jasper.audio_measurement.evidence_reasons import REASON_UNREADABLE
from jasper.cli import tune
from tests.banked_round import bank_executor_take
from tests.run_manifest_fixture import write_bundle_manifest

SR = 48000
SESSION_ID = "bundle5essi0n"
RESONANCE_HZ = 3000.0
#: A kept impulse holds the deconvolution pre-guard before its sweep's
#: scheduled start and the verify tail after it (ADR-0354).
_ORIGIN = round(DECONV_PRE_GUARD_S * SR)
_KEPT_SAMPLES = _ORIGIN + round(DEFAULT_VERIFY_TAIL_S * SR) + 1


def _flat_ir() -> np.ndarray:
    ir = np.zeros(4096)
    ir[64] = 1.0
    return ir


def _resonant_ir(gain_db: float, q: float = 6.0, f0: float = RESONANCE_HZ) -> np.ndarray:
    from scipy.signal import lfilter

    b, a = fx_feature_optics.biquad_peaking(f0, gain_db, q, SR)
    return np.asarray(lfilter(b, a, _flat_ir()), dtype=np.float64)


def _bank_take(
    bundle: Path, take_id: str, *, phase: str, ir: np.ndarray, rng: np.random.Generator,
    role: str = "summed", curves: list[dict] | None = None, position_deg: int | None = None,
    vertical_deg: int = 0, captured_at: str = "2026-09-29T00:00:00Z",
) -> None:
    samples = rng.normal(0.0, 3e-5, _KEPT_SAMPLES)
    samples[_ORIGIN:_ORIGIN + ir.size] += ir
    response = SimpleNamespace(role=role, repeat_index=None, repeat_responses=(), impulse=RecordedImpulse(
        samples.astype(np.float32), SR, origin_index=_ORIGIN, segment_id="sweep_verify"))
    analysis = SimpleNamespace(driver_responses=() if role == "summed" else (response,),
                               summed_response=response if role == "summed" else None)
    positions = bundle / "evidence/v1/artifacts/crossover_v2/wired-TEST/positions"
    positions.mkdir(parents=True, exist_ok=True)
    (positions / f"{take_id}.json").write_text(json.dumps({
        "kind": POSITION_EVIDENCE_KIND, "phase": phase, "measurement_purpose": PURPOSE_SPEAKER,
        "take_id": take_id, "captured_at": captured_at, "position_deg": position_deg,
        "vertical_deg": vertical_deg, "pose_kind": "bearing", "wav_path": f"summed/summed_{take_id}.wav",
        "curves": [{"role": role, "band_hz": [150.0, 20000.0]}] if curves is None else curves,
        IMPULSES_KEY: write_take_impulses(bundle, take_id, analysis, recording=None),
    }))


def _bundle(
    root: Path,
    ir: np.ndarray,
    *,
    phases: tuple[str, ...] = ("verify", "lateral", "lateral"),
    seed: int = 11,
    role: str = "summed",
    position_deg: int | None = None,
) -> tuple[Path, Path]:
    """Returns the bundle and the directory of its take records."""
    rng = np.random.default_rng(seed)
    bundle = root / "bundle"
    bundle.mkdir(parents=True)
    (bundle / "info.json").write_text(json.dumps(
        {"session_id": SESSION_ID, "bundle_schema_version": BUNDLE_SCHEMA_VERSION}))
    for index, phase in enumerate(phases):
        _bank_take(bundle, f"{phase}_{index:02d}_a01", phase=phase, ir=ir, rng=rng, role=role,
                   position_deg=position_deg, captured_at=f"2026-09-29T00:00:{index:02d}Z")
    write_bundle_manifest(bundle)
    return bundle, bundle / "evidence/v1/artifacts/crossover_v2/wired-TEST/positions"


def _classify(root: Path, ir: np.ndarray, **kwargs) -> dict:
    bundle, _ = _bundle(root, ir, **kwargs)
    return fx_classify.classify_round(fx_takes.load_kept_captures(bundle))


@pytest.fixture(autouse=True)
def _caller_in_tmp(tmp_path, monkeypatch):
    """A view of a live bundle is written to the caller's directory."""
    monkeypatch.chdir(tmp_path)


def _filed(out: str) -> dict:
    """The artifact a command's answer names."""
    return json.loads(Path(json.loads(out)["out"]).read_text())


@pytest.fixture(scope="module")
def peak_artifact(tmp_path_factory) -> dict:
    return _classify(tmp_path_factory.mktemp("peak"), _resonant_ir(+3.0))


@pytest.fixture(scope="module")
def dip_artifact(tmp_path_factory) -> dict:
    return _classify(tmp_path_factory.mktemp("dip"), _resonant_ir(-3.0))


def test_a_minimum_phase_peak_is_classified_cuttable(peak_artifact):
    rows = peak_artifact["rows"]
    assert len(rows) == 1, [row["hz"] for row in rows]
    row = rows[0]
    assert abs(math.log2(row["hz"] / RESONANCE_HZ)) < ep.FEATURE_HALF_OCT
    assert row["classification"] == DEFECT_CUTTABLE
    assert row["egd_verdict"] == EGD_MIN_PHASE
    assert row["gate_verdict"] == GATE_STABLE
    assert row["is_dip"] is False
    assert row["depth_db"] > 0.5


def test_a_minimum_phase_dip_is_classified_boostable_and_carries_its_depth(
    dip_artifact,
):
    rows = dip_artifact["rows"]
    assert len(rows) == 1, [row["hz"] for row in rows]
    row = rows[0]
    assert abs(math.log2(row["hz"] / RESONANCE_HZ)) < ep.FEATURE_HALF_OCT
    assert row["classification"] == DEFECT_BOOSTABLE
    assert row["is_dip"] is True
    assert row["depth_db"] == pytest.approx(abs(row["pooled_db"]))
    assert row["depth_db"] > 0.5


#: Wide enough to hold the shoulders that a one-octave baseline can make around
#: 3000 Hz: 2338 Hz and 3908 Hz, 0.360 octaves below and 0.382 above.
_SHOULDER_SEARCH_OCT = 1.0


def test_the_detrend_shoulders_of_a_resonance_are_not_features(peak_artifact):
    near = [
        row["hz"]
        for row in peak_artifact["rows"]
        if abs(math.log2(row["hz"] / RESONANCE_HZ)) <= _SHOULDER_SEARCH_OCT
    ]
    assert len(near) == 1, near
    assert abs(math.log2(near[0] / RESONANCE_HZ)) < ep.FEATURE_HALF_OCT


#: Inside the 7 ms window and outside the 3 ms one. The comb has a peak at
#: exactly 3000 Hz (12 rungs of 1/tau), where the minimum-phase fixture has its
#: resonance.
_ROOM_ARRIVAL_MS = 4.0
_ROOM_ARRIVAL_GAIN = 0.5


def test_a_reflection_inside_the_window_is_classified_as_the_room(tmp_path):
    ir = ep.add_delayed_copy(_flat_ir(), _ROOM_ARRIVAL_GAIN, _ROOM_ARRIVAL_MS, SR)
    bundle, _ = _bundle(tmp_path, ir)
    captures = fx_takes.load_kept_captures(bundle)
    # Pinned, not detected: the comb has dozens of rungs across the band.
    artifact = fx_classify.classify_round(captures, at=[RESONANCE_HZ])
    row = artifact["rows"][0]
    assert row["egd_verdict"] == EGD_MIN_PHASE
    assert row["gate_verdict"] == fx_feature_classification.GATE_MOVED
    assert row["classification"] == ROOM
    (rung_key, loss), = row["excess_loss_vs_null"].items()
    assert abs(loss) > row["gate_slack"][rung_key]
    sensitivity = row["gate_sensitivity"]["sensitivity"]
    assert f"{sensitivity['longest_valid_rung_ms']:g}" == rung_key
    # The 3 ms rung excludes the 4 ms reflection and every longer one admits it,
    # so the feature reads ~1.0 dB bigger at the top of the ladder. A literal: a
    # multiple of the constant under test pins nothing.
    assert sensitivity["corrected_delta_db"] > 0.9
    # Repeat takes at one pose have no across-pose disagreement to grow.
    assert sensitivity["sigma_growth_readable"] is False
    reasons = row["gate_sensitivity"]["window_verdict_reasons"]
    assert ROUTE_SIGMA_GROWTH not in reasons
    assert ROUTE_DEPTH_DELTA in reasons


#: Reaches past SEARCH_T_MAX_MS (7 ms): such rungs are legal, never clamped or
#: refused, since they make convergence against fan-out readable.
_WIDE_LADDER_MS = (3.0, 5.0, 7.0, 9.0, 11.0)


def test_a_commanded_gate_ladder_reports_per_rung_facts(tmp_path):
    bundle, _ = _bundle(tmp_path, _resonant_ir(+3.0))
    captures = fx_takes.load_kept_captures(bundle)
    artifact = fx_classify.classify_round(captures, at=[RESONANCE_HZ], gates_ms=_WIDE_LADDER_MS)
    assert artifact["measurement"]["gate_ladder_ms"] == list(_WIDE_LADDER_MS)
    assert artifact["measurement"]["gate_ms_primary"] == fx_classify.DEFAULT_GATE_MS
    row = artifact["rows"][0]
    rungs = row["gate_rungs"]
    assert set(rungs) == {f"{g:g}" for g in _WIDE_LADDER_MS}
    for entry in rungs.values():
        assert isinstance(entry["pooled_db"], float)
        assert isinstance(entry["sigma_db"], float)
        assert isinstance(entry["cycles"], float)
        assert isinstance(entry["resolved"], bool)
    # Keyed by the ladder's longest valid rung, not by the primary.
    assert "11" in rungs
    assert set(row["excess_loss_vs_null"]) == {"11"}


@pytest.mark.parametrize(("strip", "field"), [
    pytest.param(lambda record: record.update(curves=[]), "curves", id="no_band"),
    pytest.param(lambda record: record.pop(IMPULSES_KEY), IMPULSES_KEY, id="no_impulse"),
])
def test_a_kept_take_missing_what_classification_reads_refuses_by_that_field(tmp_path, strip, field):
    """No current writer banks such a take (ADR-0392)."""
    bundle, positions = _bundle(tmp_path, _resonant_ir(+3.0))
    path = sorted(positions.glob("*.json"))[0]
    record = json.loads(path.read_text())
    strip(record)
    path.write_text(json.dumps(record))

    with pytest.raises(EvidenceUnavailable) as caught:
        fx_takes.load_kept_captures(bundle)
    assert caught.value.reason == TAKE_CURVES_NOT_BANKED
    assert (caught.value.detail["take_id"], caught.value.detail["field"]) == (record["take_id"], field)


def test_the_fdw_rungs_carry_pooled_db_and_centre_hz_for_both_cycle_counts(
    peak_artifact,
):
    row = peak_artifact["rows"][0]
    rungs = row["fdw_rungs"]
    assert set(rungs) == {f"{c:.0f}" for c in fx_ladders.FDW_CYCLES}
    for entry in rungs.values():
        assert isinstance(entry["pooled_db"], float)
        assert isinstance(entry["centre_hz"], float)
    assert peak_artifact["measurement"]["fdw_cycles"] == list(fx_ladders.FDW_CYCLES)
    assert peak_artifact["measurement"]["fdw_taper"] == fx_ladders.FDW_TAPER


#: 1750 Hz is an exact null of this delay's two-path comb: (3 + 0.5) / 2 ms.
#: The FDW-5 window there is 1.429 ms each side of the peak, short of the delay;
#: the 7 ms fixed gate holds the delay and reads -2.96 dB. A higher null washes
#: out under the 1/12-octave smoothing (-0.04 dB at 7750 Hz).
_FDW_REFLECTION_MS = 2.0
_FDW_REFLECTION_GAIN = 0.5
_FDW_HF_NULL_HZ = 1750.0


def test_fdw_5_excludes_a_reflection_the_fixed_gate_retains(tmp_path):
    """See ADR-0201."""
    ir = ep.add_delayed_copy(
        _flat_ir(), _FDW_REFLECTION_GAIN, _FDW_REFLECTION_MS, SR
    )
    bundle, _ = _bundle(tmp_path, ir)
    captures = fx_takes.load_kept_captures(bundle)
    artifact = fx_classify.classify_round(captures, at=[_FDW_HF_NULL_HZ])
    row = artifact["rows"][0]

    fixed_gate_db = row["gate_rungs"][f"{fx_classify.DEFAULT_GATE_MS:.0f}"]["pooled_db"]
    fdw5_db = row["fdw_rungs"]["5"]["pooled_db"]
    assert abs(fixed_gate_db) > 1.0, fixed_gate_db
    assert abs(fdw5_db) < abs(fixed_gate_db) / 4.0, (fdw5_db, fixed_gate_db)


def test_cycles_in_primary_gate_is_frequency_times_the_primary_window(
    peak_artifact,
):
    row = peak_artifact["rows"][0]
    assert row["cycles_in_primary_gate"] == pytest.approx(
        row["hz"] * fx_classify.DEFAULT_GATE_MS * 1e-3
    )


def test_the_egd_window_source_names_the_gate_and_lead_it_reads(peak_artifact):
    source = peak_artifact["measurement"]["egd_window_source"]
    assert source == {
        "kind": fx_classify.EGD_WINDOW_KIND,
        "gate_ms": fx_classify.DEFAULT_GATE_MS,
        "lead_ms": fx_gating.PHASE_GATE_LEAD_MS,
    }


def test_the_cli_gates_ms_flag_reaches_the_banked_artifact(tmp_path, capsys):
    bundle, _ = _bundle(tmp_path, _resonant_ir(+3.0))
    code = tune.main(["view", 
        "classify-features", "--round", str(bundle),
        "--at", str(RESONANCE_HZ),
        "--gates-ms", "3", "--gates-ms", "9", "--gates-ms", "11",
    ])
    assert code == EXIT_OK
    banked = _filed(capsys.readouterr().out)
    assert banked["measurement"]["gate_ladder_ms"] == [3.0, 9.0, 11.0]
    assert set(banked["rows"][0]["gate_rungs"]) == {"3", "9", "11"}


def test_a_single_rung_ladder_refuses_the_ladder_by_name_and_still_classifies(
    tmp_path, capsys
):
    bundle, _ = _bundle(tmp_path, _resonant_ir(+3.0))
    code = tune.main(["view", 
        "classify-features", "--round", str(bundle),
        "--at", str(RESONANCE_HZ), "--gates-ms", "7",
    ])
    assert code == EXIT_OK
    banked = _filed(capsys.readouterr().out)

    refusal = banked["measurement"]["gate_ladder_refused"]
    assert refusal["reason"] == fx_ladders.GATE_LADDER_NEEDS_TWO_RUNGS
    assert refusal["rungs_ms"] == [7.0]
    for row in banked["rows"]:
        assert row["gate_verdict"] == UNRESOLVED
        assert row["gate_sensitivity"]["ladder_refused"] == refusal
    # The phase test does not need the ladder.
    assert banked["rows"][0]["egd_verdict"] == EGD_MIN_PHASE


def test_the_pose_each_ladder_row_belongs_to_is_banked_once_for_the_round(
    peak_artifact,
):
    banked = peak_artifact["measurement"]["gate_ladder_poses"]
    assert banked, peak_artifact["measurement"]["gate_ladder_refused"]
    assert [pose["capture_id"] for pose in banked] == (
        peak_artifact["measurement"]["captures"]
    )

    rows = peak_artifact["rows"][0]["gate_sensitivity"]["poses"]
    assert {pose["pose_key"] for pose in rows} == {
        pose["pose_key"] for pose in banked
    }
    for pose in rows:
        assert set(pose) == {
            "pose_key", "value_db_by_rung", "detrended_db_by_rung",
        }


#: The composer never decides on this; it completes the engine's shape.
_READABLE_SIGMA_DB = 0.5


def _swept(*, verdict=WINDOW_STABLE, reasons=(), corrected_delta_db=0.0):
    """One feature as :mod:`.gate_sweep` publishes it, window-stable by default."""
    priced = verdict != WINDOW_UNRESOLVED
    return {
        "bin_hz": RESONANCE_HZ,
        "cycles_by_rung": {"3": 9.0, "20": 60.0},
        "resolution_by_rung": {"3": "ok", "20": "ok"},
        "sigma_db_by_rung": {"3": _READABLE_SIGMA_DB, "20": _READABLE_SIGMA_DB},
        "n_valid_rungs": 2,
        "valid_rungs_ms": [3.0, 20.0],
        "poses": [
            {
                "pose_key": "az_na_el_na_d_na",
                "detrended_db_by_rung": {"3": 1.0, "20": 1.0},
                "value_db_by_rung": {"3": 1.0, "20": 1.0},
            }
        ],
        "window_verdict": verdict,
        "window_verdict_reasons": list(reasons),
        "sensitivity": {
            "shortest_valid_rung_ms": 3.0,
            "longest_valid_rung_ms": 20.0,
            "sigma_growth_ratio": 1.0,
            "sigma_growth_readable": True,
            "corrected_delta_db": corrected_delta_db,
        }
        if priced
        else None,
        "sensitivity_null_reason": (
            None if priced else NULL_INSUFFICIENT_VALID_RUNGS
        ),
    }


def _composed(**overrides):
    egd = {
        "pooled_excursion_us": overrides.pop("excursion_us", 0.0),
        "sd_us": 0.0,
        "nbhd_sd_us": overrides.pop("nbhd_sd_us", 100.0),
        "p2p_us": 1.0,
        "lead_sensitivity_us": 0.0,
        "clean": True,
    }
    refusal = overrides.pop("ladder_refusal", None)
    sweep = None if refusal else _swept(**overrides.pop("sweep_kwargs", {}))
    gate = fx_ladders._gate_call(sweep, refusal)
    row = fx_compose._compose(
        RESONANCE_HZ,
        egd,
        gate,
        {"nmp_delta_us": overrides.pop("nmp_scale_us", 500.0)},
        pooled_db=overrides.pop("pooled_db", 1.0),
        measured_q=6.0,
        controls_ok=True,
        timing_available=True,
    )
    # classify_round adds these two blocks beside the composed verdict.
    row["gate_rungs"] = gate["gate_rungs"]
    row["gate_sensitivity"] = gate["gate_sensitivity"]
    return row


@pytest.mark.parametrize(
    ("excursion_us", "expected_egd", "expected_class"),
    # Against the 500 us control scale these are 0.80 / 0.35 / 0.10, on each side
    # of both thresholds (0.50 and 0.25). Literals: a multiple of the constant
    # under test pins nothing.
    [
        (400.0, EGD_NON_MIN_PHASE, INTERFERENCE_BARRED),
        (175.0, EGD_AMBIGUOUS, UNRESOLVED),
        (50.0, EGD_MIN_PHASE, DEFECT_CUTTABLE),
    ],
)
def test_the_excess_gd_fraction_decides_the_phase_class(
    excursion_us, expected_egd, expected_class
):
    composed = _composed(excursion_us=excursion_us)
    assert composed["egd_verdict"] == expected_egd
    assert composed["classification"] == expected_class


def test_a_barred_feature_stays_barred_when_the_gate_also_moved():
    composed = _composed(
        excursion_us=400.0,
        sweep_kwargs={"verdict": WINDOW_MOVED, "reasons": [ROUTE_DEPTH_DELTA]},
    )
    assert composed["gate_verdict"] == fx_feature_classification.GATE_MOVED
    assert composed["classification"] == INTERFERENCE_BARRED


@pytest.mark.parametrize(
    ("sweep_kwargs", "expected_gate", "expected_class"),
    # Which route fired must not change the class.
    [
        pytest.param(
            {"verdict": WINDOW_MOVED, "reasons": [ROUTE_SIGMA_GROWTH]},
            fx_feature_classification.GATE_MOVED, ROOM, id="sigma-grew",
        ),
        pytest.param(
            {"verdict": WINDOW_MOVED, "reasons": [ROUTE_DEPTH_DELTA]},
            fx_feature_classification.GATE_MOVED, ROOM, id="depth-moved",
        ),
        pytest.param(
            {"verdict": WINDOW_MOVED, "reasons": [ROUTE_CENTRE_SHIFT]},
            fx_feature_classification.GATE_MOVED, ROOM, id="centre-walked",
        ),
        pytest.param({}, GATE_STABLE, DEFECT_CUTTABLE, id="stable"),
        pytest.param(
            {"verdict": WINDOW_UNRESOLVED}, UNRESOLVED, UNRESOLVED, id="unpriced",
        ),
    ],
)
def test_the_engines_window_verdict_is_what_the_row_classifies_on(
    sweep_kwargs, expected_gate, expected_class
):
    composed = _composed(sweep_kwargs=sweep_kwargs)
    assert composed["gate_verdict"] == expected_gate
    assert composed["classification"] == expected_class


def test_a_ladder_that_did_not_run_never_vouches_for_a_filter():
    composed = _composed(ladder_refusal={"reason": fx_ladders.GATE_LADDER_NEEDS_TWO_RUNGS})
    assert composed["gate_verdict"] == UNRESOLVED
    assert composed["classification"] == UNRESOLVED
    assert composed["egd_verdict"] == EGD_MIN_PHASE
    assert composed["gate_sensitivity"]["ladder_refused"]["reason"] == fx_ladders.GATE_LADDER_NEEDS_TWO_RUNGS


def test_a_flat_speaker_refuses_by_name(tmp_path):
    with pytest.raises(EvidenceUnavailable) as caught:
        _classify(tmp_path, _flat_ir())
    assert caught.value.reason == fx_evidence_reasons.NO_FEATURES_DETECTED


def test_controls_separate_a_cancellation_from_its_minimum_phase_twin(peak_artifact):
    """C4 against C4b: the same comb geometry, opposite phase class."""
    verdict = peak_artifact["controls"]["verdict"]
    assert verdict["passes"] is True
    assert verdict["C4_min_separation_us"] > verdict["C4_required_separation_us"]
    for entry in peak_artifact["controls"]["C4_pair"]["at"].values():
        assert abs(entry["nmp_delta_us"]) > abs(entry["mp_delta_us"])


def test_a_minimum_phase_magnitude_change_reads_flat(peak_artifact):
    """C1 and C3 are both negative controls."""
    controls = peak_artifact["controls"]
    assert max(
        abs(v) for v in controls["C1_min_phase_peaking"]["delta_us"].values()
    ) < fx_controls.CONTROL_MAX_FALSE_POSITIVE_US
    assert max(
        abs(v) for v in controls["C3_min_phase_echo"]["delta_us"].values()
    ) < fx_controls.CONTROL_MAX_ECHO_FALSE_POSITIVE_US


def test_an_allpass_recovers_its_own_group_delay(peak_artifact):
    """C2 is pure excess phase."""
    lo, hi = fx_controls.CONTROL_ALLPASS_RATIO_BAND
    for entry in peak_artifact["controls"]["C2_allpass"]["at"].values():
        assert lo <= entry["ratio"] <= hi


def _controls(ir: np.ndarray, features: list[float]) -> dict:
    trusted = (f_trusted_floor_hz(fx_classify.DEFAULT_GATE_MS * 1e-3), fx_classify.TRUSTED_CEILING_HZ)
    return fx_controls._run_controls(
        ir, SR, features, gate_ms=fx_classify.DEFAULT_GATE_MS, trusted_band_hz=trusted
    )


def _band_edge_hz() -> float:
    trusted = (f_trusted_floor_hz(fx_classify.DEFAULT_GATE_MS * 1e-3), fx_classify.TRUSTED_CEILING_HZ)
    return fx_compose.classifiable_band_hz(trusted)[0]


def test_the_c3_control_reads_flat_at_the_bottom_of_the_classifiable_band():
    verdict = _controls(_resonant_ir(+3.0), [_band_edge_hz(), RESONANCE_HZ])["verdict"]
    assert verdict["C3_max_false_positive_us"] < verdict["C3_limit_us"]
    assert verdict["failed"] == []
    assert verdict["passes"] is True


def test_a_genuinely_non_minimum_phase_host_still_fails_c3():
    """The bias removal must not hide a real excess phase."""
    host = ep.add_delayed_copy(_flat_ir(), fx_controls.CONTROL_COMB_NMP_GAIN, 0.9, SR)
    verdict = _controls(host, [1800.0, RESONANCE_HZ])["verdict"]
    assert verdict["passes"] is False
    assert "C3_min_phase_echo" in verdict["failed"]
    assert verdict["C3_max_false_positive_us"] > 10 * verdict["C3_limit_us"]


def test_the_c3_verdict_discloses_the_injection_bias_it_removed():
    """#3480: a refusal must say what moved, and only ``verdict`` rides one."""
    controls = _controls(_resonant_ir(+3.0), [_band_edge_hz(), RESONANCE_HZ])
    verdict = controls["verdict"]
    assert verdict["C3_limit_us"] == fx_controls.CONTROL_MAX_ECHO_FALSE_POSITIVE_US == 10.0
    assert verdict["C3_injection_bias_removed_us"] > verdict["C3_limit_us"]

    per_feature = controls["C3_min_phase_echo"]["injection_bias_removed_us"]
    assert set(per_feature) == {f"{_band_edge_hz():.0f}", f"{RESONANCE_HZ:.0f}"}
    # The bias goes as 1/f^2: negligible at the usual features, decisive at the
    # edge.
    assert abs(per_feature[f"{RESONANCE_HZ:.0f}"]) < 1.0
    assert abs(per_feature[f"{_band_edge_hz():.0f}"]) > 10.0


def test_the_bias_removal_is_defined_only_where_the_injection_is_minimum_phase():
    """``|g| >= 1`` is signal, not artifact: to subtract it would blind C3."""
    trusted = (f_trusted_floor_hz(fx_classify.DEFAULT_GATE_MS * 1e-3), fx_classify.TRUSTED_CEILING_HZ)
    with pytest.raises(ValueError):
        ep.injection_excess_gd(
            fx_controls.CONTROL_COMB_NMP_GAIN, fx_controls.CONTROL_ECHO_MS, SR, trusted_band_hz=trusted
        )


def test_failing_controls_withhold_the_phase_class_and_nothing_else(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(fx.controls, "CONTROL_MAX_FALSE_POSITIVE_US", 0.0)
    artifact = _classify(tmp_path, _resonant_ir(+3.0))

    verdict = artifact["controls"]["verdict"]
    assert verdict["passes"] is False
    # Names the control that missed and its bar (#3480).
    assert verdict["failed"] == ["C1_min_phase_peaking"]
    assert verdict["C1_limit_us"] == 0.0
    assert verdict["C1_max_false_positive_us"] > verdict["C1_limit_us"]
    assert artifact["controls_ok"] is False
    assert artifact["controls_disclosure"] == fx_controls.CONTROLS_FAILED_DISCLOSURE

    for row in artifact["rows"]:
        assert row["controls_ok"] is False
        assert row["egd_verdict"] == EGD_AMBIGUOUS
        # The raw reading stays, so the withholding is auditable.
        assert row["egd_verdict_raw"] == EGD_MIN_PHASE
        # No control of the phase chain speaks to the gate verdict.
        assert row["gate_verdict"] in {GATE_STABLE, fx_feature_classification.GATE_MOVED}
        # A defect verdict vouches for a filter, so it needs a MIN-PHASE verdict.
        assert row["classification"] not in {DEFECT_CUTTABLE, DEFECT_BOOSTABLE}


@pytest.mark.parametrize("repeated", [False, True])
def test_lateral_per_driver_capture_classifies_without_inventing_timing(tmp_path, repeated):
    bundle, _ = _bundle(tmp_path, _resonant_ir(+3.0), phases=("lateral",) * (2 if repeated else 1),
                        role="woofer", position_deg=15)
    captures = fx_takes.load_kept_captures(bundle)
    assert {capture.preprocessing["role"] for capture in captures} == {"woofer"}
    result = fx_classify.classify_round(captures, at=[RESONANCE_HZ])
    assert result["rows"]
    assert all("egd_verdict" in row and "gate_verdict" in row for row in result["rows"])
    assert result["timing_scatter"]["status"] == ("available" if repeated else "unavailable")
    assert result["timing_scatter"]["n_pairs"] == int(repeated)


@pytest.mark.parametrize(("phases", "manifest", "expected"), [
    pytest.param((), "kept", "no_admissible_captures", id="no_take"),
    pytest.param(("measure",), "kept", fx_evidence_reasons.ROUND_SHAPE_INADMISSIBLE, id="no_take_of_a_classified_phase"),
    pytest.param(("lateral",), "refused", NO_KEPT_TAKES, id="every_take_refused"),
    pytest.param(("lateral",), None, NO_KEPT_TAKES, id="an_older_bank_with_no_run_manifest"),
])
def test_each_way_to_reach_no_kept_take_refuses_under_its_own_name(tmp_path, capsys, phases, manifest, expected):
    """#3480: each has its own remedy."""
    bundle, positions = _bundle(tmp_path, _resonant_ir(+3.0), phases=phases)
    if manifest == "refused":
        write_bundle_manifest(bundle, refused={path.stem for path in positions.glob("*.json")})
    elif manifest is None:
        next(bundle.glob("evidence/v1/artifacts/crossover_v2/*/run_manifest.json")).unlink()

    assert tune.main(["view", "classify-features", "--round", str(bundle)]) == EXIT_REFUSED
    answer = json.loads(capsys.readouterr().out)
    assert answer["code"] == expected
    assert answer["evidence"]["phases_seen"] == dict.fromkeys(phases, 1)


def test_only_the_kept_speaker_takes_are_read(tmp_path):
    bundle, positions = _bundle(tmp_path, _resonant_ir(+3.0), phases=("lateral",) * 3)
    room = positions / "lateral_02_a01.json"
    record = json.loads(room.read_text())
    room.write_text(json.dumps({**record, "measurement_purpose": PURPOSE_ROOM}))
    write_bundle_manifest(bundle, refused={"lateral_01_a01"})

    assert [capture.capture_id for capture in fx_takes.load_kept_captures(bundle)] == ["lateral_00_a01"]


#: A kept impulse is the full-precision decode rounded to float32, which moves
#: these readings by parts in a million.
_FRESH_DECODE_REL_TOL = 1e-4
_FRESH_DECODE_ABS_TOL = 1e-6


def _assert_same_answer(kept: Any, fresh: Any) -> None:
    if isinstance(kept, dict):
        assert kept.keys() == fresh.keys()
        for key in kept:
            _assert_same_answer(kept[key], fresh[key])
    elif isinstance(kept, list):
        assert len(kept) == len(fresh)
        for one, other in zip(kept, fresh):
            _assert_same_answer(one, other)
    elif isinstance(kept, float):
        assert math.isclose(kept, fresh, rel_tol=_FRESH_DECODE_REL_TOL, abs_tol=_FRESH_DECODE_ABS_TOL), (kept, fresh)
    else:
        assert kept == fresh


def test_a_kept_take_classifies_as_a_fresh_decode_of_its_recording_does(tmp_path, monkeypatch):
    """See ADR-0392: a kept impulse is its analysis's own, stored as float32."""
    program = build_verify_program(2500, sweep_s=1.5, gain_db=-30, leading_pilot_gains_db=(-24, -14))
    heard = np.convolve(render_program_pcm(program)[:, 0].astype(np.float64) * 0.3, _resonant_ir(+3.0))
    heard = np.pad(heard, (800, SR))
    heard += np.random.default_rng(3).normal(0, 3e-4, heard.size)
    record = bank_executor_take(tmp_path, monkeypatch, program=program,
                                recording=(heard * (2**31 - 1)).astype(np.int32),
                                raw_record={"measurement_status": "captured", "program_phase": fx_journey.PHASE_LATERAL})
    bundle, = (tmp_path / "sessions").iterdir()
    capture, = fx_takes.load_kept_captures(bundle)

    def full_precision(full_ir, origin_index, segment, sample_rate, *, clock_shift_samples=0.0):
        kept = recorded_impulse(full_ir, origin_index, segment, sample_rate, clock_shift_samples=clock_shift_samples)
        return replace(kept, samples=np.asarray(full_ir[:kept.samples.size], dtype=np.float64))

    monkeypatch.setattr(analysis_dispatch, "recorded_impulse", full_precision)
    samples, rate = decode_wav_to_mono((bundle / record["wav_path"]).read_bytes())
    decoded = analyze_program_capture(program, samples, rate).summed_response.impulse
    np.testing.assert_array_equal(capture.ir, decoded.samples.astype(np.float32))
    fresh = replace(capture, ir=decoded.samples, peak_idx=int(np.argmax(np.abs(decoded.samples))),
                    preprocessing={**capture.preprocessing, "pre_guard_samples": decoded.origin_index,
                                   "clock_shift_samples": decoded.clock_shift_samples})
    _assert_same_answer(fx_classify.classify_round([capture], at=[RESONANCE_HZ]), fx_classify.classify_round([fresh], at=[RESONANCE_HZ]))


def test_the_artifact_conforms_to_the_register(peak_artifact):
    verdicts = read_feature_verdicts(peak_artifact)
    assert len(verdicts) == len(peak_artifact["rows"])
    for verdict, row in zip(verdicts, peak_artifact["rows"]):
        assert verdict.freq_hz == row["hz"]
        assert verdict.classification == row["classification"]
        assert verdict.egd_verdict == row["egd_verdict"]
        assert verdict.gate_verdict == row["gate_verdict"]
        assert verdict.confidence == row["confidence"]
        assert verdict.measured_q == row["measured_q"]
        assert verdict.depth_db == row["depth_db"]
        assert verdict.classification in CLASSIFICATIONS
        assert verdict.confidence in set(get_args(TrustLevel))
        assert read_feature_verdicts([verdict.to_dict()])[0] == verdict


def test_the_register_enumerates_exactly_the_columns_this_instrument_writes(
    peak_artifact, dip_artifact,
):
    """``LAB_ROW_FIELDS`` is the packet's allowlist, so a drift silently narrows it."""
    for artifact in (peak_artifact, dip_artifact):
        for row in artifact["rows"]:
            assert tuple(row) == LAB_ROW_FIELDS


def test_every_uncertainty_the_register_labels_is_a_column_that_exists(
    peak_artifact,
):
    row = peak_artifact["rows"][0]
    labelled = set(LAB_ROW_UNCERTAINTY) | set(LAB_ROW_NOT_AN_UNCERTAINTY)

    assert labelled <= set(row)
    assert not set(LAB_ROW_UNCERTAINTY) & set(LAB_ROW_NOT_AN_UNCERTAINTY)
    for name in LAB_ROW_UNCERTAINTY:
        assert isinstance(row[name], float), name
        assert LAB_ROW_UNCERTAINTY[name]["kind"] in UNCERTAINTY_KINDS, name


def test_the_instrument_stamps_no_vertical_blindness_field(
    peak_artifact, dip_artifact,
):
    """The capture geometry is disclosed once, and not from here."""
    for artifact in (peak_artifact, dip_artifact):
        assert "vertical_blind" not in artifact["measurement"]
        assert "vertical_blind_note" not in artifact["measurement"]
        for row in artifact["rows"]:
            assert "vertical_blind" not in row
            assert "resolved_gates" in row
    assert read_feature_verdicts(dip_artifact)[0].classification == DEFECT_BOOSTABLE


def test_the_artifact_states_every_threshold_it_used(peak_artifact):
    thresholds = peak_artifact["thresholds"]
    assert thresholds["frac_nmp_min_phase"] == fx_compose.FRAC_NMP_MIN_PHASE
    assert thresholds["frac_nmp_non_min_phase"] == fx_compose.FRAC_NMP_NON_MIN_PHASE
    assert thresholds["z_local_flat"] == fx_compose.Z_LOCAL_FLAT
    assert thresholds["sigma_growth_room_ratio"] == fx_gate_sweep.SIGMA_GROWTH_ROOM_RATIO
    assert thresholds["sigma_growth_min_sigma_db"] == fx_gate_sweep.SIGMA_GROWTH_MIN_SIGMA_DB
    assert thresholds["gate_delta_slack_db"] == fx_gate_sweep.GATE_DELTA_SLACK_DB
    measurement = peak_artifact["measurement"]
    # The same capture and feature read materially different depths under each
    # frame, so a banked number needs its frame.
    assert measurement["gate_ladder_ms"] == list(DEFAULT_RUNGS_MS)
    assert measurement["gate_ladder_frame"] == frame_descriptor(
        DEFAULT_RUNGS_MS, sweep_grid()
    )
    assert measurement["gate_ladder_refused"] is None
    assert measurement["trusted_band_hz"][0] == pytest.approx(
        f_trusted_floor_hz(fx_classify.DEFAULT_GATE_MS * 1e-3)
    )


def test_the_operator_summary_is_one_line_per_row_under_any_disclosure(
    peak_artifact,
):
    clean = fx_compose.summary_lines(peak_artifact)
    assert len(clean) == len(peak_artifact["rows"])
    assert all(f"{row['hz']:.0f} Hz" in line for row, line in zip(peak_artifact["rows"], clean))
    assert all(row["classification"] in line for row, line in zip(peak_artifact["rows"], clean))

    disclosed = fx_compose.summary_lines(
        {**peak_artifact, "controls_disclosure": fx_controls.CONTROLS_FAILED_DISCLOSURE}
    )
    assert disclosed[1:] == clean
    assert fx_controls.CONTROLS_FAILED_DISCLOSURE in disclosed[0]


def test_timing_scatter_reports_that_it_did_not_run(peak_artifact):
    timing = peak_artifact["timing_scatter"]
    assert (timing["status"], timing["reason"], timing["n_pairs"]) == ("unavailable", REASON_NO_REPEATS, 0)
    assert "subsample_residual_us" not in timing
    assert all(row["timing_corroborated"] is False for row in peak_artifact["rows"])
    assert all(row["confidence"] != "high" for row in peak_artifact["rows"])


def _pose_curve(
    ir: np.ndarray,
    *,
    pose_id: str,
    position_deg: int | None,
    role: str = "woofer",
    band_hz: tuple[float, float] = (200.0, 8000.0),
) -> fx_captures.RoundPoseCurve:
    """Read as ``excess_phase.smoothed_curve`` reads a curve."""
    freqs, db = magnitude_response(ir.astype(np.float32), SR)
    keep = np.isfinite(db) & (freqs >= band_hz[0]) & (freqs <= band_hz[1])
    return fx_captures.RoundPoseCurve(
        pose_id=pose_id,
        position_deg=position_deg,
        role=role,
        freqs_hz=freqs[keep],
        magnitude_db=db[keep],
        band_hz=band_hz,
    )


def test_off_axis_persistence_reads_present_and_not_resolved(tmp_path):
    bundle, _ = _bundle(tmp_path, _resonant_ir(+3.0))
    captures = fx_takes.load_kept_captures(bundle)
    present = [
        _pose_curve(_resonant_ir(+3.0), pose_id="lateral_00_a01", position_deg=-15),
        _pose_curve(_resonant_ir(+3.0), pose_id="lateral_01_a01", position_deg=15),
    ]
    # Its driven band never reached the feature, the unambiguous way to vanish.
    vanished = _pose_curve(
        _flat_ir(), pose_id="lateral_02_a01", position_deg=30, band_hz=(20.0, 500.0)
    )
    artifact = fx_classify.classify_round(
        captures, at=[RESONANCE_HZ], pose_curves=[*present, vanished]
    )
    assert artifact["pose_bank"] == {"status": "available", "n_poses": 3}
    persistence = artifact["rows"][0]["pose_persistence"]
    assert persistence["n_poses"] == 3
    assert persistence["n_resolved"] == 2
    by_pose = {entry["pose_id"]: entry for entry in persistence["poses"]}
    assert persistence["sigma_pooled_db"] == pytest.approx(
        float(np.std(
            [by_pose[pose]["pooled_db"] for pose in
             ("lateral_00_a01", "lateral_01_a01")],
            ddof=1,
        ))
    )
    for pose_id, degrees in (("lateral_00_a01", -15), ("lateral_01_a01", 15)):
        entry = by_pose[pose_id]
        assert entry["resolved"] is True
        assert entry["position_deg"] == degrees
        assert isinstance(entry["pooled_db"], float)
        assert isinstance(entry["centre_hz"], float)
        assert abs(math.log2(entry["centre_hz"] / RESONANCE_HZ)) < ep.NEIGHBOURHOOD_OCT
    vanished_entry = by_pose["lateral_02_a01"]
    assert vanished_entry["resolved"] is False
    assert vanished_entry["pooled_db"] is None
    assert vanished_entry["centre_hz"] is None


def test_no_lateral_poses_reads_as_not_run(peak_artifact):
    """An absent spread is ``None``, not 0.0."""
    bank = peak_artifact["pose_bank"]
    assert (bank["status"], bank["reason"], bank["n_poses"]) == ("unavailable", REASON_TOO_FEW_POSITIONS, 0)
    assert all(
        row["pose_persistence"]
        == {"n_poses": 0, "n_resolved": 0, "sigma_pooled_db": None, "poses": []}
        for row in peak_artifact["rows"]
    )


def test_the_cli_reads_banked_lateral_poses_into_persistence(tmp_path, capsys):
    bundle, _ = _bundle(tmp_path, _resonant_ir(+3.0))
    superseded = _pose_curve(
        _flat_ir(), pose_id="ignored", position_deg=-20, band_hz=(20.0, 500.0)
    )
    curve = _pose_curve(_resonant_ir(+3.0), pose_id="ignored", position_deg=-20)
    rng = np.random.default_rng(5)
    for take_id, banked_curve in (
        ("lateral_00_a01", superseded), ("lateral_00_a02", curve),
    ):
        _bank_take(
            bundle, take_id, phase=fx_journey.PHASE_LATERAL, ir=_resonant_ir(+3.0), rng=rng, role="woofer",
            position_deg=-20,
            vertical_deg=10,
            curves=[{
                "role": "woofer",
                "window": "gated",
                "band_hz": list(banked_curve.band_hz),
                "freqs_hz": [float(v) for v in banked_curve.freqs_hz],
                "magnitude_db": [float(v) for v in banked_curve.magnitude_db],
                "sample_db": [float(v) for v in banked_curve.magnitude_db],
                "phase_deg": [0.0] * banked_curve.freqs_hz.size,
            }],
        )
    write_bundle_manifest(bundle, selected={"lateral_00_a02"})
    code = tune.main(
        ["view", "classify-features", "--round", str(bundle), "--at", str(RESONANCE_HZ)]
    )
    assert code == EXIT_OK
    banked = _filed(capsys.readouterr().out)
    assert banked["pose_bank"] == {"status": "available", "n_poses": 1}
    persistence = banked["rows"][0]["pose_persistence"]
    assert persistence["n_poses"] == 1
    # One resolved pose is no spread; 0.0 would read as a measured one.
    assert persistence["sigma_pooled_db"] is None
    (pose,) = persistence["poses"]
    assert pose["pose_id"] == "lateral_00_a02"
    assert pose["position_deg"] == -20
    assert pose["vertical_deg"] == 10
    assert pose["resolved"] is True
    (ladder_pose,) = banked["measurement"]["gate_ladder_poses"]
    assert (ladder_pose["azimuth_deg"], ladder_pose["vertical_deg"]) == (-20, 10)


#: Relative to the ring's known time to -20 dB (``tau * ln(10)``). Loose enough
#: for the FFT band mask's passband ripple; a clean impulse reads ~20x faster.
_DECAY_CONTROL_REL_TOL = 0.25
_DECAY_RESONANCE_TAU_S = 0.02


def _kept_impulse_ir(fc: float, tau_s: float, *, ring: float = 0.5, noise: float = 1e-5) -> np.ndarray:
    """Noise through the pre-guard, then an impulse plus a ring of known ``tau_s``."""
    ir = np.random.default_rng(5).normal(0.0, noise, _KEPT_SAMPLES)
    ir[_ORIGIN] += 1.0
    t = np.arange(_KEPT_SAMPLES - _ORIGIN) / SR
    ir[_ORIGIN:] += ring * np.exp(-t / tau_s) * np.sin(2 * np.pi * fc * t)
    return ir


def _centre_decay(ir: np.ndarray) -> dict:
    return fx_ladders._decay_read(fx_ladders._DecayHost.of(ir, SR), fx_ladders._decay_bands_hz(RESONANCE_HZ)["center"])


def test_decay_recovers_an_injected_rings_known_time():
    result = _centre_decay(_kept_impulse_ir(RESONANCE_HZ, _DECAY_RESONANCE_TAU_S))
    expected_ms = _DECAY_RESONANCE_TAU_S * math.log(10) * 1000.0
    assert result["below_floor"] is False
    assert result["time_to_neg20_db_ms"] == pytest.approx(
        expected_ms, rel=_DECAY_CONTROL_REL_TOL
    )


def test_decay_reads_fast_on_a_clean_impulse():
    """A band-limited impulse has a ring-down of its own, bound by its bandwidth."""
    result = _centre_decay(_kept_impulse_ir(RESONANCE_HZ, _DECAY_RESONANCE_TAU_S, ring=0.0))
    assert result["below_floor"] is False
    assert result["time_to_neg20_db_ms"] is not None
    assert result["time_to_neg20_db_ms"] < 10.0


def test_a_band_as_noisy_as_its_peak_reports_below_floor():
    result = _centre_decay(_kept_impulse_ir(RESONANCE_HZ, _DECAY_RESONANCE_TAU_S, ring=0.0, noise=0.02))
    assert result["below_floor"] is True
    assert result["time_to_neg20_db_ms"] is None


def test_a_decay_still_ringing_at_the_end_of_the_kept_window_reads_its_time():
    """A kept impulse ends 0.5 s after its sweep's start, where a slow room mode
    still decays, so the floor is read before the arrival (ADR-0392)."""
    tau_s = 0.195
    result = _centre_decay(_kept_impulse_ir(RESONANCE_HZ, tau_s))
    assert result["noise_floor_db"] < -60.0
    assert result["below_floor"] is False
    assert result["time_to_neg20_db_ms"] == pytest.approx(tau_s * math.log(10) * 1000.0, rel=_DECAY_CONTROL_REL_TOL)


def test_the_artifact_carries_the_decay_field_with_units(peak_artifact):
    assert (
        peak_artifact["thresholds"]["decay_target_drop_db"] == fx_ladders.DECAY_TARGET_DROP_DB
    )
    decay = peak_artifact["rows"][0]["decay"]
    assert set(decay) == {"center", "flank_lo", "flank_hi"}
    for band in decay.values():
        assert set(band) == {
            "band_hz", "noise_floor_db", "below_floor", "time_to_neg20_db_ms",
        }
        assert isinstance(band["noise_floor_db"], float)
        assert isinstance(band["below_floor"], bool)
        assert band["time_to_neg20_db_ms"] is None or isinstance(
            band["time_to_neg20_db_ms"], float
        )


def test_the_vectorised_slope_matches_a_least_squares_fit():
    rng = np.random.default_rng(4)
    y = np.cumsum(rng.normal(0, 0.01, 2048))
    lo = np.arange(2048) - 40
    hi = np.arange(2048) + 41
    lo = np.clip(lo, 0, 2048)
    hi = np.clip(hi, 0, 2048)
    fast = ep._window_slopes(y, lo, hi)
    for index in (100, 512, 1024, 2000):
        window = np.arange(lo[index], hi[index], dtype=float)
        expected = np.polyfit(window, y[lo[index] : hi[index]], 1)[0]
        assert fast[index] == pytest.approx(expected, rel=1e-6, abs=1e-12)


def test_a_short_window_yields_no_slope():
    y = np.arange(10, dtype=float)
    lo = np.zeros(10, dtype=int)
    hi = np.full(10, 3)
    assert np.all(np.isnan(ep._window_slopes(y, lo, hi)))


def test_the_classifiable_band_keeps_a_feature_off_the_edge():
    lo, hi = fx_compose.classifiable_band_hz((357.0, 16000.0))
    assert lo == pytest.approx(357.0 * 2 ** ep.NEIGHBOURHOOD_OCT)
    assert hi == pytest.approx(16000.0 * 2**-ep.NEIGHBOURHOOD_OCT)
    assert lo > 357.0 and hi < 16000.0


def test_a_requested_frequency_outside_that_band_is_not_classified(tmp_path):
    bundle, _ = _bundle(tmp_path, _resonant_ir(+3.0))
    captures = fx_takes.load_kept_captures(bundle)
    with pytest.raises(EvidenceUnavailable) as caught:
        fx_classify.classify_round(captures, at=[15500.0])
    assert caught.value.reason == fx_evidence_reasons.NO_FEATURES_DETECTED
    assert caught.value.detail["requested"] == [15500.0]


def test_requests_in_one_whole_hz_read_as_one_feature(tmp_path):
    bundle, _ = _bundle(tmp_path, _resonant_ir(+3.0))
    captures = fx_takes.load_kept_captures(bundle)
    alone = fx_classify.classify_round(captures, at=[1000.4])
    asked = fx_classify.classify_round(captures, at=[1000.0, 1000.4, 1000.4])
    assert asked["rows"] == alone["rows"]
    assert asked["controls"] == alone["controls"]


def test_a_quiet_delayed_copy_stays_minimum_phase():
    """``|g| < 1`` keeps every zero inside the unit circle."""
    from scipy.signal import tf2zpk

    impulse = np.zeros(64)
    impulse[0] = 1.0
    for gain, expect_inside in (
        (fx_controls.CONTROL_COMB_MP_GAIN, True),
        (fx_controls.CONTROL_COMB_NMP_GAIN, False),
    ):
        taps = ep.add_delayed_copy(impulse, gain, 4 / SR * 1e3, SR)
        zeros, _, _ = tf2zpk(np.trim_zeros(taps, "b"), np.array([1.0]))
        assert all(abs(z) < 1.0 for z in zeros) is expect_inside


def test_the_cli_files_the_verdict_where_the_packet_reads_it(tmp_path, capsys):
    bundle, _ = _bundle(tmp_path, _resonant_ir(+3.0))
    code = tune.main(["view", "classify-features", "--round", str(bundle)])
    assert code == EXIT_OK
    answer = json.loads(capsys.readouterr().out)
    banked = json.loads(Path(answer["out"]).read_text())
    assert read_feature_verdicts(banked)[0].classification == DEFECT_CUTTABLE
    # Beside the round, never inside its evidence.
    assert not list(bundle.rglob(CLASSIFICATION_ARTIFACT))
    verdicts = packet_feature_classifications(build_crossover_evidence_packet(bundle))
    assert verdicts and verdicts[0].classification == DEFECT_CUTTABLE
    assert (
        answer["classifiable_band_hz"]
        == banked["measurement"]["classifiable_band_hz"]
    )


def test_a_refusal_exits_two_and_banks_nothing(tmp_path, capsys):
    bundle, _ = _bundle(tmp_path, _flat_ir())
    code = tune.main(["view", "classify-features", "--round", str(bundle)])
    assert code == EXIT_REFUSED
    assert not list(tmp_path.rglob(f"*{CLASSIFICATION_ARTIFACT}"))
    payload = json.loads(capsys.readouterr().out)
    assert payload["code"] == fx_evidence_reasons.NO_FEATURES_DETECTED


def test_failed_controls_exit_zero_and_bank_their_own_disclosure(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr(fx.controls, "CONTROL_MAX_FALSE_POSITIVE_US", 0.0)
    bundle, _ = _bundle(tmp_path, _resonant_ir(+3.0))
    code = tune.main(["view", "classify-features", "--round", str(bundle)])
    assert code == EXIT_OK
    captured = capsys.readouterr()
    banked = _filed(captured.out)
    assert banked["controls_ok"] is False
    assert banked["controls_disclosure"] == fx_controls.CONTROLS_FAILED_DISCLOSURE
    assert all(row["egd_verdict"] == EGD_AMBIGUOUS for row in banked["rows"])
    # An exit-0 round whose controls failed must not read as a clean run.
    assert fx_controls.CONTROLS_FAILED_DISCLOSURE in captured.err


def test_a_leaf_directory_is_not_a_readable_round(tmp_path, capsys):
    bundle, _ = _bundle(tmp_path, _flat_ir())
    leaf = bundle / "impulses"
    assert leaf.is_dir()
    code = tune.main(["view", "classify-features", "--round", str(leaf)])
    assert code == EXIT_UNREADABLE
    assert json.loads(capsys.readouterr().out)["reason"] == REASON_UNREADABLE
