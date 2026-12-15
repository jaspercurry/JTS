# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Per-device-class post-pair handlers.

The engine picks the first ``REGISTRY`` entry whose ``applies_to`` is true, so
order matters and the default handler, which always applies, stays last.
"""
from __future__ import annotations

from .base import BluetoothHandler, StatusEvent  # noqa: F401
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
    """First registered handler whose `applies_to` returns True.
    DefaultHandler always applies, so this never raises."""
    for h in REGISTRY:
        if h.applies_to(device):
            return h
    return REGISTRY[-1]  # DefaultHandler, by construction
