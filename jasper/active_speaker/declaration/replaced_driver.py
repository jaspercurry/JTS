# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""What a declaration keeps when another driver is fitted. ``speaker.js`` leaves out the same values."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from jasper.active_speaker.declaration.draft_inputs import drivers_by_target, resolve_design_inputs
from jasper.active_speaker.declaration.driver_fields import coerce_finite_float
from jasper.active_speaker.declaration.driver_pad import effective_sensitivity_db
from jasper.active_speaker.declaration.driver_safety import model_key
from jasper.active_speaker.declaration.level_trim import KEPT_TRIM, declared_driver_gains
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


def _louder_db(old: Mapping[str, Any], new: Mapping[str, Any]) -> float:
    """How much louder ``new`` plays than ``old`` at the same trim: by its pad, and by a higher sensitivity."""
    before, after = (coerce_finite_float(row.get("sensitivity_db_2v83_1m")) for row in (old, new))
    more = 0.0 if before is None or after is None else max(0.0, after - before)
    return more + (effective_sensitivity_db(0.0, new.get("pad")) or 0.0) - (effective_sensitivity_db(0.0, old.get("pad")) or 0.0)


def _with_kept_levels(
    topology: OutputTopology, prior: Mapping[str, Any], rows: Mapping[str, Mapping[str, Any]], lost: set[str],
) -> list[Mapping[str, Any]]:
    """The driver ``rows`` of a save that takes values of the ``lost`` outputs away. Trims come from the sensitivities
    of all drivers, and without them each driver plays at full level. So a front driver without a typed trim plays no
    louder than ``prior`` let it play, until each sensitivity is known."""
    stored = drivers_by_target(prior.get("manual_settings"))
    resolved = drivers_by_target(resolve_design_inputs(topology, prior.get("manual_settings"), prior.get("driver_research")))
    kept = dict(rows)
    for group in topology.speaker_groups:
        front = {channel.role: channel.target_id(group.id) for channel in group.channels if channel.output_variant == "primary"}
        trims = (declared_driver_gains(tuple(front), {role: resolved.get(target) for role, target in front.items()})[0]
                 if lost.intersection(front.values()) else
                 {role: stored[target]["gain_offset_db"] for role, target in front.items()
                  if stored.get(target, {}).get("gain_offset_db_provenance") == KEPT_TRIM})
        for role, trim in trims.items():
            row = rows.get(front[role], {"target_id": front[role], "role": role})
            trim = round(trim - _louder_db(resolved.get(front[role], {}), row), 1)
            if trim < 0 and "gain_offset_db" not in row:
                kept[front[role]] = {**row, "gain_offset_db": trim, "gain_offset_db_provenance": KEPT_TRIM}
    return list(kept.values())


def without_replaced_drivers(
    topology: OutputTopology, prior: Mapping[str, Any], typed: Mapping[str, Any], research: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """The manual settings of the draft ``typed``, which is saved with ``research``, without each value that ``prior``
    holds for a driver that is gone: a typed value wins over the research, so an old one could play the new driver too
    low. A crossover belongs to its two front drivers. No driver gets louder by that."""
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
    drivers = {row["target_id"]: _typed_for_the_new_driver(row, rows.get(row["target_id"], {})) if row["target_id"] in replaced else row
               for row in manual.get("drivers") or []}
    lost = set(channels) if prior.get("driver_research") and not research else replaced
    return {
        **manual,
        "drivers": _with_kept_levels(topology, prior, drivers, lost),
        "crossover_candidates": [row for row in manual.get("crossover_candidates") or []
                                 if fronts.isdisjoint(row["between_roles"]) or row not in (stored.get("crossover_candidates") or [])],
    }
