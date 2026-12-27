# SPDX-FileCopyrightText: 2026 Jasper Curry
# SPDX-License-Identifier: Apache-2.0

"""Project run status into mover screens."""

from __future__ import annotations

from typing import Any, Mapping

from jasper.active_speaker.declaration.driver_safety import driver_floor_issues
from jasper.active_speaker.plan.programs import PROGRAM_ROWS, PURPOSE_SPEAKER, preset, run_purpose
from jasper.active_speaker.refusals import (
    FAILURE_SCOPE_DAEMON, REASON_INTERNAL_ERROR, REASON_REGISTRY, REASON_SPL_CEILING_EXCEEDED,
    REASON_VOLUME_UNRESOLVED, TEMPLATE_FIX_AND_RETRY, TEMPLATE_HARD_STOP, TEMPLATE_SESSION_RESTART,
    TEMPLATE_SILENT_AUTO_RETRY, TIMING_RESET_NOTE, failure_message,
)
from jasper.active_speaker.run.capture_source import CAPTURE_COMPLETE, CAPTURE_FAILED, SESSION_ENDED_STATUSES
from jasper.active_speaker.run.plan_choices import round_capture, run_door
from jasper.active_speaker.run.position_gate import RETAKE_ENDPOINT
from jasper.active_speaker.run.wizard_client import APPLY_PATH
from jasper.active_speaker.run.words import CHOOSE_PROGRAM, RUN_ENDED, RUN_UNDER_WAY
from jasper.identity.reader import CROSSOVER_PAGE_PATH, SPEAKER_SETUP_PAGE_PATH
from jasper.platform.json_fields import as_mapping

CROSSOVER_V2_ENVELOPE_SCHEMA_VERSION = 20

# A speaker with no active crossover still holds its measurement runs on this
# page: the page names the run, not the crossover.
NOT_APPLICABLE_LIVE = "Measurement running. Follow the card below for each microphone position."
NOT_APPLICABLE_IDLE = "No measurement is running. Your AI assistant starts one and gives you this link."
ROUND_UNFINISHED = "The round did not complete."

# The stepper is per run: the setup state and the live capture place it (#5925).
# Whether a tune is applied is the separate ``applied`` chip.
_STEP_IDS = (
    "speaker_setup",
    "microphone_check",
    "measure",
    "done",
)
_STEP_LABELS = {
    "speaker_setup": "Protected speaker setup",
    "microphone_check": "Microphone check",
    "measure": "Measure",
    "done": "Done",
}


_RUN_HEADLINES = {row.purpose: row.run_headline for row in PROGRAM_ROWS if row.run_headline}


def _retake_action() -> dict[str, Any]:
    return {"id": "crossover_v2_retake", "label": "Record the last spot again",
            "endpoint": RETAKE_ENDPOINT, "body": {}, "show_during_capture": True}


def _v2(status: Mapping[str, Any]) -> Mapping[str, Any]:
    return as_mapping(status.get("crossover_v2"))


def _steps(active_step: str) -> list[dict[str, str]]:
    """Every step before the active one is done; every step after it is pending."""
    frontier = _STEP_IDS.index(active_step)
    return [
        {"id": step_id, "label": _STEP_LABELS[step_id],
         "status": "done" if index < frontier else "active" if index == frontier else "pending"}
        for index, step_id in enumerate(_STEP_IDS)
    ]


def _applied_chip(status: Mapping[str, Any]) -> dict[str, str]:
    contract = as_mapping(as_mapping(status.get("setup")).get("applied_crossover"))
    if contract.get("valid") is not True:
        return {"state": "none", "label": "No speaker profile applied"}
    owner = str(contract.get("owner") or "")
    if owner == "automatic":
        return {"state": "automatic", "label": "Speaker configuration active"}
    if owner == "manual":
        return {"state": "manual", "label": "Speaker configuration active"}
    return {"state": "applied", "label": "Speaker profile applied"}


