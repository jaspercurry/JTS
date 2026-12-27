# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""``jts-tune apply``: load a tune, reset a stage, undo (ADR-0460)."""
from __future__ import annotations

import asyncio
import io
import json
import shlex
import urllib.error
from dataclasses import replace
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml

from jasper.active_speaker.run.stops import played_layers, request_for_preset
from jasper.active_speaker.tune.apply import load as apply_load
from jasper.active_speaker.tune import applied as tune_applied, applied_record, bank as tune_bank, base as tune_base
from jasper.active_speaker.graph import predicates
from jasper.active_speaker.run import wizard_client as wc
from jasper.active_speaker.tune.applied import REASON_NO_PREVIOUS_TUNE, baseline_candidate_fingerprint
from jasper.active_speaker.tune.bank import publish_authored_candidate
from jasper.active_speaker.tune.base import candidate_from_design_draft
from jasper.active_speaker.declaration.crossover import CROSSOVER_BELOW_DECLARED_FLOOR
from jasper.active_speaker.run.mover_screens import build_crossover_envelope_v2
from jasper.active_speaker.rounds.prescription.judge import judge_prescription_document
from jasper.active_speaker.refusals import (
    REASON_MEASUREMENT_CANDIDATE_SPEAKER_MISMATCH, REASON_SAVED_TUNE_UNAVAILABLE, CrossoverV2Refused,
)
from jasper.active_speaker.declaration.draft import load_design_draft
from jasper.active_speaker.tune.candidate import MeasuredCrossoverAlignment, compile_candidate_config
from jasper.active_speaker.plan.programs import run_preset
from jasper.active_speaker.tuning_calls import BIN, TUNE
from jasper.camilla.apply import dsp_writer_lock
from jasper.output.topology_store import save_output_topology
from jasper.cli import tune, tune_apply
from jasper.cli._refusal import EXIT_OK, EXIT_REFUSED, EXIT_UNREADABLE, EXIT_WRITE_FAILED, STATUS_BY_CODE
from jasper.platform.id_prefix import ID_AMBIGUOUS
from jasper.active_speaker.tune.apply import candidate as candidate_apply
from jasper.web import measurement_page, measurement_setup
from tests.slot_fixtures import post
from jasper.active_speaker.run.capture_source import refusal_envelope
from tests.active_speaker_fixtures import (
    _candidate, isolated_candidate_bank as isolated_candidate_bank, mono_output_topology, passive_stereo_output_topology,
    _rear_document, _rear_pair, _room_correction, standard_design_draft,
)
from tests.cli.test_tune_run import _lost, _opener
from tests.web.test_measurement_endpoints import _FakeApplyCam, _seed_baseline_apply_environment
from tests.active_speaker.tune.test_tuning_scope import BASS_EXTENSION
from tests.active_speaker.rounds.test_prescription_document import bank as bank, base as base
from tests.active_speaker.rounds.test_prescription_document import document, timing_evidence

A, B = "a" * 64, "b" * 64
T1 = {"delay_us": 22, "polarity": "inverted", "provenance": "set_by_user"}
#: A token is 4 bytes (ADR-0460): every answer stays under 1,000 tokens.
_ANSWER_BYTES = 4000
_PARSERS = {TUNE: lambda: tune.build_parser(resolve_rounds=False)}


def _parsed(call: str):
    """A ``next`` call, parsed by its own program's parser."""
    sudo, path, *argv = shlex.split(call)
    assert sudo == "sudo" and path.startswith(f"{BIN}/")
    return _PARSERS[path.removeprefix(f"{BIN}/")]().parse_args(argv)


def _record(tune_id, *, snapshot=None, previous=None, graph="c" * 64):
    return {"status": "applied", "source": {"measured_candidate_fingerprint": tune_id}, "applied_at": "2026-12-09T12:00:00Z",
            "config": {"sha256": graph}, "recomposition_snapshot": snapshot or {"preset": {}},
            **({"previous": previous} if previous else {})}


def _applied_page(tune_id, *, status="applied", **record):
    return json.dumps({"status": status, "profile": _record(tune_id, **record), "issues": [],
                       "apply": {"result": "success", "op_id": "op-1"}, "declaration_update": {"status": "unchanged"},
                       "expected_post_apply_offset_db": -0.5})


