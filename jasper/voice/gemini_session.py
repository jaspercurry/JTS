# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import asyncio
import contextlib
import logging
import time as _time
from typing import TYPE_CHECKING

from google import genai
from google.genai import types
from google.genai.live import AsyncSession

from jasper.platform.log_event import log_event
from jasper.platform.secret_redaction import redact_secrets
from ._base import BaseLiveConnection, BaseLiveTurn, ToolCall
from ._supervisor import (
    await_connected,
    http_status,
    request_planned_reopen,
    request_unplanned_reopen,
)
from .session import AudioOutChunk, TurnCapture

if TYPE_CHECKING:
    from jasper.voice.config import Config
    from .input_policy import EffectiveSpeechInputPolicy

logger = logging.getLogger(__name__)


# Planned session rotation. On gemini-3.1-flash-live-preview the server
# aborts an idle session at 150.1 s ±1 s with WebSocket close 1008 and no
# preceding GoAway (measured on jts4: n=516, floor 150.06 s; WS pings do
# not count as activity). ~15 s of headroom is more than the p99 connect
# (5.3 s) plus teardown. Raise only with a fresh lifetime measurement; the
# cap is per-model and undocumented.
SESSION_ROTATE_AFTER_SEC = 135.0

# A GoAway can land mid-turn, near the ~15-min audio cap. The reconnect waits
# for the turn's release when `time_left` covers the longest turn
# (push_to_talk.HARD_RECORDING_CAP_SEC; a test pins that). It fails safe: a
# deferred turn that overruns `time_left` loses the WS, the same outcome as
# reconnecting now.
GOAWAY_DEFER_MIN_TIME_LEFT_SEC = 30.0


def _is_progress_response(response) -> bool:
    """True when this message proves the turn is making progress, so it
    advances the pre-response idle anchor.

    Connection bookkeeping (`session_resumption_update`, `go_away`, a bare
    usage snapshot) proves only that the socket is open. See issue #4532.
    """
    if getattr(response, "data", None) or getattr(response, "tool_call", None) is not None:
        return True
    sc = getattr(response, "server_content", None)
    if sc is None:
        return False
    return bool(
        getattr(sc, "turn_complete", False)
        or getattr(sc, "generation_complete", False)
        or getattr(getattr(sc, "input_transcription", None), "text", None)
        or getattr(getattr(sc, "output_transcription", None), "text", None)
    )


def _goaway_time_left_seconds(time_left) -> float | None:
    """A GoAway's `time_left` in seconds: a `datetime.timedelta`, a protobuf
    Duration or a plain number, depending on SDK version. None, which callers
    treat as "don't defer", when it can't be interpreted."""
    if time_left is None:
        return None
    total = getattr(time_left, "total_seconds", None)
    if callable(total):
        try:
            return float(total())
        except Exception:  # noqa: BLE001
            return None
    secs = getattr(time_left, "seconds", None)
    if secs is not None:
        try:
            nanos = getattr(time_left, "nanos", 0) or 0
            return float(secs) + float(nanos) / 1e9
        except Exception:  # noqa: BLE001
            return None
    try:
        return float(time_left)
    except (TypeError, ValueError):
        return None


