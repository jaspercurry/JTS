# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The engine skeleton's externally observable behaviour.
See ADR-0228.
"""
from __future__ import annotations

import asyncio
import logging
from itertools import count
from dataclasses import dataclass, field
from typing import Any, Mapping

import pytest

from jasper.camilla.volume_latch import READBACK_TOLERANCE_DB

from jasper.active_speaker.crossover_v2 import spatial
from jasper.active_speaker.crossover_v2.contracts import (
    DESIGN_AXIS_DEG,
    DRIVER_ROLE_TWEETER,
    DRIVER_ROLE_WOOFER,
    DRIVER_ROLES,
    MEASURE_KIND_BASELINE,
    MEASURE_KIND_CANDIDATE,
    MEASURE_KIND_VERIFY,
    MEASURE_KINDS,
    POSITION_AXIS_HORIZONTAL,
    POSITION_AXIS_VERTICAL,
)
from jasper.active_speaker.crossover_v2.measure_spec import MeasureSpec
from jasper.active_speaker.crossover_v2.playback_transaction import (
    PLAYBACK_STAGES,
    STAGE_ADMIT,
    STAGE_PLAY,
    STAGE_RESTORE,
    PlaybackInterrupted,
    PlaybackOutcome,
)
from jasper.audio_measurement.admission.playback import PlaybackObservation
from jasper.active_speaker.crossover_v2.session import (
    UNPROVEN_LEVEL,
    MeasureOutcome,
    TuningSession,
)
from jasper.active_speaker.crossover_v2.session_seams import EngineSeams

from tests._async_wait import wait_signalled
from tests._log_events import event_field_maps
from tests.crossover_v2_banked_round import _DESIGN_AXIS_GEOMETRY


# --------------------------------------------------------------------------- #
# the smallest thing that satisfies the five seams
#
# Not the wave-1 twin, which is permanent infrastructure with 21 importers to
# serve. This is a local double so these pins do not wait on it.
# --------------------------------------------------------------------------- #


@dataclass
class _Graph:
    fingerprint: str = "graph-abc"
    installs: int = 0
    restores: int = 0
    install_raises: bool = False
    restore_raises: bool = False
    scopes: list = field(default_factory=list)
    cleared_layers: list = field(default_factory=list)

    def select_scope(self, scope, candidate_id="", branch_channels=None, cleared_layers=(), side=""):
        self.scopes.append((scope, candidate_id))
        self.cleared_layers.append(tuple(cleared_layers))

    async def install(self) -> str:
        self.installs += 1
        if self.install_raises:
            raise RuntimeError("install blew up after arming half a graph")
        if self.scopes and self.scopes[-1][0] != "drivers":
            return f"{self.fingerprint}-{'-'.join(self.scopes[-1])}"
        return self.fingerprint

    async def restore(self) -> None:
        self.restores += 1
        if self.restore_raises:
            raise RuntimeError("restore blew up")


@dataclass
class _Volume:
    proven_db: float | None = -20.0
    #: One reading per prove() call, consumed in order; falls back to
    #: ``proven_db`` once exhausted. A claim preempted mid-walk is a sequence.
    readings: list[float | None] = field(default_factory=list)
    acquired: list[float] = field(default_factory=list)
    proves: int = 0
    releases: int = 0
    acquire_raises: bool = False
    release_raises: bool = False

    async def acquire(self, level_db: float) -> None:
        self.acquired.append(level_db)
        if self.acquire_raises:
            raise RuntimeError("the household is holding it")

    async def prove(self) -> float | None:
        index, self.proves = self.proves, self.proves + 1
        if index < len(self.readings):
            return self.readings[index]
        return self.proven_db

    async def release(self) -> None:
        self.releases += 1
        if self.release_raises:
            raise RuntimeError("release blew up")


@dataclass
class _Records:
    banked: list[Mapping[str, Any]] = field(default_factory=list)

    async def bank(self, record: Mapping[str, Any]) -> str:
        self.banked.append(record)
        return f"rec-{len(self.banked)}"


@dataclass
class _Play:
    stage: str = STAGE_RESTORE
    incident: str = ""
    #: Where this transaction put the bytes, minted before the write because
    #: nothing downstream can re-derive it.
    wav_path: str = ""
    #: One (stage, incident) per call, consumed in order; falls back to the
    #: single defaults once exhausted. A mixed-outcome walk is a sequence.
    script: list[tuple[str, str]] = field(default_factory=list)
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
            "spec": spec, "position_deg": position_deg, "prompt": prompt,
            "level_db": level_db, "stimulus_dbfs": stimulus_dbfs,
        })
        stage, incident = (
            self.script[index] if index < len(self.script)
            else (self.stage, self.incident)
        )
        return PlaybackOutcome(
            stage_reached=stage, incident=incident, wav_path=self.wav_path,
        )


def _session(**overrides: Any) -> tuple[TuningSession, dict[str, Any]]:
    parts: dict[str, Any] = {
        "graph": _Graph(),
        "volume": _Volume(),
        "records": _Records(),
        "play": _Play(),
    }
    parts.update(overrides)
    session = TuningSession(
        allocate_take_id=lambda ordinal=count(): f"take_{next(ordinal):04d}",
        session_id="s1",
        seams=EngineSeams(**parts),
        measurement_level_db=-20.0,
    )
    return session, parts


# --------------------------------------------------------------------------- #
# ruling S12 — the surface is complete
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "kwargs",
    [
        {"kind": "measure"},
        {"kind": MEASURE_KIND_BASELINE, "graph_scope": "household"},
        {"kind": MEASURE_KIND_BASELINE, "graph_scope": "candidate"},
        {"kind": MEASURE_KIND_BASELINE, "program_phase": "done"},
        {"kind": MEASURE_KIND_BASELINE, "position_axis": "diagonal"},
        {"kind": MEASURE_KIND_BASELINE, "vertical_deg": 7.5},
        {"kind": MEASURE_KIND_BASELINE, "vertical_deg": True},
        # A vertical walk commands no horizontal bearing, so it states none —
        # the invariant every pooled bearing set downstream relies on.
        {
            "kind": MEASURE_KIND_BASELINE,
            "position_axis": POSITION_AXIS_VERTICAL,
            "positions": (15,),
        },
        {"kind": MEASURE_KIND_BASELINE, "positions": (22.5,)},
        {"kind": MEASURE_KIND_BASELINE, "positions": (True,)},
        # Only a branch take plays its branches alone, each at one level (ADR-0407).
        {"kind": MEASURE_KIND_BASELINE, "branch_levels_dbfs": (-30.0,)},
        {"kind": MEASURE_KIND_BASELINE, "graph_scope": "candidate_branches", "candidate_id": "fp",
         "branch_target_ids": ("woofer", "tweeter"), "branch_levels_dbfs": (-30.0,)},
        # A bass reserve is a finite boost, 0 dB or more (ADR-0359).
        {"kind": MEASURE_KIND_BASELINE, "bass_reserve_db": {"woofer": float("nan")}},
        {"kind": MEASURE_KIND_BASELINE, "bass_reserve_db": {"woofer": -1.0}},
        {"kind": MEASURE_KIND_BASELINE, "positions": (0, 22), "pose_prompts": ("a",)},
        # Only a candidate graph has layers to clear (ADR-0370).
        {"kind": MEASURE_KIND_BASELINE, "cleared_layers": ("room_correction",)},
        {"kind": MEASURE_KIND_BASELINE, "graph_scope": "candidate", "candidate_id": "fp", "cleared_layers": ("",)},
        {"kind": MEASURE_KIND_BASELINE, "graph_scope": "candidate", "candidate_id": "fp", "cleared_layers": ("room",)},
    ],
)
def test_a_spec_outside_the_vocabulary_is_refused_at_construction(kwargs: dict):
    """An out-of-vocabulary parameter fails at its own door."""
    with pytest.raises(ValueError):
        MeasureSpec(**kwargs)


@pytest.mark.parametrize("elevation", [0, 7, -22])
def test_a_manually_raised_pose_is_accepted_and_carries_its_elevation(elevation):
    """The rig cannot swing in elevation; a person can, and the frame records it."""
    geometry = spatial.PositionGeometry(
        axis=POSITION_AXIS_VERTICAL, degrees=None,
        mark_distance_m=spatial.MARK_DISTANCE_M, vertical_deg=elevation,
    )

    assert geometry.vertical_deg == elevation
    assert geometry.degrees is None
    assert spatial.PositionGeometry(
        axis=POSITION_AXIS_HORIZONTAL, degrees=22,
        mark_distance_m=spatial.MARK_DISTANCE_M,
    ).vertical_deg == 0


def test_the_measure_kinds_are_the_index_columns_and_no_more():
    """Wave 4j's ``kind`` column, and ruling S1's "measuring is measuring"."""
    assert MEASURE_KINDS == (
        MEASURE_KIND_BASELINE, MEASURE_KIND_CANDIDATE, MEASURE_KIND_VERIFY,
    )


# --------------------------------------------------------------------------- #
# the cheap vocabulary copy must not drift off the modules that own the words
# --------------------------------------------------------------------------- #


def test_the_design_axis_is_spelled_the_way_the_take_fixture_spells_it():
    """``()`` means the design axis, and the design axis is ``0`` there."""
    assert DESIGN_AXIS_DEG == _DESIGN_AXIS_GEOMETRY.degrees
    assert _DESIGN_AXIS_GEOMETRY.axis == POSITION_AXIS_HORIZONTAL


# --------------------------------------------------------------------------- #
# the graph each stimulus proves
# --------------------------------------------------------------------------- #


async def test_measure_proves_the_graph_before_every_stimulus():
    """MS-13/S6: the idempotent install IS the health check, per stimulus."""
    session, parts = _session()

    await session.measure(MeasureSpec(
        kind=MEASURE_KIND_CANDIDATE, positions=(0, 15),
    ))

    assert parts["graph"].installs == 2


async def test_the_record_carries_the_fingerprint_its_own_stimulus_proved():
    """Provenance follows the prove, not the window's open."""
    session, parts = _session()

    await session.measure(MeasureSpec(kind=MEASURE_KIND_CANDIDATE))
    parts["graph"].fingerprint = "graph-reproven"
    await session.measure(MeasureSpec(kind=MEASURE_KIND_CANDIDATE))

    assert [record["graph_fingerprint"] for record in parts["records"].banked] == ["graph-abc", "graph-reproven"]


