# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Bounded clean-mic relay for the UAC2 Pi-to-host direction."""

from __future__ import annotations

import argparse
from collections import deque
import contextlib
from dataclasses import dataclass
import json
import logging
from pathlib import Path
import re
import signal
import socket
import struct
import threading
import time
from types import ModuleType
from typing import Any, Callable

from jasper.platform.atomic_io import atomic_write_text
from jasper.platform.log_event import log_event
from jasper.platform.percentiles import nearest_rank_percentile
from jasper.usbsink.usb_mic import (
    RELAY_STATUS_PATH,
    USB_HOST_MIC_UDP_PORT,
    USB_MIC_HEADER_BYTES,
    USB_MIC_HEADER_STRUCT,
    USB_MIC_PACKET_MAGIC,
    USB_MIC_PACKET_VERSION,
    relay_audio_issue,
)
from jasper.platform.logging_setup import configure_logging

logger = logging.getLogger("jasper.usb_mic")

SOURCE_RATE = 16_000
CHANNELS = 1
SAMPLE_BYTES = 2
PERIOD_FRAMES = 320
PERIOD_BYTES = PERIOD_FRAMES * SAMPLE_BYTES
# The bridge's USB-mic leg emits one native AEC frame (20 ms) per packet.
PACKET_BYTES = USB_MIC_HEADER_BYTES + PERIOD_BYTES
QUEUE_PERIODS = 2
SOURCE_AGE_WINDOW_PERIODS = 512
# Local UDP can only queue hundreds of these 656-byte packets, so a larger jump is a sender
# discontinuity, not a loss.
MAX_PLAUSIBLE_SEQUENCE_GAP = 4096
UAC2_DEVICE = "plughw:CARD=UAC2Gadget,DEV=0"
# The verified gadget PCM requires exact 10 ms writes, so every 20 ms QueuedFrame becomes two
# writer periods.
ALSA_PERIOD_FRAMES = 160
ALSA_PERIOD_BYTES = ALSA_PERIOD_FRAMES * CHANNELS * SAMPLE_BYTES
ALSA_PERIODS = 4
ALSA_BUFFER_FRAMES = ALSA_PERIOD_FRAMES * ALSA_PERIODS
ALSA_PERIOD_MS = 10.0
GADGET_RATE = 48_000
GADGET_BUFFER_MS = 40.0
# 20-40 ms is the lowest hardware-reliable band observed on the Pi: 10-30 ms produced an
# ordinary-load xrun after 15 minutes. Measured p95 stays well below 80 ms.
WRITER_TARGET_MS = 30.0
WRITER_LOW_MS = 20.0
WRITER_HIGH_MS = 40.0
WRITER_POLL_SECONDS = 0.005
SOURCE_PERIOD_WAIT_SECONDS = 0.005
IDLE_SANITIZE_SECONDS = 0.2
INVALID_FILL_GRACE_SECONDS = 2.0
MAX_XRUNS_PER_WINDOW = 5
XRUN_WINDOW_SECONDS = 10.0
AUDIO_PROGRESS_FRESH_SECONDS = 2.0
DROP_STREAK_WARN_INTERVALS = 2
HOST_PCM_STATUS_PATH = Path("/proc/asound/UAC2Gadget/pcm0p/sub0/status")


class RelayError(RuntimeError):
    """An expected relay failure that systemd should restart."""


@dataclass(frozen=True)
class QueuedFrame:
    """One native AEC frame plus bridge-emit metadata."""

    t_bridge_emit_ns: int
    seq: int
    pcm: bytes


@dataclass(frozen=True)
class WriterPeriod:
    """One exact pyalsaaudio period derived from a 20 ms bridge frame."""

    t_bridge_emit_ns: int
    pcm: bytes
    record_source_age: bool


