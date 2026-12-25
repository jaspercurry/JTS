# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Bluetooth pair state machine: pair, trust, connect, then the class handler.

Each ``pair(mac)`` call is independent. Pairing authorization belongs to the
no-code default agent, which is not always running: a low-memory deploy parks
``bt-agent.service`` while it builds.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from typing import AsyncIterator, TypeVar

from dbus_next import BusType, Variant  # type: ignore
from dbus_next.aio import MessageBus  # type: ignore
from dbus_next.errors import DBusError  # type: ignore

from jasper.platform.log_event import log_event

from .accessory_request import request_reconcile
from .adapter import (
    BLUEZ_CALL_TIMEOUT_SEC,
    BLUEZ_ERRORS,
    BUS_CONNECT_TIMEOUT_SEC,
    connect_bounded,
)
from .handlers.registry import pick
from .models import (
    BluetoothActionResult,
    BluetoothDevice,
    adapter_not_ready_result,
)
from .scan import DeviceObserver

logger = logging.getLogger(__name__)

BLUEZ_BUS = "org.bluez"
DEFAULT_ADAPTER = "hci0"
SCAN_DBUS_TIMEOUT_SEC = BLUEZ_CALL_TIMEOUT_SEC
CONNECT_TIMEOUT_S = 30.0
SCAN_OPERATION_ERRORS = (*BLUEZ_ERRORS, RuntimeError)
AccessoryReconciler = Callable[[str], Awaitable[object]]
ACCESSORY_RECONCILE_ERRORS = (OSError,)


async def _default_accessory_reconcile(reason: str) -> object:
    """Request one accessory pass from its root owner: jasper-web holds no
    systemd privilege."""
    request_reconcile(reason)
    return None


_T = TypeVar("_T")


async def _await_with_timeout(
    awaitable: Awaitable[_T],
    timeout_s: float,
    error_name: str,
    message: str,
) -> _T:
    try:
        return await asyncio.wait_for(awaitable, timeout=timeout_s)
    except asyncio.TimeoutError as e:
        raise DBusError(error_name, message) from e


def _stop_discovery_already_idle(err: DBusError) -> bool:
    """Whether this error says the adapter is not discovering anyway."""

    if err.type == "org.bluez.Error.NotReady":
        return True
    if err.type != "org.bluez.Error.Failed":
        return False
    detail = str(err).casefold()
    return any(
        message in detail
        for message in (
            "no discovery started",
            "discovery not started",
            "not discovering",
        )
    )


@contextlib.asynccontextmanager
async def _bondable_for_pair(adapter: str):
    """Raise the adapter's bondable flag for one pairing request (why:
    `adapter.set_discoverable`), then restore it, so a pair does not leave the
    speaker admitting inbound pairings outside its own window.

    Best-effort on both edges. A speaker that cannot raise the flag still
    attempts the pair; `untrust_unbonded` keeps that from stranding the device.
    """
    from .adapter import set_pairable, state as adapter_state  # lazy: test patch boundary (tests/test_bluetooth_engine.py)

    # Tri-state on purpose: treating an unreadable adapter as "was off" would
    # lower Pairable under a pairing window the user opened. That leaves
    # Discoverable=yes with Pairable=no, which the floor watch never heals,
    # because it only closes a window that is still pairable.
    was_pairable: bool | None = None
    try:
        was_pairable = bool((await adapter_state(adapter)).get("pairable"))
        await set_pairable(True, adapter)
    except Exception as exc:  # noqa: BLE001
        log_event(
            logger,
            "bluetooth.bondable_raise_failed",
            err=repr(exc),
            level=logging.WARNING,
        )
    try:
        yield
    finally:
        if was_pairable is False:
            try:
                await set_pairable(False, adapter)
            except Exception as exc:  # noqa: BLE001
                log_event(
                    logger,
                    "bluetooth.bondable_restore_failed",
                    err=repr(exc),
                    level=logging.WARNING,
                )


