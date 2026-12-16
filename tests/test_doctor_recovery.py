# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The doctor's recovery section reads the owners' records (ADR-0487)."""
from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

import pytest

from jasper.cli.doctor import _evidence, recovery, units
from jasper.cli.doctor._registry import registered_checks
from jasper.cli.doctor._shared import REASON_SYSTEMCTL_UNAVAILABLE
from jasper.control import reboot_record
from jasper.platform import service_units

from ._doctor_audio_runtime_fixtures import _seed_units
from .doctor_test_support import (
    _bootloop_marker,
    _make_unit_states_fake,
    _seed_signal_path,
)

_BOOT = "2b0d6f0e-0d6e-4f57-9a43-5c1e1c0a7a11"
_MUX_PARK = {
    "unit": "jasper-mux.service", "parked_utc": "2026-12-14T10:00:00Z",
    "result": "exit-code", "exit_status": 1, "kind": "crash", "retries": 2,
}


def _park_dir() -> Path:
    path = Path(os.environ["JASPER_PARK_DIR"])
    path.mkdir(parents=True, exist_ok=True)
    return path


@pytest.mark.parametrize(
    ("records", "counts", "status", "reason", "evidence"),
    [
        ({}, None, "ok", "", {"open_parks": 0, "parked_since_boot": 0}),
        ({}, '{"parked": 3, "retried": 7, "recovered": 3}', "ok", "",
         {"open_parks": 0, "recovered_since_boot": 3}),
        ({"jasper-mux.service.json": json.dumps(_MUX_PARK)},
         '{"parked": 1, "retried": 2, "recovered": 0}', "warn",
         recovery.REASON_UNITS_PARKED, {"open_parks": 1, "retried_since_boot": 2}),
        ({"jasper-mux.service.json": "{torn"}, None, "warn",
         recovery.REASON_PARK_RECORD_UNREADABLE, {"open_parks": 1}),
        ({}, "{torn", "warn", recovery.REASON_PARK_RECORD_UNREADABLE, {"open_parks": 0}),
    ],
    ids=["none", "none-after-recoveries", "parked", "unintelligible-record",
         "unreadable-counts"],
)
def test_recovery_parks(records, counts, status, reason, evidence):
    if records or counts:
        park_dir = _park_dir()
        for name, text in records.items():
            (park_dir / name).write_text(text)
        if counts is not None:
            (park_dir / ".counts").write_text(counts)
    result = recovery.check_recovery_parks()
    assert (result.status, result.reason) == (status, reason)
    assert evidence.items() <= result.evidence.items()


@pytest.mark.parametrize(
    ("record", "status", "reason", "cause"),
    [
        (None, "ok", "", reboot_record.CAUSE_UNKNOWN),
        ({"cause": "requested", "detail": "reboot", "at": 1.0, "boot_id": "x"},
         "ok", "", reboot_record.CAUSE_REQUESTED),
        ({"cause": "supervisor", "detail": "loadavg", "at": 1.0, "boot_id": "x"},
         "warn", recovery.REASON_RECOVERY_REBOOT, reboot_record.CAUSE_SUPERVISOR),
        ("{torn", "ok", "", reboot_record.CAUSE_UNKNOWN),
    ],
    ids=["no-record", "requested", "supervisor", "unreadable"],
)
def test_last_boot_cause(monkeypatch, record, status, reason, cause):
    monkeypatch.setattr(reboot_record, "read_current_boot_id", lambda: _BOOT)
    Path(os.environ["JASPER_FIRMWARE_RSTS"]).write_bytes(b"\x00\x00\x10\x20")
    if record is not None:
        record_dir = Path(os.environ["JASPER_REBOOT_RECORD_DIR"])
        record_dir.mkdir(parents=True, exist_ok=True)
        text = record if isinstance(record, str) else json.dumps(
            {**record, "taken_by_boot": _BOOT},
        )
        (record_dir / reboot_record.LAST_BOOT_NAME).write_text(text)
    result = recovery.check_last_boot_cause()
    assert (result.status, result.reason) == (status, reason)
    assert result.evidence["cause"] == cause
    assert result.evidence["firmware_reset_status"] == "00001020"


