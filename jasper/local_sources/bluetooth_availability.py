# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Shared Bluetooth hardware/install availability for management surfaces."""
from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass

from jasper.local_sources.registry import local_source_lifecycle
from jasper.local_sources.music_sources import Source
from jasper.bluetooth.rfkill import BluetoothRfkillState, read_bluetooth_rfkill_state

BLUETOOTH_ADAPTER_PATH = "/sys/class/bluetooth/hci0"
BLUETOOTH_CONTROL_PLANE_UNIT = "bluetooth.service"


@dataclass(frozen=True)
class BluetoothAvailability:
    available: bool
    radio_present: bool
    any_soft_blocked: bool | None
    all_soft_blocked: bool | None
    hard_blocked: bool | None
    error: str = ""


def probe_bluetooth_availability(
    unit_available: Callable[[str], bool],
    *,
    rfkill_reader: Callable[[], BluetoothRfkillState] = read_bluetooth_rfkill_state,
    path_isdir: Callable[[str], bool] = os.path.isdir,
    adapter_path: str = BLUETOOTH_ADAPTER_PATH,
) -> BluetoothAvailability:
    """Return one role-independent adapter + installed-unit snapshot.

    RF-kill entries survive an intentionally powered-down adapter; sysfs is the
    fallback when the RF-kill reader itself fails.
    """

    errors: list[str] = []
    try:
        rfkill = rfkill_reader()
    except (OSError, RuntimeError, TimeoutError, ValueError) as exc:
        rfkill = None
        errors.append(f"RF-kill probe failed: {exc}")
    try:
        sysfs_present = path_isdir(adapter_path)
    except OSError as exc:
        sysfs_present = False
        errors.append(f"adapter path probe failed: {exc}")
    radio_present = bool((rfkill and rfkill.present) or sysfs_present)
    lifecycle = local_source_lifecycle(Source.BLUETOOTH)
    installed = True
    # Stronger than steady-state audio health: turning the source On needs the
    # shared BlueZ control plane and must support new pairing, so it and every unit
    # the reconciler runs (including bt-agent) must be installed. The control plane
    # is not source-owned, so it stays out of park_units.
    activation_units = (BLUETOOTH_CONTROL_PLANE_UNIT, *lifecycle.runtime_units)
    for unit in activation_units:
        try:
            loaded = unit_available(unit)
        except (OSError, RuntimeError, TimeoutError, ValueError) as exc:
            loaded = False
            errors.append(f"unit probe failed for {unit}: {exc}")
        if not loaded:
            installed = False
    hard_blocked = (
        rfkill.hard_blocked if rfkill is not None and rfkill.present else None
    )
    return BluetoothAvailability(
        available=radio_present and installed and hard_blocked is not True,
        radio_present=radio_present,
        any_soft_blocked=(
            rfkill.soft_blocked if rfkill is not None and rfkill.present else None
        ),
        all_soft_blocked=(
            rfkill.fully_soft_blocked
            if rfkill is not None and rfkill.present
            else None
        ),
        hard_blocked=hard_blocked,
        error="; ".join(errors),
    )


__all__ = [
    "BLUETOOTH_CONTROL_PLANE_UNIT",
    "BluetoothAvailability",
    "probe_bluetooth_availability",
]
