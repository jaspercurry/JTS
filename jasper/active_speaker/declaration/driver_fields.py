# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Shared driver fields and diagnostics."""

from __future__ import annotations

import math
from typing import Any, Collection, Mapping

from jasper.platform.json_fields import JsonFields, issue

# See ADR-0019: a changed topology is a disclosure.
BASELINE_TOPOLOGY_CHANGED = "active_baseline_topology_changed"


DRIVER_CLASSES: tuple[str, ...] = (
    "compression_horn",
    "soft_dome",
    "metal_dome",
    "beryllium_diamond_dome",
    "ribbon_amt",
    "unknown",
)

MANUAL_DRIVER_FIELDS = (
    "target_id", "role", "model", "manufacturer",
    "sensitivity_db_2v83_1m",
    "nominal_impedance_ohm",
    "driver_class",
    "radiating_diameter_mm",
    "gain_offset_db",
    "gain_offset_db_provenance",
    "recommended_highpass_hz",
    "recommended_highpass_slope_db_per_octave",
    "hard_excitation_band_hz",
    "measurement_band_hz",
    "required_protection_filters",
    "level_duration_limits",
    "cabinet",
    "usable_frequency_range_hz",
    "recommended_lowpass_hz",
    "fit_budget",
    "notes", "pad", "installation", "source",
)
# Stored drafts and replies to older prompts hold the last three; a read accepts them and drops them.
DRIVER_RESEARCH_FIELDS = frozenset(MANUAL_DRIVER_FIELDS) | {
    "sources", "unknowns", "field_provenance", "do_not_test_below_hz",
}
REIMPORT_RESEARCH = "; import the research again at /sound/speaker/ with the current prompt"
MINIMUM_CROSSOVER_LABEL = "Minimum crossover (Hz)"
#: What the page and a refusal call each typed value of a driver.
DRIVER_FIELD_LABELS = {
    "nominal_impedance_ohm": "Nominal impedance (ohms)",
    "sensitivity_db_2v83_1m": "Sensitivity (dB at 2.83 V / 1 m)",
    "recommended_highpass_hz": MINIMUM_CROSSOVER_LABEL,
    "recommended_highpass_slope_db_per_octave": "Minimum slope (dB/octave)",
    "recommended_lowpass_hz": "Maximum crossover (Hz)",
    "gain_offset_db": "Custom level trim (dB)",
}
CHOOSE_TWEETER_TYPE = 'Choose the "High-frequency driver type" in "2. Driver details"'
MANUAL_CANDIDATE_FIELDS = {
    "between_roles", "frequency_hz", "filter_type", "slope_db_per_octave",
    "confidence", "rationale", "warnings", "lower_polarity", "upper_polarity",
    "delay_ms", "delay_target_role", "source",
}


def blocker_issue(code: str, message: str) -> dict[str, str]:
    return issue("blocker", code, message)


def coerce_finite_float(value: Any) -> float | None:
    """Accept numeric strings and booleans; ``json_fields.finite_float`` refuses both."""

    try:
        out = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return out if math.isfinite(out) else None



class DriverFields(JsonFields):
    def _text(
        self, raw: Any, field_name: str, *, required: bool = False, max_chars: int = 240,
    ) -> str | None:
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            if required:
                raise self.error_type(f"{field_name} is required", code="field_required", field=field_name)
            return None
        if not isinstance(raw, str):
            raise self.error_type(f"{field_name} must be a string", code="field_not_string")
        return super().text(raw, field_name, max_length=max_chars)

    def _finite_float(self, raw: Any, field_name: str) -> float | None:
        if isinstance(raw, bool):
            raise self.error_type(f"{field_name} must be numeric", code="field_not_numeric")
        return self.optional_number(raw, field_name)

    def _positive_float(self, raw: Any, field_name: str) -> float | None:
        out = self._finite_float(raw, field_name)
        if out is not None and out <= 0:
            raise self.error_type(f"{field_name} must be more than 0", code="field_not_positive", field=field_name)
        return out

    def _sequence(self, raw: Any, field_name: str, *, limit: int | None = None) -> list[Any]:
        out = [] if raw is None else super().sequence(raw, field_name)
        if limit is not None and len(out) > limit:
            raise self.error_type(f"{field_name} must contain <= {limit} items", code="field_too_many_items")
        return out

    def _frequency_range(self, raw: Any, field_name: str) -> list[float] | None:
        if raw is None:
            return None
        values = self._sequence(raw, field_name, limit=2)
        if len(values) != 2:
            raise self.error_type(f"{field_name} must contain two values")
        low = self._positive_float(values[0], f"{field_name}[0]")
        high = self._positive_float(values[1], f"{field_name}[1]")
        if low is None or high is None or low >= high:
            raise self.error_type(f"{field_name} must be an increasing range")
        return [low, high]

    def _reject_unknown_keys(
        self, raw: Mapping[str, Any], field_name: str, allowed: Collection[str], remedy: str = "",
    ) -> None:
        unknown = sorted(str(key) for key in raw if key not in allowed)
        if unknown:
            raise self.error_type(
                f"{field_name} has unknown fields: {', '.join(unknown)}{remedy}",
                code="unknown_driver_fields",
            )


class MeasurementGraphRefused(ValueError):
    def __init__(self, reason: str, detail: Any) -> None:
        self.reason = reason
        self.detail = detail
        message = detail.get("message") if isinstance(detail, Mapping) else None
        super().__init__(message or f"{reason}: {detail}")

    @property
    def code(self) -> str:
        return self.reason
