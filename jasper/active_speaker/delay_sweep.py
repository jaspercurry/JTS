# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Bound one reverse-null delay walk, and state the bar it is read against.

Decision content only: it plays nothing, mutates no graph, and applies no
delay. The method of record is compute-then-confirm
(:mod:`jasper.active_speaker.crossover_v2.delay_landscape`), which consumes
the spec below.

The grid, its scoring and its selection stay in
:mod:`jasper.audio_measurement.null_walk`; the null-depth number is
:func:`jasper.audio_measurement.analysis.crossover_null_depth_db`'s.
"""

from __future__ import annotations

from jasper.audio_measurement.null_walk import (
    MAX_STEP_US,
    NullWalkSpec,
    geometry_seed_us,
)

# A depth in dB re the Fc/2 and 2*Fc shoulder mean — the one canonical
# null-depth definition: is the null deep enough to trust the DELAY it implies?
ROBUST_NULL_DEPTH_DB = 20.0


def sweep_spec(
    *,
    crossover_fc_hz: float,
    upper_role: str,
    lower_role: str,
    signed_acoustic_path_difference_m: float,
    step_us: float | None = None,
) -> NullWalkSpec:
    """Bound one sweep from the crossover corner and the declared geometry.

    Every bound is derived, never per-speaker: the grid spans one half period at
    ``crossover_fc_hz`` either side of the geometry seed, because beyond that a
    reverse null repeats into the next cycle and the deepest point stops being
    unique. ``signed_acoustic_path_difference_m`` is lower-driver path minus
    upper-driver path; pass 0.0 when the geometry is undeclared, which centres
    the same half-period window on zero.
    """

    return NullWalkSpec(
        crossover_fc_hz=crossover_fc_hz,
        geometry_seed_us=geometry_seed_us(signed_acoustic_path_difference_m),
        positive_delay_target=upper_role,
        negative_delay_target=lower_role,
        step_us=MAX_STEP_US if step_us is None else step_us,
    )


__all__ = [
    "ROBUST_NULL_DEPTH_DB",
    "sweep_spec",
]
