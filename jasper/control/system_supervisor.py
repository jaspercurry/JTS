# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Userspace-liveness supervisor: reboots a box whose userspace is starved.

A PID 1 watchdog pat does not prove userspace runs (zram thrash). Probes start
``/usr/bin/true`` and read ``/proc/loadavg``; any failure counts. See ADR-0146
and ADR-0487.
"""
from __future__ import annotations

import asyncio
import json
import logging
import subprocess
import time
from pathlib import Path
from typing import Any

from jasper.platform.log_event import log_event

from jasper.platform.atomic_io import atomic_write_text, read_json_mapping
from . import reboot_record
from jasper.platform import restart_broker
from .supervisor_runtime import (
    run_supervisor_loop,
    snapshot_or_disabled,
    spawn_on_control_loop,
)

logger = logging.getLogger(__name__)

# Wall-clock time of the last supervisor-driven reboot, persisted so the 24 h
# rate limit survives the reboot it issues (CLOCK_MONOTONIC resets to ~0).
# Without it a permanent wedge reboots about every 3.5 min forever (cold start
# 120 s + 3 failures x 30 s).
DEFAULT_REBOOT_STATE_PATH = Path("/var/lib/jasper/system_supervisor_reboot.json")


class SystemSupervisor:
    """Probes userspace liveness; clean-reboots on confident wedge."""

    DEFAULT_INTERVAL_SEC = 30.0
    DEFAULT_JITTER_SEC = 3.0
    DEFAULT_PROBE_TIMEOUT_SEC = 2.0
    DEFAULT_FAILURE_THRESHOLD = 3
    DEFAULT_RATE_LIMIT_SEC = 86_400.0   # 24 hours
    DEFAULT_COLD_START_SEC = 120.0      # 2 minutes — post-boot transient

    def __init__(
        self,
        *,
        interval_sec: float = DEFAULT_INTERVAL_SEC,
        jitter_sec: float = DEFAULT_JITTER_SEC,
        probe_timeout_sec: float = DEFAULT_PROBE_TIMEOUT_SEC,
        failure_threshold: int = DEFAULT_FAILURE_THRESHOLD,
        rate_limit_sec: float = DEFAULT_RATE_LIMIT_SEC,
        cold_start_sec: float = DEFAULT_COLD_START_SEC,
        reboot_state_path: Path | str = DEFAULT_REBOOT_STATE_PATH,
    ) -> None:
        self._interval = interval_sec
        self._jitter = jitter_sec
        self._probe_timeout = probe_timeout_sec
        self._threshold = failure_threshold
        self._rate_limit = rate_limit_sec
        self._cold_start = cold_start_sec
        self._reboot_state_path = Path(reboot_state_path)
        self.consecutive_failures: int = 0
        self.last_probe_at: float | None = None
        self.last_probe_ok: bool | None = None
        self.last_failed_probe: str | None = None
        self.reboot_count: int = 0
        self.suppressed_count: int = 0
        self.last_reboot_at: float | None = _read_reboot_state(
            self._reboot_state_path,
        )
        # So the journal shows that this process came back from such a reboot and
        # the rate-limit window is armed.
        if self.last_reboot_at is not None:
            log_event(
                logger,
                "system_supervisor.reboot_state_restored",
                path=self._reboot_state_path,
                last_reboot_at=f"{self.last_reboot_at:.0f}",
                age=f"{time.time() - self.last_reboot_at:.0f}s",
            )

    # ---- main loop ----

    async def run(self) -> None:
        await run_supervisor_loop(
            tick=self._tick,
            cold_start_sec=self._cold_start,
            interval_sec=self._interval,
            jitter_sec=self._jitter,
            logger=logger,
            start_event="system_supervisor.start",
            tick_crash_event="system_supervisor.tick_crash",
            start_fields={
                "interval": f"{self._interval:.0f}s",
                "threshold": self._threshold,
                "rate_limit": f"{self._rate_limit:.0f}s",
                "cold_start": f"{self._cold_start:.0f}s",
            },
        )

    async def _tick(self) -> None:
        ok, failed_probe = await self._run_all_probes()
        self.last_probe_at = time.time()
        self.last_probe_ok = ok
        self.last_failed_probe = failed_probe
        if ok:
            if self.consecutive_failures > 0:
                log_event(
                    logger,
                    "system_supervisor.probe_recovered",
                    after_failures=self.consecutive_failures,
                )
            self.consecutive_failures = 0
            return
        self.consecutive_failures += 1
        log_event(
            logger,
            "system_supervisor.probe_fail",
            consecutive=self.consecutive_failures,
            threshold=self._threshold,
            failed_probe=failed_probe,
            level=logging.WARNING,
        )
        if self.consecutive_failures < self._threshold:
            return
        # A wedge that recurs within the window is not something a second reboot
        # will fix.
        now = self._now()
        if (
            self.last_reboot_at is not None
            and now - self.last_reboot_at < self._rate_limit
        ):
            self.suppressed_count += 1
            log_event(
                logger,
                "system_supervisor.reboot_rate_limited",
                since_last_reboot=f"{now - self.last_reboot_at:.0f}s",
                limit=f"{self._rate_limit:.0f}s",
                suppressed=self.suppressed_count,
                level=logging.WARNING,
            )
            return
        self.last_reboot_at = now
        _write_reboot_state(self._reboot_state_path, now)
        reboot_record.write(reboot_record.CAUSE_SUPERVISOR, failed_probe)
        self.reboot_count += 1
        self.consecutive_failures = 0
        log_event(
            logger,
            "system_supervisor.userspace_wedge",
            action="reboot",
            count=self.reboot_count,
            failed_probe=failed_probe,
            level=logging.ERROR,
        )
        try:
            await self.reboot_system()
        except Exception:  # noqa: BLE001
            reboot_record.clear()
            log_event(
                logger,
                "system_supervisor.reboot_failed",
                level=logging.ERROR,
                exc_info=True,
            )

    async def _run_all_probes(self) -> tuple[bool, str | None]:
        """Return on the first failed probe, preserving its reason code."""
        for name, probe in (
            ("spawn", self.probe_spawn),
            ("loadavg", self.probe_loadavg),
        ):
            try:
                ok = await probe()
            except Exception:  # noqa: BLE001
                log_event(
                    logger,
                    "system_supervisor.probe_crash",
                    probe=name,
                    level=logging.ERROR,
                    exc_info=True,
                )
                ok = False
            if not ok:
                return False, name
        return True, None

    # ---- overridable IO ----

    async def probe_spawn(self) -> bool:
        """Can another process run? On a thread, because a stalled exec blocks
        its caller past any timeout, and this loop runs every supervisor."""
        try:
            await asyncio.wait_for(
                asyncio.to_thread(
                    subprocess.run, ["/usr/bin/true"],
                    timeout=self._probe_timeout, check=True,
                ),
                timeout=self._probe_timeout,
            )
            return True
        except (OSError, subprocess.SubprocessError, asyncio.TimeoutError):
            return False

    async def probe_loadavg(self) -> bool:
        try:
            await asyncio.wait_for(
                asyncio.to_thread(_read_loadavg),
                timeout=1.0,
            )
            return True
        except (OSError, asyncio.TimeoutError):
            return False

    async def reboot_system(self) -> None:
        """Clean reboot through the restart broker. NOT `reboot-force`:
        filesystems must unmount and zram dirty pages must sync. The broker
        spawns it detached, so this returns once the reboot is queued. Raises if
        the broker refused or failed the request."""
        result = await asyncio.to_thread(
            restart_broker.manage_units,
            verb="reboot", reason="system_supervisor",
        )
        if not result.get("ok"):
            raise RuntimeError(f"restart broker refused reboot: {result}")

    # ---- accessors ----

    def _now(self) -> float:
        # Wall-clock: compared with a persisted time (DEFAULT_REBOOT_STATE_PATH).
        return time.time()

    def snapshot(self) -> dict[str, Any]:
        return {
            "enabled": True,
            "last_probe_at": self.last_probe_at,
            "last_probe_ok": self.last_probe_ok,
            "last_failed_probe": self.last_failed_probe,
            "consecutive_failures": self.consecutive_failures,
            "reboot_count": self.reboot_count,
            "last_reboot_at": self.last_reboot_at,
            "suppressed_count": self.suppressed_count,
        }


def _read_loadavg() -> str:
    """Runs on a thread so a wedged read does not block the event loop."""
    with open("/proc/loadavg") as f:
        return f.read()


def _read_reboot_state(path: Path) -> float | None:
    """The persisted wall-clock last-reboot time, or None. Fail-open: a missing
    or corrupt file must not block a needed reboot."""
    raw = read_json_mapping(path)
    if raw is None:
        return None
    value = raw.get("last_reboot_at")
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _write_reboot_state(path: Path, last_reboot_at: float) -> None:
    """Atomically persist the wall-clock last-reboot time. A write failure is
    logged and swallowed: the rate limit is then in memory only, and the reboot
    still goes ahead."""
    try:
        atomic_write_text(
            path,
            json.dumps({"last_reboot_at": last_reboot_at}, sort_keys=True) + "\n",
        )
    except OSError as e:
        log_event(
            logger,
            "system_supervisor.reboot_state_write_failed",
            path=path,
            err=repr(e),
            level=logging.WARNING,
        )


# Set by start_supervisor(). HTTP handler threads only read it.
_supervisor: SystemSupervisor | None = None


def snapshot() -> dict[str, Any]:
    """State for /state; `{"enabled": False}` until the supervisor runs."""
    return snapshot_or_disabled(
        None if _supervisor is None else _supervisor.snapshot,
    )


def start_supervisor() -> None:
    """Start the supervisor on jasper-control's shared background loop. Not
    locked: only `main()` calls it."""
    global _supervisor
    if _supervisor is not None:
        return
    _supervisor = SystemSupervisor()
    spawn_on_control_loop(
        target=_supervisor.run,
        name="system-supervisor",
        logger=logger,
        crash_event="system_supervisor.thread_crash",
    )
