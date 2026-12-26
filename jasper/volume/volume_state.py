# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Value objects for canonical volume intent.

They live apart so `jasper.control` can read the contract without importing the
coordinator.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from jasper.volume.volume_persistence import FIRST_BOOT_DEFAULT_PCT

if TYPE_CHECKING:
    from jasper.volume.volume_persistence import VolumeRecord


@dataclass
class OutboundStamp:
    """Per-source last-outbound timestamp, for the same-source echo window."""
    at_mono: float


@dataclass(frozen=True)
class VolumeState:
    """One canonical interpretation of persisted speaker-volume intent.

    ``listening_level`` is the level to restore after a temporary mute, and a
    present ``pre_mute_level`` is the mute latch. Render ``effective_percent``;
    do not interpret those two fields independently. ``mute_token`` keeps a
    push renderer's stale pre-mute reading from counting as a user edit.
    """

    listening_level: int
    pre_mute_level: int | None = None
    mute_token: str | None = None

    @classmethod
    def from_record(cls, record: "VolumeRecord | None") -> "VolumeState":
        if record is None:
            return cls(FIRST_BOOT_DEFAULT_PCT)
        level = (
            int(record.listening_level)
            if record.listening_level is not None
            else FIRST_BOOT_DEFAULT_PCT
        )
        return cls(
            listening_level=max(0, min(100, level)),
            pre_mute_level=record.pre_mute_level,
            mute_token=record.mute_token,
        )

    @property
    def effective_percent(self) -> int:
        return 0 if self.pre_mute_level is not None else self.listening_level

    @property
    def muted(self) -> bool:
        # Explicit 0% and temporary mute assert the same final-output silence;
        # only temporary mute has a restore target.
        return self.effective_percent == 0

    @property
    def restore_percent(self) -> int | None:
        return self.pre_mute_level
