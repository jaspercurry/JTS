# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import asyncio
import logging
import time
from types import SimpleNamespace

import pytest

from jasper.voice.session import AudioOutChunk, TurnUsage
from jasper.voice.turn_playback import PRE_RESPONSE_CAPPED_REASON, PlaybackReport
from tests._cue_spy import SpyCues as _SpyCues
from tests._live_turn_fake import silent_frame
from tests._log_events import event_field_maps, event_fields, event_records
from tests._wake_loop import _UNSET, wake_loop_for_tests


class _SpyTurn:
    continuous_input = False

    def __init__(self) -> None:
        self.send_audio_calls = 0
        self.end_input_calls = 0

    async def send_audio(self, _data) -> None:
        self.send_audio_calls += 1

    async def end_input(self) -> None:
        self.end_input_calls += 1


class _SilentVad:
    def __init__(self, score: float = 0.0) -> None:
        self.score = score
        self.predict_calls = 0

    def predict(self, _frame) -> float:
        self.predict_calls += 1
        return self.score

    def reset(self) -> None:
        return None


def _session_loop(*, manual: bool, elapsed: float = 1.0, idle_timeout: int = 20):
    from jasper.voice.turn_lifecycle import State

    wl = wake_loop_for_tests()
    wl._cfg.idle_timeout_sec = idle_timeout
    wl._turns.state = State.SESSION
    wl._turns.turn = _SpyTurn()
    wl._vad = _SilentVad()
    wl._turns.bg_tasks = set()
    wl._turns.input.ended = False
    wl._turns.barge_in_active = False
    wl._turns.input.manual = manual
    wl._push_to_talk.active_source = "wiim_remote_2" if manual else None
    wl._turns.input.started_at = asyncio.get_event_loop().time() - elapsed
    return wl


async def test_mid_hold_silence_does_not_end_input_on_a_button_turn():
    """The button is still down, so no pause may close the user's input."""
    from jasper.voice.speech_activity import END_OF_UTTERANCE_SILENCE_SEC

    wl = _session_loop(manual=True)
    now = asyncio.get_event_loop().time()
    wl._turns.input.speech_seen = True
    wl._turns.input.speech.silence_started_at = now - (END_OF_UTTERANCE_SILENCE_SEC + 0.5)

    await wl._handle_session_frame(silent_frame())

    assert wl._turns.turn.end_input_calls == 0
    assert wl._turns.input.ended is False
    # No endpointer, but the audio still goes to the provider.
    assert wl._turns.turn.send_audio_calls == 1
    assert wl._vad.predict_calls == 0


async def test_mid_hold_silence_DOES_end_input_without_the_bypass():
    """The control for the test above: the same frame, without the button."""
    from jasper.voice.speech_activity import END_OF_UTTERANCE_SILENCE_SEC

    wl = _session_loop(manual=False)
    now = asyncio.get_event_loop().time()
    wl._turns.input.speech_seen = True
    wl._turns.input.speech.silence_started_at = now - (END_OF_UTTERANCE_SILENCE_SEC + 0.5)

    await wl._handle_session_frame(silent_frame())

    assert wl._turns.turn.end_input_calls == 1
    assert wl._turns.input.ended is True


async def test_no_speech_abort_does_not_fire_on_a_button_turn():
    """Without a wake there is no false wake to abort."""
    from jasper.voice.conversation import NO_SPEECH_ABORT_SEC

    wl = _session_loop(manual=True, elapsed=NO_SPEECH_ABORT_SEC + 1.0)
    ended: list[bool] = []

    async def _spy_end_turn(*_a, **_k) -> None:
        ended.append(True)

    wl._turns.end = _spy_end_turn

    await wl._handle_session_frame(silent_frame())

    assert ended == []
    assert wl._turns.turn.send_audio_calls == 1


async def test_no_speech_abort_DOES_fire_without_the_bypass():
    from jasper.voice.conversation import NO_SPEECH_ABORT_SEC

    wl = _session_loop(manual=False, elapsed=NO_SPEECH_ABORT_SEC + 1.0)
    ended: list[bool] = []

    async def _spy_end_turn(*_a, **_k) -> None:
        ended.append(True)

    wl._turns.end = _spy_end_turn

    await wl._handle_session_frame(silent_frame())

    assert ended == [True]


