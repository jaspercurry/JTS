# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import sqlite3
import threading
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from jasper.voice.usage import (
    BillableActivityMeter,
    USAGE_RETENTION_DAYS,
    _SESSIONS_TABLE_DDL,
    UNRECORDED_SESSION,
    Pricing,
    SpendCap,
    UsageStore,
    load_default_pricing,
    load_pricing_overrides,
    pricing_for_model,
)


from jasper.voice.usage_writer import VoiceUsageStore

from tests._log_events import event_fields, event_records
from tests._wake_loop import wake_loop_for_tests


@pytest.fixture(autouse=True)
def _close_connections(monkeypatch):
    """Close every connection a test opened: a dropped sqlite3.Connection is
    self-referential, so its descriptor otherwise waits for a GC pass."""
    opened: list[sqlite3.Connection] = []
    connect = sqlite3.connect

    def _tracked(*args, **kwargs):
        opened.append(conn := connect(*args, **kwargs))
        return conn

    monkeypatch.setattr(sqlite3, "connect", _tracked)
    yield
    for conn in opened:
        # The usage writer thread closes its own; close() refuses cross-thread.
        with contextlib.suppress(sqlite3.ProgrammingError):
            conn.close()


_GEMINI = "gemini-3.1-flash-live-preview"
_GROK = "grok-voice-think-fast-1.0"
_OPENAI = "gpt-realtime-2"


@pytest.fixture
def db(tmp_path: Path) -> str:
    return str(tmp_path / "usage.db")


def _sql(db: str, query: str, *args) -> list[tuple]:
    with sqlite3.connect(db) as conn:
        return conn.execute(query, args).fetchall()


def _ago(**span) -> str:
    return (datetime.now(timezone.utc) - timedelta(**span)).isoformat()


def _spent(db: str, usd: float) -> None:
    _sql(db, "INSERT INTO sessions (started_at, cost_usd) VALUES (?, ?)", _ago(minutes=1), usd)


def _turn(tokens_in: dict, tokens_out: dict) -> dict:
    return {
        "input_tokens": 999, "output_tokens": 999,
        "input_token_details": tokens_in, "output_token_details": tokens_out,
    }


@pytest.mark.parametrize(("model", "usage", "usd"), [
    # Not the audio rate for every token: this turn would be $0.397.
    (_OPENAI, _turn({"audio_tokens": 50, "text_tokens": 11950, "cached_tokens": 1200},
                    {"audio_tokens": 80, "text_tokens": 120}),
     (50 * 32 + 10750 * 4 + 1200 * 0.40 + 80 * 64 + 120 * 24) / 1e6),
    ("gpt-realtime-1.5", _turn({}, {"text_tokens": 1000}), 0.016),
    (_OPENAI, _turn({"text_tokens": 1000, "cached_tokens": 1000}, {}), 0.0004),
    # Cached tokens beyond the text ones are audio.
    (_OPENAI, _turn({"audio_tokens": 1000, "text_tokens": 100, "cached_tokens": 300}, {}),
     (800 * 32 + 300 * 0.40) / 1e6),
    (_OPENAI, _turn({"audio_tokens": 1000, "text_tokens": 1000, "cached_tokens": 300,
                     "cached_tokens_details": {"audio_tokens": 200, "text_tokens": 100}}, {}),
     (800 * 32 + 900 * 4 + 300 * 0.40) / 1e6),
    (_OPENAI, {"input_tokens": 1500, "output_tokens": 100}, 0.0544),
    ("gpt-5.4-mini", _turn({"text_tokens": 1000, "cached_tokens": 200}, {"text_tokens": 100}),
     (800 * 0.75 + 200 * 0.075 + 100 * 4.50) / 1e6),
    # A text model has no audio rate, so its caller must send the modality details.
    ("gpt-5.4", {"input_tokens": 1000, "output_tokens": 1000}, 0.0),
    (_GEMINI, {"input_tokens": 10_000, "output_tokens": 20_000}, 0.27),
    (_GROK, {"input_tokens": 1000, "output_tokens": 1000}, 0.0),
    ("gpt-realtime-3", {"input_tokens": 1000, "output_tokens": 1000}, 0.0),
    (_OPENAI, None, 0.0),
])
def test_a_turn_costs_its_tokens_at_their_own_rates(model, usage, usd):
    assert pricing_for_model(model).estimate_cost(usage) == pytest.approx(usd, rel=1e-9)


