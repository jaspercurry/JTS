# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""``jts-tune plan``, ``measure`` and ``wait`` through the wizard's fake HTTP transport."""
from __future__ import annotations

import errno
import io
import json
import shlex
import shutil
import signal
import threading
import urllib.error
from collections import Counter
from dataclasses import replace
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from jasper.active_speaker.run import arm_walk as aw, preflight_facts, wizard_client as wc
from jasper.active_speaker.tune import bank as tune_bank
from jasper.active_speaker.rounds import bank as rounds_bank, packet as rounds_packet
from jasper.active_speaker.rounds import setup_steps
from jasper.active_speaker.run import plan_choices, runner, words as run_words
from jasper.active_speaker.run.schedule import prepare_plan_captures
from jasper.active_speaker.answer_schemas import ANSWER_SCHEMAS
from jasper.active_speaker.takes.bundle import mark_state
from jasper.active_speaker.state_paths import SESSIONS_DIR_ENV
from jasper.active_speaker.tune.bank import publish_authored_candidate
from jasper.active_speaker.tune.base import candidate_from_design_draft
from jasper.active_speaker.plan.speaker_inputs import resolve_conductor_context
from jasper.active_speaker.refusals import REASON_REGISTRY, CrossoverV2Refused
from jasper.active_speaker.takes.round_inputs import round_inputs
from jasper.active_speaker.declaration.driver_targets import active_driver_targets
from jasper.active_speaker.plan.programs import (
    RUNNABLE_PROGRAMS, available_presets, near_field_drivers, preset, programs_for_topology,
    run_preset,
)
from jasper.active_speaker.plan.movers import MOVERS
from jasper.active_speaker.run.preflight import PreflightReport, preflight
from jasper.active_speaker.run.words import round_lines
from jasper.active_speaker.run.request import REQUEST_KEYS, RunRequest, resolve_plan
from jasper.active_speaker.tuning_calls import tune_call
from jasper.cli import tune, tune_run
from jasper.cli._refusal import EXIT_OK, EXIT_REFUSED, EXIT_UNREADABLE, EXIT_WRITE_FAILED, LOCAL_STATE_PATHS
from jasper.output.speaker_layout import measurement_target_id
from jasper.web import correction_capture, correction_crossover_v2 as v2host, correction_handlers, correction_runtime
from jasper.web import correction_crossover_backend
from jasper.web import correction_crossover_v2_evidence as v2evidence, correction_crossover_v2_volume as v2volume
from jasper.web.correction_runtime import refusal_envelope
from tests.active_speaker_fixtures import (
    _active_topology, _candidate, deny_reading, isolated_candidate_bank as isolated_candidate_bank,
    _rear_document, _rear_pair,
)
from tests.active_speaker_fixtures import FRONT_AND_BEHIND_POSES, mono_output_topology, standard_design_draft
from tests.banked_round import bank_measure_round
from tests.measurement_session_fixtures import _RecordingCheckStore, with_rear_target
from tests.active_speaker.run.test_arm_walk import (
    FakeMover, FakeSession, FakeWalkClock, LiveThen, _COMPLETE, _STOPPED, _IN_FLIGHT_QUIET, _RecordingTrail, _own_signals,
)
from tests.web.test_correction_crossover_endpoints import _inline_context
from tests.web.test_correction_crossover_conductor_context import stereo_declaration
from jasper.active_speaker.declaration import draft as declaration_draft
from jasper.output import topology_store as output_topology_store
from tests.active_speaker.tune.test_tuning_scope import tuning_profile as tuning_profile, _room_candidate
from jasper.active_speaker.run.preflight import PreflightIssue
from tests.active_speaker.run.test_preflight import ready_facts


class _FakeResponse:
    def __init__(self, body: str) -> None:
        self._body = body.encode("utf-8")
        self.status = 200

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _FakeOpener:
    """Serves canned bodies by path suffix; records every request it saw."""

    def __init__(
        self,
        pages: dict[str, str],
        envelopes: list[str] | None = None,
        raises: dict[str, Exception] | None = None,
    ):
        self.pages = pages
        self.envelopes = list(envelopes or [])
        self.raises = dict(raises or {})
        self.requests: list = []

    def open(self, request, timeout=None):
        self.requests.append(request)
        for path, error in self.raises.items():
            if request.full_url.endswith(path):
                raise error
        if request.full_url.endswith(wc.STATUS_PATH) and self.envelopes:
            return _FakeResponse(self.envelopes.pop(0))
        for path, page in self.pages.items():
            if request.full_url.endswith(path):
                return _FakeResponse(page)
        return _FakeResponse("")

    def posted_to(self, path: str) -> list:
        return [
            request
            for request in self.requests
            if request.data is not None and request.full_url.endswith(path)
        ]

    def posts(self) -> list:
        return [r for r in self.requests if r.data is not None]


def _envelope(**block) -> str:
    return json.dumps({"crossover_v2": block})


def _opener(*, v2=None, envelopes=None, raises=None, **pages) -> _FakeOpener:
    return _FakeOpener(
        {
            wc.CSRF_PAGE_PATH: '<meta name="jts-csrf" content="tok-abcd1234">',
            wc.STATUS_PATH: _envelope(**(v2 or {})),
            wc.SESSION_PATH: pages.get("session", "{}"),
            wc.APPLY_PATH: pages.get("apply", '{"status": "applied"}'),
        },
        envelopes=envelopes,
        raises=raises,
    )


def _lost(code: int) -> Exception:
    """What a dead daemon (0) and a refusing one (403) raise at the opener."""
    if not code:
        return urllib.error.URLError("[Errno 111] Connection refused")
    return urllib.error.HTTPError(
        "http://127.0.0.1", code, "Forbidden", {}, io.BytesIO(b"nope")
    )


#: The answer budgets in bytes (ADR-0460 §3): a token is about 4 bytes.
_PLAN_BYTES, _RUN_BYTES = 4000, 2000


def _tune(argv, opener, monkeypatch, capsys):
    """The verb's exit code and the ONE document it answered with on stdout."""
    monkeypatch.setattr(tune_run, "WizardClient", partial(wc.WizardClient, opener=opener))
    monkeypatch.setattr(tune_run, "speaker_url", lambda path: f"http://jts3.local{path}")
    code = tune.main(list(argv))
    out = capsys.readouterr().out
    return code, json.loads(out)


def _size(body) -> int:
    return len(json.dumps(body, separators=(",", ":")))


def _calls(body) -> list[str]:
    return [entry["call"] for entry in body["next"]]


@pytest.fixture(autouse=True)
def arm_runtime(monkeypatch):
    mover, trail, clock = FakeMover(), _RecordingTrail(), FakeWalkClock()
    monkeypatch.setattr(mover, "available", Mock(return_value=True), raising=False)
    threads = []
    real_thread = threading.Thread

    def thread(**kw):
        worker = real_thread(**kw)
        worker.join = Mock(wraps=worker.join)
        threads.append(worker)
        return worker
    monkeypatch.setattr(aw.threading, "Thread", thread)
    pause = threading.Event()

    def sleep(seconds):
        clock.sleep(seconds)
        pause.wait(.001)
    monkeypatch.setattr(aw, "ArmWalk", partial(aw.ArmWalk, clock=clock.now, sleep=sleep))
    factory = Mock(return_value=mover, timeout_s=aw.TurntableMover.timeout_s)
    monkeypatch.setattr(aw, "TurntableMover", factory)
    session = Mock(side_effect=lambda **kw: LiveThen(_COMPLETE))
    monkeypatch.setattr(aw, "LoopbackSession", session)
    monkeypatch.setattr(aw, "Trail", lambda: trail)
    install = Mock(wraps=aw.install_park_on_signals)
    monkeypatch.setattr(aw, "install_park_on_signals", install)
    with _own_signals():
        yield SimpleNamespace(install=install, mover=mover, trail=trail, threads=threads, session=session)


@pytest.fixture
def arm_plan_answer(monkeypatch):
    monkeypatch.setattr(tune_run, "_wait", lambda client, args, **kw: tune_run.answer(
        args.verb, schema=None, subject={}, parameters={}, line=""))


@pytest.fixture
def door(monkeypatch):
    """The session door behind the CLI's post, on the facts that the CLI's plan reads.
    It answers what it staged, or its refusal (HTTP 400)."""
    topology, context = mono_output_topology(), _inline_context()
    context = with_rear_target(replace(context, topology=topology,
                                       driver_bands={role.role: role.band for role in context.roles_bands}))
    store = _RecordingCheckStore()
    for target, name, value in (
        (v2host, "resolve_conductor_context", lambda _status: context),
        (preflight_facts, "read_preflight_facts",
         lambda plan, *, context=None, **kw: tune_run.read_preflight_facts(plan, **kw)),
        (v2volume, "session_volume_plan", lambda: SimpleNamespace(needs_recovery=False)),
        (v2volume, "v2_volume_recovery_active", lambda: False),
        (v2evidence, "open_v2_evidence_store", lambda _topology: (store, store.session_id)),
        (correction_crossover_backend, "status_payload", dict),
        (correction_runtime, "read_json_body", lambda handler: handler.body),
    ):
        monkeypatch.setattr(target, name, value)

    def serve(opener):
        answer = opener.open

        def stage(request, timeout=None):
            if request.data is None or not request.full_url.endswith(wc.SESSION_PATH):
                return answer(request, timeout)
            opener.requests.append(request)
            monkeypatch.setattr(correction_capture, "_pending_capture", None)
            monkeypatch.setattr(correction_capture, "_capture_slot", None)
            try:
                staged = correction_handlers._handle_crossover_v2_capture(SimpleNamespace(body=json.loads(request.data)))
            except ValueError as refused:
                raise urllib.error.HTTPError(request.full_url, 400, "Bad Request", {},
                                             io.BytesIO(json.dumps(refusal_envelope(refused)).encode())) from None
            opener.staged.append(json.loads(json.dumps(staged)))
            return _FakeResponse(json.dumps(staged))

        opener.open, opener.staged, opener.store = stage, [], store
        return opener

    return serve


def _posted_plan(opener):
    """The plan the request the CLI posted resolves to, on a two-way speaker."""
    request = json.loads(opener.posted_to(wc.SESSION_PATH)[0].data)["request"]
    return resolve_plan(RunRequest.from_mapping(request), targets=lambda side: ("tweeter", "woofer"))


#: A staged run as the session door answers one.
_STAGED = json.dumps({"capture": {"session_id": "run-1"},
                      "staged": {"subject": {}, "parameters": {}, "schedule": {}}})