async def test_hold_cap_closes_input_on_a_button_turn(caplog):
    """A release that never arrives (BLE drop) must still get an answer to what was said."""
    wl = _session_loop(manual=True)
    cap = wl._push_to_talk.input_cap_sec(wl._cfg.idle_timeout_sec)
    wl._turns.input.started_at = asyncio.get_event_loop().time() - (cap + 0.5)

    with caplog.at_level(logging.WARNING, logger="jasper.voice"):
        await wl._handle_session_frame(silent_frame())

    assert wl._turns.input.ended is True
    assert wl._turns.turn.end_input_calls == 1
    assert wl._turns.turn.send_audio_calls == 0
    fields = event_fields(caplog, "manual_mic.hold_cap")
    assert fields["source"] == "wiim_remote_2"
    assert float(fields["cap_sec"]) == float(cap)


async def test_hold_cap_does_not_fire_early_on_a_button_turn():
    wl = _session_loop(manual=True)
    cap = wl._push_to_talk.input_cap_sec(wl._cfg.idle_timeout_sec)
    wl._turns.input.started_at = asyncio.get_event_loop().time() - (cap - 1.0)

    await wl._handle_session_frame(silent_frame())

    assert wl._turns.input.ended is False
    assert wl._turns.turn.end_input_calls == 0
    assert wl._turns.turn.send_audio_calls == 1


async def test_delayed_acquire_preserves_audio_captured_before_hold_cap():
    wl = _session_loop(manual=True)
    cap = wl._push_to_talk.input_cap_sec(wl._cfg.idle_timeout_sec)
    wl._turns.input.started_at = asyncio.get_running_loop().time() - (cap + 1.0)
    for elapsed in (0.08, 0.16, cap - 0.08):
        wl._acquire_buffer.append(silent_frame(), wl._turns.input.started_at + elapsed)

    await wl._drain_acquire_audio()

    assert wl._turns.turn.send_audio_calls == 3
    assert wl._turns.turn.end_input_calls == 0
    assert not wl._turns.input.ended

    for elapsed in (cap, cap + 0.08):
        await wl._handle_session_frame(
            silent_frame(), captured_at=wl._turns.input.started_at + elapsed,
        )

    assert wl._turns.turn.send_audio_calls == 3
    assert wl._turns.turn.end_input_calls == 1
    assert wl._turns.input.ended


async def test_hold_cap_fires_once_then_frames_are_dropped():
    wl = _session_loop(manual=True)
    cap = wl._push_to_talk.input_cap_sec(wl._cfg.idle_timeout_sec)
    wl._turns.input.started_at = asyncio.get_event_loop().time() - (cap + 0.5)

    for _ in range(5):
        await wl._handle_session_frame(silent_frame())

    assert wl._turns.turn.end_input_calls == 1
    assert wl._turns.turn.send_audio_calls == 0


def test_endpointer_label_prefers_push_to_talk():
    wl = wake_loop_for_tests()

    wl._turns.input.manual = False
    assert wl._turns.endpointer_label() == "silero_aec"

    wl._turns.input.manual = True
    assert wl._turns.endpointer_label() == "push_to_talk"


def test_session_status_reports_the_endpointer():
    wl = wake_loop_for_tests()
    wl._turns.input.manual = True

    assert wl.session_status()["endpointer"] == "push_to_talk"


@pytest.mark.parametrize("manual", [True, False])
async def test_begin_turn_decides_the_endpointer_from_the_active_source(
    manual,
):
    """The same flag gates the frames in ``_manual_mic_loop``, so the two cannot disagree."""


    async def _noop(*_a, **_k) -> None:
        return None

    wl = wake_loop_for_tests()
    # Not stubbed by ``for_tests``: without these, the coroutine stops too early on an
    # AttributeError.
    wl._content_activity.refresh_now = _noop
    wl._tts.pause_content_meter = _noop
    wl._push_to_talk.active_source = "wiim_remote_2" if manual else None
    wl._turns.input.manual = not manual  # stale value
    wl._turns.input.manual_frames = 5

    # The stub raises a bare AssertionError, so only its text names it.
    with pytest.raises(AssertionError, match="acquire_turn stub"):
        await wl._begin_turn()

    assert wl._turns.input.manual is manual
    assert wl._turns.input.manual_frames == 0


