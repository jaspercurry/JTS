# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""One tuning session: the seams of :mod:`.session_seams`, opened once, and the one ``measure`` verb over them (ADR-0198).

Not safe to call concurrently on one instance.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Coroutine, Mapping

from jasper.audio_measurement.admission.playback import PlaybackObservation

from jasper.platform.log_event import log_event
from jasper.platform.volume_latch import fader_matches
from ..restore_wait import resilient_restore
from .contracts import DESIGN_AXIS_DEG, POSITION_AXIS_VERTICAL
from .measure_spec import MeasureSpec, branch_channels_for

from .playback_transaction import STAGE_RESTORE, PlaybackInterrupted, PlaybackOutcome
from .session_seams import EngineSeams
from .program_transaction import StimulusCaptureStopped

__all__ = [
    "MeasureOutcome",
    "SessionStateError",
    "StimulusOutcome",
    "TuningSession",
]

logger = logging.getLogger(__name__)


async def _attach_cleanup_failure(
    primary: BaseException, cleanup: "Callable[[], Awaitable[None]]",
) -> None:
    """Run a cleanup; if it fails, hang the failure on ``primary`` and go on.

    A cleanup failure never replaces the failure that caused the cleanup; the
    FIRST failure wins. The broad catch is deliberate: a seam may raise
    anything. ``CancelledError`` is NOT caught: on the ``__aexit__`` path a
    cancellation replacing the body's exception is correct.
    """
    try:
        await cleanup()
    except Exception as cleanup_exc:  # noqa: BLE001 - see the docstring
        _attach_first(primary, cleanup_exc)


def _attach_first(primary: BaseException, failure: BaseException) -> None:
    """:func:`_attach_cleanup_failure`'s rule, for a failure already in hand."""
    if primary.__context__ is None:
        primary.__context__ = failure


async def _shielded_cleanup(
    cleanup: "Coroutine[Any, Any, None]",
) -> BaseException | None:
    """Run a cleanup to completion whatever the caller does to us.

    Returns the cancellation that arrived while the cleanup ran, or ``None``.
    The cleanup runs as a TASK so a cancel aimed at us lands on the shield, and
    we keep waiting through a repeat cancel. A bare ``await asyncio.shield(coro)``
    lets the cancellation past and can strand a fader at measurement level
    (ADR-0179). Once a cancellation has arrived the cleanup's own failure is
    dropped in favour of it.
    """
    task = asyncio.ensure_future(cleanup)
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError as stop:
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except Exception:  # noqa: BLE001 - see the docstring
                break
        return stop
    return None


