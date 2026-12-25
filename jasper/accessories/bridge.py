# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The jasper-input process: every accessory bridge in one interpreter.

Each bridge (the evdev HID bridge, the WiiM Remote 2 BLE mic adapter) is its
own supervised task, so a fault in one never stops the other (ADR-0225).
Volume bursts coalesce to at most one POST per 80 ms window. Each HID reader
re-arms on a bounded backoff and reports its state in the status file for
jasper-doctor.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import functools
import logging
import signal
import time
from typing import Any, Awaitable, Callable, Optional

from jasper.platform.control_client import (
    CONTROL_PORT, AsyncControlClient, ControlError, ControlResponse,
)
from jasper.platform.log_event import log_event

# Linux-only modules (pyudev, evdev) are imported inside the HID bridge, so the rest of this
# module loads on dev hosts.

from .constants import WIIM_REMOTE_2_SOURCE_ID
from .mic_env import DEFAULT_ACCESSORY_ADAPTER_PLAN_FILE, read_accessory_mic_sources
from .registry import (
    KNOWN_PROFILES,
    HoldAction,
    KeyAction,
    RemoteProfile,
    TapAction,
    lookup,
    lookup_by_name,
)
from .status import STATUS_PATH, MicLink
from .supervisor import Bridge, Detail, Publish, supervise
from jasper.platform.logging_setup import configure_logging

logger = logging.getLogger(__name__)


def default_control_url() -> str:
    """jasper-control on the same Pi; the bridge is a host-side caller."""
    return f"http://127.0.0.1:{CONTROL_PORT}"


# At 20 Hz detents (the VK-01's fast-spin rate) this collapses ~2 events into one
# HTTP call.
COALESCE_WINDOW_SEC = 0.08
HOLD_REPEAT_INITIAL_DELAY_SEC = 0.30
HOLD_REPEAT_INTERVAL_SEC = 0.16
HOLD_START_RETRY_SEC = 0.20

# Re-arm delay for a reader that ended, doubling to the ceiling so a device that
# dies at every open costs one wakeup per 30 s on the Pi Zero 2 W's single core
# rather than a spin. Reset once a reader outlives the ceiling. Remove when the
# reader can prove its own liveness to the supervisor.
READER_REARM_SEC = 1.0
READER_REARM_MAX_SEC = 30.0
# udev fires "add" before the kernel finishes wiring up /dev/input/event*, so the
# node is retried at 0.1, 0.2, 0.4, 0.8 and 1.6 s.
UDEV_SETTLE_SEC = 0.1
UDEV_SETTLE_ATTEMPTS = 5
# Headroom for a hot-plug storm (a flaky hub cycling power) during one "add" that
# waits out the settle ladder above (~3.1 s). Past it, events are dropped and
# counted.
UDEV_QUEUE_MAXSIZE = 32
# Caps how stale the published drop count can get during a drop storm.
UDEV_DROP_PUBLISH_MIN_INTERVAL_SEC = 1.0


def _doubled(delay: float, cap: float = float("inf")) -> float:
    """The next rung of a doubling backoff ladder, held at `cap`."""
    return min(delay * 2, cap)


# (method, path, body-dict-or-None) -> ControlResponse.
Poster = Callable[[str, str, Optional[dict]], Awaitable[ControlResponse]]


class _Coalescer:
    """Sums one key's `delta_percent` into one HTTP POST per window.

    The first event starts the timer; later events don't push it out. Hits that
    arrive while the POST is in flight are flushed by the same task after another
    window."""

    def __init__(
        self,
        post: Poster,
        action: KeyAction,
        device_name: str,
        profile_id: str | None = None,
    ) -> None:
        self._post = post
        self._path = action.path
        self._per_hit_delta = int(action.body.get("delta_percent", 0))
        self._device_name = device_name
        self._profile_id = profile_id
        self._pending = 0
        self._flush: asyncio.Task | None = None

    def hit(self) -> None:
        self._pending += self._per_hit_delta
        if self._flush is None or self._flush.done():
            self._flush = asyncio.create_task(self._flush_loop())

    async def _flush_loop(self) -> None:
        while True:
            try:
                await asyncio.sleep(COALESCE_WINDOW_SEC)
            except asyncio.CancelledError:
                return
            delta = self._pending
            self._pending = 0
            if delta == 0:
                return
            try:
                resp = await self._post(
                    "POST", self._path, {"delta_percent": delta},
                )
                fields = {
                    "device": self._device_name,
                    "delta": f"{delta:+d}",
                    "status": resp.status,
                }
                if self._profile_id:
                    fields["profile"] = self._profile_id
                log_event(logger, "knob.adjust", fields=fields)
            except ControlError as e:
                fields = {
                    "device": self._device_name,
                    "delta": f"{delta:+d}",
                    "err": str(e),
                }
                if self._profile_id:
                    fields["profile"] = self._profile_id
                log_event(
                    logger, "knob.adjust.failed",
                    level=logging.WARNING, fields=fields,
                )
            if self._pending == 0:
                return