async def test_each_take_selects_and_records_its_graph_scope_and_phase():
    session, parts = _session(play=_Play(wav_path="summed/take.wav"))
    specs = [
        MeasureSpec(kind=MEASURE_KIND_BASELINE, graph_scope="candidate", candidate_id="baseline", program_phase="timing",
                    cleared_layers=("room_correction", "bass_extension")),
        MeasureSpec(kind=MEASURE_KIND_VERIFY, graph_scope="candidate", candidate_id="fp-a", positions=(0, 15), program_phase="verify"),
        MeasureSpec(kind=MEASURE_KIND_BASELINE),
    ]
    for spec in specs:
        await session.measure(spec)
    assert parts["graph"].scopes == [("candidate", "baseline"), ("candidate", "fp-a"), ("candidate", "fp-a"), ("drivers", "")]
    # A take names its parent candidate and the layers its graph played cleared (ADR-0370).
    assert parts["graph"].cleared_layers == [("room_correction", "bass_extension"), (), (), ()]
    records = parts["records"].banked
    assert [record["cleared_layers"] for record in records] == [["room_correction", "bass_extension"], [], [], []]
    assert [record["graph_scope"] for record in records] == ["candidate", "candidate", "candidate", "drivers"]
    assert [record.get("phase") for record in records] == ["timing", "verify", "verify", None]
    assert len({record["graph_fingerprint"] for record in records}) == 3
    assert all(record["measurement_status"] == "captured" for record in records)


