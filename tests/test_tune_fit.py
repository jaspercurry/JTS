# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""``jts-tune fit room``: code fits room filters to the model's brief; ``check`` judges what it wrote."""

from __future__ import annotations

import json
import random
import shlex
from dataclasses import replace
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from jasper.active_speaker.bundles import mark_state
from jasper.active_speaker.candidate_bank import publish_authored_candidate
from jasper.active_speaker.crossover_v2.prescription_contract import room_analysis_bounds
from jasper.active_speaker.crossover_v2.record_index import measurement_documents
from jasper.active_speaker.crossover_v2.room_fit import fit_room, room_brief
from jasper.active_speaker.crossover_v2.room_prescription import (
    ROOM_COMPOSED_TOLERANCE_DB, TAPER_VIOLATED, read_room_median, read_room_prescription,
    room_prescription_response_format,
)
from jasper.active_speaker.crossover_v2.room_analysis import room_composition
from jasper.active_speaker.crossover_v2.round_inputs import round_inputs
from jasper.active_speaker.round_bank import bank_round
from jasper.active_speaker.round_bookkeeping import run_bookkeeping
from jasper.active_speaker.tuning_calls import BIN, TUNE
from jasper.cli import tune
from jasper.platform.biquad import PeqFilter, total_positive_boost_db

from tests.crossover_v2_banked_round import SEAT_GRID_HZ, bank_seat_round
from tests.room_median_fixture import analyzed_room_documents as analyzed_room_documents
from tests.run_manifest_fixture import IN_ROOM_CLEARED, manifest_set, write_manifest
from tests.test_active_speaker_measured_crossover_candidate import _candidate
from tests.test_crossover_v2_room_prescription import _room_median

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
    absent = {name: tmp_path / "absent" / name for name in (
        "design_draft_path", "applied_profile_path", "repeat_floor_path", "declared_geometry_path", "statefile_path")}
    return bank_round(inputs.session_dir, campaign_root=tmp_path / "campaigns", state_path=inputs.state_path,
                      view_runner=run_bookkeeping, **absent).path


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
    assert (answer["predicted"]["summary"], answer["predicted"].get("extremes")) == (preview["summary"], preview.get("extremes"))
    # The preview's largest residual is the level-normalised curve's own, with no second level offset.
    _, detail = _fit(capsys, room_round, "--detail")
    curves, (low, high) = detail["curves"], preview["summary"]["band_hz"]
    inside = [value for hz, value in zip(curves["freqs_hz"], curves["sides"]["mono"]["after_db"]) if low <= hz <= high]
    assert preview["extremes"]["mono"]["largest_residual"]["db"] == round(max(inside, key=abs), 2)
    words = shlex.split(answer["next"][0]["call"])
    assert words[:2] == ["sudo", f"{BIN}/{TUNE}"]
    parsed = tune.build_parser(resolve_rounds=False).parse_args(words[2:])
    assert (parsed.verb, parsed.document, parsed.root) == ("check", str(out), str(root))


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


def test_a_band_outside_the_coverage_fits_nothing_and_says_so(capsys, tmp_path):
    code, answer = _fit(capsys, _room_round(tmp_path, _FEATURED), "--brief", '{"band_hz": [5, 10]}')
    assert code == 0, answer
    assert answer["cost"]["filters"] == {"mono": 0} and any("coverage" in note for note in answer["notes"])


def test_no_room_median_is_refused_with_the_call_schema_names(capsys):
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
                                        "band_hz": list(median.band_hz), **room_analysis_bounds(median, {})},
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
