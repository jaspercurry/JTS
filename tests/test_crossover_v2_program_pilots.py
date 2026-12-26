# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import json
import logging
import math
from dataclasses import replace

import numpy as np
import pytest
from scipy.signal import fftconvolve, resample_poly

from jasper.active_speaker.run import take_verdict as capture_dispatch
from jasper.active_speaker import refusals as refusal_copy
from jasper.audio_measurement.stimulus.frequency_band import FrequencyBand
from jasper.audio_measurement.stimulus.program import (
    AMBIENT_SEGMENT_ID,
    KIND_COURTESY_TONE,
    KIND_PILOT,
    KIND_SILENCE,
    RoleBand,
    _finalize,
    build_check_program,
    build_measure_program,
    build_verify_program,
    render_program_pcm,
)
from jasper.audio_measurement.mic.frame_ledger import reconcile_capture_frames
from jasper.audio_measurement.program_analysis.model import (
    INTEGRITY_CHECK_SWEEP_HEARD,
    MeasurementGeometry,
    MeasurementPriors,
)
from jasper.audio_measurement.program_analysis.summary import analysis_diagnostic_summary
from jasper.audio_measurement.program_analysis.dispatch import analyze_program_capture
from jasper.audio_measurement.program_analysis.locate import locate_global_offset, locate_segments
from jasper.audio_measurement.program_analysis.model import (
    PILOT_STEP_MIN_SNR_DB,
    INTEGRITY_CHECK_CLIPPED_RUN,
    INTEGRITY_CHECK_CAPTURE_OVERRUN,
    INTEGRITY_CHECK_SWEEP_SCHEDULE,
    INTEGRITY_FAIL,
    INTEGRITY_NOT_EVALUATED,
    INTEGRITY_PASS,
    PILOT_MIN_SNR_DB,
    SWEEP_LOCATE_CONFIDENCE_FLOOR,
    SWEEP_SCHEDULE_RESIDUAL_CEILING_MS,
    CaptureIntegrity,
    SegmentLocation,
)
from jasper.audio_measurement.program_analysis.verify_integrity import _verify_capture_integrity
from jasper.audio_measurement.program_analysis.check import (
    _pilot_ambient_samples,
    AMBIENT_MIN_USABLE_FRACTION,
)
from tests._log_events import event_fields, event_records

SR = 48_000
FC_HZ = 1600.0
GLOBAL_OFFSET = 900
_ANALYSIS_LOGGER = "jasper.audio_measurement.program_analysis"


def _roles() -> list[RoleBand]:
    return [
        RoleBand("woofer", 0, FrequencyBand(150.0, 6000.0)),
        RoleBand("tweeter", 1, FrequencyBand(300.0, 20000.0)),
    ]


def _measure_program(with_pilots: bool = True, courtesy_prelude: bool = False):
    kwargs = {}
    if with_pilots:
        kwargs = {
            "leading_pilot_gains_db": (-22.0, -12.0),
            "pilot_duration_s": 0.5,
        }
    return build_measure_program(
        {"woofer": -11.0, "tweeter": -13.0}, _roles(),
        sweep_durations={"woofer": 1.0, "tweeter": 0.8},
        courtesy_prelude=courtesy_prelude,
        **kwargs,
    )


def _band_impulse(delay: int, f_lo: float, f_hi: float, amp: float, n: int = 4096) -> np.ndarray:
    imp = np.zeros(n)
    imp[delay] = amp
    spectrum = np.fft.rfft(imp)
    freqs = np.fft.rfftfreq(n, 1.0 / SR)
    spectrum[(freqs < f_lo) | (freqs > f_hi)] = 0.0
    return np.fft.irfft(spectrum, n)


def _synthesize(program, *, noise: float = 1e-4, seed: int = 0) -> np.ndarray:
    pcm = render_program_pcm(program)
    woofer_ir = _band_impulse(200, 150.0, 6000.0, 1.0)
    tweeter_ir = _band_impulse(225, 300.0, 20000.0, 0.7)
    mono = np.zeros(pcm.shape[0], dtype=np.float64)
    mono += fftconvolve(pcm[:, 0], woofer_ir)[: pcm.shape[0]]
    if pcm.shape[1] >= 2:
        mono += fftconvolve(pcm[:, 1], tweeter_ir)[: pcm.shape[0]]
    cap = np.concatenate([np.zeros(GLOBAL_OFFSET), mono, np.zeros(20_000)])
    if noise:
        cap = cap + np.random.default_rng(seed).normal(0.0, noise, cap.size)
    return cap


