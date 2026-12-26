# SPDX-FileCopyrightText: 2026 Jasper Curry
# SPDX-License-Identifier: Apache-2.0

"""The one driver-timing estimator: the fit of the predicted sum to the measured sum (ADR-0464).

Pure math: it returns numbers; the caller decides what to commit.
"""

from __future__ import annotations

import functools
import math
from typing import Callable

import numpy as np
from scipy.optimize import minimize_scalar

from jasper.audio_measurement.program_analysis.model import (
    ALIGNMENT_FLATNESS_MAX_STEPS, ALIGNMENT_FLATNESS_SPAN_PERIODS, ALIGNMENT_FLATNESS_STEP_US, RepeatFit,
    SummedAlignmentReference, SummedFit,
)
from jasper.audio_measurement.program_analysis.response import predicted_branch_sum, summed_model_residual_delay_us
from jasper.audio_measurement.response import magnitude as analysis

Score = Callable[[int, float], float]

#: Both sums are smoothed over 1/6 octave before they are compared.
SMOOTHING_FRACTION = 6


def alignment_delay_grid(fc_hz, anchor_delay_us, seed_delay_us, delay_bounds_us):
    span_us = ALIGNMENT_FLATNESS_SPAN_PERIODS * 1e6 / fc_hz
    n_steps = max(1, min(int(round(span_us / ALIGNMENT_FLATNESS_STEP_US)),
                         ALIGNMENT_FLATNESS_MAX_STEPS))
    step_us = span_us / n_steps
    grid = [anchor_delay_us + i * step_us for i in range(-n_steps, n_steps + 1)]
    if delay_bounds_us is not None:
        lo_us, hi_us = sorted(abs(float(b)) for b in delay_bounds_us)
        grid = [d for d in grid if lo_us <= abs(d) <= hi_us]
    return [*grid, seed_delay_us], step_us if grid else 0.0


def summed_fit_comparator(W, T, reference, band_hz, anchor_delay_us) -> Score:
    """``W`` and ``T`` are on ``reference.freqs_hz``: every analysis FFT is :data:`ANALYSIS_NFFT` points."""
    # A 1/N-octave box has half-width 1/(2N) octaves. Retain its edge samples.
    radius = 2 ** (0.5 / SMOOTHING_FRACTION)
    lo, hi = band_hz
    axis = reference.freqs_hz
    mask = (axis >= lo / radius) & (axis <= hi * radius)
    axis, W, T = axis[mask], W[mask], T[mask]
    band = (axis >= lo) & (axis <= hi)
    if not np.any(band):
        raise ValueError("the timing fit's band has no frequency bins")
    measured = analysis.smooth_fractional_octave(axis, reference.magnitude_db[mask], SMOOTHING_FRACTION)[band]
    # smooth_fractional_octave's boxes, read in band only: the search scores thousands of delays (#6227).
    first, last = analysis.fractional_octave_windows(axis, axis[band], SMOOTHING_FRACTION)

    # The pooled fit and each repeat's fit revisit the same delays.
    @functools.cache
    def score(sign, delay):
        predicted = predicted_branch_sum(
            W, T, 0.0, 0.0, sign, freqs_hz=axis,
            residual_delay_us=summed_model_residual_delay_us(anchor_delay_us, delay),
        )
        prefix = np.concatenate(([0.0], np.cumsum(predicted.real ** 2 + predicted.imag ** 2)))
        smoothed = 10 * np.log10(np.maximum((prefix[last] - prefix[first]) / (last - first), 1e-12))
        # Mean-centred: a gain difference (microphone, session volume) is no timing error.
        error = measured - smoothed
        error -= float(np.mean(error))
        return float(np.sqrt(np.mean(error ** 2)))

    return score


