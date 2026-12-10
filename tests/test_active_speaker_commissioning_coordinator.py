# SPDX-FileCopyrightText: 2026 Jasper Curry
# SPDX-License-Identifier: Apache-2.0

import re
import shlex
from dataclasses import replace

from jasper.active_speaker.crossover_envelope_v2 import build_crossover_envelope_v2
from jasper.active_speaker.round_copy import RUN_ENDED
from jasper.active_speaker.crossover_v2.refusal_copy import REASON_MEASUREMENT_PROGRAM_NOT_OFFERED
from jasper.active_speaker.measurement_view import round_choices
from tests.crossover_v2_fixtures import with_rear_target

from jasper.active_speaker import applied_tune, baseline_profile, commissioning_coordinator as coordinator
from jasper.active_speaker.applied_identity import applied_identity, layer_fingerprints
from jasper.active_speaker.commissioning_coordinator import next_program_action, load_commissioning_view
from jasper.active_speaker.measurement_programs import RUNNABLE_PROGRAMS, near_field_drivers
from jasper.active_speaker import tuning_handoff
from jasper.active_speaker.crossover_v2 import round_inputs
from jasper.cli import tune
from jasper.cli.doctor import active_speaker as doctor
from jasper.platform.doctor_contract import check_row
from jasper.identity.reader import SPEAKER_SETUP_PAGE_PATH
from jasper.web import sound_active_speaker
from tests.test_correction_crossover_v2_endpoints import _inline_context, _seed_baseline_apply_environment

import pytest

from jasper.active_speaker.baseline_profile import APPLIED_PROFILE_DISPLACED
from jasper.active_speaker.commissioning_coordinator import build_commissioning_view
from tests.active_speaker_fixtures import mono_output_topology as _topology, passive_stereo_output_topology


def _ready_design() -> dict:
    return {
        "kind": "jts_active_speaker_design_draft",
        "status": "ready_for_review",
        "driver_safety_profile": {"targets": [], "issues": []},
        "summary": {
            "missing_driver_info_target_ids": [],
            "missing_crossover_candidate_pairs": [],
        },
    }


def _ready_preview() -> dict:
    return {
        "kind": "jts_active_speaker_crossover_preview",
        "status": "ready_for_protected_staging",
    }


def _applied_anchor(basename: str = "candidate_f7e9.yml", *, layers=("speaker",)) -> dict:
    return {
        "status": "applied",
        "applied_at": "2026-08-30T01:33:34Z",
        "source": {"measured_candidate_fingerprint": "saved-speaker"},
        "recomposition_snapshot": {
            "linearization": {"tweeter": [{"type": "Peaking"}]} if "speaker" in layers else {},
            "room_correction": {"filters": [{"gain_db": -2}]} if "room" in layers else {},
            "bass_extension": {"enabled": True} if "bass" in layers else {},
            "rear_calibration": {"mode": "cardioid"} if "rear" in layers else {},
        },
        "blend_correction": [{"type": "Peaking"}],
        "config": {
            "path": "/var/lib/camilladsp/configs/" + basename,
            "basename": basename,
            "exists": True,
            "sha256": "abcdef012345" * 5 + "abcd",
        },
    }


def _applied_baseline_profile(**overrides) -> dict:
    return {"status": "ready_to_compile", "candidate_fingerprint": "review-fp",
            "permissions": {"may_compile": True}, "issues": [], **overrides}


