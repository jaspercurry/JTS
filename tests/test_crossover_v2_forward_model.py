# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Exact capture reconstruction and candidate forecasts."""

import json
import shutil
from collections import Counter
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest
import yaml

from jasper.active_speaker.measurement_emit import compile_tuning_graph
from jasper.audio_measurement.evidence_identity import json_fingerprint
from jasper.audio_measurement.evidence_reasons import EvidenceUnavailable
from jasper.active_speaker.crossover_v2 import record_index, round_captures
from jasper.active_speaker.crossover_v2.capture_prediction import (
    capture_prediction,
    compare_transfer,
    predict_transfer,
    read_diagnostic,
)
from jasper.active_speaker.crossover_v2.forward_model import (
    ACCEPTANCE_NOT_RUN,
    ForwardModelError,
    PredictedSum,
    predicted_minus_measured_db,
)
from jasper.active_speaker.crossover_v2.position_cycle import parse_curve_complex
from jasper.active_speaker.crossover_v2.round_captures import REFUSE_CLOSE_REFERENCE_NO_CAPTURE
from jasper.audio_measurement.branch_program import build_branch_program
from jasper.audio_measurement.program import build_verify_program
from jasper.audio_measurement.program_analysis import (
    MeasurementPriors,
    analyze_program_capture,
)
from jasper.active_speaker.crossover_v2.refusal_copy import NEXT_CALLS
from jasper.active_speaker.tuning_calls import program_call, tune_call
from jasper.cli import tune, tune_document
from jasper.cli.round_views import ARTIFACT_BY_VIEW

from tests.crossover_v2_fixtures import bank_capture_round, capture_record
from tests.run_manifest_fixture import write_manifest, manifest_set
from tests.test_audio_measurement_program_analysis import (
    SR,
    _band_impulse,
    _synthesize,
)
from tests.test_crossover_v2_tuning_scope import _trial_candidate
from tests.test_rear_output_foundation import _rear_pair
from jasper.active_speaker.candidate_bank import find_banked_candidate
from tests.crossover_v2_banked_round import store_banked_evidence
from jasper.active_speaker.crossover_v2.prescription_document import judge_prescription_document
from jasper.active_speaker.crossover_v2.evidence_packet import round_evidence
from jasper.active_speaker.crossover_v2.round_inputs import round_inputs
from tests.test_crossover_v2_candidate_republish import _publish
from tests.test_crossover_v2_driver_prescription import _draft, _document as driver_document
from tests.test_crossover_v2_blend_prescription import _document as blend_document
from tests.test_prescription_document import document

pytest_plugins = ("tests.test_crossover_v2_tuning_scope",)

FC_HZ = 1800.0
BAND = (200.0, 12000.0)


def _grid(points: int = 512, band=BAND) -> np.ndarray:
    return np.linspace(band[0], band[1], points)


def _banked(role: str, tf: np.ndarray, freqs: np.ndarray, band=BAND) -> dict:
    """One curve in ``spatial.pose_curve_record``'s exact banked shape."""

    return {
        "role": role,
        "band_hz": [float(band[0]), float(band[1])],
        "freqs_hz": [float(hz) for hz in freqs],
        "magnitude_db": [float(db) for db in 20.0 * np.log10(np.abs(tf))],
        "sample_db": [float(db) for db in 20.0 * np.log10(np.abs(tf))],
        "phase_deg": [float(deg) for deg in np.degrees(np.angle(tf))],
    }


def _translated(ir: np.ndarray, samples: int) -> np.ndarray:
    """Move a finite fixture impulse without wrapping its ends."""

    moved = np.zeros_like(ir)
    if samples >= 0:
        moved[samples:] = ir[: ir.size - samples] if samples else ir
    else:
        moved[:samples] = ir[-samples:]
    return moved