_N3_MEASURE_TAIL_IDS = [
    "sweep_w", "gap_w_t", "sweep_t", "gap_t_w",
    "sweep_w_rep", "gap_w_t_rep", "sweep_t_rep", "gap_t_w_rep",
    "sweep_w_rep2", "gap_w_t_rep2", "sweep_t_rep2",
    "tail",
]


def test_measure_default_layout_is_unchanged_without_pilots():
    """Without a pilot pair only the pilots go: the repeat count stays (#1668)."""
    prog = _measure_program(with_pilots=False)
    ids = [seg.segment_id for seg in prog.segments]
    assert ids == ["guard", *_N3_MEASURE_TAIL_IDS]


def test_measure_leading_pilot_pair_layout_and_gains():
    prog = _measure_program()
    ids = [seg.segment_id for seg in prog.segments]
    # Without its own room window, `_pilot_observations` has no noise floor to judge the
    # pilots against, and the SNR guard cannot fire (#1810).
    assert ids[:6] == [
        "ambient",
        "pilot_woofer_lo", "pilot_gap_woofer_lo",
        "pilot_woofer_hi", "pilot_gap_woofer_hi",
        "guard",
    ]
    assert ids[6:] == _N3_MEASURE_TAIL_IDS
    lo = prog.segment("pilot_woofer_lo")
    hi = prog.segment("pilot_woofer_hi")
    assert lo.kind == KIND_PILOT and hi.kind == KIND_PILOT
    assert lo.role == "woofer" and lo.channel == 0
    assert hi.gain_db - lo.gain_db == pytest.approx(10.0)
    # Pilots ride the woofer's measurement band.
    assert lo.f1_hz == pytest.approx(150.0)
    assert lo.f2_hz == pytest.approx(6000.0)


def test_measure_pilot_role_selectable_and_validated():
    prog = build_measure_program(
        {"woofer": -11.0, "tweeter": -13.0}, _roles(),
        sweep_durations={"woofer": 1.0, "tweeter": 0.8},
        leading_pilot_gains_db=(-22.0, -12.0),
        leading_pilot_role="tweeter",
    )
    assert prog.segment("pilot_tweeter_lo").channel == 1
    with pytest.raises(ValueError):
        build_measure_program(
            {"woofer": -11.0, "tweeter": -13.0}, _roles(),
            leading_pilot_gains_db=(-22.0, -12.0),
            leading_pilot_role="mid",
        )
    with pytest.raises(ValueError):
        build_measure_program(
            {"woofer": -11.0, "tweeter": -13.0}, _roles(),
            leading_pilot_gains_db=(-22.0,),
        )


def test_verify_leading_pilot_pair_is_mono_summed():
    prog = build_verify_program(
        FC_HZ, sweep_s=1.5,
        leading_pilot_gains_db=(-22.0, -12.0), pilot_duration_s=0.5,
    )
    assert prog.channels == 1
    ids = [seg.segment_id for seg in prog.segments]
    assert ids[:5] == [
        "ambient",
        "pilot_summed_lo", "pilot_gap_summed_lo",
        "pilot_summed_hi", "pilot_gap_summed_hi",
    ]
    pilot = prog.segment("pilot_summed_lo")
    assert pilot.channel == 0 and pilot.role == "summed"
    legacy = build_verify_program(FC_HZ, sweep_s=1.5)
    assert [s.segment_id for s in legacy.segments] == ["guard", "sweep_verify", "tail"]


def test_pilot_gaps_are_silence():
    prog = _measure_program()
    for seg in prog.segments:
        if seg.segment_id.startswith("pilot_gap_"):
            assert seg.kind == KIND_SILENCE


def test_measure_pilot_linearity_clean_capture_passes():
    prog = _measure_program()
    cap = _synthesize(prog)
    res = analyze_program_capture(
        prog, cap, SR,
        priors=MeasurementPriors(crossover_fc_hz=FC_HZ),
        geometry=MeasurementGeometry(),
    )
    assert res.linearity_ok is True
    assert len(res.pilots) == 1
    assert res.pilots[0].captured_delta_db == pytest.approx(10.0, abs=0.5)
    # The pilot pair does not disturb the sweep-anchored drift verdict.
    assert not res.glitch_detected
    assert res.candidate is not None


