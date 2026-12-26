# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Play an admitted excitation artifact under the shared DSP writer lock. The measurement door holds the fader and the
graph (ADR-0510).
"""

from __future__ import annotations

import logging
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from typing import Awaitable, Callable

from jasper.active_speaker.capture.admission import ProgramAdmission
from jasper.audio_measurement.stimulus.playback import PlaybackResult
from jasper.audio_measurement.stimulus.program import ExcitationProgram
from jasper.platform.log_event import log_event

logger = logging.getLogger(__name__)

PlayWav = Callable[[], Awaitable[PlaybackResult]]
WriterLock = Callable[[], AbstractAsyncContextManager]
Readmit = Callable[[], Awaitable[ProgramAdmission]]


class ProgramPlaybackError(RuntimeError):
    """A program could not be played through the real DSP chain."""


class ProgramPlaybackRefused(ProgramPlaybackError):
    """Fresh re-admission refused the program before any audio."""

    def __init__(self, admission: ProgramAdmission) -> None:
        reasons = ",".join(reason.value for reason in admission.refusals)
        super().__init__(f"program re-admission refused: {reasons}")
        self.admission = admission
        self.evidence = {"admission": admission.to_dict()}


@dataclass(frozen=True)
class ProgramPlaybackResult:
    playback: PlaybackResult
    admission: ProgramAdmission


async def play_program(
    program: ExcitationProgram,
    *,
    session_volume_plan,
    readmit: Readmit,
    play_wav: PlayWav,
    writer_lock: WriterLock,
) -> ProgramPlaybackResult:
    """Play one admitted program through the session's measurement graph. Fail-closed in order: the session volume
    assertion, then fresh re-admission from the rendered WAV bytes (a refusal raises before any audio), then the
    play under ``writer_lock``.
    """
    session_volume_plan.assert_ready()

    fresh = await readmit()
    if not fresh.allowed:
        log_event(
            logger,
            "active_speaker.program_playback",
            level=logging.WARNING,
            result="refused",
            stimulus_id=program.stimulus_id,
            phase=program.phase,
            refusals=",".join(reason.value for reason in fresh.refusals),
        )
        raise ProgramPlaybackRefused(fresh)

    async with writer_lock():
        log_event(
            logger,
            "active_speaker.program_playback",
            action="start",
            stimulus_id=program.stimulus_id,
            phase=program.phase,
            session_volume_db=f"{session_volume_plan.measurement_volume_db}",
        )
        playback = await play_wav()
        log_event(
            logger,
            "active_speaker.program_playback",
            action="end",
            result="completed",
            stimulus_id=program.stimulus_id,
            phase=program.phase,
        )
        return ProgramPlaybackResult(playback=playback, admission=fresh)
