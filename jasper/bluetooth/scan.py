# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Live Bluetooth device-list observer over BlueZ ObjectManager signals.
Actions are ``add``, ``update`` and ``remove``."""

from __future__ import annotations

import asyncio
import logging
from typing import Any, AsyncIterator, Callable

from dbus_next import BusType  # type: ignore
from dbus_next.aio import MessageBus  # type: ignore
from dbus_next.errors import DBusError  # type: ignore

from .adapter import (
    BLUEZ_BUS,
    BLUEZ_CALL_TIMEOUT_SEC,
    BUS_CONNECT_TIMEOUT_SEC,
    connect_bounded,
)
from .models import BluetoothDevice, UUID_BATTERY_LEVEL, variant_value

logger = logging.getLogger(__name__)

BLUEZ_BATTERY_IFACE = "org.bluez.Battery1"
BLUEZ_DEVICE_IFACE = "org.bluez.Device1"
BLUEZ_GATT_CHARACTERISTIC_IFACE = "org.bluez.GattCharacteristic1"


def _battery_level_characteristic_path(
    managed_objects: dict,
    device_path: str,
) -> str | None:
    prefix = f"{device_path}/"
    for path, ifaces in managed_objects.items():
        if not str(path).startswith(prefix):
            continue
        char_props = ifaces.get(BLUEZ_GATT_CHARACTERISTIC_IFACE)
        if char_props is None:
            continue
        uuid = str(variant_value(char_props.get("UUID")) or "").lower()
        if UUID_BATTERY_LEVEL in uuid:
            return str(path)
    return None


def _battery_percent_from_read_value(value) -> int | None:
    if not value:
        return None
    try:
        pct = int(value[0])
    except (TypeError, ValueError, IndexError):
        return None
    if 0 <= pct <= 100:
        return pct
    return None


class DeviceObserver:
    """A live list of `BluetoothDevice`s; one instance per process.

    Battery is a separate D-Bus interface (`org.bluez.Battery1`) that can
    appear after a device pairs, so it is merged from InterfacesAdded.
    """

    def __init__(self) -> None:
        self._devices: dict[str, BluetoothDevice] = {}
        # Raw prop dicts by device D-Bus path, so a PropertiesChanged delta can
        # rebuild the BluetoothDevice without losing a field.
        self._device_props: dict[str, dict] = {}
        self._battery_props: dict[str, dict] = {}
        self._battery_read_tasks: dict[str, asyncio.Task] = {}
        self._listeners: set[asyncio.Queue] = set()
        self._bus: MessageBus | None = None
        self._om: Any = None  # dbus-next proxy; methods come from introspection
        # Not `_bus`, which is set the moment the bus connects: keyed on it, a
        # start() that died in the BlueZ snapshot would no-op forever, and the
        # engine's lazy recovery retries on this.
        self._started = False
        self._unsubscribes: list[Callable[[], None]] = []
        self._device_unsubscribes: dict[str, Callable[[], None]] = {}
        self._battery_unsubscribes: dict[str, Callable[[], None]] = {}
        self._watch_tasks: set[asyncio.Task] = set()
        self._lock = asyncio.Lock()

    @property
    def started(self) -> bool:
        """Whether `start()` ran all the way through."""
        return self._started

    @property
    def devices(self) -> list[BluetoothDevice]:
        return list(self._devices.values())

    def get(self, path: str) -> BluetoothDevice | None:
        return self._devices.get(path)

    def get_by_mac(self, mac: str) -> BluetoothDevice | None:
        mac_norm = mac.upper()
        for d in self._devices.values():
            if d.address.upper() == mac_norm:
                return d
        return None

    async def start(self) -> None:
        """Connect to the system bus, subscribe to BlueZ signals and snapshot
        the current devices.

        Bounded end to end (5 s connect + 5 s for the BlueZ exchange):
        dbus-next proxy calls carry no timeout of their own. On any failure
        this unwinds fully, so the next call is a clean retry.

        Serialized on `_lock`: two concurrent callers would each connect a bus
        and leak the first.
        """
        async with self._lock:
            if self._started:
                return
            bus = MessageBus(bus_type=BusType.SYSTEM)
            await connect_bounded(bus, BUS_CONNECT_TIMEOUT_SEC, site="observer_start")
            self._bus = bus
            subscribed = False
            try:
                await self._start_subscribed(bus)
                subscribed = True
            finally:
                # `finally` also unwinds a cancelled start.
                if subscribed:
                    self._started = True
                else:
                    await self._stop_locked()

    async def _start_subscribed(self, bus: MessageBus) -> None:
        async with asyncio.timeout(BLUEZ_CALL_TIMEOUT_SEC):
            intro = await bus.introspect(BLUEZ_BUS, "/")
            self._om = bus.get_proxy_object(
                BLUEZ_BUS,
                "/",
                intro,
            ).get_interface("org.freedesktop.DBus.ObjectManager")
            managed = await self._om.call_get_managed_objects()
        om = self._om

        for path, ifaces in managed.items():
            dev_props = ifaces.get(BLUEZ_DEVICE_IFACE)
            if dev_props is None:
                continue
            self._device_props[path] = dict(dev_props)
            batt_props = ifaces.get(BLUEZ_BATTERY_IFACE)
            if batt_props is not None:
                self._battery_props[path] = dict(batt_props)
            self._devices[path] = self._build(path)

        def _on_added(path: str, ifaces: dict) -> None:
            if self._bus is not bus or self._om is not om:
                return
            dev_props = ifaces.get(BLUEZ_DEVICE_IFACE)
            batt_props = ifaces.get(BLUEZ_BATTERY_IFACE)
            if dev_props is not None:
                self._unsubscribe_path(self._device_unsubscribes, path)
                self._unsubscribe_path(self._battery_unsubscribes, path)
                battery_task = self._battery_read_tasks.pop(path, None)
                if battery_task is not None and not battery_task.done():
                    battery_task.cancel()
                self._device_props[path] = dict(dev_props)
                if batt_props is not None:
                    self._battery_props[path] = dict(batt_props)
                else:
                    # A fresh Device1 instance must not inherit Battery1 or
                    # direct-GATT data cached for an older instance at the
                    # same BlueZ path.
                    self._battery_props.pop(path, None)
                self._devices[path] = self._build(path)
                self._broadcast("add", self._devices[path])
                self._start_watch(path, BLUEZ_DEVICE_IFACE)
                self._schedule_battery_refresh(path)
                if batt_props is not None:
                    self._start_watch(path, BLUEZ_BATTERY_IFACE)
            elif batt_props is not None and path in self._device_props:
                # Typical right after pairing: BlueZ attaches Battery1 once it
                # reads the GATT 0x180f service.
                self._unsubscribe_path(self._battery_unsubscribes, path)
                battery_task = self._battery_read_tasks.pop(path, None)
                if battery_task is not None and not battery_task.done():
                    battery_task.cancel()
                self._battery_props[path] = dict(batt_props)
                self._devices[path] = self._build(path)
                self._broadcast("update", self._devices[path])
                self._start_watch(path, BLUEZ_BATTERY_IFACE)
                self._schedule_battery_refresh(path)

        def _on_removed(path: str, interfaces: list[str]) -> None:
            if self._bus is not bus or self._om is not om:
                return
            if BLUEZ_DEVICE_IFACE in interfaces:
                self._unsubscribe_path(self._device_unsubscribes, path)
                self._unsubscribe_path(self._battery_unsubscribes, path)
                battery_task = self._battery_read_tasks.pop(path, None)
                if battery_task is not None and not battery_task.done():
                    battery_task.cancel()
                self._device_props.pop(path, None)
                self._battery_props.pop(path, None)
                dev = self._devices.pop(path, None)
                if dev is not None:
                    self._broadcast("remove", dev)
            elif BLUEZ_BATTERY_IFACE in interfaces:
                # Battery interface dropped (device disconnected).
                self._unsubscribe_path(self._battery_unsubscribes, path)
                battery_task = self._battery_read_tasks.pop(path, None)
                if battery_task is not None and not battery_task.done():
                    battery_task.cancel()
                self._battery_props.pop(path, None)
                if path in self._device_props:
                    self._devices[path] = self._build(path)
                    self._broadcast("update", self._devices[path])

        self._om.on_interfaces_added(_on_added)
        self._om.on_interfaces_removed(_on_removed)
        self._unsubscribes.append(lambda: om.off_interfaces_added(_on_added))
        self._unsubscribes.append(lambda: om.off_interfaces_removed(_on_removed))

        for path in list(self._devices.keys()):
            self._start_watch(path, BLUEZ_DEVICE_IFACE)
            if path in self._battery_props:
                self._start_watch(path, BLUEZ_BATTERY_IFACE)
            self._schedule_battery_refresh(path)

    async def stop(self) -> None:
        async with self._lock:
            await self._stop_locked()

    async def _stop_locked(self) -> None:
        """Body of `stop()` for a caller that already holds `_lock`, which is
        not re-entrant."""
        self._started = False
        bus = self._bus
        self._bus = None
        self._om = None
        for path in list(self._device_unsubscribes):
            self._unsubscribe_path(self._device_unsubscribes, path)
        for path in list(self._battery_unsubscribes):
            self._unsubscribe_path(self._battery_unsubscribes, path)
        tasks = [*self._battery_read_tasks.values(), *self._watch_tasks]
        for task in tasks:
            task.cancel()
        self._battery_read_tasks.clear()
        self._watch_tasks.clear()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        for unsub in self._unsubscribes:
            try:
                unsub()
            except Exception:  # noqa: BLE001
                pass
        self._unsubscribes.clear()
        if bus is not None:
            try:
                bus.disconnect()
            except Exception:  # noqa: BLE001
                pass
        self._devices.clear()
        self._device_props.clear()
        self._battery_props.clear()

    @staticmethod
    def _unsubscribe_path(
        callbacks: dict[str, Callable[[], None]],
        path: str,
    ) -> None:
        unsubscribe = callbacks.pop(path, None)
        if unsubscribe is None:
            return
        try:
            unsubscribe()
        except Exception:  # noqa: BLE001
            pass

    def _build(self, path: str) -> BluetoothDevice:
        return BluetoothDevice.from_props(
            path,
            self._device_props.get(path, {}),
            self._battery_props.get(path),
        )

    def _start_watch(self, path: str, iface: str) -> None:
        task = asyncio.create_task(self._watch_props(path, iface))
        self._watch_tasks.add(task)
        task.add_done_callback(self._watch_tasks.discard)

    async def _watch_props(self, path: str, iface: str) -> None:
        """Keep the cached `iface` props of one device current, until BlueZ
        replaces the device or the interface."""
        cache, unsubscribes = (
            (self._battery_props, self._battery_unsubscribes)
            if iface == BLUEZ_BATTERY_IFACE
            else (self._device_props, self._device_unsubscribes)
        )
        bus = self._bus
        live_device_props = self._device_props.get(path)
        live_props = cache.get(path)
        if bus is None or live_device_props is None or live_props is None:
            return

        def _replaced() -> bool:
            return (
                self._bus is not bus
                or self._device_props.get(path) is not live_device_props
                or cache.get(path) is not live_props
            )

        try:
            intro = await bus.introspect(BLUEZ_BUS, path)
            props = bus.get_proxy_object(
                BLUEZ_BUS,
                path,
                intro,
            ).get_interface("org.freedesktop.DBus.Properties")
        except Exception:  # noqa: BLE001
            return
        if _replaced():
            return

        def _on_changed(changed_iface: str, changed: dict, invalidated: list) -> None:
            if changed_iface != iface or _replaced():
                return
            live_props.update(changed)
            for k in invalidated:
                live_props.pop(k, None)
            new = self._build(path)
            self._devices[path] = new
            self._broadcast("update", new)
            self._schedule_battery_refresh(path)

        try:
            self._unsubscribe_path(unsubscribes, path)
            props.on_properties_changed(_on_changed)
        except Exception:  # noqa: BLE001
            return
        unsubscribes[path] = lambda: props.off_properties_changed(_on_changed)

    def _schedule_battery_refresh(self, path: str) -> None:
        if self._bus is None or self._om is None or path not in self._device_props:
            return
        device = self._build(path)
        if not (
            device.connected and device.services_resolved and device.battery_capable
        ):
            return
        existing = self._battery_read_tasks.get(path)
        if existing is not None and not existing.done():
            return
        task = asyncio.create_task(self._refresh_battery_from_gatt(path))
        self._battery_read_tasks[path] = task

        def _forget(completed: asyncio.Task, p: str = path) -> None:
            if self._battery_read_tasks.get(p) is completed:
                self._battery_read_tasks.pop(p, None)

        task.add_done_callback(_forget)

    async def _refresh_battery_from_gatt(self, path: str) -> None:
        """Directly read BLE Battery Level.

        Some BLE HID devices leave org.bluez.Battery1.Percentage stale while
        the characteristic itself (0x2a19) has the correct value.
        """
        bus = self._bus
        om = self._om
        live_device_props = self._device_props.get(path)
        live_battery_props = self._battery_props.get(path)
        if bus is None or om is None or live_device_props is None:
            return
        try:
            managed = await om.call_get_managed_objects()
            char_path = _battery_level_characteristic_path(managed, path)
            if char_path is None:
                return
            intro = await bus.introspect(BLUEZ_BUS, char_path)
            char = bus.get_proxy_object(
                BLUEZ_BUS,
                char_path,
                intro,
            ).get_interface(BLUEZ_GATT_CHARACTERISTIC_IFACE)
            pct = _battery_percent_from_read_value(
                await char.call_read_value({}),
            )
        except (AttributeError, DBusError, KeyError, RuntimeError, TypeError) as exc:
            logger.debug(
                "bluetooth direct battery read failed for %s: %s",
                path,
                exc,
            )
            return
        if pct is None:
            return
        if (
            self._bus is not bus
            or self._om is not om
            or self._device_props.get(path) is not live_device_props
            or self._battery_props.get(path) is not live_battery_props
        ):
            return
        cur = self._battery_props.setdefault(path, {})
        old = variant_value(cur.get("Percentage"))
        cur["Percentage"] = pct
        cur.setdefault("Source", "GATT Battery Service")
        new = self._build(path)
        self._devices[path] = new
        if old != pct:
            self._broadcast("update", new)

    def _broadcast(self, action: str, device: BluetoothDevice) -> None:
        for q in list(self._listeners):
            try:
                q.put_nowait((action, device))
            except asyncio.QueueFull:
                pass

    async def subscribe(self) -> "_Subscription":
        """A new event subscription, seeded with the current devices as
        ``add`` events. Use it as a context manager."""
        q: asyncio.Queue = asyncio.Queue(maxsize=1024)
        self._listeners.add(q)
        for d in self._devices.values():
            q.put_nowait(("add", d))
        return _Subscription(self, q)


class _Subscription:
    def __init__(self, observer: DeviceObserver, q: asyncio.Queue):
        self._observer = observer
        self._q = q
        self._closed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        self.close()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._observer._listeners.discard(self._q)

    async def events(self) -> AsyncIterator[tuple[str, BluetoothDevice]]:
        while not self._closed:
            try:
                yield await self._q.get()
            except asyncio.CancelledError:
                self.close()
                raise
