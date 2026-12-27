# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import pytest

from jasper.control import aec_endpoints
from jasper.control.handlers import aec as aec_routes

from tests._log_events import event_fields
from tests.control_server_fixtures import (
    _explicit_passive_output_topology,
    _isolate_household_secret,
    _post,
    _record_broker,
    server_with_coordinator,
)

_IMPORTED_FIXTURES = (
    _explicit_passive_output_topology,
    _isolate_household_secret,
    server_with_coordinator,
)


@pytest.mark.parametrize(("route", "payload"), [
    ("/aec/usb-mic", {"enabled": "yes"}),
    ("/aec/usb-mic-leg", {"leg": " "}),
])
def test_an_invalid_wake_page_value_is_refused_before_any_restart(
    monkeypatch, server_with_coordinator, route, payload,
):
    base, _ = server_with_coordinator
    calls = _record_broker(monkeypatch)

    status, body = _post(f"{base}{route}", payload)

    assert (status, calls) == (400, [])
    assert body["error"]


def test_usb_mic_persists_intent_and_schedules_descriptor_recompose(
    monkeypatch,
    server_with_coordinator,
):
    base, _ = server_with_coordinator
    import jasper.control.handlers.aec as aec_mod

    statuses = iter([
        {"usb_mic": {"enabled": False, "toggle_enabled": True}},
        {"usb_mic": {"enabled": True, "state": "starting"}},
    ])
    writes: list[bool] = []
    recomposes: list[bool] = []
    monkeypatch.setattr(aec_endpoints, "aec_full_status", lambda: next(statuses))
    monkeypatch.setattr(aec_mod, "write_usb_mic_enabled", writes.append)
    monkeypatch.setattr(
        aec_routes,
        "_schedule_usb_gadget_recompose",
        lambda: recomposes.append(True) or True,
    )

    status, body = _post(f"{base}/aec/usb-mic", {"enabled": True})

    assert status == 202
    assert body == {
        "ok": True,
        "status": "accepted",
        "usb_mic": {"enabled": True, "state": "starting"},
    }
    assert writes == [True]
    assert recomposes == [True]


def test_usb_mic_schedule_failure_returns_structured_502(
    monkeypatch,
    server_with_coordinator,
):
    base, _ = server_with_coordinator
    import jasper.control.handlers.aec as aec_mod

    usb_mic = {
        "enabled": True,
        "state": "starting",
        "toggle_enabled": True,
    }
    writes: list[bool] = []
    monkeypatch.setattr(
        aec_endpoints,
        "aec_full_status",
        lambda: {"usb_mic": usb_mic},
    )
    monkeypatch.setattr(aec_mod, "write_usb_mic_enabled", writes.append)
    monkeypatch.setattr(
        aec_routes,
        "_schedule_usb_gadget_recompose",
        lambda: False,
    )

    status, body = _post(f"{base}/aec/usb-mic", {"enabled": True})

    assert status == 502
    assert body == {
        "error": (
            "USB microphone preference was saved, but its hardware update "
            "could not be scheduled."
        ),
        "code": "usb_mic_recompose_schedule_failed",
        "intent_saved": True,
        "requested_enabled": True,
        "usb_mic": usb_mic,
    }
    assert writes == [True]


def test_usb_mic_refuses_enable_when_status_gate_is_closed(
    monkeypatch,
    server_with_coordinator,
):
    base, _ = server_with_coordinator
    import jasper.control.handlers.aec as aec_mod

    monkeypatch.setattr(
        aec_endpoints,
        "aec_full_status",
        lambda: {
            "usb_mic": {
                "enabled": False,
                "toggle_enabled": False,
                "detail": "Turn on USB Audio Input in Sources first.",
            },
        },
    )
    monkeypatch.setattr(
        aec_mod,
        "write_usb_mic_enabled",
        lambda _enabled: pytest.fail("unavailable switch must not persist intent"),
    )
    monkeypatch.setattr(
        aec_routes,
        "_schedule_usb_gadget_recompose",
        lambda: pytest.fail("unavailable switch must not recompose USB"),
    )

    status, body = _post(f"{base}/aec/usb-mic", {"enabled": True})

    assert status == 409
    assert body["error"] == "Turn on USB Audio Input in Sources first."