@pytest.mark.parametrize("status,current,action,enabled,program,layers,rounds,reason_code", [
    ("needs_layout", "layout", "declare_speaker", True, None, (), (), None),
    ("needs_driver_values", "research", "save_driver_values", True, None, (), (), None),
    ("needs_driver_safety_profile", "research", "save_driver_values", True, None, (), (), None),
    ("ready_to_save_profile", "profile", "save_baseline_profile", True, None, (), (), None),
    ("blocked", "profile", "save_baseline_profile", False, None, (), (), None),
    ("applied", "profile", "run_program", True, "room", ("speaker",), (), "layer_not_applied"),
    ("not_required", "layout", "run_program", True, "room", (), (), None),
    ("applied", "profile", "copy_prompt", True, "speaker", (), (("speaker", False),), None),
    ("applied", "profile", "run_program", True, "room", ("speaker",), (("speaker", False),), None),
    ("applied", "profile", "copy_prompt", True, "room", ("speaker", "bass"), (("room", False),), None),
    ("applied", "profile", None, False, None, ("speaker", "room"), (("bass", False),), "complete"),
    ("applied", "profile", None, False, None, ("speaker", "room", "bass"), (("speaker", False),), "complete"),
    ("not_required", "layout", "copy_prompt", True, "room", (), (("room", False),), None),
    ("applied", "profile", "run_program", True, "speaker", (), (("speaker", True),), "layer_not_applied"),
])
def test_every_commissioning_state_has_one_next_action(status, current, action, enabled, program, layers, rounds, reason_code):
    draft = _ready_design()
    topology = passive_stereo_output_topology() if status == "not_required" else _topology()
    if status == "needs_layout":
        topology = replace(topology, speaker_groups=())
    elif status == "needs_driver_values":
        draft = {}
    elif status == "needs_driver_safety_profile":
        draft["driver_safety_profile"]["issues"] = [{"code": "tweeter:required_highpass_missing"}]
    applied = _applied_anchor(layers=layers)
    recent = {name: {"round_dir": f"/bank/{name}", "stale": stale, **({"set_id": "seat"} if name == "room" and not stale else {})}
              for name, stale in rounds}
    view = build_commissioning_view(
        topology, design_draft=draft, crossover_preview=_ready_preview(),
        baseline_profile=_applied_baseline_profile(permissions={"may_compile": status != "blocked"}),
        applied_profile=applied if status == "applied" else None, recent_rounds=recent,
    )
    assert [step["id"] for step in view["steps"]] == ["layout", "research", "profile"]
    assert sum(step["status"] == "active" for step in view["steps"]) <= 1
    assert view["current_step"] == current
    assert view["status"] == status
    assert (view["next_action"]["id"], view["next_action"]["enabled"], view["next_action"].get("program")) == (
        action, enabled, program)
    if reason_code is not None:
        assert view["next_action"]["reason_code"] == reason_code
    assert "command" not in view["next_action"]
    if action == "copy_prompt":
        assert view["next_action"]["round_dir"] == recent[program]["round_dir"]
    elif action == "declare_speaker":
        assert view["next_action"]["endpoint"] == SPEAKER_SETUP_PAGE_PATH
        assert view["next_action"]["method"] == "GET"
    _assert_household_safe(view["next_action"]["label"], "action")
    assert "driver_values" in view


def test_the_coordinator_walks_the_programs_in_tuning_order():
    """Bass is an option inside the in-room program, so the walk never stops at it (ADR-0429)."""
    order = tuple(next_program_action(
        _applied_anchor(layers=RUNNABLE_PROGRAMS[:index]),
        {"speaker": {"round_dir": "/bank/speaker", "started_at": 1}}, programs=RUNNABLE_PROGRAMS,
    )["program"] for index in range(len(RUNNABLE_PROGRAMS) + 1))
    assert order == ("speaker", "rear", "room", "room", None)


@pytest.mark.parametrize("rear,passive", [(False, False), (True, False), (False, True)])
def test_round_and_handoff_menus_follow_topology(monkeypatch, rear, passive):
    topology = passive_stereo_output_topology() if passive else _topology()
    if rear:
        group, = topology.speaker_groups
        channel = replace(group.channels[0], output_variant="rear", physical_output_index=2)
        topology = replace(topology, speaker_groups=(replace(group, channels=(*group.channels, channel)),))
    view = build_commissioning_view(topology)
    monkeypatch.setattr(coordinator, "load_commissioning_view", lambda: view)
    monkeypatch.setattr(tuning_handoff, "build_tuning_handoff_binding", lambda *args: {})
    monkeypatch.setattr(sound_active_speaker, "load_output_topology", lambda: topology)
    monkeypatch.setattr(applied_tune, "compile_commissioning_profile", lambda **kw: {})

    choices = round_choices({}, "front_rear/express")
    ids = {choice["id"] for choice in choices if choice.get("code") != REASON_MEASUREMENT_PROGRAM_NOT_OFFERED}
    assert (len(ids) < len(choices)) is not rear
    rear_ids = {"rear/express", "rear/pair", "front_rear/express"}
    assert ids & rear_ids == (rear_ids if rear else set())
    assert ("speaker/mark" in ids) is not passive
    assert ("branches/express" in ids) is not passive
    assert "room/seat" in ids
    assert ("nearfield/each" in ids) is not passive
    assert sum(choice["default"] for choice in choices) == 1
    programs = ("bass", "room") if passive else ("speaker", "rear", "bass", "room") if rear else ("speaker", "bass", "room")
    handoff = tuning_handoff.build_tuning_handoff(commissioning_view=view, design_draft={})
    assert (handoff["status"] == "ready") is passive
    assert bool(handoff["prompt"]) is passive
    page = sound_active_speaker._active_speaker_baseline_profile_payload()
    assert tuple(entry["id"] for entry in handoff["programs"]) == programs
    assert tuple(entry["id"] for entry in page["tuning_programs"]) == programs


