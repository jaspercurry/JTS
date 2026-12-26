# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Per-take recording integrity and the next capture action."""

from __future__ import annotations

import logging
from dataclasses import asdict, replace
from typing import TYPE_CHECKING, Any, Mapping, NamedTuple

from jasper.active_speaker import refusals as reasons
from jasper.active_speaker.capture.play_context import stimulus_peak_dbfs
from jasper.active_speaker.declaration.preset import spl_raise_bound_db_spl
from jasper.active_speaker.plan.stimuli import back_off_gain
from jasper.active_speaker.refusals import TakeCharge, TakeNext, TakeVerdict
from jasper.audio_measurement.mic.calibration import MicSensitivity
from jasper.audio_measurement.mic.wired_capture import WIRED_POST_ROLL_S
from jasper.audio_measurement.program_analysis.check import alignment_snr_gain_adjustment
from jasper.audio_measurement.program_analysis.model import (
    DRIVER_SNR_ALIGNMENT_KEY, GAIN_MAX_DIGITAL_PEAK_DBFS, INTEGRITY_CHECK_SWEEP_HEARD, PILOT_MIN_SNR_DB,
    SWEEP_LOCATE_CONFIDENCE_FLOOR, SWEEP_SCHEDULE_RESIDUAL_CEILING_MS, DriverResponse, ProgramAnalysis,
)
from jasper.audio_measurement.program_analysis.summary import driver_alignment_snr_verdict, driver_snr_verdict
from jasper.audio_measurement.response.level import LevelReading, solve_gain
from jasper.audio_measurement.stimulus.program import (
    KIND_PILOT, KIND_SUMMED_SWEEP, KIND_SWEEP, STIMULUS_KINDS, is_level_probe,
)
from jasper.audio_measurement.stimulus.ramp import MAX_STEP_DB
from jasper.platform.biquad import RESPONSE_SAMPLE_RATE_HZ as REQUIRED_SAMPLE_RATE_HZ
from jasper.platform.control_client import read_output_volume
from jasper.platform.json_fields import finite_float
from jasper.platform.log_event import log_event

if TYPE_CHECKING:
    from jasper.active_speaker.plan.programs import PoseLevel
    from jasper.audio_measurement.stimulus.program import ExcitationProgram

# Clip retries lower stimulus gain, never the admitted hardware ceiling.
SAME_POSE_DRIFT_DB = 2.0
ACROSS_POSE_DRIFT_DB = 6.0
CLIP_RETRY_BACKOFF_DB = 3.0
#: dB a VERIFY sweep's impulse must clear its take's ambient floor by; real
#: jts3 takes read 9.1 dB and up.
SWEEP_OVER_AMBIENT_MIN_DB = 6.0


def capped_gain_ceilings(
    caps_dbfs: Mapping[str, float], session_volume_db: float, ceilings: Mapping[str, float],
) -> dict[str, float]:
    return {role: back_off_gain(ceiling, session_volume_db, cap)
            for role, ceiling in ceilings.items() if (cap := caps_dbfs.get(role)) is not None}


def level_drift_verdict(
    *, loudest_half_second_db_spl: float | None, level_reference_db_spl: float | None, same_pose: bool,
) -> TakeVerdict:
    delta = (loudest_half_second_db_spl - level_reference_db_spl
             if loudest_half_second_db_spl is not None and level_reference_db_spl is not None else None)
    drifted = delta is not None and abs(delta) > (SAME_POSE_DRIFT_DB if same_pose else ACROSS_POSE_DRIFT_DB)
    return TakeVerdict(not drifted, fault=reasons.REASON_LEVEL_DRIFT_AT_SESSION_GAIN if drifted else None,
                       next="retake_same" if drifted else "accept", charge="none",
                       evidence={key: value for key, value in
                                 (("loudest_half_second_db_spl", loudest_half_second_db_spl), ("level_delta_db", delta))
                                 if value is not None})


class _LevelTarget(NamedTuple):
    """A play's highest step's reading in dB SPL and its loudest reading, against
    its pose's target, and the peak it played at."""

    reading: LevelReading
    loudest: LevelReading
    target_db_spl: float
    peak_dbfs: float
    rule: PoseLevel

    @property
    def gap_db(self) -> float:
        return self.target_db_spl - self.reading.level_db


