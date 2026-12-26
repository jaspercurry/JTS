# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Build a no-audio active-speaker crossover preview."""

from __future__ import annotations

import math
from typing import Any, Mapping

from jasper.active_speaker.declaration.draft_inputs import resolved_draft_inputs
from jasper.active_speaker.declaration.driver_fields import CHOOSE_TWEETER_TYPE
from jasper.active_speaker.declaration.driver_protection import (
    LOW_LIMIT_DECLARED, PROTECTION_SLOPE_FLOOR_DB_PER_OCTAVE, apply_driver_low_limit,
    declared_protection_highpass_floor_hz, driver_protection_profile, format_protection_hz,
    protection_highpass_floor_satisfied, resolve_driver_low_limit,
)
from jasper.output.speaker_layout import ADJACENT_PAIRS_BY_MAIN_MODE
from jasper.output.topology import OutputTopology, OutputTopologyError
from jasper.platform.json_fields import as_float, issue as _issue

CROSSOVER_PREVIEW_KIND = "jts_active_speaker_crossover_preview"
#: What a candidate that declares no filter/slope is previewed and compiled as. Both are members of the compiler's own
#: vocabulary.
DEFAULT_FILTER_TYPE = "Linkwitz-Riley"
DEFAULT_SLOPE_DB_PER_OCTAVE = 24.0


def _as_mapping(raw: Any) -> Mapping[str, Any] | None:
    return raw if isinstance(raw, Mapping) else None


def _finite_positive(value: Any) -> float | None:
    out = as_float(value)
    return out if out is not None and math.isfinite(out) and out > 0 else None


def _driver_map(
    research: Mapping[str, Any] | None,
) -> tuple[dict[str, Mapping[str, Any]], list[dict[str, str]]]:
    drivers: dict[str, Mapping[str, Any]] = {}
    issues: list[dict[str, str]] = []
    for item in research.get("drivers", []) if research else []:
        driver = _as_mapping(item)
        role = driver.get("role") if driver else None
        if not isinstance(role, str) or not role:
            continue
        if role in drivers:
            issues.append(
                _issue(
                    "warning",
                    "duplicate_driver_research_role",
                    (
                        f"multiple driver research entries were provided for {role}; "
                        "using the first"
                    ),
                )
            )
            continue
        drivers[role] = driver
    return drivers, issues


def _candidate_key(candidate: Mapping[str, Any]) -> frozenset[str]:
    roles = candidate.get("between_roles")
    if not isinstance(roles, list):
        return frozenset()
    return frozenset(role for role in roles if isinstance(role, str))


def _candidate_map(research: Mapping[str, Any] | None) -> dict[frozenset[str], Mapping[str, Any]]:
    return {_candidate_key(candidate): candidate
            for candidate in (research or {}).get("crossover_candidates", [])}


def _merged_design_inputs(design_draft: Mapping[str, Any]) -> Mapping[str, Any] | None:
    if not design_draft.get("topology") or not (design_draft.get("driver_research") or design_draft.get("manual_settings")):
        return None
    return resolved_draft_inputs(design_draft)


def _range_ceiling(driver: Mapping[str, Any] | None) -> float | None:
    if not driver:
        return None
    raw = driver.get("usable_frequency_range_hz")
    if isinstance(raw, list) and len(raw) >= 2:
        return _finite_positive(raw[1])
    return None


def _driver_style_for_role(topology: OutputTopology, role: str) -> str | None:
    for group in topology.speaker_groups:
        for channel in group.channels:
            if channel.role == role and channel.driver_style:
                return str(channel.driver_style)
    return None


# A corner below the declared protection floor is DISCLOSED here and REFUSED at
# apply (#2491): ``declaration.crossover.assert_crossover_honours_declared_floor``
# and the baseline emit gate.


def _filter_type(candidate: Mapping[str, Any]) -> str:
    raw = candidate.get("filter_type")
    if isinstance(raw, str) and raw.strip():
        return " ".join(raw.split())[:80]
    return DEFAULT_FILTER_TYPE


def _slope(candidate: Mapping[str, Any]) -> float:
    return (
        _finite_positive(candidate.get("slope_db_per_octave"))
        or DEFAULT_SLOPE_DB_PER_OCTAVE
    )


