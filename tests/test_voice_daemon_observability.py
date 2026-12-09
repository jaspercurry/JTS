# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

import asyncio
from types import SimpleNamespace

import pytest

from jasper.service_state.tts_routing import FANIN_TTS_SOCKET
from tests._live_turn_fake import silent_frame
from tests._wake_loop import wake_loop_for_tests
from jasper.voice.daemon_main import _tts_ready_detail
from jasper.voice.daemon_main import _serve_while_connecting


def test_tts_ready_detail_reports_outputd_socket() -> None:
    cfg = SimpleNamespace(tts_outputd_socket=FANIN_TTS_SOCKET)

    detail = _tts_ready_detail(cfg)

    assert detail == f"tts_socket={FANIN_TTS_SOCKET}"


def test_wake_ready_detail_names_the_model_when_legs_are_planned() -> None:
    from jasper.voice.daemon_main import _wake_ready_detail

    cfg = SimpleNamespace(wake_model="jarvis_v2")
    assert _wake_ready_detail(cfg, [("on", "Array")]) == "jarvis_v2"


def test_wake_ready_detail_says_disabled_when_no_leg_is_planned() -> None:
    """The startup line must not name a wake model on a speaker that built
    no detector at all — an operator reading `wake=jarvis_v2` on a
    push-to-talk-only box would chase a wake problem that does not exist.

    The exact string is the operator's evidence: the owed #2205 hardware run
    greps the journal for it, so it is pinned here rather than left to drift
    inside run()'s log call.
    """
    from jasper.voice.daemon_main import _wake_ready_detail

    cfg = SimpleNamespace(wake_model="jarvis_v2")
    assert _wake_ready_detail(cfg, []) == "disabled(no wake leg)"


def test_require_usable_input_raises_when_nothing_opened() -> None:
    """A daemon with no wake leg AND no manual mic is permanently deaf.

    Reachable since #2205: a no-room-mic speaker plans zero legs, and the
    manual-mic loop SKIPS a source it cannot open rather than raising. Without
    this guard the daemon would log "ready", keep patting its watchdog on the
    keepalive tick, and never hear anything — a speaker that looks healthy and
    is not. It must park the same clean way a primary mic-open failure does.
    """
    import pytest

    from jasper.runtime.mic_capture import InputDeviceUnavailable
    from jasper.voice.daemon_main import _require_usable_input

    with pytest.raises(InputDeviceUnavailable) as exc:
        _require_usable_input([], [], ["udp:9892"])
    # The declared-but-unopenable device is named, so the journal says WHICH
    # source was expected rather than just "no mic".
    assert exc.value.device == "udp:9892"

    with pytest.raises(InputDeviceUnavailable) as exc:
        _require_usable_input([], [], [])
    assert exc.value.device == "<none>"


def test_require_usable_input_accepts_either_input_alone() -> None:
    """Control: one wake leg is enough, and so is one manual mic on its own —
    the second is the whole point of the accessory-only speaker."""
    from jasper.voice.daemon_main import _require_usable_input

    _require_usable_input([object()], [], [])          # room mic only
    _require_usable_input([], [object()], ["udp:9892"])  # remote only


# ---------------------------------------------------------------------------
# Per-turn latency timeline (`event=turn.timeline`, /state.voice.last_turn_ms)
# ---------------------------------------------------------------------------


def _arm_turn(wl, *, wake: bool) -> None:
    """Park `wl` mid-turn with a freshly anchored timeline.

    `wake` picks which anchor the turn gets, the same way `_begin_turn` does:
    the wake fire that opened it, or nothing — a turn no wake opened
    (push-to-talk, remote) anchors on itself.
    """
    import time

    from jasper.voice.turn_lifecycle import State
    from tests._live_turn_fake import FakeLiveTurn

    wl._turns.state = State.SESSION
    wl._turns.turn = FakeLiveTurn()
    wl._turns.session_id = 1
    wl._turns.bg_tasks = set()
    wl._turns.input.ended = False
    wl._turns.input.speech.silence_started_at = 0.0
    wl._turns.input.started_at = asyncio.get_event_loop().time()
    wl._turn_timeline.anchor_at(time.monotonic() if wake else 0.0)