@pytest.mark.parametrize("phase,keep_fraction,snr_valid,level_solved", [
    (phase, fraction, valid, solved)
    for phase in ("check", "measure", "verify")
    for fraction, valid in ((1.0, True), (0.7, True), (None, None), (0.1, None))
    if phase != "check" or fraction is not None
    for solved in ((True, False) if phase == "check" and valid is None else (True,))
])
def test_pilot_linearity_requires_usable_ambient(phase, keep_fraction, snr_valid, level_solved):
    prog = (build_check_program(_roles()[:1], ambient_s=1.0, pilot_duration_s=0.5,
                                pilot_levels_db=(-22.0, -12.0), base_peak_dbfs=0.0)
            if phase == "check" else _measure_program() if phase == "measure" else _verify_pilot_program())
    ambient = prog.segment(AMBIENT_SEGMENT_ID)
    if keep_fraction is None:
        prog = _finalize(prog.phase, prog.channels,
                         [seg for seg in prog.segments if seg != ambient], prog.total_samples)
    cap = _synthesize(prog)
    # AGC-compress the HI pilot only: the programmed 10 dB step reads ~4 dB.
    role = "summed" if phase == "verify" else "woofer"
    hi = prog.segment(f"pilot_{role}_hi")
    start = GLOBAL_OFFSET + hi.start_sample
    cap[start:start + hi.n_samples] *= 10.0 ** (-6.0 / 20.0)
    if keep_fraction is not None and keep_fraction < 1.0:
        dropped = int((1.0 - keep_fraction) * ambient.n_samples)
        cap = cap[GLOBAL_OFFSET + ambient.start_sample + dropped:]
    res = analyze_program_capture(
        prog, cap, SR, priors=MeasurementPriors(crossover_fc_hz=FC_HZ),
    )
    if phase == "check" and snr_valid is None:
        res = replace(res, gain_plan=replace(res.gain_plan, snr_floor_ok=level_solved))
    pilot, = res.pilots
    assert pilot.snr_valid is snr_valid
    assert res.pilot_snr_ok is snr_valid
    assert pilot.linearity_ok is res.linearity_ok is (False if snr_valid is True else None)
    assert pilot.captured_delta_db == pytest.approx(4.0, abs=0.5)
    summary = analysis_diagnostic_summary(res)
    assert summary.get("linearity_ok") is res.linearity_ok
    assert summary.get("pilot_snr_ok") is res.pilot_snr_ok
    if snr_valid is True:
        assert math.isfinite(pilot.snr_db) and pilot.snr_db > PILOT_MIN_SNR_DB
        assert summary[f"{role}_pilot_snr_db"] == round(pilot.snr_db, 2)
    else:
        assert summary[f"{role}_pilot_snr_db"] is None
    verdict = capture_dispatch.assess(res, phase=phase, program=prog)
    fault = (refusal_copy.REASON_AGC_BEHAVIORAL_FAIL if snr_valid is True else
             refusal_copy.REASON_SNR_FLOOR if not level_solved else None)
    assert (verdict.ok, verdict.fault, verdict.next) == (fault is None, fault, "fix_and_retake" if fault else "accept")
    if phase == "check" and snr_valid is None:
        assert verdict.capabilities["level_solve"] is level_solved
    assert res.pilot_ambient == summary["pilot_ambient"] == verdict.evidence["pilot_ambient"] == (
        "present" if snr_valid is True else "unavailable")
    assert verdict.screens == []


def test_legacy_measure_program_reports_no_pilot_verdict():
    """``None`` is "no evidence"."""
    prog = _measure_program(with_pilots=False)
    cap = _synthesize(prog)
    res = analyze_program_capture(
        prog, cap, SR, priors=MeasurementPriors(crossover_fc_hz=FC_HZ),
    )
    assert res.linearity_ok is None
    assert res.pilots == ()


def test_verify_pilot_linearity_verdict_present():
    prog = build_verify_program(
        FC_HZ, sweep_s=1.5,
        leading_pilot_gains_db=(-22.0, -12.0), pilot_duration_s=0.5,
    )
    cap = _synthesize(prog)
    res = analyze_program_capture(prog, cap, SR, priors=MeasurementPriors(crossover_fc_hz=FC_HZ))
    assert res.linearity_ok is True
    assert res.summed_response is not None


def _verify_pilot_program():
    return build_verify_program(
        FC_HZ, sweep_s=1.5,
        leading_pilot_gains_db=(-22.0, -12.0), pilot_duration_s=0.5,
    )


@pytest.mark.parametrize("phase", ["measure", "verify"])
def test_pilot_snr_is_measured_not_infinite(phase):
    prog = _measure_program() if phase == "measure" else _verify_pilot_program()
    cap = _synthesize(prog)
    res = analyze_program_capture(
        prog, cap, SR, priors=MeasurementPriors(crossover_fc_hz=FC_HZ),
    )
    assert res.pilot_snr_ok is True
    assert math.isfinite(res.pilots[0].snr_db)
    assert res.pilots[0].snr_db > PILOT_MIN_SNR_DB


