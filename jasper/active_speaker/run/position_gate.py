# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""One placement grant per pose batch; retakes require a new grant."""

from __future__ import annotations

import logging
import threading
import time
from copy import deepcopy
from typing import Any, Callable

from jasper.active_speaker.plan.movers import MOVER_HUMAN
from jasper.active_speaker.plan.programs import POSE_KIND_BEARING
from jasper.active_speaker.refusals import (
    REASON_POSITION_HOLD_EXPIRED, REASON_SESSION_CEILING_EXPIRED, CrossoverV2Refused,
)
from jasper.active_speaker.run.capture_source import CaptureBeginDeferred, CaptureBeginRefused
from jasper.active_speaker.run.walk import Placement, elevation_clause
from jasper.active_speaker.run.words import pose_name
from jasper.platform.log_event import log_event

logger = logging.getLogger(__name__)

# Per-hold limit; the session volume owner enforces the whole-operation limit.
REMOTE_POSITION_HOLD_BUDGET_S = 600.0

#: Seconds between a held begin's retries of the gate.
POSITION_HOLD_POLL_S = 1.5
POSITION_HOLD_CODE = "awaiting_position"
POSITION_HOLD_EXPIRED_CODE = REASON_POSITION_HOLD_EXPIRED
SESSION_CEILING_EXPIRED_CODE = REASON_SESSION_CEILING_EXPIRED
POSITION_READY_ENDPOINT = "/sound/speaker/crossover/v2/position-ready"
RETAKE_ENDPOINT = "/sound/speaker/crossover/v2/retake"
COMPLETE_ENDPOINT = "/sound/speaker/crossover/v2/complete"


def _granted(index: int, attempt: int, entry: Placement) -> dict[str, Any]:
    """The entry a grant is about to record: the only fact that moves while a pose
    batch's configs 2..N play under the first config's release."""
    return {
        "index": index, "attempt": attempt, "prompt": entry.prompt,
        "batch": {"start": entry.batch_start, "size": entry.batch_size, "ordinal": entry.ordinal},
    }


def retake_action() -> dict[str, Any]:
    return {"id": "retake", "label": "Redo this pose", "endpoint": RETAKE_ENDPOINT, "body": {}}


