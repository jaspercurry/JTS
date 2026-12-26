# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Phase dispatch behind :func:`analyze_program_capture`."""

from __future__ import annotations

import math
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Mapping, Sequence

import numpy as np

from jasper.audio_measurement.geometry.design_axis import on_design_axis
from jasper.audio_measurement.mic.frame_ledger import reconcile_capture_frames
from jasper.audio_measurement.mic.meter import classify_mic_meter
from jasper.audio_measurement.program_analysis.alignment_pairs import estimate_adjacent_alignment
from jasper.audio_measurement.program_analysis.branches import analyze_branches
from jasper.audio_measurement.program_analysis.check import (
    _aggregate_linearity_ok, _aggregate_tri_state_ok, _ambient_from_capture, _pilot_ambient_samples,
    _pilot_observations, _pilot_verdicts, _solve_gain_plan,
)
from jasper.audio_measurement.program_analysis.drift import _sweep_occurrences_by_role, estimate_drift
from jasper.audio_measurement.program_analysis.locate import (
    _staircase_offset, burst_presence, locate_global_offset, locate_segments,
)
from jasper.audio_measurement.program_analysis.model import (
    ALIGNMENT_COMMITTED_SUMMED_FIT, ALIGNMENT_OK, ALIGNMENT_SAVED_TIMING, ALIGNMENT_SNR_REFUSAL_VERDICT,
    BURST_PRESENCE_RATIO, CAPTURE_BOUND_MARGIN_S, CONFIGURED_PATH_PROTECTION_FLOOR_DB, SWEEP_LOCATE_CONFIDENCE_FLOOR,
    TIMING_BAND_NOT_COVERED, TIMING_MEASURED, TIMING_NEEDS_MEASUREMENT, TIMING_NO_SUMMED_CAPTURE, TIMING_SAVED,
    AlignmentEstimate, AppliedAlignment, ConfiguredPathConditioningError, CrossoverCandidate, DriverResponse,
    MeasurementGeometry, MeasurementPriors, ProgramAnalysis, SegmentLocation, SummedAlignmentReference, fit_held_back,
    logger,
)
from jasper.audio_measurement.program_analysis.response import (
    _aligned_branch_tf, _gate_floor_hz, _radiated_band_hz, _raw_sweep_segment, _ripple_db, _sweep_over_ambient_db,
    branch_level_bands_hz, deconvolve_window, driver_response, half_period_us, polarity_label, polarity_sign_of,
    predicted_branch_sum, recorded_impulse, solve_branch_trims,
)
from jasper.audio_measurement.program_analysis.summary import driver_alignment_snr_verdict
from jasper.audio_measurement.program_analysis.summed_fit import fit_summed_alignment
from jasper.audio_measurement.program_analysis.timing_verification import timing_verification
from jasper.audio_measurement.program_analysis.verify_integrity import _log_frame_ledger, _verify_capture_integrity
from jasper.audio_measurement.response import deconv
from jasper.audio_measurement.response.comparison_bands import OVERLAP_OCTAVE_RATIO, overlap_band_hz, timing_fit_band_hz
from jasper.audio_measurement.response.level import LevelReading, stimulus_level
from jasper.audio_measurement.response.recorded_impulse import RecordedImpulse
from jasper.audio_measurement.response.seat_figures import impulse_late_energy
from jasper.audio_measurement.stimulus.branch_program import is_branch_program
from jasper.audio_measurement.stimulus.program import (
    AMBIENT_SEGMENT_ID, PROGRAM_PHASE_CHECK, PROGRAM_PHASE_MEASURE, PROGRAM_PHASE_VERIFY, STIMULUS_KINDS,
    ExcitationProgram, is_level_probe,
)
from jasper.platform.log_event import log_event

if TYPE_CHECKING:
    from jasper.audio_measurement.mic.calibration import CalibrationCurve


