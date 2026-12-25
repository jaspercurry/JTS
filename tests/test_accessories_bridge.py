# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import asyncio
import json
import logging
import math
import signal
import sys
import types
from typing import List, Optional

import pytest

from jasper.accessories import bridge as bridge_mod, supervisor
from jasper.accessories.bridge import (
    COALESCE_WINDOW_SEC, _Coalescer, _post_once, _read_device, _TapCounter,
)
from jasper.accessories.registry import (
    KNOWN_PROFILES,
    HoldAction,
    KeyAction,
    RemoteIdentity,
    RemoteProfile,
    TapAction,
)
from jasper.accessories import status as accessory_status
from jasper.accessories.mic_env import ADAPTER_PLAN_HEADER, render_manual_mic_env
from jasper.accessories.status import snapshot
from jasper.accessories.supervisor import supervise
from jasper.platform.control_client import ControlError, ControlResponse

from ._async_wait import wait_until


# Window short enough that tests finish quickly but long enough that
# the asyncio scheduler can resolve event ordering deterministically.
WINDOW_MS = 30
WINDOW_SEC = WINDOW_MS / 1000.0


def _recording_poster(calls: List[str]):
    async def post(method: str, path: str, body: Optional[dict]) -> ControlResponse:
        calls.append(path)
        return ControlResponse(200, b"")

    return post


def _tap_counter(calls, **mapped):
    action = TapAction(
        **{f"on_{count}": KeyAction("POST", path, {}) for count, path in mapped.items()},
        window_ms=WINDOW_MS,
    )
    return _TapCounter(_recording_poster(calls), action, "fake", "KEY_FAKE")


_TOGGLE, _NEXT, _PREVIOUS = "/transport/toggle", "/transport/next", "/transport/previous"


@pytest.mark.parametrize(
    ("bursts", "expected"),
    [
        ([1], [_TOGGLE]),
        ([2], [_NEXT]),
        # Taps spaced past the window are separate gestures.
        ([1, 1], [_TOGGLE, _TOGGLE]),
        ([2, 1], [_NEXT, _TOGGLE]),
    ],
)
async def test_a_tap_burst_commits_its_own_action_after_the_window(bursts, expected):
    calls: List[str] = []
    tc = _tap_counter(calls, single=_TOGGLE, double=_NEXT, triple=_PREVIOUS)
    for taps in bursts:
        before = list(calls)
        for _ in range(taps):
            tc.hit()
            await asyncio.sleep(WINDOW_SEC / 4)
        assert calls == before
        await asyncio.sleep(WINDOW_SEC * 2)
    assert calls == expected


async def test_a_third_tap_commits_at_once_and_a_fourth_starts_again():
    calls: List[str] = []
    tc = _tap_counter(calls, single=_TOGGLE, double=_NEXT, triple=_PREVIOUS)
    for _ in range(3):
        tc.hit()
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert calls == [_PREVIOUS]
    tc.hit()
    await asyncio.sleep(WINDOW_SEC * 2)
    assert calls == [_PREVIOUS, _TOGGLE]


async def test_unmapped_tap_count_is_silent():
    calls: List[str] = []
    tc = _tap_counter(calls, single="/foo", triple="/baz")
    tc.hit()
    tc.hit()
    await asyncio.sleep(WINDOW_SEC * 2)
    assert calls == []


async def test_http_error_does_not_break_subsequent_taps():
    """If one dispatch fails (jasper-control down → ControlError), the
    counter must keep working for later taps. We've been bitten by "one
    failure poisons the supervisor" in async code before."""
    calls: List[str] = []
    state = {"fail_next": True}

    async def post(method: str, path: str, body: Optional[dict]) -> ControlResponse:
        calls.append(path)
        if state["fail_next"]:
            state["fail_next"] = False
            # jasper-control is down: the control client raises ControlError
            # when the localhost connect is refused. The bridge catches it
            # via `except ControlError`. Must not crash the reader task.
            raise ControlError("simulated: jasper-control down")
        return ControlResponse(200, b"")

    action = TapAction(
        on_single=KeyAction("POST", "/transport/toggle", {}),
        window_ms=WINDOW_MS,
    )
    tc = _TapCounter(post, action, "fake", "KEY_FAKE")
    tc.hit()
    await asyncio.sleep(WINDOW_SEC * 2)
    # First fired and was caught — call recorded, no exception.
    assert calls == ["/transport/toggle"]
    # Second works.
    tc.hit()
    await asyncio.sleep(WINDOW_SEC * 2)
    assert calls == ["/transport/toggle", "/transport/toggle"]


async def test_post_once_failure_emits_canonical_event(caplog):
    """Pin the migrated knob.action.failed emit: the canonical
    log_event helper must render the device/key/err fields in logfmt,
    quoting the free-text error (spaces + colon force quoting)."""

    async def post(method: str, path: str, body: Optional[dict]) -> ControlResponse:
        raise ControlError("simulated: jasper-control down")

    action = KeyAction("POST", "/mic/mute", {})
    with caplog.at_level(logging.WARNING, logger="jasper.accessories.bridge"):
        await _post_once(post, action, "fake", "KEY_MUTE")
    assert caplog.records[-1].getMessage() == (
        'event=knob.action.failed device=fake key=KEY_MUTE '
        'path=/mic/mute err="simulated: jasper-control down"'
    )


