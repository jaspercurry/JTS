# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The band a speaker curve's 0 dB is read from, and the edges a trusted span moves.

No flatness grade is computed. See ADR-0505.
"""
from __future__ import annotations

import math

import numpy as np
from numpy.typing import ArrayLike

from jasper.audio_measurement.response.band_ladders import SPEC_BAND_EDGES_HZ
from jasper.audio_measurement.response.series_stats import power_mean_db

# The LOW-MID spec band alone, so no band above 2 kHz is pooled into the zero its own
# level is stated against. See ADR-0194.
REFERENCE_BAND_HZ: tuple[float, float] = SPEC_BAND_EDGES_HZ[0]


def graded_lo_hz(f_lo_hz: float, trusted_floor_hz: float | None) -> float:
    """A band's lower edge, raised to the trusted floor; an absent or non-finite floor moves nothing."""
    if trusted_floor_hz is None or not math.isfinite(trusted_floor_hz):
        return float(f_lo_hz)
    return max(float(f_lo_hz), float(trusted_floor_hz))


def graded_hi_hz(f_hi_hz: float, trusted_ceiling_hz: float | None) -> float:
    """A band's upper edge, lowered to the trusted ceiling; an absent or non-finite ceiling moves nothing."""
    if trusted_ceiling_hz is None or not math.isfinite(trusted_ceiling_hz):
        return float(f_hi_hz)
    return min(float(f_hi_hz), float(trusted_ceiling_hz))


def reference_band_hz(trusted_floor_hz: float | None, trusted_ceiling_hz: float | None) -> tuple[float, float]:
    """:data:`REFERENCE_BAND_HZ` on the trusted span; empty (``lo >= hi``) when the span misses it."""
    lo_hz, hi_hz = REFERENCE_BAND_HZ
    return graded_lo_hz(lo_hz, trusted_floor_hz), graded_hi_hz(hi_hz, trusted_ceiling_hz)


def reference_level_db(
    freqs_hz: ArrayLike, magnitude_db: ArrayLike, lo_hz: float | None = None, hi_hz: float | None = None,
) -> float:
    """The curve's power mean over ``lo <= f < hi`` of :func:`reference_band_hz` on ``lo_hz``..``hi_hz``.

    Raises ``ValueError`` for a curve that is not two matching, non-empty, finite 1-D arrays on a
    strictly increasing axis, or that holds no bin of the band.
    """
    freqs = np.asarray(freqs_hz, dtype=np.float64)
    magnitude = np.asarray(magnitude_db, dtype=np.float64)
    if freqs.ndim != 1 or freqs.size == 0 or freqs.shape != magnitude.shape:
        raise ValueError(f"a curve needs matching, non-empty 1-D arrays (got {freqs.shape} and {magnitude.shape})")
    if not (np.all(np.isfinite(freqs)) and np.all(np.isfinite(magnitude)) and np.all(np.diff(freqs) > 0.0)):
        raise ValueError("a curve needs finite values on a strictly increasing axis")
    lo, hi = reference_band_hz(lo_hz, hi_hz)
    inside = (freqs >= lo) & (freqs < hi)
    if not inside.any():
        raise ValueError(f"the curve holds no bin of the reference band {lo:g}-{hi:g} Hz")
    return power_mean_db(magnitude[inside])
