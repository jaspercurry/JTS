# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The doctor's recovery section reads the owners' records (ADR-0487)."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from jasper.cli.doctor import recovery
from jasper.cli.doctor._shared import REASON_SYSTEMCTL_UNAVAILABLE
from jasper.control import reboot_record

_BOOT = "2b0d6f0e-0d6e-4f57-9a43-5c1e1c0a7a11"
_PARK = {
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
        ({"jasper-mux.service.json": json.dumps(_PARK)},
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
