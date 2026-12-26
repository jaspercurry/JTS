# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Tests for the Bluetooth control panel."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import io
import json
import logging
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest


from jasper.local_sources import source_intent
from jasper.local_sources.bluetooth_availability import BluetoothAvailability
from jasper.platform.json_fields import sha256_text
from jasper.local_sources import reconcile as source_reconcile
from jasper.bluetooth.models import BluetoothActionResult, adapter_not_ready_result
from jasper.bluetooth import engine_loop
from jasper.local_sources import status as source_status
from jasper.web import bluetooth_setup
from tests._async_wait import DEFAULT_SIGNAL_TIMEOUT_S, wait_until_sync
from tests._log_events import event_records
from tests._web_test_helpers import assert_canonical_page, make_real_handler

CSRF = "tok-abcdefghijklmnopqrstuvwxyz0123456789ABCD"  # 43+ url-safe chars
MUTATION_ID = "mutation-test-0001"
MAC = "AA:BB:CC:DD:EE:FF"
OTHER_MAC = "11:22:33:44:55:66"
BUSY = (409, {
    "error": "another Bluetooth action is already running", "code": "device_busy",
})


def _availability(**overrides) -> BluetoothAvailability:
    return BluetoothAvailability(**{
        "available": True, "radio_present": True, "any_soft_blocked": False,
        "all_soft_blocked": False, "hard_blocked": False, "error": "",
        "missing_units": (), **overrides,
    })


def _clear_device_actions():
    with bluetooth_setup._DEVICE_COORDINATION_LOCK:
        abandoned = list(bluetooth_setup._PAIR_STREAMS.values())
        bluetooth_setup._PAIR_STREAMS.clear()
        mutations = list(bluetooth_setup._DEVICE_MUTATIONS.values())
        bluetooth_setup._DEVICE_MUTATIONS.clear()
        bluetooth_setup._ACTIVE_BLUETOOTH_ACTION = None
    for attempt in abandoned:
        bluetooth_setup._cancel_pair_attempt(attempt)
    for mutation in mutations:
        if mutation.expiry_timer is not None:
            mutation.expiry_timer.cancel()


@pytest.fixture(autouse=True)
def _ready_speaker(monkeypatch):
    """An unbonded speaker, intent On, units installed but inactive."""

    def installed_inactive(units, **_kwargs):
        return {
            unit: {"load_state": "loaded", "active_state": "inactive"}
            for unit in units
        }

    monkeypatch.setattr(bluetooth_setup, "read_unit_states", installed_inactive)
    monkeypatch.setattr(source_status, "read_unit_states", installed_inactive)
    monkeypatch.setattr(
        source_status, "probe_bluetooth_availability",
        lambda _unit_probe: _availability(),
    )
    monkeypatch.setattr(bluetooth_setup, "bonded_follower_active", lambda: False)
    monkeypatch.setattr(
        bluetooth_setup, "source_intent_enabled", mock.Mock(return_value=True),
    )
    _clear_device_actions()
    yield
    _clear_device_actions()


@pytest.fixture
def _background_event_loop():
    loop = asyncio.new_event_loop()
    loop_thread = threading.Thread(target=loop.run_forever, daemon=True)
    loop_thread.start()
    try:
        yield loop
    finally:
        loop.call_soon_threadsafe(loop.stop)
        loop_thread.join(timeout=1)
        loop.close()


