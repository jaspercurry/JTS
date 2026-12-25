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
from jasper.active_speaker.crossover_v2.playback_transaction import PlaybackInterrupted, PlaybackOutcome
from jasper.audio_measurement.admission.playback import PlaybackObservation
from jasper.active_speaker.crossover_v2.session import (
    UNPROVEN_LEVEL,
    TuningSession,
)
from jasper.active_speaker.crossover_v2.session_seams import EngineSeams

from tests._log_events import event_field_maps
from tests.crossover_v2_banked_round import _DESIGN_AXIS_GEOMETRY


# --------------------------------------------------------------------------- #
# the smallest thing that satisfies the four seams
# --------------------------------------------------------------------------- #


@dataclass
class _Graph:
    fingerprint: str = "graph-abc"
    installs: int = 0
    scopes: list = field(default_factory=list)
    cleared_layers: list = field(default_factory=list)

    def select_scope(self, scope, candidate_id="", branch_channels=None, cleared_layers=(), side=""):
        self.scopes.append((scope, candidate_id))
        self.cleared_layers.append(tuple(cleared_layers))

    async def install(self) -> str:
        self.installs += 1
        if self.scopes and self.scopes[-1][0] != "drivers":
            return f"{self.fingerprint}-{'-'.join(self.scopes[-1])}"
        return self.fingerprint


@dataclass
class _Volume:
    proven_db: float | None = -20.0
    #: One reading per prove() call, consumed in order; falls back to
    #: ``proven_db`` once exhausted. A claim preempted mid-walk is a sequence.
    readings: list[float | None] = field(default_factory=list)

    async def prove(self) -> float | None:
        return self.readings.pop(0) if self.readings else self.proven_db


@dataclass
class _Records:
    banked: list[Mapping[str, Any]] = field(default_factory=list)

    async def bank(self, record: Mapping[str, Any]) -> str:
        self.banked.append(record)
        return f"rec-{len(self.banked)}"


@dataclass
class _Play:
    played: bool = True
    incident: str = ""
    #: Where this transaction put the bytes, minted before the write because
    #: nothing downstream can re-derive it.
    wav_path: str = ""
    #: One (played, incident) per call, consumed in order; falls back to the
    #: single defaults once exhausted. A mixed-outcome walk is a sequence.
    script: list[tuple[bool, str]] = field(default_factory=list)
    calls: list[dict[str, Any]] = field(default_factory=list)

    async def run(self, *, spec: MeasureSpec, level_db: float) -> PlaybackOutcome:
        index = len(self.calls)
        self.calls.append({"spec": spec, "level_db": level_db})
        played, incident = self.script[index] if index < len(self.script) else (self.played, self.incident)
        return PlaybackOutcome(played, incident=incident, wav_path=self.wav_path)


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
            "position_deg": 15,
        },
        {"kind": MEASURE_KIND_BASELINE, "position_deg": None},
        {"kind": MEASURE_KIND_BASELINE, "position_deg": 22.5},
        {"kind": MEASURE_KIND_BASELINE, "position_deg": True},
        # Only a branch take plays its branches alone, each at one level (ADR-0407).
        {"kind": MEASURE_KIND_BASELINE, "branch_levels_dbfs": (-30.0,)},
        {"kind": MEASURE_KIND_BASELINE, "graph_scope": "candidate_branches", "candidate_id": "fp",
         "branch_target_ids": ("woofer", "tweeter"), "branch_levels_dbfs": (-30.0,)},
        # A bass reserve is a finite boost, 0 dB or more (ADR-0359).
        {"kind": MEASURE_KIND_BASELINE, "bass_reserve_db": {"woofer": float("nan")}},
        {"kind": MEASURE_KIND_BASELINE, "bass_reserve_db": {"woofer": -1.0}},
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
    """A spec naming no position measures the design axis, and that is ``0`` there."""
    assert MeasureSpec(kind=MEASURE_KIND_BASELINE).position_deg == DESIGN_AXIS_DEG == _DESIGN_AXIS_GEOMETRY.degrees
    assert _DESIGN_AXIS_GEOMETRY.axis == POSITION_AXIS_HORIZONTAL


# --------------------------------------------------------------------------- #
# the graph each stimulus proves
# --------------------------------------------------------------------------- #


