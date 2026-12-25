# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Adapter-level BlueZ operations: power, pairing window, device removal."""
from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from typing import Any

from dbus_next import BusType, Message, MessageType, Variant  # type: ignore
from dbus_next.aio import MessageBus  # type: ignore
from dbus_next.errors import AuthError, DBusError  # type: ignore

from jasper.platform.log_event import log_event
from .models import is_hid_uuids

logger = logging.getLogger(__name__)

BLUEZ_BUS = "org.bluez"
DEFAULT_ADAPTER = "hci0"

# Pairing mode turns itself OFF after this many seconds (DiscoverableTimeout
# and PairableTimeout), so a forgotten toggle does not leave it open.
DISCOVERABLE_AUTO_OFF_SEC = 300

# dbus-next reports an unreachable bus, a refused connection, a rejected
# EXTERNAL handshake or an unexpected reply shape as any of these; a read-only
# BlueZ probe treats them all alike.
BLUEZ_ERRORS = (
    AttributeError, AuthError, DBusError, EOFError, OSError, TypeError, ValueError,
)

# `connect()` awaits the Hello reply from dbus-daemon, not from bluetoothd. A
# broker that accepts the socket without answering hangs it forever.
BUS_CONNECT_TIMEOUT_SEC = 5.0

# Bound one BlueZ method exchange on a connected bus (introspect, an
# ObjectManager snapshot, an Adapter1 call): bluetoothd can own its name and
# still never answer.
BLUEZ_CALL_TIMEOUT_SEC = 5.0


async def connect_bounded(bus: MessageBus, timeout: float, *, site: str) -> None:
    """Connect `bus` under a bound: on return it is connected or dropped.

    dbus-next opens the socket in `MessageBus.__init__` and registers the loop
    reader before it awaits Hello, so a `connect()` abandoned by the bound (or
    by a cancel) strands a live reader on that fd unless `disconnect()` still
    runs. `disconnect()` only shuts the socket down; that EOF is what makes
    dbus-next drop the reader, and the fd itself goes when the bus object is
    collected. `site` names the caller in the timeout line.
    """
    connected = False
    try:
        async with asyncio.timeout(timeout):
            await bus.connect()
        connected = True
    except TimeoutError:
        log_event(
            logger, "bluetooth.connect_timeout",
            level=logging.WARNING, site=site, timeout_sec=timeout,
        )
        raise
    finally:
        if not connected:
            # A bus that never finished connecting can refuse the teardown.
            with suppress(*BLUEZ_ERRORS):
                bus.disconnect()


@asynccontextmanager
async def _system_bus() -> AsyncIterator[MessageBus]:
    """Connect one system bus and always disconnect it on exit, a cancelled
    `connect()` included (why: `connect_bounded`)."""

    bus = MessageBus(bus_type=BusType.SYSTEM)
    try:
        await bus.connect()
        yield bus
    finally:
        bus.disconnect()


async def _close_pairing_window(props, *, best_effort: bool = False) -> None:
    """Close every BlueZ knob that admits new pairings. A failure on one must
    not leave the others open, so the first error is raised only after every
    attempt (never when ``best_effort``)."""
    first_error: Exception | None = None
    for key, signature, value in (
        ("Discoverable", "b", False),
        ("Pairable", "b", False),
        ("DiscoverableTimeout", "u", 0),
        ("PairableTimeout", "u", 0),
    ):
        try:
            await props.call_set(
                "org.bluez.Adapter1",
                key,
                Variant(signature, value),
            )
        except Exception as exc:  # noqa: BLE001
            if first_error is None:
                first_error = exc
            log_event(
                logger,
                (
                    "bluetooth_pairing_window.rollback_failed"
                    if best_effort
                    else "bluetooth_pairing_window.close_failed"
                ),
                property=key,
                err=exc,
                level=logging.WARNING,
            )
    if first_error is not None and not best_effort:
        raise first_error


async def _adapter(bus: MessageBus, adapter: str = DEFAULT_ADAPTER):
    path = f"/org/bluez/{adapter}"
    intro = await bus.introspect(BLUEZ_BUS, path)
    obj = bus.get_proxy_object(BLUEZ_BUS, path, intro)
    return (
        obj.get_interface("org.bluez.Adapter1"),
        obj.get_interface("org.freedesktop.DBus.Properties"),
    )


