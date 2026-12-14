# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Driver excitation limits: resolve one driver's declared band, level and
duration caps, and compare a segment against them (non-negotiable 2).

Pure apart from the ``log_event`` audit lines in
:func:`resolve_driver_excitation_ceilings` and :func:`driver_cap_dbfs`.
"""

from __future__ import annotations

from enum import Enum
import logging
import math
from typing import Any, Mapping

from jasper.audio_measurement.admission.excitation_admission import FrequencyBand
from jasper.audio_measurement.room_boundary import AUDIO_BAND_TOP_HZ
from jasper.platform.json_fields import finite_float
from jasper.platform.log_event import log_event
from jasper.platform.speaker_layout import measurement_target_id
from jasper.audio_routes.output_topology import OutputTopology

from .driver_protection import (
    FULL_RANGE_ROLES,
    HIGH_FREQUENCY_ROLES,
    LOW_FREQUENCY_ROLES,
    derive_hf_measurement_ceiling_dbfs,
    driver_protection_profile,
)
from .measurement import active_driver_targets
from .test_signal_plan import (
    MAX_DRIVER_TEST_FREQUENCY_HZ,
    MIN_DRIVER_TEST_FREQUENCY_HZ,
    driver_sweep_duration_s,
)

logger = logging.getLogger(__name__)


class ExcitationSafetyPlanError(ValueError):
    """The requested target/profile/plan cannot form a bounded preparation."""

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
    """The refusal codes one segment earns against one driver's limits, and each
    failed comparison's ``{"requested", "limit"}``.

    The band verdict is the caller's: a driver segment must sit inside the
    permitted band, a summed segment may cover the low edge with a declared
    high-pass. Level and duration pass at ``<=``; the gain solver's
    ``GAIN_CAP_BACKOFF_DB`` exists because one ulp over refuses.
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
    """``(permitted band, cap dBFS, sweep duration limit s)`` for the driver
    target ``target_id`` (a measurement target id) on the proven-HP path
    (``program_admission=True``).

    Refuses ``MEASUREMENT_INPUTS_INVALID`` for an unusable profile and
    ``TARGET_NOT_CURRENT`` for a target the profile or topology does not carry
    exactly once, or whose topology role and variant are not ``target_id``:
    the role map is read apart from this topology. Raises ``ValueError`` for a
    cap above 0 dBFS or a duration limit that is not positive.
    """
    if not isinstance(topology, OutputTopology):
        raise ExcitationSafetyPlanError("topology must be OutputTopology")
    if not isinstance(safety_profile, Mapping):
        raise ExcitationSafetyPlanError(
            ExcitationSafetyPlanRefusal.MEASUREMENT_INPUTS_INVALID.value
        )
    require_driver_measurement_inputs(safety_profile)
    band, cap = resolve_driver_excitation_ceilings(
        safety_profile, target_fingerprint, program_admission=True,
    )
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
    """The target's declared ``level_duration_limits``; a full-range target may
    declare none (ADR-0485)."""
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
    """How long ONE sweep of this target may run: the tighter of the declared
    ``level_duration_limits.max_sweep_duration_s`` and the code-side per-role
    protocol duration (:func:`driver_sweep_duration_s`); a full-range target
    that declares none takes the protocol duration (ADR-0485).

    The single owner of that ``min`` (#2921): program admission compares a
    segment's realized duration against it, so anything COMPOSING a sweep meant
    to pass that comparison must fit the SAME number.

    Refuses ``TARGET_NOT_CURRENT`` for a fingerprint this profile does not carry
    exactly once, and ``MEASUREMENT_INPUTS_INVALID`` when the target declares no
    usable ``level_duration_limits``.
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
    """Each role's declared effective sensitivity, from its outputs' own figures,
    and the roles whose outputs declare different figures, which get none.

    An output declaring none takes its role's figure.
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
    """``(ceiling, anchor provenance, anchor cap)`` for ``hf_role``.

    Refuses ``SENSITIVITY_UNDECLARED`` when ``hf_role`` or every low-frequency
    role has no sensitivity (per :func:`role_sensitivities`; ADR-0382). Its
    detail names the roles that declare none (``undeclared_roles``) apart from
    those whose outputs declare different ones (``disagreeing_roles``).

    Conservative across multiple low-frequency siblings (a 3-way's woofer AND
    mid): takes the MINIMUM derived candidate across every low-frequency
    target whose role declares a sensitivity, so the high-frequency driver's
    ceiling never exceeds what is safe against any one of them.

    The anchor is returned, not just consumed, because it MOVES: this ceiling is
    a delta from a low-frequency sibling's own cap, itself a
    :func:`declared_level_ceiling_dbfs` answer. A woofer declaring no level
    limit anchors at its class default, which for a low-frequency role is full
    scale — so the same tweeter derives -30.8 under a woofer declaring -20 and
    -10.8 under one declaring nothing. The caller names the anchor on its log
    line rather than leaving an operator to infer the contract shape.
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
    # ``min`` on the derived ceiling, with the anchor that PRODUCED it: another
    # sibling's anchor beside the binding number names the wrong cause.
    return min(candidates, key=lambda item: item[0])


#: How a target's effective-peak ceiling got its number, published as its
#: ``cap_source`` (ADR-0382); a derived cap is ``sensitivity_delta:<its anchor's
#: source>``. Provenance is recorded rather than inferred: comparing a value
#: against a code figure to answer "who decided this?" is how a magic number
#: ends up steering a derivation.
LEVEL_CEILING_DECLARED = "declared"
LEVEL_CEILING_CLASS_DEFAULT = "class_default"
LEVEL_CEILING_SENSITIVITY_DELTA = "sensitivity_delta"


def declared_level_ceiling_dbfs(target: Mapping[str, Any]) -> tuple[float, str]:
    """One target's effective-peak ceiling and where that number came from.

    * **absent** — ``LEVEL_CEILING_CLASS_DEFAULT``: no published level limit for
      this driver, exactly the no-level-intent the sensitivity derivation
      answers on the program path. The class default stands everywhere else.
    * **declared** — honoured verbatim, including a value equal to the class
      figure, and never clamped down to it; the one surviving bound is digital
      full scale, enforced where the value is parsed
      (``driver_safety._normalise_level_duration_limits``).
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
    *,
    program_admission: bool = False,
) -> tuple[FrequencyBand, float]:
    """The permitted band + maximum effective-peak ceiling for one
    driver target.

    Shared math with no authority of its own: admission re-derives and
    re-validates these same ceilings against each segment it plays.

    ``program_admission`` marks the proven protective-HP path. Callers whose
    excitation rides a graph carrying the driver's
    crossover high-pass by construction pass ``True``, so a high-frequency
    driver's ceiling derives from a low-frequency sibling's declared cap and the
    two declared sensitivities rather than sitting at the naked-tone class
    default; without them it refuses by name (ADR-0382). Every other caller
    defaults to ``False``.

    All but high-frequency roles start at ``MIN_DRIVER_TEST_FREQUENCY_HZ``; those
    start at ``max(MIN_DRIVER_TEST_FREQUENCY_HZ, hard_band[0], measurement_band[0])``,
    excluding ``measurement_band[0]`` only for proven-HP high-frequency roles.
    High-frequency and full-range roles end at
    ``min(MAX_DRIVER_TEST_FREQUENCY_HZ, AUDIO_BAND_TOP_HZ)``; other roles end at
    ``min(MAX_DRIVER_TEST_FREQUENCY_HZ, hard_band[1])``. The declared analysis
    window stays unchanged. See ADR-0328.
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
            if not program_admission:
                lower = max(lower, float(measurement_band[0]))
        if role in HIGH_FREQUENCY_ROLES and lower < float(measurement_band[0]):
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
    return permitted_band, driver_cap_dbfs(
        safety_profile, target_fingerprint, program_admission=program_admission,
    )[0]


def driver_cap_dbfs(
    safety_profile: Mapping[str, Any], target_fingerprint: str, *, program_admission: bool = False,
) -> tuple[float, str]:
    """One driver's maximum effective peak and its ``cap_source`` (ADR-0382).

    Declared or derived, else refused by name (ADR-0227 §9): only on the
    proven-HP path, and only for a high-frequency role that declares no level
    limit. A declared value is always respected as-is.
    """

    target = _target_for_request(safety_profile, target_fingerprint)
    cap, source = declared_level_ceiling_dbfs(target)
    role = str(target.get("role") or "")
    if not program_admission or role not in HIGH_FREQUENCY_ROLES or source == LEVEL_CEILING_DECLARED:
        return cap, source
    derived, anchor, anchor_cap = _derived_hf_ceiling_dbfs(safety_profile, role)
    if derived != cap:
        # The ANCHOR's cap source rides the line: a low-frequency sibling
        # declaring no level limit anchors at ITS class default, full scale.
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
    """The computed ``measurement_band_hz`` for one driver target.

    :func:`resolve_driver_excitation_ceilings` validates this field but does not
    return it: its answer is the DERIVED EXCITATION ceiling, which deliberately
    excludes ``measurement_band[1]``. Exposed separately for consumers that need
    the declared analysis WINDOW itself.

    Raises the SAME ``ExcitationSafetyPlanError(MEASUREMENT_INPUTS_INVALID)`` on the
    identical malformed-shape check, both reading the computed profile.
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
    """The manufacturer's PUBLISHED high-pass slope condition, or ``None``.

    The slope half of the pair whose frequency half is
    :func:`~jasper.active_speaker.driver_protection.declared_protection_highpass_floor_hz`.
    One parse site each, so the two halves of one declaration cannot disagree.

    The two halves read DIFFERENT fields, deliberately. The frequency half reads
    a lossless projection; the slope beside it is
    ``max(published, PROTECTION_SLOPE_FLOOR_DB_PER_OCTAVE)`` and so cannot tell
    a published 24 from a published 12 raised to 24. This reads the OWNER field
    (``recommended_highpass_slope_db_per_octave``), which a computed target
    carries only when the manufacturer actually published one — reading the
    projection instead made the topology gate refuse a DE250 at order 2 against
    a code figure B&C never published.

    Returns ``None`` rather than raising, unlike
    :func:`resolve_driver_measurement_band_hz`: that band bounds a program about
    to PLAY, so an unreadable one must stop the session.

    ``None`` means no published condition ON THE RECORD, from either of two
    causes: the maker prints no slope qualifier, or the profile predates the
    field (in which case no driver on that speaker has one until the next
    ``/sound/`` save). Both mean the same thing here — no published bound to
    apply, never a guessed default — so a caller must never read ``None`` as
    "the manufacturer publishes nothing".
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
