# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Driver filters fitted to the model's brief: the brief's reader, the vocabulary and cloud each role's brief
asks of :func:`~jasper.active_speaker.linearization_fit.fit_driver_linearization`, and the driver door's own
judgment of each filter the fit emits (ADR-0460, ADR-0461). Every default is the fit's own value. No I/O."""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from typing import Any

import numpy as np

from jasper.active_speaker.branch_chain import branch_chain_peak_db
from jasper.active_speaker.linearization_envelope import EnvelopeCurve, ReasonCode, spatial_exclusion_limit
from jasper.active_speaker.linearization_fit import (
    ENVELOPE_NONZERO_EPS_DB, FitVocabulary, Held, LinearizationFilter, LinearizationFit, complex_correction_response,
)
from jasper.audio_measurement.peq import MIN_FILTER_GAIN_DB
from jasper.platform.biquad import EVALUABLE_Q_MAX, EVALUABLE_Q_MIN

from ._prescription_common import BlendPrescriptionRefused
from .driver_prescription import (
    BOOST_ABOVE_PASSBAND, GAIN_BELOW_PROTECTION_FLOOR, check_driver_bounds, check_protection_floor, check_shelf_placement,
)
from .intervention import LINEARIZATION_MIN_PAIRED_OCCURRENCES, BranchFits, CloudFitTerms
from .room_fit import BOOST_MODES, BriefRefused, brief_band, brief_number, runs_hz

#: Brief fields a role's override may also hold.
FIELDS = ("boost", "max_boost_db", "max_cut_db", "max_filters", "q_range", "band_hz", "leave_hz", "stop_at_db")
#: Brief fields only the whole brief holds, each with its values; the first is the default. ``trims``: ``keep``
#: pins no trim, so the tune keeps the base's; ``solve`` pins each role's solved trim. See ADR-0466.
WHOLE_BRIEF_FIELDS = {"trims": ("keep", "solve")}
#: Why a stretch of a role's radiating band carries no correction: the brief left it, or the envelope's reason.
LEFT_BY_BRIEF = "left_by_brief"
#: A shelf the door may no longer place once the judge dropped the Lowshelf lead it trailed.
SHELF_UNPLACEABLE = "shelf_without_its_lead"
OUTSIDE_FIT_BAND = "outside_fit_band"


#: The vocabulary a role fits with before its declared fit budget, whose ``max_filters`` and ``max_gain_db``
#: replace these: the defaults ``fit driver --help`` prints.
HELP_VOCABULARY = FitVocabulary(allow_boost=True)


