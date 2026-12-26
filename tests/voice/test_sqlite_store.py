# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import os
import sqlite3
from contextlib import closing

import pytest

from jasper.platform.sqlite_store import open_or_replace
from jasper.voice.conversation_history import ConversationStore
from jasper.voice.usage import UsageStore
from jasper.voice.wake_events import WakeEventStore


def _notes(conn: sqlite3.Connection) -> None:
    conn.execute("CREATE TABLE IF NOT EXISTS notes (body TEXT)")


def _open_wake_events(path) -> None:
    store = WakeEventStore(str(path.parent), max_audio_bytes=0)
    store.open()
    store.close()


@pytest.mark.parametrize("name, open_store", [
    pytest.param("history.db", lambda p: ConversationStore(str(p)).close(), id="history"),
    pytest.param("usage.db", lambda p: UsageStore(str(p)).close(), id="usage"),
    pytest.param("wake-events.sqlite3", _open_wake_events, id="wake-events"),
])
@pytest.mark.parametrize("page", [0, -1], ids=["header", "last-page"])
def test_each_voice_store_starts_again_after_damage(tmp_path, name, open_store, page):
    path = tmp_path / name
    open_store(path)
    size = os.path.getsize(path)
    with open(path, "r+b") as f:
        f.seek(0 if page == 0 else size - 4096)
        f.write(b"\xff" * 4096)

    open_store(path)

    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)


def test_a_disk_that_refuses_keeps_the_rows(tmp_path):
    path = str(tmp_path / "notes.db")
    with closing(open_or_replace(path, _notes)) as conn:
        conn.execute("INSERT INTO notes VALUES ('keep')")
        with closing(sqlite3.connect(path)) as other:
            other.execute("BEGIN EXCLUSIVE")
            with pytest.raises(sqlite3.OperationalError):
                open_or_replace(path, _notes, timeout=0)
    with closing(open_or_replace(path, _notes)) as conn:
        assert conn.execute("SELECT body FROM notes").fetchall() == [("keep",)]