async def test_a_cancel_mid_walk_still_accounts_for_what_already_banked():
    """Every stimulus is a cancel point, so the accounting cannot wait for the
    walk to end.
    """
    events: list[str] = []
    play = _PausingPlay(events=events, pause_before=2)
    session, parts = _session(play=play)

    walking = asyncio.ensure_future(session.measure(MeasureSpec(
        kind=MEASURE_KIND_BASELINE, positions=(0, 22),
    )))
    await wait_signalled(play.reached, "the second stimulus", producer=walking)
    walking.cancel()

    with pytest.raises(asyncio.CancelledError):
        await walking

    assert len(parts["records"].banked) == 1, "the first stimulus banked before the cancel"


#: Loop turns a parked play stays in flight for, so a cancel lands inside it.
#: Turns rather than seconds: no wall clock, so a starved runner cannot flip it.
_PARKED_TURNS = 50


@dataclass
class _PausingPlay(_Play):
    """A walk that parks inside one stimulus so a cancel can land mid-loop."""

    events: list[str] = field(default_factory=list)
    reached: asyncio.Event = field(default_factory=asyncio.Event)
    pause_before: int = 2

    async def run(self, **kwargs: Any) -> PlaybackOutcome:
        if len(self.calls) + 1 == self.pause_before:
            self.reached.set()
            for _ in range(_PARKED_TURNS):
                await asyncio.sleep(0)
        return await super().run(**kwargs)