def test_a_model_without_a_rate_says_so():
    """Never an invented rate: the callers surface the label."""
    assert pricing_for_model("gpt-realtime-3") == Pricing(*[0.0] * 6, "unpriced:gpt-realtime-3")
    assert pricing_for_model("foo-1", defaults={"foo-1": Pricing(1.0, 2.0)}) == Pricing(1.0, 2.0)


def test_every_catalog_model_has_bundled_pricing():
    """A model without a rate costs $0, so the daily cap would never count it."""
    from jasper.voice.catalog import PROVIDERS

    table, as_of = load_default_pricing()
    assert as_of
    assert [m.id for p in PROVIDERS for m in p.models if not table.get(m.id)] == []


@pytest.mark.parametrize(("text", "model", "changed"), [
    (None, _OPENAI, {}),
    ("{ not valid json ", _OPENAI, {}),
    ("[]", _OPENAI, {}),
    # No "models" map: a file keyed by provider.
    ({"gemini": {"audio_input_per_million_usd": 1.0}}, _GEMINI, {}),
    ({"models": {_OPENAI: {"text_output_per_million_usd": 28}}}, _OPENAI, {"text_output_per_million_usd": 28.0}),
    ({"models": {_OPENAI: {"text_output_per_million_usd": 28}}}, _GEMINI, {}),
    ({"models": {_GROK: {"flat_per_hour_usd": 5.0}}}, _GROK, {"flat_per_hour_usd": 5.0}),
    ({"models": {_OPENAI: {
        "text_output_per_million_usd": 7.0,
        "label": "hacked",
        "bogus_field": 1.0,
        "audio_output_per_million_usd": "lots",
        "cached_input_per_million_usd": True,
    }}}, _OPENAI, {"text_output_per_million_usd": 7.0}),
], ids=["no_file", "broken", "not_an_object", "by_provider", "sparse", "other_model", "hourly", "junk_fields"])
def test_a_pricing_file_changes_only_the_rates_it_names(tmp_path: Path, monkeypatch, text, model, changed):
    file = tmp_path / "pricing.json"
    if text is not None:
        file.write_text(text if isinstance(text, str) else json.dumps(text))
    monkeypatch.setenv("JASPER_PRICING_FILE", str(file))

    overrides = load_pricing_overrides()
    if "models" not in (text or ""):
        assert overrides == {}
    assert pricing_for_model(model, overrides=overrides) == replace(pricing_for_model(model), **changed)


@pytest.mark.parametrize(("cap", "multiplier", "expected"), [
    # (allowed, remaining, disabled) with $0.60 spent.
    (1.0, None, (True, 0.4, False)),
    (0.60, None, (False, 0.0, False)),
    (0.0001, None, (False, 0.0, False)),
    (1.0, 1.25, (True, 0.25, False)),
    (1.0, 2.0, (False, 0.0, False)),
    # A multiplier below 1 may not weaken the cap.
    (0.50, 0.0, (False, 0.0, False)),
    (0.0, 1.25, (True, 0.0, True)),
    (-1.0, None, (True, 0.0, True)),
])
def test_the_spend_cap_pads_the_stored_spend(db, caplog, cap, multiplier, expected):
    store = UsageStore(db)
    _spent(db, 0.60)
    breaker = SpendCap(store, cap, *([] if multiplier is None else [multiplier]))

    allowed, remaining, disabled = expected
    for _ in range(3):
        assert (breaker.allowed(), breaker.disabled) == (allowed, disabled)
    assert breaker.remaining_usd() == pytest.approx(remaining)
    # Once per construction, never per wake.
    assert len(event_records(caplog, "spend_cap.disabled")) == disabled
    assert store.spend_last_24h_usd() == pytest.approx(0.60)


