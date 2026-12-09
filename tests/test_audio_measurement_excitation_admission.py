# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import pytest

from jasper.audio_measurement.admission.excitation_admission import FrequencyBand


def test_a_band_is_inside_another_only_when_both_edges_are() -> None:
    permitted = FrequencyBand(500, 10_000)
    assert FrequencyBand(2_000, 2_000).is_subset_of(permitted)
    assert FrequencyBand(500, 10_000).is_subset_of(permitted)
    assert not FrequencyBand(499, 10_000).is_subset_of(permitted)
    assert not FrequencyBand(500, 10_001).is_subset_of(permitted)


@pytest.mark.parametrize(
    ("lower", "upper"),
    ((0, 1_000), (2_000, 1_000), (float("nan"), 1_000), (10**400, 10**400)),
)
def test_malformed_bands_never_reach_admission(lower, upper) -> None:
    with pytest.raises(ValueError):
        FrequencyBand(lower, upper)