def test_raw_usb_mic_leg_persists_then_restarts_only_aec_bridge(
    monkeypatch,
    server_with_coordinator,
):
    base, _ = server_with_coordinator
    import jasper.control.handlers.aec as aec_mod
    import jasper.control.server as srv_mod

    events = []
    choices = [
        {"value": "primary", "label": "Same as JTS voice"},
        {
            "value": "raw0",
            "label": "Raw microphone (no echo cancellation)",
        },
    ]
    final_status = {
        "usb_mic": {
            "source_selection": {
                "requested": "raw0",
                "choices": choices,
                "applied": None,
            },
        },
    }
    monkeypatch.setattr(
        aec_mod,
        "usb_mic_leg_choices",
        lambda env: choices if env == {"JASPER_MIC_DEVICE": "fresh"}
        else pytest.fail(
            "choice validation must use the fresh reconciled environment"
        ),
    )
    monkeypatch.setattr(
        aec_endpoints,
        "fresh_jasper_env",
        lambda: {"JASPER_MIC_DEVICE": "fresh"},
    )
    monkeypatch.setattr(aec_mod, "read_usb_mic_leg", lambda: "primary")
    monkeypatch.setattr(
        aec_mod,
        "write_usb_mic_leg",
        lambda leg: events.append(("write", leg)),
    )

    def fake_manage(unit, **kwargs):
        events.append(("restart", unit, kwargs))
        return {"ok": True}

    monkeypatch.setattr(srv_mod.restart_broker, "manage_units", fake_manage)
    monkeypatch.setattr(aec_endpoints, "aec_full_status", lambda: final_status)
    monkeypatch.setattr(
        aec_routes,
        "_schedule_usb_gadget_recompose",
        lambda: pytest.fail("source selection must not recompose the gadget"),
    )

    status, body = _post(
        f"{base}/aec/usb-mic-leg",
        {"leg": "raw0"},
    )

    assert status == 202
    assert body == {"ok": True, "status": "accepted", **final_status}
    assert events == [
        ("write", "raw0"),
        (
            "restart",
            "jasper-aec-bridge.service",
            {
                "verb": "reset-failed",
                "reason": "usb_mic_leg",
                "no_block": False,
                "timeout": aec_routes._ONESHOT_KICK_TIMEOUT_SEC,
            },
        ),
        (
            "restart",
            "jasper-aec-bridge.service",
            {
                "verb": "restart",
                "reason": "usb_mic_leg",
                "no_block": True,
                "timeout": aec_routes._ONESHOT_KICK_TIMEOUT_SEC,
            },
        ),
    ]


def test_usb_mic_leg_rejects_choice_not_advertised_by_server(
    monkeypatch,
    server_with_coordinator,
):
    base, _ = server_with_coordinator
    import jasper.control.handlers.aec as aec_mod
    import jasper.control.server as srv_mod

    choices = [{"value": "primary", "label": "Same as JTS voice"}]
    monkeypatch.setattr(aec_endpoints, "fresh_jasper_env", lambda: {})
    monkeypatch.setattr(aec_mod, "usb_mic_leg_choices", lambda _env: choices)
    monkeypatch.setattr(
        aec_mod,
        "write_usb_mic_leg",
        lambda _leg: pytest.fail("unavailable choice must not be persisted"),
    )
    monkeypatch.setattr(
        srv_mod.restart_broker,
        "manage_units",
        lambda *_args, **_kwargs: pytest.fail(
            "unavailable choice must not restart any unit"
        ),
    )

    status, body = _post(
        f"{base}/aec/usb-mic-leg",
        {"leg": "chip_aec_210"},
    )

    assert status == 409
    assert body["requested_leg"] == "chip_aec_210"
    assert body["choices"] == choices


