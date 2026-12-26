# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The skeleton every live-voice adapter subclasses. An adapter overrides a
shared step only where its wire differs.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time as _time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, AsyncIterator, Awaitable, Callable, ClassVar

import numpy as np

from jasper.aec.dsp_numpy import StreamResampler
from jasper.platform.backoff import ReconnectNudge
from jasper.platform.log_event import log_event
from jasper.platform.secret_redaction import redact_secrets

from ..tools.registry import ToolRegistry, dispatch_tool
from ._supervisor import (
    Deferred,
    OutageTracker,
    await_connected,
    failure_detail,
    hand_off_first_connect,
    is_network_down,
    provider_code,
    request_planned_reopen,
    request_unplanned_reopen,
    run_connection_supervisor,
)
from .session import (
    CONNECTION_NOISY_TRANSITIONS,
    AudioOutChunk,
    ConnectionState,
    CuePlayer,
    LiveTurn,
    TurnUsage,
    log_first_chunk,
)

if TYPE_CHECKING:
    from jasper.voice.usage import BillableActivityMeter

logger = logging.getLogger(__name__)

# Long enough for an unwind that is mid-await; a task that swallows
# cancellation cannot hang the daemon's teardown.
TASK_CANCEL_TIMEOUT_SEC = 3.0

# Long enough for the server to finish tearing the session down before the
# next connect opens a socket against it (suspected in Gemini's 409s). The
# unit's TimeoutStopSec bounds the whole teardown.
SESSION_CLOSE_TIMEOUT_SEC = 3.0

# Memory ceiling on one turn's playout queue (28.8 MB at 24 kHz mono
# int16 = 48 000 B/s). See ADR-0254.
AUDIO_OUT_QUEUE_MAX_SEC = 600
AUDIO_OUT_QUEUE_MAX_BYTES = AUDIO_OUT_QUEUE_MAX_SEC * 48_000

# A watchdog that fires in one of these has nothing left to do: a
# reconnect is already under way, or the connection is going down.
_WATCHDOG_MOOT_STATES = frozenset({
    ConnectionState.RECONNECTING,
    ConnectionState.PAUSED_FOR_BACKOFF,
    ConnectionState.FAILED,
    ConnectionState.CLOSED,
})

# RFC 6455 close codes. A provider error can carry an HTTP status on the
# same attribute, so only this range reports as a close code.
_WS_CLOSE_CODES = range(1000, 5000)


def close_code_and_reason(exc: BaseException) -> tuple[int | None, str | None]:
    """The WebSocket close code and reason a receive-loop failure carries.

    `websockets` raises with the frame on `.rcvd`; the genai SDK re-raises an
    `APIError` with the code on `.code` and the reason on `.message`. An HTTP
    status can share that attribute, so it is not reported as a close code.
    """
    code = provider_code(exc)
    if code is None or code not in _WS_CLOSE_CODES:
        return None, None
    rcvd = getattr(exc, "rcvd", None)
    if rcvd is not None:
        return code, getattr(rcvd, "reason", None)
    return code, getattr(exc, "message", None)


# The only rate the OpenAI Realtime ``audio/pcm`` format accepts; the mic is
# captured at 16 kHz mono.
OPENAI_AUDIO_RATE_HZ = 24000


def upsample_16k_to_24k(pcm_16k: bytes, resampler: StreamResampler) -> bytes:
    """`resampler` is the turn's own ``StreamResampler(3, 2)``."""
    pcm_24k = resampler(np.frombuffer(pcm_16k, dtype=np.int16))
    return np.clip(np.rint(pcm_24k), -32768, 32767).astype(np.int16).tobytes()


@dataclass(frozen=True, slots=True)
class ToolCall:
    """`payload` is set only when the adapter could not decode `args`; the
    base then answers with it and skips dispatch.
    """

    id: str
    name: str
    args: dict[str, Any]
    payload: dict[str, Any] | None = None


