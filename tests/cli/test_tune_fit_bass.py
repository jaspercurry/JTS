# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""``jts-tune fit bass``: the price list of targets from the box fit, and the section the engineer's two choices
make; the door judges it."""

from __future__ import annotations

import json
import shlex
from functools import partial
from pathlib import Path
from typing import Any

import pytest

from jasper.active_speaker.takes.round_inputs import PACKET_FILENAME
from jasper.active_speaker.plan.programs import PURPOSE_REFERENCE, near_field_drivers, preset
from jasper.active_speaker.graph.rear_stage import KIND, SCHEMA, chain, combo
from jasper.cli import tune, tune_fit

from tests.active_speaker_fixtures import (
    _active_topology, _full_range_mono, _full_range_stereo, mono_output_topology, standard_design_draft,
)
from tests.cli.test_tune_facts import _bass_take
from tests.active_speaker.tune.test_tune_fit import _FEATURED, _FLAT, _bank_room_round, _room_round
from tests.cli.test_tune_walk import DOCUMENT, _Walk, _speaker, _status

#: Two seat takes' sealed-box fits: corner Hz, Q. Their median is 62 Hz, Q 0.95.
_FITS = ((60.0, 0.9), (64.0, 1.0))


def _with_bass(bank: Path, fits: tuple[tuple[float, float], ...] = _FITS) -> Path:
    """The banked round, its packet holding one bass set of a seat take per fit."""
    packet = json.loads((bank / PACKET_FILENAME).read_text())
    packet["bass"] = [{"set_id": "bass-set", "takes": [_bass_take(f"b{index}", corner, q, "seat")
                                                       for index, (corner, q) in enumerate(fits)]}]
    (bank / PACKET_FILENAME).write_text(json.dumps(packet))
    return bank


@pytest.fixture
def bass_round(tmp_path: Path) -> tuple[Path, Path, str]:
    bank, root, base = _room_round(tmp_path, _FLAT)
    return _with_bass(bank), root, base


def _fit(capsys, bass_round, brief: dict[str, Any] | None = None, *argv: str) -> tuple[int, dict[str, Any]]:
    bank, root, base = bass_round
    code = tune.main(["fit", "bass", "--round", str(bank), "--root", str(root), "--base", base,
                      *(("--brief", json.dumps(brief)) if brief is not None else ()), *argv])
    return code, json.loads(capsys.readouterr().out)


def test_the_walk_from_the_room_facts_prices_targets_then_writes_the_section_beside_the_room(
        tmp_path, monkeypatch, capsys):
    """status -> the room facts -> fit bass (the price list) -> the call form, its two choices filled -> check:
    every call a ``next`` of the answer before, the brief's choices and the document's name apart; the room fit's
    section stays."""
    _speaker(tmp_path, monkeypatch, _full_range_stereo())
    _with_bass(_bank_room_round(tmp_path, _FEATURED))
    walk = _Walk(capsys, tmp_path / "work" / "tune.json")
    walk.call(["status"])
    facts = walk.next("facts")
    walk.call(["fit", "room", "--round", facts["round"]["id"], "--out", str(walk.document)])

    prices = walk.next("fit", having=" bass ")
    target = prices["table"]["rows"][2][0]
    form = prices["next"][0]["call"].replace("<hz>", f"{target:g}").replace("<dBFS>", "-18").replace(
        DOCUMENT, str(walk.document))
    fitted = walk.call(shlex.split(form)[2:])
    verdict = walk.next("check", having=str(walk.document))

    assert walk.verbs == ["status", "facts", "fit", "fit", "fit", "check"]
    assert [shlex.split(one["call"])[2:4] for one in facts["next"][:2]] == [["fit", "bass"], ["fit", "room"]]
    assert (prices["bass"], prices["needs"], prices["source"]["n_fits"]) == (None, ["target_hz", "threshold_dbfs"], 2)
    assert prices["table"]["rows"][0] == [prices["source"]["hz"], 0.0]
    assert fitted["sections"] == ["bass", "room"]
    assert fitted["bass"]["linkwitz_transform"]["target_hz"] == target
    assert verdict["sections"]["bass"]["status"] == "accepted"


@pytest.mark.parametrize("topology,leads", [
    (mono_output_topology, ["plan", "fit"]), (partial(_active_topology, "stereo", "active_2_way"), ["plan", "fit"]),
    (_full_range_stereo, ["fit"]), (_full_range_mono, ["fit"]),
], ids=["active", "active_stereo", "normal", "normal_mono"])
def test_a_typed_source_q_above_the_ceiling_is_the_doors_refusal_and_leads_to_the_box_s_own_numbers(
        tmp_path, monkeypatch, capsys, topology, leads):
    """A stereo pair plays a driver alone only on the side that the run names (ADR-0482). A normal speaker is sent to
    no near-field run."""
    _speaker(tmp_path, monkeypatch, topology())
    (tmp_path / "draft.json").write_text(json.dumps(standard_design_draft(mono_output_topology())))
    _with_bass(_bank_room_round(tmp_path, _FLAT))
    room = _status(capsys)["stages"]["room"]["round"]

    assert tune.main(["fit", "bass", "--round", room, "--brief", '{"source": {"hz": 84, "q": 1.8}}']) == 1
    refused = json.loads(capsys.readouterr().out)
    words = [shlex.split(one["call"])[2:] for one in refused["next"]]

    assert (refused["code"], refused["evidence"]["at"], refused["failed"]) == (
        "bass_linkwitz_transform_invalid", "linkwitz_transform.source_q",
        {"value": 1.8, "limit": 1.5, "unit": "Q"})
    assert [one[0] for one in words] == leads
    assert json.loads(words[-1][-1].replace("<hz>", "60").replace("<q>", "0.8")) == {"source": {"hz": 60, "q": 0.8}}
    if leads[0] == "plan":
        assert preset(words[0][2]).purposes == (PURPOSE_REFERENCE,)
        assert all(pose.near_field for pose in preset(words[0][2]).poses)
        run = tune.build_parser(resolve_rounds=False).parse_args(words[0])
        assert near_field_drivers(topology(), run.side or "")


def test_a_take_the_median_leaves_out_is_named_with_its_reason(tmp_path, capsys):
    bank, root, base = _room_round(tmp_path, _FLAT)
    left_out = {"b1": {"reason": "coverage_short", "at_bound": ["source_q"]}}

    _, prices = _fit(capsys, (_with_bass(bank, (*_FITS[:1], (101.0, 1.88))), root, base))
    _, refused = _fit(capsys, (_with_bass(bank, ((101.0, 1.88),)), root, base))

    assert (prices["source"]["n_fits"], prices["source"]["unfitted"]) == (1, left_out)
    assert (refused["code"], refused["evidence"]["unfitted"]) == ("fit_no_bass_fit", {"b0": left_out["b1"]})


def test_the_section_is_the_one_a_person_writes_by_hand(capsys, bass_round):
    code, fitted = _fit(capsys, bass_round, {"target_hz": 40, "target_q": 0.6, "threshold_dbfs": -20})

    assert code == 0
    assert fitted["bass"] == {
        "linkwitz_transform": {"source_hz": 62.0, "source_q": 0.95, "target_hz": 40, "target_q": 0.6},
        "detector_lowpass_hz": 62, "delta_highpass_hz": 31.7, "compressor_threshold_dbfs": -20,
        "compressor_factor": 10.0, "compressor_attack_s": 0.01, "compressor_release_s": 0.25}


def _rear(bass_gain_db: float, *, muted: bool = False) -> dict[str, Any]:
    """A rear stage whose bass branch is in phase, ``bass_gain_db`` by a flat shelf, under a 114 Hz LR4 low-pass; the
    cancellation branch muted. Far below 114 Hz the rear woofer's channel runs ``bass_gain_db`` over the front's."""
    return {"kind": KIND, "schema": SCHEMA, "sample_rate_hz": 48000, "direct_allpass": [{"freq": 300.0, "q": 0.7}],
            "rear": {"bass": chain(0.0, 0.0, [combo("LinkwitzRileyLowpass", 114.0, 4), {"type": "Biquad", "parameters": {
                "type": "Lowshelf", "freq": 16000.0, "q": 0.7071, "gain": bass_gain_db}}]),
                     "cancellation": {**chain(0.0, 1.0, [], inverted=True), "muted": True}},
            "rear_muted": muted, "basis": {}}


@pytest.mark.parametrize("rear,excess,origin", [
    (None, 0.0, None), (_rear(0.0), 0.0, "document"), (_rear(3.0), 3.0, "document"),
    (_rear(3.0, muted=True), 0.0, "document")],
    ids=["no rear stage", "equal levels", "a rear branch 3 dB over the front", "a muted rear"])
def test_the_threshold_gives_up_the_rear_woofers_excess_over_the_front(capsys, bass_round, tmp_path, rear, excess, origin):
    """The detector reads the front; the rear channel's peak over it below the detector corner comes off the typed
    threshold, read from the rear stage the written document composes."""
    out = tmp_path / "tune.json"
    if rear is not None:
        out.write_text(json.dumps({"kind": "jts_prescription", "schema": 1, "rationale": "rear",
                                   "sections": {"rear_calibration": rear}}))
    code, fitted = _fit(capsys, bass_round, {"target_hz": 40, "threshold_dbfs": -20}, "--out", str(out))

    assert code == 0
    assert (fitted["rear_excess"]["db"], fitted["rear_excess"]["from"]) == (pytest.approx(excess, abs=0.1), origin)
    assert fitted["bass"]["compressor_threshold_dbfs"] == pytest.approx(-20 - excess, abs=0.1)
    assert json.loads(out.read_text())["sections"]["bass"] == fitted["bass"]


def test_the_fits_advisories_are_the_doors_verdict_on_its_section(capsys, bass_round, tmp_path):
    bank, root, _ = bass_round
    out = tmp_path / "bass.json"
    code, fitted = _fit(capsys, bass_round, {"target_hz": 30, "threshold_dbfs": -70}, "--out", str(out))
    assert code == 0
    assert tune.main(["check", str(out), "--round", str(bank), "--root", str(root)]) == 0
    verdict = json.loads(capsys.readouterr().out)["sections"]["bass"]["advisories"]

    assert fitted["advisories"] == verdict and {one["code"] for one in verdict} > {"bass_fit_assumes_sealed"}


def test_a_detector_below_the_ladders_default_high_pass_still_makes_the_section_check_accepts(capsys, bass_round, tmp_path):
    """The price list never decides whether the brief's own section is made."""
    bank, root, _ = bass_round
    out = tmp_path / "bass.json"
    code, fitted = _fit(capsys, bass_round, {"target_hz": 20, "threshold_dbfs": -18, "detector_lowpass_hz": 30},
                        "--out", str(out))

    assert (code, fitted["bass"]["detector_lowpass_hz"], fitted["bass"]["delta_highpass_hz"]) == (0, 30, 15.9)
    assert tune.main(["check", str(out), "--round", str(bank), "--root", str(root)]) == 0
    capsys.readouterr()


