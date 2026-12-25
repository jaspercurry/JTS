# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Cross-position band statistics.

:class:`BandSpread` states how far a cloud's positions disagree per octave band.

Pure computation: no I/O, no logging, no globals, no randomness, no product policy.
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from jasper.audio_measurement.band_ladders import OCTAVE_BAND_CENTERS_HZ as OCTAVE_BAND_CENTERS_HZ, OCTAVE_BANDS_HZ

MIN_BAND_BINS = 4


@dataclass(frozen=True)
class BandSpread:
    """Cross-position magnitude spread in one octave band — two numbers, two questions.

    ``sigma_db`` is the *level* spread: each position collapsed to one band level (linear
    power mean), then sample std dev (``ddof=1``) across positions — insensitive to comb
    structure by construction, since a band holds many comb periods. Large means the positions
    genuinely disagree about loudness (mic distance, gain, directivity), which averaging won't
    fix. ``max_sigma_db`` is the *structure* spread: the worst single bin's cross-position
    sigma, unsmoothed, riding comb nulls on purpose. ``max_sigma_db`` dwarfing ``sigma_db``
    means null-dominated at a few frequencies (decorrelation working); comparable means
    broadly noisy.
    """

    center_hz: float
    f_lo: float
    f_hi: float
    sigma_db: float
    max_sigma_db: float
    n_bins: int


def octave_bands_hz(
    grid_lo_hz: float, grid_hi_hz: float,
) -> tuple[tuple[float, float, float], ...]:
    """``(center, lo, hi)`` for every :data:`OCTAVE_BAND_CENTERS_HZ` band a grid
    spanning ``grid_lo_hz``..``grid_hi_hz`` reaches, clamped to that span.

    Edges are ``center / sqrt(2) .. center * sqrt(2)``, and a band the grid does
    not reach at all is omitted rather than returned empty. Public because the
    cross-position spread below and every reader that bands an answer AGAINST
    that spread must cut the spectrum at the same places.
    """
    bands = []
    for center, (low, high) in zip(OCTAVE_BAND_CENTERS_HZ, OCTAVE_BANDS_HZ):
        lo = max(low, grid_lo_hz)
        hi = min(high, grid_hi_hz)
        if lo < hi:
            bands.append((float(center), float(lo), float(hi)))
    return tuple(bands)


def _band_spread(freqs: np.ndarray, stacked: np.ndarray) -> tuple[BandSpread, ...]:
    """Octave-band cross-position spread from raw per-position curves. Deliberately
    **unsmoothed**: a band-power average gives the same statistic directly, without one
    ``smooth_fractional_octave`` pass per position. See :class:`BandSpread`."""
    if stacked.shape[0] < 2:
        return ()
    power = 10.0 ** (stacked / 10.0)
    per_bin_sigma = np.std(stacked, axis=0, ddof=1)
    bands: list[BandSpread] = []
    for center, lo, hi in octave_bands_hz(float(freqs[0]), float(freqs[-1])):
        mask = (freqs >= lo) & (freqs <= hi)
        n_bins = int(np.count_nonzero(mask))
        if n_bins < MIN_BAND_BINS:
            continue
        # One level per position: band energy in power, then dB.
        band_level_db = 10.0 * np.log10(np.mean(power[:, mask], axis=1))
        bands.append(
            BandSpread(
                center_hz=float(center),
                f_lo=float(freqs[mask][0]),
                f_hi=float(freqs[mask][-1]),
                sigma_db=float(np.std(band_level_db, ddof=1)),
                max_sigma_db=float(np.max(per_bin_sigma[mask])),
                n_bins=n_bins,
            )
        )
    return tuple(bands)