def _refusing(exc: Exception, status: int = 409) -> urllib.error.HTTPError:
    """What the daemon's apply route answers for a refusal: its envelope, with an error status."""
    body = json.dumps(refusal_envelope(exc)).encode()
    return urllib.error.HTTPError("http://127.0.0.1", status, "Conflict", {}, io.BytesIO(body))


def _apply_cli(argv, opener, monkeypatch, capsys, *, before=None, bank=False):
    """The verb's exit code, the ONE document it answered with on stdout, and its byte count. Without ``bank``
    a typed id is taken whole."""
    monkeypatch.setattr(tune_apply, "WizardClient", partial(wc.WizardClient, opener=opener))
    if not bank:
        monkeypatch.setattr(tune_apply, "named_candidate_fingerprint", lambda typed: typed)
    monkeypatch.setattr(tune_apply, "load_baseline_profile_state", lambda: before)
    try:
        code = tune.main(["apply", *argv])
    except SystemExit as usage:
        code = usage.code
    out = capsys.readouterr().out
    return code, json.loads(out), len(out.encode())


# --------------------------------------------------------------------------- #
# The answer, against a fake daemon
# --------------------------------------------------------------------------- #

_ROOM_BEFORE, _ROOM_AFTER = ({"preset": {}, "room_correction": {"gain": gain}} for gain in (-3, -6))


@pytest.mark.parametrize("argv,posted", [
    ([A], {"expected_candidate_fingerprint": A}),
    (["--reset", "room"], {"expected_candidate_fingerprint": A}),
    (["--undo"], {"undo": True}),
])
def test_each_form_answers_what_it_applied_what_it_replaced_and_what_to_do_next(argv, posted, monkeypatch, capsys):
    monkeypatch.setattr(tune_apply, "_reset_tune", lambda args: (A, False))
    before = _record(B, snapshot=_ROOM_BEFORE, previous={"tune": A, "at": "2026-12-08T12:00:00Z", "graph": "c" * 64})
    opener = _opener(apply=_applied_page(A, snapshot=_ROOM_AFTER, previous={"tune": B, "at": before["applied_at"],
                                                                            "graph": "d" * 64, "timing": T1}))
    code, body, size = _apply_cli(argv, opener, monkeypatch, capsys, before=before)

    assert code == EXIT_OK and size < _ANSWER_BYTES
    assert [json.loads(request.data) for request in opener.posts()] == [posted]
    assert body["applied"] == {"tune": A, "at": "2026-12-09T12:00:00Z"}
    assert body["previous"] == {"tune": B, "at": before["applied_at"]}
    assert body["changed"] == ["room"]
    assert body["proof"] | {"same_graph": None} == {
        "apply": "success", "op_id": "op-1", "graph_sha256": "c" * 64, "expected_post_apply_offset_db": -0.5,
        "declaration_update": "unchanged", "same_graph": None}
    calls = [_parsed(entry["call"]) for entry in body["next"]]
    if argv == ["--undo"]:
        assert body["proof"]["same_graph"] is True
        assert [call.verb for call in calls] == ["status"]
    else:
        assert "same_graph" not in body["proof"]
        assert [call.verb for call in calls] == ["status", "apply", "plan"]
        assert calls[1].undo and B[:12] in body["next"][1]["why"] and calls[2].program == "room/seat"
        assert [bool(entry.get("person")) for entry in body["next"]] == [True, True, False]


@pytest.mark.parametrize("stage,layer,old,new", [
    ("rear", "rear_calibration", _rear_document(rear_muted=True), _rear_document()),
    ("room", "room_correction", {}, {"gain": -3}),
    ("bass", "bass_extension", {}, BASS_EXTENSION),
])
def test_the_run_an_apply_names_plays_the_stage_it_applied(stage, layer, old, new, monkeypatch, capsys):
    """A plan that plays the applied layer off in every take cannot check the result."""
    monkeypatch.setattr(tune_apply, "load_output_topology", lambda: _rear_pair("mono")[1])
    _, body, size = _apply_cli([A], _opener(apply=_applied_page(A, snapshot={"preset": {}, layer: new})), monkeypatch, capsys,
                               before=_record(B, snapshot={"preset": {}, layer: old}))
    assert body["changed"] == [stage] and size < _ANSWER_BYTES
    named = _parsed(body["next"][-1]["call"])
    run = run_preset(named.program, named.layout)
    takes = request_for_preset(run, candidates=tuple((named.candidates or "base").split(","))).stops
    assert stage in run.purposes and any(layer not in played_layers(take) for take in takes)
    assert {take.candidate_id for take in takes} <= {"", A}


