# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The Layer-1a driver-linearization fit engine (#1668).

Consumes ONE driver's ``DriverResponse`` plus its ``EnvelopeCurve`` and
produces a cut-PREFERRED PEQ/shelf fit that flattens the driver toward a
per-session target level, honoring the envelope's per-bin correction-depth
ceiling. Pure computation: no I/O, no CamillaDSP emission. The allowed
vocabulary is an INPUT, not a hardcode (:class:`FitVocabulary`) — nothing
about the speaker's topology reaches this core. Lift is bounded to the
driver's radiating side of its crossover (#1809); the SOLVE runs over that
band widened by
:data:`~jasper.active_speaker.branch_target.STOPBAND_GAIN_MARGIN_OCTAVES`
(#2523).

See docs/active-speaker-tuning-layers-design.md "Layer 1a concretely".
"""
from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Mapping, Sequence

import numpy as np

from jasper.audio_measurement.peq import design_peq, predicted_response
from jasper.dsp_control.camilla_config_contract import DEFAULT_SAMPLE_RATE
from jasper.platform.biquad import SHELF_Q

from .branch_chain import chain_response, branch_headroom_db
from .branch_target import (
    SIGNIFICANT_GAIN_DB,
    STOPBAND_GAIN_MARGIN_OCTAVES,
    BranchTarget,
    octave_scaled,
)
from .camilla_yaml import MAX_PROGRAM_HEADROOM_DB
from .linearization_budget import DEFAULT_FIT_BUDGET, normalise_fit_budget
from .linearization_envelope import (
    ENVELOPE_CEILING_SENTINEL_DB,
    EnvelopeCurve,
    ReasonCode,
    ladder_smooth,
)

if TYPE_CHECKING:
    from jasper.audio_measurement.program_analysis import DriverResponse

# --------------------------------------------------------------------------- #
# fitting policy constants
# --------------------------------------------------------------------------- #

# Per-filter cut ceiling, dB. Shared by the shelf stage and the peaking loop's
# per-bin cap array — design doc "cuts generous (-12 dB, Q<=8)".
PER_FILTER_CUT_CAP_DB: float = DEFAULT_FIT_BUDGET["max_gain_db"]

# Bound on TOTAL normalization spend across the whole fit — how far below the
# driver's own core-passband peak the fit may settle. 18 dB covers the
# measured JTS3 tweeter deficit (14.2-14.3 dB at the reference-tier
# confidence ceiling) with margin. A max-SPL LEDGER cost, disclosed via
# ``correction_giveback_db``. Can exceed
# PER_FILTER_CUT_CAP_DB (no single filter may) — a stage's spend is clamped
# to the REMAINING budget. ``target_level_db`` itself is left UNCLAMPED.
MAX_NORMALIZATION_SPEND_DB: float = DEFAULT_FIT_BUDGET["max_giveback_db"]

# Slope (dB/octave over log2(f)) above which the fit band is a genuine
# tilted shelf rather than local ripple. Only a RISING slope fires the shelf
# stage; a falling one is left to the peaking loop (cut-only cannot correct
# a naturally falling response).
SHELF_SLOPE_THRESHOLD_DB_PER_OCT: float = 3.0

# Hard cap on filters per driver (shelf + peaking) — design doc "Fitting
# policy".
MAX_FILTERS_PER_DRIVER: int = DEFAULT_FIT_BUDGET["max_filters"]

# A bin below this allowed-depth is "the envelope permits nothing here"
# (float noise or a taper's asymptotic tail).
ENVELOPE_NONZERO_EPS_DB: float = 0.05
#: Why the lift stage held a boost back: the program's headroom capped it, the measurement at its centre
#: contradicts it (#2599), or it aimed at a moving feature (#1967).
HELD_BY_HEADROOM = "boost_held_by_headroom"
HELD_BY_MEASUREMENT = "boost_against_measurement"
HELD_BY_EXCLUSION = "boost_aimed_at_excluded_band"

# Below this magnitude a filter is cosmetic — mirrors design_peq's own
# default ``min_filter_gain_db``, kept LOCAL since it also gates the shelf
# stage's worth-adding check.
_MIN_FILTER_GAIN_DB: float = 0.5

_PEAKING_Q_MAX: float = 8.0

# Narrowest a BOOST bell may be. Passed EXPLICITLY at the lift stage's
# ``design_peq`` call — load-bearing for the #1967 drop-radius safety
# property (Q 1.0 -> +/-0.68 octaves, Q 0.5 -> +/-1.25, Q 0.3 -> +/-1.85).
_PEAKING_Q_MIN: float = 1.0
_PEAKING_FLATNESS_TARGET_DB: float = 1.0

# Octave-band centers for the candidate artifact's compact reason summary.
_OCTAVE_BAND_CENTERS_HZ: tuple[float, ...] = (
    250.0, 500.0, 1000.0, 2000.0, 4000.0, 8000.0, 12000.0, 16000.0, 20000.0,
)

# --------------------------------------------------------------------------- #
# CD-horn compensation stage constants (#1668)
# --------------------------------------------------------------------------- #

# Low bound of the CD-horn continuation stage's compensation/agreement band —
# the deficit is expressed relative to the driver's trusted 4-8 kHz band.
HF_COMPENSATION_BAND_LO_HZ: float = 4_000.0

# Repeat-agreement gate (objective suppression). Per-bin spread (max-min
# across repeat sweeps, ladder-smoothed) over the compensation band must
# stay under these limits or the stage is suppressed. Two tiers because
# measurement noise grows with frequency; sourced from the owner's
# per-serial UMIK-2 uncertainty research (stock-cal ~+/-1.5 dB @12 kHz /
# +/-2.3 dB @16 kHz).
HF_AGREEMENT_LIMIT_LOW_DB: float = 1.0
HF_AGREEMENT_LIMIT_HIGH_DB: float = 2.0

# Frequency (Hz) splitting the two agreement tiers above.
_HF_AGREEMENT_TIER_SPLIT_HZ: float = 10_000.0

# Minimum sweep occurrences (primary + repeats) the agreement gate needs —
# the N>=3 "paired gate" (sigma-seeding report finding 5). LOCKSTEP with
# ``crossover_v2.intervention.LINEARIZATION_MIN_PAIRED_OCCURRENCES``; local
# because that module imports this one.
_HF_MIN_OCCURRENCES: int = 3

# Max magnitude error (dB) tolerated between the realized cut-domain cascade
# and the desired cut_target over [onset, ceiling]; above it the stage is
# suppressed. 2.0 rather than 1.5: the tighter bar
# also caught ordinary curve raggedness on real curves. Not higher: the worst
# mis-shape reached in review probing measured 2.23 dB and must still be caught.
HF_REALIZATION_TOLERANCE_DB: float = 2.0

# Ceiling on CD-horn spend imposed by the SINGLE-Lowshelf realization, dB —
# independent of, and binding below, MAX_NORMALIZATION_SPEND_DB. Measured:
# the realization passes the quality gate at spend 11.27 and fails from
# ~11.9 upward. Caps how much lift ONE shelf can
# deliver; more needs a different realization (stacked shelves, boost).
HF_SINGLE_SHELF_SPEND_CAP_DB: float = 11.0

# Flatness target for the CD-horn stage's own residual peaking fit —
# TIGHTER than the flattening loop's, since it tracks a SHAPED target. With
# the loose 1.0, design_peq stopped early on a real case (2 of 7 slots,
# 2.18 dB residual, suppressed); at 0.5 the same case lands at 1.27 dB.
_HF_RESIDUAL_FLATNESS_TARGET_DB: float = 0.5

# Max cut (dB) of the "taper" continuation policy's trailing Highshelf.
# Above the confidence ceiling nothing is measurable, so the stage walks the
# relative lift back DOWN by min(spend/2, this).
HF_TAPER_MAX_DB: float = 6.0

# Where the taper's corner sits above the confidence ceiling when there is
# room: far enough that the transition stays unmeasured, close enough to
# still bite inside the band.
_HF_TAPER_CORNER_RATIO: float = 1.25

# The taper's corner must stay strictly below Nyquist or CamillaDSP refuses
# the whole config at load. Derived from the runtime contract's own sample
# rate so a rate change cannot drift this from
# ``camilla_yaml.filters._validated_biquad_entry``.
_HF_TAPER_NYQUIST_HZ: float = DEFAULT_SAMPLE_RATE / 2.0

# Continuation policy above the confidence ceiling, keyed by DECLARED driver
# class — its only remaining authority over the CD-horn stage. "hold":
# nothing extra above the ceiling. "taper": append a trailing Highshelf CUT
# for a rising-breakup metal dome or an unknown driver. Keys MUST cover
# DRIVER_CLASSES exactly (pinned by a test).
HF_CONTINUATION_POLICY: Mapping[str, str] = {
    "compression_horn": "hold",
    "soft_dome": "hold",
    "beryllium_diamond_dome": "hold",
    "ribbon_amt": "hold",
    "metal_dome": "taper",
    "unknown": "taper",
}


# --------------------------------------------------------------------------- #
# the allowed vocabulary + the shared level frame
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class FitVocabulary:
    """What moves this fit is allowed to make.

    Deliberately small: every field is a move the fit can MAKE, not a fact
    about the speaker. Way count, driver roles, pad authority and alignment
    are the composer's business.
    """

    allow_boost: bool = False
    #: One biquad's boost ceiling, dB.
    per_filter_boost_cap_db: float = MAX_PROGRAM_HEADROOM_DB
    #: Bands no LIFT filter may be AIMED at (#1967) — enforced per filter on
    #: the emitted response, never as a whole-cascade veto. Cuts untouched.
    #: Empty means "nothing contradicted", not "no evidence available".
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
    #: Told of each boost the lift stage holds below what it wanted: (filter, dB kept or None, code, value, limit).
    held: Callable[[LinearizationFilter, float | None, str, float, float], None] | None = field(
        default=None, compare=False)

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


#: The default posture: cuts only. Every caller that does not pass a
#: vocabulary gets the fit it got before this capability existed.
CUT_ONLY_VOCABULARY = FitVocabulary()


@dataclass(frozen=True)
class LinearizationFilter:
    """One filter in a :class:`LinearizationFit` — a plain, JSON-safe record
    (not :class:`jasper.audio_measurement.peq.PEQ`, which has no
    ``biquad_type``).
    """

    biquad_type: str  # "Peaking" | "Highshelf" | "Lowshelf"
    freq: float
    q: float
    # dB.
    gain: float

    def to_dict(self) -> dict[str, float | str]:
        return {
            "biquad_type": self.biquad_type,
            "freq": self.freq,
            "q": self.q,
            "gain": self.gain,
        }


#: The persisted key naming WHICH MICROPHONE measured the round this entry
#: came from. A named constant because a second writer emits it too
#: (``driver_prescription_to_candidate_fields``) and a spelling drift would
#: silently drop the tier its readers grade against rather than fail (#2649).
MIC_TIER_FIELD = "mic_tier"


@dataclass(frozen=True)
class LinearizationFit:
    """One driver's fitted linearization — the Layer-1a artifact.

    ``fit_band_hz == (0.0, 0.0)`` signals no fit was attempted (the envelope
    allowed correction nowhere); ``filters`` is empty. The residuals claim
    accuracy strictly inside the fit band; ``observe_octave_summary`` is
    per-octave achieved-vs-target to the grid's own top. All REPORT-ONLY.
    Measured on the REALIZED cascade (:func:`complex_correction_response`, the exact
    RBJ biquads CamillaDSP emits), never the internal Lorentzian.

    FIT DIAGNOSTICS, per-driver — not the flat-linearization spec claim,
    which is graded on the spatially-combined cloud by
    :func:`jasper.active_speaker.flat_spec.evaluate_flat_spec`. The two
    answer different questions on different curves and may disagree.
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
    # LEVEL this driver's correction removed from its own reference (core)
    # band, POSITIVE dB — MEASURED before-vs-after power-domain average over
    # ``_core_or_fallback_mask``. The SSOT for the AUDIBLE-BAND give-back;
    # does NOT place the trim (``resolve_trims_after_fit`` anchors on
    # ``branch_level_bands_hz`` instead — using this one shipped the jts3
    # horn tweeter 3.67 dB hot). 0.0 when no filters emitted.
    correction_giveback_db: float = 0.0
    vocabulary: FitVocabulary = CUT_ONLY_VOCABULARY
    position_spread_db: Mapping[str, float | None] | None = None
    class_prior_hz: Mapping[str, float] = field(default_factory=dict)
    #: The measured curve's RMS and largest residual against the fit's target over the fit band, before any filter, dB.
    uncorrected_residual_db: tuple[float, float] = (0.0, 0.0)
    #: Where the cut search left the curve alone: each excluded band widened to its whole feature, Hz.
    left_alone_hz: tuple[tuple[float, float], ...] = ()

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
    """The COMPLEX (minimum-phase) response the emitted filters apply across
    ``freqs_hz``.

    A branch correction is SUMMED through the (phase-dominated) crossover, so
    a zero-phase magnitude model mispredicts it and can land FURTHER off than
    omitting the filters entirely (measured on JTS3, #1667: 2.0 dB
    mistracking vs. 1.7 dB uncorrected, vs. ~0.5 dB for this complex model).
    Every entry is the exact RBJ biquad CamillaDSP realizes, IMPORTED from
    :func:`jasper.platform.biquad.filter_response_complex` rather than
    re-derived. Apply in the LINEAR domain: ``W_lin = W *
    complex_correction_response(...)``.
    """
    return chain_response([f.to_dict() for f in filters], freqs_hz)


def linearization_filters_by_role(
    linearization_mapping: Mapping[str, Any],
) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {}
    for role, fit in (linearization_mapping or {}).items():
        if not isinstance(fit, Mapping):
            continue
        filters = fit.get("filters")
        if not isinstance(filters, Sequence) or isinstance(filters, (str, bytes)):
            continue
        out[str(role)] = [
            dict(entry) for entry in filters if isinstance(entry, Mapping)
        ]
    return out


def _power_band_average_db(magnitude_db: np.ndarray, mask: np.ndarray) -> float:
    """Power-domain band average of ``magnitude_db`` over ``mask``:
    ``10*log10(mean(10**(dB/10)))``. Returns 0.0 on an empty mask. Same
    power-domain mean the trim solver uses, so
    :attr:`LinearizationFit.correction_giveback_db` stays comparable to it.
    """
    if not mask.any():
        return 0.0
    power = np.power(10.0, magnitude_db[mask] / 10.0)
    return 10.0 * math.log10(max(float(np.mean(power)), 1e-12))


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
    """Per-octave achieved-vs-target magnitude to the grid's own top,
    independent of the fit band.
    Mirrors :func:`_envelope_disclosures`'s octave-center sampling so
    the two dicts key identically. ``target_curve_db`` per-bin since R10a —
    a flat target over the whole grid would report a two-way branch's
    stopband attenuation as a deficit of tens of dB.
    """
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
    """``(target_level_db, plateau_level_db)`` — the design doc's target-level
    rule (median, NOT the band minimum) plus the normalization-budget plateau
    (the SAME region's own maximum).
    """
    band = smoothed_db[level_mask]
    return float(np.median(band)), float(np.max(band))


def _adaptive_band_trim(
    grid_hz: np.ndarray,
    smoothed_db: np.ndarray,
    envelope_mask: np.ndarray,
    target_level_db: float,
) -> tuple[int, int]:
    """Adaptive fit-band trim. Returns inclusive ``(lo_idx, hi_idx)`` grid
    indices. The seed is CURVE-SHAPE-DRIVEN, not trust-driven — the extremes
    of ``envelope_mask`` bins within one cut budget of ``target_level_db``
    — deliberately not the mic-trust "core" region, since a
    driver's acoustic rolloff has nothing to do with mic trust. From that
    seed it extends outward, stopping the first time the smoothed curve
    drops below the floor or the mask ends.
    """
    idxs = np.flatnonzero(envelope_mask)
    floor_db = target_level_db - PER_FILTER_CUT_CAP_DB
    within_budget = envelope_mask & (smoothed_db >= floor_db)
    seed_idxs = np.flatnonzero(within_budget)
    if seed_idxs.size:
        seed_lo, seed_hi = int(seed_idxs[0]), int(seed_idxs[-1])
    else:
        # Degenerate: nothing within budget. Seed from the closest bin so
        # both loops collapse to a 1-bin band rather than crashing.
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


def _left_alone(envelope: EnvelopeCurve, error_db: np.ndarray) -> np.ndarray:
    """The excluded bins (a moving feature, ADR-0430, or a band the brief leaves), each run widened on both sides
    while ``error_db`` stays above zero: a core edge on a peak takes the peak's whole shoulder, down to the first
    bin a cut search sees as no error."""
    excluded = envelope.terms.get(ReasonCode.LIMITED_BY_SPATIAL_EXCLUSION)
    if excluded is None:
        return np.zeros_like(error_db, dtype=bool)
    core = excluded <= 0.0
    mask = core.copy()
    for edge in np.flatnonzero(np.diff(core.astype(np.int8))):
        index, step = (edge, -1) if core[edge + 1] else (edge + 1, 1)
        if error_db[index - step] <= 0.0:  # the core's own edge bin
            continue
        while 0 <= index < mask.size and error_db[index] > 0.0:
            mask[index] = True
            index += step
    return mask


def _searched(left_alone: np.ndarray, measured_db: np.ndarray, target_db: np.ndarray) -> np.ndarray:
    """``target_db`` where a cut may go; ``measured_db`` where the fit leaves the curve alone, so the error there
    counts as zero and a peak no filter may cut never ends the search."""
    return np.where(left_alone, measured_db, target_db)


def _runs_hz(grid_hz: np.ndarray, mask: np.ndarray) -> tuple[tuple[float, float], ...]:
    edges = np.flatnonzero(np.diff(np.concatenate(([0], mask.astype(np.int8), [0]))))
    return tuple((float(grid_hz[lo]), float(grid_hz[hi - 1])) for lo, hi in zip(edges[::2], edges[1::2]))


def _solve_band_mask(
    grid_hz: np.ndarray,
    band_mask: np.ndarray,
    radiating_band_hz: tuple[float, float] | None,
) -> np.ndarray:
    """``band_mask`` narrowed to the bins this branch still materially
    reaches the summed response in (#2523) — the declared radiating band
    widened by
    :data:`~jasper.active_speaker.branch_target.STOPBAND_GAIN_MARGIN_OCTAVES`.
    This is the band the solve's OBJECTIVE runs over; bins outside it are
    EXCLUDED, not zero-targeted (a zeroed target is still a demand a greedy
    ``design_peq`` will chase). Widened because masking at the -3 dB edge
    refuses cuts twice measured as genuine work; the margin is the same
    half octave ``BranchTarget.gain_band_hz`` widens by. ``None`` or an
    EMPTY intersection narrows nothing.
    """
    if radiating_band_hz is None:
        return band_mask
    lo_hz, hi_hz = radiating_band_hz
    narrowed = band_mask & (
        (grid_hz >= octave_scaled(lo_hz, -STOPBAND_GAIN_MARGIN_OCTAVES))
        & (grid_hz <= octave_scaled(hi_hz, STOPBAND_GAIN_MARGIN_OCTAVES))
    )
    return narrowed if narrowed.any() else band_mask


# A falling top octave is compensated by ``_hf_continuation_stage`` below;
# ``_shelf_stage`` stays the RISING-slope Highshelf, mutually exclusive.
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
    """Fit ONE cut-only Highshelf if the fit band's smoothed slope rises
    faster than :data:`SHELF_SLOPE_THRESHOLD_DB_PER_OCT`. ``None`` when no
    shelf is warranted. ``shape_db`` (#1817) is the branch's
    re-centred crossover shape; the regression runs on ``smoothed_db -
    shape_db`` so the gate is armed by the branch's OWN slope, not the
    crossover's (a flat tweeter behind a 2 kHz LR4 reads +5.6957 dB/oct raw
    against a shape-removed 0.0000). ``None`` regresses the raw curve.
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

    # Normalization-budget clamp: budget left after the plateau-vs-target gap.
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
    """Result of :func:`_hf_continuation_stage`.

    ``filters`` is empty on every non-firing path. When the stage FIRES it
    is ``(lowshelf, *peaking_cuts, taper?)`` in the emitter's shelf-first /
    taper-last order.
    """

    filters: tuple[LinearizationFilter, ...]
    spend_db: float
    ceiling_hz: float


# The empty/zeroed "did not fire" result.
_HF_INERT = _HfContinuation(filters=(), spend_db=0.0, ceiling_hz=0.0)


def _hf_confidence_ceiling_and_knee_hz(
    grid_hz: np.ndarray, mic_trust_term: np.ndarray,
) -> tuple[float, float]:
    """``(ceiling_hz, knee_hz)`` from the mic-trust term's own taper.
    ``ceiling_hz`` is the first bin where mic-trust reaches ~0 (or
    ``grid_hz[-1]`` if it never does). ``knee_hz`` is the first bin BELOW
    the ceiling sentinel — the same test :func:`_core_or_fallback_mask`
    uses, so "still fully trusted" means one thing across this module.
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
    """The repeat-agreement gate: whether the repeats agree well enough
    over the compensation band. Spread is the
    per-bin ``max - min`` across ALL sweep occurrences (primary + repeats,
    matching ``compute_sigma_curve``) — the primary must be included, or an
    outlier the repeats don't reproduce sizes a several-dB-too-hot lift.
    Fewer than :data:`_HF_MIN_OCCURRENCES` occurrences suppresses.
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
    left_alone: np.ndarray,
) -> _HfContinuation:
    """The CD-horn compensation stage (#1668): measured-inverse top-octave
    lift, realized cut-only via give-back. Runs AFTER the peaking loop.
    Sizes a lift from the MEASURED deficit (class-blind), realizes it in
    the CUT domain — cut below the compensation region by ``spend`` so the
    flow's trim re-solve levels the branches back and the top octave lands
    ``spend`` dB higher RELATIVELY — and, only above the confidence
    ceiling, applies a declared-class continuation policy. Objective gates
    suppress it rather than ship a guess. Every emitted filter is a cut.
    """
    mic_trust = envelope.terms[ReasonCode.LIMITED_BY_MIC_TIER]
    ceiling_hz, knee_hz = _hf_confidence_ceiling_and_knee_hz(grid_hz, mic_trust)

    # Applicability: a woofer/mid topping out below the mic knee has no
    # top-octave deficit; a rising-slope Highshelf already emitted means
    # mutual exclusivity. Both inert, no reason.
    if fit_hi_hz < knee_hz:
        return _HF_INERT
    if any(f.biquad_type == "Highshelf" for f in filters):
        return _HF_INERT
    # Applies but the flattening loop spent every slot.
    if len(filters) >= vocabulary.max_filters:
        return _HF_INERT
    if not _hf_repeat_spread_ok(grid_hz, primary, ceiling_hz):
        return _HF_INERT

    ceiling_idx = int(np.argmin(np.abs(grid_hz - ceiling_hz)))

    # Desired compensation C(f), against the target CURVE (#1817).
    deficit_db = target_curve_db - working_db
    measured_deficit_at_ceiling_db = float(max(0.0, deficit_db[ceiling_idx]))

    # Onset: first bin above the trusted band's geometric midpoint where the
    # smoothed deficit rises through _MIN_FILTER_GAIN_DB and stays positive
    # to the ceiling — a contiguous falling region, not a lone blip.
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
    # Three independent ceilings: measured deficit, remaining ledger
    # budget, and what a SINGLE Lowshelf can realize (binding today).
    spend = min(
        measured_deficit_at_ceiling_db,
        remaining_budget_db,
        HF_SINGLE_SHELF_SPEND_CAP_DB,
    )
    if spend < _MIN_FILTER_GAIN_DB:
        return _HF_INERT

    # C(f): 0 below onset, rescaled to hit exactly ``spend`` at the
    # ceiling, held at ``spend`` above it (correction never RISES past
    # confidence).
    scale = spend / measured_deficit_at_ceiling_db
    compensation_db = np.zeros_like(grid_hz)
    band = (np.arange(len(grid_hz)) >= onset_idx) & (np.arange(len(grid_hz)) <= ceiling_idx)
    compensation_db[band] = np.clip(
        np.maximum(0.0, deficit_db[band]) * scale, 0.0, spend
    )
    compensation_db[np.arange(len(grid_hz)) > ceiling_idx] = spend
    # Cut-domain transform: cut_target <= 0 everywhere.
    cut_target_db = compensation_db - spend

    shelf_gain_db = -min(spend, vocabulary.max_gain_db)
    lowshelf = LinearizationFilter(
        biquad_type="Lowshelf", freq=onset_hz, q=SHELF_Q, gain=shelf_gain_db,
    )
    lowshelf_db = 20.0 * np.log10(
        np.maximum(np.abs(complex_correction_response((lowshelf,), grid_hz)), 1e-12)
    )

    # Reserve slots: 1 for the lowshelf, 1 for a taper if the policy wants one.
    policy = HF_CONTINUATION_POLICY[envelope.driver_class]
    slots_free = vocabulary.max_filters - len(filters)
    peaking_slots = slots_free - 1
    if policy == "taper" and peaking_slots >= 1:
        peaking_slots -= 1
    peaking_slots = max(0, peaking_slots)

    # Fit the residual with peaking cuts in the TRUSTED band; the top
    # octave gets NO peaking filter — its lift arrives via the give-back.
    per_bin_cap_db = -np.minimum(vocabulary.max_gain_db, envelope.allowed_depth_db)
    hf_peaks: list[LinearizationFilter] = []
    if peaking_slots > 0:
        peqs = design_peq(
            lowshelf_db, _searched(left_alone, lowshelf_db, cut_target_db), grid_hz,
            f_low=fit_lo_hz, f_high=ceiling_hz,
            max_filters=peaking_slots,
            max_cut_db=per_bin_cap_db,
            max_boost_db=0.0,
            cuts_only=True,
            flatness_target_db=_HF_RESIDUAL_FLATNESS_TARGET_DB,
            q_min=vocabulary.q_range[0],
            q_max=vocabulary.q_range[1],
            min_filter_gain_db=_MIN_FILTER_GAIN_DB,
        )
        hf_peaks = [
            LinearizationFilter(biquad_type="Peaking", freq=p.freq, q=p.q, gain=p.gain)
            for p in peqs
        ]

    # Fit-quality check: realized cut cascade must track cut_target across
    # [onset, ceiling] within HF_REALIZATION_TOLERANCE_DB, or suppress.
    realized = tuple([lowshelf, *hf_peaks])
    realized_db = 20.0 * np.log10(
        np.maximum(np.abs(complex_correction_response(realized, grid_hz)), 1e-12)
    )
    check_band = (grid_hz >= onset_hz) & (grid_hz <= ceiling_hz)
    if check_band.any():
        max_err = float(np.max(np.abs(realized_db - cut_target_db)[check_band]))
        if max_err > HF_REALIZATION_TOLERANCE_DB:
            return _HF_INERT

    # Continuation policy above the ceiling (declared class's authority).
    emitted = [lowshelf, *hf_peaks]
    if (
        policy == "taper"
        and len(filters) + len(emitted) < vocabulary.max_filters
        and ceiling_hz < _HF_TAPER_NYQUIST_HZ
    ):
        # One trailing Highshelf CUT above the ceiling, appended LAST
        # (taper-last contract). Corner clamped, never skipped, between
        # ABOVE ceiling_hz and strictly BELOW Nyquist (where
        # ``_validated_biquad_entry`` would refuse the config).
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
        filters=tuple(emitted), spend_db=spend, ceiling_hz=ceiling_hz,
    )


# --------------------------------------------------------------------------- #
# the lift stage: reduce our own cuts, then boost
# --------------------------------------------------------------------------- #

# Bisection iterations to find how far one existing cut can be shrunk
# without overshooting the desired lift. 24 halvings take a 12 dB range
# well under a micro-dB.
_CUT_REDUCTION_BISECTION_STEPS: int = 24

# Materiality slack (dB) on the permitted-headroom test. NOT float noise: a
# far-field leakage bin with fractionally negative headroom vetoed an
# entire shrink at 1e-6 (measured: -0.0034 dB bin delivered 0.00 of a
# wanted 4.00 dB). Reuses :data:`ENVELOPE_NONZERO_EPS_DB`.
_CUT_REDUCTION_EPS_DB: float = ENVELOPE_NONZERO_EPS_DB


def reduce_cuts_for_lift(
    filters: Sequence[LinearizationFilter],
    wanted_db: np.ndarray,
    headroom_db: np.ndarray,
    grid_hz: np.ndarray,
) -> tuple[tuple[LinearizationFilter, ...], np.ndarray]:
    """Spend a desired lift by SHRINKING cuts we ourselves placed, before
    any boost is considered. Returns ``(filters, delivered_lift_db)``.
    Reducing a cut is free, uses no slot, and is exactly invertible —
    unlike two filters fighting each other. Two arrays, two jobs:
    ``wanted_db`` is how much lift would be USEFUL (``>= 0``); ``headroom_db``
    is how much is PERMITTED (may be negative or ``+inf``) — the SAFETY
    constraint stopping a cut placed to tame a peak from unwinding to fill
    an unrelated dip. Greedy, deepest cut first, by bisection; delivered
    lift uses the real RBJ evaluator, not a linear approximation.
    """
    grid = np.asarray(grid_hz, dtype=np.float64)
    wanted = np.maximum(np.asarray(wanted_db, dtype=np.float64), 0.0)
    permitted = np.asarray(headroom_db, dtype=np.float64)
    delivered_total = np.zeros_like(wanted)
    if not filters or not np.any(wanted > 0.0):
        return tuple(filters), delivered_total

    def _response_db(spec: LinearizationFilter) -> np.ndarray:
        return 20.0 * np.log10(
            np.maximum(np.abs(complex_correction_response((spec,), grid)), 1e-12)
        )

    order = sorted(range(len(filters)), key=lambda i: filters[i].gain)
    out = list(filters)
    for i in order:
        original = out[i]
        if original.gain >= -_MIN_FILTER_GAIN_DB:
            continue
        if not np.any(wanted > 0.0):
            break
        base_db = _response_db(original)
        budget = -float(original.gain)

        def _delivered(shrink_db: float, _base=base_db, _f=original) -> np.ndarray:
            trial = LinearizationFilter(
                biquad_type=_f.biquad_type, freq=_f.freq, q=_f.q,
                gain=_f.gain + shrink_db,
            )
            return _response_db(trial) - _base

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
        if new_gain >= -_MIN_FILTER_GAIN_DB:
            out[i] = LinearizationFilter(
                biquad_type=original.biquad_type, freq=original.freq,
                q=original.q, gain=0.0,
            )
        else:
            out[i] = LinearizationFilter(
                biquad_type=original.biquad_type, freq=original.freq,
                q=original.q, gain=new_gain,
            )
    kept = tuple(f for f in out if abs(f.gain) >= _MIN_FILTER_GAIN_DB)
    return kept, delivered_total


def _boost_evidence_verdicts(
    boosts: Sequence[LinearizationFilter],
    grid_hz: np.ndarray,
    measured_headroom_db: np.ndarray,
    claim_mask: np.ndarray,
    held: Callable[[LinearizationFilter, float | None, str, float, float], None] | None = None,
) -> list[LinearizationFilter]:
    """The ``boosts`` the MEASUREMENT supports; drops the ones it
    contradicts (#2599).
    ``measured_headroom_db`` is ``target − measured``: positive is a
    measured deficit, zero or negative an excess where adding level makes
    it worse. The criterion is the filter's own half-gain bandwidth (same
    intrinsic, scale-free test :func:`_boost_exclusion_verdicts` uses); a
    boost is dropped only when headroom is ``<= 0`` at EVERY bin of its
    action region. Graded against MEASURED, not ``working`` (the
    measurement plus every cut placed above) — a cut's skirts can drag
    ``working`` down and manufacture a deficit the measurement never had.
    """
    kept: list[LinearizationFilter] = []
    for boost in boosts:
        own_db = 20.0 * np.log10(np.maximum(
            np.abs(complex_correction_response((boost,), grid_hz)), 1e-12,
        ))
        action = (own_db >= boost.gain / 2.0) & claim_mask
        # No bin the fit makes a claim over: this bound abstains.
        if not np.any(action) or float(np.max(measured_headroom_db[action])) > 0.0:
            kept.append(boost)
        elif held is not None:
            held(boost, None, HELD_BY_MEASUREMENT, float(np.max(measured_headroom_db[action])), 0.0)
    return kept


def _boost_exclusion_verdicts(
    boosts: Sequence[LinearizationFilter],
    grid_hz: np.ndarray,
    excluded_bands_hz: Sequence[tuple[float, float]],
    held: Callable[[LinearizationFilter, float | None, str, float, float], None] | None = None,
) -> list[LinearizationFilter]:
    """The ``boosts`` not AIMED at an excluded band.

    Per filter, intrinsic, relative — read once against its OWN transfer
    function, no ordering, no "drop until it fits" (that would be an arbitrary
    ordering presented as a measurement). The criterion is the filter's own half-gain bandwidth (scale-free: a +1 dB
    bell centred in the band goes, an +11.67 dB bell 0.7 octaves away is
    spill and stays). Not an absolute dB threshold — one calibrated for the
    stopband guard refused 94.4% of randomized multi-dip fits when tried
    here. What the surviving skirts still put inside a band is accepted.
    """
    band_masks = [
        mask for mask in (
            (grid_hz >= lo_hz) & (grid_hz <= hi_hz) for lo_hz, hi_hz in excluded_bands_hz
        ) if np.any(mask)
    ]
    kept: list[LinearizationFilter] = []
    for boost in boosts:
        own_db = 20.0 * np.log10(np.maximum(
            np.abs(complex_correction_response((boost,), grid_hz)), 1e-12,
        ))
        inside_db = max((float(np.max(own_db[mask])) for mask in band_masks), default=0.0)
        if inside_db < boost.gain / 2.0:
            kept.append(boost)
        elif held is not None:
            held(boost, None, HELD_BY_EXCLUSION, inside_db, boost.gain / 2.0)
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
) -> tuple[LinearizationFilter, ...]:
    """Raise the bands a cut-only fit had to leave dark. Returns the WHOLE
    post-stage cascade (it may have shrunk existing cuts).

    Runs LAST, on whatever deficit survives the shelf, peaking and CD-horn
    stages. Two moves in order: :func:`reduce_cuts_for_lift` (free), then
    boost filters for the residue if the vocabulary allows. Null exclusion
    still binds via ``envelope.allowed_depth_db``. Inert under a cut-only
    vocabulary, not as a formality — chasing every below-target dip would
    silently change what existing callers get. ``contribution``
    (#1968) scales the WANTED deficit by the branch's own-output
    fraction, gain side only.

    Three bounds, applied in order: the stopband-gain guard (#1968,
    structural — a REALIZED-response check over the WHOLE grid, since a
    bell's skirts reach past its own radiating edge, refusing the whole
    cascade); the measured-target bound (#2599, per filter, against
    ``target_curve_db − measured_db`` — see
    :func:`_boost_evidence_verdicts`); the boost-evidence bound (#1967, per
    filter, dropping boosts overlapping a contradicted band — see
    :func:`_boost_exclusion_verdicts`). Adds no boost when no slots remain,
    ``design_peq`` cannot realize the residue, the realized lift overshoots
    the envelope's allowance or puts gain in the stopband, or every boost is
    refused.
    """
    if not vocabulary.allow_boost:
        return tuple(filters)

    # PERMITTED lift per bin: distance to target inside the fit band
    # (negative above it), unconstrained outside — read over the whole fit
    # band, not ``lift_mask``, since a skirt must not overshoot past handoff.
    headroom_db = np.where(band_mask, target_curve_db - working_db, np.inf)
    # WANTED lift: the positive part, bounded by the envelope's allowance.
    # ``lift_mask`` narrows this to the driver's own radiating band (#1809),
    # making the bound boost-only; defaults to the fit band.
    wanted_mask = band_mask if lift_mask is None else lift_mask
    deficit_db = np.clip(
        np.where(wanted_mask, target_curve_db - working_db, 0.0), 0.0, None,
    )
    if contribution is not None:
        # #1968's contribution weighting, gain side only.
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

    # Boost designer's band is the LIFT band, so a centre can never land
    # where this driver has handed off.
    band_idx = np.flatnonzero(wanted_mask)
    if band_idx[0] == band_idx[-1]:
        # One bin has no width for ``design_peq`` to fit a bell in.
        return tuple(reduced)
    f_low = float(grid_hz[band_idx[0]])
    f_high = float(grid_hz[band_idx[-1]])
    asked_db = vocabulary.max_gain_db if vocabulary.max_boost_db is None else vocabulary.max_boost_db
    peqs = design_peq(
        np.zeros_like(grid_hz), residue, grid_hz,
        f_low=f_low, f_high=f_high,
        max_filters=slots_free,
        max_cut_db=0.0,
        max_boost_db=min(residue_peak_db, vocabulary.per_filter_boost_cap_db, asked_db),
        cuts_only=False,
        flatness_target_db=vocabulary.stop_at_db,
        # Explicit: bounds the #1967 drop radius. See _PEAKING_Q_MIN.
        q_min=vocabulary.q_range[0],
        q_max=vocabulary.q_range[1],
        min_filter_gain_db=_MIN_FILTER_GAIN_DB,
    )
    boosts = [
        LinearizationFilter(biquad_type="Peaking", freq=p.freq, q=p.q, gain=p.gain)
        for p in peqs if p.gain > 0.0
    ]
    if not boosts:
        return tuple(reduced)

    # Realization gate: the cascade to be emitted must stay inside the
    # envelope's per-bin allowance (a greedy bell fit can overshoot between
    # centres).
    realized_db = 20.0 * np.log10(
        np.maximum(np.abs(complex_correction_response(tuple(boosts), grid_hz)), 1e-12)
    )
    allowance = np.maximum(envelope.allowed_depth_db, 0.0)
    if np.any(realized_db[band_mask] > allowance[band_mask] + _MIN_FILTER_GAIN_DB):
        return tuple(reduced)

    # #1968's hard rule: no significant gain past this branch's passband
    # edge, read over the WHOLE grid, not ``band_mask`` (see docstring).
    if gain_permitted is not None and np.any(
        realized_db[~gain_permitted] > SIGNIFICANT_GAIN_DB
    ):
        return tuple(reduced)

    # #2599's measured-target bound, per filter, placed AFTER both
    # whole-cascade gates above so a refused cascade cannot return as an
    # accepted subset.
    held = vocabulary.held
    cap_db = vocabulary.per_filter_boost_cap_db
    if held is not None and cap_db < asked_db:
        for boost in boosts:
            wanted_db = min(float(np.interp(boost.freq, grid_hz, residue)), asked_db)
            if boost.gain >= cap_db - 0.01 and wanted_db > cap_db:
                held(boost, boost.gain, HELD_BY_HEADROOM, wanted_db, cap_db)
    if vocabulary.boost_checks:
        boosts = _boost_evidence_verdicts(
            boosts, grid_hz, target_curve_db - measured_db, band_mask, held,
        )

    # #1967's boost-evidence bound, enforced the SAME way and for the same
    # reason: on the cascade that will actually be emitted, over the whole grid.
    #
    # **Why not a mask on the request.** Zeroing ``wanted`` inside these bands is
    # wrong twice, both measured on this stage. It confines bell CENTRES and not
    # their SKIRTS, so design_peq places filters at the band edges and the skirts
    # refill it (3.66 dB removed, +9.93 dB left inside). And it is NOT MONOTONE:
    # this stage's suppressions are all-or-nothing and design_peq is greedy over
    # the residue, so REMOVING demand can unlock a cascade that was refused
    # wholesale — one measured case went from no boost at all to a +24.06 dB
    # cascade carrying +12.85 dB MORE gain inside the excluded band.
    #
    # Reading the realized cascade has neither problem: the cascade designed here
    # is bit-identical with and without this bound, and dropping filters can
    # never raise the gain at any bin. Placed AFTER both gates above for the
    # same reason, and no re-spend or refit follows — bounded, deterministic,
    # nothing to oscillate.
    if vocabulary.boost_checks:
        boosts = _boost_exclusion_verdicts(
            boosts, grid_hz, vocabulary.boost_excluded_bands_hz, held,
        )
    while boosts and (composed_db := branch_headroom_db(
        [f.to_dict() for f in (*reduced, *boosts)],
    )) > vocabulary.composed_boost_cap_db:
        dropped = boosts.pop()
        if held is not None:
            held(dropped, None, HELD_BY_HEADROOM, composed_db, vocabulary.composed_boost_cap_db)
    return (*reduced, *boosts)


def _limit_giveback(
    filters: Sequence[LinearizationFilter], grid_hz: np.ndarray,
    measured_db: np.ndarray, level_mask: np.ndarray, cap_db: float,
) -> tuple[list[LinearizationFilter], float]:
    before = _power_band_average_db(measured_db, level_mask)

    def scaled(scale: float) -> list[LinearizationFilter]:
        return [replace(f, gain=f.gain * scale) for f in filters] if scale else []

    def spend(scale: float) -> float:
        correction = complex_correction_response(scaled(scale), grid_hz)
        after = measured_db + 20.0 * np.log10(np.maximum(np.abs(correction), 1e-12))
        return before - _power_band_average_db(after, level_mask)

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
    """Fit one driver's linearization from its measured response and
    correction envelope.

    Cut-preferred, not cut-only: ``vocabulary`` decides whether a lift is
    admitted; each stage clamps to its budget.

    ``radiating_band_hz`` bounds two things at two widths. LIFT is bounded
    at the band ITSELF (#1809): a driver spending GAIN against its own
    crossover is a pathology (a woofer spending +11.6155 dB at 2747
    Hz for +1.06 dB net contribution). The SOLVE is bounded at that band
    widened by
    :data:`~jasper.active_speaker.branch_target.STOPBAND_GAIN_MARGIN_OCTAVES`
    (#2523). ``None`` means unbounded (a one-way box).

    ``target`` is the target level's SHAPE (#1817) — a
    :class:`~jasper.active_speaker.branch_target.BranchTarget` re-centred to
    add no level over the band ``target_level_db`` is the median of, so
    only the per-bin GRADING moves. ``None`` is the flat target byte for
    byte. This fit is independent of the level datum: a driver is
    flattened to its OWN passband; where that passband is PLACED relative
    to the others is a trim decided later and elsewhere.

    Algorithm:
      1. Resample ``primary``'s magnitude onto the envelope's grid, ladder-smooth.
      2. Fit band = envelope-nonzero bins, trimmed by the adaptive-band-trim
         walk, then narrowed to the SOLVE band. The LIFT band is that
         intersected with ``radiating_band_hz`` itself.
      3. Target level = median of the smoothed curve over the trusted core
         passband (NOT the band minimum).
      4. Shelf stage: one cut-only Highshelf on a rising slope, budget-clamped.
      5. Peaking loop: ``design_peq`` on the post-shelf residual, cuts-only,
         capped per-bin by ``min(PER_FILTER_CUT_CAP_DB, allowed_depth_db)``.
      6. CD-horn compensation stage: measured-inverse top-octave lift realized
         cut-only via give-back, gated by repeat agreement and realization
         fit-quality. When it fires the claims below are computed in the
         give-back frame (``target_level_db - spend``).
      7. Lift stage: the surviving deficit inside the lift band, spent first by
         SHRINKING this fit's own cuts and then, if the vocabulary allows, by
         boost filters — envelope-bounded per bin and measured-target bounded
         per filter.

    Returns a fit with zero filters (an honest no-op) when the envelope allows
    correction nowhere.
    """
    grid_hz = envelope.freqs_hz
    measured_db = np.interp(grid_hz, primary.freqs_hz, primary.magnitude_db)
    smoothed_db = ladder_smooth(grid_hz, measured_db)

    envelope_mask = envelope.allowed_depth_db > ENVELOPE_NONZERO_EPS_DB
    if not envelope_mask.any():
        return replace(_empty_fit(envelope), vocabulary=vocabulary)

    level_mask = _core_or_fallback_mask(envelope, envelope_mask)
    target_level_db, plateau_level_db = _target_and_plateau_db(smoothed_db, level_mask)

    # The target's SHAPE (#1817), re-centred on the SAME mask the scalar
    # above is the median of. Explicit raise, not `assert` (stripped under
    # `python -O`) — this is hardware-bound output.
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

    fit_lo_idx, fit_hi_idx = _adaptive_band_trim(
        grid_hz, smoothed_db, envelope_mask, target_level_db,
    )
    band_mask = np.zeros_like(envelope_mask)
    band_mask[fit_lo_idx:fit_hi_idx + 1] = True
    band_mask &= envelope_mask

    # THE SOLVE BAND (#2523): the fit band narrowed to where this branch
    # still materially reaches the summed response — see
    # :func:`_solve_band_mask`. A real branch flattens into breakup,
    # leakage and noise floor past its ideal digital crossover, and every
    # dB of that gap otherwise arrives at the solve as a demand (pre-#2523,
    # a branch declared to radiate only to 1282.3 Hz spent all 8 slots
    # between 9.7-11.8 kHz). Bounds only what the solver is FED, never
    # ``level_mask`` or ``_observe_octave_summary`` (the DISCLOSURE layer).
    band_mask = _solve_band_mask(grid_hz, band_mask, radiating_band_hz)
    # Re-read the band's edges off the mask the stages actually run on, so
    # every downstream band agrees with it.
    solve_idx = np.flatnonzero(band_mask)
    fit_lo_idx, fit_hi_idx = int(solve_idx[0]), int(solve_idx[-1])

    # Where LIFT may go (#1809): the fit band clamped to the radiating side
    # of the crossover. Boosts only — a CUT outside the radiating band is
    # ordinary useful work (spends no headroom, can't fight the
    # crossover), where a BOOST there is attenuated by the crossover it
    # fights and charges full headroom for nothing.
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
            working_db = working_db + 20.0 * np.log10(
                np.maximum(np.abs(complex_correction_response((shelf,), grid_hz)), 1e-12)
            )
            filters.append(shelf)
            remaining_filters -= 1

    # Once, on the error the peak search starts from: the measured curve after the shelf stage.
    left_alone = _left_alone(envelope, working_db - target_curve_db)
    if remaining_filters > 0 and fit_hi_idx > fit_lo_idx:
        # THE #1817 SITE. This array was a flat line, which is what made a branch
        # measured THROUGH its own crossover read that crossover's rolloff as a
        # driver deficit. It is now the branch's own crossover shape at the same
        # level.
        per_bin_cap_db = -np.minimum(vocabulary.max_gain_db, envelope.allowed_depth_db)
        peqs = design_peq(
            working_db, _searched(left_alone, working_db, target_curve_db), grid_hz,
            f_low=fit_lo_hz, f_high=fit_hi_hz,
            max_filters=remaining_filters,
            max_cut_db=per_bin_cap_db,
            max_boost_db=0.0,
            cuts_only=True,
            flatness_target_db=vocabulary.stop_at_db,
            q_min=vocabulary.q_range[0],
            q_max=vocabulary.q_range[1],
            min_filter_gain_db=_MIN_FILTER_GAIN_DB,
        )
        if peqs:
            working_db = working_db + predicted_response(peqs, grid_hz)
            filters.extend(
                LinearizationFilter(
                    biquad_type="Peaking", freq=p.freq, q=p.q, gain=p.gain,
                )
                for p in peqs
            )

    # CD-horn compensation stage (#1668), runs AFTER the peaking loop.
    hf = _hf_continuation_stage(
        grid_hz, working_db, target_curve_db, target_level_db, plateau_level_db,
        envelope, primary, fit_lo_hz, fit_hi_hz, filters, vocabulary, left_alone,
    )
    if hf.filters:
        # Lowshelf backbone to position 0 (shelf-before-peaks contract).
        filters = [hf.filters[0], *filters, *hf.filters[1:]]
        working_db = working_db + 20.0 * np.log10(
            np.maximum(np.abs(complex_correction_response(hf.filters, grid_hz)), 1e-12)
        )

    filters, scale = _limit_giveback(filters, grid_hz, smoothed_db, level_mask, vocabulary.max_giveback_db)
    if scale < 1.0:
        hf = replace(hf, spend_db=hf.spend_db * scale)
        working_db = smoothed_db + 20.0 * np.log10(np.maximum(
            np.abs(complex_correction_response(filters, grid_hz)), 1e-12,
        ))

    # Lift stage, runs LAST, in the CD-horn's give-back frame if it fired.
    filters = list(_lift_stage(
        grid_hz, working_db, target_curve_db - hf.spend_db, envelope,
        band_mask, filters, vocabulary,
        # The MEASUREMENT, not the working curve — #2599's bound exists
        # because the two disagree once cuts are placed.
        measured_db=smoothed_db,
        lift_mask=lift_mask,
        contribution=None if centred_target is None else centred_target.contribution,
        gain_permitted=(
            None if centred_target is None else centred_target.gain_permitted
        ),
    ))

    # Restore the emitter's taper-last contract: ``_lift_stage`` appends
    # boosts, so a trailing CD-horn taper stops being trailing whenever one
    # survives. A fit carries at most one Highshelf, so any past index 0 is it.
    taper_at = next(
        (i for i, f in enumerate(filters) if i and f.biquad_type == "Highshelf"),
        None,
    )
    if taper_at is not None and taper_at != len(filters) - 1:
        filters.append(filters.pop(taper_at))
    if vocabulary.judge is not None:
        filters = list(vocabulary.judge(tuple(filters)))

    # THE CLAIM SEAM (R10b): everything below is a REPORTED NUMBER, graded
    # against the cascade that will actually emit. Rebuilding from
    # ``smoothed_db`` plus the WHOLE cascade rather than carrying
    # ``working_db`` forward avoids double-counting a lift-stage shrink and
    # avoids grading against the peaking stage's internal Lorentzian
    # approximation (:func:`complex_correction_response` is the exact
    # biquad). Unconditional since R10b — a cut-only vocabulary is graded
    # by the same exact evaluator. Does NOT reach the claim FRAME (#2013):
    # ``frame_target_db`` below carries ``hf.spend_db``, sized above this
    # line against the Lorentzian-folded ``working_db``.
    working_db = smoothed_db + 20.0 * np.log10(
        np.maximum(
            np.abs(complex_correction_response(tuple(filters), grid_hz)), 1e-12
        )
    )

    # MEASURED before-vs-after core-band level delta; does not anchor a
    # trim (the anchor measures over ``branch_level_bands_hz`` instead).
    correction_giveback_db = 0.0
    if filters:
        correction_giveback_db = (
            _power_band_average_db(smoothed_db, level_mask)
            - _power_band_average_db(working_db, level_mask)
        )

    # Give-back frame: when the CD-horn stage fired, the honest reference
    # for claims below is the target curve MINUS spend (0 if it didn't fire).
    frame_target_db = target_curve_db - hf.spend_db
    residual = (working_db - frame_target_db)[band_mask]
    residual_rms_db = float(np.sqrt(np.mean(residual ** 2))) if residual.size else 0.0
    residual_max_db = float(np.max(np.abs(residual))) if residual.size else 0.0
    uncorrected = (smoothed_db - target_curve_db)[band_mask]

    observe_octave_summary = _observe_octave_summary(
        grid_hz, working_db, frame_target_db,
    )

    # Octave centers ABOVE the confidence ceiling are disclosed as
    # beyond-measurement-confidence when the CD-horn stage fired.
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
        left_alone_hz=_runs_hz(grid_hz, left_alone),
    )
