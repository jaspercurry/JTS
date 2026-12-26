# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import json
import math
import shutil
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from tests.crossover_v2_banked_round import bank_executor_take
from tests.crossover_v2_fixtures import FC_HZ
from tests.active_speaker.diagnosis.test_crossover_v2_feature_classifier import _bundle as feature_bundle, _resonant_ir, RESONANCE_HZ
from tests.run_manifest_fixture import write_bundle_manifest
from jasper.audio_measurement.stimulus import harmonic_windows
from jasper.cli import tune
from jasper.active_speaker.diagnosis.view_catalog import ARTIFACT_BY_VIEW
from jasper.cli._refusal import EXIT_REFUSED
from jasper.active_speaker.takes.bundle import mark_state
from jasper.active_speaker.rounds.bank import bank_round
from jasper.active_speaker.takes.round_inputs import round_inputs, view_path

from jasper.active_speaker.diagnosis import harmonics as he
from jasper.active_speaker.rounds.evidence.readers import DERIVED_VIEWS
from jasper.active_speaker.takes.round_inputs import HARMONICS_ARTIFACT
from jasper.active_speaker.rounds.evidence.document import build_crossover_evidence_packet
from jasper.active_speaker.plan.spec import branch_target_ids_for
from jasper.active_speaker.plan.stimuli import pilot_gains
from jasper.active_speaker.takes.index import measurement_documents, measurement_reader, record_path
from jasper.audio_measurement.stimulus.branch_program import build_branch_program
from jasper.audio_measurement.program_analysis.distortion import (
    DriveLevel, HarmonicReading, read_segment_distortion,
)
from jasper.audio_measurement.evidence_reasons import (
    REASON_HARMONIC_WINDOW_OUT_OF_RANGE, TAKE_CURVES_NOT_BANKED, EvidenceUnavailable, unavailable,
)
from jasper.audio_measurement.mic.household import resolve_setup_calibration
from jasper.audio_measurement.stimulus.program import (
    KIND_SWEEP,
    ExcitationProgram,
    RoleBand,
    build_level_probe_program,
    build_measure_program,
    build_verify_program,
    render_program_pcm,
)
from jasper.audio_measurement.stimulus.frequency_band import FrequencyBand
from jasper.audio_measurement.program_analysis.model import MeasurementPriors
from jasper.audio_measurement.program_analysis.dispatch import analyze_program_capture
from jasper.audio_measurement.stimulus.sweep import synchronized_sweep_metadata
from jasper.audio_measurement.mic.wired_capture import decode_wav_to_mono

ORDERS = (2, 3)
_ROLE_BANDS = (RoleBand("woofer", 0, FrequencyBand(150.0, 4000.0)), RoleBand("tweeter", 1, FrequencyBand(1600.0, 20000.0)))


def _beside(session: Path, name: str) -> Path:
    """See ADR-0346."""
    return view_path(round_inputs(session), name)


def _bundle_dir(tmp_path: Path) -> Path:
    """Nested under a bank root's ``bundle/`` so that ``view_path`` resolves beside the round, not to
    the caller's cwd (ADR-0346)."""
    return tmp_path / "bank" / "bundle" / "session"


def _bundle(tmp_path: Path, *, harmonics: dict[str, Any] | None = None) -> Path:
    session = _bundle_dir(tmp_path)
    round_dir = session / "evidence/v1/artifacts/crossover_v2/cap_TESTONLY"
    round_dir.mkdir(parents=True)
    (session / "info.json").write_text(json.dumps({
        "kind": "jts_active_speaker_commissioning_bundle",
        "session_id": "c2a1812b849e",
        "fingerprints": {"build_sha": "200d54578"},
    }))
    if harmonics is not None:
        _beside(session, HARMONICS_ARTIFACT).write_text(json.dumps(harmonics))
    return session