async def _post_once(
    post: Poster,
    action: KeyAction,
    device_name: str,
    key_name: str,
    profile_id: str | None = None,
    *,
    emit_log: bool = True,
) -> ControlResponse | None:
    try:
        resp = await post(
            action.method,
            action.path,
            action.body or None,
        )
        if emit_log:
            _log_key_action(
                "knob.action",
                action,
                device_name,
                key_name,
                profile_id,
                status=resp.status,
            )
        return resp
    except ControlError as e:
        if emit_log:
            _log_key_action(
                "knob.action.failed",
                action,
                device_name,
                key_name,
                profile_id,
                err=str(e),
                level=logging.WARNING,
            )
        return None


def _log_key_action(
    event: str,
    action: KeyAction | None,
    device_name: str,
    key_name: str,
    profile_id: str | None,
    *,
    status: int | None = None,
    err: str | None = None,
    count: int | None = None,
    level: int = logging.INFO,
) -> None:
    fields: dict[str, Any] = {
        "device": device_name,
        "key": key_name,
    }
    if count is not None:
        fields["count"] = count
    if action is not None:
        fields["path"] = action.path
    if status is not None:
        fields["status"] = status
    if err is not None:
        fields["err"] = err
    if profile_id:
        fields["profile"] = profile_id
    log_event(logger, event, level=level, fields=fields)


def _is_retryable_hold_start(action: KeyAction, resp: ControlResponse | None) -> bool:
    if not (
        action.method == "POST"
        and action.path == "/session/start"
        and resp is not None
    ):
        return False
    if resp.status == 409:
        return True
    if resp.status == 503:
        # A press within ~2 s of a jasper-voice restart, before its control socket
        # exists. jasper/platform/uds.py's own connect retry absorbs the common
        # case, and each POST here spends that budget before it answers 503. Keyed
        # on the structured reason, so a genuine refusal
        # (CAP/PAUSED/MUTED/MEASURING) is left alone.
        try:
            body = resp.json()
        except ValueError:
            return False
        return (
            isinstance(body, dict)
            and body.get("reason") == "voice_daemon_unreachable"
        )
    return False


class _HoldController:
    """Press/release dispatcher for HoldAction.

    A press can arrive while the previous voice turn is still closing, so START is
    retried for as long as the key stays held. A release sends END only when
    START succeeded, so a quick press during a busy turn is a no-op rather than a
    stray 409.
    """

    def __init__(
        self,
        post: Poster,
        action: HoldAction,
        device_name: str,
        key_name: str,
        profile_id: str | None = None,
    ) -> None:
        self._post = post
        self._action = action
        self._device_name = device_name
        self._key_name = key_name
        self._profile_id = profile_id
        self._pressed = False
        self._started = False
        self._released = asyncio.Event()
        self._start_task: asyncio.Task | None = None

    async def press(self) -> None:
        if self._pressed:
            return
        self._pressed = True
        self._started = False
        self._released.clear()
        resp = await _post_once(
            self._post,
            self._action.on_press,
            self._device_name,
            self._key_name,
            self._profile_id,
        )
        if resp is not None and resp.ok:
            self._started = True
            return
        if resp is None or not _is_retryable_hold_start(self._action.on_press, resp):
            return
        _log_key_action(
            "knob.hold.retry",
            self._action.on_press,
            self._device_name,
            self._key_name,
            self._profile_id,
            status=resp.status,
        )
        self._start_task = asyncio.create_task(self._retry_until_ready())

    async def release(self) -> None:
        if not self._pressed and not self._started:
            return
        self._pressed = False
        self._released.set()
        if self._start_task is not None:
            try:
                await self._start_task
            except asyncio.CancelledError:
                pass
            self._start_task = None
        if self._started:
            await _post_once(
                self._post,
                self._action.on_release,
                self._device_name,
                self._key_name,
                self._profile_id,
            )
            self._started = False

    async def _retry_until_ready(self) -> None:
        while self._pressed:
            try:
                await asyncio.wait_for(
                    self._released.wait(),
                    timeout=HOLD_START_RETRY_SEC,
                )
            except asyncio.TimeoutError:
                pass
            else:
                return
            if not self._pressed:
                return
            resp = await _post_once(
                self._post,
                self._action.on_press,
                self._device_name,
                self._key_name,
                self._profile_id,
                emit_log=False,
            )
            if resp is not None and resp.ok:
                _log_key_action(
                    "knob.action",
                    self._action.on_press,
                    self._device_name,
                    self._key_name,
                    self._profile_id,
                    status=resp.status,
                )
                self._started = True
                return
            if not _is_retryable_hold_start(self._action.on_press, resp):
                return