def test_a_first_apply_names_no_previous_tune_and_no_undo(monkeypatch, capsys):
    opener = _opener(apply=_applied_page(A))
    code, body, _ = _apply_cli([A], opener, monkeypatch, capsys)
    assert code == EXIT_OK and "previous" not in body
    assert [_parsed(entry["call"]).verb for entry in body["next"]] == ["status", "plan"]


def test_apply_sends_no_explicit_host_header_by_default(monkeypatch, capsys):
    """With no --hostname, urllib derives Host from base_url, and the management-host guard accepts loopback IPs
    with no identity lookup."""
    monkeypatch.setenv("JASPER_HOSTNAME", "other.local")
    opener = _opener(apply=_applied_page(A))
    code, _, _ = _apply_cli([A], opener, monkeypatch, capsys)
    assert code == EXIT_OK and opener.requests
    assert all(not request.has_header("Host") for request in opener.requests)


def _save_next(request, monkeypatch, capsys):
    banked, root = request.getfixturevalue("base"), request.getfixturevalue("bank")
    path = request.getfixturevalue("tmp_path") / "prescription.json"
    path.write_text(json.dumps(document(banked.fingerprint)))
    assert tune.main(["save", str(path), "--root", str(root)]) == EXIT_OK
    return json.loads(capsys.readouterr().out)["next"]


def _apply_next(request, monkeypatch, capsys):
    before = _record(B, previous={"tune": A, "at": "2026-12-08T12:00:00Z", "graph": "c" * 64})
    opener = _opener(apply=_applied_page(A, previous={"tune": B, "at": before["applied_at"], "graph": "d" * 64}))
    return _apply_cli([A], opener, monkeypatch, capsys, before=before)[1]["next"]


@pytest.mark.parametrize("answer", [_save_next, _apply_next], ids=["save", "apply"])
def test_a_next_call_that_changes_what_plays_asks_the_person_first(answer, request, monkeypatch, capsys):
    """An apply changes what the speaker plays: the person says yes first (guidance, not a guard)."""
    entries = answer(request, monkeypatch, capsys)
    loads = [entry for entry in entries if _parsed(entry["call"]).verb == "apply"]
    assert loads and all(entry.get("person") for entry in loads)


@pytest.mark.parametrize("respond,code,reason", [
    ({"apply": _applied_page(A)}, EXIT_OK, None),
    ({"apply": json.dumps({"status": "apply_failed", "issue": {"code": "apply_failed", "message": "Load failed."}})},
     EXIT_REFUSED, "apply_failed"),
    ({"raises": {wc.APPLY_PATH: _lost(0)}}, EXIT_UNREADABLE, wc.REASON_ANSWER_LOST),
    ({"apply": json.dumps({"status": "needs_attention", "code": "declaration_update_failed", "apply": {"result": "success"},
                           "issues": [{"code": "declaration_update_failed", "message": "Not recorded."}]})},
     EXIT_WRITE_FAILED, "declaration_update_failed"),
])
def test_the_exit_code_says_whether_the_tune_is_applied(respond, code, reason, monkeypatch, capsys):
    """0 applied, 1 refused, 2 the answer was lost, 3 the graph is live but a record after it failed."""
    got, body, _ = _apply_cli([A], _opener(**respond), monkeypatch, capsys)
    assert got == code
    if code == EXIT_OK:
        assert "status" not in body
        return
    assert (body["status"], body["code"]) == (STATUS_BY_CODE[code], reason)
    assert body["evidence"]["tune"] == A[:12]
    assert body["evidence"].get("graph_live") is (True if code == EXIT_WRITE_FAILED else None)
    if code in (EXIT_UNREADABLE, EXIT_WRITE_FAILED):
        assert [_parsed(entry["call"]).verb for entry in body["next"]] == ["status"]


