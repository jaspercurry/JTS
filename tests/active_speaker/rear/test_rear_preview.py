# SPDX-FileCopyrightText: 2026 Jasper Curry
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from jasper.camilla import audition_claim
from jasper.active_speaker.graph.branch_chain import camilla_filter_response, rear_stage_response
from jasper.active_speaker.tune.bank import BankedCandidate
from jasper.active_speaker.rear import preview as rear_preview
from jasper.active_speaker.takes.pose_curve import lateral_pose_curve
from jasper.active_speaker.rounds.prescription.judge import read_prescription_document
from jasper.active_speaker.rear.views import pair_takes
from jasper.active_speaker.room.selection import purpose_take_records
from jasper.active_speaker.takes.round_inputs import read_run_manifest, round_inputs
from jasper.active_speaker.graph.rear_stage import MAX_CHAIN_BOOST_DB, rear_operating_facts
from jasper.active_speaker.rear.compare import rear_compare_level
from jasper.audio_measurement.response import seat_figures as figures
from jasper.audio_measurement.response.magnitude import band_levels_from_magnitude, smooth_fractional_octave
from jasper.audio_measurement.response.band_ladders import LATE_ENERGY_BAND_HZ, LEVEL_BANDS_HZ
from jasper.audio_measurement.evidence_reasons import REASON_COVERAGE_SHORT, REASON_GAP_NOT_CONFIDENT
from jasper.active_speaker.rear.pair_evidence import confident_arrival_gap_s, gradient_residual_db
from jasper.audio_measurement.response.series_stats import magnitude_db
from jasper.cli import tune, tune_document
from jasper.cli._refusal import EXIT_UNREADABLE
from tests.active_speaker.tune.test_active_speaker_measured_crossover_candidate import _candidate
from tests.active_speaker_fixtures import _active_topology, full_band_rear_document, rear_recipe_document
from tests.active_speaker.rounds.test_prescription_document import document
from tests.active_speaker.graph.test_rear_output_foundation import _rear_document, _rear_pair
from tests.active_speaker.rear.test_round_views_rear import (
    _PAIR_GAP_MS, _PAIR_LEVEL_GAP_DB,
    banked_candidates, packet_of, pair_round, pair_solos, pair_take_blocks, rear_round,
)

__all__ = ["banked_candidates"]


@pytest.fixture(autouse=True)
def cardioid_box(monkeypatch):
    """The declared layout a rear preview compiles its stage at: one mono
    cabinet of front woofer 0, tweeter 1 and rear woofer 2, and its applied
    tune, the base a preview composes its document on when it names none."""
    preset, topology = _rear_pair("mono")
    monkeypatch.setattr(tune_document, "load_output_topology", lambda: topology)
    saved = BankedCandidate(_candidate(preset=preset, rear_calibration=_rear_document()), "", "", Path())
    monkeypatch.setattr(tune_document, "unnamed_base", lambda: (saved, None))


def _preview(tmp_path, capsys, sections, root=None, extra=()):
    path = tmp_path / "document.json"
    path.write_text(json.dumps(document(None, sections)))
    status = tune.main([
        "check", str(path), "--preview", *(["--round", str(root)] if root else []), *extra,
    ])
    answer = json.loads(capsys.readouterr().out)
    assert (status == 0) == ("status" not in answer)
    assert not {"ok", "error"} & answer.keys()
    if answer.get("code") == "evidence_unreadable":
        assert status == EXIT_UNREADABLE
    # One preview's whole body is its file; a grid's are its variants' files.
    return {**json.loads(Path(answer["out"]).read_text()), **answer} if answer.get("out") else answer


