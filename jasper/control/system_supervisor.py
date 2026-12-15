# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Userspace-liveness supervisor: reboots a box whose userspace is starved.

A PID 1 watchdog pat does not prove userspace runs (zram thrash). Probes are the
sshd banner and a 1 s ``/proc/loadavg`` read; any failure counts. The 24 h
reboot rate limit is a wall-clock time persisted to disk so it survives the
reboot it issues: otherwise a permanent wedge reboot-loops forever. A bad record
fails open. See ADR-0146 and ADR-0487.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path
from typing import Any

from jasper.platform.log_event import log_event

from jasper.platform.atomic_io import atomic_write_text, read_json_mapping
from jasper.platform.systemd_probe import async_unit_probe
from . import reboot_record
from jasper.platform import restart_broker
from .supervisor_runtime import (
    run_supervisor_loop,
    snapshot_or_disabled,
    spawn_on_control_loop,
)

logger = logging.getLogger(__name__)

# Wall-clock timestamp of the last supervisor-driven reboot, persisted so
# the 24-hour rate-limit survives the reboot it just issued. Without this,
# a *permanent* userspace wedge reboots ~every 3.5 min forever (cold-start
# 120 s + 3 failures × 30 s) and the household never reaches jts.local —
# the fresh post-reboot process starts with no in-memory record and
# CLOCK_MONOTONIC resets to ~0. Stored as wall-clock (time.time()), not
# monotonic, precisely because it must outlive the boot.
DEFAULT_REBOOT_STATE_PATH = Path("/var/lib/jasper/system_supervisor_reboot.json")
SSHD_PROBE_RECHECK_SEC = 3600.0
SSHD_UNIT_NAMES = ("ssh.service", "sshd.service")
SSHD_ENABLED_STATUSES = {
    "enabled", "enabled-runtime", "linked", "linked-runtime",
    "alias", "static", "indirect", "generated",
}
SSHD_SKIP_STATUSES = {"disabled", "masked", "not-found"}