def _build_crossover(
    *,
    topology: OutputTopology,
    lower_role: str,
    upper_role: str,
    drivers: Mapping[str, Mapping[str, Any]],
    candidates: Mapping[frozenset[str], Mapping[str, Any]],
) -> dict[str, Any]:
    issues: list[dict[str, str]] = []
    lower_driver = drivers.get(lower_role)
    upper_driver = drivers.get(upper_role)
    if lower_driver is None:
        issues.append(
            _issue(
                "blocker",
                "lower_driver_research_missing",
                f'The {lower_role} has no values. Load its research, or type them in "2. Driver details".',
            )
        )
    if upper_driver is None:
        issues.append(
            _issue(
                "blocker",
                "upper_driver_research_missing",
                f'The {upper_role} has no values. Load its research, or type them in "2. Driver details".',
            )
        )

    candidate = candidates.get(frozenset((lower_role, upper_role)))
    candidate_frequency = (
        _finite_positive(candidate.get("frequency_hz")) if candidate else None
    )
    if candidate is None:
        issues.append(
            _issue(
                "blocker",
                "crossover_candidate_missing",
                f"The research gave no crossover for {lower_role} / {upper_role}. "
                "Ask the research assistant for one, then paste the result again.",
            )
        )
    elif candidate_frequency is None:
        issues.append(
            _issue(
                "blocker",
                "crossover_candidate_frequency_missing",
                f"The crossover for {lower_role} / {upper_role} has no frequency. "
                "Ask the research assistant for one, then paste the result again.",
            )
        )

    proposed_frequency = candidate_frequency
    # Preview stays advisory, but a silent "ready" on a design the apply gate must refuse is a dishonest green, so the
    # conflict is named here (#2491). Scoped to the tweeter: the role the apply gate refuses on.
    protection_floor = (
        declared_protection_highpass_floor_hz(upper_driver)
        if upper_role == "tweeter"
        else None
    )
    if proposed_frequency is not None and not protection_highpass_floor_satisfied(
        highpass_hz=proposed_frequency,
        floor_hz=protection_floor,
    ):
        issues.append(
            _issue(
                "warning",
                "crossover_below_declared_protection_floor",
                f"This crossover of {format_protection_hz(proposed_frequency)} is below the {upper_role}'s minimum "
                f"crossover of {format_protection_hz(protection_floor)}, so the speaker will refuse it.",
            )
        )
    # Disclose, never refuse (#2603): a declared low limit BELOW its style's class default is legal and wins. Never
    # fires for a defaulted limit.
    upper_style = _driver_style_for_role(topology, upper_role)
    upper_limit = resolve_driver_low_limit(
        upper_driver, role=upper_role, driver_style=upper_style
    )
    style_default_hz = driver_protection_profile(
        upper_role, driver_style=upper_style
    ).min_highpass_hz
    if (
        upper_limit is not None
        and upper_limit.provenance == LOW_LIMIT_DECLARED
        and style_default_hz is not None
        and upper_limit.frequency_hz < style_default_hz
    ):
        issues.append(
            _issue(
                "warning",
                "low_limit_below_style_default",
                f"JTS cannot check the {upper_role}'s minimum crossover of "
                f"{format_protection_hz(upper_limit.frequency_hz)} without its type. {CHOOSE_TWEETER_TYPE}"
                if upper_style is None else
                f"The {upper_role}'s minimum crossover of {format_protection_hz(upper_limit.frequency_hz)} is below "
                f"the {format_protection_hz(style_default_hz)} default for its type. "
                "Check that it is the maker's published figure.",
            )
        )
    ceiling = _range_ceiling(lower_driver)
    if proposed_frequency is not None and ceiling is not None and proposed_frequency > ceiling:
        issues.append(
            _issue(
                "warning",
                "crossover_frequency_above_lower_driver_range",
                f"This crossover is above the {lower_role}'s usable range, which ends at {round(ceiling)} Hz.",
            )
        )

    # The same number the round discloses against (``TopologyPrescription.recommended_slope_db_per_octave``).
    slope = _slope(candidate or {})
    if upper_role == "tweeter" and slope < PROTECTION_SLOPE_FLOOR_DB_PER_OCTAVE:
        issues.append(
            _issue(
                "warning",
                "tweeter_slope_below_recommended_floor",
                "The crossover slope is below the "
                f"{PROTECTION_SLOPE_FLOOR_DB_PER_OCTAVE:g} dB per octave recommended for a tweeter.",
            )
        )
    confidence = str((candidate or {}).get("confidence") or "unknown")
    if confidence in {"low", "unknown"}:
        issues.append(
            _issue(
                "warning",
                "crossover_candidate_low_confidence",
                f"{lower_role}/{upper_role} crossover confidence is {confidence}",
            )
        )
    warnings = (candidate or {}).get("warnings", [])
    if isinstance(warnings, list):
        for warning in warnings[:4]:
            if isinstance(warning, str) and warning.strip():
                issues.append(
                    _issue(
                        "warning",
                        "research_candidate_warning",
                        " ".join(warning.split())[:240],
                    )
                )

    # The candidate's polarities describe ``candidate["between_roles"]`` in ITS order, which the frozenset lookup
    # above loses: realign to (lower_role, upper_role), or a reversed candidate would swap which driver gets inverted.
    lower_polarity: str | None = None
    upper_polarity: str | None = None
    delay_ms: float | None = None
    delay_target_role: str | None = None
    if candidate is not None:
        candidate_between = candidate.get("between_roles")
        if candidate_between == [lower_role, upper_role]:
            lower_polarity = candidate.get("lower_polarity")
            upper_polarity = candidate.get("upper_polarity")
        elif candidate_between == [upper_role, lower_role]:
            lower_polarity = candidate.get("upper_polarity")
            upper_polarity = candidate.get("lower_polarity")
        delay_ms = candidate.get("delay_ms")
        delay_target_role = candidate.get("delay_target_role")

    declared = {"lower_polarity": lower_polarity, "upper_polarity": upper_polarity, "delay_ms": delay_ms,
                "delay_target_role": delay_target_role}
    return {
        "between_roles": [lower_role, upper_role],
        "status": "blocked" if any(issue["severity"] == "blocker" for issue in issues) else "ready_for_review",
        "proposed_frequency_hz": round(proposed_frequency, 2) if proposed_frequency is not None else None,
        "filter_type": _filter_type(candidate or {}), "slope_db_per_octave": slope,
        **{key: value for key, value in declared.items() if value is not None},
        "declared_protection_floor_hz": round(protection_floor, 2) if protection_floor is not None else None,
        "issues": issues,
    }


