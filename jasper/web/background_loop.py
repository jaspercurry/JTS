# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The one background asyncio loop of a web process, and the bridge onto it from a
request thread."""
from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import threading

from jasper.platform.log_event import log_event

from ._common import close_awaitable


logger = logging.getLogger(__name__)

# Exact set/readback plus the emergency set/readback each use Camilla's bounded
# reconnect contract. Keep the HTTP owner alive for the complete sequence.
RUN_ASYNC_CANCEL_DRAIN_TIMEOUT_S = 45.0


# Lazy, so importing this module is cheap. Every caller must reach the loop through
# `ensure_loop`: two loops means two capture owners.
# ORDERING: never enter this bridge (ensure_loop / run_async) while holding
# correction_capture._session_lock. Loop work takes that lock itself, so holding it across the
# bridge stalls the loop and every reader of the slot with it.
_loop_lock = threading.Lock()
_loop: asyncio.AbstractEventLoop | None = None
_loop_thread: threading.Thread | None = None
# Set by the loop thread as run_forever()'s first callback. Thread liveness, not
# `_loop.is_running()`, decides re-creation: is_running() reads False between
# Thread.start() and run_forever(), so a second caller would build a second loop.
_loop_running = threading.Event()


def _run_loop(loop: asyncio.AbstractEventLoop, running: threading.Event) -> None:
    loop.call_soon(running.set)
    loop.run_forever()


def ensure_loop() -> asyncio.AbstractEventLoop:
    """Start (or reuse) the one background asyncio loop, returned already running."""
    global _loop, _loop_thread
    with _loop_lock:
        if _loop is None or _loop_thread is None or not _loop_thread.is_alive():
            _loop_running.clear()
            _loop = asyncio.new_event_loop()
            _loop_thread = threading.Thread(
                target=_run_loop,
                args=(_loop, _loop_running),
                name="jasper-correction-loop",
                daemon=True,
            )
            _loop_thread.start()
        loop = _loop
    # Outside the lock: a caller that arrives during startup waits for the one loop.
    _loop_running.wait()
    return loop


def run_async(coro, *, timeout: float | None = 60.0):
    """Run a coroutine on the background loop and return its result. The 60 s default
    covers sweep playback (10 s) + setup margin."""
    drained = threading.Event()
    # Never released: _tracked takes it to run coro, and a timed-out caller
    # takes it to abandon coro unstarted. The first to take it decides.
    start_token = threading.Lock()

    async def _tracked():
        if not start_token.acquire(blocking=False):
            return None
        try:
            return await coro
        finally:
            drained.set()

    fut = asyncio.run_coroutine_threadsafe(_tracked(), ensure_loop())
    try:
        return fut.result(timeout=timeout)
    except concurrent.futures.TimeoutError:
        # Cancel the loop task so delayed measurement audio cannot start after the
        # caller has reported failure. Owning coroutines keep their bounded/shielded
        # rollback in ``finally`` blocks.
        fut.cancel()
        if start_token.acquire(blocking=False):
            # coro never ran a statement, so no graph, volume or claim changed:
            # there is nothing to drain.
            close_awaitable(coro)
            raise
        if not drained.wait(RUN_ASYNC_CANCEL_DRAIN_TIMEOUT_S):
            log_event(
                logger,
                "correction.async_cancel_drain_timeout",
                level=logging.CRITICAL,
                timeout_s=RUN_ASYNC_CANCEL_DRAIN_TIMEOUT_S,
            )
            # A terminal response must never release measurement ownership while its
            # graph/volume finalizer can still mutate the speaker, so keep waiting:
            # the threshold above is an alarm, not permission to abandon cleanup.
            drained.wait()
        raise