def _packets_lost(last_seq: int | None, seq: int) -> tuple[int, int]:
    """(packets lost before ``seq``, the new baseline)."""
    # TimestampedLegEmitter always restarts at zero, which the modular half-range math can
    # mistake for billions of losses.
    if last_seq is None or seq == 0:
        return 0, seq
    delta = (seq - last_seq) & 0xFFFFFFFF
    if delta == 0 or delta >= 0x80000000:
        # A repeat or a late packet: moving the baseline backward would make the next
        # in-order one look lost.
        return 0, last_seq
    return (delta - 1 if delta - 1 <= MAX_PLAUSIBLE_SEQUENCE_GAP else 0), seq


class LatestAudioQueue:
    """Two-period drop-oldest queue: bounded memory and stale latency."""

    def __init__(self, max_periods: int = QUEUE_PERIODS) -> None:
        self._items: deque[QueuedFrame] = deque()
        self._max_periods = max_periods
        self._condition = threading.Condition()
        self._closed = False
        self.dropped = 0

    def put(self, frame: QueuedFrame) -> None:
        with self._condition:
            while len(self._items) >= self._max_periods:
                self._items.popleft()
                self.dropped += 1
            self._items.append(frame)
            self._condition.notify()

    def get(self, timeout: float) -> QueuedFrame | None:
        with self._condition:
            if not self._items and not self._closed:
                self._condition.wait(timeout)
            if self._items:
                return self._items.popleft()
            return None

    def take_latest(self) -> QueuedFrame | None:
        """Return only the freshest frame and count older queued history."""

        with self._condition:
            if not self._items:
                return None
            latest = self._items.pop()
            self.dropped += len(self._items)
            self._items.clear()
            return latest

    def discard_all(self) -> int:
        with self._condition:
            discarded = len(self._items)
            self._items.clear()
            self.dropped += discarded
            return discarded

    @property
    def closed(self) -> bool:
        with self._condition:
            return self._closed

    def close(self) -> None:
        with self._condition:
            self._closed = True
            self._items.clear()
            self._condition.notify_all()


def _load_alsaaudio() -> ModuleType:
    """Lazy, because alsaaudio is Linux-only."""
    import alsaaudio  # type: ignore[import-not-found]

    return alsaaudio


def _split_writer_periods(frame: QueuedFrame) -> tuple[WriterPeriod, WriterPeriod]:
    """Split one bridge frame into the exact 10 ms writes ALSA negotiated."""

    if len(frame.pcm) != PERIOD_BYTES:
        raise RelayError(
            f"invalid queued frame bytes={len(frame.pcm)} expected={PERIOD_BYTES}"
        )
    first = frame.pcm[:ALSA_PERIOD_BYTES]
    second = frame.pcm[ALSA_PERIOD_BYTES:]
    return (
        WriterPeriod(frame.t_bridge_emit_ns, first, False),
        WriterPeriod(frame.t_bridge_emit_ns, second, True),
    )


