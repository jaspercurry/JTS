# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The default Layer-1a driver fit: ONE driver's ``DriverResponse`` and ``EnvelopeCurve`` give a cut-preferred
PEQ/shelf fit toward that driver's own target level, inside the envelope's per-bin depth. No I/O, no CamillaDSP
emission. See docs/active-speaker-tuning-layers-design.md "Layer 1a concretely".
"""
from __future__ import annotations

import math
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Mapping, NamedTuple, Sequence

import numpy as np

from jasper.active_speaker.declaration.fit_budget import DEFAULT_FIT_BUDGET, normalise_fit_budget
from jasper.active_speaker.drivers.envelope import (
    ENVELOPE_CEILING_SENTINEL_DB, EnvelopeCurve, ReasonCode, ladder_smooth,
)
from jasper.active_speaker.graph.branch_chain import branch_chain_peak_db, branch_headroom_db, chain_response
from jasper.active_speaker.graph.branch_target import (
    SIGNIFICANT_GAIN_DB, STOPBAND_GAIN_MARGIN_OCTAVES, BranchTarget, octave_scaled,
)
from jasper.active_speaker.graph.emit.ledger import MAX_PROGRAM_HEADROOM_DB
from jasper.audio_measurement.response.peq import MIN_FILTER_GAIN_DB, PEQ, design_peq, predicted_response
from jasper.audio_measurement.response.series_stats import SILENT_BAND_DB, magnitude_db, power_mean_db
from jasper.camilla.config_contract import DEFAULT_SAMPLE_RATE
from jasper.platform.biquad import PEAK_EPS_DB, SHELF_Q

if TYPE_CHECKING:
    from jasper.audio_measurement.program_analysis.model import DriverResponse

# One filter's cut ceiling, dB.
PER_FILTER_CUT_CAP_DB: float = DEFAULT_FIT_BUDGET["max_gain_db"]

# Bound on how far below its own core-passband peak the whole fit may settle, dB. 18 dB covers the measured JTS3
# tweeter deficit (14.2-14.3 dB at the reference-tier confidence ceiling) with margin. It costs max SPL, disclosed as
# ``correction_giveback_db``. ``target_level_db`` itself is not clamped.
MAX_NORMALIZATION_SPEND_DB: float = DEFAULT_FIT_BUDGET["max_giveback_db"]

# Smoothed slope, dB/octave, above which the fit band is a tilted shelf and not local ripple. Only a RISING slope
# fires the shelf stage; a falling top octave is :func:`_hf_continuation_stage`'s work.
SHELF_SLOPE_THRESHOLD_DB_PER_OCT: float = 3.0

# Filters per driver, shelf + peaking.
MAX_FILTERS_PER_DRIVER: int = DEFAULT_FIT_BUDGET["max_filters"]

# An allowed depth at or below this is "nothing here" (float noise or a taper's asymptotic tail).
ENVELOPE_NONZERO_EPS_DB: float = 0.05
#: Why the lift stage held a boost back: the program's headroom capped it, the measurement contradicts it (#2599), or
#: it aimed at a moving feature (#1967).
HELD_BY_HEADROOM = "boost_held_by_headroom"
HELD_BY_MEASUREMENT = "boost_against_measurement"
HELD_BY_EXCLUSION = "boost_aimed_at_excluded_band"

_MIN_FILTER_GAIN_DB: float = MIN_FILTER_GAIN_DB

_PEAKING_Q_MAX: float = 8.0

# Lowest Q, so the WIDEST bell: a boost's half-gain radius sets how far from an excluded band it is still dropped
# (#1967; Q 1.0 -> +/-0.68 octaves, Q 0.5 -> +/-1.25, Q 0.3 -> +/-1.85).
_PEAKING_Q_MIN: float = 1.0
_PEAKING_FLATNESS_TARGET_DB: float = 1.0

_OCTAVE_BAND_CENTERS_HZ: tuple[float, ...] = (
    250.0, 500.0, 1000.0, 2000.0, 4000.0, 8000.0, 12000.0, 16000.0, 20000.0,
)

# Low bound of the CD-horn stage's repeat-agreement band.
HF_COMPENSATION_BAND_LO_HZ: float = 4_000.0

# Repeat-agreement gate (#1668): the ladder-smoothed max-min spread across the sweeps must stay under these limits over
# the compensation band, or the stage does not fire. Two tiers because measurement noise grows with frequency (UMIK-2
# with its stock calibration: ~+/-1.5 dB at 12 kHz, +/-2.3 dB at 16 kHz).
HF_AGREEMENT_LIMIT_LOW_DB: float = 1.0
HF_AGREEMENT_LIMIT_HIGH_DB: float = 2.0

_HF_AGREEMENT_TIER_SPLIT_HZ: float = 10_000.0

# Fewest sweeps (primary + repeats) the agreement gate needs. In step with
# ``drivers.branch_fit.LINEARIZATION_MIN_PAIRED_OCCURRENCES``; that module imports this one.
_HF_MIN_OCCURRENCES: int = 3

# Max error, dB, between the realized cuts and the wanted ones over [onset, ceiling]; above it the stage does not fire.
# 1.5 also caught ordinary raggedness on real curves; the worst mis-shape found in review measured 2.23 dB and must
# still be caught.
HF_REALIZATION_TOLERANCE_DB: float = 2.0

# CD-horn spend one Lowshelf can realize, dB: it passes HF_REALIZATION_TOLERANCE_DB at 11.27 and fails from ~11.9
# upward. More needs a different realization (stacked shelves, boost).
HF_SINGLE_SHELF_SPEND_CAP_DB: float = 11.0

# Tighter than the flattening loop's target because this fit tracks a SHAPED one: at 1.0 a real case stopped early
# (2 of 7 slots, 2.18 dB residual, refused); at 0.5 it lands at 1.27 dB.
_HF_RESIDUAL_FLATNESS_TARGET_DB: float = 0.5

# Max cut, dB, of the "taper" policy's trailing Highshelf: above the confidence ceiling nothing is measurable, so the
# relative lift is walked back down.
HF_TAPER_MAX_DB: float = 6.0

# The taper's corner above the confidence ceiling, when there is room: high enough that the transition stays
# unmeasured, low enough to act inside the band.
_HF_TAPER_CORNER_RATIO: float = 1.25

# CamillaDSP refuses the whole config at load when a corner is not strictly below Nyquist.
_HF_TAPER_NYQUIST_HZ: float = DEFAULT_SAMPLE_RATE / 2.0

# Above the confidence ceiling, by DECLARED driver class: "hold" adds nothing; "taper" appends a trailing Highshelf CUT
# (a metal dome's rising breakup, or an unknown driver). Keys must cover DRIVER_CLASSES exactly.
HF_CONTINUATION_POLICY: Mapping[str, str] = {
    "compression_horn": "hold",
    "soft_dome": "hold",
    "beryllium_diamond_dome": "hold",
    "ribbon_amt": "hold",
    "metal_dome": "taper",
    "unknown": "taper",
}


@dataclass(frozen=True)
class FitVocabulary:
    """What moves this fit may make. Facts about the speaker (way count, roles, pads, alignment) stay out."""

    allow_boost: bool = False
    #: One biquad's boost ceiling, dB.
    per_filter_boost_cap_db: float = MAX_PROGRAM_HEADROOM_DB
    #: Bands no LIFT filter may be AIMED at (#1967); cuts are untouched. Empty means "nothing contradicted", not "no
    #: evidence available".
    boost_excluded_bands_hz: tuple[tuple[float, float], ...] = ()

    max_filters: int = MAX_FILTERS_PER_DRIVER
    #: Minimum boost centre in Hz; a biquad's skirts extend below it.
    boost_floor_hz: float | None = None
    max_gain_db: float = PER_FILTER_CUT_CAP_DB
    max_giveback_db: float = MAX_NORMALIZATION_SPEND_DB
    composed_boost_cap_db: float = MAX_PROGRAM_HEADROOM_DB
    #: A boost's own ceiling, dB; None: ``max_gain_db``, which bounds a cut.
    max_boost_db: float | None = None
    #: A peaking filter's Q bounds and the residual RMS at which a peaking stage stops, dB.
    q_range: tuple[float, float] = (_PEAKING_Q_MIN, _PEAKING_Q_MAX)
    stop_at_db: float = _PEAKING_FLATNESS_TARGET_DB
    #: False: the measured-target and moving-feature bounds hold no boost back (#2599, #1967).
    boost_checks: bool = True
    #: The emitted cascade's last word before the claims are graded: it may only shrink or drop filters.
    judge: Callable[[tuple[LinearizationFilter, ...]], tuple[LinearizationFilter, ...]] | None = field(
        default=None, compare=False)
    #: The band the fit may correct in, Hz, intersected with its own; None: its own.
    band_hz: tuple[float, float] | None = None

    def budget_dict(self) -> dict[str, Any]:
        return {key: getattr(self, key) for key in DEFAULT_FIT_BUDGET}

    def with_budget(self, budget: Mapping[str, Any]) -> FitVocabulary:
        return replace(self, **normalise_fit_budget(budget))

    def to_dict(self) -> dict[str, Any]:
        return {
            "budget": self.budget_dict(),
            "allow_boost": self.allow_boost,
            "per_filter_boost_cap_db": self.per_filter_boost_cap_db,
            "boost_excluded_bands_hz": [
                [float(lo), float(hi)] for lo, hi in self.boost_excluded_bands_hz
            ],
        }


#: The default posture: cuts only.
CUT_ONLY_VOCABULARY = FitVocabulary()


@dataclass(frozen=True)
class LinearizationFilter:
    """One emitted filter. Not :class:`jasper.audio_measurement.response.peq.PEQ`, which has no ``biquad_type``."""

    biquad_type: str  # "Peaking" | "Highshelf" | "Lowshelf"
    freq: float
    q: float
    gain: float

    def to_dict(self) -> dict[str, float | str]:
        return {
            "biquad_type": self.biquad_type,
            "freq": self.freq,
            "q": self.q,
            "gain": self.gain,
        }


class Held(NamedTuple):
    """A filter the fit wanted and did not emit whole: ``kept_db`` is the gain it kept (None: dropped)."""

    filter: LinearizationFilter
    code: str
    kept_db: float | None = None
    value: float | None = None
    limit: float | None = None


#: The persisted key naming the MICROPHONE that measured the round this entry came from.
MIC_TIER_FIELD = "mic_tier"


@dataclass(frozen=True)
class LinearizationFit:
    """One driver's fitted linearization: diagnostics of this driver, no claim that the whole speaker is flat.

    ``fit_band_hz == (0.0, 0.0)`` means no fit was attempted (the envelope allows correction nowhere). The residuals
    hold inside the fit band only; ``observe_octave_summary`` is achieved minus target per octave, to the grid's top.
    Both are read on the biquads CamillaDSP realizes, never on the designer's Lorentzian.
    """

    role: str
    filters: tuple[LinearizationFilter, ...]
    fit_band_hz: tuple[float, float]
    target_level_db: float
    residual_rms_db: float
    residual_max_db: float
    reason_summary: Mapping[str, str]
    mic_tier: str
    driver_class: str
    n_repeats: int
    observe_octave_summary: Mapping[str, float] = field(default_factory=dict)
    # LEVEL this correction removed from its own core band, POSITIVE dB, measured before against after as a power
    # average. It must not place the trim: ``resolve_trims_after_fit`` reads ``branch_level_bands_hz`` instead, and
    # using this one shipped the jts3 horn tweeter 3.67 dB hot.
    correction_giveback_db: float = 0.0
    vocabulary: FitVocabulary = CUT_ONLY_VOCABULARY
    position_spread_db: Mapping[str, float | None] | None = None
    class_prior_hz: Mapping[str, float] = field(default_factory=dict)
    #: The measured curve's RMS and largest residual against the fit's target over the fit band, before any filter, dB.
    uncorrected_residual_db: tuple[float, float] = (0.0, 0.0)
    #: Each filter the fit wanted and did not emit whole: a peak it may not cut, a boost it held back.
    held: tuple[Held, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "composed_boost_cap_db": self.vocabulary.composed_boost_cap_db,
            "budget": self.vocabulary.budget_dict(),
            "filters": [f.to_dict() for f in self.filters],
            "fit_band_hz": list(self.fit_band_hz),
            "target_level_db": self.target_level_db,
            "residual_rms_db": self.residual_rms_db,
            "residual_max_db": self.residual_max_db,
            "reason_summary": dict(self.reason_summary),
            "position_spread_db": self.position_spread_db,
            "class_prior_hz": dict(self.class_prior_hz),
            MIC_TIER_FIELD: self.mic_tier,
            "driver_class": self.driver_class,
            "n_repeats": self.n_repeats,
            "observe_octave_summary": dict(self.observe_octave_summary),
            "correction_giveback_db": self.correction_giveback_db,
        }


def unavailable_fit(role: str, reason: str) -> dict[str, Any]:
    """The published fit document of a fit that has no numbers, and why."""
    return {"role": role, "reason_summary": {"unavailable": reason}}


def complex_correction_response(
    filters: Sequence[LinearizationFilter], freqs_hz: np.ndarray,
) -> np.ndarray:
    """The COMPLEX (minimum-phase) response of the emitted filters at ``freqs_hz``.

    A branch correction is SUMMED through the phase-dominated crossover, so a zero-phase magnitude model can land
    further off than leaving the filters out (JTS3, #1667: 2.0 dB mistracking against 1.7 dB uncorrected and ~0.5 dB for
    this model). Apply it in the LINEAR domain: ``W * complex_correction_response(...)``.
    """
    return chain_response([f.to_dict() for f in filters], freqs_hz)


def response_db(filters: Sequence[LinearizationFilter], freqs_hz: np.ndarray) -> np.ndarray:
    return magnitude_db(complex_correction_response(filters, freqs_hz))


def _peaking(peqs: Iterable[PEQ]) -> list[LinearizationFilter]:
    return [LinearizationFilter(biquad_type="Peaking", freq=p.freq, q=p.q, gain=p.gain) for p in peqs]


def _design_cuts(
    curve_db: np.ndarray, target_db: np.ndarray, grid_hz: np.ndarray, envelope: EnvelopeCurve,
    vocabulary: FitVocabulary, left: list[PEQ], *, band_hz: tuple[float, float], max_filters: int, stop_at_db: float,
) -> list[PEQ]:
    """The peaking cuts that bring ``curve_db`` down to ``target_db`` over ``band_hz``, each bin capped by the
    envelope; ``left`` gets the peaks that :func:`_leave` holds back."""
    return design_peq(
        curve_db, target_db, grid_hz, leave=_leave(envelope), left=left,
        f_low=band_hz[0], f_high=band_hz[1],
        max_filters=max_filters,
        max_cut_db=-np.minimum(vocabulary.max_gain_db, envelope.allowed_depth_db),
        max_boost_db=0.0,
        cuts_only=True,
        flatness_target_db=stop_at_db,
        q_min=vocabulary.q_range[0],
        q_max=vocabulary.q_range[1],
        min_filter_gain_db=_MIN_FILTER_GAIN_DB,
    )


def _power_band_average_db(magnitude_db: np.ndarray, mask: np.ndarray) -> float:
    """Power-domain mean over ``mask``, dB; 0.0 on an empty mask."""
    return power_mean_db(magnitude_db[mask], SILENT_BAND_DB) if mask.any() else 0.0


def _envelope_disclosures(envelope: EnvelopeCurve) -> dict[str, Any]:
    indices = {str(int(center)): int(np.argmin(np.abs(envelope.freqs_hz - center)))
               for center in _OCTAVE_BAND_CENTERS_HZ
               if envelope.freqs_hz[0] <= center <= envelope.freqs_hz[-1]}
    spread = envelope.position_spread_db
    return {
        "reason_summary": {center: envelope.reason[idx].value for center, idx in indices.items()},
        "position_spread_db": None if spread is None else {
            center: float(spread[idx]) if np.isfinite(spread[idx]) else None for center, idx in indices.items()
        },
        "class_prior_hz": envelope.class_prior_hz,
    }


def _empty_fit(envelope: EnvelopeCurve) -> LinearizationFit:
    return LinearizationFit(
        role=envelope.role,
        filters=(),
        fit_band_hz=(0.0, 0.0),
        target_level_db=0.0,
        residual_rms_db=0.0,
        residual_max_db=0.0,
        **_envelope_disclosures(envelope),
        mic_tier=envelope.mic_tier,
        driver_class=envelope.driver_class,
        n_repeats=envelope.n_repeats,
        observe_octave_summary={},
    )


def _observe_octave_summary(
    grid_hz: np.ndarray, working_db: np.ndarray, target_curve_db: np.ndarray,
) -> dict[str, float]:
    """Achieved minus target, dB, at each octave centre to the grid's own top, whatever the fit band."""
    out: dict[str, float] = {}
    for center in _OCTAVE_BAND_CENTERS_HZ:
        if center < grid_hz[0] or center > grid_hz[-1]:
            continue
        idx = int(np.argmin(np.abs(grid_hz - center)))
        out[str(int(center))] = float(working_db[idx] - target_curve_db[idx])
    return out


