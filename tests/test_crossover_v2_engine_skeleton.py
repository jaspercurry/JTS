# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The engine skeleton's externally observable behaviour.
See ADR-0228.
"""
from __future__ import annotations

import asyncio
import logging
import threading
from dataclasses import dataclass, field
from itertools import count
from types import SimpleNamespace
from typing import Any, Mapping

import pytest

from jasper.active_speaker.crossover_v2 import program_transaction as transaction
from jasper.active_speaker.crossover_v2 import measure_spec as spatial_measure_spec
from jasper.active_speaker import measurement_programs as spatial_measurement_programs
from jasper.audio_measurement.design_axis import DESIGN_AXIS_DEG
from jasper.active_speaker.crossover_v2.contracts import (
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
from jasper.active_speaker.crossover_v2.session import UNPROVEN_LEVEL, TuningSession
from jasper.active_speaker.crossover_v2.session_seams import EngineSeams
from jasper.active_speaker.crossover_v2.wired_stimulus import (
    CapturedRecordStore, WiredCaptureAnswer, WiredSplMonitor, WiredStimulusCapture,
)
from jasper.active_speaker.profile import DRIVER_ROLES_BY_WAY
from jasper.audio_measurement.admission.playback import PlaybackObservation
from jasper.camilla.volume_latch import READBACK_TOLERANCE_DB
from tests._log_events import event_field_maps
from tests.crossover_v2_banked_round import _DESIGN_AXIS_GEOMETRY


# --------------------------------------------------------------------------- #
# the smallest thing that satisfies the four seams
# --------------------------------------------------------------------------- #


@dataclass
class _Graph:
    fingerprint: str = "graph"
    selected: list = field(default_factory=list)

    def select_scope(self, scope, candidate_id="", branch_channels=None, cleared_layers=(), side=""):
        self.selected.append((scope, candidate_id, cleared_layers))

    async def install(self) -> str:
        """The idempotent install IS the health check, per stimulus."""
        return f"{self.fingerprint}-{len(self.selected)}"


@dataclass
class _Volume:
    #: One reading per prove() call, and then the declared level.
    readings: list[float | None] = field(default_factory=list)

    async def prove(self) -> float | None:
        return self.readings.pop(0) if self.readings else -20.0


@dataclass
class _Records:
    banked: list[Mapping[str, Any]] = field(default_factory=list)

    async def bank(self, record: Mapping[str, Any]) -> str:
        self.banked.append(record)
        return f"rec-{len(self.banked)}"


@dataclass
class _Play:
    wav_path: str = ""
    #: One (played, incident) per call, and then a play that worked.
    script: list[tuple[bool, str]] = field(default_factory=list)
    calls: list[tuple[MeasureSpec, float]] = field(default_factory=list)

    async def run(self, *, spec: MeasureSpec, level_db: float) -> PlaybackOutcome:
        self.calls.append((spec, level_db))
        played, incident = self.script.pop(0) if self.script else (True, "")
        return PlaybackOutcome(played, incident=incident, wav_path=self.wav_path)


def _session(**overrides: Any) -> tuple[TuningSession, dict[str, Any]]:
    parts: dict[str, Any] = {
        "graph": _Graph(), "volume": _Volume(), "records": _Records(), "play": _Play(), **overrides}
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
    geometry = spatial_measure_spec.PositionGeometry(
        axis=POSITION_AXIS_VERTICAL, degrees=None,
        mark_distance_m=spatial_measurement_programs.MARK_DISTANCE_M, vertical_deg=elevation,
    )

    assert geometry.vertical_deg == elevation
    assert geometry.degrees is None
    assert spatial_measure_spec.PositionGeometry(
        axis=POSITION_AXIS_HORIZONTAL, degrees=22,
        mark_distance_m=spatial_measurement_programs.MARK_DISTANCE_M,
    ).vertical_deg == 0


def test_the_words_and_numbers_that_other_modules_own():
    """The cheap copies here do not drift from their owners."""
    assert MEASURE_KINDS == (MEASURE_KIND_BASELINE, MEASURE_KIND_CANDIDATE, MEASURE_KIND_VERIFY)
    assert (DRIVER_ROLE_WOOFER, DRIVER_ROLE_TWEETER) == DRIVER_ROLES == DRIVER_ROLES_BY_WAY[2]
    # A spec that names no position measures the design axis.
    assert MeasureSpec(kind=MEASURE_KIND_BASELINE).position_deg == DESIGN_AXIS_DEG == _DESIGN_AXIS_GEOMETRY.degrees
    assert _DESIGN_AXIS_GEOMETRY.axis == POSITION_AXIS_HORIZONTAL
    # ``VolumeClaim.prove`` is specified against the tolerance of ``fader_matches``.
    assert READBACK_TOLERANCE_DB == 0.05


# --------------------------------------------------------------------------- #
# the one verb
# --------------------------------------------------------------------------- #

#: What a take banks when its spec says nothing else.
_RECORD = {
    "run_id": "s1", "take_id": "take_0000", "kind": MEASURE_KIND_BASELINE, "measurement_status": "captured",
    "graph_scope": "drivers", "baseline_record_id": "", "position_deg": 0, "position_axis": POSITION_AXIS_HORIZONTAL,
    "vertical_deg": 0, "prompt": "", "candidate_id": "", "targets": [], "cleared_layers": [],
    "graph_fingerprint": "graph-1", "level_db": -20.0, "stimulus_dbfs": None, "incident": "",
    "wav_path": "captures/s1_a01.wav"}


@pytest.mark.parametrize(("take", "parts", "banked"), [
    ({}, {}, {}),
    # No bytes on the disk is a fact about the capture, and no reason to bank nothing.
    ({}, {"play": _Play()}, {"wav_path": "", "measurement_status": "incomplete"}),
    # Its level moves the stimulus, and never the claim on the fader (ruling S8).
    ({"level_dbfs": -12.0}, {}, {"stimulus_dbfs": -12.0}),
    # The record has the reading, and not the level that was declared.
    ({}, {"volume": _Volume([-20.0 + READBACK_TOLERANCE_DB / 2])}, {"level_db": -20.0 + READBACK_TOLERANCE_DB / 2}),
    ({"kind": MEASURE_KIND_CANDIDATE, "candidate_id": "cand-7", "position_deg": -22, "prompt": "step 22 degrees left"}, {},
     {"kind": MEASURE_KIND_CANDIDATE, "candidate_id": "cand-7", "position_deg": -22, "prompt": "step 22 degrees left"}),
    # A pose that a person raised by hand.
    ({"position_axis": POSITION_AXIS_VERTICAL, "position_deg": None, "vertical_deg": 22}, {},
     {"position_axis": POSITION_AXIS_VERTICAL, "position_deg": None, "vertical_deg": 22}),
    # With the layers that its graph played cleared (ADR-0370).
    ({"graph_scope": "candidate", "candidate_id": "fp", "program_phase": "timing",
      "cleared_layers": ("room_correction", "bass_extension")}, {},
     {"graph_scope": "candidate", "candidate_id": "fp", "phase": "timing",
      "cleared_layers": ["room_correction", "bass_extension"]}),
], ids=["plain", "no-bytes", "stimulus-level", "reading", "candidate", "raised", "cleared-layers"])
async def test_a_take_is_played_at_the_claimed_level_and_banked_whole(take, parts, banked):
    spec = MeasureSpec(**{"kind": MEASURE_KIND_BASELINE, **take})
    session, seams = _session(**{"play": _Play(wav_path="captures/s1_a01.wav"), **parts})
    outcome = await session.measure(spec)
    assert (outcome.record_id, outcome.incident, outcome.complete) == ("rec-1", "", True)
    assert seams["play"].calls == [(spec, -20.0)]
    assert seams["graph"].selected == [(spec.graph_scope, spec.candidate_id, spec.cleared_layers)]
    [record] = seams["records"].banked
    assert {key: value for key, value in record.items() if key != "playback"} == {**_RECORD, **banked}


async def test_each_record_carries_the_graph_that_its_own_stimulus_proved():
    session, parts = _session()
    await session.measure(MeasureSpec(kind=MEASURE_KIND_CANDIDATE))
    parts["graph"].fingerprint = "reproven"
    await session.measure(MeasureSpec(kind=MEASURE_KIND_VERIFY))
    assert [(record["take_id"], record["graph_fingerprint"]) for record in parts["records"].banked] == [
        ("take_0000", "graph-1"), ("take_0001", "reproven-2")]


async def test_each_stimulus_banks_or_says_why_on_its_own(caplog):
    """A play that never played and a fader preempted between two takes each
    refuse their own bank and nothing after it (the 8.712 dB shape)."""
    caplog.set_level(logging.INFO, logger=TuningSession.__module__)
    session, parts = _session(
        play=_Play(script=[(True, ""), (False, "capture_timeout")]), volume=_Volume([-20.0, -20.0, None]))

    outcomes = [await session.measure(MeasureSpec(kind=MEASURE_KIND_BASELINE, position_deg=bearing))
                for bearing in (-22, 0, 7, 22)]

    assert [(o.record_id, o.incident, o.complete) for o in outcomes] == [
        ("rec-1", "", True), ("", "capture_timeout", False), ("", UNPROVEN_LEVEL, False), ("rec-2", "", True)]
    assert len(parts["play"].calls) == 4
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


@pytest.mark.parametrize("blocked", ["finish", "place", "enrich", "publish", "after_bank"])
async def test_cancel_settles_post_play_workers_and_counts_the_record(tmp_path, monkeypatch, blocked):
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