def analyze_program_capture(
    program: ExcitationProgram,
    samples: np.ndarray,
    sample_rate: int,
    *,
    calibration: "CalibrationCurve | None" = None,
    geometry: MeasurementGeometry | None = None,
    priors: MeasurementPriors | None = None,
    capture_report: Mapping[str, Any] | None = None,
) -> ProgramAnalysis:
    """Analyze a program capture into a :class:`ProgramAnalysis`.

    ``capture_report`` is the recorder's own per-take account; ``None`` leaves the
    :class:`~jasper.audio_measurement.mic.frame_ledger.FrameLedger`'s counts unreported, which grades as
    not-evaluated rather than loss.
    """
    if sample_rate != program.sample_rate_hz:
        raise ValueError(
            f"capture rate {sample_rate} != program rate {program.sample_rate_hz}"
        )
    capture = np.asarray(samples, dtype=np.float64).ravel()
    # BEFORE the truncation below, which must never read as loss.
    frame_ledger = reconcile_capture_frames(
        capture_report, received_frames=int(capture.size),
    )
    _log_frame_ledger(program, frame_ledger)
    # Bound the capture BEFORE any full-rate FFT (1 GB Pi).
    capture = deconv.cap_capture_length(
        capture,
        sweep_len=program.total_samples,
        sample_rate=sample_rate,
        max_capture_seconds=(
            program.total_samples / sample_rate + CAPTURE_BOUND_MARGIN_S
        ),
    )
    geometry = geometry or MeasurementGeometry()
    priors = priors or MeasurementPriors()

    probe = is_level_probe(program)
    if not probe:
        global_offset, _first, stimuli, anchor = locate_global_offset(program, capture, sample_rate)
    else:
        (global_offset, stimuli), anchor = _staircase_offset(program, capture, sample_rate), None
    locations = locate_segments(program, capture, sample_rate, global_offset, stimuli)

    if probe:
        # A level probe is read for its levels alone (ADR-0365).
        analysis = ProgramAnalysis(phase=program.phase, stimulus_id=program.stimulus_id, locations=tuple(locations))
    elif is_branch_program(program):
        analysis = analyze_branches(program, capture, sample_rate, global_offset, locations, calibration, priors,
                                    geometry=geometry)
    elif program.phase == PROGRAM_PHASE_CHECK:
        analysis = _analyze_check(
            program, capture, sample_rate, global_offset, locations, priors,
        )
    elif program.phase == PROGRAM_PHASE_MEASURE:
        analysis = _analyze_measure(
            program, capture, sample_rate, global_offset, locations,
            calibration, geometry, priors,
        )
    elif program.phase == PROGRAM_PHASE_VERIFY:
        analysis = _analyze_verify(
            program, capture, sample_rate, global_offset, locations,
            calibration, geometry, frame_ledger,
        )
    else:
        raise ValueError(f"unknown phase: {program.phase!r}")
    pilots = tuple(
        replace(pilot, mic_meter_status=classify_mic_meter(
            observed_dbfs=pilot.peak_hi_dbfs,
        )["status"])
        for pilot in analysis.pilots
    )
    statuses = {pilot.mic_meter_status for pilot in pilots}
    # A loud pilot takes precedence over a quiet one; per-role grades stay on the pilots.
    mic_meter_status = next(
        (status for status in ("too_loud", "too_quiet", "low", "usable", "unmeasured")
         if status in statuses), None,
    )
    discontinuity = analysis.drift.discontinuity_samples if analysis.drift else None
    return replace(
        analysis, frame_ledger=frame_ledger, anchor=anchor,
        anchor_ambiguous=anchor.ambiguous if anchor is not None else False,
        discontinuity_samples=(
            float(discontinuity) if isinstance(discontinuity, (int, float)) else None
        ),
        pilots=pilots, mic_meter_status=mic_meter_status,
        stimulus_levels=_stimulus_levels(program, capture, sample_rate, global_offset, locations),
    )