class _FakeEngine:
    """Records calls the handler makes against the Bluetooth engine."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []

    async def start_discovery(self, *, duration_s):
        self.calls.append(("start_discovery", duration_s))

    async def stop_discovery(self):
        self.calls.append(("stop_discovery",))

    async def connect(self, mac):
        self.calls.append(("connect", mac))
        return BluetoothActionResult(True, "connected")

    async def disconnect(self, mac):
        self.calls.append(("disconnect", mac))
        return BluetoothActionResult(True, "disconnected")

    async def forget(self, mac):
        self.calls.append(("forget", mac))
        return BluetoothActionResult(True, "forgotten")


class _FakeDispatcher:
    """Stand-in for engine_loop.AsyncDispatcher: runs coroutines synchronously."""

    def __init__(self) -> None:
        self.engine = _FakeEngine()
        self.run_calls = 0
        self.submit_calls = 0

    def run(self, coro, **_kwargs):
        self.run_calls += 1
        return asyncio.run(coro)

    def submit(self, coro):
        self.submit_calls += 1
        asyncio.run(coro)
        return object()


class _PendingFuture:
    def __init__(self) -> None:
        self.cancelled = False

    def done(self) -> bool:
        return False

    def cancel(self) -> None:
        self.cancelled = True


class _DeferredDispatcher:
    """Accepts a mutation and leaves its driver for the test to run."""

    def __init__(self) -> None:
        self.engine = _FakeEngine()
        self.submitted: list[object] = []

    def submit(self, coro):
        self.submitted.append(coro)
        return _PendingFuture()


def _make_request(path: str, body: bytes = b"", *, idle_hold=None, token=CSRF, **kwargs):
    """Use real request handling without a live socket."""
    handler_cls = (
        bluetooth_setup._make_handler()
        if idle_hold is None
        else bluetooth_setup._make_handler(idle_hold=idle_hold)
    )
    handler, _ = make_real_handler(
        handler_cls, path, body=body, content_type="application/json",
        headers={"Cookie": "jts_csrf=" + CSRF, "X-CSRF-Token": token}, **kwargs,
    )
    return handler


def _get(path: str):
    handler = _make_request(path)
    handler.do_GET()
    return handler


def _post(path: str, body, *, rfile=None, **kwargs):
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    handler = _make_request(path, raw, **kwargs)
    if rfile is not None:
        handler.rfile = rfile
    handler.do_POST()
    text = handler.wfile.getvalue()
    return handler.status, json.loads(text) if text.startswith(b"{") else None


def _device(action="connect", mac=MAC, mutation_id=MUTATION_ID, **kwargs):
    return _post(f"/{action}", {"mac": mac, "mutationId": mutation_id}, **kwargs)


def _pair_dispatcher(monkeypatch, submit, *events, loop=None):
    """Route pair drivers to `submit`; the engine yields `events`."""

    class _PairEngine:
        async def pair(self, _mac):
            for event in events:
                if isinstance(event, Exception):
                    raise event
                yield event

    monkeypatch.setattr(
        engine_loop, "DISPATCH",
        SimpleNamespace(loop=loop or object(), engine=_PairEngine()),
    )
    if submit is not None:
        monkeypatch.setattr(bluetooth_setup.asyncio, "run_coroutine_threadsafe", submit)


def _drain(queue) -> list:
    return [queue.get_nowait() for _ in range(queue.qsize())]


def _error(message: str) -> dict[str, str]:
    return {"stage": "error", "message": message}


# --------------------------------------------------------------------------
# Page and routes
# --------------------------------------------------------------------------


def test_root_serves_the_page_shell():
    page = _get("/")
    out = page.wfile.getvalue().decode()
    assert page.status == 200
    assert_canonical_page(out)
    for part in (
        "<title>Bluetooth devices</title>",
        '<h1 class="app-header__title">Bluetooth devices</h1>',
        '<use href="#icon-back">',
        "/assets/bluetooth/bluetooth.css?v=",
        f'content="{CSRF}"',
        '<script type="module" src="/assets/bluetooth/js/main.js">',
        'id="sw-power"', 'id="sw-disc"', 'id="scan-btn"',
        'id="paired-list"', 'id="other-list"',
    ):
        assert part in out


def test_unknown_routes_404():
    assert _get("/nope").status == 404
    assert _post(f"/pair/{MAC}/respond", {"accept": True})[0] == 404


@pytest.mark.parametrize("path, status, mac", (
    ("/pair/aa%3Abb%3Acc%3Add%3Aee%3Aff/stream", None, MAC),
    ("/pair/not-a-mac/stream", 400, None),
    ("/pair/AA%2FBB%3ACC%3ADD%3AEE%3AFF/stream", 400, None),
    ("/pair/AA%5CBB%3ACC%3ADD%3AEE%3AFF/stream", 400, None),
    ("/pair/%FF/stream", 400, None),
))
def test_pair_stream_route_takes_only_a_real_mac(path, status, mac):
    handler = _make_request(path)
    handler._stream_pair = mock.Mock()
    handler.do_GET()
    assert handler.status == status
    assert handler._stream_pair.call_args_list == ([mock.call(mac)] if mac else [])


def test_bad_csrf_is_rejected_before_the_engine(monkeypatch):
    fake = _FakeDispatcher()
    monkeypatch.setattr(engine_loop, "DISPATCH", fake)
    assert _device(token="b" * 64)[0] == 403
    assert fake.engine.calls == []


class _BrokenReader:
    def read(self, _length):
        raise OSError("socket reset")


@pytest.mark.parametrize("body, kwargs", (
    (b"{", {}),
    (b"", {}),
    (b"[]", {}),
    (b"{}", {}),
    ({"on": False, "mac": MAC}, {"content_length": "not-a-number"}),
    ({"on": False, "mac": MAC}, {"content_length": "16"}),
    (b"", {"content_length": "1000001"}),
    ({"on": "false", "mac": None}, {}),
    ({"on": 0, "mac": 123}, {}),
    ({"on": None, "mac": "AA:BB"}, {}),
    (b"x", {"rfile": _BrokenReader()}),
))
@pytest.mark.parametrize("path, error", (
    ("/power", "on must be true or false"),
    ("/discoverable", "on must be true or false"),
    ("/pair", "invalid mac"),
    ("/connect", "invalid mac"),
    ("/disconnect", "invalid mac"),
    ("/forget", "invalid mac"),
))
def test_an_invalid_body_is_refused_without_dispatch(monkeypatch, path, error, body, kwargs):
    fake = _FakeDispatcher()
    pair_start = mock.Mock()
    monkeypatch.setattr(engine_loop, "DISPATCH", fake)
    monkeypatch.setattr(bluetooth_setup, "_start_pair_stream", pair_start)

    assert _post(path, body, **kwargs) == (400, {"error": error})
    assert (fake.run_calls, fake.engine.calls, pair_start.call_count) == (0, [], 0)


@pytest.mark.parametrize(
    "path, body, condition, status, error",
    [
        *[pytest.param(path, body, "follower", 409,
                       "Bluetooth is managed by the stereo pair while this speaker is a "
                       "follower — unpair on /sound/pair/ to change it", id=f"follower-{path}-{body}")
          for path, body in (
              ("/power", {"on": True}), ("/power", {"on": False}),
              ("/discoverable", {"on": True}), ("/discoverable", {"on": False}),
              ("/scan", {"action": "start"}), ("/scan", {"action": "stop"}),
              ("/pair", {"mac": MAC}),
              *[(f"/{action}", {"mac": MAC, "mutationId": MUTATION_ID})
                for action in ("connect", "disconnect", "forget")],
          )],
        *[pytest.param(path, body, "unavailable", 409,
                       "Required Bluetooth services are not installed: bluealsa.service.",
                       id=f"unavailable-{path}")
          for path, body in (
              ("/power", {"on": True}), ("/discoverable", {"on": True}),
              ("/scan", {"action": "start"}), ("/pair", {"mac": MAC}),
              ("/connect", {"mac": MAC, "mutationId": MUTATION_ID}),
          )],
        *[pytest.param(path, body, condition, status, error, id=f"{condition}-{path}")
          for condition, status, error in (
              ("intent_off", 409, "Bluetooth is turned off in Sources"),
              ("intent_error", 502, "Bluetooth intent is unavailable: intent unavailable"),
          )
          for path, body in (
              ("/discoverable", {"on": True}), ("/scan", {"action": "start"}),
              ("/pair", {"mac": MAC}),
              ("/connect", {"mac": MAC, "mutationId": MUTATION_ID}),
          )],
        pytest.param("/power", {"on": True}, "ready", 200, None, id="power-on"),
        pytest.param("/power", {"on": False}, "cleanup", 200, None, id="power-off"),
        pytest.param("/discoverable", {"on": True}, "ready", 200, None, id="discoverable-on"),
        pytest.param("/discoverable", {"on": False}, "cleanup", 200, None, id="discoverable-off"),
        pytest.param("/scan", {"action": "stop"}, "cleanup", 200, None, id="scan-stop"),
        pytest.param("/connect", {"mac": f"  {MAC.lower()}  ", "mutationId": MUTATION_ID},
                     "ready", 202, None, id="connect-untidy-mac"),
        *[pytest.param(f"/{action}", {"mac": MAC, "mutationId": MUTATION_ID},
                       "cleanup", 202, None, id=action) for action in ("disconnect", "forget")],
        pytest.param("/scan", {"action": " start "}, "cleanup", 200, None, id="scan-spaces"),
        pytest.param("/scan", {"action": "invalid"}, "ready", 400,
                     "action must be start or stop", id="scan-invalid"),
        pytest.param("/pair", {"mac": MAC}, "ready", 200, None, id="pair"),
        *[pytest.param(f"/{action}", {"mac": MAC}, "follower", 400,
                       "invalid mutation id", id=f"invalid-id-{action}")
          for action in ("connect", "disconnect", "forget")],
        *[pytest.param(path, body, "action_error", 502, "action failed", id=f"failure-{path}-{body}")
          for path, body in (
              ("/power", {"on": True}), ("/power", {"on": False}),
              ("/discoverable", {"on": True}), ("/discoverable", {"on": False}),
              ("/scan", {"action": "start"}), ("/scan", {"action": "stop"}),
              ("/pair", {"mac": MAC}),
              *[(f"/{action}", {"mac": MAC, "mutationId": MUTATION_ID})
                for action in ("connect", "disconnect", "forget")],
          )],
    ],
)
def test_post_preamble_preserves_route_outcomes(monkeypatch, caplog, path, body, condition, status, error):
    fake = _FakeDispatcher()
    pair_start, request_intent = mock.Mock(return_value=True), mock.Mock()
    intent = mock.Mock(return_value=condition != "intent_off")
    availability = mock.Mock(return_value=_availability(
        available=condition != "unavailable", missing_units=("bluealsa.service",),
    ))
    if condition == "intent_error":
        intent.side_effect = RuntimeError("intent unavailable")
    if condition in {"cleanup", "follower"}:
        intent.side_effect = AssertionError("unexpected intent read")
    if condition in {"cleanup", "follower", "intent_off", "intent_error"}:
        availability.side_effect = AssertionError("unexpected availability probe")
    monkeypatch.setattr(engine_loop, "DISPATCH", fake)
    monkeypatch.setattr(bluetooth_setup, "bonded_follower_active", lambda: condition == "follower")
    monkeypatch.setattr(bluetooth_setup, "_start_pair_stream", pair_start)
    monkeypatch.setattr(bluetooth_setup, "request_source_intent", request_intent)
    monkeypatch.setattr(bluetooth_setup, "source_intent_enabled", intent)
    monkeypatch.setattr(source_status, "probe_bluetooth_availability", availability)
    monkeypatch.setattr(bluetooth_setup, "set_discoverable", mock.AsyncMock())
    if condition == "action_error":
        failure = RuntimeError("action failed")
        request_intent.side_effect = pair_start.side_effect = failure
        monkeypatch.setattr(engine_loop, "dispatch", mock.Mock(side_effect=failure))
        monkeypatch.setattr(
            bluetooth_setup, "_start_device_mutation", mock.Mock(side_effect=failure),
        )
        monkeypatch.setattr(
            bluetooth_setup, "_bluetooth_state_snapshot", lambda: ({"desired": True}, 200),
        )

    got_status, payload = _post(path, body)

    assert got_status == status
    assert payload.get("error") == error
    assert payload.get("code") is None
    if condition == "action_error":
        assert set(payload) == ({"error", "state"} if path == "/power" else {"error"})
        if path == "/power":
            assert payload["state"] == {"desired": True}
        records = [r for r in caplog.records if r.name == bluetooth_setup.__name__]
        assert len(records) == 1
        assert records[0].levelno == logging.ERROR
        assert records[0].exc_info[1] is failure
        assert bluetooth_setup._ACTIVE_BLUETOOTH_ACTION is None
    elif error is not None:
        assert set(payload) == {"error"}
        assert (fake.run_calls, fake.submit_calls, fake.engine.calls) == (0, 0, [])
        pair_start.assert_not_called()
        request_intent.assert_not_called()
    elif path == "/power":
        request_intent.assert_called_once_with(bluetooth_setup.Source.BLUETOOTH, body["on"])
        assert payload == {"ok": True, "desired": body["on"]}
        assert (fake.run_calls, fake.submit_calls) == (0, 0)
    else:
        request_intent.assert_not_called()
        if path == "/pair":
            pair_start.assert_called_once_with(body["mac"])
            assert payload == {"ok": True}
        elif path in {"/connect", "/disconnect", "/forget"}:
            assert fake.engine.calls == [(path[1:], MAC)]
            assert payload["action"] == path[1:]
            assert payload["mutationId"] == MUTATION_ID
        elif path == "/scan":
            assert payload["ok"] is True
            expected = (("start_discovery", bluetooth_setup.SCAN_DURATION_SEC)
                        if body["action"].strip() == "start" else ("stop_discovery",))
            assert fake.engine.calls == [expected]
        else:
            bluetooth_setup.set_discoverable.assert_awaited_once_with(body["on"])


def test_scan_reports_every_bus_failure(monkeypatch):
    failures = iter((
        asyncio.TimeoutError("StartDiscovery timed out"),
        RuntimeError("BlueZ bus recovery failed: system bus unavailable"),
    ))

    async def start_discovery(*, duration_s):
        raise next(failures)

    fake = _FakeDispatcher()
    fake.engine.start_discovery = start_discovery
    monkeypatch.setattr(engine_loop, "DISPATCH", fake)

    assert _post("/scan", {"action": "start"})[0] == 502
    assert _post("/scan", {"action": "start"}) == (
        502, {"error": "BlueZ bus recovery failed: system bus unavailable"},
    )


def test_power_reports_its_own_outcome_when_a_sibling_source_failed(monkeypatch, tmp_path):
    env_path = str(tmp_path / "intent.env")
    status_path = str(tmp_path / "status.json")

    def kicker():
        source_reconcile._default_write_status(status_path, {
            "completed_monotonic_ns": time.monotonic_ns(),
            "intent_fingerprint": sha256_text(Path(env_path).read_text(encoding="utf-8")),
            "sources": {
                "bluetooth": {"desired": "enabled", "effective": "on",
                              "result": "ok", "reason": ""},
                "usbsink": {"desired": "enabled", "effective": "degraded",
                            "result": "failed", "reason": "USB On transition failed"},
            },
        })
        return {"ok": False, "rc": 1}  # the aggregate pass exited non-zero

    monkeypatch.setattr(
        bluetooth_setup, "request_source_intent",
        lambda source, enabled: source_intent.request_source_intent(
            source, enabled, env_path=env_path, status_path=status_path, kicker=kicker,
        ),
    )

    assert _post("/power", {"on": True}) == (200, {"ok": True, "desired": True})


# --------------------------------------------------------------------------
# State
# --------------------------------------------------------------------------

_NO_RADIO = {"available": False, "radio_present": False}
_SOFT_BLOCKED = {"any_soft_blocked": True, "all_soft_blocked": True}


@pytest.mark.parametrize("given, expected", (
    ({}, {"effective": "on", "pairingReady": True}),
    ({"desired": False, "powered": False, "units": "inactive", "hardware": _SOFT_BLOCKED},
     {"effective": "off", "pairingReady": False}),
    ({"powered": False}, {"effective": "degraded", "degradedReason": True, "pairingReady": True}),
    ({"desired": False, "units": "inactive", "hardware": _SOFT_BLOCKED},
     {"effective": "degraded", "degradedReason": True, "pairingReady": False}),
    ({"units": "agent_inactive"},
     {"effective": "degraded", "degradedReason": True, "pairingReady": False}),
    ({"units": "unreadable"},
     {"effective": "unavailable", "available": False, "unavailableReason": True,
      "degradedReason": True}),
    ({"powered": None},
     {"effective": "degraded", "degradedReason": True, "error": "BlueZ unavailable"}),
    ({"desired": False, "powered": None, "units": "inactive", "hardware": _SOFT_BLOCKED},
     {"effective": "degraded", "degradedReason": True, "error": "BlueZ unavailable"}),
    ({"powered": False, "park": "bonded_follower"},
     {"effective": "parked", "parkReason": "bonded_follower"}),
    ({"powered": False, "park": "role_transition_in_progress"},
     {"effective": "parked", "parkReason": "role_transition_in_progress"}),
    ({"powered": False, "park": "bonded_follower", "hardware": _NO_RADIO},
     {"effective": "parked", "parkReason": "bonded_follower",
      "available": False, "unavailableReason": True}),
    ({"powered": False, "hardware": _NO_RADIO},
     {"effective": "unavailable", "available": False, "unavailableReason": True,
      "degradedReason": True, "pairingReady": True}),
    # Off with no adapter is a degraded Off: unavailable blocks On only.
    ({"desired": False, "powered": False, "units": "inactive", "hardware": _NO_RADIO},
     {"effective": "degraded", "available": False, "unavailableReason": True,
      "degradedReason": True, "pairingReady": False}),
))
def test_state_is_one_whole_verdict(monkeypatch, given, expected):
    desired, powered = given.get("desired", True), given.get("powered", True)
    units, park = given.get("units", "active"), given.get("park")

    async def adapter():
        if powered is None:
            raise RuntimeError("BlueZ unavailable")
        return {"adapter": "hci0", "powered": powered, "discoverable": False, "discovering": False}

    def read_units(names, **_kwargs):
        if units == "unreadable":
            return None
        return {
            name: {"load_state": "loaded", "active_state": (
                "inactive" if units == "inactive"
                or units == "agent_inactive" and name == "bt-agent.service" else "active"
            )}
            for name in names
        }

    intent, probe = mock.Mock(return_value=desired), mock.Mock(side_effect=read_units)
    fake = _FakeDispatcher()
    monkeypatch.setattr(engine_loop, "DISPATCH", fake)
    monkeypatch.setattr(bluetooth_setup, "adapter_state", adapter)
    monkeypatch.setattr(bluetooth_setup, "source_intent_enabled", intent)
    monkeypatch.setattr(bluetooth_setup, "read_unit_states", probe)
    monkeypatch.setattr(bluetooth_setup, "bonded_follower_park_reason", lambda: park)
    monkeypatch.setattr(
        source_status, "probe_bluetooth_availability",
        lambda _unit_probe: _availability(**given.get("hardware", {})),
    )

    handler = _get("/state")
    payload = json.loads(handler.wfile.getvalue())

    # The wording of a reason is free; that there is one is the contract.
    for key in {"degradedReason", "unavailableReason"} & set(payload):
        payload[key] = bool(payload[key])
    assert handler.status == 200
    assert payload == {
        **({"adapter": "hci0"} if powered is not None else {}),
        "powered": powered, "desired": desired, "available": True, "parked": bool(park),
        "discoverable": False, "discovering": False, **expected,
    }
    intent.assert_called_once_with(bluetooth_setup.Source.BLUETOOTH)
    probe.assert_called_once_with(
        bluetooth_setup._STATE_UNITS, timeout=bluetooth_setup.STATE_PROBE_TIMEOUT_SEC,
    )
    assert fake.run_calls == 1


def test_an_unreadable_intent_is_unavailable_never_a_guessed_off(monkeypatch):
    unavailable = {
        "error": "invalid intent file", "powered": None, "desired": False,
        "effective": "unavailable", "available": False, "parked": False,
        "discoverable": False, "discovering": False,
    }
    monkeypatch.setattr(
        bluetooth_setup, "source_intent_enabled",
        mock.Mock(side_effect=RuntimeError("invalid intent file")),
    )
    monkeypatch.setattr(
        bluetooth_setup, "request_source_intent",
        mock.Mock(side_effect=RuntimeError("reconcile failed after write")),
    )
    monkeypatch.setattr(
        engine_loop, "dispatch", mock.Mock(side_effect=AssertionError("touched BlueZ")),
    )

    state = _get("/state")
    assert (state.status, json.loads(state.wfile.getvalue())) == (502, unavailable)
    assert _post("/power", {"on": True}) == (
        502, {"error": "reconcile failed after write", "state": unavailable},
    )


_HARDWARE = {
    "ready": {},
    "rf_killed": _SOFT_BLOCKED,
    "no_adapter": _NO_RADIO,
    "probe_error": {"error": "RF-kill probe failed: boom"},
}


@pytest.mark.parametrize("parked", (False, True))
@pytest.mark.parametrize("units", ("all_active", "none_active", "unreadable"))
@pytest.mark.parametrize("hardware", tuple(_HARDWARE))
@pytest.mark.parametrize("powered", (True, False, None))
@pytest.mark.parametrize("desired", (True, False))
def test_bluetooth_page_and_sources_status_give_one_verdict(
    monkeypatch, desired, powered, hardware, units, parked,
):
    """/bluetooth/state and the bluetooth row of /sources/state agree."""

    def read_units(names, **_kwargs):
        if units == "unreadable":
            return None
        state = "active" if units == "all_active" else "inactive"
        return {name: {"load_state": "loaded", "active_state": state} for name in names}

    async def adapter():
        if powered is None:
            raise RuntimeError("BlueZ unavailable")
        return {"powered": powered, "discoverable": False, "discovering": False}

    async def bt_state():
        return powered, False

    intents = {source: False for source in bluetooth_setup.Source}
    intents[bluetooth_setup.Source.BLUETOOTH] = desired
    allowed = (False, "bonded_follower") if parked else (True, None)
    monkeypatch.setattr(
        source_status, "probe_bluetooth_availability",
        lambda _unit_probe: _availability(**_HARDWARE[hardware]),
    )
    monkeypatch.setattr(source_status, "local_sources_allowed", lambda: allowed)
    monkeypatch.setattr(source_status, "read_source_intents", lambda: intents)
    monkeypatch.setattr(source_status, "read_unit_states", read_units)
    monkeypatch.setattr(source_status, "_bt_state", bt_state)
    monkeypatch.setattr(source_status, "_usbsink_capability", lambda: (True, ""))
    monkeypatch.setattr(source_status, "uac2_card_present", lambda: False)
    monkeypatch.setattr(source_status, "read_fanin_status", lambda: {})
    monkeypatch.setattr(bluetooth_setup, "read_unit_states", read_units)
    monkeypatch.setattr(bluetooth_setup, "source_intent_enabled", lambda _s: desired)
    monkeypatch.setattr(bluetooth_setup, "adapter_state", adapter)
    monkeypatch.setattr(engine_loop, "DISPATCH", _FakeDispatcher())

    row = source_status.read_source_status()["bluetooth"]
    page, status = bluetooth_setup._bluetooth_state_snapshot()

    def reasons(payload):
        return set(payload.get("degradedReason", "").split("; ")) - {""}

    assert status == 200
    assert (page["effective"], page["available"]) == (row["effective"], row["available"])
    assert page.get("unavailableReason") == row.get("unavailableReason")
    # Under `unavailable` each surface keeps its own degradedReason carrying rule.
    if row["effective"] != "unavailable":
        assert reasons(page) == reasons(row)


# --------------------------------------------------------------------------
# Server-owned device mutations
# --------------------------------------------------------------------------


def _accepted(resumed: bool, action="connect", mutation_id=MUTATION_ID, **extra):
    return 202, {
        "status": "pending", "mutationId": mutation_id, "action": action, "mac": MAC,
        "stream": f"actions/{mutation_id}/stream", "resumed": resumed, **extra,
    }


def test_a_mutation_is_accepted_before_work_and_holds_idle(monkeypatch):
    held: list[str] = []

    @contextlib.contextmanager
    def hold(label: str):
        held.append(f"enter:{label}")
        try:
            yield
        finally:
            held.append(f"exit:{label}")

    dispatcher = _DeferredDispatcher()
    monkeypatch.setattr(engine_loop, "DISPATCH", dispatcher)

    assert _device(idle_hold=hold) == _accepted(False)
    assert (dispatcher.engine.calls, held) == ([], ["enter:bluetooth:connect"])
    asyncio.run(dispatcher.submitted[0])
    assert dispatcher.engine.calls == [("connect", MAC)]
    assert held == ["enter:bluetooth:connect", "exit:bluetooth:connect"]


def test_a_retry_resumes_and_a_conflict_is_busy(monkeypatch):
    dispatcher = _DeferredDispatcher()
    monkeypatch.setattr(engine_loop, "DISPATCH", dispatcher)

    assert _device() == _accepted(False)
    assert _device() == _accepted(True)
    assert _device(mutation_id="mutation-test-0002") == _accepted(True)
    assert _device("disconnect") == BUSY
    assert _device("disconnect", mutation_id="mutation-test-0003") == BUSY
    assert _device(mac=OTHER_MAC, mutation_id="mutation-test-0004") == BUSY
    assert len(dispatcher.submitted) == 1
    asyncio.run(dispatcher.submitted[0])

    assert _device(mutation_id="mutation-test-0005") == _accepted(
        False, mutation_id="mutation-test-0005",
    )
    assert len(dispatcher.submitted) == 2
    asyncio.run(dispatcher.submitted[1])


def test_a_retry_during_submission_resumes_without_a_wait(monkeypatch):
    submission_started, release_submission = threading.Event(), threading.Event()
    replies: list[tuple] = []

    class _BlockingDispatcher(_DeferredDispatcher):
        def submit(self, coro):
            submission_started.set()
            assert release_submission.wait(timeout=2)
            return super().submit(coro)

    dispatcher = _BlockingDispatcher()
    monkeypatch.setattr(engine_loop, "DISPATCH", dispatcher)
    first, retry = (
        threading.Thread(target=lambda: replies.append(_device())) for _ in range(2)
    )
    first.start()
    assert submission_started.wait(timeout=1)
    retry.start()
    retry.join(timeout=0.5)
    assert replies == [_accepted(True)]
    release_submission.set()
    first.join(timeout=1)
    assert replies == [_accepted(True), _accepted(False)]
    assert len(dispatcher.submitted) == 1
    asyncio.run(dispatcher.submitted[0])


def test_a_failed_submission_wakes_the_retained_stream(monkeypatch):
    captured: list[object] = []
    received: list[dict[str, object]] = []
    consumer_waiting, consumer_done = threading.Event(), threading.Event()

    class _RejectingDispatcher:
        engine = _FakeEngine()

        def submit(self, coro):
            captured.append(coro)

            def consume() -> None:
                stream = bluetooth_setup._consume_device_mutation(MUTATION_ID)
                received.append(next(stream))
                consumer_waiting.set()
                received.extend(stream)
                consumer_done.set()

            threading.Thread(target=consume, daemon=True).start()
            assert consumer_waiting.wait(timeout=1)
            raise RuntimeError("loop stopped")

    monkeypatch.setattr(engine_loop, "DISPATCH", _RejectingDispatcher())
    with pytest.raises(RuntimeError):
        bluetooth_setup._start_device_mutation("forget", MAC, MUTATION_ID)

    attempt = bluetooth_setup._DEVICE_MUTATIONS[MUTATION_ID]
    assert inspect.getcoroutinestate(captured[0]) == inspect.CORO_CLOSED
    assert bluetooth_setup._ACTIVE_BLUETOOTH_ACTION is None
    assert consumer_done.wait(timeout=1)
    common = {"mutationId": MUTATION_ID, "action": "forget", "mac": MAC}
    assert received == [
        {"status": "pending", **common},
        {"status": "interrupted", **common,
         "message": "Bluetooth action could not start.", "code": "interrupted"},
    ]
    assert bluetooth_setup._start_device_mutation(
        "forget", MAC.lower(), MUTATION_ID,
    ) == (attempt, True)


def test_a_stream_disconnect_does_not_cancel_the_mutation():
    attempt = bluetooth_setup._DeviceMutation(MUTATION_ID, "forget", MAC, 1.0)
    attempt.finished = SimpleNamespace(is_set=lambda: False, wait=lambda _timeout: False)
    bluetooth_setup._DEVICE_MUTATIONS[MUTATION_ID] = attempt
    handler = _make_request("/")
    handler._begin_sse = mock.Mock()
    handler._sse_write = mock.Mock(side_effect=(True, False))

    handler._stream_device_action(MUTATION_ID)

    pending = mock.call({
        "status": "pending", "mutationId": MUTATION_ID, "action": "forget", "mac": MAC,
    })
    assert handler._sse_write.call_args_list == [pending, pending]
    assert bluetooth_setup._DEVICE_MUTATIONS[MUTATION_ID] is attempt


def test_expiry_never_removes_a_newer_mutation():
    old = bluetooth_setup._DeviceMutation(MUTATION_ID, "connect", MAC, 1.0)
    current = bluetooth_setup._DeviceMutation(MUTATION_ID, "disconnect", MAC, 2.0)
    bluetooth_setup._DEVICE_MUTATIONS[MUTATION_ID] = current
    bluetooth_setup._expire_device_mutation(MUTATION_ID, old)
    assert bluetooth_setup._DEVICE_MUTATIONS[MUTATION_ID] is current


@pytest.mark.parametrize("path, body", (
    ("/power", {"on": True}),
    ("/discoverable", {"on": True}),
    ("/scan", {"action": "start"}),
    ("/pair", {"mac": OTHER_MAC}),
))
def test_an_active_mutation_makes_adapter_actions_busy(monkeypatch, path, body):
    monkeypatch.setattr(engine_loop, "DISPATCH", _DeferredDispatcher())
    assert _device()[0] == 202
    assert _post(path, body) == BUSY
    asyncio.run(engine_loop.DISPATCH.submitted[0])


def test_an_adapter_write_holds_the_slot_until_it_finishes(monkeypatch):
    overlap: list[tuple] = []
    monkeypatch.setattr(
        bluetooth_setup, "request_source_intent",
        lambda _source, _on: overlap.append(_device(mac=OTHER_MAC)),
    )
    assert _post("/power", {"on": True})[0] == 200
    assert overlap == [BUSY]
    assert bluetooth_setup._ACTIVE_BLUETOOTH_ACTION is None


@pytest.mark.parametrize("action", ("connect", "disconnect", "forget"))
def test_adapter_not_ready_is_a_structured_terminal_result(monkeypatch, action):
    fake = _FakeDispatcher()
    not_ready = adapter_not_ready_result()
    setattr(fake.engine, action, mock.AsyncMock(return_value=not_ready))
    monkeypatch.setattr(engine_loop, "DISPATCH", fake)

    assert _device(action) == _accepted(
        False, action, status="failed", message=not_ready.message, code="adapter_not_ready",
    )
    getattr(fake.engine, action).assert_awaited_once_with(MAC)


# --------------------------------------------------------------------------
# Pair streams
# --------------------------------------------------------------------------


@pytest.mark.parametrize("events, sent, logged", (
    (({"stage": "pairing"}, RuntimeError("synthetic-pair-crash")),
     [{"stage": "pairing"}, _error("synthetic-pair-crash"), None], 1),
    ((_error("pairing rejected"),), [_error("pairing rejected"), None], 0),
))
def test_only_an_unexpected_pair_failure_is_logged(monkeypatch, caplog, events, sent, logged):
    monkeypatch.delenv("JASPER_LOG_JSON", raising=False)
    _pair_dispatcher(monkeypatch, lambda coro, _loop: asyncio.run(coro), *events)

    with caplog.at_level(logging.ERROR, logger=bluetooth_setup.__name__):
        bluetooth_setup._start_pair_stream(MAC)

    assert _drain(bluetooth_setup._PAIR_STREAMS[MAC].queue) == sent
    records = event_records(caplog, "bluetooth.pair_failed")
    assert [(r.levelno, type(r.exc_info[1])) for r in records] == [
        (logging.ERROR, RuntimeError),
    ] * logged


def test_a_pair_attempt_holds_the_slot_before_its_driver_runs(monkeypatch):
    driver_future = _PendingFuture()

    def submit(coro, _loop):
        assert bluetooth_setup._ACTIVE_BLUETOOTH_ACTION is bluetooth_setup._PAIR_STREAMS[MAC]
        assert _device(mac=OTHER_MAC) == BUSY
        assert bluetooth_setup._start_device_mutation("forget", OTHER_MAC, "other") == (None, False)
        coro.close()
        return driver_future

    _pair_dispatcher(monkeypatch, submit)

    assert bluetooth_setup._start_pair_stream(MAC.lower()) is True
    assert bluetooth_setup._start_pair_stream(MAC) is False  # a fresh duplicate
    attempt = bluetooth_setup._PAIR_STREAMS[MAC]
    assert attempt.driver_future is driver_future
    assert attempt.expiry_timer is not None
    assert bluetooth_setup._release_pair_attempt(MAC, attempt) is True
    assert driver_future.cancelled is True


def test_a_stale_pair_attempt_is_replaced_and_cancelled(monkeypatch):
    old_future = _PendingFuture()
    old_attempt = bluetooth_setup._PairAttempt(
        queue=asyncio.Queue(), created_at=1.0, driver_future=old_future,
        consumer_attached=True,
        loop=SimpleNamespace(call_soon_threadsafe=lambda callback, *args: callback(*args)),
    )
    bluetooth_setup._PAIR_STREAMS[MAC] = old_attempt

    def submit(coro, _loop):
        coro.close()
        return _PendingFuture()

    _pair_dispatcher(monkeypatch, submit)
    monkeypatch.setattr(
        bluetooth_setup.time, "monotonic", lambda: 1.0 + bluetooth_setup.PAIR_STREAM_TTL_SEC,
    )

    assert bluetooth_setup._start_pair_stream(MAC) is True
    assert bluetooth_setup._PAIR_STREAMS[MAC] is not old_attempt
    assert old_future.cancelled is True
    assert _drain(old_attempt.queue) == [_error("Pair attempt was superseded."), None]


def test_pair_expiry_wakes_a_blocked_consumer_before_the_cancel(
    monkeypatch, _background_event_loop,
):
    queue: asyncio.Queue[dict | None] = asyncio.Queue()
    driver_started = threading.Event()

    async def blocked_driver():
        driver_started.set()
        try:
            await asyncio.Event().wait()
        finally:
            # Real pair-driver cancellation appends its own sentinel. The
            # explicit terminal error must already be ahead of it.
            await queue.put(None)

    driver_future = asyncio.run_coroutine_threadsafe(blocked_driver(), _background_event_loop)
    assert driver_started.wait(timeout=1)
    attempt = bluetooth_setup._PairAttempt(
        queue=queue, created_at=1.0, driver_future=driver_future, loop=_background_event_loop,
    )
    bluetooth_setup._PAIR_STREAMS[MAC] = attempt
    _pair_dispatcher(monkeypatch, None, loop=_background_event_loop)
    received: list[dict] = []
    consumer = threading.Thread(
        target=lambda: received.extend(bluetooth_setup._consume_pair_stream(MAC)), daemon=True,
    )
    consumer.start()
    wait_until_sync(lambda: attempt.consumer_attached, interval=0.001)

    bluetooth_setup._expire_pair_attempt(MAC, attempt)

    consumer.join(timeout=DEFAULT_SIGNAL_TIMEOUT_S)
    assert not consumer.is_alive()
    assert MAC not in bluetooth_setup._PAIR_STREAMS
    assert received == [_error("Pairing timed out.")]
    assert driver_future.cancelled() is True


def test_a_rejected_pair_driver_is_closed_and_reported(monkeypatch):
    captured: list[object] = []
    attempts: list[bluetooth_setup._PairAttempt] = []

    def reject(coro, _loop):
        captured.append(coro)
        attempts.append(bluetooth_setup._PAIR_STREAMS[MAC])
        attempts[0].consumer_attached = True
        raise RuntimeError("loop stopped")

    _pair_dispatcher(
        monkeypatch, reject,
        loop=SimpleNamespace(call_soon_threadsafe=lambda callback, *args: callback(*args)),
    )

    with pytest.raises(RuntimeError):
        bluetooth_setup._start_pair_stream(MAC)

    assert inspect.getcoroutinestate(captured[0]) == inspect.CORO_CLOSED
    assert MAC not in bluetooth_setup._PAIR_STREAMS
    assert _drain(attempts[0].queue) == [_error("Pairing could not start."), None]


def test_a_pair_stream_has_one_consumer_and_its_disconnect_cancels_the_driver(monkeypatch):
    queue: asyncio.Queue[dict | None] = asyncio.Queue()
    queue.put_nowait({"stage": "pairing"})
    driver_future = _PendingFuture()
    bluetooth_setup._PAIR_STREAMS[MAC] = bluetooth_setup._PairAttempt(
        queue=queue, created_at=1.0, driver_future=driver_future,
    )
    _pair_dispatcher(
        monkeypatch,
        lambda coro, _loop: SimpleNamespace(result=lambda value=asyncio.run(coro): value),
    )
    second: list[dict] = []
    handler = _make_request("/")
    handler._begin_sse = mock.Mock()

    def disconnect(event):
        second.extend(bluetooth_setup._consume_pair_stream(MAC))
        return False

    handler._sse_write = mock.Mock(side_effect=disconnect)
    handler._stream_pair(MAC)

    handler._sse_write.assert_called_once_with({"stage": "pairing"})
    assert second == [_error("pair stream already attached")]
    assert MAC not in bluetooth_setup._PAIR_STREAMS
    assert driver_future.cancelled is True


def test_a_device_stream_ends_when_the_browser_is_gone(monkeypatch, _background_event_loop):
    """No BlueZ event comes, so only the idle line can meet the closed socket."""
    unsubscribed = threading.Event()

    class _QuietObserver:
        async def subscribe(self):
            return self

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            unsubscribed.set()

        async def events(self):
            await asyncio.Event().wait()
            yield

    class _ClosedAfterTheFirstEvent(io.BytesIO):
        def write(self, data):
            if b'"reset"' in self.getvalue():
                raise BrokenPipeError
            return super().write(data)

    dispatcher = engine_loop.AsyncDispatcher()
    dispatcher._loop = _background_event_loop
    monkeypatch.setattr(dispatcher, "_engine", SimpleNamespace(observer=_QuietObserver()))
    monkeypatch.setattr(engine_loop, "DISPATCH", dispatcher)
    monkeypatch.setattr(bluetooth_setup, "_DEVICE_STREAM_IDLE_SEC", 0.01)
    handler = _make_request("/devices/stream")
    handler.wfile = _ClosedAfterTheFirstEvent()

    request = threading.Thread(target=handler.do_GET, daemon=True)
    request.start()
    request.join(timeout=DEFAULT_SIGNAL_TIMEOUT_S)

    assert not request.is_alive()
    assert unsubscribed.wait(timeout=DEFAULT_SIGNAL_TIMEOUT_S)


def test_the_dispatcher_starts_on_first_dispatch_not_with_the_page(monkeypatch):
    started: list[object] = []

    class _CountingDispatcher:
        def start(self) -> None:
            started.append(self)

    monkeypatch.setattr(engine_loop, "DISPATCH", None)
    monkeypatch.setattr(engine_loop, "AsyncDispatcher", _CountingDispatcher)

    bluetooth_setup._make_handler()
    assert started == []

    first = engine_loop.dispatch()
    assert engine_loop.dispatch() is first
    assert started == [first]
