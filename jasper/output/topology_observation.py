# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Compare declared topology with observed hardware."""

from __future__ import annotations

from typing import Any

from jasper.output.dac import (
    APPLE_USB_C_DONGLE_ID,
    DUAL_APPLE_USB_C_DAC_4CH_ID,
    clock_domain_contract_for as _dac_clock_domain_contract_for,
    output_identity_id,
)
from jasper.platform.json_fields import issue as _issue
from jasper.output.classify import (
    ObservedOutput,
    OutputCardFact,
    OutputHardwareState,
    apple_output_card_ids,
)
from jasper.output.topology import (
    SCHEMA_VERSION,
    OutputHardware,
    OutputTopology,
)

CLOCK_DOMAIN_REPORT_KIND = "jts_output_clock_domain_report"


def _dual_apple_clock_issues(
    hardware: OutputHardware,
) -> list[dict[str, str]]:
    issues: list[dict[str, str]] = []
    child_devices = hardware.child_devices
    if len(child_devices) != 2:
        issues.append(_issue(
            "blocker",
            "dual_apple_children_required",
            "measured dual-Apple topology requires exactly two child DACs",
        ))
    child_serials: list[str] = []
    mapped_outputs: list[int] = []
    for child in child_devices:
        if child.device_id != APPLE_USB_C_DONGLE_ID:
            issues.append(_issue(
                "blocker",
                "dual_apple_child_device_required",
                f"{child.child_id} is {child.device_id}, not "
                f"{APPLE_USB_C_DONGLE_ID}",
            ))
        if not child.serial:
            issues.append(_issue(
                "blocker",
                "dual_apple_child_serial_required",
                f"{child.child_id} is missing a serial for stable pinning",
            ))
        else:
            child_serials.append(child.serial)
        if len(child.physical_output_indexes) != 2:
            issues.append(_issue(
                "blocker",
                "dual_apple_child_output_pair_required",
                f"{child.child_id} must own exactly two physical outputs",
            ))
        mapped_outputs.extend(child.physical_output_indexes)
    if len(child_serials) == 2 and len(set(child_serials)) != 2:
        issues.append(_issue(
            "blocker",
            "dual_apple_child_serials_not_unique",
            "measured dual-Apple topology requires two unique child DAC serials",
        ))
    if child_devices and sorted(mapped_outputs) != list(range(4)):
        issues.append(_issue(
            "blocker",
            "dual_apple_output_map_invalid",
            "dual-Apple child outputs must cover physical outputs 1-4 exactly once",
        ))
    if hardware.physical_output_count != 4:
        issues.append(_issue(
            "blocker",
            "dual_apple_physical_output_count",
            "dual-Apple topology requires exactly four physical outputs",
        ))

    return issues


def _observed_dual_apple_hardware_issues(
    hardware: OutputHardware,
    observed: OutputHardwareState | None,
) -> list[dict[str, str]]:
    """Return blockers/warnings from current runtime hardware observation."""

    if observed is None:
        return [
            _issue(
                "blocker",
                "dual_apple_observation_missing",
                "current dual-Apple output hardware state has not been observed",
            )
        ]
    if observed.profile_id != DUAL_APPLE_USB_C_DAC_4CH_ID:
        return [
            _issue(
                "blocker",
                "dual_apple_observed_profile_mismatch",
                f"current output hardware is {observed.profile_id}, not "
                f"{DUAL_APPLE_USB_C_DAC_4CH_ID}",
            )
        ]

    issues: list[dict[str, str]] = []
    for raw_issue in observed.issues:
        severity = str(raw_issue.get("severity") or "warning")
        if severity not in {"blocker", "warning"}:
            severity = "warning"
        code = str(raw_issue.get("code") or "dual_apple_observed_issue")
        message = str(raw_issue.get("message") or "observed dual-Apple hardware issue")
        issues.append(_issue(severity, code, message))

    if observed.status != "ready" and not any(
        issue.get("severity") == "blocker" for issue in issues
    ):
        issues.append(_issue(
            "blocker",
            "dual_apple_observed_hardware_not_ready",
            f"current dual-Apple output hardware state is {observed.status}",
        ))

    topology_serials = {
        child.serial for child in hardware.child_devices if child.serial
    }
    observed_serials = {
        child.serial for child in observed.child_devices
        if child.device_id == APPLE_USB_C_DONGLE_ID and child.serial
    }
    if topology_serials:
        if len(observed_serials) != 2:
            issues.append(_issue(
                "blocker",
                "dual_apple_observed_serials_missing",
                "current dual-Apple hardware observation lacks two DAC serials",
            ))
        elif observed_serials != topology_serials:
            issues.append(_issue(
                "blocker",
                "dual_apple_observed_serial_mismatch",
                "current dual-Apple DAC serials do not match the saved topology",
            ))

    return issues