# Pilot gain, dB, that puts each phase's quiet pilot about 10 dB over this room.
_PILOT_AT_10_DB_SNR = {"measure": -11.0, "verify": -22.0}


@pytest.mark.parametrize("phase", ["measure", "verify"])
@pytest.mark.parametrize(("snr_offset_db", "squeeze_db", "window_lift_db", "fault"), [
    # #6113: true steps at 10-12 dB SNR, under the floor, are kept.
    (0.0, 0.0, 0.0, None),
    (2.0, 0.0, 0.0, None),
    # A step 3 dB short there names the room, never the recorder.
    (1.0, 3.0, 0.0, refusal_copy.REASON_PILOT_LEVEL_COLLAPSE),
    # Under `PILOT_STEP_MIN_SNR_DB` no step keeps a take: a squeeze under an AGC-lifted
    # window, a squeeze in a steady room, a buried pair.
    (-4.5, 1.0, 3.0, refusal_copy.REASON_PILOT_LEVEL_COLLAPSE),
    (-6.5, 0.75, 0.0, refusal_copy.REASON_PILOT_LEVEL_COLLAPSE),
    (-20.0, 0.0, 0.0, refusal_copy.REASON_PILOT_LEVEL_COLLAPSE),
])
def test_the_pilot_step_decides_a_take_from_its_snr_limit(phase, snr_offset_db, squeeze_db, window_lift_db, fault):
    prog = _measure_program() if phase == "measure" else _verify_pilot_program()
    cap = _synthesize(prog)
    role = "woofer" if phase == "measure" else "summed"
    for suffix, shift_db in (("lo", 0.0), ("hi", -squeeze_db)):
        seg = prog.segment(f"pilot_{role}_{suffix}")
        start = GLOBAL_OFFSET + seg.start_sample
        cap[start:start + seg.n_samples] *= 10.0 ** ((_PILOT_AT_10_DB_SNR[phase] + snr_offset_db + shift_db) / 20.0)
    room = np.random.default_rng(7).normal(0.0, 1e-2, cap.size)
    window = prog.segment(AMBIENT_SEGMENT_ID)
    start = GLOBAL_OFFSET + window.start_sample
    room[start:start + window.n_samples] *= 10.0 ** (window_lift_db / 20.0)
    res = analyze_program_capture(
        prog, cap + room, SR, priors=MeasurementPriors(crossover_fc_hz=FC_HZ),
    )
    pilot, = res.pilots
    assert pilot.snr_db < PILOT_MIN_SNR_DB
    assert (pilot.snr_db >= PILOT_STEP_MIN_SNR_DB) is (snr_offset_db >= 0)
    verdict = capture_dispatch.assess(res, phase=phase, program=prog)
    assert (verdict.ok, verdict.fault) == (fault is None, fault)
    assert [screen["code"] for screen in verdict.screens] == ([fault] if fault else [])


@pytest.mark.parametrize("phase", ["measure", "verify"])
def test_short_ambient_window_does_not_feed_the_channel_map_rise_test(phase):
    """The window feeds the level/SNR path ONLY."""
    prog = _measure_program() if phase == "measure" else _verify_pilot_program()
    cap = _synthesize(prog)
    res = analyze_program_capture(
        prog, cap, SR, priors=MeasurementPriors(crossover_fc_hz=FC_HZ),
    )
    pilot = res.pilots[0]
    assert pilot.channel_map_ok is None
    assert pilot.channel_map_target_rise_db is None
    assert pilot.channel_map_cross_rise_db is None
    # UNKNOWN: neither a PASS that was not measured nor a hard stop.
    assert res.channel_map_ok is None


@pytest.mark.parametrize("phase", ["measure", "verify"])
def test_measure_summary_omits_the_channel_map_flag_it_cannot_judge(phase):
    """These phases thread no ambient window into the channel-map check, so the flag
    stays ``None``."""
    prog = _measure_program() if phase == "measure" else _verify_pilot_program()
    res = analyze_program_capture(
        prog, _synthesize(prog), SR, priors=MeasurementPriors(crossover_fc_hz=FC_HZ),
    )
    summary = analysis_diagnostic_summary(res)
    assert "channel_map_ok" not in summary
    assert summary["linearity_ok"] is True
    assert summary["pilot_snr_ok"] is True