def _core_or_fallback_mask(
    envelope: EnvelopeCurve, envelope_mask: np.ndarray,
) -> np.ndarray:
    """Mic-trusted bins inside the fit band; use the full band if empty."""
    mic_trust = envelope.terms[ReasonCode.LIMITED_BY_MIC_TIER]
    core = np.isclose(mic_trust, ENVELOPE_CEILING_SENTINEL_DB) & envelope_mask
    return core if core.any() else envelope_mask


def _target_and_plateau_db(
    smoothed_db: np.ndarray, level_mask: np.ndarray,
) -> tuple[float, float]:
    """``(target_level_db, plateau_level_db)``: the median and the maximum of ``level_mask``. The median, not the
    minimum, so one dip does not set the level the whole band is cut to.
    """
    band = smoothed_db[level_mask]
    return float(np.median(band)), float(np.max(band))


def _adaptive_band_trim(
    grid_hz: np.ndarray,
    smoothed_db: np.ndarray,
    envelope_mask: np.ndarray,
    target_level_db: float,
) -> tuple[int, int]:
    """The fit band's inclusive ``(lo_idx, hi_idx)`` in the grid.

    The seed is every ``envelope_mask`` bin within one cut budget of the target: curve shape, not mic trust, because a
    driver's acoustic rolloff has nothing to do with mic trust. From there it grows until the smoothed curve drops
    below the floor or the mask ends.
    """
    idxs = np.flatnonzero(envelope_mask)
    floor_db = target_level_db - PER_FILTER_CUT_CAP_DB
    within_budget = envelope_mask & (smoothed_db >= floor_db)
    seed_idxs = np.flatnonzero(within_budget)
    if seed_idxs.size:
        seed_lo, seed_hi = int(seed_idxs[0]), int(seed_idxs[-1])
    else:
        # Nothing within budget: a 1-bin band at the closest bin.
        nearest = int(idxs[np.argmin(np.abs(smoothed_db[idxs] - target_level_db))])
        seed_lo = seed_hi = nearest

    lo_bound = int(idxs[0])
    fit_lo_idx = seed_lo
    for i in range(seed_lo, lo_bound - 1, -1):
        if not envelope_mask[i] or smoothed_db[i] < floor_db:
            break
        fit_lo_idx = i

    hi_bound = int(idxs[-1])
    fit_hi_idx = seed_hi
    for i in range(seed_hi, hi_bound + 1):
        if not envelope_mask[i] or smoothed_db[i] < floor_db:
            break
        fit_hi_idx = i

    return fit_lo_idx, fit_hi_idx