@pytest.mark.parametrize("refusal", [
    CrossoverV2Refused("graph safety proof failed", code="baseline_graph_safety_proof_failed",
                       issues=[{"code": "gain_above_limit", "message": "Too loud.",
                                "evidence": {"value": 1.5, "limit": 0.0, "unit": "dB"}}]),
    CrossoverV2Refused("The crossover sits below the tweeter floor.", code=CROSSOVER_BELOW_DECLARED_FLOOR),
], ids=["graph_proof", "declared_floor"])
def test_a_hard_limit_refusal_reaches_the_agent_with_its_code_and_number(refusal, monkeypatch, capsys):
    code, body, _ = _apply_cli([A], _opener(raises={wc.APPLY_PATH: _refusing(refusal)}), monkeypatch, capsys)
    assert code == EXIT_REFUSED
    assert body["code"] == refusal_envelope(refusal)["code"]
    issues = refusal_envelope(refusal).get("issues") or []
    if issues and "value" in issues[0].get("evidence", {}):
        assert body["failed"] == {"value": 1.5, "limit": 0.0, "unit": "dB"}


# --------------------------------------------------------------------------- #
# Ids
# --------------------------------------------------------------------------- #


def test_a_unique_start_of_a_tune_id_applies_the_whole_id(isolated_candidate_bank, monkeypatch, capsys):
    banked = publish_authored_candidate(replace(_candidate(), analysis={"measurement_status": "unmeasured"}))
    opener = _opener(apply=_applied_page(banked.fingerprint))
    code, body, _ = _apply_cli([banked.fingerprint[:8]], opener, monkeypatch, capsys, bank=True)
    assert code == EXIT_OK and body["applied"]["tune"] == banked.fingerprint
    assert [json.loads(request.data) for request in opener.posts()] == [{"expected_candidate_fingerprint": banked.fingerprint}]


def test_an_ambiguous_start_refuses_and_lists_the_matches(monkeypatch, capsys):
    ids = ["ab" * 32, "ab" * 31 + "cd"]
    monkeypatch.setattr(tune_bank, "_iter_candidate_paths", lambda root: ids)
    monkeypatch.setattr(tune_bank, "_verified_candidates", lambda paths: [SimpleNamespace(fingerprint=p) for p in paths])
    opener = _opener()
    code, body, _ = _apply_cli(["abab"], opener, monkeypatch, capsys, bank=True)
    assert (code, body["code"]) == (EXIT_REFUSED, ID_AMBIGUOUS)
    assert sorted(body["evidence"]["matches"]) == sorted(ids)
    assert not opener.posts()


@pytest.mark.parametrize("argv", [["--keep-timing", A], ["--reset", "rear", "--keep-timing"],
                                  ["--reset", "bass", "--keep-timing"], ["--reset", "room", "--keep-timing"],
                                  [A, "--undo"], ["--undo", "--reset", "room"], []])
def test_anything_but_one_form_is_a_usage_refusal(argv, monkeypatch, capsys):
    opener = _opener()
    code, body, _ = _apply_cli(argv, opener, monkeypatch, capsys)
    assert (code, body["code"]) == (EXIT_UNREADABLE, "usage")
    assert not opener.requests


# --------------------------------------------------------------------------- #
# The record and undo, at the owner function
# --------------------------------------------------------------------------- #


def _graph_delay_us(path: str) -> float:
    filters = yaml.safe_load(Path(path).read_text())["filters"]
    return 1000 * (filters["as_tweeter_delay"]["parameters"]["delay"] - filters["as_woofer_delay"]["parameters"]["delay"])


@pytest.fixture
def two_tunes(monkeypatch, tmp_path, isolated_candidate_bank):
    """A (alignment ``saved``, judged on T1) and B (its own measured timing), both banked; T1 saved as applied."""
    topology, _ = _seed_baseline_apply_environment(monkeypatch, tmp_path)
    base = publish_authored_candidate(candidate_from_design_draft(topology, load_design_draft(topology=topology)))
    (tmp_path / "baseline_profile.json").write_text(json.dumps({"status": "applied", "timing": T1,
        "artifact_schema_version": tune_applied.SCHEMA_VERSION, "kind": tune_applied.BASELINE_PROFILE_KIND}))
    a = judge_prescription_document(document(base.fingerprint), base=base, evidence=timing_evidence(base, saved=T1))
    b = judge_prescription_document(document(base.fingerprint), base=base, evidence=timing_evidence(base))
    assert (a.analysis["resolution"]["alignment"], b.analysis["resolution"]["alignment"]) == ("saved", "measured")
    return publish_authored_candidate(a), publish_authored_candidate(b)


def _apply(cam, fingerprint="", *, undo=False):
    return asyncio.run(candidate_apply.apply_candidate(fingerprint, camilla_factory=lambda: cam, undo=undo))


