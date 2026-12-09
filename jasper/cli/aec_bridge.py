# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""AEC bridge — `jasper-aec-bridge` (Python).

Feeds jasper-voice's UDP mic legs from the XVF3800 capture stream. The bridge
runs no echo canceller: outputd routes the final speaker buffer into the
XVF3800 USB-IN reference, the chip cancels, and the bridge forwards the
chip's selected primary beam on the `on` leg, emitting the extra fixed
150°/210° ASR beams only when the reconciler publishes their runtime device
env vars (ADR-0450).

XVF3800 channel map (6-ch firmware): with `SHF_BYPASS=0` channels 0/1 are
the chip's fixed 150°/210° ASR beams; with `SHF_BYPASS=1` (aec-init's bypass
after a deferred or failed bring-up) they are raw-ish lanes. Channels 2-5
bypass every chip DSP stage: no BF, NS, AGC, HPF, not even MIC_GAIN.

Every leg's token and UDP port is owned by `jasper.playback_state.wake_legs`.
Why UDP rather than an snd-aloop card: see `UdpMicCapture` in
jasper/runtime/mic_capture.py. outputd's final speaker monitor arrives on
UDP as well; the bridge only reports its RMS beside the mic's.
"""
from __future__ import annotations

from contextlib import suppress
from functools import partial
import logging
import math
import os
import signal
import sys
import threading
import time
import wave
from queue import Queue, Empty
from pathlib import Path
from typing import Optional

import numpy as np

from jasper.platform.watchdog import Heartbeat
from jasper.platform.log_event import log_event
from jasper.aec.bridge_capture import (
    FRAME_SAMPLES,
    MIC_CHANNEL_INDEX,
    MIC_CHANNELS,
    SAMPLE_RATE,
    mic_thread,
)
from jasper.aec.bridge_config import (
    BridgeConfig,
    MicDeviceUnavailable,
    OUTPUTD_REF_UDP_HOST,
    OUTPUTD_REF_UDP_PORT,
    REF_SOURCE,
    leg_default_port,
    resolve_usb_mic_source,
    validate_mic_device,
)
from jasper.aec.bridge_reference import (
    REF_RATE,
    outputd_ref_udp_thread,
    ref_clip_percent,
    reset_ref_clip_counters,
)
from jasper.aec.bridge_telemetry import (
    BRIDGE_STATS_PATH,
    DropLogDebouncer,
    LegEmitter,
    OUT_FRAME_BYTES,
    OUT_FRAME_SAMPLES,
    RMS_LOG_INTERVAL_SEC,
    StatsIdentity,
    TimestampedLegEmitter,
    BridgeStats,
    add_loop_emitter,
    logger,
)
from jasper.audio_routes.usb_mic import USB_MIC_RAW_XVF_LEG
from ..mics import xvf3800 as _mic_profile
from jasper.platform.logging_setup import configure_logging

OUT_RATE = 16000

# Drop-frame threshold: if queues fill faster than they drain (CPU
# starvation, clock drift past the margin), log and drop rather than block.
QUEUE_MAXSIZE = 32

_shutdown = threading.Event()


_STATS_IDENTITY = StatsIdentity(
    sample_rate_hz=SAMPLE_RATE,
    frame_samples=FRAME_SAMPLES,
    reference_source=REF_SOURCE,
    reference_endpoint=f"{OUTPUTD_REF_UDP_HOST}:{OUTPUTD_REF_UDP_PORT}",
)
_bridge_stats = BridgeStats(_STATS_IDENTITY)


def _bridge_stats_writer(path: Path = BRIDGE_STATS_PATH) -> None:
    while not _shutdown.wait(0.5):
        _bridge_stats.write_snapshot(path)
    _bridge_stats.write_snapshot(path)


class BridgeStalled(RuntimeError):
    """Mic capture has stalled — either no frames for the configured
    continuous threshold (JASPER_AEC_STALL_RESTART_SEC, default 5s) or a
    sustained sub-usable frame *rate* (the slow-drip case caught by
    `_MicStarvationWatchdog`; JASPER_AEC_STALL_DRIP_MAX_WINDOWS).

    Raised by `_aec_loop` to bail with a non-zero exit code so systemd's
    `Restart=on-failure` revives the bridge with a fresh `sd.InputStream`.
    PortAudio's InputStream is one-shot: once its ALSA capture PCM enters an
    unrecoverable state (typically a USB underrun on the XVF chip's UAC2
    endpoint) the callback simply stops being invoked, and no in-process
    recovery path exists — only a new process gets a working stream.
    """


def _apply_mic_output_gain(
    pcm: bytes,
    gain_lin: float,
) -> tuple[bytes, int, int]:
    """Apply the shared post-AEC gain/soft-limit and return clip counters."""

    if gain_lin == 1.0:
        return pcm, 0, 0
    arr = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) * gain_lin
    clipped = int(np.sum(np.abs(arr) > 32767))
    # tanh soft-clip: smoothly asymptotic to ±32767 instead of hard-clipping.
    arr = 32767.0 * np.tanh(arr / 32767.0)
    return arr.astype(np.int16).tobytes(), clipped, len(arr)


class _MicStarvationWatchdog:
    """Catches a *slow-drip* mic stall that the continuous-empty detector
    (`consecutive_empty_sec >= stall_restart_sec`) structurally misses.

    That detector resets to zero on a single mic frame, so an intermittent
    trickle — a frame every few seconds — keeps it oscillating below the
    threshold indefinitely even though the mic is effectively dead (well
    under 1 usable frame/s against ~12.5/s healthy).

    This watchdog measures the mic frame *rate* over rolling windows and
    flags a restart only after `max_starved_windows` *consecutive* low-rate
    windows. Conservative by design: one low window clears when the next
    recovers, a healthy or merely degraded mic never trips, and
    `max_starved_windows <= 0` disables it entirely.

    No threads and no blocking I/O: feed it `record_frame()` per consumed
    frame and `stalled(now)` once per loop iteration with a monotonic clock.
    """

    def __init__(
        self,
        *,
        window_sec: float = 10.0,
        min_frames_per_window: int = 10,   # < ~1 frame/s averaged over window
        max_starved_windows: int = 3,      # ~30 s sustained before restart
    ) -> None:
        self._window_sec = window_sec
        self._min_frames = min_frames_per_window
        self._max_starved = max_starved_windows
        self._window_start: float | None = None
        self._frames = 0
        self._starved_windows = 0

    def record_frame(self) -> None:
        """Call once per mic frame actually consumed from the queue."""
        self._frames += 1

    def stalled(self, now: float) -> bool:
        """Call every loop iteration with a monotonic timestamp. True once
        the mic frame rate has stayed below the floor for
        `max_starved_windows` consecutive windows — time to exit non-zero
        for a systemd restart."""
        if self._max_starved <= 0:
            return False
        if self._window_start is None:
            self._window_start = now
            return False
        if now - self._window_start < self._window_sec:
            return False
        if self._frames < self._min_frames:
            self._starved_windows += 1
            # Mirrors the continuous detector's "stall growing" warnings so a
            # slow-drip restart is never a surprise in the journal.
            logger.warning(
                "mic starvation: %d frames in last ~%.0fs window (floor %d) "
                "— %d/%d low-rate windows before bridge restart",
                self._frames, self._window_sec, self._min_frames,
                self._starved_windows, self._max_starved,
            )
        else:
            self._starved_windows = 0
        self._frames = 0
        self._window_start = now
        return self._starved_windows >= self._max_starved


def _open_production_legs(
    emitters: dict[str, LegEmitter],
    config: BridgeConfig,
    chip_aec_qs: dict[str, Queue],
    chip_beam_plan: _mic_profile.ChipBeamPlan,
) -> tuple[LegEmitter, LegEmitter | None, LegEmitter, dict[str, LegEmitter]]:
    """Open the on, usb_host_mic, raw0 and chip-beam legs into `emitters`.

    UDP output: localhost, non-blocking sendto. `sendto` never blocks on
    `lo` at this rate (~256 kbps), so the main thread can always observe
    SIGTERM and exit inside the unit's `TimeoutStopSec=5s`.
    """
    add_emitter = partial(add_loop_emitter, emitters, _bridge_stats, config.out_host)
    # Voice/wake LegEmitters aggregate four 320-sample frames into one
    # 1280-sample UDP packet, holding UdpMicCapture's wire contract. The
    # dedicated USB host-mic consumer emits each 320-sample frame
    # immediately: it is latency-sensitive and has no voice consumer.
    on_emitter = add_emitter("on", config.out_port)
    # Dedicated non-wake consumer for the optional USB host microphone. This
    # duplicate keeps jasper-voice's frozen :9876 ownership intact: the
    # jasper-usbmic service may bind and unbind independently with no effect
    # on the primary wake/session carrier.
    usb_host_mic_emitter = (
        add_emitter(
            "usb_host_mic",
            config.out_port_usb_host_mic,
            frame_samples=FRAME_SAMPLES,
            emitter_cls=TimestampedLegEmitter,
        )
        if config.emit_usb_host_mic
        else None
    )
    raw0_emitter = add_emitter("raw0", config.out_port_raw0)
    chip_aec_ports = {
        "chip_aec_150": config.out_port_chip_aec_150,
        "chip_aec_210": config.out_port_chip_aec_210,
    }
    chip_aec_enabled = {
        "chip_aec_150": config.emit_chip_aec_150,
        "chip_aec_210": config.emit_chip_aec_210,
    }
    chip_aec_emitters: dict[str, LegEmitter] = {}
    for beam in chip_beam_plan.legs:
        if beam.token not in chip_aec_qs or not chip_aec_enabled.get(beam.token, False):
            continue
        port = chip_aec_ports.get(beam.token, leg_default_port(beam.token))
        chip_aec_emitters[beam.token] = add_emitter(beam.token, port)
    return on_emitter, usb_host_mic_emitter, raw0_emitter, chip_aec_emitters


def _publish_capture_plan(
    config: BridgeConfig, emitters: dict[str, LegEmitter], *,
    usb_mic_source: dict[str, object], chip_beam_plan: _mic_profile.ChipBeamPlan,
    chip_aec_emitters: dict[str, LegEmitter], chip_aec_primary_leg: str,
) -> None:
    """Publish the opened legs to the stats snapshot, then log `udp outputs`."""
    output_parts = [f"aec={config.out_host}:{config.out_port}"]
    if config.emit_usb_host_mic:
        output_parts.append(
            f"usb_host_mic={config.out_host}:{config.out_port_usb_host_mic}"
        )
        output_parts.append(
            "usb_host_mic_source="
            f"{usb_mic_source['mode']}:{usb_mic_source['leg']}"
        )
    output_parts.append(f"aec_source={chip_aec_primary_leg}")
    output_parts.append(f"raw0={config.out_host}:{config.out_port_raw0}")
    for beam in chip_beam_plan.legs:
        if beam.token in chip_aec_emitters:
            port = leg_default_port(beam.token)
            output_parts.append(f"{beam.token}={config.out_host}:{port}")
    _bridge_stats.set_active_capture_plan(
        emitted_legs=sorted(emitters.keys()),
        beam_plan={
            "plan_id": chip_beam_plan.plan_id,
            "primary_leg": chip_aec_primary_leg,
            "emitted_chip_legs": sorted(chip_aec_emitters.keys()),
        },
        ports={leg: int(emitter.dest[1]) for leg, emitter in emitters.items()},
        mic_reference_identity={
            "mic_device": config.mic_device,
            "mic_channels": MIC_CHANNELS,
            "mic_channel_index": MIC_CHANNEL_INDEX,
            "ref_source": REF_SOURCE,
            "outputd_ref_udp": (
                f"{config.outputd_ref_udp_host}:{config.outputd_ref_udp_port}"
            ),
        },
        usb_mic_source=usb_mic_source,
    )
    logger.info(
        "udp outputs: %s frame=%d samples (%d bytes)",
        " ".join(output_parts), OUT_FRAME_SAMPLES, OUT_FRAME_BYTES,
    )


def _open_debug_wavs(debug_dir: str) -> tuple[wave.Wave_write, ...] | None:
    """Open the capture-lane, pre-gain primary-beam and reference WAVs."""
    if not debug_dir:
        return None
    try:
        os.makedirs(debug_dir, exist_ok=True)
        wavs = []
        for name in ("mic_ch1", "aec_output", "ref"):
            wav = wave.open(f"{debug_dir}/{name}.wav", "wb")
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(SAMPLE_RATE)
            wavs.append(wav)
        logger.warning(
            "DEBUG RECORD MODE: writing mic/aec/ref WAVs to %s "
            "until shutdown",
            debug_dir,
        )
    except OSError as e:
        logger.error(
            "failed to open debug record dir %s: %s; skipping",
            debug_dir, e,
        )
        return None
    return tuple(wavs)


def _write_debug_wavs(
    wavs: tuple[wave.Wave_write, ...],
    mic_bytes: bytes, aec_bytes: bytes, ref_bytes: bytes,
) -> bool:
    """Append one frame to each debug WAV; False once a write fails."""
    mic_wav, aec_wav, ref_wav = wavs
    try:
        mic_wav.writeframes(mic_bytes)
        aec_wav.writeframes(aec_bytes)
        ref_wav.writeframes(ref_bytes)
    except OSError as e:
        logger.error("debug wav write failed: %s", e)
        return False
    return True


def _check_mic_stall(consecutive_empty_sec: int, stall_restart_sec: int) -> None:
    """Log a growing mic stall; raise `BridgeStalled` once it hits the threshold."""
    # Log once at stall onset, then every 2 s so the journal
    # shows the stall growing without flooding 1 line/sec.
    if consecutive_empty_sec == 1 or consecutive_empty_sec % 2 == 0:
        logger.warning(
            "mic queue empty for %ds — bridge stalled (will exit "
            "non-zero at %ds for systemd restart)",
            consecutive_empty_sec, stall_restart_sec,
        )
    if stall_restart_sec > 0 and consecutive_empty_sec >= stall_restart_sec:
        raise BridgeStalled(
            f"mic queue empty for {consecutive_empty_sec}s — "
            "InputStream is dead (typically ALSA underrun on "
            "XVF UAC2 capture), exiting non-zero so systemd "
            "Restart=on-failure can spin up a fresh process"
        )


def _next_reference(ref_q: Queue, last_ref_bytes: bytes, window: _RmsWindow) -> bytes:
    """Consume exactly ONE ref frame in arrival order, else carry the last forward.

    The reference arrives in bursts while the mic delivers smoothly at the
    20 ms cadence, so a burst is consumed one frame per iteration. Do NOT
    drain to the newest frame: that discards half the real reference.
    """
    try:
        return ref_q.get_nowait()
    except Empty:
        window.ref_starved_frames += 1
        _bridge_stats.inc("ref_starved_frames")
        return last_ref_bytes


def _drain_raw0(raw0_q: Optional[Queue], raw0_emitter: LegEmitter) -> bytes:
    """Take at most one truly-raw mic 0 frame (chip channel 2, no chip DSP).

    Drained independently of mic_q so a backlog on one cannot stall the
    other. The same PortAudio callback feeds both queues, so there is
    nominally one new raw0 frame per iteration; a gap is simply skipped.
    """
    raw0_bytes = b""
    if raw0_q is not None:
        try:
            raw0_bytes = raw0_q.get_nowait()
        except Empty:
            pass
        if raw0_bytes:
            raw0_emitter.emit(raw0_bytes)
    return raw0_bytes


def _drain_chip_beams(
    chip_aec_qs: dict[str, Queue], chip_aec_emitters: dict[str, LegEmitter],
) -> dict[str, bytes]:
    """Take at most one frame per chip beam; emit the beams that have a leg."""
    chip_frames: dict[str, bytes] = {}
    for leg, q in chip_aec_qs.items():
        try:
            chip_bytes = q.get_nowait()
        except Empty:
            continue
        chip_frames[leg] = chip_bytes
        if emitter := chip_aec_emitters.get(leg):
            emitter.emit(chip_bytes)
    return chip_frames


def _chip_primary_frame(
    chip_frames: dict[str, bytes], leg: str, missing_log: DropLogDebouncer,
) -> bytes:
    """The primary chip beam's frame, or b"" with a debounced warning."""
    clean = chip_frames.get(leg, b"")
    if not clean:
        if outcome := missing_log.record(time.monotonic()):
            drops, window_sec = outcome
            log_event(
                logger, "aec_bridge.chip_primary_missing", leg=leg,
                action="skip_frame", frames=drops, window_sec=f"{window_sec:.1f}",
                level=logging.WARNING,
            )
    return clean


