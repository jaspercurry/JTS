# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Driver test-signal bounds for active speakers: the global test-frequency range, the per-role sweep durations, and
the crossover corner and declared floor that protect a driver.
"""

from __future__ import annotations

import math
from typing import Any

from jasper.active_speaker.declaration.preset import ActiveSpeakerPreset
from jasper.platform.json_fields import as_float

MIN_DRIVER_TEST_FREQUENCY_HZ = 20.0
# The same ceiling as jasper.audio_measurement.stimulus.program.MEASURE_SWEEP_F_HI_HZ; a test pins the two equal (#1668).
MAX_DRIVER_TEST_FREQUENCY_HZ = 23_000.0

# Longer LF sweeps buy processing gain where domestic ambient noise is highest; a tweeter stays short to bound thermal
# exposure.
DRIVER_SWEEP_DURATIONS_S = {
    "subwoofer": 12.0,
    "woofer": 12.0,
    "mid": 8.0,
    "tweeter": 4.0,
}
DEFAULT_DRIVER_SWEEP_DURATION_S = 6.0
MAX_TWEETER_SWEEP_DURATION_S = 4.0


def driver_sweep_duration_s(role: str) -> float:
    """The protected measurement-sweep duration for ``role``. The tweeter clamp is a second guard, should the table be
    edited.
    """

    role_id = str(role or "").strip().lower()
    duration = DRIVER_SWEEP_DURATIONS_S.get(
        role_id, DEFAULT_DRIVER_SWEEP_DURATION_S
    )
    if role_id == "tweeter":
        duration = min(duration, MAX_TWEETER_SWEEP_DURATION_S)
    return float(duration)


def strictest_crossover_highpass_hz(
    preset: ActiveSpeakerPreset,
    role: str,
) -> float | None:
    """The strictest (highest) crossover corner that high-passes ``role``: the one derivation the emit gate
    (``graph.emit.gates._assert_tweeter_crossover_honours_declared_floor``) and the apply check
    (``crossover_declaration.assert_crossover_honours_declared_floor``) both compare.
    """

    role_id = str(role or "").strip().lower()
    fc_values = [
        region.fc_hz
        for region in preset.crossover_regions
        if region.upper_driver == role_id
    ]
    return max(fc_values) if fc_values else None


def declared_protection_floor_hz(
    preset: ActiveSpeakerPreset,
    role: str,
) -> float | None:
    """The confirmed declared protection floor the preset carries for ``role``'s driver;
    ``driver_protection.declared_protection_highpass_floor_hz`` owns the value.
    """

    spec = preset.drivers.get(str(role or "").strip().lower())
    return _finite_positive(getattr(spec, "protection_highpass_floor_hz", None))


def _finite_positive(value: Any) -> float | None:
    out = as_float(value)
    return out if out is not None and math.isfinite(out) and out > 0 else None