def test_undo_restores_the_previous_tune_on_its_own_timing(two_tunes):
    """The timing trap: a ``saved`` tune takes the timing applied at the moment of the apply, so an undo that only
    named the old tune would record, and recompose from, the newer timing."""
    a, b = (banked.fingerprint for banked in two_tunes)
    cam = _FakeApplyCam()
    _apply(cam, a)
    first = tune_applied.load_baseline_profile_state()
    _apply(cam, b)
    record = tune_applied.load_baseline_profile_state()
    assert first["timing"] != record["timing"]
    assert record["previous"] == {"tune": a, "at": first["applied_at"], "graph": first["config"]["sha256"],
                                  "timing": first["timing"]}
    assert len(json.dumps(record["previous"])) < 1024

    _apply(cam, undo=True)
    undone = tune_applied.load_baseline_profile_state()
    assert undone["source"]["measured_candidate_fingerprint"] == a
    assert undone["timing"] == first["timing"]
    assert undone["recomposition_snapshot"] == first["recomposition_snapshot"]
    assert _graph_delay_us(cam.path) == pytest.approx(first["timing"]["delay_us"])
    assert undone["previous"]["tune"] == b

    _apply(cam, undo=True)
    again = tune_applied.load_baseline_profile_state()
    assert again["source"]["measured_candidate_fingerprint"] == b
    assert again["timing"] | {"measured": None} == record["timing"] | {"measured": None}  # its own measured timing, stamped anew
    assert _graph_delay_us(cam.path) == pytest.approx(record["timing"]["delay_us"])
    assert again["previous"]["tune"] == a

    _apply(cam, undo=True)  # undo toggles between the two tunes, never to a third state
    third = tune_applied.load_baseline_profile_state()
    assert third["source"]["measured_candidate_fingerprint"] == a
    assert third["timing"] == first["timing"]
    assert third["recomposition_snapshot"] == first["recomposition_snapshot"]


def test_the_measurement_page_puts_back_the_tune_its_undo_names(two_tunes, monkeypatch):
    a, b = (banked.fingerprint for banked in two_tunes)
    cam = _FakeApplyCam()
    _apply(cam, a)
    _apply(cam, b)
    monkeypatch.setattr(measurement_setup, "primary_controller", lambda: cam)
    for comes_back in (a, b):
        [undo] = build_crossover_envelope_v2(measurement_page.speaker_status())["alternate_actions"]
        assert comes_back[:12] in undo["label"]
        answer, status = post("/crossover/v2/apply", undo["body"])
        assert (status, answer["status"]) == (200, "applied")
        assert tune_applied.load_baseline_profile_state()["source"]["measured_candidate_fingerprint"] == comes_back


def test_previous_moves_no_record_fingerprint_and_survives_a_failed_apply(two_tunes, monkeypatch):
    a, b = (banked.fingerprint for banked in two_tunes)
    cam = _FakeApplyCam()
    _apply(cam, a)
    _apply(cam, b)
    record = tune_applied.load_baseline_profile_state()
    assert baseline_candidate_fingerprint(record) == baseline_candidate_fingerprint(
        {key: value for key, value in record.items() if key != "previous"})

    async def refuse_load(path, *, best_effort=False):
        return False
    monkeypatch.setattr(cam, "set_config_file_path", refuse_load)
    assert _apply(cam, a)["apply"]["result"] != "success"
    assert tune_applied.applied_previous(tune_applied.load_baseline_profile_state()) == record["previous"]


def test_a_reapply_of_the_applied_tune_keeps_its_previous(two_tunes):
    a, b = (banked.fingerprint for banked in two_tunes)
    cam = _FakeApplyCam()
    _apply(cam, a)
    _apply(cam, b)
    previous = tune_applied.load_baseline_profile_state()["previous"]
    _apply(cam, b)
    assert tune_applied.load_baseline_profile_state()["previous"] == previous


def test_an_apply_reads_nothing_before_it_holds_the_writer_lock(two_tunes):
    """A ``saved`` tune whose apply starts during another apply takes the timing that the other one leaves."""
    saved, measured = (banked.fingerprint for banked in two_tunes)
    cam = _FakeApplyCam()

    async def apply_during_an_apply():
        async with dsp_writer_lock(source="test"):
            later = asyncio.create_task(candidate_apply.apply_candidate(saved, camilla_factory=lambda: cam))
            await asyncio.sleep(0)
            await candidate_apply.apply_candidate(measured, camilla_factory=lambda: cam)
            left = tune_applied.load_baseline_profile_state()["timing"]["delay_us"]
        await later
        return left
    left = asyncio.run(apply_during_an_apply())
    record = tune_applied.load_baseline_profile_state()
    assert record["source"]["measured_candidate_fingerprint"] == saved
    assert record["timing"]["delay_us"] == left != T1["delay_us"]