def _stimulus_levels(
    program: ExcitationProgram, capture: np.ndarray, sample_rate: int,
    global_offset: int, locations: Sequence[SegmentLocation],
) -> tuple[LevelReading, ...]:
    """One driver's located sweeps over the room before them, one reading per gain
    (ADR-0364). A sweep the capture does not hold, such as a probe's burst after its
    stop, reads nothing (ADR-0365). A probe reads, at its anchor, each burst heard there
    (ADR-0442)."""
    if is_level_probe(program):
        presence = {loc.segment_id: burst_presence(capture, program.segment(loc.segment_id), loc.scheduled_start,
                                                   sample_rate=sample_rate)
                    for loc in locations if loc.kind in STIMULUS_KINDS}
        log_event(logger, "program_analysis.level_probe_presence", stimulus_id=program.stimulus_id,
                  presence=",".join(f"{value:.2f}" for value in presence.values()))
        heard = [replace(loc, located_start=loc.scheduled_start) for loc in locations
                 if presence.get(loc.segment_id, 0.0) >= BURST_PRESENCE_RATIO]
    else:
        heard = [loc for loc in locations if loc.confidence >= SWEEP_LOCATE_CONFIDENCE_FLOOR]
    by_role = _sweep_occurrences_by_role(heard)
    if len(by_role) != 1:
        return ()
    (sweeps,) = by_role.values()
    by_gain: dict[float, list[np.ndarray]] = {}
    for loc in sweeps:
        segment = program.segment(loc.segment_id)
        by_gain.setdefault(segment.gain_db, []).append(_raw_sweep_segment(capture, segment, loc.located_start))
    floor = _pilot_ambient_samples(program, capture, global_offset)
    first = program.segment(sweeps[0].segment_id)
    assert first.f1_hz is not None and first.f2_hz is not None
    return tuple(reading for gain_db, stimuli in sorted(by_gain.items())
                 if (reading := stimulus_level(stimuli, floor, gain_db=gain_db, sample_rate=sample_rate,
                                               band_hz=(first.f1_hz, first.f2_hz))) is not None)


def _analyze_check(
    program, capture, sample_rate, global_offset, locations, priors,
) -> ProgramAnalysis:
    ambient_seg = program.segment(AMBIENT_SEGMENT_ID)
    ambient_samples, ambient_report = _ambient_from_capture(
        capture, sample_rate, ambient_seg, global_offset
    )
    pilots = _pilot_observations(
        program, capture, sample_rate, locations,
        ambient_samples=ambient_samples,
        channel_map_ambient_samples=ambient_samples,
    )
    linearity_ok = _aggregate_linearity_ok(pilots)
    channel_map_ok = _aggregate_tri_state_ok([p.channel_map_ok for p in pilots])
    pilot_snr_ok = _aggregate_tri_state_ok([p.snr_valid for p in pilots])
    delta_implausible = any(p.delta_implausible for p in pilots)
    gain_plan = _solve_gain_plan(program, pilots, ambient_report, priors)
    return ProgramAnalysis(
        phase=program.phase,
        stimulus_id=program.stimulus_id,
        locations=tuple(locations),
        ambient_report=ambient_report,
        pilots=tuple(pilots),
        linearity_ok=linearity_ok,
        channel_map_ok=channel_map_ok,
        pilot_snr_ok=pilot_snr_ok,
        delta_implausible=delta_implausible,
        gain_plan=gain_plan,
    )