class SystemSupervisor:
    """Probes userspace liveness; clean-reboots on confident wedge.

    Override `probe_sshd`, `probe_loadavg`, or
    `reboot_system` to inject test doubles. The policy in `_tick` is
    the unit under test."""

    DEFAULT_INTERVAL_SEC = 30.0
    DEFAULT_JITTER_SEC = 3.0
    DEFAULT_PROBE_TIMEOUT_SEC = 2.0
    DEFAULT_FAILURE_THRESHOLD = 3
    DEFAULT_RATE_LIMIT_SEC = 86_400.0   # 24 hours
    DEFAULT_COLD_START_SEC = 120.0      # 2 minutes — post-boot transient

    def __init__(
        self,
        *,
        sshd_host: str = "127.0.0.1",
        sshd_port: int = 22,
        interval_sec: float = DEFAULT_INTERVAL_SEC,
        jitter_sec: float = DEFAULT_JITTER_SEC,
        probe_timeout_sec: float = DEFAULT_PROBE_TIMEOUT_SEC,
        failure_threshold: int = DEFAULT_FAILURE_THRESHOLD,
        rate_limit_sec: float = DEFAULT_RATE_LIMIT_SEC,
        cold_start_sec: float = DEFAULT_COLD_START_SEC,
        reboot_state_path: Path | str = DEFAULT_REBOOT_STATE_PATH,
    ) -> None:
        self._sshd_host = sshd_host
        self._sshd_port = sshd_port
        self._interval = interval_sec
        self._jitter = jitter_sec
        self._probe_timeout = probe_timeout_sec
        self._threshold = failure_threshold
        self._rate_limit = rate_limit_sec
        self._cold_start = cold_start_sec
        self._reboot_state_path = Path(reboot_state_path)
        # Observable state — read by snapshot() for /state.
        self.consecutive_failures: int = 0
        self.last_probe_at: float | None = None
        self.last_probe_ok: bool | None = None
        self.last_failed_probe: str | None = None
        self.reboot_count: int = 0
        self.suppressed_count: int = 0
        # Wall-clock timestamp of the last supervisor-driven reboot. The
        # rate-limit window is enforced against this. It is the same value
        # surfaced as last_reboot_at in snapshot(). Loaded from the persisted
        # state file on construction so the window survives reboots — the
        # whole point of T5.2's rate-limit hardening. Fail-open: a missing or
        # corrupt file leaves it None (a genuinely-needed reboot is never
        # blocked by a bad byte on disk).
        self.last_reboot_at: float | None = _read_reboot_state(
            self._reboot_state_path,
        )
        self._sshd_probe_cache: tuple[bool, str | None] | None = None
        self._sshd_probe_next_check_at: float = 0.0
        self._sshd_probe_logged_reasons: set[str] = set()
        # One startup breadcrumb when a persisted reboot time is restored, so
        # an operator reading the journal after a supervisor-driven reboot can
        # see that this process just came back from one (and the rate-limit
        # window is armed). Mirrors the mic-mute "restored from
        # /var/lib/jasper/..." startup-log idiom. Logged at most once per
        # process, only when the file held a usable timestamp.
        if self.last_reboot_at is not None:
            # `time.time()` directly, not `self._now()`: the age here is an
            # informational wall-clock diagnostic, while `_now()` is a seam for
            # rate-limit *policy* testing — and it isn't set up yet on a test
            # double at construction time. Same wall-clock source either way.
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
        # Rate-limit: at most one supervisor-driven reboot per window.
        # 24 h is the default — a wedge that recurs within a day is
        # not something a second reboot will fix; surface to the
        # operator instead. The clock is WALL-CLOCK (not monotonic) and
        # the last-reboot time is persisted to disk, so this window
        # holds across the reboot it just issued — otherwise a permanent
        # wedge would reboot-loop forever past the bare cold-start delay.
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
            ("sshd", self.probe_sshd),
            ("loadavg", self.probe_loadavg),
        ):
            if name == "sshd" and not await self.should_probe_sshd():
                continue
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

    async def should_probe_sshd(self) -> bool:
        """Whether the sshd banner probe applies to this install.

        A household may deliberately disable SSH after setup. That is not
        a userspace wedge, so the supervisor skips the sshd probe when
        systemd reports both common SSH unit names disabled, masked, or
        absent. The check is cached for an hour so the steady-state loop
        does not spawn systemctl every 30 seconds.
        """
        now = self._now()
        if (
            self._sshd_probe_cache is not None
            and now < self._sshd_probe_next_check_at
        ):
            enabled, _reason = self._sshd_probe_cache
            return enabled
        enabled, reason = await self._detect_sshd_probe_enabled()
        self._sshd_probe_cache = (enabled, reason)
        self._sshd_probe_next_check_at = now + SSHD_PROBE_RECHECK_SEC
        if not enabled:
            self._log_sshd_probe_skipped(reason or "disabled")
        return enabled

    async def _detect_sshd_probe_enabled(self) -> tuple[bool, str | None]:
        statuses: dict[str, str] = {}
        for unit in SSHD_UNIT_NAMES:
            status = await self._systemctl_is_enabled(unit)
            statuses[unit] = status
            if status in SSHD_ENABLED_STATUSES:
                return True, None
        if statuses and all(
            status in SSHD_SKIP_STATUSES for status in statuses.values()
        ):
            reason = ",".join(
                f"{unit}:{status}" for unit, status in statuses.items()
            )
            return False, reason
        return True, None

    async def _systemctl_is_enabled(self, unit: str) -> str:
        result = await async_unit_probe("is-enabled", unit, timeout=self._probe_timeout)
        if result is None:
            return "unknown"
        text = (result.stdout or result.stderr).strip()
        if not text:
            return "unknown"
        status = text.splitlines()[0].strip()
        lowered = status.lower()
        if "no such file" in lowered or "not found" in lowered:
            return "not-found"
        return status

    def _log_sshd_probe_skipped(self, reason: str) -> None:
        if reason in self._sshd_probe_logged_reasons:
            return
        self._sshd_probe_logged_reasons.add(reason)
        log_event(
            logger,
            "system_supervisor.sshd_probe_skipped",
            reason=reason,
        )

    async def probe_sshd(self) -> bool:
        """TCP connect to localhost sshd within timeout. We don't
        complete the SSH handshake — that requires a key + would
        leave a lingering audit trail. Just "can sshd accept the
        TCP connection" and write its banner."""
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(self._sshd_host, self._sshd_port),
                timeout=self._probe_timeout,
            )
        except (OSError, asyncio.TimeoutError):
            return False
        try:
            # A wedged userspace can accept TCP in the kernel without
            # scheduling sshd to write its banner.
            data = await asyncio.wait_for(
                reader.read(64), timeout=self._probe_timeout,
            )
            return data.startswith(b"SSH-")
        except (OSError, asyncio.TimeoutError):
            return False
        finally:
            try:
                writer.close()
                await asyncio.wait_for(writer.wait_closed(), timeout=1.0)
            except (OSError, asyncio.TimeoutError):
                pass

    async def probe_loadavg(self) -> bool:
        """Bound /proc/loadavg reads to catch kernel I/O stalls from zram thrash."""
        try:
            await asyncio.wait_for(
                asyncio.to_thread(_read_loadavg),
                timeout=1.0,
            )
            return True
        except (OSError, asyncio.TimeoutError):
            return False

    async def reboot_system(self) -> None:
        """Clean reboot through the restart broker — the one audited
        systemctl door, shared with the /system buttons. NOT `reboot-force`:
        we want filesystems unmounted and zram dirty pages synced. The broker
        spawns it detached, so this returns once the reboot is queued.

        Raises if the broker refused or failed the request, so a wedged box
        that cannot reboot surfaces via ``system_supervisor.reboot_failed``
        instead of the caller assuming the reboot happened."""
        result = await asyncio.to_thread(
            restart_broker.manage_units,
            verb="reboot", reason="system_supervisor",
        )
        if not result.get("ok"):
            raise RuntimeError(f"restart broker refused reboot: {result}")

    # ---- accessors ----

    def _now(self) -> float:
        # Seam for rate-limit testing — overridden in tests. Wall-clock,
        # not monotonic: the rate-limit window is enforced against a
        # persisted last-reboot time that must survive reboots, and
        # CLOCK_MONOTONIC resets to ~0 on every boot.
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
    """Synchronous /proc/loadavg read — runs on a thread so a wedge
    of the read doesn't block the event loop."""
    with open("/proc/loadavg") as f:
        return f.read()


