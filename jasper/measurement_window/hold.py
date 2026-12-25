# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""jasper-control's process-scoped copy of the open measurement window.

While a hold is live, every volume level write over HTTP is refused; mute stays
open as the emergency door. It lives here, not in the volume coordinator, because
a coordinator lives for one HTTP request. One owner at a time; acquire renews.
The hold expires lazily after the TTL, so a killed holder frees the speaker.
Nothing persists: a reboot drops the hold. See ADR-0305 and ADR-0368.
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable

from jasper.platform.log_event import log_event

logger = logging.getLogger(__name__)

__all__ = [
    "MEASUREMENT_HOLD_MODES",
    "MEASUREMENT_HOLD_TTL_SEC",
    "MeasurementHold",
    "MeasurementHoldConflict",
    "MeasurementHoldRequestError",
    "acquire",
    "held",
    "read_measurement_hold",
    "record_declined_observation",
    "record_refused_write",
    "release",
    "snapshot",
]

# How long one acquire keeps the hold alive without a renewal. Mirrors
# voice_lease.MEASUREMENT_AUTOCLEAR_SEC. Must stay above
# window.MEASUREMENT_LEASE_REFRESH_SEC plus one failed renewal and its
# MEASUREMENT_LEASE_RETRY_SEC back-off; tests/test_measurement_hold.py pins it.
MEASUREMENT_HOLD_TTL_SEC = 120.0

# The isolation modes this registrar honours.
MEASUREMENT_HOLD_MODES = frozenset({"gate"})


class MeasurementHoldConflict(RuntimeError):
    """Another owner holds the live hold; ``owner`` names it for the 409."""

    def __init__(self, owner: str) -> None:
        super().__init__(
            f"a measurement is already in progress (owner={owner})"
        )
        self.owner = owner


class MeasurementHoldRequestError(ValueError):
    """A nameless owner, or an isolation mode this registrar does not honour. The
    HTTP layer maps this to 400 and :class:`MeasurementHoldConflict` to 409.
    """


