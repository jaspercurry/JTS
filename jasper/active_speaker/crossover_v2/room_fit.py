# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Room filters fitted to the model's brief: the brief's reader and the adapter around
:func:`~jasper.audio_measurement.peq.design_peq` (ADR-0460). Each default that is a taste threshold
is the room contract's advisory threshold, so a default fit draws no advisory (ADR-0461). No I/O."""

from __future__ import annotations

import copy
import inspect
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, NamedTuple

import numpy as np

from jasper.audio_measurement.peq import MIN_FILTER_GAIN_DB, PEQ, design_peq
from jasper.audio_measurement.room_limits import admit_boost

from .room_analysis import RoomMedian, room_composition

BOOST_MODES = ("none", "admitted", "any")
_DESIGNER = inspect.signature(design_peq).parameters
#: The designer's own stop rule: a brief's default.
_STOP_DB = float(_DESIGNER["flatness_target_db"].default)


class From(NamedTuple):
    """A room brief default that the room contract or the round sets: where it comes from."""

    source: str


#: Each brief field the readers below take: its shape, and a room brief's default: the value :func:`room_brief`
#: fills, or where it comes from (``fit room --help`` prints both).
BRIEF_FIELDS: dict[str, tuple[str, Any]] = {
    "band_hz": ("[low, high] Hz", From("the seat median's coverage")),
    "boost": (" | ".join(BOOST_MODES), "none"),
    "max_filters": ("integer", From("the room door's limit per side")),
    "max_cut_db": ("dB, the combined cut", From("the deepest the door's spread floor allows")),
    "max_boost_db": ("dB, the combined boost", From("the door's limit per filter")),
    "max_total_boost_db": ("dB", From("the door's limit")),
    "q_range": ("[low, high]", From("the door's Q range")),
    "stop_at_db": ("dB, the band's RMS residual", _STOP_DB),
    "leave_hz": ("[[low, high], ...] Hz, bands no filter is centred in", []),
    "sides": ("[side, ...]", From("the round's sides")),
}


class BriefRefused(ValueError):
    """A fit brief whose shape is wrong: the field, and the number that failed where one did."""

    def __init__(self, field: str, detail: str, failed: Mapping[str, Any] | None = None) -> None:
        super().__init__(detail)
        self.field, self.detail, self.failed = field, detail, dict(failed or {})


def brief_number(field: str, value: Any, *, integer: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, int if integer else (int, float)) or not np.isfinite(value):
        raise BriefRefused(field, f"{field} must be {'an integer' if integer else 'a finite number'}")
    if value < 0:
        raise BriefRefused(field, f"{field} cannot be negative", {"value": value, "limit": 0})
    return float(value)


def brief_band(field: str, value: Any) -> list[float]:
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence) or len(value) != 2:
        raise BriefRefused(field, f"{field} must be [low, high]")
    low, high = (brief_number(field, one) for one in value)
    if low >= high:
        raise BriefRefused(field, f"{field} low must be below high", {"value": low, "limit": high})
    return [low, high]


def _clipped(brief: dict[str, Any], field: str, bounds: Sequence[float], what: str, notes: list[str]) -> None:
    """``brief[field]`` clipped into ``bounds``: a fact the answer states, not a refusal. A band wholly outside
    the median's coverage is kept, so the fit finds no bin to filter."""
    low, high = brief[field]
    clipped = [max(low, float(bounds[0])), min(high, float(bounds[1]))]
    if clipped[0] >= clipped[1]:
        if field == "band_hz":
            notes.append(f"band_hz lies wholly outside {what} {bounds[0]:g}-{bounds[1]:g}: no filter")
            return
        raise BriefRefused(field, f"{field} lies outside {what}", {"value": [low, high], "limit": list(bounds)})
    if clipped != [low, high]:
        brief[field] = clipped
        notes.append(f"{field} clipped to {what}: {clipped[0]:g}-{clipped[1]:g}")