def _reading(
    role: str = "woofer",
    *,
    f1: float = 150.0,
    f2: float = 4000.0,
    offset_db: float = 0.0,
) -> HarmonicReading:
    meta = synchronized_sweep_metadata(
        f1=f1, f2=f2, duration_approx_s=1.0, sample_rate=48_000, amplitude_dbfs=-6.0
    )
    freqs = np.array([200.0, 400.0, 800.0, 1000.0, 1500.0, 2000.0])
    # H3 is NaN past f2/3, which on this sweep is 1333 Hz — the two top bins.
    h3 = np.array([-40.0, -45.0, -50.0, -52.0, np.nan, np.nan]) + offset_db
    return HarmonicReading(
        segment_id=f"{role}_sweep",
        role=role,
        orders=ORDERS,
        band_hz=(178.4, 2000.0),
        freqs_hz=freqs,
        fundamental_db=np.full(freqs.shape, -20.0),
        relative_db={
            2: np.array([-50.0, -55.0, -60.0, -58.0, -57.0, -56.0]) + offset_db,
            3: h3,
        },
        floor_relative_db={
            # H2's floor sits 2 dB under its reading at 200 Hz, far below it elsewhere.
            2: np.array([-52.0, -70.0, -75.0, -75.0, -75.0, -75.0]),
            3: np.array([-70.0, -70.0, -75.0, -75.0, np.nan, np.nan]),
        },
        thd_percent=np.array([1.0, 0.5, 0.3, 0.25, np.nan, np.nan]),
        drive=DriveLevel(
            stimulus_peak_dbfs=-6.0,
            effective_peak_dbfs=-26.0,
            capture_peak_dbfs=-14.75,
            capture_rms_dbfs=-25.96,
        ),
        sweep=meta,
        pre_guard_s=1.5,
        required_pre_guard_s=1.4,
        preceding_silence_s=1.8,
        smoothing_fraction=12,
    )


def _artifact(n_roles: int = 1) -> dict[str, Any]:
    roles = [{**he._role_block("woofer", [_reading(), _reading(offset_db=0.6)], ORDERS),
              "wav_sha256_12": "abcdef012345"}]
    if n_roles > 1:
        roles.append({**he._role_block("woofer", [_reading(), _reading(offset_db=0.2)], ORDERS),
                      "wav_sha256_12": "0123abcdef45"})
    return {
        "artifact_kind": he.HARMONICS_ARTIFACT_KIND,
        "schema": ARTIFACT_BY_VIEW["distortion"].schema,
        "orders": list(ORDERS),
        "captures": {"n_read": n_roles, "n_refused": 0, "read": [], "refused": []},
        "calibration": {"applied": False, "calibration_id": None, "curve_fingerprint": None},
        "roles": roles,
    }


def _program(branch: bool) -> ExcitationProgram:
    if branch:
        targets = branch_target_ids_for("front_rear", _ROLE_BANDS)
        return build_branch_program(build_verify_program(
            FC_HZ, gain_db=-14.0, downstream_gain_db=-20.0, sweep_band_hz=(150.0, 4000.0),
            leading_pilot_gains_db=pilot_gains(-14.0)), {target: channel for channel, target in enumerate(targets)})
    return build_measure_program({"woofer": -16.0, "tweeter": -26.0}, _ROLE_BANDS, downstream_gain_db=-20.0,
                                 leading_pilot_gains_db=pilot_gains(-16.0), leading_pilot_role="woofer",
                                 courtesy_prelude=False)


def bank_driver_take(root: Path, monkeypatch: pytest.MonkeyPatch, *, branch: bool = False) -> tuple[Path, dict[str, Any]]:
    """A per-driver take with a mild nonlinearity in its recording: its live bundle and record."""
    program = _program(branch)
    pcm = render_program_pcm(program).sum(axis=1) * 0.1
    signal = np.concatenate([np.zeros(24000), pcm + 0.5 * pcm ** 2 + 0.2 * pcm ** 3, np.zeros(24000)])
    signal += np.random.default_rng(8).normal(0, 1e-6, signal.size)
    record = bank_executor_take(root, monkeypatch, program=program, recording=(signal * (2 ** 31 - 1)).astype(np.int32),
                                raw_record={"graph_scope": "candidate_branches"} if branch else None)
    bundle, = {path.parent for path in (root / "sessions").glob("*/info.json")}
    return bundle, record


