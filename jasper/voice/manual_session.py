# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Voice turns started and ended from outside: a remote button or the API."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Coroutine

from jasper.platform.log_event import log_event
from jasper.service_state.usage import SpendCap

from .assistant_output import INTERNAL_ERROR_CUE_SLUG
from .input_gate import InputGate
from .push_to_talk import PushToTalk
from .session import LiveConnection
from .turn_lifecycle import InputAdmissionClosed, State, TurnLifecycle

logger = logging.getLogger(__name__)

# How long a wake or a manual (button) session start waits out a paused
# connection before taking the turn anyway. Most pauses are a planned
# session rotation, whose gap is one teardown plus one connect (p50
# ~350 ms, p99 5.3 s); refusing instantly turns the common ones into
# a dead press and a false 'can't connect' cue. The bound keeps the
# SUCCESS path — which returns as soon as the turn opens — inside
# jasper.platform.control_client.DEFAULT_TIMEOUT (2.0 s) with room for the
# round trip. A refusal outlives that either way: it cues first.
PAUSED_CONNECTION_WAIT_SEC = 1.2


class ManualSessions:
    """START / END from the control socket. `WakeLoop` owns one; the turn
    it opens is the loop's, through the callables passed in."""

    def __init__(
        self,
        *,
        push_to_talk: PushToTalk,
        turns: TurnLifecycle,
        input_gate: InputGate,
        spend_cap: SpendCap,
        connection: LiveConnection,
        begin_turn: Callable[..., Awaitable[None]],
        drain_acquire_audio: Callable[[], Awaitable[tuple[int, bool]]],
        await_connection: Callable[[float], Awaitable[bool]],
        cleanup_failed_begin: Callable[[], Awaitable[None]],
        failure_cue_slug: Callable[[], str],
        end_session_input: Callable[[str], Awaitable[None]],
        spawn: Callable[..., asyncio.Task],
        play_cue: Callable[[str], Coroutine[object, object, bool]],
    ) -> None:
        self._push_to_talk = push_to_talk
        self._turns = turns
        self._input = input_gate
        self._spend_cap = spend_cap
        self._connection = connection
        self._begin_turn = begin_turn
        self._drain_acquire_audio = drain_acquire_audio
        self._await_connection = await_connection
        self._cleanup_failed_begin = cleanup_failed_begin
        self._failure_cue_slug = failure_cue_slug
        self._end_session_input = end_session_input
        self._spawn = spawn
        self._play_cue = play_cue

    def _spawn_refusal_cue(self, slug: str) -> None:
        """Play a manual-start refusal cue without holding up the reply.

        `start` answers a control-socket command whose
        caller times out at 5 s (`jasper/platform/uds.py`), while a cue runs ~6 s
        with duck and drain; awaiting one here answers the button with a
        503 and writes the real result to a closed socket.
        """
        self._spawn(
            self._play_cue(slug), name=f"manual-refusal-cue:{slug}",
        )

    async def start(self, source: str | None = None) -> str:
        """Trigger a voice session from external IPC (remote hold-to-talk).
        Bypasses the openWakeWord trigger but honors the same gates
        wake does: the user-deliberate stop-listening signals
        (mic-mute, room-correction measurement window), spend cap, and
        connection-paused. Returns one of
        OK / BUSY / MUTED / MEASURING / CAP / NOT_READY / PAUSED /
        UNKNOWN_SOURCE / NO_ROOM_MIC / ERROR for the caller's logging.
        """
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
        if self._turns.state is State.SESSION or self._input.acquiring:
            log_event(logger, "session.manual_refused", reason="busy")
            return "BUSY"
        # User-deliberate "stop listening" gates — mirror the wake path's
        # _wake_late_cancelled. Mic-mute and an open room-correction
        # measurement window both mean the household has asked the speaker
        # not to listen; opening a paid LLM turn and ducking music from the
        # remote long-press / POST /session/start would bypass that. Refuse
        # silently — like the wake path, no cue and no duck, because the
        # household just asked for exactly this silence.
        if self._input.mic_muted:
            log_event(logger, "session.manual_refused", reason="mic_muted")
            return "MUTED"
        if self._input.measurement_active.is_set():
            # reason matches the wake path's `event=wake.late_cancel
            # reason=measurement_active` so one exact-match query covers
            # both refusal surfaces.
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
            self._spawn_refusal_cue("spend_cap_reached")
            return "CAP"
        if source and (not_ready := self._push_to_talk.not_ready(source)):
            # A remote waking from sleep is back by the next press, which is
            # what the cue asks for (issue #3346). One registered but not
            # armed is cued here too (ADR-0372).
            log_event(
                logger,
                "manual_mic.hold_failed",
                source=source,
                reason="not_ready",
                link=not_ready,
                level=logging.WARNING,
            )
            self._spawn_refusal_cue(INTERNAL_ERROR_CUE_SLUG)
            return "NOT_READY"
        self._push_to_talk.active_source = source
        self._input.frozen_pre_roll = () if source else tuple(self._input.pre_roll)
        self._input.admit_after = time.monotonic()
        self._input.acquire_input_epoch = self._input.admit_after
        self._input.acquiring = True
        self._input.acquire_buffer.clear()
        try:
            if self._connection.is_paused() and not await self._await_connection(
                PAUSED_CONNECTION_WAIT_SEC,
            ):
                # Still paused after the wait: this is a real outage, not a
                # rotation. Cued — a press that produces nothing is the
                # one refusal the household cannot explain to itself.
                log_event(
                    logger,
                    "session.manual_refused",
                    reason="connection_paused",
                    waited_sec=PAUSED_CONNECTION_WAIT_SEC,
                )
                self._spawn_refusal_cue(self._connection.wake_cue())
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
        except Exception as e:  # noqa: BLE001
            logger.exception("manual session start failed: %s", e)
            await self._cleanup_failed_begin()
            self._spawn_refusal_cue(self._failure_cue_slug())
            return "ERROR"
        finally:
            self._input.acquiring = False
            self._input.acquire_buffer.clear()
            self._input.frozen_pre_roll = None

    async def end(self) -> str:
        """Finalize the input side of an in-progress session (remote
        button release). This is the same operation the silence
        detector performs at end-of-utterance: send activity_end so
        Gemini stops listening and starts responding.
        """
        if self._turns.state is not State.SESSION or self._turns.turn is None:
            return "NO_SESSION"
        if self._turns.input.ended:
            return "OK"
        if self._turns.input.manual and not self._turns.input.manual_frames:
            # The remote delivered nothing. Close input against late frames
            # and end the turn off this reply, whose caller times out at 5 s;
            # the teardown names the failure and cues it.
            self._turns.input.close()
            self._spawn(
                self._turns.end(), name="manual-hold-no-frames",
            )
            return "OK"
        await self._end_session_input("push-to-talk release")
        return "OK"
