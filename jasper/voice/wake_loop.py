# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The wake -> LLM loop: ``WakeLoop`` is the sole consumer of the primary mic."""

from __future__ import annotations

import asyncio
import logging
import sys
import time
from collections import deque
from functools import partial
from collections.abc import Awaitable, Callable, Coroutine
from datetime import datetime, timezone

from jasper.platform.log_event import log_event

from jasper.voice.audio_buffer import AudioBuffer
from jasper.voice.mic_capture import InputDeviceUnavailable, MicCapture
from jasper.voice.tts_playout import TtsPlayout
from jasper.voice.wake_events import WakeEventStore
from .cues.manager import AudioCueManager
from jasper.voice.vad import SpeechVAD
from .config import Config
from jasper.voice.conversation_history import ConversationStore
from jasper.platform.watchdog import Heartbeat
from jasper.tools.timers import Timer, announcement_text
from jasper.voice.usage import (
    SpendCap,
    UsageStore,
)
from .session import LiveConnection
from .content_activity import ContentActivityTracker
from .conversation_capture import ConversationCapture
from .catalog import InterruptReconcile, resolve_interrupt_reconcile
from .speech_activity import (
    END_OF_UTTERANCE_SPEECH_THRESHOLD,
)
from ._base import SESSION_CLOSE_TIMEOUT_SEC
from ._tasks import cancel_tracked_tasks, capture_cleanup_error, track_task
from .input_policy import contract_from_config
from jasper.measurement_window.voice_lease import MeasurementHold
from .peering_client import PeeringClient
from .wake_detect import (
    WAKE_REFRACTORY_SEC,
    LegRuntime,
    WakeLegs,
)
from .turn_timeline import TurnTimeline
from .turn_lifecycle import (
    InputAdmissionClosed,
    State,
    TurnInput,
    TurnLifecycle,
)
from .push_to_talk import (
    PTT_KEEPALIVE_INTERVAL_SEC,
    ManualMicRuntime,
    PushToTalk,
    keepalive_ticks,
)
from .wake_telemetry import WakeTelemetry
from .assistant_output import (
    INTERNAL_ERROR_CUE_SLUG,
    AssistantOutput,
    FanInDucker,
)
from .output_gate import AssistantOutputGate
from jasper.volume.volume_coordinator import VolumeCoordinator
from jasper.mics.mute_persistence import read_mic_muted, write_mic_muted

logger = logging.getLogger(__name__)
EX_CONFIG_EXIT = 78
VOICE_PROVIDER_NOT_CONFIGURED_EXIT = EX_CONFIG_EXIT
VOICE_STARTUP_CONFIG_ERROR_EXIT = EX_CONFIG_EXIT
# os.EX_NOINPUT: no microphone could be opened at startup. Distinct from
# EX_CONFIG so doctor and /state can tell "no usable mic" from "no provider".
# jasper-voice.service lists it in SuccessExitStatus + RestartPreventExitStatus,
# so the daemon parks clean until the AEC reconciler / udev restarts it.
VOICE_MIC_UNAVAILABLE_EXIT = 66


# How long a wake or a button start waits out a paused connection before
# giving up. Most pauses are a planned session rotation, one teardown plus one
# connect (p50 ~350 ms, p99 5.3 s). The bound keeps the button's reply inside
# jasper.platform.control_client.DEFAULT_TIMEOUT (2.0 s) with room for the
# round trip.
PAUSED_CONNECTION_WAIT_SEC = 1.2

# Between two tries of a due timer that nothing held back and that did not
# sound, e.g. while fan-in restarts. Each try logs its failure.
TIMER_RETRY_SEC = 5.0

# Wake fires at the end of "Hey Jarvis". Keep 7 × 80 ms of pre-roll so
# a fast speaker's command onset survives that detection delay.
PRE_ROLL_FRAMES = 7