async def test_measure_proves_the_graph_before_every_stimulus():
    """MS-13/S6: the idempotent install IS the health check, per stimulus."""
    session, parts = _session()

    for _ in range(2):
        await session.measure(MeasureSpec(kind=MEASURE_KIND_CANDIDATE))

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
        MeasureSpec(kind=MEASURE_KIND_VERIFY, graph_scope="candidate", candidate_id="fp-a", position_deg=15, program_phase="verify"),
        MeasureSpec(kind=MEASURE_KIND_BASELINE),
    ]
    for spec in specs:
        await session.measure(spec)
    assert parts["graph"].scopes == [("candidate", "baseline"), ("candidate", "fp-a"), ("drivers", "")]
    # A take names its parent candidate and the layers its graph played cleared (ADR-0370).
    assert parts["graph"].cleared_layers == [("room_correction", "bass_extension"), (), ()]
    records = parts["records"].banked
    assert [record["cleared_layers"] for record in records] == [["room_correction", "bass_extension"], [], []]
    assert [record["graph_scope"] for record in records] == ["candidate", "candidate", "drivers"]
    assert [record.get("phase") for record in records] == ["timing", "verify", None]
    assert len({record["graph_fingerprint"] for record in records}) == 3
    assert all(record["measurement_status"] == "captured" for record in records)


# --------------------------------------------------------------------------- #
# the one verb
# --------------------------------------------------------------------------- #


async def test_a_takes_level_moves_the_stimulus_never_the_claim():
    """A take's level is a stimulus level, never a second claim on the fader (ruling S8)."""
    session, parts = _session()

    outcome = await session.measure(MeasureSpec(kind=MEASURE_KIND_BASELINE, level_dbfs=-12.0))

    assert outcome.complete
    assert [(call["spec"].level_dbfs, call["level_db"]) for call in parts["play"].calls] == [(-12.0, -20.0)]
    assert [(row["stimulus_dbfs"], row["level_db"]) for row in parts["records"].banked] == [(-12.0, -20.0)]


async def test_a_record_names_its_take_its_bearing_and_what_the_mover_was_told():
    """MS-17: one record shape, and the prompt rides it whichever mover
    satisfied the precondition."""
    session, parts = _session()
    session.allocate_take_id = lambda: "run_take_0007"

    await session.measure(MeasureSpec(
        kind=MEASURE_KIND_CANDIDATE, candidate_id="cand-7", position_deg=-22, prompt="step 22 degrees left"))

    [row] = parts["records"].banked
    assert {key: row[key] for key in ("run_id", "take_id", "kind", "candidate_id", "position_deg", "prompt")} == {
        "run_id": "s1", "take_id": "run_take_0007", "kind": MEASURE_KIND_CANDIDATE, "candidate_id": "cand-7",
        "position_deg": -22, "prompt": "step 22 degrees left"}


async def test_a_banked_record_names_the_capture_the_transaction_wrote():
    """Without this, an offline reader reads records that reach no audio."""
    minted = "captures/summed/s1_a01-9f2c.wav"
    session, parts = _session(play=_Play(wav_path=minted))

    await session.measure(MeasureSpec(kind=MEASURE_KIND_BASELINE))

    assert [row["wav_path"] for row in parts["records"].banked] == [minted]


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
    assert parts["records"].banked == []
    assert (outcome.record_id, outcome.incident, outcome.complete) == ("", UNPROVEN_LEVEL, False)


async def test_a_reading_inside_the_confirm_tolerance_is_proven_and_banked():
    """The record carries the reading, not the level declared: agreement is not exact equality."""
    nudged = _Volume(proven_db=-20.0 + (READBACK_TOLERANCE_DB / 2))
    session, parts = _session(volume=nudged)

    await session.measure(MeasureSpec(kind=MEASURE_KIND_BASELINE))

    assert parts["records"].banked[0]["level_db"] == nudged.proven_db


async def test_each_stimulus_banks_or_says_why_on_its_own(caplog):
    """A play that never played and a fader preempted between two takes each
    refuse their own bank and nothing after it (the 8.712 dB shape)."""
    caplog.set_level(logging.INFO, logger=TuningSession.__module__)
    session, parts = _session(
        play=_Play(script=[(True, ""), (False, "capture_timeout")]), volume=_Volume(readings=[-20.0, -20.0, None]))

    outcomes = [await session.measure(MeasureSpec(kind=MEASURE_KIND_BASELINE, position_deg=bearing))
                for bearing in (-22, 0, 7, 22)]

    assert [(o.record_id, o.incident, o.complete) for o in outcomes] == [
        ("rec-1", "", True), ("", "capture_timeout", False), ("", UNPROVEN_LEVEL, False), ("rec-2", "", True)]
    assert [row["position_deg"] for row in parts["records"].banked] == [-22, 22]
    assert [(event["position_deg"], event["path"], event["incident"])
            for event in event_field_maps(caplog, "active_speaker.stimulus_measured")] == [
        ("-22", "rec-1", "null"), ("0", "null", "capture_timeout"), ("7", "null", UNPROVEN_LEVEL), ("22", "rec-2", "null")]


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
        position_deg=None,
        vertical_deg=22,
    ))

    assert parts["play"].calls != []
    assert outcome.complete
    banked = records.banked[0]
    assert banked["position_axis"] == POSITION_AXIS_VERTICAL
    assert banked["vertical_deg"] == 22
    assert banked["position_deg"] is None


# --------------------------------------------------------------------------- #
# the words other modules own
# --------------------------------------------------------------------------- #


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
