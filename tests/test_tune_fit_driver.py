# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""``jts-tune fit driver``: code fits each driver's filters to the model's brief; the driver door judges each."""

from __future__ import annotations

import json
import shlex
from dataclasses import replace
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from jasper.active_speaker.branch_chain import chain_response
from jasper.active_speaker.bundles import mark_state
from jasper.active_speaker.candidate_bank import find_banked_candidate, publish_authored_candidate
from jasper.active_speaker.crossover_v2.driver_prescription import DRIVER_TRIM_CHANGED
from jasper.active_speaker.crossover_v2.planning import analysis_json
from jasper.active_speaker.crossover_v2.record_index import measurement_documents
from jasper.active_speaker.crossover_v2.round_inputs import (
    PACKET_FILENAME, read_run_manifest, round_artifact_dir, round_inputs, with_records,
)
from jasper.active_speaker.crossover_v2.spatial import analysis_curve_records
from jasper.active_speaker.round_bank import bank_round
from jasper.active_speaker.round_bookkeeping import run_bookkeeping
from jasper.active_speaker.round_facts import round_facts
from jasper.active_speaker.speaker_fit import BOOST_ON_FEW_POSITIONS, speaker_fit
from jasper.active_speaker.tuning_calls import BIN, TUNE
from jasper.audio_measurement.admission.excitation_admission import FrequencyBand
from jasper.audio_measurement.program import RoleBand, build_measure_program
from jasper.audio_measurement.program_analysis import DriverResponse, ProgramAnalysis
from jasper.cli import tune
from jasper.cli.tune_fit import TRIM_ROLE_WITHOUT_FILTER

from tests.active_speaker_fixtures import mono_output_topology
from tests.crossover_v2_banked_round import bank_measure_round
from tests.run_manifest_fixture import manifest_set, write_manifest
from tests.test_active_speaker_measured_crossover_candidate import _candidate
from tests.test_speaker_fit import _bank_candidate

GRID = np.geomspace(100, 22000, 512)
BANDS = {"woofer": [100.0, 5000.0], "tweeter": [1500.0, 20000.0]}


def _bump(center_hz: float, db: float, octaves: float) -> np.ndarray:
    return db * np.exp(-0.5 * (np.log2(GRID / center_hz) / octaves) ** 2)


#: Each driver's curve: a woofer peak, and a tweeter with a peak and a wide dip a boost would fill.
SHAPES = {"woofer": _bump(700, 7, 0.18), "tweeter": _bump(5000, 6, 0.15) + _bump(9000, -7, 0.4)}