def test_a_closed_session_is_one_row_every_reader_agrees_on(db):
    store = UsageStore(db, pricing=pricing_for_model(_OPENAI), pricing_overrides={
        "gpt-5.4-mini": {"text_output_per_million_usd": 9.0}})
    usage = _turn({"audio_tokens": 100}, {"audio_tokens": 50})
    turn = store.close_session(store.open_session("openai"), 100, 50, usage=usage)
    job = store.record_background_usage(
        provider="helper", model="gpt-5.4-mini", input_tokens=0, output_tokens=100,
        usage=_turn({}, {"text_tokens": 100}))
    # No model: the store's own rates.
    own = store.record_background_usage(provider="helper", model="", input_tokens=10, output_tokens=0)
    assert (turn, job, own) == pytest.approx((0.0064, 0.0009, 0.00032))
    assert _sql(db, "SELECT provider, input_tokens, output_tokens, cost_usd, ended_at IS NULL FROM sessions") == [
        ("openai", 100, 50, turn, 0), ("helper", 0, 100, job, 0), ("helper", 10, 0, own, 0)]

    before = Path(db).read_bytes()
    reader = UsageStore(db, read_only=True)
    for each in (store, reader):
        assert each.spend_last_24h_usd() == each.spend_month_to_date_usd() == pytest.approx(turn + job + own)
        assert each.session_count_today_utc() == 3
    # A status page runs as root: a write or a sidecar of its own would lock the daemon out.
    assert reader.open_session("openai") == UNRECORDED_SESSION
    assert Path(db).read_bytes() == before
    assert [path.name for path in Path(db).parent.iterdir()] == ["usage.db"]


def test_a_reader_does_not_create_a_missing_ledger(db):
    with pytest.raises(sqlite3.OperationalError):
        UsageStore(db, read_only=True)
    assert not os.path.exists(db)


def test_a_reader_of_a_corrupt_ledger_closes_its_connection(db, monkeypatch):
    """The connect is lazy, so the first statement is what fails."""
    Path(db).write_bytes(b"not a sqlite database at all")
    opened: list[sqlite3.Connection] = []
    connect = sqlite3.connect
    monkeypatch.setattr(
        "jasper.voice.usage.sqlite3.connect",
        lambda *args, **kwargs: opened.append(connect(*args, **kwargs)) or opened[-1])

    with pytest.raises(sqlite3.Error):
        UsageStore(db, read_only=True)
    with pytest.raises(sqlite3.ProgrammingError):
        opened[0].execute("SELECT 1")


@pytest.mark.parametrize("first", ["open", "close"])
def test_a_failed_write_serves_the_turn_and_reports_each_transition_once(db, caplog, first):
    caplog.set_level("INFO")

    def seen() -> tuple:
        counts = tuple(len(event_records(caplog, f"usage.write_{name}")) for name in ("degraded", "recovered"))
        return store.write_degraded, *counts

    store = UsageStore(db)
    good = store.open_session("openai")
    store.close_session(good, 1, 1)
    assert seen() == (False, 0, 0)

    writable, store._conn = store._conn, sqlite3.connect(f"file:{db}?mode=ro", uri=True, isolation_level=None)
    for write in ("open", "close") if first == "open" else ("close", "open"):
        if write == "open":
            assert store.open_session("openai") == UNRECORDED_SESSION
        else:
            # A turn with a row and one without still say what they cost.
            assert store.close_session(good, 10_000, 20_000) == pytest.approx(0.27)
            assert store.close_session(UNRECORDED_SESSION, 10_000, 20_000) == pytest.approx(0.27)
        assert seen() == (True, 1, 0)

    store._conn.close()
    store._conn = writable
    store.close_session(store.open_session("openai"), 1, 1)
    assert seen() == (False, 1, 1)


def test_the_ledger_opens_on_its_index_and_without_expired_rows(db):
    UsageStore(db).close()
    old, recent = _ago(days=USAGE_RETENTION_DAYS + 1), _ago(days=1)
    for started in (old, recent):
        _sql(db, "INSERT INTO sessions (started_at) VALUES (?)", started)
        _sql(db, "INSERT INTO connection_intervals (provider, opened_at) VALUES ('grok', ?)", started)

    UsageStore(db)
    assert _sql(db, "SELECT started_at FROM sessions") == [(recent,)]
    assert _sql(db, "SELECT opened_at FROM connection_intervals") == [(recent,)]
    plan = _sql(db, "EXPLAIN QUERY PLAN SELECT SUM(cost_usd) FROM sessions WHERE started_at >= ?", recent)
    assert "USING INDEX idx_sessions_started_at" in plan[0][-1]