def _timeline_loop(*, wake: bool):
    """A WakeLoop parked mid-turn, configured for `wake`'s endpointer."""

    wl = wake_loop_for_tests()
    wl._turns.input.speech_seen = True
    wl._turns.input.manual = not wake
    wl._turns.input.manual_frames = int(not wake)  # a button turn that carried audio
    wl._turns.barge_in_active = False
    _arm_turn(wl, wake=wake)
    return wl


async def test_wake_turn_timeline_carries_every_stage_in_order(caplog):
    """The ruler the rest of the loop is tuned against: one line per turn
    whose deltas all count from the wake fire, in the order the stages
    happen. Without the ordering pin a stage anchored on the wrong clock
    still logs a plausible-looking number."""
    import logging

    from tests._log_events import event_fields

    caplog.set_level(logging.INFO, logger="jasper.voice_daemon")
    wl = _timeline_loop(wake=True)

    # Real sleeps between stages so the ordering assertion below is a pin
    # and not six numbers that happen to round to the same millisecond.
    await wl._play_listening_chirp(going_on=True)
    await asyncio.sleep(0.002)
    await wl._send_session_audio(silent_frame())
    await asyncio.sleep(0.002)
    # Silent frame with speech already seen: starts the end-of-utterance
    # silence clock, which is the honest end-of-speech moment.
    await wl._handle_session_frame(silent_frame())
    await asyncio.sleep(0.002)
    await wl._end_session_input("test")
    await asyncio.sleep(0.002)
    await wl._turn_timeline.observer("first_response", event_stage="response_started")()
    await asyncio.sleep(0.002)
    await wl._turn_timeline.observer("first_write")()
    await wl._turns.end("test")

    fields = event_fields(caplog, "turn.timeline")
    assert fields["anchor"] == "wake"
    assert fields["outcome"] == "complete"
    assert fields["endpointer"] == wl._turns.endpointer_label()
    stages = [
        "cue_accepted_ms", "first_audio_to_provider_ms", "speech_end_ms",
        "end_input_ms", "first_response_ms", "first_write_ms", "total_ms",
    ]
    assert [key for key in stages if key in fields] == stages
    deltas = [int(fields[key]) for key in stages]
    assert deltas[0] >= 0
    assert deltas == sorted(deltas)


async def test_manual_turn_anchors_on_itself_and_omits_absent_stages(caplog):
    """A turn no wake opened must say what ms 0 is, and must leave out the
    stages that did not happen rather than reporting them as zero — a
    missing stage read as 0 ms is a wrong number, not a blank one."""
    import logging

    from tests._log_events import event_fields

    caplog.set_level(logging.INFO, logger="jasper.voice_daemon")
    wl = _timeline_loop(wake=False)

    await wl._send_session_audio(silent_frame())
    await wl._end_session_input("test")
    await wl._turns.end("test")

    fields = event_fields(caplog, "turn.timeline")
    assert fields["anchor"] == "manual"
    assert "speech_end_ms" not in fields
    assert "first_response_ms" not in fields
    assert int(fields["first_audio_to_provider_ms"]) >= 0
    assert int(fields["end_input_ms"]) >= 0


async def test_a_wake_that_opened_no_turn_does_not_anchor_a_later_one(caplog):
    """A wake can fire and never open a turn — late cancel, lost peer
    arbitration, spend cap, paused connection all return before
    `_begin_turn`. The stamp it leaves behind must not become the anchor of
    the next press, which would publish a multi-minute turn."""
    import logging
    import time

    from tests._log_events import event_fields

    caplog.set_level(logging.INFO, logger="jasper.voice_daemon")
    wl = _timeline_loop(wake=False)
    wl._wake_event_at_monotonic = time.monotonic() - 300.0

    wl._turn_timeline.anchor_at()
    await wl._end_session_input("test")
    await wl._turns.end("test")

    fields = event_fields(caplog, "turn.timeline")
    assert fields["anchor"] == "manual"
    assert int(fields["total_ms"]) < 1000