class _RepeatController:

    def __init__(self, coalescer: _Coalescer) -> None:
        self._coalescer = coalescer
        self._pressed = False
        self._task: asyncio.Task | None = None

    @property
    def pressed(self) -> bool:
        return self._pressed

    def press(self) -> None:
        self._coalescer.hit()
        if self._pressed:
            return
        self._pressed = True
        self._task = asyncio.create_task(self._repeat_loop())

    async def release(self) -> None:
        self._pressed = False
        if self._task is None:
            return
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass
        self._task = None

    async def _repeat_loop(self) -> None:
        try:
            await asyncio.sleep(HOLD_REPEAT_INITIAL_DELAY_SEC)
            while self._pressed:
                self._coalescer.hit()
                await asyncio.sleep(HOLD_REPEAT_INTERVAL_SEC)
        except asyncio.CancelledError:
            return


class _TapCounter:
    """Counts consecutive presses of one key and fires the matching HTTP call
    after the quiescence window, or at once on the third tap: there is no
    quadruple tap to wait for.

    The count is snapshotted before the HTTP call, so a late hit() can't change
    what is in flight; a hit() after the snapshot starts a fresh sequence.
    """

    def __init__(
        self,
        post: Poster,
        action: TapAction,
        device_name: str,
        key_name: str,
        profile_id: str | None = None,
    ) -> None:
        self._post = post
        self._action = action
        self._device_name = device_name
        self._key_name = key_name
        self._profile_id = profile_id
        self._window_sec = action.window_ms / 1000.0
        self._count = 0
        self._timer: asyncio.Task | None = None
        # asyncio holds tasks weakly; an unreferenced one can be collected
        # mid-await.
        self._dispatches: set[asyncio.Task] = set()

    def hit(self) -> None:
        self._count += 1
        if self._timer is not None and not self._timer.done():
            self._timer.cancel()
        if self._count >= 3:
            count = self._count
            self._count = 0
            self._track(asyncio.create_task(self._dispatch(count)))
            return
        self._timer = asyncio.create_task(self._fire_after_delay())

    def _track(self, task: asyncio.Task) -> None:
        self._dispatches.add(task)
        task.add_done_callback(self._dispatches.discard)

    async def _fire_after_delay(self) -> None:
        try:
            await asyncio.sleep(self._window_sec)
        except asyncio.CancelledError:
            return
        count = self._count
        self._count = 0
        await self._dispatch(count)

    async def _dispatch(self, count: int) -> None:
        target: KeyAction | None
        if count == 1:
            target = self._action.on_single
        elif count == 2:
            target = self._action.on_double
        else:  # count >= 3
            target = self._action.on_triple
        if target is None:
            # Logged, so the operator sees that taps register but the gesture has
            # no mapping for this device.
            _log_key_action(
                "knob.tap.unmapped",
                None,
                self._device_name,
                self._key_name,
                self._profile_id,
                count=count,
            )
            return
        try:
            resp = await self._post(
                target.method,
                target.path,
                target.body or None,
            )
            _log_key_action(
                "knob.tap",
                target,
                self._device_name,
                self._key_name,
                self._profile_id,
                count=count,
                status=resp.status,
            )
        except ControlError as e:
            _log_key_action(
                "knob.tap.failed",
                target,
                self._device_name,
                self._key_name,
                self._profile_id,
                count=count,
                err=str(e),
                level=logging.WARNING,
            )


def _key_name(code: int) -> str:
    from evdev import ecodes  # type: ignore

    name = ecodes.keys.get(code, code)
    if isinstance(name, (list, tuple)):  # multiple aliases — pick a stable key name
        key_names = [n for n in name if isinstance(n, str) and n.startswith("KEY_")]
        name = key_names[0] if key_names else name[0]
    return str(name)


