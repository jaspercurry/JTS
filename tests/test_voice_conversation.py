# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""How a voice turn closes once the answer has played."""
from __future__ import annotations

import asyncio
import time
from unittest.mock import AsyncMock

import pytest

from jasper.voice._base import BaseLiveTurn
from jasper.voice.turn_lifecycle import State
from jasper.voice.turn_playback import PlaybackReport, play_responses
from jasper.voice.session import AudioOutChunk
from tests._live_turn_fake import FakeLiveTurn
from tests._playout import FakeTts
from tests._wake_loop import wake_loop_for_tests
from tests.usage_store_fixtures import FakeUsageStore


def answered_loop(tts=None):
    loop = wake_loop_for_tests(usage_store=FakeUsageStore(), tts=tts)
    loop._turns.state = State.SESSION
    loop._turns.turn = FakeLiveTurn(chunks_received=1)
    loop._turns.session_id = 7
    loop._turns.input.speech_seen = True
    loop._turns.playback_report.accepted_audio = True
    return loop


async def test_endpointed_answer_closes_the_turn_once_playout_drains():
    """No host follow-up window survives: see ADR-0292."""
    loop = answered_loop()
    old = loop._turns.turn
    finish = AsyncMock()
    loop._assistant_output.finish_turn_episode = finish
    ended = AsyncMock()
    loop._peering.session_ended = ended
    await loop._turns.finish_response("ended")
    assert loop._turns.state is State.WAKE
    assert old.release_calls == 1
    assert loop._usage_store.close_calls == 1
    finish.assert_awaited_once()
    ended.assert_awaited_once_with("ended")
    await loop._cancel_fire_and_forget_tasks()


@pytest.mark.parametrize("input_ended", [False, True])
async def test_the_hang_up_chirp_is_written_ahead_of_the_teardown_behind_it(input_ended):
    """The teardown runs behind the cue, not in front of it."""
    order: list[str] = []
    chirped = asyncio.Event()

    def note(call: str) -> None:
        order.append(call)
        if call == "write_segment":
            chirped.set()

    async def teardown(_reason):
        order.append("teardown")
        try:
            await asyncio.wait_for(chirped.wait(), timeout=0.25)
        except TimeoutError:
            order.append("still_silent")

    async def release():
        order.append("release")

    async def restore():
        order.append("unduck")

    tts = FakeTts(on_call=note)
    loop = answered_loop(tts=tts)
    loop._turns.turn = FakeLiveTurn(bytes_sent=3200)
    loop._turns.playback_report.accepted_audio = False
    loop._turns.input.ended = input_ended
    loop._turns._play_cue = AsyncMock()
    loop._peering.session_ended = teardown
    loop._turns.turn.release = release
    loop._assistant_output.ducker.restore = restore
    loop._turns.output_episode = await loop._assistant_output.begin_turn_episode(None)
    await loop._turns.end("barge_in")
    assert tts.writes == [loop._assistant_output._chirp_off_pcm]
    loop._turns._play_cue.assert_not_awaited()
    assert loop._turns.silent_responses_session == 0
    assert "still_silent" not in order
    chirp = order.index("write_segment")
    assert chirp < order.index("release")
    assert chirp < order.index("unduck")
    await loop._cancel_fire_and_forget_tasks()


async def test_playout_acceptance_updates_after_the_first_answer():
    turn = BaseLiveTurn(conn=None, started_at=time.monotonic())  # type: ignore[arg-type]
    turn._enqueue_audio(AudioOutChunk(b"\x00\x40" * 120))
    turn._audio_q.put_nowait(None)
    report = PlaybackReport(accepted_audio=True)
    started = time.monotonic()
    await play_responses(turn, FakeTts(), report=report)
    assert report.last_accepted_at >= started


@pytest.mark.parametrize("reason", ["response_stalled", "playout_stalled"])
async def test_stalled_conversation_plays_one_failure_cue(reason):
    tts = FakeTts()
    loop = answered_loop(tts=tts)
    cue = AsyncMock()
    loop._turns._play_cue = cue
    loop._turns.output_episode = await loop._assistant_output.begin_turn_episode(None)
    await loop._turns.end(reason)
    cue.assert_awaited_once()
    assert not tts.writes
    assert tts.flush_calls == 1
    await loop._cancel_fire_and_forget_tasks()
