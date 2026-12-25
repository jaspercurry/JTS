# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Read a wake-event row back for a test."""

from __future__ import annotations

from typing import Any

from jasper.voice.wake_events import WakeEventStore


async def read_event(store: WakeEventStore, event_id: str) -> dict[str, Any] | None:
    """The row, read after every operation that the store already accepted."""

    def select() -> dict[str, Any] | None:
        cur = store._conn.execute(  # type: ignore[union-attr]
            "SELECT * FROM wake_events WHERE event_id = ?", (event_id,),
        )
        row = cur.fetchone()
        return dict(zip((d[0] for d in cur.description), row)) if row else None

    return await store._result(select)