@pytest.mark.parametrize("kept_samples_delta,expect_evidence", [(0, True), (-1, False)])
def test_pilot_ambient_min_usable_fraction_boundary(
    kept_samples_delta, expect_evidence,
):
    """Supply the offset: a one-sample correlation error can cross the boundary."""
    prog = _measure_program()
    ambient = prog.segment("ambient")
    kept = int(AMBIENT_MIN_USABLE_FRACTION * ambient.n_samples) + kept_samples_delta
    global_offset = -(ambient.start_sample + ambient.n_samples - kept)
    capture = np.zeros(prog.total_samples, dtype=np.float64)
    got = _pilot_ambient_samples(prog, capture, global_offset)
    if expect_evidence:
        assert got is not None and got.size == kept
    else:
        assert got is None


def test_pilot_ambient_samples_is_none_without_a_window():
    prog = _measure_program(with_pilots=False)
    capture = np.zeros(prog.total_samples, dtype=np.float64)
    assert _pilot_ambient_samples(prog, capture, 0) is None


@pytest.mark.parametrize("delta_db,clock_slip", [(0.15, False), (1.0, False), (1.0, True)])
def test_repeat_level_delta_is_disclosed_but_clock_glitches_remain(delta_db, clock_slip):
    prog = _measure_program()
    cap = _synthesize(prog)
    rep = prog.segment("sweep_w_rep2")
    start = GLOBAL_OFFSET + rep.start_sample
    cap[start:start + rep.n_samples] *= 10.0 ** (-delta_db / 20.0)
    if clock_slip:
        cap = resample_poly(cap, 1001, 1000)
    res = analyze_program_capture(
        prog, cap, SR, priors=MeasurementPriors(crossover_fc_hz=FC_HZ),
    )
    assert res.drift is not None
    assert res.drift.repeat_level_delta_db == pytest.approx(delta_db, abs=0.01)
    assert ("epsilon_out_of_bound" in res.drift.glitch_inputs) is clock_slip
    assert res.drift.glitch_detected is res.glitch_detected is clock_slip


def test_repeat_level_uses_in_band_rms():
    prog = _measure_program()
    cap = _synthesize(prog)
    rep = prog.segment("sweep_w_rep2")
    start = GLOBAL_OFFSET + rep.start_sample
    n = 480  # 10 ms at 48 kHz
    t = np.arange(n) / SR
    transient = 0.6 * np.sin(2 * np.pi * 60.0 * t)  # dwarfs the ~0.33 sweep peak
    mid = start + rep.n_samples // 2
    cap[mid:mid + n] += transient
    res = analyze_program_capture(
        prog, cap, SR, priors=MeasurementPriors(crossover_fc_hz=FC_HZ),
    )
    by_id = {loc.segment_id: loc for loc in res.locations}
    peak_delta = abs(by_id["sweep_w"].peak_dbfs - by_id["sweep_w_rep2"].peak_dbfs)
    assert peak_delta > 0.3
    assert res.drift is not None
    assert res.drift.repeat_level_delta_db < peak_delta / 10
    assert res.glitch_detected is False


# Courtesy-tone prelude (#1677): a longer pre-roll must change no verdict on the same
# capture.


def test_measure_courtesy_prelude_clean_capture_still_passes_every_gate():
    prog = _measure_program(courtesy_prelude=True)
    assert prog.segment("courtesy_tone_ch0").kind == KIND_COURTESY_TONE
    cap = _synthesize(prog)
    res = analyze_program_capture(
        prog, cap, SR,
        priors=MeasurementPriors(crossover_fc_hz=FC_HZ),
        geometry=MeasurementGeometry(),
    )
    assert res.linearity_ok is True
    assert res.glitch_detected is False
    assert res.candidate is not None


def test_measure_courtesy_prelude_sweep_residuals_match_no_prelude_capture():
    """Same capture, same noise seed: ``locate_global_offset`` anchors on the first
    REAL stimulus either way."""
    plain = _measure_program(courtesy_prelude=False)
    prelude = _measure_program(courtesy_prelude=True)
    cap_plain = _synthesize(plain, seed=7)
    cap_prelude = _synthesize(prelude, seed=7)

    off_plain, _first_plain, stim_plain, _amb = locate_global_offset(plain, cap_plain, SR)
    locs_plain = {
        loc.segment_id: loc
        for loc in locate_segments(plain, cap_plain, SR, off_plain, stim_plain)
    }
    off_prelude, _first_prelude, stim_prelude, _amb = locate_global_offset(prelude, cap_prelude, SR)
    locs_prelude = {
        loc.segment_id: loc
        for loc in locate_segments(prelude, cap_prelude, SR, off_prelude, stim_prelude)
    }
    for seg_id in ("sweep_w", "sweep_t", "sweep_w_rep", "sweep_t_rep", "sweep_w_rep2", "sweep_t_rep2"):
        plain_loc = locs_plain[seg_id]
        prelude_loc = locs_prelude[seg_id]
        # rel=1e-4: the captures differ in length by the prelude's 3.6 s, so the
        # resample inside ``locate_global_offset`` can round a few ULPs differently.
        assert prelude_loc.residual_samples == pytest.approx(plain_loc.residual_samples, abs=0.01)
        assert prelude_loc.confidence == pytest.approx(plain_loc.confidence, rel=1e-4)
        # Two equally broken locates would also agree.
        assert plain_loc.confidence > 0.5