class BaseLiveTurn:
    """Shared state for `session.LiveTurn`; adapters supply `session.ProviderTurn`."""

    continuous_input = False
    backend_pending = False
    backend_completed_at = 0.0
    # The modality buckets this provider fills, keyed as
    # `usage.Pricing.estimate_cost` prices them. Empty: the store prices the
    # scalars as all-audio. A bucket that the wire never fills prices the turn
    # at 0.
    usage_detail_buckets: ClassVar[dict[str, tuple[str, ...]]] = {}

    def __init__(self, conn: "BaseLiveConnection", started_at: float) -> None:
        self._conn = conn
        self._session: Any = getattr(conn, "_session", None)
        self._audio_q: asyncio.Queue[AudioOutChunk | None] = asyncio.Queue()
        self._interrupt_event = asyncio.Event()
        # Loop time (asyncio) of the last inbound progress event;
        # `time.monotonic()` of the last audio chunk specifically.
        self._last_activity_at: float = started_at
        self._last_chunk_at: float = 0.0
        self._first_chunk_logged = False
        # Monotonic anchors for elapsed-ms lines; 0.0 end-input means the
        # model was never asked to respond.
        self._started_at_monotonic: float = _time.monotonic()
        self._end_input_at_monotonic: float = 0.0
        self._bytes_sent: int = 0
        self._chunks_received: int = 0
        self._queued_bytes: int = 0
        self._audio_dropped_bytes: int = 0
        self._released = False
        self._turn_lost = False
        self._server_turn_complete = False
        self._cancel_requested = False
        self._tool_task: asyncio.Task[None] | None = None
        self._tool_round_pending = False
        self._dispatched_tools: list[str] = []
        self._usage_input_tokens = 0
        self._usage_output_tokens = 0
        self._usage_details: dict[str, dict[str, int]] | None = {
            bucket: dict.fromkeys(keys, 0)
            for bucket, keys in self.usage_detail_buckets.items()
        } or None
        # For opt-in conversation history only; never logged, because the
        # flight recorder dumps DEBUG records around failures.
        self._user_transcript = ""
        self._assistant_transcript = ""

    def _start_tool_calls(self, calls: list[ToolCall]) -> None:
        if self._released or self._turn_lost or self._cancel_requested or self._server_turn_complete:
            return
        if self._tool_task is not None and not self._tool_task.done():
            raise RuntimeError("provider started overlapping blocking tool rounds")
        self._note_activity()
        task = asyncio.create_task(self._run_tool_round(calls))
        self._tool_task = task
        self._conn._tool_tasks.add(task)
        task.add_done_callback(self._conn._tool_tasks.discard)

    async def _run_tool_round(self, calls: list[ToolCall]) -> None:
        try:
            if self._conn._active_turn is self and not (
                self._released or self._turn_lost or self._cancel_requested or self._server_turn_complete
            ):
                await self._run_tool_calls(calls)
        except Exception as exc:  # noqa: BLE001
            if self._conn._active_turn is self and not (self._released or self._turn_lost):
                self._on_connection_lost()
                self._conn._on_receive_loop_error(exc)

    def _cancel_tools(self) -> None:
        task = self._tool_task
        if task is not None and not task.done() and not task.cancelling():
            task.cancel()

    async def _drain_tool_round(self) -> None:
        """Wait out an already-cancelled round so the next cannot overlap."""
        task = self._tool_task
        if task is not None and not task.done():
            await asyncio.gather(task, return_exceptions=True)

    async def _run_tool_calls(self, calls: list[ToolCall]) -> None:
        """Answer one round of model-issued calls, then let it continue."""
        registry = self._conn._registry
        assert registry is not None
        started = _time.monotonic()
        for call in calls:
            if not self._tools_may_run():
                return
            payload = call.payload
            if payload is None:
                if call.name:
                    self._dispatched_tools.append(call.name)
                payload = await dispatch_tool(registry, call.name, call.args)
            if not self._tools_may_run() or not await self._send_tool_result(call, payload):
                return
        if not self._tools_may_run():
            return
        if await self._finish_tool_round():
            log_event(
                self._conn._logger,
                "provider.tool_round",
                provider=self._conn.PROVIDER_NAME,
                calls=len(calls),
                ms=round((_time.monotonic() - started) * 1000),
            )

    def _tools_may_run(self) -> bool:
        """Whether the model would still accept this round's results."""
        raise NotImplementedError

    async def _send_tool_result(self, call: ToolCall, payload: dict[str, Any]) -> bool:
        """Send one result, or hold it for the flush. False abandons the round."""
        raise NotImplementedError

    async def _finish_tool_round(self) -> bool:
        """Flush anything held back and let the model continue. False if nothing was sent."""
        raise NotImplementedError

    def _tool_result_json(self, name: str, payload: dict[str, Any]) -> str:
        """JSON-encode a tool result for an adapter that sends it as a string.

        An unserializable payload would otherwise cost the turn and a
        reconnect; the error string still answers this call_id."""
        try:
            return json.dumps(payload)
        except (TypeError, ValueError) as e:
            log_event(
                self._conn._logger,
                "provider.tool_result_unserializable",
                provider=self._conn.PROVIDER_NAME,
                tool=redact_secrets(name, literals=self._conn._secret_literals()),
                exc_type=type(e).__name__,
                detail=self._conn._redacted(e),
                level=logging.WARNING,
            )
            return json.dumps({"error": f"tool result not serializable: {type(e).__name__}"})

    async def release(self) -> None:
        if self._released:
            return
        self._released = True
        self._cancel_tools()
        self.drop_pending_audio()
        self._audio_q.put_nowait(None)
        self._log_release()
        await self._conn._on_turn_released(self)

    def discard_input(self) -> None:
        """Nothing to revoke: only a continuous adapter buffers input."""

    async def audio_out_chunks(self) -> AsyncIterator[AudioOutChunk]:
        while True:
            chunk = await self._audio_q.get()
            if chunk is None:
                return
            self._queued_bytes = max(0, self._queued_bytes - len(chunk.pcm))
            yield chunk

    def last_activity_at(self) -> float:
        return self._last_activity_at

    def last_chunk_at(self) -> float:
        return self._last_chunk_at

    def end_input_at(self) -> float:
        return self._end_input_at_monotonic

    def server_turn_complete(self) -> bool:
        return self._server_turn_complete

    def bytes_sent(self) -> int:
        return self._bytes_sent

    def chunks_received(self) -> int:
        return self._chunks_received

    def turn_lost(self) -> bool:
        return self._turn_lost

    def add_usage(
        self, input_tokens: Any = None, output_tokens: Any = None, **details: Any,
    ) -> None:
        """Add one provider report, keyword detail per `usage_detail_buckets`.

        For a provider that reports a delta per response: one tool-using turn
        spans several.
        """
        if isinstance(input_tokens, int):
            self._usage_input_tokens += input_tokens
        if isinstance(output_tokens, int):
            self._usage_output_tokens += output_tokens
        if self._usage_details is None:
            return
        for bucket, counts in self._usage_details.items():
            reported = details.get(bucket) or {}
            for key in counts:
                value = reported.get(key)
                if isinstance(value, int):
                    counts[key] += value

    def set_usage(self, input_tokens: Any = None, output_tokens: Any = None) -> None:
        """Replace the counts, for a provider that reports a running total."""
        assert self._usage_details is None, (
            "set_usage is scalars-only; a bucketed provider must use add_usage"
        )
        if input_tokens is not None:
            self._usage_input_tokens = int(input_tokens)
        if output_tokens is not None:
            self._usage_output_tokens = int(output_tokens)

    def usage(self) -> TurnUsage:
        """What the turn observed; a late or absent report leaves it short."""
        details = self._usage_details
        return TurnUsage(
            input_tokens=self._usage_input_tokens,
            output_tokens=self._usage_output_tokens,
            breakdown=None if details is None else {
                "input_tokens": self._usage_input_tokens,
                "output_tokens": self._usage_output_tokens,
                **{bucket: dict(counts) for bucket, counts in details.items()},
            },
        )

    def add_transcript(self, *, user: str = "", assistant: str = "") -> None:
        self._user_transcript += user
        self._assistant_transcript += assistant

    def set_transcript(
        self, *, user: str | None = None, assistant: str | None = None,
    ) -> None:
        """Replace one side with a provider's own resolved text, which
        appending after that provider's own deltas would duplicate."""
        if user is not None:
            self._user_transcript = user
        if assistant is not None:
            self._assistant_transcript = assistant

    def user_transcript(self) -> str:
        return self._user_transcript

    def assistant_transcript(self) -> str:
        return self._assistant_transcript

    async def wait_for_interrupt(self) -> None:
        await self._interrupt_event.wait()

    def clear_interrupted(self) -> None:
        self._interrupt_event.clear()

    def request_local_interrupt(self, on_settled: Callable[..., None] | None = None) -> None:
        self._interrupt_event.set()

    def audio_chunks_pending(self) -> int:
        return self._audio_q.qsize()

    def audio_dropped_bytes(self) -> int:
        return self._audio_dropped_bytes

    def _enqueue_audio(self, chunk: AudioOutChunk) -> None:
        """Drop-newest over the playout byte ceiling. The terminal sentinel
        never routes through here, so the consumer still ends the turn. See
        ADR-0254.
        """
        size = len(chunk.pcm)
        if self._queued_bytes + size > AUDIO_OUT_QUEUE_MAX_BYTES:
            first_drop = self._audio_dropped_bytes == 0
            self._audio_dropped_bytes += size
            if first_drop:
                log_event(
                    self._conn._logger,
                    "turn.audio_overflow",
                    provider=self._conn.PROVIDER_NAME,
                    queued_bytes=self._queued_bytes,
                    dropped_bytes=self._audio_dropped_bytes,
                    level=logging.WARNING,
                )
            return
        self._queued_bytes += size
        self._audio_q.put_nowait(chunk)

    def drop_pending_audio(self) -> int:
        """Drop the whole backlog, keeping the terminal sentinel last.

        A late provider event can land BEHIND the sentinel, so the drain reads
        the queue to empty; stopping at the first `None` would replay that
        chunk as pre-interrupt audio. See ADR-0254.
        """
        dropped = 0
        saw_sentinel = False
        try:
            while True:
                item = self._audio_q.get_nowait()
                if item is None:
                    saw_sentinel = True
                else:
                    dropped += 1
        except asyncio.QueueEmpty:
            pass
        if saw_sentinel:
            self._audio_q.put_nowait(None)
        self._queued_bytes = 0
        self._audio_dropped_bytes = 0
        return dropped

    def _release_fields(self) -> dict[str, Any]:
        """Extra `provider.turn_ended` fields only this adapter observes."""
        return {}

    def _log_release(self) -> None:
        """Report the finished turn — one event name, every provider."""
        usage = self.usage()
        log_event(
            self._conn._logger,
            "provider.turn_ended",
            provider=self._conn.PROVIDER_NAME,
            turn_ms=round((_time.monotonic() - self._started_at_monotonic) * 1000),
            chunks_received=self._chunks_received,
            bytes_sent=self._bytes_sent,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            user_chars=len(self._user_transcript.strip()),
            assistant_chars=len(self._assistant_transcript.strip()),
            **self._release_fields(),
        )

    def _note_audio_chunk(self, now: float) -> None:
        """`now` is the caller's own `time.monotonic()` reading, so an
        adapter's chunk timing and this anchor share one instant."""
        self._note_activity()
        self._last_chunk_at = now
        self._chunks_received += 1
        if not self._first_chunk_logged:
            self._first_chunk_logged = True
            log_first_chunk(
                self._conn._logger,
                self._conn.PROVIDER_NAME,
                turn_start_monotonic=self._started_at_monotonic,
                end_input_monotonic=self._end_input_at_monotonic,
            )

    def _note_activity(self) -> None:
        """Reset the pre-response idle anchor: "when did this turn last make
        progress".

        Called for inbound messages that prove the model is working on this
        turn, and for the local tool milestones that produce no message of
        their own. NOT for `error` frames, keepalives or session bookkeeping,
        which prove only that the socket is open. See issue #4532.
        """
        self._last_activity_at = asyncio.get_event_loop().time()

    def _on_send_failed(self, exc: Exception, *, operation: str) -> None:
        log_event(
            self._conn._logger, "provider.send_failed", provider=self._conn.PROVIDER_NAME,
            operation=operation, outcome="turn_lost",
            exc_type=type(exc).__name__, detail=self._conn._redacted(exc),
            level=logging.WARNING,
        )
        self._on_connection_lost()

    def _on_connection_lost(self) -> None:
        """The WebSocket dropped while this turn was active."""
        self._cancel_tools()
        if self._released or self._turn_lost:
            return
        self._turn_lost = True
        self._audio_q.put_nowait(None)