# --------------------------------------------------------------------------- #
# the four verbs
# --------------------------------------------------------------------------- #


async def test_one_measure_reports_one_entry_per_position_it_names():
    session, parts = _session()

    outcome = await session.measure(MeasureSpec(
        kind=MEASURE_KIND_CANDIDATE, positions=(-22, 0, 22),
        candidate_id="cand-7",
    ))

    assert [s.position_deg for s in outcome.stimuli] == [-22, 0, 22]
    assert outcome.record_ids == ("rec-1", "rec-2", "rec-3")
    assert [call["position_deg"] for call in parts["play"].calls] == [-22, 0, 22]
    assert {row["kind"] for row in parts["records"].banked} == {
        MEASURE_KIND_CANDIDATE
    }
    assert {row["candidate_id"] for row in parts["records"].banked} == {"cand-7"}
    assert {row["graph_fingerprint"] for row in parts["records"].banked} == {
        "graph-abc"
    }


async def test_a_takes_level_moves_the_stimulus_never_the_claim():
    """The unit is one position, and a take's level is a stimulus level —
    never a second claim on the fader (ruling S8)."""
    session, parts = _session()

    outcome = await session.measure(MeasureSpec(kind=MEASURE_KIND_BASELINE, positions=(0, 22), level_dbfs=-12.0))

    assert [(s.position_deg, s.stimulus_dbfs) for s in outcome.stimuli] == [(0, -12.0), (22, -12.0)]
    assert len(outcome.record_ids) == 2
    assert parts["volume"].acquired == [], "a take moved the fader the window holds"
    assert {call["level_db"] for call in parts["play"].calls} == {-20.0}
    assert [row["stimulus_dbfs"] for row in parts["records"].banked] == [-12.0, -12.0]


async def test_a_spec_naming_no_position_measures_the_design_axis():
    """``()`` and ``(0,)`` are one pose, spelled the way ``spatial`` spells it."""
    empty, empty_parts = _session()
    await empty.measure(MeasureSpec(kind=MEASURE_KIND_BASELINE))

    explicit, explicit_parts = _session()
    await explicit.measure(MeasureSpec(
        kind=MEASURE_KIND_BASELINE, positions=(DESIGN_AXIS_DEG,),
    ))

    assert empty_parts["records"].banked == explicit_parts["records"].banked
    assert empty_parts["records"].banked[0]["position_deg"] == DESIGN_AXIS_DEG


async def test_the_pose_prompt_reaches_both_the_transaction_and_the_record():
    """MS-17: one record shape, and the prompt rides it whichever mover
    satisfied the precondition."""
    session, parts = _session()

    await session.measure(MeasureSpec(
        kind=MEASURE_KIND_BASELINE, positions=(0, 22),
        pose_prompts=("stand at the mark", "step 22 degrees left"),
    ))

    assert [call["prompt"] for call in parts["play"].calls] == [
        "stand at the mark", "step 22 degrees left",
    ]
    assert [row["prompt"] for row in parts["records"].banked] == [
        "stand at the mark", "step 22 degrees left",
    ]


