# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""jasper-doctor's recovery section: the rungs of the ADR-0487 ladder,
lowest first. It reads the owners' records and never heals (ADR-0488)."""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

from jasper.control import reboot_record
from jasper.platform import park_record
from jasper.control.bootloop_guard_state import snapshot as _bootloop_guard_snapshot
from jasper.control.system_supervisor import DEFAULT_REBOOT_STATE_PATH
from jasper.platform.service_units import (
    CAMILLA_SERVICE,
    USB_HCD_RECOVER_UNIT,
    read_manager_properties,
)
from jasper.control import outputd_failure_reconcile_state
from ._evidence import evidence
from ._registry import doctor_check
from ._shared import (
    CheckResult,
    parked_ago,
    run,
    silence_unobserved,
    systemctl_unavailable_result,
)

REASON_UNITS_PARKED = "recovery_units_parked"
REASON_PARK_RECORD_UNREADABLE = "park_record_unreadable"
REASON_RECOVERY_REBOOT = "last_boot_recovery_reboot"
REASON_WATCHDOG_OFF = "hardware_watchdog_off"
REASON_WATCHDOG_NOT_PINGED = "hardware_watchdog_not_pinged"
REASON_WATCHDOG_ARMED = "hardware_watchdog_armed"

REASON_CAMILLA_PARK_RECORD_UNREADABLE = "camilla_park_record_unreadable"
REASON_CAMILLA_PARK_RECORD_UNINTELLIGIBLE = "camilla_park_record_unintelligible"
REASON_CAMILLA_GRAPH_PARKED = "camilla_graph_parked"

REASON_REBOOT_STATE_ABSENT = "reboot_state_absent"
REASON_REBOOT_STATE_UNREADABLE = "reboot_state_unreadable"
REASON_REBOOT_STATE_CORRUPT = "reboot_state_corrupt"
REASON_REBOOT_STATE_FUTURE_DATED = "reboot_state_future_dated"
REASON_REBOOT_STATE_ARMED = "reboot_state_armed"

REASON_OUTPUTD_RECONCILE_UNOBSERVED = "outputd_failure_reconcile_unobserved"
REASON_OUTPUTD_PARK_RECORD_STALE = "outputd_park_record_stale"
REASON_OUTPUTD_UNIT_FAILED = "outputd_failed_without_park_record"
REASON_OUTPUTD_UNIT_UNSTABLE = "outputd_unstable_without_park_record"
REASON_OUTPUTD_PARKED = "outputd_failure_reconcile_parked"
REASON_OUTPUTD_PREVIOUSLY_PARKED = "outputd_previously_parked"

REASON_USB_HCD_DEAD = "usb_host_controller_dead"
REASON_USB_HCD_UNOBSERVED = "usb_host_controllers_unobserved"
REASON_USB_HCD_WATCHER_DOWN = "usb_host_controller_watcher_down"
REASON_USB_HCD_WATCHER_NOT_APPLICABLE = "usb_host_controller_watcher_not_applicable"

REASON_BOOTLOOP_GUARD_NOT_RUN = "bootloop_guard_not_run"
REASON_BOOTLOOP_GUARD_RELOAD_FAILED = "bootloop_guard_reload_failed"
REASON_BOOTLOOP_GUARD_ARMED = "bootloop_guard_armed"
REASON_BOOTLOOP_GUARD_TRIPPED = "bootloop_guard_tripped"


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
    facts: dict[str, str | int | float | bool | None] = {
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
            reason=REASON_UNITS_PARKED, evidence=facts,
            remedy=f"each unit's own row names the fault; {_RECOVER_JOURNAL}",
        )
    if bad:
        return CheckResult(
            label, "warn",
            f"park record unreadable: {', '.join(bad)}; a park cannot be ruled out",
            reason=REASON_PARK_RECORD_UNREADABLE, evidence=facts,
            remedy=f"ls -l {park_record.PARK_DIR}; {_RECOVER_JOURNAL}",
        )
    return CheckResult(label, "ok", "no unit parked", evidence=facts)