@pytest.fixture(scope="module")
def banked_takes(tmp_path_factory) -> dict[bool, tuple[Path, dict[str, Any]]]:
    with pytest.MonkeyPatch.context() as patch:
        return {branch: bank_driver_take(tmp_path_factory.mktemp("branch" if branch else "measure"), patch, branch=branch)
                for branch in (False, True)}


def _copied(banked: tuple[Path, dict[str, Any]], tmp_path: Path) -> tuple[Path, Path]:
    bundle = shutil.copytree(banked[0], tmp_path / "bundle")
    record, = (bundle / record_path(row) for row, _ in measurement_documents(bundle))
    return bundle, record


def _harmonics(session: Path) -> dict[str, Any]:
    return build_crossover_evidence_packet(session)[DERIVED_VIEWS]["harmonics"]


def test_a_round_with_no_reading_says_it_has_none(tmp_path):
    block = _harmonics(_bundle(tmp_path))

    assert (block["status"], block["reason"], block["n_roles"]) == ("unavailable", "source_absent", 0)


def test_a_banked_reading_carries_the_rows(tmp_path):
    block = _harmonics(_bundle(tmp_path, harmonics=_artifact()))

    assert block["status"] == "available"
    assert block["schema"] == ARTIFACT_BY_VIEW["distortion"].schema
    assert block["orders"] == [2, 3]
    assert block["n_roles"] == 1

    row = block["roles"][0]["rows"][0]
    assert row["hz"] == 200.0
    assert row["h2_below_fundamental_db"] is not None
    assert row["h3_below_fundamental_db"] is not None


def test_a_banked_artifact_with_no_role_block_refuses_rather_than_reading_empty(tmp_path):
    artifact = _artifact()
    artifact["roles"] = []

    block = _harmonics(_bundle(tmp_path, harmonics=artifact))
    assert (block["status"], block["reason"]) == ("unavailable", "field_null")


@pytest.mark.parametrize("banked", ["[]", '["a list"]', '"a string"', "7"])
def test_an_artifact_that_is_not_an_object_still_names_its_reason(tmp_path, banked):
    """The read succeeded, so it gives no reason; the block must still name one."""
    session = _bundle(tmp_path)
    _beside(session, HARMONICS_ARTIFACT).write_text(banked)

    block = _harmonics(session)

    assert (block["status"], block["reason"]) == ("unavailable", "field_null")


@pytest.mark.parametrize("orders", [[], None, ["2"], [True], "23"])
def test_an_artifact_naming_no_order_refuses_rather_than_publishing_undeclared(
    tmp_path, orders
):
    artifact = _artifact()
    artifact["orders"] = orders
    block = _harmonics(_bundle(tmp_path, harmonics=artifact))

    assert (block["status"], block["reason"]) == ("unavailable", "field_null")


def test_a_reading_past_an_orders_own_band_edge_is_null_not_a_number():
    """A number there would read as clean."""
    block = he._role_block("woofer", [_reading(), _reading(offset_db=0.4)], ORDERS)
    top = block["rows"][-1]

    assert top["hz"] == 2000.0
    assert top["h3_below_fundamental_db"] is None
    assert top["h3_floor_below_fundamental_db"] is None
    # Null too, not False: "no clean point" must not read as "clear of the floor".
    assert top["h3_floor_limited"] is None
    assert top["h2_below_fundamental_db"] is not None


def test_a_spread_over_fewer_than_two_repeats_is_absent_not_zero():
    """0.0 would say that the repeats agreed."""
    assert he._spread([]) is None
    assert he._spread([-50.0]) is None
    assert he._spread([float("nan"), -50.0]) is None
    assert he._spread([-50.0, -51.0]) == pytest.approx(0.7, abs=0.05)

    single = he._role_block("woofer", [_reading()], ORDERS)
    assert single["rows"][0]["h2_repeat_spread_db"] is None


