# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""jasper-voice's wake detection on its one leg, the chip's cleaned beam.

Owns the detector, its refractory latch, the capture ring and the acoustic
condition, and turns a scored frame into at most one `WakeFire` per user
attempt. `WakeLoop` builds one at construction time, reads and writes its
public attributes directly, and owns everything a fire leads to — the
pre-roll freeze, the acquire buffer, peer arbitration, cues and the turn.
See ADR-0458.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass

from jasper.platform.log_event import log_event

from ..config import Config
from jasper.runtime.mic_capture import MicCapture
from jasper.playback_state.wake_condition_context import AMBIENT_FLOOR_DBFS, classify_condition
from jasper.service_state.wake_events import CAPTURE_POST_SEC, CAPTURE_PRE_SEC
from jasper.playback_state.wake_legs import LegSpec, by_token

logger = logging.getLogger("jasper.voice_daemon")

# Acoustic tail margin after the output owner has drained a turn.
WAKE_REFRACTORY_SEC = 0.2

# How often the WAKE loop recomputes the acoustic condition. Feeds the
# wake-event `condition_class` and the /state `idle_rms_dbfs` +
# `input_last_above_floor_at` columns — telemetry only, never the fire gate,
# which compares only `detector.threshold` (score_frame below). Recomputing
# ~1x/s rather than ~12x/s keeps the ring-noise-floor cost off the
# per-frame path; conditions — music starting, the room going quiet —
# change on a human timescale, so ~1 s is ample.
CONDITION_REFRESH_SEC = 1.0

# Wake-telemetry capture-ring depth, in frames. Sized to the
# (pre + post) capture window plus a safety margin: a 4 + 2 = 6 s window
# with ~2 s slack for the post-fire collection window, so a snapshot
# never runs off the end of the ring. Allocated at the run() wiring site
# and handed to the LegRuntime.
CAPTURE_RING_FRAMES = int(
    ((CAPTURE_PRE_SEC + CAPTURE_POST_SEC) * MicCapture.OUTPUT_RATE
     / MicCapture.OUTPUT_FRAME_SAMPLES) + 25
)


def _frame_rms_dbfs(frame) -> float | None:
    """Waveform RMS in dBFS for a single int16 mic frame.

    Cheap (≤80 µs per 1280-sample frame on Pi 5). Returns None on any
    error so callers fall through rather than crashing on a malformed
    frame.

    Reference: full-scale int16 is ±32768; RMS of full-scale sine
    ≈ 23170, so a -3 dBFS signal reads ~16384 RMS.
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
    """Ambient noise floor (dBFS) from a wake capture ring.

    A low percentile of the ring's per-frame RMS: the wake utterance is a
    minority of the ~6 s window, so the quieter frames approximate the room
    background. Returns None for an empty/absent ring or any error — telemetry
    must never break the wake fire path, and the caller treats None as
    "can't tell" (-> quiet).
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
    """Concatenate the last `n_frames` of the ring, or None when it is
    empty."""
    if not ring:
        return None
    # Fewer than n_frames early in startup, before the ring fills.
    take = min(len(ring), n_frames)
    frames = list(ring)[-take:]
    # Each frame is a numpy int16 array.
    return b"".join(f.tobytes() for f in frames)


class LegRuntime:
    """The wake leg's mic, detector and capture ring.

    ``shadow_vad`` is accepted and ignored: `jasper.voice.daemon_main` still
    passes it.
    """

    __slots__ = ("spec", "mic", "detector", "capture_ring")

    def __init__(self, spec, mic, detector, capture_ring, shadow_vad=None):
        del shadow_vad
        self.spec = spec
        self.mic = mic
        self.detector = detector
        self.capture_ring = capture_ring


def configured_wake_legs(
    cfg: Config,
    *,
    wake_detection_supported: bool = True,
) -> list[tuple[LegSpec, str]]:
    """The wake leg to build — the chip's cleaned beam ("on") on
    ``cfg.mic_device`` — or an empty plan.

    Pure (no I/O) so it is unit-testable; run() layers mic-open and
    AsyncExitStack lifecycle on top. The AEC reconciler owns making the
    device present, or parking voice.

    Two things produce an empty plan — a box with real voice input (a paired
    remote's button) but no always-listening stream to detect wake on:

    * the install profile does not grant ``Capability.WAKE_DETECTION``; the
      caller reads the marker and passes ``wake_detection_supported``, and
      ``Config`` stays env-only;
    * ``jasper-aec-reconcile`` published "no local mic" while an accessory
      offers a manual source (ADR-0217).

    Building the leg anyway would open a card that is not present,
    ``run()`` would re-raise ``InputDeviceUnavailable``, and the daemon would
    park before reaching the accessory sources (issue #2205).

    Both facts in the second case are read from their writers, never guessed:
    ``local_mic_present`` from ``jasper-aec-reconcile``, owner of the
    voice-input gate (``JASPER_LOCAL_MIC_PRESENT``) — ``Config`` defaults it
    to the literal ``"Array"`` and the reconciler writes a real candidate name
    on no-mic paths, so deriving it from ``cfg.mic_device`` misreads a real
    box; ``manual_mic_sources`` from ``jasper-accessory-reconcile``
    (``JASPER_MANUAL_MIC_SOURCES``).

    Only an explicit ``False`` drops the leg. ``None`` — the reconciler never
    ran, or did not resolve a custom device — keeps current behaviour, which
    keeps "this speaker has no room mic" distinguishable from "the room mic
    should be here and isn't": the second still raises and parks loudly rather
    than downgrading a mic-bearing speaker to push-to-talk.
    """
    if not wake_detection_supported:
        return []
    if cfg.local_mic_present is False and cfg.manual_mic_sources:
        return []
    return [(by_token("on"), cfg.mic_device)]


