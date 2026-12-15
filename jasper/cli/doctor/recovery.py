# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""jasper-doctor's recovery section: the rungs of the ADR-0487 ladder,
lowest first. It reads the owners' records and never heals (ADR-0488)."""
from __future__ import annotations

from jasper.control import park_record, reboot_record
from jasper.platform.service_units import read_manager_property
from ._registry import doctor_check
from ._shared import CheckResult

REASON_UNITS_PARKED = "recovery_units_parked"
REASON_PARK_RECORD_UNREADABLE = "park_record_unreadable"
REASON_RECOVERY_REBOOT = "last_boot_recovery_reboot"
REASON_WATCHDOG_OFF = "hardware_watchdog_off"
REASON_WATCHDOG_UNREADABLE = "hardware_watchdog_unreadable"

_RECOVER_JOURNAL = "journalctl -u 'jasper-recover*'"
# Causes a person or an unrecorded event gives; any other cause is a reboot
# the recovery ladder asked for.
_PLAIN_BOOT_CAUSES = frozenset({reboot_record.CAUSE_REQUESTED, reboot_record.CAUSE_UNKNOWN})
_WATCHDOG_OFF_VALUES = frozenset({"0", "infinity"})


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
    The OS image arms it; the repo does not pin it."""
    label = "hardware watchdog"
    value = read_manager_property("RuntimeWatchdogUSec")
    evidence: dict[str, str | int | float | bool | None] = {"runtime_watchdog": value}
    if value is None:
        return CheckResult(
            label, "warn", "systemd's RuntimeWatchdogUSec could not be read",
            reason=REASON_WATCHDOG_UNREADABLE, evidence=evidence,
            remedy="systemctl show -p RuntimeWatchdogUSec",
        )
    if value in _WATCHDOG_OFF_VALUES:
        return CheckResult(
            label, "warn",
            f"not armed (RuntimeWatchdogUSec={value}): a hung kernel stays hung",
            reason=REASON_WATCHDOG_OFF, evidence=evidence,
            remedy="set RuntimeWatchdogSec= in a /etc/systemd/system.conf.d/ drop-in",
        )
    return CheckResult(label, "ok", f"armed, {value}", evidence=evidence)
