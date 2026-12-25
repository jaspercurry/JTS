# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Fail-soft field readers and shared constants for the audio-health modules.

A leaf on purpose: ``audio_incidents`` must not import the composer, and two
leaves must not import each other. An absent field reads as ``None``; an
integer stays an ``int``.
"""

from __future__ import annotations

from typing import Any

from jasper.platform.json_fields import as_mapping, finite_float

# Expected failures at optional observability reads. An error outside this set
# is a programming error and must not be hidden; the sampler loop reports it.
MONITOR_ERRORS = (
    AttributeError,
    KeyError,
    OSError,
    RuntimeError,
    TypeError,
    ValueError,
)

# Household register for every sentence the audio-health card writes: never a
# daemon name, a unit, a systemd state or a command (#2472). Both remedies name
# buttons on the same /system/ page as the card.
RESTART_REMEDY = "Try Restart audio."
DIAGNOSTICS_REMEDY = "Run diagnostics if sound doesn't come back."


def finite_number(value: Any) -> int | float | None:
    """:func:`~jasper.platform.json_fields.finite_float`'s verdict on ``value``,
    returning ``value`` itself so an ``int`` stays an ``int``."""
    return value if finite_float(value) is not None else None


mapping = as_mapping


def as_int(value: Any, default: int = 0) -> int:
    """:func:`as_int_or_none` with a default."""
    parsed = as_int_or_none(value)
    return default if parsed is None else parsed


def as_int_or_none(value: Any) -> int | None:
    """``value`` as an ``int``, or ``None`` when it is not one: ``0`` would
    misread as "confirmed zero". A ``bool`` is an ``int`` in Python, so it is
    rejected here too.
    """
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def nonneg_delta(curr: Any, prev: Any) -> int | None:
    """``curr - prev`` when both are ``int`` and non-decreasing, else ``None``."""
    if not isinstance(curr, int) or not isinstance(prev, int) or curr < prev:
        return None
    return curr - prev


def nonneg_rate(curr: Any, prev: Any, dt: float) -> float | None:
    """A monotonic counter's per-second delta, or ``None`` on wrap/reset/absence."""
    delta = nonneg_delta(curr, prev)
    return delta / dt if delta is not None else None


def read_int_file(path: str) -> int | None:
    try:
        with open(path, encoding="utf-8") as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        return None


def read_text_file(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8") as f:
            return f.read().strip() or None
    except OSError:
        return None


def detail_row(label: str, value: Any) -> dict[str, str]:
    return {"label": label, "value": str(value)}


def duration_label(seconds: float) -> str:
    seconds = max(0.0, seconds)
    if seconds < 1.0:
        return f"{round(seconds * 1000):d} ms"
    if seconds < 60.0:
        return f"{round(seconds):d} sec"
    minutes = int(seconds // 60)
    remainder = int(seconds % 60)
    if minutes < 60:
        return f"{minutes}m {remainder}s" if remainder else f"{minutes} min"
    hours = int(minutes // 60)
    return f"{hours}h {minutes % 60}m"