def room_brief(raw: Any, contract: Mapping[str, Any], sides: Sequence[str]) -> tuple[dict[str, Any], list[str]]:
    """The whole brief, every field filled, and the facts its reading found (a band clipped to the coverage).

    ``contract`` is the room section's contract; ``sides`` the speaker's declared sides."""
    thresholds = contract["advisory_thresholds"]
    raw = {} if raw is None else raw
    if not isinstance(raw, Mapping):
        raise BriefRefused("brief", "a brief must be a JSON object")
    coverage = [float(edge) for edge in thresholds["band_hz"]]
    brief: dict[str, Any] = {
        **{field: copy.deepcopy(default) for field, (_, default) in BRIEF_FIELDS.items() if not isinstance(default, From)},
        "band_hz": coverage, "max_filters": thresholds["max_filters_per_side"],
        # The deepest cut the contract's spread floor allows anywhere.
        "max_cut_db": -min(thresholds["cut_floor_db"]), "max_boost_db": thresholds["max_filter_boost_db"],
        "max_total_boost_db": thresholds["max_total_boost_db"], "q_range": list(thresholds["q_range"]),
        "sides": list(sides),
    }
    if unknown := sorted(set(raw) - set(BRIEF_FIELDS)):
        raise BriefRefused(unknown[0], f"unknown brief field(s): {', '.join(map(str, unknown))}")
    for field, value in raw.items():
        if field in ("band_hz", "q_range"):
            brief[field] = brief_band(field, value)
        elif field == "boost":
            if value not in BOOST_MODES:
                raise BriefRefused(field, f"boost must be one of {', '.join(BOOST_MODES)}")
            brief[field] = value
        elif field == "max_filters":
            brief[field] = int(brief_number(field, value, integer=True))
        elif field == "leave_hz":
            if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
                raise BriefRefused(field, "leave_hz must be a list of [low, high] bands")
            brief[field] = [brief_band(field, band) for band in value]
        elif field == "sides":
            if isinstance(value, (str, bytes)) or not isinstance(value, Sequence) or not value or set(value) - set(sides):
                raise BriefRefused(field, f"sides must name some of {', '.join(sides)}")
            brief[field] = [side for side in sides if side in value]
        else:
            brief[field] = brief_number(field, value)
    notes: list[str] = []
    _clipped(brief, "band_hz", coverage, "the median's coverage (Hz)", notes)
    _clipped(brief, "q_range", contract["bounds"]["q_range"], "the Q the DSP builds", notes)
    return brief, notes


@dataclass(frozen=True)
class RoomFit:
    sides: dict[str, list[dict[str, float]]]
    #: Where a boost could sit: the bands the caps leave open, as ``[low, high]`` Hz.
    boost_open_hz: list[list[float]]


def runs_hz(freqs: np.ndarray, mask: np.ndarray) -> list[list[float]]:
    """Each run of ``mask``'s true bins, as its first and last frequency, Hz."""
    edges = np.flatnonzero(np.diff(np.concatenate(([0], mask.astype(int), [0]))))
    return [[round(float(freqs[start]), 1), round(float(freqs[stop - 1]), 1)] for start, stop in zip(edges[::2], edges[1::2])]


