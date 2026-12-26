# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""systemd watchdog heartbeat with progress-sentinel guard (ADR-0487).

Pairs with `Type=notify` + `WatchdogSec=N`: the work loop calls `Heartbeat.bump()` per unit
of useful work, and a background thread notifies `WATCHDOG=1` every `interval_sec` ONLY if
the last progress is under `stale_threshold_sec` old. A wedged loop stops the pats and
`Restart=` brings the daemon back.

A wedge inside a blocking C call can hold the GIL indefinitely, so Python's own signal
handler never runs and SIGTERM does nothing; systemd's watchdog timer still recovers it.
"""
from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Callable
from typing import Optional

from jasper.platform.log_event import log_event
from jasper.platform.systemd import notify_ready, notify_stopping, notify_watchdog

logger = logging.getLogger("jasper.watchdog")


class Heartbeat:
    def __init__(
        self,
        stale_threshold_sec: float = 5.0,
        interval_sec: float = 10.0,
        *,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._stale_threshold = stale_threshold_sec
        self._interval = interval_sec
        self._monotonic = monotonic
        self._last_progress = monotonic()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        # Unset outside `Type=notify` systemd (tests, a manual run); this decides only
        # whether the heartbeat thread is worth starting.
        self._enabled = bool(os.environ.get("NOTIFY_SOCKET"))

    @property
    def enabled(self) -> bool:
        return self._enabled

    def bump(self) -> None:
        """Mark forward progress. Cheap enough for every frame."""
        self._last_progress = self._monotonic()

    def start(self) -> None:
        """Send `READY=1` and start the heartbeat thread. No-op outside systemd."""
        if not self._enabled:
            return
        notify_ready()
        self._thread = threading.Thread(
            target=self._run, name="watchdog-heartbeat", daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        """Signal STOPPING and join the heartbeat thread. Idempotent; call it in a
        `finally:` block so systemd sees the clean exit."""
        if not self._enabled:
            return
        self._stop.set()
        try:
            notify_stopping()
        except Exception:  # noqa: BLE001
            pass
        if self._thread is not None:
            self._thread.join(timeout=1.0)

    def _run(self) -> None:
        # Suppression is reported on its edges only: systemd kills the unit while it holds.
        suppressed_ticks = 0
        while not self._stop.wait(self._interval):
            since = self._monotonic() - self._last_progress
            if since < self._stale_threshold:
                if suppressed_ticks:
                    log_event(logger, "watchdog.heartbeat_resumed",
                              suppressed_ticks=suppressed_ticks)
                    suppressed_ticks = 0
                try:
                    notify_watchdog()
                except Exception:  # noqa: BLE001
                    # A transient socket error must not end the thread.
                    logger.exception("systemd WATCHDOG=1 notify failed")
            else:
                if not suppressed_ticks:
                    log_event(logger, "watchdog.heartbeat_suppressed",
                              level=logging.WARNING,
                              stalled_for_s=f"{since:.1f}")
                suppressed_ticks += 1
