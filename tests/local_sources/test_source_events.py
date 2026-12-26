# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import asyncio
import logging
import struct
import sys
from types import ModuleType, SimpleNamespace

import pytest


from jasper.local_sources.music_sources import Source
from jasper.local_sources import source_events
from jasper.local_sources.source_events import (
    bluetooth_volume_from_signal,
    classify_source_signal,
    inotify_changed_names,
)

from tests._async_wait import wait_signalled
from tests._log_events import event_field_maps, event_fields


def test_airplay_signal_is_only_a_wake_hint_for_relevant_properties():
    assert classify_source_signal(
        interface="org.freedesktop.DBus.Properties",
        member="PropertiesChanged",
        path="/org/mpris/MediaPlayer2",
        body=[
            "org.mpris.MediaPlayer2.Player",
            {"PlaybackStatus": object()},
            [],
        ],
    ) == (Source.AIRPLAY,)
    assert classify_source_signal(
        interface="org.freedesktop.DBus.Properties",
        member="PropertiesChanged",
        path="/org/mpris/MediaPlayer2",
        body=["org.mpris.MediaPlayer2.Player", {"Volume": object()}, []],
    ) == ()


def test_bluetooth_transport_changes_wake_bluetooth_reconcile():
    assert classify_source_signal(
        interface="org.freedesktop.DBus.Properties",
        member="PropertiesChanged",
        path="/org/bluealsa/hci0/dev_x/a2dpsnk/source",
        body=["org.bluealsa.PCM1", {"State": object()}, []],
    ) == (Source.BLUETOOTH,)
    assert classify_source_signal(
        interface="org.freedesktop.DBus.ObjectManager",
        member="InterfacesAdded",
        path="/",
        body=["/org/bluez/hci0/dev_x/fd0", {"org.bluez.MediaTransport1": {}}],
    ) == (Source.BLUETOOTH,)


_PHONE_PCM = "/org/bluealsa/hci0/dev_x/a2dpsnk/source"
_HEADSET_PCM = "/org/bluealsa/hci0/dev_x/a2dpsrc/sink"


@pytest.mark.parametrize(
    ("path", "iface", "changed", "expected"),
    [
        pytest.param(_PHONE_PCM, "org.bluealsa.PCM1", {"Volume": 0x4040},
                     (_PHONE_PCM, 64), id="stereo"),
        pytest.param(_PHONE_PCM, "org.bluealsa.PCM1", {"Volume": 0x4000},
                     (_PHONE_PCM, 64), id="mono_has_no_low_byte"),
        pytest.param(_PHONE_PCM, "org.bluealsa.PCM1", {"Volume": 0xC0C0},
                     (_PHONE_PCM, 64), id="mute_bits_are_not_level"),
        pytest.param(_PHONE_PCM, "org.bluealsa.PCM1", {"Running": True},
                     None, id="another_property"),
        pytest.param(_HEADSET_PCM, "org.bluealsa.PCM1", {"Volume": 0x4040},
                     None, id="a_headset"),
        pytest.param("/org/bluez/hci0/dev_x/fd0", "org.bluez.MediaTransport1",
                     {"Volume": 64}, None, id="the_bluez_transport"),
    ],
)
def test_a_phone_volume_comes_from_the_bluealsa_pcm(path, iface, changed, expected):
    assert bluetooth_volume_from_signal(
        interface="org.freedesktop.DBus.Properties",
        member="PropertiesChanged",
        path=path,
        body=[iface, {k: SimpleNamespace(value=v) for k, v in changed.items()}, []],
    ) == expected


@pytest.mark.parametrize(
    ("member", "interfaces"),
    [
        ("InterfacesAdded", {"org.bluealsa.PCM1": {}}),
        ("InterfacesRemoved", ["org.bluealsa.PCM1"]),
    ],
)
def test_a_new_or_gone_phone_pcm_has_no_volume(member, interfaces):
    assert bluetooth_volume_from_signal(
        interface="org.freedesktop.DBus.ObjectManager",
        member=member,
        path="/org/bluealsa",
        body=[_PHONE_PCM, interfaces],
    ) == (_PHONE_PCM, None)


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("org.mpris.MediaPlayer2.ShairportSync", (Source.AIRPLAY,)),
        ("org.bluealsa", (Source.BLUETOOTH,)),
        ("org.freedesktop.systemd1", ()),
    ],
)
def test_a_producer_losing_its_bus_name_wakes_its_source(name, expected):
    """A crashed producer emits no property change, only NameOwnerChanged."""
    assert classify_source_signal(
        interface="org.freedesktop.DBus",
        member="NameOwnerChanged",
        path="/org/freedesktop/DBus",
        body=[name, ":1.42", ""],
    ) == expected