def fit_room(brief: Mapping[str, Any], median: RoomMedian, thresholds: Mapping[str, Any]) -> RoomFit:
    """Every side of ``brief`` fitted flat against the door's seat median: one median, so one filter set."""
    freqs = median.freqs_hz
    inside = (freqs >= brief["band_hz"][0]) & (freqs <= brief["band_hz"][1])
    for low, high in brief["leave_hz"]:
        inside &= (freqs < low) | (freqs > high)
    # The door's per-bin caps (the spread floor and the taper) keep their shape; the brief scales their depth.
    door_floor, deepest = np.asarray(thresholds["cut_floor_db"]), -min(thresholds["cut_floor_db"])
    cut_scale = brief["max_cut_db"] / deepest if deepest > 0 else 0.0
    boost_scale = brief["max_boost_db"] / thresholds["max_filter_boost_db"]
    cut_cap, boost_cap = (np.where(inside, cap * scale, 0.0) for cap, scale in
                          ((door_floor, cut_scale), (np.asarray(thresholds["boost_cap_db"]), boost_scale)))
    if brief["boost"] == "none":
        boost_cap[:] = 0.0
    elif brief["boost"] == "admitted":
        boost_cap *= [admit_boost(freq, freqs_hz=freqs, median_db=median.median_db, deviations_db=median.deviations_db,
                                  n_positions=median.n_positions).admitted for freq in freqs]
    q_min, q_max = brief["q_range"]
    budget, filters = brief["max_total_boost_db"], list[PEQ]()
    # The door judges the combined filters: its own composition (biquads, its grid, its slack), with the brief's
    # scale on its floor and cap. So at the default caps a fit draws no door disclosure.
    door, slack = room_composition({"": []}, median, door_floor), thresholds["composed_tolerance_db"]

    def judged(chain: list[PEQ]) -> tuple[np.ndarray, np.ndarray]:
        composed = room_composition({"": [vars(peq) for peq in chain]}, median, door_floor).composed_db[""]
        return np.maximum(door.cut_floor_db * cut_scale - slack - composed,
                          composed - door.boost_cap_db * boost_scale - slack), composed

    before = door.composed_db[""]
    # One designer step per filter, on the residual the filters so far leave. A step the door's judgment closes
    # blocks its centre that way; each try blocks one bin, so the tries are bounded.
    blocked = {-1.0: np.zeros(freqs.shape, bool), 1.0: np.zeros(freqs.shape, bool)}
    for _ in range(brief["max_filters"] + 2 * freqs.size):
        if len(filters) >= brief["max_filters"]:
            break
        # Each step's centre gets what the filters so far leave of each cap; a boost centres only where it is open.
        composed = np.interp(freqs, door.freqs_hz, before)
        residual = median.median_db + composed
        cuts = np.minimum(cut_cap - composed, 0.0)
        boosts = np.where(boost_cap > 0.0, np.minimum(np.maximum(boost_cap - composed, 0.0), budget), 0.0)
        cuts[blocked[-1.0]], boosts[blocked[1.0]] = 0.0, 0.0
        # The designer stops at the first peak its cap leaves under its smallest gain, so a bin no filter may
        # correct, in a direction, shows it no deviation that way.
        seen = np.where(boosts < MIN_FILTER_GAIN_DB, np.maximum(residual, 0.0), residual)
        seen = np.where(cuts > -MIN_FILTER_GAIN_DB, np.minimum(seen, 0.0), seen)
        step = design_peq(residual, residual - seen, freqs, f_low=brief["band_hz"][0], f_high=brief["band_hz"][1],
                          max_filters=1, max_cut_db=cuts, max_boost_db=boosts,
                          cuts_only=not np.any(boosts >= MIN_FILTER_GAIN_DB), flatness_target_db=brief["stop_at_db"],
                          q_min=q_min, q_max=q_max)
        if not step:
            break
        # The designer's sub-3 dB peaks take Q 2 whatever the range: the brief's range holds.
        peq = replace(step[0], q=float(np.clip(step[0].q, q_min, q_max)))
        # Where the door finds the chain past the scaled bounds, the new filter shrinks by the excess over its own
        # share there (close to linear in its gain).
        for attempt in range(4):
            peq = replace(peq, gain=math.trunc(peq.gain * 100.0) / 100.0)
            over, after = judged([*filters, peq])
            worst = int(np.argmax(over))
            if over[worst] <= 0.0 or attempt == 3:
                break
            own = abs(after[worst] - before[worst])
            peq = replace(peq, gain=peq.gain * (1.0 - over[worst] / own) if own > over[worst] else 0.0)
        if abs(peq.gain) < MIN_FILTER_GAIN_DB or over[worst] > 0.0:
            blocked[math.copysign(1.0, step[0].gain)][freqs == step[0].freq] = True
            continue
        budget -= max(peq.gain, 0.0)
        filters.append(peq)
        before = after
    # Gains are judged as written (two decimals, toward zero); a centre is a grid bin, as the door reads it.
    rows = [{"freq": peq.freq, "q": peq.q, "gain": peq.gain} for peq in filters]
    return RoomFit({side: list(rows) for side in brief["sides"]}, runs_hz(freqs, boost_cap >= MIN_FILTER_GAIN_DB))
