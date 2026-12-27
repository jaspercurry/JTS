# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Driver protection and level-cap policy: the test-level envelope, each role and style's bounds, and a driver's LOW
LIMIT with the fields that derive from it. Side-effect free.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from jasper.active_speaker.declaration.driver_fields import coerce_finite_float

#: Active-speaker test-signal level envelope, dBFS.
MIN_TEST_LEVEL_DBFS = -80.0
MAX_TEST_LEVEL_DBFS = 0.0
#: The largest upward level step in one go, dB.
AUDIBLE_RAMP_STEP_DB = 10.0

LOW_FREQUENCY_ROLES = frozenset({"woofer", "mid", "subwoofer"})
HIGH_FREQUENCY_ROLES = frozenset({"tweeter"})
#: The role of a ``full_range_passive`` (way-1) speaker: one amp channel covers the whole band.
FULL_RANGE_ROLES = frozenset({"full_range"})

_UNKNOWN_HF_STYLE = "unknown_high_frequency"
# Per-style high-pass, Hz: the DEFAULT when a manufacturer publishes nothing, and the anchor for
# ``driver_low_limit_plausibility_band_hz``. NOT a veto: a published minimum crossover wins outright, also below the
# figure here (docs/active-speaker-tuning.md "One declared low limit").
_STYLE_HIGH_PASS_HZ = {
    "compression_driver": 2000.0,
    "horn_compression_driver": 2000.0,
    "dome_tweeter": 3000.0,
    "amt_tweeter": 3000.0,
    "planar_tweeter": 3500.0,
    "ribbon_tweeter": 5000.0,
    "supertweeter": 8000.0,
    _UNKNOWN_HF_STYLE: 5000.0,
}

#: The ``tweeter`` class, dBFS: sized for a naked 100 ms driver tone with no proven protective high-pass. In program
#: admission a tweeter with no declared limit takes :func:`derive_hf_measurement_ceiling_dbfs`, or refuses (ADR-0382).
_HIGH_FREQUENCY_MAX_AUTO_LEVEL_DBFS = -65.0


@dataclass(frozen=True)
class DriverProtectionProfile:

    min_highpass_hz: float | None
    max_auto_level_dbfs: float


def normalise_driver_role(role: Any) -> str:
    return str(role or "").strip().lower()


def normalise_driver_style(style: Any) -> str | None:
    if style is None:
        return None
    token = str(style or "").strip().lower().replace("-", "_").replace(" ", "_")
    return token or None


def driver_protection_profile(
    role: Any,
    *,
    driver_style: Any = None,
) -> DriverProtectionProfile:

    role_id = normalise_driver_role(role)
    if role_id in FULL_RANGE_ROLES | LOW_FREQUENCY_ROLES:
        # For the full range see ADR-0486.
        return DriverProtectionProfile(min_highpass_hz=None, max_auto_level_dbfs=MAX_TEST_LEVEL_DBFS)
    if role_id in HIGH_FREQUENCY_ROLES:
        style = normalise_driver_style(driver_style) or _UNKNOWN_HF_STYLE
        return DriverProtectionProfile(
            min_highpass_hz=_STYLE_HIGH_PASS_HZ.get(style, _STYLE_HIGH_PASS_HZ[_UNKNOWN_HF_STYLE]),
            max_auto_level_dbfs=_HIGH_FREQUENCY_MAX_AUTO_LEVEL_DBFS,
        )
    return DriverProtectionProfile(min_highpass_hz=None, max_auto_level_dbfs=MIN_TEST_LEVEL_DBFS)


def usual_minimum_crossover_hz(driver_style: Any) -> float | None:
    """The figure to NAME to a person whose maker publishes none, and never to store (ADR-0227 §1); ``None`` without a
    type that the table holds.
    """

    return _STYLE_HIGH_PASS_HZ.get(normalise_driver_style(driver_style) or "")


# Driver protection is two invariants: the wrong frequency range (the declared hard band and the proven protective
# high-pass, owned elsewhere) and too loud, which is ONE derived ceiling and not stacked hedges. A code figure may only
# refuse on a named damage mechanism, so no absolute dBFS hedge sits above the derivation.
#
# The derivation admits a high-frequency driver at the ACOUSTIC level its low-frequency sibling is admitted at. A
# negative delta (a less-sensitive tweeter under a high-sensitivity pro woofer) is legitimate, and the full-scale clamp
# is safe by the same acoustic argument.
#
# Residual: nothing checks a declared sensitivity for plausibility, and refusing on delta <= 0 cannot separate a swapped
# pair from the legitimate case. A swap shows as a tweeter cap near full scale (ADR-0382, #2765).