def test_grid_writes_complete_documents_and_full_previews(tmp_path, capsys):
    root = pair_round(tmp_path)
    section = rear_recipe_document()
    paths = [f"rear_calibration.rear.{branch}.gain_db" for branch in ("bass", "cancellation")]
    delay = "rear_calibration.rear.cancellation.delay_ms"
    directory = tmp_path / "proposals"
    answer = _preview(tmp_path, capsys, {"rear_calibration": section}, root, (
        "--vary", f"{','.join(paths)}=-2,-1", "--vary", f"{delay}=0,1", "--out-dir", str(directory)))
    assert (answer["section"], answer["adopted"], answer["banked"]) == ("rear_calibration", False, False)
    assert answer["parameters"]["axes"] == [{"paths": paths, "values": [-2, -1]}, {"paths": [delay], "values": [0, 1]}]
    assert len(answer["variants"]) == 4 and len(list(directory.iterdir())) == 8
    for index, row in enumerate(answer["variants"], 1):
        path = Path(row["out"])
        assert path == directory / f"variant-{index:02d}.json"
        variant = read_prescription_document(json.loads(path.read_text()))
        assert variant["sections"]["rear_calibration"]["basis"] == section["basis"]
        assert variant["rationale"] == document(None)["rationale"]
        assert set(row["values"]) == {*paths, delay}
        for branch, axis_path in zip(("bass", "cancellation"), paths):
            assert variant["sections"]["rear_calibration"]["rear"][branch]["gain_db"] == row["values"][axis_path]
        full = json.loads(path.with_suffix(".preview.json").read_text())
        single = _preview(tmp_path, capsys, variant["sections"], root)
        assert full == {key: single[key] for key in full}
        assert row["program_charge_db"] == full["program_charge_db"]
        for key, position in row["positions"].items():
            source = full["preview"]["positions"][key]
            assert set(position["bands"]) == {"30-60", "60-100", "90-350", "200-300", "350-700", "700-1500", "1500-5000"}
            assert position["trough_fill_db"] == source["trough_fill_db"]
            assert position["gradient_residual_db"] == source["gradient_residual"]["db"]
            for metric in ("early_late_change_db", "arrival_shift_ms"):
                assert position[metric] == source["late_energy"][metric]
            for band in source["bands"]:
                low, high = band["band_hz"]
                assert position["bands"][f"{low:g}-{high:g}"] == band["change_db"]
                if band["reason"] == REASON_COVERAGE_SHORT:
                    assert position["bands"][f"{low:g}-{high:g}"] is None


def test_grid_continues_after_a_refused_variant_without_writing_it(tmp_path, capsys):
    section = rear_recipe_document()
    section["rear"]["bass"]["filters"] = [{"type": "Biquad", "parameters": {
        "type": "Peaking", "freq": 120, "q": 1, "gain": 3}}]
    directory = tmp_path / "proposals"
    path = "rear_calibration.rear.bass.filters[0].parameters.gain"
    answer = _preview(tmp_path, capsys, {"rear_calibration": section}, pair_round(tmp_path), (
        "--vary", f"{path}=3,{MAX_CHAIN_BOOST_DB + 1},4", "--out-dir", str(directory)))
    rows = answer["variants"]
    assert len(rows) == 3 and sum("reason" in row for row in rows) == 1
    assert (rows[1]["out"], rows[1]["reason"]) == (None, "rear_calibration_invalid")
    assert rows[1]["values"] == {path: MAX_CHAIN_BOOST_DB + 1}
    assert {path.name for path in directory.iterdir()} == {
        f"variant-{index:02d}{suffix}" for index in (1, 3) for suffix in (".json", ".preview.json")}
    assert all(row["positions"] for row in (rows[0], rows[2]))


def test_bad_grid_path_refuses_the_call_without_writing(tmp_path, capsys):
    directory = tmp_path / "proposals"
    answer = _preview(tmp_path, capsys, {"rear_calibration": rear_recipe_document()}, extra=(
        "--vary", "rear_calibration.rear_muted=true,false", "--vary", "rear_calibration.missing=1,2",
        "--out-dir", str(directory)))
    assert (answer["status"], answer["code"], answer["evidence"]["section"]) == ("refused", "prescription_malformed", "rear_calibration")
    assert not directory.exists()


@pytest.mark.parametrize("extra", [["--preview"], ["--out-dir", "proposals"]])
def test_grid_requires_preview_and_out_dir(extra):
    with pytest.raises(SystemExit) as caught:
        tune.main(["check", "seed.json", "--vary", "room.gain=1,2", *extra])
    assert caught.value.code == 2