@pytest.fixture
def preflight_ready(monkeypatch):
    monkeypatch.setattr(tune_run, "read_preflight_facts", ready_facts)


@pytest.fixture
def bank_trial(tuning_profile, isolated_candidate_bank, monkeypatch):
    candidates = {}

    def bank(resolution):
        candidate = replace(_room_candidate(tuning_profile), analysis={
            "measurement_status": "unmeasured", "resolution": resolution,
        })
        publish_authored_candidate(candidate)
        candidates[candidate.fingerprint] = candidate
        monkeypatch.setattr(tune_run, "read_preflight_facts",
                            lambda plan, **kw: ready_facts(plan, **kw, candidates=candidates))
        return candidate.fingerprint
    return bank


@pytest.mark.parametrize("resolution,flags,program,layout,mover", [
    ({"driver": "document", "room": "base"}, (), "speaker/mark", "speaker_mark", "human"),
    ({"driver": "document"}, ("--mover", "arm"), "speaker/mark", "speaker_mark", "arm"),
    ({"rear_calibration": "document"}, ("--mover", "arm"), "rear/express", "rear_express", "arm"),
    ({"rear_calibration": "document"}, ("--layout", "rear_express"), "rear/express", "rear_express", "human"),
    ({"alignment": "cleared"}, (), "speaker/mark", "speaker_mark", "human"),
    ({"bass": "document"}, ("--mover", "human"), "room/seat", "seat_express", "human"),
    ({"room": "document"}, ("--mover", "arm"), "room/seat", "room_quick", "arm"),
    ({"room": "document"}, ("--layout", "seat_cloud"), "room/seat", "seat_cloud", "human"),
    ({"driver": "document", "room": "document"}, (), "room/seat", "seat_express", "human"),
    ({"room": "document", "bass": "document"}, (), "room/seat", "seat_express", "human"),
    ({"bass": "cleared"}, (), "room/seat", "seat_express", "human"),
    ({"bass": "document"}, ("--mover", "arm"), "room/seat", "room_quick", "arm"),
    ({"rear_calibration": "document"}, (), "rear/seat", "seat_express", "human"),
    ({"rear_calibration": "document", "driver": "document"}, (), "rear/seat", "seat_express", "human"),
    ({"rear_calibration": "document", "room": "document"}, (), "room/seat", "seat_express", "human"),
    ({"rear_calibration": "document", "bass": "document", "room": "document"}, (), "room/seat", "seat_express", "human"),
    ({"driver": "base", "alignment": "saved"}, (), None, None, None),
])
def test_a_tune_trial_runs_the_program_its_document_states(
    bank_trial, monkeypatch, capsys, resolution, flags, program, layout, mover, arm_plan_answer,
):
    """A document with a bass or room section trials in the room, rear included: a rear
    take plays bass and room off (ADR-0429, ADR-0436)."""
    fingerprint = bank_trial(resolution)
    opener = _opener(session=_STAGED)
    code, body = _tune(["measure", "--tune", fingerprint, "--attest-rig-clear", *flags], opener, monkeypatch, capsys)
    if program is None:
        assert (code, body["code"], opener.posts()) == (EXIT_REFUSED, "trial_program_unknown", [])
        return
    assert code == 0 and body["view"] == "measure"
    plan = _posted_plan(opener)
    expected = run_preset(program, layout)
    assert (plan.program, plan.layout, plan.mover, plan.candidates) == (program, layout, mover, ("base", fingerprint))
    assert [(stop.pose.place, stop.candidate_id, stop.regime) for stop in plan.stops] == [
        (pose.place, candidate, "summed")
        for pose in expected.poses for _ in range(pose.repeats) for candidate in ("", fingerprint)
    ]
    # A run finds its own level (ADR-0403 §4).
    assert (plan.level.level_db, plan.level_source) == (None, "program_default")


@pytest.mark.parametrize("mover", ["human", "arm"])
def test_a_declared_crossover_states_no_trial_program(isolated_candidate_bank, monkeypatch, capsys, mover):
    topology = mono_output_topology()
    banked = publish_authored_candidate(candidate_from_design_draft(topology, standard_design_draft(topology)))
    opener = _opener(session=_STAGED)
    code, body = _tune(["measure", "--tune", banked.fingerprint, "--mover", mover, "--attest-rig-clear"],
                       opener, monkeypatch, capsys)
    assert (code, body["code"]) == (EXIT_REFUSED, "trial_program_unknown")
    assert _calls(body) == [tune_call("measure", "--program", "<program>", "--candidates", f"base,{banked.fingerprint}",
                                      installed=True)]
    assert not opener.requests


def test_a_tune_is_named_by_a_unique_start_and_an_ambiguous_one_lists_its_matches(
    bank_trial, monkeypatch, capsys, arm_plan_answer,
):
    """See ADR-0460 §5."""
    fingerprint = bank_trial({"driver": "document"})
    opener = _opener(session=_STAGED)
    code, _ = _tune(["measure", "--tune", fingerprint[:8]], opener, monkeypatch, capsys)
    assert code == EXIT_OK and _posted_plan(opener).candidates == ("base", fingerprint)

    twins = [fingerprint[:8] + "0" * 56, fingerprint[:8] + "1" * 56]
    monkeypatch.setattr(tune_bank, "_verified_candidates",
                        lambda paths: [SimpleNamespace(fingerprint=one) for one in twins])
    opener = _opener(session=_STAGED)
    code, body = _tune(["measure", "--tune", fingerprint[:8]], opener, monkeypatch, capsys)
    assert (code, body["code"], body["evidence"]["matches"]) == (EXIT_REFUSED, "id_ambiguous", twins)
    assert body["next"] and not opener.requests


@pytest.mark.parametrize("named,flags,repeats", [
    ({"driver": "document"}, (), 2),
    ({"bass": "document"}, ("--mover", "human", "--repeats", "3"), 3),
    (None, ("--program", "room", "--layout", "seat_express"), 1),
])
def test_plan_and_measure_build_one_run_for_the_same_options(preflight_ready, bank_trial, door, monkeypatch, capsys,
                                                             named, flags, repeats):
    """The plan states the run that the session door stages from measure's request. It
    posts nothing, and its next call is that measure call."""
    words = ("--tune", bank_trial(named)) if named else ()
    silent = _opener()
    code, priced = _tune(["plan", *words, *flags, "--detail"], silent, monkeypatch, capsys)
    assert (code, priced["view"], priced["schema"], silent.requests) == (0, "plan", ANSWER_SCHEMAS["plan --program"], [])
    measure, = _calls(priced)
    _sudo, _path, *argv = shlex.split(measure)
    assert argv[0] == "measure"
    opener = door(_opener())
    code, ran = _tune(argv, opener, monkeypatch, capsys)
    assert code == 0 and (priced["subject"], priced["parameters"]) == (ran["subject"], ran["parameters"])
    assert (priced["parameters"]["repeats"], priced["parameters"]["driver"]) == (repeats, None)
    staged, = opener.staged
    assert {key: priced[key] for key in staged["staged"]["schedule"]} == staged["staged"]["schedule"]
    code, short = _tune(["plan", *words, *flags], _opener(), monkeypatch, capsys)
    assert code == 0 and _size(short) <= _PLAN_BYTES
    assert sum(spot["captures"] for spot in short["spots"]) == len(priced["schedule"])


def test_room_default_uses_the_human_seat_set(preflight_ready, door, monkeypatch, capsys):
    opener = door(_opener())
    code, _ = _tune(["measure", "--program", "room"], opener, monkeypatch, capsys)
    assert code == 0
    plan = _posted_plan(opener)
    assert (plan.program, plan.mover) == ("room/seat", "human")
    assert [(stop.pose.kind, stop.pose.seat_offset_m) for stop in plan.stops] == [
        ("seat", (0, 0, 0)), ("seat", (0.3, 0, 0)), ("seat", (0, 0.3, 0)),
    ]


@pytest.mark.parametrize("layout,mover,spots,confirm", [
    ("seat_express", None, 3, tune_call("wait", installed=True)),
    ("seat_cloud", "confirmed", 11, tune_call("wait", "--placed", "--pose", "1", installed=True)),
])
@pytest.mark.parametrize("candidates", [None, "base"])
def test_measure_posts_its_request_and_returns_at_once(preflight_ready, door, monkeypatch, capsys, candidates, layout,
                                                       mover, spots, confirm):
    """This CLI confirms a confirmed mover's placement; a person confirms their own on
    the page (#5737)."""
    opener = door(_opener())
    argv = ["measure", "--program", "room", "--layout", layout, "--level-db", "-25"]
    argv += ["--candidates", candidates] if candidates else []
    argv += ["--mover", mover] if mover else []
    code, body = _tune(argv, opener, monkeypatch, capsys)
    assert code == 0 and _size(body) <= _RUN_BYTES
    assert json.loads(opener.posted_to(wc.SESSION_PATH)[0].data) == {"request": {
        "program": "room", "layout": layout, "level_db": -25.0,
        **({"candidates": candidates} if candidates else {}), **({"mover": mover} if mover else {})}}
    staged, = opener.staged
    assert (body["subject"], body["parameters"]) == (staged["staged"]["subject"], staged["staged"]["parameters"])
    assert (body["state"], body["spot"], body["spots"], body["captures_per_spot"]) == ("needs_person", 1, spots, [1] * spots)
    assert body["prompt"] and body["link"].endswith(wc.CSRF_PAGE_PATH)
    assert _calls(body) == [confirm, tune_call("wait", "--stop", installed=True)]
    assert body["subject"] == ({"candidate_ids": [candidates]} if candidates else {})
    assert body["parameters"] == {"program": "room/seat", "layout": layout, "mover": mover or "human",
                                  "level_db": -25, "repeats": 1, "driver": None}
    assert not any(r.full_url.endswith(wc.STATUS_PATH) for r in opener.requests)


def test_a_plan_answers_without_posting(preflight_ready, monkeypatch, capsys):
    opener = _opener()
    code, body = _tune(["plan", "--program", "speaker"], opener, monkeypatch, capsys)
    assert code == 0 and body["schema"] == ANSWER_SCHEMAS["plan --program"] and not body["issues"]
    assert not opener.requests


