# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import asyncio
import logging
import time
from contextlib import aclosing
from dataclasses import dataclass
from typing import AsyncGenerator, Awaitable, Callable

from jasper.voice.tts_playout import TtsPlayout
from jasper.fanin.tts_client import confirmed_tts_flush
from jasper.platform.log_event import log_event
from .conversation import WATCHDOG_POLL_SEC
from .session import AudioOutChunk, Interruptible, LiveTurn

logger = logging.getLogger(__name__)

#: End reason of a turn that the pre-response cap below released.
PRE_RESPONSE_CAPPED_REASON = "pre_response_capped"


@dataclass
class PlaybackReport:
    accepted_audio: bool = False
    last_accepted_at: float = 0.0
    audible_drain_at: float = 0.0
    write_started_at: float = 0.0
    stop_reason: str | None = None


async def _turn_audio_chunks(turn: LiveTurn) -> AsyncGenerator[AudioOutChunk, None]:
    audio = turn.audio_out_chunks()
    try:
        async for chunk in audio:
            yield chunk
    finally:
        close = getattr(audio, "aclose", None)
        if callable(close):
            await close()


async def _flush_for_interrupt(turn: LiveTurn, tts: TtsPlayout) -> bool:
    ack = None
    try:
        ack = await tts.flush()
    except Exception as e:  # noqa: BLE001
        logger.warning("TTS interrupt flush failed: %s", e)
    confirmed = confirmed_tts_flush(ack)
    if confirmed:
        log_event(logger, "tts_flush.playout_ack", local_stop="confirmed")
    else:
        log_event(
            logger, "barge.flush_failed", local_stop="unconfirmed", level=logging.WARNING,
        )
    turn.clear_interrupted()
    dropped = turn.drop_pending_audio()
    if dropped:
        log_event(logger, "barge.dropped_pending_audio", chunks=dropped)
    if not isinstance(turn, Interruptible):
        # `Interruptible`, not `continuous_input`: they are exclusive per
        # catalog provider (tests/voice/test_voice_barge_in_contract.py). See ADR-0294.
        return confirmed
    await turn.cancel_response("barge_in")
    if confirmed and ack is not None:
        # Fan-in counts mix commits; outputd estimates drain. Neither proves
        # acoustic playback. Completed segments can be absent from this ledger.
        frames_by_item: dict[str, int] = {}
        for event in ack["events"]:
            item = event["provider_item_id"]
            if event["kind"] == "assistant" and item:
                frames_by_item[item] = frames_by_item.get(item, 0) + event["drained_frames"]
        for item, frames in frames_by_item.items():
            await turn.truncate_assistant_audio(
                item, frames * 1000 // TtsPlayout.OUTPUT_RATE,
            )
        log_event(
            logger,
            "barge.playback_boundary",
            items=len(frames_by_item),
            segments=ack.get("segments"),
        )
    return confirmed


async def play_responses(
    turn: LiveTurn,
    tts: TtsPlayout,
    *,
    barge_in_enabled: bool = False,
    continuous: bool = False,
    report: PlaybackReport | None = None,
    admission_refusal: Callable[[], str | None] | None = None,
    on_response_started: Callable[[], Awaitable[None]] | None = None,
    on_first_write: Callable[[], Awaitable[None]] | None = None,
) -> None:
    """Race provider gaps, output writes and the enabled drain tail against
    interruption. An interrupted response never resumes its audio iterator.
    """
    report = report if report is not None else PlaybackReport()

    async def first_write() -> None:
        report.last_accepted_at = time.monotonic()
        report.audible_drain_at = max(report.last_accepted_at, tts.expected_drain_at())
        if not report.accepted_audio:
            report.accepted_audio = True
            if on_first_write is not None:
                await on_first_write()

    async def play() -> None:
        response_started = False
        async with aclosing(_turn_audio_chunks(turn)) as chunks:
            async for chunk in chunks:
                if not chunk.pcm:
                    continue
                report.write_started_at = time.monotonic()
                try:
                    if not response_started and chunk.audible:
                        response_started = True
                        if on_response_started is not None:
                            try:
                                await on_response_started()
                            except Exception as e:  # noqa: BLE001
                                logger.warning("turn response observer failed: %s", e)
                    if interrupt.done():
                        return
                    accepted = await tts.write_segment(
                        chunk.pcm,
                        provider_item_id=chunk.provider_item_id,
                        segment_kind=chunk.kind,
                        on_first_write=first_write if chunk.audible else None,
                    )
                    if accepted and chunk.audible:
                        report.audible_drain_at = max(report.last_accepted_at, tts.expected_drain_at())
                finally:
                    report.write_started_at = 0.0
                if not accepted:
                    report.stop_reason = admission_refusal() if admission_refusal else None
                    if report.stop_reason is None:
                        raise OSError("assistant output refused nonempty audio")
                    return
        await tts.end_segment()
        if barge_in_enabled:
            await tts.wait_drained()

    if continuous:
        while True:
            await play_responses(
                turn, tts, barge_in_enabled=barge_in_enabled, report=report,
                admission_refusal=admission_refusal, on_response_started=on_response_started,
                on_first_write=on_first_write,
            )
            if report.stop_reason != "barge_in":
                return
            report.stop_reason = None
            if turn.turn_lost():
                return

    interrupt = asyncio.create_task(turn.wait_for_interrupt())
    playback = asyncio.create_task(play())
    try:
        done, _ = await asyncio.wait(
            {playback, interrupt}, return_when=asyncio.FIRST_COMPLETED,
        )
        if interrupt not in done:
            await playback
    finally:
        playback.cancel()
        await asyncio.gather(playback, return_exceptions=True)
        try:
            if interrupt.done() and not interrupt.cancelled():
                await interrupt
                report.stop_reason = "barge_in"
                if await _flush_for_interrupt(turn, tts):
                    report.audible_drain_at = min(report.audible_drain_at, time.monotonic())
        finally:
            interrupt.cancel()
            await asyncio.gather(interrupt, return_exceptions=True)
        if not playback.cancelled():
            playback.result()
    if not barge_in_enabled and report.stop_reason != "barge_in":
        await tts.wait_drained()