async def test_acquire_drain_skips_the_vad_pass_on_a_button_turn():
    wl = wake_loop_for_tests()
    wl._turns.turn = _SpyTurn()
    wl._vad = _SilentVad(score=1.0)
    wl._turns.input.started_at = asyncio.get_running_loop().time() - 1.0
    for index in range(4):
        wl._acquire_buffer.append(
            silent_frame(), wl._turns.input.started_at + (index + 1) * 0.08,
        )
    wl._turns.input.manual = True

    drained, speech = await wl._drain_acquire_audio()

    assert drained == 4
    assert speech is False
    assert wl._vad.predict_calls == 0


async def test_acquire_drain_still_scores_on_a_wake_turn():
    wl = wake_loop_for_tests()
    wl._turns.turn = _SpyTurn()
    wl._vad = _SilentVad(score=1.0)
    wl._turns.input.started_at = asyncio.get_running_loop().time() - 1.0
    for index in range(4):
        wl._acquire_buffer.append(
            silent_frame(), wl._turns.input.started_at + (index + 1) * 0.08,
        )
    wl._turns.input.manual = False

    drained, speech = await wl._drain_acquire_audio()

    assert drained == 4
    assert speech is True
    assert wl._vad.predict_calls == 4


def test_corpus_label_never_records_a_button_turn_as_a_no_speech_abort():
    """Nothing scores a button turn, so ``speech_seen`` stays False there."""

    wl = wake_loop_for_tests()

    wl._turns.input.manual = True
    assert wl._turns.corpus_endpointer_label(user_speech_seen=False) == "push_to_talk"

    wl._turns.input.manual = False
    assert wl._turns.corpus_endpointer_label(user_speech_seen=False) == "no_speech_abort"
    assert wl._turns.corpus_endpointer_label(user_speech_seen=True) == "silero_aec"


class _TeardownTurn:
    """Only what `_end_turn_inner` touches."""

    continuous_input = False

    def discard_input(self) -> None:
        return None

    def __init__(
        self,
        *,
        chunks: int = 3,
        turn_lost: bool = False,
        server_turn_complete: bool = False,
        dropped: int = 0,
        bytes_sent: int = 4096,
    ) -> None:
        self.end_input_calls = 0
        self.release_calls = 0
        self._chunks = chunks
        self._turn_lost = turn_lost
        self._server_turn_complete = server_turn_complete
        self._dropped = dropped
        self._bytes_sent = bytes_sent

    def last_chunk_at(self) -> float:
        return 0.0

    def last_activity_at(self) -> float:
        return 0.0

    def end_input_at(self) -> float:
        return 0.0

    def turn_lost(self) -> bool:
        return self._turn_lost

    def server_turn_complete(self) -> bool:
        return self._server_turn_complete

    def bytes_sent(self) -> int:
        return self._bytes_sent

    async def send_audio(self, data: bytes) -> None:
        self._bytes_sent += len(data)

    def chunks_received(self) -> int:
        return self._chunks

    def audio_dropped_bytes(self) -> int:
        return self._dropped

    def usage(self) -> TurnUsage:
        return TurnUsage()

    def capture(self) -> None:
        return None

    async def end_input(self) -> None:
        self.end_input_calls += 1

    async def release(self) -> None:
        self.release_calls += 1


def _teardown_loop():
    wl = wake_loop_for_tests(cues=_SpyCues())
    wl._cfg.active_voice_model = "test-model"
    return wl


async def _torn_down_mid_hold(
    *,
    manual: bool,
    chunks: int = 3,
    input_ended: bool = False,
    user_speech: bool = False,
    turn_lost: bool = False,
    server_turn_complete: bool = False,
    reason: str = "test",
    paused: bool = False,
    dropped: int = 0,
    bytes_sent: int = 4096,
    frames: int | None = None,
    wl=None,
) -> _TeardownTurn:
    """Run the real `_end_turn_inner` with nothing else set in its end_input() gate."""
    from jasper.voice.turn_lifecycle import State

    if wl is None:
        wl = _teardown_loop()
    if paused:
        wl._connection.is_paused = lambda: True
    wl._turns.state = State.SESSION
    turn = _TeardownTurn(
        chunks=chunks,
        turn_lost=turn_lost,
        server_turn_complete=server_turn_complete,
        dropped=dropped,
        bytes_sent=bytes_sent,
    )
    wl._turns.turn = turn
    wl._turns.playback_report = PlaybackReport(accepted_audio=chunks > 0)
    wl._turns.bg_tasks = set()
    wl._wake_telemetry.store = None
    wl._turns.session_id = "sess-teardown"
    wl._turns.input.ended = input_ended
    wl._turns.input.speech_seen = user_speech
    wl._turns.input.manual = manual
    # A test passes ``frames`` to model frames that the provider refused.
    wl._turns.input.manual_frames = int(bytes_sent > 0) if frames is None else frames

    await wl._turns._end_turn_inner(reason)
    # A teardown that stopped early would make the gate assertions an accident. The provider
    # release runs apart from it, so wait for that too.
    assert wl._turns.state is State.WAKE
    await wl._turns.pending_release
    assert turn.release_calls == 1
    return turn