@pytest.mark.parametrize("sections", [[], [{"freq": 100.0, "q": 0.7071}, {"freq": 338.0, "q": 0.7071}]])
def test_muted_document_is_exactly_zero(tmp_path, capsys, banked_candidates, sections):
    root = pair_round(tmp_path, behind_gap_ms=-0.5)
    pair = packet_of(root)[0]["rear"][0]["pair"]
    section = rear_recipe_document(rear_muted=True, direct_allpass=sections)
    section["rear"]["cancellation"]["filters"] = []
    answer = _preview(tmp_path, capsys, {"rear_calibration": section}, root)
    assert (answer["section"], answer["adopted"], answer["banked"]) == ("rear_calibration", False, False)
    assert answer["sections"] == ["rear_calibration"]
    preview = answer["preview"]
    assert preview["stage"]["pair_candidate_id"] == pair["candidate_id"]
    assert sorted(row["repeats"] for row in preview["positions"].values()) == [1, 1, 1, 2]
    assert any(key.startswith("behind_") and row["pose_kind"] == "behind"
               for key, row in preview["positions"].items())
    for key, row in preview["positions"].items():
        assert row["trough_fill_db"] in (0, None)
        assert row["figures"]["muted"] == row["figures"]["predicted"]
        assert row["figures_band_hz"] == row["band_hz"]
        assert row["reason"] == pair["positions"][key]["reason"]
        assert row["curve"]["change_db"] == [0] * len(row["curve"]["freqs_hz"])
        assert [row["late_energy"][key] for key in (
            "early_late_change_db", "band_energy_change_db", "arrival_shift_ms",
        )] == [0, 0, 0]
        for band in row["bands"]:
            if band["reason"]:
                assert band["reason"] == REASON_COVERAGE_SHORT
                assert (band["change_db"], band["muted_db"], band["predicted_db"]) == (None, None, None)
            else:
                assert band["change_db"] == 0
                assert band["muted_db"] == band["predicted_db"]


@pytest.mark.parametrize("boost_db", [0.0, 4.0])
def test_prediction_uses_the_pair_spectra_for_bands_and_own_peak_energy(tmp_path, capsys, monkeypatch, boost_db):
    root = pair_round(tmp_path)
    # A room notch both woofers see, so the front-only reference has a dip to fill.
    room = [{"type": "Biquad", "parameters": {"type": "Peaking", "freq": 190.0, "q": 3.0, "gain": -12.0}}]
    unnotched = rear_preview.pair_takes

    def notched(session_dir, records):
        return [replace(take, front=take.front * (notch := camilla_filter_response(room, take.freqs_hz)),
                        rear=take.rear * notch) for take in unnotched(session_dir, records)]

    monkeypatch.setattr(rear_preview, "pair_takes", notched)
    # The cancellation branch carries the direct path's all-pass twin and the pair's level gap, so the
    # inverted rear nulls the front where the arrival gap is half a period.
    twin = {"freq": 150.0, "q": 0.7071}
    section = rear_recipe_document(direct_allpass=[twin])
    section["rear"]["bass"]["muted"] = True
    section["rear"]["cancellation"].update(gain_db=0.0, delay_ms=0.0)
    section["rear"]["cancellation"]["filters"] = [
        {"type": "Biquad", "parameters": {"type": "Allpass", **twin}}, {"type": "Biquad", "parameters": {"type": "Lowshelf", "freq": 16000.0, "q": 0.7071, "gain": -_PAIR_LEVEL_GAP_DB}}]
    if boost_db:
        section["rear"]["cancellation"]["filters"].append({"type": "Biquad", "parameters": {
            "type": "Lowshelf", "freq": 100.0, "q": 0.7, "gain": boost_db}})
    preview = _preview(tmp_path, capsys, {"rear_calibration": section}, root)["preview"]
    assert set(preview["stage"]) == {*rear_operating_facts(section), "round_id", "pair_candidate_id"}
    session = round_inputs(root).session_dir
    takes = notched(session, (record for _, record in purpose_take_records(session, purpose="rear")))
    for take in takes:
        row = preview["positions"][take.pose_key]
        rear, front = rear_stage_response(section, take.freqs_hz)
        predicted = take.front * front + take.rear * rear
        null = np.argmin(np.abs(take.freqs_hz - 1 / (2 * _PAIR_GAP_MS / 1000)))
        if not boost_db:
            assert magnitude_db(predicted)[null] < -40
        sampled = lateral_pose_curve(SimpleNamespace(
            role="summed", freqs_hz=take.freqs_hz, complex_tf=predicted,
            validity_floor_hz=None, gating=None, late_energy=None, repeat_responses=()), take.coverage_hz)
        display_db = smooth_fractional_octave(
            sampled.freqs_hz, sampled.magnitude_db, fraction=figures.FIGURE_FRACTION)
        reference = lateral_pose_curve(SimpleNamespace(
            role="woofer", freqs_hz=take.freqs_hz, complex_tf=take.front * front,
            validity_floor_hz=None, gating=None, late_energy=None, repeat_responses=()), take.coverage_hz)
        change = display_db - smooth_fractional_octave(
            reference.freqs_hz, reference.magnitude_db, fraction=figures.FIGURE_FRACTION)
        display = (sampled.freqs_hz >= row["coverage_hz"][0]) & (sampled.freqs_hz <= min(row["coverage_hz"][1], 5000.0))
        assert row["curve"]["freqs_hz"] == [round(float(hz), 3) for hz in sampled.freqs_hz[display]]
        assert row["curve"]["change_db"] == pytest.approx(change[display], abs=0.0005)
        dip = row["figures"]["muted"]["dip"]
        assert dip is not None
        assert row["trough_fill_db"] == pytest.approx(
            change[np.argmin(abs(sampled.freqs_hz - dip["hz"]))], abs=0.0005)
        assert row["trough_fill_db"] == row["curve"]["change_db"][row["curve"]["freqs_hz"].index(dip["hz"])]
        keep = (take.freqs_hz >= row["coverage_hz"][0]) & (take.freqs_hz <= row["coverage_hz"][1])
        expected_gradient = gradient_residual_db(
            take.freqs_hz[keep], rear[keep] / front[keep],
            confident_arrival_gap_s(row["arrival_gap"]), row["band_hz"])
        assert row["gradient_residual"]["db"] == pytest.approx(expected_gradient, abs=0.001)
        assert row["gradient_residual"]["reason"] == ""
        for band in row["bands"]:
            if not band["reason"]:
                level, = band_levels_from_magnitude(sampled.freqs_hz, display_db, [band["band_hz"]])
                assert band["predicted_db"] == pytest.approx(level, abs=0.0005)
                assert band["change_db"] == pytest.approx(band["predicted_db"] - band["muted_db"], abs=0.0015)  # three 3-dp roundings
        muted, predicted_energy = [figures.impulse_energy_figures(
            figures.band_limited_impulse(take.freqs_hz, tf, LATE_ENERGY_BAND_HZ),
            sample_rate_hz=take.sample_rate_hz,
        ) for tf in (take.front * front, predicted)]
        for output, source in (("early_late_change_db", "early_late_db"),
                               ("arrival_shift_ms", "centroid_ms"), ("band_energy_change_db", "energy_db")):
            assert row["late_energy"][output] == pytest.approx(predicted_energy[source] - muted[source], abs=0.0005)
            for side, energy in (("muted", muted), ("predicted", predicted_energy)):
                assert row["late_energy"][side][source] == pytest.approx(energy[source], abs=0.0005)


