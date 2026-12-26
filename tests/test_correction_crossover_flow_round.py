# SPDX-FileCopyrightText: 2026 Jasper Curry
# SPDX-License-Identifier: Apache-2.0

import re
from dataclasses import replace
from types import SimpleNamespace

import pytest

from jasper.active_speaker.measurement_programs import (
    RUNNABLE_PROGRAMS, available_presets, named_layout, plan_poses, run_preset,
)
from jasper.active_speaker.round_copy import pose_line, round_lines
from jasper.active_speaker.timing_status import timing_status_lines

from jasper.active_speaker import arm_walk, commissioning_coordinator as coordinator, measurement_view, plan_run
from jasper.active_speaker.crossover_v2.refusal_copy import (
    REASON_MEASUREMENT_CANDIDATE_REQUIRED,
    REASON_MEASUREMENT_PROGRAM_NOT_OFFERED,
    REASON_MEASUREMENT_TARGETS_MISSING,
    REASON_REGISTRY,
    REASON_WALK_MOVER_UNAVAILABLE,
    CrossoverV2Refused,
    refusal_copy_for,
)
from jasper.web import correction_crossover_flow as flow
from tests.crossover_v2_fixtures import _roles


_VIEW = {"next_action": {"program": "speaker"}, "programs": RUNNABLE_PROGRAMS,
         "near_field_drivers": ("tweeter", "woofer", "woofer:rear")}


def test_choices_use_registry_and_engine_counts(monkeypatch):
    context = SimpleNamespace(roles_bands=tuple(_roles()), driver_caps_dbfs={}, fc_hz=2500,
                              driver_sweep_duration_limits_s={}, driver_bands={}, safety_profile={}, role_targets={})
    monkeypatch.setattr("jasper.active_speaker.crossover_v2.conductor_context.resolve_conductor_context",
                        lambda *a, **kw: context)
    monkeypatch.setattr(coordinator, "load_commissioning_view", lambda **_: _VIEW)
    planned = []
    preview = plan_run.preview_schedule
    monkeypatch.setattr(plan_run, "preview_schedule", lambda request, *args: (
        planned.append((request.program, request.layout, len(request.stops))), preview(request, *args))[1])
    visible = [(preset_id, layout) for preset_id in available_presets() for layout in run_preset(preset_id).layouts]
    choices = measurement_view.round_choices({}, "room/seat@seat_cube")
    assert planned == [("room/seat", "seat_cube", 7)]
    assert [c["id"] for c in choices] == [
        preset if layout == run_preset(preset).layout else f"{preset}@{layout}" for preset, layout in visible]
    assert sum("lines" in c for c in choices) == 1
    assert [c["id"] for c in choices if c["default"]] == ["room/seat@seat_cube"]
    walked = [replace(row, poses=plan_poses(row, _VIEW["near_field_drivers"]))
              for row in (run_preset(preset, layout) for preset, layout in visible)]
    assert [(c["poses"], c["captures"]) for c in choices] == [(row.mic_move_count, row.capture_count) for row in walked]
    selected = next(c for c in choices if c["id"] == "room/seat@seat_cube")
    assert selected["action"]["body"] == {"request": {"program": "room/seat", "layout": "seat_cube"}}
    assert selected["lines"][:2] == [run_preset("room/seat").description, named_layout("seat_cube").description]


@pytest.mark.parametrize(("selected", "arm", "code", "asks", "reads"), [
    ("room/seat@room_quick", False, REASON_WALK_MOVER_UNAVAILABLE, False, 1),
    ("room/seat@room_quick", True, None, True, 1),
    ("room/seat", False, None, False, 0),
], ids=["no arm", "arm", "a person walks it"])
def test_an_arm_plan_reads_its_arm_and_asks_before_it_starts(monkeypatch, selected, arm, code, asks, reads):
    """The plan answer reads the arm the way the CLI does, for an arm plan only, and
    once for the page's repeated asks."""
    from tests.test_correction_crossover_v2_endpoints import _inline_context  # lazy: the endpoint suite is heavy

    context = _inline_context()
    context = replace(context, driver_bands={role.role: role.band for role in context.roles_bands})
    monkeypatch.setattr("jasper.active_speaker.crossover_v2.conductor_context.resolve_conductor_context",
                        lambda *a, **kw: context)
    monkeypatch.setattr(coordinator, "load_commissioning_view", lambda **_: _VIEW)
    monkeypatch.setattr(arm_walk, "_arm_discovered", [])
    discoveries = []
    monkeypatch.setattr(arm_walk.TurntableMover, "available", lambda self: discoveries.append(self.timeout_s) or arm)

    for _ in range(2):
        choice = next(c for c in measurement_view.round_choices({}, selected) if c["id"] == selected)

    assert len(discoveries) == reads
    if code:
        assert (choice["code"], choice["evidence"], choice["next_action"], "action" in choice) == (
            code, {"layouts_without_arm": ["seat_express", "seat_cloud", "seat_cube"]}, REASON_REGISTRY[code].next_action, False)
        assert choice["lines"]
    else:
        start = choice["action"]
        assert (start["id"], "confirm" in start, "attest_rig_clear" in start["body"]) == ("run_program", asks, False)
        assert not asks or start["confirm"]["attest"] == "attest_rig_clear"