async def _read_device(
    device_path: str,
    device: RemoteProfile,
    post: Poster,
) -> None:
    """Exits cleanly on unplug (OSError) or cancellation."""
    from evdev import InputDevice, ecodes  # type: ignore

    try:
        dev = InputDevice(device_path)
    except OSError as e:
        log_event(
            logger,
            "knob.open.failed",
            level=logging.WARNING,
            device=device.name,
            profile=device.id,
            path=device_path,
            err=str(e),
        )
        return

    # Log the kernel-reported vid/pid, not the registry's USB IDs: a BT-paired
    # accessory reports different ones. bustype: 3=USB, 5=BLUETOOTH.
    transport = {3: "usb", 5: "bt"}.get(dev.info.bustype, f"bus={dev.info.bustype:#x}")
    log_event(
        logger,
        "knob.open",
        device=device.name,
        profile=device.id,
        path=device_path,
        transport=transport,
        vid=f"{dev.info.vendor:04x}",
        pid=f"{dev.info.product:04x}",
    )

    coalescers: dict[int, _Coalescer] = {}
    repeaters: dict[int, _RepeatController] = {}
    tap_counters: dict[int, _TapCounter] = {}
    hold_controllers: dict[int, _HoldController] = {}
    tasks: set[asyncio.Task] = set()  # retain non-coalescing dispatch tasks

    try:
        async for ev in dev.async_read_loop():
            if ev.type != ecodes.EV_KEY:
                continue
            action = device.keymap.get(ev.code)
            if action is None:
                continue
            key_name = _key_name(ev.code)
            if isinstance(action, HoldAction):
                if ev.value == 1:
                    controller = hold_controllers.get(ev.code)
                    if controller is None:
                        controller = _HoldController(
                            post, action, device.name, key_name, device.id,
                        )
                        hold_controllers[ev.code] = controller
                    await controller.press()
                elif ev.value == 0:
                    controller = hold_controllers.get(ev.code)
                    if controller is not None:
                        await controller.release()
                else:
                    continue
                continue
            if isinstance(action, TapAction):
                if ev.value != 1:  # taps are press-only; ignore release + autorepeat
                    continue
                tc = tap_counters.get(ev.code)
                if tc is None:
                    tc = _TapCounter(
                        post, action, device.name, key_name, device.id,
                    )
                    tap_counters[ev.code] = tc
                tc.hit()
            elif action.coalesce:
                if ev.value not in (0, 1, 2):  # press/repeat/release only
                    continue
                cz = coalescers.get(ev.code)
                if cz is None:
                    cz = _Coalescer(post, action, device.name, device.id)
                    coalescers[ev.code] = cz
                repeater = repeaters.get(ev.code)
                if repeater is None:
                    repeater = _RepeatController(cz)
                    repeaters[ev.code] = repeater
                if ev.value == 1:
                    repeater.press()
                elif ev.value == 0:
                    await repeater.release()
                elif not repeater.pressed:
                    # Some devices emit EV_KEY repeat without a visible press
                    # edge.
                    cz.hit()
            else:
                if ev.value != 1:  # press only; ignore release + autorepeat
                    continue
                t = asyncio.create_task(_post_once(
                    post, action, device.name, key_name, device.id,
                ))
                tasks.add(t)
                t.add_done_callback(tasks.discard)
    except OSError as e:
        # Unplugged or out of BT range; the supervisor rediscovers it on the next
        # "add" udev event.
        log_event(
            logger,
            "knob.close",
            device=device.name,
            profile=device.id,
            reason=str(e),
        )
    finally:
        for repeater in list(repeaters.values()):
            await repeater.release()
        for controller in list(hold_controllers.values()):
            await controller.release()
        repeaters.clear()
        hold_controllers.clear()
        try:
            dev.close()
        except Exception:  # noqa: BLE001
            pass