@pytest.mark.parametrize("case,code", [
    ("both", "prescription_malformed"), ("no_round", "evidence_unreadable"),
    ("summed", "rear_preview_needs_pair_round"), ("invalid", "rear_calibration_invalid"),
    ("no_rear_output", "rear_calibration_topology_unsupported"),
])
def test_preview_refusals(tmp_path, capsys, monkeypatch, case, code):
    section = rear_recipe_document()
    sections = {"rear_calibration": section}
    if case == "both":
        sections["room"] = {}
    if case == "invalid":
        section["sample_rate_hz"] = 44100
    if case == "no_rear_output":
        monkeypatch.setattr(tune_document, "load_output_topology",
                            lambda: _active_topology("mono", "active_2_way"))
    root = None if case in ("both", "no_round") else (
        rear_round(tmp_path) if case == "summed" else pair_round(tmp_path))
    answer = _preview(tmp_path, capsys, sections, root)
    assert (answer["code"], answer["evidence"]["section"]) == (code, "rear_calibration")


@pytest.mark.parametrize("layout,cabinets", [("mono", ((0, 2, 1),)), ("stereo", ((0, 4, 1), (2, 5, 3)))])
def test_the_preview_compiles_the_stage_at_every_declared_cabinet(tmp_path, capsys, monkeypatch, layout, cabinets):
    """Each side's stage lands on its declared rear output, with the direct all-pass on
    its declared front woofer and tweeter; the recipe's rear outputs play (ADR-0481)."""
    monkeypatch.setattr(tune_document, "load_output_topology", lambda: _rear_pair(layout)[1])
    section = rear_recipe_document(direct_allpass=[{"freq": 100.0, "q": 0.7071}])
    stage = _preview(tmp_path, capsys, {"rear_calibration": section}, pair_round(tmp_path))["compiled_stage"]
    direct = [step["channels"] for step in stage["pipeline"]
              if step.get("type") == "Filter" and "direct_allpass" in step["names"][0]]
    assert direct == [[front, tweeter] for front, _, tweeter in cabinets]
    for _, rear, _ in cabinets:
        assert stage["filters"][f"rear_out{rear}_output_gain"]["parameters"]["mute"] is False


