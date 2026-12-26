# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The band one reading trusts, stated from the take's pose, the declared size
of the drivers that played and the declared room (ADR-0366). A reader clips to
it and says so; no reader refuses a take for its band (ADR-0101)."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Sequence

from jasper.audio_measurement.geometry.piston import at_driver_near_field, beaming_onset_hz, far_field_ceiling_hz
from jasper.audio_measurement.geometry.rig import DeclaredGeometry
from jasper.audio_measurement.response.gating import f_trusted_floor_hz, search_bound_ms

GATE_FLOOR = "gate_floor"
NEAR_FIELD_LIMIT = "near_field_limit"
FAR_FIELD_CEILING = "far_field_ceiling"
ROOM_UNDECLARED = "room_undeclared"
DRIVER_SIZE_UNDECLARED = "driver_size_undeclared"
#: Keele's bound: on its axis a cone reads as a piston up to ka = 1.
NEAR_FIELD_KA = 1.0


@dataclass(frozen=True)
class TrustedBand:
    """Each edge in Hz with its source, ``None`` for no edge; ``undeclared``
    names each input an edge needed and nobody declared."""

    low_hz: float | None = None
    low_source: str | None = None
    high_hz: float | None = None
    high_source: str | None = None
    undeclared: tuple[str, ...] = ()


def banked_band(band: Mapping[str, Any]) -> TrustedBand:
    """The band a take banked (ADR-0366 §3), read back from its record."""
    return TrustedBand(**{**band, "undeclared": tuple(band.get("undeclared") or ())})


def within_trusted(band_hz: Sequence[float], *trusted: TrustedBand) -> tuple[float, float] | None:
    """``band_hz`` clipped to every one of ``trusted``; ``None`` when none of it is left."""
    low = max([band_hz[0], *(band.low_hz or 0.0 for band in trusted)])
    high = min([band_hz[1], *(band.high_hz or math.inf for band in trusted)])
    return (low, high) if low < high else None


def trusted_band(
    *, distance_m: float | None, driver: str, gated: bool,
    diameters_mm: Sequence[float | None], room: DeclaredGeometry | None,
) -> TrustedBand:
    """``distance_m`` is the microphone's effective distance from the pose's
    reference; the caller resolves it, so a bearing pose at the mark passes the
    mark distance. ``None`` means a seat, which states no distance from the
    speaker and is never close enough for the far-field ceiling to bind.
    ``driver`` is the one driver the pose names, if any; ``diameters_mm`` holds
    each played driver's declared diameter, ``None`` where none is declared."""
    undeclared: list[str] = []
    low = high = None
    high_source = None
    if gated:
        bounce_s = None if room is None else room.first_bounce_s(distance_m)
        if bounce_s is None:
            undeclared.append(ROOM_UNDECLARED)
        low = f_trusted_floor_hz(search_bound_ms(bounce_s) / 1000.0)
    if distance_m is not None:
        sizes = [size for size in diameters_mm if size is not None]
        if not sizes or len(sizes) < len(diameters_mm):
            undeclared.append(DRIVER_SIZE_UNDECLARED)
        elif at_driver_near_field(driver, distance_m):
            high, high_source = beaming_onset_hz(max(sizes), ka=NEAR_FIELD_KA), NEAR_FIELD_LIMIT
        else:
            high, high_source = far_field_ceiling_hz(max(sizes) / 1000.0, distance_m), FAR_FIELD_CEILING
    return TrustedBand(low, None if low is None else GATE_FLOOR, high, high_source, tuple(undeclared))
