# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The play transaction contract, for one stimulus. ``run`` returns the capture's
path because a host that plays and records on one box holds the recording INSIDE
this transaction. The mic-position precondition is met before it, so nothing below
this seam branches on who moved the mic (ADR-0228 §8)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

from jasper.audio_measurement.admission.playback import PlaybackObservation

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .measure_spec import MeasureSpec

__all__ = [
    "PlaybackOutcome",
    "PlaybackTransaction",
]


@dataclass(frozen=True)
class PlaybackOutcome:
    """What one stimulus did, said in facts a record can carry.

    ``played`` gates banking: the stimulus played to its end, whatever came of
    its recording. ``incident`` is a reason code, ``""`` for none, never a
    sentence. ``wav_path`` is not derivable from the take id
    (``bundles.capture_artifact_relpath`` appends a ``uuid4`` hex); an empty one on
    a stimulus that played must name an incident.
    """

    played: bool
    incident: str = ""
    wav_path: str = ""
    playback: PlaybackObservation = field(default_factory=PlaybackObservation)
    detail: str = ""
    evidence: dict[str, Any] = field(default_factory=dict)


class PlaybackInterrupted(asyncio.CancelledError):
    def __init__(self, playback: PlaybackObservation, *, wav_path: str = "") -> None:
        super().__init__()
        self.playback = playback
        self.wav_path = wav_path


class PlaybackTransaction(Protocol):
    """Ready, admit, lock and play ONE stimulus.

    Structural, and deliberately not ``@runtime_checkable``: ``isinstance``
    against a Protocol compares method NAMES only. The body raises
    :class:`NotImplementedError` so a partial explicit subclass fails loudly.

    ``spec`` says what to play. ``level_db`` is the window's one declared fader
    level; ``spec.level_dbfs`` moves the stimulus and never the fader.

    A measurement problem is an ``incident`` on the outcome, not an exception. An
    interrupted play and a terminal capture stop do raise.
    """

    async def run(self, *, spec: "MeasureSpec", level_db: float) -> PlaybackOutcome:
        raise NotImplementedError