@pytest.mark.parametrize("rear_muted", [True, False])
def test_the_preview_answers_the_program_charge_judge_answers(tmp_path, capsys, rear_muted):
    """The one charge (ADR-0385): the document composed on its base, as ``judge`` composes it."""
    root = pair_round(tmp_path)
    document = full_band_rear_document({}, {"gain_db": -0.84, "inverted": True, "delay_ms": 1.14})
    preview = _preview(tmp_path, capsys, {"rear_calibration": {**document, "rear_muted": rear_muted}}, root)
    assert tune.main(["check", str(tmp_path / "document.json"), "--round", str(root)]) == 0
    assert preview["program_charge_db"] == json.loads(capsys.readouterr().out)["program_charge_db"]
    # A muted rear stage is charged as if it plays (ADR-0483).
    assert preview["program_charge_db"] > 0


def test_pair_takes_share_a_window_and_remove_each_clock_shift(tmp_path):
    solos = pair_solos()
    shifts = {role: index * 0.75 for index, role in enumerate(solos)}
    take, = pair_takes(tmp_path, [{}, pair_take_blocks(
        tmp_path, "t", {role: np.pad(solo, (48, 0)) for role, solo in solos.items()},
        origin_index=288, clock_shifts=shifts)])
    assert take.freqs_hz == pytest.approx(np.fft.rfftfreq(figures.IMPULSE_FFT_SIZE, 1 / 48000))
    for role, actual in zip(take.impulses, (take.front, take.rear), strict=True):
        assert take.impulses[role] == pytest.approx(solos[role], abs=1e-7)
        expected = np.fft.rfft(solos[role], n=figures.IMPULSE_FFT_SIZE) * np.exp(
            2j * np.pi * take.freqs_hz * shifts[role] / 48000)
        assert actual == pytest.approx(expected, abs=1e-5)


def test_short_coverage_discloses_missing_acoustics(tmp_path, capsys):
    root = pair_round(tmp_path, swept_hz=(20.0, 20.1))
    preview = _preview(tmp_path, capsys, {"rear_calibration": rear_recipe_document()}, root)["preview"]
    for row in preview["positions"].values():
        assert row["figures"]["predicted"]["reason"] == REASON_COVERAGE_SHORT
        assert row["late_energy"]["reason"] == REASON_COVERAGE_SHORT
        assert row["late_energy"]["early_late_change_db"] is None
        assert row["curve"] == {"freqs_hz": [], "change_db": []}


@pytest.mark.parametrize("declared,expected", [(None, None), ([80.0, 400.0], [80.0, 350.0]),
                                               ([400.0, 500.0], None)])
def test_figures_band_and_gradient_reason_are_independent(tmp_path, capsys, monkeypatch, declared, expected):
    root = pair_round(tmp_path)
    section = rear_recipe_document()
    section["rear"]["cancellation"]["filters"] = [
        {"type": "BiquadCombo", "parameters": {"type": kind, "freq": hz, "order": 2}}
        for kind, hz in zip(("ButterworthHighpass", "ButterworthLowpass"), declared or ())
    ]
    monkeypatch.setattr(rear_preview.pair_evidence, "confident_arrival_gap_s", lambda gap: None)
    preview = _preview(tmp_path, capsys, {"rear_calibration": section}, root)["preview"]
    for row in preview["positions"].values():
        assert row["figures_band_hz"] == (row["band_hz"] if declared is None else expected)
        assert row["reason"] == ""
        assert row["gradient_residual"] == {"db": None, "reason": REASON_GAP_NOT_CONFIDENT}
        assert "gradient_residual_db" not in row
        assert row["figures"]["predicted"]["reason"] == ("" if row["figures_band_hz"] else REASON_COVERAGE_SHORT)


