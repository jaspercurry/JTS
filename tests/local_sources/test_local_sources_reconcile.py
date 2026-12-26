# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Hardware-free contract tests for the source lifecycle coordinator."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field, replace
import json
import os
from pathlib import Path
import subprocess
import threading
from unittest.mock import ANY

import pytest

from jasper.bluetooth import accessory_request
from jasper.bluetooth.rfkill import BluetoothRfkillState
from jasper.local_sources import reconcile, source_intent
from jasper.local_sources.music_sources import Source
from jasper.multiroom import reconcile as reconcile_mod
from jasper.platform import source_intent_units as units
from jasper.platform.json_fields import sha256_text
from tests._log_events import event_field_maps, event_fields
from tests.local_sources.test_source_intent_reconcile import _key, _write, _write_target_status

AIRPLAY, NQPTP, SPOTIFY = "shairport-sync.service", "nqptp.service", "librespot.service"
BLUETOOTH = ("bluealsa.service", "bluealsa-aplay.service", "bt-agent.service")
USB, GADGET = "jasper-usbsink.service", "jasper-usbgadget.service"
RADIO_FREE = BluetoothRfkillState(present=True, soft_blocked=False, hard_blocked=False)


@dataclass
class _FakeHost:
    enabled: dict[str, bool] = field(default_factory=dict)
    active: dict[str, bool] = field(default_factory=dict)
    failed_units: set[str] = field(default_factory=set)
    allowed: bool = True
    usb_gadget_available: bool = True
    usb_role_pending_host: bool = False
    usb_audio: bool = False
    usb_direct: bool = False
    rfkill: BluetoothRfkillState = RADIO_FREE
    bluez: bool | None = False
    calls: list[tuple] = field(default_factory=list)
    fail: set[tuple[str, str]] = field(default_factory=set)
    # Length of `calls` at each publish; 0 means "before any systemd action".
    published_markers: list[int] = field(default_factory=list)

    def _act(self, *call) -> tuple[int, str]:
        self.calls.append(call)
        return (1, "injected failure") if call in self.fail else (0, "")

    def set_enabled(self, unit: str, enabled: bool) -> tuple[int, str]:
        result = self._act("enable" if enabled else "disable", unit)
        if not result[0]:
            self.enabled[unit] = enabled
        return result

    def run_unit(self, unit: str, verb: str) -> tuple[int, str]:
        result = self._act(verb, unit)
        if result[0]:
            return result
        usb_wanted = self.enabled.get(USB, False) and self.allowed
        if verb == "reset-failed":
            self.failed_units.discard(unit)
        elif unit == GADGET and verb == "restart":
            self.usb_audio = usb_wanted
        elif unit == units.USB_COUPLING_UNIT:
            self.usb_direct = usb_wanted
        else:
            self.active[unit] = verb == "start"
            self.failed_units -= {unit} if verb == "start" else set()
            self.usb_audio = self.usb_audio and unit != GADGET
        return result

    def set_rfkill(self, blocked: bool) -> tuple[int, str]:
        result = self._act("rfkill", "block" if blocked else "unblock")
        if not result[0]:
            self.rfkill = replace(self.rfkill, soft_blocked=blocked)
        return result

    def set_bluez(self, powered: bool) -> tuple[int, str]:
        result = self._act("bluez", powered)
        if not result[0]:
            self.bluez = powered
        return result

    def ops(self, **overrides) -> reconcile.ReconcileOps:
        free, pending = self.usb_gadget_available, self.usb_role_pending_host
        role = "peripheral" if free else "host"
        usb_role = reconcile.UsbPortRoleState(
            board_model="test",
            board_topology="separate_host_ports" if free else "shared_otg_port",
            desired_role=role,
            configured_role=role,
            active_role="peripheral" if pending else role,
            gadget_available=free,
            reboot_required=pending,
            reason="available" if free else (
                "role_change_pending_reboot" if pending else "shared_otg_usb_output_requires_host"),
            decision_reason="test",
            management_transport_available=free or pending,
        )
        return replace(reconcile.ReconcileOps(
            set_enabled=self.set_enabled,
            run_unit=self.run_unit,
            unit_enabled=lambda unit: self.enabled.get(unit, False),
            unit_active=lambda unit: self.active.get(unit, False),
            unit_failed=lambda unit: unit in self.failed_units,
            local_sources_allowed=lambda: self.allowed,
            usb_port_role=lambda: usb_role,
            usb_audio_present=lambda: self.usb_audio,
            usb_direct_present=lambda: self.usb_direct,
            usb_direct_ready=lambda: self.usb_direct and self.usb_audio,
            rfkill_state=lambda: self.rfkill,
            set_rfkill_blocked=self.set_rfkill,
            bluez_powered=lambda: self.bluez,
            set_bluez_powered=self.set_bluez,
            settle=lambda _seconds: None,
            publish_markers=lambda: self.published_markers.append(len(self.calls)),
        ), **overrides)


