# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""jasper-doctor checks — usbsink domain.

``jasper-usbgadget.service`` composes up to two functions onto one UDC:
``ncm.usb0`` (the USB management network) and ``uac2.usb0`` (USB Audio Input,
whose readiness marker is ``jasper-usbsink.service``).
:func:`check_usbgadget_composition` alone judges whether what is composed is
what the household asked for; every other row here ``needs=`` it and reports
only what it adds."""
from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess
from collections.abc import Mapping
from typing import Any, NamedTuple

from jasper.output.usb_port_role import (
    UsbPortRoleState,
    gadget_unavailable_detail,
)
from jasper.route.settings import UAC2_LOW_LATENCY_EXPECTED_ATTRS
from jasper.fanin.status import (
    fanin_usbsink_input,
    fanin_usbsink_lane_is_direct,
)
from jasper.local_sources.music_sources import Source
from jasper.output.classify import current_usb_data_role
from jasper.platform.status_socket import FANIN_STATUS_SOCKET
from jasper.local_sources.source_intent import source_intent_enabled
from jasper.platform.service_units import USBGADGET_SERVICE
from jasper.platform.source_intent_units import (
    RECONCILE_UNIT as SOURCE_INTENT_RECONCILE_UNIT,
)
from jasper.output.usbgadget import (
    DEFAULT_UDC_CLASS_DIR,
    GADGET_CONFIGFS_PATH,
    UAC2_CARD_NAME,
    UAC2_CARD_PATH,
    network_wanted,
    udc_host_connected,
)
from jasper.usbsink.live_route import route_live_state_issues
from jasper.usbsink.usb_mic import (
    RELAY_STATUS_PATH,
    USB_MIC_BCD_DEVICE,
    USB_MIC_LATENCY_WARN_MS,
    USB_NO_MIC_BCD_DEVICE,
    USBMIC_UNIT,
    read_intent as read_usb_mic_intent,
    read_relay_report,
)

from ._evidence import evidence
from ._registry import doctor_check
from ._shared import (
    REASON_SOURCE_INTENT_INVALID,
    CheckResult,
    run,
)

REASON_DATA_ROLE_UNAVAILABLE = "data_role_unavailable"
REASON_DATA_ROLE_REBOOT_REQUIRED = "data_role_reboot_required"
REASON_DATA_ROLE_HOST_ONLY = "data_role_host_only"
REASON_DATA_ROLE_GADGET_UNAVAILABLE = "data_role_gadget_unavailable"

REASON_AUDIO_NOT_COMPOSED = "audio_not_composed"
REASON_CARD_MISSING = "card_missing"

REASON_HOST_STREAM_NO_CONTROL = "host_stream_no_control"
REASON_HOST_STREAM_ACTIVE = "host_stream_active"
REASON_HOST_STREAM_IDLE = "host_stream_idle"

REASON_LOW_LATENCY_NOT_APPLICABLE = "low_latency_not_applicable"
REASON_LOW_LATENCY_NO_CLAIM = "low_latency_no_claim"
REASON_LOW_LATENCY_NOT_WANTED = "low_latency_not_wanted"
REASON_LOW_LATENCY_STATUS_UNREADABLE = "low_latency_status_unreadable"
REASON_LOW_LATENCY_LIVE_MISMATCH = "low_latency_live_mismatch"
REASON_LOW_LATENCY_ATTR_MISMATCH = "low_latency_attr_mismatch"
REASON_LOW_LATENCY_ATTR_UNEXPOSED = "low_latency_attr_unexposed"

REASON_MIC_EXPORT_NOT_APPLICABLE = "mic_export_not_applicable"
REASON_MIC_EXPORT_UNEXPECTED_ADVERTISE = "mic_export_unexpected_advertise"
REASON_MIC_EXPORT_DISABLED = "mic_export_disabled"
REASON_MIC_EXPORT_NOT_CONFIGURED = "mic_export_not_configured"
REASON_MIC_EXPORT_AUDIO_NOT_WANTED = "mic_export_audio_not_wanted"
REASON_MIC_EXPORT_NOT_ADVERTISED = "mic_export_not_advertised"
REASON_MIC_EXPORT_DESCRIPTOR_STALE = "mic_export_descriptor_stale"
REASON_MIC_EXPORT_UNIT_INACTIVE = "mic_export_unit_inactive"
REASON_MIC_EXPORT_RELAY_STALE = "mic_export_relay_stale"
REASON_MIC_EXPORT_AUDIO_UNHEALTHY = "mic_export_audio_unhealthy"
REASON_MIC_EXPORT_LATENCY_HIGH = "mic_export_latency_high"

REASON_COMBO_NOT_APPLICABLE = "combo_not_applicable"
REASON_COMBO_UNARMED = "combo_unarmed"
REASON_COMBO_STALE_ARM = "combo_stale_arm"
REASON_COMBO_ARMED = "combo_armed"
REASON_COMBO_DISARMED = "combo_disarmed"

REASON_NAME_OVERRIDE_MISSING = "name_override_missing"
REASON_NAME_STOCK_STRING = "name_stock_string"
REASON_NAME_OVERRIDE_UNREADABLE = "name_override_unreadable"
REASON_NAME_PATCHED = "name_patched"
REASON_NAME_STALE = "name_stale"


REASON_COMPOSITION_STALE_HARDWARE_MISMATCH = "composition_stale_hardware_mismatch"
REASON_COMPOSITION_NOT_APPLICABLE = "composition_not_applicable"
REASON_COMPOSITION_AUDIO_DURING_TRANSITION = "composition_audio_during_transition"
REASON_COMPOSITION_NO_UDC = "composition_no_udc"
REASON_COMPOSITION_RAM_DRIFT = "composition_ram_drift"
REASON_COMPOSITION_ZERO_RAM = "composition_zero_ram"
REASON_COMPOSITION_MISMATCH = "composition_mismatch"
REASON_COMPOSITION_RETAINED_PENDING_REBOOT = "composition_retained_pending_reboot"

USBSINK_UNIT = "jasper-usbsink.service"
USBGADGET_UNIT = USBGADGET_SERVICE
# PartOf= passes a gadget restart only to an ACTIVE readiness marker. The source
# coordinator starts or stops the marker, and publishes the permission from
# which the gadget composes audio.
RECOMPOSE_COMMAND = (
    f"sudo systemctl restart {USBGADGET_UNIT}; "
    f"sudo systemctl start {SOURCE_INTENT_RECONCILE_UNIT}"
)
USBSINK_GADGET_PATH = Path(GADGET_CONFIGFS_PATH)
UAC2_EXPECTED_LOW_LATENCY_ATTRS = UAC2_LOW_LATENCY_EXPECTED_ATTRS
USB_NAME_PATCH_SCHEMA = "3"
# u_audio registers the volatile host-stream rate indicator on the PCM
# interface, not MIXER, and its numid shifts with the composed direction set —
# resolve it by name rather than pinning a numid.
_UAC2_RATE_NUMID_RE = re.compile(r"numid=(\d+),iface=PCM,name='Capture Rate'")
_UAC2_CTL_VALUE_RE = re.compile(r"^\s*: values=(\d+)", re.MULTILINE)


def _lsmod_modules() -> set[str]:
    """Every loaded kernel module name, from one ``lsmod`` per run."""
    proc = run(["lsmod"])
    if proc.returncode != 0:
        return set()
    # lsmod output: first column is the module name.
    return {
        line.split()[0] for line in proc.stdout.splitlines() if line.split()
    }

def _module_loaded(name: str) -> bool:
    """True if `lsmod` shows the named kernel module."""
    return name in evidence.get("lsmod", _lsmod_modules)


def _uac2_capture_rate() -> int | None:
    """Read u_audio's volatile ``Capture Rate`` control, or None if unreadable.

    Subprocesses ``amixer`` because the control is an iface=PCM one the simple
    mixer does not expose, and its output is stable and parseable. ``run`` is
    a bare ``subprocess.run``, so both failure
    modes have to be caught here: alsa-utils is not in install.sh's apt lists,
    and a wedged card — the very state this feeds — can hang the read past the
    timeout. Either one must read as "not observable", never as a doctor crash.
    ``TimeoutExpired`` subclasses ``SubprocessError``, not ``OSError``."""
    try:
        controls = run(["amixer", "-c", UAC2_CARD_NAME, "controls"])
        if controls.returncode != 0:
            return None
        numid = _UAC2_RATE_NUMID_RE.search(controls.stdout)
        if numid is None:
            return None
        value = run(
            ["amixer", "-c", UAC2_CARD_NAME, "cget", f"numid={numid.group(1)}"]
        )
        if value.returncode != 0:
            return None
    except (OSError, subprocess.SubprocessError):
        return None
    match = _UAC2_CTL_VALUE_RE.search(value.stdout)
    return int(match.group(1)) if match else None


def _uac2_function_path() -> Path:
    return USBSINK_GADGET_PATH / "functions" / "uac2.usb0"


def _ncm_function_path() -> Path:
    return USBSINK_GADGET_PATH / "functions" / "ncm.usb0"


def _uac2_present() -> bool:
    """Whether ConfigFS composes the UAC2 audio function, read once per run —
    several checks ask the same existence fact."""
    return evidence.get("uac2_function_present", lambda: _uac2_function_path().exists())


def _ncm_present() -> bool:
    """Whether ConfigFS composes the NCM network function, read once per run."""
    return evidence.get("ncm_function_present", lambda: _ncm_function_path().exists())


def _gadget_dir_present() -> bool:
    """Whether the composite gadget's ConfigFS directory exists at all, read
    once per run."""
    return evidence.get(
        "usbsink_gadget_dir_present", lambda: USBSINK_GADGET_PATH.exists()
    )


def _usb_data_role() -> UsbPortRoleState:
    """`current_usb_data_role()`, read once per doctor run — every check in
    this module asks the same fact."""
    return evidence.get("usb_data_role", current_usb_data_role)


class _AudioIntent(NamedTuple):
    """What `_audio_wanted` observed: whether UAC2 should be composed, the
    machine-stable code for why, and the evidence behind an invalid intent."""

    wanted: bool
    reason: str
    detail: str = ""


def _audio_wanted() -> _AudioIntent:
    """Return whether the gadget should compose UAC2, and why.

    Wanted when the canonical /sources intent is enabled AND local sources are
    allowed (a bonded follower parks it). Derived state — the lifecycle mirror
    unit, fan-in's DIRECT consumer — is a CONSEQUENCE of that intent, reported
    by its own checks, never a precondition that can withdraw the endpoint
    (ADR-0191).

    Keep this in lockstep with ``deploy/usbsink/jasper-usbgadget-compose.sh``,
    the single shell definition that ``jasper-usbgadget-{wanted,up,converge}``
    all source.

    ``reason`` is a code, never prose, so callers branch on it rather than
    sniffing a prefix: intent Off, follower parking, an invalid intent, or
    effective authorization."""
    try:
        enabled = source_intent_enabled(Source.USBSINK)
    except RuntimeError as exc:
        return _AudioIntent(False, REASON_SOURCE_INTENT_INVALID, str(exc))
    if not enabled:
        return _AudioIntent(False, "intent_disabled")
    if evidence.parked_bonded_follower():
        return _AudioIntent(False, "parked_follower")
    return _AudioIntent(True, "enabled")

@doctor_check()
def check_usb_data_role() -> CheckResult:
    """Explain the resolved host/peripheral role and pending reboot state."""

    try:
        state = _usb_data_role()
    except (OSError, RuntimeError, ValueError) as exc:
        return CheckResult(
            "USB data role", "skipped", f"capability state unavailable: {exc}",
            reason=REASON_DATA_ROLE_UNAVAILABLE,
        )
    detail = (
        f"topology={state.board_topology}, desired={state.desired_role}, "
        f"configured={state.configured_role}, active={state.active_role}, "
        f"management_transport={state.management_transport_available}, "
        f"reason={state.reason}"
    )
    if state.reboot_required:
        return CheckResult(
            "USB data role",
            "ok",
            f"{detail}; {gadget_unavailable_detail(state)}",
            reason=REASON_DATA_ROLE_REBOOT_REQUIRED,
        )
    if state.gadget_available:
        return CheckResult(
            "USB data role", "ok", f"{detail}; USB gadget available"
        )
    unavailable = f"{detail}; {gadget_unavailable_detail(state)}"
    if state.desired_role == "host":
        return CheckResult(
            "USB data role", "ok", unavailable,
            reason=REASON_DATA_ROLE_HOST_ONLY,
        )
    return CheckResult(
        "USB data role", "warn", unavailable,
        reason=REASON_DATA_ROLE_GADGET_UNAVAILABLE,
    )

@doctor_check()
def check_usbgadget_composition() -> CheckResult:
    """The composed gadget and its readiness marker must match the *intent*:
    the network kill-switch, and USB Audio Input's saved choice with the role
    gate applied. ``deploy/usbsink/jasper-usbgadget-compose.sh`` holds the truth
    table this recomputes. A missing UDC is a skip: :func:`check_usb_data_role`
    owns that gap."""
    label = "usbgadget composition"
    usb_role = _usb_data_role()
    ncm_present = _ncm_present()
    uac2_present = _uac2_present()
    # None when systemctl gave no answer; then the marker is not judged.
    marker_active = evidence.unit_active(USBSINK_UNIT)
    if not usb_role.management_transport_available:
        if _gadget_dir_present() or marker_active:
            return CheckResult(
                label,
                "fail",
                "gadget is composed while the resolved USB hardware role is "
                f"unavailable ({usb_role.reason}); stop {USBGADGET_UNIT} and "
                "reboot if a role change is pending.",
                reason=REASON_COMPOSITION_STALE_HARDWARE_MISMATCH,
            )
        return CheckResult(
            label,
            "skipped",
            f"nothing composed; USB gadget unavailable ({usb_role.reason})",
            reason=REASON_COMPOSITION_NOT_APPLICABLE,
        )
    if not usb_role.gadget_available and (uac2_present or marker_active):
        return CheckResult(
            label,
            "fail",
            "USB audio remains composed during a management-only role "
            f"transition ({usb_role.reason}). Run: {RECOMPOSE_COMMAND}",
            reason=REASON_COMPOSITION_AUDIO_DURING_TRANSITION,
        )
    udc_dir = Path(os.environ.get("JASPER_UDC_CLASS_DIR", DEFAULT_UDC_CLASS_DIR))
    try:
        has_udc = udc_dir.is_dir() and any(udc_dir.iterdir())
    except OSError:
        has_udc = False
    if not has_udc:
        return CheckResult(
            label, "skipped",
            "no UDC present (fresh install pre-reboot, or non-gadget-"
            "capable hardware) — see check_usb_data_role",
            reason=REASON_COMPOSITION_NO_UDC,
        )

    want_network = network_wanted()
    audio = (
        _audio_wanted() if usb_role.gadget_available
        else _AudioIntent(False, usb_role.reason)
    )
    if audio.reason == REASON_SOURCE_INTENT_INVALID:
        return CheckResult(
            label,
            "fail",
            "USB Audio Input source intent is invalid or unreadable: "
            + audio.detail,
            reason=REASON_SOURCE_INTENT_INVALID,
        )
    intent = f"network={want_network} audio={audio.wanted} ({audio.reason})"
    observed = (
        f"ncm.usb0={ncm_present} uac2.usb0={uac2_present} "
        f"marker_active={marker_active}"
    )
    if uac2_present:
        # Consumer state is DISCLOSED here, never a gate (ADR-0191). A composed
        # endpoint with no fan-in DIRECT lane plays into a void, which the
        # household can see and reason about; withdrawing the endpoint instead
        # is the invisible failure. Informational only: an idle box legitimately
        # reads consumed=False, so this must never become a warn.
        observed += (
            f" consumed={fanin_usbsink_lane_is_direct(evidence.fanin_status().payload)}"
        )

    mismatches: list[str] = []
    if want_network != ncm_present:
        mismatches.append(
            "network wanted but ncm.usb0 missing" if want_network
            else "network not wanted but ncm.usb0 present"
        )
    if audio.wanted != uac2_present:
        mismatches.append(
            "audio wanted but uac2.usb0 missing" if audio.wanted
            else "audio not wanted but computers still see uac2.usb0"
        )
    if marker_active is not None and marker_active != uac2_present:
        mismatches.append(
            f"{USBSINK_UNIT} active with no uac2.usb0" if marker_active
            else f"uac2.usb0 composed but {USBSINK_UNIT} did not pass its card gate"
        )
    nothing_wanted = not want_network and not audio.wanted
    if nothing_wanted and not mismatches and _gadget_dir_present():
        mismatches.append("gadget directory present but no function is wanted")
    if mismatches:
        return CheckResult(
            label, "fail",
            f"{'; '.join(mismatches)} ({intent}; observed {observed}). "
            f"Run: {RECOMPOSE_COMMAND}",
            reason=REASON_COMPOSITION_MISMATCH,
        )
    if nothing_wanted and _module_loaded("libcomposite"):
        return CheckResult(
            label, "warn",
            f"nothing wanted and nothing composed ({intent}), but libcomposite is "
            "still loaded after a failed stop. Reboot, or run: sudo rmmod u_audio "
            "libcomposite",
            reason=REASON_COMPOSITION_RAM_DRIFT,
        )
    if nothing_wanted:
        return CheckResult(
            label, "ok",
            f"nothing composed, nothing wanted ({intent}) — zero-RAM "
            "contract intact",
            reason=REASON_COMPOSITION_ZERO_RAM,
        )
    detail = f"composition matches intent ({intent}; observed {observed})"
    if usb_role.reboot_required:
        return CheckResult(
            label, "ok",
            detail + "; NCM retained only until the pending host-role reboot",
            reason=REASON_COMPOSITION_RETAINED_PENDING_REBOOT,
        )
    return CheckResult(label, "ok", detail)


def _skip_when_not_composed(label: str) -> CheckResult | None:
    """The `skipped` row for a check whose evidence only exists while the USB
    audio function is composed, or ``None`` when it is."""
    if _uac2_present():
        return None
    return CheckResult(
        label, "skipped", "USB Audio Input is not composed — nothing to observe",
        reason=REASON_AUDIO_NOT_COMPOSED,
    )


@doctor_check(probe=True, needs=("check_usbgadget_composition",))
def check_usbsink_state() -> CheckResult:
    """The gadget's ALSA card, the USB host, and whether the HOST has started
    the audio stream.

    Descriptor composed, card present, marker active, lane armed — none of
    that can see the one state #3194 produced: the host enumerates and its
    control plane works (volume keys move ``PCM Capture Volume``) while the
    ISO data path never starts, so playback is silent with no failing check
    anywhere.

    u_audio publishes exactly that fact as a volatile, read-only ``Capture
    Rate`` kcontrol on the gadget card: it holds the negotiated rate while the
    host streams and reads 0 otherwise. This reports it and nothing more. An
    idle host also reads 0, so the Pi cannot tell "host idle" from "host
    playing into a wedged data path" — the honest disclosure is the number
    plus the recovery, never a verdict, which is why this never fails."""
    label = "usbsink state"
    if (skip := _skip_when_not_composed(label)) is not None:
        return skip
    if not Path(UAC2_CARD_PATH).is_dir():
        return CheckResult(
            label, "fail",
            f"uac2.usb0 is composed but {UAC2_CARD_PATH} is missing — "
            f"{USBGADGET_UNIT} did not bind it. Check "
            f"`systemctl status {USBGADGET_UNIT}` for the failure mode.",
            reason=REASON_CARD_MISSING,
        )
    connected = udc_host_connected(
        os.environ.get("JASPER_UDC_CLASS_DIR", DEFAULT_UDC_CLASS_DIR),
    )
    rate = _uac2_capture_rate()
    if rate is None:
        stream, reason = (
            "host stream state not observable (kernel does not expose the "
            f"u_audio 'Capture Rate' control on {UAC2_CARD_NAME})",
            REASON_HOST_STREAM_NO_CONTROL,
        )
    elif rate > 0:
        stream, reason = (
            f"host stream running (capture_rate={rate})", REASON_HOST_STREAM_ACTIVE,
        )
    else:
        stream, reason = (
            "host is not streaming (capture_rate=0). Normal while the host is "
            "idle. If the host IS playing, the ISO data path never started: "
            f"`systemctl restart {USBGADGET_UNIT}`, then restart jasper-fanin and "
            f"{USBMIC_UNIT} to drop their stale card handles (#3194).",
            REASON_HOST_STREAM_IDLE,
        )
    return CheckResult(
        label, "ok", f"card present; host_connected={connected}; {stream}",
        reason=reason,
    )


@doctor_check(needs=("check_usbgadget_composition",))
def check_usbsink_low_latency_contract() -> CheckResult:
    """When the route claims low latency, verify the live USB data plane."""

    usb_role = _usb_data_role()
    if not usb_role.gadget_available:
        return CheckResult(
            "usbsink low-latency contract",
            "skipped",
            f"not applicable: USB gadget unavailable ({usb_role.reason})",
            reason=REASON_LOW_LATENCY_NOT_APPLICABLE,
        )

    from jasper.route.plan import build_audio_runtime_plan_from_system

    plan = evidence.get("audio_runtime_plan", build_audio_runtime_plan_from_system)
    if not plan.route_profile.low_latency_claim:
        return CheckResult(
            "usbsink low-latency contract",
            "skipped",
            f"route_profile={plan.route_profile.route_id} has no USB low-latency claim",
            reason=REASON_LOW_LATENCY_NO_CLAIM,
        )

    audio = _audio_wanted()
    if not audio.wanted:
        return CheckResult(
            "usbsink low-latency contract",
            "skipped",
            "live USB low-latency check not applicable: "
            f"route_profile={plan.route_profile.route_id}, {audio.reason}",
            reason=REASON_LOW_LATENCY_NOT_WANTED,
        )

    status_read = evidence.fanin_status()
    fanin_status = status_read.payload
    if fanin_status is None:
        return CheckResult(
            "usbsink low-latency contract",
            "fail",
            f"can't read fan-in STATUS at {FANIN_STATUS_SOCKET}: {status_read.error}",
            reason=REASON_LOW_LATENCY_STATUS_UNREADABLE,
        )
    live_issues = tuple(
        route_live_state_issues(
            plan.route_latency_identity(),
            fanin_status=fanin_status,
        )
    )
    if live_issues:
        return CheckResult(
            "usbsink low-latency contract",
            "fail",
            "usb_low_latency_48k live fan-in direct-capture state does not match route "
            f"identity: {list(live_issues)}",
            reason=REASON_LOW_LATENCY_LIVE_MISMATCH,
        )

    lane: Mapping[str, Any] = fanin_usbsink_input(fanin_status) or {}
    direct = lane.get("direct")

    missing: list[str] = []
    mismatched: list[str] = []
    function_path = _uac2_function_path()
    for name, expected in UAC2_EXPECTED_LOW_LATENCY_ATTRS.items():
        path = function_path / name
        if not path.exists():
            missing.append(name)
            continue
        try:
            observed = path.read_text().strip()
        except OSError as e:
            mismatched.append(f"{name}=unreadable({e}) expected={expected}")
            continue
        if observed != expected:
            mismatched.append(f"{name}={observed!r} expected={expected!r}")
    detail = (
        f"route_profile={plan.route_profile.route_id}, fanin_source=direct, "
        f"direct={direct}"
    )
    if mismatched:
        return CheckResult(
            "usbsink low-latency contract",
            "fail",
            detail
            + "; UAC2 attrs mismatched: "
            + ", ".join(mismatched)
            + f"; Restart {USBGADGET_UNIT} so the gadget descriptor is recreated.",
            reason=REASON_LOW_LATENCY_ATTR_MISMATCH,
        )
    if missing:
        return CheckResult(
            "usbsink low-latency contract",
            "warn",
            detail + "; kernel does not expose UAC2 attrs: " + ", ".join(missing),
            reason=REASON_LOW_LATENCY_ATTR_UNEXPOSED,
        )
    return CheckResult("usbsink low-latency contract", "ok", detail)


@doctor_check(needs=("check_usbgadget_composition",))
def check_usb_mic_export() -> CheckResult:
    """Cross-check USB-microphone intent, descriptor, relay, and privacy."""

    usb_role = _usb_data_role()
    if not usb_role.gadget_available:
        return CheckResult(
            "USB microphone export",
            "skipped",
            f"not applicable: {gadget_unavailable_detail(usb_role)}",
            reason=REASON_MIC_EXPORT_NOT_APPLICABLE,
        )

    intent = read_usb_mic_intent()
    function = _uac2_function_path()
    try:
        p_chmask = (function / "p_chmask").read_text(encoding="utf-8").strip()
    except OSError:
        p_chmask = ""
    advertised = p_chmask == "1"
    try:
        bcd_device = (USBSINK_GADGET_PATH / "bcdDevice").read_text(
            encoding="utf-8",
        ).strip()
    except OSError:
        bcd_device = ""
    if not intent.valid and not intent.absent:
        return CheckResult(
            "USB microphone export", "fail", intent.detail,
            reason=REASON_SOURCE_INTENT_INVALID,
        )
    if not intent.enabled:
        if advertised:
            return CheckResult(
                "USB microphone export",
                "fail",
                "preference is Off but UAC2 p_chmask=1 still advertises a host "
                f"microphone; restart {USBGADGET_UNIT}",
                reason=REASON_MIC_EXPORT_UNEXPECTED_ADVERTISE,
            )
        if _uac2_present() and bcd_device != USB_NO_MIC_BCD_DEVICE:
            return CheckResult(
                "USB microphone export",
                "fail",
                "preference is Off but the composed UAC2 descriptor revision is "
                f"{bcd_device or 'missing'}, expected {USB_NO_MIC_BCD_DEVICE}; "
                f"restart {USBGADGET_UNIT}",
                reason=REASON_MIC_EXPORT_UNEXPECTED_ADVERTISE,
            )
        if intent.absent:
            return CheckResult(
                "USB microphone export",
                "skipped",
                "preference was never set; defaults to disabled (privacy-safe)",
                reason=REASON_MIC_EXPORT_NOT_CONFIGURED,
            )
        return CheckResult(
            "USB microphone export", "ok", "disabled; host microphone absent",
            reason=REASON_MIC_EXPORT_DISABLED,
        )

    audio = _audio_wanted()
    if not audio.wanted:
        return CheckResult(
            "USB microphone export",
            "warn",
            "preference is On but USB Audio Input is unavailable "
            f"({audio.reason}); saved intent will apply when that source recovers",
            reason=REASON_MIC_EXPORT_AUDIO_NOT_WANTED,
        )
    if not advertised:
        return CheckResult(
            "USB microphone export",
            "fail",
            "preference is On but UAC2 does not advertise the mono host input "
            f"(p_chmask={p_chmask or 'missing'}); restart {USBGADGET_UNIT}",
            reason=REASON_MIC_EXPORT_NOT_ADVERTISED,
        )
    if bcd_device != USB_MIC_BCD_DEVICE:
        return CheckResult(
            "USB microphone export",
            "fail",
            "host microphone is advertised but the descriptor revision is "
            f"{bcd_device or 'missing'}, expected {USB_MIC_BCD_DEVICE}; "
            f"restart {USBGADGET_UNIT}",
            reason=REASON_MIC_EXPORT_DESCRIPTOR_STALE,
        )
    if not evidence.unit_active(USBMIC_UNIT):
        return CheckResult(
            "USB microphone export",
            "fail",
            f"host microphone is advertised but {USBMIC_UNIT} is inactive",
            reason=REASON_MIC_EXPORT_UNIT_INACTIVE,
        )
    fresh, relay = read_relay_report(RELAY_STATUS_PATH)
    if not fresh:
        return CheckResult(
            "USB microphone export",
            "warn",
            f"{USBMIC_UNIT} is active but relay status is missing or stale",
            reason=REASON_MIC_EXPORT_RELAY_STALE,
        )
    host_streaming = relay["host_streaming"]
    if relay["relay_audio_issue"]:
        return CheckResult(
            "USB microphone export",
            "warn",
            f"advertised but audio progress is unhealthy: {relay['relay_audio_issue']} "
            f"host_streaming={host_streaming}, "
            f"queue_drops={relay['periods_dropped']}, "
            f"drop_rate={relay['drop_rate_periods_per_sec']} periods/s",
            reason=REASON_MIC_EXPORT_AUDIO_UNHEALTHY,
        )
    p95 = relay["source_age_ms_p95"] if host_streaming else None
    latency = "" if p95 is None else f", source_age_p95={p95:.1f} ms"
    if p95 is not None and p95 > USB_MIC_LATENCY_WARN_MS:
        return CheckResult(
            "USB microphone export",
            "warn",
            "advertised and relay healthy, but active capture latency is high"
            f"{latency} (budget {USB_MIC_LATENCY_WARN_MS:.0f} ms)",
            reason=REASON_MIC_EXPORT_LATENCY_HIGH,
        )
    return CheckResult(
        "USB microphone export",
        "ok",
        f"advertised and relay healthy; host_streaming={host_streaming}, "
        f"queue_drops={relay['periods_dropped']}{latency}",
    )


@doctor_check(needs=("check_usbgadget_composition",))
def check_usb_combo_consistency() -> CheckResult:
    """Cross-check canonical USB permission against the resolved combo state.

    Two facts that must agree on a healthy combo box:

    1. EFFECTIVE PERMISSION — canonical ``source_intent.env`` says USB Audio
       Input is On *and* the current grouping role allows local sources.
       Desired-On on a bonded follower is intentionally parked, not drift.
    2. RESOLVED — ``fanin.env`` carries ``JASPER_FANIN_USB_DIRECT=enabled`` (the
       reconciler armed the combo so fan-in DIRECT-captures the gadget).

    Reported outcomes:

    - ``warn`` — USB audio is effectively wanted + gadget present but the combo
      was never armed (the coupling kick did not land — a failed wizard kick
      otherwise leaves no durable surface), or the combo is armed while
      canonical permission is Off.
    - ``ok`` — armed coherently, or cleanly disarmed (USB audio off).
    - ``skipped`` — the resolved USB role cannot carry a gadget
      (:func:`check_usb_data_role` owns the reason)."""
    from jasper.route.coupling_auto import (
        combo_armed_from_env,
        read_usb_gadget_available,
    )

    gadget = read_usb_gadget_available()
    audio = _audio_wanted()
    # Off the per-run memo instead of a second fanin.env read (ADR-0233 rule 4).
    armed = combo_armed_from_env(evidence.fanin_env() or {})

    if not gadget:
        return CheckResult(
            "USB combo consistency", "skipped",
            "resolved USB gadget unavailable — combo not applicable "
            "(see 'USB data role')",
            reason=REASON_COMBO_NOT_APPLICABLE,
        )
    if audio.wanted and not armed:
        return CheckResult(
            "USB combo consistency", "warn",
            "USB Audio Input is effectively wanted (intent enabled and role "
            "allowed) and the gadget is present, but the combo is NOT armed in "
            "fanin.env (JASPER_FANIN_USB_DIRECT != enabled) — the coupling "
            "reconcile likely did not run (a failed "
            "post-toggle kick). Re-run the /sources/ toggle or `sudo systemctl "
            "start jasper-fanin-coupling-auto.service`.",
            reason=REASON_COMBO_UNARMED,
        )
    if armed and not audio.wanted:
        return CheckResult(
            "USB combo consistency", "warn",
            f"combo is armed in fanin.env but USB Audio Input is not effectively "
            f"wanted ({audio.reason}) — a stale arm. `sudo systemctl start "
            "jasper-fanin-coupling-auto.service` to reconcile.",
            reason=REASON_COMBO_STALE_ARM,
        )
    if armed:
        return CheckResult(
            "USB combo consistency", "ok",
            "combo armed from canonical source intent (fan-in direct-captures "
            "the gadget as the sole live ingress owner)",
            reason=REASON_COMBO_ARMED,
        )
    return CheckResult(
        "USB combo consistency", "ok",
        f"combo disarmed (USB Audio Input {audio.reason}) — the fan-in DIRECT lane "
        "is off (USB audio inactive, as intended).",
        reason=REASON_COMBO_DISARMED,
    )

@doctor_check(needs=("check_usbgadget_composition",))
def check_usbsink_name(modules_root: str = "/lib/modules") -> CheckResult:
    """When jasper-usbsink is enabled, verify the host-visible device
    name has been patched to track the Speaker Name.

    The kernel hardcodes the UAC2 playback/capture AudioStreaming strings that
    macOS shows as device names; configfs can't set them on 6.12, so
    jasper-usbsink-name-patch builds a name-patched
    `updates/` module override at bring-up. This check confirms the
    override exists, is genuinely patched, and matches the current
    Speaker Name + running kernel. A `warn` here is cosmetic only —
    USB audio still works, the host just shows the default label.

    ``modules_root`` is injectable for tests; production uses the real
    /lib/modules tree."""
    if (skip := _skip_when_not_composed("usbsink name")) is not None:
        return skip

    # Reuse the canonical speaker-name reader (single source of truth for
    # how the name is parsed/validated) rather than re-implementing it.
    from jasper.identity.speaker_name import runtime_name

    try:
        name = runtime_name()
    except Exception:  # noqa: BLE001 - malformed file/env; defer to default
        name = "JTS"
    kver = os.uname().release
    override = Path(f"{modules_root}/{kver}/updates/usb_f_uac2.ko")
    marker = Path(f"{modules_root}/{kver}/updates/.jasper-usbsink-name.marker")

    if not override.exists():
        return CheckResult(
            "usbsink name", "warn",
            "no name-patched module override — host shows the default "
            f"'Playback Inactive' label. Restart {USBGADGET_UNIT} "
            "and check `journalctl -u jasper-usbgadget "
            "-u jasper-usbsink-name-index | grep event=usbsink_name` "
            "(a kernel rename of the string degrades "
            "here gracefully; audio is unaffected).",
            reason=REASON_NAME_OVERRIDE_MISSING,
        )

    # The override must be a complete schema-3 patch — all four stock
    # alt-setting strings gone. Capture is checked even while p_chmask=0 so a
    # later switch cannot reveal an upgrade-stale label. The patcher publishes
    # no partial override; this scan keeps doctor truthful for manually copied
    # or upgrade-stale modules as well.
    try:
        override_bytes = override.read_bytes()
        if any(
            token in override_bytes
            for token in (
                b"Playback Inactive\x00",
                b"Playback Active\x00",
                b"Capture Inactive\x00",
                b"Capture Active\x00",
            )
        ):
            return CheckResult(
                "usbsink name", "warn",
                f"override {override} still contains the stock string — "
                f"patch did not take. Restart {USBGADGET_UNIT}.",
                reason=REASON_NAME_STOCK_STRING,
            )
    except OSError as exc:
        return CheckResult(
            "usbsink name", "warn",
            f"can't read {override}: {exc}",
            reason=REASON_NAME_OVERRIDE_UNREADABLE,
        )

    # Marker records (patch-schema, kernel, speaker name, derived mic name,
    # stock-hash). A mismatch means a transform, rename, or kernel bump has not
    # been re-applied yet.
    try:
        fields = marker.read_text().split("\t")
    except OSError:
        fields = []
    if (
        len(fields) >= 4
        and fields[0] == USB_NAME_PATCH_SCHEMA
        and fields[1] == kver
        and fields[2] == name
        and fields[3] == f"{name} Mic"
    ):
        return CheckResult(
            "usbsink name", "ok",
            f"speaker label tracks Speaker Name '{name}'; microphone label "
            f"tracks '{name} Mic' (kernel {kver}; each is truncated to its "
            "14-character USB slot while preserving the Mic suffix).",
            reason=REASON_NAME_PATCHED,
        )
    return CheckResult(
        "usbsink name", "warn",
        f"override present but stale for Speaker Name '{name}' / kernel "
        f"{kver} (marker={fields or 'missing'}). Restart "
        f"{USBGADGET_UNIT} to re-apply.",
        reason=REASON_NAME_STALE,
    )
