# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""A whole tuning session, in memory, with every seam under the test's thumb.
See ADR-0228.
"""

from __future__ import annotations

from itertools import count
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any, AsyncIterator, Callable, Mapping

from jasper.active_speaker.capture.door import IsolationHold
from jasper.active_speaker.plan.spec import MeasureSpec
from jasper.active_speaker.capture.playback_transaction import PlaybackOutcome
from jasper.active_speaker.capture.session import TuningSession
from jasper.active_speaker.capture.seams import EngineSeams
from jasper.active_speaker.run.capture_source import CaptureBeginDeferred
from jasper.active_speaker.run.position_gate import PositionGate
from jasper.active_speaker.refusals import TakeVerdict
from jasper.active_speaker.run.runner import Grade, RunDoor, RunSignals, run_plan
from jasper.active_speaker.run.take_verdict import assess
from jasper.active_speaker.capture.session_volume import SessionVolumeOpenResult, SessionVolumeRestoreResult
from jasper.active_speaker.takes.manifest import RunManifest
from jasper.audio_measurement.mic.calibration import MicSensitivity
from jasper.audio_measurement.stimulus.program import KIND_SUMMED_SWEEP, ExcitationProgram

__all__ = [
    "AnsweredGate",
    "FakeGraph",
    "FakePlay",
    "FakeRecords",
    "FakeSeams",
    "FakeVolume",
    "PlayScript",
    "SeamFailure",
    "graded",
    "one_sweep",
    "run_twin",
    "tuning_session",
    "twin_door",
]


SESSION_VOLUME_DB = -20.0
SESSION_ID = "twin-session"
GRAPH_FINGERPRINT = "twin-graph-0001"


class SeamFailure(RuntimeError):
    """What a twin seam raises when a test asks it to fail."""


#: One scripted playback answer: whether the stimulus played, and its incident.
PlayScript = tuple[bool, str]


@dataclass
class FakeGraph:
    """The session graph slot: scoped, installed per stimulus, restored."""

    fingerprint: str = GRAPH_FINGERPRINT
    installs: int = 0
    restores: int = 0
    scopes: list = field(default_factory=list)

    def select_scope(self, scope: str, candidate_id: str = "", branch_channels=None, cleared_layers=(), side="") -> None:
        self.scopes.append((scope, candidate_id))

    async def install(self) -> str:
        self.installs += 1
        return self.fingerprint

    async def restore(self) -> None:
        self.restores += 1


@dataclass
class FakeVolume:
    """The volume-claim slot: one claim, proven per stimulus, released once."""

    proven_db: float | None = SESSION_VOLUME_DB
    readings: list[float | None] = field(default_factory=list)
    acquired: list[float] = field(default_factory=list)
    proves: int = 0
    releases: int = 0

    async def acquire(self, level_db: float) -> None:
        self.acquired.append(level_db)

    async def prove(self) -> float | None:
        index, self.proves = self.proves, self.proves + 1
        if index < len(self.readings):
            return self.readings[index]
        return self.proven_db

    async def release(self) -> None:
        self.releases += 1


@dataclass
class FakeRecords:
    """The record slot: an in-memory bank a test can read straight off.
    See ADR-0198.
    """

    banked: list[Mapping[str, Any]] = field(default_factory=list)

    async def bank(self, record: Mapping[str, Any]) -> str:
        self.banked.append(dict(record))
        return f"rec-{len(self.banked)}"


@dataclass
class FakePlay:
    """The play transaction: a clean play once ``script`` is exhausted."""

    script: list[PlayScript] = field(default_factory=list)
    #: The capture every answer names, as a wired playback does; ``""`` names none.
    wav_path: str = ""
    calls: list[dict[str, Any]] = field(default_factory=list)

    async def run(self, *, spec: MeasureSpec, level_db: float) -> PlaybackOutcome:
        index = len(self.calls)
        self.calls.append({
            "spec": spec,
            "position_deg": spec.position_deg,
            "level_db": level_db,
            "stimulus_dbfs": spec.level_dbfs,
        })
        played, incident = self.script[index] if index < len(self.script) else (True, "")
        return PlaybackOutcome(played, incident=incident, wav_path=self.wav_path)

    @property
    def bearings(self) -> list[int | None]:
        """Where each stimulus was played, in order."""
        return [call["position_deg"] for call in self.calls]

    @property
    def stimulus_dbfs(self) -> list[float | None]:
        """The stimulus level each play asked for, in order; ``None`` asked none."""
        return [call["stimulus_dbfs"] for call in self.calls]


@dataclass
class FakeSeams:
    """All four seams, each controllable, and the engine's view of them."""

    graph: FakeGraph = field(default_factory=FakeGraph)
    volume: FakeVolume = field(default_factory=FakeVolume)
    records: FakeRecords = field(default_factory=FakeRecords)
    play: FakePlay = field(default_factory=FakePlay)

    def seams(self) -> EngineSeams:
        """The frozen bundle the engine actually takes."""
        return EngineSeams(
            graph=self.graph,
            volume=self.volume,
            records=self.records,
            play=self.play,
        )

    @property
    def banked(self) -> list[Mapping[str, Any]]:
        """Shorthand for ``seams.records.banked`` — the assertion tests make
        most often, and the one that reads worst through three dots."""
        return self.records.banked