@doctor_check(core=True)
def check_camilla_recover_park() -> CheckResult:
    """The core DSP graph is not parked by ``jasper-recover`` (ADR-0487).

    A record while jasper-camilla is not active is a park: ``fail``, because
    the speaker emits nothing. A record while the unit is active again is
    ``ok``: the next sweep clears it once the unit has stayed up 60 s.
    """
    label = "camilla recovery park"
    record = park_record.read_unit(CAMILLA_SERVICE)
    status = record["status"]
    journal = f"journalctl -u jasper-recover@{CAMILLA_SERVICE}.service"
    if status == "absent":
        return CheckResult(label, "ok", "no core-graph park this boot")
    if status != "present":
        return CheckResult(
            label, "warn",
            f"park record at {record['path']} is {status}; a park cannot be ruled out",
            reason=REASON_CAMILLA_PARK_RECORD_UNREADABLE if status == "unreadable"
            else REASON_CAMILLA_PARK_RECORD_UNINTELLIGIBLE,
            remedy=journal, unit=CAMILLA_SERVICE,
        )
    kind = record["kind"]
    seen = (
        f"{kind} park since {record['parked_utc']} (result={record['result']}, "
        f"exit={record['exit_status']}, started again {record['retries']}x)"
    )
    if evidence.unit_active(CAMILLA_SERVICE):
        return CheckResult(label, "ok", f"running again after a {seen}")
    deliberate = kind == "deliberate"
    return CheckResult(
        label, "fail",
        f"PARKED: {seen}; " + (
            "not retried until it is started by hand or a deploy" if deliberate
            else "jasper-recover starts it again every 3 minutes"
        ),
        reason=REASON_CAMILLA_GRAPH_PARKED, unit=CAMILLA_SERVICE,
        remedy=(
            f"fix why CamillaDSP refused to run, then systemctl start {CAMILLA_SERVICE}"
            if deliberate else f"{journal} names what held the ALSA devices"
        ),
    )


@doctor_check(core=True)
def check_outputd_failure_reconcile_park() -> CheckResult:
    """outputd is running, and carries no park record from its stop helper.

    Why a stop can park outputd for good: see
    deploy/bin/jasper-outputd-failure-reconcile. This check owns outputd's
    runtime state (it is deliberately not in ``units.UNITS``), so one
    failed outputd is one fail row — including a stuck ``activating``/
    ``deactivating`` unit, which warns rather than fails: not yet silent, but
    not settled either.
    """
    label = "outputd failure-reconcile"
    reader = outputd_failure_reconcile_state
    unit_state = evidence.unit_state(reader.UNIT)
    state = reader.snapshot(unit_state)
    reason = state.get("reason")
    path = state.get("path")

    if reason == reader.REASON_UNOBSERVED:
        error = state.get("error")
        return CheckResult(
            label, "skipped",
            f"park record at {path} unreadable ({error})" if error
            else "systemctl unavailable — a park cannot be ruled out",
            reason=REASON_OUTPUTD_RECONCILE_UNOBSERVED,
        )
    if reason == reader.REASON_PARKED:
        return CheckResult(
            label, "fail",
            "PARKED — jasper-outputd's stop helper recorded a park "
            f"{parked_ago(state.get('parked_at'))} "
            f"(exit_status={state.get('exit_status') or '?'}, "
            f"reason={state.get('park_reason') or '?'}) and nothing retries "
            "it. Fix the output env, then run "
            "`systemctl reset-failed jasper-outputd && "
            f"jasper-unpark {path} outputd.retry_admitted && "
            "systemctl start jasper-outputd`.",
            speaker_silent=silence_unobserved(),
            reason=REASON_OUTPUTD_PARKED,
        )
    if reason == reader.REASON_UNIT_FAILED:
        return CheckResult(
            label, "fail",
            f"{reader.UNIT} is failed with no park record — its stop helper "
            "did not judge this terminal, so systemd's Restart=on-failure "
            "should be retrying. Check `journalctl -u jasper-outputd`.",
            speaker_silent=silence_unobserved(),
            reason=REASON_OUTPUTD_UNIT_FAILED,
        )
    if reason == reader.REASON_UNIT_UNSTABLE:
        active = str((unit_state or {}).get("active_state") or "?")
        sub = str((unit_state or {}).get("sub_state") or "?")
        n_restarts = (unit_state or {}).get("n_restarts")
        detail = (
            f"{reader.UNIT} is {active}/{sub} with no park record — stuck "
            "mid-transition. Check `systemctl status jasper-outputd`."
        )
        if n_restarts:
            detail += f" NRestarts={n_restarts}."
        return CheckResult(
            label, "warn", detail,
            reason=REASON_OUTPUTD_UNIT_UNSTABLE,
        )
    if reason == reader.REASON_RECORD_STALE:
        return CheckResult(
            label, "warn",
            f"park record at {path} is stale — outputd is running, so the "
            "unit's ExecStartPost removal did not fire. Delete it; a later "
            "unrelated failure would otherwise read as this park.",
            reason=REASON_OUTPUTD_PARK_RECORD_STALE,
        )
    last_park = state.get("last_park")
    detail = f"{reader.UNIT} is running and carries no park record"
    if isinstance(last_park, dict):
        detail += f" (last park {parked_ago(last_park.get('parked_at'))})"
        return CheckResult(label, "ok", detail, reason=REASON_OUTPUTD_PREVIOUSLY_PARKED)
    return CheckResult(label, "ok", detail)