def test_a_branches_row_discloses_its_refusal_beside_a_startable_row(monkeypatch):
    """#5321: picking a ``regime: branches`` row 500'd the page."""
    context = SimpleNamespace(roles_bands=tuple(_roles()), driver_caps_dbfs={}, fc_hz=2500,
                              driver_sweep_duration_limits_s={}, driver_bands={}, safety_profile={}, role_targets={})
    monkeypatch.setattr("jasper.active_speaker.crossover_v2.conductor_context.resolve_conductor_context",
                        lambda *a, **kw: context)
    monkeypatch.setattr(coordinator, "load_commissioning_view", lambda **_: _VIEW)
    monkeypatch.setattr(flow, "handle_status", lambda **kw: ({"active": True,
        "setup": {"active": True, "status": "ready"}, "capture": None}, 200))
    picked = {}
    for row in ("front_rear/express", "branches/express", "speaker/mark"):
        envelope, code = flow.handle_envelope(selected_program=row)
        assert code == 200
        picked[row] = next(c for c in envelope["round_choices"] if c["id"] == row)
    for row in ("front_rear/express", "branches/express"):
        assert picked[row]["code"] == REASON_MEASUREMENT_CANDIDATE_REQUIRED
        assert "action" not in picked[row]
        plan = run_preset(row)
        assert picked[row]["lines"][:2] == [plan.description, named_layout(plan.layout).description]
        assert picked[row]["lines"][2:]
    assert picked["speaker/mark"]["action"]["id"] == "run_program"
    assert "code" not in picked["speaker/mark"]



@pytest.mark.parametrize("selected", ["front_rear/express", "nearfield/nope"])
def test_a_program_the_speaker_does_not_offer_is_refused_on_its_row(monkeypatch, selected):
    """A link naming a program this speaker does not offer, such as the front
    and rear woofer pair on a 2-way, is refused on its own row instead of
    silently selecting another program."""
    monkeypatch.setattr(coordinator, "load_commissioning_view", lambda **_: {
        **_VIEW, "programs": tuple(name for name in RUNNABLE_PROGRAMS if name != "rear"),
        "near_field_drivers": ("tweeter", "woofer")})
    choices = measurement_view.round_choices({}, selected)
    refused = next(c for c in choices if c["id"] == selected)
    assert (refused["code"], refused["default"], "action" in refused) == (
        REASON_MEASUREMENT_PROGRAM_NOT_OFFERED, True, False)
    assert refused["lines"] and sum(c["default"] for c in choices) == 1


def test_a_conductor_context_refusal_discloses_on_its_row_instead_of_500(monkeypatch):
    """#5340: resolve_conductor_context's typed refusal (e.g. a declared role
    with no measurement target) escaped ``round_choices`` uncaught and 500'd
    the envelope route."""
    def _refuse(*_args, **_kwargs):
        raise CrossoverV2Refused(
            "no measurement target for every declared driver",
            code=REASON_MEASUREMENT_TARGETS_MISSING,
        )
    monkeypatch.setattr(
        "jasper.active_speaker.crossover_v2.conductor_context.resolve_conductor_context", _refuse,
    )
    monkeypatch.setattr(coordinator, "load_commissioning_view", lambda **_: _VIEW)
    monkeypatch.setattr(flow, "handle_status", lambda **kw: ({"active": True,
        "setup": {"active": True, "status": "ready"}, "capture": None}, 200))

    envelope, code = flow.handle_envelope(selected_program="speaker/mark")

    assert code == 200
    choices = {c["id"]: c for c in envelope["round_choices"]}
    assert len(choices) == sum(len(run_preset(preset_id).layouts) for preset_id in available_presets())
    selected = choices["speaker/mark"]
    assert selected["code"] == REASON_MEASUREMENT_TARGETS_MISSING
    assert "action" not in selected
    assert selected["lines"]


def test_pre_round_choice_survives_a_stopped_run(monkeypatch):
    choices = [{"id": "tournament/full", "lines": [], "action": {"id": "run_program"}}]
    monkeypatch.setattr(flow, "handle_status", lambda **kw: ({"active": True,
        "setup": {"active": True, "status": "ready"}, "capture": {"status": "stopped"}}, 200))
    monkeypatch.setattr(measurement_view, "round_choices", lambda status, selected: choices)
    envelope, code = flow.handle_envelope()
    assert code == 200
    assert envelope["round_choices"] is choices