@pytest.mark.parametrize(
    "turn, cue, counted, suppressed",
    [
        pytest.param(
            {"chunks": 0, "input_ended": True, "user_speech": True},
            "internal_error", 1, None, id="silent_response",
        ),
        # Half an answer, and then the end chirp.
        pytest.param(
            {"chunks": 2, "input_ended": True, "user_speech": True,
             "turn_lost": True},
            "internal_error", 0, None, id="lost_mid_reply",
        ),
        # A ``send_audio`` failure ends the turn this way. ``silent`` is False once the turn is
        # lost, so no silence arm sees it.
        pytest.param(
            {"chunks": 2, "input_ended": False, "user_speech": True,
             "turn_lost": True, "event_reason": "connection_lost"},
            "internal_error", 0, None, id="lost_before_input_ended",
        ),
        pytest.param(
            {"chunks": 0, "input_ended": False, "user_speech": True,
             "turn_lost": True, "event_reason": "connection_lost"},
            "internal_error", 1, None, id="lost_before_any_answer",
        ),
        # A press proves intent, and nothing scores the frames of a button turn: a deaf press
        # is what the cue is for.
        pytest.param(
            {"chunks": 0, "input_ended": True, "manual": True},
            "internal_error", 1, None, id="push_to_talk_release",
        ),
        # A paused connection owns its own cue.
        pytest.param(
            {"chunks": 0, "input_ended": True, "user_speech": True,
             "paused": True},
            "cant_connect", 1, None, id="connection_paused",
        ),
        pytest.param(
            {"chunks": 3, "input_ended": True, "user_speech": True},
            None, 0, None, id="answered",
        ),
        pytest.param(
            {"chunks": 3, "input_ended": True, "user_speech": True,
             "turn_lost": True, "server_turn_complete": True},
            None, 0, None, id="lost_after_the_answer",
        ),
        # Whoever muted the mic knows why the speaker is quiet: logged, not counted or cued.
        pytest.param(
            {"chunks": 0, "input_ended": True, "user_speech": True,
             "reason": "mic_muted"},
            None, 0, "mic_muted", id="mic_muted",
        ),
        pytest.param(
            {"chunks": 0, "input_ended": True, "user_speech": True,
             "reason": "stopping"},
            None, 0, "stopping", id="shutdown",
        ),
    ],
)
async def test_a_turn_with_no_answer_is_heard_and_counted(
    turn, cue, counted, suppressed, caplog,
):
    """Non-negotiable 6: without the cue, the household hears chirps and is told nothing."""
    params = dict(turn)
    # The reason that the line carries, where it is not the end reason.
    event_reason = params.pop("event_reason", params.get("reason", "test"))
    wl = _teardown_loop()
    with caplog.at_level(logging.INFO, logger="jasper.voice"):
        await _torn_down_mid_hold(wl=wl, **{"manual": False, **params})

    assert wl._turns.silent_responses_session == counted
    assert wl.session_status()["silent_responses_session"] == counted
    assert wl._cues.played == ([cue] if cue else [])
    records = event_records(caplog, "turn.silent_response")
    assert len(records) == (1 if counted or suppressed else 0)
    if not records:
        return
    # Fields, not a diagnosis: this site cannot tell a provider fault from an idle reap.
    fields = event_fields(caplog, "turn.silent_response")
    assert fields["provider"] == "test"
    assert int(fields["chunks_received"]) == turn["chunks"]
    assert fields["turn_lost"] == ("true" if turn.get("turn_lost") else "false")
    if suppressed:
        # No diagnosis here, so a journal filter on ``reason=`` leaves this turn out.
        assert records[0].levelno == logging.INFO
        assert fields["suppressed"] == suppressed
        assert not fields.keys() & {
            "count", "reason", "bytes_sent", "endpointer",
        }
        return
    assert records[0].levelno == logging.WARNING
    assert int(fields["bytes_sent"]) == 4096
    assert int(fields["count"]) == counted
    assert fields["reason"] == event_reason


