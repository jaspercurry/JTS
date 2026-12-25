# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""A whole tuning session, in memory, with every seam under the test's thumb.
See ADR-0228.
"""

from __future__ import annotations

from itertools import count
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from types import SimpleNamespace
from typing import Any, AsyncIterator, Mapping

from jasper.active_speaker.crossover_v2.door import IsolationHold
from jasper.active_speaker.crossover_v2.measure_spec import MeasureSpec
from jasper.active_speaker.crossover_v2.playback_transaction import (
    STAGE_RESTORE,
    PlaybackOutcome,
)
from jasper.active_speaker.crossover_v2.session import TuningSession
from jasper.active_speaker.crossover_v2.session_seams import EngineSeams
from jasper.active_speaker.plan_run import RunDoor
from jasper.active_speaker.session_volume_plan import SessionVolumeOpenResult, SessionVolumeRestoreResult
from jasper.audio_measurement.calibration import MicSensitivity

from tests.engine_declarations import (
    GRAPH_FINGERPRINT,
    SESSION_ID,
    SESSION_VOLUME_DB,
)

__all__ = [
    "FakeGraph",
    "FakePlay",
    "FakeRecords",
    "FakeSeams",
    "FakeVolume",
    "GraphInstallFailed",
    "PlayScript",
    "SeamFailure",
    "tuning_session",
    "twin_door",
]


class SeamFailure(RuntimeError):
    """What a twin seam raises when a test asks it to fail."""


class GraphInstallFailed(SeamFailure):
    """An install that failed, possibly after arming half a graph."""


#: One scripted playback answer: ``(stage_reached, incident)``. The stage is
#: the last stage COMPLETED, which is the engine's own rule — a transaction
#: that failed and then correctly restored reports the stage before the
#: failure, never ``restore``.
PlayScript = tuple[str, str]

_CLEAN: PlayScript = (STAGE_RESTORE, "")


@dataclass
class FakeGraph:
    """The session graph slot: scoped, installed per stimulus, restored."""

    fingerprint: str = GRAPH_FINGERPRINT
    installs: int = 0
    restores: int = 0
    install_raises: bool = False
    restore_raises: bool = False
    scopes: list = field(default_factory=list)

    def select_scope(self, scope: str, candidate_id: str = "", branch_channels=None, cleared_layers=(), side="") -> None:
        self.scopes.append((scope, candidate_id))

    async def install(self) -> str:
        self.installs += 1
        if self.install_raises:
            raise GraphInstallFailed("twin graph install failed")
        return self.fingerprint

    async def restore(self) -> None:
        self.restores += 1
        if self.restore_raises:
            raise SeamFailure("twin graph restore failed")


@dataclass
class FakeVolume:
    """The volume-claim slot: one claim, proven per stimulus, released once."""

    proven_db: float | None = SESSION_VOLUME_DB
    readings: list[float | None] = field(default_factory=list)
    acquired: list[float] = field(default_factory=list)
    proves: int = 0
    releases: int = 0
    acquire_raises: bool = False
    release_raises: bool = False

    async def acquire(self, level_db: float) -> None:
        self.acquired.append(level_db)
        if self.acquire_raises:
            raise SeamFailure("twin volume acquire failed")

    async def prove(self) -> float | None:
        index, self.proves = self.proves, self.proves + 1
        if index < len(self.readings):
            return self.readings[index]
        return self.proven_db

    async def release(self) -> None:
        self.releases += 1
        if self.release_raises:
            raise SeamFailure("twin volume release failed")

    @property
    def held(self) -> bool:
        """Is a claim outstanding — acquired more times than released?"""
        return len(self.acquired) > self.releases


def _mint(
    prefix: str, into: list[Mapping[str, Any]], item: Mapping[str, Any],
) -> str:
    """Store ``item`` and hand back its id — which IS its 1-based position."""
    into.append(dict(item))
    return f"{prefix}-{len(into)}"


@dataclass
class FakeRecords:
    """The record slot: an in-memory bank a test can read straight off.
    See ADR-0198.
    """

    banked: list[Mapping[str, Any]] = field(default_factory=list)
    bank_raises: bool = False

    async def bank(self, record: Mapping[str, Any]) -> str:
        if self.bank_raises:
            raise SeamFailure("twin record bank failed")
        return _mint("rec", self.banked, record)

    def by_position(self, position_deg: int | None) -> list[Mapping[str, Any]]:
        """Every banked record taken at one pose, in bank order."""
        return [r for r in self.banked if r.get("position_deg") == position_deg]

    def kinds(self) -> list[str]:
        """The ``kind`` of every banked record, in bank order."""
        return [str(r.get("kind", "")) for r in self.banked]


@dataclass
class FakePlay:
    """The play transaction: what happens when a stimulus is played."""

    default: PlayScript = _CLEAN
    by_kind: dict[str, PlayScript] = field(default_factory=dict)
    script: list[PlayScript] = field(default_factory=list)
    #: The capture every answer names, as a wired playback does; ``""`` names none.
    wav_path: str = ""
    calls: list[dict[str, Any]] = field(default_factory=list)

    async def run(
        self,
        *,
        spec: MeasureSpec,
        position_deg: int | None,
        prompt: str,
        level_db: float,
        stimulus_dbfs: float | None,
    ) -> PlaybackOutcome:
        index = len(self.calls)
        self.calls.append({
            "spec": spec,
            "kind": spec.kind,
            "position_deg": position_deg,
            "prompt": prompt,
            "level_db": level_db,
            "stimulus_dbfs": stimulus_dbfs,
        })
        if index < len(self.script):
            stage, incident = self.script[index]
        else:
            stage, incident = self.by_kind.get(spec.kind, self.default)
        return PlaybackOutcome(stage_reached=stage, incident=incident, wav_path=self.wav_path)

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

    def replace(self, **overrides: Any) -> "FakeSeams":
        """This bundle with some seams swapped, as a new bundle."""
        return replace(self, **overrides)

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


def twin_door(fakes: FakeSeams, *, session_id: str = SESSION_ID, **kwargs: Any) -> RunDoor:
    """A run's door over the twin: the real level window holds the twin's fader and graph."""
    def build(opened: Any, allocate_take_id: Any) -> TuningSession:
        return tuning_session(fakes, session_id=session_id, measurement_level_db=opened.measurement_volume_db,
                              allocate_take_id=allocate_take_id)[0]

    return RunDoor(_twin_hold(fakes), build, MicSensitivity(-12, 18, "1234"),
                   SimpleNamespace(model_key="minidsp_umik2"), 85.0, **kwargs)


def retained_take_writer(store, capture_session_id, run_async):
    from jasper.web.correction_crossover_v2_evidence import _record_store
    from jasper.active_speaker.crossover_v2.wired_stimulus import (
        CapturedRecordStore, WiredCaptureAnswer, place_wired_answer,
    )
    from pathlib import Path

    records = CapturedRecordStore(_record_store(store, capture_session_id), None)
    def bank(result, metadata):
        answer = place_wired_answer(
            Path(store.bundle_dir), WiredCaptureAnswer(wav=result.wav), group=metadata.get("take_id", ""),
        ) if isinstance(getattr(result, "wav", None), bytes) else None
        return run_async(records.bank_answer(metadata, answer))
    return bank