def _compose_configured_path_ir(
    role: str,
    full_ir: np.ndarray,
    sample_rate: int,
    radiated_band_hz: tuple[float, float] | None,
    priors: MeasurementPriors,
) -> np.ndarray:
    """Replace exact emitted protection ``P`` with configured crossover ``C``.

    ``S = M*C/P`` as ONE filter across the whole rfft support, never spliced into a
    sub-band. The conditioning policy binds ONLY on the DRIVEN band intersected
    with ``priors.candidate_required_band_hz_by_role``; outside it the same exact
    ratio applies, saturated at +12 dB.
    """
    maps = (
        priors.measurement_protection_response_by_role,
        priors.configured_crossover_response_by_role,
        priors.configured_polarity_sign_by_role,
    )
    if all(value is None for value in maps):
        return full_ir
    if any(value is None for value in maps):
        raise ConfiguredPathConditioningError("incomplete priors")
    if radiated_band_hz is None:
        # Missing evidence, not ill-conditioning: no sweep bounds declared.
        raise ValueError(f"{role} sweep segment has no declared band")
    protection_by_role, configured_by_role, polarity_by_role = maps
    try:
        protection_response = protection_by_role[role]  # type: ignore[index]
        configured_response = configured_by_role[role]  # type: ignore[index]
        polarity_sign = polarity_by_role[role]  # type: ignore[index]
    except KeyError as exc:
        raise ConfiguredPathConditioningError(f"missing role {role}") from exc
    if type(polarity_sign) is not int or polarity_sign not in (-1, 1):
        raise ConfiguredPathConditioningError(f"invalid polarity for {role}")
    samples = np.asarray(full_ir, dtype=np.float64)
    measured = np.fft.rfft(samples)
    freqs = np.fft.rfftfreq(samples.size, 1.0 / sample_rate)
    lo_hz, hi_hz = (float(value) for value in radiated_band_hz)
    band = (priors.candidate_required_band_hz_by_role or {}).get(role)
    if band is not None:
        lo_hz, hi_hz = max(lo_hz, float(band[0])), min(hi_hz, float(band[1]))
    required = (freqs >= lo_hz) & (freqs <= hi_hz)
    if not np.any(required):
        raise ConfiguredPathConditioningError(f"no trusted bins for {role}")
    protection = np.asarray(protection_response(freqs), dtype=np.complex128)
    configured = np.asarray(configured_response(freqs), dtype=np.complex128)
    for label, response in (("P", protection), ("C", configured)):
        if not np.all(np.isfinite(response[required])):
            raise ConfiguredPathConditioningError(f"non-finite {label} for {role}")
    minimum = 10.0 ** (CONFIGURED_PATH_PROTECTION_FLOOR_DB / 20.0)
    if np.any(np.abs(protection[required]) < minimum):
        raise ConfiguredPathConditioningError(
            f"P below {CONFIGURED_PATH_PROTECTION_FLOOR_DB:g} dB for {role}",
            protection_floor=True,
        )
    ratio = np.divide(
        configured, protection,
        out=np.zeros_like(configured), where=protection != 0,
    )
    maximum = 10.0 ** (12.0 / 20.0)
    if not np.all(np.isfinite(ratio[required])) or np.any(
        np.abs(ratio[required]) > maximum
    ):
        raise ConfiguredPathConditioningError(f"C/P above +12 dB for {role}")
    saturated = ratio * (maximum / np.maximum(np.abs(ratio), maximum))
    spectrum = measured * polarity_sign * saturated
    if not np.all(np.isfinite(spectrum[required])):
        raise ConfiguredPathConditioningError(f"non-finite S for {role}")
    spectrum[~np.isfinite(spectrum)] = 0.0  # off-required, but rides the irfft
    return np.fft.irfft(spectrum, n=samples.size)


def _repeat_driver_responses(
    program: ExcitationProgram,
    capture: np.ndarray,
    sample_rate: int,
    global_offset: int,
    sweep_irs: Mapping[str, tuple[np.ndarray, int]],
    occurrences: Sequence[SegmentLocation],
    *,
    role: str,
    calibration: "CalibrationCurve | None",
    ambient_report: Mapping[str, Any] | None,
    fc_hz: float | None,
    impulses: Mapping[str, RecordedImpulse],
    alignment_band_hz: tuple[float, float] | None = None,
    geometry: MeasurementGeometry = MeasurementGeometry(),
) -> tuple[DriverResponse, ...]:
    """Per-repeat responses for ``linearization_envelope.compute_sigma_curve``."""
    out: list[DriverResponse] = []
    for repeat_index, loc in enumerate(occurrences[1:], start=1):
        seg = program.segment(loc.segment_id)
        full_ir, _pre = sweep_irs[seg.segment_id]
        resp = driver_response(
            role, full_ir, sample_rate,
            calibration=calibration, ambient_report=ambient_report,
            fc_hz=fc_hz, radiated_band_hz=_radiated_band_hz(seg), alignment_band_hz=alignment_band_hz,
            capture_segment=_raw_sweep_segment(
                capture, seg, global_offset + seg.start_sample,
            ),
            geometry=geometry,
        )
        out.append(replace(resp, repeat_index=repeat_index, impulse=impulses[seg.segment_id]))
    return tuple(out)


#: :attr:`ProgramAnalysis.measure_pair_not_evaluated` for one driver: no pair to align or
#: to build a candidate across.
MEASURE_PAIR_SINGLE_DRIVER = "single_driver_no_pair"


