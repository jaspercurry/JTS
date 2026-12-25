# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""jasper-voice's wake detection on its one leg. See ADR-0458."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass

from jasper.platform.log_event import log_event

from .config import Config
from jasper.voice.mic_capture import MicCapture
from jasper.voice.wake_condition_context import AMBIENT_FLOOR_DBFS, classify_condition
from jasper.voice.wake_events import CAPTURE_POST_SEC, CAPTURE_PRE_SEC
from jasper.aec.wake_ports import ON_LEG, LegSpec

logger = logging.getLogger(__name__)

# Acoustic tail margin after the output owner has drained a turn.
WAKE_REFRACTORY_SEC = 0.2

# Telemetry only (`condition_class`, the /state levels), never the fire gate.
# ~1x/s instead of ~12x/s keeps the noise-floor cost off the per-frame path.
CONDITION_REFRESH_SEC = 1.0

# 25 frames are ~2 s of slack for the post-fire collection window, so a
# snapshot never runs off the end of the ring.
CAPTURE_RING_FRAMES = int(
    ((CAPTURE_PRE_SEC + CAPTURE_POST_SEC) * MicCapture.OUTPUT_RATE
     / MicCapture.OUTPUT_FRAME_SAMPLES) + 25
)


def _frame_rms_dbfs(frame) -> float | None:
    """RMS in dBFS of one int16 mic frame, or None on any error.

    ≤80 µs per 1280-sample frame on a Pi 5. 0 dBFS is RMS 32768, so a
    full-scale sine reads -3.
    """
    try:
        import numpy as _np  # local — keep module import cheap
        arr = _np.asarray(frame, dtype=_np.float32)
        if arr.size == 0:
            return None
        rms = float(_np.sqrt(_np.mean(arr * arr)))
        if rms <= 0.0:
            return -120.0  # digital silence floor
        return 20.0 * _np.log10(rms / 32768.0)
    except Exception:  # noqa: BLE001
        return None


def _ring_noise_floor_dbfs(ring, *, percentile: float = 25.0) -> float | None:
    """Ambient noise floor from a wake capture ring.

    A low percentile of the per-frame RMS: the wake utterance is a minority of
    the ring, so the quieter frames approximate the room. None for an empty
    ring or any error: telemetry must never break the wake fire path.
    """
    if not ring:
        return None
    try:
        import numpy as _np  # local — keep module import cheap
        levels = [r for f in ring if (r := _frame_rms_dbfs(f)) is not None]
        if not levels:
            return None
        return float(_np.percentile(levels, percentile))
    except Exception:  # noqa: BLE001
        return None


def _snapshot_ring(ring: deque, n_frames: int) -> bytes | None:
    if not ring:
        return None
    take = min(len(ring), n_frames)
    frames = list(ring)[-take:]
    return b"".join(f.tobytes() for f in frames)


class LegRuntime:
    __slots__ = ("spec", "mic", "detector", "capture_ring")

    def __init__(self, spec, mic, detector, capture_ring):
        self.spec = spec
        self.mic = mic
        self.detector = detector
        self.capture_ring = capture_ring


def configured_wake_legs(
    cfg: Config,
    *,
    wake_detection_supported: bool = True,
) -> list[tuple[LegSpec, str]]:
    """The wake leg to build ("on", on ``cfg.mic_device``), or an empty plan.

    Empty when the install profile does not grant
    ``Capability.WAKE_DETECTION``, or when ``jasper-aec-reconcile`` published
    "no local mic" and an accessory offers a manual source (ADR-0217).
    Building the leg anyway would open a card that is not present, and the
    daemon would park before it reached the accessory sources (issue #2205).

    ``local_mic_present`` is never derived from ``cfg.mic_device``: the
    reconciler writes a real candidate name on no-mic paths. Only an explicit
    ``False`` drops the leg. ``None`` (the reconciler never ran, or did not
    resolve a custom device) keeps it, so "the room mic should be here and
    isn't" still raises and parks loudly.
    """
    if not wake_detection_supported:
        return []
    if cfg.local_mic_present is False and cfg.manual_mic_sources:
        return []
    return [(ON_LEG, cfg.mic_device)]


@dataclass(frozen=True)
class WakeFire:
    """`at_monotonic` is taken before the telemetry work that follows, so the
    turn timeline's wake anchor is not skewed. `wake_event` is the
    `WakeTelemetry.on_fire` payload.
    """

    at_monotonic: float
    score: float
    rms_dbfs: float | None
    wake_event: dict | None