async def test_a_banked_record_names_the_capture_the_transaction_wrote():
    """Without this, an offline reader reads records that reach no audio."""
    minted = "captures/summed/s1_a01-9f2c.wav"
    session, parts = _session(play=_Play(wav_path=minted))

    await session.measure(MeasureSpec(kind=MEASURE_KIND_BASELINE))

    assert [row["wav_path"] for row in parts["records"].banked] == [minted]


@pytest.mark.parametrize("calls", [1, 2])
async def test_session_banks_the_injected_take_ids(calls):
    session, parts = _session()
    names = [f"run_take_{i:04d}" for i in range(calls * 2)]
    session.allocate_take_id = iter(names).__next__
    for _ in range(calls):
        await session.measure(MeasureSpec(kind=MEASURE_KIND_BASELINE, positions=(0, 22), level_dbfs=-12.0))
    assert [row["take_id"] for row in parts["records"].banked] == names


async def test_a_capture_that_placed_no_bytes_banks_an_empty_pointer():
    """``""`` is a fact about the capture, never a refusal to bank it."""
    session, parts = _session()

    await session.measure(MeasureSpec(kind=MEASURE_KIND_BASELINE))

    assert parts["records"].banked[0]["wav_path"] == ""
    assert parts["records"].banked[0]["measurement_status"] == "incomplete"


async def test_an_unproven_level_refuses_to_bank_but_never_to_play():
    """MS-14 in the shape ruling S10 preserves."""
    session, parts = _session(volume=_Volume(proven_db=None))

    outcome = await session.measure(MeasureSpec(kind=MEASURE_KIND_BASELINE))

    assert parts["play"].calls, "the stimulus must still have played"
    assert outcome.record_ids == ()
    assert parts["records"].banked == []
    assert outcome.stimuli[0].incident == UNPROVEN_LEVEL
    assert outcome.stimuli[0].level_db is None


async def test_the_level_is_proven_per_stimulus_not_once_per_spec():
    """A claim can be preempted between two positions of one walk. A single
    proof taken before the walk would stamp an unverified level into every
    record after it — the 8.712 dB shape."""
    volume = _Volume(readings=[-20.0, None, -20.0])
    session, parts = _session(volume=volume)

    outcome = await session.measure(MeasureSpec(
        kind=MEASURE_KIND_BASELINE, positions=(-22, 0, 22),
    ))

    assert volume.proves == 3
    assert [s.record_id for s in outcome.stimuli] == ["rec-1", "", "rec-2"]
    assert outcome.stimuli[1].incident == UNPROVEN_LEVEL
    assert [row["position_deg"] for row in parts["records"].banked] == [-22, 22]
    # The unproven rung refused ITS bank and nothing else: the walk went on.
    assert len(parts["play"].calls) == 3


async def test_a_reading_inside_the_confirm_tolerance_is_proven_and_banked():
    """The record carries the reading, not the level declared: agreement is not exact equality."""
    nudged = _Volume(proven_db=-20.0 + (READBACK_TOLERANCE_DB / 2))
    session, parts = _session(volume=nudged)

    outcome = await session.measure(MeasureSpec(kind=MEASURE_KIND_BASELINE))

    assert len(outcome.record_ids) == 1
    assert parts["records"].banked[0]["level_db"] == nudged.proven_db


async def test_a_transaction_that_never_reached_play_banks_nothing():
    session, parts = _session(
        play=_Play(stage=STAGE_ADMIT, incident="capture_timeout")
    )

    outcome = await session.measure(MeasureSpec(kind=MEASURE_KIND_BASELINE))

    assert outcome.record_ids == ()
    assert parts["records"].banked == []
    assert outcome.stimuli[0].incident == "capture_timeout"


async def test_a_mixed_walk_banks_what_played_and_says_why_for_the_rest(caplog):
    """The continue-not-break rule: one failed position must not end the walk,
    and every entry says what became of its own stimulus."""
    caplog.set_level(logging.INFO, logger=TuningSession.__module__)
    session, parts = _session(play=_Play(script=[
        (STAGE_RESTORE, ""),
        (STAGE_ADMIT, "capture_timeout"),
        (STAGE_RESTORE, ""),
    ]))

    outcome = await session.measure(MeasureSpec(
        kind=MEASURE_KIND_BASELINE, positions=(-22, 0, 22),
    ))

    assert len(outcome.stimuli) == 3, "the walk continued past the failure"
    assert [s.record_id for s in outcome.stimuli] == ["rec-1", "", "rec-2"]
    assert [s.incident for s in outcome.stimuli] == ["", "capture_timeout", ""]
    assert [s.banked for s in outcome.stimuli] == [True, False, True]
    assert [row["position_deg"] for row in parts["records"].banked] == [-22, 22]
    assert [(event["position_deg"], event["path"], event["incident"])
            for event in event_field_maps(caplog, "active_speaker.stimulus_measured")] == [
        ("-22", "rec-1", "null"), ("0", "null", "capture_timeout"), ("22", "rec-2", "null")]