class GeminiLiveTurn(BaseLiveTurn):
    """A single turn against an open `GeminiLiveConnection`."""

    def __init__(
        self,
        conn: "GeminiLiveConnection",
        started_at: float,
    ) -> None:
        super().__init__(conn, started_at)
        self._conn: GeminiLiveConnection = conn
        self._activity_end_sent = False
        self._tool_responses: list[types.FunctionResponse] = []

    async def send_audio(self, pcm_16khz_int16: bytes) -> None:
        if self._released or self._turn_lost or self._activity_end_sent:
            return
        try:
            if await self._conn._send_realtime_input(self, audio=types.Blob(
                data=pcm_16khz_int16, mime_type=self._conn.INPUT_MIME,
            )):
                self._bytes_sent += len(pcm_16khz_int16)
        except Exception as e:  # noqa: BLE001
            self._on_send_failed(e, operation="audio")

    async def send_text_context(self, text: str) -> None:
        if self._released or self._turn_lost:
            return
        await self._conn._send_text_context(self, text)

    async def end_input(self) -> None:
        """Idempotent."""
        if self._activity_end_sent or self._released or self._turn_lost:
            return
        self._activity_end_sent = True
        self._end_input_at_monotonic = _time.monotonic()
        try:
            await self._conn._send_realtime_input(self, activity_end=types.ActivityEnd())
        except Exception as e:  # noqa: BLE001
            self._on_send_failed(e, operation="end_input")

    async def release(self) -> None:
        if self._released:
            return
        self._released = True
        self._cancel_tools()
        self.drop_pending_audio()
        self._audio_q.put_nowait(None)
        self._log_release()
        await self._conn._on_turn_released(self)

    def capture(self) -> TurnCapture | None:
        user = self.user_transcript().strip() or None
        assistant = self.assistant_transcript().strip() or None
        data: dict[str, object] = {
            "kind": "voice_turn",
            "transcripts_available": user is not None or assistant is not None,
        }
        if self._dispatched_tools:
            data["tools"] = list(self._dispatched_tools)
        return TurnCapture(user_text=user, assistant_text=assistant, data=data)

    async def cancel_response(self, reason: str) -> None:
        if (self._released or self._turn_lost or not self._activity_end_sent
                or self._cancel_requested):
            return
        self._cancel_requested = True
        self._cancel_tools()
        self.drop_pending_audio()
        if not self._server_turn_complete:
            try:
                await self._conn._send_realtime_input(self, activity_start=types.ActivityStart())
            except Exception as e:  # noqa: BLE001
                log_event(
                    self._conn._logger, "barge.cancel_failed", provider=self._conn.PROVIDER_NAME,
                    exc_type=type(e).__name__,
                    detail=self._conn._redacted(e),
                    level=logging.WARNING,
                )
                self._on_connection_lost()
        log_event(
            self._conn._logger, "barge.cancel", reason=reason,
            provider=self._conn.PROVIDER_NAME,
        )

    async def truncate_assistant_audio(
        self, provider_item_id: str | None, audio_played_ms: int,
    ) -> None:
        # No conversation.item.truncate equivalent, and no per-response audio
        # item id.
        return None

    async def _on_response(self, response) -> None:
        if self._server_turn_complete:
            return
        # Raw 24 kHz int16 PCM.
        data = getattr(response, "data", None)
        if data and not self._cancel_requested and not self._server_turn_complete:
            self._note_audio_chunk(_time.monotonic())
            self._enqueue_audio(AudioOutChunk(pcm=data))

        tool_call = getattr(response, "tool_call", None)
        if tool_call is not None:
            self._tool_round_pending = True
            self._start_tool_calls([
                ToolCall(id=fc.id, name=fc.name, args=dict(fc.args or {}))
                for fc in tool_call.function_calls
            ])
            self._tool_responses = []

        sc = getattr(response, "server_content", None)
        if sc is not None:
            if not self._cancel_requested:
                text = getattr(getattr(sc, "output_transcription", None), "text", None)
                if isinstance(text, str) and text:
                    self.add_transcript(assistant=text)
            if getattr(sc, "turn_complete", False) and not self._server_turn_complete:
                self._cancel_tools()
                self._note_activity()
                self._server_turn_complete = True
                self._audio_q.put_nowait(None)
            if getattr(sc, "interrupted", False):
                # Everything queued ahead of this point is pre-interrupt audio.
                self._cancel_requested = True
                self._cancel_tools()
                self.drop_pending_audio()
                self._interrupt_event.set()
                log_event(
                    self._conn._logger, "turn.interrupted", provider=self._conn.PROVIDER_NAME,
                    reason="user", level=logging.INFO,
                )

        # Retained context is billed anew each turn; snapshots replace, not add:
        # https://ai.google.dev/gemini-api/docs/live-api/best-practices#pricing-and-billing
        usage = getattr(response, "usage_metadata", None)
        if usage is not None:
            self.set_usage(
                getattr(usage, "prompt_token_count", None),
                getattr(usage, "response_token_count", None),
            )

    def _tools_may_run(self) -> bool:
        return (
            self._conn._owns_turn(self)
            and not self._cancel_requested and not self._server_turn_complete
        )

    async def _send_tool_result(self, call: ToolCall, payload: dict) -> bool:
        """Gemini takes the whole round in one `send_tool_response`."""
        self._tool_responses.append(
            types.FunctionResponse(id=call.id, name=call.name, response=payload)
        )
        self._note_activity()
        return True

    async def _finish_tool_round(self) -> bool:
        async with self._conn._send_lock:
            if not self._tools_may_run():
                return False
            assert self._session is not None
            await self._session.send_tool_response(function_responses=self._tool_responses)
            self._tool_round_pending = False
        if self._conn._owns_turn(self):
            self._note_activity()
        return True


