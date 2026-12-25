# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The post-pair handler registry."""
from __future__ import annotations

from .base import BluetoothHandler
from .hid import HIDHandler
from .a2dp_sink import A2DPSinkHandler
from .default import DefaultHandler

# Order matters — first match wins. DefaultHandler is the catch-all
# and must stay last.
REGISTRY: list[BluetoothHandler] = [
    HIDHandler(),
    A2DPSinkHandler(),
    DefaultHandler(),
]


def pick(device) -> BluetoothHandler:  # noqa: ANN001
    for h in REGISTRY:
        if h.applies_to(device):
            return h
    return REGISTRY[-1]  # DefaultHandler, by construction
