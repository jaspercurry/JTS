# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Opens the small writable databases that a daemon keeps on the SD card."""
from __future__ import annotations

import logging
import os
import sqlite3
from collections.abc import Callable
from pathlib import Path

from jasper.platform.log_event import log_event

logger = logging.getLogger(__name__)

_DISK_REFUSED = frozenset({
    sqlite3.SQLITE_BUSY, sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_FULL,
    sqlite3.SQLITE_IOERR, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_NOMEM,
    sqlite3.SQLITE_PERM, sqlite3.SQLITE_READONLY,
})


def _open(
    db_path: str, setup: Callable[[sqlite3.Connection], object], timeout: float,
) -> sqlite3.Connection:
    # isolation_level=None is autocommit.
    conn = sqlite3.connect(db_path, isolation_level=None, timeout=timeout)
    # One damaged letter must not cost the other rows.
    conn.text_factory = lambda raw: raw.decode("utf-8", errors="replace")
    try:
        setup(conn)
        if conn.execute("PRAGMA integrity_check(1)").fetchone() != ("ok",):
            raise sqlite3.DatabaseError("integrity check failed")
    except (sqlite3.Error, TypeError, ValueError):
        conn.close()
        raise
    return conn


def open_or_replace(
    db_path: str,
    setup: Callable[[sqlite3.Connection], object],
    *,
    timeout: float = 5.0,
) -> sqlite3.Connection:
    """An autocommit connection. A damaged file is deleted and a new one starts.

    ``setup`` creates the tables. It also reads the rows that must have a good
    type, because the integrity check does not look at that. A disk that refuses
    (busy, full, read-only) raises ``sqlite3.Error``: the rows in that file are
    still good.
    """
    os.makedirs(os.path.dirname(db_path) or ".", exist_ok=True)
    try:
        return _open(db_path, setup, timeout)
    except (sqlite3.Error, TypeError, ValueError) as e:
        # The low byte is the primary result code. Our own check sets none.
        if getattr(e, "sqlite_errorcode", 0) & 0xFF in _DISK_REFUSED:
            raise
        log_event(
            logger, "sqlite.store_replaced", level=logging.WARNING, path=db_path, error=e,
        )
    for suffix in ("", "-journal", "-wal", "-shm"):
        Path(db_path + suffix).unlink(missing_ok=True)
    return _open(db_path, setup, timeout)