def test_measure_courtesy_prelude_tone_segments_located_like_silence():
    """A tone is never in STIMULUS_KINDS, so no search runs for it."""
    prog = _measure_program(courtesy_prelude=True)
    cap = _synthesize(prog)
    global_offset, _first, stimuli, _amb = locate_global_offset(prog, cap, SR)
    locations = locate_segments(prog, cap, SR, global_offset, stimuli)
    by_id = {loc.segment_id: loc for loc in locations}
    for seg_id in ("courtesy_tone_ch0", "courtesy_tone_ch1"):
        loc = by_id[seg_id]
        assert loc.kind == KIND_COURTESY_TONE
        assert loc.residual_samples == 0.0
        assert loc.confidence == 1.0
        assert loc.located_start == loc.scheduled_start


def test_measure_courtesy_prelude_first_stimulus_is_still_the_leading_pilot():
    """The correlation must never anchor on the tone."""
    prog = _measure_program(courtesy_prelude=True)
    cap = _synthesize(prog)
    global_offset, first, _stimuli, _amb = locate_global_offset(prog, cap, SR)
    assert first.segment_id == "pilot_woofer_lo"
    assert first.kind == KIND_PILOT


def test_verify_courtesy_prelude_clean_capture_still_passes():
    prog = build_verify_program(
        FC_HZ, sweep_s=1.5,
        leading_pilot_gains_db=(-22.0, -12.0), pilot_duration_s=0.5,
        courtesy_prelude=True,
    )
    assert prog.segment("courtesy_tone_ch0").kind == KIND_COURTESY_TONE
    cap = _synthesize(prog)
    res = analyze_program_capture(
        prog, cap, SR, priors=MeasurementPriors(crossover_fc_hz=FC_HZ),
    )
    assert res.linearity_ok is True
    assert res.summed_response is not None


def _unreported_ledger(received_frames: int = 1_000_000):
    """The frame ledger of a capture with no recorder report (#2094)."""
    return reconcile_capture_frames(None, received_frames=received_frames)


def _statuses(integrity) -> dict[str, str]:
    return {c.name: c.status for c in integrity.checks}


def _reasons(integrity) -> dict[str, str]:
    return {c.name: c.reason for c in integrity.checks}


def _splice(cap: np.ndarray, at: int, samples: int) -> np.ndarray:
    """Insert ``samples`` of silence at ``at``: everything after it arrives LATE."""
    return np.concatenate([cap[:at], np.zeros(samples), cap[at:]])


def test_verify_clean_capture_records_a_real_integrity_verdict():
    """The one check that CANNOT run here says so by name."""
    prog = _verify_pilot_program()
    cap = _synthesize(prog)
    res = analyze_program_capture(
        prog, cap, SR, priors=MeasurementPriors(crossover_fc_hz=FC_HZ),
    )
    integrity = res.capture_integrity
    assert integrity is not None
    assert _statuses(integrity) == {
        # #2094: raw samples come with no recorder report.
        INTEGRITY_CHECK_CAPTURE_OVERRUN: INTEGRITY_NOT_EVALUATED,
        INTEGRITY_CHECK_SWEEP_HEARD: INTEGRITY_PASS,
        INTEGRITY_CHECK_SWEEP_SCHEDULE: INTEGRITY_PASS,
        INTEGRITY_CHECK_CLIPPED_RUN: INTEGRITY_PASS,
    }
    # Only a not-evaluated check carries a reason.
    reasons = _reasons(integrity)
    assert all(reasons[name] for name in integrity.not_evaluated)
    assert reasons[INTEGRITY_CHECK_SWEEP_HEARD] == ""
    # The measured figures are disclosed on a PASS too.
    assert integrity.locate_confidence_min is not None
    assert integrity.locate_confidence_min >= SWEEP_LOCATE_CONFIDENCE_FLOOR
    assert integrity.schedule_residual_ms_worst is not None
    assert (
        abs(integrity.schedule_residual_ms_worst) <= SWEEP_SCHEDULE_RESIDUAL_CEILING_MS
    )
    assert integrity.clipped_segments == ()
    assert integrity.glitched is False
    assert res.glitch_detected is False


