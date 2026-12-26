# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""``jts-tune fit room`` and ``fit rear``: code fits a stage to the model's brief; ``check`` judges what it wrote."""

from __future__ import annotations

import json
import random
import shlex
from dataclasses import replace
from pathlib import Path
from typing import Any

import numpy as np
import pytest
import yaml

from jasper.active_speaker.tune.applied_record import recomposition_snapshot_for
from jasper.active_speaker.bass.fit import BASS_BRIEF
from jasper.active_speaker.takes.bundle import mark_state
from jasper.active_speaker.tune.bank import find_banked_candidate, publish_authored_candidate
from jasper.active_speaker.tune.base import program_charge_db
from jasper.active_speaker.refusals import CABINET_SET
from jasper.active_speaker.room.analysis import room_analysis_bounds
from jasper.active_speaker.takes.index import measurement_documents
from jasper.active_speaker.drivers.brief import HELP_VOCABULARY, brief_defaults, driver_brief
from jasper.active_speaker.room.fit import BRIEF_FIELDS, From, fit_room, room_brief
from jasper.active_speaker.room.prescription import (
    ROOM_COMPOSED_TOLERANCE_DB, TAPER_VIOLATED, read_room_median, read_room_prescription,
    room_prescription_response_format,
)
from jasper.active_speaker.room.analysis import room_composition
from jasper.active_speaker.takes.round_inputs import round_artifact_dir, round_inputs
from jasper.active_speaker.graph.proof.dynamic_bass import desired_graph_approved, prove_desired_graph
from jasper.active_speaker.tune.candidate import (
    REAR_TOPOLOGY_UNSUPPORTED, candidate_room_peqs, compile_candidate_config,
    prove_candidate_config,
)
from jasper.active_speaker.tune.compile import compile_tuning_graph
from jasper.active_speaker.declaration.preset import SIDES_BY_LAYOUT
from jasper.active_speaker.graph.rear_stage import read_rear_calibration
from jasper.active_speaker.tune.rear_recipe import (
    REAR_MEASURED_PATH_DIFFERS, REAR_RECIPE_GEOMETRY_UNDECLARED, REAR_TAKE_NOT_OPEN_SPACE,
)
from jasper.active_speaker.rounds.bookkeeping import run_bookkeeping
from jasper.active_speaker.tuning_calls import BIN, TUNE
from jasper.audio_measurement.geometry import rig
from jasper.audio_measurement.geometry.rig import DeclaredGeometry
from jasper.active_speaker.room.limits import admit_boost
from jasper.cli import tune, tune_document, tune_fit
from jasper.cli.tune_fit import ALIGNMENT_BRIEF, _alignment_brief
from jasper.platform.biquad import PeqFilter, total_positive_boost_db

from tests.active_speaker_fixtures import (
    _active_topology, _full_range_mono, _full_range_stereo, base_is, declared_graph_fixture, research_design_draft,
    standard_design_draft,
)
from tests.crossover_v2_banked_round import SEAT_GRID_HZ, bank_round_beside, bank_seat_round
from tests.room_median_fixture import analyzed_room_documents as analyzed_room_documents
from tests.run_manifest_fixture import IN_ROOM_CLEARED, manifest_set, write_manifest
from tests.active_speaker.tune.test_active_speaker_measured_crossover_candidate import _candidate
from tests.active_speaker.room.test_crossover_v2_room_prescription import _room_median
from tests.active_speaker.tune.test_crossover_v2_tuning_scope import BASS_EXTENSION
from tests.active_speaker.rear import test_round_views_rear
from tests.active_speaker.graph.test_rear_output_foundation import _one_sided_stereo_cardioid, _rear_pair

SEATS = 5

def _bump(center_hz: float, db: float, octaves: float) -> np.ndarray:
    return db * np.exp(-(np.log2(SEAT_GRID_HZ / center_hz) / octaves) ** 2)


#: A room whose seats agree on a narrow mode, a wide dip and a deep null; and a flat one.
_FEATURED = -30.0 + _bump(60.0, 9.0, 0.08) + _bump(120.0, -6.0, 0.3) + _bump(200.0, -14.0, 0.05)
_FLAT = np.full(SEAT_GRID_HZ.shape, -30.0)