async def test_an_aborted_turn_is_journalled_but_not_published_as_the_ruler(
    caplog,
):
    """A failed acquisition closes its clock without replacing completed timing."""
    import logging

    from tests._log_events import event_field_maps

    caplog.set_level(logging.INFO, logger="jasper.voice_daemon")
    wl = _timeline_loop(wake=True)
    await wl._play_listening_chirp(going_on=True)

    await wl._turns.cleanup_after_failed_begin()

    (aborted,) = event_field_maps(caplog, "turn.timeline", outcome="aborted")
    assert aborted["anchor"] == "wake"
    assert int(aborted["cue_accepted_ms"]) >= 0
    assert wl._turn_timeline.anchor == 0.0
    assert wl.session_status()["last_turn_ms"] == {}

    # The next turn anchors fresh rather than inheriting the dead anchor.
    _arm_turn(wl, wake=False)
    await wl._end_session_input("test")
    await wl._turns.end("test")

    (served,) = event_field_maps(caplog, "turn.timeline", outcome="complete")
    assert int(served["total_ms"]) < 1000
    assert "cue_accepted_ms" not in served
    assert wl.session_status()["last_turn_ms"]["outcome"] == "complete"


async def test_push_to_talk_release_stamps_end_of_input(caplog):
    """The button release is an end-of-input like any other and must go
    through the one implementation every endpointer shares. When it did not,
    a whole class of turn had a hole where `end_input_ms` belongs."""
    import logging

    from tests._log_events import event_fields

    caplog.set_level(logging.INFO, logger="jasper.voice_daemon")
    wl = _timeline_loop(wake=False)

    assert await wl.manual_session_end() == "OK"
    await wl._turns.end("test")

    assert wl._turns.input.ended is True
    assert wl._turns.turn is None
    assert "end_input_ms" in event_fields(caplog, "turn.timeline")


async def test_session_status_publishes_the_last_turn_timeline():
    """`/state.voice.last_turn_ms` is the surface an operator reads without
    a journal; it stays empty until a turn has actually been served."""
    wl = _timeline_loop(wake=True)
    assert wl.session_status()["last_turn_ms"] == {}

    await wl._end_session_input("test")
    await wl._turn_timeline.observer("first_response", event_stage="response_started")()
    await wl._turn_timeline.observer("first_write")()
    await wl._turns.end("test")

    last = wl.session_status()["last_turn_ms"]
    assert last["anchor"] == "wake"
    assert last["outcome"] == "complete"
    assert last["end_input_ms"] <= last["total_ms"]
    # The second half of the ten-turn ruler: the hand-off to fan-in is the
    # last moment this daemon can time, so the operator reads it here.
    assert last["first_response_ms"] <= last["first_write_ms"] <= last["total_ms"]


async def test_acquire_drain_stamps_first_audio_before_it_sends():
    """A sourced push-to-talk turn's first bytes reach the provider through
    the acquire drain, not `_send_session_audio`. Stamping on the way out
    would charge the whole drain — every buffered frame — to the provider."""
    wl = _timeline_loop(wake=False)
    stamped_when_sent: list[bool] = []

    async def _send_audio(_pcm) -> None:
        stamped_when_sent.append(
            "first_audio_to_provider" in wl._turn_timeline.stages,
        )

    wl._turns.turn.send_audio = _send_audio
    wl._acquire_buffer.extend([silent_frame(), silent_frame()])

    drained, _ = await wl._drain_acquire_audio()

    assert drained == 2
    assert stamped_when_sent[0] is True


async def test_background_connect_failure_ends_the_run() -> None:
    """Backgrounding the connect must not swallow it: a failure the
    supervisor cannot retry past still ends `run()` non-zero."""

    async def _connect() -> None:
        raise RuntimeError("connect failed")

    async def _serve() -> None:
        await asyncio.sleep(3600)

    with pytest.raises(RuntimeError):
        await _serve_while_connecting(_connect, _serve)


