# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The measurement daemon's runtime floor: its one background asyncio loop and the
sync-to-async bridge onto it, and the request-body and refusal shapes.

:mod:`jasper.web.correction_capture`, :mod:`jasper.web.correction_handlers` and
:mod:`jasper.web.correction_setup` all import this module; it imports none of them,
which keeps the four acyclic.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import threading
from collections.abc import Mapping
from http.server import BaseHTTPRequestHandler
from typing import Any

from jasper.platform.log_event import log_event

from ._common import (
    JsonBodyError,
    close_awaitable,
    read_json_object,
)


#: One logger for the wizard's four modules, so every event= line keeps the journal
#: name operators already grep.
logger = logging.getLogger("jasper.web.correction_setup")

# nginx's default client_max_body_size (1 MB) stays above this, so the app,
# not a raw 413, refuses an oversized body.
MAX_JSON_BODY_BYTES = 64 * 1024

# Exact set/readback plus the emergency set/readback each use Camilla's bounded
# reconnect contract. Keep the HTTP owner alive for the complete sequence.
CROSSOVER_VOLUME_RECOVERY_TIMEOUT_S = 45.0
RUN_ASYNC_CANCEL_DRAIN_TIMEOUT_S = CROSSOVER_VOLUME_RECOVERY_TIMEOUT_S


class BadRequest(ValueError):
    """Client supplied an invalid request body."""


def refusal_envelope(
    exc: BaseException | None = None, *, code: str | None = None, message: str | None = None,
) -> dict[str, Any]:
    from jasper.active_speaker.crossover_v2.refusal_copy import (  # lazy: numpy import cost
        CrossoverV2Refused, refusal_copy_for,
    )
    from jasper.active_speaker.program_failure import classify_program_failure  # lazy: numpy import cost

    if exc is not None:
        code = getattr(exc, "code", None) or getattr(exc, "reason", None)
        if not code:
            classified = classify_program_failure(exc)
            code = classified[0] if classified else None
        if isinstance(exc, CrossoverV2Refused) or not code:
            message = str(exc)
    copy, action = refusal_copy_for(code)
    envelope: dict[str, Any] = {
        "ok": False, "code": code, "next_action": getattr(exc, "next_action", None) or action,
        "error": message if message is not None else copy,
    }
    # A bare code cannot say WHICH door refused. Other raisers carry plain strings
    # under the same attribute name.
    issues = [dict(issue) for issue in getattr(exc, "issues", ()) if isinstance(issue, Mapping)]
    if issues:
        envelope["issues"] = issues
    return envelope


#: Set while a needed startup temporary-graph restore has not succeeded (owner: correction_setup).
graph_restore_failed = False


# Lazy, so importing this module is cheap. Every caller must reach the loop through
# `ensure_loop`: two loops means two capture owners.
# ORDERING: never enter this bridge (ensure_loop / run_async) while holding
# correction_capture._session_lock. Loop work takes that lock itself
# (`_set_capture_slot`), so holding it across the bridge stalls the loop and every
# capture-state reader with it.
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


def read_json_body(
    handler: BaseHTTPRequestHandler,
    *,
    max_bytes: int = MAX_JSON_BODY_BYTES,
) -> dict[str, Any]:
    """Parse JSON body. Empty body → {}."""
    try:
        return read_json_object(handler, max_bytes=max_bytes)
    except JsonBodyError as exc:
        if exc.code == "invalid_content_length":
            raise BadRequest("invalid Content-Length") from exc
        raise BadRequest(str(exc)) from exc


def camilla_controller() -> "Any":
    """A CamillaController against the configured host/port. Never memoized:
    concurrent requests each own their own controller."""
    from jasper.camilla.client import primary_controller
    return primary_controller()