def _bank_room_round(tmp_path: Path, curve: np.ndarray) -> Path:
    """An in-room round banked as a run banks it, its one set the run's base, every seat a little off ``curve``."""
    seats = [curve + 0.3 * (index - SEATS // 2) for index in range(SEATS)]
    source = bank_seat_round(tmp_path / "source", magnitudes_db=seats)
    inputs = round_inputs(source)
    rows = [(row.path, record) for row, record in measurement_documents(inputs.session_dir)]
    write_manifest(source, program="room", groups=[{**manifest_set(rows, cleared_layers=IN_ROOM_CLEARED), "base": True}])
    mark_state(inputs.session_dir, "applied")
    return bank_round_beside(inputs.session_dir, campaign_root=tmp_path / "campaigns", view_runner=run_bookkeeping).path


def _room_round(tmp_path: Path, curve: np.ndarray) -> tuple[Path, Path, str]:
    """The banked round, the tune bank root, and the base tune's fingerprint."""
    root = tmp_path / "candidates"
    base = publish_authored_candidate(replace(_candidate(), analysis={"measurement_status": "unmeasured"}), root=root)
    return _bank_room_round(tmp_path, curve), root, base.fingerprint


def _run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, dict[str, Any]]:
    code = tune.main(list(argv))
    return code, json.loads(capsys.readouterr().out)


def _fit(capsys, room_round, *argv: str) -> tuple[int, dict[str, Any]]:
    bank, root, base = room_round
    return _run(capsys, "fit", "room", "--round", str(bank), "--root", str(root), "--base", base, *argv)


def test_the_room_preview_reads_the_base_beside_the_document(capsys, tmp_path):
    """The residual before is the same preview's residual of the base, which holds no room filter."""
    room_round = bank, root, base = _room_round(tmp_path, _FEATURED)
    fitted, empty = tmp_path / "fitted.json", tmp_path / "empty.json"
    assert _fit(capsys, room_round, "--out", str(fitted))[0] == 0
    empty.write_text(json.dumps({"kind": "jts_prescription", "schema": 1, "base": base, "rationale": "none",
                                 "sections": {"room": {"sides": {"mono": []}}}}))

    def side(path: Path) -> dict[str, Any]:
        _, preview = _run(capsys, "check", str(path), "--preview", "--round", str(bank), "--root", str(root),
                          "--out", str(tmp_path / f"{path.stem}.preview.json"))
        return preview["summary"]["sides"]["mono"]

    after, nothing = side(fitted), side(empty)
    assert after["residual_rms_db_before"] == nothing["residual_rms_db_before"] == nothing["residual_rms_db"]
    assert after["residual_rms_db"] < after["residual_rms_db_before"]


@pytest.mark.parametrize("curve", [pytest.param(_FEATURED, id="featured"), pytest.param(_FLAT, id="flat")])
def test_the_default_fit_writes_a_document_check_accepts_with_no_advisory(capsys, tmp_path, curve):
    room_round = bank, root, _ = _room_round(tmp_path, curve)
    out = tmp_path / "fitted.json"
    code, answer = _fit(capsys, room_round, "--out", str(out))
    assert code == 0, answer
    assert len(json.dumps(answer)) < 8_000
    assert answer["brief"]["boost"] == "none" and answer["cost"]["boost_total_db"] == 0.0
    assert answer["advisories"] == [] and "disclosures" not in answer and set(answer["brief"]) >= {"band_hz", "boost", "max_filters", "leave_hz"}
    assert json.loads(out.read_text())["sections"]["room"] == answer["room"]
    (band,) = answer["predicted"]["brief_band"].values()
    if curve is _FLAT:
        assert answer["cost"]["filters"] == {"mono": 0} and answer["notes"]
    else:
        assert answer["cost"]["filters"]["mono"] > 0 and band["rms_db"]["after"] < band["rms_db"]["before"]
        assert band["largest_peak_db"]["after"] < band["largest_peak_db"]["before"]
    code, checked = _run(capsys, "check", str(out), "--round", str(bank), "--root", str(root))
    assert code == 0, checked
    assert checked["sections"]["room"]["advisories"] == []
    code, preview = _run(capsys, "check", str(out), "--preview", "--round", str(bank), "--root", str(root),
                         "--out", str(tmp_path / "preview.json"))
    assert code == 0, preview
    for row in preview["summary"]["sides"].values():
        del row["residual_rms_db_before"]
    assert (answer["predicted"]["summary"], answer["predicted"].get("extremes")) == (preview["summary"], preview.get("extremes"))
    # The preview's largest residual is the level-normalised curve's own, with no second level offset.
    _, detail = _fit(capsys, room_round, "--detail")
    assert [shlex.split(one["call"])[2] for one in detail["next"]] == ["fit"]  # no document is written yet
    curves, (low, high) = detail["curves"], preview["summary"]["band_hz"]
    inside = [value for hz, value in zip(curves["freqs_hz"], curves["sides"]["mono"]["after_db"]) if low <= hz <= high]
    assert preview["extremes"]["mono"]["largest_residual"]["db"] == round(max(inside, key=abs), 2)
    calls = [shlex.split(one["call"]) for one in answer["next"][:2]]
    assert [words[:2] for words in calls] == [["sudo", f"{BIN}/{TUNE}"]] * 2
    parsed = [tune.build_parser(resolve_rounds=False).parse_args(words[2:]) for words in calls]
    assert [(one.verb, one.document, one.root) for one in parsed] == [
        (verb, str(out), str(root)) for verb in ("check", "save")]


def test_a_brief_past_the_thresholds_is_fitted_and_carries_the_doors_advisories(capsys, tmp_path):
    room_round = bank, root, _ = _room_round(tmp_path, _FEATURED)
    out = tmp_path / "fitted.json"
    code, answer = _fit(capsys, room_round, "--brief", '{"boost": "any", "max_boost_db": 12, "max_total_boost_db": 20}',
                        "--out", str(out))
    assert code == 0, answer
    assert answer["advisories"]
    code, checked = _run(capsys, "check", str(out), "--round", str(bank), "--root", str(root))
    assert checked["sections"]["room"]["advisories"] == answer["advisories"]


def test_a_brief_of_the_wrong_shape_is_refused_by_field(capsys, tmp_path):
    room_round = _room_round(tmp_path, _FLAT)
    for brief, field, failed in [
        ('{"bogus": 1}', "bogus", None),
        ('{"band_hz": [300, 100]}', "band_hz", {"value": 300.0, "limit": 100.0}),
        ('{"max_filters": -1}', "max_filters", {"value": -1, "limit": 0}),
        ('{"max_filters": 2.5}', "max_filters", None),
        ('{"boost": "maybe"}', "boost", None),
        ('{"leave_hz": [[50]]}', "leave_hz", None),
        ('[1]', "brief", None),
        ('not json', "brief", None),
    ]:
        code, answer = _fit(capsys, room_round, "--brief", brief)
        assert (code, answer["code"], answer["evidence"]["field"]) == (2, "fit_brief_malformed", field), brief
        assert answer.get("failed") == failed, brief
        assert answer["next"][0]["call"].startswith(f"sudo {BIN}/{TUNE} fit room"), brief
        assert {"--root", "--base"} <= set(shlex.split(answer["next"][0]["call"])), brief


@pytest.mark.parametrize("stage", ["room", "driver", "alignment", "bass"])
def test_each_stage_s_help_lists_every_field_its_brief_reader_takes(capsys, tmp_path, stage):
    """``fit <stage> --help`` names each field the stage's default brief holds, and ``fit --help`` names none."""
    median = read_room_median(_room_median())
    contract = {"advisory_thresholds": {**room_prescription_response_format()["advisory_thresholds"],
                                        "band_hz": list(median.band_hz), **room_analysis_bounds(median)},
                "bounds": room_prescription_response_format()["bounds"]}
    fields = {"room": lambda: room_brief(None, contract, ("mono",))[0], "driver": brief_defaults,
              "alignment": lambda: _alignment_brief({}), "bass": lambda: BASS_BRIEF}[stage]()
    with pytest.raises(SystemExit):
        tune.main(["fit", stage, "--help"])
    shown = {line.split(":")[0].strip() for line in capsys.readouterr().out.split("BRIEF")[1].split("EXAMPLE")[0].splitlines()[1:]}
    with pytest.raises(SystemExit):
        tune.main(["fit", "--help"])

    assert shown - {"", "<role>"} == set(fields) and "BRIEF" not in capsys.readouterr().out


def test_an_empty_brief_holds_the_defaults_the_help_prints():
    """The help's table is the brief readers' own: an empty brief fills each fixed room default from it, and a
    driver brief with nothing named is the help's vocabulary's own values."""
    median = read_room_median(_room_median())
    contract = {"advisory_thresholds": {**room_prescription_response_format()["advisory_thresholds"],
                                        "band_hz": list(median.band_hz), **room_analysis_bounds(median)},
                "bounds": room_prescription_response_format()["bounds"]}
    room, _ = room_brief({}, contract, ("mono",))
    fixed = {field: default for field, (_, default) in BRIEF_FIELDS.items() if not isinstance(default, From)}

    assert fixed and {field: room[field] for field in fixed} == fixed and set(room) == set(BRIEF_FIELDS)
    whole, briefs = driver_brief({}, {"woofer": HELP_VOCABULARY})
    assert {**whole, **briefs["woofer"]} == brief_defaults() and whole == {"trims": "keep"}
    assert _alignment_brief({}) == {name: default for name, _, default in ALIGNMENT_BRIEF}


def test_a_band_outside_the_coverage_fits_nothing_and_says_so(capsys, tmp_path):
    code, answer = _fit(capsys, _room_round(tmp_path, _FEATURED), "--brief", '{"band_hz": [5, 10]}')
    assert code == 0, answer
    assert answer["cost"]["filters"] == {"mono": 0} and any("coverage" in note for note in answer["notes"])


def test_no_room_median_is_refused_with_the_call_schema_names(capsys, monkeypatch):
    base_is(monkeypatch, _candidate())
    code, answer = _run(capsys, "fit", "room")
    assert code == 1
    _, schema = _run(capsys, "schema", "room")
    assert (answer["code"], answer["next"]) == (schema["reason"], schema["next"])
    words = shlex.split(answer["next"][0]["call"])
    assert words[0] == "sudo" and words[1].startswith(f"{BIN}/")


def _random_brief(rng: random.Random, coverage: tuple[float, float]) -> dict[str, Any]:
    low = rng.uniform(coverage[0] * 0.8, 100.0)
    brief: dict[str, Any] = {
        "band_hz": [low, rng.uniform(low * 1.5, coverage[1] * 1.2)], "boost": rng.choice(["none", "admitted", "any"]),
        "max_filters": rng.randint(0, 10), "max_cut_db": rng.uniform(0.0, 15.0), "max_boost_db": rng.uniform(0.0, 9.0),
        "max_total_boost_db": rng.uniform(0.0, 12.0), "stop_at_db": rng.uniform(0.2, 3.0),
    }
    q_low = rng.uniform(0.5, 4.0)
    brief["q_range"] = [q_low, rng.uniform(q_low + 0.1, 10.0)]
    leave_low = rng.uniform(*coverage)
    brief["leave_hz"] = [[leave_low, leave_low * rng.uniform(1.05, 2.0)]] if rng.random() < 0.5 else []
    return brief


def test_a_fit_never_breaks_its_brief_nor_draws_a_shape_refusal():
    raw = _room_median()
    median = read_room_median(raw)
    contract = {"advisory_thresholds": {**room_prescription_response_format()["advisory_thresholds"],
                                        "band_hz": list(median.band_hz), **room_analysis_bounds(median)},
                "bounds": room_prescription_response_format()["bounds"]}
    thresholds = contract["advisory_thresholds"]
    rng = random.Random(6400)
    for index in range(60):
        raw_brief = _random_brief(rng, median.band_hz)
        if index % 2:
            # Half keep the door's own caps: the door then discloses nothing for the result.
            del raw_brief["max_cut_db"], raw_brief["max_boost_db"]
        brief, _ = room_brief(raw_brief, contract, ("mono",))
        (filters,) = fit_room(brief, median, thresholds).sides.values()
        assert len(filters) <= brief["max_filters"]
        for entry in filters:
            assert brief["band_hz"][0] <= entry["freq"] <= brief["band_hz"][1]
            assert not any(low <= entry["freq"] <= high for low, high in brief["leave_hz"])
            assert brief["q_range"][0] <= entry["q"] <= brief["q_range"][1]
            assert brief["boost"] != "none" or entry["gain"] <= 0.0
        assert total_positive_boost_db(PeqFilter(**entry) for entry in filters) <= brief["max_total_boost_db"] + 1e-9
        # The brief's caps bound the combined response as the door composes it, within the door's slack.
        door = room_composition({"mono": filters}, median, np.asarray(thresholds["cut_floor_db"]))
        combined, slack = door.composed_db["mono"], ROOM_COMPOSED_TOLERANCE_DB + 1e-9
        assert np.all(combined >= door.cut_floor_db * brief["max_cut_db"] / -min(thresholds["cut_floor_db"]) - slack)
        assert np.all(combined <= door.boost_cap_db * brief["max_boost_db"] / thresholds["max_filter_boost_db"] + slack)
        judged = read_room_prescription(
            {"artifact_schema_version": 1, "kind": "jts_room_prescription", "sides": {"mono": filters}},
            room_median=median, room_median_sha256="a" * 64, round_id="round-7", sides=("mono",))
        if index % 2:
            assert not judged.cut_beyond_spread_db
            assert TAPER_VIOLATED not in {advisory.code for advisory in judged.advisories}


#: (topology, its draft, the mono topology of the same drivers) for each two-sided layout.
_TWO_SIDED = {
    "full_range_stereo": (_full_range_stereo, lambda topology: research_design_draft(topology, None), _full_range_mono),
    "active_stereo_2way": (lambda: _active_topology("stereo", "active_2_way"), standard_design_draft,
                           lambda: _active_topology("mono", "active_2_way")),
}


@pytest.mark.parametrize("make_topology, equal", [(_full_range_stereo, True), (_full_range_mono, None)])
def test_the_room_schema_says_a_two_sided_speakers_lists_must_be_equal(tmp_path, capsys, monkeypatch, make_topology,
                                                                      equal):
    topology = make_topology()
    _, base = declared_graph_fixture(topology, research_design_draft(topology, None))
    base_is(monkeypatch, base)
    bank = _bank_room_round(tmp_path, _FEATURED)
    artifact_dir, _ = round_artifact_dir(round_inputs(bank).session_dir)
    (artifact_dir / "candidate.json").write_text(json.dumps(base.to_dict()))
    code, answer = _run(capsys, "schema", "room", "--round", str(bank))
    assert code == 0, answer
    assert answer["bounds"]["sides"] == list(SIDES_BY_LAYOUT[base.source_preset.channel_map.layout])
    assert answer["bounds"].get("sides_must_be_equal") is equal


@pytest.mark.parametrize("bass", [False, True], ids=["room", "room_and_bass"])
@pytest.mark.parametrize("layout", sorted(_TWO_SIDED))
def test_a_two_sided_room_tune_plays_one_list_on_both_sides_charged_as_on_mono(tmp_path, capsys, monkeypatch, layout, bass):
    """One list on program channels 0 and 1 before the split, proved, and charged as the same list on mono (ADR-0467)."""
    monkeypatch.setenv("JASPER_ACTIVE_SPEAKER_SESSIONS_DIR", str(tmp_path / "sessions"))
    make_topology, make_draft, make_mono = _TWO_SIDED[layout]
    draft = make_draft(topology := make_topology())
    declaration, base = declared_graph_fixture(topology, draft)
    root, out = tmp_path / "candidates", tmp_path / "fitted.json"
    room_round = _bank_room_round(tmp_path, _FEATURED), root, publish_authored_candidate(base, root=root).fingerprint
    assert _fit(capsys, room_round, "--brief", '{"boost": "any"}', "--out", str(out))[0] == 0
    on = ("--round", str(room_round[0]), "--root", str(root))
    assert _run(capsys, "check", str(out), *on)[0] == 0
    code, saved = _run(capsys, "save", str(out), *on)
    assert code == 0, saved
    tuned = find_banked_candidate(saved["candidate_fingerprint"], root=root).candidate
    candidate = replace(tuned, bass_extension=BASS_EXTENSION) if bass else tuned
    (filters,) = {json.dumps(side) for side in candidate.room_correction["sides"].values()}
    graph_text = compile_tuning_graph(declaration, candidate=candidate)
    graph = yaml.safe_load(graph_text)
    room = [step for step in graph["pipeline"] if any(name.startswith("room_peq") for name in step.get("names", ()))]
    assert [(step["channels"], len(step["names"])) for step in room] == [([0, 1], len(json.loads(filters)))]
    assert graph["devices"]["volume_limit"] == 0.0
    prove_candidate_config(candidate, compile_candidate_config(
        candidate, playback_device="null", room_peqs=candidate_room_peqs(candidate)))
    proof = prove_desired_graph(topology, graph_text,
                                snapshot=recomposition_snapshot_for(candidate, declaration=declaration, design_draft=draft))
    assert desired_graph_approved(proof), proof.issues
    mono_topology = make_mono()
    _, mono = declared_graph_fixture(mono_topology, make_draft(mono_topology))
    on_mono = replace(mono, bass_extension=candidate.bass_extension,
                      room_correction={**candidate.room_correction, "sides": {"mono": json.loads(filters)}})
    assert program_charge_db(candidate) == program_charge_db(on_mono) > program_charge_db(replace(candidate, room_correction={}))


def test_the_room_facts_list_the_features_of_the_curve_the_fit_cuts(capsys, tmp_path):
    """Each default filter of 3 dB or more sits on a facts feature, signed against the fitted median's 0 dB, and
    each dip carries the boost rule's verdict there."""
    room_round = bank, _, _ = _room_round(tmp_path, _FEATURED)
    _, facts = _run(capsys, "facts", "--round", str(bank))
    _, fitted = _fit(capsys, room_round)
    room, = facts["facts"]["rooms"]
    rows = [dict(zip(room["features"]["columns"], row)) for row in room["features"]["rows"]]
    median = read_room_median(json.loads((bank / "packet.json").read_text())["room"][0]["median"])
    by_hz = {row["hz"]: row for row in rows}
    cuts = [entry for entry in fitted["room"]["sides"]["mono"] if abs(entry["gain"]) >= 3.0]
    assert cuts
    for entry in cuts:
        index = int(np.argmin(np.abs(median.freqs_hz - entry["freq"])))
        assert by_hz[round(entry["freq"], 2)]["db"] == round(float(median.median_db[index]), 2) > 0
    for row in rows:
        finding = admit_boost(row["hz"], freqs_hz=median.freqs_hz, median_db=median.median_db,
                              deviations_db=median.deviations_db, n_positions=median.n_positions)
        verdict = {"admitted": finding.admitted, **({} if finding.admitted else {"reason": finding.reason})}
        assert (row["boost"] or {}).items() >= verdict.items() if row["db"] < 0 else row["boost"] is None


def test_a_dip_judged_at_another_dips_bottom_names_that_bottom(capsys, tmp_path, monkeypatch):
    """A broad dip joined by a saddle at or below -3 dB to a deeper null takes the null's verdict, and its facts
    cell says where it was judged; the null's own cell carries no such key. The schema row says the same."""
    base_is(monkeypatch, _candidate())
    bank = _bank_room_round(tmp_path, -30.0 + _bump(70.0, -12.0, 0.08) + _bump(90.0, -6.0, 0.25))
    _, facts = _run(capsys, "facts", "--round", str(bank))
    room, = facts["facts"]["rooms"]
    (deep_hz, deep), (shallow_hz, shallow) = ((row[0], row[-1]) for row in room["features"]["rows"])
    assert "evaluated_at_hz" not in deep and deep["reason"] == "dip_too_deep"
    assert shallow == {**deep, "evaluated_at_hz": deep_hz}
    _, schema = _run(capsys, "schema", "room", "--round", str(bank))
    rows = {row["freq_hz"]: row["evaluated_at_hz"] for row in schema["advisory_thresholds"]["admit_boost"]}
    assert rows == {deep_hz: deep_hz, shallow_hz: deep_hz}


#: The worked cabinet of ADR-0479: 0.20 m wide, 0.35 m high, 0.22 m deep, no toe-in, 0.3 m from the wall.
_CABINET = DeclaredGeometry(speaker_height_m=0.84, mic_height_m=0.84, distance_m=2.0, cabinet_width_m=0.2,
                            cabinet_height_m=0.35, cabinet_depth_m=0.22, toe_in_degrees=0.0, cabinet_back_wall_m=0.3)


def _declared(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, geometry: DeclaredGeometry | None = _CABINET,
              topology: Any = None) -> None:
    """A mono cardioid speaker (or ``topology``) whose declared rig is ``geometry``, its declared tune the base."""
    preset, cardioid = _rear_pair("mono")
    for module in (tune_fit, tune_document):
        monkeypatch.setattr(module, "load_output_topology", lambda: topology or cardioid)
    base_is(monkeypatch, _candidate(preset=preset))
    path = tmp_path / "measurement_geometry.json"
    monkeypatch.setattr(rig, "DEFAULT_PATH", str(path))
    if geometry is not None:
        geometry.save(path)


def test_fit_rear_writes_the_cabinets_recipe_that_check_accepts(capsys, tmp_path, monkeypatch):
    """No round, no microphone, no hand edit: the declared cabinet gives the brief, the section, and a verdict."""
    _declared(tmp_path, monkeypatch)
    out = tmp_path / "tune.json"
    code, fitted = _run(capsys, "fit", "rear", "--out", str(out))
    assert code == 0
    assert {key: one["value"] for key, one in fitted["brief"].items()} == {
        "path_m": 0.426, "r": 1.0, "handover_hz": 100.0, "top_hz": 335.4851, "level_db": 0.0}
    assert "brief" not in {one["from"] for one in fitted["brief"].values()}
    assert (fitted["sides"], fitted["delay"], fitted["null_degrees"], fitted["advisories"]) == (
        1, {"ms": 1.25, "samples": 60}, 180.0, [])
    section = json.loads(out.read_text())["sections"]["rear_calibration"]
    assert section == fitted["rear_calibration"]
    read_rear_calibration(section, sample_rate=section["sample_rate_hz"])
    assert [shlex.split(one["call"])[2:] for one in fitted["next"]] == [["check", str(out)], ["save", str(out)]]
    code, verdict = _run(capsys, "check", str(out))
    assert (code, verdict["sections"]["rear_calibration"]["status"]) == (0, "accepted")


def test_a_brief_field_replaces_the_recipes_number_and_says_so(capsys, tmp_path, monkeypatch):
    _declared(tmp_path, monkeypatch)
    code, fitted = _run(capsys, "fit", "rear", "--brief", '{"r": 0.6}')
    assert code == 0
    assert fitted["brief"]["r"] == {"value": 0.6, "from": "brief"}
    assert fitted["brief"]["path_m"]["from"] != "brief"
    assert (fitted["brief"]["top_hz"]["value"], fitted["delay"], fitted["null_degrees"]) == (
        400.0, {"ms": 0.75, "samples": 36}, 126.9)


@pytest.mark.parametrize("gap_ms,back_wall_m,brief,path,level,codes", [
    pytest.param(1.24, 1.2, None, (0.4253, "measured"), (-2.0, "measured"), [], id="open_space"),
    pytest.param(1.24, 1.2, "no_cabinet", (0.4253, "measured"), (-2.0, "measured"), [], id="no_cabinet_sizes"),
    pytest.param(0.8, 1.2, None, (0.2744, "measured"), (-2.0, "measured"), [REAR_MEASURED_PATH_DIFFERS],
                 id="open_space_path_differs"),
    pytest.param(1.24, 0.3, None, (0.426, "computed"), (0.0, "computed"), [REAR_TAKE_NOT_OPEN_SPACE], id="wall_0_3_m"),
    pytest.param(1.24, 1.2, '{"path_m": 0.5}', (0.5, "brief"), (-2.0, "measured"), [], id="typed_path_wins"),
])
def test_an_open_space_pair_round_replaces_the_computed_path_and_level(
    capsys, tmp_path, monkeypatch, gap_ms, back_wall_m, brief, path, level, codes,
):
    """The rear woofer, inverted and 2 dB down, arrives ``gap_ms`` after the front at the on-axis microphone."""
    sizes = {name: None for name in ("cabinet_width_m", "cabinet_height_m", "cabinet_depth_m")}
    _declared(tmp_path, monkeypatch, replace(_CABINET, **sizes) if brief == "no_cabinet" else _CABINET)
    brief = None if brief == "no_cabinet" else brief
    monkeypatch.setattr(test_round_views_rear, "_PAIR_GAP_MS", gap_ms)
    pair = test_round_views_rear.pair_round(tmp_path)
    replace(_CABINET, cabinet_back_wall_m=back_wall_m).save(pair / "declared-geometry.json")
    code, fitted = _run(capsys, "fit", "rear", "--round", str(pair), *(("--brief", brief) if brief else ()))
    sources = {"measured": f"measured, round {pair.name}", "brief": "brief"}
    assert code == 0
    for key, (value, source) in (("path_m", path), ("level_db", level)):
        assert fitted["brief"][key]["value"] == pytest.approx(value, abs=0.002)
        assert fitted["brief"][key]["from"] == sources.get(source, fitted["brief"][key]["from"])
        assert (fitted["brief"][key]["from"] in sources.values()) == (source != "computed")
    basis = fitted["rear_calibration"]["basis"]
    assert basis["source"] == ("geometry" if back_wall_m < 1.0 else "measured")
    assert [one["code"] for one in fitted["advisories"]] == codes
    if back_wall_m < 1.0:
        assert "measured" not in fitted
        assert fitted["advisories"][0]["at"]["gap_ms"] == pytest.approx(gap_ms, abs=0.02)
    else:
        assert (fitted["measured"]["round_id"], fitted["measured"]["computed_path_m"]) == (
            pair.name, None if basis["cabinet_width_m"] is None else 0.426)
        assert fitted["measured"]["gap_ms"] == pytest.approx(gap_ms, abs=0.02)
        assert fitted["delay"]["ms"] == pytest.approx(basis["r"] * basis["path_m"] / 0.343, abs=0.03)


@pytest.mark.parametrize("geometry,topology,brief,expected", [
    pytest.param(replace(_CABINET, cabinet_width_m=None), None, None,
                 (1, REAR_RECIPE_GEOMETRY_UNDECLARED, {"missing": ["cabinet_width_m"]}), id="cabinet_width_undeclared"),
    pytest.param(_CABINET, _active_topology("mono", "active_2_way"), None,
                 (1, REAR_TOPOLOGY_UNSUPPORTED, {}), id="not_a_cardioid_speaker"),
    pytest.param(_CABINET, _one_sided_stereo_cardioid()[1], None,
                 (1, REAR_TOPOLOGY_UNSUPPORTED, {}), id="one_side_not_a_cabinet"),
    pytest.param(_CABINET, None, '{"top_hz": 0}', (2, "fit_brief_malformed", {"field": "top_hz"}), id="brief_malformed"),
])
def test_fit_rear_refuses_by_code(capsys, tmp_path, monkeypatch, geometry, topology, brief, expected):
    _declared(tmp_path, monkeypatch, geometry, topology)
    code, refused = _run(capsys, "fit", "rear", *(("--brief", brief) if brief else ()))
    assert (code, refused["code"]) == expected[:2]
    assert refused.get("evidence", {}).items() >= expected[2].items()
    if expected[1] == REAR_RECIPE_GEOMETRY_UNDECLARED:
        # set keeps every stored field, so the call asks for the missing one alone.
        assert shlex.split(refused["next"][0]["call"])[-3:] == ["set", "--cabinet-width-mm", "<mm>"]
        assert refused["next"][0]["person"] == CABINET_SET.person
