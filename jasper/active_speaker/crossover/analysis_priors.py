# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""What the analyzer is told about each capture. Every function is a decision
about what to WITHHOLD: each field a :class:`MeasurementPriors` carries licenses
a claim the analyzer will then make."""

from __future__ import annotations

import functools
from typing import Any, Mapping, Sequence

from ..graph.branch_chain import crossover_response_complex, radiating_band_hz
from ..declaration.crossover_section import sections_by_role
from jasper.active_speaker.graph.emit.topology import role_polarity
from jasper.audio_measurement.program_analysis.model import SummedAlignmentReference
from jasper.audio_measurement.response.comparison_bands import overlap_band_hz
from jasper.audio_measurement.program_analysis.model import AppliedAlignment, MeasurementPriors

__all__ = [
    "role_transfers",
    "configured_crossover_transfers",
    "candidate_required_band_hz",
    "check_priors",
    "measure_priors",
    "lateral_priors",
]


def role_transfers(sections_by_role_map: Mapping[str, Any]) -> dict[str, Any]:
    """Per-role ``freqs -> complex response``: the kernel may not import this
    package, so it gets a callable."""
    return {
        role: functools.partial(crossover_response_complex, sections=tuple(sections))
        for role, sections in sections_by_role_map.items()
    }


def configured_crossover_transfers(
    source_preset: Any,
) -> tuple[dict[str, Any], dict[str, int]]:
    """``(response_by_role, polarity_sign_by_role)`` for the committed crossover.
    Both name every declared role: a role no region names runs full range, so its
    response is unity."""
    polarity = role_polarity(source_preset)
    sections = sections_by_role(source_preset.crossover_regions)
    return (
        role_transfers({role: sections.get(role, ()) for role in polarity}),
        {role: -1 if inverted else 1 for role, inverted in polarity.items()},
    )


def candidate_required_band_hz(
    sections_by_role_map: Mapping[str, Sequence[Any]], *, fc_hz: float,
) -> dict[str, tuple[float, float]]:
    """The candidate-required bins per role, Hz, at ONE corner: each role's
    radiating span unioned with the trim/alignment overlap band. The overlap is
    deliberately UNCLAMPED: a superset is the safe side of a required mask."""
    overlap = overlap_band_hz(float(fc_hz))
    return {
        role: (min(radiating_band_hz(sec)[0], overlap[0]),
               max(radiating_band_hz(sec)[1], overlap[1]))
        for role, sec in sections_by_role_map.items()
    }


def check_priors(*, fc_hz: float | None) -> MeasurementPriors:
    """CHECK's priors: Fc only, for the MEASURE level solve. Fc scopes each band's
    SNR requirement by whether the band lies inside the crossover overlap window;
    withholding it applies the ALIGNMENT requirement everywhere (a louder solve),
    so this prior can only make MEASURE quieter."""
    return MeasurementPriors(crossover_fc_hz=fc_hz)


def measure_priors(
    *,
    fc_hz: float | None,
    source_preset: Any,
    protection_sections_by_role: Mapping[str, Sequence[Any]],
    ambient_report: Any,
    alignment_delay_bounds_us: tuple[float, float] | None,
    applied_alignment: AppliedAlignment | None,
    summed_alignment: SummedAlignmentReference | None = None,
) -> MeasurementPriors:
    """MEASURE's priors: the widest set, and the only de-embedding one.

    ``applied_alignment`` is undefaulted, deliberately: a default would silently
    downgrade a held alignment to "commit no delay". It reaches MEASURE alone,
    the only phase that commits an alignment. ``ambient_report`` is CHECK's
    measured room floor, ``None`` only where CHECK produced none.

    The three configured-path maps travel together:
    ``_compose_configured_path_ir`` RAISES on a partial prior set.
    """
    configured_response, configured_polarity = configured_crossover_transfers(
        source_preset
    )
    return MeasurementPriors(
        crossover_fc_hz=fc_hz,
        alignment_delay_bounds_us=alignment_delay_bounds_us,
        applied_alignment=applied_alignment,
        ambient_report=ambient_report, summed_alignment=summed_alignment,
        measurement_protection_response_by_role=role_transfers(
            protection_sections_by_role
        ),
        configured_crossover_response_by_role=configured_response,
        configured_polarity_sign_by_role=configured_polarity,
        # Absent with no corner: the union is half an overlap band.
        candidate_required_band_hz_by_role=(
            None if fc_hz is None
            else candidate_required_band_hz(
                sections_by_role(source_preset.crossover_regions), fc_hz=fc_hz,
            )
        ),
    )


def lateral_priors(*, fc_hz: float | None, ambient_report: Any) -> MeasurementPriors:
    """Priors for one lateral pose: MEASURE-shaped, deliberately NEUTRAL.

    No configured-path composition maps: ``S_c = sign_c * M * C_c / P`` is per
    candidate, so baking ``C`` in would make the retained evidence answer for one
    corner alone. No alignment bounds: the anchor solution is held FIXED at the
    sides, so nothing here may read as a per-pose trim/delay/polarity solve.
    """
    return MeasurementPriors(crossover_fc_hz=fc_hz, ambient_report=ambient_report)