def _stop_gain(analysis: ProgramAnalysis, program: ExcitationProgram) -> float | None:
    """The gain of the burst a stopped probe was playing as it stopped: the last to
    start before its capture's post-roll. ``None`` without a frame count (ADR-0411)."""
    if analysis.frame_ledger is None:
        return None
    stopped = analysis.frame_ledger.received_frames - WIRED_POST_ROLL_S * program.sample_rate_hz
    started = [(location.scheduled_start, program.segment(location.segment_id).gain_db)
               for location in analysis.locations
               if location.kind in (KIND_SWEEP, KIND_SUMMED_SWEEP) and location.scheduled_start <= stopped]
    return max(started)[1] if started else None


def _level_target(analysis: ProgramAnalysis, spl: Mapping[str, Any],
                  program: ExcitationProgram | None, rule: PoseLevel) -> _LevelTarget | None:
    """The play's highest located sweep in dB SPL and its loudest one (ADR-0364,
    ADR-0411), held to its pose's target, never above the admission bound under its
    own stop (ADR-0361). A stopped probe leaves out the burst its stop cut short,
    unless it is the only one (ADR-0365, ADR-0411)."""
    sens_factor_db = finite_float(spl.get("sens_factor_db"))
    stop = finite_float(spl.get("ceiling_db_spl"))
    peak = stimulus_peak_dbfs(program) if program is not None else None
    if not analysis.stimulus_levels or sens_factor_db is None or stop is None or program is None or peak is None:
        return None
    to_spl = MicSensitivity(sens_factor_db).db_spl_from_dbfs
    readings = [replace(reading, level_db=to_spl(reading.level_db),
                        floor_db=None if reading.floor_db is None else to_spl(reading.floor_db))
                for reading in sorted(analysis.stimulus_levels, key=lambda reading: reading.gain_db)]
    if (spl.get("stopped_at_db_spl") is not None and len(readings) > 1
            and _stop_gain(analysis, program) in (None, readings[-1].gain_db)):
        readings.pop()
    return _LevelTarget(readings[-1], max(readings, key=lambda reading: reading.level_db),
                        min(rule.target_db_spl, spl_raise_bound_db_spl(stop) - rule.tolerance_db),
                        peak, rule)


def _level_retake(level: _LevelTarget, *, probe: bool) -> TakeVerdict:
    """A retake at the gain that lands ``level`` just under its target (ADR-0364),
    never more than one probe step over the gain its loudest reading solves
    (ADR-0411). A probe's evidence names how far its take's ceiling holds it
    under that gain (ADR-0365). A probe is the take's own level step, never a
    failure: it names no fault."""
    def solve(reading: LevelReading) -> float:
        return solve_gain(reading, target_db=level.target_db_spl,
                          tolerance_db=level.rule.tolerance_db, max_raise_db=level.rule.max_raise_db)
    solved = solve(level.reading)
    evidence: dict[str, float | bool | str] = {}
    if (bound := solve(level.loudest) + MAX_STEP_DB) < solved:
        solved = bound
        evidence.update(level_bound_gain_db=level.loudest.gain_db, level_bound_db_spl=level.loudest.level_db)
    if probe and (shortfall := solved - level.peak_dbfs) > 0:
        evidence["level_shortfall_db"] = shortfall
    return TakeVerdict(False, fault=None if probe else reasons.REASON_LEVEL_OFF_TARGET,
                       next="retake_louder" if level.gap_db > 0 else "retake_quieter",
                       charge="replay" if probe else "speaker", next_gain_db=solved, evidence=evidence)


def _pilots_heard(analysis: ProgramAnalysis) -> bool | None:
    """The pilots cleared the room: over their SNR floor, or with a step read
    inside tolerance, which ``linearity_ok`` judges only from
    ``PILOT_STEP_MIN_SNR_DB`` up. ``None`` without pilot SNR evidence."""
    if analysis.pilot_snr_ok is None:
        return None
    return analysis.pilot_snr_ok or analysis.linearity_ok is True


def _frames_lost(analysis: ProgramAnalysis) -> bool:
    return bool(analysis.frame_ledger and analysis.frame_ledger.lost_at)