@pytest.fixture
def diagnostic_round(tmp_path: Path) -> Path:
    """Three exact complete-tune takes in the production bank shape."""

    size = 1800
    woofer = np.zeros(size)
    tweeter = np.zeros(size)
    woofer[220] = 1.0
    woofer[237] = 0.16
    tweeter[232] = -0.995
    tweeter[253] = 0.11
    summed = woofer + tweeter
    physical = {
        "old": (woofer, tweeter, summed),
        "new-level": (0.5 * woofer, 0.5 * tweeter, 0.5 * summed),
        "new-shape": (
            0.5 * woofer,
            0.5 * tweeter,
            0.5 * (summed + 0.3 * _translated(summed, 24)),
        ),
    }
    clocks = {
        "old": {"woofer": 3, "tweeter": -2, "summed": 1},
        "new-level": {"woofer": -4, "tweeter": 2, "summed": -1},
        "new-shape": {"woofer": 2, "tweeter": -3, "summed": 4},
    }
    # Each take is read through its branch diagnostic, so it keeps no impulses.
    root = bank_capture_round(
        tmp_path,
        [physical[name][2] for name in physical],
        capture_ids=tuple(physical),
        positions_deg=(0.0, 0.0, 0.0),
        kept_role=None,
    )
    for take_id, role_irs in physical.items():
        path = capture_record(root, take_id)
        document = json.loads(path.read_text())
        document.update({
            "candidate_id": f"candidate-{take_id}",
            "graph_fingerprint": f"graph-{take_id}",
            "branch_diagnostic": {
                "sample_rate_hz": 48_000,
                "global_offset_samples": 731,
                "clock_epsilon_ppm": 37.0,
                "timing_reference": (
                    "shared recording schedule; clock drift removed from complex phase"
                ),
                "delay_coordinates": "physical delay retained",
                "normalization": "exact emitted stimulus; no branch level fitting",
                "responses": [
                    {
                        "role": role,
                        "segment_id": f"sweep_{role}",
                        "input_channel": 1 if role == "tweeter" else 0,
                        "scheduled_start_sample": 10_000 + index * 20_000,
                        "pre_guard_samples": 64,
                        "clock_shift_samples": clocks[take_id][role],
                        "gate": {},
                        "band_hz": [150.0, 20_000.0],
                        "impulse": _translated(
                            role_irs[index], clocks[take_id][role]
                        ).tolist(),
                    }
                    for index, role in enumerate(("woofer", "tweeter", "summed"))
                ],
            },
        })
        path.write_text(json.dumps(document))
    write_manifest(root, groups=[manifest_set(
        [(str(path.relative_to(root / "bundle/b0")), json.loads(path.read_text()))], set_id=name)
        for name in physical for path in [capture_record(root, name)]])
    return root


def test_forward_model_is_absent_from_the_cli_and_catalog(diagnostic_round, capsys):
    assert "forward-model" not in ARTIFACT_BY_VIEW
    with pytest.raises(SystemExit) as caught:
        tune.build_parser().parse_args(["view", "forward-model", str(diagnostic_round)])
    assert caught.value.code == 2
    capsys.readouterr()
    capture_record(diagnostic_round, "old").write_text("{")
    assert tune.main(["view", "--round", str(diagnostic_round)]) == 0
    assert "forward-model" not in json.loads(capsys.readouterr().out)["views"]


def _bind_candidate_take(
    root: Path, take_id: str, candidate, profile, *, corrupt_graph: bool = False,
) -> None:
    path = capture_record(root, take_id)
    document = json.loads(path.read_text())
    config = yaml.safe_load(compile_tuning_graph(
        profile, scope="candidate_branches", candidate=candidate,
        branch_channels=profile.role_channels,
    ))
    document["candidate_id"] = candidate.fingerprint
    document["provenance"]["graph"] = {
        "config": config,
        "fingerprint": (
            "0" * 64 if corrupt_graph else json_fingerprint(config)
        ),
    }
    path.write_text(json.dumps(document))


def test_the_shared_complex_parse_inverts_the_banked_serialization() -> None:
    """The one place a banked curve becomes a transfer function, and the exact
    inverse of ``pose_curve_record``'s ``magnitude_db`` / ``phase_deg`` pair."""

    freqs = _grid(128)
    tf = (freqs / FC_HZ) * np.exp(-2j * np.pi * freqs * 90.0 * 1e-6)

    parsed = parse_curve_complex(_banked("tweeter", tf, freqs))

    assert parsed is not None
    grid, transfer, band = parsed
    assert np.allclose(grid, freqs)
    assert np.allclose(transfer, tf)
    assert band == BAND


@pytest.mark.parametrize(
    "curve",
    [
        pytest.param({"role": "w"}, id="missing_arrays"),
        pytest.param(
            {"role": "w", "freqs_hz": [1.0, 2.0], "magnitude_db": [0.0, 0.0], "sample_db": [0.0, 0.0]},
            id="no_phase",
        ),
        pytest.param(
            {"role": "w", "freqs_hz": [1.0, 2.0], "magnitude_db": [0.0, 0.0], "sample_db": [0.0, 0.0],
             "phase_deg": [0.0]},
            id="ragged_phase",
        ),
    ],
)
def test_the_shared_complex_parse_declines_a_curve_it_cannot_reconstruct(
    curve,
) -> None:
    assert parse_curve_complex(curve) is None