@pytest.mark.parametrize(
    ("props", "status", "reason"),
    [
        ({"RuntimeWatchdogUSec": "1min", "WatchdogLastPingTimestampMonotonic": "9012345"},
         "ok", recovery.REASON_WATCHDOG_ARMED),
        ({"RuntimeWatchdogUSec": "infinity", "WatchdogLastPingTimestampMonotonic": "9012345"},
         "ok", recovery.REASON_WATCHDOG_ARMED),
        ({"RuntimeWatchdogUSec": "0"}, "warn", recovery.REASON_WATCHDOG_OFF),
        ({"RuntimeWatchdogUSec": "1min", "WatchdogLastPingTimestampMonotonic": "0"},
         "warn", recovery.REASON_WATCHDOG_NOT_PINGED),
        ({"RuntimeWatchdogUSec": "1min"}, "warn", recovery.REASON_WATCHDOG_NOT_PINGED),
        (None, "skipped", REASON_SYSTEMCTL_UNAVAILABLE),
    ],
    ids=["armed", "armed-device-default", "off", "not-pinged", "ping-unreadable", "unreadable"],
)
def test_hardware_watchdog(monkeypatch, props, status, reason):
    monkeypatch.setattr(recovery, "read_manager_properties", lambda *p: props)
    result = recovery.check_hardware_watchdog()
    assert (result.status, result.reason) == (status, reason)


def test_every_recovery_row_is_registered():
    expected = {
        "check_recovery_parks", "check_camilla_recover_park",
        "check_outputd_failure_reconcile_park", "check_usb_host_controllers",
        "check_usb_hcd_recovery_watcher", "check_bootloop_guard",
        "check_supervisor_reboot_state", "check_last_boot_cause",
        "check_hardware_watchdog",
    }
    assert {c.id for c in registered_checks(only="recovery")} == expected


# ------------------------------------------------------- supervisor reboot state


@pytest.mark.parametrize(
    "payload, offset, status, reason",
    [
        (None, None, "ok", recovery.REASON_REBOOT_STATE_ABSENT),
        # A corrupt file must name itself so the operator knows what to delete.
        ("{ not json", None, "warn", recovery.REASON_REBOOT_STATE_CORRUPT),
        (
            json.dumps({"last_reboot_at": "nope"}), None, "warn",
            recovery.REASON_REBOOT_STATE_CORRUPT,
        ),
        (None, -7200, "ok", recovery.REASON_REBOOT_STATE_ARMED),
        # fake-hwclock + NTP routinely produce small negative ages at boot.
        (None, 60, "ok", recovery.REASON_REBOOT_STATE_ARMED),
        (
            None, recovery._REBOOT_STATE_FUTURE_SKEW_SEC * 2, "warn",
            recovery.REASON_REBOOT_STATE_FUTURE_DATED,
        ),
    ],
    ids=["absent", "corrupt", "wrong-shape", "recent", "small-skew", "large-skew"],
)
def test_classify_reboot_state_verdicts(
    tmp_path, payload, offset, status, reason
):
    p = tmp_path / "reboot.json"
    now = time.time()
    if offset is not None:
        p.write_text(json.dumps({"last_reboot_at": now + offset}), encoding="utf-8")
    elif payload is not None:
        p.write_text(payload, encoding="utf-8")

    res = recovery.check_supervisor_reboot_state(p, now=now)

    assert res.status == status
    assert res.reason == reason


# ---------------------------------------------------------- boot-loop guard


_ARMED = {
    "tripped": False,
    "boots_in_window": 1,
    "threshold": 3,
    "window_sec": 3600,
    "checked_at": 1000,
    "reason": "systemd",
    "units": ["jasper-camilla.service"],
}