def _leave(envelope: EnvelopeCurve) -> np.ndarray | None:
    """Where no cut may be centred: a moving feature (ADR-0430) or a band the brief leaves. A peak there gets the
    filter the search would place, applied to its residual and never emitted, so the search goes on past it."""
    excluded = envelope.terms.get(ReasonCode.LIMITED_BY_SPATIAL_EXCLUSION)
    return None if excluded is None else excluded <= 0.0


def _solve_band_mask(
    grid_hz: np.ndarray,
    band_mask: np.ndarray,
    radiating_band_hz: tuple[float, float] | None,
) -> np.ndarray:
    """``band_mask`` narrowed to the declared radiating band plus half an octave each side (#2523).

    Bins outside are EXCLUDED, not zero-targeted: a zeroed target is still a demand a greedy ``design_peq`` chases.
    Widened because a mask at the -3 dB edge refused cuts twice measured as genuine work. ``None`` or an EMPTY
    intersection narrows nothing.
    """
    if radiating_band_hz is None:
        return band_mask
    lo_hz, hi_hz = radiating_band_hz
    narrowed = band_mask & (
        (grid_hz >= octave_scaled(lo_hz, -STOPBAND_GAIN_MARGIN_OCTAVES))
        & (grid_hz <= octave_scaled(hi_hz, STOPBAND_GAIN_MARGIN_OCTAVES))
    )
    return narrowed if narrowed.any() else band_mask


