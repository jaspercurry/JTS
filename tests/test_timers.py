# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import asyncio
import os
import sqlite3
import time
from contextlib import closing
from functools import partial

import pytest

from jasper.tools.timers import (
    Timer,
    TimerScheduler,
    TimerStore,
    announcement_text,
    human_duration,
)
from jasper.tools.timer import _cancel_confirm, _set_confirm, _update_confirm


# --- pure functions -----------------------------------------------


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [
        pytest.param(0, "0 seconds", id="zero_seconds"),
        pytest.param(1, "1 second", id="one_second_singular"),
        pytest.param(45, "45 seconds", id="seconds_below_one_minute"),
        pytest.param(60, "1 minute", id="one_minute_singular"),
        pytest.param(300, "5 minutes", id="minutes_plural_no_seconds"),
        pytest.param(330, "5 minutes and 30 seconds", id="minutes_with_seconds"),
        pytest.param(3600, "1 hour", id="one_hour_exact"),
        pytest.param(5400, "1 hour and 30 minutes", id="one_hour_thirty_minutes"),
        # 1h 1m 1s — uses Oxford comma between minute and second parts.
        pytest.param(
            3661, "1 hour, 1 minute, and 1 second",
            id="hours_minutes_seconds_three_part",
        ),
        pytest.param(-5, "0 seconds", id="negative_floors_to_zero"),
    ],
)
def test_human_duration(seconds, expected):
    assert human_duration(seconds) == expected


@pytest.mark.parametrize(
    ("fn", "label", "total_seconds", "expected"),
    [
        pytest.param(announcement_text, "pasta", 300, "Your pasta timer is up.",
                     id="announce_labelled"),
        pytest.param(announcement_text, None, 300, "Your timer for 5 minutes is up.",
                     id="announce_unlabelled"),
        pytest.param(announcement_text, None, 5400,
                     "Your timer for 1 hour and 30 minutes is up.",
                     id="announce_unlabelled_compound"),
        pytest.param(_set_confirm, None, 30, "Set a timer for 30 seconds.",
                     id="set_unlabelled"),
        pytest.param(_set_confirm, "pasta", 600, "Set a pasta timer for 10 minutes.",
                     id="set_labelled"),
        pytest.param(_cancel_confirm, "pasta", 600, "Cancelled the pasta timer.",
                     id="cancel_labelled"),
        pytest.param(_cancel_confirm, None, 60, "Cancelled the timer for 1 minute.",
                     id="cancel_unlabelled"),
        pytest.param(_update_confirm, "pasta", 120, "Updated the pasta timer to 2 minutes.",
                     id="update_labelled"),
        pytest.param(_update_confirm, None, 60, "Updated the timer to 1 minute.",
                     id="update_unlabelled"),
    ],
)
def test_spoken_timer_text(fn, label, total_seconds, expected):
    now = time.time()
    t = Timer(
        id="abc", label=label, fire_at=now + total_seconds,
        total_seconds=total_seconds, created_at=now,
    )
    assert fn(t) == expected


def test_timer_remaining_seconds_floors_at_zero():
    t = Timer(
        id="abc", label=None, fire_at=time.time() - 10,
        total_seconds=300, created_at=time.time(),
    )
    assert t.remaining_seconds == 0


# --- TimerStore ---------------------------------------------------


@pytest.fixture
def db_path(tmp_path) -> str:
    return str(tmp_path / "timers.db")


@pytest.fixture
def store(db_path):
    with closing(TimerStore(db_path)) as store:
        yield store


def test_store_round_trip_across_new_connection(db_path):
    """Restart-survival contract: a timer added, then read back from
    a freshly opened connection, comes back unchanged."""
    s1 = TimerStore(db_path)
    t = Timer(
        id="abc12345", label="pasta", fire_at=1234567890.5,
        total_seconds=300, created_at=1234567880.0,
    )
    s1.add(t)
    s1.close()

    s2 = TimerStore(db_path)
    rows = s2.all()
    assert len(rows) == 1
    assert rows[0].id == "abc12345"
    assert rows[0].label == "pasta"
    assert rows[0].fire_at == pytest.approx(1234567890.5)
    assert rows[0].total_seconds == 300
    s2.close()


def test_store_remove_drops_row(db_path):
    s = TimerStore(db_path)
    t = Timer(
        id="abc", label=None, fire_at=99999.0,
        total_seconds=60, created_at=99000.0,
    )
    s.add(t)
    s.remove("abc")
    assert s.all() == []
    s.close()