def test_repeats_use_mean_magnitudes_and_median_per_take_energy(tmp_path, capsys, monkeypatch):
    root = pair_round(tmp_path)
    session = round_inputs(root).session_dir
    original = pair_takes(session, (record for _, record in purpose_take_records(session, purpose="rear")))[0]
    takes = [replace(original, front=sign * original.front, rear=sign * gain * original.rear)
             for sign, gain in ((1, 0.2), (-1, 1), (1, 4))]
    section = rear_recipe_document()
    section["rear"]["bass"]["muted"] = True
    singles = []
    for take in takes:
        monkeypatch.setattr(rear_preview, "pair_takes", lambda session_dir, records, take=take: [take])
        singles.append(_preview(tmp_path, capsys, {"rear_calibration": section}, root)["preview"]["positions"][take.pose_key])
    monkeypatch.setattr(rear_preview, "pair_takes", lambda session_dir, records: takes)
    row = _preview(tmp_path, capsys, {"rear_calibration": section}, root)["preview"]["positions"][original.pose_key]
    assert row["repeats"] == 3
    for key in ("early_late_change_db", "band_energy_change_db", "arrival_shift_ms"):
        values = [single["late_energy"][key] for single in singles]
        assert row["late_energy"][key] == pytest.approx(np.median(values), abs=0.001)
        assert abs(np.mean(values) - np.median(values)) > 0.01
    rear, front = rear_stage_response(section, original.freqs_hz)
    curves = [lateral_pose_curve(SimpleNamespace(
        role="summed", freqs_hz=take.freqs_hz, complex_tf=take.front * front + take.rear * rear,
        validity_floor_hz=None, gating=None, late_energy=None, repeat_responses=()), take.coverage_hz) for take in takes]
    freqs = curves[0].freqs_hz
    mean_db = np.mean([curve.magnitude_db for curve in curves], axis=0)
    sampled_front = lateral_pose_curve(SimpleNamespace(
        role="woofer", freqs_hz=original.freqs_hz, complex_tf=original.front * front,
        validity_floor_hz=None, gating=None, late_energy=None, repeat_responses=()), original.coverage_hz)
    expected = figures.position_figures(
        freqs, mean_db, reference_db=figures.reference_curve_db(freqs, sampled_front.magnitude_db),
        band_hz=row["figures_band_hz"], coverage_hz=row["coverage_hz"])
    assert row["figures"]["predicted"]["ripple_db"] == pytest.approx(expected["ripple_db"], abs=0.0005)
    levels = band_levels_from_magnitude(freqs, smooth_fractional_octave(
        freqs, mean_db, fraction=figures.FIGURE_FRACTION), LEVEL_BANDS_HZ)
    for band, level in zip(row["bands"], levels):
        if not band["reason"]:
            assert band["predicted_db"] == pytest.approx(level, abs=0.0005)


@pytest.mark.parametrize("pose,key", [("bearing", "az+0.00_el+0.00_d+1.00"),
                                     ("bearing", "az+90.00_el+0.00_d+1.00"),
                                     ("behind", "behind_az+0.00_el+0.00_d+0.10"),
                                     ("seat", "az+0.00_el+0.00_d+1.00")])
def test_compare_delta_is_broadband(pose, key):
    preview = {"positions": {key: {
        "pose_kind": pose, "curve": {"freqs_hz": [40, 350], "change_db": [3, 3]}}}}
    delta = rear_preview.rear_compare_delta_db(preview)
    if pose != "bearing" or "90.00" in key:
        assert delta is None
    else:
        grid = np.geomspace(40, 16000, 1024, endpoint=False)
        expected = 10 * np.log10(np.mean(10 ** (np.where(grid <= 350, 3, 0) / 10)))
        assert delta == pytest.approx(expected, abs=0.01)


@pytest.fixture
def compare_evidence(tmp_path, monkeypatch):
    from jasper.active_speaker.tune import applied as tune_applied
    from jasper.active_speaker.rear import compare as rear_compare
    from jasper.active_speaker import state_paths
    from jasper.active_speaker.rear import pair_round as readers

    root = pair_round(tmp_path)
    runtime = tmp_path / "run"
    runtime.mkdir()
    monkeypatch.setenv(audition_claim.AUDITION_STATE_ENV, str(runtime / "audition.json"))
    at = "2026-09-20T12:00:00Z"
    (root / "provenance.json").write_text(json.dumps({"banked_at_utc": at}))
    section = full_band_rear_document({"inverted": True}, {"muted": True})
    applied = {"candidate_fingerprint": "later-tune", "applied_at": "2026-09-21T12:00:00Z",
               "recomposition_snapshot": {"rear_calibration": section}}
    load = tune_applied.load_applied_baseline_profile_state
    monkeypatch.setattr(tune_applied, "load_applied_baseline_profile_state", lambda path=None: applied if path is None else load(path))
    monkeypatch.setattr(state_paths, "DEFAULT_CAMPAIGN_ROOT", root.parent)
    monkeypatch.setattr(rear_compare, "_levels", {})
    rear_compare._build_sha.cache_clear()
    readers._front_pair_round.cache_clear()
    yield root, applied
    rear_compare._build_sha.cache_clear()