class PositionGate:
    """Thread-safe capture admission shared by human and external movers.

    Reposted begins are idempotent. A placement grant carries only to the next
    capture and attempt within the same declared pose batch. A skipped index,
    repeated index, changed pose or abandoned hold needs a fresh grant.

    A hold's ``attempt`` is the caller's grant sequence, not a take count:
    ``run.runner`` passes the index plus its count of re-grants, and logs name
    it ``grant``. The take's attempt is the run progress's ``attempt``.
    """
    def __init__(self, *, mover: str = MOVER_HUMAN, clock: Callable[[], float] | None = None) -> None:
        self._mover = mover
        self._lock = threading.Lock()
        self._clock = clock or time.monotonic
        self._pending: dict[str, Any] | None = None
        self._current: dict[str, Any] | None = None
        self._released: set[tuple[int, int]] = set()
        self._last_release: dict[str, Any] | None = None
        self._opened_at: float | None = None
        self._progress: dict[str, Any] | None = None
        self._faults: list[str] = []
        self._session_ceiling_expired = False
        self._last: tuple[int, int, tuple[int, int, int, int]] | None = None

    def gate(self, index: int, attempt: int, entry: Placement) -> None:
        target, vertical = entry.pose.azimuth_deg, entry.pose.elevation_deg
        rise = f", {elevation_clause(vertical)}" if vertical else ""
        key = (index, attempt)
        batch = (entry.batch_start, entry.batch_size, target, vertical)
        now = self._clock()
        with self._lock:
            if key in self._released:
                if self._pending is None:
                    self._current = _granted(index, attempt, entry)
                return
            opened = self._opened_at
            waited = 0.0 if opened is None else now - opened
            if waited > REMOTE_POSITION_HOLD_BUDGET_S or self._session_ceiling_expired:
                expired_hold = waited > REMOTE_POSITION_HOLD_BUDGET_S
                self._pending = None
                self._current = None
                self._opened_at = None
                self._last = None
                log_event(
                    logger,
                    "correction.crossover_v2_position_hold_expired" if expired_hold
                    else "correction.crossover_v2_session_ceiling_expired",
                    level=logging.WARNING, index=index, grant=attempt,
                    degrees=target, waited_s=round(waited, 1),
                )
                raise CaptureBeginRefused(
                    POSITION_HOLD_EXPIRED_CODE if expired_hold else SESSION_CEILING_EXPIRED_CODE,
                    "Nothing reported the microphone in place, so the measurement stopped waiting."
                    if expired_hold else
                    "The measurement ran out of time before the microphone reached every position.",
                )
            if self._last == (index - 1, attempt - 1, batch) and self._pending is None:
                self._released.add(key)
                self._last = (index, attempt, batch)
                self._current = _granted(index, attempt, entry)
                return
            if self._pending is None:
                self._opened_at = now
                self._current = None
                self._pending = self._payload(index, attempt, entry)
                self._last = (index, attempt, batch)
                log_event(
                    logger, "correction.crossover_v2_position_pending",
                    index=index, grant=attempt, degrees=target, vertical_deg=vertical, role=entry.role,
                )
        raise CaptureBeginDeferred(
            POSITION_HOLD_CODE, f"Waiting for the microphone to reach {target:+d}°{rise}.",
        )

    def _payload(self, index: int, attempt: int, entry: Placement) -> dict[str, Any]:
        target, vertical = entry.pose.azimuth_deg, entry.pose.elevation_deg
        rise = f", {elevation_clause(vertical)}" if vertical else ""
        return {
            "index": index, "attempt": attempt, "degrees": target, "vertical_deg": vertical,
            "role": entry.role, "prompt": entry.prompt,
            "mover": self._mover,
            "actions": [
                {"id": "position_ready",
                 "label": (f"Microphone is {pose_name({'kind': entry.pose.kind})}" if entry.pose.kind != POSE_KIND_BEARING
                           else ("Microphone is on the design axis (0°)" if target == 0
                                 else f"Microphone is at {target:+d}°")) + rise,
                 "endpoint": POSITION_READY_ENDPOINT,
                 "body": {"index": index, "attempt": attempt, "degrees": target,
                          "vertical_deg": vertical}},
                retake_action(),
                {"id": "done", "label": "Done", "endpoint": COMPLETE_ENDPOINT, "body": {}},
            ] if self._mover == MOVER_HUMAN else [],
        }

    def invitation(self, entry: Placement) -> dict[str, Any]:
        pending = self._payload(1, 1, entry)
        pending["actions"] = pending["actions"][:1]
        return pending

    def join(self, entry: Placement) -> dict[str, Any]:
        """The first placement starts the hold clock (ADR-0305)."""
        with self._lock:
            joined = (1, 1) in self._released
        if not joined:
            try:
                self.gate(1, 1, entry)
            except CaptureBeginDeferred:
                pass
        return self.release(1, 1)

    def publish(self, progress: dict[str, Any]) -> None:
        with self._lock:
            fault = progress.get("fault")
            if fault and fault not in self._faults:
                self._faults.append(str(fault))
            self._progress = deepcopy({**progress, "faults": self._faults})

    def published(self) -> dict[str, dict[str, Any] | None]:
        """The hold awaiting a release and the entry a grant is executing, read under
        one acquisition: read apart, a runner re-entering its grant between them pairs
        a stale hold with a fresh executing entry."""
        with self._lock:
            result = {"pending": deepcopy(self._pending), "current": deepcopy(self._current)}
            if self._progress is not None:
                result["run"] = deepcopy(self._progress)
            return result

    def note_session_ceiling_expired(self) -> None:
        """Latch the session volume owner's ceiling finding, including after drain."""
        with self._lock:
            self._session_ceiling_expired = True

    def abandon_hold(self) -> None:
        """Clear the placement grant when recovery interrupts the capture sequence."""
        with self._lock:
            abandoned = self._pending
            self._pending = None
            self._current = None
            self._opened_at = None
            self._last = None
            self._released.clear()
            self._last_release = None
        if abandoned:
            log_event(
                logger, "correction.crossover_v2_position_hold_abandoned",
                index=int(abandoned["index"]), grant=int(abandoned["attempt"]),
                degrees=int(abandoned["degrees"]),
            )

    def release(self, index: int | None = None, attempt: int | None = None) -> dict[str, Any]:
        """Replay the current grant; refuse stale or mismatched placement actions."""
        with self._lock:
            pending = self._pending
            prior = self._last_release
            if pending is None and prior and (index, attempt) == (prior["index"], prior["attempt"]):
                current = self._current
                if current is None or (index, attempt) == (current["index"], current["attempt"]):
                    return deepcopy(prior)
            if pending is None or (index, attempt) != (pending["index"], pending["attempt"]):
                raise CrossoverV2Refused("No matching capture is waiting for placement", code="capture_slot_busy")
            wanted, wanted_attempt = pending["index"], pending["attempt"]
            self._released.add((wanted, wanted_attempt))
            released = deepcopy(pending)
            self._last_release = pending
            self._pending = None
            self._opened_at = None
        log_event(
            logger, "correction.crossover_v2_position_released",
            index=wanted, grant=wanted_attempt, degrees=int(released["degrees"]),
        )
        return released