@pytest.mark.parametrize(("opened", "closed", "rate", "usd"), [
    (30, 0, 3.0, 1.5),
    (60, None, 3.0, 3.0),
    # Only the part in the last 24 hours.
    (25 * 60, 23 * 60, 3.0, 3.0),
    (26 * 60, 25 * 60, 3.0, 0.0),
    (60, 0, 0.0, 0.0),
    (60, "junk", 3.0, 0.0),
], ids=["closed", "open", "partly_expired", "expired", "no_rate", "junk"])
def test_active_time_is_billed_at_the_rate_of_its_row(db, opened, closed, rate, usd):
    store = UsageStore(db)
    end = closed if closed in (None, "junk") else _ago(minutes=closed)
    _sql(db, "INSERT INTO connection_intervals (provider, opened_at, closed_at, rate_per_hour_usd) "
             "VALUES ('grok', ?, ?, ?)", _ago(minutes=opened), end, rate)

    assert store.spend_last_24h_usd() == pytest.approx(usd, abs=0.01)


@pytest.mark.parametrize("seconds", [0.0, 12.5, None])
def test_the_activity_meter_writes_one_interval(db, seconds):
    """A provider that gives its own duration wins over the clock."""
    meter = BillableActivityMeter(UsageStore(db), "grok", 3.0)
    rows = "SELECT provider, rate_per_hour_usd, kind, opened_at, closed_at FROM connection_intervals"
    meter.mark_started()
    assert [(*row[:3], row[4]) for row in _sql(db, rows)] == [("grok", 3.0, "billable_activity", None)]
    meter.mark_ended(seconds=seconds)
    meter.mark_ended(seconds=99.0)  # nothing is open
    ((*_same, opened, closed),) = _sql(db, rows)
    lasted = (datetime.fromisoformat(closed) - datetime.fromisoformat(opened)).total_seconds()
    assert lasted == seconds if seconds is not None else 0 < lasted < 5


def test_connection_uptime_of_the_old_meter_is_never_billed(db):
    """Those rows have no ``kind``: a reader that sees them first must not fail."""
    _sql(db, _SESSIONS_TABLE_DDL)
    _sql(db, "CREATE TABLE connection_intervals (id INTEGER PRIMARY KEY AUTOINCREMENT, provider TEXT NOT NULL, "
             "opened_at TEXT NOT NULL, closed_at TEXT, rate_per_hour_usd REAL NOT NULL DEFAULT 0)")
    _sql(db, "INSERT INTO connection_intervals (provider, opened_at, closed_at, rate_per_hour_usd) "
             "VALUES ('grok', ?, ?, 3.0)", _ago(hours=8), _ago())

    assert UsageStore(db, read_only=True).spend_last_24h_usd() == 0.0
    store = UsageStore(db)
    assert store.spend_last_24h_usd() == 0.0
    BillableActivityMeter(store, "grok", 3.0).mark_started()
    assert _sql(db, "SELECT kind FROM connection_intervals ORDER BY id") == [
        ("legacy_connection_uptime",), ("billable_activity",)]


async def _wait_usage(predicate):
    async with asyncio.timeout(2):
        while not predicate():
            await asyncio.sleep(0.005)