def _shelf_stage(
    grid_hz: np.ndarray,
    smoothed_db: np.ndarray,
    band_mask: np.ndarray,
    fit_lo_hz: float,
    fit_hi_hz: float,
    target_level_db: float,
    plateau_level_db: float,
    *,
    shape_db: np.ndarray | None = None,
    vocabulary: FitVocabulary = CUT_ONLY_VOCABULARY,
) -> LinearizationFilter | None:
    """ONE cut-only Highshelf when the fit band rises faster than :data:`SHELF_SLOPE_THRESHOLD_DB_PER_OCT`.

    ``shape_db`` (#1817) is the branch's re-centred crossover shape. The regression removes it, so the branch's OWN
    slope arms the gate and not the crossover's (a flat tweeter behind a 2 kHz LR4 reads +5.6957 dB/oct raw, 0.0000
    with the shape removed).
    """
    if int(band_mask.sum()) < 2:
        return None
    slope_curve_db = smoothed_db if shape_db is None else smoothed_db - shape_db
    log2_f = np.log2(grid_hz[band_mask])
    slope_db_per_oct, intercept = np.polyfit(log2_f, slope_curve_db[band_mask], 1)
    if slope_db_per_oct <= SHELF_SLOPE_THRESHOLD_DB_PER_OCT:
        return None

    pred_lo = slope_db_per_oct * math.log2(fit_lo_hz) + intercept
    pred_hi = slope_db_per_oct * math.log2(fit_hi_hz) + intercept
    dev_lo = abs(pred_lo - target_level_db)
    dev_hi = abs(pred_hi - target_level_db)
    if dev_hi >= dev_lo:
        corner_hz, total_drop_db = fit_hi_hz, max(0.0, pred_hi - target_level_db)
    else:
        corner_hz, total_drop_db = fit_lo_hz, max(0.0, pred_lo - target_level_db)
    if total_drop_db <= 0.0:
        return None

    # What is left of the give-back budget after the plateau-to-target gap.
    remaining_budget_db = max(
        0.0, vocabulary.max_giveback_db - (plateau_level_db - target_level_db)
    )
    shelf_cut_db = min(total_drop_db, vocabulary.max_gain_db, remaining_budget_db)
    if shelf_cut_db < _MIN_FILTER_GAIN_DB:
        return None
    return LinearizationFilter(
        biquad_type="Highshelf", freq=corner_hz, q=SHELF_Q, gain=-shelf_cut_db,
    )


@dataclass(frozen=True)
class _HfContinuation:
    """``filters`` is empty when the stage does not fire, else lowshelf, peaking cuts, optional taper: the emitter wants
    the shelf first and the taper last.
    """

    filters: tuple[LinearizationFilter, ...]
    spend_db: float
    ceiling_hz: float
    #: The peaks its search could not cut, as :func:`_leave` says.
    left: tuple[PEQ, ...] = ()


_HF_INERT = _HfContinuation(filters=(), spend_db=0.0, ceiling_hz=0.0)


def _hf_confidence_ceiling_and_knee_hz(
    grid_hz: np.ndarray, mic_trust_term: np.ndarray,
) -> tuple[float, float]:
    """``(ceiling_hz, knee_hz)``: the first bin with no mic trust and the first bin without FULL mic trust; the grid's
    top when there is none.
    """
    zero_bins = np.flatnonzero(np.isclose(mic_trust_term, 0.0))
    ceiling_hz = (
        float(grid_hz[int(zero_bins[0])]) if zero_bins.size else float(grid_hz[-1])
    )
    below_sentinel = np.flatnonzero(
        ~np.isclose(mic_trust_term, ENVELOPE_CEILING_SENTINEL_DB)
    )
    knee_hz = (
        float(grid_hz[int(below_sentinel[0])])
        if below_sentinel.size else float(grid_hz[-1])
    )
    return ceiling_hz, knee_hz


def _hf_repeat_spread_ok(
    grid_hz: np.ndarray,
    primary: DriverResponse,
    ceiling_hz: float,
) -> bool:
    """Whether the sweeps agree well enough over the compensation band; too few sweeps do not.

    The primary is in the spread: an outlier that the repeats do not reproduce would size a lift several dB too hot.
    """
    occurrences: tuple[DriverResponse, ...] = (primary, *primary.repeat_responses)
    if len(occurrences) < _HF_MIN_OCCURRENCES:
        return False
    smoothed = np.stack([
        ladder_smooth(grid_hz, np.interp(grid_hz, o.freqs_hz, o.magnitude_db))
        for o in occurrences
    ])
    spread = np.max(smoothed, axis=0) - np.min(smoothed, axis=0)
    band = (grid_hz >= HF_COMPENSATION_BAND_LO_HZ) & (grid_hz <= ceiling_hz)
    low = band & (grid_hz < _HF_AGREEMENT_TIER_SPLIT_HZ)
    high = band & (grid_hz >= _HF_AGREEMENT_TIER_SPLIT_HZ)
    return not (np.any(spread[low] > HF_AGREEMENT_LIMIT_LOW_DB) or np.any(
        spread[high] > HF_AGREEMENT_LIMIT_HIGH_DB
    ))


