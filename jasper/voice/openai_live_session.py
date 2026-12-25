# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""GPT-Live voice streaming with managed Responses delegation.

See https://developers.openai.com/api/docs/guides/live-migration.
One billable Live session is owned by one wake conversation.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
from collections import Counter
from typing import TYPE_CHECKING, Any, AsyncIterator, Callable

import numpy as np

from jasper.aec.dsp_numpy import StreamResampler
from jasper.platform.backoff import reconnect_delay
from jasper.platform.log_event import log_event
from jasper.platform.owned_task import await_cleanup_owned
from ._base import SESSION_CLOSE_TIMEOUT_SEC, BaseLiveConnection, BaseLiveTurn, ToolCall, upsample_16k_to_24k
from ._supervisor import http_status, is_transient
from .openai_session import log_server_error
from .session import AudioOutChunk, ConnectionState, TurnCapture, TurnUsage

if TYPE_CHECKING:
    from jasper.voice.config import Config
    from .input_policy import EffectiveSpeechInputPolicy

logger = logging.getLogger(__name__)

FRONTEND_INSTRUCTIONS = (
    "You are Jasper, a concise household voice assistant. Answer briefly and naturally. "
    "Keep listening while the user pauses to think or finishes a thought. A bare wake "
    "word, a half-finished phrase, background noise, music, or nearby conversation is "
    "not a request: stay silent and keep listening. "
    "Speak only once the user has asked you something, and never greet the user or "
    "announce that you are ready. "
    "Accept follow-up questions without asking for a wake word. Let the user interrupt "
    "or correct you. Delegate all requests needing tools, local device information, "
    "current facts, actions, or deeper reasoning to the backend. The backend has the "
    "speaker's local tools for transit, timers, music and other functions; use those "
    "instead of guessing or pretending an action succeeded. "
    "Do not invite another question after every answer."
)

# Seconds of quiet output delta still played after the last audible one, so
# the fan-in TTS lane stays fed between words. Must end well inside
# `response_stall_timeout_sec`, or playout never drains and the host's
# follow-up window never opens (`continuous_watchdog` in .conversation).
SILENCE_BRIDGE_SEC = 0.8

# 250 ms absorbs measured 43–92 ms deficits with margin and adds at most
# 250 ms of first-syllable latency per phrase-opening burst.
PLAYOUT_RESERVE_SEC = 0.25

# Seconds a host talk-over arm waits for Live's own output to go quiet
# before it lapses. Live stops within about one 100 ms
# delta of deciding the user spoke, but its VAD can decide well after the
# host's 200 ms arm. See ADR-0456.
TALKOVER_CONFIRM_SEC = 1.5

# int16 RMS floor for "this delta carries speech" (about -60 dBFS).
AUDIBLE_RMS_FLOOR = 32

# Arrival spacing minus the preceding PCM duration; healthy pacing is zero.
OUTPUT_DELTA_DEFICIT_SEC = 0.04

# Live output PCM: mono int16 at the rate `session.start` asks for.
OUTPUT_PCM_RATE = 24000
OUTPUT_PCM_BYTES_PER_SEC = OUTPUT_PCM_RATE * 2

# Ceiling on waiting for the server's `session.close` ack. Live bills per
# connected minute, so the close is still sent and the transport still
# torn down; only the ack is given up on. Measured ~2.9 s per turn end on
# jts.local, which is dead time the next wake would inherit.
CLOSE_ACK_TIMEOUT_SEC = 1.5

# Ceiling on the whole turn-acquire handshake, every attempt together, so
# a retry never doubles what a wake waits for. The daemon puts no bound of
# its own on `acquire_turn`.
SESSION_OPEN_BUDGET_SEC = 15.0

# Session opens one wake pays for. Live holds no socket between
# conversations, so the acquire is the only retry it has — there is no
# supervisor behind it. The second attempt covers the 409 race against the
# session the previous conversation just closed (`_supervisor.is_transient`).
SESSION_OPEN_ATTEMPTS = 2