def test_verify_splice_fails_the_schedule_check_and_flips_glitch_detected():
    """A mid-capture insertion between the leading pilots and the summed sweep (#1971)."""
    prog = _verify_pilot_program()
    cap = _synthesize(prog)
    sweep = prog.segment("sweep_verify")
    inserted = int(round(2.0 * SWEEP_SCHEDULE_RESIDUAL_CEILING_MS * 1e-3 * SR))
    spliced = _splice(cap, GLOBAL_OFFSET + sweep.start_sample - 100, inserted)
    res = analyze_program_capture(
        prog, spliced, SR, priors=MeasurementPriors(crossover_fc_hz=FC_HZ),
    )
    integrity = res.capture_integrity
    assert integrity is not None
    assert integrity.failed == (INTEGRITY_CHECK_SWEEP_SCHEDULE,)
    assert integrity.glitched is True
    assert res.glitch_detected is True
    # A splice, not a level problem.
    assert _statuses(integrity)[INTEGRITY_CHECK_SWEEP_HEARD] == INTEGRITY_PASS
    # SIGNED: everything after the insertion arrived LATE.
    assert integrity.schedule_residual_ms_worst is not None
    assert integrity.schedule_residual_ms_worst > SWEEP_SCHEDULE_RESIDUAL_CEILING_MS


def test_verify_clip_fails_the_clipped_run_check():
    prog = _verify_pilot_program()
    cap = _synthesize(prog)
    sweep = prog.segment("sweep_verify")
    clipped = cap.copy()
    at = GLOBAL_OFFSET + sweep.start_sample + 5_000
    clipped[at:at + 8] = 1.0
    res = analyze_program_capture(
        prog, clipped, SR, priors=MeasurementPriors(crossover_fc_hz=FC_HZ),
    )
    integrity = res.capture_integrity
    assert integrity is not None
    assert integrity.failed == (INTEGRITY_CHECK_CLIPPED_RUN,)
    assert integrity.clipped_segments == ("sweep_verify",)
    assert res.glitch_detected is True


def test_verify_analysis_always_carries_an_integrity_record():
    """``None`` means "no evidence" to the conductor's gate, so the live analyze seam
    must never produce it."""
    for prog in (
        _verify_pilot_program(),
        build_verify_program(FC_HZ, sweep_s=1.5),  # pilot-less
    ):
        res = analyze_program_capture(
            prog, _synthesize(prog), SR,
            priors=MeasurementPriors(crossover_fc_hz=FC_HZ),
        )
        assert res.capture_integrity is not None
        assert res.glitch_detected == res.capture_integrity.glitched


def test_measure_analysis_carries_no_verify_integrity_record():
    """MEASURE keeps ``estimate_drift`` as its glitch owner: a record here would be a
    second answer."""
    prog = _measure_program()
    res = analyze_program_capture(
        prog, _synthesize(prog), SR, priors=MeasurementPriors(crossover_fc_hz=FC_HZ),
    )
    assert res.capture_integrity is None
    assert res.drift is not None


def test_verify_integrity_rides_the_retained_capture_sidecar():
    prog = _verify_pilot_program()
    cap = _synthesize(prog)
    sweep = prog.segment("sweep_verify")
    clipped = cap.copy()
    at = GLOBAL_OFFSET + sweep.start_sample + 5_000
    clipped[at:at + 8] = 1.0
    summary = analysis_diagnostic_summary(analyze_program_capture(
        prog, clipped, SR, priors=MeasurementPriors(crossover_fc_hz=FC_HZ),
    ))
    assert summary["integrity_failed"] == INTEGRITY_CHECK_CLIPPED_RUN
    assert summary["integrity_not_evaluated"] == INTEGRITY_CHECK_CAPTURE_OVERRUN
    assert summary["integrity_clipped_segments"] == "sweep_verify"
    assert summary["integrity_locate_confidence_min"] is not None
    assert summary["integrity_schedule_residual_ms_worst"] is not None


def _sweep_location(*, confidence: float, residual: float) -> SegmentLocation:
    return SegmentLocation(
        segment_id="sweep_verify", kind="summed_sweep", role=None,
        scheduled_start=1_000, located_start=int(1_000 + residual),
        residual_samples=residual, confidence=confidence,
        peak_dbfs=-12.0, clipped=False,
    )