def test_a_bare_bass_refuses_and_leads_to_the_in_room_run_it_rides_on(preflight_ready, monkeypatch, capsys):
    """Bass has no preset of its own (ADR-0431 §3)."""
    opener = _opener()
    code, refused = _tune(["plan", "--program", "bass"], opener, monkeypatch, capsys)
    assert (code, refused["code"]) == (1, "program_plan_shape_invalid")
    words = shlex.split(refused["next"][0]["call"])[2:]
    code, body = _tune(words, opener, monkeypatch, capsys)
    assert code == 0 and "bass" in run_preset(body["parameters"]["program"]).purposes
    assert refused["evidence"]["start"] == {"preset": body["parameters"]["program"], "layout": body["parameters"]["layout"]}
    assert not opener.requests


_NEAR_FIELD_POSES = json.dumps([{"azimuth_deg": 0, "elevation_deg": 0, "kind": "close", "distance_m": mm / 1000,
                                  "driver": "woofer"} for mm in (12, 24)])


@pytest.mark.parametrize("program,flag,value", [("speaker", "--layout", "baseline_express"),
                                                ("rear/pair", "--poses", FRONT_AND_BEHIND_POSES),
                                                ("nearfield", "--poses", _NEAR_FIELD_POSES)])
@pytest.mark.parametrize("repeats", [None, 1, 2])
def test_run_repeats_replace_each_pose_count(preflight_ready, bank_trial, door, monkeypatch, capsys, program, flag,
                                            value, repeats):
    opener = door(_opener())
    argv = ["measure", "--program", program, flag, value]
    if program.startswith("rear"):
        argv += ["--candidates", bank_trial({"rear_calibration": "document"})]
    selected = run_preset(program, **{flag.removeprefix("--"): value})
    if repeats is not None:
        argv += ["--repeats", str(repeats)]
    code, body = _tune(argv, opener, monkeypatch, capsys)
    assert code == 0
    plan = _posted_plan(opener)
    assert Counter(stop.pose.place for stop in plan.stops) == {
        pose.place: pose.repeats if repeats is None else repeats for pose in selected.poses
    }
    # The answer counts takes per pose and configuration (ADR-0389).
    takes = sorted({pose.repeats if repeats is None else repeats for pose in selected.poses})
    assert (body["parameters"]["repeats"], body["parameters"]["driver"]) == (
        takes[0] if len(takes) == 1 else takes, "woofer" if program == "nearfield" else None)


@pytest.mark.parametrize("flags,asked", [
    (["--program", "room", "--layout", "seat_cloud", "--level-db", "-25"],
     {"program": "room", "layout": "seat_cloud", "level_db": -25}),
    (["--program", "rear", "--poses", "0,-45,45", "--repeats", "2", "--mover", "human"],
     {"program": "rear", "poses": [0, -45, 45], "repeats": 2, "mover": "human"}),
    (["--program", "nearfield", "--poses", _NEAR_FIELD_POSES], {"program": "nearfield", "poses": json.loads(_NEAR_FIELD_POSES)}),
    (["--program", "speaker", "--candidates", "base,{fp}"], {"program": "speaker", "candidates": ["base", "{fp}"]}),
    (["--program", "speaker", "--layout", "seat_cloud"], {"program": "speaker", "layout": "seat_cloud"}),
    (["--program", "nearfield", "--driver", "woofer:rear"], {"program": "nearfield", "driver": "woofer:rear"}),
])
def test_a_request_states_the_run_its_flags_state(preflight_ready, bank_trial, monkeypatch, capsys, flags, asked):
    fingerprint = bank_trial({"driver": "document"})
    asked = json.loads(json.dumps(asked).replace("{fp}", fingerprint))
    _, by_flags = _tune(["plan", *(flag.replace("{fp}", fingerprint) for flag in flags)], _opener(), monkeypatch, capsys)
    _, by_request = _tune(["plan", "--request", json.dumps(asked)], _opener(), monkeypatch, capsys)
    assert {**by_request, "next": None} == {**by_flags, "next": None}


@pytest.mark.parametrize("key", REQUEST_KEYS)
def test_the_measure_call_a_plan_names_states_every_key_of_the_run(preflight_ready, monkeypatch, capsys, key):
    value = {"program": "room", "layout": "rear_express", "poses": "0,-45", "driver": "woofer", "side": "left",
             "candidates": "base", "repeats": "2", "mover": "confirmed", "level_db": "-25"}[key]
    program = {"program": value, "driver": "nearfield"}.get(key, "rear/pair")
    flags = [] if key == "program" else [f"--{key.replace('_', '-')}", value]
    read = Mock(side_effect=tune_run.preflight_run)
    monkeypatch.setattr(tune_run, "preflight_run", read)
    monkeypatch.setattr(tune_run, "near_field_drivers", lambda *_: ("woofer",))
    code, planned = _tune(["plan", "--program", program, *flags], _opener(), monkeypatch, capsys)
    assert code == 0
    _sudo, _path, verb, *argv = shlex.split(_calls(planned)[0])
    assert verb == "measure"
    _tune(["plan", *argv], _opener(), monkeypatch, capsys)
    typed, named = (call.args[0] for call in read.call_args_list)
    assert getattr(typed, key) != RunRequest.__dataclass_fields__[key].default
    assert named == typed


@pytest.mark.parametrize("repeats", [None, 2])
def test_a_front_and_behind_plan_counts_each_candidate_at_both_poses(monkeypatch, capsys, repeats):
    preset_row, topology = _rear_pair("mono")
    candidates = [_candidate(preset=preset_row, rear_calibration=_rear_document(rear_muted=muted),
                             program_id=f"rear-{index}") for index, muted in enumerate((False, False, True))]
    bank = {candidate.fingerprint: candidate for candidate in candidates}
    monkeypatch.setattr(tune_run, "read_preflight_facts", lambda plan, **kw: ready_facts(
        plan, **kw, candidates=bank, declared_target_ids=tuple(
            measurement_target_id(t["role"], t.get("output_variant", "primary"))
            for t in active_driver_targets(topology))))
    names = ("base", *bank)
    assert len(names) == 4
    argv = ["plan", "--program", "rear/express", "--poses", FRONT_AND_BEHIND_POSES, "--candidates", ",".join(names), "--detail"]
    if repeats is not None:
        argv += ["--repeats", str(repeats)]
    opener = _opener()
    code, body = _tune(argv, opener, monkeypatch, capsys)
    assert code == 0 and body["schema"] == ANSWER_SCHEMAS["plan --program"] and body["issues"] == []
    assert (body["subject"], body["parameters"]["repeats"]) == ({"candidate_ids": list(names)}, repeats or 1)
    assert not opener.requests
    poses = run_preset("rear/express", poses=FRONT_AND_BEHIND_POSES).poses
    assert Counter((tuple(row["pose"]), row["candidate_id"]) for row in body["schedule"]) == {
        (pose.place, name): repeats or 1 for pose in poses for name in names}
    assert {row["regime"] for row in body["schedule"]} == {"summed"}
    assert len(body["schedule"]) == 8 * (repeats or 1)


def _run_opener(capture):
    opener = _opener()
    opener.pages[wc.STATUS_PATH] = json.dumps({"crossover_v2": {}, "capture": {"kind": "crossover_v2:session",
                                                                               "session_id": "run-1", **capture}})
    return opener


@pytest.mark.parametrize("status", ["awaiting_join", "running", *sorted(wc.SESSION_ENDED_STATUSES)])
@pytest.mark.parametrize("session_id", [None, "run-1"])
def test_wait_stop_posts_the_stop_only_for_a_live_run(status, session_id, monkeypatch, capsys):
    opener = _run_opener({"status": status, "session_id": session_id, "code": "user_stopped"})
    opener.pages[wc.CAPTURE_CANCEL_PATH] = json.dumps({"capture": {"session_id": "run-1", "status": "stopping"}})
    code, body = _tune(["wait", "--stop", "--timeout", "0"], opener, monkeypatch, capsys)
    assert opener.requests[0].full_url.endswith(wc.STATUS_PATH)
    if session_id is None or status in wc.SESSION_ENDED_STATUSES:
        assert (code, body["code"], _calls(body)) == (EXIT_REFUSED, "run_not_live", [tune_call("plan", installed=True)])
        assert not opener.posts()
    else:
        assert code == EXIT_OK and body["state"] == "running"
        assert len(opener.posts()) == 1
        assert json.loads(opener.posted_to(wc.CAPTURE_CANCEL_PATH)[0].data) == {"reason": "user_stopped"}


@pytest.mark.parametrize("joining", [True, False])
@pytest.mark.parametrize("mover", MOVERS)
def test_wait_placed_releases_only_confirmed_holds_then_waits(joining, mover, monkeypatch, capsys):
    """The run still holds the next spot, so the wait answers at once."""
    from jasper.active_speaker.run.position_gate import POSITION_READY_ENDPOINT
    hold = {"index": 1, "attempt": 1, "mover": mover, "prompt": {"title": "Place it", "body": "At the seat."}}
    opener = _run_opener({"status": "awaiting_join" if joining else "running",
                          "join" if joining else "position_pending": hold})
    opener.pages[POSITION_READY_ENDPOINT] = '{"ok": true}'
    code, body = _tune(["wait", "--placed", "--pose", "1", "--timeout", "0"], opener, monkeypatch, capsys)
    posts = opener.posted_to(POSITION_READY_ENDPOINT)
    if mover == "confirmed":
        assert code == 0 and json.loads(posts[0].data) == {"index": 1, "attempt": 1, "run_id": "run-1"}
        assert (body["state"], body["spot"], body["prompt"]) == ("needs_person", 1, hold["prompt"])
        assert _calls(body)[0] == tune_call("wait", "--placed", "--pose", "1", installed=True)
        assert _size(body) <= _RUN_BYTES
    else:
        assert code == 1 and body["code"] == "walk_mover_mismatch"
        assert not posts


def test_wait_placed_refuses_a_confirmation_for_another_spot(monkeypatch, capsys):
    """The run waits at spot 2, not 1."""
    opener = _run_opener({"status": "running", "run": {"pose": 2},
                          "position_pending": {"index": 3, "attempt": 1, "mover": "confirmed"}})
    code, body = _tune(["wait", "--placed", "--pose", "1"], opener, monkeypatch, capsys)
    assert (code, body["code"]) == (EXIT_REFUSED, "position_mismatch") and not opener.posts()


def test_wait_stop_runs_for_a_user_who_cannot_read_the_speaker_state(monkeypatch, capsys):
    """``wait --stop`` ends a sounding run, so no guard may stand in front of it."""
    deny_reading(monkeypatch, *(resolve() for resolve in LOCAL_STATE_PATHS))
    opener = _run_opener({"status": "running"})
    opener.pages[wc.CAPTURE_CANCEL_PATH] = '{"capture": {"session_id": "run-1", "status": "stopping"}}'
    code, body = _tune(["wait", "--stop", "--timeout", "0"], opener, monkeypatch, capsys)
    assert code == EXIT_OK and body.get("code") is None
    assert opener.posted_to(wc.CAPTURE_CANCEL_PATH)