# --------------------------------------------------------------------------- #
# exact-recording diagnostic basis
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("capture_id, scale", [("old", 1.0), ("new-level", 0.5)])
def test_the_common_window_reconstructs_each_named_take_in_its_recording_clock(
    diagnostic_round: Path, capture_id: str, scale: float,
) -> None:
    basis = read_diagnostic(diagnostic_round, capture_id, 7.0)

    reconstructed = basis.transfers["woofer"] + basis.transfers["tweeter"]
    assert np.allclose(basis.transfers["summed"], reconstructed, atol=1e-11)
    assert np.allclose(predict_transfer(basis, {}), reconstructed, atol=1e-11)
    assert basis.source["capture_id"] == capture_id
    assert basis.source["candidate_id"] == f"candidate-{capture_id}"
    assert basis.source["graph_fingerprint"] == f"graph-{capture_id}"
    assert np.max(np.abs(reconstructed)) == pytest.approx(
        scale * np.max(np.abs(read_diagnostic(diagnostic_round, "old", 7.0).transfers["summed"])),
        rel=1e-10,
    )


def test_a_diagnostic_reads_each_record_once(diagnostic_round: Path, monkeypatch) -> None:
    record = capture_record(diagnostic_round, "old")
    reads: Counter = Counter()
    read_text, load_mapping = Path.read_text, record_index.read_json_mapping

    def read(path, *args, **kwargs):
        reads[path] += 1
        return read_text(path, *args, **kwargs)

    def load(path):
        # A record loads through record_index's JSON-mapping owner (builtin
        # `open`), never `Path.read_text`; count it on the same path key so the
        # pin covers both loading routes.
        reads[path] += 1
        return load_mapping(path)

    monkeypatch.setattr(Path, "read_text", read)
    monkeypatch.setattr(record_index, "read_json_mapping", load)
    basis = read_diagnostic(diagnostic_round, "old", 7.0)

    assert reads[record] == 1
    assert set(basis.captures) == {"woofer", "tweeter", "summed"}
    assert all(capture.record_document is basis.document for capture in basis.captures.values())


@pytest.mark.parametrize("change", ["diagnostic", "window", "candidate", "pose"])
def test_forecast_binding_changes_with_its_evidence_or_analysis(
    diagnostic_round: Path, change: str,
) -> None:
    before = read_diagnostic(diagnostic_round, "old", 7.0)
    record = before.captures["summed"].record_path
    document = json.loads(record.read_text())
    if change == "diagnostic":
        document["branch_diagnostic"]["responses"][0]["impulse"][0] += .01
    elif change == "candidate":
        document["candidate_id"] = "different-candidate"
    elif change == "pose":
        document["position_deg"] = .001
    record.write_text(json.dumps(document))
    after = read_diagnostic(diagnostic_round, "old", 6.0 if change == "window" else 7.0)

    if change == "window":
        assert before.source["capture_fingerprint"] == after.source["capture_fingerprint"]
        assert before.window != after.window
    else:
        assert before.source["capture_fingerprint"] != after.source["capture_fingerprint"]


def test_prediction_changes_compose_on_the_reconstructed_complex_branches(
    diagnostic_round: Path,
) -> None:
    basis = read_diagnostic(diagnostic_round, "old", 7.0)
    freqs = basis.freqs_hz
    changes = {
        "woofer": 10 ** (-2.5 / 20) * np.exp(-2j * np.pi * freqs * 75e-6),
        "tweeter": -10 ** (-1.25 / 20) * np.exp(2j * np.pi * freqs * 40e-6),
    }

    predicted = predict_transfer(basis, changes)

    assert np.allclose(
        predicted,
        basis.transfers["woofer"] * changes["woofer"]
        + basis.transfers["tweeter"] * changes["tweeter"],
    )


