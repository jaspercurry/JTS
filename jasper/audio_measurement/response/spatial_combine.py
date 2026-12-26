# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Cross-position band statistics."""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from jasper.audio_measurement.response.band_ladders import octave_bands_hz
from jasper.audio_measurement.response.series_stats import power_mean_across_db

MIN_BAND_BINS = 4


@dataclass(frozen=True)
class BandSpread:
    """Cross-position magnitude spread in one octave band: two numbers, two questions.

    ``sigma_db`` is the *level* spread: each position collapsed to one band level (linear
    power mean), then sample std dev across positions, insensitive to comb structure since a
    band holds many comb periods. Large means the positions genuinely disagree about loudness
    (mic distance, gain, directivity), which averaging won't fix. ``max_sigma_db`` is the
    *structure* spread: the worst single bin's cross-position sigma, unsmoothed, riding comb
    nulls on purpose. ``max_sigma_db`` dwarfing ``sigma_db`` means null-dominated at a few
    frequencies; comparable means broadly noisy.
    """

    center_hz: float
    f_lo: float
    f_hi: float
    sigma_db: float
    max_sigma_db: float
    n_bins: int


def _band_spread(freqs: np.ndarray, stacked: np.ndarray) -> tuple[BandSpread, ...]:
    """Deliberately **unsmoothed**: a band-power average gives the same statistic directly."""
    if stacked.shape[0] < 2:
        return ()
    per_bin_sigma = np.std(stacked, axis=0, ddof=1)
    bands: list[BandSpread] = []
    for center, lo, hi in octave_bands_hz(float(freqs[0]), float(freqs[-1])):
        mask = (freqs >= lo) & (freqs <= hi)
        n_bins = int(np.count_nonzero(mask))
        if n_bins < MIN_BAND_BINS:
            continue
        band_level_db = power_mean_across_db(stacked[:, mask].T)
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
