# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Protocol for per-device-class post-pair behaviour."""
from __future__ import annotations

from typing import AsyncIterator, Protocol, TypedDict

from ..models import BluetoothDevice


class StatusEvent(TypedDict, total=False):
    """One status update emitted during post-pair work.

    `stage` is the user-facing step name. `error` is a hard failure of this
    handler: the engine surfaces it, and the device stays paired and trusted.
    """
    stage: str
    detail: str
    error: str


class BluetoothHandler(Protocol):
    """One device-class handler; register it in ``registry.py``."""

    def applies_to(self, device: BluetoothDevice) -> bool:
        """Does this device match this handler? Inspect `device.uuids`,
        `device.class_of_device`, or `device.icon`. The DefaultHandler
        always returns True."""
        ...

    async def post_pair(
        self, device: BluetoothDevice,
    ) -> AsyncIterator[StatusEvent]:
        """Run after `Pair()` succeeded. Yields status events for the SSE
        layer, ending with `{"stage": "ready"}` or `{"error": ...}`. The engine
        has tried `Connect()`, which may have failed."""
        # Stub for Protocol typing; concrete impls override.
        if False:
            yield {}