def test_a_point_is_floor_limited_by_majority_vote_of_the_repeats():
    """One sweep's noise spike cannot flag a point the others read as clear."""
    block = he._role_block("woofer", [_reading(), _reading(offset_db=0.4)], ORDERS)
    rows = {row["hz"]: row for row in block["rows"]}

    # 200 Hz: H2 sits 2 dB above its floor, inside the 6 dB margin.
    assert rows[200.0]["h2_floor_limited"] is True
    # 400 Hz: 15 dB clear.
    assert rows[400.0]["h2_floor_limited"] is False


def test_the_worst_point_refuses_when_nothing_clears_the_floor():
    readings = [_reading(), _reading(offset_db=0.1)]
    for reading in readings:
        # Both readings: the flag is a majority vote.
        reading.floor_relative_db[2][:] = reading.relative_db[2] + 1.0
    block = he._role_block("woofer", readings, ORDERS)

    assert block["worst"]["h2"] is None
    assert block["floor_limited_fraction"]["h2"] == 1.0
    # H3 still reports, so the refusal is about H2's floor.
    assert block["worst"]["h3"] is not None


def test_two_captures_are_two_blocks_because_captures_are_poses(tmp_path):
    blocks = _harmonics(_bundle(tmp_path, harmonics=_artifact(n_roles=2)))["roles"]

    assert len(blocks) == 2
    assert {block["role"] for block in blocks} == {"woofer"}
    assert len({block["wav_sha256_12"] for block in blocks}) == 2


def test_a_null_reading_never_reaches_json_as_a_number():
    assert he._nullable(float("nan")) is None
    assert he._nullable(float("inf")) is None
    assert he._nullable(-46.24) == -46.2
    assert he._nullable(0.27449, 3) == 0.274


def test_a_median_over_nothing_is_nan_not_zero():
    """A zero would be a reading; NaN becomes null."""
    assert math.isnan(he._median([]))
    assert math.isnan(he._median([float("nan")]))
    assert he._median([-50.0, -52.0, -54.0]) == -52.0


def test_the_orders_the_product_publishes_are_not_the_kernels_ceiling():
    """A kernel that learned a 4th order must not widen a banked schema."""

    assert he.HARMONIC_ORDERS == (2, 3)
    assert he.HARMONIC_ORDERS is not harmonic_windows.DEFAULT_HARMONIC_ORDERS


@pytest.mark.parametrize("branch", [False, True], ids=["measure", "branch"])
def test_a_driver_take_banks_the_reading_a_decode_of_its_recording_reads(banked_takes, tmp_path, capsys, branch):
    """The view then serves them with every recording gone."""
    live, document = banked_takes[branch]
    program = ExcitationProgram.from_dict(document["program"])
    (row, _), = measurement_documents(live)
    samples, rate = decode_wav_to_mono(measurement_reader(live)(record_path(row))[1]())
    curve = resolve_setup_calibration(document["capture_setup"], device=document["capture_device"],
                                      root=live.parent.parent / "calibration").curve
    analysis = analyze_program_capture(program, samples, rate, priors=MeasurementPriors(crossover_fc_hz=FC_HZ))
    anchors = {location.segment_id: location.scheduled_start for location in analysis.locations}
    readings: dict[str, list[HarmonicReading]] = {}
    for segment in program.stimulus_segments():
        if segment.kind == KIND_SWEEP:
            readings.setdefault(str(segment.role), []).append(read_segment_distortion(
                program, samples, segment.segment_id, anchors[segment.segment_id], orders=ORDERS,
                calibration=curve, epsilon=analysis.drift.epsilon_ppm / 1e6))
    banked = document["analysis"]["distortion"]
    assert banked == {"orders": list(ORDERS), "roles": [he._role_block(role, readings[role], ORDERS) for role in sorted(readings)]}

    bundle, _ = _copied(banked_takes[branch], tmp_path)
    for recording in bundle.rglob("*.wav"):
        recording.unlink()
    assert tune.main(["view", "distortion", "--round", str(bundle), "--out", str(tmp_path / "harmonics.json")]) == 0
    answer = json.loads(capsys.readouterr().out)
    artifact = json.loads((tmp_path / "harmonics.json").read_text())
    label = {"status": "program_declared"} if branch else {
        "status": "recorded_session_volume", "session_volume_readback": "unrecorded"}
    assert artifact["roles"] == [{**block, "wav_sha256_12": document["wav_sha256"][:12], "drive": {**block["drive"], **label}}
                                 for block in banked["roles"]]
    assert artifact["calibration"] == document["capture_calibration"]
    assert (answer["captures_read"], answer["captures_refused"]) == (1, 0)
    assert answer["parameters"]["calibration_id"] == document["capture_calibration"]["calibration_id"]