def _settled(*, on: tuple[str, ...] = (), off: tuple[str, ...] = (), **state) -> _FakeHost:
    """A speaker that holds the shipped defaults, but for ``on`` and ``off``."""
    up = {unit: True for unit in (AIRPLAY, NQPTP, SPOTIFY, *BLUETOOTH, "bluetooth.service", *on) if unit not in off}
    return _FakeHost(**{"enabled": dict(up), "active": dict(up), "bluez": True, **state})


def _usb_on(**state) -> _FakeHost:
    return _settled(**{"on": (USB,), "usb_audio": True, "usb_direct": True, **state})


def _each(verb: str, *names: str) -> list[tuple[str, str]]:
    return [(verb, name) for name in names]


@pytest.fixture(autouse=True)
def accessory_request_file(tmp_path, monkeypatch) -> Path:
    """Redirect the accessory request file every Bluetooth transaction writes."""
    request = tmp_path / "accessory-reconcile.request"
    monkeypatch.setattr(accessory_request, "DEFAULT_RECONCILE_REQUEST_FILE", str(request))
    return request


# USB Off invokes its owner on every pass: a missing live DIRECT lane cannot
# prove that the stored fanin.env is disarmed. The owner is idempotent.
REPAIR = ("start", units.USB_COUPLING_UNIT)
RECOMPOSE, WITHDRAW = ("restart", GADGET), ("stop", GADGET)
AIRPLAY_ON = [*_each("enable", AIRPLAY, NQPTP), *_each("start", AIRPLAY, NQPTP)]
AIRPLAY_OFF = [*_each("disable", AIRPLAY, NQPTP), *_each("stop", AIRPLAY, NQPTP)]
BLUETOOTH_ON = [*_each("enable", *BLUETOOTH), ("start", "bluetooth.service"), ("bluez", True),
                *_each("start", *BLUETOOTH)]
BLUETOOTH_OFF = [*_each("disable", *BLUETOOTH), *_each("stop", *BLUETOOTH[::-1])]
OTHERS_PARKED = _each("stop", AIRPLAY, NQPTP, SPOTIFY, *BLUETOOTH[::-1])
USB_LEFT = [("disable", USB), ("stop", USB)]
# Direct capture is armed before UAC2 is advertised, and standby comes last.
USB_ARMED = [REPAIR, RECOMPOSE, ("start", USB)]

ON, OFF, PARKED = (("enabled", "on", "ok", ""), ("disabled", "off", "ok", ""), ("enabled", "parked", "ok", ""))
FAILED_ON, FAILED_OFF = ("enabled", "degraded", "failed", ANY), ("disabled", "degraded", "failed", ANY)
DEFAULTS = {"airplay": ON, "spotify": ON, "bluetooth": ON, "usbsink": OFF}
ALL_PARKED = dict.fromkeys(DEFAULTS, PARKED)