def _analyze_measure(
    program, capture, sample_rate, global_offset, locations,
    calibration, geometry, priors,
) -> ProgramAnalysis:
    # ``None`` is legal for a single-branch program only; a pair without it raises below.
    fc_hz = None if priors.crossover_fc_hz is None else float(priors.crossover_fc_hz)
    drift = estimate_drift(program, capture, sample_rate, locations)

    seg_w = program.segment("sweep_w")
    seg_t = next(
        (seg for seg in program.segments if seg.segment_id == "sweep_t"), None
    )
    if seg_t is not None and fc_hz is None:
        raise ValueError("MEASURE analysis requires priors.crossover_fc_hz")
    alignment_band_hz = overlap_band_hz(
        fc_hz, tweeter_sweep_lo_hz=seg_t.f1_hz, woofer_sweep_hi_hz=seg_w.f2_hz,
    ) if seg_t is not None and fc_hz is not None else None
    epsilon = drift.epsilon_ppm / 1e6
    occurrences_by_role = _sweep_occurrences_by_role(locations)
    sweeps = {seg.segment_id: seg for seg in (seg_w, seg_t) if seg is not None}
    sweeps.update((loc.segment_id, program.segment(loc.segment_id))
                  for occurrences in occurrences_by_role.values() for loc in occurrences)
    sweep_irs = {}
    impulses = {}
    # Divide measured epsilon out of the reference so clock drift cannot smear the IR.
    for seg in sweeps.values():
        full_ir, pre = deconvolve_window(
            capture, seg, global_offset + seg.start_sample, sample_rate, epsilon=epsilon,
        )
        impulses[seg.segment_id] = recorded_impulse(
            full_ir, pre, seg, sample_rate, clock_shift_samples=epsilon * seg.start_sample,
        )
        sweep_irs[seg.segment_id] = (_compose_configured_path_ir(
            seg.role, full_ir, sample_rate, _radiated_band_hz(seg), priors,
        ), pre)
    woofer_full_ir = sweep_irs[seg_w.segment_id][0]
    tweeter_full_ir = sweep_irs[seg_t.segment_id][0] if seg_t is not None else None

    branches = [(seg_w, woofer_full_ir)]
    if seg_t is not None and tweeter_full_ir is not None:
        branches.append((seg_t, tweeter_full_ir))
    responses = tuple(
        replace(
            driver_response(
                seg.role, full_ir, sample_rate,
                calibration=calibration, ambient_report=priors.ambient_report,
                fc_hz=fc_hz, radiated_band_hz=_radiated_band_hz(seg), alignment_band_hz=alignment_band_hz,
                capture_segment=_raw_sweep_segment(
                    capture, seg, global_offset + seg.start_sample,
                ),
                geometry=geometry,
            ),
            impulse=impulses[seg.segment_id],
            repeat_responses=_repeat_driver_responses(
                program, capture, sample_rate, global_offset, sweep_irs,
                occurrences_by_role.get(seg.role, ()),
                role=seg.role,
                calibration=calibration, ambient_report=priors.ambient_report,
                fc_hz=fc_hz, impulses=impulses, alignment_band_hz=alignment_band_hz, geometry=geometry,
            ),
        )
        for seg, full_ir in branches
    )

    # One branch has nothing to align across, so both stay absent WITH A REASON.
    alignment: AlignmentEstimate | None = None
    candidate: CrossoverCandidate | None = None
    pair_not_evaluated: str | None = MEASURE_PAIR_SINGLE_DRIVER
    if seg_t is not None and tweeter_full_ir is not None and fc_hz is not None:
        pair_not_evaluated = None
        alignment = estimate_adjacent_alignment(
            capture, program, sample_rate, global_offset, drift.epsilon_ppm / 1e6,
            fc_hz, geometry, priors, sweep_irs,
            woofer_role=seg_w.role,
        )

        # The ALIGNMENT-class verdict (the 35 dB law), not the magnitude one.
        alignment_roles = {seg_w.role, seg_t.role}
        branch_snr_insufficient = tuple(sorted({resp.role for resp in responses
            if resp.role in alignment_roles
            and driver_alignment_snr_verdict(resp) == ALIGNMENT_SNR_REFUSAL_VERDICT}))
        candidate = _build_candidate(
            woofer_full_ir, tweeter_full_ir, sample_rate, fc_hz,
            seg_w.role, seg_t.role, alignment, calibration,
            tweeter_sweep_lo_hz=seg_t.f1_hz, woofer_sweep_hi_hz=seg_w.f2_hz,
            woofer_sweep_lo_hz=seg_w.f1_hz, tweeter_sweep_hi_hz=seg_t.f2_hz,
            alignment_delay_bounds_us=priors.alignment_delay_bounds_us,
            branch_snr_insufficient=branch_snr_insufficient,
            summed_alignment=priors.summed_alignment, geometry=geometry,
            applied_alignment=priors.applied_alignment,
            repeat_responses=responses,
        )
        alignment = replace(
            alignment, delay_us=candidate.delay_us,
            status=ALIGNMENT_OK if candidate.timing_verdict == TIMING_SAVED else alignment.status,
            raw_delay_us=candidate.delay_us + alignment.parallax_us,
            seed_delay_us=alignment.delay_us, polarity=candidate.polarity,
            polarity_sign=polarity_sign_of(candidate.polarity),
            polarity_agrees_with_sum=candidate.polarity_agrees_with_sum,
            confidence_source="gcc_phat_seed",
        )
    pilots, linearity_ok, channel_map_ok, pilot_snr_ok = _pilot_verdicts(
        program, capture, sample_rate, locations, global_offset=global_offset,
    )
    return ProgramAnalysis(
        phase=program.phase,
        stimulus_id=program.stimulus_id,
        locations=tuple(locations),
        drift=drift,
        driver_responses=responses,
        alignment=alignment,
        candidate=candidate,
        measure_pair_not_evaluated=pair_not_evaluated,
        mic_tier=priors.mic_tier,
        mic_calibrated=priors.mic_calibrated,
        # Exact: composition returns its input untouched iff every prior map is None.
        configured_path_composed=(
            priors.configured_crossover_response_by_role is not None
        ),
        pilots=pilots,
        linearity_ok=linearity_ok,
        channel_map_ok=channel_map_ok,
        pilot_snr_ok=pilot_snr_ok,
        glitch_detected=drift.glitch_detected,
    )


