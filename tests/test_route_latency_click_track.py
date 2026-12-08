# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import pytest

from jasper.route_latency import click_track


@pytest.mark.parametrize("amplitude_dbfs", [click_track.DEFAULT_AMPLITUDE_DBFS, 0.0, 6.0])
def test_click_peaks_at_its_amplitude_and_never_leaves_int16(amplitude_dbfs):
    samples = click_track.click_samples(amplitude_dbfs)

    assert len(samples) == round(click_track.CLICK_DURATION_MS / 1000.0 * click_track.SAMPLE_RATE_HZ)
    assert all(-32768 <= s <= 32767 for s in samples)
    expected_peak = min(32767.0, 10.0 ** (amplitude_dbfs / 20.0) * 32767.0)
    assert max(abs(s) for s in samples) == pytest.approx(expected_peak, rel=0.02)


def test_default_click_is_a_modest_minus_12_dbfs():
    assert click_track.DEFAULT_AMPLITUDE_DBFS == pytest.approx(-12.0)