def brief_defaults(vocabulary: FitVocabulary = HELP_VOCABULARY) -> dict[str, Any]:
    """The whole brief when it names nothing: each whole-brief field's first value, and a role's fit's own values."""
    return {**{field: values[0] for field, values in WHOLE_BRIEF_FIELDS.items()},
            "boost": "admitted" if vocabulary.allow_boost else "none",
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


def driver_brief(raw: Any, vocabularies: Mapping[str, FitVocabulary]) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """The whole-brief fields, and each role's whole brief, every field filled. A top-level field sets every role;
    a role's own object overrides it for that role. ``vocabularies`` holds each role's fit as declared: the defaults."""
    raw = {} if raw is None else raw
    if not isinstance(raw, Mapping):
        raise BriefRefused("brief", "a brief must be a JSON object")
    valid = [*WHOLE_BRIEF_FIELDS, *FIELDS, *vocabularies]
    if unknown := sorted(set(map(str, raw)) - set(valid)):
        raise BriefRefused(unknown[0], f"unknown brief field(s) or role(s): {', '.join(unknown)}", {"valid": valid})
    whole = {field: raw.get(field, brief_defaults()[field]) for field in WHOLE_BRIEF_FIELDS}
    for field, value in whole.items():
        if value not in WHOLE_BRIEF_FIELDS[field]:
            raise BriefRefused(field, f"{field} must be one of {', '.join(WHOLE_BRIEF_FIELDS[field])}",
                               {"valid": list(WHOLE_BRIEF_FIELDS[field])})
    shared = {field: _field(field, value) for field, value in raw.items() if field in FIELDS}
    briefs = {}
    for role, vocabulary in vocabularies.items():
        own = raw.get(role, {})
        if not isinstance(own, Mapping) or (unknown := sorted(set(map(str, own)) - set(FIELDS))):
            raise BriefRefused(role, f"a role's brief holds brief fields only: {', '.join(FIELDS)}", {"valid": list(FIELDS)})
        defaults = brief_defaults(vocabulary)
        briefs[role] = {**{field: defaults[field] for field in FIELDS}, **shared,
                        **{field: _field(field, value) for field, value in own.items()}}
    return whole, briefs


def leave_bands_hz(brief: Mapping[str, Any]) -> tuple[tuple[float, float], ...]:
    """The bands the brief leaves alone."""
    return tuple(tuple(one) for one in brief["leave_hz"])


def briefed(brief: Mapping[str, Any], vocabulary: FitVocabulary, cloud: CloudFitTerms | None,
            judge: Callable[[tuple[LinearizationFilter, ...]], tuple[LinearizationFilter, ...]],
            ) -> tuple[FitVocabulary, CloudFitTerms | None]:
    """The vocabulary and cloud one role's brief asks of the fit: ``band_hz`` narrows the fit's band, and
    ``leave_hz`` joins the bands no cut may be centred in."""
    low, high = brief["q_range"]

    def clipped(filters: tuple[LinearizationFilter, ...]) -> tuple[LinearizationFilter, ...]:
        # The designer's sub-3 dB peaks take Q 2 whatever the range: the brief's range holds.
        return judge(tuple(replace(one, q=min(max(one.q, low), high)) if one.biquad_type == "Peaking" else one
                           for one in filters))

    vocabulary = replace(vocabulary, allow_boost=brief["boost"] != "none", boost_checks=brief["boost"] != "any",
                         max_boost_db=brief["max_boost_db"], max_gain_db=brief["max_cut_db"],
                         max_filters=brief["max_filters"], q_range=(low, high), stop_at_db=brief["stop_at_db"],
                         band_hz=None if brief["band_hz"] is None else tuple(brief["band_hz"]), judge=clipped)
    if leave := leave_bands_hz(brief):
        cloud = replace(cloud or CloudFitTerms(), excluded_bands_hz=(*(cloud.excluded_bands_hz if cloud else ()), *leave))
    return vocabulary, cloud


def door_judge(role: str, passbands: Mapping[str, Any], floors: Mapping[str, float], roles: Sequence[str],
               verdicts: dict[str, list[dict[str, Any]]], brief: Mapping[str, Any],
               ) -> Callable[[tuple[LinearizationFilter, ...]], tuple[LinearizationFilter, ...]]:
    """The driver door's own judgment of each filter in turn, as written (gain toward zero to 0.01 dB, Hz to 0.1,
    Q to 0.001): a boost the protection floor refuses shrinks to the largest gain the door admits; a filter the
    door refuses otherwise, a shelf the door may no longer place (its lead was dropped), or a boost it advises on
    as above the passband, is dropped. So is a filter (a shelf by its corner) the brief keeps out: in ``leave_hz``
    or outside ``band_hz``. ``verdicts[role]`` holds what it shrank or dropped, with the numbers."""
    bands = {name: tuple(band) for name, band in passbands.items()}
    band = brief["band_hz"]
    kept_out = (*(() if band is None else ((0.0, band[0]), (band[1], math.inf))), *leave_bands_hz(brief))

    def refused(chain: list[LinearizationFilter]) -> dict[str, Any] | None:
        entries = tuple({"role": role, **one.to_dict()} for one in chain)
        try:
            check_shelf_placement(entries)
        except BlendPrescriptionRefused:
            return {"code": SHELF_UNPLACEABLE}
        try:
            _, advisories = check_driver_bounds(entries, bands, roles)
            check_protection_floor(entries, bands, floors)
        except BlendPrescriptionRefused as exc:
            return {"code": exc.reason, **dict(exc.evidence or {})}
        last = len(chain) - 1
        return next(({"code": one.code, "value": one.value, "limit": one.limit} for one in advisories
                     if one.code == BOOST_ABOVE_PASSBAND and one.at.get("filter") == last), None)

    def judge(filters: tuple[LinearizationFilter, ...]) -> tuple[LinearizationFilter, ...]:
        kept: list[LinearizationFilter] = []
        verdicts[role] = []
        for one in filters:
            one = replace(one, freq=round(one.freq, 1), q=round(one.q, 3), gain=math.trunc(one.gain * 100) / 100)
            verdict: dict[str, Any] | None = ({"code": LEFT_BY_BRIEF} if any(low <= one.freq <= high for low, high in kept_out)
                       else refused([*kept, one]))
            if verdict is None:
                kept.append(one)
                continue
            shrunk = 0.0
            if one.gain > 0.0 and verdict["code"] == GAIN_BELOW_PROTECTION_FLOOR:
                low, high = 0.0, one.gain
                for _ in range(20):
                    middle = (low + high) / 2
                    low, high = (middle, high) if refused([*kept, replace(one, gain=middle)]) is None else (low, middle)
                shrunk = math.trunc(low * 100) / 100
            if shrunk >= MIN_FILTER_GAIN_DB:
                kept.append(replace(one, gain=shrunk))
            verdicts[role].append(_row(Held(one, verdict["code"], shrunk if shrunk >= MIN_FILTER_GAIN_DB else None,
                                            verdict.get("value"), verdict.get("limit"))))
        return tuple(kept)

    return judge


def _row(held: Held, code: str | None = None) -> dict[str, Any]:
    one = held.filter
    return {"type": one.biquad_type, "freq_hz": round(one.freq, 1), "gain_db": round(one.gain, 2),
            "q": round(one.q, 3),
            "kept_db": None if held.kept_db is None else round(held.kept_db, 2), "code": code or held.code,
            **{key: round(value, 2) for key, value in (("value", held.value), ("limit", held.limit)) if value is not None}}


def uncorrected_hz(fit: LinearizationFit, envelope: EnvelopeCurve, radiating_hz: tuple[float, float] | None,
                   leave: Sequence[tuple[float, float]], moving: Sequence[tuple[float, float]]) -> list[dict[str, Any]]:
    """The stretches of the role's radiating and fit bands the fit left alone, each with why, from what overlaps it:
    the brief left it, a moving feature (its code), the envelope (its code), or the fit's own band left it out."""
    freqs = envelope.freqs_hz
    low, high = radiating_hz or (freqs[0], freqs[-1])
    low, high = min(low, fit.fit_band_hz[0]), max(high, fit.fit_band_hz[1])
    moved = spatial_exclusion_limit(freqs, moving) <= 0.0
    labels: list[str | None] = []
    for index, freq in enumerate(freqs):
        reason = envelope.reason[index]
        if not low <= freq <= high:
            labels.append(None)
        elif any(lo <= freq <= hi for lo, hi in leave):
            labels.append(LEFT_BY_BRIEF)
        elif envelope.allowed_depth_db[index] <= ENVELOPE_NONZERO_EPS_DB:
            labels.append(OUTSIDE_FIT_BAND if reason is ReasonCode.FITTED else reason.value
                          if reason is not ReasonCode.LIMITED_BY_SPATIAL_EXCLUSION or moved[index] else LEFT_BY_BRIEF)
        elif not fit.fit_band_hz[0] <= freq <= fit.fit_band_hz[1]:
            labels.append(OUTSIDE_FIT_BAND)
        else:
            labels.append(None)
    rows = [{"hz": hz, "reason": label} for label in set(labels) - {None}
            for hz in runs_hz(freqs, np.array([one == label for one in labels]))]
    return sorted(rows, key=lambda row: row["hz"][0])


def role_answers(branches: BranchFits, briefs: Mapping[str, Mapping[str, Any]], verdicts: Mapping[str, list[dict[str, Any]]],
                 radiating: Mapping[str, tuple[float, float] | None], clouds: Mapping[str, CloudFitTerms],
                 fits: Sequence[tuple[str, BranchFits]]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Each role's fit as the answer states it, and how far to trust it: ``fits`` is every kept take's fit."""
    roles, trust = {}, {}
    for role, fit in branches.fits.items():
        envelope, leave = branches.envelopes[role], leave_bands_hz(briefs[role])
        moving = [band for band in (clouds[role].excluded_bands_hz if role in clouds else ()) if band not in leave]
        moved = spatial_exclusion_limit(envelope.freqs_hz, moving) <= 0.0
        held = [_row(one, LEFT_BY_BRIEF if one.code == ReasonCode.LIMITED_BY_SPATIAL_EXCLUSION.value and not moved[
            np.argmin(np.abs(envelope.freqs_hz - one.filter.freq))] else None) for one in fit.held]
        roles[role] = {**role_result(fit), "uncorrected_hz": uncorrected_hz(fit, envelope, radiating.get(role), leave, moving),
                       **({"held": [*held, *verdicts.get(role, ())]} if held or verdicts.get(role) else {}),
                       **({"left": [{"hz": list(band), "changed_db": _changed_db(fit, band)} for band in leave]} if leave else {})}
        sweeps = envelope.n_repeats + 1
        trust[role] = {"sweeps": sweeps,
                       "repeat_spread_db": repeat_spread_db(envelope, fit) if sweeps >= LINEARIZATION_MIN_PAIRED_OCCURRENCES
                       else "no spread",
                       "takes": len(fits) if len(fits) == 1 else [
                           {"take": take, "filters": len(other.fits[role].filters),
                            "largest_boost_db": max([0.0, *(one.gain for one in other.fits[role].filters)])}
                           for take, other in fits]}
    return roles, trust


def role_trims(chosen: Mapping[str, Any] | None, takes: Sequence[Mapping[str, Any] | None],
               base_db: Mapping[str, float], roles: Sequence[str]) -> dict[str, dict[str, Any]]:
    """Each role's trim, dB: the one solver's after the chosen take's filters (``chosen``), its max minus min over
    the kept takes solved with those same filters (``takes``), and the base tune's. See ADR-0466."""
    solved = [one["committed_db"] for one in takes if one and "committed_db" in one]
    rows = {}
    for role in roles:
        row: dict[str, Any] = {}
        if chosen and "committed_db" in chosen:
            values = [one[role] for one in solved]
            row = {"solved_db": round(chosen["committed_db"][role], 2), "n_takes": len(values),
                   **({"spread_db": round(max(values) - min(values), 2)} if len(values) > 1 else {})}
        elif chosen:
            row = {"reason": chosen["reason"]}
        rows[role] = {**row, "base_db": round(float(base_db.get(role, 0.0)), 2)}
    return rows


def _changed_db(fit: LinearizationFit, band: tuple[float, float]) -> float:
    """The largest change the emitted filters make inside ``band``, dB."""
    if not fit.filters:
        return 0.0
    freqs = np.geomspace(band[0], band[1], 32)
    return round(float(np.max(np.abs(20.0 * np.log10(np.abs(complex_correction_response(fit.filters, freqs)))))), 2)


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
