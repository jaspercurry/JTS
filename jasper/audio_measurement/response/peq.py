# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Greedy peak-fit parametric-EQ designer for the modal range.

The defaults follow the known-good REW workflow for room modes. Each filter
maps 1:1 to a CamillaDSP ``Biquad {type: Peaking, freq, q, gain}``; biquad
coefficients are CamillaDSP's job at config-load time, not this module's.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np

from jasper.audio_measurement.response.room_boundary import ROOM_BOUNDARY_DEFAULT_HZ, ROOM_FLOOR_HZ


#: Below this magnitude a filter is cosmetic and is not placed, dB.
MIN_FILTER_GAIN_DB: float = 0.5


@dataclass(frozen=True)
class PEQ:
    freq: float    # Hz — the bell's center frequency
    q: float       # quality factor; ~1 ≈ octave wide, ~8 ≈ 1/8 oct
    gain: float    # dB — negative = cut, positive = boost


def bell_half_width_oct(q: float) -> float:
    """RBJ peaking half-gain width: from the center to one side."""
    return math.asinh(1.0 / (2.0 * max(q, 1e-3))) / math.log(2.0)


def _bell_response_db(
    eval_freqs: np.ndarray,
    fc: float,
    q: float,
    gain_db: float,
) -> np.ndarray:
    """Approximate magnitude response of a peaking bell, in dB: a Lorentzian in
    log-frequency whose half-gain width matches the biquad CamillaDSP realizes.
    The far skirts stay an approximation; the half-width is what the greedy
    residual subtraction needs to pick a sensible next peak.
    """
    if fc <= 0:
        return np.zeros_like(eval_freqs)
    omega = eval_freqs / fc
    safe = np.where(omega > 0, omega, 1.0)
    delta_oct = np.log2(safe)
    bw = bell_half_width_oct(q)
    response = gain_db / (1.0 + (delta_oct / bw) ** 2)
    response[omega <= 0] = 0.0
    return response


def _estimate_q(
    band_freqs: np.ndarray,
    band_residual_db: np.ndarray,
    peak_idx: int,
    *,
    q_min: float,
    q_max: float,
) -> float:
    """Q from the -3 dB width around a peak; 2.0 (~half-octave) when the peak is under
    3 dB and the -3 dB rule does not apply.
    """
    peak_db = band_residual_db[peak_idx]
    abs_peak = abs(peak_db)
    if abs_peak < 3.0:
        return float(np.clip(2.0, q_min, q_max))

    threshold = abs_peak - 3.0
    n = len(band_residual_db)

    lower = peak_idx
    while lower > 0 and abs(band_residual_db[lower]) > threshold:
        lower -= 1
    upper = peak_idx
    while upper < n - 1 and abs(band_residual_db[upper]) > threshold:
        upper += 1

    f_lower = band_freqs[lower]
    f_upper = band_freqs[upper]
    bandwidth = f_upper - f_lower
    fc = band_freqs[peak_idx]

    if bandwidth <= 0:
        return float(np.clip(4.0, q_min, q_max))
    return float(np.clip(fc / bandwidth, q_min, q_max))


