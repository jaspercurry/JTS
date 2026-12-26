# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Low-level signal helpers shared by every analysis phase."""

from __future__ import annotations

import math
from typing import TYPE_CHECKING

import numpy as np

from jasper.audio_measurement.mic import calibration as calibration_mod
from jasper.audio_measurement.program_analysis.model import (
    ANALYSIS_NFFT, CLIP_ABS_THRESHOLD, CLIP_RUN_SAMPLES, DBFS_FLOOR, WITNESS_BAND_FLOOR_HZ,
)
from jasper.audio_measurement.response import gating
from jasper.audio_measurement.response.alignment import cross_correlation_alignment, parabolic_peak
from jasper.audio_measurement.response.series_stats import SILENT_BAND_DB, power_mean_db
from jasper.audio_measurement.stimulus.program import ProgramSegment

if TYPE_CHECKING:
    from jasper.audio_measurement.mic.calibration import CalibrationCurve


def _above_modal_tails_hz(sweep: ProgramSegment) -> tuple[float, float] | None:
    """A sweep's band above :data:`WITNESS_BAND_FLOOR_HZ`; ``None`` when it stops below it."""
    assert sweep.f1_hz is not None and sweep.f2_hz is not None
    low = max(WITNESS_BAND_FLOOR_HZ, sweep.f1_hz)
    return (low, sweep.f2_hz) if low < sweep.f2_hz else None


def _peak_dbfs(x: np.ndarray) -> float:
    if x.size == 0:
        return DBFS_FLOOR
    peak = float(np.max(np.abs(x)))
    if peak <= 0 or not math.isfinite(peak):
        return DBFS_FLOOR
    return max(DBFS_FLOOR, 20.0 * math.log10(peak))


def _has_clipped_run(
    x: np.ndarray, *, threshold: float = CLIP_ABS_THRESHOLD, run: int = CLIP_RUN_SAMPLES
) -> bool:
    if x.size < run:
        return False
    at_fs = np.abs(x) >= threshold
    if not bool(np.any(at_fs)):
        return False
    count = 0
    for flag in at_fs:
        if flag:
            count += 1
            if count >= run:
                return True
        else:
            count = 0
    return False


def _locate(
    capture: np.ndarray,
    stimulus: np.ndarray,
    *,
    sample_rate: int,
    max_capture_s: float,
):
    return cross_correlation_alignment(
        capture,
        stimulus,
        sample_rate=sample_rate,
        max_capture_s=max_capture_s,
    )


def _analytic_envelope(x: np.ndarray) -> np.ndarray:
    return gating.analytic_envelope(x)


def _subsample_separation(
    capture: np.ndarray,
    arrival_a: int,
    arrival_b: int,
    length: int,
) -> float:
    """Sub-sample separation ``arrival_b − arrival_a`` of two identical stimuli.

    Same stimulus + same room IR, so the cross-correlation peak is sharp; it is
    refined on the analytic envelope (Gamper's repeat-ratio idea).
    """
    from scipy.signal import correlate

    a = np.asarray(capture[arrival_a:arrival_a + length], dtype=np.float64)
    b = np.asarray(capture[arrival_b:arrival_b + length], dtype=np.float64)
    n = min(a.size, b.size)
    if n < 8:
        return float(arrival_b - arrival_a)
    a, b = a[:n] - a[:n].mean(), b[:n] - b[:n].mean()
    corr = correlate(b, a, mode="full", method="fft")
    env = _analytic_envelope(corr)
    peak = int(np.argmax(env))
    refined = parabolic_peak(env, peak)
    lag = refined - (n - 1)  # b ≈ a shifted right by lag
    return float((arrival_b - arrival_a) + lag)


def _complex_tf(
    ir: np.ndarray,
    sample_rate: int,
    *,
    calibration: "CalibrationCurve | None",
):
    """Complex TF of an IR on the :data:`ANALYSIS_NFFT` grid, with the mic cal folded in (real)."""
    freqs = np.fft.rfftfreq(ANALYSIS_NFFT, d=1.0 / sample_rate)
    H = np.fft.rfft(ir, n=ANALYSIS_NFFT)
    if calibration is not None:
        correction_db = calibration_mod.apply_calibration_curve(
            freqs, np.zeros_like(freqs), calibration
        )
        H = H * np.power(10.0, correction_db / 20.0)
    return freqs.astype(np.float64), H


def _band_average_db(freqs: np.ndarray, magnitude_db: np.ndarray, lo: float, hi: float) -> float:
    mask = (freqs >= lo) & (freqs <= hi)
    if not np.any(mask):
        raise ValueError("overlap band has no frequency bins")
    return power_mean_db(magnitude_db[mask], SILENT_BAND_DB)