class GeminiLiveConnection(BaseLiveConnection):
    """Long-lived Gemini Live connection.

    Input is 16-bit PCM @ 16 kHz mono, output 16-bit PCM @ 24 kHz mono. Manual
    VAD: the daemon sends `activity_start` when a turn opens and
    `activity_end` when its input ends.
    """

    PROVIDER_NAME = "gemini"
    _logger = logger
    _turn_class = GeminiLiveTurn
    # A rotation this connection schedules, not a failure: its first reconnect
    # attempt skips the backoff wait.
    _watchdog_is_planned = True

    INPUT_MIME = "audio/pcm;rate=16000"

    @classmethod
    def from_config(
        cls, cfg: Config, speech_policy: EffectiveSpeechInputPolicy,
    ) -> GeminiLiveConnection:
        return cls(
            api_key=cfg.gemini_api_key,
            model=cfg.gemini_model,
            voice=cfg.gemini_voice,
            context_reset_sec=float(cfg.gemini_context_reset_sec),
        )

    def __init__(
        self,
        api_key: str,
        model: str,
        voice: str = "Aoede",
        context_reset_sec: float = 0.0,
        # 0 disables the planned rotation.
        rotate_after_sec: float = SESSION_ROTATE_AFTER_SEC,
        # Test seam for `client.aio.live.connect`.
        connect_factory=None,
        # Test seam for the backoff wait.
        sleep=None,
    ) -> None:
        super().__init__(
            model=model,
            voice=voice,
            context_reset_sec=context_reset_sec,
            sleep=sleep,
        )
        self._api_key = api_key
        self._client = genai.Client(api_key=api_key) if connect_factory is None else None
        self._connect_factory = connect_factory
        self._rotate_after_sec = rotate_after_sec

        self._send_lock = asyncio.Lock()
        self._session: AsyncSession | None = None
        self._session_cm: contextlib.AbstractAsyncContextManager[AsyncSession] | None = None
        self._input_transcript_turn: GeminiLiveTurn | None = None
        self._input_transcript_ambiguous = False

        # Latest handle from the server; resumes the conversation on reconnect.
        self._resumption_handle: str | None = None
        # One-shot: `_teardown_session` drops the handle once the old receive
        # loop can no longer repopulate it. A planned rotation deliberately
        # keeps its handle (ADR-0166).
        self._drop_resumption_on_teardown = False

    async def _begin_turn(self) -> GeminiLiveTurn:
        # Wait before the turn goes active: a reconnect takes `_turn_lock`
        # to clear an active turn, and this wait holds that lock.
        await await_connected(self)
        turn: GeminiLiveTurn = await super()._begin_turn()
        try:
            sent = await self._send_realtime_input(turn, activity_start=types.ActivityStart())
            if not sent or not self._owns_turn(turn):
                raise RuntimeError("Gemini session changed during turn acquisition")
        except BaseException:  # noqa: BLE001
            # Roll the slot back, or every later acquire_turn() gets "a turn is
            # already active".
            if self._active_turn is turn:
                self._active_turn = None
            raise
        return turn

    async def _send_realtime_input(self, turn: GeminiLiveTurn, **kwargs) -> bool:
        async with self._send_lock:
            if not self._owns_turn(turn) or (
                ("audio" in kwargs or "text" in kwargs) and turn._activity_end_sent
            ):
                return False
            assert turn._session is not None
            if "audio" in kwargs and not self._input_transcript_ambiguous:
                if self._input_transcript_turn not in (None, turn):
                    # No request IDs: overlapping unfinished input cannot be
                    # attributed again until transport teardown clears it.
                    self._input_transcript_ambiguous = True
                    self._input_transcript_turn = None
                else:
                    self._input_transcript_turn = turn
            await turn._session.send_realtime_input(**kwargs)
            return True

    def _on_input_transcription(self, transcription) -> None:
        turn = self._input_transcript_turn
        if turn is not None and self._owns_turn(turn) and not turn._cancel_requested:
            text = getattr(transcription, "text", None)
            if isinstance(text, str) and text:
                turn.add_transcript(user=text)
        # Input transcription is unordered relative to response completion:
        # https://ai.google.dev/api/live#bidigeneratecontentservercontent
        if getattr(transcription, "finished", False):
            self._input_transcript_turn = None

    async def _send_text_context(self, turn: GeminiLiveTurn, text: str) -> None:
        await self._send_realtime_input(turn, text=text)

    async def _on_turn_released(self, turn: GeminiLiveTurn) -> None:
        async with self._send_lock:
            if (self._active_turn is turn and self._session is not None
                    and turn._session is self._session
                    and (turn._cancel_requested or not turn._server_turn_complete
                         or turn._tool_round_pending)):
                # Gemini has no client clear-buffer call. Reopen without the
                # old handle so abandoned input and tool calls cannot resume.
                self._on_context_reset()
                request_planned_reopen(self)
        await super()._on_turn_released(turn)

    def _build_config(self) -> "types.LiveConnectConfig":
        decls = self._registry.function_declarations() if self._registry else []
        instruction = (
            self._system_instruction_provider()
            if self._system_instruction_provider is not None
            else ""
        )
        # temperature 0.3 suppresses creative tangents without a robotic tone;
        # low thinking keeps the fast path. max_output_tokens is deliberately
        # NOT set: it would cut a reply mid-sentence.
        # The SDK rejects unknown fields outright (pydantic extra_forbidden),
        # so an optional one is added in a try block.
        gen_kwargs: dict = {}
        try:
            gen_kwargs["thinking_config"] = types.ThinkingConfig(
                thinking_level=types.ThinkingLevel.LOW,
            )
        except Exception:  # noqa: BLE001
            pass
        return types.LiveConnectConfig(
            response_modalities=[types.Modality.AUDIO],
            system_instruction=instruction or None,
            tools=(
                [types.Tool(
                    function_declarations=[
                        types.FunctionDeclaration.model_validate(d) for d in decls
                    ],
                )]
                if decls
                else None
            ),
            temperature=0.3,
            **gen_kwargs,
            # Without this the server picks a different voice each time.
            speech_config=types.SpeechConfig(
                voice_config=types.VoiceConfig(
                    prebuilt_voice_config=types.PrebuiltVoiceConfig(
                        voice_name=self._voice,
                    ),
                ),
            ),
            input_audio_transcription=types.AudioTranscriptionConfig(),
            output_audio_transcription=types.AudioTranscriptionConfig(),
            # Manual activity remains client-owned, including interruption.
            realtime_input_config=types.RealtimeInputConfig(
                automatic_activity_detection=types.AutomaticActivityDetection(
                    disabled=True,
                ),
                activity_handling=types.ActivityHandling.START_OF_ACTIVITY_INTERRUPTS,
            ),
            session_resumption=self._build_session_resumption(),
        )

    def _build_session_resumption(self) -> "types.SessionResumptionConfig":
        # Always sent: the server only emits `SessionResumptionUpdate` when the
        # setup message asked for resumption (https://ai.google.dev/api/live).
        # `handle=None` starts a new session and still asks for handles.
        return types.SessionResumptionConfig(handle=self._resumption_handle)

    async def _open_session_attempt(self) -> None:
        config = self._build_config()
        if self._connect_factory is not None:
            connect_call = self._connect_factory
        else:
            assert self._client is not None
            connect_call = self._client.aio.live.connect
        t0 = _time.monotonic()
        cm = connect_call(model=self._model, config=config)
        try:
            session = await cm.__aenter__()
            if session.setup_complete is None:
                await self._close_with_timeout(session)
                raise RuntimeError("Gemini session has no setup acknowledgement")
        except BaseException:  # noqa: BLE001
            await self._close_cm_with_timeout(cm)
            raise
        self._session_cm = cm
        self._session = session
        connect_ms = (_time.monotonic() - t0) * 1000
        log_event(
            self._logger, "provider.connected", provider=self.PROVIDER_NAME,
            ms=round(connect_ms), resumption=self._resumption_handle is not None,
            level=logging.INFO,
        )
        await self._mark_connected(asyncio.create_task(self._receive_loop()))

    def _watchdog_delay_sec(self) -> float:
        """Replaces a server-side 1008 idle abort (a WARNING, a lost turn and
        a ~1.4 s socket gap) with a reconnect we choose the moment for. 0
        disables it."""
        return self._rotate_after_sec

    async def _teardown_session(self) -> None:
        t0 = _time.monotonic()
        session, cm = self._session, self._session_cm
        turn = self._active_turn
        if turn is not None:
            turn._cancel_tools()
            if turn._cancel_requested or not turn._server_turn_complete or turn._tool_round_pending:
                self._on_context_reset()
        self._session = self._session_cm = None
        self._connected_event.clear()
        await self._cancel_task(self._proactive_watchdog_task)
        self._proactive_watchdog_task = None
        await self._cancel_task(self._receive_task)
        self._receive_task = None
        self._input_transcript_turn = None
        self._input_transcript_ambiguous = False
        # Not earlier: until the receive task was cancelled it could still land
        # a late `session_resumption_update` and resurrect the old context.
        if self._drop_resumption_on_teardown:
            self._drop_resumption_on_teardown = False
            self._resumption_handle = None
        await self._close_with_timeout(session)
        await self._close_cm_with_timeout(cm)
        self._log_teardown(_time.monotonic() - t0)

    def _on_reconnect_attempt_failed(
        self, exc: Exception, attempt: int, transient: bool,
    ) -> None:
        super()._on_reconnect_attempt_failed(exc, attempt, transient)
        status = http_status(exc)
        if status == 409:
            log_event(
                self._logger, "provider.reconnect_conflict", provider=self.PROVIDER_NAME,
                attempt=attempt, status=status,
                exc_type=type(exc).__name__,
                detail=self._redacted(exc),
                level=logging.WARNING,
            )
        # On the first failure of ANY kind, not just a 409: a
        # server-invalidated handle also surfaces as WebSocket close 1008
        # "BidiGenerateContent session expired". Keeping a stale one costs the
        # whole session; dropping a good one costs a turn of context. See
        # ADR-0166.
        if self._resumption_handle is not None:
            log_event(
                self._logger, "provider.resumption_dropped", provider=self.PROVIDER_NAME,
                status=status, level=logging.WARNING,
            )
            self._resumption_handle = None

    async def _receive_loop(self) -> None:
        """Iterate the SDK's private `session._receive()`.

        The public `session.receive()` generator `break`s at the first
        `turn_complete`, so on a persistent connection everything from turn 2
        onward would be silently dropped: no audio, no tokens, no
        exception."""
        # Captured once, so this loop stays bound to its own session and cannot
        # splice two sessions' message streams together.
        session = self._session
        if session is None:
            log_event(
                self._logger, "provider.session_closed", provider=self.PROVIDER_NAME,
                reason="no_session", level=logging.WARNING,
            )
            return
        try:
            while True:
                response = await session._receive()
                if session is not self._session:
                    return
                if response is None:
                    # The underlying connection closed cleanly.
                    log_event(
                        self._logger, "provider.session_closed", provider=self.PROVIDER_NAME,
                        reason="clean_close", level=logging.WARNING,
                    )
                    request_unplanned_reopen(self)
                    return
                turn = self._active_turn
                if turn is not None and self._owns_turn(turn) and _is_progress_response(response):
                    turn._note_activity()
                sru = getattr(response, "session_resumption_update", None)
                if sru is not None:
                    new_handle = getattr(sru, "new_handle", None)
                    if new_handle:
                        self._resumption_handle = new_handle
                # The 15-min audio cap or another server-side limit is about to
                # disconnect us.
                go_away = getattr(response, "go_away", None)
                if go_away is not None:
                    time_left = getattr(go_away, "time_left", None)
                    secs = _goaway_time_left_seconds(time_left)
                    # With a turn in flight and more time than a turn takes,
                    # tearing down now would cut the user off mid-reply.
                    deferred = (
                        self._active_turn is not None
                        and secs is not None
                        and secs >= GOAWAY_DEFER_MIN_TIME_LEFT_SEC
                    )
                    log_event(
                        self._logger, "session.goaway", provider=self.PROVIDER_NAME,
                        outcome="deferred" if deferred else "now", time_left_s=secs,
                        time_left_raw=redact_secrets(str(time_left), literals=self._secret_literals()),
                        level=logging.WARNING,
                    )
                    if deferred:
                        self._deferred_reconnect.request()
                        continue
                    request_unplanned_reopen(self)
                    continue
                transcription = getattr(getattr(response, "server_content", None), "input_transcription", None)
                if transcription is not None:
                    self._on_input_transcription(transcription)
                if turn is not None and self._owns_turn(turn) and not turn._server_turn_complete:
                    await turn._on_response(response)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            if session is self._session:
                self._on_receive_loop_error(e)

    def _on_context_reset(self) -> None:
        # Dropped in `_teardown_session`, not here: until the supervisor
        # cancels it, the old receive loop could re-cache a handle for the
        # context being discarded.
        self._drop_resumption_on_teardown = True