class _ReaderHealth:
    """Per-device reader liveness, published in the HID bridge's status entry
    (``readers``): the bridge coroutine stays healthy, with no ``last_error``,
    while every reader under it is dead."""

    def __init__(self) -> None:
        self.devices: dict[str, dict[str, Any]] = {}
        # A mutable container, not an int: `register`'s one-time merge into the
        # supervisor's health dict must keep sharing this object.
        self.udev_queue: dict[str, int] = {"dropped": 0}
        self._publish: Publish = lambda: None
        self._udev_drop_last_publish = 0.0

    def register(self, publish: Publish) -> dict[str, Any]:
        self._publish = publish
        return {"readers": self.devices, "udev_queue": self.udev_queue}

    def opened(self, path: str, profile: str) -> None:
        entry = self.devices.get(path)
        if entry is None:
            self.devices[path] = {
                "profile": profile,
                "state": "open",
                "restarts": 0,
                "last_error": None,
            }
        else:
            entry.update(
                profile=profile,
                state="open",
                last_error=None,
                restarts=entry["restarts"] + 1,
            )
        log_event(logger, "knob.opened", path=path, profile=profile)
        self._publish()

    def udev_event_dropped(self) -> None:
        """Count one dropped udev event.

        Runs on the loop thread the queue bound protects, so it must not do the
        synchronous write of a normal publish each time. The count rides on the
        next publish; this forces at most one per
        `UDEV_DROP_PUBLISH_MIN_INTERVAL_SEC`.
        """
        self.udev_queue["dropped"] += 1
        now = time.monotonic()
        if now - self._udev_drop_last_publish >= UDEV_DROP_PUBLISH_MIN_INTERVAL_SEC:
            self._udev_drop_last_publish = now
            self._publish()

    def ended(self, path: str, state: str, error: str | None = None) -> None:
        entry = self.devices.get(path)
        if entry is None:
            return
        entry.update(state=state, last_error=error)
        self._publish()

    def removed(self, path: str) -> None:
        """Publish the unplug once, then drop the entry: a replug must open a
        fresh reader rather than increment `restarts`, which counts failures, and
        the map must stay bounded by what is attached."""
        self.ended(path, "removed")
        self.devices.pop(path, None)


async def _run_hid_bridge(control_url: str, readers: _ReaderHealth) -> None:
    """Find known HID accessories at startup, then watch udev for hot-plug. One
    supervisor task per attached device."""
    import pyudev  # lazy: Linux-only
    from evdev import InputDevice, list_devices  # type: ignore

    ctx = pyudev.Context()
    monitor = pyudev.Monitor.from_netlink(ctx)
    monitor.filter_by("input")

    active: dict[str, asyncio.Task] = {}
    post = AsyncControlClient(control_url).request

    async def _supervise_reader(path: str, entry: RemoteProfile) -> None:
        delay = READER_REARM_SEC
        loop = asyncio.get_running_loop()
        while True:
            readers.opened(path, entry.id)
            started = loop.time()
            try:
                await _read_device(path, entry, post)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — a dead reader is a dead knob
                err: str | None = type(exc).__name__
                log_event(
                    logger,
                    "knob.reader_died",
                    level=logging.WARNING,
                    device=entry.name,
                    profile=entry.id,
                    path=path,
                    error=err,
                    err=str(exc),
                )
            else:
                err = None
            readers.ended(path, "died", err)
            if loop.time() - started >= READER_REARM_MAX_SEC:
                delay = READER_REARM_SEC
            await asyncio.sleep(delay)
            delay = _doubled(delay, READER_REARM_MAX_SEC)

    def _maybe_start(path: str) -> bool:
        """False only when the node could not be opened at all, a settle race worth
        retrying."""
        try:
            dev = InputDevice(path)
        except OSError:
            return False
        vid, pid = dev.info.vendor, dev.info.product
        name = dev.name or ""
        try:
            dev.close()
        except Exception:  # noqa: BLE001
            pass
        # BT-HID falls back to a name match: the same device often advertises other
        # USB IDs over BLE (the VK-01 reuses Apple Magic Mouse IDs 05AC:022C).
        entry = lookup(vid, pid) or lookup_by_name(name)
        if entry is None:
            return True
        existing = active.get(path)
        if existing is not None and not existing.done():
            return True
        active[path] = asyncio.create_task(_supervise_reader(path, entry))
        return True

    async def _start_when_settled(path: str) -> None:
        delay = UDEV_SETTLE_SEC
        for _ in range(UDEV_SETTLE_ATTEMPTS):
            await asyncio.sleep(delay)
            if _maybe_start(path):
                return
            delay = _doubled(delay)
        log_event(
            logger,
            "knob.open.failed",
            level=logging.WARNING,
            path=path,
            err="node never became openable",
        )

    for path in list_devices():
        _maybe_start(path)

    if not active:
        log_event(
            logger,
            "knob.bridge.idle",
            note="no known accessories attached; waiting for hot-plug",
            known=", ".join(d.name for d in KNOWN_PROFILES),
        )

    loop = asyncio.get_running_loop()
    events: asyncio.Queue = asyncio.Queue(maxsize=UDEV_QUEUE_MAXSIZE)

    def _enqueue(action: str, node: str) -> None:
        try:
            events.put_nowait((action, node))
        except asyncio.QueueFull:
            readers.udev_event_dropped()

    def _udev_cb(action: str, dev: pyudev.Device) -> None:
        node = dev.device_node
        if node and node.startswith("/dev/input/event"):
            loop.call_soon_threadsafe(_enqueue, action, node)

    observer = pyudev.MonitorObserver(monitor, _udev_cb)
    observer.start()

    try:
        while True:
            action, node = await events.get()
            if action == "add":
                await _start_when_settled(node)
            elif action == "remove":
                task = active.pop(node, None)
                if task is not None:
                    task.cancel()
                    readers.removed(node)
                    log_event(logger, "knob.removed", path=node)
    finally:
        observer.stop()
        for task in active.values():
            task.cancel()
        # Awaited, not just cancelled: a reader's own finally closes the evdev fd
        # and releases whatever button is held.
        await asyncio.gather(*active.values(), return_exceptions=True)