def derive_hf_measurement_ceiling_dbfs(
    *,
    declared_lf_driver_cap_dbfs: float,
    sens_hf_db: float,
    sens_lf_db: float,
) -> float:
    """The low-frequency driver's own cap corrected by the declared sensitivity delta, at most
    :data:`MAX_TEST_LEVEL_DBFS`. The caller proves the inputs: a graph with a proven protective high-pass, an HF target
    with no level limit of its own, both sensitivities.
    """

    return min(
        declared_lf_driver_cap_dbfs - (sens_hf_db - sens_lf_db),
        MAX_TEST_LEVEL_DBFS,
    )


def _declared_protection_cutoffs_hz(driver: Any, kind: str) -> list[float]:
    filters = driver.get("required_protection_filters") if isinstance(driver, Mapping) else None
    cutoffs = [
        coerce_finite_float(item.get("cutoff_hz"))
        for item in (filters if isinstance(filters, list) else [])
        if isinstance(item, Mapping) and str(item.get("kind") or "").strip().lower() == kind
    ]
    return [cutoff for cutoff in cutoffs if cutoff is not None and cutoff > 0]


def declared_protection_highpass_floor_hz(driver: Any) -> float | None:
    """The strictest declared protective high-pass in this payload, Hz, or ``None`` when none is declared: never a floor
    of zero and never the class default (ADR-0227 §1).

    The payload may be a preview that carries a research-only value. That is safe: a higher floor can only make the
    floor gates refuse more. ``driver_safety`` judges believability.
    """

    return max(_declared_protection_cutoffs_hz(driver, "highpass"), default=None)


def declared_protection_lowpass_ceiling_hz(driver: Any) -> float | None:
    """The strictest, so the lowest, declared protective low-pass, Hz, or ``None`` when none is declared."""

    return min(_declared_protection_cutoffs_hz(driver, "lowpass"), default=None)


def protection_highpass_floor_satisfied(
    *,
    highpass_hz: float | None,
    floor_hz: float | None,
) -> bool:
    """Whether a high-pass corner honours a declared protection floor; every floor gate shares this rule. An absent
    floor is satisfied, an absent high-pass against a real floor is not.
    """

    if floor_hz is None:
        return True
    return highpass_hz is not None and highpass_hz >= floor_hz


def format_protection_hz(value: float) -> str:

    return f"{float(value):g} Hz"


# A driver's bottom allowed frequency IS the manufacturer's minimum recommended crossover: ``recommended_highpass_hz``
# and the optional ``recommended_highpass_slope_db_per_octave`` are the OWNER
# (docs/active-speaker-tuning.md "One declared low limit"), and :func:`apply_driver_low_limit` derives the protective
# high-pass and the low edges of ``hard_excitation_band_hz`` and ``measurement_band_hz`` from it. The rest of
# ``measurement_band_hz`` stays a separate published fact, the datasheet's response range.

#: Commissioning floor on the protective high-pass THIS BUILD EMITS, dB/octave. A code number, so it may only PREFILL
#: (:attr:`DriverLowLimit.derived_protection_slope_db_per_octave`) and DISCLOSE (``crossover_preview``'s
#: ``tweeter_slope_below_recommended_floor``). It may NEVER refuse a crossover a household pinned: only the
#: manufacturer's published condition, :attr:`DriverLowLimit.slope_db_per_octave`, may refuse a corner.
PROTECTION_SLOPE_FLOOR_DB_PER_OCTAVE = 24.0

#: How far a DECLARED low limit may sit from its style's default before it stops being believed. A factor of 4 admits
#: every published datasheet (large-format compression drivers go as low as 500-800 Hz, small ones as high as 8 kHz) and
#: still catches a transposed digit or a woofer's number in a tweeter row. ``driver_safety`` owns what happens then: a
#: research reply is refused, a human-typed value saves under a warning.
LOW_LIMIT_PLAUSIBILITY_FACTOR = 4.0

LOW_LIMIT_DECLARED = "declared"
LOW_LIMIT_STYLE_DEFAULT = "style_default"


@dataclass(frozen=True)
class DriverLowLimit:
    """One driver's bottom allowed frequency and where the number came from.

    ``slope_db_per_octave`` is the manufacturer's published slope CONDITION: ``None`` when none is printed, never
    defaulted, and the only slope that may refuse anything.
    """

    frequency_hz: float
    slope_db_per_octave: float | None
    provenance: str

    @property
    def derived_protection_slope_db_per_octave(self) -> float:
        """The slope the protective high-pass this build EMITS must meet: a prefill, never a bound on what the household
        may cross at.
        """

        published = self.slope_db_per_octave
        return max(
            float(published) if published is not None else 0.0,
            PROTECTION_SLOPE_FLOOR_DB_PER_OCTAVE,
        )