def _driver_round(tmp_path: Path, takes: list[dict[str, np.ndarray]], *, sweeps: int = 3,
                  floor_hz: float | None = None, tweeter: str = "soft_dome",
                  not_kept: dict[str, Any] | None = None, spots: bool = False, trial: bool = False) -> tuple[Path, Path, str]:
    """A banked speaker round whose kept MEASURE takes hold ``takes``' curves; the tune bank root; the base.
    With ``not_kept``, the last take is banked but not kept, its record carrying those fields; with ``trial``, the
    last take is a trial candidate's set beside the base set."""
    root = bank_measure_round(tmp_path / "round")
    inputs = round_inputs(root)
    directory, _ = round_artifact_dir(inputs.session_dir)
    _, record = next((row, dict(doc)) for row, doc in measurement_documents(inputs.session_dir) if row.phase == "measure")
    program = build_measure_program(
        {"woofer": -20.0, "tweeter": -24.0},
        [RoleBand("woofer", 0, FrequencyBand(150, 4000)), RoleBand("tweeter", 1, FrequencyBand(1600, 20000))])
    rows, analysis = [], None
    for index, shapes in enumerate(takes):
        responses = []
        for role, db in shapes.items():
            response = DriverResponse(role=role, freqs_hz=GRID, magnitude_db=db, complex_tf=10 ** (db / 20) + 0j,
                                      gating={"window_ms": 50.0}, snr=None, validity_floor_hz=180)
            responses.append(replace(response, repeat_responses=(response,) * (sweeps - 1)))
        analysis = ProgramAnalysis(phase="measure", stimulus_id=program.stimulus_id, locations=(),
                                   driver_responses=tuple(responses))
        take = {**record, "program": program.to_dict(), "stimulus_id": program.stimulus_id,
                "curves": analysis_curve_records(analysis, program), "analysis": analysis_json(analysis),
                "take_id": f"take-{index}", "measurement_purpose": "speaker", **({"position_deg": 30 * index} if spots else {}),
                "capture_setup": {"calibration": {"model": "minidsp_umik2", "calibration_id": "mic-1"}},
                "capture_calibration": {"applied": True, "calibration_id": "mic-1", "curve_fingerprint": "curve-1"},
                **(not_kept or {} if index == len(takes) - 1 else {})}
        path = directory / "positions" / f"take-{index}.json"
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps(take))
        rows.append((str(path.relative_to(inputs.session_dir / "evidence/v1/artifacts")), take))
    protection = [{"kind": "highpass", "cutoff_hz": floor_hz, "minimum_slope_db_per_octave": 24.0}] if floor_hz else []
    (root / "design-draft.json").write_text(json.dumps({"topology": mono_output_topology().to_dict(), "manual_settings": {
        "drivers": [{"role": role, "target_id": f"mono:{role}", "measurement_band_hz": band,
                     "driver_class": tweeter if role == "tweeter" else "unknown",
                     **({"required_protection_filters": protection, "recommended_highpass_hz": floor_hz}
                        if role == "tweeter" and protection else {})}
                    for role, band in BANDS.items()]}}))
    _bank_candidate(directory, analysis_json(analysis))
    based = rows[:-1] if trial else rows
    group = {**manifest_set(based, set_id="woofer-set", selected={take["take_id"] for _, take in rows[:-1]} if not_kept else None), "base": True}
    group["capture_basis"].update(role="woofer")
    groups = [group]
    if trial:
        groups.append({**manifest_set(rows[-1:], set_id="trial-set"), "base": False})
        groups[-1]["capture_basis"].update(role="woofer", candidate_id="trial-candidate")
    write_manifest(root, groups=groups)
    mark_state(inputs.session_dir, "applied")
    absent = {name: tmp_path / "absent" / name for name in (
        "applied_profile_path", "repeat_floor_path", "declared_geometry_path")}
    banked = bank_round(inputs.session_dir, campaign_root=tmp_path / "campaigns", view_runner=run_bookkeeping, design_draft_path=root / "design-draft.json", **absent).path
    bank = tmp_path / "candidates"
    base = publish_authored_candidate(replace(_candidate(), analysis={"measurement_status": "unmeasured"}), root=bank)
    return banked, bank, base.fingerprint


def _run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, dict[str, Any]]:
    code = tune.main(list(argv))
    return code, json.loads(capsys.readouterr().out)


def _fit(capsys, driver_round, *argv: str) -> tuple[int, dict[str, Any]]:
    round_dir, bank, base = driver_round
    return _run(capsys, "fit", "driver", "--round", str(round_dir), "--root", str(bank), "--base", base, *argv)


def _door(answer: dict[str, Any]) -> list[dict[str, Any]]:
    """The driver door's advisories: those the fit adds are left out."""
    return [one for one in answer["advisories"] if one["code"] != BOOST_ON_FEW_POSITIONS]


def _filters(answer: dict[str, Any], role: str) -> list[dict[str, Any]]:
    return [entry for entry in answer["driver"]["filters"] if entry["role"] == role]


