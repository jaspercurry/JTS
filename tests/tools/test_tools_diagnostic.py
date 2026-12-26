# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The LLM-facing shape of `jasper.tools.diagnostic`; tests/voice/test_wake_events.py covers
the store."""
from __future__ import annotations

from contextlib import closing
from pathlib import Path
import sqlite3

import pytest

from jasper.tools.diagnostic import make_diagnostic_tools
from jasper.voice.wake_events import WakeEventStore
from tests._wake_events import read_event


@pytest.fixture
def store(tmp_path: Path):
    s = WakeEventStore(tmp_path)
    s.open()
    yield s
    s.close()


def _get_tool(fns):
    assert len(fns) == 1, (
        "make_diagnostic_tools should expose exactly one tool today "
        "(flag_recent_issue). If/when this grows, update this fixture."
    )
    fn = fns[0]
    assert callable(fn)
    return fn


def test_factory_returns_empty_when_store_is_none():
    """With no store, the model would confirm a flag that nothing keeps."""
    assert make_diagnostic_tools(None) == []


def test_factory_returns_tool_when_store_is_open(store: WakeEventStore):
    fns = make_diagnostic_tools(store)
    assert len(fns) == 1
    assert fns[0].__name__ == "flag_recent_issue"


async def _seed_events(store: WakeEventStore, ids_and_ts: list[tuple[str, str]]):
    """Sets the timestamps directly: back-to-back begin_event calls can share a
    millisecond."""
    for event_id, ts in ids_and_ts:
        await store.begin_event(
            event_id=event_id,
            trigger_kind="fire_aec_on",
            peak_score_aec_on=0.85,
            threshold=0.5,
            wake_model="jarvis_v2.onnx",
        )
        await read_event(store, event_id)
        with closing(sqlite3.connect(store._db_path, isolation_level=None)) as conn:
            conn.execute("UPDATE wake_events SET ts_utc = ? WHERE event_id = ?", (ts, event_id))


async def test_flag_tool_returns_success_with_canonical_spoken_response(
    store: WakeEventStore,
):
    """The owner picked this exact wording."""
    await _seed_events(store, [
        ("evt-prior", "2026-05-23T19:00:00+00:00"),
        ("evt-flag",  "2026-05-23T19:00:05+00:00"),
    ])
    fn = _get_tool(make_diagnostic_tools(store))
    result = await fn(reason="cut me off")
    assert result == {
        "spoken_response": "Got it, I flagged it.",
        "success": True,
        "flagged_event_id": "evt-prior",
    }


async def test_flag_tool_triggers_flight_recorder_dump_on_success(
    store: WakeEventStore, monkeypatch,
):
    """The dump keeps the DEBUG context of what the user just noticed."""
    from jasper.platform import flight_recorder
    dumps: list[str] = []
    monkeypatch.setattr(
        flight_recorder, "dump",
        lambda reason="manual": dumps.append(reason) or 0,
    )
    await _seed_events(store, [
        ("evt-prior", "2026-05-23T19:00:00+00:00"),
        ("evt-flag",  "2026-05-23T19:00:05+00:00"),
    ])
    fn = _get_tool(make_diagnostic_tools(store))
    result = await fn(reason="cut me off")
    assert result["success"] is True
    assert dumps == ["voice_flagged"]


async def test_flag_tool_returns_failure_when_no_prior_event(
    store: WakeEventStore,
):
    """The first wake after a boot: only the flag event itself exists."""
    await _seed_events(store, [
        ("evt-only", "2026-05-23T19:00:00+00:00"),
    ])
    fn = _get_tool(make_diagnostic_tools(store))
    result = await fn(reason="testing")
    assert result["success"] is False
    assert result["flagged_event_id"] == ""
    assert result["spoken_response"] == "There's no recent event to flag yet."


async def test_flag_tool_fail_soft_on_store_error(store: WakeEventStore):
    """A telemetry failure must not silence the speaker (docs/extensibility.md)."""
    async def _boom(_reason):
        raise RuntimeError("disk full")
    store.record_flag = _boom  # type: ignore[assignment]

    fn = _get_tool(make_diagnostic_tools(store))
    result = await fn(reason="anything")
    assert result["success"] is False
    assert result["flagged_event_id"] == ""
    assert "isn't available" in result["spoken_response"]


async def test_flag_tool_passes_reason_through_to_store(
    store: WakeEventStore,
):
    """Offline review needs the user's own words."""
    await _seed_events(store, [
        ("evt-prior", "2026-05-23T19:00:00+00:00"),
        ("evt-flag",  "2026-05-23T19:00:05+00:00"),
    ])
    fn = _get_tool(make_diagnostic_tools(store))
    await fn(reason="you fired on the TV again")
    row = await read_event(store, "evt-prior")
    assert row["label"] == "voice_flagged"
    assert "you fired on the TV again" in row["label_notes"]