def _parse_call(call: dict) -> ToolCall:
    """A backend `function_call` item. Arguments that are not a JSON
    object are answered without dispatching the tool.

    Must be total: this runs in `on_event`, ahead of the round task, so a
    raise here would escape `_receive`'s exception boundary and drop the
    whole connection instead of just this round.
    """
    call_id = call.get("call_id", "")
    name = call.get("name", "")
    try:
        args = json.loads(call.get("arguments", ""))
        if not isinstance(args, dict):
            raise ValueError("tool arguments must be an object")
    except (ValueError, TypeError):
        return ToolCall(call_id, name, {}, {"error": "invalid_arguments"})
    return ToolCall(call_id, name, args)


class OpenAILiveTurn(BaseLiveTurn):
    # Live's own VAD stops generation when the user talks over it, and the
    # protocol carries no frontend cancel/truncate command, so this turn is
    # deliberately not `session.Interruptible`. The host's own detector
    # arms and measures a talk-over here; it cuts nothing (ADR-0456).
    continuous_input = True

    def __init__(self, conn, started_at):
        super().__init__(conn, started_at)
        self._conn: OpenAILiveConnection = conn
        self._upsampler = StreamResampler(3, 2)
        self._input_q: asyncio.Queue[bytes] = asyncio.Queue(maxsize=16)
        self._input_admitted = True
        self._input_caught_up = 0.0
        self._sender = None
        self._transcript_intervals: dict[str, list[dict[str, Any]]] = {"user": [], "assistant": []}
        self._seconds = 0.0
        self._quiet_played = 0
        self._quiet_discarded = 0
        self._last_delta_at = 0.0
        self._last_delta_audio_sec = 0.0
        self._output_quiet = False
        self._talkover: tuple[float, int, Callable[..., None] | None] | None = None
        self._queued_audible_bytes = 0
        self._playout_available = asyncio.Event()
        self._reserve_playout = True
        # Arm points can precede the end of a phrase; defer promotion until
        # a new phrase opens so an underrun cannot hold a mid-sentence clause.
        self._reserve_pending = False
        self._finalized = False
        self._startup_terminal = False
        self._delegation_id = None
        # Delegation the in-flight tool round answers; a correction moves
        # `_delegation_id` on and abandons that round's results.
        self._round_delegation = None
        self._response_ids = {}
        self._calls = {}
        self._counted_responses = set()
        self._event_counts: Counter[str] = Counter()
        self.backend_pending = False

    async def send_audio(self, pcm_16khz_int16: bytes) -> None:
        if self._released or self._turn_lost:
            return
        if self._input_admitted:
            await self._input_q.put(pcm_16khz_int16)
            self._bytes_sent += len(pcm_16khz_int16)

    def discard_input(self) -> None:
        self._input_admitted = False
        self._upsampler = StreamResampler(3, 2)
        while not self._input_q.empty():
            self._input_q.get_nowait()

    async def _send_input(self, pcm: bytes) -> None:
        if not self._input_admitted:
            pcm = bytes(len(pcm))
        wire = upsample_16k_to_24k(pcm, self._upsampler)
        await self._conn._send({"type": "session.input_audio.append", "audio": base64.b64encode(wire).decode("ascii")})

    async def _send_audio_stream(self) -> None:
        """Capture paces real PCM; only synthesized silence needs a clock."""
        loop = asyncio.get_running_loop()
        jitter_grace = 0.02
        silence_at = loop.time() + jitter_grace
        while not self._released and not self._turn_lost:
            captured = True
            try:
                pcm = self._input_q.get_nowait()
            except asyncio.QueueEmpty:
                try:
                    async with asyncio.timeout_at(silence_at):
                        pcm = await self._input_q.get()
                except TimeoutError:
                    pcm = bytes(2560)  # 80 ms at 16 kHz, including button-release silence
                    captured = False
            if captured and not self._input_q.empty():
                self._input_caught_up += len(pcm) / 32000
            # Allow capture jitter before substituting silence, without holding real PCM.
            silence_at = loop.time() + len(pcm) / 32000 + (jitter_grace if captured else 0.0)
            await self._send_input(pcm)

    async def send_text_context(self, text: str) -> None:
        await self._conn._send({"type": "session.instructions.append", "content": text, "delegation_id": None})

    async def end_input(self) -> None:
        # Live needs silence as well as speech to advance its audio timeline.
        self._end_input_at_monotonic = time.monotonic()

    def _enqueue_audio(self, chunk: AudioOutChunk) -> None:
        before = self._queued_bytes
        super()._enqueue_audio(chunk)
        if chunk.audible:
            self._queued_audible_bytes += self._queued_bytes - before
        self._playout_available.set()

    def _on_connection_lost(self) -> None:
        super()._on_connection_lost()
        self._playout_available.set()

    def drop_pending_audio(self, *, record_discard: bool = False) -> int:
        discarded_bytes = self._audio_dropped_bytes + self._queued_bytes
        dropped = super().drop_pending_audio()
        self._queued_audible_bytes = 0
        if record_discard:
            self._audio_dropped_bytes = discarded_bytes
        self._reserve_playout = True
        self._playout_available.set()
        return dropped

    def request_local_interrupt(self, on_settled: Callable[..., None] | None = None) -> None:
        """Arm a talk-over and measure it: confirmed once Live's own output
        is quiet too, in either order. Cuts nothing. See ADR-0456."""
        now = time.monotonic()
        if self._talkover is not None and now - self._talkover[0] > TALKOVER_CONFIRM_SEC:
            self._settle_talkover(now, "expired")
        if self._talkover is not None:
            return
        quiet_ms = round((now - self._last_chunk_at) * 1000) if self._output_quiet and self._last_chunk_at else 0
        self._talkover = (now, quiet_ms, on_settled)
        if self._output_quiet:
            self._settle_talkover(now, "confirmed", order="quiet_first")

    def _settle_talkover(self, now: float, action: str, *, order: str = "local_first") -> None:
        assert self._talkover is not None
        armed_at, quiet_ms, on_settled = self._talkover
        self._talkover = None
        confirmed = action == "confirmed"
        if on_settled is not None:
            on_settled(
                action=action, order=order,
                arm_to_confirm_ms=round((now - armed_at) * 1000) if confirmed else None,
                pending_ms=round(self._queued_bytes * 1000 / OUTPUT_PCM_BYTES_PER_SEC) if confirmed else None,
                held_audible_ms=round(self._queued_audible_bytes * 1000 / OUTPUT_PCM_BYTES_PER_SEC) if confirmed else None,
                output_quiet_ms=quiet_ms, window_ms=round(TALKOVER_CONFIRM_SEC * 1000),
            )

    async def audio_out_chunks(self) -> AsyncIterator[AudioOutChunk]:
        try:
            while not self._released:
                if self._audio_q.empty():
                    if self._turn_lost:
                        return
                    self._playout_available.clear()
                    await self._playout_available.wait()
                    continue
                if self._reserve_playout and self._queued_bytes and not self._turn_lost:
                    self._reserve_playout = False
                    loop = asyncio.get_running_loop()
                    started = loop.time()
                    result = "filled"
                    try:
                        async with asyncio.timeout(PLAYOUT_RESERVE_SEC):
                            while self._queued_bytes < int(PLAYOUT_RESERVE_SEC * OUTPUT_PCM_BYTES_PER_SEC) and not self._turn_lost:
                                self._playout_available.clear()
                                await self._playout_available.wait()
                                if self._released:
                                    return
                    except TimeoutError:
                        result = "timeout"
                    log_event(
                        logger, "provider.playout_reserve", result=result,
                        provider=self._conn.PROVIDER_NAME,
                        waited_ms=round((loop.time() - started) * 1000),
                        queued_ms=round(self._queued_bytes * 1000 / OUTPUT_PCM_BYTES_PER_SEC),
                    )
                if self._released:
                    return
                try:
                    chunk = self._audio_q.get_nowait()
                except asyncio.QueueEmpty:
                    continue
                if chunk is None:
                    return
                self._queued_bytes = max(0, self._queued_bytes - len(chunk.pcm))
                if chunk.audible:
                    self._queued_audible_bytes = max(0, self._queued_audible_bytes - len(chunk.pcm))
                yield chunk
        finally:
            # Interrupt flushing owns the backlog and its barge-in count.
            if not self._interrupt_event.is_set():
                self.drop_pending_audio(record_discard=True)

    def usage(self) -> TurnUsage:
        # Live bills the frontend session per minute, not per token, so
        # this replaces the base turn's token counts with the metered
        # seconds. The backend's own tokens are a separate spend row
        # (`_on_backend_event`), not part of this turn's usage.
        return TurnUsage(breakdown={"seconds": self._seconds, "finalized": self._finalized})

    def capture(self) -> TurnCapture:
        return TurnCapture(
            user_text=self.user_transcript() or None,
            assistant_text=self.assistant_transcript() or None,
            data={"transcript_intervals": self._transcript_intervals, "voice_usage": self.usage().breakdown},
        )

    async def release(self) -> None:
        if self._released:
            return
        self._released = True
        if self._talkover is not None:
            self._settle_talkover(time.monotonic(), "expired")
        self.discard_input()
        self.drop_pending_audio(record_discard=True)
        await self._conn._cancel_task(self._sender)
        self._cancel_tools()
        try:
            await self._conn._close_live_session()
        finally:
            self._audio_q.put_nowait(None)
            self._log_release()
            await self._conn._on_turn_released(self)

    def _release_fields(self) -> dict[str, Any]:
        """Live bills the frontend session per metered second, not per
        token, and bridges the quiet between audible deltas."""
        return {
            "seconds": round(self._seconds, 3),
            "finalized": self._finalized,
            "quiet_played": self._quiet_played,
            "quiet_discarded": self._quiet_discarded,
            "input_catchup_ms": round(self._input_caught_up * 1000),
            "event_counts": ",".join(f"{kind}:{count}" for kind, count in sorted(self._event_counts.items())),
        }

    async def on_event(self, event: dict) -> None:
        kind = event["type"]
        if kind in {"session.usage.updated", "session.closed"}:
            self._seconds = max(self._seconds, float((event.get("usage") or {}).get("seconds", 0)))
            self._finalized = kind == "session.closed"
            self._server_turn_complete = self._finalized
            return
        if kind == "response.event":
            await self._on_backend_event(event)
            return
        if self._released or self._turn_lost:
            return
        if kind == "session.output_audio.delta":
            self._on_output_audio(base64.b64decode(event["delta"]))
        elif kind in {"session.input_transcript.delta", "session.output_transcript.delta"}:
            speaker = "user" if kind == "session.input_transcript.delta" else "assistant"
            self._transcript_intervals[speaker].append({k: event[k] for k in ("delta", "start_ms", "end_ms")})
            self.add_transcript(**{speaker: event["delta"]})
            self._note_activity()
        elif kind == "session.delegation.created":
            delegation = event["delegation"]
            self._cancel_tools()
            self._delegation_id = delegation["id"]
            self._response_ids.clear()
            self._calls.clear()
            self._set_backend_pending(True, "delegation_started")
            self.backend_completed_at = 0.0
            self._note_activity()

    def _on_output_audio(self, pcm: bytes) -> None:
        """Bridge quiet within an answer; exclude idle PCM from playout metrics."""
        if not pcm:
            return
        now = time.monotonic()
        samples = np.frombuffer(pcm, dtype=np.int16)
        audible = np.sqrt(np.mean(np.square(samples, dtype=np.float64))) > AUDIBLE_RMS_FLOOR
        self._output_quiet = not audible
        if self._talkover is not None:
            if now - self._talkover[0] > TALKOVER_CONFIRM_SEC:
                self._settle_talkover(now, "expired")
            elif not audible:
                self._settle_talkover(now, "confirmed")
        if audible:
            self._note_audio_chunk(now)
        elif self._last_chunk_at and now - self._last_chunk_at <= SILENCE_BRIDGE_SEC:
            self._quiet_played += 1
        else:
            self._quiet_discarded += 1
            self._last_delta_at = 0.0
            self._last_delta_audio_sec = 0.0
            return
        if self._reserve_pending and (not self._last_delta_at or now - self._last_delta_at > SILENCE_BRIDGE_SEC):
            self._reserve_pending = False
            self._reserve_playout = True
            self._last_delta_at = 0.0
            self._last_delta_audio_sec = 0.0
        elapsed = now - self._last_delta_at
        if self._last_delta_at and elapsed <= SILENCE_BRIDGE_SEC:
            deficit = elapsed - self._last_delta_audio_sec
            if deficit >= OUTPUT_DELTA_DEFICIT_SEC:
                log_event(
                    logger, "provider.output_deficit",
                    provider=self._conn.PROVIDER_NAME,
                    deficit_ms=int(deficit * 1000),
                    elapsed_ms=int(elapsed * 1000),
                    audio_ms=int(self._last_delta_audio_sec * 1000),
                    chunks_received=self._chunks_received,
                )
        self._last_delta_at = now
        self._last_delta_audio_sec = len(pcm) / OUTPUT_PCM_BYTES_PER_SEC
        self._enqueue_audio(AudioOutChunk(pcm, audible=audible))

    async def _on_backend_event(self, envelope: dict) -> None:
        event = envelope["event"]
        kind = event["type"]
        delegation = envelope.get("delegation_id")
        response = event.get("response") or {}
        response_id = response.get("id") or self._response_ids.get(delegation)
        if kind == "response.completed":
            if response_id in self._counted_responses:
                return
            self._counted_responses.add(response_id)
            usage = response.get("usage") or {}
            if usage and self._conn._usage_recorder is not None:
                self._conn._usage_recorder(
                    provider="openai", model=self._conn._backend_model,
                    input_tokens=usage.get("input_tokens", 0),
                    output_tokens=usage.get("output_tokens", 0),
                    usage={
                        "input_token_details": {"text_tokens": usage.get("input_tokens", 0),
                            "cached_tokens": (usage.get("input_tokens_details") or {}).get("cached_tokens", 0)},
                        "output_token_details": {"text_tokens": usage.get("output_tokens", 0)},
                    },
                )
        if self._released or self._turn_lost or delegation != self._delegation_id or delegation is None:
            return
        self._note_activity()
        if kind == "response.created":
            self._response_ids[delegation] = response_id
            self._calls[response_id] = []
        elif kind == "response.output_item.done":
            item = event["item"]
            if item.get("type") == "function_call":
                self._calls.setdefault(response_id, []).append(item)
        elif kind == "response.completed":
            calls = self._calls.pop(response_id, [])
            if calls:
                await self._drain_tool_round()
                # Must stay after the drain above: setting this before the
                # old round's task is cancelled would let it answer under
                # the new delegation.
                self._round_delegation = delegation
                self._start_tool_calls([_parse_call(c) for c in calls])
            else:
                self._set_backend_pending(False, "response_completed")
                self.backend_completed_at = time.monotonic()
        elif kind in {"response.failed", "response.incomplete"}:
            self._set_backend_pending(False, kind.replace("response.", "response_"))
            self._on_connection_lost()

    def _set_backend_pending(self, pending: bool, reason: str) -> None:
        """Move the backend-obligation flag, recording why.

        This flag is what buys a slow answer the 30-second allowance instead
        of the follow-up window, so a turn that ends before the user's answer
        is spoken turns on exactly when and why it cleared. See #5091.
        """
        if pending and reason == "delegation_started":
            self._reserve_pending = True
        if self.backend_pending == pending:
            return
        self.backend_pending = pending
        log_event(
            logger, "provider.backend_pending", provider=self._conn.PROVIDER_NAME,
            pending=pending, reason=reason,
        )

    def _tools_may_run(self) -> bool:
        return not self._released and self._round_delegation == self._delegation_id

    async def _send_tool_result(self, call: ToolCall, payload: dict) -> bool:
        await self._conn._send({"type": "response.item.create", "item": {
            "type": "function_call_output", "call_id": call.id, "output": self._tool_result_json(call.name, payload),
        }})
        self._note_activity()
        return True

    async def _finish_tool_round(self) -> bool:
        await self._conn._send({"type": "response.create"})
        self._reserve_pending = True
        return True


