# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""HID device handler: classic HID (0x1124) or BLE HID over GATT (0x1812).

A no-op but for its status events: once BlueZ connects the device, the kernel
exposes an evdev node and ``jasper-input``'s udev watcher opens it.
"""
from __future__ import annotations

from typing import AsyncIterator

from ..models import BluetoothDevice, is_hid_uuids
from .base import StatusEvent


class HIDHandler:
    def applies_to(self, device: BluetoothDevice) -> bool:
        return is_hid_uuids(device.uuids)

    async def post_pair(
        self, device: BluetoothDevice,
    ) -> AsyncIterator[StatusEvent]:
        yield {
            "stage": "wiring",
            "detail": (
                "Adding to the accessory bridge. Rotate or click to "
                "drive the speaker."
            ),
        }
        yield {"stage": "ready"}