def test_the_default_fit_is_the_packets_fit_and_check_accepts_it_with_the_fits_advisory(capsys, tmp_path):
    driver_round = round_dir, bank, _ = _driver_round(tmp_path, [SHAPES])
    out = tmp_path / "fitted.json"
    code, answer = _fit(capsys, driver_round, "--out", str(out))
    assert code == 0, answer
    assert len(json.dumps(answer)) < 6_000
    assert _door(answer) == [] and json.loads(out.read_text())["sections"]["driver"] == answer["driver"]
    assert "pinned_trim_db" not in answer["driver"] and answer["brief"]["trims"] == "keep"
    assert {role: set(answer["roles"][role]["trim"]) for role in BANDS} == {role: {"solved_db", "n_takes", "base_db"} for role in BANDS}
    inputs = round_inputs(round_dir)
    packet_fit = speaker_fit(inputs, with_records(inputs.session_dir, read_run_manifest(inputs)), "woofer-set", "take-0")
    for role, proposal in packet_fit["linearization"].items():
        fitted = _filters(answer, role)
        assert len(fitted) == len(proposal["fit"]["filters"]) > 0, role
        for mine, theirs in zip(fitted, proposal["fit"]["filters"]):
            assert mine["biquad_type"] == theirs["biquad_type"]
            assert mine["freq"] == pytest.approx(theirs["freq"], abs=0.05)
            assert mine["q"] == pytest.approx(theirs["q"], abs=5e-4)
            assert mine["gain"] == pytest.approx(theirs["gain"], abs=0.01)
        result = answer["roles"][role]
        assert result["residual_db"]["after"]["rms"] < result["residual_db"]["before"]["rms"]
    assert answer["trust"]["tweeter"] == {"sweeps": 3, "repeat_spread_db": answer["trust"]["tweeter"]["repeat_spread_db"],
                                          "takes": 1}
    code, checked = _run(capsys, "check", str(out), "--round", str(round_dir), "--root", str(bank))
    assert code == 0, checked
    # One take is one microphone position: the tweeter's boost is advised at the fit and at check alike.
    assert checked["sections"]["driver"]["advisories"] == answer["advisories"] != []
    words = shlex.split(answer["next"][0]["call"])
    assert words[:2] == ["sudo", f"{BIN}/{TUNE}"]
    parsed = tune.build_parser(resolve_rounds=False).parse_args(words[2:])
    assert (parsed.verb, parsed.document, parsed.root) == ("check", str(out), str(bank))


def _centres(answer: dict[str, Any], role: str) -> list[float]:
    """Each filter's centre, a shelf's corner too."""
    return [entry["freq"] for entry in _filters(answer, role)]


@pytest.mark.parametrize("brief, holds", [
    ({"boost": "none"}, lambda a: all(f["gain"] <= 0 for f in a["driver"]["filters"])),
    ({"max_cut_db": 3.0}, lambda a: all(f["gain"] >= -3.0 for f in a["driver"]["filters"])),
    ({"max_filters": 1}, lambda a: all(len(_filters(a, role)) <= 1 for role in BANDS)),
    ({"q_range": [3, 6]}, lambda a: all(3 <= f["q"] <= 6 for f in a["driver"]["filters"] if f["biquad_type"] == "Peaking")),
    ({"stop_at_db": 4.0}, lambda a: len(a["driver"]["filters"]) <= 4),
    ({"max_cut_db": 15, "max_filters": 10}, lambda a: a["brief"]["tweeter"]["max_filters"] == 10),
    ({"tweeter": {"leave_hz": [[4000, 6500]]}}, lambda a: not any(4000 <= hz <= 6500 for hz in _centres(a, "tweeter"))),
    ({"tweeter": {"band_hz": [7000, 12000]}}, lambda a: all(7000 <= hz <= 12000 for hz in _centres(a, "tweeter"))),
])
def test_each_brief_field_moves_the_fit_its_way(capsys, tmp_path, brief, holds):
    driver_round = _driver_round(tmp_path, [SHAPES])
    _, default = _fit(capsys, driver_round)
    code, answer = _fit(capsys, driver_round, "--brief", json.dumps(brief))
    assert code == 0, answer
    assert holds(answer) and not holds(default)
    assert _door(answer) == []
    if set(brief) == {"tweeter"}:
        assert _filters(answer, "woofer") == _filters(default, "woofer")
        assert answer["brief"]["woofer"] == default["brief"]["woofer"]


@pytest.mark.parametrize("brief", [{"max_boost_db": 0.0}, {"max_boost_db": 3.0}, {"max_boost_db": 6.0},
                                   {"max_boost_db": 3.0, "q_range": [4, 8]}, {"max_boost_db": 6.0, "q_range": [6, 10]},
                                   {"max_boost_db": 9.0, "q_range": [6, 10]}, {"max_boost_db": 6.0, "q_range": [3, 5]}])