# A device label is an untrusted, host-provided string (the kernel's
# device name, which a BT accessory can advertise with spaces). The
# `+`-signed coalesced delta is the most plausible byte-diff site if a
# future refactor changed the render. Both get pinned below.
_SPACED_DEVICE = "Anti cater VK-01"


async def test_coalescer_adjust_emits_canonical_event(caplog):
    """Pin the migrated knob.adjust emit (success path in _Coalescer):
    the untrusted device label is quoted because it contains spaces,
    and the signed delta renders unquoted as a bare `+N` token."""
    calls: List[str] = []

    async def post(method: str, path: str, body: Optional[dict]) -> ControlResponse:
        calls.append(path)
        return ControlResponse(200, b"")

    action = KeyAction(
        "POST", "/volume/adjust", {"delta_percent": 2}, coalesce=True,
    )
    cz = _Coalescer(post, action, _SPACED_DEVICE)
    with caplog.at_level(logging.INFO, logger="jasper.accessories.bridge"):
        cz.hit()
        cz.hit()
        # Wait past the coalesce window so the deferred flush fires.
        await asyncio.sleep(COALESCE_WINDOW_SEC * 2)
    assert calls == ["/volume/adjust"]
    assert caplog.records[-1].getMessage() == (
        'event=knob.adjust device="Anti cater VK-01" delta=+4 status=200'
    )


async def test_coalescer_flush_timer_is_not_pushed_out_by_burst(monkeypatch):
    """A second hit shortly before the window ends should join the
    first batch without delaying it."""
    monkeypatch.setattr(bridge_mod, "COALESCE_WINDOW_SEC", 0.05)
    calls: List[int] = []

    async def post(method: str, path: str, body: Optional[dict]) -> ControlResponse:
        calls.append(body["delta_percent"])
        return ControlResponse(200, b"")

    action = KeyAction(
        "POST", "/volume/adjust", {"delta_percent": 2}, coalesce=True,
    )
    cz = _Coalescer(post, action, "WiiM Remote 2")
    cz.hit()
    await asyncio.sleep(0.04)
    cz.hit()
    # Total time is past the first hit's window, but before the old
    # idle-after-second-hit deadline. This should already have moved.
    await asyncio.sleep(0.03)
    assert calls == [4]


async def test_coalescer_flushes_hits_that_arrive_during_post(monkeypatch):
    """If the control HTTP call is slow, hits during that POST must not
    be stranded forever behind the in-flight flush task."""
    monkeypatch.setattr(bridge_mod, "COALESCE_WINDOW_SEC", 0.01)
    calls: List[int] = []
    first_post_started = asyncio.Event()
    release_first_post = asyncio.Event()

    async def post(method: str, path: str, body: Optional[dict]) -> ControlResponse:
        calls.append(body["delta_percent"])
        if len(calls) == 1:
            first_post_started.set()
            await release_first_post.wait()
        return ControlResponse(200, b"")

    action = KeyAction(
        "POST", "/volume/adjust", {"delta_percent": 2}, coalesce=True,
    )
    cz = _Coalescer(post, action, "WiiM Remote 2")
    cz.hit()
    await asyncio.wait_for(first_post_started.wait(), timeout=1.0)
    cz.hit()
    cz.hit()
    release_first_post.set()
    await asyncio.sleep(0.03)
    assert calls == [2, 4]


async def test_tap_failure_emits_canonical_event(caplog):
    """Pin the migrated knob.tap.failed emit: the untrusted device
    label and free-text error are both quoted (spaces force quoting),
    proving the dispatch-error path no longer corrupts logfmt."""

    async def post(method: str, path: str, body: Optional[dict]) -> ControlResponse:
        raise ControlError("simulated: jasper-control down")

    action = TapAction(
        on_single=KeyAction("POST", "/transport/toggle", {}),
        window_ms=WINDOW_MS,
    )
    tc = _TapCounter(post, action, _SPACED_DEVICE, "KEY_FAKE")
    with caplog.at_level(logging.WARNING, logger="jasper.accessories.bridge"):
        tc.hit()
        await asyncio.sleep(WINDOW_SEC * 2)
    assert caplog.records[-1].getMessage() == (
        'event=knob.tap.failed device="Anti cater VK-01" key=KEY_FAKE '
        'count=1 path=/transport/toggle '
        'err="simulated: jasper-control down"'
    )


def _install_fake_evdev(monkeypatch, *, input_device, devices: tuple = ()) -> None:
    """Inject a minimal fake `evdev` module so _read_device imports
    cleanly on dev hosts that lack the Linux-only package.
    """
    fake = types.ModuleType("evdev")
    fake.InputDevice = input_device
    fake.list_devices = lambda: list(devices)
    ecodes = types.SimpleNamespace(EV_KEY=1, keys={})
    fake.ecodes = ecodes
    monkeypatch.setitem(sys.modules, "evdev", fake)