def test_compare_level_real_model_cached_without_ffts(compare_evidence, monkeypatch):
    from unittest.mock import Mock
    from jasper.active_speaker.rear import compare as rear_compare
    from jasper.active_speaker.rear import pair_round as readers
    from jasper.active_speaker.rear.compare import rear_compare_level

    reader = Mock(wraps=rear_compare._detect_build_sha)
    monkeypatch.setattr(rear_compare, "_detect_build_sha", reader)
    selector = Mock(wraps=readers.newest_rear_pair_round)
    monkeypatch.setattr(readers, "newest_rear_pair_round", selector)
    preview = Mock(wraps=rear_preview.preview_rear_section)
    monkeypatch.setattr(rear_preview, "preview_rear_section", preview)
    level = rear_compare_level()
    assert level["status"] == "matched"
    assert np.isfinite(level["trim_db"]) and 0 < level["trim_db"] <= 6
    assert level["louder"] == "on"
    assert level["round_id"] == compare_evidence[0].name
    assert level["banked_at"] == "2026-09-20T12:00:00Z"
    monkeypatch.setattr(np.fft, "rfft", Mock(side_effect=AssertionError("uncached FFT")))
    assert rear_compare_level() == level
    rear_compare._levels.clear()
    assert rear_compare_level() == level
    preview.assert_called_once()
    selector.assert_called_once()
    reader.assert_called_once()

def test_compare_trim_is_a_plain_float(compare_evidence, monkeypatch):
    """A numpy scalar clears every bound check and then the graph write fails."""
    import numpy as np
    from jasper.active_speaker.rear import compare as rear_compare
    from jasper.active_speaker.rear import preview as rear_preview

    monkeypatch.setattr(rear_preview, "rear_compare_delta_db", lambda preview: np.float64(0.41))
    level = rear_compare.rear_compare_level()
    assert (level["status"], level["trim_db"], type(level["trim_db"])) == ("matched", 0.41, float)


@pytest.mark.parametrize("seed,delta,trim,louder", [
    pytest.param(False, 2.1056, 2.11, "on", id="stage_within_unity"),
    pytest.param(True, -0.8273, 0.83, "off", id="stage_over_unity"),
])
def test_compare_trim_is_the_previewed_change_alone(compare_evidence, seed, delta, trim, louder):
    """The switch keeps the applied headroom in both states (ADR-0329), so the
    trim follows the previewed change alone, also for a stage that peaks over unity."""
    root, applied = compare_evidence
    if seed:
        applied["recomposition_snapshot"]["rear_calibration"] = full_band_rear_document(
            {}, {"gain_db": -0.84, "inverted": True, "delay_ms": 1.14})
    inputs = round_inputs(root)
    preview = rear_preview.preview_rear_section(
        applied["recomposition_snapshot"]["rear_calibration"], inputs=inputs, manifest=read_run_manifest(inputs))
    assert rear_preview.rear_compare_delta_db(preview) == pytest.approx(delta, abs=1e-3)
    level = rear_compare_level()
    assert (level["status"], level["trim_db"], level["louder"]) == ("matched", trim, louder)


@pytest.mark.parametrize("delta,trim,louder,reason", [(0.049, 0, None, ""), (-0.049, 0, None, ""),
    (0.05, 0.05, "on", ""), (-1.236, 1.24, "off", ""), (6.0, 6.0, "on", ""),
    (6.001, None, None, "delta_out_of_range"), (-6.001, None, None, "delta_out_of_range"),
    (float("nan"), None, None, "delta_out_of_range"), (float("inf"), None, None, "delta_out_of_range"),
    (None, None, None, "no_front_pose")])
def test_compare_level_bounds(compare_evidence, monkeypatch, delta, trim, louder, reason):
    from jasper.active_speaker.rear.compare import rear_compare_level

    monkeypatch.setattr(rear_preview, "preview_rear_section", lambda *a, **k: {})
    monkeypatch.setattr(rear_preview, "rear_compare_delta_db", lambda preview: delta)
    level = rear_compare_level()
    assert (level["trim_db"], level["louder"], level["reason"]) == (trim, louder, reason)
    assert level["status"] == ("unavailable" if reason else "matched")


