# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Assistant PCM conversion, pacing and drain accounting."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING

import numpy as np

from jasper.aec.dsp_numpy import StreamResampler
from jasper.voice.assistant_loudness import (
    AssistantLoudnessProfile,
    AssistantSourceMeter,
    DEFAULT_PROFILE_PATH as ASSISTANT_LOUDNESS_PROFILE_PATH,
    INPUT_RATE as ASSISTANT_INPUT_RATE,
    confidence_for_measurement,
    profile_for_outputd,
    update_profile_from_measurement,
)
from jasper.volume.assistant_volume import EffectiveVolumeContext
from jasper.platform.log_event import log_event
from jasper.fanin import tts_client
from jasper.fanin.tts_routing import FANIN_TTS_SOCKET

logger = logging.getLogger("jasper.tts_playout")

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable


_OUTPUTD_AUDIO_FRAME_BYTES = 8  # stereo S32_LE
_OUTPUTD_SAMPLE_RATE = 48_000

# Matches the i16-to-i32 shift in jasper_pcm::widen_i16_to_i32.
_SPINE_SCALE = 65_536
_I32_MIN = -(2 ** 31)
_I32_MAX = 2 ** 31 - 1
# The measurement pause runs synchronously so it cannot outlive the reply.
# 250 ms covers two IPC audio chunks and stays inside the daemon's aggregate
# pause budget.
_OUTPUTD_MEASUREMENT_CONTROL_SLICE_SEC = 0.25
# 125 ms of stereo S32_LE; below the daemon's 2 MiB allocation cap.
_OUTPUTD_MAX_AUDIO_CHUNK_BYTES = (
    _OUTPUTD_SAMPLE_RATE * _OUTPUTD_AUDIO_FRAME_BYTES // 8
)
# Pace sustained writes: the IPC owner drops whole audio commands that arrive
# while its queue is full (event=fanin.tts_command_dropped). It cannot block
# the socket reader, which would stall FLUSH (barge-in) behind queued audio.
# OpenAI Realtime delivers ~11 s of audio in ~4 s. The 1.2 s watermark leaves
# room for a 125 ms chunk and a concurrent listening chirp (~0.3 s) within the
# owner's 2 s queue budget.
_OUTPUTD_PACE_AHEAD_SEC = 1.2

# An alias, so tests can substitute a spy without patching asyncio.
_pace_sleep = asyncio.sleep


def _outputd_audio_chunks(data: bytes):
    """Split S32_LE stereo payloads below the daemon's protocol cap."""
    if not data:
        return []
    if len(data) % _OUTPUTD_AUDIO_FRAME_BYTES != 0:
        raise ValueError("TTS IPC audio payload must contain whole stereo frames")
    chunk_size = _OUTPUTD_MAX_AUDIO_CHUNK_BYTES
    chunk_size -= chunk_size % _OUTPUTD_AUDIO_FRAME_BYTES
    if chunk_size <= 0:
        raise AssertionError("TTS IPC chunk size must hold at least one frame")
    for i in range(0, len(data), chunk_size):
        yield data[i:i + chunk_size]


def _quantize_to_wire(arr):
    """Round i16 sample units onto the i32 spine, saturating without dither.

    Float64 represents both i32 rails exactly during rounding and clipping.
    Signal precision remains bounded by the resampler's float32 mantissa.
    """
    scaled = np.rint(arr.astype(np.float64) * _SPINE_SCALE)
    return np.clip(scaled, _I32_MIN, _I32_MAX).astype(np.int32)


