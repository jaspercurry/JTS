# SPDX-FileCopyrightText: 2026 Jasper Curry
# SPDX-License-Identifier: Apache-2.0


from __future__ import annotations


import pytest

from jasper.active_speaker.takes.repeat_percentiles import percentile
from jasper.active_speaker.takes.repeat_floor import (
    REPEAT_FLOOR_KIND,
    SCHEMA_VERSION,
    derive_repeat_floor,
    metric_summaries,
    pairwise_abs_deltas,
)

def test_pairwise_abs_deltas_over_a_hand_derivable_set():
    """[0, 1, 2, 3] -> |delta| = sorted [1,1,1,2,2,3]; the linear-interpolated
    95th percentile of that set is 2.75."""
    deltas = pairwise_abs_deltas([0.0, 1.0, 2.0, 3.0])
    assert sorted(deltas) == [1.0, 1.0, 1.0, 2.0, 2.0, 3.0]
    assert percentile(deltas, 95.0) == pytest.approx(2.75)


@pytest.mark.parametrize("values", [[], [1.0]])
def test_pairwise_abs_deltas_needs_two_values_to_have_a_difference(values):
    assert pairwise_abs_deltas(values) == []


@pytest.mark.parametrize("values,median,spread", [
    ([100.0, 101.0, 150.0], 101.0, pytest.approx(49.9)),
    ([1.0, 1.0], 1.0, 0.0),
])
def test_metric_summaries_pairs_each_metrics_median_with_its_pairwise_p95_spread(values, median, spread):
    summary, = metric_summaries({"metric": values}).values()
    assert summary == {"values": values, "median": median, "spread": spread, "n": len(values)}


def test_derive_refuses_a_single_observation_which_has_no_spread():
    with pytest.raises(ValueError):
        derive_repeat_floor(samples={"role_metric": [1.0]}, rounds=[{}])


@pytest.mark.parametrize("unit", ["db", "us"])
def test_floor_accepts_per_take_samples_in_native_units(unit):
    values = [1.0, 2.0, 4.0]
    record = derive_repeat_floor(samples={"role_metric": values}, units={"role_metric": unit},
                                 rounds=[{"take_id": str(i)} for i in range(3)])
    assert record["kind"] == REPEAT_FLOOR_KIND
    assert record["artifact_schema_version"] == SCHEMA_VERSION
    row = record["metrics"]["role_metric"]
    assert row["n"] == record["n_repeats"] == 3
    assert row[f"pairwise_abs_delta_p95_{unit}"] == percentile(pairwise_abs_deltas(values), 95)
    assert row[f"mean_{unit}"] == pytest.approx(7 / 3)