def _profile(
    *,
    name: str = "WiiM Remote 2",
    vendor_id: int = 0x2717,
    product_id: int = 0x32B9,
    keymap: dict[int, KeyAction | TapAction | HoldAction],
    profile_id: str = "test_remote",
) -> RemoteProfile:
    return RemoteProfile(
        id=profile_id,
        name=name,
        identity=RemoteIdentity(usb_ids=((vendor_id, product_id),)),
        keymap=keymap,
    )


_HOLD = HoldAction(
    on_press=KeyAction("POST", "/session/start", {}),
    on_release=KeyAction("POST", "/session/end", {}),
)
_VOLUME = KeyAction("POST", "/volume/adjust", {"delta_percent": 2}, coalesce=True)
_START, _END = ("POST", "/session/start", None), ("POST", "/session/end", None)
_OK = ControlResponse(200, b"")
_BUSY = ControlResponse(409, b'{"result":"BUSY"}')
_VOICE_DOWN = ControlResponse(503, b'{"error":"x","reason":"voice_daemon_unreachable"}')
_CAP = ControlResponse(503, b'{"result":"CAP"}')


async def _play_key(monkeypatch, action, script, reply) -> None:
    """Run one key through the real reader: ints are event values, floats are
    waits, an exception ends the read loop."""
    class _FakeDev:
        name = "WiiM Remote 2"
        info = types.SimpleNamespace(bustype=5, vendor=0x2717, product=0x32B9)

        def __init__(self, _path):
            pass

        async def async_read_loop(self):
            for step in script:
                if isinstance(step, Exception):
                    raise step
                if isinstance(step, float):
                    await asyncio.sleep(step)
                    continue
                yield types.SimpleNamespace(type=1, code=217, value=step)
                await asyncio.sleep(0)

        def close(self):
            pass

    _install_fake_evdev(monkeypatch, input_device=_FakeDev)
    await _read_device("/dev/input/event9", _profile(keymap={217: action}), reply)
    await asyncio.sleep(0)


@pytest.mark.parametrize(
    ("script", "replies", "expected"),
    [
        ([1, 2, 0], [], [_START, _END]),
        ([1, OSError("unplugged while held")], [], [_START, _END]),
        ([1, 0.03, 0], [_BUSY], [_START, _START, _END]),
        ([1, 0.03, 0], [_VOICE_DOWN], [_START, _START, _END]),
        # A start that never landed is not ended.
        ([1, 0], [_BUSY], [_START]),
        # A refusal that a retry cannot fix is asked once.
        ([1, 0.03, 0], [_CAP] * 9, [_START]),
    ],
    ids=["autorepeat", "disconnect", "busy", "voice_restarting", "never_landed", "spend_cap"],
)
async def test_a_held_key_starts_and_ends_one_session(monkeypatch, script, replies, expected):
    monkeypatch.setattr(bridge_mod, "HOLD_START_RETRY_SEC", 0.01)
    calls: list[tuple] = []

    async def post(*call) -> ControlResponse:
        calls.append(call)
        return replies[len(calls) - 1] if len(calls) <= len(replies) else _OK

    await _play_key(monkeypatch, _HOLD, script, post)
    assert calls == expected


async def test_a_release_waits_for_its_slow_start(monkeypatch):
    calls: list[tuple] = []
    started, finish = asyncio.Event(), asyncio.Event()

    async def post(*call) -> ControlResponse:
        calls.append(call)
        if call == _START:
            started.set()
            await finish.wait()
        return _OK

    task = asyncio.create_task(_play_key(monkeypatch, _HOLD, [1, 0], post))
    await asyncio.wait_for(started.wait(), timeout=1.0)
    await asyncio.sleep(0)
    assert calls == [_START]
    finish.set()
    await task
    assert calls == [_START, _END]


@pytest.mark.parametrize(
    ("script", "least", "most"),
    # The bridge repeats a held key itself, so kernel autorepeat adds nothing.
    [([1, 2, 2, 0], 2, 2), ([1, 0.04, 0], 6, math.inf)],
)
async def test_a_held_volume_key_repeats_from_the_bridge(monkeypatch, script, least, most):
    monkeypatch.setattr(bridge_mod, "COALESCE_WINDOW_SEC", 0.005)
    monkeypatch.setattr(bridge_mod, "HOLD_REPEAT_INITIAL_DELAY_SEC", 0.01)
    monkeypatch.setattr(bridge_mod, "HOLD_REPEAT_INTERVAL_SEC", 0.01)
    calls: list[tuple] = []

    async def post(*call) -> ControlResponse:
        calls.append(call)
        return _OK

    await _play_key(monkeypatch, _VOLUME, script, post)
    await asyncio.sleep(0.03)
    assert {(method, path) for method, path, _body in calls} == {("POST", "/volume/adjust")}
    deltas = [body["delta_percent"] for _method, _path, body in calls]
    assert all(delta > 0 for delta in deltas)
    assert least <= sum(deltas) <= most