class WakeLoop:
    """Sole consumer of the primary mic: each frame goes to the wake-word
    detector (WAKE state) or to the active live turn (SESSION state)."""

    def __init__(
        self,
        cfg: Config,
        tts: TtsPlayout,
        connection: LiveConnection,
        ducker: FanInDucker,
        content_activity: ContentActivityTracker,
        usage_store: UsageStore,
        spend_cap: SpendCap,
        stop_event: asyncio.Event,
        volume_coordinator: "VolumeCoordinator",
        *,
        leg: LegRuntime | None,
        cues: AudioCueManager | None = None,
        heartbeat: "Heartbeat | None" = None,
        wake_event_store: WakeEventStore | None = None,
        tool_packs: list[dict] | None = None,
        conversation_store: ConversationStore | None = None,
        manual_mics: "list[ManualMicRuntime] | None" = None,
        vad: SpeechVAD | None = None,
        initial_mic_muted: bool | None = None,
        barge_in_reconcile: InterruptReconcile | None = None,
    ) -> None:
        self._assistant_output = AssistantOutput(
            cfg, tts, ducker, cues, volume_coordinator,
        )
        # Serialized by outcomes_to_state; opaque here.
        self._tool_packs: list[dict] = tool_packs or []
        self._connection = connection
        self._content_activity = content_activity
        self._wake_legs = WakeLegs(
            leg,
            music_dbfs=self._read_music_dbfs,
            mic_muted=lambda: self._mic_muted,
        )
        self._push_to_talk = PushToTalk(
            manual_mics or [], have_wake_legs=self._wake_legs.on is not None,
        )
        # Absent on a push-to-talk-only speaker, which has no always-listening
        # microphone.
        _on = self._wake_legs.on
        self._mic = _on.mic if _on is not None else None
        self._usage_store = usage_store
        self._spend_cap = spend_cap
        self._conversation_capture = ConversationCapture(
            store=conversation_store, voice_provider=cfg.voice_provider,
        )
        self._stop_event = stop_event
        # Bumped on every mic frame, which proves that audio capture is alive
        # AND the async loop is iterating.
        self._heartbeat = heartbeat

        # None on a push-to-talk-only daemon: a button turn never reads it, and
        # `SpeechVAD()` is what pulls openwakeword + onnxruntime into resident
        # memory. See ADR-0217.
        self._vad: SpeechVAD | None = vad
        if self._vad is None and not self._push_to_talk.only:
            self._vad = SpeechVAD()

        self._timer_announcement = asyncio.Lock()
        self._fire_and_forget: set[asyncio.Task] = set()
        self._manual_tasks: list[asyncio.Task[None]] = []

        # While set, mic frames are dropped so a measurement sweep reaches
        # neither the wake word nor a session. `MeasurementHold` is the only
        # writer; every path here only reads the gate.
        self._measurement_active: asyncio.Event = asyncio.Event()
        self.measurement_hold = MeasurementHold(
            self._assistant_output, self._measurement_active, self._content_activity,
            invalidate_input=lambda reason: self._invalidate_input(reason),
            session_active=lambda: self._turns.state is State.SESSION,
        )

        # While True, mic frames are drained but reach neither wake detection
        # nor a session. Persisted, because mute is a privacy promise and a
        # silent un-mute on restart breaks it.
        self._mic_muted = (
            read_mic_muted(cfg.mic_mute_state_path)
            if initial_mic_muted is None else initial_mic_muted
        )
        if self._mic_muted:
            logger.info(
                "mic mute: restored from %s (mic is muted at startup)",
                cfg.mic_mute_state_path,
            )

        # Monotonic time of the last wake fire; 0.0 before the first. Only a
        # turn the wake path itself opens may read it (`_begin_turn(anchor_at=)`),
        # because a wake that opens no turn leaves it set.
        self._wake_event_at_monotonic: float = 0.0

        self._barge_in_reference_available = contract_from_config(cfg).echo_cancelled
        # Reported so that a durable barge-in (needs_client_truncate) can be
        # told from a cosmetic one (server_self_truncates: the reconcile is a
        # no-op, so a real-time provider may resume).
        self._barge_in_reconcile = (
            resolve_interrupt_reconcile(cfg.voice_provider)
            if barge_in_reconcile is None else barge_in_reconcile
        )
        # A daemon-lifetime total, not per turn: a per-turn counter reads 0
        # between turns, exactly when /state is polled.
        self._barge_in_count: int = 0
        self._barge_in_last_at: str | None = None
        self._barge_in_last_leg: str | None = None
        # The frozen prefix belongs to the accepted wake or manual start; only
        # later frames enter the acquire buffer.
        self._pre_roll: deque = deque(maxlen=PRE_ROLL_FRAMES)
        self._frozen_pre_roll: tuple | None = None

        self._wake_telemetry = WakeTelemetry(
            store=wake_event_store,
            wake_model=cfg.wake_model,
            voice_provider=cfg.voice_provider,
        )
        self._turn_timeline = TurnTimeline(
            self._wake_telemetry,
            endpointer=lambda: self._turns.endpointer_label(),
        )
        self._acquiring: bool = False
        self._acquire_input_epoch = 0.0
        self._acquire_buffer = AudioBuffer()
        self._input_gaps = 0
        self._acquire_drops_reported = 0
        self._input_last_age_ms = 0
        self._input_max_age_ms = 0
        self._input_suspended: set[str] = set()
        self._input_admit_after = 0.0
        self._input_invalidation_reason = "MUTED"

        self._peering = PeeringClient(enabled=cfg.peering_enabled)
        # Late-bound: a test that rebinds `_play_cue` or
        # `_create_fire_and_forget_task` must still be the one teardown reaches.
        self._turns = TurnLifecycle(
            self._assistant_output,
            connection,
            content_activity,
            usage_store,
            spend_cap,
            self._push_to_talk,
            timeline=self._turn_timeline,
            peering=self._peering,
            wake_telemetry=self._wake_telemetry,
            conversation_capture=self._conversation_capture,
            measurement_active=self._measurement_active,
            check_admission=lambda epoch: self._check_input_admission(epoch),
            turn_input=lambda *, pre_roll: TurnInput(
                self._acquire_input_epoch if self._acquiring
                else self._input_admit_after,
                (
                    tuple(self._pre_roll) if self._frozen_pre_roll is None
                    else self._frozen_pre_roll
                ) if pre_roll else (),
            ),
            acquire_anchor=lambda: (
                self._input_admit_after if self._acquiring else 0.0
            ),
            reset_input=lambda: self._reset_session_input(),
            listening_chirp=lambda: self._play_listening_chirp(going_on=True),
            barge_in_reference=lambda: self._barge_in_reference_available,
            spawn=lambda coro, *, name: self._create_fire_and_forget_task(
                coro, name=name,
            ),
            arm_refractory=lambda: self._arm_wake_refractory(),
            play_cue=lambda slug: self._play_cue(slug),
            mic_muted=lambda: self._mic_muted,
        )

    def _arm_wake_refractory(self) -> None:
        self._wake_legs.refractory_until = (
            asyncio.get_event_loop().time() + WAKE_REFRACTORY_SEC
        )

    @property
    def _output_gate(self) -> AssistantOutputGate:
        return self._assistant_output.gate

    @property
    def _cfg(self) -> Config:
        return self._assistant_output.cfg

    @property
    def _tts(self) -> TtsPlayout:
        return self._assistant_output.tts

    @property
    def _cues(self) -> AudioCueManager | None:
        return self._assistant_output._cues

    @property
    def _ducker(self) -> FanInDucker:
        return self._assistant_output.ducker

    def _create_fire_and_forget_task(
        self,
        coro: Coroutine[object, object, object],
        *,
        name: str,
    ) -> asyncio.Task:
        return track_task(
            asyncio.create_task(coro, name=name),
            self._fire_and_forget,
            label=name,
        )

    async def _cancel_fire_and_forget_tasks(self) -> None:
        """Sweep tracked side-work, giving a turn release its close first: a
        live session left open keeps billing per connected minute."""
        if (release := self._turns.take_pending_release()) is not None:
            await asyncio.wait({release}, timeout=SESSION_CLOSE_TIMEOUT_SEC)
        await cancel_tracked_tasks(self._fire_and_forget)

    async def play_cue(self, slug: str) -> str:
        return await self._assistant_output.play_cue_admitted(slug)

    async def play_supervisor_cue(self, slug: str) -> str:
        """Cue for a notification from a background supervisor.

        Skips while a turn is in flight: a cue on top of the one TTS output
        stream would garble both. If the connection is wedged, the next wake
        plays the same cue anyway."""
        if self._turns.state is State.SESSION:
            return "skipped_session_active"
        if self._output_gate.is_active:
            return self._assistant_output.admission_refusal() or "skipped_output_active"
        return await self.play_cue(slug)

    async def announce_timer(self, timer: "Timer") -> None:
        """Speak a timer that fired; the `TimerScheduler` hook.

        It waits for the end of a conversation, of other assistant output and
        of a measurement, however long, and tries again until the timer has
        sounded. Due timers speak one after the other, the first due first.
        When the words cannot be made, the cue of the current outage sounds.
        Without an outage no cue is true, and the timer is dropped.
        """
        text = announcement_text(timer)
        async with self._timer_announcement:
            while True:
                while self._timer_must_wait():
                    await asyncio.sleep(0.5)
                late_sec = round(time.time() - timer.fire_at)
                cue = None
                if self._cues is not None and await self._cues.prerender_text(text):
                    sounded = await self._play_dynamic_text(text)
                elif cue := self._outage_cue_slug():
                    sounded = await self._play_cue(cue)
                else:
                    log_event(
                        logger, "timer.dropped", id=timer.id, late_sec=late_sec,
                        reason="no_words", level=logging.WARNING,
                    )
                    return
                if sounded:
                    break
                await asyncio.sleep(TIMER_RETRY_SEC)
        log_event(
            logger, "timer.announced", id=timer.id, late_sec=late_sec, cue=cue,
        )

    def _timer_must_wait(self) -> bool:
        return (
            self._acquiring
            or self._turns.state is State.SESSION
            or self._output_gate.is_active
            or self._assistant_output.admission_refusal() is not None
            or self._stop_event.is_set()
        )

    def close_conversation_store(self) -> None:
        self._conversation_capture.close()

    async def _play_dynamic_text(self, text: str) -> bool:
        return await self._assistant_output.play_dynamic_text(text)

    async def _play_cue(self, slug: str) -> bool:
        return await self._assistant_output.play_cue(slug)

    def _leg_task_dead(self, task: "asyncio.Task[None]") -> bool:
        """Exited on its own: not cancelled, and not returned cleanly because
        `_stop_event` was set."""
        if not task.done() or task.cancelled():
            return False
        return not (task.exception() is None and self._stop_event.is_set())

    def _on_leg_task_done(
        self, name: str, task: "asyncio.Task[None]",
    ) -> None:
        """Make a dead manual-mic loop visible in the journal.

        No restart and no cue. Not an `asyncio.TaskGroup`, which would cancel
        every sibling source the moment one fails.
        """
        if not self._leg_task_dead(task):
            return
        exc = task.exception()
        if exc is None:
            log_event(
                logger, "wake.leg_died", leg=name, exc_type="none",
                level=logging.WARNING,
            )
            return
        log_event(
            logger, "wake.leg_died", leg=name, exc_type=type(exc).__name__,
            level=logging.WARNING,
        )

    async def run(self) -> None:
        # A death of the main loop below ends run(), so the unit exits and
        # Restart= revives it; a stalled feed stops the heartbeat and
        # WatchdogSec= does the same.
        self._manual_tasks = []
        for _source_id in self._push_to_talk.sources:
            _manual_task = asyncio.create_task(
                self._manual_mic_loop(_source_id),
                name=f"manual-mic-{_source_id}",
            )
            _manual_task.add_done_callback(partial(self._on_leg_task_done, _source_id))
            self._manual_tasks.append(_manual_task)
        if self._manual_tasks:
            log_event(
                logger,
                "manual_mic.sources_enabled",
                sources=",".join(sorted(self._push_to_talk.sources)),
            )
        # A push-to-talk-only speaker has no primary mic to iterate; the ticks
        # (None) keep the heartbeat fed. Branches on `_push_to_talk.only`, not
        # on `_mic is None`: with neither a wake leg nor a manual mic, raising
        # beats a deaf speaker that pats its watchdog and looks healthy.
        if self._push_to_talk.only:
            _frames = keepalive_ticks()
            log_event(
                logger,
                "voice.push_to_talk_only",
                sources=",".join(sorted(self._push_to_talk.sources)),
                keepalive_sec=PTT_KEEPALIVE_INTERVAL_SEC,
            )
        else:
            if self._mic is None:
                # Unreachable while `_require_usable_input` holds. Raising this
                # type gives the clean VOICE_MIC_UNAVAILABLE_EXIT park; a bare
                # AttributeError would walk the unit into `failed`.
                raise InputDeviceUnavailable(
                    "no primary capture and not push-to-talk-only — "
                    "impossible state; parking"
                )
            _frames = self._mic.frames()
        try:
            async for frame in _frames:
                if self._heartbeat is not None:
                    self._heartbeat.bump()
                if self._stop_event.is_set():
                    if self._turns.state is State.SESSION:
                        await self._turns.end("stopping")
                    return
                if frame is None:
                    # A keepalive tick, not audio.
                    continue

                # No pre-roll append: test-tone audio in it would be prepended
                # to the turn that starts right after the window closes.
                if self._measurement_active.is_set():
                    self._input_suspended.add("on")
                    continue

                # Drained, not left queued: that would backpressure the AEC
                # bridge / mic capture. No pre-roll append: it would prepend
                # mute-era audio to the first turn after unmute.
                if self._mic_muted:
                    self._input_suspended.add("on")
                    continue

                captured_at, gap = self._capture_input(self._mic, "on")
                if captured_at < self._input_admit_after:
                    continue
                self._pre_roll.append(frame)
                # Filled in both states, so the pre-fire context is on hand
                # the moment a wake fires.
                self._wake_legs.capture_ring_on.append(frame)

                if self._acquiring:
                    if self._push_to_talk.active_source is None:
                        self._acquire_buffer.append(frame, captured_at, discontinuity=gap)
                    continue

                if self._turns.state is State.WAKE:
                    await self._handle_wake_frame(frame)
                else:
                    if self._push_to_talk.active_source is not None:
                        continue
                    await self._handle_session_frame(frame, captured_at=captured_at)
        finally:
            # Producers first: a live manual-mic loop can still enqueue tasks
            # into _fire_and_forget after its sweep.
            _all_tasks = tuple(self._manual_tasks)
            for _t in _all_tasks:
                _t.cancel()
            for _t in _all_tasks:
                try:
                    await _t
                except (asyncio.CancelledError, Exception):  # noqa: BLE001
                    pass
            self._manual_tasks = []
            await self._cancel_fire_and_forget_tasks()

    async def _manual_mic_loop(self, source_id: str) -> None:
        rt = self._push_to_talk.sources[source_id]
        async for frame in rt.mic.frames():
            if self._stop_event.is_set():
                return
            if self._measurement_active.is_set() or self._mic_muted:
                self._input_suspended.add(source_id)
                continue
            if self._push_to_talk.active_source != source_id:
                continue
            captured_at, gap = self._capture_input(rt.mic, source_id)
            if captured_at < self._input_admit_after:
                continue
            if self._acquiring:
                self._acquire_buffer.append(frame, captured_at, discontinuity=gap)
                continue
            if self._turns.state is State.SESSION:
                await self._handle_session_frame(frame, captured_at=captured_at)

    def _note_input_age(self, captured_at: float) -> None:
        self._input_last_age_ms = max(0, round((time.monotonic() - captured_at) * 1000))
        self._input_max_age_ms = max(self._input_max_age_ms, self._input_last_age_ms)

    def _capture_input(self, mic, source: str) -> tuple[float, bool]:
        captured = getattr(mic, "last_frame", None)
        captured_at = captured.captured_at if captured is not None else time.monotonic()
        if source == (self._push_to_talk.active_source or "on"):
            self._note_input_age(captured_at)
        gap = bool(captured and captured.discontinuity) or source in self._input_suspended
        self._input_suspended.discard(source)
        if gap:
            self._input_gaps += 1
            self._wake_legs.reset_leg(source)
            if source == "on":
                self._pre_roll.clear()
            if not self._acquiring and source == (self._push_to_talk.active_source or "on"):
                self._reset_session_input()
            log_event(logger, "voice.input_gap", source=source,
                      dropped_frames=getattr(mic, "dropped_frames", 0))
        return captured_at, gap

    def _reset_session_input(self) -> None:
        if self._vad is not None:
            self._vad.reset()
        self._turns.input.reset_gap()

    async def _play_mute_click(self, *, going_on: bool) -> None:
        await self._assistant_output.play_mute_click(going_on=going_on)

    def _play_listening_chirp(self, *, going_on: bool) -> Coroutine[object, object, None]:
        return self._assistant_output.listening_chirp(
            going_on=going_on,
            on_attempt=self._turn_timeline.observer("cue_attempt") if going_on else None,
            on_first_write=self._turn_timeline.observer("cue_accepted") if going_on else None,
        )

    def _invalidate_input(self, reason: str) -> None:
        if self._turns.turn is not None:
            self._turns.turn.discard_input()
        self._input_admit_after = time.monotonic()
        self._input_invalidation_reason = reason
        if self._wake_legs.on is not None:
            self._input_suspended.add("on")
        self._input_suspended.update(self._push_to_talk.sources)
        self._pre_roll.clear()
        self._frozen_pre_roll = None
        self._acquire_buffer.clear()
        self._wake_legs.clear_rings()

    async def mute_mic(self) -> str:
        """Mute the mic and end the active turn at once. Idempotent."""
        if self._mic_muted:
            return "ok"
        self._mic_muted = True
        self._invalidate_input("MUTED")
        if self._turns.state is State.SESSION:
            try:
                await self._turns.end("mic_muted")
            except Exception as e:  # noqa: BLE001
                logger.warning("ending turn on mic mute: %s", e)
        write_mic_muted(self._cfg.mic_mute_state_path, True)
        log_event(logger, "mic.mute")
        await self._play_mute_click(going_on=False)
        return "ok"

    async def unmute_mic(self) -> str:
        if not self._mic_muted:
            return "ok"
        self._mic_muted = False
        self._invalidate_input("MUTED")
        write_mic_muted(self._cfg.mic_mute_state_path, False)
        log_event(logger, "mic.unmute")
        await self._play_mute_click(going_on=True)
        return "ok"

    def _read_music_dbfs(self) -> float | None:
        """Playback RMS. A cached read, so it is safe on the wake hot path."""
        return self._content_activity.music_dbfs

    async def _handle_wake_frame(self, frame) -> None:
        """Score one WAKE-state frame; a fire freezes the pre-roll and opens
        the turn from a background task."""
        fire = self._wake_legs.score_frame(
            frame,
            capture_event=self._wake_telemetry.store is not None,
        )
        if fire is None:
            return

        self._wake_event_at_monotonic = fire.at_monotonic
        self._frozen_pre_roll = tuple(self._pre_roll)
        self._acquire_input_epoch = self._input_admit_after
        self._acquiring = True
        self._acquire_buffer.clear()

        # `can_serve` lets the fleet prefer a peer that can serve. We bid even
        # when blocked, so exactly one peer plays the failure cue when every
        # peer is blocked.
        spend_allowed = self._spend_cap.allowed()
        conn_paused = self._connection.is_paused()
        can_serve = spend_allowed and not conn_paused

        # In the background, so the mic loop keeps filling the acquire buffer.
        self._create_fire_and_forget_task(
            self._arbitrate_acquire_drain(
                score=fire.score,
                rms_dbfs=fire.rms_dbfs,
                spend_allowed=spend_allowed,
                conn_paused=conn_paused,
                can_serve=can_serve,
                wake_event=fire.wake_event,
            ),
            name="wake-arbitrate-acquire-drain",
        )

    def bind_tool_dispatch(self) -> Callable[[str, str], Awaitable[None]]:
        return self._wake_telemetry.bind_tool_dispatch()

    def _outage_cue_slug(self) -> str | None:
        """None on a healthy connection."""
        if self._connection.is_paused() or self._connection.last_failure_detail():
            return self._connection.wake_cue()
        return None

    def _connection_failure_cue_slug(self) -> str:
        """An acquire error on a healthy connection is usually local."""
        return self._outage_cue_slug() or INTERNAL_ERROR_CUE_SLUG

    async def _cleanup_failed_begin_logged(self) -> None:
        """Cleanup errors must not skip the refusal cue and leave a press
        unanswered."""
        try:
            if self._turns.output_episode is not None:
                await self._turns.cleanup_after_failed_begin()
        except Exception as cleanup_error:  # noqa: BLE001
            log_event(
                logger,
                "turn.begin_cleanup_failed",
                level=logging.ERROR,
                exc_type=type(cleanup_error).__name__,
                err=str(cleanup_error),
            )

    async def _arbitrate_acquire_drain(
        self,
        *,
        score: float,
        rms_dbfs: float | None,
        spend_allowed: bool,
        conn_paused: bool,
        can_serve: bool,
        wake_event: dict | None = None,
    ) -> None:
        """Only the arbitration winner plays a cue, so N peers do not fire N."""
        try:
            # Mute or a measurement window can land after _handle_wake_frame
            # spawned this task. Checked twice: now, and again after the
            # arbitration await, which can take up to 500 ms.
            if self._wake_late_cancelled("pre_arb"):
                await self._wake_telemetry.stage("late_cancel")
                await self._wake_telemetry.outcome("late_cancel", "pre_arb")
                return

            self._check_input_admission(self._acquire_input_epoch)
            if wake_event is not None:
                event_id = await self._wake_telemetry.on_fire(**wake_event)
                if event_id is not None:
                    self._create_fire_and_forget_task(
                        self._wake_telemetry.finalize_event_audio(
                            event_id, snapshot=self._wake_legs.snapshot,
                        ),
                        name="wake-event-audio-finalize",
                    )

            decision = await self._peering.arbitrate(
                score=score, snr_db=None, rms_dbfs=rms_dbfs,
                can_serve=can_serve,
            )
            if decision == "LOSE":
                log_event(logger, "peering.wake.lost", score=f"{score:.2f}")
                await self._wake_telemetry.stage("peer_lost")
                await self._wake_telemetry.outcome("peer_lost")
                return

            if self._wake_late_cancelled("post_arb"):
                await self._wake_telemetry.stage("late_cancel")
                await self._wake_telemetry.outcome("late_cancel", "post_arb")
                return

            if not spend_allowed:
                log_event(logger, "wake.refused", reason="spend_cap_reached")
                await self._wake_telemetry.stage("gate_blocked")
                await self._wake_telemetry.outcome("gate_blocked", "spend_cap_reached")
                await self._play_cue("spend_cap_reached")
                return
            # `conn_paused` was read before arbitration. A planned session
            # rotation clears on its own, so wait before the "can't connect" cue.
            if conn_paused and not await self._await_connection(
                PAUSED_CONNECTION_WAIT_SEC,
            ):
                log_event(logger, "wake.refused", reason="connection_paused")
                await self._wake_telemetry.stage("gate_blocked")
                await self._wake_telemetry.outcome("gate_blocked", "connection_paused")
                # The cue comes first: nothing after it may swallow the
                # household's answer.
                await self._play_cue(self._connection.wake_cue())
                return

            await self._begin_turn(
                listening_feedback=True,
                anchor_at=self._wake_event_at_monotonic,
            )
            await self._wake_telemetry.stage("turn_opened")
            await self._peering.session_started(has_turn=self._turns.turn is not None)

            await self._drain_acquire_audio()
        except InputAdmissionClosed:
            await self._wake_telemetry.stage("late_cancel")
            await self._wake_telemetry.outcome("late_cancel", "acquire")
        except Exception as e:
            logger.exception("turn acquire failed: %s", e)
            log_event(
                logger,
                "wake.refused",
                reason="acquire_error",
                exc_type=type(e).__name__,
            )
            await self._wake_telemetry.outcome("session_failed", str(e)[:200])
            await self._cleanup_failed_begin_logged()
            await self._play_cue(self._connection_failure_cue_slug())
            self._acquire_buffer.clear()
        finally:
            # Last: clearing it hands the live stream to the frame dispatch,
            # which needs the state set and the buffer drained.
            self._acquiring = False
            self._acquire_buffer.clear()
            self._frozen_pre_roll = None
            # Keeps the detector from re-firing on the TTS tail (won) or on a
            # quick repeat of the wake word (lost).
            self._wake_legs.refractory_until = max(
                self._wake_legs.refractory_until,
                asyncio.get_event_loop().time() + WAKE_REFRACTORY_SEC,
            )
            # A won round stays open in peering until voice ends it, and while
            # it is open this speaker ignores its siblings' wakes.
            if self._turns.state is not State.SESSION:
                await self._peering.session_ended("refused")

    def _wake_late_cancelled(self, phase: str) -> bool:
        """Whether mute or a measurement window opened since the wake fired.

        `phase` names the side of the arbitration await that caught it."""
        if self._mic_muted:
            log_event(
                logger,
                "wake.late_cancel",
                reason="mic_muted",
                phase=phase,
            )
            return True
        if self._measurement_active.is_set():
            log_event(
                logger,
                "wake.late_cancel",
                reason="measurement_active",
                phase=phase,
            )
            return True
        return False

    async def _handle_playback_frame(self, frame, *, captured_at: float | None = None) -> None:
        """Barge-in on the AEC-cleaned wake leg while the assistant speaks.

        Runs inline, never as a background task of the turn: a completed one
        ends the turn, so a fire-once detector would race turn end."""
        if self._turns.turn is None:
            return
        assert self._vad is not None
        speech_prob = self._vad.predict(frame)
        now = time.monotonic() if captured_at is None else captured_at
        if not self._turns.input.playback_frame(speech_prob, self._cfg.vad_barge_in_threshold, now):
            return
        self._signal_barge_in(
            silero=self._turns.input.speech.peak, sustained=now - self._turns.input.speech.run_started_at,
        )

    def _signal_barge_in(self, *, silero: float, sustained: float) -> None:
        """Flush local TTS for one detected barge-in, and count it.

        A turn whose provider owns acoustic interruption only arms and
        measures here: what the local detector scored is as likely to be the
        assistant's own echo. See ADR-0456.
        """
        turn = self._turns.turn
        assert turn is not None
        if turn.continuous_input:
            turn.request_local_interrupt(
                lambda **talkover: self._settle_live_talkover(silero, sustained, **talkover),
            )
            return
        self._record_barge_in(silero, sustained)
        turn.request_local_interrupt()

    def _settle_live_talkover(
        self, silero: float, sustained: float, *, action: str, order: str,
        arm_to_confirm_ms: int | None, pending_ms: int | None, held_audible_ms: int | None,
        output_quiet_ms: int, window_ms: int,
    ) -> None:
        held_ms = None
        if pending_ms is not None:
            held_ms = pending_ms + max(0, round((self._tts.expected_drain_at() - time.monotonic()) * 1000))
        log_event(
            logger, "barge.live_talkover", action=action, order=order,
            speech_run_ms=int(sustained * 1000), silero=f"{silero:.2f}",
            arm_to_confirm_ms=arm_to_confirm_ms, held_ms=held_ms, held_audible_ms=held_audible_ms,
            output_quiet_ms=output_quiet_ms, window_ms=window_ms,
        )

    def _record_barge_in(self, silero: float, sustained: float) -> None:
        self._barge_in_count += 1
        self._barge_in_last_leg = "on"
        self._barge_in_last_at = datetime.now(timezone.utc).isoformat(
            timespec="seconds",
        )
        log_event(
            logger,
            "barge.detected",
            leg="on",
            silero=f"{silero:.2f}",
            sustained_ms=int(sustained * 1000),
            reconcile=self._barge_in_reconcile.value,
        )

    async def _send_session_audio(self, frame) -> None:
        """Forward one frame to the live turn; end the turn if it refuses."""
        self._turn_timeline.stamp("first_audio_to_provider")
        try:
            assert self._turns.turn is not None
            await self._turns.turn.send_audio(frame.tobytes())
        except Exception as e:  # noqa: BLE001
            logger.warning("send_audio failed (will end turn): %s", e)
            await self._turns.end()

    async def _end_session_input(self, where: str) -> None:
        """Close the user's input side. ``where`` names the caller in the
        failure log."""
        self._turns.input.close()
        self._turn_timeline.stamp("end_input")
        try:
            assert self._turns.turn is not None
            await self._turns.turn.end_input()
        except Exception as e:  # noqa: BLE001
            logger.warning(
                "end_input failed at %s (will end turn): %s", where, e,
            )
            await self._turns.end()

    async def _handle_manual_session_frame(self, frame, *, captured_at: float | None = None) -> None:
        now = time.monotonic() if captured_at is None else captured_at
        capped = self._push_to_talk.hold_cap_exceeded(
            now - self._turns.input.started_at, self._cfg.idle_timeout_sec,
        )
        self._turns.input.manual_frame(
            now, continuous=not capped and self._turns.turn is not None and self._turns.turn.continuous_input,
        )
        if capped:
            await self._end_session_input("push-to-talk hold cap")
            return
        await self._send_session_audio(frame)

    async def _handle_session_frame(self, frame, *, captured_at: float | None = None) -> None:
        if self._mic_muted or self._measurement_active.is_set():
            return
        if captured_at is not None:
            self._note_input_age(captured_at)
        if reason := self._turns.background_end_reason():
            await self._turns.finish_response(reason)
            return
        assert self._turns.turn is not None
        if self._turns.turn.continuous_input and not self._turns.input.manual:
            await self._handle_continuous_frame(frame, captured_at=captured_at)
            return
        if self._turns.input.ended:
            if self._turns.barge_in_active:
                await self._handle_playback_frame(frame, captured_at=captured_at)
            return
        if self._turns.input.manual:
            await self._handle_manual_session_frame(frame, captured_at=captured_at)
            return

        assert self._vad is not None
        speech_prob = self._vad.predict(frame)
        now = time.monotonic() if captured_at is None else captured_at
        event = self._turns.input.endpointed_frame(
            speech_prob, now,
            frame_seconds=MicCapture.OUTPUT_FRAME_SAMPLES / MicCapture.OUTPUT_RATE,
        )
        if event == "no_speech":
            log_event(logger, "voice.no_speech", max_silero=self._turns.input.max_silero_aec)
            await self._turns.end()
            return
        if event in {"cap", "end-of-utterance"}:
            await self._end_session_input(event)
            return
        if event == "speech_detected":
            await self._wake_telemetry.stage(event)
        elif event == "speech_end":
            self._turn_timeline.stamp(event, first=False)
        await self._send_session_audio(frame)

    async def _handle_continuous_frame(self, frame, *, captured_at: float | None = None) -> None:
        now = time.monotonic() if captured_at is None else captured_at
        assert self._turns.turn is not None
        speaking = (self._turns.turn.audio_chunks_pending() > 0
                    or self._tts.expected_drain_at() > now)
        if speaking and not self._barge_in_reference_available:
            # The host cannot score this unreferenced echo, but the provider's
            # VAD is the turn's only stop path and needs the real room.
            await self._send_session_audio(frame)
            return
        assert self._vad is not None
        score = self._vad.predict(frame)
        threshold = self._cfg.vad_barge_in_threshold if speaking else END_OF_UTTERANCE_SPEECH_THRESHOLD
        event = self._turns.input.continuous_frame(score, threshold, now)
        if event == "utterance" and speaking and self._turns.barge_in_active:
            speech = self._turns.input.speech
            self._signal_barge_in(silero=speech.peak, sustained=now - speech.run_started_at)
        elif event == "pause":
            await self._end_session_input("continuous speech pause")
        await self._send_session_audio(frame)

    async def _drain_acquire_audio(self) -> tuple[int, bool]:
        count = 0
        while self._turns.turn is not None and not self._turns.input.ended:
            if self._mic_muted or self._measurement_active.is_set():
                break
            frame = self._acquire_buffer.pop()
            drops = self._acquire_buffer.dropped_frames
            if drops != self._acquire_drops_reported:
                self._input_gaps += 1
                self._acquire_drops_reported = drops
                self._reset_session_input()
                log_event(logger, "voice.input_gap", source="acquire", dropped_frames=drops)
            elif frame is not None and frame.discontinuity:
                self._reset_session_input()
            if frame is None:
                break
            await self._handle_session_frame(frame.pcm, captured_at=frame.captured_at)
            count += 1
        if self._acquire_buffer:
            self._reset_session_input()
        self._acquire_buffer.clear()
        return count, self._turns.input.speech_seen

    async def _await_connection(self, timeout_sec: float) -> bool:
        """Nudge a paused connection and wait a bounded time for it. Returns
        whether the connection became usable."""
        self._connection.request_reconnect_now()
        loop = asyncio.get_event_loop()
        deadline = loop.time() + timeout_sec
        while self._connection.is_paused():
            if loop.time() >= deadline:
                return False
            await asyncio.sleep(0.05)
        return True

    def _spawn_manual_refusal_cue(self, slug: str) -> None:
        """Play a manual-start refusal cue without holding up the reply: the
        control-socket caller times out at 5 s (`jasper/platform/uds.py`), and a
        cue runs ~6 s with duck and drain.
        """
        self._create_fire_and_forget_task(
            self._play_cue(slug), name=f"manual-refusal-cue:{slug}",
        )

    async def manual_session_start(self, source: str | None = None) -> str:
        """Open a turn from a button instead of the wake word, behind the same
        gates. The returned code goes to the caller's log."""
        if source and not self._push_to_talk.known(source):
            log_event(
                logger,
                "session.manual_refused",
                reason="unknown_source",
                source=source,
            )
            return "UNKNOWN_SOURCE"
        if source is None and self._push_to_talk.only:
            # See ADR-0340.
            log_event(
                logger,
                "session.manual_refused",
                reason="no_room_microphone",
                sources=",".join(sorted(self._push_to_talk.sources)) or "<none>",
                detail=(
                    "this speaker has no always-listening microphone; "
                    "start the turn with a push-to-talk source id"
                ),
                level=logging.WARNING,
            )
            return "NO_ROOM_MIC"
        if self._turns.state is State.SESSION or self._acquiring:
            log_event(logger, "session.manual_refused", reason="busy")
            return "BUSY"
        # Refuse silently, with no cue and no duck: the household just asked
        # for exactly this silence.
        if self._mic_muted:
            log_event(logger, "session.manual_refused", reason="mic_muted")
            return "MUTED"
        if self._measurement_active.is_set():
            # Same reason code as the wake path's `event=wake.late_cancel`, so
            # one exact-match query covers both.
            log_event(
                logger,
                "session.manual_refused",
                reason="measurement_active",
            )
            return "MEASURING"
        if not self._spend_cap.allowed():
            log_event(
                logger,
                "session.manual_refused",
                reason="spend_cap_reached",
            )
            self._spawn_manual_refusal_cue("spend_cap_reached")
            return "CAP"
        if source and (not_ready := self._push_to_talk.not_ready(source)):
            # A remote waking from sleep is back by the next press, which is
            # what the cue asks for (issue #3346, ADR-0372).
            log_event(
                logger,
                "manual_mic.hold_failed",
                source=source,
                reason="not_ready",
                link=not_ready,
                level=logging.WARNING,
            )
            self._spawn_manual_refusal_cue(INTERNAL_ERROR_CUE_SLUG)
            return "NOT_READY"
        self._push_to_talk.active_source = source
        self._frozen_pre_roll = () if source else tuple(self._pre_roll)
        self._input_admit_after = time.monotonic()
        self._acquire_input_epoch = self._input_admit_after
        self._acquiring = True
        self._acquire_buffer.clear()
        try:
            if self._connection.is_paused() and not await self._await_connection(
                PAUSED_CONNECTION_WAIT_SEC,
            ):
                # A real outage, not a rotation. Cued: a press that produces
                # nothing is the refusal the household cannot explain.
                log_event(
                    logger,
                    "session.manual_refused",
                    reason="connection_paused",
                    waited_sec=PAUSED_CONNECTION_WAIT_SEC,
                )
                self._spawn_manual_refusal_cue(self._connection.wake_cue())
                self._push_to_talk.active_source = None
                return "PAUSED"
            if source:
                await self._begin_turn(
                    pre_roll=False,
                    listening_feedback=True,
                )
            else:
                await self._begin_turn(listening_feedback=True)
            drained, _ = await self._drain_acquire_audio()
            if source:
                if drained:
                    log_event(
                        logger,
                        "manual_mic.acquire_drained",
                        source=source,
                        frames=drained,
                    )
            log_event(
                logger,
                "session.manual_started",
                source=source or "primary",
            )
            return "OK"
        except InputAdmissionClosed as error:
            return error.result
        except Exception as e:
            logger.exception("manual session start failed: %s", e)
            await self._cleanup_failed_begin_logged()
            self._spawn_manual_refusal_cue(self._connection_failure_cue_slug())
            return "ERROR"
        finally:
            self._acquiring = False
            self._acquire_buffer.clear()
            self._frozen_pre_roll = None

    async def manual_session_end(self) -> str:
        """Close the turn's input, as the silence detector does at end of
        utterance."""
        if self._turns.state is not State.SESSION or self._turns.turn is None:
            return "NO_SESSION"
        if self._turns.input.ended:
            return "OK"
        if self._turns.input.manual and not self._turns.input.manual_frames:
            # The remote delivered nothing. The teardown names and cues the
            # failure, off this reply: its caller times out at 5 s.
            self._turns.input.close()
            self._create_fire_and_forget_task(
                self._turns.end(), name="manual-hold-no-frames",
            )
            return "OK"
        await self._end_session_input("push-to-talk release")
        return "OK"

    def session_status(self) -> dict:
        """Snapshot for the control socket. ``duck_active`` is session
        telemetry, not a volume lock (ADR-0376)."""
        wake_leg = self._wake_legs.on
        # Muted or measuring, nothing refreshes the level fields below, so they
        # would be stale values.
        mic_feeding = not (self._mic_muted or self._measurement_active.is_set())
        return {
            "state": self._turns.state.name,
            "input_ended": self._turns.input.ended,
            "input_audio": {
                "last_age_ms": self._input_last_age_ms,
                "max_age_ms": self._input_max_age_ms,
                "gaps": self._input_gaps,
                "acquire_dropped_frames": self._acquire_buffer.dropped_frames,
                "capture_dropped_frames": sum(
                    getattr(rt.mic, "dropped_frames", 0)
                    for rt in (
                        *((wake_leg,) if wake_leg is not None else ()),
                        *self._push_to_talk.sources.values(),
                    )
                ),
            },
            "spend_allowed": self._spend_cap.allowed(),
            "usage_tracking_degraded": self._usage_store.write_degraded,
            "connection_paused": self._connection.is_paused(),
            # The provider's own reason for the outage.
            "connection_error": self._connection.last_failure_detail(),
            "mic_muted": self._mic_muted,
            "measurement_active": self._measurement_active.is_set(),
            "duck_active": self._ducker.is_ducked,
            "assistant_output": {
                "active": self._output_gate.is_active,
                "kind": self._output_gate.active_kind,
                "epoch": self._output_gate.epoch,
            },
            "push_to_talk": self._push_to_talk.status(),
            "active_manual_mic_source": self._push_to_talk.active_source,
            # A mode, not an absence: an empty `wake_legs` alone would read
            # like a daemon whose leg failed to open.
            "push_to_talk_only": self._push_to_talk.only,
            # Set at turn start and not cleared at turn end, like
            # `input_ended`: while `state` is WAKE it reports the previous turn.
            "endpointer": self._turns.endpointer_label(),
            # The last COMPLETE turn; `{}` until this daemon served one.
            "last_turn_ms": dict(self._turn_timeline.last_turn_ms),
            "turn_event_id": (
                self._turn_timeline.event_id if self._turn_timeline.anchor else None
            ),
            "wake_event_store": (
                self._wake_telemetry.store.status() if self._wake_telemetry.store else None
            ),
            "music_dbfs": (
                round(self._content_activity.music_dbfs, 1)
                if self._content_activity.music_dbfs is not None else None
            ),
            # Epoch seconds, or None before the first signal. last_wake_at is
            # never nulled; the next two read None while the mic is not feeding.
            "last_wake_at": self._wake_legs.last_wake_at,
            "idle_rms_dbfs": (
                self._wake_legs.idle_rms_dbfs if mic_feeding else None
            ),
            "input_last_above_floor_at": (
                self._wake_legs.input_last_above_floor_at
                if mic_feeding else None
            ),
            "wake_legs": ["on"] if wake_leg is not None else [],
            "tool_packs": self._tool_packs,
            # Daemon-lifetime totals.
            "silent_responses_session": self._turns.silent_responses_session,
            "turns_pre_response_capped": self._turns.turns_pre_response_capped,
            # The `enabled` flag is not here: jasper-control reads it from its file.
            "barge_in_count_session": self._barge_in_count,
            "barge_in_last_at": self._barge_in_last_at,
            "barge_in_last_leg": self._barge_in_last_leg,
            "cues": self._cues.snapshot() if self._cues is not None else None,
        }

    async def _begin_turn(
        self,
        *,
        pre_roll: bool = True,
        listening_feedback: bool = False,
        anchor_at: float = 0.0,
    ) -> None:
        acquiring_at_begin = self._acquiring
        completed = False
        self._turn_timeline.anchor_at(anchor_at)
        try:
            if acquiring_at_begin:
                self._check_input_admission(self._acquire_input_epoch)
            await self._turns.begin_inner(
                pre_roll=pre_roll,
                anchor_at=anchor_at,
                listening_feedback=listening_feedback,
            )
            completed = True
        finally:
            if not completed:
                cleanup_error = await capture_cleanup_error(self._turns.cleanup_after_failed_begin)
                if acquiring_at_begin:
                    self._acquiring = False
                if isinstance(cleanup_error, asyncio.CancelledError) and not isinstance(
                    sys.exception(), asyncio.CancelledError,
                ):
                    raise cleanup_error
                if cleanup_error is not None:
                    log_event(
                        logger,
                        "turn.begin_cleanup_failed",
                        level=logging.ERROR,
                        exc_type=type(cleanup_error).__name__,
                        err=str(cleanup_error),
                    )

    def _check_input_admission(self, input_epoch: float) -> None:
        if self._mic_muted:
            raise InputAdmissionClosed("MUTED")
        if self._measurement_active.is_set():
            raise InputAdmissionClosed("MEASURING")
        if input_epoch != self._input_admit_after:
            raise InputAdmissionClosed(self._input_invalidation_reason)