def test_max_boost_db_bounds_each_roles_composed_boost_and_no_two_filters_share_a_type_and_frequency(
        capsys, tmp_path, brief):
    code, answer = _fit(capsys, _driver_round(tmp_path, [SHAPES]), "--brief", json.dumps(brief))
    assert code == 0, answer
    fine = np.geomspace(20, 24000, 8192)
    for role in BANDS:
        composed = 20 * np.log10(np.abs(chain_response(_filters(answer, role), fine)))
        # The fit's own peak reader samples a coarser grid, so it can read a peak up to about 0.06 dB low.
        assert composed.max() <= brief["max_boost_db"] + 0.1, role
        placed = [(one["biquad_type"], one["freq"]) for one in _filters(answer, role)]
        assert len(placed) == len(set(placed)), role


def test_a_boost_the_protection_floor_refuses_is_shrunk_or_dropped_and_said(capsys, tmp_path):
    # The boost that fills the tweeter's 9 kHz dip reaches below the floor's limit frequency.
    driver_round = round_dir, bank, _ = _driver_round(tmp_path, [SHAPES], floor_hz=8000)
    out = tmp_path / "fitted.json"
    code, answer = _fit(capsys, driver_round, "--brief", '{"boost": "any"}', "--out", str(out))
    assert code == 0, answer
    (verdict,) = answer["roles"]["tweeter"]["held"]
    assert verdict["code"] == "driver_gain_below_protection_floor" and verdict["value"] > verdict["limit"]
    assert verdict["kept_db"] is None or verdict["kept_db"] < verdict["gain_db"]
    assert max(entry["gain"] for entry in _filters(answer, "tweeter")) < verdict["gain_db"]
    code, checked = _run(capsys, "check", str(out), "--round", str(round_dir), "--root", str(bank))
    assert code == 0, checked


def test_the_fit_of_every_kept_take_shows_how_it_swings(capsys, tmp_path):
    deeper = {**SHAPES, "tweeter": _bump(5000, 6, 0.15) + _bump(9000, -10, 0.4)}
    code, answer = _fit(capsys, _driver_round(tmp_path, [SHAPES, deeper]))
    assert code == 0, answer
    swings = answer["trust"]["tweeter"]["takes"]
    assert [one["take"] for one in swings] == ["take-0", "take-1"]
    assert swings[0]["largest_boost_db"] != swings[1]["largest_boost_db"]
    assert answer["take"] == "take-1"


def test_a_role_under_three_sweeps_still_fits_and_says_no_spread(capsys, tmp_path):
    code, answer = _fit(capsys, _driver_round(tmp_path, [SHAPES], sweeps=1))
    assert code == 0, answer
    assert answer["trust"]["woofer"]["repeat_spread_db"] == "no spread" and answer["trust"]["woofer"]["sweeps"] == 1
    assert _filters(answer, "woofer")


@pytest.mark.parametrize("brief, field, valid", [
    ('{"bogus": 1}', "bogus", ["boost", "woofer", "tweeter"]),
    ('{"mid": {"boost": "none"}}', "mid", ["woofer", "tweeter"]),
    ('{"tweeter": {"bogus": 1}}', "tweeter", ["max_filters"]),
    ('{"band_hz": [9000, 300]}', "band_hz", None),
    ('{"max_filters": -1}', "max_filters", None),
    ('{"q_range": [0.00001, 8]}', "q_range", None),
    ('{"boost": "maybe"}', "boost", ["none", "admitted", "any"]),
    ('{"trims": "pin"}', "trims", ["keep", "solve"]),
])
def test_a_brief_of_the_wrong_shape_is_refused_by_field(capsys, tmp_path, brief, field, valid):
    code, answer = _fit(capsys, _driver_round(tmp_path, [SHAPES]), "--brief", brief)
    assert (code, answer["code"], answer["evidence"]["field"]) == (2, "fit_brief_malformed", field)
    if valid:
        assert set(valid) <= set(answer["evidence"]["valid"])
    else:
        assert {"value", "limit"} <= set(answer["failed"])
    assert answer["next"][0]["call"].startswith(f"sudo {BIN}/{TUNE} fit driver")