def test_phase_error_excludes_the_same_recordings_weak_cancellations(
    diagnostic_round: Path,
) -> None:
    basis = read_diagnostic(diagnostic_round, "old", 7.0)
    transfer = predict_transfer(basis, {}) * np.exp(1j * np.radians(12.0))

    phase = compare_transfer(basis, transfer)["phase"]

    assert phase["status"] == "available"
    assert phase["rms_deg"] == pytest.approx(12.0)
    assert phase["max_abs_deg"] == pytest.approx(12.0)
    assert phase["included_points"] > 0
    assert phase["excluded_points"] > 0
    assert phase["included_points"] + phase["excluded_points"] == basis.freqs_hz.size


@pytest.mark.parametrize(
    "capture_id, window_ms, error",
    [
        pytest.param("missing", 7.0, EvidenceUnavailable, id="wrong-take"),
        pytest.param("old", 0.0, ForwardModelError, id="zero-window"),
        pytest.param("old", float("nan"), ForwardModelError, id="nan-window"),
        pytest.param("old", 100.0, ForwardModelError, id="overlong-window"),
        pytest.param("missing-clock", 7.0, EvidenceUnavailable, id="incomplete-clock"),
    ],
)
def test_the_diagnostic_reader_refuses_an_unanswerable_exact_read(
    diagnostic_round: Path, capture_id: str, window_ms: float, error: type[Exception],
) -> None:
    if capture_id == "missing-clock":
        path = capture_record(diagnostic_round, "old")
        document = json.loads(path.read_text())
        del document["branch_diagnostic"]["responses"][0]["clock_shift_samples"]
        path.write_text(json.dumps(document))
        capture_id = "old"
    with pytest.raises(error) as excinfo:
        read_diagnostic(diagnostic_round, capture_id, window_ms)
    if error is EvidenceUnavailable and capture_id == "old":
        assert excinfo.value.reason == round_captures.REFUSE_CAPTURE_UNREADABLE
        assert excinfo.value.detail["role"] == "woofer"
    if capture_id == "missing":
        assert excinfo.value.reason == REFUSE_CLOSE_REFERENCE_NO_CAPTURE


@pytest.mark.parametrize("branches", [("woofer", "tweeter"), ("left:woofer", "left:woofer:rear")])
def test_an_analyzed_raw_branch_record_reconstructs_after_measured_clock_drift(
    tmp_path: Path, branches,
) -> None:
    """The 5% bound includes phase after measured drift correction; the
    separate 0.2 dB bound keeps that tolerance from hiding a level error."""

    base = build_verify_program(
        1600, measurement_band_hz=(150, 20_000), gain_db=-20,
        sweep_s=0.6, courtesy_prelude=False,
    )
    program = build_branch_program(base, dict(zip(branches, (0, 1))))
    capture = _synthesize(
        program,
        woofer_ir=_band_impulse(200, 150, 20_000, 1.0),
        tweeter_ir=_band_impulse(212, 150, 20_000, -0.7),
        epsilon=80e-6,
        noise=1e-7,
    )
    analysis = analyze_program_capture(
        program, capture, SR, priors=MeasurementPriors(crossover_fc_hz=1600),
    )
    root = bank_capture_round(tmp_path, [np.array([0.0, 1.0])], capture_ids=("raw",), kept_role=None)
    record = capture_record(root, "raw")
    document = json.loads(record.read_text())
    document.update({"graph_fingerprint": "raw-graph", "branch_diagnostic": analysis.branch_diagnostic})
    record.write_text(json.dumps(document))

    basis = read_diagnostic(root, "raw", 7.0, branch_roles=branches)
    assert basis.branches == branches

    assert analysis.drift.epsilon_ppm == pytest.approx(80.0, abs=2.0)
    predicted = predict_transfer(basis, {})
    crossover = (basis.freqs_hz >= 1200) & (basis.freqs_hz <= 4000)
    relative_error = np.abs(predicted - basis.transfers["summed"]) / np.maximum(
        np.abs(basis.transfers["summed"]), 1e-8,
    )
    assert np.percentile(relative_error[crossover], 95) < 0.05
    magnitude_error_db = np.abs(20 * np.log10(
        np.maximum(np.abs(predicted), 1e-12)
        / np.maximum(np.abs(basis.transfers["summed"]), 1e-12)
    ))
    assert np.percentile(magnitude_error_db[crossover], 95) < 0.2