@pytest.mark.parametrize(
    "payload, reason",
    [
        # guard never ran this boot (dev host, fresh install)
        (None, recovery.REASON_BOOTLOOP_GUARD_NOT_RUN),
        (json.dumps(_ARMED), recovery.REASON_BOOTLOOP_GUARD_ARMED),
        # The reader is fail-soft ({'ran': False}) and the guard is fail-open,
        # so a torn marker reads as "never ran" — armed, not broken.
        ("{torn", recovery.REASON_BOOTLOOP_GUARD_NOT_RUN),
    ],
    ids=["absent", "untripped", "corrupt"],
)
def test_bootloop_guard_reports_armed(monkeypatch, tmp_path, payload, reason):
    _bootloop_marker(monkeypatch, tmp_path, payload)

    res = recovery.check_bootloop_guard()

    assert res.status == "ok"
    assert res.reason == reason


def test_bootloop_guard_warns_on_a_reload_failure(monkeypatch, tmp_path):
    _bootloop_marker(
        monkeypatch,
        tmp_path,
        json.dumps({**_ARMED, "reload_ok": False, "boots_in_window": 3}),
    )

    res = recovery.check_bootloop_guard()

    assert res.status == "warn"
    assert res.reason == recovery.REASON_BOOTLOOP_GUARD_RELOAD_FAILED


def test_bootloop_guard_tripped_names_the_units_and_the_recovery(
    monkeypatch, tmp_path
):
    """StartLimitAction=none parks the sick unit failed; reset-failed + start
    is what actually recovers it."""
    _bootloop_marker(
        monkeypatch,
        tmp_path,
        json.dumps(
            {
                **_ARMED,
                "tripped": True,
                "boots_in_window": 3,
                "units": ["jasper-camilla.service", "jasper-voice.service"],
            }
        ),
    )

    res = recovery.check_bootloop_guard()

    assert res.status == "warn"
    assert res.reason == recovery.REASON_BOOTLOOP_GUARD_TRIPPED


# ---------------------------------------------- check_camilla_recover_park


def _camilla_recover_park_check(monkeypatch, tmp_path, *, record: str | None, active: str):
    """Drive the real reader + the real unit-active cross-check: a record
    file on disk (or none) plus jasper-camilla's seeded ActiveState."""
    if record is not None:
        (tmp_path / "jasper-camilla.service.json").write_text(record)
    monkeypatch.setenv("JASPER_PARK_DIR", str(tmp_path))
    _seed_units(active=active)
    return recovery.check_camilla_recover_park()


_CAMILLA_PARK_RECORD = (
    '{"unit":"jasper-camilla.service","parked_utc":"2026-01-15T12:00:00Z",'
    '"result":"exit-code","exit_status":1,"kind":"crash","retries":2}\n'
)


@pytest.mark.parametrize(
    "record, active, status, reason",
    [
        (None, "inactive", "ok", ""),
        (_CAMILLA_PARK_RECORD, "inactive",
         "fail", recovery.REASON_CAMILLA_GRAPH_PARKED),
        (_CAMILLA_PARK_RECORD, "active", "ok", ""),
    ],
    ids=["no-record", "parked-unit-inactive", "recovering-unit-active"],
)
def test_camilla_recover_park_verdicts(
    tmp_path, monkeypatch, record, active, status, reason,
):
    """No record is healthy; a record while camilla is NOT active is a park
    (fail); a record while camilla IS active is a recovery the next sweep
    clears (ok)."""
    result = _camilla_recover_park_check(
        monkeypatch, tmp_path, record=record, active=active,
    )

    assert (result.status, result.reason) == (status, reason)


# --------------------------------------- check_outputd_failure_reconcile_park


