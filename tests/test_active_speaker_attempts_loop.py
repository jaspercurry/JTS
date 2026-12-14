# SPDX-FileCopyrightText: 2026 Jasper Curry
# SPDX-License-Identifier: Apache-2.0

"""Percentile and floor arithmetic pinned against the frozen repeat study."""

from __future__ import annotations


import pytest

from jasper.active_speaker.attempts_loop import percentile

METRIC = "max_db_notch_excluded"

BANKED_CONSECUTIVE_PAIRS_DB = (
    0.085368, 0.053913, 0.067807, 0.043458, 0.049502, 0.084889, 0.059320,
    0.039868, 0.070366, 0.047792, 0.043053, 0.035829, 0.051826,
)
BANKED_P95_DB = 0.08508
BANKED_MEDIAN_DB = 0.05183


def test_percentile_reproduces_the_banked_studys_own_summary():
    """The claim floor's inputs must be derivable, not transcribed."""
    assert percentile(BANKED_CONSECUTIVE_PAIRS_DB, 50.0) == pytest.approx(
        BANKED_MEDIAN_DB, abs=5e-6,
    )
    assert percentile(BANKED_CONSECUTIVE_PAIRS_DB, 95.0) == pytest.approx(
        BANKED_P95_DB, abs=5e-6,
    )


def test_percentile_edges():
    assert percentile([4.0], 95.0) == 4.0
    assert percentile([1.0, 2.0, 3.0], 0.0) == 1.0
    assert percentile([1.0, 2.0, 3.0], 100.0) == 3.0
    assert percentile([1.0, 2.0, 3.0], 50.0) == 2.0
    with pytest.raises(ValueError):
        percentile([], 50.0)