class BaseLiveConnection:
    """The connection lifecycle every provider drives identically."""

    PROVIDER_NAME: str = ""
    _api_key: str = ""
    _session: Any
    _turn_class: ClassVar[type[BaseLiveTurn]]
    # The subclass's module logger, so a line raised from a shared method
    # still lands under the provider's own logger name.
    _logger: logging.Logger = logger
    # Raised for a reopen that the connection chose itself. It is not a
    # failure, so `run_reconnect_with_backoff` skips the first wait.
    _planned_rotate: bool = False
    # Whether the watchdog's reconnect is a rotation it chose (Gemini) rather
    # than a server cap it pre-empts (OpenAI).
    _watchdog_is_planned: bool = False

    @property
    def _log_tag(self) -> str:
        return f"{self.PROVIDER_NAME} connection:"

    def __init__(
        self,
        *,
        model: str,
        voice: str,
        context_reset_sec: float = 0.0,
        sleep: Callable[[float], Awaitable[None]] | None = None,
        nudge_clock: Callable[[], float] | None = None,
    ) -> None:
        self._model = model
        self._voice = voice
        self._context_reset_sec = context_reset_sec
        self._sleep: Callable[[float], Awaitable[None]] = (
            sleep if sleep is not None else asyncio.sleep
        )

        self._registry: ToolRegistry | None = None
        # Called on every (re)connect, so the current local time stays fresh
        # across a connection that lives for hours.
        self._system_instruction_provider: Callable[[], str] | None = None

        self._state = ConnectionState.IDLE_INIT
        self._state_lock = asyncio.Lock()
        # CONNECTED ↔ IN_TURN cycles on every wake and would flood the journal.
        self._noisy_transitions = CONNECTION_NOISY_TRANSITIONS

        self._active_turn: Any = None
        self._turn_lock = asyncio.Lock()
        # Loop time of the last completed turn, for the idle context reset.
        self._last_turn_end_at: float = 0.0
        # None unless the provider bills by active time.
        self._billable_activity_meter: BillableActivityMeter | None = None
        self._billable_activity_interval_open = False

        self._receive_task: asyncio.Task | None = None
        self._tool_tasks: set[asyncio.Task[None]] = set()
        self._proactive_watchdog_task: asyncio.Task | None = None
        self._supervisor_task: asyncio.Task | None = None
        self._stopping = asyncio.Event()
        self._reconnect_event: asyncio.Event = asyncio.Event()
        self._nudge_event: asyncio.Event = asyncio.Event()
        # Cleared while a reopen is in flight; keeps a turn off a half-open
        # socket.
        self._connected_event: asyncio.Event = asyncio.Event()
        # Fired from `_on_turn_released`, so an in-flight reply is not cut off.
        self._deferred_reconnect = Deferred()

        clock = nudge_clock if nudge_clock is not None else _time.monotonic
        self._outage = OutageTracker(clock=clock)
        self._reconnect_nudge = ReconnectNudge(clock=clock)

    async def start(
        self,
        registry: ToolRegistry,
        system_instruction: "str | Callable[[], str]",
    ) -> None:
        self._registry = registry
        if callable(system_instruction):
            self._system_instruction_provider = system_instruction
        else:
            instruction = system_instruction or ""
            self._system_instruction_provider = lambda: instruction
        await self._do_initial_connect()
        self._supervisor_task = asyncio.create_task(run_connection_supervisor(self))

    async def stop(self) -> None:
        if self._state is ConnectionState.CLOSED:
            return
        self._stopping.set()
        if self._active_turn is not None:
            self._active_turn._on_connection_lost()
        # All cancelled first, so none of them fights the teardown.
        tasks = (
            self._supervisor_task,
            self._proactive_watchdog_task,
            self._receive_task,
        )
        for task in tasks:
            if task is not None:
                task.cancel()
        for task in tasks:
            await self._cancel_task(task)
        self._supervisor_task = None
        self._proactive_watchdog_task = None
        self._receive_task = None
        await self._teardown_session()
        self._active_turn = None
        async with self._state_lock:
            self._set_state(ConnectionState.CLOSED)

    async def acquire_turn(self) -> LiveTurn:
        await self._await_acquirable()

        async with self._turn_lock:
            if self._active_turn is not None:
                raise RuntimeError(f"{self._log_tag} a turn is already active")
            turn = await self._begin_turn()
            self._mark_billable_activity_started()
            async with self._state_lock:
                if self._state is ConnectionState.CONNECTED:
                    self._set_state(ConnectionState.IN_TURN)
            log_event(
                self._logger, "provider.turn_started", provider=self.PROVIDER_NAME, level=logging.INFO,
            )
            return turn

    def is_paused(self) -> bool:
        return self._state in (
            # A first connect that is still dialling. `start()` runs one tick
            # after the control socket opens, so a manual start can read
            # IDLE_INIT.
            ConnectionState.IDLE_INIT,
            ConnectionState.CONNECTING,
            ConnectionState.RECONNECTING,
            ConnectionState.PAUSED_FOR_BACKOFF,
            ConnectionState.FAILED,
        )

    def last_failure_detail(self) -> str | None:
        return self._outage.detail

    def _log_server_error(self, *, code: str | None, error_type: str | None, message: str | None) -> None:
        log_event(
            self._logger, "provider.server_error", provider=self.PROVIDER_NAME,
            code=code, error_type=error_type,
            message=self._redacted(RuntimeError(message)) if message else "",
            level=logging.WARNING,
        )

    def _redacted(self, exc: BaseException) -> str:
        return failure_detail(exc, literals=self._secret_literals())

    def _secret_literals(self) -> tuple[str, ...]:
        # Literal fallback for a key shape the prefix patterns miss — see ADR-0243.
        return (self._api_key,) if self._api_key else ()

    def wake_cue(self) -> str:
        return self._outage.wake_cue

    def request_reconnect_now(self) -> bool:
        if not self.is_paused():
            return False
        if not self._reconnect_nudge.allow():
            return False
        self._nudge_event.set()
        return True

    def set_failure_escalation_cb(self, cb: CuePlayer | None) -> None:
        self._outage.set_callback(cb)

    def set_billable_activity_meter(self, meter: BillableActivityMeter) -> None:
        """Wire the meter of a provider billed by active time.

        A warm idle WebSocket is not counted: xAI's dashboard reports Voice
        Realtime charges that match active turn time, not socket-open wall
        clock."""
        self._billable_activity_meter = meter

    def _set_state(self, new_state: ConnectionState) -> None:
        old = self._state
        if old is new_state:
            return
        self._state = new_state
        if (old, new_state) not in self._noisy_transitions:
            log_event(
                self._logger,
                "provider.state",
                provider=self.PROVIDER_NAME,
                previous=old.value,
                state=new_state.value,
                level=logging.INFO,
            )

    async def _do_initial_connect(self) -> None:
        async with self._state_lock:
            self._set_state(ConnectionState.CONNECTING)
        try:
            await self._open_session()
        except Exception as e:  # noqa: BLE001
            async with self._state_lock:
                self._set_state(ConnectionState.FAILED)
            hand_off_first_connect(self, e, literals=self._secret_literals())

    async def _open_session(
        self, *, will_retry: Callable[[Exception], bool] | None = None,
    ) -> None:
        """Every session open funnels through here, so the outage tracker
        follows the live connection. ``will_retry`` names the failures the
        caller retries itself: they stay off the tracker, so a retry that
        succeeds announces no outage."""
        try:
            await self._open_session_attempt()
        except Exception as e:  # noqa: BLE001
            # `network_down` escalation counts consecutive failures, so those
            # stay on the tracker even when retried.
            if will_retry is None or not will_retry(e) or is_network_down(e):
                self._outage.on_failure(e, literals=self._secret_literals())
            raise
        self._outage.on_recovery()

    async def _maybe_reset_context(self) -> None:
        """Reopen when the connection has been idle past the threshold.

        Opt-in (`context_reset_sec=0` disables it) and costly: the reopen
        discards the provider's warm session and blocks the wake that
        triggered it, so only a threshold in hours makes sense.
        """
        if self._context_reset_sec <= 0:
            return
        if self._last_turn_end_at <= 0.0:
            return
        idle_for = asyncio.get_event_loop().time() - self._last_turn_end_at
        if idle_for < self._context_reset_sec:
            return
        log_event(
            self._logger,
            "voice.context_reset",
            provider=self.PROVIDER_NAME,
            idle_sec=round(idle_for),
            threshold_sec=round(self._context_reset_sec),
        )
        self._on_context_reset()
        request_planned_reopen(self)
        await await_connected(self)
        self._last_turn_end_at = asyncio.get_event_loop().time()

    def _on_context_reset(self) -> None:
        """Drop any provider state that must not survive a context reset."""

    async def _await_acquirable(self) -> None:
        if self._state is ConnectionState.FAILED:
            raise RuntimeError(f"{self._log_tag} in FAILED state; daemon paused")
        if self._state is ConnectionState.CLOSED:
            raise RuntimeError(f"{self._log_tag} closed")

        await await_connected(self)
        await self._maybe_reset_context()

    async def _begin_turn(self) -> Any:
        """Runs under `_turn_lock`. An adapter whose turn opens with a wire
        send extends this, and rolls the slot back if that send fails."""
        turn = self._turn_class(self, started_at=asyncio.get_event_loop().time())
        self._active_turn = turn
        return turn

    def _owns_turn(self, turn: Any) -> bool:
        return (
            self._active_turn is turn and not turn._released and not turn._turn_lost
            and self._session is not None and turn._session is self._session
            and self._connected_event.is_set()
        )

    async def _on_turn_released(self, turn: Any) -> None:
        if self._active_turn is turn:
            self._mark_billable_activity_ended()
        locked = await self._take_turn_lock()
        try:
            if self._active_turn is not turn:
                return
            self._active_turn = None
            if not locked:
                return
            self._last_turn_end_at = asyncio.get_event_loop().time()
            async with self._state_lock:
                if self._state is ConnectionState.IN_TURN:
                    self._set_state(ConnectionState.CONNECTED)
            # A reconnect that came due while the user was talking.
            if self._deferred_reconnect.fire_if_pending(self._reconnect_event.set):
                log_event(
                    self._logger,
                    "provider.reconnect_deferred_fired",
                    provider=self.PROVIDER_NAME,
                    planned=self._planned_rotate,
                )
        finally:
            if locked:
                self._turn_lock.release()

    def _mark_billable_activity_started(self) -> None:
        meter = self._billable_activity_meter
        if meter is None or self._billable_activity_interval_open:
            return
        meter.mark_started()
        self._billable_activity_interval_open = True

    def _mark_billable_activity_ended(self, *, seconds: float | None = None) -> None:
        """`seconds` is the provider's own final duration, when it reports one."""
        meter = self._billable_activity_meter
        if meter is None or not self._billable_activity_interval_open:
            return
        meter.mark_ended(seconds=seconds)
        self._billable_activity_interval_open = False

    async def _take_turn_lock(self) -> bool:
        """Take `_turn_lock`, bounded once the connection is stopping.

        An acquire still dialling holds the lock for its whole open budget,
        longer than the unit's `TimeoutStopSec`, so a teardown gives up on it
        and leaves the rest to `stop()`.
        """
        if not self._stopping.is_set():
            await self._turn_lock.acquire()
            return True
        try:
            await asyncio.wait_for(
                self._turn_lock.acquire(), SESSION_CLOSE_TIMEOUT_SEC,
            )
        except TimeoutError:
            return False
        return True

    def _start_proactive_watchdog(self) -> None:
        delay = self._watchdog_delay_sec()
        if delay <= 0:
            return
        self._proactive_watchdog_task = asyncio.create_task(
            self._scheduled_reconnect_watchdog(
                delay, planned=self._watchdog_is_planned,
            ),
            name=f"jasper-{self.PROVIDER_NAME}-proactive-watchdog",
        )

    def _watchdog_delay_sec(self) -> float:
        """Seconds into a session; ≤ 0 disables the watchdog."""
        return 0.0

    async def _scheduled_reconnect_watchdog(
        self, delay_sec: float, *, planned: bool,
    ) -> None:
        """Reconnect in an idle window, before the server forces a disconnect
        (OpenAI's hard session cap, Gemini's idle abort) that would cost a turn
        and a cue. A turn in flight defers it to `_on_turn_released`."""
        await asyncio.sleep(delay_sec)
        if self._state in _WATCHDOG_MOOT_STATES:
            return
        deferred = self._active_turn is not None
        log_event(
            self._logger,
            "session.rotate",
            provider=self.PROVIDER_NAME,
            reason="planned" if planned else "cap_preempt",
            outcome="deferred" if deferred else "now",
            after_sec=round(delay_sec),
        )
        self._planned_rotate = planned
        if deferred:
            self._deferred_reconnect.request()
        else:
            self._reconnect_event.set()

    def _on_receive_loop_error(self, exc: BaseException) -> None:
        """Always an UNPLANNED reopen, even with a rotation queued: a real
        failure that inherited the rotation's zero-backoff first attempt would
        retry a dead link immediately."""
        close_code, close_reason = close_code_and_reason(exc)
        log_event(
            self._logger,
            "provider.disconnected",
            provider=self.PROVIDER_NAME,
            close_code=close_code,
            close_reason=(
                redact_secrets(close_reason, literals=self._secret_literals())
                if close_reason is not None else None
            ),
            exc_type=type(exc).__name__,
            detail=self._redacted(exc),
            level=logging.WARNING,
        )
        request_unplanned_reopen(self)

    async def _mark_connected(self, receive_task: asyncio.Task) -> None:
        self._receive_task = receive_task
        async with self._state_lock:
            self._set_state(ConnectionState.CONNECTED)
        self._connected_event.set()
        self._start_proactive_watchdog()

    @staticmethod
    async def _cancel_task(task: asyncio.Task | None) -> None:
        if task is None:
            return
        task.cancel()
        try:
            await asyncio.wait_for(task, timeout=TASK_CANCEL_TIMEOUT_SEC)
        except (asyncio.CancelledError, asyncio.TimeoutError, Exception):  # noqa: BLE001
            pass

    async def _close_with_timeout(self, obj: Any) -> None:
        """Wait out the server's ack, bounded."""
        if obj is None:
            return
        try:
            await asyncio.wait_for(obj.close(), timeout=SESSION_CLOSE_TIMEOUT_SEC)
        except (asyncio.TimeoutError, Exception) as e:  # noqa: BLE001
            log_event(
                self._logger,
                "provider.close_failed",
                provider=self.PROVIDER_NAME,
                phase="session",
                detail=self._redacted(e),
                level=logging.DEBUG,
            )

    async def _close_cm_with_timeout(self, cm: Any) -> None:
        if cm is None:
            return
        try:
            await asyncio.wait_for(
                cm.__aexit__(None, None, None), timeout=SESSION_CLOSE_TIMEOUT_SEC,
            )
        except (asyncio.TimeoutError, Exception) as e:  # noqa: BLE001
            log_event(
                self._logger,
                "provider.close_failed",
                provider=self.PROVIDER_NAME,
                phase="transport",
                detail=self._redacted(e),
                level=logging.WARNING,
            )

    def _log_teardown(self, elapsed_sec: float) -> None:
        log_event(
            self._logger,
            "provider.teardown",
            provider=self.PROVIDER_NAME,
            ms=round(elapsed_sec * 1000),
        )

    async def _open_session_attempt(self) -> None:
        """`_open_session` wraps it."""
        raise NotImplementedError

    async def _teardown_session(self) -> None:
        raise NotImplementedError

    def _on_reconnect_attempt_failed(
        self, exc: Exception, attempt: int, transient: bool,
    ) -> None:
        """Log the provider's own diagnosis, and drop whatever session state
        the failure may have invalidated."""
        log_event(
            self._logger,
            "provider.reconnect_attempt_failed",
            provider=self.PROVIDER_NAME,
            attempt=attempt,
            transient=transient,
            exc_type=type(exc).__name__,
            detail=self._redacted(exc),
            level=logging.WARNING,
        )