def test_prediction_reconstructs_selected_physical_branches(diagnostic_round):
    path = capture_record(diagnostic_round, "old")
    document = json.loads(path.read_text())
    identities = {"woofer": "left:woofer", "tweeter": "left:woofer:rear", "summed": "summed"}
    for response in document["branch_diagnostic"]["responses"]:
        response["role"] = identities[response["role"]]
    path.write_text(json.dumps(document))
    with pytest.raises(EvidenceUnavailable) as caught:
        read_diagnostic(diagnostic_round, "old", 7.0)
    assert caught.value.reason == round_captures.REFUSE_ROLE_NOT_RECORDED
    basis = read_diagnostic(diagnostic_round, "old", 7.0,
                            branch_roles=("left:woofer", "left:woofer:rear"))
    assert basis.branches == ("left:woofer", "left:woofer:rear")
    reconstruction = compare_transfer(basis, predict_transfer(basis, {}))
    assert reconstruction["raw_rms_db"] < 1e-8
    assert reconstruction["phase"]["rms_deg"] < 1e-8
    with pytest.raises(ForwardModelError) as caught:
        read_diagnostic(diagnostic_round, "old", 7.0, branch_roles=("left:woofer", "left:woofer"))
    assert caught.value.detail["field"] == "branch_roles"


@pytest.mark.parametrize("override", [False, True])
def test_the_forecast_is_unjudged_and_keeps_its_identity_when_relocated(
    diagnostic_round: Path, tmp_path: Path, tuning_profile, override: bool,
) -> None:
    source = _trial_candidate(tuning_profile, trim=-3.0, gain=-2.0)
    target = _trial_candidate(tuning_profile, trim=-5.0, gain=4.0)
    _bind_candidate_take(diagnostic_round, "old", source, tuning_profile)
    bundle = diagnostic_round / "bundle/b0"
    path = capture_record(diagnostic_round, "old")
    document = json.loads(path.read_text())
    extra = dict(document, take_id="old-off", position_deg=15.0, wav_path="summed/summed_old-off.wav")
    extra_path = capture_record(diagnostic_round, "old-off")
    extra_path.write_text(json.dumps(extra))
    write_manifest(diagnostic_round, groups=[manifest_set([
        (str(path.relative_to(bundle)), document),
        (str(extra_path.relative_to(bundle)), extra),
    ], set_id="old")])
    source_id = "old-off" if override else "old"
    forecast = capture_prediction(diagnostic_round, capture_id=source_id,
                                  candidate=target, basis_candidate=source)
    assert forecast["summary"]["basis"]["capture_id"] == source_id
    assert forecast["summary"]["candidate_id"] == target.fingerprint
    assert forecast["summary"]["acceptance"]["status"] == ACCEPTANCE_NOT_RUN
    assert "predicted_minus_measured" not in forecast
    assert not {"measured", "predicted_minus_measured", "comparison_kind", "comparison_context", "forecast_binding"} & forecast["summary"].keys()
    fingerprint = forecast["summary"]["prediction_fingerprint"]
    assert fingerprint
    assert forecast["relative_graph"]["usable_bins_by_role"]["woofer"] > 0
    assert forecast["relative_graph"]["usable_bins_by_role"]["tweeter"] > 0

    relocated = tmp_path / "relocated"
    shutil.copytree(diagnostic_round, relocated)
    source_record = capture_record(relocated, source_id)
    source_record.rename(source_record.with_name("source.json"))
    relocated_forecast = capture_prediction(relocated, capture_id=source_id,
                                            candidate=target, basis_candidate=source)
    assert relocated_forecast["summary"]["basis"]["record_path"] != forecast["summary"]["basis"]["record_path"]
    assert relocated_forecast["summary"]["prediction_fingerprint"] == fingerprint


def test_a_cardioid_forecast_binds_its_front_outputs_and_names_the_rear(diagnostic_round, tuning_profile):
    preset, topology = _rear_pair("mono")
    cardioid = replace(tuning_profile, preset=preset, topology=topology)
    source = _trial_candidate(cardioid, trim=-3.0, gain=-2.0)
    target = _trial_candidate(cardioid, trim=-5.0, gain=4.0)
    _bind_candidate_take(diagnostic_round, "old", source, cardioid)

    forecast = capture_prediction(diagnostic_round, capture_id="old", candidate=target, basis_candidate=source)

    assert forecast["summary"]["unmodelled_outputs"] == ["woofer:rear"]
    assert forecast["relative_graph"]["usable_bins_by_role"]["tweeter"] > 0


# --------------------------------------------------------------------------- #
# predicted vs measured
# --------------------------------------------------------------------------- #