def test_unheard_sweep_leaves_the_schedule_check_not_evaluated():
    """A sweep that the locator could barely find lands in the wrong place and THEN
    shows a huge residual."""
    prog = _verify_pilot_program()
    huge = 10.0 * SWEEP_SCHEDULE_RESIDUAL_CEILING_MS * 1e-3 * SR
    integrity = _verify_capture_integrity(prog, SR, [
        _sweep_location(
            confidence=SWEEP_LOCATE_CONFIDENCE_FLOOR - 0.01, residual=huge,
        ),
    ], _unreported_ledger())
    statuses = _statuses(integrity)
    assert statuses[INTEGRITY_CHECK_SWEEP_HEARD] == INTEGRITY_FAIL
    assert statuses[INTEGRITY_CHECK_SWEEP_SCHEDULE] == INTEGRITY_NOT_EVALUATED
    assert "not confidently located" in (
        _reasons(integrity)[INTEGRITY_CHECK_SWEEP_SCHEDULE]
    )
    assert integrity.failed == (INTEGRITY_CHECK_SWEEP_HEARD,)
    assert integrity.schedule_residual_ms_worst == pytest.approx(huge / SR * 1000.0)


def test_sweep_exactly_at_the_confidence_floor_is_heard():
    prog = _verify_pilot_program()
    integrity = _verify_capture_integrity(prog, SR, [
        _sweep_location(confidence=SWEEP_LOCATE_CONFIDENCE_FLOOR, residual=0.0),
    ], _unreported_ledger())
    assert _statuses(integrity)[INTEGRITY_CHECK_SWEEP_HEARD] == INTEGRITY_PASS


def test_no_summed_sweep_located_is_not_evaluated_never_a_pass():
    prog = _verify_pilot_program()
    integrity = _verify_capture_integrity(prog, SR, [], _unreported_ledger())
    statuses = _statuses(integrity)
    assert statuses[INTEGRITY_CHECK_SWEEP_HEARD] == INTEGRITY_NOT_EVALUATED
    assert statuses[INTEGRITY_CHECK_SWEEP_SCHEDULE] == INTEGRITY_NOT_EVALUATED
    # Nothing to inspect for a clipped run either.
    assert statuses[INTEGRITY_CHECK_CLIPPED_RUN] == INTEGRITY_NOT_EVALUATED
    assert integrity.failed == ()
    # UNEXAMINED, not clean: only ``not_evaluated`` tells the two apart, not
    # ``glitched``.
    assert integrity.glitched is False
    assert set(integrity.not_evaluated) == set(statuses)
    assert integrity.locate_confidence_min is None
    assert integrity.schedule_residual_ms_worst is None


def test_default_capture_integrity_is_empty_not_clean():
    """"Was this examined" is a question for the checks, never for the bool."""
    empty = CaptureIntegrity()
    assert empty.checks == ()
    assert empty.failed == () and empty.not_evaluated == ()
    assert empty.glitched is False


def test_integrity_to_dict_is_json_safe_and_carries_the_reasons():
    prog = _verify_pilot_program()
    integrity = _verify_capture_integrity(prog, SR, [
        _sweep_location(confidence=0.9, residual=3.0),
    ], _unreported_ledger())
    record = json.loads(json.dumps(integrity.to_dict()))
    assert record["glitched"] is False
    by_name = {c["name"]: c for c in record["checks"]}
    assert by_name[INTEGRITY_CHECK_SWEEP_HEARD]["status"] == INTEGRITY_PASS
    assert "reason" not in by_name[INTEGRITY_CHECK_SWEEP_HEARD]
    assert by_name[INTEGRITY_CHECK_CAPTURE_OVERRUN]["reason"]
    assert record["clipped_segments"] == []


def test_integrity_warns_only_on_a_failure_and_names_both_lists(caplog):
    """The event names both lists: "a check failed" is not "a check never ran"."""
    prog = _verify_pilot_program()
    over_ceiling = SWEEP_SCHEDULE_RESIDUAL_CEILING_MS * 1e-3 * SR * 3
    with caplog.at_level(logging.WARNING, logger=_ANALYSIS_LOGGER):
        _verify_capture_integrity(prog, SR, [
            _sweep_location(confidence=0.9, residual=over_ceiling),
        ], _unreported_ledger())
    fields = event_fields(caplog, "program_analysis.capture_integrity")
    assert fields["failed"] == INTEGRITY_CHECK_SWEEP_SCHEDULE
    assert fields["not_evaluated"] == INTEGRITY_CHECK_CAPTURE_OVERRUN
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=_ANALYSIS_LOGGER):
        _verify_capture_integrity(prog, SR, [
            _sweep_location(confidence=0.9, residual=0.0),
        ], _unreported_ledger())
    assert not event_records(caplog, "program_analysis.capture_integrity")