def clock_domain_report(
    topology: OutputTopology, observed: OutputHardwareState | None,
) -> dict[str, Any]:
    """Return clocking evidence for declared intent and one observed snapshot."""

    hardware = topology.hardware
    issues: list[dict[str, str]] = []
    notes: list[str]
    clock_contract = _dac_clock_domain_contract_for(hardware.device_id)
    if (
        clock_contract == "measured_sync_required"
        and hardware.device_id == DUAL_APPLE_USB_C_DAC_4CH_ID
    ):
        issues = _dual_apple_clock_issues(hardware)
        issues.extend(_observed_dual_apple_hardware_issues(hardware, observed))
        passed = not any(issue.get("severity") == "blocker" for issue in issues)
        status = (
            "dual_apple_composite_clock"
            if passed
            else "dual_apple_composite_clock_blocked"
        )
        notes = [
            "This is a constrained dual-DAC output profile, not generic ALSA aggregation.",
            "Each Apple DAC remains one speaker-local stereo device; JTS must own both sinks in one process.",
        ]
        return {
            "artifact_schema_version": SCHEMA_VERSION,
            "kind": CLOCK_DOMAIN_REPORT_KIND,
            "status": status,
            "clock_domain_id": hardware.clock_domain_id,
            "clock_domain_label": hardware.clock_domain_label,
            "clock_domain_count": len(hardware.child_devices) or 2,
            "coherent_physical_output_count": (
                hardware.physical_output_count if passed else 0
            ),
            "multi_device_aggregate_supported": False,
            "composite_clock_supported": passed,
            "future_multi_device_lab_path": not passed,
            "sound_tests_allowed": False,
            "issues": issues,
            "notes": notes,
            "child_devices": [
                child.to_dict() for child in hardware.child_devices
            ],
            "observed_hardware": (
                observed.to_dict()
                if observed is not None else None
            ),
            "recommendation": (
                "Proceed only through the measured dual-Apple active-output "
                "owner: one process opens both serial-pinned DACs, writes "
                "silence first, monitors xruns/delay/frame counts, and aborts "
                "both sinks on mismatch."
            ),
        }

    notes = [
        "All current physical outputs are assumed to belong to one output device clock domain.",
        "Multiple independent USB DACs are not aggregated by this topology contract.",
    ]
    if hardware.physical_output_count <= 0:
        status = "missing_hardware"
        issues.append(
            _issue(
                "blocker",
                "no_output_hardware",
                "no recognized output hardware is available",
            )
        )
    elif clock_contract is None:
        status = "unknown_device_clock"
        issues.append(
            _issue(
                "warning",
                "unknown_clock_domain",
                "output hardware clocking is not recognized by JTS",
            )
        )
    elif clock_contract == "single_device":
        status = "single_device_clock"
    elif clock_contract in {"independent", "measured_sync_required"}:
        status = "unsupported_clock_contract"
        issues.append(
            _issue(
                "warning",
                "unsupported_clock_contract",
                f"output hardware clock contract {clock_contract} is not supported",
            )
        )

    return {
        "artifact_schema_version": SCHEMA_VERSION,
        "kind": CLOCK_DOMAIN_REPORT_KIND,
        "status": status,
        "clock_domain_id": hardware.clock_domain_id,
        "clock_domain_label": hardware.clock_domain_label,
        "clock_domain_count": 1 if hardware.physical_output_count > 0 else 0,
        "coherent_physical_output_count": hardware.physical_output_count
        if status == "single_device_clock"
        else 0,
        "multi_device_aggregate_supported": False,
        "future_multi_device_lab_path": True,
        "sound_tests_allowed": False,
        "issues": issues,
        "notes": notes,
        "recommendation": (
            "Use one coherent multi-output DAC/interface for active crossover. "
            "Treat multiple USB DACs as future lab work until JTS can measure "
            "and compensate inter-device skew and drift."
        ),
    }