@pytest.mark.parametrize(
    ("manual", "frames", "reason", "cue", "event"),
    [
        (True, 0, "test", "internal_error", "manual_mic.hold_failed"),
        (True, 0, "stopping", None, "manual_mic.hold_failed"),
        (True, 3, "test", None, "turn.silent_response"),
        (False, 0, "test", None, "turn.silent_response"),
    ],
    ids=["button", "button_shutdown", "provider_took_none", "wake"],
)
async def test_a_button_turn_that_carried_no_audio_is_one_typed_failure(
    manual, frames, reason, cue, event, caplog,
):
    """Issue #3346. No cue when the daemon itself ended the turn."""
    wl = _teardown_loop()
    wl._push_to_talk.active_source = "wiim_remote_2" if manual else None
    with caplog.at_level(logging.INFO, logger="jasper.voice"):
        await _torn_down_mid_hold(
            wl=wl, manual=manual, chunks=0, bytes_sent=0, frames=frames,
            reason=reason, turn_lost=bool(frames),
        )

    assert wl._cues.played == ([cue] if cue else [])
    fields = event_fields(caplog, event)
    if event == "manual_mic.hold_failed":
        assert (fields["source"], fields["reason"]) == ("wiim_remote_2", "no_frames")
        assert fields.get("suppressed") == (None if cue else reason)
    else:
        assert fields["reason"] == "no_audio_sent"
        assert fields["turn_lost"] == ("true" if frames else "false")
        assert not event_records(caplog, "manual_mic.hold_failed")


async def test_a_release_that_carried_no_audio_fails_at_once_and_the_next_press_opens(
    monkeypatch, caplog,
):
    """The hold must not wait for the model or the idle watchdog."""
    from jasper.accessories import status as accessory_status
    from jasper.voice.turn_lifecycle import State
    from tests._manual_mics import remote_mic

    monkeypatch.setattr(
        accessory_status, "snapshot",
        lambda *_args: {"published": True, "bridges": {"wiim_remote_2": {
            "restarts": 0, "last_error": None,
            "link": {"connected": True, "subscribed": True},
        }}},
    )
    wl = wake_loop_for_tests(cues=_SpyCues(), manual_mics=[remote_mic()])
    wl._cfg.active_voice_model = "test-model"
    wl._wake_telemetry.store = None
    wl._turns.state = State.SESSION
    turn = _TeardownTurn(chunks=0, bytes_sent=0)
    wl._turns.turn = turn
    wl._turns.playback_report = PlaybackReport()
    wl._turns.bg_tasks = set()
    wl._turns.session_id = "sess-release"
    wl._turns.input.manual = True
    wl._turns.input.started_at = asyncio.get_event_loop().time()
    wl._push_to_talk.active_source = "wiim_remote_2"

    with caplog.at_level(logging.INFO, logger="jasper.voice"):
        assert await wl.manual_session_end() == "OK"
        await wl._handle_session_frame(silent_frame())
        await asyncio.gather(*tuple(wl._fire_and_forget))
        await wl._turns.pending_release

    assert wl._cues.played == ["internal_error"]
    assert event_fields(caplog, "manual_mic.hold_failed")["reason"] == "no_frames"
    assert wl._turns.state is State.WAKE

    opened = []

    async def begin_turn(**kwargs) -> None:
        opened.append(kwargs)

    wl._begin_turn = begin_turn
    assert await wl.manual_session_start("wiim_remote_2") == "OK"
    assert opened == [{"pre_roll": False, "listening_feedback": True}]


async def test_a_release_after_delivered_audio_asks_the_model():
    """The control for the test above: one delivered frame makes it a hold."""
    wl = _session_loop(manual=True)

    await wl._handle_session_frame(silent_frame())
    assert await wl.manual_session_end() == "OK"

    assert wl._turns.turn.send_audio_calls == 1
    assert wl._turns.turn.end_input_calls == 1
    assert not wl._fire_and_forget