def _build_candidate(
    woofer_full_ir, tweeter_full_ir, sample_rate, fc_hz,
    woofer_role, tweeter_role, alignment, calibration,
    *,
    tweeter_sweep_lo_hz: float | None = None,
    woofer_sweep_hi_hz: float | None = None,
    woofer_sweep_lo_hz: float | None = None,
    tweeter_sweep_hi_hz: float | None = None,
    alignment_delay_bounds_us: tuple[float, float] | None = None,
    branch_snr_insufficient: tuple[str, ...] = (),
    applied_alignment: AppliedAlignment | None = None,
    summed_alignment: SummedAlignmentReference | None = None,
    repeat_responses: tuple[DriverResponse, ...] = (),
    geometry: MeasurementGeometry | None = None,
) -> CrossoverCandidate:
    bounce_s = geometry.declared_first_bounce_s if geometry is not None else None
    freqs, W, gate_w = _aligned_branch_tf(woofer_full_ir, sample_rate, calibration=calibration,
                                          declared_first_bounce_s=bounce_s)
    _f2, T, gate_t = _aligned_branch_tf(tweeter_full_ir, sample_rate, calibration=calibration,
                                        declared_first_bounce_s=bounce_s)
    lo, hi = overlap_band_hz(
        fc_hz, tweeter_sweep_lo_hz=tweeter_sweep_lo_hz, woofer_sweep_hi_hz=woofer_sweep_hi_hz,
    )
    # A branch near a reflective mic position can be valid only above a floor HIGHER
    # than the nominal Fc+/-1-oct band, so every W/T-derived quantity is clamped to the
    # worse of the two branches' floors; a floor that consumes the whole band raises.
    branch_floor_hz = max(
        (f for f in (_gate_floor_hz(gate_w), _gate_floor_hz(gate_t)) if f is not None),
        default=None,
    )
    lo_clamped = (
        max(lo, branch_floor_hz)
        if branch_floor_hz is not None and math.isfinite(branch_floor_hz)
        else lo
    )
    # The LEVEL MATCH reads each branch on its own side of Fc, over its own
    # excited-and-gated span (see solve_branch_trims).
    def _span(lo_hz: float | None, hi_hz: float | None) -> tuple[float, float]:
        lo = float(lo_hz) if lo_hz is not None else fc_hz / OVERLAP_OCTAVE_RATIO
        hi = float(hi_hz) if hi_hz is not None else fc_hz * OVERLAP_OCTAVE_RATIO
        if branch_floor_hz is not None and math.isfinite(branch_floor_hz):
            lo = max(lo, branch_floor_hz)
        return lo, hi

    woofer_span = _span(woofer_sweep_lo_hz, woofer_sweep_hi_hz)
    tweeter_span = _span(tweeter_sweep_lo_hz, tweeter_sweep_hi_hz)
    # The one trim solver; no second pass on top (ADR-0466).
    trim_w, trim_t, level_w, level_t = solve_branch_trims(
        freqs, W, T, fc_hz, woofer_span_hz=woofer_span, tweeter_span_hz=tweeter_span,
    )
    (w_band_lo, w_band_hi), (t_band_lo, t_band_hi) = branch_level_bands_hz(
        fc_hz, woofer_span_hz=woofer_span, tweeter_span_hz=tweeter_span,
    )
    log_event(
        logger, "program_analysis.branch_level_match",
        woofer_role=woofer_role, tweeter_role=tweeter_role,
        fc_hz=round(float(fc_hz), 3),
        level_w_db=round(float(level_w), 3), level_t_db=round(float(level_t), 3),
        woofer_band_hz=(round(w_band_lo, 1), round(w_band_hi, 1)),
        tweeter_band_hz=(round(t_band_lo, 1), round(t_band_hi, 1)),
        trim_db=round(float(trim_t), 3),
    )
    seed_delay_us = alignment.delay_us
    anchor_delay_us = None
    snap_found = False
    if alignment.status == ALIGNMENT_OK and alignment.anchor_delay_us is not None:
        anchor_delay_us = float(alignment.anchor_delay_us)
    if anchor_delay_us is not None and alignment_delay_bounds_us is not None:
        if alignment.snapped_delay_us is not None:
            seed_delay_us = float(alignment.snapped_delay_us)
            snap_found = True
        else:
            seed_delay_us = anchor_delay_us
    fit = verification = None
    timing_needs: dict[str, Any] | None = None
    left_anchor_lobe = False
    delay_us, polarity_sign = seed_delay_us, alignment.polarity_sign
    alignment_objective = TIMING_NEEDS_MEASUREMENT
    if applied_alignment is not None:
        delay_us, polarity_sign = applied_alignment.delay_us, polarity_sign_of(applied_alignment.polarity)
        alignment_objective = ALIGNMENT_SAVED_TIMING
    summed_takes = (summed_alignment, *summed_alignment.repeat_responses) if summed_alignment is not None else ()
    trusted_hz = (*(summed.band_hz for summed in summed_takes),
                  *(((branch_floor_hz, math.inf),) if branch_floor_hz is not None and math.isfinite(branch_floor_hz) else ()))
    fit_band = timing_fit_band_hz(
        fc_hz, tweeter_sweep_lo_hz=tweeter_sweep_lo_hz, woofer_sweep_hi_hz=woofer_sweep_hi_hz,
        trusted_bands_hz=trusted_hz,
    )
    design_axis = geometry is not None and on_design_axis(geometry.position_deg, geometry.vertical_deg)
    if summed_alignment is None:
        timing_needs = {"reason": TIMING_NO_SUMMED_CAPTURE}
    elif fit_band is None:
        timing_needs = {"reason": TIMING_BAND_NOT_COVERED, "fc_hz": fc_hz, "overlap_band_hz": [lo, hi],
                        "trusted_from_hz": max(band[0] for band in trusted_hz)}
    elif (design_axis and anchor_delay_us is not None
            and on_design_axis(summed_alignment.position_deg, summed_alignment.vertical_deg)):
        by_role = {response.role: response for response in repeat_responses}
        repeats = tuple(zip(by_role[woofer_role].repeat_responses, by_role[tweeter_role].repeat_responses)) if by_role else ()
        fit = fit_summed_alignment(
            freqs, W, T, reference=summed_alignment, band_hz=fit_band,
            woofer_role=woofer_role, tweeter_role=tweeter_role,
            fc_hz=fc_hz, anchor_delay_us=anchor_delay_us, seed_delay_us=seed_delay_us,
            delay_bounds_us=alignment_delay_bounds_us,
            repeats=tuple((w.complex_tf, t.complex_tf) for w, t in repeats),
            saved=(polarity_sign, delay_us) if applied_alignment is not None else None,
        )
        left_anchor_lobe = abs(fit.delay_us - anchor_delay_us) > half_period_us(fc_hz)
        if applied_alignment is not None:
            verification = timing_verification(
                fit.saved_residual_rms_db, fit.saved_repeat_noise_db, snr_short=branch_snr_insufficient,
                graph_mismatch=[target for summed in summed_takes for target in summed.unmodelled_targets],
            )
        elif fit_held_back(fit.margin_db, fit.repeat_spread_db, left_anchor_lobe) is None:
            alignment_objective = ALIGNMENT_COMMITTED_SUMMED_FIT
            delay_us, polarity_sign = fit.delay_us, fit.polarity_sign
    timing_verdict = {
        ALIGNMENT_COMMITTED_SUMMED_FIT: TIMING_MEASURED, ALIGNMENT_SAVED_TIMING: TIMING_SAVED,
    }.get(alignment_objective, TIMING_NEEDS_MEASUREMENT)
    polarity_agrees_with_sum = (polarity_sign == alignment.polarity_sign
                                if alignment_objective == ALIGNMENT_COMMITTED_SUMMED_FIT else None)
    log_event(logger, "program_analysis.alignment_selection",
              objective=alignment_objective, timing_verdict=timing_verdict,
              delay_us=delay_us, polarity=polarity_label(polarity_sign),
              fit_delay_us=fit.delay_us if fit else None,
              residual_rms_db=fit.residual_rms_db if fit else None,
              margin_db=fit.margin_db if fit else None,
              repeat_spread_db=fit.repeat_spread_db if fit else None,
              repeat_spread_us=fit.repeat_spread_us if fit else None, repeat_count=fit.repeat_count if fit else None,
              fit_band_hz=fit.band_hz if fit else None, timing_needs=timing_needs,
              polarity_agrees_with_sum=polarity_agrees_with_sum)
    snap_delta_us = None if anchor_delay_us is None else delay_us - anchor_delay_us
    # INDEPENDENTLY ALIGNED: how coherently this capture's two branches can sum at all, a
    # property of the measurement and not of the delay selection.
    predicted_aligned = predicted_branch_sum(
        W,
        T,
        trim_w,
        trim_t,
        polarity_sign,
    )
    ripple = _ripple_db(freqs, predicted_aligned, lo_clamped, hi)
    return CrossoverCandidate(
        polarity=polarity_label(polarity_sign),
        delay_us=delay_us,
        predicted_ripple_db=ripple,
        confidence=alignment.confidence,
        timing_fit=fit, timing_needs=timing_needs,
        timing_verdict=timing_verdict, timing_saved=applied_alignment, timing_verification=verification,
        timing_graph_fingerprint=summed_alignment.graph_fingerprint if fit and summed_alignment else None,
        alignment_seed_delay_us=seed_delay_us,
        anchor_delay_us=anchor_delay_us,
        snap_delta_us=snap_delta_us,
        snap_found=snap_found,
        alignment_objective=alignment_objective,
        seed_polarity_sign=alignment.polarity_sign,
        left_anchor_lobe=left_anchor_lobe,
        polarity_agrees_with_sum=polarity_agrees_with_sum,
    )


