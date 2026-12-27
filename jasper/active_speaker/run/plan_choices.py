# SPDX-FileCopyrightText: 2026 Jasper Curry
# SPDX-License-Identifier: Apache-2.0

"""Measurement screen facts and plan choices, separate from speaker setup."""

from typing import Any, Mapping

from jasper.active_speaker.plan import speaker_inputs
from jasper.active_speaker.plan.movers import MOVER_ARM
from jasper.active_speaker.plan.programs import (
    POSE_KIND_BEARING, PURPOSE_REFERENCE, RUNNABLE_PROGRAMS, Preset, available_presets, first_plan, named_layout,
    offered_here, preset, run_preset,
)
from jasper.active_speaker.refusals import (
    CrossoverV2Refused, REASON_MEASUREMENT_PROGRAM_NOT_OFFERED, refusal_copy_for,
)
from jasper.active_speaker.rounds import setup_steps
from jasper.active_speaker.run.arm_walk import ARM_DISCOVERY_REUSE_S, mover_present
from jasper.active_speaker.run.capture_source import SESSION_ENDED_STATUSES
from jasper.active_speaker.run.position_gate import retake_action
from jasper.active_speaker.run.request import RunRequest, resolve_plan
from jasper.active_speaker.run.schedule import prepare_plan_captures
from jasper.active_speaker.run.stops import LateralWalkRefused
from jasper.active_speaker.run.wizard_client import CAPTURE_CANCEL_PATH, SESSION_PATH
from jasper.active_speaker.run.words import round_lines, round_verdict, status_lines


def round_status(capture: Mapping[str, Any]) -> list[str]:
    return status_lines(capture.get("run") or {}, pending=capture.get("position_pending") or capture.get("join") or {})


def round_capture(capture: Mapping[str, Any], verdict: str, *, advertise_capture: bool = True) -> dict[str, Any]:
    facts = capture.get("run") or {}
    result = {"capture": dict(capture) if advertise_capture else None, "round_lines": round_status(capture),
              "verdict_text": round_verdict(facts, verdict)}
    if capture.get("join") or not facts.get("pose_details"):
        return result
    held = capture.get("position_pending") or {}
    live = capture.get("status") not in SESSION_ENDED_STATUSES
    actions = [a for a in held.get("actions", ()) if a["id"] != "retake"] + [
        retake_action(), {"id": "reset_round", "label": "Reset the round", "endpoint": CAPTURE_CANCEL_PATH, "body": {}},
    ] if live and facts.get("mover") == "human" else []
    return {**result, "capture": None, "pending": {**held, "actions": actions} if live else None, "busy": live}


#: What an arm plan asks before it starts; the post then carries ``attest`` as true.
RIG_CLEAR_CONFIRM = {
    "title": "Is the arm's path clear?",
    "message": "The arm turns the microphone through its full sweep. Check that nothing is in its path.",
    "confirm_label": "The path is clear",
    "attest": "attest_rig_clear",
}


def run_door(plan: Preset) -> dict[str, Any]:
    """What a page action posts to run ``plan`` at its layout; an arm plan asks first."""
    return {"endpoint": SESSION_PATH, "body": {"request": {"program": plan.preset, "layout": plan.layout}},
            **({"confirm": dict(RIG_CLEAR_CONFIRM)} if plan.mover == MOVER_ARM else {})}


def _choice_id(row: Preset, layout: str) -> str:
    """A page choice: the preset id at its default layout, ``preset@layout`` at another."""
    return row.preset if layout == row.layout else f"{row.preset}@{layout}"


#: What each plan measures. The closed menu shows about 33 characters on a phone.
_PLAN_NAMES = {
    "speaker/mark": "Drivers: each alone",
    "tournament/express": "Drivers: each alone",
    "branches/express": "Drivers: each as tuned",
    "front_rear/express": "Drivers: both woofers",
    "rear/pair": "Cardioid: each woofer",
    "rear/express": "Cardioid: whole speaker",
    "rear/seat": "Cardioid: whole speaker",
    "room/seat": "Room: whole speaker",
    "drivers/each": "Reference: each driver",
    "nearfield/each": "Reference: near woofer",
}


def _choice_label(plan: Preset) -> str:
    """``Cardioid: each woofer, mark twice``: what the plan measures, then where, so no two are equal."""
    if all(pose.kind == POSE_KIND_BEARING and not pose.azimuth_deg and not pose.elevation_deg for pose in plan.poses):
        times = max(pose.repeats for pose in plan.poses)
        where = f"mark {({1: 'once', 2: 'twice'}).get(times, f'{times} times')}"
    else:
        where = f"{len(plan.poses)} {'angles' if plan.poses[0].kind == POSE_KIND_BEARING else 'spots'}"
    return f"{_PLAN_NAMES.get(plan.preset, plan.preset)}, {where}"


def round_choices(status: Mapping[str, Any], selected_id: str = "") -> list[dict[str, Any]]:
    from jasper.active_speaker.run.preflight import mover_unavailable_issue  # lazy: import cost
    from jasper.active_speaker.run.runner import preview_schedule  # lazy: import cost

    view = setup_steps.load_commissioning_view(review=False)
    programs = view["programs"]
    targets = view["near_field_drivers"]
    rows = [preset(name) for name in available_presets()]
    known = {_choice_id(row, layout): run_preset(row.preset, layout) for row in rows for layout in row.layouts}
    order = (*RUNNABLE_PROGRAMS, PURPOSE_REFERENCE)
    plans = {key: plan for key, plan in sorted(known.items(), key=lambda item: order.index(item[1].purpose))
             if offered_here(plan, programs=programs, targets=targets)}
    first = first_plan(view["next_action"].get("program") or programs[0])
    refused = bool(selected_id) and selected_id not in plans
    default_id = selected_id or _choice_id(preset(first.preset), first.layout)
    choices = []
    for plan_id, plan in plans.items():
        choice: dict[str, Any] = {"id": plan_id, "label": _choice_label(plan), "default": plan_id == default_id}
        if choice["id"] == default_id:
            # Posted as the request, which the door resolves (#5737).
            door = run_door(plan)
            try:
                request = resolve_plan(RunRequest.from_mapping(door["body"]["request"]), targets=lambda _side: targets)
                context = speaker_inputs.resolve_conductor_context(status)
            except LateralWalkRefused as exc:
                choice.update(code=exc.reason, lines=[refusal_copy_for(exc.reason)[0]])
            except CrossoverV2Refused as exc:
                # Disclosed the way jasper.web.correction_runtime.refusal_envelope
                # renders one: ``str(exc)`` is the household sentence its
                # raisers pass; some carry no code.
                choice.update(code=exc.code or None, lines=[str(exc)])
            else:
                if mover_present(request.mover, reuse_s=ARM_DISCOVERY_REUSE_S):
                    captures = prepare_plan_captures(request, roles_bands=context.roles_bands)
                    facts = preview_schedule(request, captures, context)
                    choice.update(lines=round_lines(facts), action={"id": "run_program", "label": "Start measurement", **door})
                else:
                    issue = mover_unavailable_issue(request.program)
                    choice.update(code=issue.code, lines=[issue.detail])
            choice["lines"] = [plan.description, named_layout(plan.layout).description, *choice["lines"]]
        choices.append(choice)
    if refused:
        copy, _ = refusal_copy_for(REASON_MEASUREMENT_PROGRAM_NOT_OFFERED)
        choices.append({"id": selected_id, "default": True,
                        "label": _choice_label(known[selected_id]) if selected_id in known else selected_id,
                        "code": REASON_MEASUREMENT_PROGRAM_NOT_OFFERED, "lines": [copy]})
    return choices