# Both markers name their controller: `xhci-hcd xhci-hcd.0: <message>`.
_XHCI_LINE = re.compile(r"xhci-hcd ([^\s:]+): (.*)")

# `HC died` does NOT deregister the root hubs: they stay registered and `lsusb`
# still lists them, so sysfs and `lsusb -t` cannot tell a dead controller from a
# live one with nothing plugged in. The kernel log is the only evidence. A
# re-bind is what deregisters and re-registers the buses. See #5443.
_HCD_DEAD_MARKER = "HC died"
_HCD_LIVE_MARKER = "new USB bus registered"


def usb_host_controller_states(kernel_log: str) -> dict[str, bool]:
    """Map xHCI controller name -> alive, over one boot's kernel log.

    Last marker wins: `new USB bus registered` (boot, or a driver re-bind)
    means live; `HC died` means dead. A controller with neither marker in the
    log is absent from the result rather than guessed at."""
    states: dict[str, bool] = {}
    for line in kernel_log.splitlines():
        match = _XHCI_LINE.search(line)
        if match is None:
            continue
        name, message = match.group(1), match.group(2)
        if _HCD_DEAD_MARKER in message:
            states[name] = False
        elif _HCD_LIVE_MARKER in message:
            states[name] = True
    return states


@doctor_check(probe=True)
def check_usb_host_controllers() -> CheckResult:
    """Name a USB host controller the kernel has declared dead (#5443): every
    device on it, a mic array included, is gone until a re-bind, while the
    rows downstream report only an absent card."""
    name = "usb host controllers"
    proc = run(
        ["journalctl", "-k", "-b", "0", "--grep", "xhci-hcd",
         "--output", "short-monotonic", "--no-pager"],
        timeout=8.0,
    )
    if proc.returncode != 0:
        return CheckResult(
            name, "skipped",
            f"could not read kernel log: {proc.stderr.strip() or 'unknown error'}",
            reason=REASON_USB_HCD_UNOBSERVED,
        )
    states = usb_host_controller_states(proc.stdout)
    if not states:
        return CheckResult(
            name, "skipped", "no xHCI controller in this boot's kernel log",
            reason=REASON_USB_HCD_UNOBSERVED,
        )
    dead = sorted(n for n, alive in states.items() if not alive)
    if dead:
        return CheckResult(
            name, "fail",
            ", ".join(dead) + " declared dead by the kernel — every device on "
            "it is gone and stays gone (`journalctl -k -b 0 | grep 'HC died'`). "
            "Re-bind the platform driver: `echo <name> | sudo tee "
            "/sys/bus/platform/drivers/xhci-hcd/unbind; sleep 3; echo <name> | "
            "sudo tee /sys/bus/platform/drivers/xhci-hcd/bind` — it can take "
            "two rounds before the devices re-enumerate.",
            reason=REASON_USB_HCD_DEAD,
        )
    return CheckResult(
        name, "ok", f"{len(states)} live: " + ", ".join(sorted(states)),
    )