def test_a_round_with_no_kept_driver_take_is_refused_with_the_count_and_a_plan_call(capsys, tmp_path):
    driver_round = round_dir, _, _ = _driver_round(tmp_path, [SHAPES])
    manifest = json.loads((path := next(round_inputs(round_dir).session_dir.rglob("run_manifest.json"))).read_text())
    for group in manifest["sets"]:
        for take in group["takes"]:
            take["selected"] = False
    path.write_text(json.dumps(manifest))
    code, answer = _fit(capsys, driver_round)
    assert (code, answer["code"], answer["evidence"]) == (1, "fit_no_kept_driver_take", {"kept": 0, "takes": 1})
    assert shlex.split(answer["next"][0]["call"])[2:4] == ["plan", "--program"]


def test_facts_names_the_driver_fit_first_for_a_speaker_round_that_kept_a_driver_take(capsys, tmp_path):
    round_dir, _, _ = _driver_round(tmp_path, [SHAPES])
    code, facts = _run(capsys, "facts", "--round", str(round_dir), "--stage", "speaker")
    assert code == 0, facts
    assert shlex.split(facts["next"][0]["call"])[2:4] == ["fit", "driver"]
    packet = json.loads((round_dir / PACKET_FILENAME).read_text())
    for series in packet["series"]:
        series["selected"] = False
    unkept = round_facts(packet, banked_at=None, stage="speaker", fit_stages=("driver",))
    calls = [shlex.split(row["call"])[2:4] for row in (*unkept["missing"], *unkept["next"])]
    assert ["plan", "--program"] in calls and ["fit", "driver"] not in calls


def test_a_peak_the_fit_may_not_cut_does_not_end_the_search(capsys, tmp_path):
    shapes = {**SHAPES, "tweeter": _bump(5000, 9, 0.15) + _bump(12000, 6, 0.12)}
    code, answer = _fit(capsys, _driver_round(tmp_path, [shapes]), "--brief", '{"tweeter": {"leave_hz": [[4000, 6500]]}}')
    assert code == 0, answer
    assert any(10000 <= entry["freq"] <= 14000 and entry["gain"] < 0 for entry in _filters(answer, "tweeter"))
    assert not any(4000 <= hz <= 6500 for hz in _centres(answer, "tweeter"))
    tweeter = answer["roles"]["tweeter"]
    (left,) = [row for row in tweeter["held"] if row["code"] == "left_by_brief"]
    assert 4000 <= left["freq_hz"] <= 6500 and left["gain_db"] < 0 and left["kept_db"] is None
    assert tweeter["left"] == [{"hz": [4000.0, 6500.0], "changed_db": tweeter["left"][0]["changed_db"]}]


def test_the_take_named_is_the_take_fitted(capsys, tmp_path):
    deeper = {**SHAPES, "tweeter": _bump(5000, 6, 0.15) + _bump(9000, -10, 0.4)}
    driver_round = _driver_round(tmp_path, [SHAPES, deeper])
    _, first = _fit(capsys, driver_round, "--take", "take-0")
    _, last = _fit(capsys, driver_round)
    assert (first["take"], last["take"]) == ("take-0", "take-1")
    assert first["driver"] != last["driver"]


@pytest.mark.parametrize(("shape", "read"), [({}, "take-1"), ({"not_kept": {"measurement_status": "captured"}}, "take-0"),
                                             ({"trial": True}, "take-0")])
def test_facts_and_the_fit_read_one_default_take(shape, read, capsys, tmp_path):
    """No take named: facts and fit driver read the same take, the last one the base set kept; a trial's set is
    read when named."""
    driver_round = _driver_round(tmp_path, [SHAPES, {role: 1.1 * db for role, db in SHAPES.items()}], **shape)
    _, fitted = _fit(capsys, driver_round)
    _, facts = _run(capsys, "facts", "--round", str(driver_round[0]))
    assert fitted["take"] == read
    assert {(role["set"], role["take"]) for role in facts["facts"]["roles"].values()} == {("woofer-set", read)}
    assert {role["take"] for role in facts["default"].values()} == {read}
    if "trial" in shape:
        assert _fit(capsys, driver_round, "--set", "trial-set")[1]["take"] == "take-1"


