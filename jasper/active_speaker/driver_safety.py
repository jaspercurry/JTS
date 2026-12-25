# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Driver research and the computed view of declared driver limits."""

from __future__ import annotations

import json
from functools import partial
from typing import Any, Mapping, Sequence

from jasper.platform.biquad import RESPONSE_NYQUIST_HZ
from jasper.platform.json_fields import CodedFieldError, finite_float, issue
from jasper.output.topology import OutputTopology, SpeakerChannel, SpeakerGroup

from ._common import (
    DriverFields,
    MANUAL_CANDIDATE_FIELDS,
    MANUAL_DRIVER_FIELDS,
    MINIMUM_CROSSOVER_LABEL,
    REIMPORT_RESEARCH,
    blocker_issue,
)
from .design_inputs import drivers_by_target, resolve_design_inputs
from .driver_pad import effective_sensitivity_db
from .driver_protection import (
    FULL_RANGE_ROLES,
    LOW_LIMIT_DECLARED,
    LOW_LIMIT_PLAUSIBILITY_FACTOR,
    apply_driver_low_limit,
    declared_protection_highpass_floor_hz,
    declared_protection_lowpass_ceiling_hz,
    driver_low_limit_plausibility_band_hz,
    driver_low_limit_plausible,
    resolve_driver_low_limit,
)
from .linearization_budget import normalise_fit_budget
from .measurement import active_driver_targets, measured_speaker_groups, physical_driver_target

DRIVER_RESEARCH_KIND = "jts_active_crossover_driver_research"
DRIVER_RESEARCH_RESULT_SCHEMA_VERSION = 2

DRIVER_SAFETY_PROFILE_KIND = "jts_active_speaker_driver_safety_profile"
DRIVER_SAFETY_PROFILE_SCHEMA_VERSION = 1

SUPPORTED_ENCLOSURE_KINDS = {
    "sealed",
    "vented",
    "passive_radiator",
    "open_baffle",
    "transmission_line",
    "unknown",
}
SUPPORTED_PROTECTION_KINDS = {"highpass", "lowpass"}


class DriverSafetyProfileError(CodedFieldError):
    """Raised when research or safety-profile input is malformed."""

    #: A refused manual row's own values, which a save from /sound/speaker/ would drop (#2902).
    declared: dict[str, Any] | None = None


_fields = DriverFields(DriverSafetyProfileError, length_limit_separator=" ")
_text = partial(_fields._text, max_chars=320)
_finite_float = _fields._finite_float
_positive_float = _fields._positive_float
_sequence = _fields._sequence
_frequency_range = _fields._frequency_range
_reject_unknown_keys = _fields._reject_unknown_keys


def _driver_research_channels(
    topology: OutputTopology,
) -> list[tuple[SpeakerGroup, SpeakerChannel]]:
    groups = measured_speaker_groups(topology)
    if groups:
        return [(group, channel) for group in groups for channel in group.channels]
    return [
        (group, channel)
        for group in topology.speaker_groups
        if group.mode == "full_range_passive"
        for channel in group.channels
        if channel.role == "full_range"
    ]


def driver_research_targets(topology: OutputTopology) -> list[dict[str, Any]]:
    """Describe researchable drivers using the measurement target contract."""

    return [
        physical_driver_target(topology, group, channel)
        for group, channel in _driver_research_channels(topology)
    ]