def pilot_screens(analysis: ProgramAnalysis, *, program: ExcitationProgram | None = None) -> list[dict[str, Any]]:
    if _pilots_heard(analysis) is not False:
        return []
    bands = {segment.role: [segment.f1_hz, segment.f2_hz] for segment in program.segments
             if segment.kind == KIND_PILOT} if program else {}
    return [{"code": reasons.REASON_PILOT_LEVEL_COLLAPSE, "blocking": True,
             "evidence": {"pilot_snr_ok": False, "pilot_ambient": analysis.pilot_ambient, "required_snr_db": PILOT_MIN_SNR_DB,
                          "ambient_report": analysis.ambient_report,
                          "pilots": [{**asdict(pilot), "snr_db": finite_float(pilot.snr_db),
                                      "band_hz": bands.get(pilot.role)} for pilot in analysis.pilots]}}]


def assess(
    analysis: ProgramAnalysis, *, phase: str, program: ExcitationProgram | None = None,
    spl: Mapping[str, Any] | None = None, spl_stop_db_spl: float | None = None,
    gain_ceiling_db: Mapping[str, float] | None = None, caps_dbfs: Mapping[str, float] | None = None,
    session_volume_db: float = 0.0, raise_rides_next: bool = False, reads_timing: bool = True,
    level_verdict: TakeVerdict | None = None, prior_verdict: TakeVerdict | None = None,
    pose_level: PoseLevel | None = None, level_asked_dbfs: float | None = None,
) -> TakeVerdict:
    spl = spl or {}
    probe = program is not None and is_level_probe(program)
    level = _level_target(analysis, spl, program, pose_level) if pose_level is not None else None
    # A take the microphone heard is levelled before its recording is judged; one it did
    # not hear is judged, never levelled blind; one its ceiling held under the peak it
    # asked for is kept too quiet, since a louder retake would replay it (ADR-0361). A
    # level probe is never kept: with no reading it trusts, it asks for the microphone
    # again (ADR-0365), unless its SPL watch did not stop it: it then played every burst up
    # to its take's ceiling, so no more level is available and the run stops (ADR-0422).
    # A take that lost frames is judged, never levelled: the loss can cut a sweep's loudest
    # period (ADR-0443).
    capped = (level is not None and level.gap_db > 0 and level_asked_dbfs is not None
              and level.peak_dbfs < level_asked_dbfs)
    if prior_verdict is None and _stimulus_locate_ok(analysis, program) and not _frames_lost(analysis):
        if probe and (level is None or not level.reading.trusted):
            prior_verdict = TakeVerdict(False, fault=reasons.REASON_SNR_FLOOR, next="fix_and_retake", charge="operator")
        elif level is not None and (probe or (abs(level.gap_db) > level.rule.tolerance_db and not capped)):
            prior_verdict = _level_retake(level, probe=probe)
    verdict = prior_verdict if prior_verdict is not None else _assess_recording(
        analysis, phase=phase, program=program, spl=spl, spl_stop_db_spl=spl_stop_db_spl,
        gain_ceiling_db=gain_ceiling_db or {}, caps_dbfs=caps_dbfs, session_volume_db=session_volume_db,
        raise_rides_next=raise_rides_next, reads_timing=reads_timing)
    # Removal condition: see the output mute guard in preflight.py.
    if prior_verdict is None and verdict.fault == reasons.REASON_LOCATE_FAILED:
        output_volume = read_output_volume()
        if output_volume.get("muted") is True:
            log_event(logging.getLogger(__name__), "active_speaker.measurement_output_muted", fields=output_volume)
            verdict = replace(verdict, fault=reasons.REASON_MEASUREMENT_OUTPUT_MUTED,
                              next="stop", charge="none", next_gain_db=None,
                              evidence={**verdict.evidence, **output_volume})
    if (probe and verdict.fault in (reasons.REASON_SNR_FLOOR, reasons.REASON_LOCATE_FAILED)
            and spl.get("stopped_at_db_spl") is None):
        verdict = replace(verdict, fault="level_unreachable", next="stop", charge="none")
    verdict = replace(verdict, screens=[] if verdict.fault == reasons.REASON_MEASUREMENT_OUTPUT_MUTED
                      else pilot_screens(analysis, program=program))
    if level is not None:
        verdict = replace(verdict, evidence={**verdict.evidence, "level_db_spl": level.reading.level_db,
                                             **({"level_floor_db_spl": level.reading.floor_db}
                                                if level.reading.floor_db is not None else {}),
                                             "level_target_db_spl": level.target_db_spl,
                                             **({"level_capped": True} if capped else {})})
        if verdict.next == "retake_louder" and verdict.next_gain_db is not None:
            # No retake raises a take past its pose's target.
            verdict = replace(verdict, next_gain_db=min(verdict.next_gain_db, level.peak_dbfs + level.gap_db))
    if level_verdict is None:
        return verdict
    verdict = replace(verdict, evidence={**verdict.evidence, **level_verdict.evidence})
    if verdict.ok and verdict.next == "accept" and not level_verdict.ok:
        return replace(verdict, ok=False, fault=level_verdict.fault, next=level_verdict.next,
                       charge=level_verdict.charge, next_gain_db=level_verdict.next_gain_db)
    return verdict