async def test_a_connect_failing_in_the_same_tick_as_the_serve_ends_the_run(
) -> None:
    """Both tasks can land in one tick — a stop that races the failure.
    The connect's exception must still reach `main()`; swallowing it
    exits 0, which `Restart=on-failure` does not restart."""

    async def _connect() -> None:
        raise RuntimeError("connect failed")

    async def _serve() -> None:
        return None

    with pytest.raises(RuntimeError):
        await _serve_while_connecting(_connect, _serve)


async def test_a_connect_that_returns_leaves_the_daemon_serving() -> None:
    """A connect handed over to the reconnect supervisor returns normally
    — the speaker keeps hearing and cues the outage, it does not exit."""
    stop = asyncio.Event()

    async def _connect() -> None:
        return None

    async def _serve() -> None:
        await stop.wait()

    task = asyncio.ensure_future(_serve_while_connecting(_connect, _serve))
    await asyncio.sleep(0.05)
    assert not task.done()
    stop.set()
    await asyncio.wait_for(task, timeout=5.0)


async def test_stop_cancels_a_still_dialling_connect() -> None:
    """SIGTERM ends the wake loop; a connect still waiting on the WAN must
    not outlive it — the unit's TimeoutStopSec bounds the stop."""
    dialling = asyncio.Event()
    cancelled = asyncio.Event()
    stop = asyncio.Event()

    async def _connect() -> None:
        dialling.set()
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    async def _serve() -> None:
        await stop.wait()

    task = asyncio.ensure_future(_serve_while_connecting(_connect, _serve))
    await asyncio.wait_for(dialling.wait(), timeout=5.0)
    stop.set()
    await asyncio.wait_for(task, timeout=5.0)
    assert cancelled.is_set()


# ---------------------------------------------------------------------------
# session_status — runtime-armed legs surfaced in /state (observability)
# ---------------------------------------------------------------------------


def _wake_loop_with_legs(*tokens):
    """A WakeLoop with exactly the given wake-input legs armed, in order."""
    from unittest.mock import MagicMock

    from jasper.voice.wake_detect import LegRuntime
    from jasper.playback_state.wake_legs import by_token

    return wake_loop_for_tests(legs=[
        LegRuntime(by_token(token), MagicMock(), MagicMock(), None)
        for token in tokens
    ])


@pytest.mark.parametrize(("tokens", "armed"), [(("on",), ["on"]), ((), [])])
def test_session_status_reports_the_armed_wake_leg(tokens, armed):
    """/state.voice.wake_legs is what the daemon opened: the one "on" leg,
    or nothing on a push-to-talk-only speaker. jasper-doctor's `Wake leg`
    row reads it."""
    wl = _wake_loop_with_legs(*tokens)
    assert wl.session_status()["wake_legs"] == armed


async def test_wake_leg_death_ends_run_so_the_unit_restarts():
    """The wake leg is run()'s own loop, not a supervised task: when its
    frames raise, run() raises the same error, the process exits non-zero and
    jasper-voice.service `Restart=` revives it. Swallowing it would leave a
    daemon that pats nothing and hears nothing (rule 6)."""

    class _DeadMic:
        async def frames(self):
            raise OSError("capture died")
            yield None

    wl = _wake_loop_with_legs("on")
    wl._heartbeat = None
    wl._mic = _DeadMic()
    with pytest.raises(OSError):
        await asyncio.wait_for(wl.run(), timeout=2.0)