def test_store_all_orders_by_fire_at(db_path):
    s = TimerStore(db_path)
    s.add(Timer(id="b", label=None, fire_at=2000.0, total_seconds=10, created_at=1000.0))
    s.add(Timer(id="a", label=None, fire_at=1500.0, total_seconds=10, created_at=1000.0))
    s.add(Timer(id="c", label=None, fire_at=2500.0, total_seconds=10, created_at=1000.0))
    ids = [t.id for t in s.all()]
    assert ids == ["a", "b", "c"]
    s.close()


@pytest.mark.parametrize("page", [
    pytest.param(0, id="header"),
    pytest.param(1, id="data"),
    pytest.param(2, id="index"),
])
async def test_scheduler_starts_empty_on_a_damaged_store(db_path, page):
    with closing(TimerStore(db_path)) as store:
        store.add(Timer(id="abc", label=None, fire_at=1.0, total_seconds=1, created_at=0.0))
    page_size = os.path.getsize(db_path) // 3
    with open(db_path, "r+b") as f:
        f.seek(page * page_size)
        f.write(b"\xff" * page_size)

    with closing(TimerStore(db_path)) as store:
        sched = TimerScheduler(store=store)
        await sched.start()
        added = sched.add(60)
        await sched.stop()
        assert [t.id for t in store.all()] == [added.id]


@pytest.mark.parametrize("sql", [
    pytest.param("UPDATE timers SET fire_at = 'soon'", id="time"),
    pytest.param("ALTER TABLE timers RENAME COLUMN label TO l_bel", id="column"),
])
def test_a_store_with_damage_that_sqlite_calls_good_is_replaced(db_path, sql):
    with closing(TimerStore(db_path)) as store:
        store.add(Timer(id="abc", label="tea", fire_at=1.0, total_seconds=1, created_at=0.0))
    with closing(sqlite3.connect(db_path, isolation_level=None)) as other:
        other.execute(sql)
    with closing(TimerStore(db_path)) as store:
        assert store.all() == []


def test_a_damaged_letter_in_a_label_costs_no_timer(db_path):
    with closing(TimerStore(db_path)) as store:
        store.add(Timer(id="abc", label="tea", fire_at=1.0, total_seconds=1, created_at=0.0))
    with closing(sqlite3.connect(db_path, isolation_level=None)) as other:
        other.execute("UPDATE timers SET label = CAST(x'74ff61' AS TEXT)")
    with closing(TimerStore(db_path)) as store:
        assert [t.label for t in store.all()] == ["t\ufffda"]


async def test_a_busy_store_is_kept_and_timers_run_from_memory(db_path, monkeypatch):
    with closing(TimerStore(db_path)) as store:
        store.add(Timer(id="abc", label=None, fire_at=1.0, total_seconds=1, created_at=0.0))
    with closing(sqlite3.connect(db_path)) as other:
        other.execute("BEGIN EXCLUSIVE")
        monkeypatch.setattr(sqlite3, "connect", partial(sqlite3.connect, timeout=0))
        sched = TimerScheduler(db_path=db_path)
        await sched.start()
        added = sched.add(60)
        assert sched.list_active() == [added]
        await sched.stop()
    with closing(TimerStore(db_path)) as store:
        assert [t.id for t in store.all()] == ["abc"]


async def test_a_disk_that_refuses_writes_stops_no_timer(db_path):
    with closing(TimerStore(db_path)) as store:
        store.add(Timer(id="old", label=None, fire_at=1.0, total_seconds=1, created_at=0.0))
        store._conn.execute("PRAGMA query_only = ON")
        sched = TimerScheduler(store=store)
        await sched.start()
        added = sched.add(60)
        assert sched.list_active() == [added]
        assert sched.cancel(added.id)[0]
        await sched.stop()


# --- TimerScheduler -----------------------------------------------


async def test_scheduler_add_creates_timer_and_persists(store, db_path):
    sched = TimerScheduler(store=store)
    t = sched.add(60, label="laundry")
    assert t.label == "laundry"
    assert t.total_seconds == 60
    assert t.id  # uuid hex prefix
    # Read back via a fresh store on the same DB to confirm
    # persistence happened synchronously inside add().
    s2 = TimerStore(db_path)
    rows = s2.all()
    assert len(rows) == 1
    assert rows[0].id == t.id
    s2.close()
    await sched.stop()


async def test_scheduler_add_rejects_zero_and_negative(store):
    sched = TimerScheduler(store=store)
    with pytest.raises(ValueError):
        sched.add(0)
    with pytest.raises(ValueError):
        sched.add(-30)
    await sched.stop()