class MeasurementHold:
    """The process-scoped registrar.

    Guarded by a lock because jasper-control serves requests on a
    ``ThreadingHTTPServer`` worker pool: acquire/release and the ``/state``
    read genuinely race.
    """

    def __init__(
        self,
        *,
        ttl_s: float = MEASUREMENT_HOLD_TTL_SEC,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ttl_s = float(ttl_s)
        self._clock = clock
        self._lock = threading.Lock()
        self._owner: str | None = None
        self._mode: str | None = None
        self._acquired_at: float = 0.0
        self._expires_at: float = 0.0
        # Declined source-observed volume writes against the CURRENT hold.
        self._declines: int = 0
        # Refused AUTHORITATIVE fader writes against the CURRENT hold.
        self._refusals: int = 0

    def _clear_locked(self) -> None:
        """Caller holds the lock."""
        self._owner = None
        self._mode = None
        self._acquired_at = 0.0
        self._expires_at = 0.0
        self._declines = 0
        self._refusals = 0

    def _expire_locked(self, now: float) -> None:
        """Caller holds the lock.

        No reaper thread, no timer, no file: every read runs this first, so a
        holder that died without releasing stops blocking the speaker the moment
        anybody looks.
        """
        if self._owner is None or now < self._expires_at:
            return
        expired_owner = self._owner
        expired_mode = self._mode
        held_for = now - self._acquired_at
        declines = self._declines
        refusals = self._refusals
        self._clear_locked()
        log_event(
            logger,
            "measurement.hold_expired",
            declined_observations=declines,
            refused_writes=refusals,
            owner=expired_owner,
            mode=expired_mode,
            held_for_s=f"{held_for:.1f}",
            ttl_s=f"{self._ttl_s:.1f}",
            level=logging.WARNING,
        )

    def _snapshot_locked(self, now: float) -> dict[str, Any]:
        if self._owner is None:
            return {
                "active": False,
                "owner": None,
                "mode": None,
                "expires_in_s": None,
                "held_for_s": None,
            }
        return {
            "active": True,
            "owner": self._owner,
            "mode": self._mode,
            "expires_in_s": round(max(0.0, self._expires_at - now), 1),
            # `expires_in_s` resets on every renewal, so only this one can answer
            # "has a hold been held far past any plausible window?", which
            # jasper-doctor's check_measurement_hold asks.
            "held_for_s": round(max(0.0, now - self._acquired_at), 1),
        }

    def acquire(self, owner: str, mode: str = "gate") -> dict[str, Any]:
        """Take the hold, or renew it when ``owner`` already holds it."""
        owner = str(owner).strip()
        if not owner:
            raise MeasurementHoldRequestError("owner must be a non-empty string")
        mode = str(mode).strip()
        if mode not in MEASUREMENT_HOLD_MODES:
            raise MeasurementHoldRequestError(
                f"mode must be one of {sorted(MEASUREMENT_HOLD_MODES)}, "
                f"got {mode!r}"
            )
        with self._lock:
            now = self._clock()
            self._expire_locked(now)
            if self._owner is not None and self._owner != owner:
                raise MeasurementHoldConflict(self._owner)
            renewed = self._owner == owner
            if not renewed:
                self._acquired_at = now
                # The counters are already zero here (`_clear_locked`), and a
                # RENEWAL must never reset them: the first-line-only log is per
                # hold, not per renewal.
            self._owner = owner
            self._mode = mode
            self._expires_at = now + self._ttl_s
            state = self._snapshot_locked(now)
        log_event(
            logger,
            "measurement.hold_renewed" if renewed else "measurement.hold_acquired",
            owner=owner,
            mode=mode,
            ttl_s=f"{self._ttl_s:.1f}",
            held_for_s=f"{state['held_for_s']:.1f}",
            level=logging.DEBUG if renewed else logging.INFO,
        )
        return state

    def release(self, owner: str) -> dict[str, Any]:
        """Releasing when nothing is held is a no-op success: a holder whose TTL
        already lapsed must still finish its teardown cleanly. Releasing somebody
        else's hold raises :class:`MeasurementHoldConflict`, so one measurement's
        cleanup cannot un-gate another's live capture.
        """
        owner = str(owner).strip()
        with self._lock:
            now = self._clock()
            self._expire_locked(now)
            if self._owner is None:
                return self._snapshot_locked(now)
            if self._owner != owner:
                raise MeasurementHoldConflict(self._owner)
            mode = self._mode
            held_for = now - self._acquired_at
            declines = self._declines
            refusals = self._refusals
            self._clear_locked()
            state = self._snapshot_locked(now)
        log_event(
            logger,
            "measurement.hold_released",
            owner=owner,
            mode=mode,
            held_for_s=f"{held_for:.1f}",
            # What the per-hold DEBUG demotions kept out of the journal.
            declined_observations=declines,
            refused_writes=refusals,
        )
        return state

    def owner(self) -> str | None:
        """The incumbent's name, or ``None`` when nothing is held."""
        with self._lock:
            return self._live_owner_locked()

    def _live_owner_locked(self) -> str | None:
        """Caller holds the lock."""
        self._expire_locked(self._clock())
        return self._owner

    def held(self) -> bool:
        return self.owner() is not None

    def record_declined_observation(self) -> tuple[str, bool] | None:
        """Count one declined source-observed volume write against this hold.

        Returns ``(owner, is_first)`` while a hold is live, else ``None``, in ONE
        locked read: a hold that lapsed between two reads would name a stale owner
        or mis-rank the line.

        ``is_first`` sets the log level. The declined caller is the USB volume
        bridge, which re-presents the host's slider for as long as the decline
        lasts, up to ~720 posts/hour at its 5 s ceiling
        (``volume.volume_bridge.POST_RETRY_CEILING_SEC``), so only the first is
        INFO. The release/expiry lines report the count as
        ``declined_observations``.
        """
        with self._lock:
            owner = self._live_owner_locked()
            if owner is None:
                return None
            self._declines += 1
            return owner, self._declines == 1

    def record_refused_write(self) -> tuple[str, bool, dict[str, Any]] | None:
        """Count one refused AUTHORITATIVE fader write against this hold.

        As :meth:`record_declined_observation`, on its own counter: here a UI
        slider drag and a spun HID knob are the repetition. Returns ``(owner,
        is_first, snapshot)``; the snapshot is taken in this SAME locked read, so
        a 409 body's top-level ``owner`` and its ``measurement.owner`` can never
        disagree.
        """
        with self._lock:
            now = self._clock()
            self._expire_locked(now)
            if self._owner is None:
                return None
            self._refusals += 1
            return self._owner, self._refusals == 1, self._snapshot_locked(now)

    def snapshot(self) -> dict[str, Any]:
        """The ``/state.measurement`` projection."""
        with self._lock:
            now = self._clock()
            self._expire_locked(now)
            return self._snapshot_locked(now)


# The process-scoped singleton. Module-level because jasper-control's Handler
# is instantiated per request, so cross-request state cannot live on it.
_hold = MeasurementHold()


def acquire(owner: str, mode: str = "gate") -> dict[str, Any]:
    return _hold.acquire(owner, mode)


def release(owner: str) -> dict[str, Any]:
    return _hold.release(owner)


def held() -> bool:
    return _hold.held()


def owner() -> str | None:
    return _hold.owner()


def record_declined_observation() -> tuple[str, bool] | None:
    return _hold.record_declined_observation()


def record_refused_write() -> tuple[str, bool, dict[str, Any]] | None:
    return _hold.record_refused_write()


def snapshot() -> dict[str, Any]:
    return _hold.snapshot()


def read_measurement_hold(*, timeout: float | None = None) -> dict[str, Any] | None:
    """The hold as seen from ANOTHER process, over HTTP.

    ``None`` means "jasper-control could not be asked" and is deliberately
    distinct from ``{"active": False}`` ("asked, and nothing is held"): a caller
    that must degrade conservatively needs the two apart. ``timeout`` bounds the
    round trip in seconds; ``None`` keeps the control client's default.
    """
    from jasper.platform.control_client import ControlError, get_measurement  # lazy: test patch boundary (tests/test_measurement_hold.py)

    try:
        hold = get_measurement() if timeout is None else get_measurement(timeout=timeout)
    except (ControlError, ValueError, UnicodeDecodeError):
        return None
    # Callers read the result with ``.get()``, and jasper-voice reads it at
    # startup, where an ``AttributeError`` would be permanent deafness rather
    # than one bad read.
    if not isinstance(hold, dict):
        return None
    return hold or None
