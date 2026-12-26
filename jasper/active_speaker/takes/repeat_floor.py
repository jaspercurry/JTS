# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Repeat spread arithmetic and the floor record it derives."""

from __future__ import annotations

import math
from pathlib import Path
from statistics import mean, stdev
from typing import Any, Mapping, Sequence

from jasper.platform.json_fields import finite_float, utc_now_iso as _utc_now

SCHEMA_VERSION = 1
REPEAT_FLOOR_KIND = "jts_active_speaker_repeat_floor"
DEFAULT_STATE_PATH = Path("/var/lib/jasper/active_speaker_repeat_floor.json")


def percentile(values: Sequence[float], q: float) -> float:
    """Linear-interpolated percentile, NumPy's default method, spelled out so the floor's provenance is auditable
    without pinning a NumPy version.
    """

    ordered = sorted(float(value) for value in values)
    if not ordered:
        raise ValueError("percentile of an empty sample")
    if len(ordered) == 1:
        return ordered[0]
    position = (q / 100.0) * (len(ordered) - 1)
    low = math.floor(position)
    high = math.ceil(position)
    if low == high:
        return ordered[int(low)]
    weight = position - low
    return ordered[int(low)] + weight * (ordered[int(high)] - ordered[int(low)])


def pairwise_abs_deltas(values: Sequence[float]) -> list[float]:
    vs = [float(v) for v in values]
    if len(vs) < 2:
        return []
    return [abs(a - b) for i, a in enumerate(vs) for b in vs[i + 1:]]


def metric_summaries(samples: Mapping[str, Sequence[float]]) -> dict[str, dict[str, Any]]:
    """Each metric's raw values beside their median and the p95 spread of their pairwise deltas."""
    return {metric: {"values": values, "median": percentile(values, 50),
                     "spread": percentile(pairwise_abs_deltas(values), 95.0), "n": len(values)}
            for metric, values in samples.items()}


def sample_spread(values: Sequence[float]) -> dict[str, float] | None:
    if len(values) < 2:
        return None
    return {"n": float(len(values)), "mean": mean(values), "sd": stdev(values),
            "range": max(values) - min(values), "min": min(values), "max": max(values)}


def derive_repeat_floor(
    *, samples: Mapping[str, Sequence[float]], rounds: Sequence[Mapping[str, Any]],
    units: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Per-take samples, with one provenance row per observation.

    Existing dB columns stay unchanged; non-dB metrics carry their native unit.
    """
    metrics = {}
    for name, values in samples.items():
        if any(finite_float(value) is None for value in values):
            raise ValueError("repeat samples must be finite")
        spread = sample_spread(values)
        if spread is None:
            continue
        unit = (units or {}).get(name, "db")
        deltas = pairwise_abs_deltas(values)
        metrics[name] = {
            "n": int(spread["n"]),
            **{f"{key}_{unit}": spread[key] for key in ("mean", "sd", "range", "min", "max")},
            f"pairwise_abs_delta_p95_{unit}": percentile(deltas, 95.0),
            f"pairwise_abs_delta_median_{unit}": percentile(deltas, 50.0),
            **({"unit": unit} if unit != "db" else {}),
        }
    if not metrics:
        raise ValueError("a repeat floor needs at least two observations of its metric")
    return {
        "artifact_schema_version": SCHEMA_VERSION, "kind": REPEAT_FLOOR_KIND,
        "measured_at": _utc_now(),
        "n_repeats": len(rounds), "aggregate_metric": None,
        "rounds": [dict(row) for row in rounds], "metrics": metrics,
        "note": "touched-nothing fixed-pose repeats; random error only (ADR-0202)",
    }