class AlsaGadgetSink:
    """Keep the gadget ring fresh and near a measured occupancy target.

    The host can leave the UAC2 playback PCM ``RUNNING`` without advancing its clock, so
    frozen room audio must be replaced with silence while idle, before a later host capture
    can consume it. A resume resets the PCM again, primes one full start-threshold buffer,
    then lets fill settle to the 30 ms target.
    """

    def __init__(
        self,
        *,
        alsaaudio_module: ModuleType | None = None,
        status_reader: Callable[[], HostPcmSnapshot] | None = None,
        start_thread: bool = True,
    ) -> None:
        self.queue = LatestAudioQueue()
        self.last_progress_monotonic = 0.0
        self.error = ""
        self._progress_lock = threading.Lock()
        self._source_ages_ms: deque[float] = deque(maxlen=SOURCE_AGE_WINDOW_PERIODS)
        self._alsa = alsaaudio_module or _load_alsaaudio()
        alsa_error = getattr(self._alsa, "ALSAAudioError", None)
        self._alsa_error_types: tuple[type[BaseException], ...] = (
            (OSError, alsa_error)
            if isinstance(alsa_error, type) and issubclass(alsa_error, BaseException)
            else (OSError,)
        )
        self._status_reader = status_reader or _read_host_pcm_status
        self._pcm: Any | None = None
        self._pcm_buffer_ms = GADGET_BUFFER_MS
        self._geometry_logged = False
        self._stop = threading.Event()
        self._pending: deque[WriterPeriod] = deque()
        self._last_hw_ptr: int | None = None
        self._frozen_since_monotonic = time.monotonic()
        self._idle_sanitized = False
        self._settling = True
        self._invalid_fill_since_monotonic = 0.0
        self.splices = 0
        self.xruns = 0
        self._writer_resets = 0
        self._idle_sanitizations = 0
        self._xrun_times: deque[float] = deque()
        self._last_splice_log_monotonic = 0.0
        self._last_xrun_log_monotonic = 0.0
        self._reset_pcm(reason="startup", freshest=None)
        self._thread: threading.Thread | None = None
        if start_thread:
            self._thread = threading.Thread(
                target=self._write_loop,
                name="usbmic-alsa-writer",
                daemon=True,
            )
            self._thread.start()

    def _open_pcm(self) -> None:
        pcm: Any | None = None
        try:
            pcm = self._alsa.PCM(
                type=self._alsa.PCM_PLAYBACK,
                mode=self._alsa.PCM_NONBLOCK,
                device=UAC2_DEVICE,
                rate=SOURCE_RATE,
                channels=CHANNELS,
                format=self._alsa.PCM_FORMAT_S16_LE,
                periodsize=ALSA_PERIOD_FRAMES,
                periods=ALSA_PERIODS,
            )
            info = pcm.info()
            realized = {
                "rate": int(info.get("rate", 0)),
                "channels": int(info.get("channels", 0)),
                "period_size": int(info.get("period_size", 0)),
                "buffer_size": int(info.get("buffer_size", 0)),
            }
            expected = {
                "rate": SOURCE_RATE,
                "channels": CHANNELS,
                "period_size": ALSA_PERIOD_FRAMES,
                "buffer_size": ALSA_BUFFER_FRAMES,
            }
            if realized != expected:
                raise RelayError(
                    f"unexpected ALSA geometry realized={realized} expected={expected}"
                )
            self._pcm_buffer_ms = realized["buffer_size"] / SOURCE_RATE * 1000.0
            self._pcm = pcm
            if not self._geometry_logged:
                log_event(
                    logger,
                    "usb_mic.writer_opened",
                    device=UAC2_DEVICE,
                    rate=realized["rate"],
                    channels=realized["channels"],
                    period_frames=realized["period_size"],
                    buffer_frames=realized["buffer_size"],
                    target_ms=WRITER_TARGET_MS,
                )
                self._geometry_logged = True
        except self._alsa_error_types + (RelayError, TypeError, ValueError) as exc:
            if pcm is not None:
                with contextlib.suppress(*self._alsa_error_types):
                    pcm.close()
            if isinstance(exc, RelayError):
                raise
            raise RelayError(
                f"ALSA PCM open failed: {type(exc).__name__}: {exc}"
            ) from exc

    def _close_pcm(self) -> None:
        pcm, self._pcm = self._pcm, None
        if pcm is None:
            return
        for release in (pcm.drop, pcm.close):
            with contextlib.suppress(*self._alsa_error_types):
                release()

    @staticmethod
    def _silence_period() -> WriterPeriod:
        return WriterPeriod(0, bytes(ALSA_PERIOD_BYTES), False)

    def _write_exact(self, period: WriterPeriod) -> bool:
        """Write one whole period; return false only for nonblocking EAGAIN."""

        if self._pcm is None:
            raise RelayError("ALSA PCM is not open")
        if len(period.pcm) != ALSA_PERIOD_BYTES:
            raise RelayError(
                f"invalid ALSA period bytes={len(period.pcm)} "
                f"expected={ALSA_PERIOD_BYTES}"
            )
        try:
            written = int(self._pcm.write(period.pcm))
        except self._alsa_error_types as exc:
            raise RelayError(f"ALSA write failed: {type(exc).__name__}: {exc}") from exc
        if written == 0:
            return False
        if written != ALSA_PERIOD_FRAMES:
            raise RelayError(
                f"ALSA period write returned frames={written} "
                f"expected={ALSA_PERIOD_FRAMES}"
            )
        now_monotonic = time.monotonic()
        with self._progress_lock:
            if period.record_source_age:
                source_age_ms = max(
                    0.0,
                    (
                        time.clock_gettime_ns(time.CLOCK_MONOTONIC)
                        - period.t_bridge_emit_ns
                    )
                    / 1_000_000.0,
                )
                self._source_ages_ms.append(source_age_ms)
            self.last_progress_monotonic = now_monotonic
        return True

    def _prime_pcm(self, freshest: QueuedFrame | None) -> None:
        periods: list[WriterPeriod] = [
            self._silence_period(),
            self._silence_period(),
        ]
        if freshest is None:
            periods.extend((self._silence_period(), self._silence_period()))
        else:
            periods.extend(_split_writer_periods(freshest))
        for period in periods:
            if not self._write_exact(period):
                raise RelayError("ALSA PCM filled before its four-period preload")
        self._settling = True

    def _reset_pcm(
        self,
        *,
        reason: str,
        freshest: QueuedFrame | None,
    ) -> None:
        self._close_pcm()
        self._open_pcm()
        self._prime_pcm(freshest)
        self._last_hw_ptr = None
        self._frozen_since_monotonic = time.monotonic()
        if reason == "resume":
            self._writer_resets += 1
            log_event(
                logger,
                "usb_mic.writer_reset",
                reason=reason,
                resets=self._writer_resets,
                primed_audio=int(freshest is not None),
            )
        elif reason == "idle_sanitize":
            self._idle_sanitizations += 1
            log_event(
                logger,
                "usb_mic.writer_idle_sanitize",
                sanitizations=self._idle_sanitizations,
            )

    def _discard_pending(self) -> int:
        discarded = len(self._pending)
        self._pending.clear()
        return discarded

    def _replace_pending_with_freshest(self) -> bool:
        """Replace held audio only when something newer has actually arrived."""

        dropped_before = self.queue.dropped
        freshest = self.queue.take_latest()
        if freshest is None:
            return False
        queue_frames_discarded = max(0, self.queue.dropped - dropped_before)
        pending_discarded = self._discard_pending()
        self._pending.extend(_split_writer_periods(freshest))
        return bool(pending_discarded or queue_frames_discarded)

    def _record_splice(self, *, direction: str, fill_ms: float) -> None:
        self.splices += 1
        now = time.monotonic()
        if (
            self._last_splice_log_monotonic == 0.0
            or now - self._last_splice_log_monotonic >= 60.0
        ):
            log_event(
                logger,
                "usb_mic.writer_splice",
                direction=direction,
                fill_ms=round(fill_ms, 1),
                splices=self.splices,
                level=logging.WARNING,
            )
            self._last_splice_log_monotonic = now

    def _recover_xrun(self, *, detail: str, now_monotonic: float) -> None:
        self.xruns += 1
        self._xrun_times.append(now_monotonic)
        while (
            self._xrun_times
            and now_monotonic - self._xrun_times[0] > XRUN_WINDOW_SECONDS
        ):
            self._xrun_times.popleft()
        if len(self._xrun_times) > MAX_XRUNS_PER_WINDOW:
            raise RelayError(
                f"repeated ALSA writer xruns count={len(self._xrun_times)} "
                f"window_s={XRUN_WINDOW_SECONDS}: {detail}"
            )
        if (
            self._last_xrun_log_monotonic == 0.0
            or now_monotonic - self._last_xrun_log_monotonic >= 60.0
        ):
            log_event(
                logger,
                "usb_mic.writer_xrun",
                detail=detail,
                xruns=self.xruns,
                level=logging.WARNING,
            )
            self._last_xrun_log_monotonic = now_monotonic
        self._discard_pending()
        freshest = self.queue.take_latest()
        self._reset_pcm(reason="xrun", freshest=freshest)

    @staticmethod
    def _fill_from_snapshot(snapshot: HostPcmSnapshot) -> float | None:
        if snapshot.appl_ptr is None or snapshot.hw_ptr is None:
            return None
        fill_frames = snapshot.appl_ptr - snapshot.hw_ptr
        max_frames = int(GADGET_RATE * GADGET_BUFFER_MS / 1000.0)
        if fill_frames < 0 or fill_frames > max_frames:
            return None
        return fill_frames / GADGET_RATE * 1000.0

    def _load_pending_frame(self, *, timeout: float = 0.0) -> None:
        if self._pending:
            return
        frame = self.queue.get(timeout=timeout)
        if frame is not None:
            self._pending.extend(_split_writer_periods(frame))

    def _pcm_is_xrun(self) -> bool:
        if self._pcm is None:
            return False
        xrun_state = getattr(self._alsa, "PCM_STATE_XRUN", None)
        if xrun_state is None:
            return False
        try:
            return self._pcm.state() == xrun_state
        except self._alsa_error_types as exc:
            raise RelayError(f"ALSA state query failed: {exc}") from exc

    def _writer_step(self, *, now_monotonic: float) -> None:
        snapshot = self._status_reader()
        previous_hw_ptr = self._last_hw_ptr
        current_hw_ptr = snapshot.hw_ptr
        advanced = bool(
            snapshot.running
            and current_hw_ptr is not None
            and previous_hw_ptr is not None
            and current_hw_ptr > previous_hw_ptr
        )
        frozen_for = max(
            0.0,
            now_monotonic - self._frozen_since_monotonic,
        )
        self._last_hw_ptr = current_hw_ptr
        fill_ms = self._fill_from_snapshot(snapshot)

        if fill_ms is None:
            if self._invalid_fill_since_monotonic <= 0.0:
                self._invalid_fill_since_monotonic = now_monotonic
            elif (
                now_monotonic - self._invalid_fill_since_monotonic
                >= INVALID_FILL_GRACE_SECONDS
            ):
                raise RelayError(
                    "gadget occupancy unavailable or outside negotiated buffer "
                    f"for {INVALID_FILL_GRACE_SECONDS:.1f}s"
                )
        else:
            self._invalid_fill_since_monotonic = 0.0

        if self._pcm_is_xrun():
            self._recover_xrun(
                detail="PCM state is XRUN",
                now_monotonic=now_monotonic,
            )
            return

        if not advanced:
            if frozen_for >= IDLE_SANITIZE_SECONDS and not self._idle_sanitized:
                self._discard_pending()
                self.queue.discard_all()
                self.reset_source_age_window()
                self._reset_pcm(reason="idle_sanitize", freshest=None)
                self._idle_sanitized = True
            return

        if self._idle_sanitized and frozen_for >= IDLE_SANITIZE_SECONDS:
            self._discard_pending()
            freshest = self.queue.take_latest()
            self.reset_source_age_window()
            self._reset_pcm(reason="resume", freshest=freshest)
            self._idle_sanitized = False
            return

        self._frozen_since_monotonic = now_monotonic
        self._idle_sanitized = False
        if fill_ms is None:
            return
        if self._settling:
            if fill_ms > WRITER_TARGET_MS:
                return
            self._settling = False

        if fill_ms >= WRITER_HIGH_MS:
            if self._replace_pending_with_freshest():
                self._record_splice(direction="drop", fill_ms=fill_ms)
            return

        self._load_pending_frame()
        # Polled twice per ALSA period, with two writes allowed at the low watermark, so it
        # catches up after ordinary scheduler jitter; a one-write-per-10-ms timer can only
        # fall behind.
        writes_allowed = 2 if fill_ms <= WRITER_LOW_MS else 1
        current_fill_ms = fill_ms
        insert_splice_recorded = False
        for _index in range(writes_allowed):
            if current_fill_ms + ALSA_PERIOD_MS > WRITER_HIGH_MS:
                return
            self._load_pending_frame(
                timeout=(
                    SOURCE_PERIOD_WAIT_SECONDS
                    if not self._pending and current_fill_ms <= WRITER_LOW_MS
                    else 0.0
                )
            )
            if not self._pending and writes_allowed == 1:
                return
            period = self._pending[0] if self._pending else self._silence_period()
            inserting_silence = not self._pending
            try:
                if not self._write_exact(period):
                    if self._pending:
                        self._pending.popleft()
                        self._record_splice(
                            direction="drop",
                            fill_ms=current_fill_ms,
                        )
                    return
            except RelayError as exc:
                self._recover_xrun(
                    detail=str(exc),
                    now_monotonic=now_monotonic,
                )
                return
            if self._pending:
                self._pending.popleft()
            if inserting_silence:
                # Two 10 ms sink periods restore one 20 ms source frame: one drift splice.
                if not insert_splice_recorded:
                    self._record_splice(
                        direction="insert",
                        fill_ms=current_fill_ms,
                    )
                    insert_splice_recorded = True
            current_fill_ms = min(
                self._pcm_buffer_ms,
                current_fill_ms + ALSA_PERIOD_MS,
            )

    def _write_loop(self) -> None:
        try:
            next_poll = time.monotonic()
            while True:
                wait_seconds = max(0.0, next_poll - time.monotonic())
                if self._stop.wait(wait_seconds):
                    return
                if self.queue.closed:
                    return
                self._writer_step(now_monotonic=time.monotonic())
                next_poll += WRITER_POLL_SECONDS
                if next_poll < time.monotonic() - WRITER_POLL_SECONDS:
                    next_poll = time.monotonic()
        except RelayError as exc:
            self.error = f"{type(exc).__name__}: {exc}"

    def check(self) -> None:
        if self.error:
            raise RelayError(f"ALSA writer stopped: {self.error}")
        if self._thread is not None and not self._thread.is_alive():
            raise RelayError("ALSA writer thread exited unexpectedly")

    def progress_monotonic(self) -> float:
        with self._progress_lock:
            return self.last_progress_monotonic

    def source_age_ms_p95(self) -> float | None:
        with self._progress_lock:
            ages = tuple(self._source_ages_ms)
        p95 = nearest_rank_percentile(ages, 0.95)
        return None if p95 is None else round(p95, 1)

    def reset_source_age_window(self) -> None:
        """Exclude prior/idle-session samples from the next recording window."""

        with self._progress_lock:
            self._source_ages_ms.clear()

    def close(self) -> None:
        self._stop.set()
        self.queue.close()
        if self._thread is not None:
            self._thread.join(timeout=1.0)
        self._close_pcm()