@pytest.mark.parametrize("brief,code,reason,evidence,failed", [
    ({"nope": 1}, 2, "fit_brief_malformed", {"field": "nope"}, None),
    ({"target_q": "deep"}, 2, "fit_brief_malformed", {"field": "target_q", "value": "deep"}, None),
    ({"threshold_dbfs": 3}, 2, "fit_brief_malformed", {"field": "threshold_dbfs"}, {"value": 3, "limit": 0.0}),
    ({"source": {"take": "zz"}}, 2, "fit_brief_malformed", {"field": "source", "valid": ["b0", "b1"]}, None),
    ({"target_hz": 70, "threshold_dbfs": -18}, 1, "bass_linkwitz_transform_invalid",
     {"at": "linkwitz_transform.target_hz", "section": "bass"}, {"value": 70, "limit": 62.0, "unit": "Hz"}),
    ({"source": {"hz": 62, "q": 1e-7}}, 1, "bass_linkwitz_transform_invalid",
     {"at": "linkwitz_transform.source_q"}, {"value": 1e-7, "limit": 1e-6, "unit": "Q"}),
    ({"target_hz": 40, "threshold_dbfs": -18, "detector_lowpass_hz": 300}, 1,
     "bass_detector_lowpass_hz_invalid", {"field": "detector_lowpass_hz"}, {"value": 300.0, "limit": 200.0, "unit": "Hz"}),
], ids=["unknown key", "wrong type", "above full scale", "a take no fit holds", "a target above the source",
        "a Q below the floor", "a detector above its ceiling names its own bound"])
