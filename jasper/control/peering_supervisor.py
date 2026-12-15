# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Multi-device peering daemon lifecycle inside jasper-control."""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import logging
import threading

from jasper.platform.log_event import log_event
from .supervisor_runtime import (
    run_supervisor_loop,
    signal_on_control_loop,
    spawn_on_control_loop,
)

logger = logging.getLogger("jasper.control")

# The peering daemon needs an asyncio loop; jasper-control is stdlib threaded
# HTTP. It runs as one coroutine on the shared control loop that also hosts
# the supervisors (jasper/control/supervisor_runtime.py).
_peering_lock = threading.Lock()
_peering_task: concurrent.futures.Future[None] | None = None
_peering_shutdown: asyncio.Event | None = None

# R18 (#4416): a failed daemon.start() (e.g. the multicast bind OSError
# #4391 now raises instead of swallowing) retries on this cadence via the
# shared run_supervisor_loop, rather than leaving peering dead until
# jasper-control restarts. PeeringDaemon.start() no-ops once running, so the
# tick stops mattering the moment it succeeds.
_PEERING_RETRY_INTERVAL_SEC = 30.0
_PEERING_RETRY_JITTER_SEC = 3.0


async def _run_peering(shutdown: asyncio.Event) -> None:
    """Own the peering daemon until `shutdown` is set by stop_peering_daemon."""
    global _peering_task
    from ..peering.config import load_config  # lazy: import cost off the startup path; test patch boundary (tests/test_control_server.py)
    from ..peering.daemon import PeeringDaemon  # lazy: import cost off the startup path; test patch boundary (tests/test_control_server.py)

    daemon = PeeringDaemon(load_config())
    started = False

    async def _tick() -> None:
        nonlocal started
        if started:
            return
        await daemon.start()
        started = True

    supervisor = asyncio.ensure_future(run_supervisor_loop(
        tick=_tick,
        cold_start_sec=0.0,
        interval_sec=_PEERING_RETRY_INTERVAL_SEC,
        jitter_sec=_PEERING_RETRY_JITTER_SEC,
        logger=logger,
        start_event="peering_supervisor.start",
        tick_crash_event="peering_supervisor.tick_crash",
        start_fields={},
    ))
    try:
        await shutdown.wait()
    finally:
        supervisor.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await supervisor
        try:
            await daemon.stop()
        except Exception:  # noqa: BLE001
            logger.exception("peering daemon stop failed")
        with _peering_lock:
            _peering_task = None


def start_peering_daemon_if_enabled() -> None:
    """Start the peering daemon coroutine. Idempotent.

    PeeringDaemon.start() owns the enabled check: it reads
    /var/lib/jasper/peering.env and opens no socket and installs no mDNS
    advert when peering is off.
    """
    global _peering_task, _peering_shutdown
    with _peering_lock:
        if _peering_task is not None:
            return
        shutdown = asyncio.Event()
        _peering_shutdown = shutdown
        _peering_task = spawn_on_control_loop(
            target=lambda: _run_peering(shutdown),
            name="peering-daemon",
            logger=logger,
            crash_event="peering.daemon.crash",
        )


def stop_peering_daemon(*, timeout: float = 5.0) -> None:
    """Stop the peering coroutine so daemon.stop() can unpublish mDNS.

    Joins the coroutine's own cleanup — the future resolves only after it
    has unwound — under a hard bound: a peering daemon that will not stop
    must not hold jasper-control's shutdown open.
    """
    with _peering_lock:
        future, shutdown = _peering_task, _peering_shutdown
    if future is None or shutdown is None:
        return
    signal_on_control_loop(shutdown)
    try:
        future.result(timeout)
    except concurrent.futures.TimeoutError:
        log_event(
            logger,
            "peering.daemon.stop_timeout",
            timeout=f"{timeout:.1f}",
            level=logging.WARNING,
        )