@pytest.mark.parametrize(("intent", "host", "calls", "outcomes"), [
    pytest.param({}, _FakeHost, [
        REPAIR, *AIRPLAY_ON, ("enable", SPOTIFY), ("start", SPOTIFY), *BLUETOOTH_ON], {}, id="fresh"),
    pytest.param({}, _settled, [REPAIR], {}, id="settled"),
    pytest.param({}, lambda: _settled(allowed=False), [REPAIR, *OTHERS_PARKED],
                 {**ALL_PARKED, "usbsink": OFF}, id="parked"),

    pytest.param({Source.AIRPLAY: "disabled"}, _settled, [REPAIR, *AIRPLAY_OFF], {"airplay": OFF}, id="airplay-off"),
    # Malformed recognized intent is loud Off, never leave-running.
    pytest.param({Source.AIRPLAY: "maybe"}, _settled, [REPAIR, *AIRPLAY_OFF],
                 {"airplay": ("invalid", "off", "failed", "invalid_intent_fail_closed")}, id="airplay-malformed"),
    pytest.param({Source.AIRPLAY: "disabled"}, lambda: _settled(off=(AIRPLAY, NQPTP), failed_units={AIRPLAY}),
                 [REPAIR, ("reset-failed", AIRPLAY)], {"airplay": OFF}, id="airplay-failed-to-off"),
    pytest.param({}, lambda: _settled(off=(AIRPLAY, NQPTP), failed_units={NQPTP}),
                 [REPAIR, *AIRPLAY_ON[:2], ("reset-failed", NQPTP), *AIRPLAY_ON[2:]], {}, id="airplay-companion-failed"),
    pytest.param({}, lambda: _settled(off=(AIRPLAY, NQPTP), fail={("enable", AIRPLAY)}),
                 [REPAIR, ("enable", AIRPLAY)], {"airplay": FAILED_ON}, id="airplay-enable-refused"),
    pytest.param({}, lambda: _settled(off=(SPOTIFY,), failed_units={SPOTIFY}),
                 [REPAIR, *((verb, SPOTIFY) for verb in ("enable", "reset-failed", "start"))], {}, id="spotify-failed"),
    pytest.param({}, lambda: _settled(off=(SPOTIFY,), failed_units={SPOTIFY}, fail={("reset-failed", SPOTIFY)}),
                 [REPAIR, ("enable", SPOTIFY), ("reset-failed", SPOTIFY)], {"spotify": FAILED_ON},
                 id="spotify-reset-refused"),
    pytest.param({}, lambda: _settled(off=(SPOTIFY,), fail={("start", SPOTIFY)}),
                 [REPAIR, ("enable", SPOTIFY), ("start", SPOTIFY)], {"spotify": FAILED_ON}, id="spotify-start-refused"),

    # The gadget restart lands before shairport-sync and librespot start.
    pytest.param({Source.USBSINK: "enabled"}, _FakeHost, [
        ("enable", USB), *USB_ARMED, *AIRPLAY_ON, ("enable", SPOTIFY), ("start", SPOTIFY), *BLUETOOTH_ON],
        {"usbsink": ON}, id="fresh-with-usb"),
    pytest.param({Source.USBSINK: "enabled"}, _usb_on, [], {"usbsink": ON}, id="usb-settled"),
    # The gadget keeps its audio function while intent is On (ADR-0191), so only
    # the coupling pass can bring the lane back.
    pytest.param({Source.USBSINK: "enabled"}, lambda: _settled(usb_audio=True),
                 [("enable", USB), REPAIR, ("start", USB)], {"usbsink": ON}, id="usb-lost-direct-lane"),
    # A failed On leaves the transport composed: stopping the gadget takes the
    # NCM management network down with the audio function. See ADR-0191.
    pytest.param({Source.USBSINK: "enabled"}, lambda: _settled(fail={REPAIR}), [("enable", USB), *USB_ARMED],
                 {"usbsink": FAILED_ON}, id="usb-arm-refused"),
    pytest.param({Source.USBSINK: "enabled"}, lambda: _usb_on(allowed=False),
                 [("stop", USB), RECOMPOSE, REPAIR, *OTHERS_PARKED], ALL_PARKED, id="usb-parked"),
    pytest.param({Source.USBSINK: "enabled"},
                 lambda: _settled(enabled={**_settled().enabled, USB: True}), USB_ARMED, {"usbsink": ON},
                 id="usb-back-from-parked"),
    pytest.param({Source.USBSINK: "disabled"}, _usb_on, [*USB_LEFT, RECOMPOSE, REPAIR], {}, id="usb-off"),
    pytest.param({Source.USBSINK: "disabled"}, lambda: _settled(on=(USB,), failed_units={USB}),
                 [*USB_LEFT, ("reset-failed", USB), REPAIR], {}, id="usb-failed-to-off"),
    pytest.param({Source.USBSINK: "disabled"}, lambda: _usb_on(fail={RECOMPOSE}),
                 [*USB_LEFT, RECOMPOSE, WITHDRAW, REPAIR], {"usbsink": FAILED_OFF}, id="usb-recompose-refused"),
    # Direct capture stays armed for as long as UAC2 cannot be withdrawn.
    pytest.param({Source.USBSINK: "disabled"}, lambda: _usb_on(fail={RECOMPOSE, WITHDRAW}),
                 [*USB_LEFT, RECOMPOSE, WITHDRAW], {"usbsink": FAILED_OFF}, id="usb-off-stuck"),
    pytest.param({Source.USBSINK: "enabled"}, lambda: _usb_on(fail={RECOMPOSE, WITHDRAW}, allowed=False),
                 [("stop", USB), RECOMPOSE, WITHDRAW, *OTHERS_PARKED], {**ALL_PARKED, "usbsink": FAILED_ON},
                 id="usb-park-stuck"),
    pytest.param({Source.USBSINK: "enabled"}, lambda: _usb_on(on=(USB, GADGET), usb_gadget_available=False),
                 [*USB_LEFT, WITHDRAW, REPAIR],
                 {"usbsink": ("enabled", "unavailable", "ok", "shared_otg_usb_output_requires_host")},
                 id="usb-port-owned-by-output"),
    # The gadget still carries management until the reboot.
    pytest.param({Source.USBSINK: "enabled"},
                 lambda: _usb_on(on=(USB, GADGET), usb_gadget_available=False, usb_role_pending_host=True),
                 [*USB_LEFT, RECOMPOSE, REPAIR],
                 {"usbsink": ("enabled", "unavailable", "ok", "role_change_pending_reboot")}, id="usb-reboot-pending"),
    pytest.param({Source.USBSINK: "disabled"}, lambda: _settled(usb_gadget_available=False), [REPAIR], {},
                 id="usb-off-without-a-port"),
    pytest.param({Source.USBSINK: "enabled"},
                 lambda: _settled(on=(USB,), usb_gadget_available=False, allowed=False),
                 [*USB_LEFT, REPAIR, *OTHERS_PARKED], ALL_PARKED, id="usb-parked-without-a-port"),

    pytest.param({}, lambda: _settled(off=(*BLUETOOTH, "bluetooth.service"), bluez=False,
                                      rfkill=replace(RADIO_FREE, soft_blocked=True)),
                 [REPAIR, *BLUETOOTH_ON[:4], ("rfkill", "unblock"), *BLUETOOTH_ON[4:]], {}, id="bluetooth-soft-blocked"),
    pytest.param({Source.BLUETOOTH: "disabled"}, _settled,
                 [REPAIR, *BLUETOOTH_OFF, ("bluez", False), ("rfkill", "block")], {"bluetooth": OFF}, id="bluetooth-off"),
    pytest.param({Source.BLUETOOTH: "disabled"},
                 lambda: _settled(off=BLUETOOTH, failed_units={"bt-agent.service"}, bluez=False),
                 [REPAIR, ("reset-failed", "bt-agent.service"), ("rfkill", "block")], {"bluetooth": OFF},
                 id="bluetooth-failed-to-off"),
    # Every later step to Off still runs after one is refused.
    pytest.param({Source.BLUETOOTH: "disabled"},
                 lambda: _settled(fail={("stop", "bt-agent.service"), ("bluez", False)}),
                 [REPAIR, *BLUETOOTH_OFF, *[("bluez", False)] * reconcile._BLUETOOTH_SETTLE_ATTEMPTS, ("rfkill", "block")],
                 {"bluetooth": FAILED_OFF}, id="bluetooth-off-refused"),
    pytest.param({}, lambda: _settled(bluez=False, rfkill=replace(RADIO_FREE, hard_blocked=True)), [REPAIR],
                 {"bluetooth": FAILED_ON}, id="bluetooth-hard-blocked"),
])
def test_one_pass_takes_the_speaker_to_its_intent(
        tmp_path, caplog, accessory_request_file, intent, host, calls, outcomes):
    """Every host action of the pass, in order, and what it reports per source."""
    host = host()
    text = "".join(f"{_key(source)}={value}\n" for source, value in intent.items())
    env, status = _write(tmp_path, text), tmp_path / "status.json"
    outcomes = {**DEFAULTS, **outcomes}
    rc = int(any(result == "failed" for _, _, result, _ in outcomes.values()))

    with caplog.at_level("INFO"):
        assert reconcile.reconcile(env_path=env, ops=host.ops(), status_path=str(status)) == rc

    assert host.calls == calls
    # A unit that the pass starts must already see its fresh marker.
    assert host.published_markers == [0]
    payload = json.loads(status.read_text(encoding="utf-8"))
    keys = ("desired", "effective", "result", "reason")
    assert {source: tuple(row[key] for key in keys) for source, row in payload["sources"].items()} == outcomes
    assert payload["completed_monotonic_ns"] > 0
    assert payload["intent_fingerprint"] == sha256_text(text)
    assert status.stat().st_mode & 0o777 == 0o644
    assert {row["source"]: tuple(row[key] for key in keys)
            for row in event_field_maps(caplog, "source.reconcile")} == outcomes
    assert Path(env).read_text(encoding="utf-8") == text
    # A request file, never a `systemctl start`: the accessory owner's own
    # claim is what makes its pass fresh.
    assert accessory_request_file.exists() is not host.rfkill.hard_blocked
    if accessory_request_file.exists():
        assert accessory_request_file.read_text(encoding="utf-8") == "source-intent"

    if rc == 0:
        host.calls.clear()
        assert reconcile.reconcile(env_path=env, ops=host.ops()) == 0
        assert host.calls == ([] if outcomes["usbsink"] == ON else [REPAIR])