async def test_a_capped_pre_response_turn_ends_as_itself(caplog):
    """#4532: not the generic "ended"."""
    wl = _teardown_loop()
    wl._turn_timeline.anchor = time.monotonic()
    with caplog.at_level(logging.INFO, logger="jasper.voice"):
        await _torn_down_mid_hold(
            wl=wl, manual=False, chunks=0, input_ended=True, user_speech=True,
            reason=PRE_RESPONSE_CAPPED_REASON,
        )

    assert wl._cues.played == ["internal_error"]
    status = wl.session_status()
    assert status["silent_responses_session"] == 1
    assert status["turns_pre_response_capped"] == 1
    assert event_fields(caplog, "turn.silent_response")["reason"] == (
        PRE_RESPONSE_CAPPED_REASON
    )
    assert event_fields(caplog, "turn.timeline")["outcome"] == (
        PRE_RESPONSE_CAPPED_REASON
    )


@pytest.mark.parametrize("dropped, reason, suppressed", [
    (2048, "test", None), (2048, "stopping", "stopping"), (0, "test", None),
])
async def test_an_answer_truncated_by_the_playout_ceiling_is_heard(
    dropped, reason, suppressed, caplog,
):
    """The answer stopped at `AUDIO_OUT_QUEUE_MAX_BYTES` (ADR-0254)."""
    wl = _teardown_loop()
    with caplog.at_level(logging.INFO, logger="jasper.voice"):
        await _torn_down_mid_hold(
            wl=wl, manual=False, chunks=3, input_ended=True,
            user_speech=True, dropped=dropped, reason=reason,
        )

    cued = bool(dropped) and not suppressed
    assert wl._cues.played == (["internal_error"] if cued else [])
    # Not a silent response.
    assert wl._turns.silent_responses_session == 0
    assert not event_records(caplog, "turn.silent_response")
    records = event_records(caplog, "turn.truncated_response")
    assert len(records) == (1 if dropped else 0)
    if not records:
        return
    assert records[0].levelno == (
        logging.INFO if suppressed else logging.WARNING
    )
    fields = event_fields(caplog, "turn.truncated_response")
    assert fields.get("suppressed") == suppressed
    assert int(fields["dropped_bytes"]) == dropped
    assert int(fields["chunks_received"]) == 3


@pytest.mark.parametrize("layer", ["cue_manager", "play_cue"])
async def test_a_failing_no_answer_cue_still_finishes_the_teardown(
    layer, caplog,
):
    from jasper.voice.turn_lifecycle import State

    wl = _teardown_loop()

    async def _boom(*_args, **_kwargs):
        raise RuntimeError("cue backend down")

    if layer == "cue_manager":
        wl._cues.play = _boom
    else:
        wl._play_cue = _boom

    with caplog.at_level(logging.WARNING, logger="jasper.voice"):
        await _torn_down_mid_hold(
            wl=wl, manual=False, chunks=0, input_ended=True, user_speech=True,
        )

    assert wl._turns.state is State.WAKE
    assert wl._turns.turn is None
    assert wl._turns.session_id is None


async def test_the_no_answer_cue_waits_for_state_wake(caplog):
    """After State.WAKE the wake leg would score the cue. A ``direct_mic`` speaker has no AEC
    reference for it, and WAKE_REFRACTORY_SEC (0.2 s) is shorter than a cue."""
    from jasper.voice.turn_lifecycle import State

    wl = _teardown_loop()
    seen: list[State] = []

    async def _play(slug: str) -> bool:
        seen.append(wl._turns.state)
        return True

    wl._cues.play = _play
    await _torn_down_mid_hold(
        wl=wl, manual=False, chunks=0, input_ended=True, user_speech=True,
    )

    assert seen == [State.SESSION]
    assert wl._turns.state is State.WAKE


async def test_every_silent_response_is_logged_with_a_rising_count(caplog):
    """Never one WARN per daemon: a journal that missed the first one would show nothing."""
    wl = _teardown_loop()
    with caplog.at_level(logging.WARNING, logger="jasper.voice"):
        for _ in range(2):
            await _torn_down_mid_hold(
                manual=False, chunks=0, input_ended=True,
                user_speech=True, wl=wl,
            )

    counts = [
        int(fields["count"])
        for fields in event_field_maps(caplog, "turn.silent_response")
    ]
    assert counts == [1, 2]
    assert wl._turns.silent_responses_session == 2