#: The platform driver the recovery watcher writes. A controller BOUND here is
#: what makes the watcher applicable; the bare directory exists wherever the
#: module loaded.
XHCI_PLATFORM_DRIVER_DIR = Path("/sys/bus/platform/drivers/xhci-hcd")


def bound_xhci_platform_controllers(
    driver_dir: Path = XHCI_PLATFORM_DRIVER_DIR,
) -> list[str]:
    """Names of the xHCI controllers bound to the platform driver."""
    try:
        return sorted(
            entry.name for entry in driver_dir.glob("xhci-hcd.*")
        )
    except OSError:
        return []


@doctor_check()
def check_usb_hcd_recovery_watcher() -> CheckResult:
    """The re-bind watcher is running on a box that has a controller to save.

    Its unit is Restart=always behind a start limit, so a watcher that cannot
    stay up stops trying and sits inactive — the row above would then go on
    reporting a dead controller nothing is acting on (#5443)."""
    label = "usb host controller recovery"
    controllers = bound_xhci_platform_controllers()
    if not controllers:
        return CheckResult(
            label, "skipped", "no xHCI controller bound to the platform driver",
            reason=REASON_USB_HCD_WATCHER_NOT_APPLICABLE,
        )
    states = evidence.unit_states()
    if states is None:
        return systemctl_unavailable_result(label)
    state = states.get(USB_HCD_RECOVER_UNIT) or {}
    active = str(state.get("active_state") or "unknown")
    if active != "active":
        return CheckResult(
            label, "fail",
            f"{USB_HCD_RECOVER_UNIT} is {active} while "
            + ", ".join(controllers)
            + " are bound — a controller the kernel kills stays dead until a "
            "human re-binds it. Run `systemctl status "
            f"{USB_HCD_RECOVER_UNIT}`; a start-limited unit needs "
            f"`systemctl reset-failed {USB_HCD_RECOVER_UNIT}`.",
            reason=REASON_USB_HCD_WATCHER_DOWN,
        )
    return CheckResult(
        label, "ok", f"watching {len(controllers)}: " + ", ".join(controllers),
    )


@doctor_check()
def check_bootloop_guard() -> CheckResult:
    """The boot-loop guard's marker: a tripped guard has disarmed reboot
    escalation for this boot with runtime ``StartLimitAction=none`` drop-ins.
    A missing or corrupt marker (the guard never ran) reads as armed."""
    name = "boot-loop guard"
    snap = _bootloop_guard_snapshot()
    if not snap.get("ran"):
        return CheckResult(
            name, "ok",
            "no marker this boot — guard armed (reboot escalation active)",
            reason=REASON_BOOTLOOP_GUARD_NOT_RUN,
        )
    if snap.get("reload_ok") is False:
        units = [str(u) for u in (snap.get("units") or [])]
        return CheckResult(
            name, "warn",
            "boot-loop guard attempted to disarm reboot escalation, but "
            "`systemctl daemon-reload` failed, so the drop-ins were not "
            "confirmed active. Units with written drop-ins: " +
            (", ".join(units) or "(no units recorded)") +
            ". Check `journalctl -u jasper-bootloop-guard`; after fixing "
            "the systemd error, re-run `jasper-bootloop-guard --reason "
            "manual` (or reboot).",
            reason=REASON_BOOTLOOP_GUARD_RELOAD_FAILED,
        )
    if not snap.get("tripped"):
        return CheckResult(
            name, "ok",
            f"guard armed ({snap.get('boots_in_window')} boot(s) in a "
            f"{snap.get('window_sec')}s window, threshold "
            f"{snap.get('threshold')})",
            reason=REASON_BOOTLOOP_GUARD_ARMED,
        )
    units = [str(u) for u in (snap.get("units") or [])]
    return CheckResult(
        name, "warn",
        "TRIPPED — boot loop detected; reboot escalation disarmed this "
        "boot for: " + (", ".join(units) or "(no units recorded)") +
        ". A unit exhausting its restart budget parks failed instead of "
        "rebooting. Fix the failing daemon, then `systemctl reset-failed "
        "<unit> && systemctl start <unit>` (drop-ins self-clear on the "
        "next boot).",
        reason=REASON_BOOTLOOP_GUARD_TRIPPED,
    )