def test_inotify_parser_handles_atomic_rename_record():
    name = b"state.env\0"
    padded = name + b"\0" * ((4 - len(name) % 4) % 4)
    record = struct.pack("iIII", 1, 0x80, 7, len(padded)) + padded
    assert inotify_changed_names(record) == ("state.env",)


async def test_spotify_adapter_retries_until_state_directory_returns(
    monkeypatch, tmp_path,
):
    attempts = 0
    recovered = asyncio.Event()
    notifications = []

    async def watch_once(path, notify):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise FileNotFoundError(path.parent)
        notify(Source.SPOTIFY, "spotify_inotify")
        recovered.set()
        await asyncio.Future()

    monkeypatch.setattr(source_events, "_watch_spotify_state_once", watch_once)
    monkeypatch.setattr(source_events, "_RETRY_INITIAL_SEC", 0.001)
    task = asyncio.create_task(source_events.watch_spotify_state(
        str(tmp_path / "state.env"),
        lambda source, via: notifications.append((source, via)),
    ))
    try:
        await wait_signalled(
            recovered, "recovery after state directory returns", producer=task,
        )
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    assert attempts == 2
    assert notifications == [(Source.SPOTIFY, "spotify_inotify")]


async def test_dbus_adapter_reconnects_and_delivers_signal(monkeypatch):
    attempts = 0
    recovered = asyncio.Event()
    notifications = []
    volumes = []

    class FakeMessage:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    class FakeMessageBus:
        def __init__(self, *, bus_type):
            assert bus_type == "system"
            self.handler = None

        async def connect(self):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise OSError("system bus temporarily unavailable")
            return self

        async def call(self, message):
            return SimpleNamespace(message_type="reply", error_name=None)

        def add_message_handler(self, handler):
            self.handler = handler

        async def wait_for_disconnect(self):
            assert self.handler is not None
            self.handler(SimpleNamespace(
                message_type="signal",
                interface="org.freedesktop.DBus.Properties",
                member="PropertiesChanged",
                path="/org/mpris/MediaPlayer2",
                body=[
                    "org.mpris.MediaPlayer2.Player",
                    {"PlaybackStatus": "Playing"},
                    [],
                ],
            ))
            self.handler(SimpleNamespace(
                message_type="signal",
                interface="org.freedesktop.DBus.Properties",
                member="PropertiesChanged",
                path=_PHONE_PCM,
                body=[
                    "org.bluealsa.PCM1",
                    {"Volume": SimpleNamespace(value=0x4040)},
                    [],
                ],
            ))
            recovered.set()
            await asyncio.Future()

        def disconnect(self):
            pass

    dbus_next = ModuleType("dbus_next")
    dbus_next.__path__ = []
    dbus_next.BusType = SimpleNamespace(SYSTEM="system")
    dbus_next.Message = FakeMessage
    dbus_next.MessageType = SimpleNamespace(ERROR="error", SIGNAL="signal")
    dbus_aio = ModuleType("dbus_next.aio")
    dbus_aio.MessageBus = FakeMessageBus
    dbus_errors = ModuleType("dbus_next.errors")
    dbus_errors.AuthError = type("AuthError", (Exception,), {})
    dbus_errors.DBusError = type("DBusError", (Exception,), {})
    monkeypatch.setitem(sys.modules, "dbus_next", dbus_next)
    monkeypatch.setitem(sys.modules, "dbus_next.aio", dbus_aio)
    monkeypatch.setitem(sys.modules, "dbus_next.errors", dbus_errors)
    monkeypatch.setattr(source_events, "_RETRY_INITIAL_SEC", 0.001)

    task = asyncio.create_task(source_events.watch_dbus_sources(
        lambda source, via: notifications.append((source, via)),
        lambda pcm, volume: volumes.append((pcm, volume)),
    ))
    try:
        await wait_signalled(recovered, "recovery after dbus reconnect", producer=task)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    assert attempts == 2
    # A volume is no reason to choose a source again.
    assert notifications == [(Source.AIRPLAY, "dbus")]
    assert volumes == [(_PHONE_PCM, 64)]


