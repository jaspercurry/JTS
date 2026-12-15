# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""jasper-doctor's recovery section: the rungs of the ADR-0487 ladder,
lowest first. It reads the owners' records and never heals (ADR-0488)."""
from __future__ import annotations

from jasper.control import park_record, reboot_record
from jasper.platform.service_units import read_manager_properties
from ._registry import doctor_check
from ._shared import CheckResult, systemctl_unavailable_result

REASON_UNITS_PARKED = "recovery_units_parked"
REASON_PARK_RECORD_UNREADABLE = "park_record_unreadable"
REASON_RECOVERY_REBOOT = "last_boot_recovery_reboot"
REASON_WATCHDOG_OFF = "hardware_watchdog_off"
REASON_WATCHDOG_NOT_PINGED = "hardware_watchdog_not_pinged"
REASON_WATCHDOG_ARMED = "hardware_watchdog_armed"

_RECOVER_JOURNAL = "journalctl -u 'jasper-recover*'"
# Causes a person or an unrecorded event gives; any other cause is a reboot
# the recovery ladder asked for.
_PLAIN_BOOT_CAUSES = frozenset({reboot_record.CAUSE_REQUESTED, reboot_record.CAUSE_UNKNOWN})
_WATCHDOG_USEC = "RuntimeWatchdogUSec"
_WATCHDOG_PING = "WatchdogLastPingTimestampMonotonic"


@doctor_check()
def check_recovery_parks() -> CheckResult:
    """Units ``jasper-recover`` holds parked. Warn only: a parked unit's own
    row carries its fail and ``speaker_silent``."""
    label = "recovery parks"
    parks = park_record.open_parks()
    counts = park_record.recovery_counts()
    evidence: dict[str, str | int | float | bool | None] = {
        "open_parks": len(parks),
        **({f"{k}_since_boot": v for k, v in vars(counts).items()} if counts else {}),
    }
    parked = [p for p in parks if p.status == "present"]
    bad = [p.unit for p in parks if p.status != "present"]
    if counts is None:
        bad.append(".counts")
    if parked:
        return CheckResult(
            label, "warn",
            "parked: " + ", ".join(
                f"{p.unit} ({p.kind}, since {p.parked_utc}, started again {p.retries}x)"
                for p in parked
            ) + (f"; unreadable: {', '.join(bad)}" if bad else ""),
            reason=REASON_UNITS_PARKED, evidence=evidence,
            remedy=f"each unit's own row names the fault; {_RECOVER_JOURNAL}",
        )
    if bad:
        return CheckResult(
            label, "warn",
            f"park record unreadable: {', '.join(bad)}; a park cannot be ruled out",
            reason=REASON_PARK_RECORD_UNREADABLE, evidence=evidence,
            remedy=f"ls -l {park_record.PARK_DIR}; {_RECOVER_JOURNAL}",
        )
    return CheckResult(label, "ok", "no unit parked", evidence=evidence)


@doctor_check()
def check_last_boot_cause() -> CheckResult:
    """Why the boot before this one ended, from the one reboot record. A
    start-limit, watchdog or power-loss reboot leaves no record and reads
    ``unknown``. The firmware reset word is evidence only (undecoded)."""
    label = "last boot cause"
    last = reboot_record.read_last_boot()
    evidence: dict[str, str | int | float | bool | None] = {
        "cause": last.cause, "detail": last.detail, "at": last.at,
        "firmware_reset_status": last.firmware_reset_status,
    }
    said = last.cause + (f" ({last.detail})" if last.detail else "")
    if last.cause in _PLAIN_BOOT_CAUSES:
        return CheckResult(label, "ok", f"last reboot: {said}", evidence=evidence)
    return CheckResult(
        label, "warn", f"the recovery ladder rebooted the box: {said}",
        reason=REASON_RECOVERY_REBOOT, evidence=evidence,
        remedy="journalctl -b -1 -u jasper-control names the failed probe",
    )


@doctor_check()
def check_hardware_watchdog() -> CheckResult:
    """The floor of the ladder: systemd pets the kernel hardware watchdog.
    The OS image arms it; the repo does not pin it. A configured value does
    not prove a device is there; a non-zero last-ping stamp does.
    ``infinity`` is the device's own timeout, not off (systemd-system.conf(5))."""
    label = "hardware watchdog"
    props = read_manager_properties(_WATCHDOG_USEC, _WATCHDOG_PING)
    value = (props or {}).get(_WATCHDOG_USEC)
    if props is None or value is None:
        return systemctl_unavailable_result(label)
    ping = props.get(_WATCHDOG_PING, "")
    facts: dict[str, str | int | float | bool | None] = {
        "runtime_watchdog": value, "last_ping_monotonic_us": ping or None,
    }
    if value == "0":
        return CheckResult(
            label, "warn", "not armed (RuntimeWatchdogUSec=0): a hung kernel stays hung",
            reason=REASON_WATCHDOG_OFF, evidence=facts,
            remedy="set RuntimeWatchdogSec= in a /etc/systemd/system.conf.d/ drop-in",
        )
    timeout = "device default timeout" if value == "infinity" else value
    if not ping.isdigit() or int(ping) == 0:
        return CheckResult(
            label, "warn", f"configured ({timeout}) but no watchdog device is being pinged",
            reason=REASON_WATCHDOG_NOT_PINGED, evidence=facts,
            remedy="ls -l /dev/watchdog*; systemctl show -p WatchdogDevice",
        )
    return CheckResult(
        label, "ok", f"armed, {timeout}", reason=REASON_WATCHDOG_ARMED, evidence=facts,
    )