def test_a_pure_level_difference_is_reported_as_offset_not_as_shape_error() -> None:
    """A forward model over banked solos carries no absolute SPL reference, so
    the raw offset against a measured sum is a LEVEL difference. It is removed
    before subtracting and published as the fact it removed."""

    freqs = _grid()
    predicted = PredictedSum(freqs, np.full(freqs.size, 6.0), BAND, "take")
    offset_db = 7.5

    delta = predicted_minus_measured_db(
        predicted, freqs, predicted.predicted_db - offset_db
    )

    assert delta["predicted_db"] == pytest.approx(predicted.predicted_db)
    assert delta["measured_db"] == pytest.approx(predicted.predicted_db - offset_db)
    assert delta["level_offset_db"] == pytest.approx(offset_db)
    assert delta["max_abs_db"] == pytest.approx(0.0, abs=1e-9)
    assert delta["rms_db"] == pytest.approx(0.0, abs=1e-9)
    assert delta["compared_band_hz"] == [BAND[0], BAND[1]]
    assert delta["compared_points"] == freqs.size
    assert delta["take_path"] == predicted.take_path


def test_a_shape_difference_survives_the_level_normalisation() -> None:
    """The delta reports SHAPE: a single-bin bump on the measured curve comes
    back at its own size, on the bin it was put on."""

    freqs = _grid()
    predicted = PredictedSum(freqs, np.full(freqs.size, 6.0), BAND, "take")
    measured = predicted.predicted_db.copy()
    measured[100] -= 3.0

    delta = predicted_minus_measured_db(predicted, freqs, measured)

    assert delta["max_abs_db"] == pytest.approx(3.0)
    assert delta["delta_db"][100] == pytest.approx(3.0)
    assert delta["freqs_hz"][100] == pytest.approx(float(freqs[100]))


def test_a_measured_curve_that_is_not_a_curve_refuses() -> None:
    freqs = _grid()
    predicted = PredictedSum(freqs, np.full(freqs.size, 6.0), BAND, "take")

    with pytest.raises(ForwardModelError):
        predicted_minus_measured_db(predicted, freqs, freqs[:-1])


@pytest.fixture
def emitted_preview(diagnostic_round, tuning_profile, tmp_path):
    source = _trial_candidate(tuning_profile)
    target = replace(_trial_candidate(tuning_profile, gain=-4.0),
                     role_attenuations_db={"woofer": -1.0, "tweeter": -3.0},
                     blend_correction=({"biquad_type": "Peaking", "freq": 1900.0, "q": 2.0, "gain": -2.0},))
    _bind_candidate_take(diagnostic_round, "old", source, tuning_profile)
    bank = tmp_path / "candidate-bank"
    _publish(bank, source)
    (diagnostic_round / "design-draft.json").write_text(json.dumps(_draft()))
    store_banked_evidence(diagnostic_round)
    path = tmp_path / "document.json"
    argv = ["check", str(path), "--preview", "--round", str(diagnostic_round), "--set", "old", "--root", str(bank)]
    args = tune.build_parser().parse_args(argv)
    packet = round_evidence(round_inputs(diagnostic_round))
    doc = document(source.fingerprint, {
        "driver": driver_document([{"role": "woofer", **target.linearization["woofer"]["filters"][0]}],
                                  packet, pinned_trim_db={"woofer": -1.0}),
        "blend": blend_document(list(target.blend_correction), packet),
    })
    path.write_text(json.dumps(doc))
    return source, target, doc, argv, args


@pytest.mark.parametrize("sections", [("driver", "blend"), ("driver",), ("blend",)])
def test_judge_previews_the_composed_emitted_graph(emitted_preview, capsys, sections):
    _, _, doc, argv, args = emitted_preview
    doc["sections"] = {name: doc["sections"][name] for name in sections}
    Path(args.document).write_text(json.dumps(doc))
    assert tune.main(argv) == 0
    answer = json.loads(capsys.readouterr().out)
    assert answer.keys() == {"view", "schema", "subject", "parameters", "section", "sections", "out", "bytes", "summary",
                             "adopted", "banked", "next"}
    assert answer["section"] == "emitted_graph" and answer["sections"] == sorted(sections)
    assert "status" not in answer and answer["adopted"] is False and answer["banked"] is False
    preview = json.loads(Path(answer["out"]).read_text())["preview"]
    assert preview["kind"] == "jts_capture_prediction"
    assert all(preview["relative_graph"]["usable_bins_by_role"][role] > 0 for role in ("woofer", "tweeter"))
    summary = answer["summary"]
    assert summary == preview["summary"]
    assert answer["parameters"] == {"window_ms": summary["window"]["window_ms"],
                                    "band_hz": summary["reconstruction"]["compared_band_hz"]}