def _capture_evidence(analysis: ProgramAnalysis, schedule_residual_ms: float | None) -> dict[str, float | bool | str]:
    """What the capture read as a whole: its meter, anchor, clock, schedule and levels."""
    anchor, drift = analysis.anchor, analysis.drift
    stimuli = [loc for loc in analysis.locations if loc.kind in STIMULUS_KINDS]
    locate_confidences: dict[str, float] = {}
    for loc in stimuli:
        if loc.kind == KIND_SWEEP:
            key = f"locate_confidence.{loc.role or 'summed'}"
            locate_confidences[key] = min(locate_confidences.get(key, loc.confidence), loc.confidence)
    figures = {
        **{f"anchor_{name}": getattr(anchor, name, None) for name in (
            "presence", "confidence", "runner_up_presence", "runner_up_confidence", "pair_presence",
            "pair_runner_up_presence", "witnesses_tried", "corroborated")},
        "epsilon_ppm": drift.epsilon_ppm if drift else None,
        "max_residual_samples": drift.max_residual_samples if drift else None,
        "schedule_residual_ms_worst": schedule_residual_ms,
        "repeat_level_delta_db": drift.repeat_level_delta_db if drift else None,
        "discontinuity_samples": analysis.discontinuity_samples,
        "peak_dbfs": max((loc.peak_dbfs for loc in stimuli), default=None),
        "locate_confidence_min": min((loc.confidence for loc in stimuli), default=None),
        "sweep_over_ambient_db": analysis.sweep_over_ambient_db,
        **locate_confidences,
    }
    return {
        "mic_meter_status": analysis.mic_meter_status or "unmeasured",
        "pilot_ambient": analysis.pilot_ambient,
        "anchor_ambiguous": analysis.anchor_ambiguous or bool(anchor and anchor.ambiguous),
        "glitch_detected": bool(analysis.glitch_detected),
        "frame_loss": _frames_lost(analysis),
        "glitch_inputs": ",".join(drift.glitch_inputs) if drift else "",
        **{key: value if isinstance(value, bool) else float(value) for key, value in figures.items() if value is not None},
    }


def _snr_evidence(response: DriverResponse, decision: str) -> dict[str, float | bool | str]:
    """The band that decides one of a response's two SNR verdicts, and the verdict."""
    snr = response.snr or {}
    block, verdict = ((snr, driver_snr_verdict(response)) if decision == "magnitude" else
                      (snr.get(DRIVER_SNR_ALIGNMENT_KEY, {}), driver_alignment_snr_verdict(response)))
    band_id = (block.get("worst_relevant") or {}).get("band_id")
    band: Mapping[str, Any] = next((row for row in block.get("bands", ()) if row.get("band_id") == band_id), {})
    figures = {"band_id": None if band_id is None else str(band_id),
               **{key: finite_float(band.get(key)) for key in ("estimated_snr_db", "shortfall_db")},
               "verdict": verdict or "unknown"}
    return {f"snr.{response.role}.{decision}.{key}": value for key, value in figures.items() if value is not None}