@pytest.mark.parametrize("rear", [False, True])
@pytest.mark.parametrize("layers,rounds,expected,reason", [
    (None, {}, "speaker", "never_measured"),
    ((), {}, "speaker", "layer_not_applied"),
    (("speaker",), {}, "room", "layer_not_applied"),
    (("speaker", "rear"), {}, "room", "layer_not_applied"),
    (("speaker", "rear", "bass"), {}, "room", "layer_not_applied"),
    (("speaker", "rear", "room"), {}, None, "complete"),
    (RUNNABLE_PROGRAMS, {}, None, "complete"),
    (("speaker", "rear"), {"room": {"round_dir": "/bank/room", "started_at": 1, "set_id": "seat"}}, "room", "round_available"),
])
def test_next_program_follows_applied_layers_and_rounds(rear, layers, rounds, expected, reason):
    """Bass is an option inside the in-room program: after speaker (and rear), room is next until a room
    layer is applied, with or without bass (ADR-0429)."""
    topology = _topology()
    if rear:
        group, = topology.speaker_groups
        channel = replace(group.channels[0], output_variant="rear", physical_output_index=2)
        topology = replace(topology, speaker_groups=(replace(group, channels=(*group.channels, channel)),))
    action = next_program_action(None if layers is None else _applied_anchor(layers=layers), rounds,
                                 programs=coordinator.programs_for_topology(topology))
    assert (action["program"], action["reason_code"]) == ("rear" if rear and layers == ("speaker",) else expected, reason)
    assert action["enabled"] is (expected is not None)


@pytest.mark.parametrize("stale_by,named,room_applied,expected", [
    (["speaker"], False, True, ("run_program", "room", "upstream_changed")),
    (["rear"], False, True, ("run_program", "room", "upstream_changed")),
    (["speaker", "room"], False, True, ("run_program", "room", "upstream_changed")),
    (["rear", "room"], True, True, (None, None, "complete")),
    (["bass", "room"], False, True, (None, None, "complete")),
    (["room"], False, True, (None, None, "complete")),
    ([], True, True, (None, None, "complete")),
    (["bass"], False, False, ("run_program", "room", "layer_not_applied")),
    ([], True, False, ("copy_prompt", "room", "round_available")),
])
def test_room_repeats_after_a_layer_under_it_changes(stale_by, named, room_applied, expected):
    """The applied room was fitted through the speaker and rear layers under the in-room program, so a
    change to one of them since the stack room's latest round was banked on points at room again, unless
    the room layer changed since too and the round still names a current set (ADR-0445); a change to the
    room or the bass layer alone does not, since bass is an option inside that program (ADR-0420, ADR-0429,
    ADR-0437)."""
    layers = RUNNABLE_PROGRAMS if room_applied else RUNNABLE_PROGRAMS[:-1]
    rounds = {"room": {"round_dir": "/bank/room", "base_stale_by": stale_by, **({"set_id": "seat"} if named else {})}}
    action = next_program_action(_applied_anchor(layers=layers), rounds, programs=RUNNABLE_PROGRAMS)
    assert (action["id"], action["program"], action["reason_code"]) == expected


def _assert_household_safe(text: str, where: str) -> None:
    assert "/" not in text, f"{where}: filesystem path in household copy: {text!r}"
    assert not re.search(r"\b\w*(?:Error|Exception)\b", text), (
        f"{where}: exception class in household copy: {text!r}"
    )
    assert "_" not in text, f"{where}: raw identifier in household copy: {text!r}"
    for token in ("camilladsp", "yaml", "alsa", "configfs", "systemd", "snd-aloop", "jasper-"):
        assert token not in text.lower(), f"{where}: {token!r} in household copy: {text!r}"