def _decode_audio_packet(
    payload: bytes,
    *,
    received_monotonic_ns: int,
) -> QueuedFrame | None:
    """Decode one relay datagram; return ``None`` if malformed."""

    if len(payload) != PACKET_BYTES:
        return None
    magic, version, flags, seq, t_bridge_emit_ns = struct.unpack(
        USB_MIC_HEADER_STRUCT,
        payload[:USB_MIC_HEADER_BYTES],
    )
    if (
        magic != USB_MIC_PACKET_MAGIC
        or version != USB_MIC_PACKET_VERSION
        or flags != 0
        or t_bridge_emit_ns <= 0
        or t_bridge_emit_ns > received_monotonic_ns
    ):
        return None
    return QueuedFrame(
        t_bridge_emit_ns=t_bridge_emit_ns,
        seq=seq,
        pcm=payload[USB_MIC_HEADER_BYTES:],
    )


@dataclass(frozen=True)
class HostPcmSnapshot:
    running: bool
    hw_ptr: int | None
    appl_ptr: int | None = None


def _read_host_pcm_status(
    path: Path = HOST_PCM_STATUS_PATH,
) -> HostPcmSnapshot:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return HostPcmSnapshot(False, None, None)
    hw_match = re.search(
        r"^\s*hw_ptr\s*:\s*(\d+)\s*$",
        text,
        re.MULTILINE,
    )
    appl_match = re.search(
        r"^\s*appl_ptr\s*:\s*(\d+)\s*$",
        text,
        re.MULTILINE,
    )
    return HostPcmSnapshot(
        running="state: RUNNING" in text,
        hw_ptr=int(hw_match.group(1)) if hw_match else None,
        appl_ptr=int(appl_match.group(1)) if appl_match else None,
    )


