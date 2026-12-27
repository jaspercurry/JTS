# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import asyncio
import os
import sqlite3
import time
from contextlib import closing

import pytest

from jasper.tools.timers import (
    Timer,
    TimerScheduler,
    TimerStore,
    announcement_text,
    human_duration,
)
from jasper.tools.timer import _cancel_confirm, _set_confirm, _update_confirm, make_timer_tools
from tests._async_wait import settle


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


@pytest.fixture
def db_path(tmp_path) -> str:
    return str(tmp_path / "timers.db")


@pytest.fixture
def store(db_path):
    with closing(TimerStore(db_path)) as store:
        yield store


def test_store_round_trip_across_new_connection(db_path):
    """A timer must survive a restart."""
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
        connect = sqlite3.connect
        monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: connect(*a, **{**kw, "timeout": 0}))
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
        await settle(5)
        added = sched.add(60)
        assert sched.list_active() == [added]
        assert sched.cancel(added.id)[0]
        await sched.stop()


async def test_scheduler_add_creates_timer_and_persists(store, db_path):
    sched = TimerScheduler(store=store)
    t = sched.add(60, label="laundry")
    assert t.label == "laundry"
    assert t.total_seconds == 60
    assert t.id  # uuid hex prefix
    # A fresh store on the same DB: add() must persist before it returns.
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
    remaining = sched.list_active()
    assert [t.label for t in remaining] == ["laundry"]
    await sched.stop()


async def test_scheduler_cancel_ambiguous_returns_matches_without_cancelling(store):
    sched = TimerScheduler(store=store)
    sched.add(60, label="pasta")
    sched.add(300, label="pasta")
    cancelled, matches = sched.cancel("pasta")
    assert cancelled is False
    assert len(matches) == 2
    assert len(sched.list_active()) == 2
    await sched.stop()


async def test_scheduler_cancel_by_id_prefix(store):
    sched = TimerScheduler(store=store)
    t = sched.add(60, label="pasta")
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
    sched = TimerScheduler(store=store)
    old = sched.add(300, label="pasta")
    updated, matches, new_timer = sched.update("pasta", 120)
    assert updated is True
    assert len(matches) == 1
    assert matches[0].id == old.id
    assert new_timer is not None
    assert new_timer.label == "pasta"
    assert new_timer.total_seconds == 120
    assert new_timer.id != old.id
    active = sched.list_active()
    assert len(active) == 1
    assert active[0].id == new_timer.id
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
    active = sched.list_active()
    assert len(active) == 1
    assert active[0].label == "pasta"
    assert active[0].total_seconds == 300
    await sched.stop()


async def test_scheduler_update_ambiguous_returns_matches_without_mutating(store):
    sched = TimerScheduler(store=store)
    sched.add(60, label="pasta")
    sched.add(300, label="pasta")
    updated, matches, new_timer = sched.update("pasta", 120)
    assert updated is False
    assert len(matches) == 2
    assert new_timer is None
    active = sched.list_active()
    assert len(active) == 2
    assert {t.total_seconds for t in active} == {60, 300}
    await sched.stop()


async def test_scheduler_update_rejects_non_positive_seconds_atomically(store):
    sched = TimerScheduler(store=store)
    original = sched.add(300, label="pasta")
    with pytest.raises(ValueError):
        sched.update("pasta", 0)
    with pytest.raises(ValueError):
        sched.update("pasta", -30)
    active = sched.list_active()
    assert len(active) == 1
    assert active[0].id == original.id
    assert active[0].total_seconds == 300
    await sched.stop()


async def test_scheduler_update_preserves_null_label(store):
    sched = TimerScheduler(store=store)
    old = sched.add(300)
    updated, _, new_timer = sched.update(old.id, 120)
    assert updated is True
    assert new_timer is not None
    assert new_timer.label is None
    assert new_timer.total_seconds == 120
    await sched.stop()


async def test_scheduler_update_old_task_does_not_fire(store):
    fired: list[Timer] = []

    async def on_fire(t: Timer) -> None:
        fired.append(t)

    sched = TimerScheduler(on_fire=on_fire, store=store)
    sched.add(1, label="quick")
    updated, _, new_timer = sched.update("quick", 60)
    assert updated is True
    # Past the old timer's fire_at.
    await asyncio.sleep(1.3)
    assert fired == [], (
        f"old timer fired despite being updated: {fired}"
    )
    active = sched.list_active()
    assert len(active) == 1
    assert active[0].id == new_timer.id
    await sched.stop()


async def test_scheduler_fires_callback_with_timer_record(store, db_path):
    """The row must go after the ring, or the next start() replays it."""
    fired: list[Timer] = []

    async def on_fire(t: Timer) -> None:
        fired.append(t)

    sched = TimerScheduler(on_fire=on_fire, store=store)
    t = sched.add(1, label="quick")
    await asyncio.wait_for(_wait_for(lambda: fired), timeout=2.5)
    assert len(fired) == 1
    assert fired[0].id == t.id
    assert fired[0].label == "quick"
    assert sched.list_active() == []
    s2 = TimerStore(db_path)
    assert s2.all() == []
    s2.close()
    await sched.stop()


