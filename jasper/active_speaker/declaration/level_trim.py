# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Pure attenuation-only per-driver level trims."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from jasper.active_speaker.declaration.driver_fields import coerce_finite_float
from jasper.active_speaker.declaration.driver_pad import effective_sensitivity_db
from jasper.platform.driver_gain import DRIVER_TRIM_MIN_DB
from jasper.platform.json_fields import issue

#: The provenance of a trim that no person typed: a save kept it when the values that gave it went (``replaced_driver.py``).
KEPT_TRIM = "kept"


def declared_driver_gains(
    roles: Sequence[str], drivers: Mapping[str, Any],
) -> tuple[dict[str, float], dict[str, str], dict[str, float], list[dict[str, str]]]:
    """Resolve explicit offsets and pad-adjusted sensitivity trims."""
    gains: dict[str, float] = {}
    provenance: dict[str, str] = {}
    sensitivities: dict[str, float] = {}
    issues: list[dict[str, str]] = []
    for role in roles:
        driver = drivers.get(role)
        if not isinstance(driver, Mapping):
            continue
        sensitivity = effective_sensitivity_db(coerce_finite_float(driver.get("sensitivity_db_2v83_1m")), driver.get("pad"))
        if sensitivity is not None:
            sensitivities[role] = sensitivity
        gain = coerce_finite_float(driver.get("gain_offset_db"))
        if gain is None:
            continue
        if gain > 0:
            issues.append(issue("warning", "positive_driver_gain_ignored", f"positive gain for {role} was ignored; baseline gains only attenuate"))
            gain = 0.0
        if gain < DRIVER_TRIM_MIN_DB:
            issues.append(issue("warning", "driver_gain_clamped", f"gain for {role} was clamped to {DRIVER_TRIM_MIN_DB:g} dB"))
            gain = DRIVER_TRIM_MIN_DB
        source = str(driver.get("gain_offset_db_provenance") or "").strip()
        # Missing provenance preserves an operator's deliberate attenuation.
        provenance[role] = source if source in {"research_estimate", "sensitivity_estimate", KEPT_TRIM} else "operator_pinned"
        gains[role] = gain
    datasheet: dict[str, float] = {}
    if len(sensitivities) >= 2:
        reference_db = min(sensitivities.values())
        for role, sensitivity in sensitivities.items():
            trim = reference_db - sensitivity
            # The driver without a sensitivity can be the least sensitive one.
            if provenance.get(role) == KEPT_TRIM and len(sensitivities) < len(roles) and gains[role] < trim:
                continue
            if provenance.get(role) != "operator_pinned":
                gains.pop(role, None)
                provenance[role] = "sensitivity_estimate"
                if trim < -0.05:
                    datasheet[role] = max(round(trim, 1), DRIVER_TRIM_MIN_DB)
    return {**dict.fromkeys(roles, 0.0), **datasheet, **gains}, provenance, datasheet, issues
