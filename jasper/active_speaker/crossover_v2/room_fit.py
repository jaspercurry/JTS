# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Room filters fitted to the model's brief: the brief's reader and the adapter around
:func:`~jasper.audio_measurement.peq.design_peq` (ADR-0460). Each default that is a taste threshold
is the room contract's advisory threshold, so a default fit draws no advisory (ADR-0461). No I/O."""

from __future__ import annotations

import inspect
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

import numpy as np

from jasper.audio_measurement.peq import PEQ, design_peq, predicted_response
from jasper.audio_measurement.room_limits import admit_boost

from .room_analysis import RoomMedian

BOOST_MODES = ("none", "admitted", "any")
_DESIGNER = inspect.signature(design_peq).parameters
#: The designer's own stop rule and smallest filter: a brief's default and the gain a cap must reach.
_STOP_DB = float(_DESIGNER["flatness_target_db"].default)
_MIN_GAIN_DB = float(_DESIGNER["min_filter_gain_db"].default)


class RoomBriefRefused(ValueError):
    """A brief whose shape is wrong: the field, and the number that failed where one did."""

    def __init__(self, field: str, detail: str, failed: Mapping[str, Any] | None = None) -> None:
        super().__init__(detail)
        self.field, self.detail, self.failed = field, detail, dict(failed or {})


def _number(field: str, value: Any, *, integer: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, int if integer else (int, float)) or not np.isfinite(value):
        raise RoomBriefRefused(field, f"{field} must be {'an integer' if integer else 'a finite number'}")
    if value < 0:
        raise RoomBriefRefused(field, f"{field} cannot be negative", {"value": value, "limit": 0})
    return float(value)


def _band(field: str, value: Any) -> list[float]:
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence) or len(value) != 2:
        raise RoomBriefRefused(field, f"{field} must be [low, high]")
    low, high = (_number(field, one) for one in value)
    if low >= high:
        raise RoomBriefRefused(field, f"{field} low must be below high", {"value": low, "limit": high})
    return [low, high]


def _clipped(brief: dict[str, Any], field: str, bounds: Sequence[float], what: str, notes: list[str]) -> None:
    """``brief[field]`` clipped into ``bounds``: a fact the answer states, not a refusal."""
    low, high = brief[field]
    clipped = [max(low, float(bounds[0])), min(high, float(bounds[1]))]
    if clipped[0] >= clipped[1]:
        raise RoomBriefRefused(field, f"{field} lies outside {what}", {"value": [low, high], "limit": list(bounds)})
    if clipped != [low, high]:
        brief[field] = clipped
        notes.append(f"{field} clipped to {what}: {clipped[0]:g}-{clipped[1]:g}")


def room_brief(raw: Any, contract: Mapping[str, Any], sides: Sequence[str]) -> tuple[dict[str, Any], list[str]]:
    """The whole brief, every field filled, and the facts its reading found (a band clipped to the coverage).

    ``contract`` is the room section's contract; ``sides`` the speaker's declared sides."""
    thresholds = contract["advisory_thresholds"]
    raw = {} if raw is None else raw
    if not isinstance(raw, Mapping):
        raise RoomBriefRefused("brief", "a brief must be a JSON object")
    coverage = [float(edge) for edge in thresholds["band_hz"]]
    brief: dict[str, Any] = {
        "band_hz": coverage, "boost": "admitted", "max_filters": thresholds["max_filters_per_side"],
        # The deepest cut the contract's spread floor allows anywhere.
        "max_cut_db": -min(thresholds["cut_floor_db"]), "max_boost_db": thresholds["max_filter_boost_db"],
        "max_total_boost_db": thresholds["max_total_boost_db"], "q_range": list(thresholds["q_range"]),
        "stop_at_db": _STOP_DB, "leave_hz": [], "sides": list(sides),
    }
    if unknown := sorted(set(raw) - set(brief)):
        raise RoomBriefRefused(unknown[0], f"unknown brief field(s): {', '.join(map(str, unknown))}")
    for field, value in raw.items():
        if field in ("band_hz", "q_range"):
            brief[field] = _band(field, value)
        elif field == "boost":
            if value not in BOOST_MODES:
                raise RoomBriefRefused(field, f"boost must be one of {', '.join(BOOST_MODES)}")
            brief[field] = value
        elif field == "max_filters":
            brief[field] = int(_number(field, value, integer=True))
        elif field == "leave_hz":
            if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
                raise RoomBriefRefused(field, "leave_hz must be a list of [low, high] bands")
            brief[field] = [_band(field, band) for band in value]
        elif field == "sides":
            if isinstance(value, (str, bytes)) or not isinstance(value, Sequence) or not value or set(value) - set(sides):
                raise RoomBriefRefused(field, f"sides must name some of {', '.join(sides)}")
            brief[field] = [side for side in sides if side in value]
        else:
            brief[field] = _number(field, value)
    notes: list[str] = []
    _clipped(brief, "band_hz", coverage, "the median's coverage (Hz)", notes)
    _clipped(brief, "q_range", contract["bounds"]["q_range"], "the Q the DSP builds", notes)
    return brief, notes