async def _run_wiim_remote_mic(link: MicLink) -> None:
    from .wiim_remote_mic import MicAdapterConfig, run  # lazy: import cost, dbus-next and the ADPCM decoder wait for a paired WiiM Remote 2

    await run(MicAdapterConfig(), link)


MicAdapter = Callable[[MicLink], Awaitable[None]]

# Manual mic source id (as the adapter plan names it) -> the adapter that
# produces it inside this process, run as the bridge of the same name.
MIC_ADAPTERS: dict[str, MicAdapter] = {
    WIIM_REMOTE_2_SOURCE_ID: _run_wiim_remote_mic,
}


def _published_mic_adapters(
    plan_file: str = DEFAULT_ACCESSORY_ADAPTER_PLAN_FILE,
) -> dict[str, MicAdapter]:
    """The adapters jasper-accessory-reconcile's plan names (ADR-0372).

    An unreadable or corrupt file means "no accessory mic": the HID bridge in this
    process carries volume and push-to-talk, and must start whatever the mic half
    says.
    """
    try:
        sources = read_accessory_mic_sources(plan_file)
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        log_event(
            logger,
            "accessory.mic_sources_unreadable",
            level=logging.WARNING,
            err=f"{type(exc).__name__}: {exc}",
        )
        return {}
    return {
        source: MIC_ADAPTERS[source]
        for source in sources
        if source in MIC_ADAPTERS
    }


async def _run_bridges(control_url: str, status_path: str = STATUS_PATH) -> None:
    readers = _ReaderHealth()
    bridges: dict[str, Bridge] = {
        "hid": lambda: _run_hid_bridge(control_url, readers),
    }
    details: dict[str, Detail] = {"hid": readers.register}
    for source, adapter in _published_mic_adapters().items():
        link = MicLink()
        bridges[source] = functools.partial(adapter, link)
        details[source] = link.register
    # Cancel on the signal: every pair/forget try-restarts this unit, and the
    # bridges' cleanup (GATT StopNotify, the udev observer thread, evdev fds) only
    # runs if asyncio unwinds them. NotImplementedError: not every loop carries
    # signal handlers.
    current = asyncio.current_task()
    loop = asyncio.get_running_loop()
    if current is not None:
        for sig in (signal.SIGINT, signal.SIGTERM):
            with contextlib.suppress(NotImplementedError):
                loop.add_signal_handler(sig, current.cancel)
    log_event(logger, "accessory.bridges_started", bridges=",".join(bridges))
    try:
        await supervise(bridges, status_path=status_path, details=details)
    except asyncio.CancelledError:
        log_event(logger, "accessory.bridges_stopped")


def main() -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Run the accessory bridges: HID key events into jasper-control "
            "HTTP calls, plus any published accessory mic adapter."
        ),
    )
    control_url = default_control_url()
    parser.add_argument(
        "--control-url", default=control_url,
        help=f"jasper-control base URL (default {control_url})",
    )
    parser.add_argument(
        "--log-level", default="INFO",
        help="Python logging level (default INFO).",
    )
    args = parser.parse_args()

    configure_logging(level=getattr(logging, args.log_level.upper(), logging.INFO))

    try:
        asyncio.run(_run_bridges(args.control_url))
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
