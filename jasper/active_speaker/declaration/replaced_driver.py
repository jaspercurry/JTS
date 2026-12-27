# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""What a declaration keeps when another driver is fitted. ``speaker.js`` leaves out the same values."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from jasper.active_speaker.declaration.draft_inputs import drivers_by_target
from jasper.active_speaker.declaration.driver_safety import model_key
from jasper.output.topology import OutputTopology

#: The parts of a driver's row that belong to the cabinet and not to the driver in it.
_CABINET_FIELDS = frozenset({"target_id", "role", "cabinet", "installation"})


def _typed_for_the_new_driver(row: Mapping[str, Any], stored: Mapping[str, Any]) -> dict[str, Any]:
    typed = {key: value for key, value in row.items() if key in _CABINET_FIELDS or value != stored.get(key)}
    # A resistor pad is refused without the impedance, and a slope or a protective high-pass without the minimum.
    if (typed.get("pad") or {}).get("series_ohm"):
        typed["nominal_impedance_ohm"] = row["nominal_impedance_ohm"]
    if "recommended_highpass_hz" in row and "recommended_highpass_hz" not in typed:
        typed.pop("recommended_highpass_slope_db_per_octave", None)
        typed.pop("required_protection_filters", None)
    return typed


def without_replaced_drivers(
    topology: OutputTopology, prior: Mapping[str, Any], typed: Mapping[str, Any],
) -> dict[str, Any]:
    """The manual settings of the draft ``typed`` without each value that ``prior`` holds for a driver that is gone: a
    typed value wins over the research, so an old one could play the new driver too low or too loud. A crossover belongs
    to its two front drivers."""
    stored, manual = prior.get("manual_settings") or {}, typed["manual_settings"] or {}
    inputs = prior.get("operator_inputs") or {}
    channels = {channel.target_id(group.id): channel for group in topology.speaker_groups for channel in group.channels}

    def models(values: Mapping[str, Any]) -> dict[str, str]:
        named = values.get("target_models") or {}
        return {target: model_key(named.get(target) or values.get(channel.role) or "") for target, channel in channels.items()}

    rows, before = drivers_by_target(stored), models(inputs)
    # Another layout gives an output another id, so a driver without a stored name is looked up by its role.
    known = {(target.partition(":")[2], model_key(model)) for target, model in (inputs.get("target_models") or {}).items()}
    replaced = {target for target, model in models(typed["operator_inputs"]).items()
                if model != before[target] and (before[target] or (target.partition(":")[2], model) not in known)}
    fronts = {channels[target].role for target in replaced if channels[target].output_variant == "primary"}
    return {
        **manual,
        "drivers": [_typed_for_the_new_driver(row, rows.get(row["target_id"], {})) if row.get("target_id") in replaced else row
                    for row in manual.get("drivers") or []],
        "crossover_candidates": [row for row in manual.get("crossover_candidates") or []
                                 if fronts.isdisjoint(row["between_roles"]) or row not in (stored.get("crossover_candidates") or [])],
    }
