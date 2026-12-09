# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""dBFS conversion with the floor owned by ``quality_model``."""
from __future__ import annotations

import math

from jasper.audio_measurement.quality_model import DRIVER


DBFS_FLOOR = DRIVER.dbfs_floor


def dbfs(value: float, floor: float = DBFS_FLOOR) -> float:
    """Convert a linear amplitude to dBFS with an explicit finite floor."""

    if value <= 0 or not math.isfinite(value):
        return floor
    return max(floor, 20.0 * math.log10(value))