class _UsbHostMicLeg:
    """Pick the `usb_host_mic` leg's source frame each iteration, then emit it.

    Selection runs every frame even with the leg closed, so the fallback
    counter and the published effective source follow the resolved plan.
    """

    def __init__(
        self, source: dict[str, object], emitter: LegEmitter | None, *,
        chip_aec_primary_leg: str,
    ) -> None:
        self._emitter = emitter
        self._mode = str(source["mode"])
        self._selected_leg = str(source["leg"])
        self._planned_fallback = bool(source["fallback_active"])
        self._primary_leg = chip_aec_primary_leg
        self._raw0_missing_log = DropLogDebouncer()
        self._leg_missing_log = DropLogDebouncer()
        self._published_leg = self._selected_leg
        self._published_fallback = self._planned_fallback
        self._frame: bytes | None = None  # None exports the primary clean frame

    def select(self, raw0_bytes: bytes, chip_frames: dict[str, bytes]) -> None:
        effective_leg = self._selected_leg
        fallback_active = self._planned_fallback
        self._frame = None
        if self._selected_leg == USB_MIC_RAW_XVF_LEG:
            # raw0_bytes is the physical XVF channel-2 frame this bridge
            # already captured: reuse it directly — no parallel capture
            # stack, no voice gain, and no clean/chip fallback.
            self._frame = raw0_bytes
            if not raw0_bytes:
                if outcome := self._raw0_missing_log.record(time.monotonic()):
                    drops, window_sec = outcome
                    log_event(
                        logger, "usb_mic.raw0_missing", action="skip_frame",
                        frames=drops, window_sec=f"{window_sec:.1f}",
                        level=logging.WARNING,
                    )
        elif self._selected_leg != self._primary_leg:
            selected_frame = chip_frames.get(self._selected_leg, b"")
            if selected_frame:
                self._frame = selected_frame
            else:
                effective_leg = self._primary_leg
                fallback_active = True
                if outcome := self._leg_missing_log.record(time.monotonic()):
                    drops, window_sec = outcome
                    log_event(
                        logger, "usb_mic.leg_missing", leg=self._selected_leg,
                        fallback=self._primary_leg, frames=drops,
                        window_sec=f"{window_sec:.1f}", level=logging.WARNING,
                    )
        if fallback_active:
            _bridge_stats.inc("usb_mic_source_fallback_frames")
        if (
            effective_leg != self._published_leg
            or fallback_active != self._published_fallback
        ):
            _bridge_stats.set_usb_mic_effective_source(
                mode=self._mode, leg=effective_leg, fallback_active=fallback_active,
            )
            self._published_leg = effective_leg
            self._published_fallback = fallback_active

    def emit(self, clean: bytes, gain_lin: float) -> None:
        if self._emitter is None:
            return
        usb_mic_clean: bytes | None = clean
        if self._selected_leg == USB_MIC_RAW_XVF_LEG:
            # Missing raw frames remain missing: an explicit lab
            # source must never silently become production-clean
            # audio, not even for one USB-export frame.
            usb_mic_clean = self._frame
        elif self._frame is not None:
            # USB beam selection is downstream-only but keeps the same
            # output-level contract as the primary clean leg. Its
            # clipping does not belong in voice's out_clip metric.
            usb_mic_clean, _clipped, _total = _apply_mic_output_gain(
                self._frame, gain_lin,
            )
        if usb_mic_clean:
            self._emitter.emit(usb_mic_clean)