def driver_low_limit_plausibility_band_hz(
    role: Any,
    *,
    driver_style: Any = None,
) -> tuple[float, float] | None:
    """The band a declared low limit must land inside, Hz; ``None`` for a role with no style default, because a bound
    there would be invented.
    """

    anchor = driver_protection_profile(role, driver_style=driver_style).min_highpass_hz
    if anchor is None:
        return None
    return (
        anchor / LOW_LIMIT_PLAUSIBILITY_FACTOR,
        anchor * LOW_LIMIT_PLAUSIBILITY_FACTOR,
    )


def driver_low_limit_plausible(
    frequency_hz: float,
    *,
    role: Any,
    driver_style: Any = None,
) -> bool:
    """Whether a declared low limit is believable for this driver style: a garbage catcher, not a judgement on whether a
    published number is wise. The protective high-pass, ``graph.predicates.TWEETER_PROTECTIVE_HP_MIN_CORNER_HZ``, the
    declared-floor gates and the excitation ceilings protect the driver at a low figure.
    """

    band = driver_low_limit_plausibility_band_hz(role, driver_style=driver_style)
    if band is None:
        return True
    return band[0] <= float(frequency_hz) <= band[1]


def resolve_driver_low_limit(
    driver: Any,
    *,
    role: Any,
    driver_style: Any = None,
) -> DriverLowLimit | None:
    """One driver's low limit: the declared figure outright, also below the style default, else the style default,
    labelled as one. ``None`` means no low limit at all, never a floor of zero.
    """

    if not isinstance(driver, Mapping):
        return None
    declared = coerce_finite_float(driver.get("recommended_highpass_hz"))
    if declared is not None and declared > 0:
        return DriverLowLimit(
            frequency_hz=declared,
            slope_db_per_octave=coerce_finite_float(
                driver.get("recommended_highpass_slope_db_per_octave")
            ),
            provenance=LOW_LIMIT_DECLARED,
        )
    anchor = driver_protection_profile(role, driver_style=driver_style).min_highpass_hz
    if anchor is None:
        return None
    return DriverLowLimit(
        frequency_hz=anchor,
        slope_db_per_octave=None,
        provenance=LOW_LIMIT_STYLE_DEFAULT,
    )


def _band_pair(value: Any) -> tuple[float, float] | None:
    if not isinstance(value, list) or len(value) != 2:
        return None
    low = coerce_finite_float(value[0])
    high = coerce_finite_float(value[1])
    if low is None or high is None:
        return None
    return low, high


def apply_driver_low_limit(
    driver: Any,
    *,
    role: Any,
    driver_style: Any = None,
) -> dict[str, Any]:
    """``driver`` with every low-limit-derived field recomputed.

    Idempotent, so the safety profile's shape validator can re-derive and refuse a hand-edited artifact whose derived
    fields do not match its own owner. A band whose upper edge sits at or below the low limit is left ALONE: the
    ``measurement_band_outside_hard_band`` family of reasons names that.

    **A code default may UNBLOCK; it may never REFUSE** (ADR-0227 §1), so a ``style_default`` limit is NOT stamped: the
    stamped high-pass feeds the preset and the declared-floor gates, and would refuse a design the household chose on a
    number this module made up.
    """

    if not isinstance(driver, Mapping):
        return {}
    out = dict(driver)
    limit = resolve_driver_low_limit(driver, role=role, driver_style=driver_style)
    if limit is None or limit.provenance == LOW_LIMIT_STYLE_DEFAULT:
        return out
    frequency = limit.frequency_hz
    out["recommended_highpass_hz"] = frequency
    if limit.slope_db_per_octave is None:
        out.pop("recommended_highpass_slope_db_per_octave", None)
    else:
        out["recommended_highpass_slope_db_per_octave"] = limit.slope_db_per_octave
    filters = [
        dict(item)
        for item in (driver.get("required_protection_filters") or [])
        if isinstance(item, Mapping)
        and str(item.get("kind") or "").strip().lower() != "highpass"
    ]
    filters.append(
        {
            "kind": "highpass",
            "cutoff_hz": frequency,
            "minimum_slope_db_per_octave": (
                limit.derived_protection_slope_db_per_octave
            ),
            "family_or_equivalent": "equivalent_or_steeper",
        }
    )
    out["required_protection_filters"] = sorted(
        filters, key=lambda item: str(item["kind"])
    )
    hard = _band_pair(driver.get("hard_excitation_band_hz"))
    if hard is not None and frequency < hard[1]:
        out["hard_excitation_band_hz"] = [frequency, hard[1]]
    measurement = _band_pair(driver.get("measurement_band_hz"))
    if measurement is not None and frequency < measurement[1]:
        out["measurement_band_hz"] = [max(measurement[0], frequency), measurement[1]]
    return out