@dataclass
class _StoppedPlay(_Play):
    """A stop that lands after the stimulus played: the audio is on disk."""

    async def run(self, **kwargs: Any) -> PlaybackOutcome:
        await super().run(**kwargs)
        raise PlaybackInterrupted(PlaybackObservation(emission="completed"), wav_path="c/x.wav")


@dataclass
class _FailingRecords(_Records):
    async def bank(self, record: Mapping[str, Any]) -> str:
        raise OSError("disk full")


@pytest.mark.parametrize("records, path", [(_Records(), "rec-1"), (_FailingRecords(), "null")])
async def test_a_stop_after_play_banks_what_played_and_still_stops(caplog, records, path):
    """The stop outranks a failed bank; either way the stimulus is on the record."""
    caplog.set_level(logging.INFO, logger=TuningSession.__module__)
    session, _ = _session(play=_StoppedPlay(), records=records)

    with pytest.raises(PlaybackInterrupted) as stopped:
        await session.measure(MeasureSpec(kind=MEASURE_KIND_BASELINE))

    assert isinstance(stopped.value.__context__, OSError) == (path == "null")
    (event,) = event_field_maps(caplog, "active_speaker.stimulus_measured")
    assert (event["path"], event["interrupted"], event["error"]) == (path, "true", "null")


async def test_a_vertical_spec_plays_banks_and_labels_the_take_it_took():
    """A hand-raised pose is measured and recorded."""
    records = _Records()
    session, parts = _session(records=records)

    outcome = await session.measure(MeasureSpec(
        kind=MEASURE_KIND_BASELINE,
        position_axis=POSITION_AXIS_VERTICAL,
        vertical_deg=22,
    ))

    assert parts["play"].calls != []
    assert len(outcome.record_ids) == 1
    banked = records.banked[0]
    assert banked["position_axis"] == POSITION_AXIS_VERTICAL
    assert banked["vertical_deg"] == 22
    assert banked["position_deg"] is None


async def test_the_outcome_carries_the_spec_it_answers():
    """A caller holding one outcome can say which parameters produced it —
    which is what makes a bank of them comparable."""
    spec = MeasureSpec(kind=MEASURE_KIND_CANDIDATE, candidate_id="cand-7")
    session, _ = _session()

    outcome = await session.measure(spec)

    assert isinstance(outcome, MeasureOutcome)
    assert outcome.spec is spec


# --------------------------------------------------------------------------- #
# the play transaction's own vocabulary
# --------------------------------------------------------------------------- #


def test_the_play_stages_are_the_five_the_ruling_names_in_order():
    assert PLAYBACK_STAGES == ("ready", "admit", "lock", "play", "restore")


@pytest.mark.parametrize(
    "stage, played",
    [("ready", False), ("admit", False), ("lock", False),
     ("play", True), ("restore", True)],
)
def test_a_transaction_played_only_once_it_completed_the_play_stage(
    stage: str, played: bool,
):
    """``stage_reached`` is the last stage COMPLETED, so a transaction that
    failed and then correctly restored reports the stage before the failure —
    never ``restore``, which would make ``played`` vacuously true."""
    assert PlaybackOutcome(stage_reached=stage).played is played


def test_an_outcome_naming_a_stage_that_does_not_exist_is_refused():
    with pytest.raises(ValueError):
        PlaybackOutcome(stage_reached="playing")