def test_wait_with_a_zero_timeout_reads_the_run_once(monkeypatch, capsys):
    progress = {"pose": 2, "poses": 3, "config": 1, "configs": 2, "attempt": 3,
                "fault": "capture_clipped", "next_action": "retake_quieter", "faults": [{"fault": "capture_clipped"}]}
    opener = _run_opener({"status": "running", "run": progress})
    code, body = _tune(["wait", "--timeout", "0"], opener, monkeypatch, capsys)
    assert code == 0 and _size(body) <= _RUN_BYTES
    assert (body["state"], body["spot"], body["spots"], body["fault"]) == ("running", 2, 3, "capture_clipped")
    assert _calls(body) == [tune_call("wait", installed=True)]
    assert len(opener.requests) == 1


def test_wait_at_a_persons_hold_names_the_page_as_measure_does(monkeypatch, capsys):
    """An agent that joins a live run must learn where the person presses."""
    hold = {"index": 2, "attempt": 1, "mover": "human", "prompt": {"title": "Move it", "body": "Right."}}
    opener = _run_opener({"status": "running", "run": {"pose": 2, "poses": 3}, "position_pending": hold})
    code, body = _tune(["wait", "--timeout", "0"], opener, monkeypatch, capsys)
    assert (code, body["state"], body["spot"]) == (EXIT_OK, "needs_person", 2)
    assert body["link"].endswith(wc.CSRF_PAGE_PATH) and _size(body) <= _RUN_BYTES
    assert _calls(body) == [tune_call("wait", installed=True), tune_call("wait", "--stop", installed=True)]


def test_wait_with_no_live_run_refuses_and_names_the_plan(monkeypatch, capsys):
    opener = _opener()
    code, body = _tune(["wait"], opener, monkeypatch, capsys)
    assert (code, body["code"], _calls(body)) == (EXIT_REFUSED, "run_not_live", [tune_call("plan", installed=True)])
    assert len(opener.requests) == 1


@pytest.mark.parametrize("record", [None, '{"session_id": "', "whole", "older", "disk full"],
                         ids=["missing", "truncated", "whole", "older", "disk-full"])
def test_wait_banks_a_round_that_a_restart_cut(record, monkeypatch, capsys, tmp_path):
    """A restarted service holds no run: the newest round cut from banking is found on
    disk. A failed bank names the wait that retries it."""
    session = round_inputs(bank_measure_round(tmp_path / "live")).session_dir
    mark_state(session, "closed")
    monkeypatch.setenv(SESSIONS_DIR_ENV, str(session.parent))
    banked, _ = rounds_bank.finish_round(session)
    whole = (banked.path / "provenance.json").read_text()
    (banked.path / "provenance.json").unlink()
    if record == "older":
        newer = shutil.copytree(session, session.with_name("newer"))
        info = json.loads((newer / "info.json").read_text())
        (newer / "info.json").write_text(json.dumps({**info, "session_id": "newer", "started_at": info["started_at"] + 60}))
        assert rounds_bank.finish_round(newer)[0].path.name == "newer"
    elif record:
        (banked.path / "provenance.json").write_text(whole if record == "whole" else record)
    (banked.path / "left-by-the-first-bank").touch()
    if record == "disk full":
        with monkeypatch.context() as patch:
            patch.setattr(rounds_packet, "write_round_packet", Mock(side_effect=OSError(errno.ENOSPC, record)))
            code, body = _tune(["wait", "--timeout", "0"], _opener(), monkeypatch, capsys)
        assert (code, _calls(body)) == (EXIT_WRITE_FAILED, [tune_call("wait", "--timeout", "0", installed=True)])

    code, body = _tune(["wait", "--timeout", "0"], _opener(), monkeypatch, capsys)

    kept = (banked.path / "left-by-the-first-bank").exists()
    if record in ("whole", "older"):
        assert (code, body["code"], kept) == (EXIT_REFUSED, "run_not_live", True)
        return
    assert (code, body["state"], body["result"], body["subject"], kept) == (
        EXIT_OK, "done", "complete", {"round_id": banked.path.name}, False)
    assert json.loads((banked.path / "provenance.json").read_text())["session_id"] == session.name


@pytest.mark.parametrize("argv, again", [
    (["wait", "--stop"], ["wait", "--stop"]), (["wait", "--timeout", "0"], ["wait", "--timeout", "0"]),
    (["measure"], ["wait", "--timeout", "0"]),
])
def test_a_call_the_speaker_did_not_answer_is_lost_not_refused(preflight_ready, monkeypatch, capsys, argv, again):
    """The state is asked for one more time; when that fails too, status is the way on."""
    lost = {path: _lost(0) for path in (wc.STATUS_PATH, wc.SESSION_PATH)}
    code, body = _tune(argv, _opener(raises=lost), monkeypatch, capsys)
    assert (code, body["code"]) == (EXIT_UNREADABLE, wc.REASON_ANSWER_LOST)
    assert _calls(body) == [tune_call(*words, installed=True) for words in (again, ["status"])]


def test_wait_prints_composed_measurement_lines(capsys, monkeypatch):
    progress = {"measurement": 2, "measurements": 3, "pose": 2, "poses": 3, "sweep": 4, "sweeps_per_pose": [7, 7, 7],
                "pose_details": [{}, {}, {}], "role": "tweeter", "repeat": 2, "repeats": 3}
    monkeypatch.setattr(tune_run, "wait_for_round", lambda *a, on_progress, **kw: (
        on_progress(progress), {"status": "terminal", "captured": False})[1])
    assert tune_run._wait(None, SimpleNamespace(verb="wait", detail=False), timeout_s=1) == 0
    lines = round_lines(progress)
    assert capsys.readouterr().err.splitlines()[:len(lines)] == lines


@pytest.mark.parametrize("code, words", [
    ("measurement_baseline_unavailable", ["status"]), (None, ["plan"]),
])
def test_a_run_that_ended_before_it_captured_names_its_codes_next(capsys, monkeypatch, code, words):
    """A run without a base sends the agent to status, which names the person's way."""
    monkeypatch.setattr(tune_run, "wait_for_round", lambda *a, **kw: {"status": "terminal", "captured": False,
                                                                       "code": code})
    assert tune_run._wait(None, SimpleNamespace(verb="wait", detail=False), timeout_s=1) == 0
    assert [one["call"] for one in json.loads(capsys.readouterr().out)["next"]] == [tune_call(*words, installed=True)]


def test_wait_lists_a_banked_rounds_coverage_as_the_page_does(capsys, monkeypatch):
    """The live facts count no unmeasured spot; only the banked packet lists them."""
    progress = {"status": "complete", "round_dir": "round-1", "takes": 0, "not_measured": 0}
    covered = ["first covered spot", "second covered spot"]
    monkeypatch.setattr(run_words, "packet_lines", lambda directory: covered if directory == "round-1" else [])
    monkeypatch.setattr(tune_run, "wait_for_round", lambda *a, on_progress, **kw: (
        on_progress(progress), {"status": "terminal", "captured": False})[1])
    assert tune_run._wait(None, SimpleNamespace(verb="wait", detail=False), timeout_s=1) == 0
    printed = capsys.readouterr().err.splitlines()
    assert printed[:len(covered)] == covered == plan_choices.round_status({"run": progress})
    assert not set(round_lines(progress)) & set(printed)


@pytest.mark.parametrize("captures,status,reason,result,polls,elapsed", [
    ([{"session_id": "run-1", "status": "starting"}, {"session_id": "run-1", "status": "awaiting_capture"},
      {"session_id": "run-1", "status": "complete", "run": {"status": "complete"}}],
     "terminal", None, "complete", 3, 10),
    ([{"session_id": "run-2", "status": "running"}],
     "failed", "run_not_current", None, 1, 0),
    ([None], "failed", "run_not_live", None, 1, 0),
    ([{"session_id": "run-1", "status": "awaiting_capture"}], "timed_out", "wait_timeout", None, 4, 20),
])
def test_wait_uses_live_capture_identity(captures, status, reason, result, polls, elapsed):
    envelopes = [json.dumps({
        "crossover_v2": {"session_id": "old", "phase": "review"},
        **({"capture": {"kind": "crossover_v2:session", **capture}} if capture is not None else {}),
    }) for capture in captures]
    opener = _FakeOpener({wc.STATUS_PATH: envelopes[-1]}, envelopes)
    client = wc.WizardClient(host_header="jts3.local", opener=opener)
    clock = FakeWalkClock(max_sleeps=4)
    start = clock.now()
    initial_http, initial = client.run_status("run-1")
    if status == "failed":
        assert (initial_http, initial["run_id"], initial["code"]) == (409, "run-1", reason)
    else:
        assert initial_http == 200
        assert initial["status"] == captures[0]["status"]
    opener.envelopes, opener.requests = list(envelopes), []
    answer = wc.wait_for_round(client, run_id="run-1", timeout_s=20,
                               now=clock.now, sleep=clock.sleep)
    assert answer["run_id"] == "run-1"
    assert (answer["status"], answer.get("reason"), answer.get("result")) == (status, reason, result)
    assert len(opener.requests) == polls
    assert clock.now() - start == elapsed
    assert not opener.posts()


@pytest.mark.parametrize("mover,status,polls", [("confirmed", "needs_person", 1), ("human", "timed_out", 4),
                                                ("arm", "timed_out", 4)])
def test_the_wait_returns_when_the_run_waits_for_this_client_to_confirm(mover, status, polls):
    """A person's hold on the page and an arm's hold are not this client's to answer.
    With no id the wait follows the live run."""
    opener = _run_opener({"status": "running", "position_pending": {"index": 2, "attempt": 1, "mover": mover}})
    client = wc.WizardClient(opener=opener)
    clock = FakeWalkClock(max_sleeps=4)
    answer = wc.wait_for_round(client, run_id=None, timeout_s=20, now=clock.now, sleep=clock.sleep)
    assert (answer["status"], answer["run_id"], len(opener.requests)) == (status, "run-1", polls)


def test_wait_publishes_operator_stop_reason(tmp_path):
    banked = rounds_bank.BankedRound(tmp_path, {})
    (tmp_path / "packet.json").write_text(json.dumps({"result": "partial", "reason": "user_stopped"}))
    answer = rounds_packet.wait_answer(banked, {"result": "failed", "reason": None}, verbose=False)
    assert answer["reason"] == "user_stopped"