class SessionStateError(RuntimeError):
    """A verb was called against a session lifetime that cannot serve it (a programming error)."""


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
    """One session's lifetimes and the ``measure`` verb over them.

    Use as an async context manager, or call :meth:`open` and :meth:`close`
    (a web front end cannot hold an ``async with``). ``seams`` is
    **engine-internal**: reaching through it is a front end doing engine work.
    """

    session_id: str
    seams: EngineSeams
    #: The one level every stimulus plays at, and the one the volume claim is
    #: taken for (ruling S8: same drive voltage across every per-driver
    #: measurement). A take's own level moves the stimulus, never this.
    measurement_level_db: float
    allocate_take_id: Callable[[], str]

    _graph_installed: bool = field(default=False, init=False)
    _volume_held: bool = field(default=False, init=False)
    _spent: bool = field(default=False, init=False)
    _graph_fingerprint: str = field(default="", init=False)
    _banked: list[str] = field(default_factory=list, init=False)

    async def open(self) -> None:
        """Open the two held slots, in the order their contracts require.

        The claim goes first, the mirror of :meth:`close` (graph back before the
        fader comes down); a refused volume then costs zero graph operations.
        An open that fails puts back everything it took, including what a
        failing ``install`` or ``acquire`` half-armed; both release halves are
        idempotent. The guard catches ``BaseException`` because a
        ``CancelledError`` landing after the claim registered must still give it
        back. The acquire itself stays unshielded (ADR-0179). Not re-openable.
        """
        if self._spent:
            raise SessionStateError(
                f"session {self.session_id} has been closed — a session opens "
                "once; rebuilding one over an existing bank is not this wave's"
            )
        if self.is_open:
            raise SessionStateError(f"session {self.session_id} is already open")
        try:
            await self.seams.volume.acquire(self.measurement_level_db)
            self._volume_held = True
            self._graph_fingerprint = await self.seams.graph.install()
            self._graph_installed = True
        except BaseException as opening_exc:  # noqa: BLE001 - re-raised below
            await self._release_both_after_failed_open(opening_exc)
            raise

    async def close(self) -> None:
        """Release both held slots, even if releasing one raises.

        Idempotent and re-attemptable per slot: a release that raises leaves
        that slot marked held, so a second :meth:`close` tries it again.
        """
        self._spent = True
        await self._release_slots()

    async def __aenter__(self) -> "TuningSession":
        await self.open()
        return self

    async def __aexit__(
        self, _exc_type: object, exc_value: BaseException | None, _tb: object,
    ) -> None:
        """Close, without letting a close-time failure hide the real one.

        With a failure in flight the close failure is attached to it; with
        nothing in flight a close failure propagates normally.
        """
        if exc_value is None:
            await self.close()
            return
        await _attach_cleanup_failure(exc_value, self.close)

    @property
    def is_open(self) -> bool:
        return self._graph_installed or self._volume_held

    @property
    def graph_fingerprint(self) -> str:
        """Which graph this session's evidence was measured through.

        Provenance on a record, never a gate; ``""`` when the host could not
        name it.
        """
        return self._graph_fingerprint

    @property
    def banked_record_ids(self) -> tuple[str, ...]:
        return tuple(self._banked)

    async def measure(self, spec: MeasureSpec) -> MeasureOutcome:
        """Measure what the spec asks for: every position, at its level.

        Per stimulus: one play transaction (ready, admit, lock, play, restore)
        with the graph proven-or-reinstalled immediately before it, since
        another DSP writer may have replaced it between stimuli; the fader level
        proven (ADR-0231 §4), where an unproven level refuses to BANK that
        stimulus only and the entry says :data:`UNPROVEN_LEVEL`; and a record
        banked only for a transaction that completed ``play``.
        """
        self._require_open()
        prompts = spec.pose_prompts
        stimuli: list[StimulusOutcome] = []
        for index, bearing in enumerate(self._bearings(spec)):
            prompt = prompts[index] if index < len(prompts) else ""
            stimuli.append(await self._one_stimulus(spec, bearing, prompt, spec.level_dbfs))
        return MeasureOutcome(spec=spec, stimuli=tuple(stimuli))

    async def _release_both_after_failed_open(
        self, opening_exc: BaseException,
    ) -> None:
        """Give back both halves after an :meth:`open` that failed part-way.

        Unconditional: a seam that raised may have armed half of what it was
        asked for and the session cannot see how far. A cleanup that itself
        fails is attached to ``opening_exc``; the volume's failure is the one
        attached when both fail, since its loss is audible.
        """
        cancelled = await _shielded_cleanup(self._give_back_both(opening_exc))
        if cancelled is not None:
            _attach_first(opening_exc, cancelled)

    async def _give_back_both(self, opening_exc: BaseException) -> None:
        """Both releases, unconditionally, each attaching its own failure.

        Volume first here, graph first in :meth:`_give_back_held`, deliberately:
        this order picks which failure the caller is told about, not which
        WRITE lands first.
        """
        self._volume_held = self._graph_installed = True
        for flag, release in (
            ("_volume_held", self.seams.volume.release),
            ("_graph_installed", self.seams.graph.restore),
        ):
            try:
                await release()
            except Exception as cleanup_exc:  # noqa: BLE001 - preserve the opening failure
                _attach_first(opening_exc, cleanup_exc)
            else:
                setattr(self, flag, False)

    async def _release_slots(self) -> None:
        """Give back whatever is still held, in reverse order of taking.

        A slot's flag clears only once its release RETURNS, so the next
        :meth:`close` retries a raised one. Shielded: a cancelling caller waits
        for both releases before it gets its ``CancelledError``.
        """
        cancelled = await _shielded_cleanup(self._give_back_held())
        if cancelled is not None:
            raise cancelled

    async def _give_back_held(self) -> None:
        """The ordered give-back :meth:`_release_slots` shields.

        Graph first: the fader release lands the household level, and a graph
        put back after that would swap the pipeline under audio at a level the
        household can hear. The volume release runs in the ``finally``, so a
        graph that will not come back cannot strand the fader.
        """
        try:
            if self._graph_installed:
                await self.seams.graph.restore()
                self._graph_installed = False
        finally:
            if self._volume_held:
                await self.seams.volume.release()
                self._volume_held = False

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
        self._graph_fingerprint = await self.seams.graph.install()
        proven_level_db = await self._proven_level()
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
            elif outcome.played and proven_level_db is not None:
                try:
                    record_id = await resilient_restore(self._bank(
                        spec, bearing, prompt, stimulus_dbfs, outcome, proven_level_db,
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

    async def _bank(
        self,
        spec: MeasureSpec,
        bearing: int | None,
        prompt: str,
        stimulus_dbfs: float | None,
        outcome: PlaybackOutcome,
        level_db: float,
    ) -> str:
        written = await self.seams.records.bank(self._record(
            spec, bearing, prompt, stimulus_dbfs, outcome, level_db, self.allocate_take_id(),
        ))
        self._banked.append(written)
        return written

    async def _proven_level(self) -> float | None:
        """This stimulus's fader level, or ``None`` when it is not proven.

        :meth:`~.session_seams.VolumeClaim.prove` returns a reading only when it
        agrees with the declared level; this re-checks with
        :func:`~jasper.platform.volume_latch.fader_matches` rather than trusting
        it, so two fields of one block never disagree.
        """
        reading = await self.seams.volume.prove()
        if reading is None or not fader_matches(reading, self.measurement_level_db):
            return None
        return float(reading)

    def _require_open(self) -> None:
        if self._spent or not (self._graph_installed and self._volume_held):
            raise SessionStateError(
                f"session {self.session_id} must be open to measure — its graph "
                "is proven and its level claimed at open()"
            )

    def _record(
        self,
        spec: MeasureSpec,
        bearing: int | None,
        prompt: str,
        stimulus_dbfs: float | None,
        outcome: PlaybackOutcome,
        proven_level_db: float,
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
            "graph_fingerprint": self._graph_fingerprint,
            "level_db": proven_level_db,
            "stimulus_dbfs": stimulus_dbfs,
            "incident": outcome.incident,
            "playback": outcome.playback.as_dict(),
            "wav_path": outcome.wav_path,
        }