@dataclass(frozen=True)
class WakeFire:
    """One accepted wake, handed back to `WakeLoop` to turn into a turn.

    `at_monotonic` is the fire instant, taken before the telemetry work
    that follows it so the turn timeline's wake anchor is not skewed.
    `wake_event` is the `WakeTelemetry.on_fire` payload, absent when the
    caller asked for no event capture.
    """

    at_monotonic: float
    score: float
    rms_dbfs: float | None
    wake_event: dict | None


class WakeLegs:
    """The wake leg's detector, its refractory latch and its capture ring,
    turned into at most one `WakeFire` per user attempt."""

    def __init__(
        self,
        legs: "list[LegRuntime]",
        *,
        music_dbfs: Callable[[], float | None],
        mic_muted: Callable[[], bool],
    ) -> None:
        # None on a push-to-talk-only speaker: no always-listening
        # microphone, so `configured_wake_legs` planned no leg. Every read
        # site reachable in that mode is None-tolerant, and the ring still
        # gets a real deque so no reader special-cases it.
        self.on: LegRuntime | None = legs[0] if legs else None
        self.capture_ring_on = (
            self.on.capture_ring if self.on is not None
            else deque(maxlen=CAPTURE_RING_FRAMES)
        )
        self.condition_ctx = classify_condition(None, None)
        # Loop-clock timestamp of the last condition recompute; 0.0 forces
        # a refresh on the first WAKE frame.
        self.condition_refreshed_at: float = 0.0
        # Extended past every fire and past each turn's teardown, so the
        # detector cannot re-fire on the TTS tail.
        self.refractory_until: float = 0.0
        # last_wake_at is daemon-lifetime and never nulled.
        self.last_wake_at: float | None = None
        # Derived by refresh_condition; `session_status` reads these as None
        # while the mic is not feeding the refresh (muted or a measurement
        # hold), since the refresh stops ticking then.
        self.idle_rms_dbfs: float | None = None
        self.input_last_above_floor_at: float | None = None
        self._music_dbfs = music_dbfs
        self._mic_muted = mic_muted

    def reset_leg(self, source: str) -> None:
        """No-op for a source that is not the wake leg (a push-to-talk
        mic), which shares the caller's gap path."""
        if source != "on" or self.on is None:
            return
        self.on.detector.reset()
        self.capture_ring_on.clear()

    def clear_rings(self) -> None:
        self.capture_ring_on.clear()

    def snapshot(self, n_frames: int) -> bytes | None:
        """Snapshot the trailing wake-event window of the capture ring."""
        return _snapshot_ring(self.capture_ring_on, n_frames)

    def refresh_condition(self, now_loop: float) -> None:
        """Refresh the acoustic condition at
        most once per CONDITION_REFRESH_SEC, so the per-frame fire gate works
        off a ~1 s-fresh condition without paying the ring-noise-floor cost
        every frame."""
        if (now_loop - self.condition_refreshed_at) < CONDITION_REFRESH_SEC:
            return
        # Stamp the timer BEFORE the recompute so a persistent failure retries
        # at ~1 Hz (not every frame). Keep the recompute fail-soft: the wake
        # path must never break because of ancillary condition estimation.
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
        """Score one wake-leg frame: one `WakeFire` when the score crosses
        the detector's threshold outside the refractory window, else None."""
        # Refractory early-out before scoring: the previous wake's TTS may
        # still be bleeding into the mic.
        now_loop = asyncio.get_event_loop().time()
        if now_loop < self.refractory_until:
            return None

        # Keep the wake-event condition telemetry fresh (~1x/s). The
        # per-frame gate below never reads it — only detector.threshold does.
        self.refresh_condition(now_loop)

        if self.on is None:
            return None
        detector = self.on.detector
        score = detector.score_frame(frame)
        firing_threshold = detector.threshold
        if score < firing_threshold:
            return None

        # The caller extends this again once the fire has been served or
        # refused.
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
            # Tertiary tiebreaker for the peering ranking function. SNR would
            # rank better but needs rolling-noise-floor state nothing tracks;
            # the ranker falls through to RMS when SNR is missing.
            rms_dbfs=rms_dbfs,
            wake_event=wake_event,
        )