@pytest.mark.parametrize("status", ["stopped", "failed", "complete", "awaiting_join", "running"])
@pytest.mark.parametrize("reason", [None, "user_stopped"])
def test_wizard_client_without_session_keeps_ended_status(status, reason):
    ended = status == "stopped" and reason is not None
    opener = _run_opener({"session_id": None, "status": status, "code": reason})
    client = wc.WizardClient(opener=opener)
    http, report = client.run_status("run-1")
    assert http == (200 if ended else 409)
    assert report["code"] == ("user_stopped" if ended else "run_not_live")
    if ended:
        assert report["status"] == status
        opener.requests.clear()
        clock = FakeWalkClock(max_sleeps=0)
        answer = wc.wait_for_round(client, run_id="run-1", timeout_s=20,
                                   now=clock.now, sleep=clock.sleep)
        assert answer == {**report, "status": "terminal"}
        assert len(opener.requests) == 1


@pytest.mark.parametrize("capture,state,reason,banked", [
    ({"status": "complete", "run": {"status": "complete"}}, "done", None, True),
    ({"status": "stopped", "code": "user_stopped", "run": {"status": "partial"}}, "stopped", "user_stopped", True),
    ({"status": "failed", "code": "spl_ceiling_exceeded", "run": {"status": "partial"}}, "failed",
     "spl_ceiling_exceeded", True),
    ({"status": "failed", "run": {"status": "partial", "fault": "capture_clipped"}}, "failed", "capture_clipped", True),
    ("user_stopped", "stopped", "user_stopped", False),
    ("capture_clipped", "failed", "capture_clipped", False),
], ids=["complete", "stopped_by_the_person", "spl_stop", "capture_fault", "never_joined", "never_joined_fault"])
def test_a_finished_wait_states_how_the_run_ended(capture, state, reason, banked, monkeypatch, capsys, tmp_path):
    """``state`` is ``done`` only for a run that measured all it planned. A run that
    nobody joined banks nothing."""
    if banked:
        (tmp_path / "packet.json").write_text(json.dumps({"preset": "room/seat"}))
        monkeypatch.setattr(rounds_bank, "bank_round", lambda path, **kw: rounds_bank.BankedRound(tmp_path, {"views": []}))
        monkeypatch.setattr(tune_run, "_round_session_dir", lambda run: str(tmp_path))
        opener = _run_opener(capture)
    else:
        monkeypatch.setattr(correction_capture, "_capture_slot", None)
        monkeypatch.setattr(correction_capture, "_pending_capture",
                            (SimpleNamespace(label="crossover_v2:session"), None))
        opener = _run_opener({**correction_capture._request_capture_stop("crossover_v2:", capture), "session_id": None})
        monkeypatch.setattr(tune_run, "_round_session_dir", Mock(side_effect=AssertionError("no capture bundle")))
    code, body = _tune(["wait", "--timeout", "0"], opener, monkeypatch, capsys)
    assert (code, body["state"], body["reason"], body["subject"].get("round_id")) == (
        EXIT_OK, state, reason, tmp_path.name if banked else None)
    facts = tune_call("facts", "--round", tmp_path.name, installed=True)
    assert _calls(body) == ([facts] if state == "done" else [facts, tune_call("plan", "--program", "room/seat", installed=True)]
                            if banked else [tune_call("plan", installed=True)])
    assert len(opener.requests) == 1


@pytest.mark.parametrize("detail,run_preset_name,sets,first", [
    (False, "speaker/mark", [(None, True, True), ("a" * 64, True, True)], ["facts"]),
    (True, "speaker/mark", [("a" * 64, True, True), ("b" * 64, False, True)], ["view candidates", "facts"]),
    (False, "speaker/mark", [("a" * 64, True, True), ("b" * 64, False, False)], ["facts"]),
    (False, "room/seat", [("a" * 64, True, True), ("a" * 64, False, True)], ["facts"]),
    (False, "nearfield/each", [(None, True, True)], ["view"]),
], ids=["base", "trial", "trial_with_no_kept_take", "check_of_the_applied_tune", "no_stage"])
def test_wait_banks_the_round_once_and_names_what_reads_it_first(monkeypatch, capsys, tmp_path, detail, run_preset_name,
                                                                 sets, first):
    """A trial is compared before its facts, which are the base's; ``facts`` refuses a round of no stage. The check
    run after an apply plays one tune twice, its base without the room and bass layers: ``view candidates`` refuses it."""
    from jasper.active_speaker.rounds.bookkeeping import run_bookkeeping

    views = [{"view": "frequency", "status": "written", "out": "frequency_view.json", "image": "frequency.png"}]
    banked = rounds_bank.BankedRound(tmp_path, {"manifest": "run_manifest.json", "views": views})
    calls = []
    monkeypatch.setattr(rounds_bank, "bank_round", lambda path, **kw: calls.append((path, kw)) or banked)
    monkeypatch.setattr(tune_run, "_round_session_dir", lambda run: str(tmp_path))
    opener = _run_opener({"status": "complete", "run": {"status": "complete", "manifest": "run_manifest.json"}})
    (tmp_path / "frequency.png").touch()
    (tmp_path / "packet.json").write_text(json.dumps({"preset": run_preset_name, "sets": [
        {"candidate_id": tune_id, "base": base, "takes": [{"selected": kept}]} for tune_id, base, kept in sets]}))
    code, body = _tune(["wait", "--timeout", "0", *(["--detail"] if detail else [])], opener, monkeypatch, capsys)
    assert _calls({"next": body.pop("next")}) == [tune_call(*verb.split(), "--round", tmp_path.name, installed=True)
                                                  for verb in first]
    assert code == 0 and calls == [(tmp_path, {"view_runner": run_bookkeeping})]
    assert body == {"view": "wait", "schema": ANSWER_SCHEMAS["wait"], "parameters": {},
                    "subject": {"round_id": tmp_path.name}, "state": "done",
                    "result": "complete", "reason": None, "preset": run_preset_name, "round_dir": str(tmp_path),
                    "packet": str(tmp_path / "packet.json"), "picture": str(tmp_path / "frequency.png"),
                    **({"views": views} if detail else {})}
    assert detail or _size(body) <= _RUN_BYTES


def test_wait_prints_a_banked_rounds_coverage_once(monkeypatch, capsys, tmp_path):
    """The run's last progress block already holds the page's coverage lines."""
    covered = ["first covered spot", "second covered spot"]
    banked = rounds_bank.BankedRound(tmp_path, {"manifest": "run_manifest.json", "views": []})
    monkeypatch.setattr(rounds_bank, "bank_round", lambda path, **kw: banked)
    monkeypatch.setattr(tune_run, "_round_session_dir", lambda run: str(tmp_path))
    monkeypatch.setattr(run_words, "packet_lines", lambda directory: covered)
    monkeypatch.setattr(tune_run, "packet_lines", lambda directory: covered)
    opener = _run_opener({"status": "complete", "run": {"status": "complete", "round_dir": str(tmp_path)}})
    monkeypatch.setattr(tune_run, "WizardClient", partial(wc.WizardClient, opener=opener))
    assert tune.main(["wait", "--timeout", "0"]) == 0
    assert [line for line in capsys.readouterr().err.splitlines() if line in covered] == covered


def test_program_choices_include_rear():
    args = tune.build_parser().parse_args(["measure", "--program", "rear"])
    assert args.program == "rear"


@pytest.mark.parametrize("argv,reason,evidence", [
    (["--program", "speaker", "--layout", "seat_cloud"], "measurement_layout_not_offered",
     {"preset": "speaker/mark", "layout": "seat_cloud", "offered": ["speaker_mark", "baseline_express", "baseline_full"]}),
    (["--program", "nearfield", "--driver", "woofer:rear"], "measurement_driver_not_offered", {"http": 400}),
])
def test_an_unoffered_layout_or_driver_refuses_by_name(preflight_ready, door, monkeypatch, capsys, argv, reason,
                                                       evidence):
    """The CLI refuses a layout before it posts, since the mover depends on it; the
    session door refuses the driver."""
    opener = door(_opener())
    code, body = _tune(["measure", *argv], opener, monkeypatch, capsys)
    assert (code, body["code"]) == (EXIT_REFUSED, reason)
    assert evidence.items() <= body["evidence"].items()
    assert len(opener.posted_to(wc.SESSION_PATH)) == ("http" in evidence)


@pytest.mark.parametrize("poses, azimuths", [
    ("-30,-10,10,30", (-30, -10, 10, 30)),
    ("-20", (-20,)),
])
def test_a_pose_set_reads_the_same_spaced_or_joined(poses, azimuths):
    spaced = tune.build_parser().parse_args(["measure", "--program", "rear", "--poses", poses])
    joined = tune.build_parser().parse_args(["plan", "--program", "rear", f"--poses={poses}"])
    assert spaced.poses == joined.poses == poses
    program = run_preset("rear", poses=spaced.poses)
    assert program.layout == "custom"
    assert tuple(pose.azimuth_deg for pose in program.poses) == azimuths


def test_a_rear_pair_at_custom_bearings_plans_branch_takes_on_the_applied_base(
    monkeypatch, capsys, preflight_ready, isolated_candidate_bank,
):
    """A pair at custom bearings stays a pair, never a summed round. It names no
    candidate and banks none (ADR-0386)."""
    code, body = _tune(["plan", "--program", "rear/pair", "--poses", "0,30", "--detail"], _opener(), monkeypatch, capsys)

    assert code == EXIT_OK
    assert [(row["pose"][1], row["candidate_id"], row["graph_scope"], row["regime"]) for row in body["schedule"]] == [
        (0, "base", "candidate_branches", "branches"), (30, "base", "candidate_branches", "branches")]
    assert tune_bank.banked_candidates() == []