@pytest.mark.parametrize("locked", [False, True])
async def test_buffered_usage_keeps_receipt_time_cost_and_attribution(tmp_path, locked):
    db = str(tmp_path / "usage.db")
    store = await VoiceUsageStore.start(db, pricing=pricing_for_model("gpt-realtime-2"))
    lock = sqlite3.connect(db, isolation_level=None)
    try:
        if locked:
            lock.execute("BEGIN IMMEDIATE")
        start = datetime.now(timezone.utc)
        tick = asyncio.create_task(asyncio.sleep(0.01))
        began = time.monotonic()
        first = store.open_session("openai")
        cost = store.close_session(first, 1000, 2000)
        second = store.open_session("gemini")
        meter = BillableActivityMeter(store, "grok", 3600)
        meter.mark_started()
        await tick
        assert time.monotonic() - began < 0.1
        assert store.spend_last_24h_usd() >= cost
        assert not SpendCap(store, cost / 2).allowed()
        assert store.session_count_today_utc() == 2
        await asyncio.sleep(0.05)
        meter.mark_ended()
        end = datetime.now(timezone.utc)
        total = store.spend_last_24h_usd()
        assert store.spend_month_to_date_usd() == pytest.approx(total)
        store.close_session(second, 0, 0)
        await asyncio.sleep(0.15)
        assert store.spend_last_24h_usd() == pytest.approx(total)
    finally:
        lock.close()
        await store.aclose()
    assert not store.write_degraded
    with sqlite3.connect(db) as conn:
        sessions = conn.execute(
            "SELECT id, provider, started_at, ended_at, cost_usd FROM sessions "
            "ORDER BY started_at",
        ).fetchall()
        assert [(r[0], r[1], r[4]) for r in sessions] == [
            (first, "openai", cost), (second, "gemini", 0),
        ]
        assert start <= datetime.fromisoformat(sessions[0][2]) <= end
        assert start <= datetime.fromisoformat(sessions[0][3]) <= end
        opened, closed = conn.execute(
            "SELECT opened_at, closed_at FROM connection_intervals",
        ).fetchone()
        assert start <= datetime.fromisoformat(opened) < datetime.fromisoformat(closed) <= end
    reader = UsageStore(db, read_only=True)
    try:
        assert reader.spend_last_24h_usd() == pytest.approx(total)
    finally:
        reader.close()


@pytest.mark.parametrize("recover", [False, True])
async def test_buffered_write_errors_and_shutdown_are_bounded(tmp_path, monkeypatch, caplog, recover):
    monkeypatch.setattr(VoiceUsageStore, "_DRAIN_SECONDS", 0.1)
    db = str(tmp_path / "usage.db")
    store = await VoiceUsageStore.start(db)
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TRIGGER reject_usage BEFORE INSERT ON sessions "
                     "BEGIN SELECT RAISE(FAIL, 'test'); END")
    sid = store.open_session("openai")
    cost = store.close_session(sid, 1000, 2000)
    await _wait_usage(lambda: store._write_error is not None)
    assert store.write_degraded
    assert store.spend_last_24h_usd() == pytest.approx(cost)
    if recover:
        with sqlite3.connect(db) as conn:
            conn.execute("DROP TRIGGER reject_usage")
        await _wait_usage(lambda: not store.write_degraded)
    began = time.monotonic()
    await store.aclose()
    assert time.monotonic() - began < 0.3
    assert not store._thread.is_alive()
    assert store.write_degraded is not recover
    if not recover:
        assert event_fields(caplog, "usage.drain_incomplete")["pending"] == "1"
    with sqlite3.connect(db) as conn:
        rows = conn.execute("SELECT id, cost_usd FROM sessions").fetchall()
    assert rows == ([(sid, cost)] if recover else [])


@pytest.mark.parametrize("locked", [False, True])
async def test_buffered_start_recovers_history_without_rebilling_crash_interval(tmp_path, monkeypatch, locked):
    db = str(tmp_path / "usage.db")
    UsageStore(db).close()
    _spent(db, 0.25)
    now = datetime.now(timezone.utc)
    disk = UsageStore(db)
    disk._conn.execute(
        "INSERT INTO connection_intervals (provider, opened_at, closed_at, rate_per_hour_usd, kind) "
        "VALUES ('grok', ?, ?, 3.0, 'billable_activity')",
        ((now - timedelta(hours=2)).isoformat(), (now - timedelta(hours=1)).isoformat()),
    )
    disk.record_billable_activity_open("grok", 3600)
    disk.close()
    history = 0.25 + 3.0
    loading, release = threading.Event(), threading.Event()
    rows_of_last = UsageStore._rows_of_last

    def delayed_load(writer, days):
        loading.set()
        assert release.wait(2)
        return rows_of_last(writer, days)

    monkeypatch.setattr(UsageStore, "_rows_of_last", delayed_load)
    lock = sqlite3.connect(db, isolation_level=None)
    if locked:
        lock.execute("BEGIN IMMEDIATE")
    store = await VoiceUsageStore.start(db)
    try:
        assert store.write_degraded
        cost = store.close_session(store.open_session("openai"), 1000, 1000)
        lock.close()
        await _wait_usage(loading.is_set)
        assert store.write_degraded
        release.set()
        await _wait_usage(lambda: not store.write_degraded)
        assert store.spend_last_24h_usd() == pytest.approx(history + cost)
        assert store.session_count_today_utc() == 2
    finally:
        release.set()
        lock.close()
        await store.aclose()
    restarted = await VoiceUsageStore.start(db)
    try:
        await _wait_usage(lambda: not restarted.write_degraded)
        assert restarted.spend_last_24h_usd() == pytest.approx(history + cost)
    finally:
        await restarted.aclose()