class HostProgressTracker:
    """Turn ALSA's RUNNING label into evidence of advancing host reads."""

    def __init__(self) -> None:
        self._previous = HostPcmSnapshot(False, None)
        self._running_since_monotonic = 0.0
        self.last_progress_monotonic = 0.0

    def observe(
        self,
        snapshot: HostPcmSnapshot,
        *,
        now_monotonic: float,
    ) -> bool:
        advanced = bool(
            snapshot.running
            and self._previous.running
            and snapshot.hw_ptr is not None
            and self._previous.hw_ptr is not None
            and snapshot.hw_ptr > self._previous.hw_ptr
        )
        if snapshot.running and not self._previous.running:
            self._running_since_monotonic = now_monotonic
        if advanced:
            self.last_progress_monotonic = now_monotonic
        if not snapshot.running:
            self._running_since_monotonic = 0.0
        self._previous = snapshot
        return advanced

    def progress_age(self, now_monotonic: float) -> float | None:
        if not self._previous.running:
            return None
        baseline = max(
            self.last_progress_monotonic,
            self._running_since_monotonic,
        )
        return max(0.0, now_monotonic - baseline)

    @property
    def has_progressed(self) -> bool:
        return bool(
            self._previous.running
            and self.last_progress_monotonic >= self._running_since_monotonic
            and self.last_progress_monotonic > 0.0
        )


