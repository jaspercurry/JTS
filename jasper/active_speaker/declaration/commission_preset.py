# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Resolve the protected preset and the commissioning SPL stop for capture surfaces."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from jasper.active_speaker.declaration.driver_fields import coerce_finite_float
from jasper.active_speaker.declaration.preset import ActiveSpeakerPreset
from jasper.output.topology import OutputTopology, topology_is_passive_mains


class CommissionPresetResolutionError(ValueError):
    """A crossover preview could not produce a commissioning preset."""

    def __init__(self, issues: list[dict[str, Any]]) -> None:
        self.issues = issues
        messages = [
            str(issue.get("message") or issue.get("code"))
            for issue in issues
            if isinstance(issue, Mapping)
        ]
        super().__init__("; ".join(messages[:2]) or "active speaker preset is not ready for capture analysis")


def resolve_commission_preset(topology: OutputTopology, crossover_preview: dict[str, Any] | None) -> ActiveSpeakerPreset:
    """The preset this box's declaration compiles to; passive mains have no crossover preview."""
    from jasper.active_speaker.declaration.preset_binding import (  # lazy: import cost — jasper-web loads this module
        build_passive_mains_preset, compile_preset_from_crossover_preview,
    )

    preset, issues = (
        build_passive_mains_preset(topology) if topology_is_passive_mains(topology)
        else compile_preset_from_crossover_preview(topology, crossover_preview or {})
    )
    if preset is None:
        raise CommissionPresetResolutionError(issues)
    return preset


def commissioning_spl_ceiling_db(preset: ActiveSpeakerPreset) -> float:
    """The commissioning SPL hard stop ``preset`` declares, in dB SPL at the mic.

    Raises ``ValueError`` when it declares no finite ceiling.
    """

    ceiling = coerce_finite_float(preset.safety.max_commissioning_level_db_spl)
    if ceiling is None:
        raise ValueError("the preset declares no finite max_commissioning_level_db_spl")
    return ceiling