@pytest.mark.parametrize("fresh", [False, True])
@pytest.mark.parametrize("identity_field", [None, "candidate_fingerprint", "applied_at", "root_mtime", "build_sha"])
def test_compare_cache_invalidates_for_each_identity_field(compare_evidence, monkeypatch, identity_field, fresh):
    import os
    from unittest.mock import Mock
    from jasper.active_speaker.takes import bundle as takes_bundle
    from jasper.active_speaker.rear import compare as rear_compare

    build = compare_evidence[0].parents[1] / "build.txt"
    build.write_text("JASPER_GIT_SHA=build-a\n")
    monkeypatch.setattr(takes_bundle, "_BUILD_MANIFEST_PATH", build)
    preview = Mock(return_value={})
    delta = Mock(return_value=None)
    monkeypatch.setattr(rear_preview, "preview_rear_section", preview)
    monkeypatch.setattr(rear_preview, "rear_compare_delta_db", delta)
    cached = rear_compare.rear_compare_level()
    assert (cached["status"], cached["reason"]) == ("unavailable", "no_front_pose")
    delta.return_value = 0.35
    if identity_field == "root_mtime":
        root = compare_evidence[0].parent
        stat = root.stat()
        os.utime(root, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1))
    elif identity_field == "build_sha":
        build.write_text("JASPER_GIT_SHA=build-b\n")
        rear_compare._build_sha.cache_clear()
    elif identity_field:
        compare_evidence[1][identity_field] = "new"
    if fresh:
        rear_compare._levels.clear()
        rear_compare._build_sha.cache_clear()
    level = rear_compare.rear_compare_level(cached_only=True)
    assert level["reason"] == ("cache_miss" if identity_field else "no_front_pose")
    level = rear_compare.rear_compare_level()
    assert level == ({**cached, "status": "matched", "reason": "", "trim_db": 0.35,
                      "louder": "on"} if identity_field else cached)
    assert preview.call_count == (2 if identity_field else 1)


@pytest.mark.parametrize("damage", ["missing", "json", "shape", "key", "negative", "excess", "nan"])
def test_compare_cache_damage_recomputes(compare_evidence, monkeypatch, damage):
    from unittest.mock import Mock
    from jasper.active_speaker.rear import compare as rear_compare

    preview = Mock(return_value={})
    monkeypatch.setattr(rear_preview, "preview_rear_section", preview)
    monkeypatch.setattr(rear_preview, "rear_compare_delta_db", lambda preview: 0.35)
    expected = rear_compare.rear_compare_level()
    path = audition_claim.audition_state_path().with_name("rear_compare_level.json")
    saved = json.loads(path.read_text())
    assert set(saved["level"]) == {"status", "trim_db", "louder", "reason", "round_id", "banked_at"}
    if damage == "missing":
        path.unlink()
    elif damage == "json":
        path.write_text("{")
    else:
        if damage == "shape":
            saved["level"] = []
        elif damage == "key":
            saved["key"] = ["old", "old", 0]
        else:
            saved["level"]["trim_db"] = {"negative": -1, "excess": 6.01, "nan": float("nan")}[damage]
        path.write_text(json.dumps(saved))
    rear_compare._levels.clear()
    assert rear_compare.rear_compare_level() == expected
    assert preview.call_count == 2


def test_compare_cache_write_failure_keeps_memo(compare_evidence, monkeypatch):
    from unittest.mock import Mock
    from jasper.active_speaker.rear import compare as rear_compare

    preview = Mock(return_value={})
    monkeypatch.setattr(rear_preview, "preview_rear_section", preview)
    monkeypatch.setattr(rear_preview, "rear_compare_delta_db", lambda preview: 0.35)
    write = Mock(side_effect=PermissionError())
    monkeypatch.setattr(rear_compare, "atomic_write_json", write)
    level = rear_compare.rear_compare_level()
    assert (level["status"], level["trim_db"]) == ("matched", 0.35)
    assert rear_compare.rear_compare_level() == level
    assert not audition_claim.audition_state_path().with_name("rear_compare_level.json").exists()
    write.assert_called_once()
    preview.assert_called_once()


def test_compare_cold_flip_does_not_wait_for_preview(compare_evidence, monkeypatch):
    from unittest.mock import Mock
    from jasper.active_speaker.rear import compare as rear_compare
    from jasper.active_speaker.rear import pair_round as readers

    selector = Mock(side_effect=AssertionError())
    monkeypatch.setattr(readers, "newest_rear_pair_round", selector)
    with rear_compare._lock:
        level = rear_compare.rear_compare_level(cached_only=True)
    assert (level["status"], level["reason"], level["trim_db"]) == ("unavailable", "cache_miss", None)
    selector.assert_not_called()