class OpenAILiveConnection(BaseLiveConnection):
    PROVIDER_NAME = "openai_live"
    _logger = logger

    @classmethod
    def from_config(
        cls, cfg: Config, speech_policy: EffectiveSpeechInputPolicy,
    ) -> OpenAILiveConnection:
        return cls(
            api_key=cfg.openai_live_api_key, model=cfg.openai_live_model,
            voice=cfg.openai_live_voice, backend_model=cfg.openai_live_backend_model,
        )

    def __init__(self, *, api_key, model="gpt-live-1", voice="marin", backend_model="gpt-5.4-mini", connect=None):
        super().__init__(model=model, voice=voice)
        self._api_key = api_key
        self._backend_model = backend_model
        self._connect = connect
        self._client = None
        self._client_prepare_task: asyncio.Task[None] | None = None
        self._session_cm = None
        self._session = None
        self._started = asyncio.Event()
        self._closed = asyncio.Event()
        self._usage_recorder = None

    def set_background_usage_recorder(self, recorder) -> None:
        self._usage_recorder = recorder

    async def start(self, registry, system_instruction) -> None:
        self._registry = registry
        self._system_instruction_provider = system_instruction if callable(system_instruction) else lambda: system_instruction
        self._set_state(ConnectionState.CONNECTING)
        try:
            await self._prepare_client()
        except Exception as exc:  # noqa: BLE001 — a later wake can retry without restarting voice
            if self._stopping.is_set():
                return
            log_event(
                logger, "provider.client_prepare_failed", provider=self.PROVIDER_NAME,
                detail=self._redacted(exc), level=logging.WARNING,
            )
            ready = ConnectionState.FAILED
        else:
            ready = ConnectionState.CONNECTED
        if not self._stopping.is_set() and self._active_turn is None:
            self._set_state(ready)

    def is_paused(self) -> bool:
        # Live retries a failed local preparation on the next wake; it has
        # no idle connection supervisor that could clear a failed pause.
        return self._state is not ConnectionState.FAILED and super().is_paused()

    def last_failure_detail(self) -> str | None:
        detail = super().last_failure_detail()
        task = self._client_prepare_task
        if detail is None and task is not None and task.done() and not task.cancelled():
            if (error := task.exception()) is not None:
                return self._redacted(error)
        return detail

    async def _prepare_client(self) -> None:
        if self._stopping.is_set():
            raise RuntimeError("Live connection is stopping")
        if self._connect is None:
            task = self._client_prepare_task
            if task is None or (task.done() and task.exception() is not None):
                task = self._client_prepare_task = asyncio.create_task(
                    asyncio.to_thread(self._build_client), name="openai-live-client-prepare",
                )
                task.add_done_callback(lambda done: done.exception() if not done.cancelled() else None)
            # A cancelled wake cannot cancel the thread, or another waiter
            # could build a second client while the first was still running.
            await asyncio.shield(task)
        if self._stopping.is_set():
            raise RuntimeError("Live connection is stopping")

    def _build_client(self) -> None:
        from openai import AsyncOpenAI  # lazy — optional provider SDK
        if self._client is None:
            self._client = AsyncOpenAI(api_key=self._api_key)
        # The SDK loads `.live` lazily; moving only the constructor
        # would leave that cost on the first wake.
        self._connect = self._client.live.connect

    async def acquire_turn(self) -> OpenAILiveTurn:
        async with self._turn_lock:
            if self._stopping.is_set():
                raise RuntimeError("Live connection is stopping")
            if self._active_turn is not None:
                raise RuntimeError("Live conversation already active")
            self._set_state(ConnectionState.CONNECTING)
            try:
                async with asyncio.timeout(SESSION_OPEN_BUDGET_SEC):
                    turn = await self._open_session_for_turn()
                self._mark_billable_activity_started()
                self._set_state(ConnectionState.IN_TURN)
                turn._sender = asyncio.create_task(turn._send_audio_stream())
                turn._sender.add_done_callback(lambda task: turn._on_connection_lost() if not task.cancelled() and task.exception() else None)
                return turn
            except BaseException as exc:  # noqa: BLE001 — release the socket on cancellation and redact SDK failures
                try:
                    await self._teardown_session()
                finally:
                    self._active_turn = None
                    if not self._stopping.is_set():
                        self._set_state(
                            ConnectionState.CONNECTED if self._connect is not None else ConnectionState.FAILED,
                        )
                if isinstance(exc, Exception):
                    error_cls = ValueError if isinstance(exc, ValueError) else RuntimeError
                    raise error_cls(self._redacted(exc)) from None
                raise

    def _retry_open(self, exc: Exception, attempt: int) -> bool:
        """Whether one more session open is worth this wake's time.

        Live's upgrade path is constant and the model rides in
        `session.start`, so a handshake 404 cannot mean the missing model
        ADR-0215 reads it as — retry it once before that terminal
        handling applies."""
        if attempt >= SESSION_OPEN_ATTEMPTS or self._stopping.is_set():
            return False
        return is_transient(exc) or http_status(exc) == 404

    async def _open_session_for_turn(self) -> OpenAILiveTurn:
        """Each attempt gets its own turn, because tearing a half-open
        session down marks the turn it was opened for lost.
        """
        attempt = 0
        while True:
            attempt += 1
            self._started.clear()
            self._closed.clear()
            turn = OpenAILiveTurn(self, time.monotonic())
            self._active_turn = turn
            try:
                await self._open_session(will_retry=lambda exc: self._retry_open(exc, attempt))
            except Exception as exc:  # noqa: BLE001
                if not self._retry_open(exc, attempt):
                    raise
                self._on_reconnect_attempt_failed(exc, attempt, True)
                log_event(
                    logger, "provider.session_open_retry", provider=self.PROVIDER_NAME,
                    attempt=attempt, status=http_status(exc),
                )
                await self._teardown_session()
                await self._sleep(reconnect_delay(attempt, transient=True))
            else:
                return turn

    async def _open_session_attempt(self) -> None:
        assert self._registry is not None
        assert self._system_instruction_provider is not None
        # Held locally: a concurrent `stop()` nulls the shared field while
        # this awaits, and the attempt still owns the turn it opened for.
        turn = self._active_turn
        opened_at = time.monotonic()
        client_was_ready = self._connect is not None
        await self._prepare_client()
        client_ready_at = time.monotonic()
        self._session_cm = self._connect()
        self._session = await self._session_cm.__aenter__()
        socket_open_at = time.monotonic()
        self._receive_task = asyncio.create_task(self._receive(turn))
        start_event = {"type": "session.start", "session": {
            "model": self._model, "instructions": FRONTEND_INSTRUCTIONS, "store": False,
            "audio": {"format": {"type": "audio/pcm", "rate": OUTPUT_PCM_RATE}, "output": {"voice": self._voice}},
            "delegation": {"type": "responses", "responses": {
                "model": self._backend_model, "instructions": self._system_instruction_provider(),
                "tools": [dict(t, strict=False) for t in self._registry.openai_tools(provider="openai_live")] + [{"type": "web_search"}],
                "tool_choice": "auto", "parallel_tool_calls": False,
            }},
        }}
        configured_at = time.monotonic()
        await self._send(start_event)
        sent_at = time.monotonic()
        await self._started.wait()
        started_at = time.monotonic()
        log_event(
            logger, "provider.session_open_phases", provider=self.PROVIDER_NAME,
            client_was_ready=client_was_ready,
            client_init_ms=int((client_ready_at - opened_at) * 1000),
            socket_open_ms=int((socket_open_at - client_ready_at) * 1000),
            config_build_ms=int((configured_at - socket_open_at) * 1000),
            start_send_ms=int((sent_at - configured_at) * 1000),
            started_ack_ms=int((started_at - sent_at) * 1000),
            total_ms=int((started_at - opened_at) * 1000),
        )
        if turn.turn_lost() or self._stopping.is_set():
            error_cls = ValueError if turn._startup_terminal else RuntimeError
            raise error_cls("Live session failed during startup")

    async def _send(self, event) -> None:
        if self._session is None:
            raise RuntimeError("Live socket is closed")
        await self._session.send(event)

    async def _receive(self, turn: OpenAILiveTurn) -> None:
        try:
            async for raw in self._session:
                event = raw if isinstance(raw, dict) else raw.model_dump()
                turn._event_counts[str(event["type"])] += 1
                if event["type"] == "session.started":
                    self._started.set()
                elif event["type"] == "error":
                    error_cls, code, error_type, _ = log_server_error(self, event)
                    turn._startup_terminal = error_cls is ValueError
                    raise error_cls(f"Live command rejected: {code or '?'} {error_type or '?'}")
                else:
                    await turn.on_event(event)
                    if event["type"] == "session.closed":
                        self._closed.set()
                        break
        except Exception as exc:  # noqa: BLE001
            log_event(
                logger, "provider.session_lost", provider=self.PROVIDER_NAME,
                detail=self._redacted(exc),
            )
        finally:
            if not turn._released:
                turn._on_connection_lost()
            self._started.set()

    async def _close_live_session(self) -> None:
        try:
            if self._session is not None and not self._closed.is_set():
                await self._send({"type": "session.close"})
                await asyncio.wait_for(self._closed.wait(), CLOSE_ACK_TIMEOUT_SEC)
        except Exception as exc:  # noqa: BLE001
            log_event(
                logger, "provider.close_failed", provider=self.PROVIDER_NAME,
                phase="finalize",
                detail=self._redacted(exc),
                level=logging.WARNING,
            )
        finally:
            turn = self._active_turn
            self._mark_billable_activity_ended(
                seconds=turn._seconds if turn and turn._finalized else None,
            )
            await self._teardown_session()

    async def _teardown_session(self) -> None:
        await self._cancel_task(self._receive_task)
        self._receive_task = None
        try:
            await self._close_cm_with_timeout(self._session_cm)
        finally:
            self._session_cm = self._session = None

    async def stop(self) -> None:
        # Set before the release, so an acquire still dialling fails its
        # open instead of handing back a turn on a closed connection.
        self._stopping.set()
        await await_cleanup_owned(self._stop_with_client(), task_name="openai-live-stop")

    async def _stop_with_client(self) -> None:
        # Released first: only the turn's own path sends `session.close` and
        # settles the billable interval. `super().stop()` then tears down
        # what is left, idempotently.
        turn = self._active_turn
        if turn is not None:
            # Bounded: the release ends by taking `_turn_lock`, which an
            # acquire still dialling holds for up to
            # SESSION_OPEN_BUDGET_SEC — past the unit's TimeoutStopSec.
            try:
                await asyncio.wait_for(turn.release(), SESSION_CLOSE_TIMEOUT_SEC)
            except TimeoutError:
                log_event(
                    logger, "provider.close_failed", provider=self.PROVIDER_NAME,
                    phase="release", detail="release timed out",
                    level=logging.WARNING,
                )
        await super().stop()
        if self._client_prepare_task is not None:
            try:
                await asyncio.shield(self._client_prepare_task)
            except Exception:  # noqa: BLE001 — preparation already reported its failure
                pass
            self._client_prepare_task = None
        if self._client is not None:
            client, self._client = self._client, None
            self._connect = None
            await client.close()
