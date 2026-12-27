# SPDX-FileCopyrightText: 2026 Jasper Curry
# SPDX-License-Identifier: Apache-2.0

"""Optional installed-hardware facts; no DSP authority."""

from __future__ import annotations

from typing import Any

from jasper.platform.json_fields import CodedFieldError, JsonFields

INSTALLATION_FIELDS: dict[str, dict[str, Any]] = {
    "horn_model": {"label": "Horn or waveguide", "type": "text"},
    "coil_wiring": {"label": "Voice-coil wiring", "type": "text"},
    "amplifier_model": {"label": "Amplifier model", "type": "text"},
    "amplifier_gain_control": {"label": "Amplifier gain control", "type": "text"},
    "supply_voltage_v": {"label": "Power supply (V)", "type": "number"},
    "supply_current_a": {"label": "Power supply rating (A)", "type": "number"},
    "net_volume_l": {"label": "Internal air volume (litres)", "type": "number"},
    "passive_radiator_model": {"label": "Passive radiator model", "type": "text", "enclosure": "passive_radiator"},
    "passive_radiator_count": {"label": "Number of passive radiators", "type": "number", "integer": True, "enclosure": "passive_radiator"},
    "passive_radiator_added_mass_g": {"label": "Added weight per passive radiator (g)", "type": "number", "allow_zero": True, "enclosure": "passive_radiator"},
    "port_area_cm2": {"label": "Total port opening area (cm²)", "type": "number", "enclosure": "vented"},
    "port_length_cm": {"label": "Port length (cm)", "type": "number", "enclosure": "vented"},
}
_FIELDS = JsonFields(CodedFieldError)


def normalise_installation(raw: Any, field_name: str = "installation") -> dict[str, Any] | None:
    if raw is None:
        return None
    raw = _FIELDS.mapping(raw, "installation")
    if set(raw) - INSTALLATION_FIELDS.keys():
        raise CodedFieldError("installation has unknown fields", code="unknown_installation_fields")
    result: dict[str, Any] = {}
    for key, spec in INSTALLATION_FIELDS.items():
        value = raw.get(key)
        if value is None or value == "":
            continue
        path = f"{field_name}.{key}"
        if spec["type"] == "text":
            result[key] = _FIELDS.text(value, path)
            continue
        if isinstance(value, bool):
            raise CodedFieldError(f"{path} must be numeric", code="field_not_numeric", field=path)
        value = _FIELDS.finite_number(value, path)
        if spec.get("allow_zero"):
            if value < 0:
                raise CodedFieldError(f"{path} must be 0 or more", code="field_negative", field=path)
        elif value <= 0:
            raise CodedFieldError(f"{path} must be more than 0", code="field_not_positive", field=path)
        if spec.get("integer") and not value.is_integer():
            raise CodedFieldError(f"{path} must be a whole number", code="field_not_integer", field=path)
        result[key] = value
    return result or None