async def test_scheduler_list_active_sorted_by_fire_at(store):
    sched = TimerScheduler(store=store)
    sched.add(3600, label="long")
    sched.add(60, label="short")
    sched.add(600, label="medium")
    active = sched.list_active()
    assert [t.label for t in active] == ["short", "medium", "long"]
    await sched.stop()


async def test_scheduler_cancel_by_exact_label(store):
    sched = TimerScheduler(store=store)
    sched.add(60, label="pasta")
    sched.add(120, label="laundry")
    cancelled, matches = sched.cancel("pasta")
    assert cancelled is True
    assert len(matches) == 1
    assert matches[0].label == "pasta"
    # After cancel, only laundry remains.
    remaining = sched.list_active()
    assert [t.label for t in remaining] == ["laundry"]
    await sched.stop()


async def test_scheduler_cancel_ambiguous_returns_matches_without_cancelling(store):
    sched = TimerScheduler(store=store)
    sched.add(60, label="pasta")
    sched.add(300, label="pasta")  # same label, multiple timers
    cancelled, matches = sched.cancel("pasta")
    assert cancelled is False
    assert len(matches) == 2
    # Both still active — caller must disambiguate.
    assert len(sched.list_active()) == 2
    await sched.stop()


async def test_scheduler_cancel_by_id_prefix(store):
    sched = TimerScheduler(store=store)
    t = sched.add(60, label="pasta")
    # Use a 3-char prefix of the 8-char id — unique by construction.
    cancelled, matches = sched.cancel(t.id[:3])
    assert cancelled is True
    assert matches[0].id == t.id
    await sched.stop()


async def test_scheduler_cancel_not_found(store):
    sched = TimerScheduler(store=store)
    sched.add(60, label="pasta")
    cancelled, matches = sched.cancel("nonexistent")
    assert cancelled is False
    assert matches == []
    await sched.stop()


async def test_scheduler_update_swaps_duration_and_preserves_label(store, db_path):
    """Happy path — `update('pasta', 120)` cancels the old 300s pasta
    timer and creates a new 120s one with the same label."""
    sched = TimerScheduler(store=store)
    old = sched.add(300, label="pasta")
    updated, matches, new_timer = sched.update("pasta", 120)
    assert updated is True
    assert len(matches) == 1
    assert matches[0].id == old.id
    assert new_timer is not None
    assert new_timer.label == "pasta"
    assert new_timer.total_seconds == 120
    assert new_timer.id != old.id  # fresh id
    # Only the new timer is active.
    active = sched.list_active()
    assert len(active) == 1
    assert active[0].id == new_timer.id
    # And the store reflects the swap — old row gone, new row present.
    s2 = TimerStore(db_path)
    rows = s2.all()
    assert len(rows) == 1
    assert rows[0].id == new_timer.id
    s2.close()
    await sched.stop()


async def test_scheduler_update_not_found_returns_no_match(store):
    sched = TimerScheduler(store=store)
    sched.add(300, label="pasta")
    updated, matches, new_timer = sched.update("laundry", 120)
    assert updated is False
    assert matches == []
    assert new_timer is None
    # Original timer is untouched.
    active = sched.list_active()
    assert len(active) == 1
    assert active[0].label == "pasta"
    assert active[0].total_seconds == 300
    await sched.stop()


async def test_scheduler_update_ambiguous_returns_matches_without_mutating(store):
    """Two timers labelled 'pasta' — update('pasta', 120) must NOT
    mutate either. Caller (the tool) needs to disambiguate first."""
    sched = TimerScheduler(store=store)
    sched.add(60, label="pasta")
    sched.add(300, label="pasta")
    updated, matches, new_timer = sched.update("pasta", 120)
    assert updated is False
    assert len(matches) == 2
    assert new_timer is None
    # Both timers still active, both untouched.
    active = sched.list_active()
    assert len(active) == 2
    assert {t.total_seconds for t in active} == {60, 300}
    await sched.stop()


async def test_scheduler_update_rejects_non_positive_seconds_atomically(store):
    """Validation MUST happen before the cancel step — a bad
    duration must leave the original timer untouched."""
    sched = TimerScheduler(store=store)
    original = sched.add(300, label="pasta")
    with pytest.raises(ValueError):
        sched.update("pasta", 0)
    with pytest.raises(ValueError):
        sched.update("pasta", -30)
    # The original timer must still be intact after the failed
    # update attempts — same id, same duration, still active.
    active = sched.list_active()
    assert len(active) == 1
    assert active[0].id == original.id
    assert active[0].total_seconds == 300
    await sched.stop()


