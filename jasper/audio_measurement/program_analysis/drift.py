# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""In-capture clock drift, estimated from repeated sweeps."""

from __future__ import annotations

import logging
from typing import Mapping, Sequence

import numpy as np

from jasper.audio_measurement.program import ExcitationProgram, KIND_SWEEP, KIND_SUMMED_SWEEP, occurrence_index
from jasper.audio_measurement.timeline_slip import (
    fit_timeline_step,
    GLITCH_INPUT_TIMELINE_SLIP,
    slip_rejects_capture,
    TimelineStepFit,
)
from jasper.platform.log_event import log_event
from .check import _band_rms_dbfs, _pilot_trim_fade
from .model import (
    DISCONTINUITY_UNRESOLVED,
    DriftEstimate,
    GLITCH_RESIDUAL_SAMPLES,
    logger,
    MAX_DRIFT_PPM,
    SegmentLocation,
    SWEEP_LOCATE_CONFIDENCE_FLOOR,
)
from .signals import _subsample_separation


def _sweep_occurrences_by_role(
    locations: Sequence[SegmentLocation],
) -> dict[str, list[SegmentLocation]]:
    """Group driver repeats by occurrence index and summed sweeps by schedule."""
    by_role: dict[str, list[tuple[int, SegmentLocation]]] = {}
    for loc in locations:
        if loc.kind == KIND_SUMMED_SWEEP:
            by_role.setdefault("summed", []).append((loc.scheduled_start, loc))
        elif loc.kind == KIND_SWEEP and loc.role:
            by_role.setdefault(loc.role, []).append((occurrence_index(loc.segment_id), loc))
    return {
        role: [loc for _idx, loc in sorted(pairs, key=lambda pair: pair[0])]
        for role, pairs in by_role.items()
    }


def _separations(
    program: ExcitationProgram, capture: np.ndarray, occurrences_by_role: Mapping[str, Sequence[SegmentLocation]],
) -> dict[str, float]:
    """Samples from each role's first located sweep to each of its sweeps, by segment id. Measured
    scatter is 0.038-0.299 samples; the integer ``located_start`` scatters 2.00-3.13 on clean hardware."""
    separations: dict[str, float] = {}
    for first, *later in occurrences_by_role.values():
        separations[first.segment_id] = 0.0
        for loc in later:
            separations[loc.segment_id] = _subsample_separation(
                capture, first.located_start, loc.located_start, program.segment(first.segment_id).n_samples)
    return separations


def _locate_discontinuity(
    program: ExcitationProgram,
    occurrences_by_role: Mapping[str, Sequence[SegmentLocation]],
    separations: Mapping[str, float],
) -> tuple[float | str, str, TimelineStepFit]:
    """Fit a single discrete timeline STEP across the located sweeps.

    Returns ``(step_samples, after_segment_id, fit)``: ``(0.0, "")`` when no
    step is resolved (clean capture); ``(DISCONTINUITY_UNRESOLVED, "")`` when
    any located sweep falls below ``SWEEP_LOCATE_CONFIDENCE_FLOOR``, since a
    step fitted from a barely-found sweep is invented from noise. The model
    lives in :mod:`jasper.audio_measurement.timeline_slip`. Placing each sweep
    against its role's first cancels the global offset and the constant
    acoustic delay.
    """
    ordered = sorted((loc for occurrences in occurrences_by_role.values() for loc in occurrences),
                     key=lambda loc: loc.scheduled_start)
    # Gate BEFORE the fit, on the confidence the fit is about to trust.
    if any(loc.confidence < SWEEP_LOCATE_CONFIDENCE_FLOOR for loc in ordered):
        return DISCONTINUITY_UNRESOLVED, "", TimelineStepFit()

    fit = fit_timeline_step(
        [float(program.segment(loc.segment_id).start_sample) for loc in ordered],
        [float(occurrences_by_role[loc.role or ""][0].located_start) + separations[loc.segment_id] for loc in ordered],
        [loc.role or "" for loc in ordered],
    )
    if not slip_rejects_capture(fit):
        return 0.0, "", fit
    return fit.step_samples, ordered[fit.cut_index - 1].segment_id, fit


