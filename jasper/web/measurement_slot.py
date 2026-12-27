# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The one measurement slot: the run that waits for its first placement, the run that
holds the microphone and the speaker, and the record the pages read of them."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
from collections.abc import Awaitable, Callable
from contextlib import AbstractContextManager, ExitStack
from typing import TYPE_CHECKING, Any

from jasper.active_speaker.refusals import (
    CrossoverV2Refused, REASON_INTERNAL_ERROR, REASON_REGISTRY, REASON_USER_STOPPED,
)
from jasper.active_speaker.run.capture_source import (
    CAPTURE_COMPLETE, CAPTURE_FAILED, CAPTURE_STOPPED, CaptureStopped, refusal_envelope,
)
from jasper.platform.log_event import log_event

from . import background_loop

if TYPE_CHECKING:
    from jasper.active_speaker.run.host import PreparedRun

logger = logging.getLogger(__name__)

KIND = "crossover_v2:session"  #: On the wire and in the idle hold; clients match it.
IdleHold = Callable[[str], AbstractContextManager[Any]]


def _busy(message: str) -> CrossoverV2Refused:
    return CrossoverV2Refused(message, code="capture_slot_busy")


def _invitation(run: PreparedRun) -> dict[str, Any]:
    return {"status": "awaiting_join", "kind": KIND, "session_id": run.session_id,
            "url": "/sound/speaker/crossover/", "first_prompt": run.first.prompt,
            "join": run.position_gate.invitation(run.first), "run": run.position_gate.published().get("run"),
            "index": 1, "attempt": 1}