class _RmsWindow:
    """Accumulate one `RMS_LOG_INTERVAL_SEC` window, then publish it.

    Publishing writes the `rms over` journal line and the stats snapshot's
    RMS window. The window also counts post-gain output clipping (the
    reference pre-clip stage keeps its own pair in `bridge_reference`) and
    `ref_starved_frames`, the polls that found `ref_q` empty.
    """

    def __init__(self, *, chip_primary_leg: str) -> None:
        self._chip_primary_leg = chip_primary_leg
        self._last_log = 0.0
        self._frames = 0
        self._sum_mic_sq = self._sum_ref_sq = self._sum_aec_sq = 0.0
        # Counted separately: raw0 is drained opportunistically, so a
        # window can hold fewer raw0 frames than mic frames.
        self._raw0_frames = 0
        self._sum_raw0_sq = 0.0
        self.out_clipped_samples = self.out_total_samples = 0
        self.ref_starved_frames = 0

    def add(
        self, mic_bytes: bytes, ref_bytes: bytes, aec_bytes: bytes, raw0_bytes: bytes,
    ) -> None:
        """`aec_bytes` is the pre-gain primary beam."""
        mic_arr = np.frombuffer(mic_bytes, dtype=np.int16).astype(np.float32)
        ref_arr = np.frombuffer(ref_bytes, dtype=np.int16).astype(np.float32)
        aec_arr = np.frombuffer(aec_bytes, dtype=np.int16).astype(np.float32)
        self._sum_mic_sq += float(np.mean(mic_arr * mic_arr))
        self._sum_ref_sq += float(np.mean(ref_arr * ref_arr))
        self._sum_aec_sq += float(np.mean(aec_arr * aec_arr))
        self._frames += 1
        if raw0_bytes:
            raw0_arr = np.frombuffer(raw0_bytes, dtype=np.int16).astype(np.float32)
            self._sum_raw0_sq += float(np.mean(raw0_arr * raw0_arr))
            self._raw0_frames += 1

    def publish_if_due(self, frames_processed: int, ref_q: Queue, mic_q: Queue) -> None:
        now = time.monotonic()
        if now - self._last_log <= RMS_LOG_INTERVAL_SEC:
            return
        if self._frames > 0:
            mic_rms = math.sqrt(self._sum_mic_sq / self._frames)
            ref_rms = math.sqrt(self._sum_ref_sq / self._frames)
            aec_rms = math.sqrt(self._sum_aec_sq / self._frames)
            # Omitted, not zeroed, when the window drained no raw0
            # frames: doctor reads a present `raw0` as the near-end
            # level, and `raw0=0` would pin its music gate off.
            raw0_rms = (
                math.sqrt(self._sum_raw0_sq / self._raw0_frames)
                if self._raw0_frames else None
            )
            raw0_token = "" if raw0_rms is None else " raw0=%.0f" % raw0_rms
            if mic_rms > 1.0:
                level_delta_db = 20.0 * math.log10(max(aec_rms, 1.0) / mic_rms)
            else:
                level_delta_db = 0.0
            ref_clip_pct = ref_clip_percent()
            out_clip_pct = (
                100.0 * self.out_clipped_samples / self.out_total_samples
                if self.out_total_samples else 0.0
            )
            logger.info(
                "chip_aec rms over %.1fs: ref=%.0f near=%s:%.0f "
                "primary=%s:%.0f level_delta=%.1f dB%s "
                "(frames=%d ref_q=%d mic_q=%d ref_starve=%d "
                "ref_clip=%.2f%% out_clip=%.2f%%)",
                self._frames * FRAME_SAMPLES / SAMPLE_RATE,
                ref_rms, "chip_aec_210", mic_rms,
                self._chip_primary_leg, aec_rms, level_delta_db, raw0_token,
                frames_processed, ref_q.qsize(), mic_q.qsize(),
                self.ref_starved_frames,
                ref_clip_pct, out_clip_pct,
            )
            _bridge_stats.record_rms_window(
                ref=ref_rms,
                mic=raw0_rms if raw0_rms is not None else mic_rms,
            )
        self._last_log = now
        self._frames = 0
        self._sum_mic_sq = self._sum_ref_sq = self._sum_aec_sq = 0.0
        self._raw0_frames = 0
        self._sum_raw0_sq = 0.0
        reset_ref_clip_counters()
        self.out_clipped_samples = self.out_total_samples = 0
        self.ref_starved_frames = 0