def tuning_session(
    seams: FakeSeams | None = None,
    *,
    session_id: str = SESSION_ID,
    measurement_level_db: float = SESSION_VOLUME_DB,
    **kwargs: Any,
) -> tuple[TuningSession, FakeSeams]:
    """One session and the seams behind it."""
    fakes = seams if seams is not None else FakeSeams()
    kwargs.setdefault("allocate_take_id", lambda ordinal=count(1): f"take_{next(ordinal):04d}")
    session = TuningSession(
        session_id=session_id,
        seams=fakes.seams(),
        measurement_level_db=measurement_level_db,
        **kwargs,
    )
    return session, fakes


@dataclass
class _TwinPlan:
    """The household-volume plan: its open takes the claim, as the real one does through its volume door."""

    claim: FakeVolume

    async def open(self, level_db: float, _volume_door: Any) -> SessionVolumeOpenResult:
        await self.claim.acquire(level_db)
        return SessionVolumeOpenResult.OPENED

    async def close(self, _volume_door: Any, *, reason: str) -> SessionVolumeRestoreResult:
        return SessionVolumeRestoreResult.EXACT_RESTORED


@asynccontextmanager
async def _twin_hold(fakes: FakeSeams) -> AsyncIterator[IsolationHold]:
    try:
        yield IsolationHold(fakes.graph, fakes.volume, _TwinPlan(fakes.volume), None)
    finally:
        await fakes.graph.restore()


class AnsweredGate(PositionGate):
    """A gate whose every placement is confirmed at once."""

    def __init__(self):
        super().__init__()
        self.grants = []
        self.pending = []
        self.progress = []

    def publish(self, progress):
        super().publish(progress)
        self.progress.append(self.published()["run"])

    def gate(self, index, attempt, entry):
        try:
            super().gate(index, attempt, entry)
        except CaptureBeginDeferred:
            pending = self.published()["pending"]
            self.pending.append(pending)
            held = (pending["index"], pending["attempt"])
            self.grants.append(held)
            self.release(*held)
            super().gate(index, attempt, entry)


def one_sweep(_spec: MeasureSpec, **_: Any) -> Any:
    """The program of each take, as the run's schedule counts it: one summed sweep that takes no time."""
    sweep = SimpleNamespace(role="", kind=KIND_SUMMED_SWEEP)
    return SimpleNamespace(segments=(), stimulus_segments=lambda: (sweep,), total_samples=0, sample_rate_hz=1)


def twin_door(fakes: FakeSeams, *, session_id: str = SESSION_ID, caps_dbfs: Mapping[str, float] | None = None,
              program_for_spec: Callable[..., Any] = one_sweep) -> RunDoor:
    """A run's door over the twin: the real level window holds the twin's fader and graph."""
    def build(opened: Any, allocate_take_id: Any) -> TuningSession:
        return tuning_session(fakes, session_id=session_id, measurement_level_db=opened.measurement_volume_db,
                              allocate_take_id=allocate_take_id)[0]

    return RunDoor(_twin_hold(fakes), build, MicSensitivity(-12, 18, "1234"),
                   SimpleNamespace(model_key="minidsp_umik2"), 85.0,
                   {"woofer": 0.0, "tweeter": 0.0} if caps_dbfs is None else caps_dbfs, program_for_spec)


def graded(analyze: Callable[[Mapping[str, Any]], Any], assessor: Callable[..., TakeVerdict] = assess) -> Grade:
    """A run's ``grade`` with no conductor: ``analyze`` reads a take's record, and ``assessor`` judges that."""
    def grade(record: Mapping[str, Any], **level: Any) -> TakeVerdict:
        analysis = analyze(record)
        program = ExcitationProgram.from_dict(record["program"]) if record.get("program") else None
        return assessor(analysis, phase=program.phase if program else "verify", program=program,
                        spl=(record.get("capture_integrity") or {}).get("spl"), **level)
    return grade


async def run_twin(request: Any, *, grade: Grade, gate: PositionGate | None = None, signals: RunSignals | None = None,
                   **run: Any) -> RunManifest:
    """``run_plan`` that admits every take, at a gate that answers at once unless a test names its own."""
    return await run_plan(request, grade=grade, gate=gate or AnsweredGate(), signals=signals or RunSignals(),
                          admit=lambda _index, _attempt, _entry, ledger: ledger.admit(), **run)


def retained_take_writer(store, capture_session_id, run_async):
    from jasper.active_speaker.takes.store import BankedRecordStore
    from jasper.active_speaker.capture.wired_stimulus import CapturedRecordStore, place_wired_answer
    from jasper.audio_measurement.mic.wired_capture import WiredCaptureAnswer
    from pathlib import Path

    records = CapturedRecordStore(BankedRecordStore(evidence=store, capture_session_id=capture_session_id), None)
    def bank(result, metadata):
        answer = place_wired_answer(
            Path(store.bundle_dir), WiredCaptureAnswer(wav=result.wav), group=metadata.get("take_id", ""),
        ) if isinstance(getattr(result, "wav", None), bytes) else None
        return run_async(records.bank_answer(metadata, answer))
    return bank