async def test_teardown_still_calls_end_input_on_a_button_turn():
    """``speech_seen`` never flips on a button turn, so the gate needs its own manual term."""
    turn = await _torn_down_mid_hold(manual=True)
    assert turn.end_input_calls == 1


async def test_teardown_skips_end_input_when_nothing_in_the_gate_is_set():
    """The control for the test above."""
    turn = await _torn_down_mid_hold(manual=False)
    assert turn.end_input_calls == 0


def test_barge_in_refused_on_a_button_turn_and_says_why(
    monkeypatch, tmp_path, caplog,
):
    path = tmp_path / "voice_provider.env"
    path.write_text("JASPER_BARGE_IN_GEMINI=1\n")
    monkeypatch.setenv("JASPER_VOICE_PROVIDER_FILE", str(path))

    wl = wake_loop_for_tests()
    wl._cfg.voice_provider = "gemini"
    wl._barge_in_reference_available = True
    wl._turns.input.manual = True
    wl._push_to_talk.active_source = "wiim_remote_2"

    with caplog.at_level(logging.WARNING, logger="jasper.voice"):
        wl._turns._resolve_barge_in_for_turn()
        first = event_records(caplog, "barge.disabled_push_to_talk")
        wl._turns._resolve_barge_in_for_turn()
        second = event_records(caplog, "barge.disabled_push_to_talk")

    assert wl._turns.barge_in_active is False
    assert len(first) == 1
    assert len(second) == 1
    fields = event_fields(caplog, "barge.disabled_push_to_talk")
    assert fields["source"] == "wiim_remote_2"
    assert fields["provider"] == "gemini"


def test_barge_in_still_enabled_on_a_wake_turn(monkeypatch, tmp_path):
    path = tmp_path / "voice_provider.env"
    path.write_text("JASPER_BARGE_IN_GEMINI=1\n")
    monkeypatch.setenv("JASPER_VOICE_PROVIDER_FILE", str(path))

    wl = wake_loop_for_tests()
    wl._cfg.voice_provider = "gemini"
    wl._barge_in_reference_available = True
    wl._turns.input.manual = False

    wl._turns._resolve_barge_in_for_turn()

    assert wl._turns.barge_in_active is True


def test_push_to_talk_refusal_does_not_consume_the_no_reference_warning(
    monkeypatch, tmp_path, caplog,
):
    path = tmp_path / "voice_provider.env"
    path.write_text("JASPER_BARGE_IN_GEMINI=1\n")
    monkeypatch.setenv("JASPER_VOICE_PROVIDER_FILE", str(path))

    wl = wake_loop_for_tests()
    wl._cfg.voice_provider = "gemini"
    wl._cfg.mic_device = "Array"
    wl._barge_in_reference_available = False

    with caplog.at_level(logging.WARNING, logger="jasper.voice"):
        wl._turns.input.manual = True
        wl._turns._resolve_barge_in_for_turn()
        wl._turns.input.manual = False
        wl._turns._resolve_barge_in_for_turn()

    assert len(event_records(caplog, "barge.disabled_push_to_talk")) == 1
    assert event_fields(caplog, "barge.disabled_no_reference")["mic_device"] == (
        "Array"
    )


def _wake_leg_cfg():
    """A streambox with a paired remote. ``mic_device`` has its literal ``"Array"`` default
    there, so nothing in the config says that no mic listens."""
    from tests.voice.test_voice_daemon_wake_leg import _cfg
    return _cfg(
        mic_device="Array",
        manual_mic_sources={"wiim_remote_2": "udp:9892"},
    )


@pytest.mark.parametrize(
    "wake_detection_supported, expected_tokens, expected_ptt_only",
    [(False, [], True), (True, ["on"], False)],
)
def test_wake_legs_follow_the_profiles_wake_detection_grant(
    wake_detection_supported, expected_tokens, expected_ptt_only,
):
    """A board without the headroom for always-on inference plans no legs. See ADR-0217."""
    from jasper.voice.wake_detect import configured_wake_legs
    from tests._manual_mics import remote_mic

    plan = configured_wake_legs(
        _wake_leg_cfg(), wake_detection_supported=wake_detection_supported,
    )
    assert [spec.token for spec, _device in plan] == expected_tokens

    wl = wake_loop_for_tests(legs=_UNSET if plan else [], manual_mics=[remote_mic()])
    assert wl._push_to_talk.only is expected_ptt_only


