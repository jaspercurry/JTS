# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import pytest

from jasper.bluetooth.handlers.registry import REGISTRY, pick
from jasper.bluetooth.handlers.a2dp_sink import A2DPSinkHandler
from jasper.bluetooth.handlers.default import DefaultHandler
from jasper.bluetooth.handlers.hid import HIDHandler
from jasper.bluetooth.models import (
    BluetoothDevice,
    UUID_A2DP_SINK,
    UUID_A2DP_SOURCE,
    UUID_BATTERY,
    UUID_HFP_HF,
    UUID_HID,
    UUID_HOGP,
)

_GAP = "00001800-"


def _device_with_uuids(prefixes: list[str]) -> BluetoothDevice:
    return BluetoothDevice.from_props(
        "/org/bluez/hci0/dev_CA_AC_04_04_09_D7",
        {
            "Address": "CA:AC:04:04:09:D7",
            "Name": "WiiM Remote 2",
            "UUIDs": [f"{p}0000-1000-8000-00805f9b34fb" for p in prefixes],
            "Connected": True,
            "ServicesResolved": True,
            "Paired": True,
        },
    )


@pytest.mark.parametrize(
    ("prefixes", "handler"),
    [
        # Classic BR/EDR HID and BLE HID-over-GATT are both input devices.
        ([UUID_HID], HIDHandler),
        ([UUID_HOGP], HIDHandler),
        ([_GAP, UUID_HOGP, UUID_BATTERY], HIDHandler),
        # First match wins: HID is ahead of audio in the registry.
        ([UUID_HID, UUID_A2DP_SINK], HIDHandler),
        ([UUID_A2DP_SINK, UUID_BATTERY], A2DPSinkHandler),
        ([UUID_A2DP_SOURCE], A2DPSinkHandler),
        ([UUID_HFP_HF], A2DPSinkHandler),
        ([], DefaultHandler),
    ],
)
def test_pick_routes_each_device_class(prefixes, handler) -> None:
    assert isinstance(pick(_device_with_uuids(prefixes)), handler)


def test_default_handler_is_last_and_always_applies() -> None:
    assert isinstance(REGISTRY[-1], DefaultHandler)
    assert DefaultHandler().applies_to(_device_with_uuids([])) is True
    assert DefaultHandler().applies_to(_device_with_uuids([UUID_HID])) is True
