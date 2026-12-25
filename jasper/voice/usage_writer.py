# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The voice daemon's spend ledger: reads from memory, writes from one thread."""
from __future__ import annotations

import asyncio
import logging
import sqlite3
import threading
import time
import uuid

from jasper.platform.log_event import log_event
from jasper.voice.usage import Pricing, UsageStore

logger = logging.getLogger("jasper.usage_writer")


class VoiceUsageStore(UsageStore):
    """An in-memory ledger that one thread loads from disk and saves to disk.

    jasper-voice is the only writer of the file, so memory stays complete once
    the first load is done; until then ``write_degraded`` is true. Only the
    event loop touches the memory ledger. The condition guards the unsaved
    rows and the deadline, never disk I/O.
    """

    # Units: days. Covers a calendar month and the rolling 24 hours.
    _MEMORY_DAYS = 32
    _DRAIN_SECONDS = 1.0

    def __init__(
        self, db_path: str, pricing: Pricing | None = None,
        *, pricing_overrides: dict | None = None,
    ) -> None:
        super().__init__(":memory:", pricing, pricing_overrides=pricing_overrides)
        self._condition = threading.Condition()
        self._dirty: dict[tuple[str, int], tuple] = {}
        self._loaded = asyncio.Event()
        self._write_error: str | None = None
        self._deadline: float | None = None
        self._thread = threading.Thread(
            target=self._write_loop, args=(db_path, asyncio.get_running_loop()),
            name="usage-writer", daemon=True,
        )

    @classmethod
    async def start(cls, db_path: str, **kwargs) -> VoiceUsageStore:
        store = cls(db_path, **kwargs)
        store._thread.start()
        try:
            # A locked file must not hold the daemon's start.
            async with asyncio.timeout(0.1):
                await store._loaded.wait()
        except TimeoutError:
            pass
        except asyncio.CancelledError:
            await store.aclose()
            raise
        return store

    def _new_row_id(self) -> int:
        # Memory does not hold every ID of the file, so AUTOINCREMENT could
        # reuse one. The file's own IDs are positive.
        return -2 - (uuid.uuid4().int & ((1 << 62) - 1))

    def _add_history(self, history: dict[str, list[tuple]]) -> None:
        if self._deadline is None:
            for table, rows in history.items():
                self._save_rows(table, rows)
            self._loaded.set()

    def _submit(self, table: str, row_id: int) -> None:
        values = self._row(table, row_id)
        if values is not None:
            with self._condition:
                self._dirty[table, row_id] = values
                self._condition.notify()

    def open_session(self, provider: str | None = None) -> int:
        self._prune_rows(self._MEMORY_DAYS)
        row_id = super().open_session(provider)
        self._submit("sessions", row_id)
        return row_id

    def _close_session_with_pricing(self, session_id, *args, **kwargs) -> float:
        cost = super()._close_session_with_pricing(session_id, *args, **kwargs)
        self._submit("sessions", session_id)
        return cost

    def record_billable_activity_open(self, provider: str, rate_per_hour_usd: float) -> None:
        super().record_billable_activity_open(provider, rate_per_hour_usd)
        for row_id in self._open_activity_ids():
            self._submit("connection_intervals", row_id)

    def record_billable_activity_close(self, *, seconds: float | None = None) -> None:
        rows = self._open_activity_ids()
        super().record_billable_activity_close(seconds=seconds)
        for row_id in rows:
            self._submit("connection_intervals", row_id)

    @property
    def write_degraded(self) -> bool:
        return bool(
            super().write_degraded or self._write_error or not self._loaded.is_set()
            or (not self._thread.is_alive() and (self._dirty or self._deadline is None))
        )

    async def aclose(self) -> None:
        with self._condition:
            self._deadline = time.monotonic() + self._DRAIN_SECONDS
            self._condition.notify()
        while self._thread.is_alive() and time.monotonic() < self._deadline + 0.1:
            await asyncio.sleep(0.01)
        if self._dirty:
            log_event(
                logger, "usage.drain_incomplete", pending=len(self._dirty),
                level=logging.WARNING,
            )
        self.close()

    def _write_loop(self, db_path: str, loop: asyncio.AbstractEventLoop) -> None:
        disk: UsageStore | None = None
        loaded = False
        try:
            while True:
                with self._condition:
                    self._condition.wait_for(
                        lambda: self._dirty or not loaded or self._deadline is not None,
                    )
                    item = next(iter(self._dirty.items()), None)
                    if self._deadline is not None and (
                        item is None or time.monotonic() >= self._deadline
                    ):
                        return
                try:
                    if disk is None:
                        disk = UsageStore(db_path, timeout=0.05)
                    if not loaded:
                        # Before the first save, an open interval in the file
                        # is one that a crash left behind.
                        disk.close_dangling_intervals()
                        history = disk._rows_of_last(self._MEMORY_DAYS)
                        loop.call_soon_threadsafe(self._add_history, history)
                        loaded = True
                    if item is not None:
                        key, values = item
                        disk._save_rows(key[0], [values])
                        with self._condition:
                            if self._dirty.get(key) is values:
                                del self._dirty[key]
                    if self._write_error is not None:
                        log_event(logger, "usage.write_recovered")
                    self._write_error = None
                except (sqlite3.Error, OSError) as exc:
                    if self._write_error is None:
                        log_event(logger, "usage.write_degraded", error_type=type(exc).__name__,
                                  level=logging.WARNING)
                    self._write_error = type(exc).__name__
                    with self._condition:
                        self._condition.wait(0.1)
        finally:
            if disk is not None:
                disk.close()