def test_usb_mic_leg_same_value_is_noop(
    monkeypatch,
    server_with_coordinator,
):
    base, _ = server_with_coordinator
    import jasper.control.handlers.aec as aec_mod
    import jasper.control.server as srv_mod

    final_status = {
        "usb_mic": {
            "source_selection": {
                "requested": "primary",
                "applied": {"value": "primary"},
            },
        },
    }
    monkeypatch.setattr(aec_endpoints, "fresh_jasper_env", lambda: {})
    monkeypatch.setattr(
        aec_mod,
        "usb_mic_leg_choices",
        lambda _env: [{"value": "primary", "label": "Same as JTS voice"}],
    )
    monkeypatch.setattr(aec_mod, "read_usb_mic_leg", lambda: "primary")
    monkeypatch.setattr(
        aec_mod,
        "write_usb_mic_leg",
        lambda _leg: pytest.fail("same-value save must not write"),
    )
    monkeypatch.setattr(
        srv_mod.restart_broker,
        "manage_units",
        lambda *_args, **_kwargs: pytest.fail("same-value save must not restart"),
    )
    monkeypatch.setattr(aec_endpoints, "aec_full_status", lambda: final_status)

    status, body = _post(f"{base}/aec/usb-mic-leg", {"leg": "primary"})

    assert status == 200
    assert body == final_status