def test_wake_detection_supported_fails_open_on_an_unreadable_install_profile(
    monkeypatch, caplog,
):
    """An uncaught ``ValueError`` in ``main()`` exits 1, and ``Restart=on-failure`` then runs the
    unit into a ``failed`` park over a corrupt marker file. See ADR-0217."""
    from jasper.voice import daemon_main
    from jasper.voice.wake_detect import configured_wake_legs

    reason = "invalid install profile 'bogus'"

    def _raise():
        raise ValueError(reason)

    monkeypatch.setattr(daemon_main, "read_install_profile", _raise)

    with caplog.at_level(logging.WARNING):
        supported = daemon_main._wake_detection_supported()

    assert supported is True
    assert event_fields(caplog, "voice.install_profile_unreadable")["detail"] == (
        reason
    )

    plan = configured_wake_legs(_wake_leg_cfg(), wake_detection_supported=supported)
    assert [spec.token for spec, _device in plan] == ["on"]


@pytest.mark.parametrize("ptt_only, expect_vad", [(True, False), (False, True)])
def test_silero_is_built_only_where_a_turn_can_ever_read_it(
    monkeypatch, ptt_only, expect_vad,
):
    """`SpeechVAD` pulls openwakeword + onnxruntime into the memory of a 415 MB box."""
    from jasper.voice import wake_loop as vd
    from tests._manual_mics import remote_mic

    built: list[object] = []

    class _CountingVad:
        def __init__(self) -> None:
            built.append(self)

        def predict(self, _frame) -> float:
            return 0.0

        def reset(self) -> None:
            return None

    monkeypatch.setattr(vd, "SpeechVAD", _CountingVad)

    wl = wake_loop_for_tests(
        legs=[] if ptt_only else _UNSET,
        manual_mics=[remote_mic()],
        vad=None,
    )

    assert (wl._vad is not None) is expect_vad
    assert len(built) == (0 if ptt_only else 1)


class _AcquiredTurn:
    continuous_input = False

    async def send_audio(self, _data) -> None:
        return None

    def turn_lost(self) -> bool:
        return False

    def server_turn_complete(self) -> bool:
        return False

    def last_activity_at(self) -> float:
        return asyncio.get_event_loop().time()

    def last_chunk_at(self) -> float:
        return 0.0

    def end_input_at(self) -> float:
        return 0.0

    def audio_chunks_pending(self) -> int:
        return 0

    async def audio_out_chunks(self):
        await asyncio.sleep(3600)
        yield AudioOutChunk(b"")


async def _drive_begin_turn(wl):
    async def _noop(*_a, **_k) -> None:
        return None

    async def _acquire():
        return _AcquiredTurn()

    wl._connection.acquire_turn = lambda: _acquire()
    wl._content_activity.music_is_playing = lambda: True
    wl._content_activity.refresh_now = _noop
    wl._tts.pause_content_meter = _noop

    try:
        await wl._begin_turn()
    finally:
        for t in wl._turns.bg_tasks:
            t.cancel()
        for t in wl._turns.bg_tasks:
            try:
                await t
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        wl._turns.bg_tasks = set()


async def test_a_button_turn_begins_on_a_daemon_that_never_built_silero():
    """There is no model whose LSTM state `_begin_turn` can reset."""
    from tests._manual_mics import remote_mic

    wl = wake_loop_for_tests(legs=[], manual_mics=[remote_mic()], vad=None)
    wl._push_to_talk.active_source = "wiim_remote_2"

    await _drive_begin_turn(wl)

    assert wl._vad is None
    assert wl._turns.input.manual is True


@pytest.mark.parametrize("capture_timestamp", [False, True])
async def test_silence_window_includes_the_first_silent_frame(monkeypatch, capture_timestamp):
    wl = _session_loop(manual=False)
    wl._turns.input.started_at = 100.0
    wl._turns.input.speech_seen = True
    now = 100.08
    monkeypatch.setattr("jasper.voice.wake_loop.time", SimpleNamespace(monotonic=lambda: now))

    for frame_end, expected_closes in ((100.08, 0), (100.799, 0), (100.801, 1)):
        now = frame_end + (5.0 if capture_timestamp else 0.0)
        await wl._handle_session_frame(
            silent_frame(), captured_at=frame_end if capture_timestamp else None,
        )
        assert wl._turns.turn.end_input_calls == expected_closes