def test_preview_matches_the_old_forward_model_exactly(emitted_preview, capsys):
    """Composition adds provenance and filter metadata to identity; compare both paths in-process to avoid platform-dependent float hashes."""
    source, target, doc, argv, args = emitted_preview
    base = find_banked_candidate(source.fingerprint, root=Path(args.root))
    evidence = tune_document._document_evidence(args, doc, round_inputs(Path(args.round)))
    composed = judge_prescription_document(doc, base=base, evidence=evidence)
    assert composed.fingerprint != target.fingerprint
    golden = capture_prediction(Path(args.round), capture_id="old", candidate=target, basis_candidate=source)
    assert tune.main(argv) == 0
    preview = json.loads(Path(json.loads(capsys.readouterr().out)["out"]).read_text())["preview"]
    assert preview["kind"] == "jts_capture_prediction"
    assert preview["summary"]["candidate_id"] == composed.fingerprint
    for key in ("predicted_db", "freqs_hz"):
        assert preview["prediction"][key] == golden["prediction"][key]


@pytest.mark.parametrize("fault,code,section,status", [
    ("no-diagnostic", "take_curves_not_banked", "driver", 1),
    ("wrong-base", "forward_model_candidate_mismatch", "driver", 1),
    ("corrupt-graph", "forward_model_graph_mismatch", "driver", 1),
    ("no-round", "evidence_unreadable", "driver", 2),
    ("room", "prescription_malformed", "room", 1),
    ("bass", "prescription_malformed", "bass", 1),
])
def test_preview_refuses_an_unanswerable_document(emitted_preview, capsys, fault, code, section, status):
    _, target, doc, argv, args = emitted_preview
    root = Path(args.round)
    if fault in {"no-diagnostic", "corrupt-graph"}:
        path = capture_record(root, "old")
        record = json.loads(path.read_text())
        if fault == "no-diagnostic":
            del record["branch_diagnostic"]
        else:
            record["provenance"]["graph"]["fingerprint"] = "0" * 64
        path.write_text(json.dumps(record))
    elif fault == "wrong-base":
        _publish(Path(args.root), target, bundle="target")
        doc["base"] = target.fingerprint
    elif fault == "no-round":
        argv = argv[:3] + argv[7:]
    else:
        doc["sections"][fault] = {}
    packet = round_evidence(round_inputs(root))
    for name in ("driver", "blend"):
        doc["sections"][name]["packet_fingerprint"] = packet["packet_fingerprint"]
    Path(args.document).write_text(json.dumps(doc))
    assert tune.main(argv) == status
    answer = json.loads(capsys.readouterr().out)
    assert (answer["code"], answer["evidence"]["section"]) == (code, section)
    # Evidence the round lacks is measured, not written: its next call says how.
    assert answer["next"][0]["call"].startswith(program_call(*NEXT_CALLS[code][0], installed=True) if code in NEXT_CALLS
                                                else tune_call("schema", section, installed=True))
    if fault == "wrong-base":
        assert answer["evidence"]["actual_candidate_id"] == target.fingerprint
    elif fault == "corrupt-graph":
        assert answer["evidence"]["capture_id"] == "old"


def test_a_preview_written_to_a_file_is_one_side_of_compare(emitted_preview, tmp_path, capsys):
    _, _, _, argv, args = emitted_preview
    out = tmp_path / "preview.json"
    assert tune.main([*argv, "--out", str(out)]) == 0
    answer = json.loads(capsys.readouterr().out)
    assert (answer["out"], answer["bytes"]) == (str(out), out.stat().st_size)
    assert json.loads(out.read_text())["schema"] == answer["schema"]

    assert tune.main(["view", "compare", "--a-preview", str(out), "--round", args.round, "--b-set", "old", "--b-take", "old",
                             "--out", str(tmp_path / "compare.json")]) == 0
    compared = json.loads(capsys.readouterr().out)
    assert (compared["parameters"]["window_source"], compared["parameters"]["level_removed"]) == ("preview", True)
    assert compared["subject"]["rounds"][0] == {"candidate_id": answer["summary"]["candidate_id"]}


