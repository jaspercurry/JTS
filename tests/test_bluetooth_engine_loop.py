# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Tests for the Bluetooth engine loop."""

from __future__ import annotations

import asyncio
import inspect
import logging
from unittest import mock

import pytest

from dbus_next.errors import AuthError

from jasper.bluetooth import engine as engine_module
from jasper.bluetooth import engine_loop
from tests._async_wait import DEFAULT_SIGNAL_TIMEOUT_S
from tests._log_events import event_fields, event_records


class _InlineLoop:
    def call_soon_threadsafe(self, callback, *args) -> None:
        callback(*args)


def test_dispatcher_submission_failure_closes_unowned_coroutine(monkeypatch):
    dispatcher = engine_loop.AsyncDispatcher.__new__(
        engine_loop.AsyncDispatcher,
    )
    dispatcher._loop = _InlineLoop()

    async def operation():
        return None

    coro = operation()
    monkeypatch.setattr(
        engine_loop.asyncio,
        "run_coroutine_threadsafe",
        mock.Mock(side_effect=RuntimeError("loop stopped")),
    )

    with pytest.raises(RuntimeError):
        dispatcher.run(coro)

    assert inspect.getcoroutinestate(coro) == inspect.CORO_CLOSED


def test_slow_bluez_boot_defers_the_engine_instead_of_failing_the_daemon(
    monkeypatch, caplog,
):
    """A bounded connect must not turn a slow BlueZ boot into a permanent 502."""

    class _HungBus:
        async def connect(self):
            await asyncio.Event().wait()

        def disconnect(self) -> None:
            pass

    class _LiveBus:
        async def connect(self):
            return self

    class _FakeObserver:
        def __init__(self) -> None:
            self.started = False

        async def start(self) -> None:
            self.started = True

    buses = [_HungBus(), _LiveBus()]
    monkeypatch.setattr(engine_module, "MessageBus", lambda *, bus_type: buses.pop(0))
    monkeypatch.setattr(engine_module, "BUS_CONNECT_TIMEOUT_SEC", 0.01)

    dispatcher = engine_loop.AsyncDispatcher()
    observer = _FakeObserver()
    setattr(dispatcher.engine, "_observer", observer)
    try:
        with caplog.at_level(logging.WARNING, logger=engine_loop.__name__):
            dispatcher.start()

        engine = dispatcher.engine
        assert engine._bus is None
        assert observer.started is False
        assert event_fields(
            caplog, "bluetooth.engine_start_deferred",
        )["error_type"] == "TimeoutError"

        dispatcher.run(engine._recover_bus_if_required())

        assert isinstance(engine._bus, _LiveBus)
        assert engine._bus_recovery_required is False
        # The live device list comes back with the bus, not at the next
        # daemon start.
        assert observer.started is True
    finally:
        loop = dispatcher._loop
        assert loop is not None
        loop.call_soon_threadsafe(loop.stop)
        dispatcher._thread.join(timeout=DEFAULT_SIGNAL_TIMEOUT_S)


@pytest.mark.parametrize(
    "start_error, deferred",
    [
        (AuthError("EXTERNAL handshake rejected"), True),
        (ConnectionRefusedError("system bus socket refused"), True),
        (RuntimeError("dispatcher not started"), False),
    ],
    ids=["auth", "refused", "bug"],
)
def test_engine_bootstrap_defers_environment_failures_and_crashes_on_bugs(
    monkeypatch, caplog, start_error, deferred,
):
    """Only an environment failure earns a degraded daemon."""

    async def _failing_start() -> None:
        raise start_error

    dispatcher = engine_loop.AsyncDispatcher()
    monkeypatch.setattr(dispatcher._engine, "start", _failing_start)
    try:
        with caplog.at_level(logging.WARNING, logger=engine_loop.__name__):
            if deferred:
                dispatcher.start()
            else:
                with pytest.raises(RuntimeError):
                    dispatcher.start()

        events = event_records(caplog, "bluetooth.engine_start_deferred")
        assert bool(events) is deferred
        if deferred:
            assert event_fields(
                caplog, "bluetooth.engine_start_deferred",
            )["error_type"] == type(start_error).__name__
    finally:
        loop = dispatcher._loop
        assert loop is not None
        loop.call_soon_threadsafe(loop.stop)
        dispatcher._thread.join(timeout=DEFAULT_SIGNAL_TIMEOUT_S)


def test_failed_dispatcher_start_keeps_one_dispatcher_and_one_loop(monkeypatch):
    made: list[engine_loop.AsyncDispatcher] = []
    real_init = engine_loop.AsyncDispatcher.__init__

    def _counting_init(self) -> None:
        real_init(self)
        made.append(self)

    async def _failing_start() -> None:
        raise RuntimeError("bluez wedged")

    monkeypatch.setattr(engine_loop.AsyncDispatcher, "__init__", _counting_init)
    monkeypatch.setattr(engine_module.BluetoothEngine, "start", lambda self: _failing_start())
    monkeypatch.setattr(engine_loop, "DISPATCH", None)
    monkeypatch.setattr(engine_loop, "_STARTING", None)
    try:
        for _ in range(3):
            with pytest.raises(RuntimeError):
                engine_loop.dispatch()

        assert len(made) == 1
        assert sum(d._thread.is_alive() for d in made) == 1
        assert engine_loop.DISPATCH is None
    finally:
        for dispatcher in made:
            loop = dispatcher._loop
            assert loop is not None
            loop.call_soon_threadsafe(loop.stop)
            dispatcher._thread.join(timeout=DEFAULT_SIGNAL_TIMEOUT_S)