class _Recording:
    """One take's recording: its evidence, and the gains and ceilings its retakes start from."""

    def __init__(self, analysis: ProgramAnalysis, *, phase: str, program: ExcitationProgram | None,
                 ceilings: Mapping[str, float]) -> None:
        self.analysis, self.phase, self.program, self.ceilings = analysis, phase, program, ceilings
        self.gains = {seg.role or "summed": seg.gain_db for seg in program.segments
                      if seg.kind in STIMULUS_KINDS} if program is not None else {}
        self.sample_rate = program.sample_rate_hz if program else REQUIRED_SAMPLE_RATE_HZ
        schedule_residual_ms, self.sweep_confidence_min = _sweep_schedule_diag_fields(analysis, self.sample_rate)
        self.evidence = _capture_evidence(analysis, schedule_residual_ms)
        self.responses = (*analysis.driver_responses, *((analysis.summed_response,) if analysis.summed_response else ()))
        for response in self.responses:
            for decision in ("magnitude", DRIVER_SNR_ALIGNMENT_KEY):
                self.evidence.update(_snr_evidence(response, decision))
        if analysis.alignment is not None:
            self.evidence.update(alignment_status=analysis.alignment.status, delay_us=float(analysis.alignment.delay_us))

    def _asking(self, targets: Mapping[str, float]) -> dict[str, Any]:
        """A retake at ``targets``: its program peak, and each role's gain in the evidence."""
        return {"next_gain_db": max({**self.gains, **targets}.values()) if targets else None,
                "evidence": {**self.evidence, **{f"next_gain_db.{role}": float(gain) for role, gain in targets.items()}}}

    def _refuse(self, code: str, *, next: TakeNext = "fix_and_retake", charge: TakeCharge = "operator",
                targets: Mapping[str, float] | None = None, ok: bool = False) -> TakeVerdict:
        return TakeVerdict(ok, fault=code, next=next, charge=charge, **self._asking(targets or {}))

    def _quiet(self, code: str, *, charge: TakeCharge = "operator") -> TakeVerdict:
        adjusted, levels = alignment_snr_gain_adjustment(self.analysis.driver_responses, self.gains, self.ceilings)
        self.evidence.update(levels)
        return self._refuse(code, next="retake_louder" if adjusted else "fix_and_retake",
                            charge="speaker" if adjusted else charge, targets=adjusted)

    def fault(self) -> TakeVerdict | None:
        """The first fault of the recording, in the order a cause hides the ones after it; ``None`` when it reads."""
        analysis, check, integrity = self.analysis, self.phase == "check", self.analysis.capture_integrity
        if self.evidence["frame_loss"]:
            return self._refuse(reasons.REASON_CAPTURE_OVERRUN, next="retake_same", charge="speaker")
        over_ambient = analysis.sweep_over_ambient_db
        if _pilots_heard(analysis) is True and over_ambient is not None and over_ambient < SWEEP_OVER_AMBIENT_MIN_DB:
            return self._refuse(reasons.REASON_SWEEP_MISSING, next="retake_same", charge="speaker")
        if not _stimulus_locate_ok(analysis, self.program):
            return self._quiet(reasons.REASON_LOCATE_FAILED)
        if self.evidence["anchor_ambiguous"]:
            return self._refuse(reasons.REASON_ANCHOR_AMBIGUOUS)
        if analysis.delta_implausible:
            return (self._refuse(reasons.REASON_PILOT_STEP_IMPLAUSIBLE) if analysis.pilot_snr_ok is True
                    else self._quiet(reasons.REASON_SNR_FLOOR))
        if check and analysis.channel_map_ok is False:
            self.evidence.update({f"{reasons.CHANNEL_MAP_FAILED_PREFIX}{pilot.role}": True
                                  for pilot in analysis.pilots if pilot.channel_map_ok is False})
            return self._refuse(reasons.REASON_CHANNEL_MAP_MISMATCH, next="stop", charge="none", ok=True)
        if _pilots_heard(analysis) is False:
            return self._quiet(reasons.REASON_SNR_FLOOR if check else reasons.REASON_PILOT_LEVEL_COLLAPSE)
        # Retire when locate can resolve the timeline without a corroborating witness.
        if analysis.anchor is not None and analysis.anchor.corroborated is False:
            return self._quiet(reasons.REASON_ANCHOR_TOO_QUIET, charge="speaker" if self.gains else "operator")
        schedule_ok = _sweep_schedule_ok(analysis, self.sample_rate)
        if (not schedule_ok and self.sweep_confidence_min is not None
                and self.sweep_confidence_min < SWEEP_LOCATE_CONFIDENCE_FLOOR):
            return self._quiet(reasons.REASON_LOCATE_FAILED)
        if integrity is not None and INTEGRITY_CHECK_SWEEP_HEARD in integrity.failed:
            return self._quiet(reasons.REASON_LOCATE_FAILED)
        if any(loc.clipped for loc in analysis.locations if loc.kind in STIMULUS_KINDS):
            return self._refuse(reasons.REASON_CLIPPED, next="retake_quieter", charge="speaker",
                                targets={role: gain - CLIP_RETRY_BACKOFF_DB for role, gain in self.gains.items()})
        if analysis.glitch_detected or (analysis.discontinuity_samples or 0) != 0 or (integrity and integrity.failed):
            return self._refuse(reasons.REASON_DRIFT_BASELINES_DISAGREE, next="retake_same", charge="speaker")
        if not schedule_ok:
            self.evidence["guard"] = "sweep_schedule"
            return self._refuse(reasons.REASON_DRIFT_BASELINES_DISAGREE, next="retake_same", charge="speaker")
        level_solved = analysis.gain_plan is not None and analysis.gain_plan.snr_floor_ok
        if analysis.linearity_ok is False:
            return self._refuse(reasons.REASON_NOISY_ROOM_LINEARITY if check and analysis.gain_plan and not level_solved
                                else reasons.REASON_AGC_BEHAVIORAL_FAIL)
        if check and not level_solved:
            return self._quiet(reasons.REASON_SNR_FLOOR)
        return None

    def accept(self, *, headroom_db: float | None, alignment_ceiling_db: Mapping[str, float] | None,
               raise_rides_next: bool, reads_timing: bool) -> TakeVerdict:
        """The recording is kept; its drivers' alignment SNR may ask a raise, by up to ``headroom_db`` (ADR-0433)."""
        drivers = self.analysis.driver_responses
        alignment_only = (self.phase == "measure" and bool(self.responses)
                          and all(driver_snr_verdict(response) != "insufficient" for response in self.responses))
        ceiling_db = alignment_ceiling_db if alignment_only and headroom_db is not None else None
        adjusted, levels = alignment_snr_gain_adjustment(
            drivers, self.gains, self.ceilings, alignment_ceiling_db=ceiling_db,
            alignment_limit_reason=("spl_unobserved" if headroom_db is None else "ceiling_unavailable")
                                   if alignment_only and ceiling_db is None else None,
            max_raise_db=headroom_db or 0.0,
        )
        self.evidence.update(levels)
        kept = TakeVerdict(True, evidence=self.evidence)
        # No decision reads the timing of a take off the mark, so its alignment asks no raise.
        if not adjusted or (alignment_only and not reads_timing):
            return kept

        def short_at_raise(role: str) -> bool:
            # In the same room, a replay reads a role's alignment SNR higher by its raise.
            shortfall = finite_float(levels.get(f"alignment.{role}.alignment_snr_shortfall_db")) or 0.0
            return shortfall > (adjusted[role] - self.gains[role] if role in adjusted else 0.0)

        asked = self._asking(adjusted)
        if alignment_only and (raise_rides_next or any(short_at_raise(response.role) for response in drivers)):
            # The raise rides the run's later takes, or a replay at it could not reach the floor.
            return replace(kept, evidence=asked["evidence"])
        return replace(kept, next="retake_louder", charge="speaker", **asked)