def test_every_pose_hold_reaches_the_page_with_its_placement_words(monkeypatch):
    """#5632 F5: poses 2..N sent the page their buttons but not where the microphone goes."""
    hold = {"index": 2, "attempt": 2, "degrees": 0, "vertical_deg": 0, "mover": "human",
            "prompt": {"progress": "", "title": "Move the microphone 12 in (30 cm) FORWARD.", "body": ""},
            "actions": [{"id": "position_ready", "label": "Microphone is at the seat", "endpoint": "/placed", "body": {}}]}
    facts = {"pose": 2, "poses": 3, "mover": "human", "pose_details": [{"kind": "seat"}] * 3}
    monkeypatch.setattr(flow, "handle_status", lambda **kw: ({"active": True, "setup": {"active": True, "status": "ready"},
        "crossover_v2": {"phase": "measure"},
        "capture": {"status": "awaiting_capture", "run": facts, "position_pending": hold}}, 200))
    envelope, _ = flow.handle_envelope()
    pending = envelope["pending"]
    assert (pending["prompt"], pending["mover"], pending["degrees"]) == (hold["prompt"], "human", 0)
    assert pending["actions"][0] == hold["actions"][0]


@pytest.mark.parametrize("mover, action, held, names_release", [
    ("human", "fix_and_retake", True, True),
    ("human", "fix_and_retake", False, False),
    ("arm", "fix_and_retake", True, False),
    ("human", "retake_same", True, False),
])
def test_a_retake_names_its_release_only_while_it_waits_for_one(mover, action, held, names_release):
    """#5632 F9: after ``anchor_ambiguous`` the page said "Taking it again." while it waited for a click."""
    release = "Microphone is at the seat"
    hold = {"mover": mover, "actions": [{"id": "position_ready", "label": release}] if mover == "human" else []}
    facts = {"mover": mover, "retake_pose": 2, "retake_measurement": 5,
             "retake_reason": "anchor_ambiguous", "retake_action": action}
    line = measurement_view.round_status({"run": facts, **({"position_pending": hold} if held else {})})[0]
    assert refusal_copy_for("anchor_ambiguous")[0] in line
    assert (release in line) is names_release


@pytest.mark.parametrize("n", [1, 2])
def test_round_counts_of_one_read_in_the_singular(n):
    """#5632 F13: "1 measurements in total" and "Allow about 1 minutes"."""
    before = {"poses": 1, "mover": "human", "measurements_per_pose": [n], "measurements": n, "estimated_seconds": 50 * n}
    after = {"status": "partial", "takes": n, "not_measured": n}
    text = " ".join(round_lines(before) + round_lines(after))
    plural_after_n = re.findall(rf"\b{n} (?:[a-z]+ )?[a-z]+s\b", text)
    assert (plural_after_n == []) is (n == 1), plural_after_n


def test_a_one_measurement_pose_names_its_measurement_once():
    """#5632 F13: "measurements 2–2"."""
    facts = {"pose": 2, "poses": 3, "mover": "human", "measurements_per_pose": [1, 1, 1],
             "pose_details": [{"kind": "seat"}] * 3}
    assert re.findall(r"\d+", pose_line(facts)) == ["2", "3", "2"]


def test_page_figures_are_rounded_for_reading():
    """#5632 F13: "within 10.6152 dB; repeat noise 0.426631 dB"."""
    profile = {"timing": {"delay_us": -186.04, "polarity": "normal", "provenance": "set_by_user"}}
    round_ = {"alignment_verdict": {"verification": {"residual_rms_db": 10.6152, "repeat_noise_db": 0.426631}}}
    lines = timing_status_lines(profile, round_)
    figures = r"-?\d+(?:\.\d+)?"
    assert re.findall(figures, lines["saved"] + lines["verification"]) == ["-186.04", "10.62", "0.43"]
    assert re.findall(figures, round_lines({"level_raise_dbfs": -21.345678})[0]) == ["-21.3"]


@pytest.mark.parametrize("active", [False, True])
def test_a_graph_restore_failure_is_the_daemons_and_leads_once_no_run_is_live(active, monkeypatch):
    """Tagged by the status that injects it; with an ended round in the slot it still leads, with its own
    action and no round nudge."""
    from jasper.web import correction_capture, correction_crossover_backend, correction_runtime

    monkeypatch.setattr(correction_runtime, "graph_restore_failed", True)
    monkeypatch.setattr(correction_capture, "live_run_id", lambda: None)
    monkeypatch.setattr(correction_crossover_backend, "status_payload", lambda: {
        "active": active, "setup": {"active": True, "status": "ready"}, "crossover_v2": {}})
    env, _ = flow.handle_envelope(capture={"status": "complete", "run": {"status": "complete"}})
    assert (env["next_action"] or {}).get("id") == "restart_session"
    assert env["nudges"] == []
