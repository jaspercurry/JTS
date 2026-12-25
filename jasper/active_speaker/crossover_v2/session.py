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
from typing import Any, Callable

from jasper.platform.log_event import log_event
from ..restore_wait import resilient_restore
from .measure_spec import MeasureSpec, branch_channels_for

from .playback_transaction import PlaybackInterrupted, PlaybackOutcome
from .session_seams import EngineSeams
from .program_transaction import StimulusCaptureStopped

__all__ = [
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
    """What came of one stimulus.

    ``record_id`` is ``""`` when nothing was banked; ``incident`` says why when
    known: the stimulus never played, or it played and the fader could not be
    proven (:data:`UNPROVEN_LEVEL`).
    """

    record_id: str
    incident: str = ""
    detail: str = ""
    evidence: dict[str, Any] = field(default_factory=dict)

    @property
    def complete(self) -> bool:
        """Whether this take banked its record, with no incident."""
        return bool(self.record_id) and not self.incident


#: Reason code for the one refusal the session owns: the fader could not be
#: proven for this stimulus, so the capture is not banked though it played
#: (ADR-0231 §4).
UNPROVEN_LEVEL = "unproven_level"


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

    async def measure(self, spec: MeasureSpec) -> StimulusOutcome:
        """Prove this take's graph and level, then play and bank its one stimulus.

        The graph is proven or installed again each time, since another DSP
        writer may have replaced it between stimuli. An unproven fader
        (ADR-0231 §4) refuses to bank and says :data:`UNPROVEN_LEVEL`; a record
        is banked only for a stimulus that played.
        """
        self.seams.graph.select_scope(
            spec.graph_scope, spec.candidate_id, branch_channels_for(spec), spec.cleared_layers, spec.side,
        )
        graph_fingerprint = await self.seams.graph.install()
        proven_level_db = await self.seams.volume.prove()
        record_id, incident, error = "", "", None
        interruption: PlaybackInterrupted | None = None
        try:
            try:
                outcome = await self.seams.play.run(spec=spec, level_db=self.measurement_level_db)
            except (PlaybackInterrupted, StimulusCaptureStopped) as exc:
                if isinstance(exc, StimulusCaptureStopped) or not exc.wav_path:
                    raise
                interruption = exc
                outcome = PlaybackOutcome(played=True, wav_path=exc.wav_path, playback=exc.playback)
            incident = outcome.incident
            if outcome.played and proven_level_db is not None:
                try:
                    record_id = await resilient_restore(self._bank(spec, outcome, proven_level_db, graph_fingerprint))
                except Exception as bank_failure:  # noqa: BLE001 - the stop outranks it, see _attach_first
                    if interruption is None:
                        raise
                    _attach_first(interruption, bank_failure)
            elif outcome.played:
                incident = incident or UNPROVEN_LEVEL
        except BaseException as exc:  # noqa: BLE001 - named on the event, then re-raised
            error = type(exc).__name__
            raise
        finally:
            log_event(logger, "active_speaker.stimulus_measured", phase=spec.program_phase,
                      scope=spec.graph_scope, position_deg=spec.position_deg, stimulus_dbfs=spec.level_dbfs,
                      path=record_id or None, incident=incident or None,
                      interrupted=interruption is not None, error=error)
        if interruption is not None:
            raise interruption
        return StimulusOutcome(record_id, incident, detail=outcome.detail, evidence=outcome.evidence)

    async def _bank(
        self, spec: MeasureSpec, outcome: PlaybackOutcome, proven_level_db: float, graph_fingerprint: str,
    ) -> str:
        """One stimulus, as the facts five blocks are built around.

        ``baseline_record_id`` rides as ``""``: pairing a capture with its
        comparand is the tuning tools' read over the bank (ADR-0198).
        ``wav_path`` is taken from the transaction that played, the only party
        that knows it: the bundle-relative capture path is not derivable from the
        take id. ``""`` when no bytes were placed.
        """
        return await self.seams.records.bank({
            "run_id": self.session_id,
            "take_id": self.allocate_take_id(),
            "kind": spec.kind,
            "measurement_status": "captured" if outcome.wav_path and not outcome.incident else "incomplete",
            "graph_scope": spec.graph_scope,
            **({"phase": spec.program_phase} if spec.program_phase else {}),
            "baseline_record_id": "",
            "position_deg": spec.position_deg,
            "position_axis": spec.position_axis,
            "vertical_deg": spec.vertical_deg,
            "prompt": spec.prompt,
            "candidate_id": spec.candidate_id,
            # Empty when the whole speaker plays.
            "targets": list(spec.branch_target_ids),
            # The parent's layers this take's graph played emptied (ADR-0370).
            "cleared_layers": list(spec.cleared_layers),
            "graph_fingerprint": graph_fingerprint,
            "level_db": proven_level_db,
            "stimulus_dbfs": spec.level_dbfs,
            "incident": outcome.incident,
            "playback": outcome.playback.as_dict(),
            "wav_path": outcome.wav_path,
        })