def _audio_health_snapshot(
    *,
    now_monotonic: float,
    started_monotonic: float,
    last_packet_monotonic: float,
    last_sink_progress_monotonic: float,
    host_snapshot: HostPcmSnapshot,
    host_progress: HostProgressTracker,
    sustained_drops: bool,
) -> dict[str, bool]:
    """Classify source, writer, and host-clock progress without side effects."""

    source_baseline = last_packet_monotonic or started_monotonic
    source_age = max(0.0, now_monotonic - source_baseline)
    source_stalled = source_age > AUDIO_PROGRESS_FRESH_SECONDS
    host_progress_age = host_progress.progress_age(now_monotonic)
    host_was_streaming = host_progress.has_progressed
    host_progressing = bool(
        host_snapshot.running
        and host_was_streaming
        and host_progress_age is not None
        and host_progress_age <= AUDIO_PROGRESS_FRESH_SECONDS
    )
    sink_baseline = last_sink_progress_monotonic or started_monotonic
    sink_progress_age = max(0.0, now_monotonic - sink_baseline)
    sink_stalled = bool(
        host_snapshot.running
        and host_was_streaming
        and sink_progress_age > AUDIO_PROGRESS_FRESH_SECONDS
    )
    # An idle Mac's gadget hw_ptr does not advance either, so that alone is not a fault. Drops
    # become one only while the host clock is advancing.
    audio_stalled = source_stalled or (host_progressing and sustained_drops)
    return {
        "audio_healthy": not audio_stalled,
        "audio_stalled": audio_stalled,
        "source_stalled": source_stalled,
        "sustained_drops": sustained_drops,
        "host_streaming": bool(
            host_progressing and not sink_stalled and not audio_stalled
        ),
    }