def _aec_loop(
    ref_q: Queue, mic_q: Queue,
    heartbeat: Optional[Heartbeat] = None,
    raw0_q: Optional[Queue] = None,
    chip_aec_qs: Optional[dict[str, Queue]] = None,
    chip_beam_plan: _mic_profile.ChipBeamPlan | None = None,
    chip_aec_primary_leg: str = "chip_aec_150",
    config: BridgeConfig | None = None,
) -> None:
    """Drain the mic/ref queues and forward the chip's primary beam.

    Each iteration consumes one mic frame and one reference frame in arrival
    order; the mic queue paces the loop and feeds both stall watchdogs. The
    primary beam goes out on the `on` leg after the post gain; a missing
    primary frame skips the iteration.

    With `JASPER_AEC_DEBUG_RECORD_DIR` set, the capture lane, the pre-gain
    primary beam and the reference are also written to WAV files there.
    """
    config = config or BridgeConfig.from_env()
    chip_beam_plan = chip_beam_plan or config.chip_beam_plan
    if chip_beam_plan is None:
        raise ValueError("the AEC bridge needs a validated chip beam plan")
    chip_aec_qs = chip_aec_qs or {}
    mic_gain_lin = 10.0 ** (config.mic_gain_db / 20.0)
    stall_restart_sec = config.stall_restart_sec
    consecutive_empty_sec = 0
    drip_watchdog = _MicStarvationWatchdog(
        max_starved_windows=config.stall_drip_max_windows,
    )
    usb_mic_source = resolve_usb_mic_source(
        config.usb_mic_leg,
        plan=chip_beam_plan,
        chip_aec_primary_leg=chip_aec_primary_leg,
    )
    emitters: dict[str, LegEmitter] = {}
    on_emitter, usb_host_mic_emitter, raw0_emitter, chip_aec_emitters = (
        _open_production_legs(emitters, config, chip_aec_qs, chip_beam_plan)
    )
    _publish_capture_plan(
        config, emitters, usb_mic_source=usb_mic_source,
        chip_beam_plan=chip_beam_plan, chip_aec_emitters=chip_aec_emitters,
        chip_aec_primary_leg=chip_aec_primary_leg,
    )
    usb_host_mic = _UsbHostMicLeg(
        usb_mic_source, usb_host_mic_emitter,
        chip_aec_primary_leg=chip_aec_primary_leg,
    )
    # Cold-start value for ref carry-forward, used only until the first real
    # ref frame arrives; after that `last_ref_bytes` always holds a
    # previously-real reference.
    last_ref_bytes = np.zeros(FRAME_SAMPLES, dtype=np.int16).tobytes()
    frames_processed = 0
    chip_primary_missing_log = DropLogDebouncer()
    window = _RmsWindow(chip_primary_leg=chip_aec_primary_leg)
    debug_wavs = _open_debug_wavs(config.debug_record_dir)

    try:
        while not _shutdown.is_set():
            if drip_watchdog.stalled(time.monotonic()):
                raise BridgeStalled(
                    "mic frame rate collapsed to a slow drip (sustained "
                    "starvation across windows while occasional frames kept "
                    "the consecutive-empty counter below threshold) — exiting "
                    "non-zero so systemd Restart=on-failure revives a fresh "
                    "InputStream"
                )
            try:
                mic_bytes = mic_q.get(timeout=1.0)
                consecutive_empty_sec = 0
                drip_watchdog.record_frame()
            except Empty:
                consecutive_empty_sec += 1
                _check_mic_stall(consecutive_empty_sec, stall_restart_sec)
                continue

            ref_bytes = last_ref_bytes = _next_reference(ref_q, last_ref_bytes, window)
            raw0_bytes = _drain_raw0(raw0_q, raw0_emitter)
            chip_frames = _drain_chip_beams(chip_aec_qs, chip_aec_emitters)
            primary = _chip_primary_frame(
                chip_frames, chip_aec_primary_leg, chip_primary_missing_log,
            )
            if not primary:
                continue
            usb_host_mic.select(raw0_bytes, chip_frames)

            if debug_wavs is not None and not _write_debug_wavs(
                debug_wavs, mic_bytes, primary, ref_bytes,
            ):
                debug_wavs = None
            clean, clipped_samples, total_samples = _apply_mic_output_gain(
                primary,
                mic_gain_lin,
            )
            window.out_clipped_samples += clipped_samples
            window.out_total_samples += total_samples
            on_emitter.emit(clean)
            usb_host_mic.emit(clean, mic_gain_lin)
            frames_processed += 1
            _bridge_stats.inc("frames_processed")
            if heartbeat is not None:
                heartbeat.bump()
            window.add(mic_bytes, ref_bytes, primary, raw0_bytes)
            window.publish_if_due(frames_processed, ref_q, mic_q)
    finally:
        for emitter in emitters.values():
            emitter.close()
        for wav in debug_wavs or ():
            with suppress(OSError):
                wav.close()


