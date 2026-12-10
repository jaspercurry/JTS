# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Driver filters fitted to the model's brief: the brief's reader, the vocabulary and cloud each role's brief
asks of :func:`~jasper.active_speaker.linearization_fit.fit_driver_linearization`, and the driver door's own
judgment of each filter the fit emits (ADR-0460, ADR-0461). Every default is the fit's own value. No I/O."""

from __future__ import annotations

import inspect
import math
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any

import numpy as np

from jasper.active_speaker.branch_chain import branch_chain_peak_db
from jasper.active_speaker.linearization_envelope import EnvelopeCurve, ReasonCode
from jasper.active_speaker.linearization_fit import (
    ENVELOPE_NONZERO_EPS_DB, FitVocabulary, LinearizationFilter, LinearizationFit,
)
from jasper.audio_measurement.peq import design_peq
from jasper.platform.biquad import EVALUABLE_Q_MAX, EVALUABLE_Q_MIN

from ._prescription_common import BlendPrescriptionRefused
from .driver_prescription import (
    BOOST_ABOVE_PASSBAND, GAIN_BELOW_PROTECTION_FLOOR, check_driver_bounds, check_protection_floor, check_shelf_placement,
)
from .intervention import CloudFitTerms
from .room_fit import BOOST_MODES, BriefRefused, brief_band, brief_number

#: The smallest filter the fit places; a shrunk boost under it is dropped.
_MIN_GAIN_DB = float(inspect.signature(design_peq).parameters["min_filter_gain_db"].default)
#: Brief fields a role's override may also hold.
FIELDS = ("boost", "max_boost_db", "max_cut_db", "max_filters", "q_range", "band_hz", "leave_hz", "stop_at_db")
#: Why a stretch of a role's radiating band carries no correction: the brief left it, or the envelope's reason.
LEFT_BY_BRIEF = "left_by_brief"
#: A shelf the door may no longer place once the judge dropped the Lowshelf lead it trailed.
SHELF_UNPLACEABLE = "shelf_without_its_lead"
OUTSIDE_FIT_BAND = "outside_fit_band"


def _defaults(vocabulary: FitVocabulary) -> dict[str, Any]:
    return {"boost": "admitted" if vocabulary.allow_boost else "none",
            "max_boost_db": vocabulary.max_gain_db if vocabulary.max_boost_db is None else vocabulary.max_boost_db,
            "max_cut_db": vocabulary.max_gain_db, "max_filters": vocabulary.max_filters,
            "q_range": list(vocabulary.q_range), "band_hz": None, "leave_hz": [], "stop_at_db": vocabulary.stop_at_db}


def _evaluable_q(value: float) -> float:
    if not EVALUABLE_Q_MIN <= value <= EVALUABLE_Q_MAX:
        raise BriefRefused("q_range", f"q_range must lie in {EVALUABLE_Q_MIN:g}-{EVALUABLE_Q_MAX:g}, where the DSP "
                           "builds a filter faithfully", {"value": value, "limit": [EVALUABLE_Q_MIN, EVALUABLE_Q_MAX]})
    return value


def _field(field: str, value: Any) -> Any:
    if field == "boost":
        if value not in BOOST_MODES:
            raise BriefRefused(field, f"boost must be one of {', '.join(BOOST_MODES)}", {"valid": list(BOOST_MODES)})
        return value
    if field == "max_filters":
        return int(brief_number(field, value, integer=True))
    if field == "q_range":
        return [_evaluable_q(one) for one in brief_band(field, value)]
    if field == "band_hz":
        return brief_band(field, value)
    if field == "leave_hz":
        if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
            raise BriefRefused(field, "leave_hz must be a list of [low, high] bands")
        return [brief_band(field, band) for band in value]
    return brief_number(field, value)


def driver_brief(raw: Any, vocabularies: Mapping[str, FitVocabulary]) -> dict[str, dict[str, Any]]:
    """Each role's whole brief, every field filled. A top-level field sets every role; a role's own object
    overrides it for that role. ``vocabularies`` holds each role's fit as declared: the defaults."""
    raw = {} if raw is None else raw
    if not isinstance(raw, Mapping):
        raise BriefRefused("brief", "a brief must be a JSON object")
    valid = [*FIELDS, *vocabularies]
    if unknown := sorted(set(map(str, raw)) - set(valid)):
        raise BriefRefused(unknown[0], f"unknown brief field(s) or role(s): {', '.join(unknown)}", {"valid": valid})
    shared = {field: _field(field, value) for field, value in raw.items() if field in FIELDS}
    briefs = {}
    for role, vocabulary in vocabularies.items():
        own = raw.get(role, {})
        if not isinstance(own, Mapping) or (unknown := sorted(set(map(str, own)) - set(FIELDS))):
            raise BriefRefused(role, f"a role's brief holds brief fields only: {', '.join(FIELDS)}", {"valid": list(FIELDS)})
        briefs[role] = {**_defaults(vocabulary), **shared, **{field: _field(field, value) for field, value in own.items()}}
    return briefs