def _park_check(monkeypatch, tmp_path, *, record: str | None, unit: dict):
    target = tmp_path / "failure-reconcile.park"
    if record is not None:
        target.write_text(record)
    monkeypatch.setenv("JASPER_OUTPUTD_RECONCILE_PARK_STATE", str(target))
    monkeypatch.setattr(
        _evidence, "read_unit_states",
        _make_unit_states_fake({"jasper-outputd.service": unit}),
    )
    return recovery.check_outputd_failure_reconcile_park()


_PARK = "parked_at=1000\nexit_status=78\nreason=config_exit\n"
_RUNNING = {"active_state": "active", "result": "success"}
_FAILED = {"active_state": "failed", "result": "exit-code"}
_ACTIVATING = {"active_state": "activating", "sub_state": "start", "result": "success"}


@pytest.mark.parametrize(
    "record, unit, status, reason, silent",
    [
        (None, _RUNNING, "ok", "", False),
        (None, _FAILED, "fail", recovery.REASON_OUTPUTD_UNIT_FAILED, True),
        (None, _ACTIVATING, "warn", recovery.REASON_OUTPUTD_UNIT_UNSTABLE, False),
        (_PARK, _FAILED, "fail", recovery.REASON_OUTPUTD_PARKED, True),
        (_PARK, _RUNNING, "warn",
         recovery.REASON_OUTPUTD_PARK_RECORD_STALE, False),
    ],
    ids=["healthy", "failed-no-record", "unstable-no-record", "parked", "stale-record"],
)
def test_outputd_failure_reconcile_park_verdicts(
    tmp_path, monkeypatch, record, unit, status, reason, silent,
):
    """outputd owns the DAC write loop, so both fail branches prove silence —
    here with jasper-control unreachable, which is when these rows carry it."""

    _seed_signal_path(None)
    result = _park_check(monkeypatch, tmp_path, record=record, unit=unit)
    assert (result.status, result.reason) == (status, reason)
    assert result.speaker_silent is silent


def test_outputd_failure_reconcile_park_ok_reports_previous_park(
    tmp_path, monkeypatch,
):
    target = tmp_path / "failure-reconcile.park"
    (tmp_path / "failure-reconcile.park.last").write_text(
        "parked_at=1000\nexit_status=78\nreason=config_exit\nunparked_at=1200\n"
    )
    monkeypatch.setenv("JASPER_OUTPUTD_RECONCILE_PARK_STATE", str(target))
    monkeypatch.setattr(
        _evidence, "read_unit_states", _make_unit_states_fake({
            "jasper-outputd.service": _RUNNING,
        }),
    )

    result = recovery.check_outputd_failure_reconcile_park()

    assert result.status == "ok"
    assert result.reason == recovery.REASON_OUTPUTD_PREVIOUSLY_PARKED


def test_outputd_failure_reconcile_park_ok_tolerates_no_last_park(
    tmp_path, monkeypatch,
):
    result = _park_check(monkeypatch, tmp_path, record=None, unit=_RUNNING)

    assert result.status == "ok"
    assert result.reason == ""


def test_outputd_failure_reconcile_park_skips_without_systemctl(
    tmp_path, monkeypatch,
):
    monkeypatch.setenv(
        "JASPER_OUTPUTD_RECONCILE_PARK_STATE",
        str(tmp_path / "failure-reconcile.park"),
    )
    monkeypatch.setattr(
        _evidence, "read_unit_states", _make_unit_states_fake(unavailable=True),
    )
    result = recovery.check_outputd_failure_reconcile_park()
    assert result.status == "skipped"
    assert result.reason == recovery.REASON_OUTPUTD_RECONCILE_UNOBSERVED


def test_a_failed_outputd_is_exactly_one_fail_row(tmp_path, monkeypatch):
    """One fact, one row: check_service_runtime_state does not track outputd,
    so the park check is the only check that fails on it."""
    park = _park_check(monkeypatch, tmp_path, record=_PARK, unit=_FAILED)
    generic = units.check_service_runtime_state()
    assert park.status == "fail"
    assert generic.status == "ok"