_OBSERVED_HARDWARE_CLOCK_ISSUE_CODES = frozenset({
    "dual_apple_observation_missing",
    "dual_apple_usb_topology_mismatch",
    "dual_apple_usb_topology_unknown",
    "dual_apple_stable_identity_missing",
    "dual_apple_endpoint_not_synchronous",
})


def _is_observed_hardware_clock_issue(code: str) -> bool:
    return (
        code.startswith("dual_apple_observed_")
        or code in _OBSERVED_HARDWARE_CLOCK_ISSUE_CODES
    )


def declared_hardware_mismatch(
    topology: OutputTopology,
    observed: OutputHardwareState | None,
) -> dict[str, Any] | None:
    """Compare saved hardware with observation.

    Missing intent auto-seeds a matching draft; callers must check the store
    revision to distinguish that draft from saved intent.
    """
    clock_blockers = [
        issue
        for issue in clock_domain_report(topology, observed).get("issues", [])
        if issue.get("severity") == "blocker"
        and _is_observed_hardware_clock_issue(str(issue.get("code") or ""))
    ]
    if observed is None and not clock_blockers:
        return None
    saved = topology.hardware
    saved_id = saved.device_id
    current_id = observed.profile_id if observed is not None else ""
    saved_count = saved.physical_output_count
    current_count = observed.physical_output_count if observed is not None else 0
    id_mismatch = bool(
        saved_id
        and current_id
        and output_identity_id(saved_id) != output_identity_id(current_id)
    )
    count_mismatch = saved_count != current_count
    if not id_mismatch and not count_mismatch and not clock_blockers:
        return None
    saved_label = saved.device_label or saved.device_id or "Saved hardware"
    current_label = (
        (observed.profile_label or observed.profile_id)
        if observed is not None
        else "Attached hardware"
    )
    current_summary = (
        f"currently attached hardware is {current_label} "
        f"({current_count} physical output{'' if current_count == 1 else 's'})"
        if observed is not None
        else "current output hardware has not been observed"
    )
    blocker_messages = [
        str(issue.get("message") or "")
        for issue in clock_blockers
        if issue.get("message")
    ]
    message = (
        f"Saved topology expects {saved_label} "
        f"({saved_count} physical output{'' if saved_count == 1 else 's'}), "
        f"but {current_summary}."
    )
    if blocker_messages:
        message = f"{message} {' '.join(blocker_messages)}"
    return {
        "saved_label": saved_label,
        "current_label": current_label,
        "saved_count": saved_count,
        "current_count": current_count,
        "hardware_differs": id_mismatch or count_mismatch,
        "clock_blockers": clock_blockers,
        "message": message,
    }


def observed_output(
    state: OutputHardwareState,
    cards: tuple[OutputCardFact, ...],
    *,
    record_changed: bool = False,
) -> ObservedOutput:
    """The classifier's verdict as the one typed observation both readers share."""
    usb = state.usb_data_role
    return ObservedOutput(
        profile_id=state.profile_id,
        status=state.status,
        selected_card_id=state.selected_card_id or "",
        child_device_ids=tuple(child.device_id for child in state.child_devices),
        apple_card_ids=tuple(apple_output_card_ids(cards)),
        blocker_codes=tuple(
            str(issue.get("code") or "unnamed")
            for issue in state.issues
            if issue.get("severity") == "blocker"
        ),
        record_changed=record_changed,
        management_transport_available=(
            usb.management_transport_available if usb else None
        ),
    )