def left_bands_hz(brief: Mapping[str, Any]) -> tuple[tuple[float, float], ...]:
    """The bands the brief keeps the fit out of: ``leave_hz``, and outside ``band_hz``."""
    band = brief["band_hz"]
    outside = () if band is None else ((0.0, band[0]), (band[1], math.inf))
    return (*outside, *(tuple(one) for one in brief["leave_hz"]))


def briefed(brief: Mapping[str, Any], vocabulary: FitVocabulary, cloud: CloudFitTerms | None,
            judge: DoorJudge) -> tuple[FitVocabulary, CloudFitTerms | None]:
    """The vocabulary and cloud one role's brief asks of the fit; the brief's bands leave the envelope empty."""
    low, high = brief["q_range"]

    def clipped(filters: tuple[LinearizationFilter, ...]) -> tuple[LinearizationFilter, ...]:
        # The designer's sub-3 dB peaks take Q 2 whatever the range: the brief's range holds.
        return judge(tuple(replace(one, q=min(max(one.q, low), high)) if one.biquad_type == "Peaking" else one
                           for one in filters))

    vocabulary = replace(vocabulary, allow_boost=brief["boost"] != "none", boost_checks=brief["boost"] != "any",
                         max_boost_db=brief["max_boost_db"], max_gain_db=brief["max_cut_db"],
                         max_filters=brief["max_filters"], q_range=(low, high), stop_at_db=brief["stop_at_db"],
                         judge=clipped, held=judge.held)
    if left := left_bands_hz(brief):
        cloud = replace(cloud or CloudFitTerms(), excluded_bands_hz=(*(cloud.excluded_bands_hz if cloud else ()), *left))
    return vocabulary, cloud


class DoorJudge:
    """The driver door's own judgment of each filter in turn, as written (gain toward zero to 0.01 dB, Hz to 0.1,
    Q to 0.001): a boost the protection floor refuses shrinks to the largest gain the door admits; a filter the
    door refuses otherwise, a shelf the door may no longer place (its lead was dropped), or a boost it advises on
    as above the passband, is dropped. So is a filter (a shelf by its corner) in a band the brief leaves.
    ``verdicts[role]`` holds what it shrank or dropped, and each boost the fit held below the brief, with the
    numbers."""

    def __init__(self, role: str, passbands: Mapping[str, Any], floors: Mapping[str, float], roles: Sequence[str],
                 verdicts: dict[str, list[dict[str, Any]]], left: Sequence[tuple[float, float]] = ()) -> None:
        self.role, self.floors, self.roles, self.verdicts, self.left = role, floors, roles, verdicts, left
        self.bands = {name: tuple(band) for name, band in passbands.items()}
        self.pending: list[dict[str, Any]] = []

    def _refused(self, chain: list[LinearizationFilter]) -> dict[str, Any] | None:
        entries = tuple({"role": self.role, **one.to_dict()} for one in chain)
        try:
            check_shelf_placement(entries)
        except BlendPrescriptionRefused:
            return {"code": SHELF_UNPLACEABLE}
        try:
            _, advisories = check_driver_bounds(entries, self.bands, self.roles)
            check_protection_floor(entries, self.bands, self.floors)
        except BlendPrescriptionRefused as exc:
            return {"code": exc.reason, **dict(exc.evidence or {})}
        last = len(chain) - 1
        return next(({"code": one.code, "value": one.value, "limit": one.limit} for one in advisories
                     if one.code == BOOST_ABOVE_PASSBAND and one.at.get("filter") == last), None)

    @staticmethod
    def _row(one: LinearizationFilter, kept_db: float | None, verdict: Mapping[str, Any]) -> dict[str, Any]:
        return {"type": one.biquad_type, "freq_hz": round(one.freq, 1), "gain_db": round(one.gain, 2),
                "kept_db": None if kept_db is None else round(kept_db, 2), "code": verdict["code"],
                **{key: round(verdict[key], 2) for key in ("value", "limit", "below_hz") if key in verdict}}

    def held(self, one: LinearizationFilter, kept_db: float | None, code: str, value: float, limit: float) -> None:
        """A boost the fit's lift stage held below what it wanted, before the door saw the chain."""
        self.pending.append(self._row(one, kept_db, {"code": code, "value": value, "limit": limit}))

    def __call__(self, filters: tuple[LinearizationFilter, ...]) -> tuple[LinearizationFilter, ...]:
        kept: list[LinearizationFilter] = []
        rows, self.pending = self.pending, []
        self.verdicts[self.role] = rows
        for one in filters:
            one = replace(one, freq=round(one.freq, 1), q=round(one.q, 3), gain=math.trunc(one.gain * 100) / 100)
            verdict: dict[str, Any] | None = ({"code": LEFT_BY_BRIEF} if any(low <= one.freq <= high for low, high in self.left)
                                              else self._refused([*kept, one]))
            if verdict is None:
                kept.append(one)
                continue
            shrunk = 0.0
            if one.gain > 0.0 and verdict["code"] == GAIN_BELOW_PROTECTION_FLOOR:
                low, high = 0.0, one.gain
                for _ in range(20):
                    middle = (low + high) / 2
                    low, high = (middle, high) if self._refused([*kept, replace(one, gain=middle)]) is None else (low, middle)
                shrunk = math.trunc(low * 100) / 100
            if shrunk >= _MIN_GAIN_DB:
                kept.append(replace(one, gain=shrunk))
            rows.append(self._row(one, shrunk if shrunk >= _MIN_GAIN_DB else None, verdict))
        return tuple(kept)


