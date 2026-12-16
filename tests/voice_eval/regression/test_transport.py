# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Transport-tool regression scenarios — next_track, previous_track,
pause, get_now_playing.
"""
from __future__ import annotations

import pytest

from tests.voice_eval.regression._guards import playback_skip as _playback_skip


PASS_K = 3


def _assert_transport_outcome(call, *, trial: int, transcript_path) -> None:
    """Shared outcome check for the action verbs (next/previous/pause)."""
    if call.error:
        pytest.fail(
            f"[trial {trial}] tool raised: {call.error}. "
            f"See transcript: {transcript_path}",
        )
    res = call.result or {}
    ok = bool(res.get("ok"))
    nothing_playing = res.get("source") == "none" and bool(res.get("error"))
    assert ok or nothing_playing, (
        f"[trial {trial}] transport tool returned an unrecognised shape: "
        f"{res!r}. Expected either ok=True (dispatched) or "
        f"source='none' with an error (nothing playing). "
        f"See transcript: {transcript_path}"
    )


@pytest.mark.parametrize("trial", range(PASS_K))
async def test_skip_routes_to_next_track(harness, trial: int) -> None:
    """Asks 'skip this song' — the model must call `next_track`, NOT
    `spotify_play` (which would start a brand-new search) and NOT
    `resume`."""
    if _playback_skip():
        pytest.skip(
            "voice-eval: JASPER_VOICE_EVAL_SKIP_PLAYBACK=1 set — "
            "skipping playback-affecting scenario",
        )

    result = await harness.ask("skip this song")

    # 1. Trajectory — next_track, and nothing that would start a new
    # track instead.
    call = result.tool_call("next_track")
    assert call is not None, (
        f"[trial {trial}] model did not call next_track. "
        f"Tool calls observed: "
        f"{[r.name for r in result.tool_call_records] or 'none'}. "
        f"See transcript: {result.transcript_path}"
    )
    assert result.tool_call("spotify_play") is None, (
        f"[trial {trial}] model called spotify_play on a 'skip' utterance "
        f"— it should advance the current queue via next_track, not start "
        f"a new search. See transcript: {result.transcript_path}"
    )

    # 2. Outcome — coherent shape (dispatched or nothing-playing).
    _assert_transport_outcome(call, trial=trial, transcript_path=result.transcript_path)


@pytest.mark.parametrize("trial", range(PASS_K))
async def test_go_back_routes_to_previous_track(harness, trial: int) -> None:
    """Asks 'go back to the last song' — the model must call
    `previous_track`."""
    if _playback_skip():
        pytest.skip(
            "voice-eval: JASPER_VOICE_EVAL_SKIP_PLAYBACK=1 set — "
            "skipping playback-affecting scenario",
        )

    result = await harness.ask("go back to the last song")

    # 1. Trajectory
    call = result.tool_call("previous_track")
    assert call is not None, (
        f"[trial {trial}] model did not call previous_track. "
        f"Tool calls observed: "
        f"{[r.name for r in result.tool_call_records] or 'none'}. "
        f"See transcript: {result.transcript_path}"
    )

    # 2. Outcome
    _assert_transport_outcome(call, trial=trial, transcript_path=result.transcript_path)


@pytest.mark.parametrize("trial", range(PASS_K))
async def test_pause_routes_to_pause(harness, trial: int) -> None:
    """Asks 'pause the music' — the model must call `pause`."""
    if _playback_skip():
        pytest.skip(
            "voice-eval: JASPER_VOICE_EVAL_SKIP_PLAYBACK=1 set — "
            "skipping playback-affecting scenario",
        )

    result = await harness.ask("pause the music")

    # 1. Trajectory — pause, not resume (the opposite verb).
    call = result.tool_call("pause")
    assert call is not None, (
        f"[trial {trial}] model did not call pause. "
        f"Tool calls observed: "
        f"{[r.name for r in result.tool_call_records] or 'none'}. "
        f"See transcript: {result.transcript_path}"
    )
    assert result.tool_call("resume") is None, (
        f"[trial {trial}] model called resume on a 'pause' utterance — "
        f"opposite verb. See transcript: {result.transcript_path}"
    )

    # 2. Outcome
    _assert_transport_outcome(call, trial=trial, transcript_path=result.transcript_path)


@pytest.mark.parametrize("trial", range(PASS_K))
async def test_whats_playing_routes_to_get_now_playing(harness, trial: int) -> None:
    """Asks 'what's playing right now?' — the model must call
    `get_now_playing`."""
    if _playback_skip():
        pytest.skip(
            "voice-eval: JASPER_VOICE_EVAL_SKIP_PLAYBACK=1 set — "
            "skipping playback-affecting scenario",
        )

    result = await harness.ask("what's playing right now?")

    # 1. Trajectory
    call = result.tool_call("get_now_playing")
    assert call is not None, (
        f"[trial {trial}] model did not call get_now_playing. "
        f"Tool calls observed: "
        f"{[r.name for r in result.tool_call_records] or 'none'}. "
        f"See transcript: {result.transcript_path}"
    )
    if call.error:
        pytest.fail(
            f"[trial {trial}] tool raised: {call.error}. "
            f"See transcript: {result.transcript_path}",
        )

    # 2. Outcome — the metadata shape is always present (the tool
    # returns empty strings, not a missing key, when idle).
    res = call.result or {}
    for key in ("title", "artist", "album", "source"):
        assert key in res, (
            f"[trial {trial}] get_now_playing result missing '{key}': "
            f"{res!r}. See transcript: {result.transcript_path}"
        )