def _hf_continuation_stage(
    grid_hz: np.ndarray,
    working_db: np.ndarray,
    target_curve_db: np.ndarray,
    target_level_db: float,
    plateau_level_db: float,
    envelope: EnvelopeCurve,
    primary: DriverResponse,
    fit_lo_hz: float,
    fit_hi_hz: float,
    filters: Sequence[LinearizationFilter],
    vocabulary: FitVocabulary,
) -> _HfContinuation:
    """The CD-horn stage (#1668): lift the top octave by the MEASURED deficit, with cuts only.

    It cuts below the compensation region by ``spend``; the later trim solve levels the branches back, so the top octave
    lands ``spend`` dB higher RELATIVELY. A gate that fails emits nothing rather than a guess.
    """
    mic_trust = envelope.terms[ReasonCode.LIMITED_BY_MIC_TIER]
    ceiling_hz, knee_hz = _hf_confidence_ceiling_and_knee_hz(grid_hz, mic_trust)

    # A woofer or mid that tops out below the mic knee has no top-octave deficit, and a band at or above the ceiling
    # holds no bin to size a lift from. A rising-slope Highshelf excludes this stage.
    if fit_hi_hz < knee_hz or fit_lo_hz >= ceiling_hz:
        return _HF_INERT
    if any(f.biquad_type == "Highshelf" for f in filters):
        return _HF_INERT
    if len(filters) >= vocabulary.max_filters:
        return _HF_INERT
    if not _hf_repeat_spread_ok(grid_hz, primary, ceiling_hz):
        return _HF_INERT

    ceiling_idx = int(np.argmin(np.abs(grid_hz - ceiling_hz)))

    # Against the target CURVE, not its level (#1817).
    deficit_db = target_curve_db - working_db
    measured_deficit_at_ceiling_db = float(max(0.0, deficit_db[ceiling_idx]))

    # Onset: the first bin above the trusted band's geometric midpoint from which the deficit stays positive to the
    # ceiling, so a lone blip does not count.
    trusted_mid_hz = math.sqrt(max(fit_lo_hz, 1.0) * knee_hz)
    onset_idx: int | None = None
    for i in range(len(grid_hz)):
        if grid_hz[i] <= trusted_mid_hz or i > ceiling_idx:
            continue
        if deficit_db[i] > _MIN_FILTER_GAIN_DB and bool(
            np.all(deficit_db[i:ceiling_idx + 1] > 0.0)
        ):
            onset_idx = i
            break
    if onset_idx is None or measured_deficit_at_ceiling_db <= 0.0:
        return _HF_INERT
    onset_hz = float(grid_hz[onset_idx])

    remaining_budget_db = max(
        0.0, vocabulary.max_giveback_db - (plateau_level_db - target_level_db)
    )
    spend = min(
        measured_deficit_at_ceiling_db,
        remaining_budget_db,
        HF_SINGLE_SHELF_SPEND_CAP_DB,
    )
    if spend < _MIN_FILTER_GAIN_DB:
        return _HF_INERT

    # 0 below onset, exactly ``spend`` at the ceiling and held there above it: the correction never RISES past
    # measurement confidence.
    scale = spend / measured_deficit_at_ceiling_db
    compensation_db = np.zeros_like(grid_hz)
    band = (np.arange(len(grid_hz)) >= onset_idx) & (np.arange(len(grid_hz)) <= ceiling_idx)
    compensation_db[band] = np.clip(
        np.maximum(0.0, deficit_db[band]) * scale, 0.0, spend
    )
    compensation_db[np.arange(len(grid_hz)) > ceiling_idx] = spend
    cut_target_db = compensation_db - spend

    shelf_gain_db = -min(spend, vocabulary.max_gain_db)
    lowshelf = LinearizationFilter(
        biquad_type="Lowshelf", freq=onset_hz, q=SHELF_Q, gain=shelf_gain_db,
    )
    lowshelf_db = response_db((lowshelf,), grid_hz)

    # 1 slot for the lowshelf, 1 for a taper if the policy wants one.
    policy = HF_CONTINUATION_POLICY[envelope.driver_class]
    slots_free = vocabulary.max_filters - len(filters)
    peaking_slots = slots_free - 1
    if policy == "taper" and peaking_slots >= 1:
        peaking_slots -= 1
    peaking_slots = max(0, peaking_slots)

    # Peaking cuts stay in the TRUSTED band; the top octave gets its lift from the give-back.
    hf_peaks: list[LinearizationFilter] = []
    left: list[PEQ] = []
    if peaking_slots > 0:
        hf_peaks = _peaking(_design_cuts(
            lowshelf_db, cut_target_db, grid_hz, envelope, vocabulary, left,
            band_hz=(fit_lo_hz, ceiling_hz), max_filters=peaking_slots, stop_at_db=_HF_RESIDUAL_FLATNESS_TARGET_DB,
        ))

    emitted = [lowshelf, *hf_peaks]
    realized_db = response_db(emitted, grid_hz)
    check_band = (grid_hz >= onset_hz) & (grid_hz <= ceiling_hz)
    if check_band.any():
        max_err = float(np.max(np.abs(realized_db - cut_target_db)[check_band]))
        if max_err > HF_REALIZATION_TOLERANCE_DB:
            return _HF_INERT

    if (
        policy == "taper"
        and len(filters) + len(emitted) < vocabulary.max_filters
        and ceiling_hz < _HF_TAPER_NYQUIST_HZ
    ):
        # The corner stays above ceiling_hz and strictly BELOW Nyquist, where CamillaDSP refuses the config.
        taper_hz = min(
            ceiling_hz * _HF_TAPER_CORNER_RATIO,
            math.sqrt(ceiling_hz * _HF_TAPER_NYQUIST_HZ),
        )
        taper_gain = -min(spend / 2.0, HF_TAPER_MAX_DB, vocabulary.max_gain_db)
        if -taper_gain >= _MIN_FILTER_GAIN_DB:
            emitted.append(LinearizationFilter(
                biquad_type="Highshelf", freq=taper_hz,
                q=SHELF_Q, gain=taper_gain,
            ))

    return _HfContinuation(
        filters=tuple(emitted), spend_db=spend, ceiling_hz=ceiling_hz, left=tuple(left),
    )


# 24 halvings take a 12 dB range well under a micro-dB.
_CUT_REDUCTION_BISECTION_STEPS: int = 24

# Slack, dB, on the permitted-headroom test. Not float noise: at 1e-6 one far-field bin at -0.0034 dB headroom vetoed a
# whole shrink (0.00 of a wanted 4.00 dB delivered).
_CUT_REDUCTION_EPS_DB: float = ENVELOPE_NONZERO_EPS_DB


def reduce_cuts_for_lift(
    filters: Sequence[LinearizationFilter],
    wanted_db: np.ndarray,
    headroom_db: np.ndarray,
    grid_hz: np.ndarray,
) -> tuple[tuple[LinearizationFilter, ...], np.ndarray]:
    """Spend a wanted lift by SHRINKING this fit's own cuts, deepest first: free, no slot, exactly invertible, where a
    boost over a cut is two filters that fight. Returns the filters and the lift delivered per bin.

    ``wanted_db`` is how much lift is USEFUL (``>= 0``); ``headroom_db`` is how much is PERMITTED (may be negative or
    ``+inf``) and stops a cut that tames a peak from unwinding to fill an unrelated dip.
    """
    grid = np.asarray(grid_hz, dtype=np.float64)
    wanted = np.maximum(np.asarray(wanted_db, dtype=np.float64), 0.0)
    permitted = np.asarray(headroom_db, dtype=np.float64)
    delivered_total = np.zeros_like(wanted)
    if not filters or not np.any(wanted > 0.0):
        return tuple(filters), delivered_total

    order = sorted(range(len(filters)), key=lambda i: filters[i].gain)
    out = list(filters)
    for i in order:
        original = out[i]
        if original.gain >= -_MIN_FILTER_GAIN_DB:
            continue
        if not np.any(wanted > 0.0):
            break
        base_db = response_db((original,), grid)
        budget = -float(original.gain)

        def _delivered(shrink_db: float, _base=base_db, _f=original) -> np.ndarray:
            return response_db((replace(_f, gain=_f.gain + shrink_db),), grid) - _base

        def _fits(shrink_db: float) -> bool:
            return bool(
                np.all(
                    _delivered(shrink_db) <= permitted + _CUT_REDUCTION_EPS_DB
                )
            )

        if _fits(budget):
            shrink = budget
        else:
            lo, hi = 0.0, budget
            for _ in range(_CUT_REDUCTION_BISECTION_STEPS):
                mid = 0.5 * (lo + hi)
                if _fits(mid):
                    lo = mid
                else:
                    hi = mid
            shrink = lo
        if shrink < _MIN_FILTER_GAIN_DB:
            continue
        gained = np.maximum(_delivered(shrink), 0.0)
        delivered_total = delivered_total + gained
        wanted = np.maximum(wanted - gained, 0.0)
        permitted = permitted - gained
        new_gain = original.gain + shrink
        out[i] = replace(original, gain=0.0 if new_gain >= -_MIN_FILTER_GAIN_DB else new_gain)
    kept = tuple(f for f in out if abs(f.gain) >= _MIN_FILTER_GAIN_DB)
    return kept, delivered_total