class RunSlot:
    """At most one pending run, which holds no resources, and one active run, which owns the
    hardware until its cleanup ends. Staging never displaces either."""

    def __init__(self) -> None:
        # ORDERING: never hold this lock across background_loop.run_async/ensure_loop. Loop work
        # takes this lock too, so the bridge would stall behind the holder.
        self._lock = threading.Lock()
        self._join_lock = threading.Lock()  # Serializes HTTP joins without holding the loop-shared lock.
        self._pending: PreparedRun | None = None
        self._active: PreparedRun | None = None
        #: The active run's public record, or the last ended run's; empty for none.
        self._record: dict[str, Any] = {}

    def active_run(self) -> PreparedRun | None:
        with self._lock:
            return self._active

    def stage(self, run: PreparedRun) -> dict[str, Any]:
        with self._lock:
            if self._pending is not None:
                raise _busy("A prepared capture is already waiting for placement")
            self._pending = run
            if self._active is None:
                self._record = {}
        return _invitation(run)

    def snapshot(self) -> dict[str, Any] | None:
        """What the pages read: the active run, else the pending run, else the last ended run."""
        with self._lock:
            active, pending, record = self._active, self._pending, dict(self._record)
        if active is None:
            return _invitation(pending) if pending is not None else record or None
        published = active.position_gate.published()
        if published.get("run"):
            record["run"] = published["run"]
        for key in ("pending", "current"):
            if published.get(key):
                record[f"position_{key}"] = published[key]
        return record

    def stop(self, reason: str = REASON_USER_STOPPED) -> dict[str, Any]:
        """Signal the active run, else drop the pending one.

        The record stays ``stopping`` until the run's worker, player and rollback have drained,
        which keeps a second run out during cleanup.
        """
        with self._lock:
            if self._active is None and self._pending is not None:
                self._pending = None
                self._record = {"status": CAPTURE_STOPPED, "kind": KIND, "code": reason}
            elif self._active is None or self._record["status"] == "stopping":
                # A click can cross the run's own end, or another tab's Stop.
                raise ValueError("This measurement already stopped — nothing more to do here.")
            else:
                # Under the lock, so no tab sees ``stopping`` before the run is signaled.
                self._active.signals.request_stop(reason)
                self._record = {**self._record, "status": "stopping"}
            return dict(self._record)

    def forget(self) -> None:
        """Start over: stop a live run, and drop an ended run's record."""
        with contextlib.suppress(ValueError):
            self.stop()
        with self._lock:
            if self._active is None:
                self._record = {}

    def place(self, index: int, attempt: int, run_id: str | None, *, idle_hold: IdleHold) -> dict[str, Any]:
        """The microphone is in place: start the pending run, or release the active run's hold."""
        with self._join_lock:
            joined = self._join(index, attempt, run_id, idle_hold)
        if joined is not None:
            return {"ok": True, "capture": joined}
        with self._lock:
            if run_id is not None and run_id != self._record.get("session_id"):
                raise _busy("The named run is not current")
            run = self._active
        if run is None:
            raise _busy("no remote measurement is waiting for the microphone right now")
        return {"ok": True, "released": run.position_gate.release(index, attempt)}

    def _join(self, index: int, attempt: int, run_id: str | None, idle_hold: IdleHold) -> dict[str, Any] | None:
        first = (index, attempt) == (1, 1)
        with self._lock:
            run, active, record = self._pending, self._active, self._record
            if ("join_accepted" in record and first and run_id in (None, record["session_id"])
                    and (run is None or active is not None)):
                position = active.position_gate.published() if active else {}
                pose = position.get("pending") or position.get("current")
                if pose is None or (pose["index"], pose["attempt"]) == (1, 1):
                    return dict(record["join_accepted"])
            if run is None or active is not None:
                return None
            if run_id not in (None, run.session_id):
                raise _busy("The named run is not pending")
            if not first:
                raise _busy("The first placement must name index 1 and attempt 1")
            # One step, so a status read never sees neither run.
            self._pending, self._active = None, run
            self._record = {"status": "starting", "kind": KIND, "session_id": run.session_id}
        return self._start(run, idle_hold)

    def _start(self, run: PreparedRun, idle_hold: IdleHold) -> dict[str, Any]:
        """Open the run and give it to the background loop.

        The idle hold is taken on the request thread before the loop owns the run and released
        when the run ends: the socket-activated process exits after about 600 s with nothing
        inbound, and a run outlives its request.
        """
        held = ExitStack()
        try:
            run.position_gate.join(run.first)
            walk = run.open()
            held.enter_context(idle_hold(f"capture:{KIND}"))
            with self._lock:
                # A Stop that crossed the opening is kept.
                status = "awaiting_capture" if self._record["status"] == "starting" else "stopping"
                self._record = {**self._record, "status": status, "join_accepted": {"status": status}}
            asyncio.run_coroutine_threadsafe(self._work(run, walk, held), background_loop.ensure_loop())
            return {"status": status}
        except Exception as exc:  # publish the admission fault, then propagate
            held.close()
            envelope = refusal_envelope(exc)
            if not envelope["code"]:
                envelope = refusal_envelope(code=REASON_INTERNAL_ERROR)
            run.position_gate.abandon_hold()
            run.position_gate.publish({"status": CAPTURE_FAILED, "fault": envelope["code"],
                                       "next_action": envelope["next_action"]})
            self._end(run, CAPTURE_FAILED, run=None, **envelope)
            raise

    async def _work(self, run: PreparedRun, walk: Callable[[], Awaitable[None]], held: ExitStack) -> None:
        with held:
            try:
                await walk()
                if run.signals.stop.is_set():
                    raise CaptureStopped("capture stopped")
                self._end(run, CAPTURE_COMPLETE)
            except (asyncio.CancelledError, CaptureStopped):
                self._end(run, CAPTURE_STOPPED, error="Measurement stopped safely.")
                log_event(logger, "correction.capture_stopped", kind=KIND)
            except Exception as exc:  # noqa: BLE001 — surface loudly; never crash the loop
                code = getattr(exc, "code", None)
                refused = code in REASON_REGISTRY and code != REASON_INTERNAL_ERROR
                log_event(
                    logger, "correction.capture_failed", level=logging.WARNING, exc_info=not refused,
                    kind=KIND, reason=type(exc).__name__, **({"code": code} if refused else {}),
                )
                self._end(run, CAPTURE_FAILED, **refusal_envelope(exc))

    def _end(self, ended: PreparedRun, status: str, **fields: Any) -> None:
        with self._lock:
            self._active = None
            self._record = {
                "session_id": ended.session_id, "status": status, "kind": KIND, **fields,
                "run": ended.position_gate.published().get("run"),
                **{key: self._record[key] for key in ("join_accepted",) if key in self._record},
            }


SLOT = RunSlot()