def _assess_recording(
    analysis: ProgramAnalysis, *, phase: str, program: ExcitationProgram | None,
    spl: Mapping[str, Any], spl_stop_db_spl: float | None,
    gain_ceiling_db: Mapping[str, float], caps_dbfs: Mapping[str, float] | None,
    session_volume_db: float, raise_rides_next: bool, reads_timing: bool,
) -> TakeVerdict:
    if phase not in {"check", "measure", "verify"}:
        raise ValueError(f"unsupported assessment phase: {phase}")
    digital_ceiling_db = None
    if caps_dbfs is not None:
        gain_ceiling_db = capped_gain_ceilings(caps_dbfs, session_volume_db, gain_ceiling_db)
        digital_ceiling_db = capped_gain_ceilings(caps_dbfs, session_volume_db,
                                                  dict.fromkeys(caps_dbfs, GAIN_MAX_DIGITAL_PEAK_DBFS))
    recording = _Recording(analysis, phase=phase, program=program, ceilings=gain_ceiling_db)
    if (fault := recording.fault()) is not None:
        return fault
    peak_spl, stop = (finite_float(spl.get(key)) for key in ("max_window_db_spl", "ceiling_db_spl"))
    headroom = (max(0.0, spl_raise_bound_db_spl(spl_stop_db_spl, measured_stop_db_spl=stop) - peak_spl)
                if peak_spl is not None and stop is not None and spl_stop_db_spl is not None else None)
    return recording.accept(headroom_db=headroom, alignment_ceiling_db=digital_ceiling_db,
                            raise_rides_next=raise_rides_next, reads_timing=reads_timing)