def _boost_evidence_verdicts(
    boosts: Sequence[LinearizationFilter],
    grid_hz: np.ndarray,
    measured_headroom_db: np.ndarray,
    claim_mask: np.ndarray,
    held: list[Held] | None = None,
) -> list[LinearizationFilter]:
    """The ``boosts`` the MEASUREMENT supports (#2599): one is dropped only when ``measured_headroom_db`` (target minus
    measured) is ``<= 0`` at EVERY claimed bin inside its half-gain bandwidth.

    Read against the measurement and not the working curve: a cut's skirts can drag that curve down and make a deficit
    the measurement never had.
    """
    kept: list[LinearizationFilter] = []
    for boost in boosts:
        own_db = response_db((boost,), grid_hz)
        action = (own_db >= boost.gain / 2.0) & claim_mask
        # No bin the fit makes a claim over: this bound abstains.
        if not np.any(action) or float(np.max(measured_headroom_db[action])) > 0.0:
            kept.append(boost)
        elif held is not None:
            held.append(Held(boost, HELD_BY_MEASUREMENT, None, float(np.max(measured_headroom_db[action])), 0.0))
    return kept


def _boost_exclusion_verdicts(
    boosts: Sequence[LinearizationFilter],
    grid_hz: np.ndarray,
    excluded_bands_hz: Sequence[tuple[float, float]],
    held: list[Held] | None = None,
) -> list[LinearizationFilter]:
    """The ``boosts`` not AIMED at an excluded band (#1967): one is dropped when it puts half its own gain or more
    inside a band.

    Relative to the filter's own gain, so scale-free: a +1 dB bell centred in the band goes, an +11.67 dB bell 0.7
    octaves away is spill and stays. An absolute dB threshold refused 94.4% of randomized multi-dip fits. What the
    surviving skirts put inside a band is accepted.
    """
    band_masks = [
        mask for mask in (
            (grid_hz >= lo_hz) & (grid_hz <= hi_hz) for lo_hz, hi_hz in excluded_bands_hz
        ) if np.any(mask)
    ]
    kept: list[LinearizationFilter] = []
    for boost in boosts:
        own_db = response_db((boost,), grid_hz)
        inside_db = max((float(np.max(own_db[mask])) for mask in band_masks), default=0.0)
        if inside_db < boost.gain / 2.0:
            kept.append(boost)
        elif held is not None:
            held.append(Held(boost, HELD_BY_EXCLUSION, None, inside_db, boost.gain / 2.0))
    return kept


