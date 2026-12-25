# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Wired measurement-mic capture: the Pi records its own excitation (#2662).

Parameterized ALSA capture from a Pi-attached measurement-class microphone, with the frame
accounting that makes a take gradeable, and :func:`mint_wired_answer`, which turns a recording
into the capture seam's answer. ``jasper.active_speaker`` imports this module, so it imports
nothing from there: the household calibration reference arrives already resolved, as the
minter's ``setup`` mapping.

**Device resolution is registry-anchored, probe-at-use.** :func:`resolve_wired_mic` matches
``/proc/asound/card*/usbid`` against :data:`jasper.audio_measurement.mic_identity.SUPPORTED_MODELS`,
so a voice array or USB DAC can never be selected. It is probed fresh, since presence is a
per-session fact.

**Loss sizing.** The mic is its own USB clock master (ASYNC endpoint), drifting against both
``CLOCK_MONOTONIC`` and the DAC clock; that drift is the analyzer's business, not "corrected"
here. An overrun loses everything from the last delivered frame to the read that restarts the
stream, the ring ALSA discards included, so a loss is the monotonic time since that stretch of
stream started minus the audio it delivered. A read's return time is no anchor: a reader
starved of the GIL returns late with audio captured long before (#5632). Drift over one capture
is milliseconds; any real overrun loses at least the ring.

**Frame accounting.** ``capture_gaps`` is the EXACT discontinuity count (overruns and
zero-length reads); ``capture_gap_frames`` is an ESTIMATE sized as above, floored at 1 per
event. Its error cannot change a verdict, since the ledger fails on ANY nonzero value.

**Format is preserved end-to-end**: the UMIK-2 descriptor is S32_LE only; the pipeline pins
the RATE, not the width.

**Bounds.** ``hw:`` ALSA capture devices are exclusive-open, so a second recorder fails loudly
(EBUSY). ``max_capture_s`` bounds memory; hitting it books one discontinuity, so a truncated
take fails the same render-gap check as an overrun, with ``truncated`` naming which it was.
Every wait is bounded: a first chunk that never arrives and a reader thread that will not join
are errors, never a hang.
"""
from __future__ import annotations

import math
import os
import threading
import time
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol, Sequence

from jasper.audio_measurement.ramp import SPL_CEILING_EXCEEDED
from jasper.audio_measurement.frame_ledger import (
    REPORT_KEY_CAPTURE_GAPS,
    REPORT_KEY_CAPTURE_GAP_FRAMES,
)
from jasper.audio_measurement.mic_gain import set_full_scale_gain
from jasper.audio_measurement.mic_identity import SUPPORTED_MODELS

__all__ = [
    "CODE_CAPTURE_GAIN_UNVERIFIED",
    "CODE_WIRED_MIC_MISSING",
    "PERIOD_FRAMES",
    "WIRED_CAPTURE_CHAIN",
    "WIRED_POST_ROLL_S",
    "WIRED_PRE_PLAY_ALLOWANCE_S",
    "WiredCaptureAnswer",
    "WiredCaptureError",
    "WiredCaptureGainUnverified",
    "WiredMicDevice",
    "WiredMicMissing",
    "WiredRecorder",
    "WiredRecording",
    "WiredSplCeilingExceeded",
    "WiredSplMonitor",
    "build_capture_integrity_report",
    "decode_wav_to_mono",
    "encode_wav_s32",
    "make_wired_recorder",
    "mint_wired_answer",
    "require_wired_mic",
    "resolve_wired_mic",
    "select_capture_channel",
]

#: Discloses WHICH capture chain produced these counters.
WIRED_CAPTURE_CHAIN = "alsa_s32le"

# S32_LE interleaved: 4 bytes per sample per channel.
BYTES_PER_SAMPLE = 4

# Long enough to average room transients, short enough to follow a sweep's loudest region.
LEVEL_WINDOW_S = 0.5

# How long start() waits for the first chunk.
START_TIMEOUT_S = 5.0

# Consecutive failed reads before the reader gives up. pyalsaaudio recovers an overrun
# internally and returns the negative once, so a chain this long means the device is gone.
MAX_CONSECUTIVE_READ_FAILURES = 8

#: Frames per capture read, about 21 ms at 48 kHz: the period the SPL stop judges.
PERIOD_FRAMES = 1024

#: Periods in the ALSA capture ring: 32 x 1024 frames ≈ 683 ms at 48 kHz. A reader stalled
#: that long (#5632) reads the backlog late instead of losing it, so the SPL stop judges that
#: audio late instead of never. Takes are analyzed offline, so only continuity counts.
CAPTURE_RING_PERIODS = 32

#: Audio the reader collects before the SPL stop judges it (5 reads of 1024 frames at
#: 48 kHz). One numpy pass per batch, not per read, keeps the reader's GIL turns under web
#: load (#5632). The stop still judges every period; a batch delays a trip by less than this.
SPL_BATCH_S = 0.1

#: Post-roll recorded after the play call returns. The composed programs END with 0.5 s of
#: in-program tail (``program.DEFAULT_MEASURE_TAIL_S`` / ``DEFAULT_VERIFY_TAIL_S``), and the
#: play call's return leads the acoustic end by the playback chain's buffered depth (tens to
#: hundreds of ms, device-dependent). 1.0 s covers that lead plus decay margin. An allowance,
#: not a measurement.
WIRED_POST_ROLL_S = 1.0

#: Capture-budget allowance for everything BEFORE the program's first sample: re-admission, the
#: DSP writer lock wait (up to 10 s, ``DEFAULT_DSP_WRITER_LOCK_TIMEOUT_S``), the live-graph check
#: and the ``before_play`` hook run while the recorder is already rolling.
WIRED_PRE_PLAY_ALLOWANCE_S = 20.0

CODE_WIRED_MIC_MISSING = "wired_mic_missing"

CODE_CAPTURE_GAIN_UNVERIFIED = "mic_capture_gain_unverified"


class WiredCaptureError(RuntimeError):
    """Callers must treat this as a hard failure, never fall back to another source or
    synthesize samples."""


class WiredMicMissing(WiredCaptureError):
    """A session asked to measure and no mic answered. Its message carries the way forward
    (plug a measurement mic in)."""

    code = CODE_WIRED_MIC_MISSING


class WiredCaptureGainUnverified(WiredCaptureError):
    """The SPL stop's capture did not read back at full-scale gain, where the
    Sens Factor is quoted, so the stop would read low and fire late (#4865)."""

    code = CODE_CAPTURE_GAIN_UNVERIFIED


class WiredSplCeilingExceeded(WiredCaptureError):
    code = SPL_CEILING_EXCEEDED

    def __init__(self, observed_db_spl: float, ceiling_db_spl: float) -> None:
        self.observed_db_spl = float(observed_db_spl)
        self.ceiling_db_spl = float(ceiling_db_spl)
        super().__init__(
            f"wired microphone measured {observed_db_spl:.1f} dB SPL, above "
            f"the {ceiling_db_spl:.1f} dB SPL ceiling"
        )


@dataclass
class WiredSplMonitor:
    """Unweighted period-RMS stop and loudest half-second level on one stream."""

    sensitivity: Any
    ceiling_db_spl: float
    channel: int
    exceeded: threading.Event = field(default_factory=threading.Event)
    max_window_db_spl: float = float("-inf")
    error: WiredSplCeilingExceeded | None = None
    _level_sum_squares: float = field(default=0.0, init=False)
    _level_frames: int = field(default=0, init=False)
    _level_window_frames: int = field(default=0, init=False)
    _loudest_mean_square: float = field(default=0.0, init=False)

    def reset(self) -> None:
        self.exceeded.clear()
        self.max_window_db_spl = float("-inf")
        self.error = None
        self._level_sum_squares = self._loudest_mean_square = 0.0
        self._level_frames = self._level_window_frames = 0

    @property
    def loudest_half_second_db_spl(self) -> float:
        mean_square = self._loudest_mean_square
        if self._level_frames and 2 * self._level_frames >= self._level_window_frames:
            mean_square = max(mean_square, self._level_sum_squares / self._level_frames)
        dbfs = 10.0 * math.log10(mean_square) if mean_square > 0 else float("-inf")
        return self.sensitivity.db_spl_from_dbfs(dbfs)

    def observe(self, periods: Sequence[bytes], channels: int, *, sample_rate_hz: int) -> None:
        """Judge each period (one read) as if it arrived alone: the first one over the ceiling
        stops the watch, and only the samples up to it reach the level."""
        import numpy as np

        sizes = [len(period) // (channels * BYTES_PER_SAMPLE) for period in periods]
        column = np.frombuffer(b"".join(periods), dtype="<i4").reshape(-1, channels)[:, self.channel]
        squares = np.square(column.astype(np.float64) / np.iinfo(np.int32).max)
        if len(set(sizes)) == 1:
            # A row mean is the same pairwise sum as a lone period's mean: bit-identical values.
            mean_squares = squares.reshape(len(sizes), -1).mean(axis=1)
        else:
            mean_squares = np.asarray([part.mean() for part in np.split(squares, np.cumsum(sizes)[:-1])])
        frames = 0
        for size, mean_square in zip(sizes, mean_squares):
            frames += size
            rms = math.sqrt(mean_square)
            dbfs = 20.0 * math.log10(rms) if rms > 0 else float("-inf")
            observed = self.sensitivity.db_spl_from_dbfs(dbfs)
            self.max_window_db_spl = max(self.max_window_db_spl, observed)
            if observed > self.ceiling_db_spl:
                self.error = WiredSplCeilingExceeded(observed, self.ceiling_db_spl)
                self.exceeded.set()
                break

        self._level_window_frames = max(1, round(LEVEL_WINDOW_S * sample_rate_hz))
        offset = 0
        while offset < frames:
            count = min(frames - offset, self._level_window_frames - self._level_frames)
            self._level_sum_squares += float(np.sum(squares[offset:offset + count]))
            self._level_frames += count
            offset += count
            if self._level_frames == self._level_window_frames:
                self._loudest_mean_square = max(
                    self._loudest_mean_square, self._level_sum_squares / self._level_frames,
                )
                self._level_sum_squares = 0.0
                self._level_frames = 0


@dataclass(frozen=True)
class WiredMicDevice:

    #: ALSA card id (``/proc/asound/cardN/id``), e.g. ``UMIK2``.
    card_id: str
    card_index: int
    #: ``vvvv:pppp`` as the kernel wrote it (lowercased).
    usb_id: str
    #: Key into ``SUPPORTED_MODELS``.
    model_key: str
    model_label: str

    @property
    def pcm(self) -> str:
        """No plug layer — ALSA can neither resample nor convert behind the accounting."""
        return f"hw:CARD={self.card_id},DEV=0"


def resolve_wired_mic(
    *, proc_asound: str | os.PathLike[str] = "/proc/asound",
) -> WiredMicDevice | None:
    """The first measurement-class capture card present, or ``None``.

    Requires a capture stream (``pcm0c`` present), so a playback-only device with a
    coincidental id can never resolve. Lowest card index wins when several match.
    Any probe error, including an unreadable or non-UTF-8 proc file, answers ``None``.
    """
    from jasper.audio_measurement.mic_identity import (
        SUPPORTED_MODELS,
        read_card_usb_id,
    )

    known: dict[str, str] = {}
    for registry_key, spec in SUPPORTED_MODELS.items():
        for declared in spec.get("usb_ids") or ():
            known[str(declared).strip().lower()] = registry_key
    if not known:
        return None
    root = Path(proc_asound)
    try:
        card_dirs = sorted(
            (int(item.name[4:]), item)
            for item in root.glob("card[0-9]*")
            if item.name[4:].isdigit()
        )
    except OSError:
        return None
    for card_index, card_dir in card_dirs:
        usb_id = read_card_usb_id(card_dir)
        if not usb_id:
            continue  # not a USB card, or not a readable text file
        model_key = known.get(usb_id)
        if model_key is None:
            continue
        if not (card_dir / "pcm0c").exists():
            continue  # no capture stream — never a microphone
        try:
            card_id = (card_dir / "id").read_text().strip()
        except (OSError, UnicodeDecodeError):
            card_id = card_dir.name
        label = str(SUPPORTED_MODELS.get(model_key, {}).get("label") or model_key)
        return WiredMicDevice(
            card_id=card_id,
            card_index=card_index,
            usb_id=usb_id,
            model_key=model_key,
            model_label=label,
        )
    return None


def require_wired_mic(
    *, proc_asound: str | os.PathLike[str] = "/proc/asound",
) -> WiredMicDevice:
    """:func:`resolve_wired_mic`, plus the ONE refusal its callers share (ADR-0188)."""
    device = resolve_wired_mic(proc_asound=proc_asound)
    if device is None:
        raise WiredMicMissing(
            "no measurement microphone is plugged into the speaker — connect "
            "a registered measurement mic (e.g. miniDSP UMIK-2) and start "
            "again"
        )
    return device


class CapturePcm(Protocol):
    """``read()`` returns ``(frames, data)`` with pyalsaaudio semantics: negative signals an
    overrun (already re-prepared), zero signals an empty read."""

    def read(self) -> tuple[int, bytes]: ...

    def close(self) -> None: ...


def open_alsa_capture_pcm(
    device: str, *, sample_rate_hz: int, channels: int, period_frames: int,
) -> CapturePcm:
    import alsaaudio  # lazy: ALSA-only dependency, capture path only

    try:
        return alsaaudio.PCM(
            type=alsaaudio.PCM_CAPTURE,
            mode=alsaaudio.PCM_NORMAL,
            device=device,
            rate=sample_rate_hz,
            channels=channels,
            format=alsaaudio.PCM_FORMAT_S32_LE,
            periodsize=period_frames,
            periods=CAPTURE_RING_PERIODS,
        )
    except alsaaudio.ALSAAudioError as exc:
        raise WiredCaptureError(
            f"could not open {device} for wired capture "
            f"({sample_rate_hz} Hz, {channels}ch S32_LE): {exc}. Is the "
            "measurement microphone still plugged in, and is another "
            "process holding it?"
        ) from exc


def _read_errors() -> tuple[type[Exception], ...]:
    """What a failed capture read raises. ``ALSAAudioError`` derives from ``Exception``, so
    uncaught, an unplugged mic would end the reader silently, SPL watch and all."""
    try:
        from alsaaudio import ALSAAudioError  # lazy: ALSA-only dependency, capture path only
    except ImportError:  # no ALSA on this host, so the PCM is a test double
        return (OSError, RuntimeError)
    return (OSError, RuntimeError, ALSAAudioError)


@dataclass(frozen=True)
class WiredRecording:
    #: Raw interleaved S32_LE frames, in read order.
    chunks: tuple[bytes, ...]
    frames: int
    gap_count: int
    #: Monotonic-clock ESTIMATE, floored at 1 per event.
    gap_frames: int
    #: True when the byte budget stopped the reader before ``stop()`` did.
    truncated: bool
    sample_rate_hz: int
    channels: int
    #: The capture controls as read back before the stream opened.
    capture_gain: Mapping[str, Any] | None = None


class WiredRecorder:
    """Lifecycle: ``start()`` -> caller plays the excitation -> ``finish(tail_s=...)`` (or
    ``abort()`` on failure). One instance is one capture. ``pcm_factory`` and
    ``set_capture_gain`` are the test seams."""

    def __init__(
        self,
        device: str,
        *,
        sample_rate_hz: int,
        channels: int,
        max_capture_s: float,
        period_frames: int = PERIOD_FRAMES,
        pcm_factory: Callable[[], CapturePcm] | None = None,
        clock_ns: Callable[[], int] = time.monotonic_ns,
        spl_monitor: WiredSplMonitor | None = None,
        set_capture_gain: Callable[[], Mapping[str, Any]] | None = None,
    ) -> None:
        if sample_rate_hz <= 0:
            raise ValueError("sample_rate_hz must be positive")
        if channels <= 0:
            raise ValueError("channels must be positive")
        if not (max_capture_s > 0):
            raise ValueError("max_capture_s must be positive")
        self._device = device
        self._sample_rate_hz = int(sample_rate_hz)
        self._channels = int(channels)
        self._max_frames = int(round(max_capture_s * sample_rate_hz))
        self._pcm_factory = pcm_factory or (
            lambda: open_alsa_capture_pcm(
                device,
                sample_rate_hz=self._sample_rate_hz,
                channels=self._channels,
                period_frames=period_frames,
            )
        )
        self._clock_ns = clock_ns
        self._stop = threading.Event()
        self._first_chunk = threading.Event()
        self._thread: threading.Thread | None = None
        self._pcm: CapturePcm | None = None
        self._chunks: list[bytes] = []
        self._frames = 0
        self._gap_count = 0
        self._gap_frames = 0
        self._truncated = False
        self._reader_error: WiredCaptureError | None = None
        self.spl_monitor = spl_monitor
        self._set_capture_gain = set_capture_gain
        self._capture_gain: Mapping[str, Any] | None = None

    def _run_reader(self) -> None:
        assert self._pcm is not None
        frame_bytes = self._channels * BYTES_PER_SAMPLE
        rate = self._sample_rate_hz
        batch_bytes = round(SPL_BATCH_S * rate) * frame_bytes
        unjudged: list[bytes] = []
        # Loss sizing (module docstring): the stream starts on the first read and restarts on
        # the read after an overrun.
        started_ns, delivered = self._clock_ns(), 0
        consecutive_failures = 0
        read_errors = _read_errors()
        try:
            while not self._stop.is_set():
                try:
                    length, data = self._pcm.read()
                except read_errors as exc:
                    raise WiredCaptureError(
                        f"wired capture read failed on {self._device}: {exc}"
                    ) from exc
                if length <= 0:
                    now = self._clock_ns()
                    lost_s = (now - started_ns) / 1e9 - delivered / rate
                    self._gap_count += 1
                    self._gap_frames += max(1, int(round(lost_s * rate)))
                    started_ns, delivered = now, 0
                    consecutive_failures += 1
                    if consecutive_failures >= MAX_CONSECUTIVE_READ_FAILURES:
                        raise WiredCaptureError(
                            f"wired capture on {self._device} failed "
                            f"{consecutive_failures} consecutive reads — "
                            "treating the microphone as gone"
                        )
                    continue
                consecutive_failures = 0
                delivered += length
                chunk = data[: length * frame_bytes]
                self._chunks.append(chunk)
                self._frames += length
                unjudged.append(chunk)
                # The first chunk goes alone, so start() still refuses a room over the stop.
                if not self._first_chunk.is_set() or sum(map(len, unjudged)) >= batch_bytes:
                    self._judge(unjudged)
                if self._frames >= self._max_frames:
                    # Budget guard, not a normal stop: the caller's play/tail schedule broke.
                    # Booked at the >=1 floor, its size unknowable.
                    self._truncated = True
                    self._gap_count += 1
                    self._gap_frames += 1
                    if self.spl_monitor is not None:
                        raise WiredCaptureError("SPL monitoring exhausted the capture budget")
                    self._first_chunk.set()
                    return
                self._first_chunk.set()
            self._judge(unjudged)  # the take's tail, shorter than a batch
        except WiredCaptureError as exc:
            error = exc
            try:
                # Periods still unjudged came before this failure: a period-by-period watch
                # would have stopped on them first. Judged before the error is published, so
                # the watcher never sees the lesser failure.
                self._judge(unjudged)
            except WiredCaptureError as stop:
                error = stop
            self._reader_error = error
            # Wake a start() still waiting on the first chunk so it fails now, not at timeout.
            self._first_chunk.set()

    def _judge(self, unjudged: list[bytes]) -> None:
        """Hand the unjudged periods to the SPL stop; raise its error if one went over."""
        periods = unjudged[:]
        unjudged.clear()
        if self.spl_monitor is not None and periods:
            self.spl_monitor.observe(periods, self._channels, sample_rate_hz=self._sample_rate_hz)
            if self.spl_monitor.error is not None:
                raise self.spl_monitor.error

    @property
    def failure(self) -> WiredCaptureError | None:
        return self._reader_error

    def start(self, *, ready_timeout_s: float = START_TIMEOUT_S) -> None:
        """Blocks until capture is confirmed live, so a caller that starts playback after this
        cannot emit excitation into a dead recorder. Raises :class:`WiredCaptureError` BEFORE
        any excitation has played."""
        if self._thread is not None:
            raise WiredCaptureError("recorder already started")
        if self._set_capture_gain is not None:
            self._capture_gain = self._set_capture_gain()
            if self.spl_monitor is not None and not self._capture_gain["verified"]:
                raise WiredCaptureGainUnverified(
                    f"the capture controls of {self._device} did not read back at full scale"
                )
        self._pcm = self._pcm_factory()
        self._thread = threading.Thread(
            target=self._run_reader, name="wired-capture-reader", daemon=True
        )
        self._thread.start()
        if not self._first_chunk.wait(ready_timeout_s):
            self.abort()
            raise WiredCaptureError(
                f"no audio arrived from {self._device} within "
                f"{ready_timeout_s:g}s — the measurement microphone is not "
                "delivering samples"
            )
        if self._reader_error is not None:
            self.abort()
            raise self._reader_error

    def finish(self, *, tail_s: float) -> WiredRecording:
        if self._thread is None:
            raise WiredCaptureError("recorder was never started")
        # Only abort() cuts the tail short.
        if tail_s > 0:
            self._stop.wait(tail_s)
        self._stop.set()
        self._join_and_close()
        if self._reader_error is not None:
            raise self._reader_error
        return WiredRecording(
            chunks=tuple(self._chunks),
            frames=self._frames,
            gap_count=self._gap_count,
            gap_frames=self._gap_frames,
            truncated=self._truncated,
            sample_rate_hz=self._sample_rate_hz,
            channels=self._channels,
            capture_gain=self._capture_gain,
        )

    def abort(self) -> None:
        """Stop and discard — safe on every failure path, idempotent."""
        self._stop.set()
        self._join_and_close()

    def _join_and_close(self) -> None:
        thread = self._thread
        if thread is not None and thread.is_alive():
            # A blocking period read returns within ~one period on a live device; still
            # alive after this join means a wedged kernel read.
            thread.join(timeout=START_TIMEOUT_S)
        pcm, self._pcm = self._pcm, None
        if pcm is not None:
            try:
                pcm.close()
            except (OSError, RuntimeError):
                pass
        if thread is not None and thread.is_alive():
            self._reader_error = self._reader_error or WiredCaptureError(
                f"wired capture reader on {self._device} did not stop"
            )


def _as_frames_array(recording: WiredRecording) -> Any:
    """``int32 [frames, channels]`` view of the recording's raw bytes."""
    import numpy as np

    raw = b"".join(recording.chunks)
    samples = np.frombuffer(raw, dtype="<i4")
    usable = (len(samples) // recording.channels) * recording.channels
    return samples[:usable].reshape(-1, recording.channels)


def select_capture_channel(
    recording: WiredRecording, *, declared_channel: int | None = None,
) -> tuple[int, Any, tuple[float, ...]]:
    """A declared channel wins; otherwise the highest RMS does. Returns the selected index,
    its mono samples, and every channel's RMS dBFS."""
    import numpy as np

    if (
        declared_channel is not None
        and (
            isinstance(declared_channel, bool)
            or not isinstance(declared_channel, int)
            or not 0 <= declared_channel < recording.channels
        )
    ):
        raise WiredCaptureError(
            f"declared capture channel {declared_channel!r} is outside "
            f"the device's {recording.channels} channels"
        )
    frames = _as_frames_array(recording)
    if frames.size == 0:
        selected = declared_channel if declared_channel is not None else 0
        return selected, frames.reshape(0), (float("-inf"),) * recording.channels
    scale = float(np.iinfo(np.int32).max)
    rms_dbfs: list[float] = []
    for channel in range(recording.channels):
        column = frames[:, channel].astype(np.float64) / scale
        rms = float(np.sqrt(np.mean(np.square(column))))
        rms_dbfs.append(20.0 * np.log10(rms) if rms > 0 else float("-inf"))
    best = declared_channel
    if best is None:
        best = int(np.argmax(rms_dbfs)) if rms_dbfs else 0
    return best, np.ascontiguousarray(frames[:, best]), tuple(rms_dbfs)


def decode_wav_to_mono(wav_bytes: bytes) -> tuple[Any, int]:
    """Decode a capture WAV to ``(float64 mono samples, sample_rate_hz)``. The width is read
    from the container; channel 0 of a multichannel file."""
    import io

    import numpy as np
    from scipy.io import wavfile

    rate, data = wavfile.read(io.BytesIO(wav_bytes))
    if data.ndim > 1:
        data = data[:, 0]
    if np.issubdtype(data.dtype, np.integer):
        scale = float(np.iinfo(data.dtype).max)
        samples = data.astype(np.float64) / scale
    else:
        samples = data.astype(np.float64)
    return samples, int(rate)


def encode_wav_s32(mono_int32: Any, *, sample_rate_hz: int) -> bytes:
    import io
    import wave

    import numpy as np

    samples = np.ascontiguousarray(np.asarray(mono_int32, dtype="<i4"))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(BYTES_PER_SAMPLE)
        writer.setframerate(int(sample_rate_hz))
        writer.writeframes(samples.tobytes())
    return buf.getvalue()


def build_capture_integrity_report(recording: WiredRecording) -> dict[str, Any]:
    """The loss counters under the frame ledger's keys, plus the chain tag. An absent
    ``truncated`` means nothing to disclose, never "checked and clean"."""
    report: dict[str, Any] = {
        REPORT_KEY_CAPTURE_GAPS: int(recording.gap_count),
        REPORT_KEY_CAPTURE_GAP_FRAMES: int(recording.gap_frames),
        "capture_chain": WIRED_CAPTURE_CHAIN,
    }
    if recording.truncated:
        report["truncated"] = True
    return report


@dataclass(frozen=True)
class WiredCaptureAnswer:
    """The seam's :class:`CaptureAnswer`. ``wav_path``/``wav_sha256`` stay empty until
    ``active_speaker.crossover_v2.wired_stimulus.place_wired_answer`` fills them."""

    wav: bytes
    device: Mapping[str, Any] | None = None
    setup: Mapping[str, Any] | None = None
    capture_integrity: Mapping[str, Any] | None = None
    wav_path: str = ""
    wav_sha256: str = ""
    program: Mapping[str, Any] | None = None


def _json_safe_dbfs(values: tuple[float, ...]) -> list[float | None]:
    """Rounded, with ``None`` for a silent channel (−inf is not JSON)."""
    return [
        round(value, 1) if math.isfinite(value) else None for value in values
    ]


def mint_wired_answer(
    recording: Any,
    *,
    device: WiredMicDevice,
    setup: Mapping[str, Any] | None = None,
) -> WiredCaptureAnswer:
    """One recording as the seam's full answer.

    ``setup`` is the calibration reference ALREADY resolved by the caller
    (``household_mic.stored_setup_reference``); without it the take is uncalibrated.
    """
    declared_channel = SUPPORTED_MODELS.get(device.model_key, {}).get(
        "capture_channel"
    )
    channel, mono, rms_dbfs = select_capture_channel(
        recording, declared_channel=declared_channel,
    )
    wav = encode_wav_s32(mono, sample_rate_hz=recording.sample_rate_hz)
    report = build_capture_integrity_report(recording)
    device_meta = {
        "label": f"{device.model_label} ({device.card_id})",
        "wired": True,
        "card": device.card_id,
        "usb_id": device.usb_id,
        "model_key": device.model_key,
        "pcm": device.pcm,
        "channel_selected": channel,
        "channel_rms_dbfs": _json_safe_dbfs(rms_dbfs),
    }
    if recording.capture_gain is not None:
        device_meta["capture_gain"] = recording.capture_gain
    return WiredCaptureAnswer(
        wav=wav, device=device_meta, setup=setup, capture_integrity=report,
    )


def make_wired_recorder(
    device: WiredMicDevice, *, sample_rate_hz: int, max_capture_s: float,
) -> WiredRecorder:
    """One recorder for this microphone, at the rate the program declares."""
    channels = int(
        SUPPORTED_MODELS.get(device.model_key, {}).get("capture_channels", 2)
    )
    return WiredRecorder(
        device.pcm,
        sample_rate_hz=sample_rate_hz,
        channels=channels,
        max_capture_s=max_capture_s,
        set_capture_gain=partial(set_full_scale_gain, device.card_id),
    )
