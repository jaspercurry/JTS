# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Compare declared topology with observed hardware."""

from __future__ import annotations

from typing import Any

from jasper.output.dac import output_identity_id
from jasper.output.classify import (
    ObservedOutput,
    OutputCardFact,
    OutputHardwareState,
    apple_output_card_ids,
)
from jasper.output.topology import OutputTopology


def declared_hardware_mismatch(
    topology: OutputTopology,
    observed: OutputHardwareState | None,
) -> dict[str, Any] | None:
    """Compare saved hardware with observation.

    Missing intent auto-seeds a matching draft; callers must check the store
    revision to distinguish that draft from saved intent.
    """
    if observed is None:
        return None
    saved = topology.hardware
    saved_id = saved.device_id
    current_id = observed.profile_id
    saved_count = saved.physical_output_count
    current_count = observed.physical_output_count
    id_mismatch = bool(
        saved_id
        and current_id
        and output_identity_id(saved_id) != output_identity_id(current_id)
    )
    if not id_mismatch and saved_count == current_count:
        return None
    saved_label = saved.device_label or saved.device_id or "Saved hardware"
    current_label = observed.profile_label or observed.profile_id
    message = (
        f"Saved topology expects {saved_label} "
        f"({saved_count} physical output{'' if saved_count == 1 else 's'}), "
        f"but currently attached hardware is {current_label} "
        f"({current_count} physical output{'' if current_count == 1 else 's'})."
    )
    return {
        "saved_label": saved_label,
        "current_label": current_label,
        "saved_count": saved_count,
        "current_count": current_count,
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