@pytest.mark.parametrize(
    "incident",
    ["capture timed out", "CaptureTimeout", "the fader could not be proven", "9lives"],
)
def test_an_incident_that_is_a_sentence_rather_than_a_code_is_refused(
    incident: str,
):
    """The household's copy is ``refusal_copy``'s job; a transaction minting
    its own would be the second vocabulary this refactor exists to remove."""
    with pytest.raises(ValueError):
        PlaybackOutcome(stage_reached=STAGE_PLAY, incident=incident)


def test_a_reason_code_shaped_incident_is_accepted():
    assert PlaybackOutcome(
        stage_reached=STAGE_ADMIT, incident="capture_timeout",
    ).incident == "capture_timeout"
    assert PlaybackOutcome(stage_reached=STAGE_RESTORE).incident == ""


def test_the_sessions_own_incident_code_is_reason_code_shaped():
    """``UNPROVEN_LEVEL`` travels the same field as a transaction's incident,
    so it obeys the same shape."""
    assert PlaybackOutcome(
        stage_reached=STAGE_PLAY, incident=UNPROVEN_LEVEL,
    ).incident == UNPROVEN_LEVEL


def test_the_confirm_tolerance_prove_is_specified_against_is_the_repos_one():
    """``VolumeClaim.prove``'s contract names ``fader_matches``'s tolerance —
    the confirm tolerance wave 5 collapses the other writers onto."""
    assert READBACK_TOLERANCE_DB == 0.05


def test_the_driver_role_words_are_the_presets_own():
    """The cheap copy, pinned to the module that owns the roles."""
    from jasper.active_speaker.profile import DRIVER_ROLES_BY_WAY

    assert DRIVER_ROLES == DRIVER_ROLES_BY_WAY[2]
    assert (DRIVER_ROLE_WOOFER, DRIVER_ROLE_TWEETER) == DRIVER_ROLES


@pytest.mark.parametrize("blocked", ["finish", "place", "enrich", "publish", "after_bank"])
async def test_cancel_settles_post_play_workers_and_counts_the_record(tmp_path, monkeypatch, blocked):
    import threading
    from types import SimpleNamespace
    from jasper.active_speaker.crossover_v2 import program_transaction as transaction
    from jasper.active_speaker.crossover_v2.wired_stimulus import (
        CapturedRecordStore, WiredCaptureAnswer, WiredSplMonitor, WiredStimulusCapture,
    )

    reached, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    finished = []

    def work(stage):
        if stage == blocked:
            loop.call_soon_threadsafe(reached.set)
            assert release.wait(5)
        finished.append(stage)

    class Recorder:
        failure = None

        def start(self):
            pass

        def finish(self, **kwargs):
            work("finish")

        def abort(self):
            raise AssertionError("completed playback was aborted")

    def place(*args):
        work("place")
        return WiredCaptureAnswer(wav=b"capture", wav_path="capture.wav")

    class Records(_Records):
        async def bank(self, record):
            await asyncio.to_thread(work, "publish")
            return await super().bank(record)

    async def play(*args, **kwargs):
        return SimpleNamespace(playback=SimpleNamespace(cleanup_state="not_needed", returncode=0))

    monkeypatch.setattr(transaction, "play_program", play)
    monkeypatch.setattr(WiredStimulusCapture, "_mint_and_place", place)
    capture = WiredStimulusCapture(None, tmp_path, WiredSplMonitor(None, 85, 0), recorder_factory=lambda *_: Recorder())
    records = CapturedRecordStore(
        Records(), capture, enrich=lambda *_: work("enrich") or {},
        after_bank=lambda *_: work("after_bank"),
    )
    program = SimpleNamespace(sample_rate_hz=48000, total_samples=48000, phase="measure")
    playing = transaction.ProgramPlaybackTransaction(
        compose=lambda **_: transaction.ProgramForStimulus(program, {}),
        session_volume_plan=None, capture=capture,
    )
    session, _ = _session(play=playing, records=records)
    task = asyncio.create_task(session.measure(MeasureSpec(kind=MEASURE_KIND_BASELINE)))
    try:
        await asyncio.wait_for(reached.wait(), 2)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert finished == ["finish", "place", "enrich", "publish", "after_bank"]
    assert len(records.inner.banked) == 1
    assert records.inner.banked[0]["wav_path"] == "capture.wav"
    assert capture.take_answer() is None
