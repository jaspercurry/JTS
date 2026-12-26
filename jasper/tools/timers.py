# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Timer scheduler with SQLite persistence.

On startup, future timers are restored to in-memory asyncio tasks; timers whose
`fire_at` passed during downtime are dropped (logged) so the speaker does not
replay "your 6 a.m. alarm" at 6:05 after a restart.

Announcement is delegated to an `on_fire` callback, so this module stays free of
cue / TTS / duck / wake-state dependencies.
"""
from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
import time
import uuid
from dataclasses import dataclass
from typing import Awaitable, Callable

from jasper.platform.log_event import log_event

logger = logging.getLogger("jasper.timers")


DEFAULT_DB_PATH = "/var/lib/jasper/timers.db"
_DISK_REFUSED = frozenset({
    sqlite3.SQLITE_BUSY, sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_FULL,
    sqlite3.SQLITE_IOERR, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_NOMEM,
    sqlite3.SQLITE_PERM, sqlite3.SQLITE_READONLY,
})


@dataclass
class Timer:
    id: str
    label: str | None
    fire_at: float           # absolute unix timestamp
    total_seconds: int       # original duration the user requested
    created_at: float

    @property
    def remaining_seconds(self) -> int:
        return max(0, int(self.fire_at - time.time()))


def human_duration(seconds: int) -> str:
    """A natural-language phrase for TTS: ``3661`` -> ``'1 hour, 1 minute, and
    1 second'``."""
    if seconds < 0:
        seconds = 0
    if seconds < 60:
        return f"{seconds} second" + ("s" if seconds != 1 else "")
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    parts: list[str] = []
    if h:
        parts.append(f"{h} hour" + ("s" if h != 1 else ""))
    if m:
        parts.append(f"{m} minute" + ("s" if m != 1 else ""))
    if s:
        parts.append(f"{s} second" + ("s" if s != 1 else ""))
    if len(parts) == 1:
        return parts[0]
    if len(parts) == 2:
        return f"{parts[0]} and {parts[1]}"
    return f"{', '.join(parts[:-1])}, and {parts[-1]}"


class TimerStore:
    """Single-threaded: the asyncio scheduler is the only caller."""

    def __init__(self, db_path: str = DEFAULT_DB_PATH):
        try:
            os.makedirs(os.path.dirname(db_path) or ".", exist_ok=True)
            if not self._open(db_path):
                log_event(
                    logger, "timers.store_replaced", level=logging.WARNING, path=db_path,
                )
                self.close()
                os.unlink(db_path)
                self._open(db_path)
        except (OSError, sqlite3.Error) as e:
            # Voice must start. New timers ring, but a restart loses them.
            log_event(
                logger, "timers.store_in_memory", level=logging.WARNING,
                path=db_path, error=e,
            )
            self._open(":memory:")

    def _open(self, db_path: str) -> bool:
        """False when the file is damaged. A busy, read-only or full disk raises
        instead: the timers in that file are still good."""
        # isolation_level=None is autocommit.
        self._conn = sqlite3.connect(db_path, isolation_level=None)
        try:
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS timers ("
                "  id TEXT PRIMARY KEY,"
                "  label TEXT,"
                "  fire_at REAL NOT NULL,"
                "  total_seconds INTEGER NOT NULL,"
                "  created_at REAL NOT NULL"
                ")"
            )
            # The check reads every page. It does not read the text or the types.
            self.all()
            return self._conn.execute("PRAGMA integrity_check(1)").fetchone() == ("ok",)
        except sqlite3.Error as e:
            # The low byte is the primary result code. The sqlite3 module sets
            # none on its own errors, such as text that is not UTF-8.
            if getattr(e, "sqlite_errorcode", 0) & 0xFF in _DISK_REFUSED:
                raise
            return False
        except (TypeError, ValueError):
            return False

    def _write(self, sql: str, params: tuple) -> None:
        """A disk that refuses the write must not stop a timer: it still rings,
        and only a restart shows the old rows."""
        try:
            self._conn.execute(sql, params)
        except sqlite3.Error as e:
            log_event(
                logger, "timers.store_write_failed", level=logging.WARNING, error=e,
            )

    def add(self, timer: Timer) -> None:
        self._write(
            "INSERT INTO timers (id, label, fire_at, total_seconds, "
            "created_at) VALUES (?, ?, ?, ?, ?)",
            (
                timer.id, timer.label, timer.fire_at,
                timer.total_seconds, timer.created_at,
            ),
        )

    def remove(self, timer_id: str) -> None:
        self._write("DELETE FROM timers WHERE id = ?", (timer_id,))

    def all(self) -> list[Timer]:
        rows = self._conn.execute(
            "SELECT id, label, fire_at, total_seconds, created_at "
            "FROM timers ORDER BY fire_at"
        ).fetchall()
        return [
            Timer(
                id=r[0], label=r[1], fire_at=float(r[2]),
                total_seconds=int(r[3]), created_at=float(r[4]),
            )
            for r in rows
        ]

    def close(self) -> None:
        try:
            self._conn.close()
        except sqlite3.Error:
            pass