class BluezSession:
    """One already-connected system bus plus the proxies built from it.

    Without one, every helper here opens its own bus and introspects again on
    every call. The session does NOT own the bus: whoever connected it
    disconnects it.
    """

    def __init__(self, bus: MessageBus) -> None:
        self.bus = bus
        self._adapter_props: dict[str, Any] = {}

    async def adapter_props(self, adapter: str = DEFAULT_ADAPTER) -> Any:
        props = self._adapter_props.get(adapter)
        if props is None:
            _, props = await _adapter(self.bus, adapter)
            self._adapter_props[adapter] = props
        return props

    async def call(self, msg: Message) -> Any:
        """One method call, raising `DBusError` on an error reply. No
        introspection: the ObjectManager and BlueZ media interfaces are fixed."""
        reply = await self.bus.call(msg)
        if reply.message_type == MessageType.ERROR:
            raise DBusError(reply.error_name, reply.body[0] if reply.body else "")
        return reply.body


@asynccontextmanager
async def bluez_session(
    session: BluezSession | None = None,
) -> AsyncIterator[BluezSession]:
    """The caller's session, or a throwaway one for this call alone."""

    if session is not None:
        yield session
        return
    async with _system_bus() as bus:
        yield BluezSession(bus)


async def managed_objects(session: BluezSession | None = None) -> dict[str, Any]:
    """BlueZ's whole object tree: path -> interface -> property -> Variant."""
    async with bluez_session(session) as sess:
        body = await sess.call(Message(
            destination=BLUEZ_BUS,
            path="/",
            interface="org.freedesktop.DBus.ObjectManager",
            member="GetManagedObjects",
        ))
        return body[0]


async def state(
    adapter: str = DEFAULT_ADAPTER,
    *,
    session: BluezSession | None = None,
) -> dict[str, Any]:
    """A flat JSON-able snapshot of the adapter. Raises `DBusError` when BlueZ
    is unreachable."""
    async with bluez_session(session) as sess:
        props = await sess.adapter_props(adapter)
        all_props = await props.call_get_all("org.bluez.Adapter1")
        def _v(k, d=None):
            v = all_props.get(k)
            return getattr(v, "value", v) if v is not None else d
        return {
            "adapter": adapter,
            "address": _v("Address", ""),
            "alias": _v("Alias", "") or _v("Name", ""),
            "powered": bool(_v("Powered", False)),
            "discoverable": bool(_v("Discoverable", False)),
            "discoverable_timeout": int(_v("DiscoverableTimeout", 0) or 0),
            "pairable": bool(_v("Pairable", False)),
            "discovering": bool(_v("Discovering", False)),
            "uuids": [str(u) for u in (_v("UUIDs", []) or [])],
        }


async def set_powered(value: bool, adapter: str = DEFAULT_ADAPTER) -> None:
    async with _system_bus() as bus:
        _, props = await _adapter(bus, adapter)
        await props.call_set(
            "org.bluez.Adapter1", "Powered", Variant("b", bool(value)),
        )


async def set_alias(name: str, adapter: str = DEFAULT_ADAPTER) -> None:
    """Set the adapter's friendly name as shown in Bluetooth pickers."""
    async with _system_bus() as bus:
        _, props = await _adapter(bus, adapter)
        await props.call_set(
            "org.bluez.Adapter1", "Alias", Variant("s", name),
        )


async def set_discoverable(
    value: bool,
    adapter: str = DEFAULT_ADAPTER,
    *,
    timeout_sec: int = DISCOVERABLE_AUTO_OFF_SEC,
    session: BluezSession | None = None,
) -> None:
    """Open or close the JTS pairing window.

    BlueZ separates visibility (`Discoverable`) from `Pairable`; one toggle here
    drives both. Already-paired devices still reconnect after Pairable is false.

    `Pairable` is NOT incoming-only. It maps to the kernel's bondable flag,
    which sets the Bonding bit of the SMP pairing request we send when WE
    initiate. With it off, a pair still succeeds but stores no long-term
    key, so the bond evaporates on the next disconnect. Captured on jts4
    pairing a WiiM Remote 2: ours "No bonding", the remote's "Bonding".
    Anything initiating a pair must therefore raise it first (`set_pairable`).
    """
    async with bluez_session(session) as sess:
        props = await sess.adapter_props(adapter)
        if value:
            try:
                await props.call_set(
                    "org.bluez.Adapter1",
                    "PairableTimeout",
                    Variant("u", int(timeout_sec)),
                )
                await props.call_set(
                    "org.bluez.Adapter1", "Pairable", Variant("b", True),
                )
                await props.call_set(
                    "org.bluez.Adapter1",
                    "DiscoverableTimeout",
                    Variant("u", int(timeout_sec)),
                )
                await props.call_set(
                    "org.bluez.Adapter1", "Discoverable", Variant("b", True),
                )
            except Exception:  # noqa: BLE001
                log_event(
                    logger,
                    "bluetooth_pairing_window.open_failed_rollback",
                    adapter=adapter,
                    level=logging.WARNING,
                    exc_info=True,
                )
                await _close_pairing_window(props, best_effort=True)
                raise
        else:
            await _close_pairing_window(props)