def test_a_named_take_the_round_did_not_keep_refuses_with_its_records_verdict(capsys, tmp_path):
    """#6067: the refusal carries the record's status, fault and next action."""
    verdict = {"measurement_status": "captured", "verdict": {"ok": False, "fault": "level_off_target", "next": "retake_louder"}}
    code, answer = _fit(capsys, _driver_round(tmp_path, [SHAPES, SHAPES], not_kept=verdict), "--take", "take-1")
    assert code != 0
    assert (answer["code"], {key: answer["evidence"][key] for key in ("status", "fault", "next")}) == (
        "round_take_not_kept", {"status": "captured", "fault": "level_off_target", "next": "retake_louder"})


def test_a_horn_stage_tweeter_left_alone_at_its_lowshelf_corner_hands_over_a_section_the_door_accepts(capsys, tmp_path):
    falling = np.where(GRID > 6000, -5.0 * np.log2(GRID / 6000), 0.0)
    driver_round = round_dir, bank, _ = _driver_round(tmp_path, [{**SHAPES, "tweeter": falling + _bump(3500, 4, 0.15)}],
                                                      tweeter="metal_dome")
    _, default = _fit(capsys, driver_round)
    chain = _filters(default, "tweeter")
    assert (chain[0]["biquad_type"], chain[-1]["biquad_type"]) == ("Lowshelf", "Highshelf")
    out = tmp_path / "fitted.json"
    code, answer = _fit(capsys, driver_round, "--brief", json.dumps(
        {"tweeter": {"leave_hz": [[chain[0]["freq"] * 0.95, chain[0]["freq"] * 1.05]]}}), "--out", str(out))
    assert code == 0, answer
    assert not {"Lowshelf", "Highshelf"} & {entry["biquad_type"] for entry in _filters(answer, "tweeter")}
    assert {(row["type"], row["code"]) for row in answer["roles"]["tweeter"]["held"]} >= {
        ("Lowshelf", "left_by_brief"), ("Highshelf", "shelf_without_its_lead")}
    code, checked = _run(capsys, "check", str(out), "--round", str(round_dir), "--root", str(bank))
    assert code == 0, checked


def test_an_excluded_core_takes_its_whole_feature_and_a_peak_elsewhere_is_still_cut(capsys, tmp_path):
    # A wide feature whose core alone is left; a narrow peak past a dip.
    shapes = {**SHAPES, "tweeter": _bump(5000, 8, 0.4) + _bump(12000, 6, 0.1) + _bump(9000, -4, 0.12)}
    code, answer = _fit(capsys, _driver_round(tmp_path, [shapes]), "--brief", '{"tweeter": {"leave_hz": [[4800, 5200]]}}')
    assert code == 0, answer
    cuts = [entry["freq"] for entry in _filters(answer, "tweeter") if entry["biquad_type"] == "Peaking" and entry["gain"] < 0]
    assert not any(3000 <= hz <= 8000 for hz in cuts) and any(10000 <= hz <= 14000 for hz in cuts)
    assert [row["reason"] for row in answer["roles"]["woofer"]["uncorrected_hz"]].count("left_by_brief") == 0


@pytest.mark.parametrize(("role", "centre", "band"), [("tweeter", 2200.0, [2100.0, 2300.0]),
                                                     ("woofer", 2500.0, [2400.0, 2700.0])])
def test_a_left_peak_at_the_fit_bands_edge_is_cut_on_paper_and_its_shoulder_is_not_cut_in_full(
        capsys, tmp_path, role, centre, band):
    driver_round = _driver_round(tmp_path, [{**SHAPES, role: SHAPES[role] + _bump(centre, 9, 0.06)}])
    code, answer = _fit(capsys, driver_round, "--brief", json.dumps({role: {"leave_hz": [band]}}))
    assert code == 0, answer
    assert any(row["code"] == "left_by_brief" and band[0] <= row["freq_hz"] <= band[1]
               for row in answer["roles"][role]["held"])
    near = [entry for entry in _filters(answer, role) if entry["biquad_type"] == "Peaking"
            and band[0] / 2 ** 0.25 <= entry["freq"] <= band[1] * 2 ** 0.25]
    assert all(entry["gain"] > -3.0 for entry in near), near