async def idle_watchdog(
    turn: LiveTurn,
    tts: TtsPlayout,
    timeout: float,
    response_stall_timeout: float,
) -> str | None:
    """Close the turn on the server's own signals, with a timer as fallback.
    Returns the end reason when this watchdog chose the ending, else None.

      * `turn.server_turn_complete()`: a clean close, held open while playout
        is still moving.
      * No chunk received yet: wait the full `timeout` for any PROGRESS. The
        activity anchor advances on content and tool events, so this measures
        a stalled turn, not a slow generation (a Live API can take 3-5 s to
        first audio, sometimes longer). Capped at `response_stall_timeout`
        from `end_input()`, so a server that works without ever producing
        audio still releases the duck.
      * Chunks but no turn_complete: gaps > 1.5 s are normal speech pauses, so
        only `response_stall_timeout` without a new chunk ends the turn.
    """
    playout_pending: int | None = None
    progressed_at = time.monotonic()
    while True:
        await asyncio.sleep(WATCHDOG_POLL_SEC)
        if turn.turn_lost():
            logger.warning("idle watchdog: connection lost mid-turn, ending turn")
            return None
        now = time.monotonic()
        idle_for = now - turn.last_activity_at()
        if turn.server_turn_complete():
            # Defer while the inter-task buffer is still MOVING, never on
            # depth alone. This turn's own pending count falls exactly when
            # the consumer dequeues; `expected_drain_at` is shared state that a
            # cue or a flush can advance, which would mask a wedged consumer.
            # See ADR-0254.
            pending = turn.audio_chunks_pending()
            if pending != playout_pending:
                playout_pending = pending
                progressed_at = now
            if pending > 0:
                stalled_for = now - progressed_at
                if stalled_for <= response_stall_timeout:
                    continue
                log_event(
                    logger,
                    "turn.playout_stalled",
                    pending=pending,
                    stalled_s=round(stalled_for, 2),
                    level=logging.WARNING,
                )
                return None
            if tts.expected_drain_at() > now:
                continue
            return None
        any_chunk_received = turn.last_chunk_at() > 0
        if not any_chunk_received and idle_for > timeout:
            logger.info(
                "idle timeout (pre-response phase, %.1fs); no chunks, ending turn",
                float(timeout),
            )
            return None
        if (
            not any_chunk_received
            and (end_input_at := turn.end_input_at()) > 0
            and now - end_input_at > response_stall_timeout
        ):
            # The activity anchor advances on tool calls and transcript deltas,
            # so a model that works without ever producing audio (issue #4534)
            # would hold the duck open. Measured from end-of-input, so the
            # user's own utterance cannot consume the model's budget.
            # Removal condition: drop this branch when /state shows zero
            # voice.turns_pre_response_capped over 30 days.
            log_event(
                logger,
                "turn.pre_response_capped",
                waited_s=round(now - end_input_at, 2),
                silent_s=round(idle_for, 2),
                level=logging.WARNING,
            )
            return PRE_RESPONSE_CAPPED_REASON
        if any_chunk_received:
            stalled_for = now - turn.last_chunk_at()
            if stalled_for > response_stall_timeout:
                logger.warning(
                    "idle timeout (response stalled, %.1fs since last chunk); "
                    "no turn_complete, ending turn",
                    stalled_for,
                )
                return None