async def test_scheduler_update_preserves_null_label(store):
    """Unlabelled timer → updated unlabelled timer. The label is
    None throughout; the user references by id."""
    sched = TimerScheduler(store=store)
    old = sched.add(300)  # no label
    updated, _, new_timer = sched.update(old.id, 120)
    assert updated is True
    assert new_timer is not None
    assert new_timer.label is None
    assert new_timer.total_seconds == 120
    await sched.stop()


async def test_scheduler_update_old_task_does_not_fire(store):
    """The old timer's asyncio task must be cancelled — otherwise
    a short-duration update would fire the OLD on_fire callback
    after the new timer has already replaced it."""
    fired: list[Timer] = []

    async def on_fire(t: Timer) -> None:
        fired.append(t)

    sched = TimerScheduler(on_fire=on_fire, store=store)
    sched.add(1, label="quick")
    # Update to a longer duration before the original fires.
    updated, _, new_timer = sched.update("quick", 60)
    assert updated is True
    # Wait past the OLD timer's original fire_at.
    await asyncio.sleep(1.3)
    # The old task must NOT have fired.
    assert fired == [], (
        f"old timer fired despite being updated: {fired}"
    )
    # New timer is still active.
    active = sched.list_active()
    assert len(active) == 1
    assert active[0].id == new_timer.id
    await sched.stop()


async def test_scheduler_fires_callback_with_timer_record(store, db_path):
    """Core fire path: a 50ms timer triggers on_fire with the matching
    Timer record. Persistence row is removed after fire so the next
    start() doesn't replay it."""
    fired: list[Timer] = []

    async def on_fire(t: Timer) -> None:
        fired.append(t)

    sched = TimerScheduler(on_fire=on_fire, store=store)
    t = sched.add(1, label="quick")  # 1-second timer
    # Wait a touch over 1s for the asyncio.sleep + callback.
    await asyncio.wait_for(_wait_for(lambda: fired), timeout=2.5)
    assert len(fired) == 1
    assert fired[0].id == t.id
    assert fired[0].label == "quick"
    # Active list is empty after fire.
    assert sched.list_active() == []
    # And the persistence row was removed.
    s2 = TimerStore(db_path)
    assert s2.all() == []
    s2.close()
    await sched.stop()


async def test_scheduler_start_drops_expired_timers(store, db_path):
    """A timer with fire_at in the past (daemon was down at fire time)
    must NOT fire on restore — drop it cleanly."""
    fired: list[Timer] = []

    async def on_fire(t: Timer) -> None:
        fired.append(t)

    # Hand-write an expired row directly into the store.
    store.add(Timer(
        id="expired1", label="stale", fire_at=time.time() - 100,
        total_seconds=60, created_at=time.time() - 200,
    ))

    sched = TimerScheduler(on_fire=on_fire, store=store)
    await sched.start()
    # Give any (incorrectly) scheduled task room to run.
    await asyncio.sleep(0.1)
    assert fired == []
    assert sched.list_active() == []
    # Row must be gone from the store too.
    s2 = TimerStore(db_path)
    assert s2.all() == []
    s2.close()
    await sched.stop()


async def test_scheduler_start_restores_future_timers(store):
    """Future timers in the store must be restored to in-memory
    state and scheduled, so the daemon picks up where it left off."""
    store.add(Timer(
        id="future1", label="future", fire_at=time.time() + 3600,
        total_seconds=3600, created_at=time.time(),
    ))

    sched = TimerScheduler(store=store)
    await sched.start()
    active = sched.list_active()
    assert len(active) == 1
    assert active[0].id == "future1"
    await sched.stop()


@pytest.mark.parametrize("restored", [True, False])
async def test_a_clock_put_right_after_boot_moves_no_timer(store, monkeypatch, restored):
    """The clock starts 600 s behind and is put right after 45 s. A restored
    timer rings at its time of day, a new one after its full duration."""
    uptime = 0.0
    rang_at: list[float] = []
    real_sleep = asyncio.sleep

    def clock() -> float:
        return 1e9 + uptime - (600 if uptime < 45 else 0)

    async def sleep(seconds: float) -> None:
        nonlocal uptime
        uptime += seconds
        await real_sleep(0)

    async def on_fire(timer: Timer) -> None:
        rang_at.append(uptime)

    monkeypatch.setattr(time, "time", clock)
    monkeypatch.setattr(asyncio, "sleep", sleep)
    if restored:
        store.add(Timer(
            id="abc", label=None, fire_at=1e9 + 1800, total_seconds=1800, created_at=1e9,
        ))
    sched = TimerScheduler(on_fire=on_fire, store=store)
    await sched.start()
    if not restored:
        sched.add(1800)
    for _ in range(200):
        await real_sleep(0)
    await sched.stop()
    assert rang_at == [1800]