def test_a_narrow_left_band_on_a_curve_above_target_on_both_sides_costs_only_the_cuts_centred_in_it(capsys, tmp_path):
    # A narrow peak on a broad hump: the curve stays above the target around the left band.
    woofer = _bump(700, 7, 0.18) + _bump(1500, 6, 0.08) + _bump(1200, 2.5, 1.0)
    driver_round = _driver_round(tmp_path, [{**SHAPES, "woofer": woofer}])
    band = [1455.0, 1545.0]

    def cuts(answer: dict[str, Any]) -> list[float]:
        return [entry["freq"] for entry in _filters(answer, "woofer") if entry["gain"] < 0]

    _, default = _fit(capsys, driver_round)
    code, answer = _fit(capsys, driver_round, "--brief", json.dumps({"woofer": {"leave_hz": [band]}}))
    assert code == 0, answer
    inside = [hz for hz in cuts(default) if band[0] <= hz <= band[1]]
    assert inside and len(cuts(answer)) == len(cuts(default)) - len(inside)
    assert not any(band[0] <= hz <= band[1] for hz in cuts(answer))
    woofer = answer["roles"]["woofer"]
    assert "envelope_limited_by_spatial_exclusion" not in {
        *(row["code"] for row in woofer["held"]), *(row["reason"] for row in woofer["uncorrected_hz"])}


def test_a_boost_the_fit_held_back_is_listed_with_its_code_and_numbers(capsys, tmp_path):
    shapes = {**SHAPES, "tweeter": _bump(5000, 9, 0.15) + _bump(12000, 4, 0.15)}
    code, answer = _fit(capsys, _driver_round(tmp_path, [shapes]))
    assert code == 0, answer
    (row,) = [row for row in answer["roles"]["tweeter"]["held"] if row["code"] == "boost_against_measurement"]
    assert row["type"] == "Peaking" and row["kept_db"] is None and row["value"] <= row["limit"] == 0.0


def test_the_solved_trim_shows_its_spread_and_is_pinned_only_when_the_brief_asks(capsys, tmp_path):
    louder = {**SHAPES, "tweeter": SHAPES["tweeter"] + 1.5}
    driver_round = round_dir, bank, base = _driver_round(tmp_path, [SHAPES, louder])
    _, kept = _fit(capsys, driver_round)
    out = tmp_path / "solved.json"
    code, solved = _fit(capsys, driver_round, "--brief", '{"trims": "solve"}', "--out", str(out))
    assert code == 0, solved
    trims = solved["roles"]["tweeter"]["trim"]
    assert trims == kept["roles"]["tweeter"]["trim"] and trims["n_takes"] == 2 and trims["spread_db"] > 0.5
    assert trims["base_db"] == find_banked_candidate(base, root=bank).candidate.role_attenuations_db["tweeter"]
    assert solved["driver"]["pinned_trim_db"] == {role: solved["roles"][role]["trim"]["solved_db"] for role in BANDS}
    assert solved["driver"]["filters"] == kept["driver"]["filters"]
    code, checked = _run(capsys, "check", str(out), "--round", str(round_dir), "--root", str(bank))
    assert code == 0, checked
    (moved,) = [one for one in checked["sections"]["driver"]["advisories"] if one["code"] == DRIVER_TRIM_CHANGED]
    assert moved["value"] == pytest.approx(trims["solved_db"] - trims["base_db"], abs=0.011)