async def has_paired_hid(adapter: str = DEFAULT_ADAPTER) -> bool:
    """True if a paired device advertises a HID profile: a wireless remote
    would lose its host when the adapter goes off."""
    for _path, ifaces in (await managed_objects()).items():
        dev = ifaces.get("org.bluez.Device1")
        if not dev:
            continue
        paired = dev.get("Paired")
        if paired is None or not getattr(paired, "value", paired):
            continue
        uuids_v = dev.get("UUIDs")
        uuids = getattr(uuids_v, "value", uuids_v) or []
        if is_hid_uuids([str(u) for u in uuids]):
            return True
    return False


async def remove_device(
    mac: str, adapter: str = DEFAULT_ADAPTER,
) -> None:
    async with _system_bus() as bus:
        a, _ = await _adapter(bus, adapter)
        dev_path = (
            f"/org/bluez/{adapter}/dev_{mac.upper().replace(':', '_')}"
        )
        await a.call_remove_device(dev_path)


async def set_pairable(value: bool, adapter: str = DEFAULT_ADAPTER) -> None:
    """Raise or lower the adapter's bondable flag without making the speaker
    visible: an outbound pair needs the flag but no advertising."""
    async with _system_bus() as bus:
        _, props = await _adapter(bus, adapter)
        await props.call_set(
            "org.bluez.Adapter1", "Pairable", Variant("b", bool(value)),
        )


async def untrust_unbonded(
    adapter: str = DEFAULT_ADAPTER,
    *,
    session: BluezSession | None = None,
) -> tuple[str, ...]:
    """Drop Trusted from every device on this adapter that is not Paired.
    Returns the addresses it untrusted, for the caller to log.

    Trust is what makes BlueZ auto-reconnect a device on every advertisement.
    An unbonded HID cannot bring its profile up (`input-hog profile accept
    failed`), so the reconnect repeats for as long as it is in range, and the
    device stops advertising as pairable: it can be neither used nor paired
    again. Granting trust only to a paired device is not enough, because a
    pairing that never bonded disappears on the next disconnect and leaves the
    trust behind.

    `Paired` rather than `Bonded`: Paired is what BlueZ drops when an
    unbonded pairing evaporates.
    """
    prefix = f"/org/bluez/{adapter}/"
    untrusted: list[str] = []
    async with bluez_session(session) as sess:
        managed = await managed_objects(sess)
        for path, ifaces in managed.items():
            dev = ifaces.get("org.bluez.Device1")
            if not dev or not str(path).startswith(prefix):
                continue

            def _flag(key: str, props=dev) -> bool:
                raw = props.get(key)
                return bool(getattr(raw, "value", raw))

            if not _flag("Trusted") or _flag("Paired"):
                continue
            address = dev.get("Address")
            address = str(getattr(address, "value", address) or path)
            try:
                dev_intro = await sess.bus.introspect(BLUEZ_BUS, path)
                props = sess.bus.get_proxy_object(
                    BLUEZ_BUS, path, dev_intro,
                ).get_interface("org.freedesktop.DBus.Properties")
                await props.call_set(
                    "org.bluez.Device1", "Trusted", Variant("b", False),
                )
            except Exception as exc:  # noqa: BLE001
                # Usually a device BlueZ pruned between the listing and this
                # write. One failure must not abandon the rest of the sweep.
                log_event(
                    logger,
                    "bluetooth.untrust_unbonded_skipped",
                    address=address,
                    err=repr(exc),
                    level=logging.WARNING,
                )
                continue
            untrusted.append(address)
    return tuple(untrusted)