def _write_status(path: str, payload: dict[str, Any]) -> None:
    payload = {**payload, "updated_epoch_sec": time.time()}
    atomic_write_text(path, json.dumps(payload, sort_keys=True) + "\n", mode=0o644)


def _status_payload(state: str, sink: AlsaGadgetSink, packets_lost: int) -> dict[str, Any]:
    """The counters that both a running and a stopped relay publish."""

    return {
        "state": state,
        "packets_lost": packets_lost,
        "periods_dropped": sink.queue.dropped,
        "source_age_ms_p95": sink.source_age_ms_p95(),
        "writer_splices": sink.splices,
        "writer_xruns": sink.xruns,
    }


def run_relay(
    *,
    udp_port: int = USB_HOST_MIC_UDP_PORT,
    status_path: str = RELAY_STATUS_PATH,
) -> int:
    stop = threading.Event()

    def request_stop(_signum: int, _frame: Any) -> None:
        stop.set()

    for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, request_stop)

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 256 * 1024)
    sock.bind(("127.0.0.1", udp_port))
    sock.settimeout(0.2)
    sink = AlsaGadgetSink()
    packets_lost = 0
    last_seq: int | None = None
    started_monotonic = time.monotonic()
    last_packet_monotonic = 0.0
    last_status = 0.0
    last_status_drops = 0
    drop_streak = 0
    host_progress = HostProgressTracker()
    last_audio_stalled: bool | None = None
    log_event(logger, "usb_mic.started", udp_port=udp_port)
    try:
        while not stop.is_set():
            sink.check()
            try:
                payload, _address = sock.recvfrom(65_536)
            except socket.timeout:
                payload = b""
            frame = _decode_audio_packet(
                payload,
                received_monotonic_ns=time.clock_gettime_ns(time.CLOCK_MONOTONIC),
            )
            if frame is not None:
                last_packet_monotonic = time.monotonic()
                lost, last_seq = _packets_lost(last_seq, frame.seq)
                packets_lost += lost
                sink.queue.put(frame)
            now = time.monotonic()
            if now - last_status >= 0.5:
                host_snapshot = _read_host_pcm_status()
                host_clock_advanced = host_progress.observe(
                    host_snapshot, now_monotonic=now,
                )
                # Discard the ages of frames written while the host clock is idle, so a real
                # host session starts in a fresh generation.
                if not host_clock_advanced:
                    sink.reset_source_age_window()
                periods_dropped = sink.queue.dropped
                drops_since_status = max(0, periods_dropped - last_status_drops)
                status_interval = max(0.001, now - last_status) if last_status else 0.5
                if host_clock_advanced and drops_since_status:
                    drop_streak += 1
                else:
                    drop_streak = 0
                health = _audio_health_snapshot(
                    now_monotonic=now,
                    started_monotonic=started_monotonic,
                    last_packet_monotonic=last_packet_monotonic,
                    last_sink_progress_monotonic=sink.progress_monotonic(),
                    host_snapshot=host_snapshot,
                    host_progress=host_progress,
                    sustained_drops=drop_streak >= DROP_STREAK_WARN_INTERVALS,
                )
                audio_stalled = health["audio_stalled"]
                if audio_stalled != last_audio_stalled:
                    log_event(
                        logger,
                        "usb_mic.audio_health",
                        state="stalled" if audio_stalled else "healthy",
                        detail=relay_audio_issue(health),
                        host_pcm_running=int(host_snapshot.running),
                        periods_dropped=periods_dropped,
                        level=logging.WARNING if audio_stalled else logging.INFO,
                    )
                    last_audio_stalled = audio_stalled
                _write_status(
                    status_path,
                    {
                        **_status_payload("running", sink, packets_lost),
                        "drop_rate_periods_per_sec": round(
                            drops_since_status / status_interval,
                            1,
                        ),
                        **health,
                    },
                )
                last_status = now
                last_status_drops = periods_dropped
    finally:
        sink.close()
        sock.close()
        _write_status(
            status_path,
            {
                **_status_payload("stopped", sink, packets_lost),
                "host_streaming": False,
                "audio_healthy": False,
                "audio_stalled": False,
            },
        )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--udp-port", type=int, default=USB_HOST_MIC_UDP_PORT)
    parser.add_argument("--status-path", default=RELAY_STATUS_PATH)
    args = parser.parse_args(argv)
    configure_logging()
    try:
        return run_relay(udp_port=args.udp_port, status_path=args.status_path)
    except (OSError, RelayError) as exc:
        logger.error("USB mic relay failed: %s", exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