def _analyze_verify(
    program, capture, sample_rate, global_offset, locations,
    calibration, geometry, frame_ledger,
) -> ProgramAnalysis:
    seg = program.segment("sweep_verify")
    full_ir, pre = deconvolve_window(
        capture,
        seg, global_offset + seg.start_sample, sample_rate
    )
    summed = driver_response(
        "summed", full_ir, sample_rate,
        calibration=calibration, ambient_report=None, fc_hz=None,
        radiated_band_hz=_radiated_band_hz(seg),
        geometry=geometry,
    )
    summed = replace(
        summed, late_energy=impulse_late_energy(full_ir, sample_rate_hz=sample_rate),
        impulse=recorded_impulse(full_ir, pre, seg, sample_rate),
    )
    pilots, linearity_ok, channel_map_ok, pilot_snr_ok = _pilot_verdicts(
        program, capture, sample_rate, locations, global_offset=global_offset,
    )
    integrity = _verify_capture_integrity(program, sample_rate, locations, frame_ledger)
    ambient = _pilot_ambient_samples(program, capture, global_offset)
    return ProgramAnalysis(
        phase=program.phase,
        stimulus_id=program.stimulus_id,
        locations=tuple(locations),
        summed_response=summed,
        pilots=pilots,
        linearity_ok=linearity_ok,
        channel_map_ok=channel_map_ok,
        pilot_snr_ok=pilot_snr_ok,
        capture_integrity=integrity,
        glitch_detected=integrity.glitched,
        sweep_over_ambient_db=(None if ambient is None
                               else _sweep_over_ambient_db(full_ir, pre, seg, ambient, sample_rate)),
    )