# Wall-clock skew tolerance before a future-dated last-reboot timestamp
# is worth a warning. The Pi has no hardware RTC — fake-hwclock restores
# an old time at boot and NTP corrects it within ~a minute — so small
# negative ages are routine and harmless. Beyond this, the supervisor's
# 24h rate-limit window reads as un-elapsed and a genuinely-needed
# reboot is suppressed until the clock catches up (bounded by the skew,
# but invisible without this line).
_REBOOT_STATE_FUTURE_SKEW_SEC = 300.0


@doctor_check()
def check_supervisor_reboot_state(
    path: Path = DEFAULT_REBOOT_STATE_PATH, *, now: float | None = None,
) -> CheckResult:
    """The supervisor's reboot rate-limit file. The supervisor reads it
    fail-open (missing or corrupt: rate-limit unarmed); this row names which
    of those states the file is in, and a future-dated file, which suppresses
    a needed reboot until the clock catches up."""
    name = "supervisor reboot state"
    now = time.time() if now is None else now
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        # Normal on a fresh install, or any Pi the supervisor has never had
        # to reboot.
        return CheckResult(
            name, "ok", "no supervisor reboot recorded",
            reason=REASON_REBOOT_STATE_ABSENT,
        )
    except OSError as e:
        return CheckResult(
            name, "warn",
            f"unreadable ({e.__class__.__name__}) — supervisor fails open "
            f"(rate-limit unarmed). Check permissions on {path}",
            reason=REASON_REBOOT_STATE_UNREADABLE,
        )
    try:
        data = json.loads(raw)
        last = float(data["last_reboot_at"])
    except (json.JSONDecodeError, KeyError, TypeError, ValueError):
        return CheckResult(
            name, "warn",
            f"corrupt — supervisor fails open (rate-limit unarmed). "
            f"Delete to clear: {path}",
            reason=REASON_REBOOT_STATE_CORRUPT,
        )
    age = now - last
    if age < -_REBOOT_STATE_FUTURE_SKEW_SEC:
        return CheckResult(
            name, "warn",
            f"future-dated by {-age:.0f}s — the reboot rate-limit is "
            "suppressed until wall-clock catches up (no RTC; is NTP "
            "syncing?). Delete to re-arm: " + str(path),
            reason=REASON_REBOOT_STATE_FUTURE_DATED,
        )
    return CheckResult(
        name, "ok",
        f"last supervisor reboot {age / 3600:.1f}h ago — 24h rate-limit armed",
        reason=REASON_REBOOT_STATE_ARMED,
    )


@doctor_check()
def check_last_boot_cause() -> CheckResult:
    """Why the boot before this one ended, from the one reboot record. A
    start-limit, watchdog or power-loss reboot leaves no record and reads
    ``unknown``. The firmware reset word is evidence only (undecoded)."""
    label = "last boot cause"
    last = reboot_record.read_last_boot()
    facts: dict[str, str | int | float | bool | None] = {
        "cause": last.cause, "detail": last.detail, "at": last.at,
        "firmware_reset_status": last.firmware_reset_status,
    }
    said = last.cause + (f" ({last.detail})" if last.detail else "")
    if last.cause in _PLAIN_BOOT_CAUSES:
        return CheckResult(label, "ok", f"last reboot: {said}", evidence=facts)
    return CheckResult(
        label, "warn", f"the recovery ladder rebooted the box: {said}",
        reason=REASON_RECOVERY_REBOOT, evidence=facts,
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