@pytest.mark.parametrize("program", [
    build_verify_program(FC_HZ, sweep_s=0.5),
    build_level_probe_program(_ROLE_BANDS[0], (-40.0, -34.0), sweep_band_hz=(150.0, 4000.0), gap_s=0.5,
                              downstream_gain_db=-20.0, channels=2),
], ids=["summed", "level_probe"])
def test_a_take_with_no_per_driver_sweep_or_a_level_probe_banks_no_reading(program):
    """See ADR-0394."""
    assert he.distortion_evidence(program, None, np.zeros(8), None) is None


def test_a_take_without_a_reading_is_refused_by_its_reason_beside_the_takes_that_read(banked_takes, tmp_path):
    """A take whose program banks no reading is passed over, not refused."""
    bundle, record = _copied(banked_takes[False], tmp_path)
    document = json.loads(record.read_text())
    analysis = document["analysis"]
    failed = {key: value for key, value in document.items() if key not in {"analysis", "curves"}}
    for name, take in (("take-failed", {**failed, "analysis_error": {"code": "internal_error", "error_type": "ValueError"}}),
                       ("take-gap", {**document, "analysis": {**analysis, "distortion": unavailable(REASON_HARMONIC_WINDOW_OUT_OF_RANGE)}}),
                       ("take-probe", {**document, "analysis": {**analysis, "distortion": None}})):
        record.with_name(f"{name}.json").write_text(json.dumps({**take, "take_id": name}))

    captures = he.read_round_harmonics(bundle)["captures"]

    assert [take["take_id"] for take in captures["read"]] == [document["take_id"]]
    assert [(take["take_id"], take["reason"]) for take in captures["refused"]] == [
        ("take-failed", TAKE_CURVES_NOT_BANKED), ("take-gap", REASON_HARMONIC_WINDOW_OUT_OF_RANGE)]


def test_a_round_whose_takes_all_refuse_for_different_reasons_holds_no_take_the_view_can_read(banked_takes, tmp_path):
    """See ADR-0404."""
    bundle, record = _copied(banked_takes[False], tmp_path)
    document = json.loads(record.read_text())
    failed = {key: value for key, value in document.items() if key not in {"analysis", "curves"}}
    record.write_text(json.dumps({**failed, "analysis_error": {"code": "internal_error", "error_type": "ValueError"}}))
    record.with_name("take-gap.json").write_text(json.dumps({
        **document, "take_id": "take-gap",
        "analysis": {**document["analysis"], "distortion": unavailable(REASON_HARMONIC_WINDOW_OUT_OF_RANGE)}}))

    with pytest.raises(EvidenceUnavailable) as refused:
        he.read_round_harmonics(bundle)

    assert refused.value.reason == "no_admissible_captures"


def test_a_take_banked_before_its_reading_refuses_the_view_by_that_field(banked_takes, tmp_path, capsys):
    bundle, record = _copied(banked_takes[False], tmp_path)
    document = json.loads(record.read_text())
    del document["analysis"]["distortion"]
    record.write_text(json.dumps(document))

    assert tune.main(["view", "distortion", "--round", str(bundle), "--out", str(tmp_path / "harmonics.json")]) == EXIT_REFUSED
    answer = json.loads(capsys.readouterr().out)
    assert (answer["code"], answer["evidence"]["field"]) == (TAKE_CURVES_NOT_BANKED, "analysis.distortion")