def build_crossover_preview(
    design_draft: Mapping[str, Any],
) -> dict[str, Any]:
    issues: list[dict[str, str]] = []
    topology: OutputTopology | None = None
    topology_raw = _as_mapping(design_draft.get("topology"))
    if not topology_raw:
        issues.append(
            _issue(
                "blocker",
                "design_draft_topology_missing",
                "design draft has no topology",
            )
        )
    else:
        try:
            topology = OutputTopology.from_mapping(topology_raw)
        except OutputTopologyError as exc:
            issues.append(
                _issue(
                    "blocker",
                    "design_draft_topology_invalid",
                    f"saved topology is invalid: {exc}",
                )
            )

    draft_status = str(design_draft.get("status") or "unknown")
    if draft_status in {"not_saved", "unreadable"}:
        issues.append(
            _issue(
                "blocker",
                "design_draft_not_ready",
                "save a readable speaker design draft for a crossover preview",
            )
        )
    elif draft_status == "needs_research":
        issues.append(
            _issue(
                "blocker",
                "design_draft_needs_research",
                "driver research is required for a crossover preview",
            )
        )

    design_inputs = _merged_design_inputs(design_draft)
    if design_inputs is None:
        issues.append(
            _issue(
                "blocker",
                "driver_research_missing",
                "crossover settings are not saved",
            )
        )
    primary_inputs = {"drivers": [driver for driver in (design_inputs or {}).get("drivers", [])
                                  if not str(driver.get("target_id", "")).endswith(":rear")]}
    drivers, driver_issues = _driver_map(primary_inputs)
    issues.extend(driver_issues)
    if topology is not None:
        # Stamped before the per-crossover checks read a floor and before ``preview["drivers"]`` is frozen:
        # ``preset_binding`` compiles the preset from that payload, so the emitted graph, the load gate and this page
        # agree on where each driver stops (#2603).
        drivers = {
            role: apply_driver_low_limit(
                driver,
                role=role,
                driver_style=_driver_style_for_role(topology, role),
            )
            for role, driver in drivers.items()
        }
    candidates = _candidate_map(design_inputs)

    groups: list[dict[str, Any]] = []
    active_crossover_count = 0
    if topology is not None:
        for blocker in topology.evaluation().get("blockers", []):
            if isinstance(blocker, Mapping):
                issues.append(
                    _issue(
                        "blocker",
                        str(blocker.get("code") or "output_topology_blocker"),
                        str(blocker.get("message") or "output topology is blocked"),
                    )
                )
        for group in topology.speaker_groups:
            pairs = ADJACENT_PAIRS_BY_MAIN_MODE.get(group.mode, ())
            if not pairs:
                continue
            group_drivers = {
                driver["role"]: apply_driver_low_limit(
                    driver, role=driver["role"],
                    driver_style=_driver_style_for_role(topology, driver["role"]),
                )
                for driver in (design_inputs or {}).get("drivers", [])
                if any(driver["target_id"] == channel.target_id(group.id)
                       for channel in group.channels if channel.output_variant != "rear")
            }
            crossovers = [
                _build_crossover(
                    topology=topology,
                    lower_role=lower_role,
                    upper_role=upper_role,
                    drivers=group_drivers,
                    candidates=candidates,
                )
                for lower_role, upper_role in pairs
            ]
            active_crossover_count += len(crossovers)
            groups.append({
                "group_id": group.id,
                "kind": group.kind,
                "mode": group.mode,
                "crossovers": crossovers,
            })

    if topology is not None and active_crossover_count == 0:
        issues.append(
            _issue(
                "warning",
                "active_crossover_not_applicable",
                "saved output topology has no active 2-way or 3-way speaker groups",
            )
        )

    crossover_issues = [
        issue
        for group in groups
        for crossover in group["crossovers"]
        for issue in crossover["issues"]
    ]
    all_issues = issues + crossover_issues
    status = ("blocked" if any(issue["severity"] == "blocker" for issue in all_issues) else
              "not_applicable" if active_crossover_count == 0 else "ready")
    return {
        "kind": CROSSOVER_PREVIEW_KIND,
        "status": status,
        "source": {"topology_id": topology.topology_id if topology else None},
        "drivers": {role: dict(driver) for role, driver in drivers.items()},
        "groups": groups,
        "issues": all_issues,
    }