def test_apply_refuses_a_boost_below_todays_floor_before_any_load(monkeypatch, tmp_path, isolated_candidate_bank):
    """ADR-0476: the compile step judges the tune's driver filters with today's floor (the seeded tweeter's 2000 Hz)."""
    topology, _ = _seed_baseline_apply_environment(monkeypatch, tmp_path)
    declared = candidate_from_design_draft(topology, load_design_draft(topology=topology))
    tune = publish_authored_candidate(replace(declared, linearization={"tweeter": {"filters": [
        {"biquad_type": "Peaking", "freq": 1800.0, "q": 2.0, "gain": 3.0}]}}))
    cam = _FakeApplyCam()
    with pytest.raises(CrossoverV2Refused) as refused:
        _apply(cam, tune.fingerprint)
    assert (refused.value.code, cam.path) == ("driver_filter_outside_passband", None)
    assert _apply(cam, publish_authored_candidate(declared).fingerprint)["profile"]["status"] == "applied"


def test_undo_refuses_when_nothing_was_applied_before(two_tunes, monkeypatch, capsys):
    cam = _FakeApplyCam()
    _apply(cam, two_tunes[0].fingerprint)
    with pytest.raises(CrossoverV2Refused) as refused:
        _apply(cam, undo=True)
    assert refused.value.code == REASON_NO_PREVIOUS_TUNE

    code, body, _ = _apply_cli(["--undo"], _opener(raises={wc.APPLY_PATH: _refusing(refused.value)}), monkeypatch, capsys)
    assert (code, body["code"]) == (EXIT_REFUSED, REASON_NO_PREVIOUS_TUNE)
    assert [_parsed(entry["call"]).verb for entry in body["next"]] == ["status"]


def test_undo_refuses_a_tune_of_another_layout_by_its_code(two_tunes):
    cam = _FakeApplyCam()
    for banked in two_tunes:
        _apply(cam, banked.fingerprint)
    save_output_topology(passive_stereo_output_topology())
    with pytest.raises(CrossoverV2Refused) as refused:
        _apply(cam, undo=True)
    assert refused.value.code == REASON_MEASUREMENT_CANDIDATE_SPEAKER_MISMATCH


def test_undo_refuses_when_the_previous_tune_no_longer_loads(two_tunes, monkeypatch, capsys):
    (a, b), cam = two_tunes, _FakeApplyCam()
    _apply(cam, a.fingerprint)
    _apply(cam, b.fingerprint)
    Path(a.path).unlink()
    with pytest.raises(CrossoverV2Refused) as refused:
        _apply(cam, undo=True)
    assert refused.value.code == REASON_SAVED_TUNE_UNAVAILABLE
    assert tune_applied.load_baseline_profile_state()["source"]["measured_candidate_fingerprint"] == b.fingerprint

    code, body, _ = _apply_cli(["--undo"], _opener(raises={wc.APPLY_PATH: _refusing(refused.value)}), monkeypatch,
                               capsys, before=tune_applied.load_baseline_profile_state())
    assert (code, body["code"]) == (EXIT_REFUSED, REASON_SAVED_TUNE_UNAVAILABLE)
    assert body["evidence"]["tune"] == a.fingerprint[:12]
    assert [_parsed(entry["call"]).verb for entry in body["next"]] == ["status"]