def test_a_brief_the_fit_cannot_take_is_refused_by_its_code(capsys, bass_round, brief, code, reason, evidence, failed):
    got, refused = _fit(capsys, bass_round, brief)

    assert (got, refused["code"]) == (code, reason)
    assert {key: refused["evidence"][key] for key in evidence} == evidence
    assert ("valid" in refused["evidence"]) == (code == 2)
    assert ("limit" in refused.get("failed", {})) == ("limit" in (failed or {}))
    if failed is None:
        assert "failed" not in refused or code == 2
    else:
        assert {key: refused["failed"][key] for key in failed} == failed


def test_a_round_with_no_box_fit_leads_to_the_near_field_run_and_the_fit_takes_no_set(capsys, tmp_path):
    bank, root, base = _room_round(tmp_path, _FLAT)

    assert tune.main(["fit", "bass", "--round", str(bank)]) == 1
    refused = json.loads(capsys.readouterr().out)
    assert refused["code"] == "fit_no_bass_fit"
    tune.build_parser(resolve_rounds=False).parse_args(shlex.split(refused["next"][0]["call"])[2:])
    with pytest.raises(SystemExit) as usage:
        tune.main(["fit", "bass", "--round", str(bank), "--set", "x"])
    assert usage.value.code == 2


def test_cost_is_null_without_a_target_and_the_targets_price_with_one(capsys, bass_round):
    _, prices = _fit(capsys, bass_round)
    _, fitted = _fit(capsys, bass_round, {"target_hz": 40, "threshold_dbfs": -18})

    assert prices["cost"] is None
    assert fitted["cost"]["reserve_db"] > 0 and [40, pytest.approx(5.2, abs=0.5)] in fitted["cost"]["boost_db"]


