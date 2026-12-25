# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""What :class:`~.session.TuningSession` calls outside itself, as Protocol contracts:
the graph, the fader reading, the record store and the play transaction.

No lifetime lives here: the measurement door takes the claim and the graph and
gives them back (ADR-0510). Deliberately not ``@runtime_checkable`` (see
:class:`~.playback_transaction.PlaybackTransaction`); method bodies raise
:class:`NotImplementedError` so a partial explicit subclass fails loudly. See
ADR-0179 for why hardware operations are ``async``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Protocol

from .playback_transaction import PlaybackTransaction

__all__ = [
    "EngineSeams",
    "RecordStore",
    "SessionGraph",
    "VolumeClaim",
]


class SessionGraph(Protocol):
    """Select and prove each take's graph."""

    def select_scope(
        self, scope: str, candidate_id: str = "",
        branch_channels: Mapping[str, int] | None = None, cleared_layers: tuple[str, ...] = (),
        side: str = "",
    ) -> None:
        """Select drivers or an exact candidate before install.

        ``branch_channels`` is the branch take's own pair (target id to stereo
        program channel), which only a ``candidate_branches`` scope names.
        ``cleared_layers`` are the candidate layers the take plays emptied (ADR-0370).
        ``side`` is the one side the take plays (ADR-0482).
        """
        raise NotImplementedError

    async def install(self) -> str:
        """Install the graph and return its fingerprint."""
        raise NotImplementedError


class VolumeClaim(Protocol):
    """The reading of the fader the open level window holds: one declared level for
    the whole window. A take's own level moves the stimulus, never this claim."""

    async def prove(self) -> float | None:
        """The fader reading when it is within
        :data:`~jasper.camilla.volume_latch.READBACK_TOLERANCE_DB` of the declared
        level, else ``None``: unreadable and preempted both refuse to bank the
        capture. Called once per stimulus, since a claim can be preempted between
        two positions of one walk."""
        raise NotImplementedError


class RecordStore(Protocol):
    """Where this session's evidence lands. Write-only: reading a bank back belongs
    to the doors-and-banks tools (ADR-0198). An integrity refusal still banks."""

    async def bank(self, record: Mapping[str, Any]) -> str:
        """Write one record; return the id that finds it again."""
        raise NotImplementedError


@dataclass(frozen=True)
class EngineSeams:
    """Everything a :class:`~.session.TuningSession` needs from outside itself; only
    it calls through these fields."""

    graph: SessionGraph
    volume: VolumeClaim
    records: RecordStore
    play: PlaybackTransaction