class BluetoothEngine:
    """Owns the long-lived bus and the device observer; one per process."""

    def __init__(
        self,
        adapter: str = DEFAULT_ADAPTER,
        *,
        accessory_reconcile: AccessoryReconciler | None = None,
    ) -> None:
        self._adapter = adapter
        self._bus: MessageBus | None = None
        self._observer = DeviceObserver()
        self._accessory_reconcile = accessory_reconcile or _default_accessory_reconcile
        self._closing = False
        # Armed when start() could not reach the bus, or when this engine drops
        # its discovery owner bus to end an ambiguous scan. The next request
        # that needs the bus then connects one replacement; an engine that was
        # never started stays a no-op.
        self._bus_recovery_required = False
        # Requests can arrive together; only one may replace the shared bus.
        self._bus_recovery_lock = asyncio.Lock()
        # Active scan auto-stop task.
        self._scan_task: asyncio.Task | None = None
        # BlueZ discovery is adapter-global, while scan requests and their
        # expiry tasks are concurrent: start + deadline refresh, natural
        # expiry and manual stop each run as one transition under this lock.
        self._scan_lock = asyncio.Lock()
        # observer_restart_failed logs at WARNING once per BlueZ outage, then
        # at DEBUG; a success resets it.
        self._observer_restart_warned = False

    @property
    def observer(self) -> DeviceObserver:
        return self._observer

    async def start(self) -> None:
        """Bring up the shared bus and the observer's live device list.

        Worst case 15 s: 5 s for this bus (BUS_CONNECT_TIMEOUT_SEC) plus the
        observer's own 5 s connect and 5 s ObjectManager snapshot.
        """
        self._closing = False
        try:
            # The constructor opens the socket, so an absent or refused system
            # bus raises here, before connect() is ever awaited.
            bus = MessageBus(bus_type=BusType.SYSTEM)
            await connect_bounded(
                bus, BUS_CONNECT_TIMEOUT_SEC, site="engine_start",
            )
        except BLUEZ_ERRORS:
            # dbus-daemon itself is unreachable, wedged, or refusing us: arm
            # the lazy recovery the request paths run. (A late BlueZ surfaces
            # below, out of observer.start(); the broker answers Hello
            # regardless.)
            self._bus_recovery_required = True
            raise
        self._bus = bus
        self._bus_recovery_required = False
        await self._observer.start()

    async def stop(self) -> None:
        # Published before the lock wait: an in-flight StartDiscovery must not
        # install a fresh timer while stop() is queued behind it.
        self._closing = True
        scan_task: asyncio.Task | None = None
        async with self._scan_lock:
            scan_task = self._scan_task
            self._scan_task = None
            if scan_task is not None and not scan_task.done():
                scan_task.cancel()
            bus = self._bus
            self._bus = None
            if bus is not None:
                with contextlib.suppress(Exception):
                    bus.disconnect()
            self._bus_recovery_required = False
        await self._await_cancelled_scan_task(scan_task)
        await self._observer.stop()

    # ------------- discovery (scan) -----------------

    async def start_discovery(self, *, duration_s: float = 30.0) -> None:
        """Start BlueZ discovery and stop it after `duration_s`. A call during
        a scan replaces that deadline.

        Discovery MUST run on the engine's long-lived bus: BlueZ tracks it
        per client and stops it when the originating bus disconnects."""
        prior_task: asyncio.Task | None = None
        async with self._scan_lock:
            await self._recover_bus_if_required()
            bus = self._bus
            if self._closing or bus is None:
                return
            try:
                await self._call_bluez_start_discovery()
            except DBusError as e:
                if e.type != "org.bluez.Error.InProgress":
                    raise

            if self._closing or self._bus is not bus:
                return

            # Replace the auto-stop task only after BlueZ accepted this start.
            # If StartDiscovery fails, the prior scan keeps its real deadline.
            prior_task = self._scan_task
            if prior_task is not None and not prior_task.done():
                prior_task.cancel()
            self._scan_task = asyncio.create_task(
                self._auto_stop_scan(duration_s),
            )
        await self._await_cancelled_scan_task(prior_task)

    async def _auto_stop_scan(self, duration_s: float) -> None:
        this_task = asyncio.current_task()
        try:
            try:
                await asyncio.sleep(duration_s)
            except asyncio.CancelledError:
                return
            async with self._scan_lock:
                # A refreshed or manually stopped scan replaced us while we
                # waited for the lock.
                if self._scan_task is not this_task:
                    return
                # stop_discovery() would cancel `self._scan_task`, which IS us.
                try:
                    await self._call_bluez_stop_discovery()
                except SCAN_OPERATION_ERRORS as e:
                    log_event(
                        logger,
                        "bluetooth.scan_auto_stop_failed",
                        error_type=type(e).__name__,
                        error=str(e),
                        level=logging.WARNING,
                    )
                    # This expiry was the final deadline. Disconnecting the
                    # initiating client ends its discovery in BlueZ.
                    self._release_scan_owner_bus(
                        self._bus,
                        reason="auto-stop-failed",
                    )
        finally:
            # Never let an older task erase a refreshed deadline.
            if self._scan_task is this_task:
                self._scan_task = None

    async def stop_discovery(self) -> None:
        """Stop the scan now, and its auto-stop task."""
        scan_task: asyncio.Task | None = None
        async with self._scan_lock:
            scan_task = self._scan_task
            try:
                await self._call_bluez_stop_discovery()
            except SCAN_OPERATION_ERRORS:
                # A live expiry stays armed when manual stop fails. Without
                # one, release the owner bus so discovery cannot run forever.
                if scan_task is None or scan_task.done():
                    self._release_scan_owner_bus(
                        self._bus,
                        reason="manual-stop-failed-without-deadline",
                    )
                raise
            if self._scan_task is scan_task:
                self._scan_task = None
            if scan_task is not None and not scan_task.done():
                scan_task.cancel()
        await self._await_cancelled_scan_task(scan_task)

    async def _await_cancelled_scan_task(
        self,
        task: asyncio.Task | None,
    ) -> None:
        """Drain an owned canceled timer without holding ``_scan_lock``."""

        if task is None or task is asyncio.current_task():
            return
        await asyncio.gather(task, return_exceptions=True)

    def _release_scan_owner_bus(
        self,
        bus: MessageBus | None,
        *,
        reason: str,
    ) -> None:
        """End discovery by dropping the BlueZ client that owns it."""

        if bus is None or self._bus is not bus:
            return
        self._bus = None
        self._bus_recovery_required = True
        with contextlib.suppress(Exception):
            disconnect = getattr(bus, "disconnect", None)
            if callable(disconnect):
                disconnect()
        log_event(
            logger,
            "bluetooth.scan_owner_bus_released",
            reason=reason,
            level=logging.WARNING,
        )

    async def _recover_bus_if_required(self) -> None:
        """Every bus-using request runs this first, so it is also the only
        place a deferred bootstrap (see `jasper.bluetooth.engine_loop`) can get
        the observer's live device list back."""

        await self._reconnect_shared_bus()
        await self._restart_observer_if_stalled()

    async def _restart_observer_if_stalled(self) -> None:
        """Retry an observer whose init never completed; without this a
        deferred bootstrap leaves the device list empty for the life of the
        process. Best-effort: a request must not fail because BlueZ still is
        not answering ObjectManager."""

        if self._closing or self._observer.started:
            return
        try:
            await self._observer.start()
            self._observer_restart_warned = False
        except SCAN_OPERATION_ERRORS as error:
            level = logging.WARNING if not self._observer_restart_warned else logging.DEBUG
            self._observer_restart_warned = True
            log_event(
                logger,
                "bluetooth.observer_restart_failed",
                error_type=type(error).__name__,
                error=str(error),
                level=level,
            )

    async def _reconnect_shared_bus(self) -> None:
        if self._bus is not None or not self._bus_recovery_required:
            return
        async with self._bus_recovery_lock:
            if self._bus is not None or not self._bus_recovery_required:
                return
            try:
                bus = MessageBus(bus_type=BusType.SYSTEM)
                await connect_bounded(
                    bus, BUS_CONNECT_TIMEOUT_SEC, site="bus_recovery",
                )
            except asyncio.TimeoutError as error:
                timeout_failure = asyncio.TimeoutError(
                    f"BlueZ bus recovery timed out after {BUS_CONNECT_TIMEOUT_SEC:g}s"
                )
                log_event(
                    logger,
                    "bluetooth.bus_recovery_failed",
                    error_type=type(timeout_failure).__name__,
                    error=str(timeout_failure),
                    level=logging.WARNING,
                )
                raise timeout_failure from error
            except SCAN_OPERATION_ERRORS as error:
                recovery_failure = RuntimeError(f"BlueZ bus recovery failed: {error}")
                log_event(
                    logger,
                    "bluetooth.bus_recovery_failed",
                    error_type=type(error).__name__,
                    error=str(error),
                    level=logging.WARNING,
                )
                raise recovery_failure from error
            if self._closing:
                with contextlib.suppress(Exception):
                    bus.disconnect()
                return
            self._bus = bus
            self._bus_recovery_required = False
            log_event(logger, "bluetooth.bus_recovered")

    async def _call_bluez_start_discovery(self) -> None:
        """Bound the complete BlueZ StartDiscovery exchange."""

        bus = self._bus
        if bus is None:
            return
        path = f"/org/bluez/{self._adapter}"

        try:
            intro = await asyncio.wait_for(
                bus.introspect(BLUEZ_BUS, path),
                timeout=SCAN_DBUS_TIMEOUT_SEC,
            )
        except asyncio.TimeoutError as error:
            raise asyncio.TimeoutError(
                f"BlueZ adapter introspection timed out after "
                f"{SCAN_DBUS_TIMEOUT_SEC:g}s"
            ) from error
        adapter = bus.get_proxy_object(
            BLUEZ_BUS,
            path,
            intro,
        ).get_interface("org.bluez.Adapter1")
        try:
            await asyncio.wait_for(
                adapter.call_start_discovery(),
                timeout=SCAN_DBUS_TIMEOUT_SEC,
            )
        except asyncio.TimeoutError as start_error:
            # The method may have reached BlueZ before its reply was lost. A
            # bounded StopDiscovery proves the adapter idle; if that also
            # fails, releasing the owner bus ends the discovery.
            try:
                await self._call_bluez_stop_discovery()
            except SCAN_OPERATION_ERRORS as cleanup_error:
                log_event(
                    logger,
                    "bluetooth.scan_start_cleanup_failed",
                    error_type=type(cleanup_error).__name__,
                    error=str(cleanup_error),
                    level=logging.WARNING,
                )
                self._release_scan_owner_bus(
                    bus,
                    reason="start-timeout-cleanup-failed",
                )
            raise asyncio.TimeoutError(
                f"BlueZ StartDiscovery timed out after {SCAN_DBUS_TIMEOUT_SEC:g}s"
            ) from start_error

    async def _call_bluez_stop_discovery(self) -> None:
        """The BlueZ call alone, so the auto-stop task can use it without
        cancelling itself."""
        bus = self._bus
        if bus is None:
            return
        path = f"/org/bluez/{self._adapter}"

        async def _stop() -> None:
            intro = await bus.introspect(BLUEZ_BUS, path)
            adapter = bus.get_proxy_object(
                BLUEZ_BUS,
                path,
                intro,
            ).get_interface("org.bluez.Adapter1")
            await adapter.call_stop_discovery()

        try:
            await asyncio.wait_for(_stop(), timeout=SCAN_DBUS_TIMEOUT_SEC)
        except asyncio.TimeoutError as error:
            raise asyncio.TimeoutError(
                f"BlueZ StopDiscovery timed out after {SCAN_DBUS_TIMEOUT_SEC:g}s"
            ) from error
        except DBusError as e:
            if _stop_discovery_already_idle(e):
                logger.debug("stop_discovery already idle: %s", e)
                return
            raise

    async def pair(
        self,
        mac: str,
        *,
        timeout_s: float = 60.0,
    ) -> AsyncIterator[dict]:
        """Pair the device at `mac`. Yields status events for SSE.

        Events:
          {"stage": "starting"}
          {"stage": "pairing"}
          {"stage": "paired"}
          {"stage": "trusting"}
          {"stage": "connecting"}
          {"stage": "wiring", "detail": ...}
          {"stage": "ready", "detail": ...}     (terminal — success)
          {"stage": "error", "message": ...}    (terminal — failure)
        """
        try:
            await self._recover_bus_if_required()
        except SCAN_OPERATION_ERRORS as error:
            yield {
                "stage": "error",
                "message": f"Bluetooth controller recovery failed: {error}",
            }
            return
        bus = self._bus
        if bus is None:
            yield {"stage": "error", "message": "bluetooth engine not started"}
            return

        dev = self._observer.get_by_mac(mac)
        if dev is None:
            yield {
                "stage": "error",
                "message": f"device {mac} not found — make sure it's "
                "advertising (was it in pair mode?)",
            }
            return

        yield {"stage": "starting", "name": dev.name, "address": dev.address}

        dev_intro = await bus.introspect(BLUEZ_BUS, dev.path)
        dev_obj = bus.get_proxy_object(BLUEZ_BUS, dev.path, dev_intro)
        dev_iface = dev_obj.get_interface("org.bluez.Device1")
        dev_props = dev_obj.get_interface(
            "org.freedesktop.DBus.Properties",
        )

        yield {"stage": "pairing"}
        try:
            async with _bondable_for_pair(self._adapter):
                await _await_with_timeout(
                    dev_iface.call_pair(),
                    timeout_s,
                    "org.bluez.Error.AuthenticationTimeout",
                    f"pair timed out after {int(timeout_s)} s",
                )
        except asyncio.CancelledError:
            yield {"stage": "error", "message": "pair operation was cancelled"}
            return
        except Exception as err:  # noqa: BLE001
            yield {"stage": "error", "message": _classify_dbus_error(err)[0]}
            return

        yield {"stage": "paired", "address": dev.address}

        # Only a bonded device may be trusted (`adapter.untrust_unbonded`), and
        # Pair() has returned successfully. Before the connect and handler
        # stages, so trust survives the user closing the browser tab mid-flow.
        yield {"stage": "trusting"}
        try:
            await dev_props.call_set(
                "org.bluez.Device1",
                "Trusted",
                Variant("b", True),
            )
        except DBusError as e:
            logger.warning("Trust set failed (continuing): %s", e)

        # The device's connection and UUID lists change with the pairing.
        dev = await self._refresh_device(dev.path) or dev

        yield {"stage": "connecting"}
        try:
            await _await_with_timeout(
                dev_iface.call_connect(),
                CONNECT_TIMEOUT_S,
                "org.bluez.Error.Failed",
                "connect-timeout",
            )
        except DBusError as e:
            # Some devices (BLE-only sensors, GATT peripherals) do not support
            # a generic Connect.
            logger.info("connect failed (continuing): %s", e)

        dev = await self._refresh_device(dev.path) or dev
        handler = pick(dev)
        reconciled = False
        async for evt in handler.post_pair(dev):
            if "error" in evt:
                yield dict(evt)
                return
            if evt.get("stage") == "ready" and not reconciled:
                yield {
                    "stage": "wiring",
                    "detail": "Requested an accessory profile refresh.",
                }
                reconciled = True
                if not await self._reconcile_accessories("bluetooth-pair"):
                    yield {
                        "stage": "wiring",
                        "detail": (
                            "Paired. Optional accessory features will retry "
                            "at boot if they are not active yet."
                        ),
                    }
            yield dict(evt)
        if not reconciled:
            await self._reconcile_accessories("bluetooth-pair")

    async def connect(self, mac: str) -> BluetoothActionResult:
        """Reconnect a paired device."""
        try:
            await self._recover_bus_if_required()
        except SCAN_OPERATION_ERRORS as error:
            return BluetoothActionResult(
                False,
                f"Bluetooth controller recovery failed: {error}",
            )
        bus = self._bus
        dev = self._observer.get_by_mac(mac)
        if dev is None or bus is None:
            return BluetoothActionResult(False, "device not found")
        try:
            intro = await bus.introspect(BLUEZ_BUS, dev.path)
            iface = bus.get_proxy_object(
                BLUEZ_BUS,
                dev.path,
                intro,
            ).get_interface("org.bluez.Device1")
            await _await_with_timeout(
                iface.call_connect(),
                CONNECT_TIMEOUT_S,
                "org.bluez.Error.Failed",
                "connect-timeout",
            )
            if not await self._reconcile_accessories("bluetooth-connect"):
                return BluetoothActionResult(
                    True,
                    "connected; optional accessory refresh will retry at boot",
                )
            return BluetoothActionResult(True, "connected")
        except DBusError as e:
            return _device_action_error(e)

    async def disconnect(self, mac: str) -> BluetoothActionResult:
        try:
            await self._recover_bus_if_required()
        except SCAN_OPERATION_ERRORS as error:
            return BluetoothActionResult(
                False,
                f"Bluetooth controller recovery failed: {error}",
            )
        bus = self._bus
        dev = self._observer.get_by_mac(mac)
        if dev is None or bus is None:
            return BluetoothActionResult(False, "device not found")
        try:
            intro = await bus.introspect(BLUEZ_BUS, dev.path)
            iface = bus.get_proxy_object(
                BLUEZ_BUS,
                dev.path,
                intro,
            ).get_interface("org.bluez.Device1")
            await iface.call_disconnect()
            return BluetoothActionResult(True, "disconnected")
        except DBusError as e:
            return _device_action_error(e)

    async def forget(self, mac: str) -> BluetoothActionResult:
        """Remove a known device from BlueZ: its pair and link-key state, or
        the stale BLE cache record of one that is no longer paired."""
        from .adapter import remove_device  # lazy: test patch boundary (tests/test_bluetooth_engine.py)

        try:
            await remove_device(mac, self._adapter)
            result = BluetoothActionResult(True, "removed")
        except DBusError as error:
            result = _device_action_error(error)
        log_event(
            logger,
            "bluetooth.device_forget",
            address=mac,
            ok=result.ok,
            message=result.message,
            level=logging.INFO if result.ok else logging.WARNING,
        )
        if result.ok and not await self._reconcile_accessories("bluetooth-forget"):
            return BluetoothActionResult(
                True,
                f"{result.message}; optional accessory refresh will retry at boot",
            )
        return result

    # ---------- internals ----------

    async def _reconcile_accessories(self, reason: str) -> bool:
        try:
            await self._accessory_reconcile(reason)
            return True
        except ACCESSORY_RECONCILE_ERRORS as exc:
            log_event(
                logger,
                "bluetooth.accessory_reconcile_failed",
                reason=reason,
                err=str(exc),
                level=logging.WARNING,
            )
            return False

    async def _refresh_device(self, path: str) -> BluetoothDevice | None:
        """Re-read a device's properties from BlueZ."""
        if self._bus is None:
            return None
        try:
            intro = await self._bus.introspect(BLUEZ_BUS, path)
            props = self._bus.get_proxy_object(
                BLUEZ_BUS,
                path,
                intro,
            ).get_interface("org.freedesktop.DBus.Properties")
            all_props = await props.call_get_all("org.bluez.Device1")
            return BluetoothDevice.from_props(path, all_props)
        except DBusError:
            return None


