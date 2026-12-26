# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import asyncio
from contextlib import closing
import json
import os
import sqlite3
import threading
import wave
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from tests._log_events import event_fields

from jasper.platform import atomic_io
from jasper.voice import wake_events
from jasper.voice.wake_events import (
    ROLLED_OFF_SENTINEL,
    SAMPLE_RATE_HZ,
    WakeEventStore,
    make_event_id,
)

from tests._async_wait import wait_signalled
from tests._wake_events import read_event

@pytest.fixture
def store(tmp_path: Path) -> WakeEventStore:
    s = WakeEventStore(tmp_path)
    s.open()
    yield s
    s.close()


def _pcm(seconds: float = 1.0) -> bytes:
    """``seconds`` of silence: int16, 16 kHz, mono."""
    return b"\x00\x00" * int(seconds * SAMPLE_RATE_HZ)


async def _begin(store: WakeEventStore, event_id: str = "evt", **fields) -> None:
    await store.begin_event(**{
        "event_id": event_id, "trigger_kind": "fire_aec_on", "peak_score_aec_on": 0.9,
        "threshold": 0.5, "wake_model": "jarvis_v2.onnx", **fields})


_BEGUN = {
    "event_id": "evt", "trigger_kind": "fire_aec_on", "peak_score_aec_on": 0.9, "peak_offset_ms_on": 0,
    "threshold": 0.5, "wake_model": "jarvis_v2.onnx", "outcome": "in_progress", "music_active": 0,
}


async def _written(store: WakeEventStore, event_id: str = "evt") -> dict:
    """The columns a row holds, without its own clock."""
    row = await read_event(store, event_id)
    assert row.pop("ts_utc") is not None
    return {column: value for column, value in row.items() if value is not None}


def test_event_ids_sort_in_time_order():
    """So a listing of the wake-events folder is chronological."""
    now = datetime(2026, 5, 22, 14, 30, 11, tzinfo=timezone.utc)
    ids = [make_event_id(now + timedelta(**step)) for step in ({}, {"microseconds": 20}, {"seconds": 1})]
    assert ids == sorted(ids)


