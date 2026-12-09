# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The AEC bridge's near-end capture thread.

The XVF3800 chip stream is opened here, and the 16 kHz mono int16 frames it
yields are published onto the queues `_aec_loop` drains. Capture geometry and
the queue-drop accounting sit behind this one surface.

The process-wide `BridgeStats` the thread counts into arrives as an argument,
the way the reference transport takes its own, and the shutdown signal and the
device settings arrive from the caller that owns them.
"""
from __future__ import annotations

from queue import Full, Queue
import threading
import time
from typing import Optional

import numpy as np

from jasper.platform.log_event import log_event
from jasper.aec.bridge_telemetry import (
    DropLogDebouncer,
    BridgeStats,
    logger,
)
from ..mics import xvf3800 as _mic_profile

# `sounddevice` is imported where a capture device is opened, not here, so
# importing this module costs no PortAudio. tests/test_lazy_imports.py pins it.

# 320 samples @ 16 kHz = one 20 ms capture block.
FRAME_SAMPLES = 320
SAMPLE_RATE = 16000

# Capture geometry for the mic. The device name is a PortAudio substring
# match — NOT an ALSA pcm string: PortAudio enumerates ALSA cards by card
# description, not `hw:CARD=` syntax. The default matches
# "Array: USB Audio (hw:N,0)" on the legacy square firmware and
# "L16K6Ch: USB Audio (hw:N,0)" on the Flex linear firmware.
MIC_CHANNELS = _mic_profile.RECOMMENDED_CAPTURE_CHANNELS
MIC_CHANNEL_INDEX = _mic_profile.MIC_CHANNEL_INDEX


def mic_thread(
    mic_q: Queue,
    raw0_q: Optional[Queue] = None,
    chip_aec_qs: Optional[dict[str, Queue]] = None,
    chip_beam_plan: _mic_profile.ChipBeamPlan | None = None,
    *,
    mic_device: str,
    capture_latency: str,
    stats: BridgeStats,
    shutdown: threading.Event,
) -> None:
    """Capture 16 kHz 6-ch from the XVF chip, pluck channel
    MIC_CHANNEL_INDEX and push mono int16 frames into `mic_q`.

    In chip-AEC mode `SHF_BYPASS=0` with `OP_L/R=[7,0]/[7,1]` makes channels
    0/1 the fixed 150°/210° ASR beams; `SHF_BYPASS=1` (aec-init's bypass
    after a deferred or failed bring-up) makes them raw-ish.

    When `raw0_q` is provided, channel 2 (raw mic 0, no chip DSP) is ALSO
    extracted onto that queue for the "raw0" leg. Independent queue and
    extraction so a backlog on one cannot stall the other.
    """
    mic_drop_log = DropLogDebouncer()

    def cb(indata, frames, time_info, status):
        if status:
            logger.debug("mic status: %s", status)
        if shutdown.is_set():
            return
        mono = indata[:, MIC_CHANNEL_INDEX].astype(np.int16, copy=True)
        try:
            mic_q.put_nowait(mono.tobytes())
        except Full:
            stats.inc_nested("queue_drops", "mic")
            if outcome := mic_drop_log.record(time.monotonic()):
                drops, window_sec = outcome
                logger.warning(
                    "mic queue full, dropped %d frames in last %.1fs",
                    drops, window_sec,
                )
        if raw0_q is not None:
            # Channel 2 = raw mic 0 ADC output, bypassing the chip's
            # BF/NS/AGC/HPF. `copy=True` so the slice does not share backing
            # storage with `indata`, which sounddevice reuses.
            raw0 = indata[:, 2].astype(np.int16, copy=True)
            try:
                raw0_q.put_nowait(raw0.tobytes())
            except Full:
                # Observational leg: drop quietly rather than flood the
                # journal during a stall the mic_q path already reports.
                stats.inc_nested("queue_drops", "raw0")
                pass
        if chip_aec_qs and chip_beam_plan:
            for beam in chip_beam_plan.legs:
                q = chip_aec_qs.get(beam.token)
                if q is None:
                    continue
                pcm = indata[:, beam.channel_index].astype(np.int16, copy=True)
                try:
                    q.put_nowait(pcm.tobytes())
                except Full:
                    stats.inc_nested("queue_drops", "chip")
                    pass

    input_stream_kwargs = dict(
        device=mic_device, samplerate=SAMPLE_RATE, channels=MIC_CHANNELS,
        dtype="int16", blocksize=FRAME_SAMPLES, callback=cb,
    )
    if capture_latency:
        input_stream_kwargs["latency"] = (
            "low"
            if capture_latency == "low"
            else float(capture_latency)
        )
    import sounddevice as sd  # Pi-side dep, lazy — see module top.

    with sd.InputStream(**input_stream_kwargs) as stream:
        log_event(
            logger,
            "aec.mic_stream_latency",
            latency_s=stream.latency,
            requested_latency=capture_latency or "default",
            samplerate=int(stream.samplerate),
            blocksize=int(stream.blocksize),
        )
        stats.set_capture_stream(
            sample_rate_hz=int(stream.samplerate),
            block_frames=int(stream.blocksize),
            input_latency_seconds=float(stream.latency),
        )
        shutdown.wait()