def design_peq(
    measured_db: np.ndarray,
    target_db: np.ndarray,
    freqs: np.ndarray,
    *,
    f_low: float = ROOM_FLOOR_HZ,
    f_high: float = ROOM_BOUNDARY_DEFAULT_HZ,
    max_filters: int = 5,
    max_cut_db: float | np.ndarray = -10.0,
    max_boost_db: float | np.ndarray = 3.0,
    cuts_only: bool = True,
    flatness_target_db: float = 1.0,
    q_min: float = 1.0,
    q_max: float = 8.0,
    min_filter_gain_db: float = MIN_FILTER_GAIN_DB,
    leave: np.ndarray | None = None,
    left: list[PEQ] | None = None,
) -> list[PEQ]:
    """Greedy peak-fit PEQ designer.

    ``measured_db`` / ``target_db`` are dB on the strictly increasing ``freqs``
    grid. ``max_cut_db`` and ``max_boost_db`` are each either a scalar per-filter
    bound or a per-bin envelope on ``freqs``.

    ``leave`` marks bins no filter may be centred on. A peak there gets the filter the loop would
    place uncapped: it is applied to the residual, appended to ``left``, never returned and never counted against
    ``max_filters``, so the search goes on past it.

    Returns the PEQs in the order they were added (largest impact first).
    """
    if len(measured_db) != len(target_db) or len(measured_db) != len(freqs):
        raise ValueError(
            f"length mismatch: measured={len(measured_db)} "
            f"target={len(target_db)} freqs={len(freqs)}"
        )
    if f_high <= f_low:
        raise ValueError(f"f_high ({f_high}) must be > f_low ({f_low})")
    max_cut_is_array = isinstance(max_cut_db, np.ndarray)
    if max_cut_is_array and max_cut_db.shape != np.shape(freqs):
        raise ValueError(
            f"max_cut_db array shape {max_cut_db.shape} does not match "
            f"freqs shape {np.shape(freqs)}"
        )
    max_boost_is_array = isinstance(max_boost_db, np.ndarray)
    if max_boost_is_array and max_boost_db.shape != np.shape(freqs):
        raise ValueError(
            f"max_boost_db array shape {max_boost_db.shape} does not match "
            f"freqs shape {np.shape(freqs)}"
        )

    band_mask = (freqs >= f_low) & (freqs <= f_high)
    if not band_mask.any():
        return []

    residual = (measured_db - target_db).astype(np.float64).copy()
    peqs: list[PEQ] = []

    band_freqs = freqs[band_mask]
    band_leave = None if leave is None else np.asarray(leave, dtype=bool)[band_mask]

    # A left peak's own filter brings its bin to zero for good (cuts only lower the residual): one per bin at most.
    # That holds for cuts only; no caller passes ``leave`` to a search that may boost.
    for _ in range(max_filters + (0 if band_leave is None else int(band_leave.sum()))):
        if len(peqs) == max_filters:
            break
        band_residual = residual[band_mask]

        if cuts_only:
            search = np.where(band_residual > 0, band_residual, 0.0)
        else:
            search = np.abs(band_residual)
        peak_idx = int(np.argmax(search))
        peak_db = float(band_residual[peak_idx])

        # Both, because RMS alone would miss a sharp narrow mode.
        rms = float(np.sqrt(np.mean(band_residual ** 2)))
        if rms < flatness_target_db and abs(peak_db) < flatness_target_db * 2:
            break

        if cuts_only and peak_db <= 0:
            break
        if abs(peak_db) < min_filter_gain_db:
            break

        peak_freq = float(band_freqs[peak_idx])
        q_est = _estimate_q(
            band_freqs, band_residual, peak_idx,
            q_min=q_min, q_max=q_max,
        )

        if band_leave is not None and band_leave[peak_idx]:
            residual = residual + _bell_response_db(freqs, peak_freq, q_est, -peak_db)
            if left is not None:
                left.append(PEQ(freq=peak_freq, q=q_est, gain=-peak_db))
            continue

        cut_floor = (
            float(np.interp(peak_freq, freqs, max_cut_db))
            if max_cut_is_array else max_cut_db
        )
        boost_ceiling = (
            float(np.interp(peak_freq, freqs, max_boost_db))
            if max_boost_is_array else max_boost_db
        )

        proposed = -peak_db
        if cuts_only:
            gain_db = float(np.clip(proposed, cut_floor, 0.0))
        else:
            gain_db = float(np.clip(proposed, cut_floor, boost_ceiling))

        if abs(gain_db) < min_filter_gain_db:
            break

        peq = PEQ(freq=peak_freq, q=q_est, gain=gain_db)
        peqs.append(peq)

        bell = _bell_response_db(freqs, peak_freq, q_est, gain_db)
        residual = residual + bell

    return peqs


def predicted_response(
    peqs: list[PEQ],
    freqs: np.ndarray,
) -> np.ndarray:
    """The dB shift the PEQ chain applies at each frequency."""
    if not peqs:
        return np.zeros_like(freqs, dtype=np.float64)
    out = np.zeros_like(freqs, dtype=np.float64)
    for peq in peqs:
        out += _bell_response_db(freqs, peq.freq, peq.q, peq.gain)
    return out
