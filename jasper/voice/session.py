# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from enum import Enum
from typing import (
    TYPE_CHECKING,
    Any,
    AsyncIterator,
    Callable,
    Coroutine,
    Protocol,
    runtime_checkable,
)

from jasper.platform.log_event import log_event
from ..tools.registry import ToolRegistry

if TYPE_CHECKING:
    from jasper.voice.usage import BillableActivityMeter


class ConnectionState(Enum):
    IDLE_INIT = "idle_init"
    CONNECTING = "connecting"
    CONNECTED = "connected"
    IN_TURN = "in_turn"
    RECONNECTING = "reconnecting"
    PAUSED_FOR_BACKOFF = "paused_for_backoff"
    FAILED = "failed"
    CLOSED = "closed"


CONNECTION_NOISY_TRANSITIONS = frozenset({
    (ConnectionState.CONNECTED, ConnectionState.IN_TURN),
    (ConnectionState.IN_TURN, ConnectionState.CONNECTED),
})


@dataclass(frozen=True)
class AudioOutChunk:
    """`pcm` is 24 kHz mono int16. The item id is the handle that provider
    truncation needs (for OpenAI, `response.output_item.added.item.id`); a
    provider without per-response item ids leaves it unset.
    """

    pcm: bytes
    provider_item_id: str | None = None
    kind: str = "assistant"
    audible: bool = True


@dataclass(frozen=True)
class TurnUsage:
    """One turn's token usage, normalised to a PER-TURN count, so callers may
    sum across turns. Retained context billed again on a later turn is part of
    that turn's input count.

    `breakdown` is the modality split that `usage.UsageStore.close_session`
    accepts. Without it the cap prices the two scalars as all-audio.
    """

    input_tokens: int = 0
    output_tokens: int = 0
    breakdown: dict[str, Any] | None = None


@dataclass(frozen=True)
class TurnCapture:
    """What a finished turn offers conversation history.

    Adapters normalise absent or blank transcripts to None. Metadata must
    not substitute generated text for an absent native transcript.
    """

    user_text: str | None = None
    assistant_text: str | None = None
    data: dict[str, object] | None = None


@runtime_checkable
class Interruptible(Protocol):
    """The provider half of a barge-in: stop generating, then trim the
    provider's history to what the household actually heard.

    A provider that stops on the user's own voice
    (`LiveTurn.continuous_input`) implements NEITHER member. See ADR-0115.
    """

    async def cancel_response(self, reason: str) -> None:
        """Tell the provider to stop generating this turn's response. This
        never stops audio that is already queued; the local TTS flush is a
        separate step.

        ``reason`` is for the log line only. Must be idempotent and must never
        raise on an already-complete or absent response."""
        ...

    async def truncate_assistant_audio(
        self, provider_item_id: str | None, audio_played_ms: int,
    ) -> None:
        """Trim an owned item to its confirmed local ledger boundary in ms.

        Zero is a valid boundary; an absent item is not. Local drain counts
        are estimates, not acoustic proof. Must tolerate None and never
        raise on an absent or finished response.
        """
        ...


@runtime_checkable
class ProviderTurn(Protocol):
    """What a provider adapter implements on top of `_base.BaseLiveTurn`.

    The base does not enforce these five members: the isinstance checks in
    tests/voice/test_voice_barge_in_contract.py are the only pin, so this Protocol
    must stay `runtime_checkable`."""

    async def send_audio(self, pcm_16khz_int16: bytes) -> None:
        ...

    async def send_text_context(self, text: str) -> None:
        """Add a text-only context item to the current turn without asking
        the provider to generate yet. The normal wake path does not call
        this."""
        ...

    async def end_input(self) -> None:
        """Mark the end of user speech for this turn. Idempotent. A
        continuous adapter may only record the moment."""
        ...

    async def release(self) -> None:
        """Release this turn and its pending input/output. Idempotent.

        An abandoned response must not reach a later turn: the adapter clears
        input or reopens the session before another turn can start. Pending
        tool work is cancelled without waiting for its executor, and its
        results are discarded.
        """
        ...

    def capture(self) -> TurnCapture | None:
        """None when the provider exposes nothing to record."""
        ...