@pytest.mark.parametrize(
    "case",
    ["raises", "returns_while_running", "returns_while_stopping", "cancelled"],
)
async def test_manual_mic_task_death_logs_leg_died(case, caplog):
    """`_leg_task_dead` decides when a push-to-talk source's task counts as
    dead, and `wake.leg_died` reports it. Covers every way the task can
    finish: an unhandled exception (dead, logged), returning while still
    running with no exception (a dead mic — dead, logged), returning because
    `_stop_event` was set (the loop's own shutdown path — not a death, not
    logged), and external cancellation (also not a death, not logged). The
    "on" leg (driven inline by run(), not by a task) stays armed throughout."""
    import logging
    from unittest.mock import MagicMock

    from jasper.voice.wake_detect import LegRuntime
    from jasper.playback_state.wake_legs import by_token
    from tests._log_events import event_fields, event_records
    from tests._manual_mics import remote_mic

    caplog.set_level(logging.INFO, logger="jasper.voice_daemon")
    wl = wake_loop_for_tests(
        legs=[LegRuntime(by_token("on"), MagicMock(), MagicMock(), None)],
        manual_mics=[remote_mic()],
    )
    wl._heartbeat = None

    async def _manual_loop(_source_id: str) -> None:
        if case == "raises":
            raise RuntimeError("boom")
        if case == "returns_while_stopping":
            while not wl._stop_event.is_set():
                await asyncio.sleep(0)
            return
        if case == "cancelled":
            await asyncio.Event().wait()
        # returns_while_running: fall through and return immediately.

    wl._manual_mic_loop = _manual_loop

    class _IdleMic:
        async def frames(self):
            while True:
                await asyncio.sleep(0)
                yield None

    class _SlowMic:
        """Keeps run()'s own primary loop parked mid-frame, so its
        stop-event teardown can't race ahead of this test's assertions —
        real time never advances while the test only does `sleep(0)`."""

        async def frames(self):
            while True:
                await asyncio.sleep(1.0)
                yield None

    wl._mic = _SlowMic() if case == "returns_while_stopping" else _IdleMic()

    run_task = asyncio.create_task(wl.run())
    try:
        for _ in range(200):
            if wl._manual_tasks:
                break
            await asyncio.sleep(0)
        else:
            pytest.fail("the manual-mic task was never created")
        manual_task = wl._manual_tasks[0]

        if case == "cancelled":
            manual_task.cancel()
        elif case == "returns_while_stopping":
            wl._stop_event.set()

        for _ in range(200):
            if manual_task.done():
                break
            await asyncio.sleep(0)
        else:
            pytest.fail("the manual-mic task never completed")
        # The done-callback fires via call_soon, one tick after the task
        # itself transitions to done — a few extra yields make sure it ran.
        for _ in range(10):
            await asyncio.sleep(0)

        died = event_records(caplog, "wake.leg_died")
        assert wl.session_status()["wake_legs"] == ["on"]

        if case in ("raises", "returns_while_running"):
            fields = event_fields(caplog, "wake.leg_died")
            assert fields["leg"] == "wiim_remote_2"
            assert fields["exc_type"] == (
                "RuntimeError" if case == "raises" else "none"
            )
            assert died[0].levelno == logging.WARNING
        else:
            assert died == []
    finally:
        wl._stop_event.set()
        await asyncio.wait_for(run_task, timeout=2.0)


def test_session_status_surfaces_tool_pack_outcomes():
    """session_status surfaces the per-pack tool-registration outcomes so a
    pack that silently failed to build (event=tool_pack.build_failed) is
    visible in /state.voice + jasper-doctor, not only the journal. The
    field is opaque passthrough — whatever outcomes_to_state produced."""
    wl = _wake_loop_with_legs("on")
    packs = [
        {"name": "audio", "status": "registered", "tool_count": 5,
         "error": None},
        {"name": "spotify", "status": "failed", "tool_count": 0,
         "error": "ImportError('spotipy')"},
    ]
    wl._tool_packs = packs
    assert wl.session_status()["tool_packs"] == packs


def test_session_status_tool_packs_defaults_empty():
    """Built without the pack walk (the test seam / a caller that omits
    tool_packs), the field is an empty list, never missing."""
    wl = _wake_loop_with_legs("on")
    assert wl.session_status()["tool_packs"] == []


async def test_turn_clock_opens_before_chirp_preparation_failure():
    wl = _timeline_loop(wake=True)
    old_event = wl._turn_timeline.event_id
    observed = []
    async def fail_prepare():
        observed.append(wl.session_status()["turn_event_id"])
        raise OSError()
    wl._assistant_output.prepare_loudness = fail_prepare
    with pytest.raises(OSError):
        await wl._begin_turn(listening_feedback=True)
    assert observed[0] is not None and observed[0] != old_event
    assert wl._turn_timeline.anchor == 0.0