def test_usb_mic_leg_coalesces_pending_apply_then_retries_after_timeout(
    monkeypatch,
    server_with_coordinator,
):
    base, _ = server_with_coordinator
    import jasper.control.handlers.aec as aec_mod
    import jasper.control.server as srv_mod

    state = {"leg": "primary"}
    clock = {"now": 100.0}
    calls = []
    choices = [
        {"value": "primary", "label": "Same as JTS voice"},
        {"value": "chip_aec_210", "label": "Rear hardware beam"},
    ]
    pending_status = {
        "usb_mic": {
            "source_selection": {
                "requested": "chip_aec_210",
                "applied": {"value": "primary"},
            },
        },
    }
    monkeypatch.setattr(aec_routes, "_usb_mic_leg_apply_pending", None)
    monkeypatch.setattr(aec_routes.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(aec_endpoints, "fresh_jasper_env", lambda: {})
    monkeypatch.setattr(aec_mod, "usb_mic_leg_choices", lambda _env: choices)
    monkeypatch.setattr(aec_mod, "read_usb_mic_leg", lambda: state["leg"])
    monkeypatch.setattr(
        aec_mod,
        "write_usb_mic_leg",
        lambda leg: state.__setitem__("leg", leg),
    )
    monkeypatch.setattr(
        srv_mod.restart_broker,
        "manage_units",
        lambda unit, **kwargs: calls.append((unit, kwargs["verb"])) or {"ok": True},
    )
    monkeypatch.setattr(aec_endpoints, "aec_full_status", lambda: pending_status)

    applied_status, applied_body = _post(
        f"{base}/aec/usb-mic-leg",
        {"leg": "chip_aec_210"},
    )
    coalesced_status, coalesced_body = _post(
        f"{base}/aec/usb-mic-leg",
        {"leg": "chip_aec_210"},
    )

    assert applied_status == 202
    assert applied_body == {"ok": True, "status": "accepted", **pending_status}
    # Nothing new was handed to systemd, so the coalesced repeat is not
    # "accepted" work — it reports the state that already stands.
    assert coalesced_status == 200
    assert coalesced_body == pending_status

    assert calls == [
        ("jasper-aec-bridge.service", "reset-failed"),
        ("jasper-aec-bridge.service", "restart"),
    ]

    clock["now"] += aec_routes._USB_MIC_LEG_APPLY_COALESCE_SECONDS + 0.1
    status, body = _post(
        f"{base}/aec/usb-mic-leg",
        {"leg": "chip_aec_210"},
    )

    assert status == 202
    assert body == {"ok": True, "status": "accepted", **pending_status}
    assert calls == [
        ("jasper-aec-bridge.service", verb)
        for _attempt in range(2)
        for verb in ("reset-failed", "restart")
    ]


def test_usb_mic_leg_failed_schedule_does_not_suppress_immediate_retry(
    monkeypatch,
    server_with_coordinator,
):
    base, _ = server_with_coordinator
    import jasper.control.handlers.aec as aec_mod
    import jasper.control.server as srv_mod

    state = {"leg": "primary"}
    calls = []
    choices = [
        {"value": "primary", "label": "Same as JTS voice"},
        {"value": "chip_aec_210", "label": "Rear hardware beam"},
    ]
    pending_status = {
        "usb_mic": {
            "source_selection": {
                "requested": "chip_aec_210",
                "applied": {"value": "primary"},
            },
        },
    }
    monkeypatch.setattr(aec_routes, "_usb_mic_leg_apply_pending", None)
    monkeypatch.setattr(aec_endpoints, "fresh_jasper_env", lambda: {})
    monkeypatch.setattr(aec_mod, "usb_mic_leg_choices", lambda _env: choices)
    monkeypatch.setattr(aec_mod, "read_usb_mic_leg", lambda: state["leg"])
    monkeypatch.setattr(
        aec_mod,
        "write_usb_mic_leg",
        lambda leg: state.__setitem__("leg", leg),
    )

    def manage(unit, **kwargs):
        calls.append((unit, kwargs["verb"]))
        return {"ok": len(calls) != 2}

    monkeypatch.setattr(srv_mod.restart_broker, "manage_units", manage)
    monkeypatch.setattr(aec_endpoints, "aec_full_status", lambda: pending_status)

    first_status, first_body = _post(
        f"{base}/aec/usb-mic-leg",
        {"leg": "chip_aec_210"},
    )
    second_status, second_body = _post(
        f"{base}/aec/usb-mic-leg",
        {"leg": "chip_aec_210"},
    )

    assert first_status == 502
    assert first_body["code"] == "usb_mic_leg_restart_failed"
    assert second_status == 202
    assert second_body == {"ok": True, "status": "accepted", **pending_status}
    assert calls == [
        ("jasper-aec-bridge.service", verb)
        for _attempt in range(2)
        for verb in ("reset-failed", "restart")
    ]


def test_usb_mic_leg_repeated_changes_reset_reboot_budget_before_restart(
    monkeypatch,
    server_with_coordinator,
):
    base, _ = server_with_coordinator
    import jasper.control.handlers.aec as aec_mod
    import jasper.control.server as srv_mod

    state = {"leg": "primary"}
    calls = []
    choices = [
        {"value": "primary", "label": "Same as JTS voice"},
        {"value": "chip_aec_210", "label": "Rear hardware beam"},
    ]
    monkeypatch.setattr(aec_endpoints, "fresh_jasper_env", lambda: {})
    monkeypatch.setattr(aec_mod, "usb_mic_leg_choices", lambda _env: choices)
    monkeypatch.setattr(aec_mod, "read_usb_mic_leg", lambda: state["leg"])
    monkeypatch.setattr(
        aec_mod,
        "write_usb_mic_leg",
        lambda leg: state.__setitem__("leg", leg),
    )
    monkeypatch.setattr(
        srv_mod.restart_broker,
        "manage_units",
        lambda unit, **kwargs: calls.append((unit, kwargs["verb"])) or {"ok": True},
    )
    monkeypatch.setattr(aec_endpoints, "aec_full_status", lambda: {"usb_mic": {}})

    for leg in ("chip_aec_210", "primary") * 3:
        status, _body = _post(f"{base}/aec/usb-mic-leg", {"leg": leg})
        assert status == 202

    assert calls == [
        ("jasper-aec-bridge.service", verb)
        for _change in range(6)
        for verb in ("reset-failed", "restart")
    ]


def test_usb_mic_recompose_routes_through_broker(monkeypatch):
    """Restarting the durable descriptor/producer apply job goes through the
    restart broker (reset-failed, then a no-block restart) instead of a
    hand-rolled systemctl call, so the crash budget and verb allowlist
    apply."""
    calls = _record_broker(monkeypatch)

    assert aec_routes._schedule_usb_gadget_recompose() is True

    unit = aec_routes._USB_MIC_APPLY_UNIT
    timeout = aec_routes._ONESHOT_KICK_TIMEOUT_SEC
    assert calls == [
        ("reset-failed", [unit], timeout, False),
        ("restart", [unit], timeout, True),
    ]


def test_usb_mic_recompose_surfaces_broker_refusal(monkeypatch, caplog):
    """A broker refusal (crash budget, allowlist, unreachable broker) reaches
    the caller as the same False a direct-systemctl failure used to, and the
    failure event names the enqueue phase so it stays distinguishable from a
    later apply failure (deploy/usbsink/jasper-usbmic-apply-result emits the
    same event name with phase=apply)."""
    _record_broker(monkeypatch, ok=False)

    with caplog.at_level("ERROR", logger=aec_routes._maintenance_logger.name):
        assert aec_routes._schedule_usb_gadget_recompose() is False

    fields = event_fields(caplog, "usb_mic.recompose_failed")
    assert fields["phase"] == "enqueue"


def test_aec_commission_starts_oneshot_when_idle(
    monkeypatch, server_with_coordinator,
):
    """POST /aec/commission on an idle box no-block-starts the root
    measurement oneshot through the restart broker and answers 202 with the
    full /aec status body."""
    base, _ = server_with_coordinator

    calls = _record_broker(monkeypatch)
    monkeypatch.setattr(aec_routes, "_aec_commission_running", lambda: False)
    monkeypatch.setattr(
        aec_endpoints,
        "aec_full_status",
        lambda: {"commission": {"running": True}},
    )

    status, body = _post(f"{base}/aec/commission", None)

    assert status == 202
    assert body == {
        "ok": True,
        "status": "accepted",
        "commission": {"running": True},
    }
    unit = aec_endpoints.AEC_COMMISSION_SERVICE
    timeout = aec_routes._ONESHOT_KICK_TIMEOUT_SEC
    assert calls == [("start", [unit], timeout, True)]


def test_aec_commission_start_surfaces_broker_refusal(monkeypatch, caplog):
    """Same refusal contract as the USB-mic kick, for the unit-level
    _start_aec_commission -- still a single ``start`` call, no reset leg."""
    _record_broker(monkeypatch, ok=False)

    with caplog.at_level("ERROR", logger=aec_routes._maintenance_logger.name):
        assert aec_routes._start_aec_commission() is False

    fields = event_fields(caplog, "aec_commission.start_failed")
    assert fields["phase"] == "enqueue"


def test_aec_commission_409_while_a_run_is_active(
    monkeypatch, server_with_coordinator,
):
    base, _ = server_with_coordinator

    monkeypatch.setattr(aec_routes, "_aec_commission_running", lambda: True)
    monkeypatch.setattr(
        aec_routes.restart_broker,
        "manage_units",
        lambda *_a, **_k: pytest.fail("an active run must not be started again"),
    )

    status, body = _post(f"{base}/aec/commission", None)

    assert status == 409
    assert body["commission"] == {"running": True, "state": "", "detail": ""}


def test_aec_commission_502_when_the_unit_will_not_start(
    monkeypatch, server_with_coordinator,
):
    base, _ = server_with_coordinator

    monkeypatch.setattr(aec_routes, "_aec_commission_running", lambda: False)
    monkeypatch.setattr(aec_routes, "_start_aec_commission", lambda: False)

    status, body = _post(f"{base}/aec/commission", None)

    assert status == 502
    assert body["code"] == "aec_commission_start_failed"
    assert body["commission"] == {"running": False, "state": "", "detail": ""}


def test_aec_commission_concurrent_second_click_starts_nothing(
    monkeypatch, server_with_coordinator,
):
    """Two interleaved POSTs race check-then-start: exactly one start, the
    loser answers 409."""
    import threading

    base, _ = server_with_coordinator

    state = {"running": False, "starts": 0, "checks": 0}
    first_start_entered = threading.Event()
    release_first_start = threading.Event()

    def fake_running():
        value = state["running"]
        state["checks"] += 1
        if state["checks"] == 2:
            # The second click has reached the probe — only now may the
            # held first start finish. `value` was snapshotted first, so a
            # lockless overlap deterministically reads stale False.
            release_first_start.set()
        return value

    def fake_start():
        state["starts"] += 1
        first_start_entered.set()
        # Short bound: on the locked (correct) path nothing sets the event
        # while this start is held, and the expiry is what completes it.
        release_first_start.wait(timeout=0.5)
        state["running"] = True
        return True

    monkeypatch.setattr(aec_routes, "_aec_commission_running", fake_running)
    monkeypatch.setattr(aec_routes, "_start_aec_commission", fake_start)
    monkeypatch.setattr(
        aec_endpoints,
        "aec_full_status",
        lambda: {"commission": {"running": True}},
    )

    results: list[tuple[int, dict]] = []
    first = threading.Thread(
        target=lambda: results.append(_post(f"{base}/aec/commission", None)),
    )
    first.start()
    assert first_start_entered.wait(timeout=5)
    second = threading.Thread(
        target=lambda: results.append(_post(f"{base}/aec/commission", None)),
    )
    second.start()
    first.join(timeout=5)
    second.join(timeout=5)

    assert state["starts"] == 1
    assert sorted(status for status, _body in results) == [202, 409]


@pytest.mark.parametrize(("broker_ok", "expected"), [(True, 202), (False, 502)])
def test_aec_firmware_update_answers_what_the_broker_did(
    monkeypatch, server_with_coordinator, broker_ok, expected,
):
    base, _ = server_with_coordinator

    starts = []
    status_payload = {
        "firmware_update": {
            "state": "update_required",
            "detail": "2-channel firmware detected",
            "target": {"id": "legacy_square_6ch"},
            "action": {"enabled": True},
        }
    }
    monkeypatch.setattr(aec_endpoints, "aec_full_status", lambda: status_payload)
    monkeypatch.setattr(
        aec_routes.restart_broker, "manage_units",
        lambda unit, **kwargs: starts.append((unit, kwargs["verb"])) or {"ok": broker_ok},
    )

    status, body = _post(f"{base}/aec/firmware/update", {})

    assert status == expected
    if broker_ok:
        assert body == {"ok": True, "status": "accepted", **status_payload}
    else:
        assert body["code"] == "firmware_update_start_failed"
    assert starts == [(aec_endpoints.XVF_FIRMWARE_UPDATE_SERVICE, "start")]


def test_aec_firmware_update_refuses_when_not_available(
    monkeypatch, server_with_coordinator,
):
    base, _ = server_with_coordinator

    starts = []
    monkeypatch.setattr(
        aec_endpoints,
        "aec_full_status",
        lambda: {
            "firmware_update": {
                "state": "current",
                "detail": "Microphone firmware is current",
                "action": {"enabled": False},
            }
        },
    )
    monkeypatch.setattr(
        aec_routes, "_start_xvf_firmware_update", lambda: starts.append("start"),
    )

    status, body = _post(f"{base}/aec/firmware/update", {})

    assert status == 409
    assert body["error"] == "Microphone firmware is current"
    assert starts == []