def test_is_retryable_hold_start_matrix():
    start = KeyAction("POST", "/session/start", {})
    end = KeyAction("POST", "/session/end", {})
    unreachable_body = b'{"error":"x","reason":"voice_daemon_unreachable"}'

    assert bridge_mod._is_retryable_hold_start(
        start, ControlResponse(409, b'{"result":"BUSY"}'),
    )
    assert bridge_mod._is_retryable_hold_start(
        start, ControlResponse(503, unreachable_body),
    )
    # A genuine refusal (spend cap, muted, paused, measuring) is also a
    # 503 but carries no voice_daemon_unreachable reason -- must not be
    # retried, since a fast retry cannot fix any of those.
    assert not bridge_mod._is_retryable_hold_start(
        start, ControlResponse(503, b'{"result":"CAP"}'),
    )
    assert not bridge_mod._is_retryable_hold_start(
        start, ControlResponse(200, b'{"result":"OK"}'),
    )
    assert not bridge_mod._is_retryable_hold_start(start, None)
    # Same status/body on a different path or method never retries.
    assert not bridge_mod._is_retryable_hold_start(
        end, ControlResponse(503, unreachable_body),
    )


async def test_hold_retry_rechecks_pressed_after_retry_timer(monkeypatch):
    """If release lands just as the retry timer fires, don't start a
    fresh manual session after the user has let go."""
    calls: List[tuple[str, str, Optional[dict]]] = []
    controller = bridge_mod._HoldController(
        post=lambda method, path, body: _record_hold_call(
            calls, method, path, body,
        ),
        action=HoldAction(
            on_press=KeyAction("POST", "/session/start", {}),
            on_release=KeyAction("POST", "/session/end", {}),
        ),
        device_name="WiiM Remote 2",
        key_name="KEY_SEARCH",
        profile_id="wiim_remote_2",
    )

    async def fake_wait_for(awaitable, timeout):
        awaitable.close()
        controller._pressed = False
        raise asyncio.TimeoutError

    monkeypatch.setattr(bridge_mod.asyncio, "wait_for", fake_wait_for)
    controller._pressed = True

    await controller._retry_until_ready()

    assert calls == []


async def _record_hold_call(
    calls: List[tuple[str, str, Optional[dict]]],
    method: str,
    path: str,
    body: Optional[dict],
) -> ControlResponse:
    calls.append((method, path, body))
    return ControlResponse(200, b'{"result":"OK"}')


async def test_read_device_open_failure_emits_canonical_event(caplog, monkeypatch):
    """Pin the migrated knob.open.failed emit through the real
    _read_device path: when InputDevice() raises OSError, the device
    label and error are escaped (both carry spaces)."""

    def _raises(path):
        raise OSError("simulated: no such device")

    _install_fake_evdev(monkeypatch, input_device=_raises)

    device = _profile(
        name="Anti cater VK-01",
        vendor_id=0x514C,
        product_id=0x8850,
        keymap={},
        profile_id="anticater_vk01",
    )

    async def post(method: str, path: str, body: Optional[dict]) -> ControlResponse:
        return ControlResponse(200, b"")

    with caplog.at_level(logging.WARNING, logger="jasper.accessories.bridge"):
        await _read_device("/dev/input/event9", device, post)
    assert caplog.records[-1].getMessage() == (
        'event=knob.open.failed device="Anti cater VK-01" profile=anticater_vk01 '
        'path=/dev/input/event9 err="simulated: no such device"'
    )


async def test_read_device_close_emits_canonical_event(caplog, monkeypatch):
    """Pin the migrated knob.close emit through the real _read_device
    path: when the read loop raises OSError (unplug / BT out of range),
    the device label and free-text reason are escaped (both carry
    spaces)."""

    class _FakeDev:
        def __init__(self, path):
            self.info = types.SimpleNamespace(
                bustype=3, vendor=0x514C, product=0x8850,
            )
            self.name = "Anti cater VK-01"

        async def async_read_loop(self):
            raise OSError("simulated: device disconnected")
            yield  # pragma: no cover - makes this an async generator

        def close(self):
            pass

    _install_fake_evdev(monkeypatch, input_device=_FakeDev)

    device = _profile(
        name="Anti cater VK-01",
        vendor_id=0x514C,
        product_id=0x8850,
        keymap={},
        profile_id="anticater_vk01",
    )

    async def post(method: str, path: str, body: Optional[dict]) -> ControlResponse:
        return ControlResponse(200, b"")

    with caplog.at_level(logging.INFO, logger="jasper.accessories.bridge"):
        await _read_device("/dev/input/event9", device, post)
    # The last line is knob.close; knob.open is emitted first (INFO).
    assert caplog.records[-1].getMessage() == (
        'event=knob.close device="Anti cater VK-01" profile=anticater_vk01 '
        'reason="simulated: device disconnected"'
    )


def _crashing_bridge(attempts: List[str], name: str):
    async def bridge() -> None:
        attempts.append(name)
        raise RuntimeError("simulated bridge fault")

    return bridge


def _healthy_bridge(started: asyncio.Event):
    async def bridge() -> None:
        started.set()
        await asyncio.Event().wait()  # runs until cancelled

    return bridge