@pytest.mark.parametrize("source", ["saved", "measured"])
def test_apply_document_timing_reaches_record_and_loaded_graph(monkeypatch, tmp_path, capsys, source):
    topology, _ = _seed_baseline_apply_environment(monkeypatch, tmp_path)
    seconds = iter(range(10, 60))  # every clock read is a new second
    for module, clock in ((apply_load, "_utc_now"), (applied_record, "_utc_now"), (candidate_apply, "utc_now_iso")):
        monkeypatch.setattr(module, clock, lambda: f"2026-12-10T00:00:{next(seconds)}Z")
    base = publish_authored_candidate(candidate_from_design_draft(topology, load_design_draft(topology=topology)))
    saved = {"delay_us": 22, "polarity": "inverted", "provenance": "measured", "measured": {
        "round_id": "old", "take_id": "old-take", "graph_fingerprint": "old-graph", "at": "2026-09-14T12:00:00Z",
        "margin_db": .8, "residual_rms_db": .3, "repeat_spread_db": .2, "repeat_spread_us": 3, "repeat_count": 4,
    }} if source == "saved" else None
    if saved:
        (tmp_path / "baseline_profile.json").write_text(json.dumps({"status": "applied", "timing": saved,
            "artifact_schema_version": tune_applied.SCHEMA_VERSION, "kind": tune_applied.BASELINE_PROFILE_KIND}))
    child = judge_prescription_document(document(base.fingerprint), base=base, evidence=timing_evidence(base, saved=saved))
    publish_authored_candidate(child)
    cam = _FakeApplyCam()
    opener = _opener()
    original_open = opener.open

    def open_and_apply(request, timeout=None):
        if request.full_url.endswith(wc.APPLY_PATH):
            opener.pages[wc.APPLY_PATH] = json.dumps(_apply(cam, json.loads(request.data)["expected_candidate_fingerprint"]))
        return original_open(request, timeout)

    opener.open = open_and_apply
    monkeypatch.setattr(tune_apply, "WizardClient", partial(wc.WizardClient, opener=opener))
    assert tune.main(["apply", child.fingerprint]) == EXIT_OK
    assert json.loads(capsys.readouterr().out)["applied"]["tune"] == child.fingerprint
    applied = tune_applied.load_applied_baseline_profile_state()
    timing = applied["timing"]
    assert timing == (saved or {"delay_us": -37.5, "polarity": "inverted", "provenance": "measured", "measured": {
        "round_id": "r1", "take_id": "t2", "graph_fingerprint": "graph", "at": applied["applied_at"],
        "margin_db": .6, "residual_rms_db": .2, "repeat_spread_db": .1, "repeat_spread_us": 2, "repeat_count": 3}})
    filters = yaml.safe_load(Path(cam.path).read_text())["filters"]
    assert _graph_delay_us(cam.path) == pytest.approx(timing["delay_us"])
    assert filters["as_tweeter_baseline_gain"]["parameters"]["inverted"] is True
    assert filters["as_woofer_baseline_gain"]["parameters"]["inverted"] is False