def _runs(freqs: np.ndarray, labels: list[str | None]) -> list[dict[str, Any]]:
    runs: list[dict[str, Any]] = []
    previous = None
    for freq, label in zip(freqs, labels):
        if label is not None and label == previous:
            runs[-1]["hz"][1] = round(float(freq), 1)
        elif label is not None:
            runs.append({"hz": [round(float(freq), 1)] * 2, "reason": label})
        previous = label
    return runs


def uncorrected_hz(fit: LinearizationFit, envelope: EnvelopeCurve, radiating_hz: tuple[float, float] | None,
                   left: Sequence[tuple[float, float]]) -> list[dict[str, Any]]:
    """The stretches of the role's radiating band the fit left alone, each with why: the brief left it, the
    envelope allowed no correction there (its reason code), or the fit's own band trim left it out. An excluded
    band's shoulders, which the cut search also leaves, carry the band's reason."""
    freqs = envelope.freqs_hz
    low, high = radiating_hz or (freqs[0], freqs[-1])
    labels: list[str | None] = []
    for index, freq in enumerate(freqs):
        if not low <= freq <= high:
            labels.append(None)
        elif any(lo <= freq <= hi for lo, hi in left):
            labels.append(LEFT_BY_BRIEF)
        elif envelope.allowed_depth_db[index] <= ENVELOPE_NONZERO_EPS_DB:
            labels.append(envelope.reason[index].value if envelope.reason[index] is not ReasonCode.FITTED else OUTSIDE_FIT_BAND)
        elif not fit.fit_band_hz[0] <= freq <= fit.fit_band_hz[1]:
            labels.append(OUTSIDE_FIT_BAND)
        else:
            labels.append(None)
    for lo, hi in fit.left_alone_hz:  # the core's reason covers the whole feature the fit left alone
        inside = np.flatnonzero((freqs >= lo) & (freqs <= hi) & (freqs >= low) & (freqs <= high)).tolist()
        reason = (LEFT_BY_BRIEF if any(labels[at] == LEFT_BY_BRIEF for at in inside)
                  else ReasonCode.LIMITED_BY_SPATIAL_EXCLUSION.value)
        for at in inside:
            labels[at] = reason
    return _runs(freqs, labels)


def role_result(fit: LinearizationFit) -> dict[str, Any]:
    """One role's fit, as the answer states it: what it leaves and what it costs."""
    gains = [one.gain for one in fit.filters]
    rms, peak = fit.uncorrected_residual_db
    composed = branch_chain_peak_db([one.to_dict() for one in fit.filters]) if fit.filters else 0.0
    return {"filters": len(fit.filters), "fit_band_hz": [round(edge, 1) for edge in fit.fit_band_hz],
            "residual_db": {"before": {"rms": round(rms, 2), "max": round(peak, 2)},
                            "after": {"rms": round(fit.residual_rms_db, 2), "max": round(fit.residual_max_db, 2)}},
            "largest_boost_db": max([0.0, *gains]), "largest_cut_db": min([0.0, *gains]),
            "composed_boost_db": round(max(0.0, composed), 2), "giveback_db": round(fit.correction_giveback_db, 2)}


def repeat_spread_db(envelope: EnvelopeCurve, fit: LinearizationFit) -> dict[str, float] | None:
    """The repeat spread over the fit band, dB: its median and its largest."""
    inside = (envelope.freqs_hz >= fit.fit_band_hz[0]) & (envelope.freqs_hz <= fit.fit_band_hz[1])
    if envelope.sigma_db is None or not inside.any():
        return None
    spread = envelope.sigma_db[inside]
    return {"median": round(float(np.median(spread)), 2), "max": round(float(np.max(spread)), 2)}