@pytest.mark.parametrize("provenance,drive", [
    ({}, {"status": "recorded_session_volume", "session_volume_readback": "unrecorded"}),
    ({"main_volume_db": -20.0}, {"status": "recorded_session_volume", "session_volume_readback": "matched"}),
    ({"main_volume_db": -14.0}, {"status": "unknown", "effective_peak_dbfs": None,
                                 "reason": "session_volume_readback_mismatch", "session_volume_readback": "mismatched"}),
    ({"session_volume_db": None}, {"status": "unknown", "effective_peak_dbfs": None, "reason": "session_volume_unrecorded"}),
])
def test_a_measure_takes_drive_rests_on_its_recorded_volume_checked_by_the_readback(banked_takes, tmp_path, provenance, drive):
    """The id does not prove a recorded session volume (#5012)."""
    bundle, record = _copied(banked_takes[False], tmp_path)
    document = json.loads(record.read_text())
    document["provenance"].update(provenance)
    record.write_text(json.dumps(document))

    blocks = he.read_round_harmonics(bundle)["roles"]

    assert [block["drive"] for block in blocks] == [{**banked["drive"], **drive}
                                                    for banked in document["analysis"]["distortion"]["roles"]]


def test_instruments_read_a_fresh_bank_in_either_order(tmp_path, capsys, monkeypatch):
    """A view is a function of the takes (ADR-0346): the round's evidence and fingerprint stay put."""
    session, record = bank_driver_take(tmp_path, monkeypatch)
    positions = next(session.rglob("positions"))
    feature, feature_positions = feature_bundle(tmp_path / "feature", _resonant_ir(3.0), phases=("lateral",),
                                                position_deg=15)
    shutil.copytree(feature / "impulses", session / "impulses", dirs_exist_ok=True)
    for take in feature_positions.glob("*.json"):
        shutil.copyfile(take, positions / take.name)
    write_bundle_manifest(session, selected={take.stem for take in feature_positions.glob("*.json")})
    mark_state(session, "closed")
    bank = bank_round(session, campaign_root=tmp_path / "bank")
    shutil.rmtree(session)
    inputs = round_inputs(bank.path)

    def evidence() -> tuple[dict[Path, bytes], dict[str, Any]]:
        files = {p.relative_to(inputs.session_dir): p.read_bytes()
                 for p in inputs.session_dir.rglob("*") if p.is_file()}
        return files, build_crossover_evidence_packet(inputs.session_dir, round_context=inputs)

    before, packet = evidence()
    for first in ("distortion", "classify-features"):
        out = {}
        for command in (first, "classify-features" if first == "distortion" else "distortion"):
            flags = ["--at", str(RESONANCE_HZ)] if command == "classify-features" else []
            assert tune.main(["view", command, "--round", str(bank.path), *flags]) == 0
            answer = json.loads(capsys.readouterr().out)
            assert answer["view"] == command
            out[command] = Path(answer["out"])
        after, cited = evidence()
        assert {path.parent for path in out.values()} == {bank.path}
        assert after == before
        assert cited["packet_fingerprint"] == packet["packet_fingerprint"]
    harmonic = json.loads(out["distortion"].read_text())
    feature_result = json.loads(out["classify-features"].read_text())
    views = cited[DERIVED_VIEWS]
    assert views["harmonics"]["n_roles"] == len(harmonic["roles"])
    assert views["feature_classification"]["n_rows_banked"] == len(feature_result["rows"])
    assert harmonic["captures"]["n_read"] == 1
    assert harmonic["calibration"] == record["capture_calibration"]
    assert {row["role"] for row in harmonic["roles"]} == {"woofer", "tweeter"}
    assert feature_result["measurement"]["n_captures"] == 1