def test_driver_grid_writes_full_previews_but_reports_only_summaries(emitted_preview, tmp_path, capsys):
    _, _, _, argv, _ = emitted_preview
    directory = tmp_path / "variants"
    assert tune.main([*argv, "--vary", "driver.filters[0].gain=-3,-4", "--out-dir", str(directory)]) == 0
    answer = json.loads(capsys.readouterr().out)
    assert answer["section"] == "emitted_graph"
    assert len(answer["variants"]) == 2
    for index, row in enumerate(answer["variants"], 1):
        path = directory / f"variant-{index:02d}.json"
        assert row.keys() == {"out", "values", "summary"}
        assert Path(row["out"]) == path
        variant = json.loads(path.read_text())
        assert variant["sections"]["driver"]["filters"][0]["gain"] == row["values"]["driver.filters[0].gain"]
        full = json.loads(path.with_suffix(".preview.json").read_text())
        assert row["summary"] == full["preview"]["summary"]
        assert row["summary"]["prediction_fingerprint"]
        assert full["preview"]["prediction"]["predicted_db"]


def test_a_topology_grid_ranks_its_forecast_corners_and_names_each_refused_one(emitted_preview, tmp_path, capsys):
    source, _, _, argv, args = emitted_preview
    Path(args.document).write_text(json.dumps(document(source.fingerprint, {
        "topology": {"fc_hz": 1600.0, "order": 4, "basis_artifacts": ["fc.json"]}})))
    assert tune.main([*argv, "--vary", "topology.fc_hz=1400,1600,2000", "--vary", "topology.order=2,4,8",
                                      "--out-dir", str(tmp_path / "corners")]) == 0
    answer = json.loads(capsys.readouterr().out)
    rows = answer["variants"]
    assert [(tuple(row["values"].values()), row.get("rank"), row.get("reason")) for row in rows] == [
        ((1600, 8), 1, None), ((2000, 8), 2, None), ((2000, 4), 3, None), ((1600, 4), 4, None),
        *(((1400, order), None, "below_declared_floor") for order in (2, 4, 8)),
        *(((fc, 2), None, "topology_slope_below_declared_requirement") for fc in (1600, 2000)),
    ]
    band = answer["parameters"]["rank_band_hz"]
    assert band == [800.0, 4000.0]
    moved = {}
    for row in rows[:4]:
        preview = json.loads(Path(row["out"]).with_suffix(".preview.json").read_text())["preview"]
        freqs, predicted = np.asarray(preview["prediction"]["freqs_hz"]), np.asarray(preview["prediction"]["predicted_db"])
        in_band = predicted[(freqs >= band[0]) & (freqs <= band[1])]
        assert row["flatness"]["rms_db"] == pytest.approx(np.sqrt(np.mean((in_band - np.median(in_band)) ** 2)))
        moved[tuple(row["values"].values())] = np.max(np.abs(predicted - preview["reconstruction"]["predicted_db"]))
    # The base's own corner forecasts the take itself; another corner or order moves the forecast.
    assert moved.pop((1600, 4)) < 1e-6 and min(moved.values()) > 1.0


@pytest.mark.parametrize("take,azimuth,read", [(None, 15.0, "old"), (None, 0.0, "old-off"), ("old", 0.0, "old"),
                                               ("old-off", 15.0, "old-off")])
def test_preview_resolves_an_exact_take_from_the_set(emitted_preview, capsys, take, azimuth, read):
    """A named take, else the default take: the last kept, on the design axis when one is."""
    _, _, doc, argv, args = emitted_preview
    root = Path(args.round)
    bundle = root / "bundle/b0"
    path = capture_record(root, "old")
    record = json.loads(path.read_text())
    extra = dict(record, take_id="old-off", position_deg=azimuth, wav_path="summed/summed_old-off.wav")
    extra_path = capture_record(root, "old-off")
    extra_path.write_text(json.dumps(extra))
    write_manifest(root, groups=[manifest_set([(str(path.relative_to(bundle)), record),
                                              (str(extra_path.relative_to(bundle)), extra)], set_id="old")])
    packet = round_evidence(round_inputs(root))
    for section in doc["sections"].values():
        section["packet_fingerprint"] = packet["packet_fingerprint"]
    Path(args.document).write_text(json.dumps(doc))
    status = tune.main([*argv, *(["--take", take] if take else [])])
    answer = json.loads(capsys.readouterr().out)
    assert status == 0, answer
    assert answer["summary"]["basis"]["capture_id"] == read
    assert (answer["subject"]["set_id"], answer["subject"]["take_ids"]) == ("old", [read])
