# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The capture-source seam (ADR-0231 §1): what one capture answers with, how a run
holds, refuses or stops one and what a refusal answers, and the states a capture ends in."""

from __future__ import annotations

from typing import Any, Mapping, Protocol, runtime_checkable

from jasper.active_speaker.refusals import CrossoverV2Refused, refusal_copy_for

CAPTURE_COMPLETE = "complete"
CAPTURE_STOPPED = "stopped"
CAPTURE_FAILED = "failed"
SESSION_ENDED_STATUSES = frozenset({CAPTURE_COMPLETE, CAPTURE_STOPPED, CAPTURE_FAILED})


class CaptureBeginRefused(RuntimeError):
    """The run refused to begin a capture. ``code`` is the stable machine reason;
    ``user_message`` is the operator-facing copy."""

    def __init__(self, code: str, user_message: str = "") -> None:
        super().__init__(user_message or code)
        self.code = str(code)
        self.user_message = str(user_message or code)


class CaptureBeginDeferred(RuntimeError):
    """A NON-terminal hold: the capture may not begin yet, and the caller asks
    again for the same (index, attempt) without spending the attempt budget."""

    def __init__(self, code: str, user_message: str = "") -> None:
        super().__init__(user_message or code)
        self.code = str(code)
        self.user_message = str(user_message or code)


class CaptureStopped(RuntimeError):
    """The host explicitly stopped this capture."""


def refusal_envelope(exc: BaseException | None = None, *, code: str | None = None) -> dict[str, Any]:
    """The one answer body for a refusal or a fault: its code, household copy and next action."""
    from jasper.active_speaker.capture.failures import classify_program_failure  # lazy: import cost (scipy)

    message = None
    if exc is not None:
        code = getattr(exc, "code", None) or getattr(exc, "reason", None)
        if not code:
            classified = classify_program_failure(exc)
            code = classified[0] if classified else None
        if isinstance(exc, CrossoverV2Refused) or not code:
            message = str(exc)
    copy, action = refusal_copy_for(code)
    envelope: dict[str, Any] = {
        "ok": False, "code": code, "next_action": getattr(exc, "next_action", None) or action,
        "error": message if message is not None else copy,
    }
    # A bare code cannot say WHICH door refused. Other raisers carry plain strings
    # under the same attribute name.
    issues = [dict(issue) for issue in getattr(exc, "issues", ()) if isinstance(issue, Mapping)]
    if issues:
        envelope["issues"] = issues
    return envelope


@runtime_checkable
class CaptureAnswer(Protocol):
    """One capture, answered: the WAV plus the metadata the session consumes.
    Structural on purpose. Every field but ``wav`` is ``None`` when the source
    cannot state it: *not reported*, never a clean default."""

    #: Complete WAV bytes; the container carries the format and the rate.
    wav: bytes

    #: The microphone as the source observed it (``label``, ``usb_id``, ``model_key``,
    #: ...). The calibration resolver checks it against ``setup``, so a curve is never
    #: applied to a different microphone than the one that recorded.
    device: Mapping[str, Any] | None

    #: WHICH calibration applies (mode, calibration id, model): a reference, resolved
    #: into a stored record by
    #: ``jasper.active_speaker.run.capture_analysis.bind_production_analyze``.
    setup: Mapping[str, Any] | None

    #: The source's own account of the recording, with the loss counters
    #: ``jasper.audio_measurement.mic.frame_ledger.reconcile_capture_frames`` reads.
    capture_integrity: Mapping[str, Any] | None
