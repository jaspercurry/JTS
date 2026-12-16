# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The one asyncio loop, on its own thread, that owns the ``BluetoothEngine``."""
from __future__ import annotations

import asyncio
import logging
import threading
from concurrent.futures import Future
from typing import Any

from dbus_next.errors import (  # type: ignore
    AuthError,
    DBusError,
    InvalidAddressError,
)

from jasper.platform.log_event import log_event

from .engine import BluetoothEngine

logger = logging.getLogger(__name__)


class AsyncDispatcher:
    """Runs an asyncio event loop on a dedicated thread. The HTTP
    handlers (which are sync) submit coroutines via `run()` and
    block on the result. The engine and observer live on this loop,
    so they share one bus connection and one set of signal
    subscriptions across the whole daemon.
    """

    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._engine = BluetoothEngine()
        self._thread = threading.Thread(
            target=self._run, name="bluetooth-loop", daemon=True,
        )
        self._ready = threading.Event()

    def start(self) -> None:
        if self._thread.ident is None:
            self._thread.start()
        self._ready.wait(timeout=10)
        if self._loop is None:
            raise RuntimeError("dispatcher loop failed to start")
        # Engine bootstrap on the loop, bounded to ~15 s by
        # BluetoothEngine.start(). BlueZ can outlast that while it comes up
        # (minutes, on a low-memory Pi Zero 2 W); raising here crash-loops the
        # unit into its systemd start limit and /bluetooth/ then 502s until a
        # `reset-failed`. Serve degraded instead: /state runs on its own
        # short-lived bus, and every bus-using request runs the lazy recovery
        # that reconnects the bus and retries the observer.
        #
        # Environment failures only. A rejected EXTERNAL handshake (AuthError)
        # and a malformed bus address are misconfiguration this daemon cannot
        # fix, but they are still no reason to fail the page. RuntimeError is
        # deliberately absent: on this path it means a dead loop or a bug
        # inside start(), and those must crash rather than serve degraded.
        try:
            self.run(self._engine.start())
        except (DBusError, AuthError, InvalidAddressError, OSError) as exc:
            log_event(
                logger,
                "bluetooth.engine_start_deferred",
                level=logging.WARNING,
                error_type=type(exc).__name__,
                error=str(exc),
            )

    def _run(self) -> None:
        loop = asyncio.new_event_loop()
        self._loop = loop
        asyncio.set_event_loop(loop)
        self._ready.set()
        try:
            loop.run_forever()
        finally:
            loop.close()

    def run(self, coro, *, timeout_sec: float | None = None):
        """Submit a coroutine to the loop and wait for the result.
        Used from sync HTTP handler threads."""
        if self._loop is None:
            coro.close()
            raise RuntimeError("dispatcher not started")
        try:
            fut: Future = asyncio.run_coroutine_threadsafe(coro, self._loop)
        except (RuntimeError, TypeError):
            # run_coroutine_threadsafe owns the coroutine only after a
            # successful submission. Close it when the loop rejects it.
            coro.close()
            raise
        try:
            return fut.result(timeout=timeout_sec)
        except TimeoutError:
            fut.cancel()
            raise

    def submit(self, coro):
        """Submit background work without tying it to one HTTP request."""
        if self._loop is None:
            coro.close()
            raise RuntimeError("dispatcher not started")
        try:
            return asyncio.run_coroutine_threadsafe(coro, self._loop)
        except (RuntimeError, TypeError):
            coro.close()
            raise

    def stream(self, coro_gen):
        """Submit an async generator and yield its items synchronously.
        Used for SSE endpoints — the HTTP handler thread iterates
        this and writes each item to the wire."""
        if self._loop is None:
            raise RuntimeError("dispatcher not started")
        q: "asyncio.Queue[tuple[str, Any]]" = asyncio.Queue()
        SENTINEL = ("done", None)

        async def _drive():
            try:
                async for item in coro_gen:
                    await q.put(("item", item))
            except Exception as e:  # noqa: BLE001
                await q.put(("error", e))
            finally:
                await q.put(SENTINEL)

        asyncio.run_coroutine_threadsafe(_drive(), self._loop)

        while True:
            fut: Future = asyncio.run_coroutine_threadsafe(q.get(), self._loop)
            kind, payload = fut.result()
            if kind == "item":
                yield payload
            elif kind == "error":
                raise payload  # type: ignore[misc]
            else:
                return

    @property
    def engine(self) -> BluetoothEngine:
        return self._engine

    @property
    def loop(self) -> asyncio.AbstractEventLoop | None:
        return self._loop


# Started on first use, so only /bluetooth/ waits for the BlueZ bootstrap
# (up to ~15 s); the other jasper-web pages never do.
DISPATCH: AsyncDispatcher | None = None
# Kept across a failed start, so a retry reuses its one loop thread.
_STARTING: AsyncDispatcher | None = None
_DISPATCH_LOCK = threading.Lock()


def dispatch() -> AsyncDispatcher:
    global DISPATCH, _STARTING
    with _DISPATCH_LOCK:
        if DISPATCH is None:
            if _STARTING is None:
                _STARTING = AsyncDispatcher()
            _STARTING.start()
            DISPATCH, _STARTING = _STARTING, None
        return DISPATCH