@pytest.mark.parametrize("ready,passive", [(False, False), (True, False), (False, True)])
def test_every_step_message_is_household_safe(ready, passive):
    view = build_commissioning_view(
        passive_stereo_output_topology() if passive else _topology(),
        design_draft=_ready_design() if ready else {}, crossover_preview=_ready_preview(),
    )
    for step in view["steps"]:
        _assert_household_safe(step["message"], f"step {step['id']}")
        _assert_household_safe(step["label"], f"step {step['id']}")
    _assert_household_safe(view["next_action"]["label"], "action")
    assert "command" not in view["next_action"]


@pytest.mark.parametrize("displaced", [False, True])
def test_preview_and_displaced_profile_keep_existing_actions(displaced):
    view = build_commissioning_view(
        _topology(), design_draft=_ready_design(), crossover_preview=_ready_preview() if displaced else {},
        baseline_profile=_applied_baseline_profile(), applied_profile=_applied_anchor() if displaced else None,
        applied_profile_verdict=APPLIED_PROFILE_DISPLACED if displaced else "",
    )
    assert view["status"] == ("ready_to_save_profile" if displaced else "needs_driver_values")
    assert view["next_action"]["id"] == ("save_baseline_profile" if displaced else "save_driver_values")
    assert view["next_action"]["enabled"] is True


def test_loaded_commissioning_view_uses_banked_rounds(monkeypatch, tmp_path):
    topology, _ = _seed_baseline_apply_environment(monkeypatch, tmp_path)
    profile = _applied_anchor(layers=())
    identities = []

    def recent(identity, *, programs, include_stale):
        identities.append((identity, programs))
        return {"speaker": {"round_dir": "/bank/speaker"}}

    monkeypatch.setattr(round_inputs, "latest_banked_rounds", recent)
    monkeypatch.setattr(baseline_profile, "load_applied_baseline_profile_state", lambda: profile)
    view = load_commissioning_view(topology)
    assert identities == [(applied_identity(profile), ("speaker", "bass", "room"))]
    assert view["programs"] == identities[0][1]
    assert view["next_action"]["id"] == "copy_prompt"
    assert view["next_action"]["program"] == "speaker"
    assert view["next_action"]["round_dir"] == "/bank/speaker"


@pytest.mark.parametrize("ready", [False, True])
@pytest.mark.parametrize("applied_fingerprint", [None, "saved-fp", "review-fp"])
def test_applied_identity_change_is_disclosed_without_parking_review(ready, applied_fingerprint):
    review = _applied_baseline_profile(
        status="ready_to_compile" if ready else "blocked",
        permissions={"may_compile": ready},
        issues=[] if ready else [{"severity": "blocker", "code": "compose_refused"}],
    )
    applied = {**_applied_anchor(), "candidate_fingerprint": applied_fingerprint,
               "source": {"measured_candidate_fingerprint": "content-fp"}}
    view = build_commissioning_view(
        _topology(), design_draft=_ready_design(), crossover_preview=_ready_preview(),
        baseline_profile=review,
        applied_profile=applied if applied_fingerprint else None,
    )
    if applied_fingerprint:
        assert view["status"] == "applied"
        assert view["applied_profile"]["candidate_fingerprint"] == "content-fp"
        assert view["applied_profile"]["applied_at"] == applied["applied_at"]
        assert view["applied_profile"]["config_path"] == applied["config"]["path"]
        disclosures = view["applied_profile"]["disclosures"]
        if applied_fingerprint == review["candidate_fingerprint"]:
            assert disclosures == []
        else:
            assert [(item["code"], item["severity"], item["status"]) for item in disclosures] == [
                ("baseline_candidate_fingerprint_mismatch", "warning", "disclosed_stale"),
            ]
    else:
        assert view["status"] == ("ready_to_save_profile" if ready else "blocked")
        assert view["next_action"]["enabled"] is ready
    assert view["review"]["ready"] is ready
    assert view["review"]["issues"] == review["issues"]