# BlueZ >= 5.63 reports Device1.Connect failures as org.bluez.Error.Failed
# with the message set to a reason token rather than a distinct error name.
_NOT_ANSWERING = (
    "The device didn't answer. Make sure its Bluetooth is on and it's nearby."
)
_REFUSED = (
    "The device refused. If you removed JTS on the device, Forget it here "
    "and pair again."
)
_BUSY = "Bluetooth is busy. Try again in a moment."
_CONNECT_FAILURE_REASONS: dict[str, str] = {
    **dict.fromkeys(
        (
            "br-connection-page-timeout",
            "le-connection-abort-by-local",
            "connect-timeout",
            "br-connection-timeout",
            "le-connection-timeout",
        ),
        _NOT_ANSWERING,
    ),
    **dict.fromkeys(
        (
            "br-connection-refused",
            "br-connection-key-missing",
            "le-connection-refused",
            "br-connection-aborted-by-remote",
            "le-connection-abort-by-remote",
        ),
        _REFUSED,
    ),
    "br-connection-profile-unavailable": (
        "No usable profile between this speaker and the device. For a "
        "phone, check Bluetooth is on in Sources."
    ),
    "br-connection-busy": _BUSY,
    "br-connection-canceled": "Connection was cancelled.",
}

# Pre-5.63 pair/connect failures, still reported as their own error names.
_NAME_ERROR_REASONS: dict[str, str] = {
    "AuthenticationTimeout": (
        "Pairing took too long. Make sure the device is in range "
        "and in pair mode, then try again."
    ),
    "AuthenticationCanceled": "Pairing was cancelled.",
    "AuthenticationRejected": "Pairing was rejected by the device.",
    "AuthenticationFailed": "Pairing failed. The link key didn't match.",
    "ConnectionAttemptFailed": (
        "Could not connect. Try moving the device closer and retrying."
    ),
    "AlreadyExists": "This device is already paired.",
    "InProgress": _BUSY,
}


def _classify_dbus_error(err: BaseException) -> tuple[str, str | None]:
    """Map a DBusError to (user-facing message, BlueZ reason code)."""
    if not isinstance(err, DBusError):
        return str(err), None
    name = err.type or ""
    msg = str(err)
    if msg in _CONNECT_FAILURE_REASONS:
        return _CONNECT_FAILURE_REASONS[msg], msg
    short_name = name.rsplit(".", 1)[-1]
    if "AuthenticationTimeout" in name or "AuthenticationTimeout" in msg:
        short_name = "AuthenticationTimeout"
    if short_name in _NAME_ERROR_REASONS:
        return _NAME_ERROR_REASONS[short_name], short_name
    return msg or "Unknown bluetooth error.", None


def _device_action_error(err: DBusError) -> BluetoothActionResult:
    if err.type == "org.bluez.Error.NotReady" or str(err).endswith("adapter-not-powered"):
        return adapter_not_ready_result()
    message, code = _classify_dbus_error(err)
    return BluetoothActionResult(False, message, code)


__all__ = ["BluetoothEngine"]
