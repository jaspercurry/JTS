# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The measurement daemon's route bodies. :mod:`jasper.web.correction_setup` dispatches
them; the run they act on lives in :mod:`jasper.web.measurement_slot`.
"""
from __future__ import annotations

import logging

from http import HTTPStatus
from http.server import BaseHTTPRequestHandler
from typing import Any

from jasper.active_speaker.refusals import ARM_STOP_REASONS, REASON_USER_STOPPED
from jasper.platform.log_event import log_event

from . import correction_crossover_flow, correction_runtime
from .background_loop import run_async
from .correction_runtime import BadRequest
from .measurement_slot import SLOT

logger = logging.getLogger(__name__)


def _handle_crossover_capture_cancel(raw: dict[str, Any]) -> dict[str, Any]:
    reason = raw.get("reason", REASON_USER_STOPPED)
    if reason not in (REASON_USER_STOPPED, *ARM_STOP_REASONS):
        raise BadRequest("unknown capture stop reason")
    return {"capture": SLOT.stop(reason)}


def _handle_crossover_v2_position_ready(handler: Any) -> dict[str, Any]:
    raw = correction_runtime.read_json_body(handler)
    for key in ("index", "attempt"):
        if key not in raw:
            raise BadRequest(f"{key} is required")
        if type(raw[key]) is not int:  # a bool is an int
            raise BadRequest(f"{key} must be an integer")
    return SLOT.place(raw["index"], raw["attempt"], raw.get("run_id"), idle_hold=handler.idle_hold)


def _handle_crossover_v2_complete(handler: BaseHTTPRequestHandler) -> dict[str, Any]:
    """Finish the run with the captures already banked."""
    correction_runtime.read_json_body(handler)  # no fields consumed; drains the request body
    if (run := SLOT.active_run()) is None:
        raise ValueError("no wired measurement is waiting for an all-spots-measured confirmation right now")
    run.signals.complete.set()
    return {"ok": True}


def _handle_crossover_v2_retake(handler: BaseHTTPRequestHandler) -> dict[str, Any]:
    """No index, ever: the executor owns which capture to re-take (ADR-0296)."""
    correction_runtime.read_json_body(handler)  # no fields consumed; drains the request body
    if (run := SLOT.active_run()) is None:
        raise ValueError("no wired measurement is waiting to re-take a spot right now")
    run.signals.retake.set()
    return {"ok": True}


def _handle_crossover_v2_capture(handler: BaseHTTPRequestHandler) -> dict[str, Any]:
    """Admit a run. It plays only after the first placement."""
    raw = correction_runtime.read_json_body(handler)

    from jasper.active_speaker.run import host  # lazy: import cost
    from . import correction_crossover_backend, measurement_volume  # lazy: import cost

    status = correction_crossover_backend.status_payload()
    if measurement_volume.needs_recovery():
        succeeded, recovery = measurement_volume.recover()
        log_event(
            logger,
            "correction.crossover_v2_volume_auto_recovery",
            succeeded=succeeded,
            recovery=recovery,
        )
    run = host.prepare(raw, status=status, camilla_factory=correction_runtime.camilla_controller)
    return {"capture": SLOT.stage(run), "staged": run.staged}


def _handle_crossover_v2_apply(handler: BaseHTTPRequestHandler) -> dict[str, Any]:
    from jasper.active_speaker.tune.apply.candidate import apply_candidate  # lazy: import cost

    raw = correction_runtime.read_json_body(handler)
    return run_async(apply_candidate(
        str(raw.get("expected_candidate_fingerprint") or "").strip(),
        camilla_factory=correction_runtime.camilla_controller, undo=raw.get("undo") is True,
    ))


def _handle_crossover_reset() -> tuple[dict[str, Any], HTTPStatus]:
    """Start over: forget the run, live or ended."""
    SLOT.forget()
    return correction_crossover_flow.handle_reset(capture=SLOT.snapshot())
