# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Shared dbus-next doubles for the jasper.bluetooth tests."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

from dbus_next import MessageType


class HangingBus:
    """A system bus whose connect never answers, journalling its teardown."""

    def __init__(self) -> None:
        self.journal: list[str] = []

    async def connect(self):
        await asyncio.Event().wait()

    def disconnect(self) -> None:
        self.journal.append("bus_disconnect")


def managed_reply(managed: dict) -> SimpleNamespace:
    """The bus's answer to a GetManagedObjects call."""
    return SimpleNamespace(message_type=MessageType.METHOD_RETURN, body=[managed])