def _read_reboot_state(path: Path) -> float | None:
    """Return the persisted wall-clock last-reboot time, or None.

    Fail-open by design: a missing, unreadable, corrupt, or malformed
    file resolves to None so a genuinely-needed reboot is never blocked
    by one bad byte on disk."""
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
    """Atomically persist the wall-clock last-reboot time.

    Uses the canonical `jasper.platform.atomic_io.atomic_write_text` (tempfile in
    the same directory + os.replace, mode applied before the rename) so
    a power-yank mid-write can never publish a torn file. A write
    failure is logged and swallowed — losing the persisted timestamp
    degrades to today's in-memory-only behaviour rather than blocking
    the reboot we're about to issue."""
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


# Module-level supervisor instance, set by start_supervisor().
# snapshot() reads it; the HTTP handler thread is read-only wrt the
# instance and Python attribute reads are atomic at the snapshot dict's
# resolution.
_supervisor: SystemSupervisor | None = None


def snapshot() -> dict[str, Any]:
    """Read-only state for /state. Returns `{"enabled": False}` until
    the supervisor is running."""
    return snapshot_or_disabled(
        None if _supervisor is None else _supervisor.snapshot,
    )


def start_supervisor() -> None:
    """Start the supervisor on jasper-control's shared background loop.
    Idempotent under sequential calls — the sole caller is
    `jasper-control`'s single-threaded `main()`."""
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
