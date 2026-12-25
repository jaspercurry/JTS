# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Wired microphone binding and the daemon host of the shared plan executor."""

from __future__ import annotations

from jasper.web import correction_crossover_v2_state as v2state

import asyncio
import logging
import os
import secrets
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Iterator

from jasper.active_speaker.crossover_v2.capture_source import (
    CaptureBeginRefused,
    CaptureStopped,
)
from jasper.active_speaker.crossover_v2.program_transaction import (
    StimulusCaptureError as StimulusCaptureError,
)
from jasper.audio_measurement.wired_capture import (
    WiredCaptureAnswer as WiredCaptureAnswer,
    WiredMicDevice,
    require_wired_mic,
)
from jasper.active_speaker.crossover_v2.wired_stimulus import (
    WiredStimulusCapture as WiredStimulusCapture,
)
from jasper.platform.log_event import log_event
from jasper.active_speaker import plan_run
from jasper.active_speaker.crossover_envelope_v2 import unfinished_fault
from jasper.active_speaker.crossover_v2.refusal_copy import (
    CrossoverV2Refused, REASON_COMPLETE_REQUESTED, REASON_REGISTRY, exception_detail, failure_message,
)
from jasper.web.correction_runtime import refusal_envelope

logger = logging.getLogger(__name__)


def resolve_v2_wired_mic(
    *,
    proc_asound: str | os.PathLike[str] = "/proc/asound",
) -> WiredMicDevice:
    """The measurement mic this session records on, resolved at admission.

    ``require_wired_mic`` owns the probe and the disclosure
    (:class:`~jasper.audio_measurement.wired_capture.WiredMicMissing`); this
    adds the flow's own selection event.
    """
    device = require_wired_mic(proc_asound=proc_asound)
    log_event(
        logger,
        "correction.crossover_v2_wired_selected",
        card=device.card_id,
        usb_id=device.usb_id,
        model=device.model_key,
    )
    return device


@dataclass(frozen=True)
class WiredCaptureSession:
    """One wired session's identity + plan — the ``pi_session`` stand-in.

    Carries exactly what the shared hosting reads off a
    ``PiCaptureSession``: the provider-minted ``session_id`` (the seam's
    identity rule) and the validated ``spec`` whose ``capture_plan`` the walk
    follows.
    """

    session_id: str
    spec: Any
    device: WiredMicDevice


@dataclass(frozen=True)
class WiredOpened:
    """The mint result the shared capture slot is handed."""

    pi_session: WiredCaptureSession


def open_wired_capture(spec: Any, *, device: WiredMicDevice) -> WiredOpened:
    """Mint the wired session: validate the spec, mint the identity.

    The session exists the moment this returns.
    """
    validated = spec.validate()
    session = WiredCaptureSession(
        session_id=f"wired-{secrets.token_urlsafe(16)}",
        spec=validated,
        device=device,
    )
    log_event(
        logger,
        "correction.crossover_v2_wired_open",
        session_id=session.session_id,
        card=device.card_id,
        model=device.model_key,
    )
    return WiredOpened(pi_session=session)


@contextmanager
def _terminal_persist(terminal: BaseException, **fields: Any) -> Iterator[None]:
    """A persist on a terminal arm: its own failure is logged, never raised in
    place of ``terminal``, which is the run's answer (a cancellation above all)."""
    try:
        yield
    except Exception as failed:  # noqa: BLE001 - the terminal exception outranks it
        log_event(
            logger, "correction.crossover_v2_terminal_persist_failed", level=logging.WARNING,
            terminal=type(terminal).__name__,
            reason=getattr(failed, "code", None) or type(failed).__name__, **fields,
        )


def build_v2_wired_run_and_consume(
    conductor: Any, *, signals: plan_run.RunSignals, ceiling_s: float,
    door: plan_run.RunDoor, manifest: Any, request: Any, captures: Any, analyze: Any, assessor: Any,
    position_gate: Any = None,
    monotonic: Callable[[], float] = time.monotonic,
) -> Callable[[Any], Awaitable[Any]]:
    async def run(pi_session: Any) -> None:

        session_id = pi_session.session_id
        deadline = monotonic() + ceiling_s

        def admit(index: int, attempt: int, entry: Any, ledger: Any) -> None:
            if signals.stop.is_set():
                raise CaptureStopped("capture stopped")
            if monotonic() > deadline:
                raise CaptureBeginRefused("session_ceiling_expired", "The run exceeded its time limit")
            index = manifest.planned[index - 1].get("capture_index", index)
            phase = conductor.phase_of_index(index)
            ledger.admit()
            log_event(logger, "correction.crossover_v2_authorized", session_id=conductor.session_id,
                      phase=phase, index=index, attempt=attempt, charge=ledger.charge,
                      extra_used=ledger.by_household, extra_by_speaker=ledger.by_speaker)

        def publish_failure(exc: BaseException) -> str:
            envelope = refusal_envelope(exc)
            code = envelope["code"] if envelope["code"] in REASON_REGISTRY else "internal_error"
            if isinstance(exc, (asyncio.CancelledError, CaptureStopped)):
                code = signals.stop_reason
            envelope = refusal_envelope(code=code)
            if position_gate is not None:
                position_gate.abandon_hold()
                position_gate.publish({"status": "failed", "fault": code,
                                       "next_action": envelope["next_action"]})
            return str(code)

        def record_restore() -> None:
            restore = door.isolation.restore_result if door.isolation else None
            v2state.persist_execution_result(session_id, volume_restore=restore or "not_opened")

        result = None
        try:
            try:
                result = await plan_run.run_plan(
                    request, door=door, manifest=manifest, analyze=analyze, assessor=assessor,
                    gate=position_gate, captures=captures,
                    signals=signals, admit=admit, aborts={},
                    gain_ceiling_db=conductor.measure_gain_ceiling_db,
                )
            except BaseException as exc:  # noqa: BLE001 - record the restore on every terminal arm
                with _terminal_persist(exc, persist="execution_result", session_id=session_id):
                    record_restore()
                raise
            record_restore()
            if result.reason and result.reason != REASON_COMPLETE_REQUESTED:
                if result.reason == signals.stop_reason or result.cancelled:
                    raise CaptureStopped("capture stopped")
                code = result.reason if result.reason in REASON_REGISTRY else "internal_error"
                detail = result.detail if code == result.reason else ": ".join(filter(None, (result.reason, result.detail)))
                raise CrossoverV2Refused(failure_message(code, detail=detail, failed_roles=result.failed_roles), code=code)
        except BaseException as exc:  # noqa: BLE001 - persist every terminal arm
            code = publish_failure(exc)
            detail = result.detail if result is not None else ""
            with _terminal_persist(exc, persist="terminal_failure", session_id=session_id):
                v2state.persist_terminal_failure(conductor, code, detail=detail or exception_detail(exc),
                                                 failed_roles=result.failed_roles if result is not None else ())
            raise
        else:
            try:
                run_ended = position_gate.published().get("run") if position_gate is not None else None
                fault = unfinished_fault(run_ended or {})
                v2state.persist_conductor_state(
                    conductor, failure_code=fault or None,
                    failure_detail=result.detail if fault else "", failure_roles=result.failed_roles if fault else ())
            except BaseException as exc:  # noqa: BLE001 - publish persistence faults
                publish_failure(exc)
                raise

    return run