def test_a_boost_on_fewer_than_two_microphone_positions_is_advised_with_the_count(capsys, tmp_path):
    driver_round = _driver_round(tmp_path, [SHAPES])
    _, boosted = _fit(capsys, driver_round)
    assert [one for one in boosted["advisories"] if one["code"] == BOOST_ON_FEW_POSITIONS] == [
        {"code": BOOST_ON_FEW_POSITIONS, "section": "driver", "at": {"role": "tweeter"}, "value": 1.0, "limit": 2.0,
         "unit": "positions"}]
    _, cut_only = _fit(capsys, driver_round, "--brief", '{"boost": "none"}')
    assert cut_only["advisories"] == []
    _, two = _fit(capsys, _driver_round(tmp_path / "two", [SHAPES, SHAPES], spots=True))
    assert any(entry["gain"] > 0 for entry in _filters(two, "tweeter"))
    assert BOOST_ON_FEW_POSITIONS not in {one["code"] for one in two["advisories"]}


FEW = {"code": BOOST_ON_FEW_POSITIONS, "section": "driver", "at": {"role": "tweeter"}, "value": 1.0, "limit": 2.0,
       "unit": "positions"}


@pytest.mark.parametrize(("gain", "spots", "advised"), [(2.0, False, [FEW]), (-2.0, False, []), (2.0, True, [])])
def test_check_advises_a_typed_boost_on_few_positions_as_the_fit_does(capsys, tmp_path, gain, spots, advised):
    round_dir, bank, base = _driver_round(tmp_path, [SHAPES, SHAPES] if spots else [SHAPES], spots=spots)
    path = tmp_path / "typed.json"
    path.write_text(json.dumps({"kind": "jts_prescription", "schema": 1, "base": base, "rationale": "typed", "sections": {
        "driver": {"filters": [{"role": "tweeter", "biquad_type": "Peaking", "freq": 9000.0, "q": 1.0, "gain": gain}]}}}))
    code, checked = _run(capsys, "check", str(path), "--root", str(bank), "--round", str(round_dir))
    assert code == 0, checked
    assert checked["sections"]["driver"]["advisories"] == advised


def test_save_banks_the_candidate_check_names_and_does_not_repeat_the_fits_advisory(capsys, tmp_path):
    round_dir, bank, _ = driver_round = _driver_round(tmp_path, [SHAPES])
    out = tmp_path / "fitted.json"
    _fit(capsys, driver_round, "--out", str(out))
    _, checked = _run(capsys, "check", str(out), "--round", str(round_dir), "--root", str(bank))
    code, saved = _run(capsys, "save", str(out), "--round", str(round_dir), "--root", str(bank))
    assert code == 0, saved
    assert checked["sections"]["driver"]["advisories"] == [FEW] and "advisories" not in saved
    assert find_banked_candidate(checked["candidate_fingerprint"], root=bank) is not None


def test_solve_pins_no_trim_when_a_solved_role_has_no_filter_to_carry_its_pin(capsys, tmp_path):
    code, answer = _fit(capsys, _driver_round(tmp_path, [SHAPES]), "--brief", '{"trims": "solve", "woofer": {"max_filters": 0}}')
    assert code == 0, answer
    assert "solved_db" in answer["roles"]["woofer"]["trim"] and not _filters(answer, "woofer")
    assert "pinned_trim_db" not in answer["driver"]
    assert answer["trims_not_pinned"] == {"roles": ["woofer"], "code": TRIM_ROLE_WITHOUT_FILTER}


def test_a_document_corner_on_a_round_whose_tune_cannot_be_read_refuses_and_leads_to_the_fit_at_its_own(capsys, tmp_path):
    """ADR-0474: this round's draft compiles no crossover, so no corner can move; the next call fits without the
    document."""
    driver_round = round_dir, bank, base = _driver_round(tmp_path, [SHAPES])
    out = tmp_path / "tune.json"
    out.write_text(json.dumps({"kind": "jts_prescription", "schema": 1, "rationale": "corner",
                               "sections": {"topology": {"fc_hz": 3000, "order": 4}}}))

    code, refused = _fit(capsys, driver_round, "--out", str(out))

    assert (code, refused["code"], refused["evidence"]["record"]) == (1, "evidence_unreadable", "design-draft.json")
    assert [shlex.split(one["call"])[2:] for one in refused["next"]] == [
        ["fit", "driver", "--round", round_dir.name, "--root", str(bank), "--base", base]]
    assert _fit(capsys, driver_round)[0] == 0