def test_a_store_makes_its_folder_and_indexes_and_opens_once(tmp_path: Path):
    s = WakeEventStore(tmp_path / "wake-events")
    with pytest.raises(RuntimeError):
        s._require_open()
    s.open()
    worker = s._worker
    s.open()
    assert s._worker is worker
    s._require_open()
    s.close()
    with closing(sqlite3.connect(tmp_path / "wake-events" / "wake-events.sqlite3")) as conn:
        names = {name for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE name LIKE '%wake_events%'")}
    assert names >= {"wake_events", *(f"idx_wake_events_{name}" for name in ("ts", "outcome", "trigger", "label"))}


@pytest.mark.parametrize(("given", "written"), [
    ({}, {}),
    ({"mic_muted": True, "bridge_config": {}}, {"mic_muted": 1}),
    ({
        "trigger_kind": "fire_manual", "peak_score_aec_on": 0.85, "music_active": True, "music_volume_db": -12.0,
        "condition_class": "music", "voice_provider": "openai", "mic_muted": False, "mic_rms_dbfs_on": -18.5,
        "fired_legs": "on", "bridge_config": {"ns": "low", "agc1": True},
    }, {
        "trigger_kind": "fire_manual", "peak_score_aec_on": 0.85, "music_active": 1, "music_volume_db": -12.0,
        "condition_class": "music", "voice_provider": "openai", "mic_muted": 0, "mic_rms_dbfs_on": -18.5,
        "fired_legs": "on", "bridge_config_json": '{"agc1": true, "ns": "low"}',
    }),
], ids=["least", "muted", "full"])
async def test_a_new_row_is_in_progress_with_what_the_wake_loop_gave(store: WakeEventStore, given, written):
    await _begin(store, **given)
    assert await _written(store) == {**_BEGUN, **written}


@pytest.mark.parametrize("stage", [
    "late_cancel", "peer_lost", "gate_blocked", "turn_opened", "speech_detected",
    "response_started", "tool_called", "tool_completed", "turn_complete",
])
async def test_a_stage_sets_its_own_column(store: WakeEventStore, stage):
    await _begin(store)
    await store.update_stage("evt", stage)
    written = await _written(store)
    assert written.pop(f"ts_{stage}")
    assert written == _BEGUN


async def test_a_turn_keeps_its_first_tool(store: WakeEventStore):
    await _begin(store)
    for second, (stage, tool) in enumerate([
        ("tool_called", "get_weather"), ("tool_called", "get_current_time"),
        ("tool_completed", "get_current_time"), ("tool_completed", "get_weather"),
    ]):
        await store.update_stage("evt", stage, f"2026-07-27T12:00:0{second}Z", tool_name=tool)
    assert await _written(store) == {
        **_BEGUN, "tool_name": "get_weather",
        "ts_tool_called": "2026-07-27T12:00:00Z", "ts_tool_completed": "2026-07-27T12:00:02Z",
    }


async def test_an_outcome_ends_the_row_and_an_unknown_word_is_refused(store: WakeEventStore):
    await _begin(store)
    await store.set_outcome("evt", "no_speech", "vad never armed")
    for refused in (store.set_outcome("evt", "bogus"), store.update_stage("evt", "bogus")):
        with pytest.raises(ValueError):
            await refused
    assert await _written(store) == {**_BEGUN, "outcome": "no_speech", "outcome_detail": "vad never armed"}


async def test_a_clip_appears_whole_and_is_named_in_its_row(store: WakeEventStore, tmp_path: Path, monkeypatch):
    renames: list[tuple[str, bool]] = []

    class _ObservingOs:
        def __getattr__(self, name: str):
            return getattr(os, name)

        def replace(self, src, dst):
            renames.append((Path(dst).name, Path(dst).exists()))
            os.replace(src, dst)

    monkeypatch.setattr(atomic_io, "os", _ObservingOs())
    await _begin(store)
    await store.attach_audio("evt", _pcm(2.5))

    assert await _written(store) == {**_BEGUN, "audio_on_path": "evt.aec-on.wav"}
    assert renames == [("evt.aec-on.wav", False)]
    assert list(tmp_path.glob("*.tmp")) == []
    with wave.open(str(tmp_path / "evt.aec-on.wav")) as wav:
        assert wav.getparams()[:4] == (1, 2, 16000, 40000)


async def test_clips_over_the_cap_roll_off_oldest_first(tmp_path: Path, monkeypatch):
    s = WakeEventStore(tmp_path, max_audio_bytes=100_000)  # three clips of one second
    s.open()
    scans = []
    scan = s._scan_and_prune_blocking
    monkeypatch.setattr(s, "_scan_and_prune_blocking", lambda: scans.append(1) or scan())
    try:
        counts = []
        for i in range(5):
            await _begin(s, f"evt-{i}")
            await s.attach_audio(f"evt-{i}", _pcm(1.0))
            await read_event(s, f"evt-{i}")
            counts.append(len(scans))
            # The estimate follows the disk, so a clip under the cap costs no scan.
            assert s._audio_bytes_estimate == sum(p.stat().st_size for p in tmp_path.glob("*.wav"))
        assert counts == [1, 1, 1, 2, 3]
        assert [(await _written(s, f"evt-{i}"))["audio_on_path"] for i in range(5)] == [
            ROLLED_OFF_SENTINEL, ROLLED_OFF_SENTINEL, "evt-2.aec-on.wav", "evt-3.aec-on.wav", "evt-4.aec-on.wav"]
        assert sorted(p.name for p in tmp_path.glob("*.wav")) == [f"evt-{i}.aec-on.wav" for i in (2, 3, 4)]
    finally:
        s.close()


async def test_retention_rolls_off_every_leg_of_an_earlier_release(tmp_path: Path):
    """Rows and WAVs of the multi-leg releases are still on disk: each path
    that named a file gets the sentinel, and a NULL one stays NULL."""
    s = WakeEventStore(tmp_path, max_audio_bytes=50_000)
    s.open()
    try:
        await _begin(s, "evt-old")
        await s.attach_audio("evt-old", _pcm(1.0))
        await read_event(s, "evt-old")
        old_legs = ("off", "dtln", "chip-aec-150")
        for leg in old_legs:
            (tmp_path / f"evt-old.aec-{leg}.wav").write_bytes(b"x")
        with closing(sqlite3.connect(s._db_path, isolation_level=None)) as conn:
            for leg in old_legs:
                conn.execute(
                    f"UPDATE wake_events SET audio_{leg.replace('-', '_')}_path = 'a.wav'",
                )
        await _begin(s, "evt-new")
        await s.attach_audio("evt-new", _pcm(1.0))
        row = await read_event(s, "evt-old")
        for leg in ("on", *old_legs):
            assert row[f"audio_{leg.replace('-', '_')}_path"] == ROLLED_OFF_SENTINEL, leg
        assert row["audio_chip_aec_210_path"] is None
        assert (await read_event(s, "evt-new"))["audio_on_path"] == "evt-new.aec-on.wav"
    finally:
        s.close()


async def test_open_deletes_year_old_rows_whose_audio_is_gone(tmp_path: Path):
    """A row past the age cap that names no WAV (never captured, or rolled
    off) is deleted when the store opens; one with audio, or a recent one,
    stays."""
    old = (
        datetime.now(timezone.utc)
        - timedelta(days=wake_events.AUDIOLESS_ROW_RETENTION_DAYS + 1)
    ).isoformat(timespec="milliseconds")
    rows = {
        "old-never-captured": (old, None),
        "old-rolled-off": (old, ROLLED_OFF_SENTINEL),
        "old-with-audio": (old, "old-with-audio.aec-on.wav"),
        "recent-no-audio": (None, None),
    }
    s = WakeEventStore(tmp_path)
    s.open()
    for event_id in rows:
        await _begin(s, event_id)
    s.close()
    with closing(sqlite3.connect(s._db_path, isolation_level=None)) as conn:
        conn.executemany(
            "UPDATE wake_events SET ts_utc = COALESCE(?, ts_utc), audio_on_path = ?"
            " WHERE event_id = ?",
            [(ts_utc, path, event_id) for event_id, (ts_utc, path) in rows.items()],
        )

    s = WakeEventStore(tmp_path)
    s.open()
    try:
        kept = {event_id for event_id in rows if await read_event(s, event_id)}
    finally:
        s.close()
    assert kept == {"old-with-audio", "recent-no-audio"}


def test_open_survives_a_prune_it_cannot_run(tmp_path: Path, caplog):
    """The prune is housekeeping: another connection holding the write lock
    skips it, and the store still opens with telemetry on."""
    created = WakeEventStore(tmp_path)
    created.open()
    created.close()
    s = WakeEventStore(tmp_path)
    with closing(sqlite3.connect(s._db_path, isolation_level=None)) as holder:
        holder.execute("BEGIN IMMEDIATE")
        s.open()
        holder.execute("ROLLBACK")
    try:
        assert event_fields(caplog, "wake_events.rows_prune_failed")["error"] == "OperationalError"
        assert s._conn is not None
    finally:
        s.close()


async def _begin_at(store: WakeEventStore, event_id: str, ts_utc: str) -> None:
    await _begin(store, event_id)
    await read_event(store, event_id)
    with closing(sqlite3.connect(store._db_path, isolation_level=None)) as conn:
        conn.execute("UPDATE wake_events SET ts_utc = ? WHERE event_id = ?", (ts_utc, event_id))


async def test_a_flag_marks_the_last_real_event_before_it(store: WakeEventStore):
    async def labels() -> dict:
        rows = {event_id: await read_event(store, event_id) for event_id in ("old", "real", "flag-1", "flag-2")}
        return {event_id: (row["label"], (row["label_notes"] or "|").split("|", 1)[1])
                for event_id, row in rows.items() if row}

    await _begin_at(store, "old", "2026-05-23T18:00:00+00:00")
    # A flag on a fresh boot is its own only event.
    assert await store.record_flag(reason="testing") is None
    assert await labels() == {"old": (None, "")}

    await _begin_at(store, "real", "2026-05-23T19:00:00+00:00")
    await _begin_at(store, "flag-1", "2026-05-23T19:00:05+00:00")
    assert await store.record_flag(reason="said A|B as if") == {
        "flagged_event_id": "real", "flagged_ts_utc": "2026-05-23T19:00:00+00:00",
        "flagged_outcome": "in_progress", "flag_action_event_id": "flag-1"}
    assert await labels() == {
        "old": (None, ""), "real": ("voice_flagged", "said A|B as if"), "flag-1": ("flag_action", "")}

    # A second flag looks past the first one, and its reason replaces the first.
    await _begin_at(store, "flag-2", "2026-05-23T19:00:10+00:00")
    assert (await store.record_flag(reason="again"))["flagged_event_id"] == "real"
    assert await labels() == {
        "old": (None, ""), "real": ("voice_flagged", "again"),
        "flag-1": ("flag_action", ""), "flag-2": ("flag_action", "")}
    datetime.fromisoformat((await read_event(store, "real"))["label_notes"].split("|")[0])


async def test_locked_sqlite_does_not_delay_audio_or_freeze_late_values(store, monkeypatch):
    loop = asyncio.get_running_loop()
    write_started = asyncio.Event()
    completed = threading.Event()
    execute = store._execute

    def held_write(sql, params):
        loop.call_soon_threadsafe(write_started.set)
        try:
            execute(sql, params)
        finally:
            completed.set()

    await store._result(store._execute, "PRAGMA busy_timeout=5000", ())
    monkeypatch.setattr(store, "_execute", held_write)
    now = "2026-09-08T12:00:00.001+00:00"
    monkeypatch.setattr(wake_events, "_now_iso", lambda: now)
    with closing(sqlite3.connect(store._db_path, isolation_level=None)) as lock:
        lock.execute("BEGIN IMMEDIATE")
        config = {"levels": [1]}
        try:
            assert await store.begin_event(
                event_id="locked", trigger_kind="fire_aec_on", peak_score_aec_on=0.9,
                threshold=0.5, wake_model="test", bridge_config=config,
            )
            await wait_signalled(write_started, "SQLite write started")
            config["levels"].append(2)
            assert await store.update_stage("locked", "response_started")
            now = "2026-09-08T12:00:59.999+00:00"
            audio_ran = asyncio.Event()
            loop.call_soon(audio_ran.set)
            await wait_signalled(audio_ran, "scheduled audio ran with SQLite locked")
            assert not completed.is_set()
        finally:
            lock.execute("ROLLBACK")
    row = await read_event(store, "locked")
    assert row["ts_utc"] == row["ts_response_started"] == "2026-09-08T12:00:00.001+00:00"
    assert json.loads(row["bridge_config_json"]) == {"levels": [1]}


@pytest.mark.parametrize("limit", ["count", "bytes"])
async def test_pressure_is_bounded_and_shutdown_finishes_owned_work(store, monkeypatch, limit):
    entered = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    write_wav = wake_events._write_wav

    def held_wav(path, pcm):
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5)
        write_wav(path, pcm)

    monkeypatch.setattr(wake_events, "_write_wav", held_wav)
    await _begin(store, "bounded")
    pcm = bytearray(_pcm(6))
    assert await store.attach_audio("bounded", pcm)
    await wait_signalled(entered, "WAV write held")
    pcm[:] = b"\x01" * len(pcm)
    accepted = 0
    closing_task = None
    try:
        for i in range(100):
            if limit == "bytes":
                accepted += await store.attach_audio("bounded", _pcm(6))
            else:
                accepted += await store.update_stage("bounded", "turn_opened", ts=str(i))
        status = store.status()
        assert status["pending_work"] == accepted + 1
        assert status["pending_work"] <= status["max_pending_work"]
        assert status["pending_bytes"] <= status["max_pending_bytes"]
        assert status["discarded_work"] == 100 - accepted > 0
        closing_task = asyncio.create_task(store.aclose())
        await asyncio.sleep(0)
        closing_task.cancel()
        await asyncio.sleep(0)
        assert not closing_task.done()
        with pytest.raises(RuntimeError):
            await store.update_stage("bounded", "turn_complete")
    finally:
        release.set()
        if closing_task is not None:
            with pytest.raises(asyncio.CancelledError):
                await closing_task
        else:
            await store.aclose()
    assert store.status()["pending_work"] == store.status()["pending_bytes"] == 0
    assert store.status()["write_errors"] == 0
    if limit == "count":
        with closing(sqlite3.connect(store._db_path)) as reader:
            assert reader.execute("SELECT ts_turn_opened FROM wake_events").fetchone() == (str(accepted - 1),)
        with wave.open(str(store._base_dir / "bounded.aec-on.wav")) as wav:
            assert wav.readframes(wav.getnframes()) == _pcm(6)


