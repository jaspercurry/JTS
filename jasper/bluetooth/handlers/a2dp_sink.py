# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""A2DP-sink handler: the speaker receives audio from a phone or tablet.

Matches A2DP Sink (0x110b), A2DP Source (0x110a) or HFP Hands-Free (0x111e).
``bluealsa-aplay`` routes a connected source into jasper-fanin (its JTS
drop-in), so the handler does no routing.
"""
from __future__ import annotations

from typing import AsyncIterator

from ..models import (
    BluetoothDevice,
    UUID_A2DP_SINK,
    UUID_A2DP_SOURCE,
    UUID_HFP_HF,
)
from .base import StatusEvent


class A2DPSinkHandler:
    def applies_to(self, device: BluetoothDevice) -> bool:
        uu = " ".join(device.uuids).lower()
        return (
            UUID_A2DP_SINK in uu
            or UUID_A2DP_SOURCE in uu
            or UUID_HFP_HF in uu
        )

    async def post_pair(
        self, device: BluetoothDevice,
    ) -> AsyncIterator[StatusEvent]:
        yield {
            "stage": "ready",
            "detail": (
                "Audio source paired. Start playing music on the "
                "device to route through JTS."
            ),
        }