def fit_summed_alignment(
    freqs: np.ndarray, W: np.ndarray, T: np.ndarray, *,
    reference: SummedAlignmentReference, band_hz: tuple[float, float], woofer_role: str, tweeter_role: str,
    fc_hz: float, anchor_delay_us: float, seed_delay_us: float,
    delay_bounds_us: tuple[float, float] | None,
    repeats: tuple[tuple[np.ndarray, np.ndarray], ...] = (),
    saved: tuple[int, float] | None = None,
) -> SummedFit:
    """Fit (polarity, delay) of each driver repeat against each summed capture, and of them pooled.

    ``anchor_delay_us`` is the frame the branch transfer functions are referenced to;
    the coarse grid spans one period at ``fc_hz`` around it, plus ``seed_delay_us``.
    ``saved`` is a ``(polarity_sign, delay_us)`` pair to score as well.
    """
    scores = [summed_fit_comparator(
        w * summed.response_by_role[woofer_role](freqs),
        t * summed.response_by_role[tweeter_role](freqs), summed, band_hz, anchor_delay_us,
    ) for summed in (reference, *reference.repeat_responses) for w, t in ((W, T), *repeats)]

    def score(sign, delay):
        return float(np.sqrt(np.mean([evaluate(sign, delay) ** 2 for evaluate in scores])))

    def spread(values):
        return max(values) - min(values) if len(values) > 1 else None

    grid, step = alignment_delay_grid(fc_hz, anchor_delay_us, seed_delay_us, delay_bounds_us)
    grid = sorted(set(grid))
    lower, upper = (0.0, math.inf) if delay_bounds_us is None else sorted(abs(float(b)) for b in delay_bounds_us)

    def fit(evaluate, sign):
        values = {d: evaluate(sign, d) for d in grid}
        center = min(values, key=values.__getitem__)
        radius = 1e6 / fc_hz
        extension = np.arange(center - radius, center + radius + step / 2, step) if step else np.empty(0)
        # arange lands ulps off the grid's own points; such a twin would be its grid point's
        # bracket neighbour, and rounding would pick which side of a minimum is refined (#6227).
        extension = extension[np.abs(np.subtract.outer(extension, grid)).min(axis=1) > 1e-6]
        bracket = [d for d in sorted({*grid, *extension}) if abs(d - center) <= radius and lower <= abs(d) <= upper]
        for d in bracket:
            if d not in values:
                values[d] = evaluate(sign, d)
        # Refine every local minimum; coarse quantization can reorder adjacent lobes.
        for i, d in enumerate(bracket):
            lo, hi = bracket[max(0, i - 1)], bracket[min(len(bracket) - 1, i + 1)]
            if (lo == hi or values[d] > min(values[lo], values[hi])
                    or values[d] == values[lo] == values[hi] or (lower > 0 and lo < 0 < hi)):
                continue
            optimum = minimize_scalar(lambda d: evaluate(sign, d), bounds=(lo, hi), method="bounded", options={"xatol": .1}).x
            for refined in (math.floor(optimum), math.ceil(optimum)):
                if lo <= refined <= hi:
                    values[refined] = evaluate(sign, refined)
        return min(values.items(), key=lambda item: item[1])

    minima = {sign: fit(score, sign) for sign in (1, -1)}
    sign = min(minima, key=lambda sign: minima[sign][1])
    delay, rms = minima[sign]
    repeat_fits = [{polarity: fit(evaluate, polarity) for polarity in (1, -1)} for evaluate in scores]
    kept = tuple(RepeatFit(result[sign][0], min(result, key=lambda polarity: result[polarity][1]), result[sign][1])
                 for result in repeat_fits)
    return SummedFit(
        delay, sign, rms, minima[-sign][1] - rms, (float(band_hz[0]), float(band_hz[1])), kept,
        repeat_spread_us=spread([repeat.delay_us for repeat in kept]),
        repeat_spread_db=spread([repeat.residual_rms_db for repeat in kept]),
        saved_residual_rms_db=score(*saved) if saved else None,
        saved_repeat_noise_db=spread([evaluate(*saved) for evaluate in scores]) if saved else None,
    )