async def _supervise_until(
    bridges, predicate, *, backoff_sec: float, status_path, details=None,
) -> bool:
    task = asyncio.create_task(
        supervise(
            bridges,
            backoff_sec=backoff_sec,
            status_path=status_path,
            details=details,
        ),
    )
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 5.0
    while not predicate():
        assert not task.done(), "the supervisor exited instead of restarting"
        assert loop.time() < deadline, "timed out waiting for the supervisor"
        await asyncio.sleep(0.001)
    still_running = not task.done()
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    return still_running


@pytest.mark.parametrize("failing,healthy", [("hid", "mic"), ("mic", "hid")])
async def test_a_failing_bridge_is_restarted_without_disturbing_the_other(
    failing: str, healthy: str, tmp_path,
):
    attempts: List[str] = []
    alive = asyncio.Event()

    still_running = await _supervise_until(
        {
            failing: _crashing_bridge(attempts, failing),
            healthy: _healthy_bridge(alive),
        },
        lambda: len(attempts) >= 3,
        backoff_sec=0.0,
        status_path=tmp_path / "status.json",
    )

    assert still_running
    assert alive.is_set(), f"{healthy} was disturbed by {failing}'s fault"


async def test_a_restart_waits_out_the_backoff_instead_of_spinning(tmp_path):
    attempts: List[str] = []
    alive = asyncio.Event()

    still_running = await _supervise_until(
        {
            "mic": _crashing_bridge(attempts, "mic"),
            "hid": _healthy_bridge(alive),
        },
        alive.is_set,
        backoff_sec=3600.0,
        status_path=tmp_path / "status.json",
    )

    assert still_running
    assert attempts == ["mic"]


