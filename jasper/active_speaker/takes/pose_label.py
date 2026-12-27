# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""A banked pose in words."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from jasper.active_speaker.takes.index import whole_degrees

_SEAT_WORDS = (("right", "left"), ("forward", "back"), ("up", "down"))


def position_label(row: Mapping[str, Any]) -> str:
    degrees = whole_degrees(row.get("position_deg"))
    elevation = whole_degrees(row.get("vertical_deg"))
    parts: list[str] = []
    if degrees is not None:
        parts.append(f"{degrees:+d}°" if degrees else "0°")
    if elevation:
        # The word carries the sign, so the number does not repeat it.
        parts.append(f"{abs(elevation)}° {'up' if elevation > 0 else 'down'}")
    return " · ".join(parts) or "Measurement"


def seat_label(offset_m: Sequence[float]) -> str:
    """A seat pose from its ``(right, forward, up)`` offset, metres from the head centre."""
    moves = [f"{abs(v) * 100:.0f} cm {words[v < 0]}" for v, words in zip(offset_m, _SEAT_WORDS) if v]
    return ", ".join(moves) or "Head centre"
