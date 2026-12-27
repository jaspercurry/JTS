# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Assistant audio is refused for the whole room-correction measurement
window (issues #1786, #1898, #1913).
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import numpy as np

import pytest

from jasper.voice.tts_playout import TtsPlayout
from jasper.voice.audio_buffer import InputFrame
from jasper.voice.cues.manager import AudioCueManager
from jasper.mics.mute_persistence import read_mic_muted, write_mic_muted
from jasper.tools.timers import Timer, TimerScheduler, TimerStore
from jasper.voice import daemon_main
from jasper.measurement_window.voice_lease import MEASUREMENT_AUTOCLEAR_SEC
from jasper.voice.turn_lifecycle import InputAdmissionClosed, State
from tests._async_wait import settle, wait_signalled
from tests._cue_spy import SpyCues
from tests._log_events import event_fields
from tests._wake_loop import wake_loop_for_tests


def _timer(*, id: str = "t1", label: str | None = "pasta") -> Timer:
    return Timer(id=id, label=label, fire_at=0.0, total_seconds=60, created_at=0.0)


class _RefusingCues(SpyCues):
    async def play(self, _slug: str) -> bool:
        raise AssertionError("cue must not play during a measurement window")


async def test_play_cue_refuses_during_measurement(caplog) -> None:

    wl = wake_loop_for_tests(cues=_RefusingCues())
    assert (await wl.measurement_hold.pause_response())["result"] == "ok"

    with caplog.at_level(logging.INFO, logger="jasper.voice"):
        result = await wl.play_cue("cant_connect")

    assert result == "measurement_active"
    assert event_fields(caplog, "cue.skipped") == {
        "reason": "measurement_active",
        "slug": "cant_connect",
    }
    await wl.measurement_hold.resume()


async def test_play_cue_plays_normally_when_not_measuring() -> None:

    played: list[str] = []

    class _Cues:
        async def play(self, slug: str) -> bool:
            played.append(slug)
            return True

    wl = wake_loop_for_tests(cues=_Cues())

    assert await wl.play_cue("cant_connect") == "ok"
    assert played == ["cant_connect"]


@pytest.mark.parametrize("output_busy", [False, True])
async def test_play_supervisor_cue_refuses_during_measurement(
    caplog, output_busy: bool,
) -> None:

    wl = wake_loop_for_tests(cues=_RefusingCues())
    if output_busy:
        assert await wl._output_gate.begin_if_idle("admin") is not None
    assert (await wl.measurement_hold.pause_response())["result"] == "ok"

    with caplog.at_level(logging.INFO, logger="jasper.voice"):
        result = await wl.play_supervisor_cue("cant_connect")

    assert result == "measurement_active"
    if not output_busy:
        assert event_fields(caplog, "cue.skipped")["reason"] == "measurement_active"
    await wl.measurement_hold.resume()


@pytest.mark.parametrize(
    "entry, busy_gate, reason",
    [
        ("admitted", "measurement", "measurement_active"),
        ("admitted", "output", "busy"),
        ("owned", "output", "output_active"),
    ],
)
async def test_a_refused_cue_reaches_the_managers_health_record(
    tmp_path, entry: str, busy_gate: str, reason: str,
) -> None:
    """A gate refusal IS the deafness /state.cues exists to show, so it has
    to reach the manager the daemon publishes — the journal line alone
    leaves the snapshot reading healthy."""
    cues = AudioCueManager(
        sounds_dir=str(tmp_path), hostname="jts.local", voice="Aoede",
    )
    wl = wake_loop_for_tests(cues=cues)
    if busy_gate == "measurement":
        assert (await wl.measurement_hold.pause_response())["result"] == "ok"
    else:
        assert await wl._output_gate.begin_if_idle("admin") is not None

    if entry == "admitted":
        assert await wl.play_cue("cant_connect") == reason
    else:
        assert await wl._play_cue("cant_connect") is False

    snap = cues.snapshot()
    assert snap["last"]["outcome"] == "skipped"
    assert snap["last"]["reason"] == reason
    assert snap["last"]["slug"] == "cant_connect"
    # The manager was never asked to play, so nothing else was recorded.
    assert snap["counts"] == {
        "delivered": 0, "fallback": 0, "stale": 0, "skipped": 1, "failed": 0,
    }
    if busy_gate == "measurement":
        await wl.measurement_hold.resume()


async def test_play_supervisor_cue_plays_normally_when_not_measuring() -> None:

    played: list[str] = []

    class _Cues:
        async def play(self, slug: str) -> bool:
            played.append(slug)
            return True

    wl = wake_loop_for_tests(cues=_Cues())

    assert await wl.play_supervisor_cue("cant_connect") == "ok"
    assert played == ["cant_connect"]


def _skip_sleeps(monkeypatch) -> None:
    """Each `asyncio.sleep` ends at once, and the loop clock moves by it."""
    loop = asyncio.get_running_loop()
    real_time, real_sleep = loop.time, asyncio.sleep
    skipped = 0.0

    async def sleep(seconds: float) -> None:
        nonlocal skipped
        skipped += seconds
        await real_sleep(0)

    monkeypatch.setattr(loop, "time", lambda: real_time() + skipped)
    monkeypatch.setattr(asyncio, "sleep", sleep)


@contextlib.asynccontextmanager
async def _speaker_taken(wl, by: str):
    if by == "conversation":
        wl._turns.state = State.SESSION
    elif by == "wake-word":
        wl._acquiring = True
    elif by == "assistant-output":
        await wl._output_gate.begin_turn()
    elif by == "measurement":
        await wl._output_gate.pause_admission()
    elif by == "shutdown":
        wl._stop_event.set()
    yield
    wl._turns.state = State.WAKE
    wl._acquiring = False
    await wl._output_gate.end_turn()
    await wl._output_gate.resume_admission()
    wl._stop_event.clear()


@pytest.mark.parametrize("by", [
    "conversation", "wake-word", "assistant-output", "measurement", "shutdown",
])
async def test_due_timers_wait_for_the_speaker_then_sound_in_turn(
    monkeypatch, by: str,
) -> None:
    """However long the wait, and with a muted microphone. A synthesis is paid,
    so none starts before the speaker is free."""
    _skip_sleeps(monkeypatch)
    cues = SpyCues()
    cues.prerender_text = AsyncMock(return_value=True)
    wl = wake_loop_for_tests(cues=cues)
    wl._mic_muted = True

    async with _speaker_taken(wl, by):
        announcing = [
            asyncio.create_task(wl.announce_timer(_timer(id=label, label=label)))
            for label in ("pasta", "eggs")
        ]
        await settle(200)
        assert cues.spoken == []
        cues.prerender_text.assert_not_awaited()

    await asyncio.gather(*announcing)
    assert cues.spoken == ["Your pasta timer is up.", "Your eggs timer is up."]
    assert cues.played == []


@pytest.mark.parametrize(("paused", "cue_tries", "event", "field"), [
    (True, [("cant_connect",)] * 2, "timer.announced", {"cue": "cant_connect"}),
    (False, [], "timer.dropped", {"reason": "no_words"}),
])
async def test_a_timer_whose_words_cannot_be_made_plays_only_a_true_cue(
    monkeypatch, caplog, paused: bool, cue_tries: list, event: str, field: dict,
) -> None:
    """A cue that did not sound is played again."""
    monkeypatch.setattr("jasper.voice.wake_loop.TIMER_RETRY_SEC", 0.0)
    cues = SpyCues()
    cues.prerender_text = AsyncMock(return_value=False)
    cues.play = AsyncMock(side_effect=[False, True])
    wl = wake_loop_for_tests(cues=cues)
    monkeypatch.setattr(wl._connection, "is_paused", lambda: paused)

    with caplog.at_level(logging.INFO, logger="jasper.voice"):
        await wl.announce_timer(_timer())

    assert cues.spoken == []
    assert [tried.args for tried in cues.play.await_args_list] == cue_tries
    assert field.items() <= event_fields(caplog, event).items()


async def test_a_timer_that_was_cut_off_is_spoken_again_before_a_later_one(
    monkeypatch,
) -> None:
    """Fan-in restarts on a layout save, and takes no audio meanwhile."""
    monkeypatch.setattr("jasper.voice.wake_loop.TIMER_RETRY_SEC", 0.05)
    cues = SpyCues()
    speak = cues.speak_text
    cues.speak_text = AsyncMock(return_value=False)
    wl = wake_loop_for_tests(cues=cues)

    first = asyncio.create_task(wl.announce_timer(_timer()))
    await settle(20)
    cues.speak_text.assert_awaited_once()

    cues.speak_text = speak
    await wl.announce_timer(_timer(id="t2", label="eggs"))
    await first
    assert cues.spoken == ["Your pasta timer is up.", "Your eggs timer is up."]
    assert cues.played == []


async def test_a_turn_that_takes_the_output_from_a_timer_goes_first(monkeypatch) -> None:
    _skip_sleeps(monkeypatch)
    cues = SpyCues()
    turns: list[asyncio.Task] = []

    async def wake_word_as_the_timer_starts() -> None:
        if not turns:
            turns.append(asyncio.create_task(wl._turns.begin_output_episode()))
            await settle(5)

    ducker = SimpleNamespace(
        is_ducked=False, duck=wake_word_as_the_timer_starts, restore=AsyncMock(),
    )
    wl = wake_loop_for_tests(cues=cues, ducker=ducker)

    announcing = asyncio.create_task(wl.announce_timer(_timer()))
    await settle(200)
    await turns[0]
    assert (cues.spoken, cues.played) == ([], [])

    await wl._output_gate.end_turn(wl._turns.output_episode)
    await announcing
    assert (cues.spoken, cues.played) == (["Your pasta timer is up."], [])


@pytest.mark.parametrize("by", ["assistant-output", "measurement"])
async def test_a_slow_synthesis_holds_up_nobody_and_the_timer_waits(
    monkeypatch, by: str,
) -> None:
    """A timer past its wait is still stopped at atomic admission."""

    monkeypatch.setattr("jasper.voice.wake_loop.TIMER_RETRY_SEC", 0.0)
    prerender_started = asyncio.Event()
    finish_prerender = asyncio.Event()

    class _Cues(SpyCues):
        async def prerender_text(self, _text: str) -> bool:
            prerender_started.set()
            await finish_prerender.wait()
            return True

    cues = _Cues()
    wl = wake_loop_for_tests(cues=cues)
    announce = asyncio.create_task(wl.announce_timer(_timer()))
    await asyncio.wait_for(prerender_started.wait(), timeout=1.0)

    async with asyncio.timeout(2.0), _speaker_taken(wl, by):
        finish_prerender.set()
        await settle(20)
        assert cues.spoken == []

    await asyncio.wait_for(announce, timeout=2.0)
    assert cues.spoken == ["Your pasta timer is up."]


async def test_measurement_pause_blocks_mute_click_admission() -> None:

    writes: list[bytes] = []
    wl = wake_loop_for_tests()

    async def write_segment(pcm, **_kwargs):
        writes.append(pcm)

    wl._tts.write_segment = write_segment
    assert (await wl.measurement_hold.pause_response())["result"] == "ok"

    await wl._play_mute_click(going_on=True)

    assert writes == []
    await wl.measurement_hold.resume()


class _RecordingTts(TtsPlayout):
    """The production emission seam (write_segment/set_emission_admission)
    over a recording transport — never opens the fan-in socket or wire-width
    resolver, so it skips TtsPlayout.__init__ and sets only the two
    attributes that seam reads."""

    def __init__(self) -> None:
        self._emission_admission = None
        self._emission_refusal_logged = False
        self.segments: list[bytes] = []

    async def _write_segment(self, pcm: bytes, on_first_write=None, **_kwargs) -> bool:
        self.segments.append(pcm)
        if on_first_write is not None:
            await on_first_write()
        return True

    async def pause_content_meter(self) -> None:
        return None

    async def refresh_connection(self) -> None:
        return None

    async def pause_content_meter_for_measurement(
        self, deadline_monotonic: float,
    ) -> None:
        return None

    async def resume_content_meter(self) -> None:
        return None


async def test_wake_in_flight_when_pause_lands_cannot_emit(
    monkeypatch, caplog,
) -> None:
    """issue #1913: the wake owns output before PAUSE and outlives the
    bounded drain, so neither an earlier check nor the drain can stop its
    audio — only the emission seam can."""

    monkeypatch.setattr(
        "jasper.measurement_window.voice_lease.MEASUREMENT_INFLIGHT_DRAIN_SEC", 0.0,
    )
    tts = _RecordingTts()
    wl = wake_loop_for_tests(tts=tts)
    await wl._turns.begin_output_episode()

    assert (await wl.measurement_hold.pause_response())["result"] == "ok"

    with caplog.at_level(logging.INFO, logger="jasper.voice.tts_playout"):
        await wl._play_listening_chirp(going_on=True)
        await wl._tts.write_segment(b"\x00\x00", segment_kind="assistant")

    assert tts.segments == []
    assert event_fields(caplog, "tts_write.refused")["reason"] == "measurement_active"
    await wl.measurement_hold.resume()


async def test_emission_proceeds_once_the_window_closes() -> None:

    tts = _RecordingTts()
    wl = wake_loop_for_tests(tts=tts)

    assert (await wl.measurement_hold.pause_response())["result"] == "ok"
    await wl.measurement_hold.resume()
    await wl._play_listening_chirp(going_on=True)

    assert tts.segments == [wl._assistant_output._chirp_on_pcm]


async def test_measurement_between_frames_discards_old_input_and_resets_history():
    wl = wake_loop_for_tests()
    old = np.zeros(1280, dtype=np.int16)
    fresh = np.ones(1280, dtype=np.int16)
    captured_at = time.monotonic()
    wl._pre_roll.append(old)
    wl._wake_legs.capture_ring_on.append(old)
    wl._acquire_buffer.append(old, captured_at)
    detector = wl._wake_legs.on.detector
    detector.reset = Mock()
    wl._handle_wake_frame = AsyncMock()

    async def frames():
        mic.last_frame = InputFrame(old, captured_at)
        yield old
        mic.last_frame = InputFrame(fresh, time.monotonic())
        yield fresh

    mic = SimpleNamespace(frames=frames, last_frame=None)
    wl._mic = wl._wake_legs.on.mic = mic
    assert (await wl.measurement_hold.pause_response())["result"] == "ok"
    await wl.measurement_hold.resume()
    assert not wl._pre_roll
    assert not wl._wake_legs.capture_ring_on
    assert not wl._acquire_buffer
    await wl.run()
    assert len(wl._pre_roll) == 1
    assert wl._pre_roll[0] is fresh
    wl._handle_wake_frame.assert_awaited_once_with(fresh)
    detector.reset.assert_called_once_with()


async def test_wake_mid_acquire_is_dropped_when_a_measurement_opens(caplog):
    """A wake that cleared `_check_input_admission` and is queued behind
    paused output admission is abandoned the moment the window opens.
    """
    wl = wake_loop_for_tests(cues=_RefusingCues())
    assert await wl._output_gate.pause_admission() is True
    acquire = asyncio.create_task(wl._turns.begin_output_episode())
    await asyncio.sleep(0)
    assert not acquire.done()

    with caplog.at_level(logging.INFO, logger="jasper.voice"):
        assert (await wl.measurement_hold.pause_response())["result"] == "ok"
        with pytest.raises(InputAdmissionClosed) as refused:
            await asyncio.wait_for(acquire, timeout=1.0)

    assert refused.value.result == "MEASURING"
    assert event_fields(caplog, "wake.late_cancel") == {
        "reason": "measurement_active",
        "phase": "output_episode",
    }
    assert wl._turns.output_episode is None
    assert not wl._output_gate.is_active
    await wl.measurement_hold.resume()


async def test_a_released_window_does_not_revive_the_dropped_wake():
    """Concurrent actor: the coordinator releases while the wake is still
    mid-arbitration. The wake stays dropped, and the gate is left free for
    the next one rather than owned by a turn nobody is waiting for."""
    wl = wake_loop_for_tests(cues=_RefusingCues())
    assert await wl._output_gate.pause_admission() is True
    acquire = asyncio.create_task(wl._turns.begin_output_episode())
    await asyncio.sleep(0)

    assert (await wl.measurement_hold.pause_response())["result"] == "ok"
    assert await wl.measurement_hold.resume() == "ok"

    with pytest.raises(InputAdmissionClosed):
        await asyncio.wait_for(acquire, timeout=1.0)
    assert not wl._output_gate.is_active
    assert not wl._output_gate.admission_paused


async def test_turn_episode_is_taken_when_no_measurement_opens():
    """Control: outside a window the turn still gets its episode, and a
    second take reuses the one it already owns."""
    wl = wake_loop_for_tests()

    await wl._turns.begin_output_episode()
    first = wl._turns.output_episode
    assert first is not None
    assert wl._output_gate.is_active

    await wl._turns.begin_output_episode()
    assert wl._turns.output_episode is first


@pytest.mark.parametrize(
    ("hold", "reason"),
    [
        (None, "unavailable"),
        ({"active": False}, "inactive"),
        ({"active": True, "owner": "crossover_v2"}, "no_lease"),
        ({"active": True, "owner": "crossover_v2", "expires_in_s": 0.0}, "no_lease"),
        ({"active": True, "owner": "crossover_v2", "expires_in_s": "soon"}, "no_lease"),
    ],
)
async def test_a_daemon_with_no_usable_hold_starts_listening(
    monkeypatch, caplog, hold, reason,
):
    """Every fail-open startup leaves wake alive AND says so."""
    wl = wake_loop_for_tests()
    monkeypatch.setattr(
        "jasper.measurement_window.voice_lease.read_measurement_hold", lambda: hold,
    )

    with caplog.at_level(logging.INFO, logger="jasper.measurement_window"):
        assert await wl.measurement_hold.adopt_live_window() is False

    assert event_fields(caplog, "measurement.hold_adopt_skipped")["reason"] == reason
    assert not wl._measurement_active.is_set()
    assert wl.session_status()["measurement_active"] is False


async def test_a_daemon_restarted_mid_window_comes_up_suspended(monkeypatch):
    """The in-memory gate does not survive a restart; jasper-control's hold
    does. A daemon that comes back inside a sweep re-arms from it, and the
    coordinator's MEASURE_RESUME still restores wake afterwards."""
    wl = wake_loop_for_tests(cues=_RefusingCues())
    monkeypatch.setattr(
        "jasper.measurement_window.voice_lease.read_measurement_hold",
        lambda: {"active": True, "owner": "crossover_v2", "expires_in_s": 90.0},
    )

    assert await wl.measurement_hold.adopt_live_window() is True
    assert wl._measurement_active.is_set()
    assert wl._output_gate.admission_paused
    assert wl.session_status()["measurement_active"] is True
    assert await wl.manual_session_start() == "MEASURING"

    assert await wl.measurement_hold.resume() == "ok"
    assert not wl._measurement_active.is_set()
    assert not wl._output_gate.admission_paused
    assert wl.session_status()["measurement_active"] is False


async def test_a_restart_inside_a_hold_adopts_it_before_anything_can_speak(
    monkeypatch, tmp_path,
):
    """A restarted daemon must not speak through the fader a live run holds
    (ADR-0305): not a restored timer that comes due while jasper-control
    answers, and not a CUE_PLAY that lands as the control socket opens. The
    stop cancels the timer that waits and keeps it for the next start."""
    cues = SpyCues()
    wl = wake_loop_for_tests(cues=cues)
    store = TimerStore(str(tmp_path / "timers.db"))
    fire_at = time.time() + 0.05
    store.add(Timer(
        id="t1", label="pasta", fire_at=fire_at, total_seconds=60, created_at=0.0,
    ))

    def _live_hold_answered_after_the_timer_is_due() -> dict:
        time.sleep(max(0.0, fire_at - time.time()) + 0.2)
        return {"active": True, "owner": "crossover_v2", "expires_in_s": 90.0}

    monkeypatch.setattr(
        "jasper.measurement_window.voice_lease.read_measurement_hold",
        _live_hold_answered_after_the_timer_is_due,
    )
    socket_cues: list[str] = []

    async def _serve_socket(wake_loop, _path):
        socket_cues.append(await wake_loop.play_cue("cant_connect"))
        return SimpleNamespace(close=lambda: None, wait_closed=AsyncMock())

    monkeypatch.setattr(daemon_main.control_socket_mod, "serve", _serve_socket)

    async def _serve_until_the_timer_waits(*_args) -> None:
        await asyncio.sleep(0.1)

    monkeypatch.setattr(
        daemon_main, "_serve_while_connecting", _serve_until_the_timer_waits,
    )

    async with contextlib.AsyncExitStack() as stack:
        await daemon_main._serve_until_stopped(
            stack,
            wake_loop=wl,
            timer_scheduler=TimerScheduler(store=store),
            connect_live_session=AsyncMock(),
        )

    assert cues.spoken == []
    assert cues.played == []
    assert socket_cues == ["measurement_active"]
    assert [t.id for t in store.all()] == ["t1"]
    assert not [t for t in asyncio.all_tasks() if t.get_name() == "timer-t1"]
    assert wl.session_status()["measurement_active"] is True
    await wl.measurement_hold.resume()
    store.close()


@pytest.mark.parametrize(
    ("expires_in_s", "backstop_s"),
    [(7.0, 7.0), (600.0, MEASUREMENT_AUTOCLEAR_SEC)],
)
async def test_an_adopted_backstop_is_clipped_to_the_lease_that_is_left(
    monkeypatch, expires_in_s: float, backstop_s: float,
):
    """A hold adopted at startup auto-clears with its OWN lease, not 120 s."""
    import jasper.measurement_window.voice_lease as measurement_hold_mod

    slept: list[float] = []
    armed = asyncio.Event()
    expire = asyncio.Event()

    async def recording_safety_sleep(seconds: float) -> None:
        slept.append(seconds)
        armed.set()
        await expire.wait()

    monkeypatch.setattr(
        measurement_hold_mod, "_measurement_safety_sleep", recording_safety_sleep,
    )
    monkeypatch.setattr(
        "jasper.measurement_window.voice_lease.read_measurement_hold",
        lambda: {
            "active": True, "owner": "crossover_v2", "expires_in_s": expires_in_s,
        },
    )
    wl = wake_loop_for_tests(cues=_RefusingCues())

    assert await wl.measurement_hold.adopt_live_window() is True
    safety = wl.measurement_hold._safety_task
    await wait_signalled(armed, "adopted measurement backstop", producer=safety)
    assert slept == [backstop_s]

    expire.set()
    assert safety is not None
    await safety
    assert not wl._measurement_active.is_set()
    assert not wl._output_gate.admission_paused


async def test_an_adopted_renewal_keeps_the_full_backstop(monkeypatch):
    """The lease clip bounds only the OPENING transition, never a renewal."""
    import jasper.measurement_window.voice_lease as measurement_hold_mod

    slept: list[float] = []
    armed = asyncio.Event()
    release = asyncio.Event()

    async def recording_safety_sleep(seconds: float) -> None:
        slept.append(seconds)
        armed.set()
        await release.wait()

    monkeypatch.setattr(
        measurement_hold_mod, "_measurement_safety_sleep", recording_safety_sleep,
    )
    wl = wake_loop_for_tests(cues=_RefusingCues())

    assert (await wl.measurement_hold.pause_response())["result"] == "ok"
    opening_safety = wl.measurement_hold._safety_task
    await wait_signalled(
        armed, "opening backstop", producer=opening_safety,
    )
    assert slept == [MEASUREMENT_AUTOCLEAR_SEC]

    armed.clear()
    monkeypatch.setattr(
        "jasper.measurement_window.voice_lease.read_measurement_hold",
        lambda: {"active": True, "owner": "crossover_v2", "expires_in_s": 7.0},
    )
    assert await wl.measurement_hold.adopt_live_window() is True
    renewal_safety = wl.measurement_hold._safety_task
    await wait_signalled(
        armed, "renewed backstop", producer=renewal_safety,
    )
    assert slept == [MEASUREMENT_AUTOCLEAR_SEC, MEASUREMENT_AUTOCLEAR_SEC]

    release.set()
    assert renewal_safety is not None
    await renewal_safety
    assert not wl._measurement_active.is_set()


@pytest.mark.parametrize("muted_before", [False, True])
async def test_a_window_restores_the_mute_choice_the_user_holds_at_release(
    monkeypatch, tmp_path, muted_before: bool,
):
    """Wake comes back to the USER's mute choice, including one made mid-sweep."""
    writes: list[bool] = []

    def spy_write(path: str, muted: bool) -> None:
        writes.append(muted)
        write_mic_muted(path, muted)

    monkeypatch.setattr("jasper.voice.wake_loop.write_mic_muted", spy_write)
    wl = wake_loop_for_tests(cues=SpyCues())
    wl._cfg.mic_mute_state_path = str(tmp_path / "mute.env")
    if muted_before:
        assert await wl.mute_mic() == "ok"
    before = len(writes)

    assert (await wl.measurement_hold.pause_response())["result"] == "ok"
    assert wl._measurement_active.is_set()

    # Concurrent actor: the user flips the mic switch while the sweep runs.
    toggled = not muted_before
    assert await (wl.mute_mic() if toggled else wl.unmute_mic()) == "ok"

    assert await wl.measurement_hold.resume() == "ok"

    assert wl._mic_muted is toggled
    assert wl.session_status()["mic_muted"] is toggled
    assert read_mic_muted(wl._cfg.mic_mute_state_path) is toggled
    # The switch wrote once; opening and closing the window wrote nothing.
    assert writes[before:] == [toggled]