@pytest.mark.parametrize(
    "parked_at, shown",
    [(1000, "clock unset"), (None, "unrecorded"), (1_800_000_000, "s ago")],
    ids=["pre-2020-clock", "lost-field", "real-age"],
)
def test_a_pre_2020_park_stamp_is_named_not_counted(parked_at, shown):
    """A Pi with no RTC stamps 1970 until NTP lands; "2000000000s ago" is
    worse than saying the clock was unset."""
    assert shown in recovery.parked_ago(parked_at, now=1_800_000_100.0)


# ------------------------------------------------- check_usb_host_controllers


# Verbatim jts3 journal lines. Boot 76d0a6fd is the 09-19 incident (death at
# +14498s, operator re-bind at +14852s); boot 598ea1c4 is the 09-20 one (death
# at +1951s, re-binds at +10899s and +10931s). See #5443.
_XHCI_BOOT = """\
[    5.451243] jts3 kernel: xhci-hcd xhci-hcd.0: xHCI Host Controller
[    5.451355] jts3 kernel: xhci-hcd xhci-hcd.0: new USB bus registered, assigned bus number 1
[    5.451802] jts3 kernel: xhci-hcd xhci-hcd.0: new USB bus registered, assigned bus number 2
[    5.454286] jts3 kernel: xhci-hcd xhci-hcd.1: new USB bus registered, assigned bus number 3
[    5.454748] jts3 kernel: xhci-hcd xhci-hcd.1: new USB bus registered, assigned bus number 4
"""

_XHCI_DEATH_A = """\
[14498.032241] jts3 kernel: xhci-hcd xhci-hcd.0: xHCI host not responding to stop endpoint command
[14498.032955] jts3 kernel: xhci-hcd xhci-hcd.0: xHCI host controller not responding, assume dead
[14498.033411] jts3 kernel: xhci-hcd xhci-hcd.0: HC died; cleaning up
"""

_XHCI_REBIND_A = """\
[14849.856917] jts3 kernel: xhci-hcd xhci-hcd.0: USB bus 2 deregistered
[14849.858254] jts3 kernel: xhci-hcd xhci-hcd.0: USB bus 1 deregistered
[14852.874252] jts3 kernel: xhci-hcd xhci-hcd.0: new USB bus registered, assigned bus number 1
[14852.875478] jts3 kernel: xhci-hcd xhci-hcd.0: new USB bus registered, assigned bus number 2
"""

_XHCI_DEATH_B = """\
[ 1951.472243] jts3 kernel: xhci-hcd xhci-hcd.0: xHCI host not responding to stop endpoint command
[ 1951.472838] jts3 kernel: xhci-hcd xhci-hcd.0: xHCI host controller not responding, assume dead
[ 1951.473060] jts3 kernel: xhci-hcd xhci-hcd.0: HC died; cleaning up
"""

_XHCI_REBIND_B_TWICE = """\
[10896.012543] jts3 kernel: xhci-hcd xhci-hcd.0: USB bus 2 deregistered
[10896.013108] jts3 kernel: xhci-hcd xhci-hcd.0: USB bus 1 deregistered
[10899.024517] jts3 kernel: xhci-hcd xhci-hcd.0: new USB bus registered, assigned bus number 1
[10899.025047] jts3 kernel: xhci-hcd xhci-hcd.0: new USB bus registered, assigned bus number 2
[10928.724361] jts3 kernel: xhci-hcd xhci-hcd.0: USB bus 2 deregistered
[10928.792027] jts3 kernel: xhci-hcd xhci-hcd.0: USB bus 1 deregistered
[10931.808609] jts3 kernel: xhci-hcd xhci-hcd.0: new USB bus registered, assigned bus number 1
[10931.809758] jts3 kernel: xhci-hcd xhci-hcd.0: new USB bus registered, assigned bus number 2
"""