def _timing_door(action_id: str) -> dict[str, Any]:
    """Where a timing action leads: a speaker round measures timing; a reset is the
    assistant's step, from the speaker page's tuning prompt."""
    if action_id in ("measure_timing", "remeasure_timing"):
        return run_door(preset(PURPOSE_SPEAKER))
    return {"href": SPEAKER_SETUP_PAGE_PATH}


def _capture_live(status: Mapping[str, Any]) -> bool:
    capture = as_mapping(status.get("capture"))
    return bool(capture) and capture.get("status") not in SESSION_ENDED_STATUSES


def _undo_actions(status: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The undo of the applied tune, while no run is live. An undo toggles, so the label names the tune
    that comes back."""
    previous = as_mapping(status.get("previous_tune"))
    if not previous or _capture_live(status):
        return []
    at = str(previous.get("at") or "")[:16].replace("T", " ")
    return [{"id": "undo", "label": f"Undo: put back tune {str(previous['tune'])[:12]}"
                                    + (f", applied {at} UTC" if at else ""),
             "endpoint": APPLY_PATH, "body": {"undo": True}}]


def _setup_ready(status: Mapping[str, Any]) -> bool:
    setup = as_mapping(status.get("setup"))
    safety = as_mapping(status.get("driver_safety_profile"))
    if safety:
        return not driver_floor_issues(safety)
    return setup.get("active") is True and setup.get("status") == "ready"


def _envelope(
    *,
    screen: str,
    active_step: str,
    verdict: str,
    nudges: list[dict[str, str]] | None = None,
    next_action: dict[str, Any] | None = None,
    alternate_actions: list[dict[str, Any]] | None = None,
    status: Mapping[str, Any],
    advertise_capture: bool = True,
    terminal_status: str | None = None,
) -> dict[str, Any]:
    # The speaker round's packet is the one timing verdict; a live candidate is not judged twice (#5632).
    timing_action = dict(as_mapping(as_mapping(status.get("timing")).get("next_action"))) or None
    if timing_action:
        timing_action.update(_timing_door(str(timing_action.get("id"))))
    if timing_action and timing_action.get("id") == "reset_timing":
        alternate_actions = [*([next_action] if next_action and next_action != timing_action else []), *(alternate_actions or [])]
        next_action = timing_action
    next_action = next_action or timing_action
    actions = [next_action, *(alternate_actions or [])]
    return {
        "schema_version": CROSSOVER_V2_ENVELOPE_SCHEMA_VERSION,
        "flow": "v2",
        "screen": screen,
        "terminal_status": terminal_status,
        "active": True,
        "steps": _steps(active_step),
        "nudges": nudges or [],
        "round_choices": status.get("round_choices", []),
        "next_action": next_action,
        "alternate_actions": alternate_actions or [],
        "action_note": TIMING_RESET_NOTE if any(
            action and action.get("id") == "reset_timing" for action in actions
        ) else None,
        "timing": dict(as_mapping(status.get("timing"))),
        "busy": False,
        **round_capture(as_mapping(status.get("capture")), verdict, advertise_capture=advertise_capture),
        "applied": _applied_chip(status),
    }


def _awaiting_plan_envelope(status: Mapping[str, Any]) -> dict[str, Any]:
    return _envelope(
        screen="awaiting_plan", active_step="microphone_check",
        verdict=CHOOSE_PROGRAM, alternate_actions=_undo_actions(status),
        status=status, advertise_capture=False,
    )


def _failure_failed_roles(status: Mapping[str, Any]) -> tuple[str, ...]:
    """The drivers the failed capture names; empty for a record written before they were kept."""
    roles = as_mapping(_v2(status).get("failure")).get("failed_roles")
    return tuple(str(role) for role in roles) if isinstance(roles, list) else ()


def _reset_action() -> dict[str, Any]:
    return {"id": "reset", "label": "Start over",
            "endpoint": "/sound/speaker/crossover/reset", "body": {}}


def _recover_volume_action() -> dict[str, Any]:
    own = REASON_REGISTRY[REASON_VOLUME_UNRESOLVED].own_action or {}
    return {"id": own["id"], "label": own["label"], "endpoint": "/sound/speaker/crossover/recover-volume", "body": {}}


def _failure_verdict(code: str, status: Mapping[str, Any]) -> str:
    """The code's line; a stored failure of the same code adds what its run recorded."""
    if code not in REASON_REGISTRY:
        return "Measurement failed."
    stored = as_mapping(_v2(status).get("failure"))
    detail = str(stored.get("detail") or "") if stored.get("code") == code else ""
    return failure_message(code, detail=detail, failed_roles=_failure_failed_roles(status))


def _failure_action(code: str, live: bool) -> dict[str, Any] | None:
    spec = REASON_REGISTRY.get(code)
    action: dict[str, Any] | None = _reset_action()
    if spec:
        if spec.template == TEMPLATE_SILENT_AUTO_RETRY:
            action = None
        elif spec.template == TEMPLATE_HARD_STOP:
            action = dict(spec.own_action) if spec.own_action else {
                "id": "speaker_setup", "label": "Back to speaker setup", "href": "/sound/speaker/",
            }
            if not live and action["href"] == CROSSOVER_PAGE_PATH:
                action = None
        elif spec.template == TEMPLATE_SESSION_RESTART:
            action = {**_reset_action(), "id": "restart_session"}
        elif spec.template == TEMPLATE_FIX_AND_RETRY:
            action = _retake_action() if live else None
    if live and action:
        action = {**action, "show_during_capture": True}
    # An ended run's next step is a new round: Start over clears the failure.
    return action if live or action else _reset_action()


def _failure_envelope(code: str, status: Mapping[str, Any], *, of_round: bool = True) -> dict[str, Any]:
    live = _capture_live(status)
    return _envelope(
        screen="finished", active_step="measure", terminal_status=None if live else CAPTURE_FAILED,
        verdict=_failure_verdict(code, status),
        nudges=[] if live or not of_round else [{"code": "run_failed", "severity": "info", "text": ROUND_UNFINISHED}],
        next_action=_failure_action(code, live), alternate_actions=_undo_actions(status),
        status=status, advertise_capture=live,
    )


def unfinished_fault(run: Mapping[str, Any]) -> str:
    """The fault of a round that ended unfinished (partial, or Done pressed early); ``jts-tune wait`` answers failed.
    The run's end handler stores it, so the page says the same once the capture slot empties."""
    fault = str(run.get("fault") or "")
    return fault if run.get("status") not in (None, CAPTURE_COMPLETE) and fault in REASON_REGISTRY else ""


def _unfinished_fault(capture: Mapping[str, Any]) -> str:
    """The fault of a session that ended complete with a round that did not."""
    return unfinished_fault(as_mapping(capture.get("run"))) if capture.get("status") == CAPTURE_COMPLETE else ""


def _daemon_failure(status: Mapping[str, Any]) -> str:
    """The code of a failure the daemon holds, not a round's; it leads while no run is live."""
    failure = as_mapping(_v2(status).get("failure"))
    return str(failure.get("code") or "") if failure.get("scope") == FAILURE_SCOPE_DAEMON else ""


def _not_applicable_envelope(status: Mapping[str, Any]) -> dict[str, Any]:
    """One failure line, in the verdict: it holds after a reload and after the capture slot empties."""
    capture = as_mapping(status.get("capture"))
    live = _capture_live(status)
    stored = str(as_mapping(_v2(status).get("failure")).get("code") or "")
    code, verdict, shown = "", NOT_APPLICABLE_LIVE if live else NOT_APPLICABLE_IDLE, capture or None
    action = None
    if live:
        pass
    elif _v2(status).get("needs_recovery"):
        verdict, shown, action = REASON_REGISTRY[REASON_VOLUME_UNRESOLVED].message, None, _recover_volume_action()
    elif code := _daemon_failure(status) or ("" if capture else stored):
        verdict, shown = _failure_verdict(code, status), None
    elif capture.get("status") == CAPTURE_FAILED:
        code = str(capture.get("code") or REASON_INTERNAL_ERROR)
        verdict, shown = str(capture.get("error") or _failure_verdict(code, status)), None
    elif code := _unfinished_fault(capture):
        verdict, shown = f"{ROUND_UNFINISHED} {_failure_verdict(code, status)}", None
    elif capture.get("status") == CAPTURE_COMPLETE:
        verdict = RUN_ENDED
    if code:
        # A normal speaker has no driver limit to change in speaker setup: its level stop clears here.
        action = _reset_action() if code == REASON_SPL_CEILING_EXCEEDED else _failure_action(code, False)
    return {
        "schema_version": CROSSOVER_V2_ENVELOPE_SCHEMA_VERSION,
        "flow": "v2",
        "screen": "not_applicable",
        "active": False,
        "steps": [],
        "verdict_text": verdict,
        "nudges": [],
        "capture": dict(shown) if shown else None,
        "next_action": action,
        "alternate_actions": _undo_actions(status),
        "action_note": None,
        "timing": dict(as_mapping(status.get("timing"))),
        "applied": _applied_chip(status),
    }


def build_crossover_envelope_v2(status: Mapping[str, Any]) -> dict[str, Any]:
    if not bool(status.get("active")):
        return _not_applicable_envelope(status)

    v2 = _v2(status)

    # Keys on needs_recovery, NOT unresolved_volume_safety alone: an active plan hydrated after a crash has no
    # unresolved payload but still needs draining.
    if bool(v2.get("needs_recovery")):
        spec = REASON_REGISTRY[REASON_VOLUME_UNRESOLVED]
        return _envelope(
            screen="volume_recovery", active_step="microphone_check",
            verdict=spec.message,
            nudges=[{
                "code": "crossover_v2_volume_unresolved",
                "severity": "warn",
                "text": spec.message,
            }],
            next_action=_recover_volume_action(),
            status=status,
        )

    if not _setup_ready(status):
        return _envelope(
            screen="speaker_setup", active_step="speaker_setup",
            verdict="Declare the speaker layout and add the missing driver limits before measuring.",
            next_action={"id": "speaker_setup", "label": "Finish speaker setup", "href": "/sound/speaker/"},
            status=status,
        )

    capture = as_mapping(status.get("capture"))
    terminal = capture.get("status")
    run = as_mapping(capture.get("run"))
    # A staged capture is a new session; the durable failure is the previous session's.
    durable_failure = {} if terminal == "awaiting_join" else as_mapping(v2.get("failure"))
    failure_code = str(run.get("fault") or durable_failure.get("code") or "")
    if (daemon := _daemon_failure(status)) and terminal in (None, *SESSION_ENDED_STATUSES):
        return _failure_envelope(daemon, status, of_round=False)
    if terminal in SESSION_ENDED_STATUSES:
        if terminal == CAPTURE_FAILED or _unfinished_fault(capture):
            return _failure_envelope(failure_code, status)
        verdict, action = (RUN_ENDED, {**_reset_action(), "label": "New measurement"}) \
            if terminal == CAPTURE_COMPLETE else ("Measurement stopped.", _reset_action())
        return _envelope(
            screen="finished", active_step="done", terminal_status=str(terminal),
            verdict=verdict, next_action=action, alternate_actions=_undo_actions(status),
            status=status, advertise_capture=False,
        )
    if failure_code:
        return _failure_envelope(failure_code, status)
    if not capture:
        return _awaiting_plan_envelope(status)
    return _envelope(
        screen="measure", active_step="measure",
        verdict=_RUN_HEADLINES.get(run_purpose(run.get("program")), RUN_UNDER_WAY),
        next_action=None,
        status=status,
    )
