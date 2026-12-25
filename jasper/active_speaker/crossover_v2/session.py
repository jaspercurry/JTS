# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The one ``measure`` verb over the seams of :mod:`.session_seams` (ADR-0198).

It holds nothing: :func:`~.door.level_window` holds the fader and
:func:`~.door.isolation_hold` the graph (ADR-0510). Not safe to call
concurrently on one instance.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

from jasper.audio_measurement.admission.playback import PlaybackObservation

from jasper.platform.log_event import log_event
from ..restore_wait import resilient_restore
from .contracts import DESIGN_AXIS_DEG, POSITION_AXIS_VERTICAL
from .measure_spec import MeasureSpec, branch_channels_for

from .playback_transaction import STAGE_RESTORE, PlaybackInterrupted, PlaybackOutcome
from .session_seams import EngineSeams
from .program_transaction import StimulusCaptureStopped

__all__ = [
    "MeasureOutcome",
    "StimulusOutcome",
    "TuningSession",
]

logger = logging.getLogger(__name__)


def _attach_first(primary: BaseException, failure: BaseException) -> None:
    """Hang ``failure`` on the failure that came first, which stays the one raised."""
    if primary.__context__ is None:
        primary.__context__ = failure


@dataclass(frozen=True)
class StimulusOutcome:
    """One stimulus: where it played, at what level, and what came of it.

    ``record_id`` is ``""`` when nothing was banked; ``incident`` says why when
    known: the stimulus never played, or it played and the fader could not be
    proven (:data:`UNPROVEN_LEVEL`).
    """

    position_deg: int | None
    stimulus_dbfs: float | None
    level_db: float | None
    record_id: str
    incident: str = ""
    playback: PlaybackObservation = field(default_factory=PlaybackObservation)
    detail: str = ""
    evidence: dict[str, Any] = field(default_factory=dict)

    @property
    def banked(self) -> bool:
        return bool(self.record_id)


#: Reason code for the one refusal the session owns: the fader could not be
#: proven for this stimulus, so the capture is not banked though it played
#: (ADR-0231 §4).
UNPROVEN_LEVEL = "unproven_level"


@dataclass(frozen=True)
class MeasureOutcome:
    """What one ``measure`` produced, one entry per stimulus, in spec order.

    ``record_ids`` is derived from ``stimuli`` (the ids actually banked), so it
    is shorter whenever a stimulus banked nothing; that entry's ``incident``
    says why.
    """

    spec: MeasureSpec
    stimuli: tuple[StimulusOutcome, ...]

    @property
    def record_ids(self) -> tuple[str, ...]:
        return tuple(s.record_id for s in self.stimuli if s.record_id)

    @property
    def complete(self) -> bool:
        """Whether this take banked everything it asked for, with no incident."""
        return bool(self.stimuli) and all(
            s.banked and not s.incident for s in self.stimuli
        )