async def test_usage_lock_does_not_delay_live_turn_acquisition(tmp_path):
    db = str(tmp_path / "usage.db")
    store = await VoiceUsageStore.start(db)
    wl = wake_loop_for_tests(usage_store=store)
    wl._spend_cap = SpendCap(store, 1)
    wl._content_activity.refresh_now = AsyncMock()
    wl._connection.acquire_turn = AsyncMock(side_effect=RuntimeError())
    try:
        with sqlite3.connect(db, isolation_level=None) as lock:
            lock.execute("BEGIN IMMEDIATE")
            began = time.monotonic()
            tick = asyncio.create_task(asyncio.sleep(0.01))
            with pytest.raises(RuntimeError):
                await wl._turns.begin_inner(pre_roll=False)
            wl._connection.acquire_turn.assert_awaited_once()
            assert wl._turns.session_id != UNRECORDED_SESSION
            store.close_session(wl._turns.session_id, 0, 0)
            await tick
            assert time.monotonic() - began < 0.1
            lock.rollback()
    finally:
        await store.aclose()


async def test_buffered_start_cancellation_stops_its_worker(tmp_path, monkeypatch):
    db = str(tmp_path / "usage.db")
    UsageStore(db).close()
    instances = []
    original_init = VoiceUsageStore.__init__

    def capture(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        instances.append(self)

    monkeypatch.setattr(VoiceUsageStore, "__init__", capture)
    with sqlite3.connect(db, isolation_level=None) as lock:
        lock.execute("BEGIN EXCLUSIVE")
        starting = asyncio.create_task(VoiceUsageStore.start(db))
        await asyncio.sleep(0.01)
        starting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await starting
        lock.rollback()
    assert len(instances) == 1
    assert not instances[0]._thread.is_alive()
    with pytest.raises(sqlite3.ProgrammingError):
        instances[0]._conn.execute("SELECT 1")


async def test_buffered_reads_follow_day_month_and_rolling_windows(tmp_path, monkeypatch):
    class Clock(datetime):
        current = datetime(2026, 9, 30, 23, 59, 59, tzinfo=timezone.utc)

        @classmethod
        def now(cls, tz=None):
            return cls.current

    monkeypatch.setattr("jasper.voice.usage.datetime", Clock)
    db = str(tmp_path / "usage.db")
    UsageStore(db).close()
    with sqlite3.connect(db) as conn:
        conn.executemany(
            "INSERT INTO sessions (started_at, cost_usd) VALUES (?, ?)",
            [("2026-09-01T00:00:00+00:00", 0.4),
             ("2026-09-30T00:00:00+00:00", 0.2),
             ("2026-09-30T23:59:00+00:00", 0.3)],
        )
    store = await VoiceUsageStore.start(db)
    try:
        await _wait_usage(lambda: not store.write_degraded)
        assert store.spend_last_24h_usd() == pytest.approx(0.5)
        assert store.spend_month_to_date_usd() == pytest.approx(0.9)
        assert store.session_count_today_utc() == 2
        Clock.current = datetime(2026, 10, 1, 0, 0, 1, tzinfo=timezone.utc)
        assert store.spend_last_24h_usd() == pytest.approx(0.3)
        assert store.spend_month_to_date_usd() == 0
        assert store.session_count_today_utc() == 0
    finally:
        await store.aclose()
