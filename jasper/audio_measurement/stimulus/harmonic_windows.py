# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Where a synchronized sweep's harmonic images lie, and how much silence before the sweep keeps them readable."""

from __future__ import annotations

import math
from collections.abc import Sequence

import numpy as np

from jasper.audio_measurement.stimulus.sweep import SweepMeta

# How far a harmonic window reaches from its center, as a fraction of the
# distance to the NEAREST neighbouring order's center. Below 0.5, so two
# adjacent windows cannot touch.
HARMONIC_WINDOW_GAP_FRACTION = 0.4

# Radius of the local-peak search around a harmonic image's predicted center;
# absorbs sub-sample rounding and the group delay a real driver adds between a
# fundamental's arrival and its harmonic's.
HARMONIC_PEAK_SEARCH_RADIUS_S = 0.002


def harmonic_time_advance_s(meta: SweepMeta, order: int) -> float:
    """How far the order-N harmonic image leads the linear IR."""
    if type(order) is not int or order < 1:
        raise ValueError("harmonic order must be a positive integer")
    if not np.isfinite(meta.L) or meta.L <= 0.0:
        raise ValueError("sweep L must be finite and positive")
    return float(meta.L * np.log(order))


# The orders a synchronized sweep separates cleanly at the gaps the MEASURE
# program actually schedules. Deliberately NOT imported from
# `program.MESM_MAX_HARMONIC_ORDER`: that constant sizes the STIMULUS, this one
# bounds the ANALYSIS.
DEFAULT_HARMONIC_ORDERS: tuple[int, ...] = (2, 3)

# Extra pre-guard beyond the predicted window, covering `extract_harmonic_ir`'s
# ±2 ms local-peak search: a centre refined EARLIER than predicted drags the
# window's leading edge with it. True worst case is 0.6× this; costs ~96 samples.
PRE_GUARD_SEARCH_MARGIN_S = HARMONIC_PEAK_SEARCH_RADIUS_S

# Shrink applied to the largest phantom window that clears both neighbouring
# harmonic images, so a sub-sample rounding cannot push its edge into one.
PHANTOM_WINDOW_SAFETY = 0.9


def validated_orders(orders: Sequence[int]) -> tuple[int, ...]:
    checked = tuple(int(order) for order in orders)
    if not checked:
        raise ValueError("at least one harmonic order is required")
    if any(order < 2 for order in checked):
        raise ValueError("harmonic orders must be integers of at least 2")
    if len(set(checked)) != len(checked):
        raise ValueError("harmonic orders must be distinct")
    return checked


def image_half_width_s(meta: SweepMeta, order: int) -> float:
    """Half-width :func:`extract_harmonic_ir` gives order ``order``, from the
    PREDICTED centre; the runtime function measures its gap from the SEARCHED
    one, so the two differ by at most 0.6× the ±2 ms search radius."""
    return (
        HARMONIC_WINDOW_GAP_FRACTION
        * meta.L
        * math.log((order + 1) / order)
    )


def phantom_window_s(meta: SweepMeta, order: int) -> tuple[float, float]:
    """``(centre_advance_s, half_width_s)`` of order ``order``'s phantom window.

    Centred at ``L·ln(order − ½)`` -- the gap BELOW image ``order`` -- and
    widened until it just clears both neighbouring image windows. The LOWER gap
    because the deconvolution's own artefacts are strongest near the direct
    arrival and fall away from it: an upper-gap phantom under-reports the floor,
    and on a provably linear synthetic path it left H2's pure artefact more than
    6 dB "clear" of its own floor. The lower gap over-estimates instead, so the
    reading errs toward refusing to claim distortion.
    """
    if order < 2:
        raise ValueError("a phantom floor is only defined for orders above 1")
    advance = meta.L * math.log(order - 0.5)
    clearance = min(
        advance
        - harmonic_time_advance_s(meta, order - 1)
        - image_half_width_s(meta, order - 1),
        harmonic_time_advance_s(meta, order)
        - image_half_width_s(meta, order)
        - advance,
    )
    return advance, PHANTOM_WINDOW_SAFETY * clearance


def required_pre_guard_s(
    meta: SweepMeta, orders: Sequence[int] = DEFAULT_HARMONIC_ORDERS
) -> float:
    """Seconds of pre-guard every window the harmonic reading cuts needs. The
    fundamental's window and the phantom-floor windows are enumerated too, though
    neither binds, so the guard follows the window geometry if it ever moves.
    """
    orders = validated_orders(orders)
    edges = [
        harmonic_time_advance_s(meta, order) + image_half_width_s(meta, order)
        for order in (1, *orders)
    ]
    edges += [sum(phantom_window_s(meta, order)) for order in orders]
    return max(edges) + PRE_GUARD_SEARCH_MARGIN_S