@dataclass
class TuningSession:
    """One level window's ``measure`` verb.

    ``seams`` is **engine-internal**: reaching through it is a front end doing
    engine work.
    """

    session_id: str
    seams: EngineSeams
    #: The fader level the open window holds, the one every stimulus plays at
    #: (ruling S8: same drive voltage across every per-driver measurement). A
    #: take's own level moves the stimulus, never this.
    measurement_level_db: float
    allocate_take_id: Callable[[], str]

    async def measure(self, spec: MeasureSpec) -> MeasureOutcome:
        """Measure what the spec asks for: every position, at its level.

        Per stimulus: one play transaction (ready, admit, lock, play, restore)
        with the graph proven-or-reinstalled immediately before it, since
        another DSP writer may have replaced it between stimuli; the fader level
        proven (ADR-0231 §4), where an unproven level refuses to BANK that
        stimulus only and the entry says :data:`UNPROVEN_LEVEL`; and a record
        banked only for a transaction that completed ``play``.
        """
        prompts = spec.pose_prompts
        stimuli: list[StimulusOutcome] = []
        for index, bearing in enumerate(self._bearings(spec)):
            prompt = prompts[index] if index < len(prompts) else ""
            stimuli.append(await self._one_stimulus(spec, bearing, prompt, spec.level_dbfs))
        return MeasureOutcome(spec=spec, stimuli=tuple(stimuli))

    def _bearings(self, spec: MeasureSpec) -> tuple[int | None, ...]:
        """Where this spec measures, with the design axis spelled once.

        A spec naming no position measures :data:`~.contracts.DESIGN_AXIS_DEG`.
        On the vertical axis an unpositioned walk is ``None``, not ``0``, so a
        raised take stays out of every pooled horizontal bearing set.
        """
        if spec.positions:
            return spec.positions
        if spec.position_axis == POSITION_AXIS_VERTICAL:
            return (None,)
        return (DESIGN_AXIS_DEG,)

    async def _one_stimulus(
        self,
        spec: MeasureSpec,
        bearing: int | None,
        prompt: str,
        stimulus_dbfs: float | None,
    ) -> StimulusOutcome:
        """Prove this take's graph and level, then play and bank one stimulus."""
        self.seams.graph.select_scope(
            spec.graph_scope, spec.candidate_id, branch_channels_for(spec), spec.cleared_layers, spec.side,
        )
        graph_fingerprint = await self.seams.graph.install()
        proven_level_db = await self.seams.volume.prove()
        record_id, incident, error = "", "", None
        interruption: PlaybackInterrupted | None = None
        try:
            try:
                outcome: PlaybackOutcome = await self.seams.play.run(
                    spec=spec,
                    position_deg=bearing,
                    prompt=prompt,
                    level_db=self.measurement_level_db,
                    stimulus_dbfs=stimulus_dbfs,
                )
            except (PlaybackInterrupted, StimulusCaptureStopped) as exc:
                if isinstance(exc, StimulusCaptureStopped) or not exc.wav_path:
                    raise
                interruption = exc
                outcome = PlaybackOutcome(
                    STAGE_RESTORE, wav_path=exc.wav_path, playback=exc.playback,
                )
            incident = outcome.incident
            if outcome.played and proven_level_db is None:
                incident = incident or UNPROVEN_LEVEL
            elif outcome.played:
                try:
                    record_id = await resilient_restore(self._bank(
                        spec, bearing, prompt, stimulus_dbfs, outcome, proven_level_db, graph_fingerprint,
                    ))
                except Exception as bank_failure:  # noqa: BLE001 - the stop outranks it, see _attach_first
                    if interruption is None:
                        raise
                    _attach_first(interruption, bank_failure)
        except BaseException as exc:  # noqa: BLE001 - named on the event, then re-raised
            error = type(exc).__name__
            raise
        finally:
            log_event(logger, "active_speaker.stimulus_measured", phase=spec.program_phase,
                      scope=spec.graph_scope, position_deg=bearing, stimulus_dbfs=stimulus_dbfs,
                      path=record_id or None, incident=incident or None,
                      interrupted=interruption is not None, error=error)
        if interruption is not None:
            raise interruption
        return StimulusOutcome(
            position_deg=bearing, stimulus_dbfs=stimulus_dbfs,
            level_db=proven_level_db, record_id=record_id, incident=incident,
            playback=outcome.playback, detail=outcome.detail, evidence=outcome.evidence,
        )

    async def _bank(self, *facts: Any) -> str:
        return await self.seams.records.bank(self._record(*facts, take_id=self.allocate_take_id()))

    def _record(
        self,
        spec: MeasureSpec,
        bearing: int | None,
        prompt: str,
        stimulus_dbfs: float | None,
        outcome: PlaybackOutcome,
        proven_level_db: float,
        graph_fingerprint: str,
        *,
        take_id: str,
    ) -> Mapping[str, Any]:
        """One stimulus, as the facts five blocks are built around.

        ``baseline_record_id`` rides as ``""``: pairing a capture with its
        comparand is the tuning tools' read over the bank (ADR-0198).
        ``wav_path`` is taken from the transaction that played, the only party
        that knows it: the bundle-relative capture path is not derivable from the
        take id. ``""`` when no bytes were placed.
        """
        return {
            "run_id": self.session_id,
            "take_id": take_id,
            "kind": spec.kind,
            "measurement_status": "captured" if outcome.wav_path and not outcome.incident else "incomplete",
            "graph_scope": spec.graph_scope,
            **({"phase": spec.program_phase} if spec.program_phase else {}),
            "baseline_record_id": "",
            "position_deg": bearing,
            "position_axis": spec.position_axis,
            "vertical_deg": spec.vertical_deg,
            "prompt": prompt,
            "candidate_id": spec.candidate_id,
            # Empty when the whole speaker plays.
            "targets": list(spec.branch_target_ids),
            # The parent's layers this take's graph played emptied (ADR-0370).
            "cleared_layers": list(spec.cleared_layers),
            "graph_fingerprint": graph_fingerprint,
            "level_db": proven_level_db,
            "stimulus_dbfs": stimulus_dbfs,
            "incident": outcome.incident,
            "playback": outcome.playback.as_dict(),
            "wav_path": outcome.wav_path,
        }
