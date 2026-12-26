# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Driver excitation limits: one driver's declared band, level and duration caps, and a segment compared against them
(non-negotiable 2).
"""

from __future__ import annotations

import logging
import math
from enum import Enum
from typing import Any, Mapping

from jasper.active_speaker.declaration.driver_protection import (
    FULL_RANGE_ROLES, HIGH_FREQUENCY_ROLES, LOW_FREQUENCY_ROLES, derive_hf_measurement_ceiling_dbfs,
    driver_protection_profile,
)
from jasper.active_speaker.declaration.driver_targets import active_driver_targets
from jasper.active_speaker.declaration.sweep_bounds import (
    MAX_DRIVER_TEST_FREQUENCY_HZ, MIN_DRIVER_TEST_FREQUENCY_HZ, driver_sweep_duration_s,
)
from jasper.audio_measurement.stimulus.frequency_band import AUDIO_BAND_TOP_HZ, FrequencyBand
from jasper.output.speaker_layout import measurement_target_id
from jasper.output.topology import OutputTopology
from jasper.platform.json_fields import finite_float
from jasper.platform.log_event import log_event

logger = logging.getLogger(__name__)


class ExcitationSafetyPlanError(ValueError):
    """A target, profile or plan that cannot be bounded; ``code`` names why."""

    def __init__(self, code: str, *, detail: Mapping[str, Any] | None = None):
        super().__init__(code)
        self.code = code
        self.detail = dict(detail or {})


class ExcitationSafetyPlanRefusal(str, Enum):
    MEASUREMENT_INPUTS_INVALID = "active_excitation_measurement_inputs_invalid"
    TARGET_NOT_CURRENT = "active_excitation_target_not_current"
    REQUEST_OUTSIDE_BAND = "active_excitation_request_outside_band"
    REQUEST_OUTSIDE_LEVEL = "active_excitation_request_outside_level"
    REQUEST_OUTSIDE_DURATION = "active_excitation_request_outside_duration"
    SENSITIVITY_UNDECLARED = "active_excitation_sensitivity_undeclared"


def excitation_refusals(
    *,
    band_hz: tuple[float, float],
    band_ok: bool,
    peak_dbfs: float,
    duration_s: float,
    permitted_band: FrequencyBand,
    cap_dbfs: float,
    duration_limit_s: float,
) -> tuple[tuple[str, ...], dict[str, dict[str, Any]]]:
    """The refusal codes one segment earns against one driver's limits, and each failed comparison's
    ``{"requested", "limit"}``.

    The band verdict is the caller's: a driver segment must sit inside the permitted band, a summed segment may cover
    the low edge with a declared high-pass. One ulp over a cap refuses, so the gain solver backs off by
    ``GAIN_CAP_BACKOFF_DB``.
    """
    rows = (
        (ExcitationSafetyPlanRefusal.REQUEST_OUTSIDE_BAND, [band_hz[0], band_hz[1]],
         [permitted_band.lower_hz, permitted_band.upper_hz], band_ok),
        (ExcitationSafetyPlanRefusal.REQUEST_OUTSIDE_LEVEL, peak_dbfs, cap_dbfs, peak_dbfs <= cap_dbfs),
        (ExcitationSafetyPlanRefusal.REQUEST_OUTSIDE_DURATION, duration_s, duration_limit_s,
         duration_s <= duration_limit_s),
    )
    failed = [(code.value, requested, limit) for code, requested, limit, passed in rows if not passed]
    return (tuple(code for code, _, _ in failed),
            {code: {"requested": requested, "limit": limit} for code, requested, limit in failed})


def driver_excitation_limits(
    topology: OutputTopology, safety_profile: Mapping[str, Any], target_fingerprint: str,
    *, target_id: str,
) -> tuple[FrequencyBand, float, float]:
    """``(permitted band, cap dBFS, sweep duration limit s)`` for the measurement target ``target_id``.

    The profile's role map is read apart from this topology, so a fingerprint whose topology role and variant are not
    ``target_id`` refuses as ``TARGET_NOT_CURRENT``.
    """
    if not isinstance(topology, OutputTopology):
        raise ExcitationSafetyPlanError("topology must be OutputTopology")
    if not isinstance(safety_profile, Mapping):
        raise ExcitationSafetyPlanError(
            ExcitationSafetyPlanRefusal.MEASUREMENT_INPUTS_INVALID.value
        )
    require_driver_measurement_inputs(safety_profile)
    band, cap = resolve_driver_excitation_ceilings(safety_profile, target_fingerprint)
    duration = effective_sweep_duration_limit_s(safety_profile, target_fingerprint)
    if not (math.isfinite(cap) and cap <= 0.0) or not (math.isfinite(duration) and duration > 0.0):
        raise ValueError("a driver cap must be finite and at most 0 dBFS, its duration limit positive")
    current = [
        target for target in active_driver_targets(topology)
        if target.get("target_fingerprint") == target_fingerprint
    ]
    if (
        len(current) != 1 or not current[0].get("target_id") or not current[0].get("role")
        or measurement_target_id(current[0]["role"], current[0].get("output_variant") or "primary") != target_id
    ):
        raise ExcitationSafetyPlanError(
            ExcitationSafetyPlanRefusal.TARGET_NOT_CURRENT.value
        )
    return band, cap, duration


def _target_for_request(
    safety_profile: Mapping[str, Any],
    target_fingerprint: str,
) -> Mapping[str, Any]:
    targets = safety_profile.get("targets")
    if not isinstance(targets, list):
        raise ExcitationSafetyPlanError(
            ExcitationSafetyPlanRefusal.TARGET_NOT_CURRENT.value
        )
    matches = [
        target
        for target in targets
        if isinstance(target, Mapping)
        and target.get("target_fingerprint") == target_fingerprint
    ]
    if len(matches) != 1:
        raise ExcitationSafetyPlanError(
            ExcitationSafetyPlanRefusal.TARGET_NOT_CURRENT.value
        )
    return matches[0]


def _level_duration_limits(target: Mapping[str, Any]) -> Mapping[str, Any]:
    """The declared ``level_duration_limits``; a full-range target may declare none (ADR-0485)."""
    limits = target.get("level_duration_limits")
    if limits is None and target.get("role") in FULL_RANGE_ROLES:
        return {}
    if not isinstance(limits, Mapping):
        raise ExcitationSafetyPlanError(
            ExcitationSafetyPlanRefusal.MEASUREMENT_INPUTS_INVALID.value
        )
    return limits


def effective_sweep_duration_limit_s(
    safety_profile: Mapping[str, Any], target_fingerprint: str
) -> float:
    """How long ONE sweep of this target may run, s: the tighter of its declared limit and the protocol duration of its
    role; a full-range target that declares none takes the protocol duration (ADR-0485).

    Admission compares a segment's realized duration with this, so a composer must fit the SAME number (#2921).
    """
    target = _target_for_request(safety_profile, target_fingerprint)
    role = str(target.get("role") or "")
    protocol = driver_sweep_duration_s(role)
    declared = _level_duration_limits(target).get("max_sweep_duration_s")
    if declared is None and role in FULL_RANGE_ROLES:
        return protocol
    if isinstance(declared, bool) or not isinstance(declared, (int, float)):
        raise ExcitationSafetyPlanError(
            ExcitationSafetyPlanRefusal.MEASUREMENT_INPUTS_INVALID.value
        )
    return min(float(declared), protocol)


def role_sensitivities(targets: list[Any]) -> tuple[dict[str, float], set[str]]:
    """Each role's declared effective sensitivity (an output that declares none takes its role's figure), and the roles
    whose outputs declare different figures, which get none.
    """

    out: dict[str, float] = {}
    conflicted: set[str] = set()
    for target in targets:
        if not isinstance(target, Mapping):
            continue
        role = str(target.get("role") or "")
        value = finite_float(target.get("effective_sensitivity_db_2v83_1m"))
        if not role or value is None:
            continue
        if out.setdefault(role, value) != value:
            conflicted.add(role)
    return {role: value for role, value in out.items() if role not in conflicted}, conflicted


def _derived_hf_ceiling_dbfs(
    safety_profile: Mapping[str, Any],
    hf_role: str,
) -> tuple[float, str, float]:
    """``(ceiling, anchor's cap source, anchor's cap)`` for ``hf_role``.

    Refuses ``SENSITIVITY_UNDECLARED`` when ``hf_role`` or every low-frequency role has no usable sensitivity
    (ADR-0382). Across several low-frequency siblings (a 3-way's woofer AND mid) the MINIMUM wins, so the ceiling is
    safe against each of them.

    The anchor MOVES, so it is returned and logged: a woofer with no level limit anchors at its class default, full
    scale, and the same tweeter derives -30.8 under a woofer declaring -20 and -10.8 under one declaring nothing.
    """

    targets = [target for target in safety_profile["targets"] if isinstance(target, Mapping)]
    sensitivities, disagreeing = role_sensitivities(targets)
    sens_hf = sensitivities.get(hf_role)
    siblings = [target for target in targets if target.get("role") in LOW_FREQUENCY_ROLES]
    candidates: list[tuple[float, str, float]] = []
    for sibling in siblings:
        sens_lf = sensitivities.get(str(sibling["role"]))
        if sens_hf is None or sens_lf is None:
            continue
        lf_cap, lf_anchor = declared_level_ceiling_dbfs(sibling)
        candidates.append((
            derive_hf_measurement_ceiling_dbfs(
                declared_lf_driver_cap_dbfs=lf_cap,
                sens_hf_db=sens_hf,
                sens_lf_db=sens_lf,
            ),
            lf_anchor,
            lf_cap,
        ))
    if not candidates:
        lf_roles = {str(sibling["role"]) for sibling in siblings}
        unusable = {hf_role} if sens_hf is None else set()
        if not lf_roles & sensitivities.keys():
            unusable |= lf_roles
        raise ExcitationSafetyPlanError(
            ExcitationSafetyPlanRefusal.SENSITIVITY_UNDECLARED.value,
            detail={"undeclared_roles": sorted(unusable - disagreeing),
                    "disagreeing_roles": sorted(unusable & disagreeing)},
        )
    # With the anchor that PRODUCED it: another sibling's anchor beside this number names the wrong cause.
    return min(candidates, key=lambda item: item[0])


#: How a target's effective-peak ceiling got its number, published as its ``cap_source`` (ADR-0382); a derived cap is
#: ``sensitivity_delta:<its anchor's source>``. Recorded and not inferred: a declared value can equal a code figure.
LEVEL_CEILING_DECLARED = "declared"
LEVEL_CEILING_CLASS_DEFAULT = "class_default"
LEVEL_CEILING_SENSITIVITY_DELTA = "sensitivity_delta"


def declared_level_ceiling_dbfs(target: Mapping[str, Any]) -> tuple[float, str]:
    """One target's effective-peak ceiling, dBFS, and its source.

    With no declared limit the class default stands, except that a high-frequency role takes the sensitivity derivation
    (:func:`driver_cap_dbfs`). A declared value is used as it is and never clamped to the class figure; digital full
    scale bounds it where it is parsed (``driver_safety._normalise_level_duration_limits``).
    """

    profile_limits = _level_duration_limits(target)
    protection = driver_protection_profile(
        str(target.get("role") or ""),
        driver_style=target.get("driver_style"),
    )
    declared_peak = profile_limits.get("max_effective_peak_dbfs")
    if declared_peak is None:
        return float(protection.max_auto_level_dbfs), LEVEL_CEILING_CLASS_DEFAULT
    if (
        isinstance(declared_peak, bool)
        or not isinstance(declared_peak, (int, float))
        or not math.isfinite(float(declared_peak))
    ):
        raise ExcitationSafetyPlanError(
            ExcitationSafetyPlanRefusal.MEASUREMENT_INPUTS_INVALID.value
        )
    return float(declared_peak), LEVEL_CEILING_DECLARED


def require_driver_measurement_inputs(safety_profile: Mapping[str, Any]) -> None:
    """Require the computed measurement inputs before a sweep (ADR-0323 §2)."""
    blocker = next((issue for issue in safety_profile.get("issues", [])
                    if issue["severity"] == "blocker"), None)
    if not safety_profile.get("targets") or blocker is not None:
        raise ExcitationSafetyPlanError(
            ExcitationSafetyPlanRefusal.MEASUREMENT_INPUTS_INVALID.value, detail=blocker,
        )


def resolve_driver_excitation_ceilings(
    safety_profile: Mapping[str, Any],
    target_fingerprint: str,
) -> tuple[FrequencyBand, float]:
    """One driver target's permitted band and maximum effective peak, dBFS.

    The excitation must ride a graph that carries the driver's crossover high-pass: the cap and the band both count on
    it. Only a high-frequency role starts at its hard band's low edge, and high-frequency and full-range roles run to
    the top of the audio band. The declared analysis window bounds neither edge. See ADR-0328.
    """

    target = _target_for_request(safety_profile, target_fingerprint)
    role = str(target.get("role") or "")
    target_id = str(target.get("target_id") or "")
    hard_band = target.get("hard_excitation_band_hz")
    measurement_band = target.get("measurement_band_hz")
    required_filters = target.get("required_protection_filters")
    _level_duration_limits(target)
    if (
        not target_id
        or not role
        # A full-range target's band is the audio band; it may declare none (ADR-0485).
        or any(
            not (isinstance(band, list) and len(band) == 2)
            and not (band is None and role in FULL_RANGE_ROLES)
            for band in (hard_band, measurement_band)
        )
        or not isinstance(required_filters, list)
    ):
        raise ExcitationSafetyPlanError(
            ExcitationSafetyPlanRefusal.MEASUREMENT_INPUTS_INVALID.value
        )
    lower = MIN_DRIVER_TEST_FREQUENCY_HZ
    upper = min(MAX_DRIVER_TEST_FREQUENCY_HZ, AUDIO_BAND_TOP_HZ)
    # Both bands are lists here for every role but a full-range one that declares none.
    if isinstance(hard_band, list) and isinstance(measurement_band, list):
        if role in HIGH_FREQUENCY_ROLES:
            lower = max(lower, float(hard_band[0]))
            if lower < float(measurement_band[0]):
                log_event(
                    logger,
                    "active_speaker.excitation_floor_widened_to_hard_band",
                    target_id=target_id,
                    role=role,
                    declared_measurement_floor_hz=f"{float(measurement_band[0]):.1f}",
                    excitation_floor_hz=f"{lower:.1f}",
                )
        if role not in HIGH_FREQUENCY_ROLES | FULL_RANGE_ROLES:
            upper = min(MAX_DRIVER_TEST_FREQUENCY_HZ, float(hard_band[1]))
    permitted_band = FrequencyBand(lower, upper)
    return permitted_band, driver_cap_dbfs(safety_profile, target_fingerprint)[0]


def driver_cap_dbfs(safety_profile: Mapping[str, Any], target_fingerprint: str) -> tuple[float, str]:
    """One driver's maximum effective peak and its ``cap_source``. A high-frequency role that declares no limit derives
    one from its low-frequency siblings, else refuses by name (ADR-0382, ADR-0227 §9).
    """

    target = _target_for_request(safety_profile, target_fingerprint)
    cap, source = declared_level_ceiling_dbfs(target)
    role = str(target.get("role") or "")
    if role not in HIGH_FREQUENCY_ROLES or source == LEVEL_CEILING_DECLARED:
        return cap, source
    derived, anchor, anchor_cap = _derived_hf_ceiling_dbfs(safety_profile, role)
    if derived != cap:
        log_event(
            logger,
            "active_speaker.excitation_ceiling_superseded",
            level=logging.DEBUG,
            target_id=str(target.get("target_id") or ""),
            role=role,
            class_default_dbfs=f"{cap:.1f}",
            derived_ceiling_dbfs=f"{derived:.1f}",
            anchor=anchor,
            anchor_cap_dbfs=f"{anchor_cap:.1f}",
        )
    return derived, f"{LEVEL_CEILING_SENSITIVITY_DELTA}:{anchor}"


def resolve_driver_measurement_band_hz(
    safety_profile: Mapping[str, Any], target_fingerprint: str,
) -> tuple[float, float]:
    """The computed ``measurement_band_hz`` of one driver target: the analysis WINDOW, which
    :func:`resolve_driver_excitation_ceilings` checks and does not apply.
    """
    target = _target_for_request(safety_profile, target_fingerprint)
    measurement_band = target.get("measurement_band_hz")
    if not isinstance(measurement_band, list) or len(measurement_band) != 2:
        raise ExcitationSafetyPlanError(
            ExcitationSafetyPlanRefusal.MEASUREMENT_INPUTS_INVALID.value
        )
    lo, hi = float(measurement_band[0]), float(measurement_band[1])
    if not (math.isfinite(lo) and math.isfinite(hi)) or not 0.0 < lo < hi:
        raise ExcitationSafetyPlanError(
            ExcitationSafetyPlanRefusal.MEASUREMENT_INPUTS_INVALID.value
        )
    return (lo, hi)


def resolve_driver_protection_slope_db_per_octave(
    safety_profile: Mapping[str, Any], target_fingerprint: str,
) -> float | None:
    """The manufacturer's PUBLISHED high-pass slope condition, dB/octave, or ``None`` when the profile carries none.

    Read from the OWNER field, not from ``required_protection_filters``: that slope is raised to
    ``PROTECTION_SLOPE_FLOOR_DB_PER_OCTAVE``, so it cannot tell a published 24 from a published 12, and reading it
    refused a DE250 at order 2 on a figure B&C never published. ``None`` is no bound to apply, not "the manufacturer
    publishes nothing".
    """
    try:
        target = _target_for_request(safety_profile, target_fingerprint)
    except ExcitationSafetyPlanError:
        return None
    published = target.get("recommended_highpass_slope_db_per_octave")
    if isinstance(published, bool) or not isinstance(published, (int, float)):
        return None
    slope = float(published)
    return slope if math.isfinite(slope) and slope > 0 else None
