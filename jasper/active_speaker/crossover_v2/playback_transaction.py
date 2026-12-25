# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The play transaction contract: ready, admit, lock, play, restore, for one
stimulus. :mod:`.program_transaction` is the implementation (a named boundary
inside ``measure``, not a fifth verb; See ADR-0228 #1). ``run`` returns the
capture's path because a host that plays and records on one box holds the
recording INSIDE this transaction. The mic-position precondition is met before
it, so nothing below this seam branches on who moved the mic (See ADR-0228 #8).
"""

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
    sentence. No level is carried: the fader reading is the session's volume
    claim's to report.
    ``wav_path`` is carried because it has no second copy — the bundle-relative
    path is not derivable from the take id
    (``bundles.capture_artifact_relpath`` appends a ``uuid4`` hex). An empty
    ``wav_path`` on a stimulus that played must name an incident.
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
    """Ready, admit, lock, play, restore, for ONE stimulus.

    Structural, and deliberately not ``@runtime_checkable``: ``isinstance``
    against a Protocol compares method NAMES only. The body raises
    :class:`NotImplementedError` so a partial explicit subclass fails loudly.

    ``spec`` says what to play; a body composes it THROUGH :mod:`.programs`,
    which owns the only level clamp on the summed sweep. ``level_db`` is the
    window's one declared fader level; ``spec.level_dbfs`` moves the stimulus and
    never the claim (See ADR-0228 #6).

    Never raises for a measurement problem: an exception here would strand the
    session and lose the restore. An exception remains correct for a programming
    error.
    """

    async def run(self, *, spec: "MeasureSpec", level_db: float) -> PlaybackOutcome:
        raise NotImplementedError