# --------------------------------------------------------------------------- #
# Reset
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("stage,keep_timing,cardioid,sections", [
    ("all", False, True, {"driver", "blend", "alignment", "rear_calibration", "bass", "room"}),
    ("all", True, True, {"driver", "blend", "rear_calibration", "bass", "room"}),
    ("all", False, False, {"driver", "blend", "alignment", "bass", "room"}),
    ("speaker", False, True, {"driver", "blend", "alignment"}),
    ("speaker", True, False, {"driver", "blend"}),
    ("rear", False, True, {"rear_calibration"}),
    ("bass", False, True, {"bass"}),
    ("room", False, False, {"room"}),
])
def test_reset_composes_and_applies_the_selected_scope(
    stage, keep_timing, sections, cardioid, monkeypatch, capsys, tmp_path, isolated_candidate_bank,
):
    topology = _rear_pair("mono")[1] if cardioid else mono_output_topology()
    draft = standard_design_draft(topology)
    preset = candidate_from_design_draft(topology, draft).source_preset
    monkeypatch.setattr(tune_base, "load_design_draft", lambda **_kwargs: draft)
    base = publish_authored_candidate(replace(_candidate(
        preset=preset, alignment=MeasuredCrossoverAlignment(22, "tweeter", "keep"),
        linearization={"tweeter": {"filters": [
            {"biquad_type": "Peaking", "freq": 4000, "q": 1, "gain": -1},
        ]}}, room_correction=_room_correction(), bass_extension=BASS_EXTENSION,
        rear_calibration=_rear_document() if cardioid else {},
    ), analysis={"measurement_status": "unmeasured"},
        blend_correction=[{"biquad_type": "Peaking", "freq": 1000, "q": 1, "gain": -1}]))
    base = publish_authored_candidate(judge_prescription_document(
        document(base.fingerprint), base=base, base_profile={},
    ))
    trims_db = base.candidate.role_attenuations_db
    applied = {"status": "applied", "source": {"measured_candidate_fingerprint": base.fingerprint},
               "timing": {"delay_us": 22, "polarity": "normal", "provenance": "incumbent"}, **(
        {"corrections": {role: {"gain_db": db} for role, db in trims_db.items()}}
        if trims_db else {}
    )}
    pre_apply_read = Mock(side_effect=[applied])
    monkeypatch.setattr(tune_base, "load_applied_baseline_profile_state", pre_apply_read)
    for owner in (tune_base, tune_apply):
        monkeypatch.setattr(owner, "load_output_topology_strict", lambda: topology)
    composed_with: dict = {}

    def _spy_compose(document, *, base, evidence=None, base_profile=None):
        composed_with["document"] = document
        composed_with["base_profile"] = base_profile
        return judge_prescription_document(document, base=base, evidence=evidence, base_profile=base_profile)
    monkeypatch.setattr(tune_apply, "judge_prescription_document", _spy_compose)

    opener = _opener()
    code, body, _ = _apply_cli(["--reset", stage, *(["--keep-timing"] if keep_timing else [])], opener, monkeypatch, capsys)

    assert code == EXIT_OK, body
    candidate = tune_bank.find_banked_candidate(body["applied"]["tune"]).candidate
    assert candidate.role_attenuations_db == base.candidate.role_attenuations_db
    assert set(composed_with["document"]["sections"]) == sections
    for section, field in (("driver", "linearization"), ("blend", "blend_correction"),
                           ("alignment", "alignment"), ("rear_calibration", "rear_calibration"),
                           ("bass", "bass_extension"), ("room", "room_correction"), ("topology", "source_preset")):
        if section not in sections:
            assert json.dumps(candidate.to_dict().get(field), sort_keys=True) == json.dumps(
                base.candidate.to_dict().get(field), sort_keys=True)
        elif section == "alignment":
            assert candidate.alignment == MeasuredCrossoverAlignment()
        else:
            assert not getattr(candidate, field)
    if "driver" in sections:
        assert composed_with["document"]["sections"]["driver"]["pinned_trim_db"] == trims_db
        assert candidate.analysis["evidence"]["prescriptions"]["driver"]["advisories"] == []
    if "rear_calibration" in sections:
        assert composed_with["document"]["sections"]["rear_calibration"] is None
        if cardioid:
            graph = yaml.safe_load(compile_candidate_config(candidate, playback_device="null"))
            assert predicates.output_terminally_muted(
                graph, predicates.view_from_yaml_dict(graph), 2,
                mute_name="as_out2_rear_pending_mute", mute_gain_db=-120.0,
            )
    assert body["parameters"] == {"reset": stage, "keep_timing": keep_timing}
    assert pre_apply_read.call_count == 1
    assert composed_with["base_profile"] is applied
    assert [json.loads(request.data) for request in opener.posts()] == [
        {"expected_candidate_fingerprint": candidate.fingerprint},
    ]


@pytest.mark.parametrize("applied", [True, False])
@pytest.mark.parametrize("argv,offers", [(["all"], True), (["all", "--keep-timing"], True), (["speaker"], False), (["rear"], False)])
def test_a_normal_speaker_resets_the_stages_that_it_has(argv, offers, applied, monkeypatch, capsys, isolated_candidate_bank):
    topology = passive_stereo_output_topology()
    declared = candidate_from_design_draft(topology, load_design_draft(topology=topology))
    room = _room_correction()
    tuned = publish_authored_candidate(replace(
        declared, room_correction={**room, "sides": {side: room["sides"]["mono"] for side in ("left", "right")}}))
    for owner in (tune_base, tune_apply):
        monkeypatch.setattr(owner, "load_output_topology_strict", lambda: topology)
    monkeypatch.setattr(tune_base, "load_applied_baseline_profile_state", lambda: {
        "status": "applied", "source": {"measured_candidate_fingerprint": tuned.fingerprint},
        "corrections": {"full_range": {"gain_db": 0.0}}} if applied else None)

    code, body, _ = _apply_cli(["--reset", *argv], _opener(), monkeypatch, capsys)

    if offers:
        assert code == EXIT_OK, body
        reset = tune_bank.find_banked_candidate(body["applied"]["tune"]).candidate
        assert (reset.room_correction, reset.source_preset) == ({}, declared.source_preset)
    else:
        assert (code, body["code"]) == (EXIT_REFUSED, "prescription_section_unavailable")
        assert body["evidence"] == {"stages": ["bass", "room"]}