def _reject_bool_tree(value: Any, field_name: str) -> None:
    if isinstance(value, bool):
        raise DriverSafetyProfileError(f"{field_name} must not be boolean", code="field_boolean_forbidden")
    if isinstance(value, Mapping):
        for key, item in value.items():
            _reject_bool_tree(item, f"{field_name}.{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _reject_bool_tree(item, f"{field_name}[{index}]")


def _normalise_protection_filters(value: Any, field_name: str) -> list[dict[str, Any]]:
    filters: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, raw in enumerate(_sequence(value, field_name, limit=2)):
        prefix = f"{field_name}[{index}]"
        if not isinstance(raw, Mapping):
            raise DriverSafetyProfileError(f"{prefix} must be an object")
        kind = _text(raw.get("kind"), f"{prefix}.kind", required=True, max_chars=20)
        if kind not in SUPPORTED_PROTECTION_KINDS:
            raise DriverSafetyProfileError(f"{prefix}.kind must be highpass or lowpass")
        if kind in seen:
            raise DriverSafetyProfileError(
                f"{field_name} may contain only one {kind} requirement"
            )
        seen.add(kind)
        cutoff = _positive_float(raw.get("cutoff_hz"), f"{prefix}.cutoff_hz")
        slope = _positive_float(
            raw.get("minimum_slope_db_per_octave"),
            f"{prefix}.minimum_slope_db_per_octave",
        )
        if cutoff is None or slope is None:
            # "Required but unpublished" has no encoding here and deliberately
            # gets none: under the best-estimate contract the honest answer is a
            # declared engineering estimate an operator can see and correct, not
            # a marker that leaves the driver unprotected-but-declared.
            raise DriverSafetyProfileError(
                f"{prefix} requires cutoff_hz and minimum_slope_db_per_octave; "
                "a required filter whose numbers are unpublished takes a "
                "best engineering estimate, not null",
                code="protection_filter_numbers_missing",
            )
        if slope > 96:
            raise DriverSafetyProfileError(
                f"{prefix}.minimum_slope_db_per_octave must be <= 96"
            )
        family = _text(
            raw.get("family_or_equivalent") or "equivalent_or_steeper",
            f"{prefix}.family_or_equivalent",
            max_chars=80,
        )
        if family != "equivalent_or_steeper":
            raise DriverSafetyProfileError(
                f"{prefix}.family_or_equivalent must be equivalent_or_steeper"
            )
        filters.append(
            {
                "kind": kind,
                "cutoff_hz": cutoff,
                "minimum_slope_db_per_octave": slope,
                "family_or_equivalent": family,
            }
        )
    return sorted(filters, key=lambda item: str(item["kind"]))


def _normalise_cabinet(value: Any, field_name: str, fix: str) -> dict[str, Any] | None:
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise DriverSafetyProfileError(f"{field_name} must be an object")
    # A cabinet holds no size: a driver's is its own radiating_diameter_mm (ADR-0384).
    # Stored drafts hold the last three keys; a read accepts them and drops them.
    _reject_unknown_keys(value, field_name, {"enclosure_kind", "radiator_count", "baffle_width_mm",
                                             "lf_reconstruction_capability"}, fix)
    enclosure = (
        _text(
            value.get("enclosure_kind") or "unknown",
            f"{field_name}.enclosure_kind",
            max_chars=40,
        )
        or "unknown"
    )
    if enclosure not in SUPPORTED_ENCLOSURE_KINDS:
        raise DriverSafetyProfileError(
            f"{field_name}.enclosure_kind is unsupported: {enclosure}"
        )
    return {"enclosure_kind": enclosure}


def _normalise_level_duration_limits(
    value: Any,
    field_name: str,
) -> dict[str, Any] | None:
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise DriverSafetyProfileError(f"{field_name} must be an object")
    peak = _finite_float(
        value.get("max_effective_peak_dbfs"),
        f"{field_name}.max_effective_peak_dbfs",
    )
    if peak is not None and peak > 0:
        raise DriverSafetyProfileError(
            f"{field_name}.max_effective_peak_dbfs must be <= 0"
        )
    duration = _positive_float(
        value.get("max_sweep_duration_s"),
        f"{field_name}.max_sweep_duration_s",
    )
    out = {
        "max_effective_peak_dbfs": peak,
        "max_sweep_duration_s": duration,
    }
    return {key: item for key, item in out.items() if item is not None} or None


def normalise_driver_safety_fields(
    value: Any,
    field_name: str,
    *,
    research: bool,
) -> dict[str, Any]:
    """Normalize the safety fields shared by research and visible settings."""

    if not isinstance(value, Mapping):
        raise DriverSafetyProfileError(f"{field_name} must be an object")
    out: dict[str, Any] = {}
    # The OWNER of this driver's low limit is parsed here, with the safety
    # fields rather than the advisory display ones: one parse site across the
    # design draft, the research result and the profile's manual settings.
    low_limit_hz = _positive_float(
        value.get("recommended_highpass_hz"),
        f"{field_name}.recommended_highpass_hz",
    )
    low_limit_slope = _positive_float(
        value.get("recommended_highpass_slope_db_per_octave"),
        f"{field_name}.recommended_highpass_slope_db_per_octave",
    )
    if low_limit_slope is not None:
        if low_limit_hz is None:
            raise DriverSafetyProfileError(
                f"{field_name}.recommended_highpass_slope_db_per_octave has no "
                "recommended_highpass_hz to condition"
            )
        if low_limit_slope > 96:
            raise DriverSafetyProfileError(
                f"{field_name}.recommended_highpass_slope_db_per_octave must be <= 96"
            )
    if low_limit_hz is not None:
        out["recommended_highpass_hz"] = low_limit_hz
    if low_limit_slope is not None:
        out["recommended_highpass_slope_db_per_octave"] = low_limit_slope
    for key in (
        "hard_excitation_band_hz",
        "measurement_band_hz",
    ):
        band = _frequency_range(value.get(key), f"{field_name}.{key}")
        if band is not None:
            out[key] = band
    if "required_protection_filters" in value:
        out["required_protection_filters"] = _normalise_protection_filters(
            value.get("required_protection_filters"),
            f"{field_name}.required_protection_filters",
        )
        # Without its owner another declaration or the style default binds, possibly below this high-pass (#2902).
        if low_limit_hz is None and declared_protection_highpass_floor_hz(out) is not None:
            fix = REIMPORT_RESEARCH if research else (
                f"; type its {MINIMUM_CROSSOVER_LABEL}, or remove the stored high-pass under "
                '"Details and custom settings", at /sound/speaker/')
            raise DriverSafetyProfileError(
                f"{field_name}.recommended_highpass_hz is missing for "
                f"{value.get('target_id') or value.get('role') or 'a driver'}, which declares a protective high-pass{fix}",
                code="recommended_highpass_missing",
            )
    if "fit_budget" in value:
        try:
            out["fit_budget"] = normalise_fit_budget(value["fit_budget"])
        except ValueError as exc:
            raise DriverSafetyProfileError(f"{field_name}.{exc}") from exc
    cabinet = _normalise_cabinet(
        value.get("cabinet"), f"{field_name}.cabinet",
        REIMPORT_RESEARCH if research else
        '; remove them under "Details and custom settings" at /sound/speaker/, then save')
    if cabinet is not None:
        out["cabinet"] = cabinet
    limits = _normalise_level_duration_limits(
        value.get("level_duration_limits"),
        f"{field_name}.level_duration_limits",
    )
    if limits is not None:
        out["level_duration_limits"] = limits
    if research:
        out["target_id"] = _text(
            value.get("target_id"),
            f"{field_name}.target_id",
            required=True,
            max_chars=160,
        )
    return out


def build_driver_research_context(
    topology: OutputTopology,
    operator_inputs: Mapping[str, Any],
    manual_settings: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Describe installed hardware, excluding prior tuning and protection limits."""

    channels = _driver_research_channels(topology)
    role_counts: dict[str, int] = {}
    for _, channel in channels:
        role_counts[channel.role] = role_counts.get(channel.role, 0) + 1
    target_models = operator_inputs.get("target_models")
    target_models = target_models if isinstance(target_models, Mapping) else {}
    targets: list[dict[str, Any]] = []
    for group, channel in channels:
        target_id = channel.target_id(group.id)
        role = channel.role
        model = target_models.get(target_id)
        if model in (None, "") and role_counts[role] == 1:
            model = operator_inputs.get(role)
        targets.append({
            "target_id": target_id,
            "role": role,
            "driver_style": channel.driver_style or "unspecified",
            "manufacturer_and_model": _text(
                model, f"operator_inputs.target_models.{target_id}", required=True, max_chars=160,
            ),
        })
    declared = drivers_by_target(manual_settings)
    for target in targets:
        driver = declared.get(target["target_id"], {})
        physical = {key: driver[key] for key in ("pad", "installation") if driver.get(key)}
        physical["pad"] = physical.get("pad", {"kind": "none"})
        enclosure = (driver.get("cabinet") or {}).get("enclosure_kind")
        if enclosure:
            physical["enclosure_kind"] = enclosure
        target["installation"] = physical
    return {
        "targets": targets,
        "build_notes": _text(
            operator_inputs.get("notes"), "operator_inputs.notes", max_chars=1000,
        ),
    }


def validate_research_result_binding(
    result: Mapping[str, Any],
    context: Mapping[str, Any],
) -> None:
    """Require every current target with its model, ignoring case and spacing."""

    expected = {
        target["target_id"]: target["manufacturer_and_model"]
        for target in context["targets"]
    }
    seen = set()
    for driver in result.get("drivers", []):
        target_id = driver.get("target_id")
        if target_id not in expected:
            raise DriverSafetyProfileError(
                f"driver_research names unknown target_id {target_id!r}", code="research_target_unknown"
            )
        models = [
            " ".join(model.split()).casefold()
            for model in (driver["model"], expected[target_id])
        ]
        if models[0] != models[1]:
            raise DriverSafetyProfileError(
                f"driver_research target {target_id!r} has model {driver['model']!r}; "
                f"the current model is {expected[target_id]!r}", code="research_model_mismatch"
            )
        seen.add(target_id)
    missing = expected.keys() - seen
    if missing:
        raise DriverSafetyProfileError(
            "driver_research is missing target_ids: " + ", ".join(sorted(missing)), code="research_targets_missing"
        )


# --- One implausible low limit, two authors, two answers ---------------------
#
# Declared values are the only refusing authority; class tables may prefill,
# disclose and serve as fallback, never refuse a declaration (ADR-0227 §1).
# The plausibility band is anchored on the class table, so it is split by
# AUTHOR:
#
#   * a RESEARCH REPLY outside the band is REFUSED at intake, below — an LLM
#     misreading a datasheet is not an operator's choice, and refusing at the
#     paste keeps the bad number from becoming a declaration;
#   * an OPERATOR-TYPED value outside it lands a loud warning that SAVES
#     (``_target_low_limit_warnings``).
#
# What protects the driver at a low declared figure lives elsewhere: the derived
# protective high-pass proved in the emitted graph, the absolute corner floor,
# the declared-floor gates, and the excitation level ceilings.


#: How much of a ``driver_style`` one diagnosis sentence may quote verbatim. The
#: style is FREE-FORM up to 80 characters while the longest style this build
#: registers is 23 (``horn_compression_driver``), so one more than that
#: ellipsizes only a value no table here describes.
_DIAGNOSIS_STYLE_MAX_CHARS = 24


def _ellipsised(text: str, max_chars: int) -> str:
    """``text`` shortened to ``max_chars``, marked so a reader sees it was cut."""

    if len(text) <= max_chars:
        return text
    if max_chars <= 3:
        return "..."[:max_chars]
    return text[: max_chars - 3] + "..."


def _low_limit_implausibility_diagnosis(
    *,
    role: Any,
    driver_style: Any,
    frequency_hz: float,
) -> str | None:
    """One sentence naming WHY a declared low limit is not believable, or None.

    Shared by both arms of the split above, so they cannot describe the same
    number differently. Diagnosis only — each arm appends its own action. The
    interpolated style is ellipsized (:data:`_DIAGNOSIS_STYLE_MAX_CHARS`)
    because it is operator free text, and the warning arm's message has a schema
    cap an 80-character style would blow.
    """

    band = driver_low_limit_plausibility_band_hz(role, driver_style=driver_style)
    if band is None or driver_low_limit_plausible(
        frequency_hz, role=role, driver_style=driver_style
    ):
        return None
    # The class anchor, recovered from the band rather than re-read from the
    # profile: the band IS that anchor divided and multiplied by the factor, so
    # this cannot quote a number the band edges disagree with.
    anchor_hz = band[0] * LOW_LIMIT_PLAUSIBILITY_FACTOR
    style = _ellipsised(
        str(driver_style or "").strip() or "undeclared",
        _DIAGNOSIS_STYLE_MAX_CHARS,
    )
    direction = "below" if float(frequency_hz) < band[0] else "above"
    # "(class default N Hz)" rather than a clause: the band already IS that
    # default divided and multiplied by the factor, and the characters saved are
    # the headroom the warning arm needs under its message cap.
    return (
        f"declared {float(frequency_hz):g} Hz is more than "
        f"{LOW_LIMIT_PLAUSIBILITY_FACTOR:g}x {direction} the {style} class "
        f"band of {band[0]:g}-{band[1]:g} Hz (class default {anchor_hz:g} Hz)"
    )


def validate_research_low_limit_plausibility(
    result: Mapping[str, Any],
    expected_request: Mapping[str, Any],
) -> None:
    """Refuse a research reply whose declared low limit is not believable.

    The REFUSING arm of the author split above, and the only one: this reads the
    pasted packet, never a saved declaration.
    """

    styles = {
        str(target.get("target_id") or ""): target.get("driver_style")
        for target in expected_request.get("targets", [])
        if isinstance(target, Mapping)
    }
    roles = {
        str(target.get("target_id") or ""): target.get("role")
        for target in expected_request.get("targets", [])
        if isinstance(target, Mapping)
    }
    for driver in result.get("drivers", []):
        if not isinstance(driver, Mapping):
            continue
        target_id = str(driver.get("target_id") or "")
        frequency = _positive_float(
            driver.get("recommended_highpass_hz"),
            f"driver_research.{target_id}.recommended_highpass_hz",
        )
        if frequency is None:
            continue
        diagnosis = _low_limit_implausibility_diagnosis(
            role=roles.get(target_id),
            driver_style=styles.get(target_id),
            frequency_hz=frequency,
        )
        if diagnosis is None:
            continue
        raise DriverSafetyProfileError(
            f"driver_research {target_id} recommended_highpass_hz is not "
            f"believable for its driver type: {diagnosis}. Ask again with the "
            "datasheet page for this driver, or enter the figure by hand under "
            "Advanced if you have read it yourself.",
            code="research_low_limit_implausible",
        )


def finalise_research_result(
    result: Mapping[str, Any],
    expected_request: Mapping[str, Any],
) -> dict[str, Any]:
    """Validate the reply against the current drivers."""

    validate_research_result_binding(result, expected_request)
    validate_research_low_limit_plausibility(result, expected_request)
    return dict(result)


# What a refused manual row lists, in declaration order; the stamps no driver card enters are left out.
_LISTED_ROW_FIELDS = tuple(key for key in MANUAL_DRIVER_FIELDS
                           if key not in ("target_id", "role", "source", "gain_offset_db_provenance"))


def _unplaced_row(
    index: int, row: Mapping[str, Any], role: str, outputs: Sequence[str], problem: str, code: str,
) -> DriverSafetyProfileError:
    """A row the page cannot place; its refusal carries the row's values so none is lost unseen (#2902)."""
    declared = {key: row[key] for key in _LISTED_ROW_FIELDS if row.get(key) is not None}
    listed = ", ".join(f"{key} {value:g}" if isinstance(value, (int, float)) and not isinstance(value, bool)
                       else f"{key} {json.dumps(value)}" for key, value in declared.items())
    card = (f"the {role} output's driver card" if len(outputs) == 1 else f"each {role} output's driver card"
            if outputs else "the driver card they belong to")
    error = DriverSafetyProfileError(
        f"manual_settings.drivers[{index}] ({role}{'; ' + listed if listed else ''}) {problem}: "
        + (f"enter these values in {card} at /sound/speaker/, then save details" if listed
           else "save details at /sound/speaker/ to drop it"),
        code=code,
    )
    error.declared = declared
    return error


def validate_manual_target_bindings(
    topology: OutputTopology,
    manual_settings: Mapping[str, Any] | None,
) -> None:
    """Refuse a driver row that does not name exactly one current physical target."""

    if not isinstance(manual_settings, Mapping):
        return
    targets = driver_research_targets(topology)
    by_id = {str(target["target_id"]): target for target in targets}
    by_role: dict[str, list[str]] = {}
    for physical_target in targets:
        by_role.setdefault(str(physical_target["role"]), []).append(str(physical_target["target_id"]))
    resolved_targets: set[str] = set()
    for index, driver in enumerate(manual_settings.get("drivers") or []):
        if not isinstance(driver, Mapping):
            raise DriverSafetyProfileError(
                f"manual_settings.drivers[{index}] must be an object"
            )
        role = str(_text(
            driver.get("role"),
            f"manual_settings.drivers[{index}].role",
            required=True,
            max_chars=40,
        ))
        target_id = _text(
            driver.get("target_id"),
            f"manual_settings.drivers[{index}].target_id",
            max_chars=160,
        )
        outputs = by_role.get(role, [])
        if not target_id:
            if not outputs:
                raise _unplaced_row(index, driver, role, outputs, f"names no output, and this layout has no {role} output",
                                    "manual_role_unknown")
            raise _unplaced_row(index, driver, role, outputs, "names no output", "manual_target_missing")
        target = by_id.get(target_id)
        if target is None:
            raise _unplaced_row(index, driver, role, outputs, f"names output {target_id}, which this layout does not have",
                                "manual_target_unknown")
        if role != target.get("role"):
            raise DriverSafetyProfileError(
                f"manual_settings.drivers[{index}] role does not match target_id",
                code="manual_target_role_mismatch",
            )
        if target_id in resolved_targets:
            raise _unplaced_row(index, driver, role, [target_id], f"names output {target_id} a second time",
                                "manual_target_bound_twice")
        resolved_targets.add(target_id)


def _normalise_profile_manual_settings(
    topology: OutputTopology,
    manual_settings: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    """Canonicalize direct safety-builder input before deriving authority."""

    if manual_settings is None:
        return None
    if not isinstance(manual_settings, Mapping):
        raise DriverSafetyProfileError("manual_settings must be an object")
    drivers: list[dict[str, Any]] = []
    for index, raw in enumerate(
        _sequence(
            manual_settings.get("drivers"),
            "manual_settings.drivers",
            limit=16,
        )
    ):
        field_name = f"manual_settings.drivers[{index}]"
        if not isinstance(raw, Mapping):
            raise DriverSafetyProfileError(f"{field_name} must be an object")
        driver: dict[str, Any] = {
            "role": _text(
                raw.get("role"),
                f"{field_name}.role",
                required=True,
                max_chars=40,
            ),
        }
        for key, max_chars in (("target_id", 160), ("model", 120), ("manufacturer", 120)):
            value = _text(raw.get(key), f"{field_name}.{key}", max_chars=max_chars)
            if value:
                driver[key] = value
        driver.update(
            normalise_driver_safety_fields(
                raw,
                field_name,
                research=False,
            )
        )
        # The beaming and near-field readers take the stored value as it is.
        _positive_float(raw.get("radiating_diameter_mm"), f"{field_name}.radiating_diameter_mm")
        # Validated where the declaration is saved; the tweeter cap derivation reads them (ADR-0227 §9).
        driver.update({key: raw[key] for key in ("sensitivity_db_2v83_1m", "pad") if raw.get(key) is not None})
        drivers.append(driver)
    for index, raw_candidate in enumerate(
        _sequence(
            manual_settings.get("crossover_candidates"),
            "manual_settings.crossover_candidates",
            limit=16,
        )
    ):
        field_name = f"manual_settings.crossover_candidates[{index}]"
        if not isinstance(raw_candidate, Mapping):
            raise DriverSafetyProfileError(f"{field_name} must be an object")
        _reject_unknown_keys(raw_candidate, field_name, MANUAL_CANDIDATE_FIELDS)
        _reject_bool_tree(raw_candidate, field_name)
    # The raw rows, so a refusal lists every value the row declares.
    validate_manual_target_bindings(topology, manual_settings)
    return {"drivers": drivers, "crossover_candidates": []}


def _band_subset(inner: Sequence[float], outer: Sequence[float]) -> bool:
    return inner[0] >= outer[0] and inner[1] <= outer[1]


def _target_issues(target: Mapping[str, Any]) -> list[str]:
    reasons: list[str] = []
    role = str(target.get("role") or "driver")
    target_id = str(target.get("target_id") or role)
    hard = target.get("hard_excitation_band_hz")
    measurement = target.get("measurement_band_hz")
    # A full-range target declares nothing it does not want to (ADR-0485).
    if role not in FULL_RANGE_ROLES:
        if target.get("target_values_binding") == "missing":
            reasons.append(f"{target_id}:target_specific_values_missing")
        if not target.get("model"):
            reasons.append(f"{role}:model_missing")
        if not isinstance(hard, list):
            reasons.append(f"{role}:hard_excitation_band_missing")
        if not isinstance(measurement, list):
            reasons.append(f"{role}:measurement_band_missing")
        limits = target.get("level_duration_limits")
        # ``max_effective_peak_dbfs`` is deliberately NOT required: most makers
        # publish no level limit, and its ABSENCE is how a target says so —
        # ``resolve_driver_excitation_ceilings`` reads that as the delegation the
        # sensitivity derivation answers.
        if not isinstance(limits, Mapping):
            reasons.append(f"{role}:level_duration_limits_missing")
        elif limits.get("max_sweep_duration_s") is None:
            reasons.append(f"{role}:max_sweep_duration_s_missing")
    if isinstance(hard, list) and isinstance(measurement, list):
        if not _band_subset(measurement, hard):
            reasons.append(f"{role}:measurement_band_outside_hard_band")
    filters = target.get("required_protection_filters")
    filters = filters if isinstance(filters, list) else []
    kinds = {str(item.get("kind")) for item in filters if isinstance(item, Mapping)}
    if role == "tweeter" and "highpass" not in kinds:
        reasons.append("tweeter:required_highpass_missing")
    if role == "mid":
        if "highpass" not in kinds:
            reasons.append("mid:required_highpass_missing")
        if "lowpass" not in kinds:
            reasons.append("mid:required_lowpass_missing")
    if isinstance(hard, list):
        for item in filters:
            if not isinstance(item, Mapping):
                continue
            cutoff = float(item["cutoff_hz"])
            if not hard[0] <= cutoff <= hard[1]:
                reasons.append(f"{role}:{item.get('kind')}_cutoff_outside_hard_band")
    # No class-table veto here: a saved declaration is operator-authored, so an
    # implausible low limit is a loud warning (``_target_low_limit_warnings``)
    # and the refusing arm is the research-reply intake,
    # ``validate_research_low_limit_plausibility``.
    return reasons


def _target_low_limit_warnings(target: Mapping[str, Any]) -> list[dict[str, str]]:
    """Disclose an implausible declared low limit."""

    role = str(target.get("role") or "")
    style = target.get("driver_style")
    low_limit = resolve_driver_low_limit(target, role=role, driver_style=style)
    if low_limit is None:
        return []
    if _low_limit_implausibility_diagnosis(
        role=role, driver_style=style, frequency_hz=low_limit.frequency_hz,
    ) is None:
        return []
    return [issue("warning", f"{role}:low_limit_implausible_for_style",
                  f"{target['target_id']}: " + _ISSUE_MESSAGES["low_limit_implausible_for_style"])]


_ISSUE_MESSAGES = {
    "target_specific_values_missing": "Enter the driver values for this output.",
    "model_missing": "Enter the driver's model.",
    "hard_excitation_band_missing": "Set the driver's hard excitation frequency range.",
    "measurement_band_missing": "Set the driver's measurement frequency range.",
    "level_duration_limits_missing": "Set the driver's maximum sweep duration.",
    "max_sweep_duration_s_missing": "Set the driver's maximum sweep duration.",
    "measurement_band_outside_hard_band": "Keep the measurement range inside the hard excitation range.",
    "required_highpass_missing": "Declare the {role}'s minimum crossover frequency.",
    "required_lowpass_missing": "Declare the {role}'s protective low-pass frequency.",
    "highpass_cutoff_outside_hard_band": "Keep the high-pass frequency inside the hard excitation range.",
    "lowpass_cutoff_outside_hard_band": "Keep the low-pass frequency inside the hard excitation range.",
    "low_limit_implausible_for_style": "Check the minimum crossover frequency and driver type against the datasheet.",
}


def compute_driver_safety_profile(
    topology: OutputTopology,
    manual_settings: Mapping[str, Any] | None,
    driver_research: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Compute limits and issues from the current declaration."""
    manual_settings = _normalise_profile_manual_settings(topology, manual_settings)
    manual_by_target = drivers_by_target(resolve_design_inputs(topology, manual_settings, driver_research))
    physical_targets = active_driver_targets(topology)
    driver_styles = {
        channel.target_id(group.id): channel.driver_style
        for group in topology.speaker_groups
        for channel in group.channels
        if channel.driver_style
    }
    targets: list[dict[str, Any]] = []
    issues: list[dict[str, str]] = []
    for physical in physical_targets:
        target_id = str(physical["target_id"])
        role = str(physical["role"])
        visible = manual_by_target.get(target_id, {})
        style = driver_styles.get(target_id) or "unspecified"
        low_limit = resolve_driver_low_limit(visible, role=role, driver_style=style)
        derived = apply_driver_low_limit(visible, role=role, driver_style=style)
        declared_limit = (
            low_limit
            if low_limit is not None and low_limit.provenance == LOW_LIMIT_DECLARED
            else None
        )
        entry: dict[str, Any] = {
            "target_id": target_id,
            "target_fingerprint": str(physical["target_fingerprint"]),
            "speaker_group_id": str(physical["speaker_group_id"]),
            "speaker_group_mode": str(physical["speaker_group_mode"]),
            "role": role,
            "driver_style": style,
            "target_values_binding": "explicit_target" if target_id in manual_by_target else "missing",
            "physical_output_index": physical.get("output_index"),
            "model": visible.get("model"),
            "manufacturer": visible.get("manufacturer"),
            # The low limit's OWNER travels with its projections, so a reader
            # can tell the manufacturer's declaration from what this build
            # derived FROM it — the derived slope is
            # ``max(published, PROTECTION_SLOPE_FLOOR_DB_PER_OCTAVE)`` and no
            # reader could unmix the two otherwise.
            #
            # DECLARED provenance only: a style-default limit resolves too, and
            # returning it would promote a code figure into a field meaning
            # "the manufacturer published this". The pair travels together — a
            # slope needs a frequency to condition, and a target holding one
            # half would disagree with itself.
            "recommended_highpass_hz": (
                declared_limit.frequency_hz if declared_limit is not None else None
            ),
            "recommended_highpass_slope_db_per_octave": (
                declared_limit.slope_db_per_octave
                if declared_limit is not None
                else None
            ),
            "hard_excitation_band_hz": derived.get("hard_excitation_band_hz"),
            "required_protection_filters": derived.get(
                "required_protection_filters", []
            ),
            "measurement_band_hz": derived.get("measurement_band_hz"),
            "level_duration_limits": visible.get("level_duration_limits", {}),
            "effective_sensitivity_db_2v83_1m": effective_sensitivity_db(
                finite_float(visible.get("sensitivity_db_2v83_1m")), visible.get("pad"),
            ),
            "fit_budget": visible.get("fit_budget"),
            "cabinet": visible.get("cabinet") or {"enclosure_kind": "unknown"},
            "authority": "operator_visible_values",
        }
        entry = {
            key: value
            for key, value in entry.items()
            if value not in (None, {}, []) or key == "required_protection_filters"
        }
        target_issues = [blocker_issue(
            code, f"{target_id}: " + _ISSUE_MESSAGES[code.rsplit(":", 1)[-1]].format(role=role),
        ) for code in _target_issues(entry)]
        target_issues.extend(_target_low_limit_warnings(entry))
        issues.extend({"target_id": target_id, **item} for item in target_issues)
        targets.append(entry)
    return {
        "artifact_schema_version": DRIVER_SAFETY_PROFILE_SCHEMA_VERSION,
        "kind": DRIVER_SAFETY_PROFILE_KIND,
        "topology_id": topology.topology_id,
        "targets": targets,
        "issues": issues,
        "authority": "operator_visible_values",
    }


def driver_floor_issues(profile: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Apply needs only driver floors; measurement needs every input (ADR-0323 §2)."""
    return [issue for issue in profile.get("issues", []) if issue["code"] in {
        "tweeter:required_highpass_missing", "mid:required_highpass_missing",
        "mid:required_lowpass_missing",
    }]


def driver_passbands_from_safety_profile(
    profile: Any,
) -> dict[str, tuple[float, float]]:
    """Each role's own declared band, from the confirmed driver-safety profile.

    ``measurement_band_hz`` (the driver's published response range) narrowed by
    the declared protective high-pass and low-pass, then clamped at Nyquist.
    An undeclared protection edge is not invented (the published lower edge
    stands). One chain drives every target of a role, so the role's band is the
    band all its targets share (ADR-0462). A role with a target that has no
    readable band, or whose shared edges cross, is OMITTED rather than guessed.
    """
    targets = profile.get("targets") if isinstance(profile, Mapping) else None
    if not isinstance(targets, Sequence) or isinstance(targets, (str, bytes)):
        return {}
    out: dict[str, tuple[float, float] | None] = {}
    for target in targets:
        if not isinstance(target, Mapping):
            continue
        role = target.get("role")
        if not isinstance(role, str) or not role.strip():
            continue
        role = role.strip()
        band = target.get("measurement_band_hz")
        if not isinstance(band, Sequence) or isinstance(band, (str, bytes)) or len(band) != 2:
            out[role] = None
            continue
        lo, hi = finite_float(band[0]), finite_float(band[1])
        if lo is None or hi is None or not 0.0 < lo < hi:
            out[role] = None
            continue
        floor = declared_protection_highpass_floor_hz(target)
        if floor is not None and floor > lo:
            lo = floor
        ceiling = declared_protection_lowpass_ceiling_hz(target)
        if ceiling is not None and ceiling < hi:
            hi = ceiling
        # A declared band is a datasheet fact and the evaluator's is arithmetic: a
        # supertweeter published to 40 kHz is honest, but a bound past Nyquist is
        # aliased. The edge is clamped, never dropped, and the packet publishes it.
        hi = min(hi, RESPONSE_NYQUIST_HZ)
        if role in out:
            shared = out[role]
            if shared is None:
                continue
            lo, hi = max(lo, shared[0]), min(hi, shared[1])
        out[role] = (lo, hi) if 0.0 < lo < hi else None
    return {role: band for role, band in out.items() if band is not None}