async def test_bridge_backoff_stays_bounded_through_long_failure_runs(
    monkeypatch, caplog,
):
    caplog.set_level(logging.CRITICAL, logger=supervisor.__name__)
    delays = []
    attempts = 0
    entry = {"restarts": 0, "last_error": None}

    async def bridge():
        nonlocal attempts
        attempts += 1
        if attempts != 1030:
            raise OSError()

    async def sleep(delay):
        delays.append(delay)
        if len(delays) == 1032:
            raise asyncio.CancelledError()

    monkeypatch.setattr(supervisor.asyncio, "sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        await supervisor._run_forever("mic", bridge, 2.0, entry, lambda: None)

    assert delays == [2, 4, 8, 16, 32, *([60] * 1024), 2, 2, 4]
    assert entry == {"restarts": 1031, "last_error": "OSError"}


@pytest.mark.parametrize(
    "backoff_sec,last_error", [(3600.0, "TimeoutError"), (0.0, None)],
)
async def test_last_error_means_parked_in_backoff_right_now(
    backoff_sec: float, last_error: Optional[str], tmp_path,
):
    """The unit stays `active` either way, so this file is what tells a wedged
    bridge from one that crashed once and is running again: `last_error` holds
    only while the bridge waits out its backoff, `restarts` keeps the history."""
    status_path = tmp_path / "status.json"
    retried = asyncio.Event()
    attempts: List[str] = []

    async def flaky() -> None:
        attempts.append("mic")
        if len(attempts) == 1:
            raise TimeoutError("wiim remote 2 at aa:bb:cc:dd:ee:ff")
        retried.set()
        await asyncio.Event().wait()

    def bridges_seen() -> dict:
        return snapshot(status_path)["bridges"]

    still_running = await _supervise_until(
        {"mic": flaky, "hid": _healthy_bridge(asyncio.Event())},
        retried.is_set if backoff_sec == 0.0
        else lambda: bridges_seen().get("mic", {}).get("restarts") == 1,
        backoff_sec=backoff_sec,
        status_path=status_path,
    )

    assert still_running
    assert bridges_seen() == {
        "mic": {"restarts": 1, "last_error": last_error},
        "hid": {"restarts": 0, "last_error": None},
    }


def test_a_missing_status_file_reads_as_unpublished(tmp_path):
    assert snapshot(tmp_path / "absent.json") == {
        "published": False, "bridges": {},
    }


def _adapter_entry(*, connected, subscribed, last_error=None) -> dict:
    return {
        "restarts": 0, "last_error": last_error,
        "link": {"connected": connected, "subscribed": subscribed},
    }


@pytest.mark.parametrize(
    ("entry", "expected"),
    [
        (None, accessory_status.MIC_NOT_READY_ADAPTER_DOWN),
        (
            _adapter_entry(connected=True, subscribed=True, last_error="ImportError"),
            accessory_status.MIC_NOT_READY_ADAPTER_DOWN,
        ),
        (
            _adapter_entry(connected=None, subscribed=False),
            accessory_status.MIC_NOT_READY_LINK_UNKNOWN,
        ),
        (
            _adapter_entry(connected=False, subscribed=False),
            accessory_status.MIC_NOT_READY_DISCONNECTED,
        ),
        (
            _adapter_entry(connected=True, subscribed=False),
            accessory_status.MIC_NOT_READY_UNSUBSCRIBED,
        ),
        (_adapter_entry(connected=True, subscribed=True), None),
    ],
    ids=["absent", "restart_backoff", "unprobed", "asleep", "unsubscribed", "ready"],
)
def test_a_mic_is_ready_only_while_its_adapter_is_connected_and_subscribed(
    entry, expected,
):
    bridges = {} if entry is None else {"wiim_remote_2": entry}

    assert accessory_status.mic_not_ready_reason(
        "wiim_remote_2", {"published": True, "bridges": bridges},
    ) == expected


async def test_a_mic_adapter_publishes_its_link_under_its_source_id(
    monkeypatch, tmp_path,
):
    """Readers find an adapter's readiness in the status entry named by its
    source id; a link registered anywhere else reads as `adapter_down`."""
    status_path = tmp_path / "status.json"

    async def adapter(link) -> None:
        link.update(connected=True, subscribed=True)
        await asyncio.Event().wait()

    monkeypatch.setattr(
        asyncio.get_running_loop(), "add_signal_handler", lambda *_args: None,
    )
    monkeypatch.setattr(
        bridge_mod, "_run_hid_bridge",
        lambda _url, _readers: asyncio.Event().wait(),
    )
    monkeypatch.setattr(
        bridge_mod, "_published_mic_adapters", lambda: {"wiim_remote_2": adapter},
    )

    task = asyncio.create_task(
        bridge_mod._run_bridges("http://127.0.0.1:8780", str(status_path)),
    )
    try:
        await wait_until(
            lambda: accessory_status.mic_not_ready_reason(
                "wiim_remote_2", snapshot(status_path),
            ) is None,
            timeout=5.0,
        )
    finally:
        await _stop(task)


def _install_fake_pyudev(monkeypatch, observers: Optional[List] = None) -> None:
    """Inject a minimal fake `pyudev` so the HID bridge's discovery and
    hot-plug loop run on dev hosts."""
    fake = types.ModuleType("pyudev")
    fake.Context = lambda: None
    fake.Monitor = types.SimpleNamespace(
        from_netlink=lambda _ctx: types.SimpleNamespace(filter_by=lambda _kind: None),
    )

    class _Observer:
        def __init__(self, monitor, callback) -> None:
            self.callback = callback
            if observers is not None:
                observers.append(self)

        def start(self) -> None:
            pass

        def stop(self) -> None:
            pass

    fake.MonitorObserver = _Observer
    monkeypatch.setitem(sys.modules, "pyudev", fake)


async def _fire_udev(observers: List, action: str, node: str) -> None:
    """Deliver one udev action to the bridge, once its observer is up."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 5.0
    while not observers:
        assert loop.time() < deadline, "the bridge never started its observer"
        await asyncio.sleep(0.001)
    observers[0].callback(action, types.SimpleNamespace(device_node=node))
    await asyncio.sleep(0)  # the callback hands off via call_soon_threadsafe


async def _stop(task: asyncio.Task) -> None:
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


class _FakeInputDevice:
    def __init__(self, path):
        self.info = types.SimpleNamespace(bustype=3, vendor=0x2717, product=0x32B9)
        self.name = "WiiM Remote 2"

    def close(self):
        pass


@pytest.mark.parametrize(
    "rearm_sec,starts,state,last_error,restarts",
    [(3600.0, 1, "died", "RuntimeError", 0), (0.0, 2, "open", None, 1)],
)
async def test_a_dead_reader_is_reported_and_re_armed(
    monkeypatch, tmp_path,
    rearm_sec: float, starts: int, state: str,
    last_error: Optional[str], restarts: int,
):
    """A reader that ends on anything but OSError (an evdev lookup, a
    ControlError escaping the tap path) leaves the knob dead while the
    bridge coroutine is still healthy — so the per-device entry, not the
    bridge's own, is what says so."""
    node = "/dev/input/event9"
    device = _profile(keymap={})
    attempts: List[str] = []

    async def fake_read_device(path, entry, post) -> None:
        attempts.append(path)
        if len(attempts) == 1:
            raise RuntimeError("simulated: evdev lookup blew up")
        await asyncio.Event().wait()

    _install_fake_evdev(
        monkeypatch, input_device=_FakeInputDevice, devices=(node,),
    )
    _install_fake_pyudev(monkeypatch)
    monkeypatch.setattr(bridge_mod, "lookup", lambda _vid, _pid: device)
    monkeypatch.setattr(bridge_mod, "_read_device", fake_read_device)
    monkeypatch.setattr(bridge_mod, "READER_REARM_SEC", rearm_sec)

    readers = bridge_mod._ReaderHealth()
    status_path = tmp_path / "status.json"

    def readers_seen() -> dict:
        return snapshot(status_path)["bridges"].get("hid", {}).get("readers", {})

    still_running = await _supervise_until(
        {"hid": lambda: bridge_mod._run_hid_bridge("http://127.0.0.1:8780", readers)},
        lambda: (
            len(attempts) >= starts
            and readers_seen().get(node, {}).get("state") == state
        ),
        backoff_sec=3600.0,
        status_path=status_path,
        details={"hid": readers.register},
    )

    assert still_running
    assert attempts == [node] * starts
    assert readers_seen() == {
        node: {
            "profile": device.id,
            "state": state,
            "restarts": restarts,
            "last_error": last_error,
        },
    }


async def test_opening_a_reader_emits_a_structured_event(monkeypatch, caplog):
    """`_ReaderHealth.opened` must reach the journal (event=knob.opened), not
    just the in-memory status dict `register` publishes — a log-tailing tool
    or jasper-doctor has no other way to see a reader come up.
    """
    node = "/dev/input/event9"
    device = _profile(keymap={})
    opened = asyncio.Event()

    async def fake_read_device(path, entry, post) -> None:
        opened.set()
        await asyncio.Event().wait()

    _install_fake_evdev(
        monkeypatch, input_device=_FakeInputDevice, devices=(node,),
    )
    _install_fake_pyudev(monkeypatch)
    monkeypatch.setattr(bridge_mod, "lookup", lambda _vid, _pid: device)
    monkeypatch.setattr(bridge_mod, "_read_device", fake_read_device)
    monkeypatch.setenv("JASPER_LOG_JSON", "1")

    readers = bridge_mod._ReaderHealth()
    with caplog.at_level(logging.INFO, logger="jasper.accessories.bridge"):
        bridge = asyncio.create_task(
            bridge_mod._run_hid_bridge("http://127.0.0.1:8780", readers),
        )
        await asyncio.wait_for(opened.wait(), timeout=5.0)
        await _stop(bridge)

    records = [
        r for r in caplog.records
        if getattr(r, "jasper_event", None) == "knob.opened"
    ]
    assert len(records) == 1
    payload = json.loads(records[0].getMessage())
    assert payload["path"] == node
    assert payload["profile"] == device.id


def test_udev_drop_storm_coalesces_into_one_forced_publish(monkeypatch):
    """`udev_event_dropped` runs on the loop thread the queue bound protects,
    so a storm of drops must not each do a synchronous `atomic_write_json` —
    the counter accumulates, and only the first drop in the throttle window
    forces a publish."""
    readers = bridge_mod._ReaderHealth()
    publishes: List[int] = []
    readers.register(lambda: publishes.append(readers.udev_queue["dropped"]))

    for _ in range(50):
        readers.udev_event_dropped()

    assert readers.udev_queue["dropped"] == 50
    assert len(publishes) == 1


async def test_udev_queue_overflow_drops_and_counts_instead_of_growing(
    monkeypatch,
):
    """A hot-plug storm must not grow the udev queue without bound: once the
    consumer is busy and the bound is full, `_udev_cb` drops the event and
    counts it via `_ReaderHealth` rather than growing the queue further."""
    device = _profile(keymap={})

    class _NeverWiredUp(_FakeInputDevice):
        def __init__(self, path):
            raise OSError("simulated: never wired up")

    observers: List = []
    _install_fake_evdev(monkeypatch, input_device=_NeverWiredUp)
    _install_fake_pyudev(monkeypatch, observers)
    monkeypatch.setattr(bridge_mod, "lookup", lambda _vid, _pid: device)
    # Long enough that the settle ladder never finishes during the test, so
    # the consumer stays stuck processing the first "add" for the duration.
    monkeypatch.setattr(bridge_mod, "UDEV_SETTLE_SEC", 3600.0)
    monkeypatch.setattr(bridge_mod, "UDEV_QUEUE_MAXSIZE", 1)

    readers = bridge_mod._ReaderHealth()
    bridge = asyncio.create_task(
        bridge_mod._run_hid_bridge("http://127.0.0.1:8780", readers),
    )
    try:
        # Consumed immediately (the queue starts empty), which stalls the
        # consumer in its settle sleep for the rest of the test.
        await _fire_udev(observers, "add", "/dev/input/event9")
        # Fills the bound (maxsize=1)...
        await _fire_udev(observers, "add", "/dev/input/event10")
        # ...and these three overflow it.
        for extra in ("event11", "event12", "event13"):
            await _fire_udev(observers, "add", f"/dev/input/{extra}")

        loop = asyncio.get_running_loop()
        deadline = loop.time() + 5.0
        while readers.udev_queue["dropped"] < 3:
            assert loop.time() < deadline, "overflow was never counted"
            await asyncio.sleep(0.001)
    finally:
        await _stop(bridge)

    assert readers.udev_queue["dropped"] == 3


async def test_an_unplug_drops_the_reader_instead_of_counting_a_restart(
    monkeypatch, caplog,
):
    """A clean unplug is not a failure."""
    node = "/dev/input/event9"
    device = _profile(keymap={})
    opened = asyncio.Event()
    cancelled = asyncio.Event()

    async def fake_read_device(path, entry, post) -> None:
        opened.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    observers: List = []
    _install_fake_evdev(
        monkeypatch, input_device=_FakeInputDevice, devices=(node,),
    )
    _install_fake_pyudev(monkeypatch, observers)
    monkeypatch.setattr(bridge_mod, "lookup", lambda _vid, _pid: device)
    monkeypatch.setattr(bridge_mod, "_read_device", fake_read_device)

    readers = bridge_mod._ReaderHealth()
    with caplog.at_level(logging.INFO, logger="jasper.accessories.bridge"):
        bridge = asyncio.create_task(
            bridge_mod._run_hid_bridge("http://127.0.0.1:8780", readers),
        )
        await asyncio.wait_for(opened.wait(), timeout=5.0)
        assert readers.devices[node]["state"] == "open"

        await _fire_udev(observers, "remove", node)
        await asyncio.wait_for(cancelled.wait(), timeout=5.0)
        await _stop(bridge)

    assert node not in readers.devices
    removed = [
        r for r in caplog.records
        if getattr(r, "jasper_event", None) == "knob.removed"
    ]
    assert len(removed) == 1


async def test_a_node_that_is_not_openable_yet_is_retried_until_it_settles(
    monkeypatch,
):
    """udev fires "add" before the kernel finishes wiring up
    /dev/input/event*, so the open is retried on the settle ladder. The
    reader that finally opens is a first open, not a restart."""
    node = "/dev/input/event9"
    device = _profile(keymap={})
    opened = asyncio.Event()
    probes: List[str] = []

    class _NotYetWiredUp(_FakeInputDevice):
        def __init__(self, path):
            probes.append(path)
            if len(probes) <= 2:
                raise OSError("simulated: node not wired up yet")
            super().__init__(path)

    async def fake_read_device(path, entry, post) -> None:
        opened.set()
        await asyncio.Event().wait()

    observers: List = []
    _install_fake_evdev(monkeypatch, input_device=_NotYetWiredUp)
    _install_fake_pyudev(monkeypatch, observers)
    monkeypatch.setattr(bridge_mod, "lookup", lambda _vid, _pid: device)
    monkeypatch.setattr(bridge_mod, "_read_device", fake_read_device)
    monkeypatch.setattr(bridge_mod, "UDEV_SETTLE_SEC", 0.0)

    readers = bridge_mod._ReaderHealth()
    bridge = asyncio.create_task(
        bridge_mod._run_hid_bridge("http://127.0.0.1:8780", readers),
    )
    await _fire_udev(observers, "add", node)
    await asyncio.wait_for(opened.wait(), timeout=5.0)
    await _stop(bridge)

    assert probes == [node] * 3
    assert readers.devices == {
        node: {
            "profile": device.id,
            "state": "open",
            "restarts": 0,
            "last_error": None,
        },
    }


def test_every_declared_adapter_mic_has_an_in_process_adapter():
    """The registry's adapter profiles and this process's adapters are one
    fact: a profile whose published source id nothing here produces would
    reconcile clean and stream nothing."""
    published = {
        profile.mic.capture_profile_id
        for profile in KNOWN_PROFILES
        if profile.mic.status == "adapter"
    }
    assert published
    assert published <= set(bridge_mod.MIC_ADAPTERS)


def test_unreadable_published_sources_still_leave_the_button_bridge_running(
    tmp_path,
):
    """Volume and push-to-talk must not depend on the mic half being readable."""
    corrupt = tmp_path / "accessory-adapters.env"
    corrupt.write_text("JASPER_MANUAL_MIC_SOURCES=nonsense\n", encoding="utf-8")

    assert bridge_mod._published_mic_adapters(str(corrupt)) == {}


def test_the_reconcilers_plan_selects_its_adapter(tmp_path):
    """The host runs what the adapter plan names, header and all (ADR-0372)."""
    plan = tmp_path / "accessory-adapters.env"
    plan.write_text(
        render_manual_mic_env(
            {"wiim_remote_2": "udp:9892"}, header=ADAPTER_PLAN_HEADER,
        ),
        encoding="utf-8",
    )

    assert set(bridge_mod._published_mic_adapters(str(plan))) == {"wiim_remote_2"}


async def test_a_termination_signal_runs_every_bridge_teardown_to_completion(
    monkeypatch, tmp_path,
):
    """Every pair/forget `try-restart`s this unit, and the bridges release real
    resources in their own finally blocks — GATT StopNotify and the D-Bus
    socket, the udev observer thread, the evdev fds.
    """
    started = asyncio.Event()
    torn_down: List[str] = []
    running = 0

    def bridge(name: str):
        async def run() -> None:
            nonlocal running
            running += 1
            try:
                if running == 2:
                    started.set()
                await asyncio.Event().wait()
            finally:
                await asyncio.sleep(0)  # an awaiting teardown, like StopNotify
                torn_down.append(name)

        return run

    handlers: dict[int, object] = {}
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(
        loop, "add_signal_handler", lambda sig, cb: handlers.__setitem__(sig, cb),
    )
    monkeypatch.setattr(
        bridge_mod, "_run_hid_bridge", lambda _url, _readers: bridge("hid")(),
    )
    monkeypatch.setattr(
        bridge_mod, "_published_mic_adapters",
        lambda: {"mic": lambda _link: bridge("mic")()},
    )

    task = asyncio.create_task(
        bridge_mod._run_bridges(
            "http://127.0.0.1:8780", str(tmp_path / "status.json"),
        ),
    )
    await asyncio.wait_for(started.wait(), timeout=5.0)

    assert set(handlers) == {signal.SIGINT, signal.SIGTERM}
    handlers[signal.SIGTERM]()  # what the kernel's signal would reach

    await asyncio.wait_for(task, timeout=5.0)
    assert sorted(torn_down) == ["hid", "mic"]
