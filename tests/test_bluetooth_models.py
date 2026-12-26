# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import pytest

from jasper.bluetooth.models import (
    BluetoothDevice,
    UUID_BATTERY,
    UUID_HID,
    UUID_HOGP,
)


@pytest.mark.parametrize(
    ("resolved", "battery_props", "battery"),
    [
        # Capability is reported from the UUID list before any read.
        (False, None, None),
        (True, {"Percentage": 40}, 40),
    ],
)
def test_bluetooth_device_reports_battery(resolved, battery_props, battery) -> None:
    device = BluetoothDevice.from_props(
        "/org/bluez/hci0/dev_11_22_33_44_55_66",
        {
            "Address": "11:22:33:44:55:66",
            "Name": "ANTICATER_MINI",
            "UUIDs": [
                f"{UUID_HID}0000-1000-8000-00805f9b34fb",
                f"{UUID_BATTERY}0000-1000-8000-00805f9b34fb",
            ],
            "Connected": True,
            "ServicesResolved": resolved,
            "Paired": True,
        },
        battery_props,
    )

    payload = device.to_json()
    assert payload["connected"] is True
    assert payload["servicesResolved"] is resolved
    assert payload["battery"] == battery
    assert payload["batteryCapable"] is True
    assert payload["hid"] is True


def test_bluetooth_device_uses_input_icon_for_hogp_without_bluez_hint() -> None:
    device = BluetoothDevice.from_props(
        "/org/bluez/hci0/dev_CA_AC_04_04_09_D7",
        {
            "Address": "CA:AC:04:04:09:D7",
            "Name": "WiiM Remote 2",
            "UUIDs": [f"{UUID_HOGP}0000-1000-8000-00805f9b34fb"],
            "Paired": True,
        },
    )

    assert device.icon == "input-keyboard"
