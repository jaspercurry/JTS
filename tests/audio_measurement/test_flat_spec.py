# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The reference level: the bins that set it, what a trusted span moves, and what it refuses."""
from __future__ import annotations

import math

import pytest

from jasper.audio_measurement.charts.zero_db_band import reference_band_hz, reference_level_db

AXIS = (250.0, 600.0, 1000.0, 1500.0, 2000.0, 5000.0)
LEVELS = (3.0, -4.0, 0.0, 2.6, 40.0, 40.0)


@pytest.mark.parametrize("floor,ceiling,band,bins", [
    (None, None, (250.0, 2000.0), (0, 1, 2, 3)),
    (math.nan, math.inf, (250.0, 2000.0), (0, 1, 2, 3)),
    (100.0, 20000.0, (250.0, 2000.0), (0, 1, 2, 3)),
    (700.0, None, (700.0, 2000.0), (2, 3)),
    (600.0, 1500.0, (600.0, 1500.0), (1, 2)),
])
def test_the_reference_level_is_the_power_mean_of_the_low_mid_band_on_the_trusted_span(floor, ceiling, band, bins):
    """The band holds its lower edge and not its upper one."""
    assert reference_band_hz(floor, ceiling) == band
    power = [10.0 ** (LEVELS[index] / 10.0) for index in bins]
    assert reference_level_db(AXIS, LEVELS, floor, ceiling) == pytest.approx(10.0 * math.log10(sum(power) / len(power)))


@pytest.mark.parametrize("freqs,levels,span", [
    ((), (), ()),
    (AXIS, LEVELS[:-1], ()),
    ((AXIS,), (LEVELS,), ()),
    ((math.nan, *AXIS[1:]), LEVELS, ()),
    (AXIS, (math.inf, *LEVELS[1:]), ()),
    (AXIS[::-1], LEVELS, ()),
    ((AXIS[0], *AXIS[:-1]), LEVELS, ()),
    (AXIS[4:], LEVELS[4:], ()),
    (AXIS, LEVELS, (2000.0, None)),
    (AXIS, LEVELS, (None, 250.0)),
], ids=["empty", "lengths", "2-d", "nan-axis", "infinite-level", "descending", "repeated-bin", "no-bin-in-band",
        "floor-over-band", "ceiling-under-band"])
def test_a_curve_with_no_reference_level_is_refused(freqs, levels, span):
    with pytest.raises(ValueError):
        reference_level_db(freqs, levels, *span)