@pytest.mark.parametrize("choice_id", ["room/seat", "rear/pair", "nearfield/each"])
def test_one_request_is_one_plan_from_the_cli_the_page_and_the_door(
    monkeypatch, preflight_ready, choice_id,
):
    """#5737"""
    topology, context = mono_output_topology(), _inline_context()
    context = with_rear_target(replace(context, topology=topology,
                                       driver_bands={role.role: role.band for role in context.roles_bands}))
    monkeypatch.setattr("jasper.active_speaker.plan.speaker_inputs.resolve_conductor_context",
                        lambda *_args, **_kwargs: context)
    monkeypatch.setattr(setup_steps, "load_commissioning_view", lambda **_: {
        "programs": RUNNABLE_PROGRAMS, "near_field_drivers": near_field_drivers(topology),
        "next_action": {"program": "speaker"}})
    body = next(c for c in plan_choices.round_choices({}, choice_id) if c["id"] == choice_id)["action"]["body"]
    monkeypatch.setattr(tune_run, "load_output_topology", lambda: topology)
    _, asked = tune_run.read_request(tune.build_parser().parse_args(["measure", "--request", json.dumps(body["request"])]))
    by_cli = tune_run.preflight_run(asked)
    admitted: list = []
    monkeypatch.setattr(v2host, "preflight", lambda *args: admitted.append(preflight(*args)) or admitted[-1])
    monkeypatch.setattr(v2host, "resolve_conductor_context", lambda _status: context)
    monkeypatch.setattr(preflight_facts, "read_preflight_facts", lambda plan, **_kw: ready_facts(plan))
    monkeypatch.setattr(v2volume, "session_volume_plan", lambda: SimpleNamespace(needs_recovery=False))
    store = _RecordingCheckStore()
    monkeypatch.setattr(v2evidence, "open_v2_evidence_store", lambda _topology: (store, store.session_id))

    v2host.prepare_v2_session(body, status={}, camilla_factory=None)

    by_door, = admitted
    assert by_door.plan == by_cli.plan
    assert type(by_door) is type(by_cli) is PreflightReport


@pytest.mark.parametrize("choice_id, takes", [("room/seat", 3)])
def test_the_page_and_the_session_preview_the_takes_the_run_plays(monkeypatch, choice_id, takes):
    """One schedule gives both previews: the moves, the probe and the prelude count
    once."""
    topology, context = mono_output_topology(), _inline_context()
    context = with_rear_target(replace(context, topology=topology,
                                       driver_bands={role.role: role.band for role in context.roles_bands}))
    monkeypatch.setattr("jasper.active_speaker.plan.speaker_inputs.resolve_conductor_context",
                        lambda *_args, **_kwargs: context)
    monkeypatch.setattr(setup_steps, "load_commissioning_view", lambda **_: {
        "programs": RUNNABLE_PROGRAMS, "near_field_drivers": near_field_drivers(topology),
        "next_action": {"program": "speaker"}})
    previewed: list = []
    preview = runner.preview_schedule

    def spy(*args):
        previewed.append((args, preview(*args)))
        return previewed[-1][1]

    monkeypatch.setattr(runner, "preview_schedule", spy)
    body = next(c for c in plan_choices.round_choices({}, choice_id) if c["id"] == choice_id)["action"]["body"]
    (_, priced, _), page = previewed[0][0], previewed[0][1]
    request = resolve_plan(RunRequest.from_mapping(body["request"]), targets=lambda side: near_field_drivers(topology, side))
    captures = prepare_plan_captures(request, roles_bands=context.roles_bands)
    assert [capture.stop for capture in priced] == [capture.stop for capture in captures]
    one = preview(request, captures, context)
    assert page["measurements_per_pose"] == one["measurements_per_pose"]
    assert page["estimated_seconds"] == pytest.approx(one["estimated_seconds"])

    monkeypatch.setattr(v2host, "resolve_conductor_context", lambda _status: context)
    monkeypatch.setattr(preflight_facts, "read_preflight_facts", lambda plan, **_kw: ready_facts(plan))
    monkeypatch.setattr(v2volume, "session_volume_plan", lambda: SimpleNamespace(needs_recovery=False))
    store = _RecordingCheckStore()
    monkeypatch.setattr(v2evidence, "open_v2_evidence_store", lambda _topology: (store, store.session_id))

    session = v2host.prepare_v2_session(body, status={}, camilla_factory=None)

    published = session.position_gate.published()["run"]
    assert published["measurements"] == sum(page["measurements_per_pose"]) == takes
    assert published["measurements_per_pose"] == page["measurements_per_pose"]
    assert published["estimated_seconds"] == pytest.approx(page["estimated_seconds"])


_PRESET_KEYS = {"preset", "purposes", "description", "use_when", "regime", "branch_pair",
                "cleared_layers", "stimulus", "sweeps_per_take", "layout", "layouts"}
_LAYOUT_KEYS = {"layout", "description", "use_when", "mover", "poses", "targets", "captures", "seconds", "refused"}


_NOT_OFFERED, _CANDIDATE_REQUIRED = "measurement_program_not_offered", "measurement_candidate_required"
_SPEAKER = {"speaker/mark", "tournament/express", "branches/express", "front_rear/express"}
_REAR = {"front_rear/express", "rear/express", "rear/seat", "rear/pair"}
_ALONE = {"drivers/each", "nearfield/each"}


def _speaker_context(topology):
    """Each declared output gets a band, a cap and a sweep limit."""
    context = _inline_context()
    outputs = dict.fromkeys(measurement_target_id(target["role"], target.get("output_variant", "primary"))
                            for target in active_driver_targets(topology))
    band, cap = context.roles_bands[0].band, context.driver_caps_dbfs["woofer"]
    return replace(context, topology=topology, driver_bands=dict.fromkeys(outputs, band),
                   driver_caps_dbfs={**context.driver_caps_dbfs, **dict.fromkeys(outputs, cap)},
                   driver_sweep_duration_limits_s={**context.driver_sweep_duration_limits_s,
                                                   **dict.fromkeys(outputs, 6.0)})


@pytest.mark.parametrize("topology,hidden,targets", [
    pytest.param(mono_output_topology(mode="full_range_passive"), _SPEAKER | _REAR | _ALONE, {}, id="one_way_passive"),
    pytest.param(mono_output_topology(), _REAR, {"drivers/each": ["woofer", "tweeter"], "nearfield/each": ["woofer"]},
                 id="two_way"),
    pytest.param(_rear_pair("mono")[1], set(), {"drivers/each": ["woofer", "woofer:rear", "tweeter"],
                                                 "nearfield/each": ["woofer", "woofer:rear"]}, id="cardioid"),
    pytest.param(_active_topology("stereo", "active_2_way"), _REAR | _ALONE, {}, id="stereo_pair"),
])
def test_plan_lists_every_preset_and_prices_what_the_page_offers(monkeypatch, capsys, topology, hidden, targets):
    """`plan --detail` lists every layout, prices those that the measure page offers
    this speaker, and marks the rest (#5737). `plan` answers one row per preset this speaker offers."""
    context, programs = _speaker_context(topology), programs_for_topology(topology)
    monkeypatch.setattr(tune_run, "resolve_conductor_context", lambda *_args, **_kwargs: context)
    monkeypatch.setattr(tune_run, "conductor_status", lambda: {})
    monkeypatch.setattr(setup_steps, "load_commissioning_view", lambda **_: {
        "programs": programs, "near_field_drivers": near_field_drivers(topology), "next_action": {"program": programs[0]}})
    offered = {choice["id"] for choice in plan_choices.round_choices({})}

    code, body = _tune(["plan", "--detail"], _opener(), monkeypatch, capsys)

    rows = [(row, layout) for row in body["presets"] for layout in row["layouts"]]
    assert (code, body["view"], body["schema"], body["subject"], body["parameters"]) == (
        EXIT_OK, "plan", ANSWER_SCHEMAS["plan"], {}, {"detail": True})
    assert [row["preset"] for row in body["presets"]] == list(available_presets())
    assert [set(row) for row in body["presets"]] == [_PRESET_KEYS] * len(available_presets())
    assert [set(layout) for _, layout in rows] == [_LAYOUT_KEYS] * len(rows)
    assert all(row["description"] and row["use_when"] and layout["description"] and layout["use_when"]
               for row, layout in rows)
    assert [(row["preset"], layout["layout"], len(layout["poses"])) for row, layout in rows] == [
        (name, layout, len(run_preset(name, layout).poses)) for name in available_presets() for layout in preset(name).layouts]
    assert {row["preset"] if layout["layout"] == row["layout"] else f"{row['preset']}@{layout['layout']}"
            for row, layout in rows if layout["refused"] != _NOT_OFFERED} == offered
    assert {row["preset"] for row, layout in rows if layout["refused"] == _NOT_OFFERED} == hidden
    assert {row["preset"] for row, layout in rows if layout["refused"] == _CANDIDATE_REQUIRED} == {
        "branches/express", "front_rear/express"} - hidden
    assert all(layout["captures"] > 0 and layout["seconds"] > 0 if not layout["refused"]
               else layout["captures"] is layout["seconds"] is None for _, layout in rows)
    assert {row["preset"]: layout["targets"] for row, layout in rows if layout["targets"]} == targets

    code, short = _tune(["plan"], _opener(), monkeypatch, capsys)
    assert code == EXIT_OK and _size(short) <= _PLAN_BYTES
    defaults = {row["preset"]: layout for row, layout in rows
                if layout["layout"] == row["layout"] and layout["refused"] != _NOT_OFFERED}
    assert {row["preset"]: row.get("reason") for row in short["presets"] if not row["ready"]} == {
        name: layout["refused"] for name, layout in defaults.items() if layout["refused"]}
    assert [(row["preset"], row["spots"], row["seconds"]) for row in short["presets"]] == [
        (name, len(layout["poses"]), layout["seconds"]) for name, layout in defaults.items()]
    assert short["next"]


@pytest.mark.parametrize("action,words", [
    ({"id": "run_program", "program": "room", "label": "Measure the room", "reason_code": "never_measured"},
     ("plan", "--program", "room")),
    ({"id": "run_program", "program": "rear", "label": "Measure the rear", "reason_code": "never_measured"},
     ("fit", "rear", "--out", "<document.json>")),
    ({"id": None, "program": None, "label": "Tuning complete", "reason_code": "complete"},
     ("plan", "--program", "drivers/each")),
])
def test_plan_names_the_step_the_speaker_needs_next(monkeypatch, capsys, action, words):
    """With no program left, ``plan`` names the first ready preset."""
    topology = _rear_pair("mono")[1]
    monkeypatch.setattr(tune_run, "resolve_conductor_context", lambda *_args, **_kwargs: _speaker_context(topology))
    monkeypatch.setattr(tune_run, "conductor_status", lambda: {})
    monkeypatch.setattr(setup_steps, "load_commissioning_view", lambda **_: {"next_action": action})
    code, body = _tune(["plan"], _opener(), monkeypatch, capsys)
    assert code == EXIT_OK and _calls(body)[0] == tune_call(*words, installed=True)


