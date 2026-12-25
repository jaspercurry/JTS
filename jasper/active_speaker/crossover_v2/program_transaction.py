# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The play seam filled: one stimulus, played and RECORDED.

:class:`~.playback_transaction.PlaybackTransaction` over
:func:`~..program_playback.play_program`. ``played`` gates BANKING, so each arm
states it from what it observed, never a default. ``wav_path`` comes from the
injected ``StimulusCapture``; ``play_program``'s result names the STIMULUS
emitted, not what the room heard.
"""

from __future__ import annotations

import asyncio
import inspect
from dataclasses import dataclass
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Mapping, Protocol

from jasper.audio_measurement.admission.playback import (
    PlaybackError, PlaybackObservation, WavPlaybackCancelled,
    WavPlaybackCancelledBeforeSpawn,
)

from ..program_playback import (
    ProgramPlaybackError,
    ProgramPlaybackRefused,
    play_program,
)
from ..session_volume_plan import SessionVolumePlanError
from .refusal_copy import REASON_PROGRAM_OUTPUT_MUTED, exception_detail
from .playback_transaction import PlaybackInterrupted, PlaybackOutcome

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .measure_spec import MeasureSpec

__all__ = [
    "STIMULUS_ADMISSION_REFUSED",
    "STIMULUS_EMISSION_FAILED",
    "STIMULUS_LEVEL_NOT_READY",
    "STIMULUS_NOT_CAPTURED",
    "STIMULUS_NOT_COMPOSED",
    "STIMULUS_PLAY_FAILED",
    "ProgramForStimulus",
    "ProgramPlaybackTransaction",
    "StimulusCapture",
    "StimulusCaptureError",
    "StimulusCaptureStopped",
    "admission_incident",
]

#: The measurement volume was not open/confirmed/fresh, so nothing was played.
STIMULUS_LEVEL_NOT_READY = "session_level_not_ready"
#: Fresh re-admission refused the program before any audio. See ADR-0231 §3.
STIMULUS_ADMISSION_REFUSED = "program_admission_refused"
#: The program was admitted and the lock taken, and ``play_program``'s OWN
#: family refused past that point. Kept apart from the mechanics family below:
#: the host renders this one as the program-unplayable refusal, and folding the
#: mechanics in would send a dead aplay to the household as safety copy.
STIMULUS_PLAY_FAILED = "program_play_failed"
#: The program was admitted and the emission MECHANISM failed (an aplay death,
#: a vanished device, an I/O fault: ``PlaybackError``/``OSError``). The host
#: answers ``internal_error`` (fix-and-retry), never safety copy.
STIMULUS_EMISSION_FAILED = "stimulus_emission_failed"
#: The host could not assemble a program at all, so ``play_program`` was never
#: called.
STIMULUS_NOT_COMPOSED = "program_not_composed"
#: A bound capture half produced no evidence. Not played: the recorder never
#: rolled. Played: the recording could not be finished or placed (banked with an
#: empty ``wav_path``).
STIMULUS_NOT_CAPTURED = "stimulus_not_captured"

def admission_incident(refused: ProgramPlaybackRefused) -> str:
    """The incident a refused re-admission names: an output it found muted has its own copy."""
    return REASON_PROGRAM_OUTPUT_MUTED if refused.admission.muted_output else STIMULUS_ADMISSION_REFUSED


@dataclass(frozen=True)
class ProgramForStimulus:
    """What one stimulus plays, assembled by the host.

    ``seams`` is the keyword mapping ``play_program`` consumes, which is what
    ``composition.bind_program_playback_seams`` already returns.
    """

    program: Any
    seams: Mapping[str, Any]


#: Host-supplied: this stimulus, as a program plus the seams bound around it.
#: Takes what the seam's ``run`` takes. May be sync or async.
Compose = Callable[..., "ProgramForStimulus | Any"]
playback_observer: ContextVar[Callable[[Any, Callable[[], Awaitable[Any]]], Awaitable[Any]] | None] = ContextVar(
    "playback_observer", default=None,
)


class StimulusCaptureError(RuntimeError):
    """A bound capture half could not mint evidence for one stimulus.

    The capture half's ONE error type, narrow on purpose: this adapter's
    ``except`` arms classify by the types ``play_program`` raises, so an
    ``OSError`` escaping a recorder would be reported as a failed play. A
    capture half wraps its own faults in this and re-raises the play's own
    exception untouched.
    """


class StimulusCaptureStopped(StimulusCaptureError):
    """A capture stop ends the measurement session."""

    def __init__(self, code: str, detail: str, playback: PlaybackObservation) -> None:
        super().__init__(detail)
        self.code = code
        self.playback = playback


class StimulusCapture(Protocol):
    """Record what the room does while one stimulus plays."""

    async def around(
        self, play: "Callable[[], Awaitable[None]]", *, program: Any,
    ) -> str:
        """Roll, run ``play()``, stop, and return the capture's path.

        The recorder is armed BEFORE ``play()`` (the pre-roll guarantee, hence
        one act rather than two seams). ``program`` is handed over so the half
        can size its budget from the schedule. Returns the **bundle-relative**
        path of what was heard; raises :class:`StimulusCaptureError` when it
        cannot mint one, and lets ``play()``'s own exception through.
        """
        raise NotImplementedError


class ProgramPlaybackTransaction:
    """``PlaybackTransaction`` over ``play_program``, one stimulus per call.

    ``session_volume_plan`` is the plan ``play_program`` asserts against. It is
    NOT this transaction's to open or close — the session's volume claim owns
    the level (ADR-0231 §4).

    ``capture`` plays every stimulus under its SPL stop (non-negotiable 1).
    """

    def __init__(
        self,
        *,
        compose: Compose,
        session_volume_plan: Any,
        capture: StimulusCapture,
    ) -> None:
        self._compose = compose
        self._session_volume_plan = session_volume_plan
        self._capture = capture

    async def run(self, *, spec: "MeasureSpec", level_db: float) -> PlaybackOutcome:
        """Play one stimulus and record it.

        Recoverable failures return a reason. Terminal capture stops propagate
        so the session restores without playing another stimulus.
        """
        try:
            prepared = await _resolve(self._compose(spec=spec, level_db=level_db))
        except asyncio.CancelledError as exc:
            raise PlaybackInterrupted(PlaybackObservation(emission="not_started")) from exc
        except (OSError, ValueError) as exc:
            return PlaybackOutcome(
                played=False, incident=STIMULUS_NOT_COMPOSED,
                playback=PlaybackObservation(emission="not_started"),
                detail=exception_detail(exc),
            )

        play_returned = False
        observation = PlaybackObservation(emission="not_started")

        async def _play() -> None:
            nonlocal play_returned, observation
            observation = PlaybackObservation()
            result = await play_program(
                prepared.program,
                session_volume_plan=self._session_volume_plan,
                **dict(prepared.seams),
            )
            play_returned = True
            observation = PlaybackObservation(
                emission="completed",
                cleanup_state=getattr(result.playback, "cleanup_state", None),
                returncode=getattr(result.playback, "returncode", None),
            )

        wav_path, played, incident = "", False, ""
        evidence: dict[str, Any] = {}
        try:
            wav_path = await self._capture.around(_play, program=prepared.program)
            played = True
        except PlaybackInterrupted:
            raise
        except (WavPlaybackCancelled, WavPlaybackCancelledBeforeSpawn) as exc:
            observation = (
                exc.observation if isinstance(exc, WavPlaybackCancelled)
                else PlaybackObservation(emission="not_started")
            )
            raise PlaybackInterrupted(observation) from exc
        except asyncio.CancelledError as exc:
            raise PlaybackInterrupted(observation) from exc
        except SessionVolumePlanError:
            incident = STIMULUS_LEVEL_NOT_READY
            observation = PlaybackObservation(emission="not_started")
        except ProgramPlaybackRefused as exc:
            evidence = exc.evidence
            incident = admission_incident(exc)
            observation = PlaybackObservation(emission="not_started")
        except StimulusCaptureStopped:
            raise
        except StimulusCaptureError as exc:
            played = play_returned
            incident = str(getattr(exc, "code", STIMULUS_NOT_CAPTURED))
        except ProgramPlaybackError:
            incident = STIMULUS_PLAY_FAILED
        except PlaybackError as exc:
            incident = STIMULUS_EMISSION_FAILED
            observation = exc.observation
        except OSError:
            incident = STIMULUS_EMISSION_FAILED

        if not incident and not wav_path:
            incident = STIMULUS_NOT_CAPTURED
        return PlaybackOutcome(
            played=played, incident=incident, wav_path=wav_path, playback=observation, evidence=evidence,
        )


async def _resolve(value: Any) -> ProgramForStimulus:
    """Allow a host to compose synchronously or not, without two seams."""
    if inspect.isawaitable(value):
        return await value
    return value