class TimerScheduler:
    """Owns the asyncio task of each active timer and the SQLite store.

    `on_fire(timer)` runs when a timer's deadline elapses. Its errors are caught
    and logged; they don't abort the scheduler.
    """

    def __init__(
        self,
        on_fire: Callable[[Timer], Awaitable[None]] | None = None,
        pre_render: Callable[[Timer], Awaitable[None]] | None = None,
        *,
        store: TimerStore | None = None,
        db_path: str = DEFAULT_DB_PATH,
    ):
        self._on_fire = on_fire
        self._pre_render = pre_render
        self._store = store if store is not None else TimerStore(db_path)
        self._timers: dict[str, Timer] = {}
        self._tasks: dict[str, asyncio.Task] = {}
        self._prerender_tasks: set[asyncio.Task] = set()
        self._started = False

    def set_on_fire(
        self, on_fire: Callable[[Timer], Awaitable[None]] | None,
    ) -> None:
        """The daemon builds the scheduler before its announcer exists."""
        self._on_fire = on_fire

    def set_pre_render(
        self, pre_render: Callable[[Timer], Awaitable[None]] | None,
    ) -> None:
        """Wire the background callback that runs for each added or restored
        timer. It lets the daemon cache the announcement WAV ahead of time, so
        the fire has no synthesis latency. Its errors are caught and logged."""
        self._pre_render = pre_render

    async def start(self) -> None:
        """Restore persisted timers; drop those whose `fire_at` passed during
        downtime."""
        if self._started:
            return
        self._started = True
        now = time.time()
        for t in self._store.all():
            if t.fire_at <= now:
                logger.info(
                    "timer: dropping expired timer id=%s label=%r "
                    "(fire_at was %.0fs ago — daemon was down at fire time)",
                    t.id, t.label, now - t.fire_at,
                )
                self._store.remove(t.id)
                continue
            self._timers[t.id] = t
            self._tasks[t.id] = asyncio.create_task(
                self._run(t, restored=True), name=f"timer-{t.id}",
            )
            self._kick_pre_render(t)
            logger.info(
                "timer: restored id=%s label=%r remaining=%ds",
                t.id, t.label, t.remaining_seconds,
            )

    async def stop(self) -> None:
        """Persisted records remain, so the next `start()` restores them.
        Idempotent."""
        for task in list(self._tasks.values()):
            task.cancel()
        for task in list(self._tasks.values()):
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        self._tasks.clear()
        self._started = False

    def add(self, seconds: int, label: str | None = None) -> Timer:
        """Raises ValueError on non-positive duration."""
        seconds = int(seconds)
        if seconds <= 0:
            raise ValueError(
                f"timer duration must be positive, got {seconds}"
            )
        now = time.time()
        timer = Timer(
            id=uuid.uuid4().hex[:8],
            label=label.strip() if label and label.strip() else None,
            fire_at=now + seconds,
            total_seconds=seconds,
            created_at=now,
        )
        self._store.add(timer)
        self._timers[timer.id] = timer
        self._tasks[timer.id] = asyncio.create_task(
            self._run(timer), name=f"timer-{timer.id}",
        )
        self._kick_pre_render(timer)
        logger.info(
            "timer: added id=%s label=%r duration=%ds",
            timer.id, timer.label, timer.total_seconds,
        )
        return timer

    def _kick_pre_render(self, timer: Timer) -> None:
        if self._pre_render is None:
            return

        async def _wrapped() -> None:
            try:
                await self._pre_render(timer)  # type: ignore[misc]
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                logger.warning(
                    "timer pre_render failed (id=%s): %s",
                    timer.id, e,
                )

        # An unreferenced asyncio.Task is GC-eligible mid-flight, which can
        # silently drop the pre-render.
        task = asyncio.create_task(
            _wrapped(), name=f"timer-prerender-{timer.id}",
        )
        self._prerender_tasks.add(task)
        task.add_done_callback(self._prerender_tasks.discard)

    def list_active(self) -> list[Timer]:
        """Soonest first."""
        return sorted(self._timers.values(), key=lambda t: t.fire_at)

    def cancel(self, query: str) -> "tuple[bool, list[Timer]]":
        """Cancel a timer by id or label. Returns ``(cancelled, matches)``;
        `cancelled` is False when several match, so the caller can
        disambiguate.

        Match precedence: exact id, exact label (case-insensitive), id prefix,
        label substring (case-insensitive). The first rule that matches at all
        decides."""
        query = (query or "").strip()
        if not query:
            return False, []
        q_lower = query.lower()

        if query in self._timers:
            t = self._timers[query]
            self._cancel_one(t)
            return True, [t]

        matched = [
            t for t in self._timers.values()
            if t.label and t.label.lower() == q_lower
        ]
        if matched:
            if len(matched) == 1:
                self._cancel_one(matched[0])
                return True, matched
            return False, matched

        matched = [
            t for t in self._timers.values() if t.id.startswith(query)
        ]
        if matched:
            if len(matched) == 1:
                self._cancel_one(matched[0])
                return True, matched
            return False, matched

        matched = [
            t for t in self._timers.values()
            if t.label and q_lower in t.label.lower()
        ]
        if matched and len(matched) == 1:
            self._cancel_one(matched[0])
            return True, matched
        return False, matched

    def _cancel_one(self, timer: Timer) -> None:
        task = self._tasks.pop(timer.id, None)
        if task is not None:
            task.cancel()
        self._timers.pop(timer.id, None)
        self._store.remove(timer.id)
        logger.info(
            "timer: cancelled id=%s label=%r", timer.id, timer.label,
        )

    def update(
        self, query: str, new_seconds: int,
    ) -> "tuple[bool, list[Timer], Timer | None]":
        """Atomically change an existing timer's duration, counted from now.

        Same match precedence as `cancel`. Returns ``(updated, matches,
        new_timer)``; an ambiguous or missing match mutates nothing. Raises
        ValueError if `new_seconds` is not positive, BEFORE any mutation.

        The new timer keeps the label but gets a fresh id and `created_at`."""
        new_seconds = int(new_seconds)
        if new_seconds <= 0:
            raise ValueError(
                f"timer duration must be positive, got {new_seconds}"
            )
        cancelled, matches = self.cancel(query)
        if not cancelled:
            return False, matches, None
        old = matches[0]
        new_timer = self.add(new_seconds, label=old.label)
        return True, [old], new_timer

    async def _run(self, timer: Timer, *, restored: bool = False) -> None:
        try:
            # The Pi has no battery clock: after a power cut the time sync can
            # move the clock under a restored timer. A new timer is a duration.
            while restored and timer.fire_at - time.time() > 30:
                await asyncio.sleep(30)
            remaining = max(0.0, timer.fire_at - time.time())
            await asyncio.sleep(remaining)
        except asyncio.CancelledError:
            return
        # Pop state FIRST so a concurrent cancel() is a no-op rather than a race
        # against the in-flight announcement.
        self._timers.pop(timer.id, None)
        self._tasks.pop(timer.id, None)
        self._store.remove(timer.id)
        if self._on_fire is None:
            logger.warning(
                "timer fired but no on_fire callback wired — silent "
                "fire id=%s label=%r", timer.id, timer.label,
            )
            return
        try:
            await self._on_fire(timer)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            logger.warning(
                "timer on_fire callback failed (id=%s): %s",
                timer.id, e,
            )


def announcement_text(timer: Timer) -> str:
    """An unlabelled timer says the duration in noun form ("Your timer for 5
    minutes is up"): "Your 1-hour and 30-minute timer is up" reads worse."""
    if timer.label:
        return f"Your {timer.label} timer is up."
    return f"Your timer for {human_duration(timer.total_seconds)} is up."