def _unanchored_sweep_roles(analysis: ProgramAnalysis) -> frozenset[str | None]:
    """Sweep roles a branch program's leading pilot pair does NOT anchor. Empty
    for every other program, and whenever no pilot named a role."""
    anchored = {pilot.role for pilot in analysis.pilots}
    if analysis.branch_diagnostic is None or not anchored:
        return frozenset()
    return frozenset(loc.role for loc in analysis.locations
                     if loc.kind == KIND_SWEEP and loc.role not in anchored)


def _sweep_schedule_ok(analysis: ProgramAnalysis, sample_rate_hz: int) -> bool:
    """Check sweep timing against the schedule, or the first sweep for an unanchored role."""
    sweeps = [loc for loc in analysis.locations if loc.kind == KIND_SWEEP]
    if not sweeps:
        return True
    unanchored = _unanchored_sweep_roles(analysis)
    reference: dict[str | None, float] = {}
    for loc in sweeps:
        if loc.role in unanchored:
            reference.setdefault(loc.role, loc.residual_samples)
    for loc in sweeps:
        residual_ms = abs(loc.residual_samples - reference.get(loc.role, 0.0)) / sample_rate_hz * 1000.0
        if residual_ms > SWEEP_SCHEDULE_RESIDUAL_CEILING_MS:
            return False
    return True


def _sweep_schedule_diag_fields(
    analysis: ProgramAnalysis, sample_rate_hz: int,
) -> tuple[float | None, float | None]:
    """The SIGNED residual, ms, of the sweep with the largest absolute residual,
    and the lowest locate confidence, over the ``KIND_SWEEP`` sweeps; ``(None,
    None)`` when there are none."""
    sweeps = [loc for loc in analysis.locations if loc.kind == KIND_SWEEP]
    if not sweeps:
        return None, None
    worst = max(sweeps, key=lambda loc: abs(loc.residual_samples))
    residual_ms_worst = worst.residual_samples / sample_rate_hz * 1000.0
    confidence_min = min(loc.confidence for loc in sweeps)
    return residual_ms_worst, confidence_min


# A located stimulus below this correlation confidence reads as "couldn't hear
# the speaker" (locate_failed).
LOCATE_MIN_CONFIDENCE = 0.1


def _stimulus_locate_ok(analysis: ProgramAnalysis, program: ExcitationProgram | None = None) -> bool:
    """False when any ROLE's stimuli all failed the locate-confidence floor.

    Per ROLE: a max() over the whole capture clears on one located segment while
    an entire driver was inaudible, and per SEGMENT is too strict (a two-level
    pilot pair's quiet side sits 10 dB under its loud side and locates more
    coarsely). Role-less stimuli (a summed sweep) group together. A level probe
    was heard when it read a burst (ADR-0442).
    """
    if program is not None and is_level_probe(program):
        return bool(analysis.stimulus_levels)
    by_role: dict[str | None, float] = {}
    for loc in analysis.locations:
        if loc.kind not in STIMULUS_KINDS:
            continue
        best = by_role.get(loc.role)
        if best is None or loc.confidence > best:
            by_role[loc.role] = loc.confidence
    if not by_role:
        return False
    return all(best >= LOCATE_MIN_CONFIDENCE for best in by_role.values())
