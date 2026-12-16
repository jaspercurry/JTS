# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Log a steady-state fault on its TRANSITION, not on every poll (ADR-0196).

The gate logs when the ``(key, signature)`` first appears and again only once a
reminder window has lapsed. It is thread-safe (the correction web server is a
``ThreadingHTTPServer``) and bounded (an adversarial spread of keys evicts the
stalest, never the current one).
"""
from __future__ import annotations

import threading
import time
from typing import Callable


class TransitionLog:
    """Per-key transition-or-due-reminder gate for a persistent fault."""

    def __init__(
        self,
        *,
        reminder_sec: float,
        max_keys: int = 8,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        # reminder_sec: re-state an unchanged fault once this long has passed.
        self._reminder_sec = reminder_sec
        self._max_keys = max_keys
        self._clock = clock
        self._lock = threading.Lock()
        # key -> (signature, monotonic time it was last logged), ordered
        # least-recently-logged first so eviction drops the stalest entry.
        self._state: dict[str, tuple[str, float]] = {}

    def should_log(self, key: str, signature: str) -> bool:
        """Whether this fault is a transition or a due reminder, not a repeat."""

        now = self._clock()
        with self._lock:
            previous = self._state.get(key)
            if (
                previous is not None
                and previous[0] == signature
                and now - previous[1] < self._reminder_sec
            ):
                return False
            # Re-insert rather than assign so dict order stays recency order.
            self._state.pop(key, None)
            self._state[key] = (signature, now)
            while len(self._state) > self._max_keys:
                self._state.pop(next(iter(self._state)))
            return True

    def cleared(self, key: str) -> bool:
        """Whether ``key`` just recovered from a fault that was logged."""

        with self._lock:
            return self._state.pop(key, None) is not None

    def tracked(self) -> int:
        """How many keys are currently held; never exceeds ``max_keys``."""

        with self._lock:
            return len(self._state)


