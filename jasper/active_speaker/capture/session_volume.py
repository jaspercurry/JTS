# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""One fixed measurement volume for a whole crossover session: read the household volume on open, set the measurement
volume, restore it exactly once on close or abandon. Level differences between drivers live in the program's per-segment
digital gains.

* The durable intent is written BEFORE the first volume mutation, and every set is confirmed by an independent readback.
* A hard wall-clock ceiling bounds how long a walked-away user's speaker stays at measurement volume. It counts from the
  durable ``opened_at``, never from a process restart.
* The volume is proved again before EACH stimulus (:meth:`SessionVolumePlan.hold_measurement_volume`, #2925): a writer
  that releases to the household level moves the fader under the session (ADR-0004 constraint 2).

A run's fader is the one its probe finds (ADR-0403 §4).
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import threading
import time
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Mapping, Protocol

from jasper.active_speaker.capture.fader_hold import EMERGENCY_MEASUREMENT_VOLUME_DB, hold_fader_at
from jasper.camilla.volume_latch import GetMainVolumeDb
from jasper.identity.reader import CROSSOVER_PAGE_PATH, speaker_url
from jasper.measurement_window.hold import read_measurement_hold
from jasper.platform.atomic_io import atomic_write_text
from jasper.platform.json_fields import finite_float
from jasper.platform.log_event import log_event

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1
STATE_KIND = "jts_crossover_session_volume"

# Long enough that no legitimate run is cut short, short enough to bound a walked-away user's speaker at measurement
# volume.
DEFAULT_WALL_CLOCK_CEILING_S = 1800.0

# The cap on ANY ceiling a caller sets: the outer edge of a plausible guided measurement.
MAX_WALL_CLOCK_CEILING_S = 3600.0

_DEFAULT_STATE_PATH = Path(
    "/var/lib/jasper/active_speaker_crossover_session_volume.json"
)


class SessionVolumePlanError(RuntimeError):
    """The session volume plan cannot form or resolve a safe transition."""


class SessionVolumeOpenResult(str, Enum):
    OPENED = "opened"
    # Not confirmed at the measurement volume; the plan drained to the emergency floor.
    EMERGENCY_ATTENUATED = "emergency_attenuated"
    FAILED = "failed"


class SessionVolumeRestoreResult(str, Enum):
    EXACT_RESTORED = "exact_restored"
    EMERGENCY_ATTENUATED = "emergency_attenuated"
    ALREADY_RESOLVED = "already_resolved"
    #: See :class:`RestoreOutcome`. Nothing is latched, and the intent stays open.
    DEFERRED = "deferred"
    FAILED = "failed"


class RestoreOutcome(str, Enum):
    """What a :class:`VolumeDoor`'s restore achieved."""

    LANDED = "landed"
    #: RECORDED, not written: a higher-ranked claim holds the fader, and the owner lands the level when that claim
    #: releases. Reading this as a failed write would walk the drain to its emergency rung over a good level.
    DEFERRED = "deferred"
    FAILED = "failed"


def live_measurement_session(
    *,
    state_path: Path | None = None,
    now: float | None = None,
    action: str = "staging a walk",
) -> str | None:
    """Why an operator door may not act right now, or ``None``. ``action`` closes both refusal sentences.

    Two facts, each from its own owner: whether a measurement is LIVE (jasper-control's self-expiring hold) and whether
    a previous one left the volume UNRESOLVED (this plan's statefile, which outlives every process). A **stale** active
    state is a crashed session, which the flow's own open path drains, so it does not refuse.
    """
    # The path is EXPLICIT: a ``SessionVolumePlan()`` with no ``state_path`` reads no file and would answer "idle" for
    # every speaker. Read from the module at CALL time, so a repointed path is seen here.
    plan = SessionVolumePlan(
        state_path=(
            DEFAULT_SESSION_VOLUME_STATE_PATH if state_path is None else state_path
        )
    )
    # Unresolved first: the more actionable of the two sentences.
    if plan.unresolved_volume_safety is not None:
        return (
            "a previous measurement left the speaker's measurement volume "
            f"unresolved; recover it at {speaker_url(CROSSOVER_PAGE_PATH)} "
            f"before {action}"
        )
    if not _a_measurement_is_live(plan=plan, now=now):
        return None
    return (
        "a measurement session is already running (the speaker is held at its "
        f"measurement volume); finish or stop it before {action}"
    )


def _a_measurement_is_live(
    *,
    plan: "SessionVolumePlan",
    now: float | None,
) -> bool:
    """Whether a measurement holds the speaker now: jasper-control's hold, else the statefile when it cannot be
    reached.
    """
    hold = read_measurement_hold()
    if hold is not None:
        return bool(hold.get("active"))
    # Durably active and not opened by this process; the caller answered the unresolved case.
    return plan.needs_recovery and not plan.stale_active(now)


@dataclass(frozen=True)
class _State:
    status: str  # "active" | "unresolved"
    reason: str | None
    opened_at: float
    wall_clock_ceiling_s: float
    measurement_volume_db: float | None
    original_main_volume_db: float | None


def _finite_nonpositive(value: Any) -> float | None:
    number = finite_float(value)
    return number if number is not None and number <= 0.0 else None


def _malformed(reason: str) -> _State:
    return _State(
        status="unresolved",
        reason=reason,
        opened_at=0.0,
        wall_clock_ceiling_s=DEFAULT_WALL_CLOCK_CEILING_S,
        measurement_volume_db=None,
        original_main_volume_db=None,
    )


def _load_state(path: Path | None) -> _State | None:
    if path is None:
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return _malformed("session_volume_state_unreadable")
    if (
        not isinstance(raw, Mapping)
        or raw.get("kind") != STATE_KIND
        or raw.get("schema_version") != SCHEMA_VERSION
    ):
        return _malformed("session_volume_state_malformed")
    if raw.get("status") == "resolved":
        return None
    status = raw.get("status")
    if status not in {"active", "unresolved"}:
        return _malformed("session_volume_state_malformed")
    opened_at = raw.get("opened_at")
    if isinstance(opened_at, bool) or not isinstance(opened_at, (int, float)):
        return _malformed("session_volume_state_malformed")
    ceiling = raw.get("wall_clock_ceiling_s")
    if (
        isinstance(ceiling, bool)
        or not isinstance(ceiling, (int, float))
        or not math.isfinite(float(ceiling))
        or float(ceiling) <= 0.0
    ):
        ceiling = DEFAULT_WALL_CLOCK_CEILING_S
    # Hydrate the raw status: the ceiling, counted from opened_at, retires a stale session, not this load.
    return _State(
        status=str(status),
        reason=(None if raw.get("reason") is None else str(raw.get("reason"))),
        opened_at=float(opened_at),
        wall_clock_ceiling_s=float(ceiling),
        measurement_volume_db=_finite_nonpositive(raw.get("measurement_volume_db")),
        original_main_volume_db=_finite_nonpositive(
            raw.get("original_main_volume_db")
        ),
    )


class VolumeDoor(Protocol):
    """How this plan reaches the fader.

    Both verbs answer *is the fader confirmed at this level?*, not *did a write go out*: anything softer would let
    :meth:`SessionVolumePlan._drain_restore` clear its intent over a speaker still at measurement level.
    """

    async def read_household_level_db(self) -> float | None:
        """The level to come back to, read once at open before the first mutation. ``None`` when it cannot be read: the
        drain then uses the emergency floor rather than an invented level.
        """
        raise NotImplementedError

    async def establish_measurement_level_db(self, level_db: float) -> bool:
        """Put the fader on the session's measurement level; confirmed?"""
        raise NotImplementedError

    async def restore_household_level_db(self, level_db: float) -> RestoreOutcome:
        raise NotImplementedError


class SessionVolumePlan:
    """Owner of one session's fixed measurement volume and its restore latch. With no ``state_path`` it is in-memory
    only.
    """

    def __init__(
        self,
        *,
        state_path: str | Path | None = None,
        wall_clock_ceiling_s: float = DEFAULT_WALL_CLOCK_CEILING_S,
        clock: Any = time.time,
    ) -> None:
        self._state_path = Path(state_path) if state_path is not None else None
        self._wall_clock_ceiling_s = float(wall_clock_ceiling_s)
        self._clock = clock
        self._restore_lock = asyncio.Lock()
        self._state = _load_state(self._state_path)
        # True only when THIS instance opened the active volume. A crash-hydrated ``active`` state keeps its durable
        # status, but is not ready until it is recovered and reopened.
        self._opened_this_process = False

    def set_wall_clock_ceiling_s(self, ceiling_s: float) -> None:
        """Set the ceiling the NEXT :meth:`open` stamps into state, at most :data:`MAX_WALL_CLOCK_CEILING_S`. An open or
        hydrated session keeps the one it recorded.
        """
        value = float(ceiling_s)
        if not math.isfinite(value) or value <= 0.0:
            raise SessionVolumePlanError(
                f"wall-clock ceiling must be finite and positive, got {ceiling_s!r}"
            )
        self._wall_clock_ceiling_s = min(value, MAX_WALL_CLOCK_CEILING_S)


    @property
    def wall_clock_ceiling_s(self) -> float:
        return self._wall_clock_ceiling_s

    @property
    def measurement_volume_db(self) -> float | None:
        return self._state.measurement_volume_db if self._state else None

    @property
    def unresolved_volume_safety(self) -> dict[str, Any] | None:
        state = self._state
        if state is None or state.status != "unresolved":
            return None
        return {
            "status": "unresolved",
            "reason": state.reason or "session_volume_restore_unconfirmed",
            "original_main_volume_db": state.original_main_volume_db,
            "emergency_volume_db": EMERGENCY_MEASUREMENT_VOLUME_DB,
        }

    @property
    def needs_recovery(self) -> bool:
        """Whether the durable state must be drained before a new session.

        **A recovery screen must key on THIS property**, not on ``unresolved_volume_safety``: a crash-hydrated active
        state inside its ceiling has no unresolved payload, and the speaker sits at measurement volume with no owner.
        """
        state = self._state
        if state is None:
            return False
        if state.status == "unresolved":
            return True
        return not self._opened_this_process

    def stale_active(self, now: float | None = None) -> bool:
        state = self._state
        if state is None or state.status != "active":
            return False
        current = float(self._clock() if now is None else now)
        return (current - state.opened_at) > state.wall_clock_ceiling_s

    def assert_ready(self, now: float | None = None) -> None:
        """Raise unless an open, confirmed, non-stale measurement volume of this process is in force."""
        state = self._state
        if state is None:
            raise SessionVolumePlanError(
                "no measurement volume is open; open the session volume plan first"
            )
        if state.status != "active":
            raise SessionVolumePlanError(
                "the measurement volume is not confirmed safe; restore it or apply "
                "emergency attenuation before playing a program"
            )
        if not self._opened_this_process:
            raise SessionVolumePlanError(
                "a measurement volume is durably active but was not opened in this "
                "process (crash/restart); recover it and open a fresh session first"
            )
        if self.stale_active(now):
            raise SessionVolumePlanError(
                "the measurement volume session has exceeded its wall-clock "
                "ceiling; drain it before playing a program"
            )


    def _persist(self, payload: Mapping[str, Any]) -> None:
        if self._state_path is None:
            return
        atomic_write_text(
            self._state_path,
            json.dumps(
                {
                    "schema_version": SCHEMA_VERSION,
                    "kind": STATE_KIND,
                    **dict(payload),
                },
                indent=2,
                sort_keys=True,
            )
            + "\n",
            mode=0o640,
        )

    def _persist_state(self, state: _State) -> None:
        self._persist(
            {
                "status": state.status,
                "reason": state.reason,
                "opened_at": state.opened_at,
                "wall_clock_ceiling_s": state.wall_clock_ceiling_s,
                "measurement_volume_db": state.measurement_volume_db,
                "original_main_volume_db": state.original_main_volume_db,
                "emergency_volume_db": EMERGENCY_MEASUREMENT_VOLUME_DB,
            }
        )

    def _mark_unresolved(self, reason: str) -> None:
        base = self._state or _malformed(reason)
        state = _State(
            status="unresolved",
            reason=str(reason),
            opened_at=base.opened_at,
            wall_clock_ceiling_s=base.wall_clock_ceiling_s,
            measurement_volume_db=base.measurement_volume_db,
            original_main_volume_db=base.original_main_volume_db,
        )
        self._state = state
        try:
            self._persist_state(state)
        except OSError:
            # A prior active intent stays on disk, so a restart still hydrates fail-closed.
            log_event(
                logger,
                "correction.session_volume_persist_failed",
                level=logging.CRITICAL,
                reason=reason,
            )

    def _clear_resolved(self) -> None:
        """Drop the in-memory intent FIRST, then record that on disk.

        The order is load-bearing (hearing). With the persist first, an OSError after a CONFIRMED drain left the plan
        ``active``, :meth:`assert_ready` passed, and a speaker at the emergency floor went back to the declared volume:
        measured -60.0 to -12.5, **+47.5 dB**. An intent that survives on disk only makes a restart drain again, toward
        the household snapshot and never the measurement volume.
        """
        self._state = None
        self._opened_this_process = False
        try:
            self._persist({"status": "resolved"})
        except OSError:
            log_event(
                logger,
                "correction.session_volume_persist_failed",
                level=logging.CRITICAL,
                reason="session_volume_resolved_marker_unwritten",
            )


    async def open(
        self,
        measurement_volume_db: float,
        door: VolumeDoor,
    ) -> SessionVolumeOpenResult:
        """Read the household volume, then set the fixed measurement volume.

        When the volume cannot be confirmed the plan drains at once. Refuses over any state still held.
        """
        volume = _finite_nonpositive(measurement_volume_db)
        if volume is None:
            raise SessionVolumePlanError(
                "measurement volume must be finite and non-positive"
            )
        if self._state is not None:
            raise SessionVolumePlanError(
                "a prior session volume state is unresolved; recover it before "
                "opening a new measurement volume"
            )
        try:
            observed = await door.read_household_level_db()
        except (OSError, RuntimeError, TimeoutError, ValueError):
            observed = None
        original = _finite_nonpositive(observed)
        opened_at = float(self._clock())
        state = _State(
            status="active",
            reason=None,
            opened_at=opened_at,
            wall_clock_ceiling_s=self._wall_clock_ceiling_s,
            measurement_volume_db=volume,
            original_main_volume_db=original,
        )
        # Before the first mutation, so a crash or a lost setter response hydrates as a recoverable state.
        self._persist_state(state)
        self._state = state
        if await door.establish_measurement_level_db(volume):
            self._opened_this_process = True
            log_event(
                logger,
                "correction.session_volume_opened",
                measurement_volume_db=f"{volume:.2f}",
                original_main_volume_db=(
                    None if original is None else f"{original:.2f}"
                ),
                wall_clock_ceiling_s=f"{self._wall_clock_ceiling_s:.0f}",
            )
            return SessionVolumeOpenResult.OPENED
        # The live volume is unknown.
        drained = await self._drain_restore(
            door, reason="measurement_volume_set_unconfirmed",
        )
        if drained is SessionVolumeRestoreResult.EMERGENCY_ATTENUATED:
            return SessionVolumeOpenResult.EMERGENCY_ATTENUATED
        return SessionVolumeOpenResult.FAILED

    async def hold_measurement_volume(
        self,
        get_main_volume_db: GetMainVolumeDb,
        *,
        context: str = "",
    ) -> float | None:
        """Prove this session's measurement volume for ONE stimulus. It reads and never writes.

        Returns the proven fader reading, or ``None`` when this plan owns no volume to hold: whether a program may play
        is :meth:`assert_ready`'s question. Raises
        :class:`~jasper.active_speaker.capture.fader_hold.MeasurementFaderDrift` when the fader is not at the declared level.

        **Under the restore lock**, so a hold does not judge the fader while a drain moves it.
        """
        async with self._restore_lock:
            volume = self._owned_volume_db_now()
            if volume is None:
                return None
            return await hold_fader_at(
                volume, get_main_volume_db, context=context,
            )

    def _owned_volume_db_now(self) -> float | None:
        """The volume this plan may command NOW, or ``None``. The caller holds ``_restore_lock`` across the read.

        Reading ``measurement_volume_db`` directly instead is the +47.5 dB hazard of :meth:`_clear_resolved`.
        """
        try:
            self.assert_ready()
        except SessionVolumePlanError:
            return None
        state = self._state
        return None if state is None else state.measurement_volume_db

    async def _drain_restore(
        self,
        door: VolumeDoor,
        *,
        reason: str,
    ) -> SessionVolumeRestoreResult:
        """Resolve the one durable intent: the exact original if it confirms, else the emergency floor, else latch
        ``unresolved``. Close, the wall-clock ceiling and recovery all come here.

        When no rung confirms, the emergency rung's declaration is the last one made, so the floor stands as the
        household level. That is accepted: recovery is offered.
        """
        async with self._restore_lock:
            state = self._state
            if state is None:
                return SessionVolumeRestoreResult.ALREADY_RESOLVED
            candidates: list[tuple[str, float]] = []
            original = state.original_main_volume_db
            if original is not None:
                candidates.append(("exact", original))
            candidates.append(("emergency", EMERGENCY_MEASUREMENT_VOLUME_DB))
            for recovery, target in candidates:
                outcome = await door.restore_household_level_db(target)
                if outcome is RestoreOutcome.DEFERRED:
                    # STOP: walking on would declare the emergency floor as the owner's household level.
                    log_event(
                        logger,
                        "correction.session_volume_restore_deferred",
                        level=logging.INFO,
                        recovery=recovery,
                        reason=reason,
                        to_db=f"{target:.2f}",
                    )
                    return SessionVolumeRestoreResult.DEFERRED
                if outcome is not RestoreOutcome.LANDED:
                    continue
                self._clear_resolved()
                log_event(
                    logger,
                    "correction.session_volume_restored",
                    level=(logging.INFO if recovery == "exact" else logging.ERROR),
                    recovery=recovery,
                    reason=reason,
                    to_db=f"{target:.2f}",
                )
                return (
                    SessionVolumeRestoreResult.EXACT_RESTORED
                    if recovery == "exact"
                    else SessionVolumeRestoreResult.EMERGENCY_ATTENUATED
                )
            self._mark_unresolved("session_volume_restore_unconfirmed")
            log_event(
                logger,
                "correction.session_volume_restore_failed",
                level=logging.CRITICAL,
                reason=reason,
            )
            return SessionVolumeRestoreResult.FAILED

    async def close(
        self,
        door: VolumeDoor,
        *,
        reason: str = "session_closed",
    ) -> SessionVolumeRestoreResult:
        return await self._drain_restore(door, reason=reason)

    async def enforce_ceiling(
        self,
        door: VolumeDoor,
        now: float | None = None,
    ) -> SessionVolumeRestoreResult | None:
        """Drain an active session that has outlived its ceiling; ``None`` when nothing is stale."""
        if not self.stale_active(now):
            return None
        return await self._drain_restore(
            door, reason="wall_clock_ceiling_exceeded",
        )

    async def recover_unresolved(
        self,
        door: VolumeDoor,
    ) -> SessionVolumeRestoreResult:
        """Drain a latched ``unresolved`` state or an ``active`` one that nobody drains (the volume_recovery path)."""
        return await self._drain_restore(door, reason="volume_recovery")


DEFAULT_SESSION_VOLUME_STATE_PATH = _DEFAULT_STATE_PATH

_process_plan_lock = threading.Lock()
_process_plan: SessionVolumePlan | None = None


def session_volume_plan() -> SessionVolumePlan:
    """The one durable-state-backed plan of this process."""
    global _process_plan
    with _process_plan_lock:
        if _process_plan is None:
            _process_plan = SessionVolumePlan(state_path=DEFAULT_SESSION_VOLUME_STATE_PATH)
        return _process_plan