def estimate_drift(
    program: ExcitationProgram,
    capture: np.ndarray,
    sample_rate: int,
    locations: Sequence[SegmentLocation],
) -> DriftEstimate:
    occurrences_by_role = _sweep_occurrences_by_role([loc for loc in locations if loc.kind == KIND_SWEEP])
    separations = _separations(program, capture, occurrences_by_role)
    primary = program.segment("sweep_w")
    woofer_occurrences = occurrences_by_role.get(primary.role or "", [])

    # First against last sweep (design §3.1/§5.6.3). Only the woofer's gates `glitch_detected`.
    epsilon_by_role = {
        role: separations[group[-1].segment_id] / (group[-1].scheduled_start - group[0].scheduled_start) - 1.0
        for role, group in occurrences_by_role.items() if len(group) > 1
    }
    epsilon = epsilon_by_role.get(primary.role or "", 0.0)

    # Per-driver-demeaned schedule residual after applying epsilon. A
    # driver's own acoustic delay is a constant offset (removed by
    # demeaning), so this catches a within-driver desync (a dropped buffer
    # between repeats), not the tweeter-vs-woofer delay.
    max_residual = 0.0
    for group in occurrences_by_role.values():
        resids = [separations[loc.segment_id] - (loc.scheduled_start - group[0].scheduled_start) * (1.0 + epsilon)
                  for loc in group]
        mean = sum(resids) / len(resids)
        for r in resids:
            max_residual = max(max_residual, abs(r - mean))

    repeat_level_delta_db = 0.0
    if len(woofer_occurrences) > 1:
        w1, w2 = woofer_occurrences[0], woofer_occurrences[-1]
        level_seg_w = primary
        if level_seg_w.f1_hz is None or level_seg_w.f2_hz is None:
            raise ValueError("woofer sweep segment has no declared band")
        w1_samples = _pilot_trim_fade(
            capture[w1.located_start:w1.located_start + level_seg_w.n_samples], sample_rate,
        )
        w2_samples = _pilot_trim_fade(
            capture[w2.located_start:w2.located_start + level_seg_w.n_samples], sample_rate,
        )
        level_w1 = _band_rms_dbfs(w1_samples, sample_rate, level_seg_w.f1_hz, level_seg_w.f2_hz)
        level_w2 = _band_rms_dbfs(w2_samples, sample_rate, level_seg_w.f1_hz, level_seg_w.f2_hz)
        repeat_level_delta_db = abs(level_w1 - level_w2)

    # Computed on EVERY capture, not just a failing one, for corpus telemetry.
    discontinuity_samples, discontinuity_after, slip_fit = _locate_discontinuity(
        program, occurrences_by_role, separations,
    )

    # WHICH bound tripped, fixed order — the verdict stays one reason code
    # (§5.2), this is telemetry's disambiguator.
    glitch_inputs = tuple(
        name
        for name, tripped in (
            ("epsilon_out_of_bound", abs(epsilon) * 1e6 > MAX_DRIFT_PPM),
            ("residual_desync", max_residual > GLITCH_RESIDUAL_SAMPLES),
            (GLITCH_INPUT_TIMELINE_SLIP, slip_rejects_capture(slip_fit)),
        )
        if tripped
    )
    glitch = bool(glitch_inputs)

    if glitch:
        log_event(
            logger,
            "program_analysis.glitch",
            level=logging.WARNING,
            phase=program.phase,
            stimulus_id=program.stimulus_id,
            glitch_inputs=",".join(glitch_inputs),
            epsilon_ppm=round(epsilon * 1e6, 2),
            max_residual_samples=round(max_residual, 2),
            repeat_level_delta_db=round(repeat_level_delta_db, 3),
            # `discontinuity_samples` may be `DISCONTINUITY_UNRESOLVED` (a str).
            discontinuity_samples=(
                round(discontinuity_samples, 2)
                if isinstance(discontinuity_samples, (int, float))
                else discontinuity_samples
            ),
            discontinuity_after_segment=discontinuity_after,
        )
    return DriftEstimate(
        epsilon_ppm=epsilon * 1e6,
        max_residual_samples=max_residual,
        glitch_detected=glitch,
        repeat_level_delta_db=repeat_level_delta_db,
        per_role_epsilon_ppm={role: value * 1e6 for role, value in epsilon_by_role.items()},
        glitch_inputs=glitch_inputs,
        discontinuity_samples=discontinuity_samples,
        discontinuity_after_segment=discontinuity_after,
        discontinuity_resolvable=slip_fit.resolvable,
    )
