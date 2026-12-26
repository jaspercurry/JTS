# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Banked round data and curve readers."""

from __future__ import annotations

from typing import Any, Mapping

from jasper.active_speaker.crossover_v2 import position_cycle
from jasper.active_speaker.crossover_v2.round_inputs import (
    RoundViewsError,
)
from jasper.audio_measurement.evidence_reasons import TAKE_CURVES_NOT_BANKED, EvidenceUnavailable
from jasper.audio_measurement.program_analysis.model import DriverResponse


def response_from_banked_curve(curve: Mapping[str, Any]) -> tuple[DriverResponse, tuple[float, float]]:
    """One banked MEASURE curve as ``(DriverResponse, driven_band_hz)``.

    ``band_hz`` is optional on a banked curve and the parser falls back to the grid
    extent, so it is never read off the mapping directly. A curve, or one of its
    repeats, without ``validity_floor_hz`` or ``repeat_curves`` refuses
    :data:`TAKE_CURVES_NOT_BANKED` by that field; a present ``None`` floor is "no
    floor was resolved". A curve it cannot read raises :class:`RoundViewsError`.
    """
    role = str(curve.get("role") or "")
    level, parsed = position_cycle.parse_curve_magnitude(curve), position_cycle.parse_curve_complex(curve)
    if level is None or parsed is None:
        raise RoundViewsError(f"the banked {role} curve is unreadable")
    for field_name in ("validity_floor_hz", "repeat_curves"):
        if field_name not in curve:
            raise EvidenceUnavailable(TAKE_CURVES_NOT_BANKED, {"field": field_name, "role": role})
    floor = curve["validity_floor_hz"]
    if isinstance(floor, bool) or not isinstance(floor, (int, float, type(None))):
        raise RoundViewsError(f"the banked {role} curve is unreadable")
    freqs, tf, band = parsed
    return DriverResponse(
        role=role,
        freqs_hz=freqs,
        magnitude_db=level[1],
        complex_tf=tf,
        gating={"f_trusted_hz": trusted} if (trusted := curve.get("trusted_floor_hz")) is not None else {},
        snr=None,
        validity_floor_hz=None if floor is None else float(floor),
        repeat_responses=tuple(response_from_banked_curve(repeat)[0] for repeat in curve["repeat_curves"] or ()),
    ), band