async def test_store_errors_are_visible_and_flag_writes_are_atomic(store, monkeypatch):
    await _begin(store, "prior")
    await _begin(store, "current")
    await store.begin_event(
        event_id="current", trigger_kind="fire_aec_on", peak_score_aec_on=0.9,
        threshold=0.5, wake_model="test",
    )
    await read_event(store, "current")
    assert store.status()["write_errors"] == 1
    assert store.status()["last_error"] == "IntegrityError"
    # A failed second flag write must roll back the first label write.
    execute = store._execute
    def fail_second(sql, params):
        if "flag_action" in sql:
            raise OSError()
        execute(sql, params)
    monkeypatch.setattr(store, "_execute", fail_second)
    with pytest.raises(OSError):
        await store.record_flag("failure")
    assert (await read_event(store, "prior"))["label"] is None
    assert (await read_event(store, "current"))["label"] is None
    monkeypatch.setattr(store, "_execute", execute)
    assert (await store.record_flag("success"))["flagged_event_id"] == "prior"


async def test_cancelled_result_does_not_stop_ordered_storage_work(store, monkeypatch):
    await _begin(store, "prior")
    await _begin(store, "current")
    started, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    real = store._record_flag
    def held(arg):
        loop.call_soon_threadsafe(started.set)
        assert release.wait(5)
        return real(arg)
    monkeypatch.setattr(store, "_record_flag", held)
    pending = asyncio.create_task(store.record_flag("current"))
    try:
        await wait_signalled(started, "ordered operation started", producer=pending)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert store.status()["pending_work"] == 1
    finally:
        release.set()
        await store.aclose()
    assert store.status()["write_errors"] == 0
    with closing(sqlite3.connect(store._db_path)) as reader:
        assert reader.execute("SELECT label FROM wake_events ORDER BY rowid").fetchall() == [
            ("voice_flagged",), ("flag_action",),
        ]
