# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from typing import Any

from jasper.active_speaker.takes.pose_curve import lateral_pose_curve, pose_curve_record
from jasper.audio_measurement.stimulus.program import KIND_SUMMED_SWEEP, KIND_SWEEP, PROGRAM_PHASE_MEASURE


def primary_sweep_bands(program: Any) -> dict[str, tuple[float, float]]:
    """Each role's PRIMARY sweep band, read off the program that played.

    ``kind == KIND_SWEEP`` matters: a MEASURE program opens with a leading
    pilot pair that carries a role and a band too.
    """
    bands: dict[str, tuple[float, float]] = {}
    for segment in program.segments:
        if segment.kind != KIND_SWEEP or segment.role is None:
            continue
        if segment.f1_hz is None or segment.f2_hz is None:
            continue
        bands.setdefault(segment.role, (float(segment.f1_hz), float(segment.f2_hz)))
    return bands


def _summed_sweep_band_hz(program: Any) -> tuple[float, float] | None:
    """The band a SUMMED sweep (``role=None``) drove; ``None`` for a program that
    plays none, which a MEASURE program is."""
    for segment in program.segments:
        if segment.kind != KIND_SUMMED_SWEEP:
            continue
        if segment.f1_hz is None or segment.f2_hz is None:
            continue
        return (float(segment.f1_hz), float(segment.f2_hz))
    return None


def phase_composition(analysis: Any, *, protection_emitted: bool) -> str:
    """Which composition the curves on this analysis carry, or ``""``.

    ``crossover_composed``: ``M*C/P`` ran, so the curve carries the configured
    crossover's phase rather than the emitted protection's.
    ``protection_retained``: protection WAS emitted and no composition removed
    it (the lateral walk's deliberate case).

    ``""`` (unstated) wherever the question was not put: a CHECK or VERIFY
    capture, whose analyzer never composes, and a box that emitted no
    protection (ADR-0319).

    ``protection_emitted`` is the SESSION's fact (whether the capture graph
    carried a protective high-pass) and is not derivable from the analysis.
    """
    if getattr(analysis, "branch_diagnostic", None):
        return "complete_tune_measured"
    if analysis.phase != PROGRAM_PHASE_MEASURE:
        return ""
    if analysis.configured_path_composed:
        return "crossover_composed"
    return "protection_retained" if protection_emitted else ""


def analysis_curve_records(analysis: Any, program: Any) -> list[dict[str, Any]]:
    """One analysis's PRIMARY complex responses, in the banked curve shape.

    A per-driver analysis fills ``driver_responses``, a summed-sweep analysis
    ``summed_response``, CHECK neither.

    One record per PRIMARY response and window: each response's own curve,
    then, for each response whose gate applied, that arrival read ungated
    (ADR-0383 §2). A role's repeat occurrences ride nested on their own primary;
    they are diagnostic. A role whose band the program does not declare is
    SKIPPED (outside the driven band the samples are noise). An empty list means
    NO CURVE WAS BANKED, never "this capture was clean".
    """
    bands = primary_sweep_bands(program)
    primaries = [
        (response, bands[response.role]) for response in analysis.driver_responses
        if response.repeat_index is None and response.role in bands
    ]
    summed = analysis.summed_response
    summed_band = _summed_sweep_band_hz(program)
    if summed is not None and summed_band is not None:
        primaries.append((summed, summed_band))
    return [
        pose_curve_record(lateral_pose_curve(response, band, ungated=ungated))
        for ungated in (False, True) for response, band in primaries
        if not ungated or (response.gating or {}).get("applied")
    ]