async def test_dbus_adapter_bounds_a_hung_connect_and_retries(monkeypatch, caplog):
    attempts = 0
    recovered = asyncio.Event()
    notifications = []

    class FakeMessage:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    class FakeMessageBus:
        def __init__(self, *, bus_type):
            assert bus_type == "system"
            self.handler = None

        async def connect(self):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                await asyncio.Future()  # never resolves; bound by the timeout
            return self

        async def call(self, message):
            return SimpleNamespace(message_type="reply", error_name=None)

        def add_message_handler(self, handler):
            self.handler = handler

        async def wait_for_disconnect(self):
            assert self.handler is not None
            self.handler(SimpleNamespace(
                message_type="signal",
                interface="org.freedesktop.DBus.Properties",
                member="PropertiesChanged",
                path="/org/mpris/MediaPlayer2",
                body=[
                    "org.mpris.MediaPlayer2.Player",
                    {"PlaybackStatus": "Playing"},
                    [],
                ],
            ))
            recovered.set()
            await asyncio.Future()

        def disconnect(self):
            pass

    dbus_next = ModuleType("dbus_next")
    dbus_next.__path__ = []
    dbus_next.BusType = SimpleNamespace(SYSTEM="system")
    dbus_next.Message = FakeMessage
    dbus_next.MessageType = SimpleNamespace(ERROR="error", SIGNAL="signal")
    dbus_aio = ModuleType("dbus_next.aio")
    dbus_aio.MessageBus = FakeMessageBus
    dbus_errors = ModuleType("dbus_next.errors")
    dbus_errors.AuthError = type("AuthError", (Exception,), {})
    dbus_errors.DBusError = type("DBusError", (Exception,), {})
    monkeypatch.setitem(sys.modules, "dbus_next", dbus_next)
    monkeypatch.setitem(sys.modules, "dbus_next.aio", dbus_aio)
    monkeypatch.setitem(sys.modules, "dbus_next.errors", dbus_errors)
    monkeypatch.setattr(source_events, "_RETRY_INITIAL_SEC", 0.001)
    monkeypatch.setattr(source_events, "_BUS_CONNECT_TIMEOUT_SEC", 0.01)

    task = asyncio.create_task(source_events.watch_dbus_sources(
        lambda source, via: notifications.append((source, via)),
        lambda pcm, volume: None,
    ))
    try:
        with caplog.at_level(logging.WARNING, logger=source_events.__name__):
            await wait_signalled(
                recovered, "recovery after a bounded hang", producer=task,
            )
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    assert attempts == 2
    assert notifications == [(Source.AIRPLAY, "dbus")]
    # A bare TimeoutError() str()s to "": the one WARN an operator gets must
    # still say what went wrong.
    assert event_fields(
        caplog, "source_event.adapter_unavailable",
    )["detail"].startswith("TimeoutError")


async def test_unexpected_adapter_exit_is_observable(monkeypatch, caplog):
    async def crash(*args, **kwargs):
        raise RuntimeError("adapter bug")

    monkeypatch.setattr(source_events, "watch_spotify_state", crash)
    monkeypatch.setattr(source_events, "watch_dbus_sources", crash)
    with caplog.at_level(logging.ERROR, logger="jasper.local_sources.source_events"):
        tasks = source_events.start_source_event_tasks(
            lambda source, via: None,
            lambda pcm, volume: None,
            spotify_state_path="/run/librespot/state.env",
        )
        await asyncio.gather(*tasks, return_exceptions=True)
        await asyncio.sleep(0)

    stopped = event_field_maps(caplog, "source_event.adapter_stopped")
    assert len(stopped) == 2
    assert {fields["adapter"] for fields in stopped} == {
        "mux-spotify-events", "mux-dbus-events",
    }
