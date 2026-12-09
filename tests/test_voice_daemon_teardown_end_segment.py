# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Regression: _end_turn must finalize the assistant TTS segment.
"""

from __future__ import annotations

import asyncio

import pytest

from tests._live_turn_fake import FakeLiveTurn as _FakeTurn
from tests._playout import FakeTts
from tests._wake_loop import wake_loop_for_tests
from tests.usage_store_fixtures import FakeUsageStore


def _make_wakeloop(tts: FakeTts):
    from jasper.voice.turn_lifecycle import State

    class _Noop:
        def resume(self):
            return None

    class _AsyncNoop:
        async def restore(self):
            return None

    wl = wake_loop_for_tests(
        volume_coordinator=_Noop(), ducker=_AsyncNoop(), tts=tts,
        usage_store=FakeUsageStore(), content_activity=_Noop(),
    )
    wl._turns.state = State.SESSION
    wl._turns.turn = _FakeTurn()
    wl._turns.session_id = 7
    wl._turns.bg_tasks = set()
    wl._turns.input.speech_seen = True
    wl._turns.input.max_silero_aec = 0.0
    wl._turns.input.silero_aec_armed_at_ms = None
    wl._turns.input.ended = False
    wl._turns.ending = False

    async def _noop_stage(_stage):
        await asyncio.sleep(0)

    async def _noop_outcome(_outcome, _detail=None):
        return None

    async def _noop_peering(_reason):
        return None

    async def _noop_chirp(*, going_on):
        return None

    wl._wake_telemetry.stage = _noop_stage
    wl._wake_telemetry.outcome = _noop_outcome
    wl._peering.session_ended = _noop_peering
    wl._play_listening_chirp = _noop_chirp
    return wl


async def _teardown_owning_output(wl, reason: str = "ended") -> None:
    """A real turn always holds the output episode `_end_turn_inner` guards
    its stream writes on, `end_segment` among them; a fixture without one
    would satisfy the counts below by never reaching the call."""
    wl._turns.output_episode = await wl._output_gate.begin_turn()
    await wl._turns.end(reason)


def test_teardown_calls_end_segment_once():
    """Teardown finalizes the TTS segment after cancelling playback.
    """
    tts = FakeTts()
    wl = _make_wakeloop(tts)

    asyncio.run(_teardown_owning_output(wl))

    assert tts.end_segment_calls == 1


@pytest.mark.parametrize(
    "reason, flushes",
    [("ended", 0), ("playback_failed", 1)],
)
def test_teardown_drops_the_queued_tail_only_when_it_must_not_be_heard(reason, flushes):
    tts = FakeTts()
    wl = _make_wakeloop(tts)

    asyncio.run(_teardown_owning_output(wl, reason))

    assert tts.flush_calls == flushes
    assert tts.end_segment_calls == 1


def test_teardown_survives_end_segment_failure():
    """A failing end_segment (e.g. fan-in socket gone) must not abort
    the rest of teardown: usage row still closes, state flips to WAKE."""
    from jasper.voice.turn_lifecycle import State

    tts = FakeTts(end_segment_error=OSError("fan-in socket gone"))
    wl = _make_wakeloop(tts)

    asyncio.run(_teardown_owning_output(wl))

    assert tts.end_segment_calls == 1
    assert wl._usage_store.close_calls == 1
    assert wl._turns.state is State.WAKE
    assert wl._turns.turn is None