def test_plan_refuses_by_code_when_the_speaker_cannot_measure(monkeypatch, capsys):
    def not_ready(*_args, **_kwargs):
        raise CrossoverV2Refused(REASON_REGISTRY["measure_box_not_ready"].message, code="measure_box_not_ready")

    monkeypatch.setattr(tune_run, "resolve_conductor_context", not_ready)
    monkeypatch.setattr(tune_run, "conductor_status", lambda: {})
    code, body = _tune(["plan"], _opener(), monkeypatch, capsys)
    assert (code, body["code"]) == (EXIT_REFUSED, "measure_box_not_ready") and body["next"]


@pytest.mark.parametrize("words", [(), ("--program", "speaker")])
def test_plan_refuses_two_sides_with_different_caps_with_each_sides_number(monkeypatch, capsys, words):
    """ADR-0477: the catalog and the preflight answer alike."""
    topology, view, status = stereo_declaration(caps=(-40.0, -30.0))
    monkeypatch.setattr(output_topology_store, "load_output_topology", lambda *a, **k: topology)
    monkeypatch.setattr(declaration_draft, "load_design_draft", lambda **kw: view)
    monkeypatch.setattr(tune_run, "conductor_status", lambda: status)
    monkeypatch.setattr(preflight_facts, "conductor_status", lambda: status)
    for name, value in (("require_wired_mic", lambda: SimpleNamespace(model_key="minidsp_umik2")),
                        ("resolved_household_sensitivity", lambda device: None), ("read_output_volume", dict)):
        monkeypatch.setattr(preflight_facts, name, value)

    code, body = _tune(["plan", *words], _opener(), monkeypatch, capsys)

    assert (code, body["code"]) == (EXIT_REFUSED, "driver_protection_invalid") and body["next"]
    assert {key: body["evidence"][key] for key in ("role", "number", "unit", "outputs")} == {
        "role": "tweeter", "number": "cap", "unit": "dBFS", "outputs": {"left:tweeter": -40.0, "right:tweeter": -30.0}}


def test_a_plan_naming_no_banked_candidate_leads_to_the_ids_status_prints(monkeypatch, capsys):
    monkeypatch.setattr(tune_run, "read_preflight_facts", lambda plan, **kw: ready_facts(
        plan, **kw, candidates={"abc123": PreflightIssue.from_code("not_found", "abc123")}))
    code, body = _tune(["plan", "--program", "speaker", "--candidates", "base,abc123"], _opener(), monkeypatch, capsys)
    assert (code, body["code"]) == (EXIT_REFUSED, "not_found")
    assert _calls(body) == [tune_call("status", installed=True)]


@pytest.mark.parametrize("argv,changes,code", [
    (["--program", "nearfield/each"], {"near_field_drivers": {"": ()}}, "measurement_program_not_offered"),
    (["--program", "speaker", "--repeats", "600"], {}, "walk_over_capture_capacity"),
])
def test_a_plan_this_speaker_cannot_run_leads_to_the_list_of_runs(monkeypatch, capsys, argv, changes, code):
    """The same words are refused again, whatever the person does."""
    monkeypatch.setattr(tune_run, "load_output_topology", mono_output_topology)
    monkeypatch.setattr(tune_run, "read_preflight_facts", lambda plan, **kw: ready_facts(plan, **kw, **changes))
    exit_code, body = _tune(["plan", *argv], _opener(), monkeypatch, capsys)
    assert (exit_code, body["code"]) == (EXIT_REFUSED, code)
    assert _calls(body) == [tune_call("plan", installed=True)] and "person" not in body["next"][0]


def test_a_measure_refused_by_a_live_run_leads_to_that_run(preflight_ready, monkeypatch, capsys):
    busy = json.dumps(refusal_envelope(code="capture_slot_busy")).encode()
    refusal = urllib.error.HTTPError("http://127.0.0.1", 409, "Conflict", {}, io.BytesIO(busy))
    code, body = _tune(["measure", "--program", "room"], _opener(raises={wc.SESSION_PATH: refusal}), monkeypatch, capsys)
    assert (code, body["code"]) == (EXIT_REFUSED, "capture_slot_busy")
    assert _calls(body) == [tune_call("wait", "--timeout", "0", installed=True)]


@pytest.mark.parametrize("state", ["awaiting_join", "starting", "awaiting_capture", "stopping"])
def test_wait_does_not_bank_before_capture_cleanup(state, monkeypatch, capsys):
    opener = _run_opener({"status": state})
    lookup = Mock(side_effect=AssertionError("no capture bundle"))
    monkeypatch.setattr(tune_run, "_round_session_dir", lookup)
    code, body = _tune(["wait", "--timeout", "0"], opener, monkeypatch, capsys)
    assert (code, body["state"]) == (EXIT_OK, "running")
    assert len(opener.requests) == 1
    lookup.assert_not_called()


@pytest.mark.parametrize("argv,reason", [
    (["--repeats", "0"], "walk_level_policy_invalid"),
    (["--program", "room", "--mover", "arm"], "walk_mover_mismatch"),
    (["--request", '{"repeats": 0}'], "walk_level_policy_invalid"),
    (["--request", '{"program": "room", "layouts": "seat_cloud"}'], "program_plan_shape_invalid"),
    (["--request", '{"layout": "seat_cloud", "poses": [0]}'], "program_plan_shape_invalid"),
    (["--request", '{"program": "room"}', "--layout", "seat_cloud"], "program_plan_shape_invalid"),
    (["--request", '{"program": "room"'], "program_plan_shape_invalid"),
    (["--candidates", "base,"], "program_plan_shape_invalid"),
])
def test_a_run_shape_refusal_is_json(preflight_ready, door, argv, reason, monkeypatch, capsys):
    code, body = _tune(["measure", *argv], door(_opener()), monkeypatch, capsys)
    assert code == 1
    assert body["code"] == reason and body["next"]


def test_placement_cannot_join_a_replaced_run(monkeypatch):
    from jasper.web import correction_capture as capture, correction_handlers as handlers
    pending = (SimpleNamespace(session_id="current"), None)
    monkeypatch.setattr(capture, "_pending_capture", pending)
    monkeypatch.setattr(capture, "_capture_slot", None)
    monkeypatch.setattr(handlers.correction_runtime, "read_json_body",
                        lambda handler: {"index": 1, "attempt": 1, "run_id": "old"})
    with pytest.raises(handlers.CrossoverV2Refused) as refused:
        handlers._handle_crossover_v2_position_ready(None)
    assert refused.value.code == "capture_slot_busy"
    assert capture._pending_capture is pending


def test_capture_slot_keeps_the_run_id_through_completion(monkeypatch):
    from jasper.web import correction_capture as capture
    monkeypatch.setattr(capture, "_capture_slot", None)
    monkeypatch.setattr(capture, "_capture_position_gate", None)
    assert capture._begin_capture_slot("crossover_v2:session", session_id="run-1")
    capture._publish_capture_waiting("crossover_v2:session")
    capture._set_capture_slot({"status": "complete", "kind": "crossover_v2:session"})
    assert capture._get_capture_slot()["session_id"] == "run-1"


def test_measure_posts_the_named_composed_candidate(tuning_profile, isolated_candidate_bank, door, monkeypatch, capsys):
    candidate = publish_authored_candidate(replace(_room_candidate(tuning_profile), analysis={
        "measurement_status": "unmeasured"})).candidate
    monkeypatch.setattr(tune_run, "read_preflight_facts",
                        lambda plan, **kw: ready_facts(plan, **kw, candidates={candidate.fingerprint: candidate}))
    opener = door(_opener())
    code, body = _tune(["measure", "--program", "room", "--candidates", candidate.fingerprint], opener, monkeypatch, capsys)
    assert code == 0 and body["subject"] == {"candidate_ids": [candidate.fingerprint]}
    plan = _posted_plan(opener)
    assert plan.candidates == (candidate.fingerprint,)
    assert {stop.candidate_id for stop in plan.stops} == {candidate.fingerprint}


def test_measure_names_a_lost_response(preflight_ready, monkeypatch, capsys):
    code, body = _tune(["measure"], _opener(session="bad json"), monkeypatch, capsys)
    assert code == 2 and body["code"] == "run_answer_invalid"


def test_status_fault_history_keeps_each_code_once():
    from jasper.active_speaker.run.position_gate import PositionGate
    gate = PositionGate()
    gate.publish({"fault": "capture_clipped", "attempt": 1})
    gate.publish({"fault": "capture_clipped", "attempt": 2})
    gate.publish({"fault": None, "attempt": 2})
    assert gate.published()["run"]["faults"] == ["capture_clipped"]


@pytest.mark.parametrize("verb", ["plan", "measure"])
def test_an_arm_layout_uses_the_registered_mover(preflight_ready, door, monkeypatch, capsys, verb, arm_plan_answer):
    opener = door(_opener())
    code, body = _tune([verb, "--program", "room", "--layout", "room_quick", "--level-db", "-25",
                        *(["--detail"] if verb == "plan" else ["--attest-rig-clear"])],
                       opener, monkeypatch, capsys)
    staged = body if verb == "plan" else opener.staged[0]["staged"]
    report = staged if verb == "plan" else staged["schedule"]
    assert code == 0
    assert {capture["regime"] for capture in report["schedule"]} == {"summed"}
    assert report["level"]["level_db"] == -25
    assert staged["parameters"]["mover"] == "arm"
    assert len(opener.staged) == int(verb == "measure")


@pytest.mark.parametrize("admitted", [True, False])
def test_a_plan_prices_the_run_it_resolves(monkeypatch, capsys, admitted):
    """One move per seat, and the page's estimate. A refused plan names the run it
    refused (ADR-0389)."""
    context = _inline_context()
    context = replace(context, topology=mono_output_topology(),
                      driver_bands={role.role: role.band for role in context.roles_bands})

    def facts(plan, **kw):
        ready = ready_facts(plan, **kw, context=context, roles_bands=context.roles_bands)
        return ready if admitted else replace(ready, mic_present=False)

    monkeypatch.setattr(tune_run, "read_preflight_facts", facts)
    opener = _opener()
    code = tune.main(["plan", "--program", "room"])
    output = capsys.readouterr()
    answered = json.loads(output.out)
    if admitted:
        assert (code, answered["schema"]) == (0, ANSWER_SCHEMAS["plan --program"])
        body = answered
    else:
        assert (code, answered["status"]) == (1, "refused")
        body = answered["evidence"]
        # The human line is the blocking issue's sentence.
        issue = next(issue for issue in body["issues"] if issue["blocking"])
        assert output.err == f"refused ({answered['code']}): {issue['detail']}\n"
        assert _calls(answered) == [tune_call("plan", "--program", "room", installed=True)]
    assert (body["subject"], body["parameters"]["program"], body["parameters"]["level_db"]) == ({}, "room/seat", None)
    plan = resolve_plan(RunRequest(program="room"), targets=lambda side: ())
    run = prepare_plan_captures(plan, roles_bands=context.roles_bands)
    seats = len(run_preset("room").poses)
    assert body["price"] == {"captures": seats, "mic_moves": seats,
                             "seconds": round(runner.preview_schedule(plan, run, context)["estimated_seconds"])}
    assert not opener.requests