_BOTH_LIVE = {"xhci-hcd.0": True, "xhci-hcd.1": True}
_ZERO_DEAD = {"xhci-hcd.0": False, "xhci-hcd.1": True}


@pytest.mark.parametrize(
    "kernel_log, states, status, reason",
    [
        (_XHCI_BOOT, _BOTH_LIVE, "ok", ""),
        (_XHCI_BOOT + _XHCI_DEATH_A, _ZERO_DEAD,
         "fail", recovery.REASON_USB_HCD_DEAD),
        (_XHCI_BOOT + _XHCI_DEATH_A + _XHCI_REBIND_A, _BOTH_LIVE, "ok", ""),
        (_XHCI_BOOT + _XHCI_DEATH_B, _ZERO_DEAD,
         "fail", recovery.REASON_USB_HCD_DEAD),
        (_XHCI_BOOT + _XHCI_DEATH_B + _XHCI_REBIND_B_TWICE, _BOTH_LIVE,
         "ok", ""),
        ("", {}, "skipped", recovery.REASON_USB_HCD_UNOBSERVED),
    ],
    ids=["clean-boot", "death-09-19", "death-then-rebind-09-19",
         "death-09-20", "death-then-two-rebinds-09-20", "no-xhci-in-log"],
)
def test_a_controller_is_dead_until_the_log_re_registers_its_buses(
    monkeypatch, kernel_log, states, status, reason
):
    """Replay of both real incidents. `HC died` leaves the root hubs registered,
    so only the log separates dead from live — the last marker per controller
    wins, and only a re-bind revives it (#5443)."""
    monkeypatch.setattr(
        recovery, "run",
        lambda *a, **kw: subprocess.CompletedProcess(
            args=[], returncode=0, stdout=kernel_log, stderr="",
        ),
    )

    assert recovery.usb_host_controller_states(kernel_log) == states
    result = recovery.check_usb_host_controllers()
    assert (result.status, result.reason) == (status, reason)


# --------------------------------------------- check_usb_hcd_recovery_watcher


@pytest.mark.parametrize(
    "bound, active_state, status, reason",
    [
        ([], "active", "skipped",
         recovery.REASON_USB_HCD_WATCHER_NOT_APPLICABLE),
        (["xhci-hcd.0"], "active", "ok", ""),
        # Restart=always behind a start limit: a watcher that cannot stay up
        # gives up and sits inactive, silently, while the row above keeps
        # reporting a dead controller nothing is acting on.
        (["xhci-hcd.0", "xhci-hcd.1"], "inactive", "fail",
         recovery.REASON_USB_HCD_WATCHER_DOWN),
        (["xhci-hcd.0"], "failed", "fail",
         recovery.REASON_USB_HCD_WATCHER_DOWN),
    ],
    ids=["no-controller-bound", "watching", "start-limited", "failed"],
)
def test_the_re_bind_watcher_is_required_wherever_a_controller_is_bound(
    monkeypatch, bound, active_state, status, reason
):
    monkeypatch.setattr(
        recovery, "bound_xhci_platform_controllers", lambda *a, **kw: bound,
    )
    monkeypatch.setattr(
        _evidence, "read_unit_states",
        _make_unit_states_fake({
            service_units.USB_HCD_RECOVER_UNIT: {"active_state": active_state},
        }),
    )

    result = recovery.check_usb_hcd_recovery_watcher()
    assert (result.status, result.reason) == (status, reason)


def test_only_a_bound_controller_makes_the_watcher_applicable(tmp_path):
    """The bare driver directory exists wherever the module loaded; it is a
    BOUND controller that gives the watcher something to save."""
    (tmp_path / "bind").write_text("", encoding="utf-8")
    assert recovery.bound_xhci_platform_controllers(tmp_path) == []

    (tmp_path / "xhci-hcd.0").mkdir()
    assert recovery.bound_xhci_platform_controllers(tmp_path) == ["xhci-hcd.0"]