class TtsPlayout:
    """Provider PCM enters as 24 kHz mono and leaves as 48 kHz stereo on the
    TTS IPC socket. The IPC owner decides the gain from segment loudness
    metadata and applies the final clamp at its mix boundary."""

    INPUT_RATE = ASSISTANT_INPUT_RATE
    OUTPUT_RATE = _OUTPUTD_SAMPLE_RATE

    def __init__(
        self,
        socket_path: str = FANIN_TTS_SOCKET,
        *,
        drain_tail_sec: float = 0.085,  # production wires from cfg.tts_drain_tail_sec
        provider: str = "",
        model: str = "",
        voice: str = "",
        profile_path: str = ASSISTANT_LOUDNESS_PROFILE_PATH,
    ) -> None:
        # Since the last take_paced_sec().
        self._paced_total_sec = 0.0
        self._stream: tts_client.TtsStream | None = None
        self._closed_stream_warned = False
        # None, not 0.0: CLOCK_MONOTONIC's reference is platform-defined, and
        # 0.0 is briefly a legitimate now() value on a freshly booted Pi.
        self._drain_tail_sec = float(drain_tail_sec)
        self._ring_end_monotonic: float | None = None
        # One per segment: the next segment is different audio.
        self._upsampler = StreamResampler(2, 1)
        self._emission_admission: "Callable[[], str | None] | None" = None
        self._emission_refusal_logged = False
        self._socket_path = socket_path
        self._provider = provider
        self._model = model
        self._voice = voice
        self._profile_path = profile_path
        self._assistant_meter: AssistantSourceMeter | None = None
        self._profile_cache_key: tuple[str, str, str, str] | None = None
        self._profile_cache: AssistantLoudnessProfile | None = None
        # Strong references, or asyncio may collect a task mid-flight.
        self._profile_save_tasks: set[asyncio.Task] = set()
        # One publisher owns reconnect: two callers that each reconnect after
        # the same poisoned adapter would leave one live, unreachable socket.
        self._reconnect_lock = asyncio.Lock()

    def set_emission_admission(
        self,
        admission: "Callable[[], str | None] | None",
    ) -> None:
        """Install the authority asked before every write; it returns a refusal
        code or None. Asked per write, not per episode, so a caller already
        mid-playout is refused too (issue #1913)."""
        self._emission_admission = admission

    async def write_segment(
        self,
        pcm: bytes,
        *,
        provider_item_id: str | None = None,
        segment_kind: str = "assistant",
        source_profile=None,
        pcm_wide: bool = False,
        on_first_write: Callable[[], Awaitable[None]] | None = None,
    ) -> bool:
        """Return whether PCM reached the transport. Observe the first accepted
        chunk even if a later chunk fails or the write is cancelled.
        """
        admission = self._emission_admission
        refusal = admission() if admission is not None else None
        if refusal is not None:
            # Once per refusal streak: a burst-delivery provider hands over a
            # whole response as many chunks.
            if not self._emission_refusal_logged:
                self._emission_refusal_logged = True
                log_event(
                    logger,
                    "tts_write.refused",
                    reason=refusal,
                    segment_kind=segment_kind,
                )
            return False
        self._emission_refusal_logged = False
        return await self._write_segment(
            pcm,
            provider_item_id=provider_item_id,
            segment_kind=segment_kind,
            source_profile=source_profile,
            pcm_wide=pcm_wide,
            on_first_write=on_first_write,
        )

    def expected_drain_at(self) -> float:
        """Monotonic deadline at which the tail of the last queued sample has
        cleared the OS audio stack. ``0.0`` when nothing is queued, which
        compares as "already drained"."""
        if self._ring_end_monotonic is None:
            return 0.0
        return self._ring_end_monotonic + self._drain_tail_sec

    async def wait_drained(self) -> None:
        remaining = self.expected_drain_at() - time.monotonic()
        if remaining > 0.0:
            await asyncio.sleep(remaining)

    def take_paced_sec(self) -> float:
        """Pacing-sleep seconds accumulated since the last call; resets."""
        v = self._paced_total_sec
        self._paced_total_sec = 0.0
        return v

    async def __aenter__(self) -> "TtsPlayout":
        self._stream = await self._connect_stream()
        return self

    async def _connect_stream(self) -> tts_client.TtsStream:
        stream = await tts_client.connect(self._socket_path)
        logger.info("fan-in TTS IPC connected: socket=%s", self._socket_path)
        return stream

    async def _current_stream(self) -> tts_client.TtsStream | None:
        stream = self._stream
        if stream is not None and stream.closed:
            async with self._reconnect_lock:
                # Another waiter may have published the replacement while we
                # queued for the lock.
                stream = self._stream
                if stream is None or not stream.closed:
                    return stream
                log_event(
                    logger,
                    "tts_fanin.reconnect",
                    reason="closed_socket",
                    socket=self._socket_path,
                    poison_reason=stream.poison_reason,
                )
                try:
                    stream = await self._connect_stream()
                except Exception as e:  # noqa: BLE001
                    log_event(
                        logger,
                        "tts_fanin.reconnect_failed",
                        reason="closed_socket",
                        socket=self._socket_path,
                        exc_type=type(e).__name__,
                        err=str(e),
                        level=logging.WARNING,
                    )
                    return None
                self._stream = stream
        return stream

    async def program_duck(self, on: bool) -> bool:
        """Fan-in owns the duck depth; this only asks for the state, through
        the reconnect path, so the first turn after a fan-in restart ducks.
        False when the ask did not go through: the caller owns its restore.
        """
        # A silent failure means music does not step back under the assistant,
        # so every path out of here says why.
        def failed(reason: str, **fields: str) -> bool:
            log_event(
                logger,
                "voice.duck_failed",
                level=logging.WARNING,
                fields={"on": str(bool(on)).lower(), "reason": reason, **fields},
            )
            return False

        stream = await self._current_stream()
        if stream is None:
            return failed("no_connection")
        try:
            await asyncio.to_thread(stream.program_duck, on)
        except OSError as e:
            return failed("send", detail=str(e))
        return True

    async def prepare_assistant_context(
        self,
        *,
        provider: str,
        model: str,
        voice: str,
        tts_envelope_lufs: float,
        canonical_volume_db: float | None = None,
        downstream_volume_db: float | None = None,
        context_tts_envelope_lufs: float | None = None,
        muted: bool | None = None,
        context_stamp_boot_ns: int | None = None,
    ) -> None:
        self._provider = provider
        self._model = model
        self._voice = voice
        # Read the profile fresh even under the same identity: a save during
        # the last turn may have rewritten it.
        self._profile_cache_key = None
        self._profile_cache = None
        prepare_kwargs = {
            "provider": provider,
            "model": model,
            "voice": voice,
            "tts_envelope_lufs": tts_envelope_lufs,
        }
        if (
            canonical_volume_db is not None
            and downstream_volume_db is not None
            and context_tts_envelope_lufs is not None
            and muted is not None
            and context_stamp_boot_ns is not None
        ):
            prepare_kwargs["volume_context"] = EffectiveVolumeContext(
                canonical_db=canonical_volume_db,
                downstream_db=downstream_volume_db,
                tts_envelope_lufs=context_tts_envelope_lufs,
                muted=muted,
                stamp_boot_ns=context_stamp_boot_ns,
            )
        await self._send_control("prepare_assistant", **prepare_kwargs)

    async def pause_content_meter(self) -> None:
        await self._send_control("pause_content_meter")

    async def refresh_connection(self) -> None:
        """Replace a stream whose fan-in end is gone. Fan-in restarts on every
        layout save, and the socket only learns of it on its next send. The
        measurement pause calls this when a window opens, because
        :meth:`pause_content_meter_for_measurement` never reconnects.

        It also retries a stream dropped earlier as ``peer_closed``. A stream
        poisoned for any other reason stays, so that pause fails closed on it."""
        stream = self._stream
        if stream is not None and (
            stream.drop_if_peer_closed()
            or (stream.closed and stream.poison_reason == "peer_closed")
        ):
            await self._current_stream()

    async def pause_content_meter_for_measurement(
        self,
        deadline_monotonic: float,
    ) -> None:
        """Meter pause that cannot outlive MEASURE_PAUSE. It does not
        reconnect: a missing or closed adapter fails the window closed."""

        stream = self._stream
        if stream is None or stream.closed:
            raise OSError("canonical TTS IPC adapter unavailable")
        control_deadline = min(
            deadline_monotonic,
            time.monotonic() + _OUTPUTD_MEASUREMENT_CONTROL_SLICE_SEC,
        )
        # Deliberately synchronous: the bounded adapter critical section may
        # hold the event loop for at most 250 ms, and no worker can emit PAUSE
        # after this coroutine reports failure and voice reopens admission.
        stream.pause_content_meter(deadline_monotonic=control_deadline)

    async def resume_content_meter(self) -> None:
        await self._send_control("resume_content_meter")

    async def _send_control(self, method: str, **kwargs) -> None:
        for attempt in range(2):
            stream = await self._current_stream()
            if stream is None:
                return
            try:
                await asyncio.to_thread(getattr(stream, method), **kwargs)
                return
            except OSError as e:
                if (
                    attempt == 0
                    and stream.closed
                    and not isinstance(e, TimeoutError)
                ):
                    log_event(
                        logger,
                        "tts_fanin.control_retry",
                        method=method,
                        reason="closed_socket",
                        exc_type=type(e).__name__,
                        err=str(e),
                    )
                    continue
                logger.warning(
                    "fan-in TTS IPC %s failed: %s", method, e
                )
                return

    async def write(self, pcm: bytes) -> None:
        await self.write_segment(pcm)

    async def _write_segment(
        self,
        pcm: bytes,
        *,
        provider_item_id: str | None = None,
        segment_kind: str = "assistant",
        source_profile=None,
        pcm_wide: bool = False,
        on_first_write: Callable[[], Awaitable[None]] | None = None,
    ) -> bool:
        """``pcm`` is 24 kHz mono: S16 from a provider, S32_LE from the
        generated earcons with ``pcm_wide=True``. Wide input is divided by 2^16
        into i16 sample units before the shared resampler and quantizer.
        """
        if not pcm:
            return False
        if self._stream is None:
            if not self._closed_stream_warned:
                logger.warning(
                    "TtsPlayout.write called on a closed stream - "
                    "%d bytes silently dropped. Did you forget "
                    "`async with tts:`? (Suppressing further such "
                    "warnings for this instance.)",
                    len(pcm),
                )
                self._closed_stream_warned = True
            return False
        # A peer restart mid-segment leaves no setup verb to hit EPIPE first,
        # so AUDIO32 would; drop the dead stream here so it reconnects.
        self._stream.drop_if_peer_closed()
        stream = await self._current_stream()
        if stream is None:
            return False

        if pcm_wide:
            # Exact in binary floating point: it changes the exponent only.
            arr = np.frombuffer(pcm, dtype=np.int32).astype(np.float32)
            arr = arr / np.float32(_SPINE_SCALE)
        else:
            arr = np.frombuffer(pcm, dtype=np.int16).astype(np.float32)
        if (
            segment_kind == "assistant"
            and self._provider
            and self._model
            and self._voice
        ):
            if self._assistant_meter is None:
                self._assistant_meter = AssistantSourceMeter()
            self._assistant_meter.observe_pcm_24k(pcm)
        arr = self._upsampler(arr).astype(np.float32, copy=False)
        mono = _quantize_to_wire(arr)
        stereo = np.repeat(mono, 2)

        chunk_duration_sec = len(mono) / _OUTPUTD_SAMPLE_RATE
        write_start = time.monotonic()
        for attempt in range(2):
            try:
                profile = self._profile_for_segment(
                    segment_kind, source_profile=source_profile,
                )
                await tts_client.run_io(
                    stream, "start_segment",
                    kind=segment_kind,
                    provider_item_id=provider_item_id,
                    profile=profile,
                )
                break
            except OSError as e:
                if (
                    attempt == 0
                    and stream.closed
                    and not isinstance(e, TimeoutError)
                ):
                    log_event(
                        logger,
                        "tts_fanin.segment_setup_retry",
                        reason="closed_socket",
                        exc_type=type(e).__name__,
                        err=str(e),
                    )
                    stream = await self._current_stream()
                    if stream is None:
                        return False
                    continue
                raise
        paced_sec = 0.0
        oversleep_sec = 0.0
        accepted = False

        async def commit_chunk() -> None:
            nonlocal accepted
            sent_at = time.monotonic()
            committed_end = max(self._ring_end_monotonic or sent_at, sent_at)
            self._ring_end_monotonic = committed_end + len(chunk) / (
                _OUTPUTD_SAMPLE_RATE * _OUTPUTD_AUDIO_FRAME_BYTES
            )
            if not accepted:
                accepted = True
                if on_first_write is not None:
                    try:
                        await on_first_write()
                    except Exception as e:  # noqa: BLE001
                        logger.warning("TTS acceptance observer failed: %s", e)

        for chunk in _outputd_audio_chunks(stereo.tobytes()):
            now = time.monotonic()
            pace_excess = (self._ring_end_monotonic or now) - now - _OUTPUTD_PACE_AHEAD_SEC
            if pace_excess > 0:
                slept_at = time.monotonic()
                await _pace_sleep(pace_excess)
                # What the loop actually gave back beyond what was asked for:
                # the observable form of event-loop lag on this path (#5091).
                oversleep_sec += max(
                    0.0, time.monotonic() - slept_at - pace_excess,
                )
                paced_sec += pace_excess
                self._paced_total_sec += pace_excess
            try:
                await tts_client.run_io(stream, "write", chunk, on_accepted=commit_chunk)
            except OSError:
                if stream.closed:
                    log_event(
                        logger,
                        "tts_fanin.audio_write_failed",
                        reason="closed_socket",
                        level=logging.WARNING,
                    )
                raise
        queued_at = time.monotonic()
        # Without the deliberate pacing sleeps, so the warning keeps meaning
        # "the IPC itself is slow".
        write_ms = (queued_at - write_start) * 1000 - paced_sec * 1000
        chunk_ms = chunk_duration_sec * 1000
        if write_ms > chunk_ms + 100:
            # A LOCAL timer: setup, scheduling, locks, socket writes and
            # callbacks. Pair it with `provider.output_deficit` to tell a
            # network gap from a local delivery stall (#5091).
            log_event(
                logger,
                "tts_fanin.write_slow",
                write_ms=int(write_ms),
                chunk_ms=int(chunk_ms),
                paced_ms=int(paced_sec * 1000),
                oversleep_ms=int(oversleep_sec * 1000),
                frames=len(mono),
                rate=_OUTPUTD_SAMPLE_RATE,
                level=logging.WARNING,
            )
        return accepted

    def _profile_for_segment(self, segment_kind: str, *, source_profile=None):
        if source_profile is not None:
            return source_profile
        if (
            segment_kind == "chirp"
            or not (self._provider and self._model and self._voice)
        ):
            return None
        key = (self._provider, self._model, self._voice, self._profile_path)
        if self._profile_cache_key != key:
            self._profile_cache_key = key
            self._profile_cache = profile_for_outputd(
                self._provider,
                self._model,
                self._voice,
                path=self._profile_path,
            )
        return self._profile_cache

    async def end_segment(self) -> None:
        self._upsampler = StreamResampler(2, 1)
        stream = self._stream
        if stream is not None and not stream.closed:
            try:
                await tts_client.run_io(stream, "end_segment")
            except OSError as e:
                logger.warning("fan-in TTS IPC segment end failed: %s", e)
        self._schedule_assistant_source_profile_save()

    def _pop_assistant_meter(self) -> AssistantSourceMeter | None:
        meter = self._assistant_meter
        self._assistant_meter = None
        return meter

    def _schedule_assistant_source_profile_save(self) -> None:
        """Run the profile save off the chirp's critical path. The meter is
        popped now, so a segment that starts first cannot take it."""
        meter = self._pop_assistant_meter()
        task = asyncio.create_task(self._save_assistant_source_profile(meter))
        self._profile_save_tasks.add(task)
        task.add_done_callback(self._profile_save_tasks.discard)

    async def _save_assistant_source_profile(
        self, meter: AssistantSourceMeter | None
    ) -> None:
        if meter is None or not (self._provider and self._model and self._voice):
            return
        measurement = await asyncio.to_thread(meter.finish)
        if measurement is None:
            return
        confidence = confidence_for_measurement(measurement)
        try:
            await asyncio.to_thread(
                update_profile_from_measurement,
                self._provider,
                self._model,
                self._voice,
                measurement,
                path=self._profile_path,
                method="passive_live",
                confidence=confidence,
            )
        except Exception as e:  # noqa: BLE001
            logger.warning("assistant loudness profile save failed: %s", e)
        # Does not touch _profile_cache: the gain stays pinned to the profile
        # that `prepare_assistant_context` loaded at turn start, or the reply
        # audibly slides mid-turn as each segment's save rewrites the source.

    async def flush(self) -> dict | None:
        self._upsampler = StreamResampler(2, 1)
        stream = await self._current_stream()
        if stream is None:
            await self._save_assistant_source_profile(self._pop_assistant_meter())
            return None
        ack: dict | None = None
        try:
            ack = await tts_client.run_io(stream, "flush_sync")
        except Exception as e:  # noqa: BLE001
            logger.warning("fan-in TTS IPC flush failed: %s", e)
        if ack is not None and tts_client.confirmed_tts_flush(ack):
            self._ring_end_monotonic = None
            log_event(
                logger,
                "tts_flush.ack",
                transport="fanin",
                ok=ack.get("ok"),
                segments=ack.get("segments"),
                flushed_frames=ack.get("flushed_frames"),
                max_audio_played_ms=ack.get("max_audio_played_ms"),
            )
        else:
            ack = None
        self._schedule_assistant_source_profile_save()
        return ack

    async def __aexit__(self, *exc) -> None:
        if self._stream is not None:
            stream = self._stream
            self._stream = None
            await asyncio.to_thread(stream.close)