def test_run_mover_flag_is_checked_against_registered_constraints(monkeypatch, capsys):
    seen = []

    def facts(plan, **kw):
        seen.append(plan.mover)
        return ready_facts(plan, **kw)

    monkeypatch.setattr(tune_run, "read_preflight_facts", facts)
    for pinned in (["--layout", "room_quick", "--mover", "human"], ["--mover", "arm"]):
        code, body = _tune(["plan", "--program", "room", *pinned], _opener(), monkeypatch, capsys)
        assert code == 1 and body["code"] == "walk_mover_mismatch"

    for mover in ("arm", "human"):
        code, _ = _tune(["plan", "--program", "speaker", "--mover", mover], _opener(), monkeypatch, capsys)
        assert code == 0
    assert seen == ["arm", "human"]


@pytest.mark.parametrize("verb,attested,available,changes,context,reason,action", [
    ("measure", False, True, {}, None, "walk_rig_clear_not_attested", "attest_rig_clear"),
    ("measure", True, False, {}, None, "walk_mover_unavailable", "connect_arm"),
    ("plan", True, False, {}, None, "walk_mover_unavailable", "connect_arm"),
    ("measure", False, True, {"output_volume": {"muted": True}}, None, "measurement_output_muted", "raise_volume"),
    ("measure", True, True, {"mic_present": False}, None, "wired_mic_missing", "connect_mic"),
    ("plan", True, True, {"mic_present": False}, None, "wired_mic_missing", "connect_mic"),
    ("measure", True, True, {}, "real", "measure_box_not_ready", "speaker_setup"),
    ("measure", True, True, {}, "walk_layout_unsupported_for_per_driver_programs",
     "walk_layout_unsupported_for_per_driver_programs", "review_plan"),
])
def test_run_refusals_keep_their_exit_and_code(
    verb, attested, available, changes, context, reason, action, door, arm_runtime, monkeypatch, capsys, tmp_path,
    request,
):
    """A plan refuses on this speaker's facts; the session door refuses on its own,
    the arm's among them (#6155)."""
    arm_runtime.mover.available.return_value = available
    monkeypatch.setattr(tune_run, "read_preflight_facts", lambda plan, **kw: ready_facts(plan, **kw, **changes))
    opener = door(_opener())
    if context == "real":  # an empty topology store: no active crossover to measure
        monkeypatch.setenv("JASPER_OUTPUT_TOPOLOGY_PATH", str(tmp_path / "output_topology.json"))
        monkeypatch.setattr(v2host, "resolve_conductor_context", resolve_conductor_context)
    elif context is not None:
        def refuse(_status):
            raise CrossoverV2Refused(REASON_REGISTRY[context].message, code=context)
        monkeypatch.setattr(v2host, "resolve_conductor_context", refuse)
    words = ["--poses", "0", "--mover", "arm", *(["--attest-rig-clear"] if attested else [])]
    code, body = _tune([verb, *words], opener, monkeypatch, capsys)
    assert code == EXIT_REFUSED
    assert body["code"] == reason and "reason" not in body
    assert body["evidence"]["next_action"] == action
    attest = action == "attest_rig_clear"
    assert _calls(body) == [tune_call("measure" if attest else "plan", *words, *(["--attest-rig-clear"] if attest else []),
                                      installed=True)]
    # The flag states the person's word; the microphone, the arm, the volume and the setup are the person's to put right.
    assert bool(body["next"][0].get("person")) == (action != "review_plan")
    assert verb != "plan" or body["evidence"]["issues"][0]["code"] == reason
    assert (len(opener.posts()), opener.staged) == (int(verb == "measure"), [])
    assert not arm_runtime.mover.moves and not arm_runtime.threads
    if attest:
        request.getfixturevalue("arm_plan_answer")
        _sudo, _path, *again = shlex.split(_calls(body)[0])
        assert _tune(again, door(_opener()), monkeypatch, capsys)[0] == EXIT_OK


@pytest.mark.parametrize("ending", ["complete", "stopped", "timeout", "interrupt", "signal", "park_signal"])
def test_an_arm_measure_owns_the_arm_until_parked(ending, preflight_ready, arm_runtime, monkeypatch, capsys):
    """The arm run lives in this CLI process while the arm moves, so ``measure`` blocks
    until the run ends."""
    started, ended = threading.Event(), threading.Event()
    if ending == "park_signal":
        real_event = threading.Event
        events = []

        def event():
            value = real_event()
            events.append(value)
            if len(events) == 2:
                original_wait = value.wait

                def wait_for_park(timeout=None):
                    value.wait = original_wait
                    assert not arm_runtime.threads[0].join.called
                    signal.raise_signal(signal.SIGINT)
                    return original_wait(timeout)
                value.wait = wait_for_park
            return value
        monkeypatch.setattr(aw.threading, "Event", event)
    trail = arm_runtime.trail
    emit = trail.emit

    def record(action, **kw):
        emit(action, **kw)
        if action == "up":
            started.set()
        if action == "parked":
            ended.set()
    monkeypatch.setattr(trail, "emit", record)
    if ending in {"complete", "stopped"}:
        arm_runtime.session.side_effect = lambda **kw: LiveThen(_COMPLETE if ending == "complete" else _STOPPED)
    else:
        arm_runtime.session.side_effect = lambda **kw: FakeSession([_IN_FLIGHT_QUIET])

    def wait(*args, **kw):
        assert started.wait(2)
        if ending in {"complete", "stopped"}:
            assert ended.wait(2)
            return {"status": "terminal", "captured": ending == "complete", "run_id": "run-1",
                    "code": None if ending == "complete" else "user_stopped"}
        if ending == "interrupt":
            raise KeyboardInterrupt
        if ending == "signal":
            raise SystemExit(aw.EXIT_INTERRUPTED_PARKED)
        return {"status": "timeout", "reason": "wait_timeout"}
    monkeypatch.setattr(tune_run, "wait_for_round", wait)
    monkeypatch.setattr(tune_run, "_round_session_dir", lambda _: "/bank")
    monkeypatch.setattr(rounds_bank, "finish_round", lambda _: (SimpleNamespace(path=Path("/bank")), None))
    monkeypatch.setattr(rounds_packet, "wait_answer", lambda *a, **kw: {"round_dir": "/bank", "result": "complete"})
    monkeypatch.setattr(tune_run, "packet_lines", lambda _: [])
    argv = ["measure", "--poses", "0", "--mover", "arm", "--attest-rig-clear",
            "--base-url", "http://127.0.0.1:8080", "--hostname", "jts.local"]
    opener = _opener(session='{"session_id": "run-1"}')
    if ending in {"interrupt", "signal", "park_signal"}:
        monkeypatch.setattr(tune_run, "WizardClient", partial(wc.WizardClient, opener=opener))
        with pytest.raises(KeyboardInterrupt if ending == "interrupt" else SystemExit):
            tune.main(argv)
    else:
        code, body = _tune(argv, opener, monkeypatch, capsys)
        assert code == {"complete": 0, "stopped": 0, "timeout": 2}[ending]
        arm = body["evidence"]["arm"] if ending == "timeout" else body["arm"]
        assert set(arm) == {"exit", "summary"}
        if ending in {"complete", "stopped"}:
            assert arm["exit"] == ("ok" if ending == "complete" else "session_stopped")
            assert body["state"] == ("done" if ending == "complete" else "stopped")
    assert json.loads(opener.posted_to(wc.SESSION_PATH)[0].data)["attest_rig_clear"] is True
    worker, = arm_runtime.threads
    assert not worker.daemon and not worker.is_alive()
    worker.join.assert_called_once_with()
    assert arm_runtime.mover.moves[-1] == 0
    assert trail.one("parked")["ok"] is True
    assert trail.one("up")["rig_clear_attested"] is True
    arm_runtime.session.assert_called_once_with(host_header="jts.local", base_url="http://127.0.0.1:8080")
    arm_runtime.install.assert_called_once_with()


@pytest.mark.parametrize("flags", [[], ["--mover", "arm"]])
def test_an_arm_plan_needs_no_attestation(flags, preflight_ready, arm_runtime, monkeypatch, capsys):
    opener = _opener()
    code, body = _tune(["plan", "--program", "room", "--layout", "room_quick", *flags], opener, monkeypatch, capsys)
    assert code == 0 and body["schema"] == ANSWER_SCHEMAS["plan --program"]
    assert "walk_rig_clear_not_attested" not in {issue["code"] for issue in body["issues"]}
    assert not opener.requests and not arm_runtime.threads
    arm_runtime.mover.available.assert_called_once_with()
    arm_runtime.install.assert_not_called()


@pytest.mark.parametrize("mover", ["arm", "human"])
def test_cli_discovers_only_the_resolved_arm(mover, preflight_ready, arm_runtime, monkeypatch, capsys):
    code, _ = _tune(["plan", "--program", "speaker", "--mover", mover], _opener(), monkeypatch, capsys)
    assert code == 0
    assert arm_runtime.mover.available.call_count == int(mover == "arm")


def test_arm_park_timeout_prints_one_unreadable_answer(preflight_ready, arm_runtime, monkeypatch, capsys):
    original_enter = aw.RunOwnedArm.__enter__

    def enter(arm):
        original_enter(arm)
        monkeypatch.setattr(arm._finished, "wait", Mock(return_value=False))
        return arm
    monkeypatch.setattr(aw.RunOwnedArm, "__enter__", enter)
    monkeypatch.setattr(tune_run, "wait_for_round", lambda *a, **kw: {"status": "terminal", "captured": True})
    code, body = _tune(["measure", "--poses", "0", "--mover", "arm", "--attest-rig-clear"],
                       _opener(session='{"session_id": "run-1"}'), monkeypatch, capsys)
    assert code == 2 and body["code"] == "arm_park_unconfirmed"
    assert body["status"] == "unreadable" and body["evidence"]["arm"]["exit"] == "arm_park_unconfirmed"
    for worker in arm_runtime.threads:
        worker.join(2)
        assert not worker.is_alive()