def _lift_stage(
    grid_hz: np.ndarray,
    working_db: np.ndarray,
    target_curve_db: np.ndarray,
    envelope: EnvelopeCurve,
    band_mask: np.ndarray,
    filters: Sequence[LinearizationFilter],
    vocabulary: FitVocabulary,
    *,
    measured_db: np.ndarray,
    lift_mask: np.ndarray | None = None,
    contribution: np.ndarray | None = None,
    gain_permitted: np.ndarray | None = None,
    held: list[Held] | None = None,
) -> tuple[LinearizationFilter, ...]:
    """Raise the bands a cut-only fit had to leave dark. Returns the WHOLE cascade, with its own cuts possibly shrunk.

    :func:`reduce_cuts_for_lift` first (free), then boost filters for the residue. ``contribution`` (#1968) scales the
    WANTED deficit by the branch's own-output fraction; it never scales a cut.
    """
    if not vocabulary.allow_boost:
        return tuple(filters)

    # PERMITTED lift: distance to target (negative above it), read over the whole fit band and not ``lift_mask``,
    # since a skirt must not overshoot past the handoff.
    headroom_db = np.where(band_mask, target_curve_db - working_db, np.inf)
    # WANTED lift: only where the driver radiates (#1809), and no more than the envelope allows.
    wanted_mask = band_mask if lift_mask is None else lift_mask
    deficit_db = np.clip(
        np.where(wanted_mask, target_curve_db - working_db, 0.0), 0.0, None,
    )
    if contribution is not None:
        deficit_db = deficit_db * np.clip(contribution, 0.0, 1.0)
    wanted = np.minimum(
        deficit_db, np.maximum(envelope.allowed_depth_db, 0.0),
    )
    if (float(np.max(wanted)) if wanted.size else 0.0) < _MIN_FILTER_GAIN_DB:
        return tuple(filters)

    reduced, delivered = reduce_cuts_for_lift(
        filters, wanted, headroom_db, grid_hz,
    )
    residue = np.clip(wanted - delivered, 0.0, None)
    if vocabulary.boost_floor_hz is not None:
        below_floor = grid_hz < vocabulary.boost_floor_hz
        residue = np.where(below_floor, 0.0, residue)
        wanted_mask = wanted_mask & ~below_floor
    residue_peak_db = float(np.max(residue)) if residue.size else 0.0
    slots_free = vocabulary.max_filters - len(reduced)
    if residue_peak_db < _MIN_FILTER_GAIN_DB or slots_free <= 0:
        return tuple(reduced)

    # The boost designer's band is the LIFT band, so a centre cannot land where this driver has handed off.
    band_idx = np.flatnonzero(wanted_mask)
    if band_idx[0] == band_idx[-1]:
        # One bin has no width for ``design_peq`` to fit a bell in.
        return tuple(reduced)
    f_low = float(grid_hz[band_idx[0]])
    f_high = float(grid_hz[band_idx[-1]])
    asked_db = vocabulary.max_gain_db if vocabulary.max_boost_db is None else vocabulary.max_boost_db
    # ``max_boost_db`` bounds the COMBINED boost: the designer solves the residue scaled into it, its stop rule
    # scaled alike. A per-filter clamp alone left residue at a clamped bell's centre, and the greedy designer
    # stacked a second bell on it.
    scale = min(1.0, asked_db / residue_peak_db)
    peqs = design_peq(
        np.zeros_like(grid_hz), residue * scale, grid_hz,
        f_low=f_low, f_high=f_high,
        max_filters=slots_free,
        max_cut_db=0.0,
        max_boost_db=min(residue_peak_db * scale, vocabulary.per_filter_boost_cap_db),
        cuts_only=False,
        flatness_target_db=vocabulary.stop_at_db * scale,
        q_min=vocabulary.q_range[0],
        q_max=vocabulary.q_range[1],
        min_filter_gain_db=_MIN_FILTER_GAIN_DB,
    )
    boosts = _peaking(p for p in peqs if p.gain > 0.0)
    if not boosts:
        return tuple(reduced)
    # Overlapping skirts can still compose past the limit: the bells shrink together, before any bound below
    # drops one, so a bound stays drop-only.
    for _ in range(3):
        peak_db = branch_chain_peak_db([f.to_dict() for f in (*reduced, *boosts)])
        if peak_db <= asked_db + PEAK_EPS_DB:
            break
        boosts = [replace(f, gain=f.gain * asked_db / peak_db) for f in boosts]

    # A greedy bell fit can overshoot the envelope's per-bin allowance between centres.
    realized_db = response_db(boosts, grid_hz)
    allowance = np.maximum(envelope.allowed_depth_db, 0.0)
    if np.any(realized_db[band_mask] > allowance[band_mask] + _MIN_FILTER_GAIN_DB):
        return tuple(reduced)

    # #1968: no significant gain past this branch's passband edge. The WHOLE grid, because a bell's skirts reach past
    # its own radiating edge.
    if gain_permitted is not None and np.any(
        realized_db[~gain_permitted] > SIGNIFICANT_GAIN_DB
    ):
        return tuple(reduced)

    # The per-filter bounds come AFTER both whole-cascade gates, so a refused cascade cannot return as an accepted
    # subset.
    cap_db = vocabulary.per_filter_boost_cap_db
    if held is not None and cap_db < asked_db:
        for boost in boosts:
            wanted_db = min(float(np.interp(boost.freq, grid_hz, residue)), asked_db)
            if boost.gain >= cap_db - 0.01 and wanted_db > cap_db:
                held.append(Held(boost, HELD_BY_HEADROOM, boost.gain, wanted_db, cap_db))
    if vocabulary.boost_checks:
        boosts = _boost_evidence_verdicts(
            boosts, grid_hz, target_curve_db - measured_db, band_mask, held,
        )

    # On the realized boosts, not as a mask on ``wanted``. A mask confines bell CENTRES and not their SKIRTS (3.66 dB
    # removed, +9.93 dB left inside), and it is NOT MONOTONE: the gates above are all-or-nothing and design_peq is
    # greedy, so REMOVING demand can unlock a refused cascade (measured: from no boost to +24.06 dB, with +12.85 dB MORE
    # gain inside the excluded band). Dropping a boost never raises the gain at any bin.
    if vocabulary.boost_checks:
        boosts = _boost_exclusion_verdicts(
            boosts, grid_hz, vocabulary.boost_excluded_bands_hz, held,
        )
    while boosts and (composed_db := branch_headroom_db(
        [f.to_dict() for f in (*reduced, *boosts)],
    )) > vocabulary.composed_boost_cap_db:
        dropped = boosts.pop()
        if held is not None:
            held.append(Held(dropped, HELD_BY_HEADROOM, None, composed_db, vocabulary.composed_boost_cap_db))
    return (*reduced, *boosts)


def _limit_giveback(
    filters: Sequence[LinearizationFilter], grid_hz: np.ndarray,
    measured_db: np.ndarray, level_mask: np.ndarray, cap_db: float,
) -> tuple[list[LinearizationFilter], float]:
    before = _power_band_average_db(measured_db, level_mask)

    def scaled(scale: float) -> list[LinearizationFilter]:
        return [replace(f, gain=f.gain * scale) for f in filters] if scale else []

    def spend(scale: float) -> float:
        return before - _power_band_average_db(measured_db + response_db(scaled(scale), grid_hz), level_mask)

    if not filters or spend(1.0) <= cap_db:
        return list(filters), 1.0
    lo, hi = 0.0, 1.0
    for _ in range(_CUT_REDUCTION_BISECTION_STEPS):
        mid = (lo + hi) / 2.0
        if spend(mid) <= cap_db:
            lo = mid
        else:
            hi = mid
    return [f for f in scaled(lo) if abs(f.gain) >= _MIN_FILTER_GAIN_DB], lo


