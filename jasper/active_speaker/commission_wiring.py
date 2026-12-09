# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Resolve the protected preset and the commissioning SPL stop for capture surfaces."""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Any

from jasper.active_speaker.crossover_preview import current_crossover_preview
from jasper.audio_routes.output_topology import OutputTopology, topology_is_passive_mains

from ._common import coerce_finite_float


class CommissionPresetResolutionError(ValueError):
    """A crossover preview could not produce a commissioning preset."""

    def __init__(self, issues: list[dict[str, Any]]) -> None:
        self.issues = issues
        messages = [
            str(issue.get("message") or issue.get("code"))
            for issue in issues
            if isinstance(issue, Mapping)
        ]
        super().__init__(
            "active speaker preset is not ready for capture analysis"
            + (": " + "; ".join(messages[:2]) if messages else "")
        )


def resolve_commission_inputs(preset: Any = None) -> tuple[Any, dict[str, Any] | None]:
    """Resolve ``(preset, crossover_preview)`` from the current design draft, as staging does."""
    if preset is not None:
        return preset, None

    preview = current_crossover_preview()
    if preview.get("status") == "ready_for_protected_staging":
        return None, preview
    return None, None


def _is_passive_mains(topology: Any) -> bool:
    """Whether this topology's mains carry no inter-driver crossover."""
    return isinstance(topology, OutputTopology) and topology_is_passive_mains(
        topology
    )


def _passive_mains_preset(topology: Any) -> Any:
    """The passive box's own preset, compiled from its saved topology.

    Never the bundled 2-way JSON, which names drivers this box does not have.
    """
    from jasper.active_speaker.preset_binding import build_passive_mains_preset  # lazy: import cost — jasper-web loads this module

    compiled, raw_issues, _gates = build_passive_mains_preset(topology)
    if compiled is not None:
        return compiled
    raise CommissionPresetResolutionError(
        [issue for issue in raw_issues if isinstance(issue, dict)]
    )


def resolve_capture_preset(topology: Any) -> Any:
    """Resolve the protected preset used by every capture-analysis surface.

    The passive arm answers before ``resolve_commission_inputs``: a passive box
    compiles no crossover preview for those reads to reach.
    """

    if _is_passive_mains(topology):
        return _passive_mains_preset(topology)
    preset, crossover_preview = resolve_commission_inputs()
    return resolve_commission_preset(
        topology,
        preset=preset,
        crossover_preview=crossover_preview,
    )


def commissioning_spl_ceiling_db(topology: Any, *, preset: Any = None) -> float:
    """The commissioning SPL hard stop this box declares, in dB SPL at the mic.

    The one reader of ``safety.max_commissioning_level_db_spl``: every surface
    bounding a level against the stop resolves it here. Raises ``ValueError``
    when no finite ceiling resolves. ``preset`` is for a caller that has already
    resolved this box's protected preset -- reading it again would be a second
    disk load of the same answer.
    """

    preset = resolve_capture_preset(topology) if preset is None else preset
    ceiling = coerce_finite_float(preset.safety.max_commissioning_level_db_spl)
    if ceiling is None:
        raise ValueError("the preset declares no finite max_commissioning_level_db_spl")
    return ceiling


def resolve_commission_preset(
    topology: Any,
    *,
    preset: Any = None,
    crossover_preview: dict[str, Any] | None = None,
) -> Any:
    """Resolve explicit, passive-topology, preview-compiled, or fallback preset."""

    if preset is not None:
        return preset
    if _is_passive_mains(topology):
        return _passive_mains_preset(topology)
    if crossover_preview is not None:
        from jasper.active_speaker.preset_binding import compile_preset_from_crossover_preview  # lazy: test_active_speaker_capture_preset patches preset_binding

        compiled, raw_issues, _gates = compile_preset_from_crossover_preview(
            topology,
            crossover_preview,
        )
        if compiled is not None:
            return compiled
        issues = [issue for issue in raw_issues if isinstance(issue, dict)]
        raise CommissionPresetResolutionError(issues)

    from jasper.active_speaker.tone_plan import load_active_speaker_preset  # lazy: test_active_speaker_capture_preset patches tone_plan

    return load_active_speaker_preset(
        os.environ.get("JASPER_ACTIVE_SPEAKER_PRESET") or None
    )