@pytest.mark.parametrize("record", ["absent", "applied", "legacy"])
def test_applied_identity_is_shared_by_commissioning_and_doctor(monkeypatch, record):
    applied = {**_applied_anchor(), "candidate_fingerprint": "e17afd20" * 8,
               "source": {"measured_candidate_fingerprint": "48a805ab" * 8}}
    applied["config"]["sha256"] = "7edfa758981e" + "a" * 52
    expected = {"candidate": "48a805ab" * 8, "record": "7edfa758981e",
                "config_path": applied["config"]["path"], "applied_at": applied["applied_at"],
                "layer_fingerprints": layer_fingerprints(applied)}
    if record == "absent":
        applied = expected = None
    elif record == "legacy":
        applied = {"status": "applied", "candidate_fingerprint": "unrelated-profile-id"}
        expected = {**dict.fromkeys(expected), "layer_fingerprints": {}}
    monkeypatch.setattr(baseline_profile, "load_applied_baseline_profile_state", lambda: applied)
    monkeypatch.setattr(doctor.evidence, "active_speaker_setup_status", lambda: {
        "protected_profile": {"layer_a_binding": {"matches": True}} if applied else None,
    })
    assert applied_identity(applied) == expected
    view =build_commissioning_view(_topology(), applied_profile=applied)["applied_profile"]
    assert {"candidate" if key == "candidate_fingerprint" else key: view[key]
            for key in ("candidate_fingerprint", "record", "config_path", "applied_at")} == {
                key: (expected or {}).get(key) for key in ("candidate", "record", "config_path", "applied_at")}
    assert check_row(doctor.check_active_speaker_applied_graph()).get("applied_identity") == expected


def _plannable(monkeypatch, next_program):
    """The measure page's inputs for a cardioid speaker whose next program is ``next_program``."""
    topology, context = _topology(), _inline_context()
    context = with_rear_target(replace(context, topology=topology,
                                       driver_bands={role.role: role.band for role in context.roles_bands}))
    monkeypatch.setattr("jasper.active_speaker.crossover_v2.conductor_context.resolve_conductor_context", lambda *a, **kw: context)
    monkeypatch.setattr(coordinator, "load_commissioning_view", lambda: {
        "next_action": {"program": next_program}, "programs": RUNNABLE_PROGRAMS,
        "near_field_drivers": near_field_drivers(topology)})


@pytest.mark.parametrize("program,default_id", [
    ("rear", "rear/pair"), ("speaker", "speaker/mark"), ("bass", "room/seat"), ("room", "room/seat")])
def test_the_page_offers_the_next_programs_first_plan(monkeypatch, program, default_id):
    """Each program starts at its default preset, the rear tune at its one pair take at the mark
    (ADR-0436), and bass from the in-room round (ADR-0429)."""
    _plannable(monkeypatch, program)
    choices = round_choices({}, "")
    assert [choice["id"] for choice in choices if choice["default"]] == [default_id]


@pytest.mark.parametrize("program", RUNNABLE_PROGRAMS)
def test_the_copied_prompt_runs_the_plan_the_page_offers_first(monkeypatch, program):
    """The prompt's Run line is the plan the page offers and the playbook starts with, so the agent and
    the page agree; the line is one ``jts-tune measure`` takes."""
    _plannable(monkeypatch, program)
    offered, = (choice for choice in round_choices({}, "") if choice["default"])
    run_line, = [line for line in tuning_handoff.build_tuning_handoff_prompt({}, program).splitlines()
                 if line.startswith("Run: ")]
    _sudo, _path, *argv = shlex.split(run_line.removeprefix("Run: "))
    parsed = tune.build_parser().parse_args(argv)
    assert parsed.verb == "measure"
    assert {"program": parsed.program, "layout": parsed.layout} == offered["action"]["body"]["request"]


@pytest.mark.parametrize("selected_id", ["rear/express", "speaker/mark", "nearfield/each"])
def test_finished_round_names_the_next_pose_set(monkeypatch, selected_id):
    _plannable(monkeypatch, "speaker")
    status = {"active": True, "setup": {"active": True, "status": "ready"},
              "capture": {"status": "complete", "run": {"status": "complete", "poses": 1}}}
    choices = round_choices(status, selected_id)
    env = build_crossover_envelope_v2({**status, "round_choices": choices})
    action = next(c["action"] for c in env["round_choices"] if c["id"] == selected_id)
    assert action["body"]["request"]["program"] == selected_id
    assert (env["screen"], env["terminal_status"], env["verdict_text"]) == ("finished", "complete", RUN_ENDED)