def _park(code: int, reason: str, detail: str) -> int:
    """Keep the park code; only configuration faults need audio (ADR-0340)."""
    log_event(
        logger,
        "aec_bridge.park",
        reason=reason,
        exit_code=code,
        detail=detail,
        level=logging.ERROR,
    )
    if code == os.EX_NOINPUT:
        return code
    from ..cues.park import play_park_cue  # lazy: config-fault cue stack is not needed by the steady-state bridge
    from ..cues.registry import VOICE_ASSETS_MISSING_CUE_SLUG  # lazy: config-fault cue stack is not needed by the steady-state bridge

    slug = VOICE_ASSETS_MISSING_CUE_SLUG
    result = play_park_cue(slug, logger=logger)
    log_event(
        logger,
        "aec_bridge.park_cue",
        slug=slug,
        result=result,
        level=logging.INFO if result == "ok" else logging.WARNING,
    )
    return code


def main() -> int:
    configure_logging()
    # Log flight recorder + runtime debug toggle. See
    # jasper/runtime/flight_recorder.py.
    from jasper.runtime import flight_recorder
    flight_recorder.install("aec")
    config = BridgeConfig.from_env(logger_=logger)
    reference_endpoint = (
        f"{config.outputd_ref_udp_host}:{config.outputd_ref_udp_port}"
    )
    _bridge_stats.reset(
        reference_source=REF_SOURCE,
        reference_endpoint=reference_endpoint,
    )
    _bridge_stats.write_snapshot(config.bridge_stats_path)
    chip_beam_plan = config.chip_beam_plan
    if chip_beam_plan is None:
        return _park(
            os.EX_CONFIG,
            "no_validated_chip_beam_plan",
            "chip-AEC requested but no validated chip beam plan is active "
            f"(variant={config.mic_variant} geometry={config.mic_geometry})",
        )
    logger.info(
        "starting: ref=%s@%d mic=%s@%d ch=%d->ch%d "
        "aec_out=udp://%s:%d @%d chip_beam_plan=%s chip_aec_primary=%s",
        f"udp:{config.outputd_ref_udp_port}",
        REF_RATE, config.mic_device, SAMPLE_RATE,
        MIC_CHANNELS, MIC_CHANNEL_INDEX,
        config.out_host, config.out_port, OUT_RATE,
        chip_beam_plan.plan_id,
        config.chip_aec_primary_leg,
    )
    if not config.chip_reference_pcm:
        return _park(
            os.EX_CONFIG,
            "chip_aec_without_chip_reference",
            "the chip-AEC carrier requires JASPER_OUTPUTD_CHIP_REF_PCM so "
            "outputd feeds XVF USB-IN",
        )

    try:
        validate_mic_device(config)
    except MicDeviceUnavailable as e:
        return _park(os.EX_NOINPUT, "mic_device_unavailable", str(e))

    def on_signal(signum, _frame):
        logger.info("received signal %d, shutting down", signum)
        _shutdown.set()
    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    ref_q: Queue[bytes] = Queue(maxsize=QUEUE_MAXSIZE)
    mic_q: Queue[bytes] = Queue(maxsize=QUEUE_MAXSIZE)
    # Filled by the same mic callback that fills mic_q, drained
    # independently by the loop for the "raw0" leg.
    raw0_q: Queue[bytes] = Queue(maxsize=QUEUE_MAXSIZE)
    chip_aec_qs: dict[str, Queue[bytes]] = {
        beam.token: Queue(maxsize=QUEUE_MAXSIZE) for beam in chip_beam_plan.legs
    }

    ref_t = threading.Thread(
        target=outputd_ref_udp_thread,
        args=(ref_q,),
        kwargs={
            "host": config.outputd_ref_udp_host,
            "port": config.outputd_ref_udp_port,
            "stats": _bridge_stats,
            "shutdown": _shutdown,
        },
        daemon=True,
    )
    mic_t = threading.Thread(
        target=mic_thread,
        args=(mic_q, raw0_q, chip_aec_qs, chip_beam_plan),
        kwargs={
            "mic_device": config.mic_device,
            "capture_latency": config.capture_latency,
            "stats": _bridge_stats,
            "shutdown": _shutdown,
        },
        daemon=True,
    )
    ref_t.start()
    mic_t.start()
    stats_t = threading.Thread(
        target=_bridge_stats_writer,
        args=(config.bridge_stats_path,),
        name="aec-bridge-stats",
        daemon=True,
    )
    stats_t.start()

    # Tier 1 of the resilience ladder, bumped after each successful frame in
    # `_aec_loop`: if the loop wedges (e.g. the mic InputStream stops
    # invoking its callback after a USB underrun on the XVF UAC2 capture),
    # the daemon stops patting, the unit's `WatchdogSec=` expires, and
    # systemd revives it. See jasper/platform/watchdog.py.
    heartbeat = Heartbeat(stale_threshold_sec=5.0, interval_sec=10.0)
    heartbeat.start()

    try:
        _aec_loop(
            ref_q,
            mic_q,
            heartbeat=heartbeat,
            raw0_q=raw0_q,
            chip_aec_qs=chip_aec_qs,
            chip_beam_plan=chip_beam_plan,
            chip_aec_primary_leg=config.chip_aec_primary_leg,
            config=config,
        )
    except BridgeStalled as e:
        logger.error("%s", e)
        _shutdown.set()
        return 1
    except Exception as e:  # noqa: BLE001
        logger.exception("aec loop crashed: %s", e)
        _shutdown.set()
        return 1
    finally:
        heartbeat.stop()
        _bridge_stats.write_snapshot(config.bridge_stats_path)
        ref_t.join(timeout=2)
        mic_t.join(timeout=2)
        stats_t.join(timeout=1)
    return 0


if __name__ == "__main__":
    sys.exit(main())