@pytest.mark.parametrize(("late_sec", "rings"), [(60, True), (600, False)])
async def test_scheduler_start_rings_only_a_timer_that_is_a_little_late(
    store, late_sec, rings,
):
    """The daemon was down at the fire time. A pre-render is paid, so a
    dropped timer gets none."""
    calls: list[str] = []

    async def on_fire(t: Timer) -> None:
        calls.append("fire")

    async def pre_render(t: Timer) -> None:
        calls.append("pre_render")

    store.add(Timer(
        id="late1", label="stale", fire_at=time.time() - late_sec,
        total_seconds=60, created_at=time.time() - 1000,
    ))

    sched = TimerScheduler(on_fire=on_fire, pre_render=pre_render, store=store)
    await sched.start()
    await asyncio.sleep(0.1)
    assert calls == (["fire"] if rings else [])
    assert sched.list_active() == []
    assert store.all() == []
    await sched.stop()


@pytest.mark.parametrize("end", ["stop", "cancel"])
async def test_a_due_timer_that_waits_to_be_announced_is_still_the_persons(store, end):
    """It is listed as due and can be cancelled. A stop ends the wait, and the
    next start announces the timer."""
    waiting = asyncio.Event()

    async def wait_for_the_speaker(_t: Timer) -> None:
        waiting.set()
        await asyncio.Event().wait()

    sched = TimerScheduler(on_fire=wait_for_the_speaker, store=store)
    added = sched.add(1, label="pasta")
    task = sched._tasks[added.id]
    await asyncio.wait_for(waiting.wait(), timeout=2.5)
    [listed] = (await {f.__name__: f for f in make_timer_tools(sched)}["list_timers"]())["timers"]
    assert (listed["label"], listed["due"]) == ("pasta", True)

    if end == "cancel":
        assert sched.cancel("pasta")[0]
    else:
        await sched.stop()
    await asyncio.wait([task], timeout=1.0)
    assert task.cancelled()

    rang: list[str] = []

    async def on_fire(t: Timer) -> None:
        rang.append(t.id)

    restarted = TimerScheduler(on_fire=on_fire, store=store)
    await restarted.start()
    await asyncio.sleep(0.05)
    assert rang == ([] if end == "cancel" else [added.id])
    assert store.all() == []
    await restarted.stop()
    await sched.stop()


async def test_scheduler_start_restores_future_timers(store):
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


@pytest.mark.parametrize(("restored", "due_at", "rings_at"), [
    pytest.param(True, 1800, [1800], id="restored"),
    pytest.param(True, 0, [60], id="restored-a-little-late"),
    pytest.param(True, -300, [], id="restored-long-past"),
    pytest.param(False, 1800, [1800], id="new"),
])
async def test_a_clock_put_right_after_boot_moves_no_timer(
    store, monkeypatch, restored, due_at, rings_at,
):
    """The clock starts 600 s behind and is put right after 45 s. A restored
    timer rings at its time of day, or not at all when that is long past. A new
    one rings after its full duration."""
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
            id="abc", label=None, fire_at=1e9 + due_at, total_seconds=1800, created_at=1e9,
        ))
    sched = TimerScheduler(on_fire=on_fire, store=store)
    await sched.start()
    if not restored:
        sched.add(due_at)
    for _ in range(200):
        await real_sleep(0)
    await sched.stop()
    assert rang_at == rings_at
    assert store.all() == []


async def test_scheduler_stop_prevents_fire(store):
    fired: list[Timer] = []

    async def on_fire(t: Timer) -> None:
        fired.append(t)

    sched = TimerScheduler(on_fire=on_fire, store=store)
    sched.add(1, label="quick")
    await sched.stop()
    await asyncio.sleep(1.5)
    assert fired == []


async def test_scheduler_pre_render_fires_on_add(store):
    """The daemon renders the announcement before fire_at, so that it plays at once."""
    rendered: list[Timer] = []

    async def pre_render(t: Timer) -> None:
        rendered.append(t)

    sched = TimerScheduler(pre_render=pre_render, store=store)
    sched.add(60, label="laundry")
    await asyncio.sleep(0.02)
    assert len(rendered) == 1
    assert rendered[0].label == "laundry"
    await sched.stop()


async def test_scheduler_retains_pre_render_task_until_done(store):
    """The event loop holds only a weak reference, so a task that nothing refers to can be
    garbage collected before it ends."""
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
    """The user may have changed the provider between runs, so the cached cue has the old voice."""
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
    """At fire time the announcement is synthesised on demand instead."""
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
    await asyncio.wait_for(_wait_for(lambda: fired), timeout=2.5)
    assert len(fired) == 1
    await sched.stop()


async def test_scheduler_set_on_fire_after_construction(store):
    """The daemon makes the scheduler before WakeLoop, then wires the callback."""
    fired: list[Timer] = []

    async def on_fire(t: Timer) -> None:
        fired.append(t)

    sched = TimerScheduler(store=store)
    sched.add(1, label="quick")
    sched.set_on_fire(on_fire)
    await asyncio.wait_for(_wait_for(lambda: fired), timeout=2.5)
    assert len(fired) == 1
    await sched.stop()


async def _wait_for(predicate, *, interval: float = 0.05) -> None:
    while not predicate():
        await asyncio.sleep(interval)