def fit_driver_linearization(
    primary: DriverResponse,
    envelope: EnvelopeCurve,
    *,
    vocabulary: FitVocabulary = CUT_ONLY_VOCABULARY,
    radiating_band_hz: tuple[float, float] | None = None,
    target: BranchTarget | None = None,
) -> LinearizationFit:
    """Fit one driver's linearization from its measured response and correction envelope.

    ``radiating_band_hz`` bounds LIFT at the band itself (#1809) and the whole SOLVE at that band plus half an octave
    (#2523); ``None`` is unbounded (a one-way box). ``target`` is the target level's SHAPE (#1817); ``None`` is flat. A
    driver is flattened to its OWN passband: where that passband sits against the others is a trim decided elsewhere.
    """
    grid_hz = envelope.freqs_hz
    measured_db = np.interp(grid_hz, primary.freqs_hz, primary.magnitude_db)
    smoothed_db = ladder_smooth(grid_hz, measured_db)

    envelope_mask = envelope.allowed_depth_db > ENVELOPE_NONZERO_EPS_DB
    if not envelope_mask.any():
        return replace(_empty_fit(envelope), vocabulary=vocabulary)

    level_mask = _core_or_fallback_mask(envelope, envelope_mask)
    target_level_db, plateau_level_db = _target_and_plateau_db(smoothed_db, level_mask)

    # Not `assert`, which `python -O` strips: this output reaches the speaker.
    if target is not None and target.shape_db.shape != grid_hz.shape:
        raise ValueError(
            "BranchTarget was built on a different grid than the envelope: "
            f"target has {target.shape_db.shape[0]} bins, envelope grid has "
            f"{grid_hz.shape[0]}. Build it with `envelope.freqs_hz`."
        )
    centred_target = target.centred_on(level_mask) if target is not None else None
    target_curve_db = (
        np.full_like(grid_hz, target_level_db)
        if centred_target is None
        else centred_target.target_curve_db(target_level_db)
    )

    # A left run stays in the search band, so a peak in it at the band's edge still gets its virtual cut.
    searchable = envelope_mask if (leave := _leave(envelope)) is None else envelope_mask | leave
    fit_lo_idx, fit_hi_idx = _adaptive_band_trim(
        grid_hz, smoothed_db, searchable, target_level_db,
    )
    band_mask = np.zeros_like(envelope_mask)
    band_mask[fit_lo_idx:fit_hi_idx + 1] = True
    band_mask &= searchable

    # Past its ideal crossover a real branch flattens into breakup, leakage and noise floor, and every dB of that gap
    # is a demand on the solve (a branch that radiates to 1282.3 Hz spent all 8 slots between 9.7 and 11.8 kHz, #2523).
    # This narrows what the solver is FED, not ``level_mask`` and not the disclosed octave summary.
    band_mask = _solve_band_mask(grid_hz, band_mask, radiating_band_hz)
    if vocabulary.band_hz is not None:
        band_mask &= (grid_hz >= vocabulary.band_hz[0]) & (grid_hz <= vocabulary.band_hz[1])
        if not band_mask.any():
            return replace(_empty_fit(envelope), vocabulary=vocabulary)
    # The edges come from the mask the stages run on.
    solve_idx = np.flatnonzero(band_mask)
    fit_lo_idx, fit_hi_idx = int(solve_idx[0]), int(solve_idx[-1])

    # Boosts only: a CUT outside the radiating band spends no headroom, where a BOOST there is attenuated by the
    # crossover it fights and still costs its full headroom.
    lift_mask = band_mask
    if radiating_band_hz is not None:
        radiating_lo_hz, radiating_hi_hz = radiating_band_hz
        lift_mask = band_mask & (
            (grid_hz >= radiating_lo_hz) & (grid_hz <= radiating_hi_hz)
        )
    fit_lo_hz = float(grid_hz[fit_lo_idx])
    fit_hi_hz = float(grid_hz[fit_hi_idx])

    filters: list[LinearizationFilter] = []
    working_db = smoothed_db.copy()
    remaining_filters = vocabulary.max_filters

    if fit_hi_idx > fit_lo_idx:
        shelf = _shelf_stage(
            grid_hz, smoothed_db, band_mask, fit_lo_hz, fit_hi_hz,
            target_level_db, plateau_level_db,
            shape_db=None if centred_target is None else centred_target.shape_db,
            vocabulary=vocabulary,
        )
        if shelf is not None:
            working_db = working_db + response_db((shelf,), grid_hz)
            filters.append(shelf)
            remaining_filters -= 1

    held: list[Held] = []
    left: list[PEQ] = []
    if remaining_filters > 0 and fit_hi_idx > fit_lo_idx:
        peqs = _design_cuts(
            working_db, target_curve_db, grid_hz, envelope, vocabulary, left,
            band_hz=(fit_lo_hz, fit_hi_hz), max_filters=remaining_filters, stop_at_db=vocabulary.stop_at_db,
        )
        if peqs:
            working_db = working_db + predicted_response(peqs, grid_hz)
            filters.extend(_peaking(peqs))

    hf = _hf_continuation_stage(
        grid_hz, working_db, target_curve_db, target_level_db, plateau_level_db,
        envelope, primary, fit_lo_hz, fit_hi_hz, filters, vocabulary,
    )
    if hf.filters:
        # The emitter wants the shelf before the peaks.
        filters = [hf.filters[0], *filters, *hf.filters[1:]]
        working_db = working_db + response_db(hf.filters, grid_hz)

    filters, scale = _limit_giveback(filters, grid_hz, smoothed_db, level_mask, vocabulary.max_giveback_db)
    if scale < 1.0:
        hf = replace(hf, spend_db=hf.spend_db * scale)
        working_db = smoothed_db + response_db(filters, grid_hz)

    filters = list(_lift_stage(
        grid_hz, working_db, target_curve_db - hf.spend_db, envelope,
        band_mask, filters, vocabulary,
        # The MEASUREMENT, not the working curve: see :func:`_boost_evidence_verdicts`.
        measured_db=smoothed_db,
        lift_mask=lift_mask,
        contribution=None if centred_target is None else centred_target.contribution,
        gain_permitted=(
            None if centred_target is None else centred_target.gain_permitted
        ),
        held=held,
    ))

    # ``_lift_stage`` appends boosts, so a trailing taper stops being last when one survives. A fit carries at most one
    # Highshelf, so any past index 0 is that taper.
    taper_at = next(
        (i for i, f in enumerate(filters) if i and f.biquad_type == "Highshelf"),
        None,
    )
    if taper_at is not None and taper_at != len(filters) - 1:
        filters.append(filters.pop(taper_at))
    if vocabulary.judge is not None:
        filters = list(vocabulary.judge(tuple(filters)))

    # Every reported number below is graded against the cascade that will emit. ``working_db`` is not carried forward:
    # it folds in the peaking stage's Lorentzian and does not hold what the lift stage changed. ``hf.spend_db`` was
    # sized against that Lorentzian curve (#2013).
    working_db = smoothed_db + response_db(filters, grid_hz)

    correction_giveback_db = 0.0
    if filters:
        correction_giveback_db = (
            _power_band_average_db(smoothed_db, level_mask)
            - _power_band_average_db(working_db, level_mask)
        )

    # The CD-horn stage cut the lower band by its spend, so the claims grade against the target minus that spend.
    frame_target_db = target_curve_db - hf.spend_db
    residual = (working_db - frame_target_db)[band_mask]
    residual_rms_db = float(np.sqrt(np.mean(residual ** 2))) if residual.size else 0.0
    residual_max_db = float(np.max(np.abs(residual))) if residual.size else 0.0
    uncorrected = (smoothed_db - target_curve_db)[band_mask]

    observe_octave_summary = _observe_octave_summary(
        grid_hz, working_db, frame_target_db,
    )

    disclosures = _envelope_disclosures(envelope)
    if hf.filters:
        disclosures["reason_summary"] = {
            center: (
                ReasonCode.BEYOND_MEASUREMENT_CONFIDENCE.value
                if float(center) > hf.ceiling_hz else code
            )
            for center, code in disclosures["reason_summary"].items()
        }

    return LinearizationFit(
        role=envelope.role,
        filters=tuple(filters),
        fit_band_hz=(fit_lo_hz, fit_hi_hz),
        target_level_db=target_level_db,
        residual_rms_db=residual_rms_db,
        residual_max_db=residual_max_db,
        **disclosures,
        mic_tier=envelope.mic_tier,
        driver_class=envelope.driver_class,
        n_repeats=envelope.n_repeats,
        observe_octave_summary=observe_octave_summary,
        correction_giveback_db=correction_giveback_db,
        vocabulary=vocabulary,
        uncorrected_residual_db=(float(np.sqrt(np.mean(uncorrected ** 2))), float(np.max(np.abs(uncorrected))))
        if uncorrected.size else (0.0, 0.0),
        held=(*(Held(one, ReasonCode.LIMITED_BY_SPATIAL_EXCLUSION.value) for one in _peaking((*left, *hf.left))), *held),
    )