@pytest.mark.parametrize("post_reset_state", [True, None])
def test_a_unit_whose_failed_state_does_not_clear_is_not_started(tmp_path, caplog, post_reset_state):
    host = _settled(off=(SPOTIFY,))
    probes = iter((True, post_reset_state))
    ops = host.ops(unit_failed=lambda unit: unit == SPOTIFY and next(probes))

    assert reconcile.reconcile(env_path=str(tmp_path / "missing.env"), ops=ops) == 1

    assert host.calls == [REPAIR, ("enable", SPOTIFY), ("reset-failed", SPOTIFY)]
    (spotify,) = event_field_maps(caplog, "source.reconcile", source="spotify")
    assert (spotify["desired"], spotify["effective"], spotify["result"]) == FAILED_ON[:3]


def test_bluetooth_enable_waits_for_late_rfkill_registration(tmp_path):
    host = _settled(bluez=False)
    absent = replace(RADIO_FREE, present=False)
    probes = iter((absent, absent, RADIO_FREE))

    assert reconcile.reconcile(env_path=str(tmp_path / "missing.env"),
                               ops=host.ops(rfkill_state=lambda: next(probes, RADIO_FREE))) == 0

    assert next(probes, None) is None
    assert host.bluez is True


@pytest.mark.parametrize(("content", "event", "fields"), [
    (b"JASPER_SOURCE_INTENT_SSHD_SERVICE=disabled\n", "source_intent.rejected_unit",
     {"key": "JASPER_SOURCE_INTENT_SSHD_SERVICE"}),
    (f"{_key(Source.AIRPLAY)}=maybe\n".encode(), "source_intent.bad_value",
     {"source": "airplay", "key": _key(Source.AIRPLAY), "value": "maybe"}),
    # Three UTF-8 bytes a character: the root boundary caps bytes, not characters.
    ("☃".encode() * (source_intent._MAX_INTENT_BYTES // 3 + 1), "source_intent.read_failed", {"error": ANY}),
], ids=["unknown-unit", "malformed-value", "oversized"])
def test_a_bad_intent_file_is_named_and_reaches_no_foreign_unit(tmp_path, caplog, content, event, fields):
    env = tmp_path / "source_intent.env"
    env.write_bytes(content)
    host = _FakeHost()

    assert reconcile.reconcile(env_path=str(env), ops=host.ops()) == 1

    assert event_fields(caplog, event) == fields
    # An unreadable file starts nothing; a bad line does not stop the others.
    assert (("start", SPOTIFY) in host.calls) is bool(host.calls) is (event != "source_intent.read_failed")
    assert not any("sshd" in str(call).lower() for call in host.calls)
    assert host.published_markers


def test_a_damaged_off_stays_off_and_a_save_for_another_source_repairs_the_file(tmp_path):
    env = tmp_path / "source_intent.env"
    env.write_bytes(f"{_key(Source.AIRPLAY)}=dis".encode() + b"\xffbled\n")
    source_intent._default_write_intent(str(env), {_key(Source.SPOTIFY): "enabled"})
    env.read_text(encoding="utf-8")

    host = _FakeHost()
    assert reconcile.reconcile(env_path=str(env), ops=host.ops()) == 1
    assert (host.active.get(AIRPLAY, False), host.active[SPOTIFY]) == (False, True)


def test_source_request_and_reconcile_locks_are_shared_group_writable(tmp_path):
    path, status_path = str(tmp_path / "intent.env"), str(tmp_path / "status.json")

    def kicker():
        _write_target_status(status_path, path, Source.BLUETOOTH, "disabled")
        return {"ok": True}

    source_intent.request_source_intent(
        Source.BLUETOOTH, False, env_path=path, status_path=status_path, kicker=kicker)
    assert reconcile.reconcile(env_path=path, ops=_FakeHost().ops()) == 0

    for lock in ("request", "reconcile"):
        assert os.stat(f"{path}.{lock}.lock").st_mode & 0o777 == 0o660


@pytest.mark.parametrize(("lock_free", "removable", "rc", "events"), [
    (True, True, 0, ["lock", "apply", "unlock"]),
    (True, False, 1, ["lock", "unlock"]),
    (False, True, 1, ["lock"]),
], ids=["applied", "status-not-removable", "lock-timeout"])
def test_a_stale_status_never_outlives_an_invalidating_pass(
        tmp_path, monkeypatch, caplog, lock_free, removable, rc, events):
    env, status = str(tmp_path / "intent.env"), tmp_path / "status.json"
    status.write_text("old", encoding="utf-8") if removable else status.mkdir()
    seen = []

    @contextmanager
    def lock(*, env_path, timeout_sec):
        assert (env_path, timeout_sec) == (env, units.RECONCILE_SYSTEMD_TIMEOUT_SECONDS + 5.0)
        seen.append("lock")
        if not lock_free:
            raise TimeoutError("busy")
        yield
        seen.append("unlock")

    def apply(**kwargs):
        assert (kwargs["env_path"], kwargs["status_path"], status.exists()) == (env, str(status), False)
        seen.append("apply")
        return 0

    monkeypatch.setattr(reconcile, "source_reconcile_lock", lock)
    monkeypatch.setattr(reconcile, "_reconcile_once", apply)

    assert reconcile.reconcile(env_path=env, status_path=str(status), invalidate_status_before=True) == rc

    assert seen == events
    assert status.exists() is not removable
    assert removable or event_fields(caplog, "source_intent.status_invalidation_failed") == {
        "path": str(status), "error": ANY}


def test_blocking_unit_waits_match_owner_oneshot_timeouts(monkeypatch):
    """Client waits outlast source service and owner-oneshot contracts, and
    only the two symlink verbs carry `--no-reload` (#3639)."""
    calls: list[tuple[list[str], float]] = []

    def fake_run(argv, **kwargs):
        calls.append((list(argv), kwargs["timeout"]))
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(reconcile.subprocess, "run", fake_run)
    coupling = units.USB_COUPLING_UNIT
    waits = [
        ("reset-failed", SPOTIFY, 5.0),
        ("start", SPOTIFY, 3.0),
        ("start", AIRPLAY, units.unit_action_timeout_sec(AIRPLAY, "start")),
        ("start", USB, units.unit_action_timeout_sec(USB, "start")),
        ("restart", GADGET, units.unit_action_timeout_sec(GADGET, "restart")),
        ("stop", "bt-agent.service", 11.0),
        ("start", units._ACCESSORY_RECONCILE_UNIT, 65.0),
        ("start", coupling, units._OWNER_UNIT_ACTION_TIMEOUT_SEC[coupling]),
    ]
    for verb, unit, _timeout in waits:
        assert reconcile._run_unit_action(unit, verb) == (0, "")
    for enabled in (True, False):
        assert reconcile._run_systemctl(SPOTIFY, enabled) == (0, "")
    assert calls == [
        *((["systemctl", verb, unit], timeout) for verb, unit, timeout in waits),
        *((["systemctl", verb, "--no-reload", SPOTIFY], units._UNIT_ENABLEMENT_ACTION_TIMEOUT_SEC)
          for verb in ("enable", "disable")),
    ]


def test_direct_and_systemd_reconcile_invocations_serialize_before_read(tmp_path, monkeypatch):
    first_entered, release_first, second_entered = (threading.Event() for _ in range(3))
    calls: list[str] = []

    def reconcile_once(**_kwargs):
        name = threading.current_thread().name
        calls.append(name)
        if name == "first":
            first_entered.set()
            assert release_first.wait(timeout=2)
        else:
            second_entered.set()
        return 0

    monkeypatch.setattr(reconcile, "_reconcile_once", reconcile_once)
    first, second = (
        threading.Thread(target=reconcile.reconcile, kwargs={"env_path": str(tmp_path / "intent.env")}, name=name)
        for name in ("first", "second"))
    first.start()
    assert first_entered.wait(timeout=2)
    second.start()
    assert not second_entered.wait(timeout=0.1)
    release_first.set()
    first.join(timeout=2)
    second.join(timeout=2)
    assert calls == ["first", "second"]


def test_direct_reconcile_is_status_io_free_by_default(tmp_path, monkeypatch):
    monkeypatch.setattr(reconcile, "_default_write_status",
                        lambda *_args, **_kwargs: pytest.fail("unexpected production status write"))
    assert reconcile.reconcile(env_path=str(tmp_path / "missing.env"), ops=_FakeHost().ops()) == 0


@pytest.mark.parametrize(("flags", "invalidates"), [
    ([], False), (["--invalidate-status-before", "--reason", "install"], True)])
def test_main_passes_its_flags_and_returns_the_exit_code(tmp_path, monkeypatch, flags, invalidates):
    status = str(tmp_path / "source-intent" / "status.json")
    seen = {}
    monkeypatch.setattr(reconcile, "reconcile", lambda **kwargs: seen.update(kwargs) or 1)

    assert reconcile.main(["--status-path", status, *flags]) == 1
    assert (seen["status_path"], seen["invalidate_status_before"]) == (status, invalidates)


@pytest.mark.parametrize("shared_allowed", (True, False))
def test_mux_is_started_only_when_the_shared_verdict_allows(monkeypatch, shared_allowed):
    """Nothing else restarts mux once its marker returns; nothing stops it."""
    actions: list[tuple[str, str]] = []
    monkeypatch.setattr(reconcile, "publish_allowed_markers",
                        lambda: {reconcile.SHARED_LABEL: (shared_allowed, None)})
    monkeypatch.setattr(reconcile, "_run_unit_action", lambda unit, verb: actions.append((verb, unit)) or (0, ""))

    reconcile._publish_markers()

    assert actions == ([("start", reconcile._MUX_UNIT)] if shared_allowed else [])


START_TIMEOUT = reconcile_mod._SOURCE_RECONCILE_START_TIMEOUT_SEC


@pytest.mark.parametrize(("grouping_active", "units_changed", "state", "start", "converged", "starts"), [
    # The barrier costs a ~30 s audio-hardware pass, so a solo speaker whose
    # unit plan moved nothing skips it.
    (False, False, "inactive", "ok", True, None),
    (False, True, "inactive", "ok", True, 1),
    (True, False, "inactive", "ok", True, 1),
    # An activating oneshot may have read the old role, and a failed probe is
    # no permission to coalesce with it: join it, then start a fresh pass.
    (True, False, "activating", "ok", True, 2),
    (True, False, "unknown", "ok", True, 2),
    # A wedged old pass is neither interrupted nor falsely acknowledged.
    (True, False, "activating", "timeout", False, 1),
    (True, False, "activating", "nonzero", False, 1),
], ids=["solo-unmoved", "solo-moved", "grouped", "drains-the-old-pass", "unknown-state",
        "barrier-timeout", "barrier-refused"])
def test_sources_converge_after_the_role(
        monkeypatch, grouping_active, units_changed, state, start, converged, starts):
    calls = []

    def fake_run(argv, *, timeout, **_kwargs):
        verb, unit = argv[1:]
        assert (argv[0], unit) == ("systemctl", reconcile_mod.SOURCE_INTENT_RECONCILE_UNIT)
        calls.append((verb, timeout))
        if (verb, state) == ("is-active", "unknown") or (verb, start) == ("start", "timeout"):
            raise subprocess.TimeoutExpired(argv, timeout)
        return subprocess.CompletedProcess(
            argv, int((verb, start) == ("start", "nonzero")),
            stdout=f"{state}\n" if verb == "is-active" else "", stderr="")

    monkeypatch.setattr(reconcile_mod.subprocess, "run", fake_run)

    assert reconcile_mod._converge_sources_after_role(
        grouping_active=grouping_active, units_changed=units_changed) is converged

    control = reconcile_mod._SYSTEMCTL_CONTROL_TIMEOUT_SEC
    assert START_TIMEOUT == reconcile_mod.SOURCE_RECONCILE_SYSTEMD_TIMEOUT_SECONDS + 5.0
    assert calls == ([] if starts is None else [
        ("reset-failed", control), ("is-active", control), *[("start", START_TIMEOUT)] * starts])
