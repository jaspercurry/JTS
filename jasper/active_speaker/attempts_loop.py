# SPDX-FileCopyrightText: 2026 Jasper Curry
# SPDX-License-Identifier: Apache-2.0

"""Repeat-study percentiles."""

from __future__ import annotations

import math
from typing import Sequence

def percentile(values: Sequence[float], q: float) -> float:
    """Linear-interpolated percentile, NumPy's default method, spelled out (not imported) so
    the floor's provenance is auditable without pinning a NumPy version; pinned against
    the banked study's own summary by ``tests/test_active_speaker_attempts_loop.py``.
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