class WakeLegs:
    """Detector, refractory latch and capture ring of the wake leg: at most
    one `WakeFire` per user attempt."""

    def __init__(
        self,
        legs: "list[LegRuntime]",
        *,
        music_dbfs: Callable[[], float | None],
        mic_muted: Callable[[], bool],
    ) -> None:
        # None on a push-to-talk-only speaker. The ring still gets a real
        # deque, so no reader special-cases it.
        self.on: LegRuntime | None = legs[0] if legs else None
        self.capture_ring_on = (
            self.on.capture_ring if self.on is not None
            else deque(maxlen=CAPTURE_RING_FRAMES)
        )
        self.condition_ctx = classify_condition(None, None)
        # Loop clock; 0.0 forces a refresh on the first WAKE frame.
        self.condition_refreshed_at: float = 0.0
        # Extended past every fire and past each turn's teardown, so the
        # detector cannot re-fire on the TTS tail.
        self.refractory_until: float = 0.0
        # last_wake_at is daemon-lifetime and never nulled.
        self.last_wake_at: float | None = None
        self.idle_rms_dbfs: float | None = None
        self.input_last_above_floor_at: float | None = None
        self._music_dbfs = music_dbfs
        self._mic_muted = mic_muted

    def reset_leg(self, source: str) -> None:
        """No-op for a push-to-talk source, which shares the caller's gap path."""
        if source != "on" or self.on is None:
            return
        self.on.detector.reset()
        self.capture_ring_on.clear()

    def clear_rings(self) -> None:
        self.capture_ring_on.clear()

    def snapshot(self, n_frames: int) -> bytes | None:
        return _snapshot_ring(self.capture_ring_on, n_frames)

    def refresh_condition(self, now_loop: float) -> None:
        if (now_loop - self.condition_refreshed_at) < CONDITION_REFRESH_SEC:
            return
        # Stamped first, so a persistent failure retries at ~1 Hz, not on every
        # frame.
        self.condition_refreshed_at = now_loop
        try:
            noise_floor_dbfs = _ring_noise_floor_dbfs(self.capture_ring_on)
            self.condition_ctx = classify_condition(
                music_dbfs=self._music_dbfs(),
                noise_floor_dbfs=noise_floor_dbfs,
            )
            self.idle_rms_dbfs = noise_floor_dbfs
            if noise_floor_dbfs is not None and noise_floor_dbfs > AMBIENT_FLOOR_DBFS:
                self.input_last_above_floor_at = time.time()
        except Exception:  # noqa: BLE001
            # Keep the last good condition: an unguarded raise here would
            # propagate out of the frame loop and stop wake detection.
            pass

    def score_frame(
        self,
        frame,
        *,
        capture_event: bool = False,
    ) -> WakeFire | None:
        # Before scoring: the previous wake's TTS may still bleed into the mic.
        now_loop = asyncio.get_event_loop().time()
        if now_loop < self.refractory_until:
            return None

        self.refresh_condition(now_loop)

        if self.on is None:
            return None
        detector = self.on.detector
        score = detector.score_frame(frame)
        firing_threshold = detector.threshold
        if score < firing_threshold:
            return None

        # The caller extends this once the fire has been served or refused.
        self.refractory_until = now_loop + WAKE_REFRACTORY_SEC
        fire_at_monotonic = time.monotonic()
        # openWakeWord's prediction smoothing keeps recent-activation state
        # across calls; without a reset the post-fire baseline stays
        # elevated and music vocals or TTS-tail bleed can false-fire on the
        # next listening window.
        detector.reset()
        log_event(
            logger,
            "wake.detected",
            leg="on",
            score_on=f"{score:.2f}",
            threshold=f"{firing_threshold:.2f}",
        )
        # Marks the wake pipeline alive even if this attempt isn't served.
        self.last_wake_at = time.time()

        rms_dbfs = _frame_rms_dbfs(frame)
        wake_event = None
        if capture_event:
            wake_event = dict(
                score=score,
                mic_rms_dbfs=rms_dbfs,
                firing_threshold=firing_threshold,
                condition=self.condition_ctx,
                mic_muted=self._mic_muted(),
            )
        return WakeFire(
            at_monotonic=fire_at_monotonic,
            score=score,
            # A tiebreaker of the peering rank. SNR would rank better, but
            # nothing tracks a rolling noise floor.
            rms_dbfs=rms_dbfs,
            wake_event=wake_event,
        )