def test_the_price_list_names_the_corners_the_fit_takes_when_the_brief_leaves_them_out(capsys, bass_round):
    _, prices = _fit(capsys, bass_round)
    _, by_default = _fit(capsys, bass_round, {"target_hz": 40, "threshold_dbfs": -18})
    _, by_hand = _fit(capsys, bass_round, {"target_hz": 40, "threshold_dbfs": -18,
                                           "detector_lowpass_hz": prices["optional"]["detector_lowpass_hz"],
                                           "delta_highpass_hz": round(40 / 2 ** (1 / 3), 1)})
    _, own = _fit(capsys, bass_round, {"detector_lowpass_hz": 80})

    assert set(prices["optional"]) == {"detector_lowpass_hz", "delta_highpass_hz"}
    assert isinstance(prices["optional"]["delta_highpass_hz"], str)
    assert by_default["bass"] == by_hand["bass"] and by_default["cost"] == by_hand["cost"]
    assert set(own["optional"]) == {"delta_highpass_hz"}


def test_each_row_is_priced_with_the_briefs_own_corners(capsys, bass_round):
    _, prices = _fit(capsys, bass_round)
    rung = prices["table"]["rows"][2][0]
    _, fitted = _fit(capsys, bass_round, {"target_hz": rung, "threshold_dbfs": -18, "delta_highpass_hz": 15})

    assert dict(fitted["table"]["rows"])[rung] == fitted["cost"]["reserve_db"] != dict(prices["table"]["rows"])[rung]


@pytest.mark.parametrize("source,stopped", [
    ({"hz": 20, "q": 0.9}, {"at_hz": 10.0, "code": "bass_delta_highpass_hz_invalid"}),
    ("median", None),
], ids=["a ladder a rung stops", "a full ladder"])
def test_the_table_names_the_rung_that_stopped_it(capsys, bass_round, source, stopped):
    _, prices = _fit(capsys, bass_round, {"source": source})

    assert prices["table"].get("stopped") == stopped
    assert (len(prices["table"]["rows"]) < 5) == (stopped is not None)


@pytest.mark.parametrize("source,topology,calls", [
    ("median", mono_output_topology, 2), ("median", _full_range_stereo, 1), ({"take": "b0"}, mono_output_topology, 1),
    ({"hz": 62, "q": 0.95}, mono_output_topology, 1),
], ids=["the seat median", "a normal speaker", "one take", "the brief's own corner"])
def test_a_source_from_the_seat_median_leads_to_the_near_field_run(capsys, monkeypatch, bass_round, source, topology, calls):
    monkeypatch.setattr(tune_fit, "load_output_topology", topology)
    _, prices = _fit(capsys, bass_round, {"source": source})
    words = [shlex.split(one["call"])[2:] for one in prices["next"]]

    assert len(words) == calls and words[0][:2] == ["fit", "bass"]
    if calls == 2:
        assert words[1][:2] == ["plan", "--program"] and all(pose.near_field for pose in preset(words[1][2]).poses)