@runtime_checkable
class LiveTurn(ProviderTurn, Protocol):
    """An acquired voice exchange as the host consumes it. An adapter that
    declares `continuous_input` keeps this object through the follow-ups of
    one wake conversation.
    """

    # True when the microphone streams for the whole conversation and the
    # provider stops generating on the user's own voice. The local detector
    # scores the assistant's echo too, so the host only arms and measures a
    # talk-over and cuts nothing (ADR-0456). Must agree with the
    # `catalog.ProviderCatalogEntry` field of the same name.
    continuous_input: bool
    # Acknowledged backend work gets a bounded wait beyond the idle window.
    backend_pending: bool
    # Monotonic time of the current delegation's final backend completion;
    # this is not a frontend speech-completion event. Zero before completion.
    backend_completed_at: float

    def discard_input(self) -> None:
        """Synchronously revoke microphone audio accepted for this turn but
        not yet on the wire. Idempotent; a turn that buffers none no-ops."""
        ...

    def audio_out_chunks(self) -> AsyncIterator[AudioOutChunk]:
        """Ends when the turn is released or the connection drops."""
        ...

    def last_activity_at(self) -> float:
        """Loop time (asyncio) of the most recent PROGRESS event, as
        `_base.BaseLiveTurn._note_activity` defines it."""
        ...

    def last_chunk_at(self) -> float:
        """`time.monotonic()` of the most recent audio chunk, not of a tool
        call or turn_complete."""
        ...

    def end_input_at(self) -> float:
        """`time.monotonic()` of the moment the user's input was closed and
        the model was asked to answer, or 0.0 while input is still open."""
        ...

    def bytes_sent(self) -> int:
        ...

    def chunks_received(self) -> int:
        """Zero with a nonzero `bytes_sent`: the provider accepted the
        connection but produced no output (quota exhausted, service degraded)."""
        ...

    def usage(self) -> TurnUsage:
        ...

    def turn_lost(self) -> bool:
        """True if the connection dropped or the response failed before
        completion."""
        ...

    def server_turn_complete(self) -> bool:
        """True once the provider has signalled that the model is done
        speaking for this turn."""
        ...

    def request_local_interrupt(
        self, on_settled: Callable[..., None] | None = None,
    ) -> None:
        """Signal a user barge-in WITHOUT telling the provider: it resolves
        `wait_for_interrupt`, so playback flushes. `Interruptible` owns the
        provider side.

        A `continuous_input` turn only arms and measures: it reports through
        `on_settled` whether its own output agreed, and cuts nothing. See
        ADR-0456."""
        ...

    async def wait_for_interrupt(self) -> None:
        """Resolves on a local barge-in, or when the model signals that the
        user spoke over its speech."""
        ...

    def clear_interrupted(self) -> None:
        ...

    def drop_pending_audio(self) -> int:
        """Drop assistant audio not yet written; returns the chunk count.

        Burst-delivery providers (OpenAI/Grok) enqueue the whole response up
        front, so after a flush of the output alone the playback loop would
        resume the backlog over the user. Idempotent; must never raise."""
        ...

    def audio_chunks_pending(self) -> int:
        """Depth of the playout queue, the only progress signal of the idle
        watchdog while it is nonzero. See ADR-0254."""
        ...

    def audio_dropped_bytes(self) -> int:
        """Audio never queued because the playout queue was at its byte
        ceiling: a wedged consumer, not a barge-in. Non-zero means the reply
        was truncated at the tail."""
        ...


# ``WakeLoop.play_supervisor_cue`` in production: takes a cue slug.
CuePlayer = Callable[[str], Coroutine[Any, Any, object]]


@runtime_checkable
class LiveConnection(Protocol):
    """A long-lived voice connection, one instance per daemon.

    An adapter may keep a socket alive across turns, or open one only when a
    conversation is acquired, for a provider that bills connected silence.
    """

    async def start(
        self,
        registry: ToolRegistry,
        system_instruction: "str | Callable[[], str]",
    ) -> None:
        """Prepare for acquisition and start the background tasks.

        A failed first connect does not raise; a persistent connection returns
        paused, with its supervisor retrying (ADR-0238). A callable
        `system_instruction` is called on every (re)connect, so the current
        local time in it stays fresh."""
        ...

    async def stop(self) -> None:
        """Idempotent."""
        ...

    async def acquire_turn(self) -> LiveTurn:
        """May block briefly while a reconnect or context reset completes.
        Raises when no turn can open."""
        ...

    def is_paused(self) -> bool:
        """True while the connection cannot accept turns: the first connect is
        still dialling, a reconnect is in backoff, or the provider rejected us
        terminally."""
        ...

    def last_failure_detail(self) -> str | None:
        """Why the last connect failed, already redacted, or None while
        healthy."""
        ...

    def wake_cue(self) -> str:
        """The remedy this outage names, else the generic ``cant_connect``."""
        ...

    def request_reconnect_now(self) -> bool:
        """Ask a paused connection to stop waiting and retry now.

        Rate-gated, so repeated wakes cannot outpace the reconnect ramp.
        Returns whether a retry was actually asked for."""
        ...

    def set_failure_escalation_cb(self, cb: CuePlayer | None) -> None:
        """The daemon calls this once the ``WakeLoop`` exists."""
        ...

    def set_billable_activity_meter(self, meter: BillableActivityMeter) -> None:
        """Called before ``start()``, only for a provider billed by active
        time."""
        ...


def log_first_chunk(
    logger: logging.Logger,
    provider: str,
    *,
    turn_start_monotonic: float,
    end_input_monotonic: float,
) -> None:
    """Emit ``event=turn.first_chunk`` for a turn's first assistant audio.

    ``since_end_input_ms`` is the provider's own latency, omitted when this
    turn was never asked (0.0). ``since_turn_start_ms`` spans the user's whole
    utterance plus local endpointing, so it is not a provider number.
    """
    now = time.monotonic()
    fields: dict[str, Any] = {"provider": provider}
    if end_input_monotonic:
        fields["since_end_input_ms"] = int((now - end_input_monotonic) * 1000)
    fields["since_turn_start_ms"] = int((now - turn_start_monotonic) * 1000)
    log_event(logger, "turn.first_chunk", **fields)