async def test_scheduler_stop_prevents_fire(store):
    """After stop(), a previously-scheduled timer must NOT fire even
    if its deadline elapses."""
    fired: list[Timer] = []

    async def on_fire(t: Timer) -> None:
        fired.append(t)

    sched = TimerScheduler(on_fire=on_fire, store=store)
    sched.add(1, label="quick")  # 1-second timer
    await sched.stop()  # cancel before it can fire
    await asyncio.sleep(1.5)
    assert fired == []


async def test_scheduler_pre_render_fires_on_add(store):
    """Pre-render hook is called as a background task whenever a
    timer is added — the daemon uses this to render+cache the
    fire-time announcement WAV before fire_at, so the actual fire
    is a cache hit and audio plays instantly."""
    rendered: list[Timer] = []

    async def pre_render(t: Timer) -> None:
        rendered.append(t)

    sched = TimerScheduler(pre_render=pre_render, store=store)
    sched.add(60, label="laundry")
    # Pre-render task is fire-and-forget; give the loop a tick to
    # run it before asserting.
    await asyncio.sleep(0.02)
    assert len(rendered) == 1
    assert rendered[0].label == "laundry"
    await sched.stop()


async def test_scheduler_retains_pre_render_task_until_done(store):
    """The pre-render task stays referenced in a live set while in
    flight — an unreferenced task is GC-eligible mid-flight — and is
    discarded once it completes."""
    started = asyncio.Event()
    release = asyncio.Event()

    async def pre_render(t: Timer) -> None:
        started.set()
        await release.wait()

    sched = TimerScheduler(pre_render=pre_render, store=store)
    sched.add(60, label="laundry")
    await asyncio.wait_for(started.wait(), timeout=2.0)
    assert len(sched._prerender_tasks) == 1
    release.set()
    await asyncio.sleep(0.02)
    assert sched._prerender_tasks == set()
    await sched.stop()


async def test_scheduler_pre_render_fires_on_restored_timers(db_path):
    """When the daemon restarts and start() restores persisted
    timers, each restored timer also gets a pre-render — handles the
    case where the user switched providers between runs (cached
    cue's hash is now stale, must re-render in new voice)."""
    rendered: list[Timer] = []

    async def pre_render(t: Timer) -> None:
        rendered.append(t)

    with closing(TimerStore(db_path)) as previous_run:
        previous_run.add(Timer(
            id="restored1", label="dinner",
            fire_at=time.time() + 3600, total_seconds=3600,
            created_at=time.time(),
        ))

    sched = TimerScheduler(pre_render=pre_render, db_path=db_path)
    try:
        await sched.start()
        await asyncio.sleep(0.02)
        assert [t.id for t in rendered] == ["restored1"]
    finally:
        await sched.stop()
        sched._store.close()


async def test_scheduler_pre_render_failure_doesnt_abort_add(store):
    """A failing pre_render must not break timer scheduling — the
    fire-time fallback (synthesise on demand) still works."""
    fired: list[Timer] = []

    async def bad_pre_render(t: Timer) -> None:
        raise RuntimeError("simulated TTS outage")

    async def on_fire(t: Timer) -> None:
        fired.append(t)

    sched = TimerScheduler(
        on_fire=on_fire,
        pre_render=bad_pre_render,
        store=store,
    )
    sched.add(1, label="quick")
    # Pre-render task runs and explodes silently; timer still
    # fires its on_fire hook normally.
    await asyncio.wait_for(_wait_for(lambda: fired), timeout=2.5)
    assert len(fired) == 1
    await sched.stop()


async def test_scheduler_set_on_fire_after_construction(store):
    """Late-bound on_fire works — daemon constructs scheduler before
    WakeLoop, then wires the callback once WakeLoop exists."""
    fired: list[Timer] = []

    async def on_fire(t: Timer) -> None:
        fired.append(t)

    sched = TimerScheduler(store=store)  # no on_fire yet
    sched.add(1, label="quick")
    sched.set_on_fire(on_fire)
    await asyncio.wait_for(_wait_for(lambda: fired), timeout=2.5)
    assert len(fired) == 1
    await sched.stop()


# --- helpers ------------------------------------------------------


async def _wait_for(predicate, *, interval: float = 0.05) -> None:
    """Poll `predicate()` until truthy. Outer asyncio.wait_for caps
    overall wait time."""
    while not predicate():
        await asyncio.sleep(interval)