@dataclass(frozen=True)
class RoomFit:
    sides: dict[str, list[dict[str, float]]]
    #: Where a boost could sit: the bands the caps leave open, as ``[low, high]`` Hz.
    boost_open_hz: list[list[float]]


def _runs(freqs: np.ndarray, mask: np.ndarray) -> list[list[float]]:
    edges = np.flatnonzero(np.diff(np.concatenate(([0], mask.astype(int), [0]))))
    return [[round(float(freqs[start]), 1), round(float(freqs[stop - 1]), 1)] for start, stop in zip(edges[::2], edges[1::2])]


def fit_room(brief: Mapping[str, Any], median: RoomMedian, thresholds: Mapping[str, Any]) -> RoomFit:
    """Every side of ``brief`` fitted flat against the door's seat median: one median, so one filter set."""
    freqs = median.freqs_hz
    inside = (freqs >= brief["band_hz"][0]) & (freqs <= brief["band_hz"][1])
    for low, high in brief["leave_hz"]:
        inside &= (freqs < low) | (freqs > high)
    # The door's per-bin caps (the spread floor and the taper) keep their shape; the brief scales their depth.
    floor, deepest = np.asarray(thresholds["cut_floor_db"]), -min(thresholds["cut_floor_db"])
    cut_cap = np.where(inside, floor * (brief["max_cut_db"] / deepest if deepest > 0 else 0.0), 0.0)
    boost_cap = np.where(inside, np.asarray(thresholds["boost_cap_db"])
                         * (brief["max_boost_db"] / thresholds["max_filter_boost_db"]), 0.0)
    if brief["boost"] == "none":
        boost_cap[:] = 0.0
    elif brief["boost"] == "admitted":
        boost_cap *= [admit_boost(freq, freqs_hz=freqs, median_db=median.median_db, deviations_db=median.deviations_db,
                                  n_positions=median.n_positions).admitted for freq in freqs]
    q_min, q_max = brief["q_range"]
    budget, filters = brief["max_total_boost_db"], list[PEQ]()
    # One designer step per filter, each on the residual the filters so far leave, so the caps can move as the
    # boosts spend the side's total.
    for _ in range(brief["max_filters"]):
        residual = median.median_db + predicted_response(filters, freqs)
        caps = np.minimum(boost_cap, budget)
        # The designer stops at the first peak its cap leaves under its smallest gain, so a bin no filter may
        # correct, in a direction, shows it no deviation that way.
        seen = np.where(caps < _MIN_GAIN_DB, np.maximum(residual, 0.0), residual)
        seen = np.where(cut_cap > -_MIN_GAIN_DB, np.minimum(seen, 0.0), seen)
        step = design_peq(residual, residual - seen, freqs, f_low=brief["band_hz"][0], f_high=brief["band_hz"][1],
                          max_filters=1, max_cut_db=cut_cap, max_boost_db=caps,
                          cuts_only=not np.any(caps >= _MIN_GAIN_DB), flatness_target_db=brief["stop_at_db"],
                          q_min=q_min, q_max=q_max)
        if not step:
            break
        # The designer's sub-3 dB peaks take Q 2 whatever the range: the brief's range holds.
        peq = replace(step[0], q=float(np.clip(step[0].q, q_min, q_max)))
        budget -= max(peq.gain, 0.0)
        filters.append(peq)
    # Gains round toward zero, so a gain at its cap stays inside it; a centre is a grid bin, as the door reads it.
    rows = [{"freq": peq.freq, "q": peq.q, "gain": math.trunc(peq.gain * 100.0) / 100.0} for peq in filters]
    return RoomFit({side: list(rows) for side in brief["sides"]}, _runs(freqs, boost_cap >= _MIN_GAIN_DB))
