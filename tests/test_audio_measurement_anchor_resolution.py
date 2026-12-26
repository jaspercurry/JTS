# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""A knife-edge peak gate must not report ``locate_failed`` on a clean capture (#2093)."""
from __future__ import annotations

from dataclasses import replace

import logging

import numpy as np
import pytest
from scipy.signal import fftconvolve, resample_poly

from jasper.audio_measurement.program import (
    AMBIENT_SEGMENT_ID,
    KIND_SUMMED_SWEEP,
    KIND_SWEEP,
    STIMULUS_KINDS,
    RoleBand,
    build_check_program,
    build_measure_program,
    build_verify_program,
    render_program_pcm,
    segment_stimulus,
)
from jasper.audio_measurement.admission.excitation_admission import FrequencyBand
from jasper.active_speaker.crossover_v2 import capture_dispatch as cd
from jasper.audio_measurement.program_analysis import locate as locate_mod
from jasper.audio_measurement.program_analysis.model import (
    DriftEstimate,
    DISCONTINUITY_UNRESOLVED,
    ANCHOR_DISCRIMINATION_RATIO,
    CHANNEL_MAP_TARGET_RISE_DB,
    LOCATOR_RATE_HZ,
    SEGMENT_SEARCH_S,
    SWEEP_LOCATE_CONFIDENCE_FLOOR,
)
from jasper.audio_measurement.program_analysis.model import INTEGRITY_CHECK_SWEEP_HEARD, MeasurementPriors
from jasper.audio_measurement.program_analysis.dispatch import analyze_program_capture
from jasper.audio_measurement.program_analysis.check import _band_rms_dbfs
from jasper.audio_measurement.program_analysis.locate import (
    _earliest_strong_peak,
    _locate_in_window,
    _stimulus_shape,
    locate_global_offset,
    locate_segments,
)

from tests._log_events import event_fields, event_fields_in, event_records

SR = 48_000
FC_HZ = 1600.0
GLOBAL_OFFSET = 900
_ANALYSIS_LOGGER = "jasper.audio_measurement.program_analysis"

# dB relative to the captured quiet pilot. On this fixture +0 dB stays on pilot_lo, and
# +3 dB and above snaps to pilot_hi. +15 dB would trip the unrelated clipped-run check.
KNIFE_EDGE_BURST_DB = 6.0


def _band_impulse(delay: int, f_lo: float, f_hi: float, amp: float, n: int = 4096):
    imp = np.zeros(n)
    imp[delay] = amp
    spectrum = np.fft.rfft(imp)
    freqs = np.fft.rfftfreq(n, 1.0 / SR)
    spectrum[(freqs < f_lo) | (freqs > f_hi)] = 0.0
    return np.fft.irfft(spectrum, n)


def _low_shelf(ir: np.ndarray, shelf_db: float) -> np.ndarray:
    spectrum = np.fft.rfft(ir)
    spectrum[np.fft.rfftfreq(ir.size, 1.0 / SR) < 200.0] *= 10 ** (shelf_db / 20.0)
    return np.fft.irfft(spectrum, ir.size)


def _band_noise(n: int, f_lo: float, f_hi: float, rms: float, seed: int):
    x = np.random.default_rng(seed).normal(0.0, 1.0, n)
    spectrum = np.fft.rfft(x)
    freqs = np.fft.rfftfreq(n, 1.0 / SR)
    spectrum[(freqs < f_lo) | (freqs > f_hi)] = 0.0
    y = np.fft.irfft(spectrum, n)
    return y / (np.sqrt(np.mean(y**2)) + 1e-18) * rms


def _check_roles() -> list[RoleBand]:
    return [
        RoleBand("woofer", 0, FrequencyBand(150.0, 6000.0)),
        RoleBand("tweeter", 1, FrequencyBand(300.0, 20000.0)),
    ]


def _verify_program(*, with_pilots: bool = True, sweep_band_hz=None):
    kwargs = {}
    if with_pilots:
        kwargs = {"leading_pilot_gains_db": (-22.0, -12.0), "pilot_duration_s": 0.5}
    return build_verify_program(
        FC_HZ, sweep_s=1.5, courtesy_prelude=True, sweep_band_hz=sweep_band_hz, **kwargs
    )


def _pristine(program, *, noise: float = 1e-4, seed: int = 0, ir=None) -> np.ndarray:
    pcm = render_program_pcm(program)
    if ir is None:
        ir = _band_impulse(200, 150.0, 6000.0, 1.0)
    mono = np.zeros(pcm.shape[0], dtype=np.float64)
    for ch in range(pcm.shape[1]):
        mono += fftconvolve(pcm[:, ch], ir)[: pcm.shape[0]]
    cap = np.concatenate([np.zeros(GLOBAL_OFFSET), mono, np.zeros(20_000)])
    return cap + np.random.default_rng(seed).normal(0.0, noise, cap.size)


def _knife_edge(program, *, burst_db: float = KNIFE_EDGE_BURST_DB) -> np.ndarray:
    """Clean, except for an in-band noise burst on the quiet pilot, as when someone speaks."""
    cap = _pristine(program)
    pilot = program.segment("pilot_summed_lo")
    start = GLOBAL_OFFSET + pilot.start_sample
    window = cap[start:start + pilot.n_samples]
    rms = float(np.sqrt(np.mean(window**2)))
    cap[start:start + pilot.n_samples] += _band_noise(
        pilot.n_samples, 150.0, 1000.0, rms * 10 ** (burst_db / 20.0), seed=11
    )
    return cap


def _pilot_spacing(program) -> int:
    return (program.segment("pilot_summed_hi").start_sample
            - program.segment("pilot_summed_lo").start_sample)


def _coarse_peak(program, capture) -> int:
    """The level-blind gate alone, before any interpretation."""
    stim = np.asarray(
        segment_stimulus(program.segment("pilot_summed_lo")), dtype=np.float64
    )
    down = max(1, int(round(SR / LOCATOR_RATE_HZ)))
    return _earliest_strong_peak(
        resample_poly(capture, 1, down), resample_poly(stim, 1, down)
    ) * down


def _located_arrival(program, capture) -> int:
    """Read back from ``locate_global_offset``, because a copy of its locate would drift."""
    offset, anchor, _stimuli, _amb = locate_global_offset(program, capture, SR)
    return offset + anchor.start_sample


def _witness_chosen_for(program) -> str:
    records: list[logging.LogRecord] = []
    handler = logging.Handler()
    handler.emit = records.append
    log = logging.getLogger(_ANALYSIS_LOGGER)
    log.addHandler(handler)
    level = log.level
    log.setLevel(logging.INFO)
    try:
        locate_global_offset(program, _pristine(program), SR)
    finally:
        log.removeHandler(handler)
        log.setLevel(level)
    fields = event_fields_in(records, "program_analysis.anchor")
    return fields["witness"]


def _sweep_confidence(analysis) -> float:
    return min(loc.confidence for loc in analysis.locations
               if loc.kind == KIND_SUMMED_SWEEP)


#: One table, so that both witness-confusability tests ask the same programs.
_SHIPPING_PROGRAMS = {
    "check": lambda: build_check_program(
        _check_roles(), ambient_s=1.0, pilot_duration_s=0.5
    ),
    "measure": lambda: _measure_program(courtesy_prelude=True),
    "verify": _verify_program,
}


def test_knife_edge_fixture_really_mis_locks_the_raw_locator():
    prog = _verify_program()
    spacing = _pilot_spacing(prog)
    true_lo = GLOBAL_OFFSET + prog.segment("pilot_summed_lo").start_sample

    assert abs(_coarse_peak(prog, _pristine(prog)) - true_lo) < 0.030 * SR
    mis = _coarse_peak(prog, _knife_edge(prog)) - true_lo
    assert abs(mis - spacing) < 0.030 * SR
    # Outside the per-segment search window, so every segment would read as missing.
    assert abs(mis) > 0.030 * SR


def test_pre_fix_offset_would_have_failed_this_capture():
    """Without the cross-check the sweep falls below the locate floor (#2093)."""
    prog = _verify_program()
    cap = _knife_edge(prog)
    first = prog.segment("pilot_summed_lo")
    pre_fix_offset = _located_arrival(prog, cap) - first.start_sample

    locations = locate_segments(prog, cap, SR, pre_fix_offset, {})
    confidence = min(loc.confidence for loc in locations
                     if loc.kind == KIND_SUMMED_SWEEP)
    assert confidence < SWEEP_LOCATE_CONFIDENCE_FLOOR

    repaired_offset, anchor, _stimuli, _amb = locate_global_offset(prog, cap, SR)
    assert repaired_offset != pre_fix_offset
    assert anchor.segment_id == "pilot_summed_hi"


@pytest.mark.parametrize("shelf_db", [0.0, 6.0, 12.0, 18.0])
def test_low_shelf_preserves_witness_corroboration_and_offset(monkeypatch, shelf_db):
    """At 18 dB of shelf the full-band margin of the sweep is under the floor (#5632)."""
    prog = _verify_program(sweep_band_hz=(30.0, 20_000.0))
    # A 12.5 ms low-band echo competes outside the ±5 ms main lobe.
    ir = (_band_impulse(1000, 30.0, 6000.0, 1.0)
          + _band_impulse(1600, 30.0, 180.0, 1.1))
    baseline, _, _, _ = locate_global_offset(prog, _pristine(prog, ir=ir), SR)
    cap = _pristine(prog, ir=_low_shelf(ir, shelf_db))
    offset, _, _, anchor = locate_global_offset(prog, cap, SR)

    assert anchor.corroborated is True
    assert offset == baseline
    integrity = analyze_program_capture(prog, cap, SR).capture_integrity
    assert INTEGRITY_CHECK_SWEEP_HEARD not in integrity.failed

    if shelf_db == 18.0:
        locate = locate_mod._locate_in_window
        monkeypatch.setattr(
            locate_mod, "_locate_in_window",
            lambda *args, band_hz=None, **kwargs: locate(*args, **kwargs),
        )
        _, _, _, raw_anchor = locate_global_offset(prog, cap, SR)
        assert raw_anchor.corroborated is False


def test_knife_edge_capture_locates_the_sweep_exactly_as_the_pristine_one():
    prog = _verify_program()
    pristine = analyze_program_capture(prog, _pristine(prog), SR)
    repaired = analyze_program_capture(prog, _knife_edge(prog), SR)

    assert _sweep_confidence(repaired) == pytest.approx(
        _sweep_confidence(pristine), abs=1e-4
    )
    assert _sweep_confidence(repaired) > SWEEP_LOCATE_CONFIDENCE_FLOOR
    assert INTEGRITY_CHECK_SWEEP_HEARD not in repaired.capture_integrity.failed
    assert repaired.capture_integrity.failed == ()


def test_repaired_anchor_puts_the_sweep_back_at_its_true_position():
    prog = _verify_program()
    cap = _knife_edge(prog)
    offset, _anchor, stimuli, _amb = locate_global_offset(prog, cap, SR)
    locations = locate_segments(prog, cap, SR, offset, stimuli)
    sweep = next(loc for loc in locations if loc.kind == KIND_SUMMED_SWEEP)
    true_start = GLOBAL_OFFSET + prog.segment(sweep.segment_id).start_sample
    assert abs(sweep.located_start - true_start) < 0.030 * SR


def test_garbage_capture_still_fails_and_the_anchor_does_not_move():
    prog = _verify_program()
    garbage = np.random.default_rng(4).normal(
        0.0, 1e-2, prog.total_samples + GLOBAL_OFFSET + 20_000
    )
    offset, anchor, _stimuli, _amb = locate_global_offset(prog, garbage, SR)

    assert anchor.segment_id == "pilot_summed_lo"
    assert offset == _located_arrival(prog, garbage) - anchor.start_sample

    res = analyze_program_capture(prog, garbage, SR)
    assert _sweep_confidence(res) < SWEEP_LOCATE_CONFIDENCE_FLOOR
    assert INTEGRITY_CHECK_SWEEP_HEARD in res.capture_integrity.failed


def test_silent_capture_still_fails():
    prog = _verify_program()
    silence = np.zeros(prog.total_samples + GLOBAL_OFFSET + 20_000)
    res = analyze_program_capture(prog, silence, SR)
    assert _sweep_confidence(res) < SWEEP_LOCATE_CONFIDENCE_FLOOR
    assert INTEGRITY_CHECK_SWEEP_HEARD in res.capture_integrity.failed


def test_witness_that_never_played_cannot_move_the_anchor():
    """CHECK's realistic miswire: one driver plays, and the silent one owns the witness pilot."""
    chk = build_check_program(_check_roles(), ambient_s=1.0, pilot_duration_s=0.5)
    pcm = render_program_pcm(chk)
    cap = np.concatenate([np.zeros(500), pcm[:, 0], np.zeros(5000)])
    cap = cap + np.random.default_rng(5).normal(0.0, 3e-5, cap.size)

    _offset, anchor, _stimuli, _amb = locate_global_offset(chk, cap, SR)
    assert anchor.segment_id == "pilot_woofer_lo"


@pytest.mark.parametrize("phase", ["check", "measure", "verify"])
def test_chosen_witness_is_never_confusable_with_itself_under_the_shift(phase):
    program = _SHIPPING_PROGRAMS[phase]()

    stimuli = [s for s in program.segments if s.kind in STIMULUS_KINDS]
    first = stimuli[0]
    shape = _stimulus_shape(first)
    candidates = [s for s in stimuli if _stimulus_shape(s) == shape]
    assert len(candidates) >= 2, f"{phase}: nothing to arbitrate"

    # From production's own event line: a second copy of the rule here would hide a drift.
    witness = program.segment(_witness_chosen_for(program))

    search = SEGMENT_SEARCH_S * SR
    shifts = {s.start_sample - first.start_sample for s in candidates} - {0}
    twins = [s.start_sample for s in stimuli
             if _stimulus_shape(s) == _stimulus_shape(witness)]
    for shift in shifts:
        for twin in twins:
            assert abs((witness.start_sample - shift) - twin) > search, (
                f"{phase}: witness {witness.segment_id} is confusable with a "
                f"same-shape segment under a {shift}-sample rival anchor"
            )


def test_program_without_shape_siblings_is_left_exactly_alone():
    prog = _verify_program(with_pilots=False)
    first = next(s for s in prog.segments if s.kind == KIND_SUMMED_SWEEP)

    offset, anchor, _stimuli, _amb = locate_global_offset(prog, _pristine(prog), SR)
    assert anchor.segment_id == first.segment_id
    assert abs(offset - GLOBAL_OFFSET) < 0.030 * SR


def test_anchor_decision_is_logged_with_its_margin(caplog):
    prog = _verify_program()
    with caplog.at_level(logging.INFO, logger=_ANALYSIS_LOGGER):
        locate_global_offset(prog, _knife_edge(prog), SR)
    fields = event_fields(caplog, "program_analysis.anchor")
    assert fields["anchor"] == "pilot_summed_hi"
    assert fields["witness"] == "sweep_verify"
    assert fields["corroborated"] == "true"
    assert fields["corrected"] == "true"
    assert any(r.levelno == logging.WARNING for r in caplog.records)
    # Both shifts share one baseline, so their difference is the gap between the two
    # candidate timelines: one pilot spacing.
    assert fields["runner_up_anchor"] == "pilot_summed_lo"
    spacing_ms = _pilot_spacing(prog) / SR * 1000.0
    separation = float(fields["shift_ms"]) - float(fields["runner_up_shift_ms"])
    assert separation == pytest.approx(-spacing_ms, abs=1.0)

    caplog.clear()
    with caplog.at_level(logging.INFO, logger=_ANALYSIS_LOGGER):
        locate_global_offset(prog, _pristine(prog), SR)
    fields = event_fields(caplog, "program_analysis.anchor")
    assert fields["anchor"] == "pilot_summed_lo"
    assert fields["corrected"] == "false"
    assert not any(r.levelno >= logging.WARNING for r in caplog.records)


def test_no_anchor_event_when_there_is_nothing_to_arbitrate(caplog):
    prog = _verify_program(with_pilots=False)
    with caplog.at_level(logging.INFO, logger=_ANALYSIS_LOGGER):
        locate_global_offset(prog, _pristine(prog), SR)
    assert event_records(caplog, "program_analysis.anchor") == []


# #2644: a CHECK capture with a wrong anchor was called a wiring fault. The rebuild below
# is synthetic; it gives the same ``channel_map_mismatch`` and the same near-tie anchor.


def _incident_program():
    """The incident's program: its per-role bases, and its pilot spacing of 1.310 s.
    The ambient window is 2 s, not the shipped 12 s: only a floor estimate is needed.
    """
    return build_check_program(
        [
            RoleBand("woofer", 0, FrequencyBand(60.0, 4000.0)),
            RoleBand("tweeter", 1, FrequencyBand(1600.0, 18000.0)),
        ],
        ambient_s=2.0,
        role_base_peak_dbfs={"woofer": -12.0, "tweeter": -45.01},
    )


def _incident_room(program, *, tone_rms: float, seed: int = 7) -> np.ndarray:
    pcm = render_program_pcm(program)
    irs = [
        _band_impulse(180, 150.0, 4000.0, 1.0),
        _band_impulse(150, 1600.0, 18000.0, 1.0),
    ]
    mono = np.zeros(pcm.shape[0])
    for ch in range(pcm.shape[1]):
        mono += fftconvolve(pcm[:, ch], irs[ch])[: pcm.shape[0]]
    cap = np.concatenate([np.zeros(GLOBAL_OFFSET), mono, np.zeros(20_000)])
    cap = cap + _band_noise(cap.size, 20.0, 100.0, tone_rms, seed)
    return cap + _band_noise(cap.size, 20.0, 20_000.0, 2e-4, seed + 1)


#: The rumble level (linear RMS) that gives the incident. 0.10 through 0.25 all mis-lock.
INCIDENT_TONE_RMS = 0.13
#: The same room without the rumble.
QUIET_TONE_RMS = 3e-3


def _use_full_band_locators(monkeypatch):
    monkeypatch.setattr(locate_mod, "_bandlimit", lambda samples, *args: samples)


def _check_screen(analysis) -> str | None:
    return cd.assess(analysis, phase="check").fault

def _anchor_separation(program, capture) -> float:
    """The winner's witness presence over the runner-up's, read from the event line."""
    records: list[logging.LogRecord] = []
    handler = logging.Handler()
    handler.emit = records.append
    log = logging.getLogger(_ANALYSIS_LOGGER)
    log.addHandler(handler)
    level = log.level
    log.setLevel(logging.INFO)
    try:
        locate_global_offset(program, capture, SR)
    finally:
        log.removeHandler(handler)
        log.setLevel(level)
    fields = event_fields_in(records, "program_analysis.anchor")
    runner_up = float(fields["runner_up_presence"])
    if runner_up <= 0.0:
        return float("inf")
    return float(fields["presence"]) / runner_up


def test_the_witness_is_confusable_one_gap_LATER_and_only_on_check():
    """A twin one gap LATER is why the near-tie guard has to exist."""
    exposed_later = {}
    for phase, build in _SHIPPING_PROGRAMS.items():
        program = build()
        stimuli = [s for s in program.segments if s.kind in STIMULUS_KINDS]
        first = stimuli[0]
        shape = _stimulus_shape(first)
        candidates = [s for s in stimuli if _stimulus_shape(s) == shape]
        witness = program.segment(_witness_chosen_for(program))
        search = SEGMENT_SEARCH_S * SR
        shifts = {s.start_sample - first.start_sample for s in candidates} - {0}
        twins = [s.start_sample for s in stimuli
                 if _stimulus_shape(s) == _stimulus_shape(witness)]
        for shift in shifts:
            for twin in twins:
                assert abs((witness.start_sample - shift) - twin) > search, (
                    f"{phase}: the EARLIER direction regressed"
                )
        exposed_later[phase] = any(
            abs((witness.start_sample + shift) - twin) <= search
            for shift in shifts for twin in twins
        )
    assert exposed_later == {"check": True, "measure": False, "verify": False}


def test_the_incident_capture_really_mis_locks_the_full_band_gate():
    """The precondition of every #2644 test below."""
    prog = _incident_program()
    cap = _incident_room(prog, tone_rms=INCIDENT_TONE_RMS)
    stim = np.asarray(segment_stimulus(prog.segment("pilot_woofer_lo")), np.float64)
    down = max(1, int(round(SR / LOCATOR_RATE_HZ)))
    cap_lo = resample_poly(cap, 1, down)
    stim_lo = resample_poly(stim, 1, down)

    true_lo = GLOBAL_OFFSET + prog.segment("pilot_woofer_lo").start_sample
    spacing = (prog.segment("pilot_woofer_hi").start_sample
               - prog.segment("pilot_woofer_lo").start_sample)
    assert abs(spacing / SR - 1.310) < 0.001

    full_band = _earliest_strong_peak(cap_lo, stim_lo) * down
    in_band = _earliest_strong_peak(
        cap_lo, stim_lo,
        band_hz=(prog.segment("pilot_woofer_lo").f1_hz,
                 prog.segment("pilot_woofer_lo").f2_hz),
        sample_rate=SR // down,
    ) * down
    assert abs(full_band - (true_lo + spacing)) < 0.030 * SR, "no mis-lock to repair"
    assert abs(in_band - true_lo) < 0.030 * SR


def test_the_quiet_pilots_in_band_snr_never_moved():
    """The rumble is out of the pilot's band, so a full-band score is the wrong instrument."""
    prog = _incident_program()
    seg = prog.segment("pilot_woofer_lo")
    ambient = prog.segment(AMBIENT_SEGMENT_ID)
    snrs = []
    for tone in (INCIDENT_TONE_RMS, QUIET_TONE_RMS):
        cap = _incident_room(prog, tone_rms=tone)
        pilot = cap[GLOBAL_OFFSET + seg.start_sample:
                    GLOBAL_OFFSET + seg.start_sample + seg.n_samples]
        room = cap[GLOBAL_OFFSET + ambient.start_sample:
                   GLOBAL_OFFSET + ambient.start_sample + ambient.n_samples]
        snrs.append(
            _band_rms_dbfs(pilot, SR, seg.f1_hz, seg.f2_hz)
            - _band_rms_dbfs(room, SR, seg.f1_hz, seg.f2_hz)
        )
    noisy, quiet = snrs
    assert noisy > 25.0
    assert abs(noisy - quiet) < 1.0, (
        f"the rumble must be out-of-band: {noisy:.1f} vs {quiet:.1f} dB"
    )


def test_a_misanchored_capture_has_no_valid_channel_map(monkeypatch):
    _use_full_band_locators(monkeypatch)
    prog = _incident_program()
    cap = _incident_room(prog, tone_rms=INCIDENT_TONE_RMS)

    separation = _anchor_separation(prog, cap)
    assert separation < ANCHOR_DISCRIMINATION_RATIO
    assert separation < 5.0, f"the coin flip is the point: {separation:.2f}x"

    analysis = analyze_program_capture(prog, cap, SR)
    assert analysis.channel_map_ok is False
    # No wiring can give this: the program commands +10 dB between the two pilots.
    woofer = next(p for p in analysis.pilots if p.role == "woofer")
    assert woofer.programmed_delta_db == pytest.approx(10.0)
    assert woofer.captured_delta_db < -50.0


def test_the_near_tie_guard_alone_turns_that_verdict_into_a_retake(monkeypatch):
    _use_full_band_locators(monkeypatch)
    prog = _incident_program()
    analysis = analyze_program_capture(
        prog, _incident_room(prog, tone_rms=INCIDENT_TONE_RMS), SR
    )
    assert analysis.anchor_ambiguous is True
    assert analysis.channel_map_ok is False, "the guard must not repair the map"
    assert _check_screen(analysis) == "anchor_ambiguous"


def test_the_impossible_delta_alone_turns_that_verdict_into_a_retake(monkeypatch):
    """The delta check without the near-tie guard (#2647)."""
    _use_full_band_locators(monkeypatch)
    prog = _incident_program()
    analysis = analyze_program_capture(
        prog, _incident_room(prog, tone_rms=INCIDENT_TONE_RMS), SR
    )
    assert analysis.delta_implausible is True
    assert analysis.channel_map_ok is False, "the guard must not repair the map"

    kind = cd.assess(replace(analysis, anchor_ambiguous=False,
                             anchor=replace(analysis.anchor, ambiguous=False)), phase="check").fault
    assert analysis.pilot_snr_ok is False, (
        "premise: this is the pilot_snr_ok=False shape -- test_integrity_verdict "
        "(tests/test_crossover_v2_capture_dispatch.py) pins the pilot_snr_ok=True "
        "shape, which resolves to pilot_step_implausible"
    )
    assert kind == "snr_floor"


def test_the_band_limited_locate_puts_the_whole_timeline_back():
    prog = _incident_program()
    cap = _incident_room(prog, tone_rms=INCIDENT_TONE_RMS)

    _offset, segment, _stimuli, anchor = locate_global_offset(prog, cap, SR)
    assert segment.segment_id == "pilot_woofer_lo"
    assert anchor.ambiguous is False
    assert _anchor_separation(prog, cap) > 100.0

    analysis = analyze_program_capture(prog, cap, SR)
    assert analysis.channel_map_ok is True
    assert analysis.anchor_ambiguous is False
    for pilot in analysis.pilots:
        assert pilot.captured_delta_db == pytest.approx(10.0, abs=0.5)
    # The rebuilt room is loud, so the gain solve may still refuse it, as a retriable finding.
    # Only the wiring instruction must be gone.
    screen = _check_screen(analysis)
    assert screen != "channel_map_mismatch"
    if screen is not None:
        from jasper.active_speaker.crossover_v2 import refusal_copy
        code = screen
        assert code not in refusal_copy.NON_RETRIABLE_CODES


def test_a_loud_mic_meter_does_not_invent_clipping():
    prog = _incident_program()
    analysis = analyze_program_capture(prog, _incident_room(prog, tone_rms=QUIET_TONE_RMS), SR)
    assert analysis.channel_map_ok is True
    assert analysis.anchor.corroborated is True
    assert analysis.mic_meter_status == "too_loud"
    verdict = cd.assess(analysis, phase="check", program=prog)
    assert verdict.ok and verdict.fault is None
    assert verdict.evidence["mic_meter_status"] == "too_loud"


@pytest.mark.parametrize("miswired", [False, True])
def test_a_genuinely_miswired_capture_still_gets_the_wiring_verdict(miswired):
    program = build_check_program(
        [
            RoleBand("woofer", 0, FrequencyBand(60.0, 1000.0)),
            RoleBand("tweeter", 1, FrequencyBand(4000.0, 18000.0)),
        ],
        ambient_s=2.0,
    )
    # Exact spectral masking, not ``_band_impulse``: that IR's sidelobes are only about 25 dB
    # down, enough to keep a silent driver's band "risen".
    def radiate(signal, f_lo, f_hi):
        spectrum = np.fft.rfft(signal)
        freqs = np.fft.rfftfreq(signal.size, 1.0 / SR)
        spectrum[(freqs < f_lo) | (freqs > f_hi)] = 0.0
        return np.fft.irfft(spectrum, signal.size)

    woofer_cone, tweeter_dome = (150.0, 1000.0), (4000.0, 18000.0)
    pcm = render_program_pcm(program)
    mono = radiate(pcm[:, 0], *woofer_cone)
    mono += radiate(pcm[:, 1], *(woofer_cone if miswired else tweeter_dome))
    cap = np.concatenate([np.zeros(GLOBAL_OFFSET), mono, np.zeros(20_000)])
    cap = cap + _band_noise(cap.size, 20.0, 20_000.0, 2e-4, seed=3)

    _offset, segment, _stimuli, anchor = locate_global_offset(program, cap, SR)
    assert segment.segment_id == "pilot_woofer_lo"
    assert anchor.ambiguous is False, "a mis-wired capture is not an un-attributed one"

    analysis = analyze_program_capture(program, cap * 0.1, SR)
    assert analysis.anchor_ambiguous is False
    if not miswired:
        assert analysis.channel_map_ok is True
        assert _check_screen(analysis) is None
        return
    assert analysis.channel_map_ok is False
    assert analysis.pilot_snr_ok is False
    assert _check_screen(analysis) == "channel_map_mismatch"
    # The tweeter's own band never rose over the room; the woofer is wired correctly.
    by_role = {p.role: p for p in analysis.pilots}
    assert by_role["tweeter"].channel_map_target_rise_db < CHANNEL_MAP_TARGET_RISE_DB
    assert by_role["woofer"].channel_map_ok is True


@pytest.mark.parametrize(
    ("witness_scores", "ambiguous"),
    [
        # Both readings put the witness on a real pilot.
        ((0.9007, 0.8973), True),
        # Thin evidence, but only one reading found the witness, so the anchor is attributed.
        ((0.32, 0.29), False),
        # No corroboration at all: the capture fails on its own merits.
        ((0.29, 0.28), False),
        ((0.99, 0.10), False),
    ],
)
def test_ambiguity_needs_BOTH_readings_corroborated(
    monkeypatch, witness_scores, ambiguous
):
    """A boundary that no fixture can reach."""
    scores = iter(witness_scores)
    monkeypatch.setattr(
        "jasper.audio_measurement.program_analysis.locate._locate_in_window",
        lambda capture, stim, scheduled, n, *, sample_rate, band_hz=None: (
            scheduled, next(scores) if band_hz is None else 1.0, 0.5
        ),
    )
    prog = _incident_program()
    _offset, _anchor, _stimuli, anchor = locate_global_offset(
        prog, _incident_room(prog, tone_rms=QUIET_TONE_RMS), SR
    )
    assert anchor.ambiguous is ambiguous


@pytest.mark.parametrize("runner_up_confidence", [.1, .4])
def test_check_keeps_its_first_witness_and_three_locates(monkeypatch, caplog, runner_up_confidence):
    program = _incident_program()
    first = program.segment("pilot_woofer_lo")
    witness = program.segment("pilot_tweeter_lo")
    calls = []
    scores = iter((.4, runner_up_confidence, .8))

    def locate(capture, stim, scheduled, n, *, sample_rate, band_hz=None):
        calls.append((scheduled, band_hz is not None))
        return scheduled, next(scores), .5

    monkeypatch.setattr(locate_mod, "_locate_in_window", locate)
    with caplog.at_level("INFO", logger=_ANALYSIS_LOGGER):
        anchor, offset, evidence = locate_mod._resolve_anchor(
            program, np.zeros(1), SR, first.start_sample, first, {},
        )
    assert anchor == first and offset == 0
    assert evidence.ambiguous is (runner_up_confidence == .4)
    assert np.isfinite(evidence.runner_up_presence)
    assert evidence.runner_up_presence == .5 and evidence.runner_up_presence <= evidence.presence
    assert np.isfinite(evidence.runner_up_confidence)
    assert evidence.runner_up_confidence == runner_up_confidence
    assert evidence.witnesses_tried == 1
    assert calls == [(witness.start_sample, False),
                     (witness.start_sample + first.start_sample - program.segment("pilot_woofer_hi").start_sample, False),
                     (witness.start_sample, True)]
    fields = event_fields(caplog, "program_analysis.anchor")
    assert fields["witness"] == witness.segment_id
    assert fields["witnesses_tried"] == "1"


@pytest.mark.parametrize(
    "band",
    [
        (30_000.0, 40_000.0),  # above Nyquist
        (4_000.0, 150.0),  # inverted: an empty mask
    ],
)
def test_a_band_that_survives_no_bin_falls_back_to_full_band(band):
    prog = _incident_program()
    cap = _incident_room(prog, tone_rms=QUIET_TONE_RMS) * 0.1
    stim = np.asarray(
        segment_stimulus(prog.segment("pilot_woofer_lo")), dtype=np.float64
    )
    full_band = _earliest_strong_peak(cap, stim)
    assert full_band > 0, "the fixture itself must locate, or this proves nothing"
    assert _earliest_strong_peak(
        cap, stim, band_hz=band, sample_rate=SR
    ) == full_band


def test_the_ratio_brackets_the_two_measured_populations(monkeypatch):
    """A sanity check on the constant, not a claim that it separates two populations."""
    prog = _incident_program()
    healthy = _anchor_separation(prog, _incident_room(prog, tone_rms=QUIET_TONE_RMS))
    _use_full_band_locators(monkeypatch)
    unattributed = _anchor_separation(
        prog, _incident_room(prog, tone_rms=INCIDENT_TONE_RMS)
    )
    assert unattributed < ANCHOR_DISCRIMINATION_RATIO < healthy
    # With room to spare on both sides, so that a constant fitted to these fixtures fails.
    assert unattributed * 10 < ANCHOR_DISCRIMINATION_RATIO
    assert ANCHOR_DISCRIMINATION_RATIO * 10 < healthy


@pytest.mark.parametrize(
    ("presences", "ambiguous"),
    [
        # A loud room, correctly anchored: the room's energy is in the denominator, so both
        # presences are tiny. A subtraction threshold that catches the row below refuses this one.
        ((0.0018, 0.000009), False),
        # A quiet room, both readings on a real same-shape stimulus: a coin flip.
        ((0.90, 0.85), True),
    ],
)
def test_the_guard_compares_a_ratio_and_not_a_difference(
    monkeypatch, presences, ambiguous
):
    presence = iter(presences)
    monkeypatch.setattr(
        "jasper.audio_measurement.program_analysis.locate._locate_in_window",
        lambda capture, stim, scheduled, n, *, sample_rate, band_hz=None: (
            scheduled, 0.99, next(presence) if band_hz is None else 0.0
        ),
    )
    prog = _incident_program()
    _offset, _anchor, _stimuli, anchor = locate_global_offset(
        prog, _incident_room(prog, tone_rms=QUIET_TONE_RMS), SR
    )
    assert anchor.ambiguous is ambiguous


def test_the_separation_is_flat_across_room_level(monkeypatch):
    prog = _incident_program()
    resolved = [
        _anchor_separation(prog, _incident_room(prog, tone_rms=tone))
        for tone in _ROOM_RAMP
    ]
    assert min(resolved) > ANCHOR_DISCRIMINATION_RATIO * 3, (
        f"a resolved anchor fell near the guard: {resolved}"
    )
    _use_full_band_locators(monkeypatch)
    # Below ~0.10 the full-band locate still finds the quiet pilot.
    unattributed = [
        _anchor_separation(prog, _incident_room(prog, tone_rms=tone))
        for tone in (INCIDENT_TONE_RMS, 0.30, 0.65)
    ]
    assert max(unattributed) * 3 < ANCHOR_DISCRIMINATION_RATIO, (
        f"an un-attributed anchor reached the guard: {unattributed}"
    )
    assert max(unattributed) < min(unattributed) * 1.1


_ROOM_RAMP = (QUIET_TONE_RMS, 0.05, 0.10, INCIDENT_TONE_RMS, 0.30, 0.65)


def _mislocked(analysis) -> bool:
    """A slid timeline swaps the pilots, so the captured delta inverts against the +10 dB."""
    return any(p.captured_delta_db < 0.0 for p in analysis.pilots)


def test_a_mislocking_room_has_already_failed_a_rung_below(monkeypatch):
    """A mis-locked capture need not sit inside the margin, but its room fails the gain floor."""
    _use_full_band_locators(monkeypatch)
    prog = _incident_program()
    saw_mislock = False
    for tone in _ROOM_RAMP:
        analysis = analyze_program_capture(
            prog, _incident_room(prog, tone_rms=tone), SR
        )
        if not _mislocked(analysis):
            continue
        saw_mislock = True
        assert analysis.gain_plan is not None
        assert analysis.gain_plan.snr_floor_ok is False, (
            f"tone={tone}: mis-locked while the room still cleared the gain "
            "solve's floor -- the margin is now load-bearing on its own"
        )
    assert saw_mislock, "the ramp must reach a mis-lock or it asserts nothing"


def test_the_shipped_locate_mis_locks_nowhere_on_that_ramp():
    prog = _incident_program()
    for tone in _ROOM_RAMP:
        analysis = analyze_program_capture(
            prog, _incident_room(prog, tone_rms=tone), SR
        )
        assert not _mislocked(analysis), f"tone={tone} slid the timeline"
        assert analysis.anchor_ambiguous is False


def test_a_corrected_anchor_can_also_be_ambiguous(monkeypatch):
    """A state combination that no fixture reaches."""
    presences = iter((0.9000, 0.9007))
    monkeypatch.setattr(
        "jasper.audio_measurement.program_analysis.locate._locate_in_window",
        lambda capture, stim, scheduled, n, *, sample_rate, band_hz=None: (
            scheduled, 0.99, next(presences) if band_hz is None else 0.0
        ),
    )
    prog = _incident_program()
    _offset, segment, _stimuli, anchor = locate_global_offset(
        prog, _incident_room(prog, tone_rms=QUIET_TONE_RMS), SR
    )
    assert segment.segment_id == "pilot_woofer_hi", "the LATER candidate must win"
    assert anchor.ambiguous is True


def test_the_anchor_event_reports_the_ambiguity_it_found(monkeypatch):
    _use_full_band_locators(monkeypatch)
    prog = _incident_program()
    records: list[logging.LogRecord] = []
    handler = logging.Handler()
    handler.emit = records.append
    log = logging.getLogger(_ANALYSIS_LOGGER)
    log.addHandler(handler)
    level = log.level
    log.setLevel(logging.INFO)
    try:
        locate_global_offset(prog, _incident_room(prog, tone_rms=INCIDENT_TONE_RMS), SR)
    finally:
        log.removeHandler(handler)
        log.setLevel(level)
    fields = event_fields_in(records, "program_analysis.anchor")
    assert fields["ambiguous"] == "true"
    assert any(r.levelno == logging.WARNING for r in records)


# A round refused with ``drift_baselines_disagree`` on a sound recording. The anchor moved a
# full pilot spacing on a 0.0076 confidence lead. The window that the winner implied held only
# guard silence: over the ~61 ms of search lags, confidence is the ratio of two room-noise
# values, so an empty window can score high. Presence was 0.0025 against 0.5394.

#: The field's own ``(confidence, presence)`` per candidate, ``pilot_woofer_lo`` first.
_FIELD_LO = (0.7310, 0.5394)
_FIELD_HI = (0.7386, 0.0025)


def _measure_program(*, courtesy_prelude: bool = False):
    """Sweeps are shorter than shipped, for suite runtime; ``sweep_w`` stays the longest."""
    return build_measure_program(
        {"woofer": -11.0, "tweeter": -13.0},
        _check_roles(),
        sweep_durations={"woofer": 1.0, "tweeter": 0.8},
        leading_pilot_gains_db=(-22.0, -12.0),
        pilot_duration_s=0.5,
        courtesy_prelude=courtesy_prelude,
    )


def _measure_room(program, *, room_rms: float = 3e-3, seed: int = 21) -> np.ndarray:
    pcm = render_program_pcm(program)
    irs = [
        _band_impulse(180, 150.0, 6000.0, 1.0),
        _band_impulse(150, 300.0, 20_000.0, 1.0),
    ]
    mono = np.zeros(pcm.shape[0])
    for ch in range(pcm.shape[1]):
        mono += fftconvolve(pcm[:, ch], irs[ch])[: pcm.shape[0]]
    cap = np.concatenate([np.zeros(GLOBAL_OFFSET), mono, np.zeros(20_000)])
    return cap + _band_noise(cap.size, 20.0, 20_000.0, room_rms, seed)


def _measure_pilot_spacing(program) -> int:
    return (program.segment("pilot_woofer_hi").start_sample
            - program.segment("pilot_woofer_lo").start_sample)


def test_the_peakedness_margin_prefers_the_EMPTY_window(monkeypatch, caplog):
    scores = iter((_FIELD_LO, _FIELD_HI))
    monkeypatch.setattr(
        "jasper.audio_measurement.program_analysis.locate._locate_in_window",
        lambda capture, stim, scheduled, n, *, sample_rate, band_hz=None: (
            scheduled, *(next(scores) if band_hz is None else (0.0, 0.0))
        ),
    )
    prog = _measure_program()
    with caplog.at_level(logging.INFO, logger=_ANALYSIS_LOGGER):
        offset, segment, _stimuli, anchor = locate_global_offset(
            prog, _measure_room(prog), SR
        )

    assert segment.segment_id == "pilot_woofer_lo"
    assert abs(offset - GLOBAL_OFFSET) < 0.030 * SR
    assert anchor.ambiguous is False

    fields = event_fields(caplog, "program_analysis.anchor")
    assert fields["corrected"] == "false"
    assert float(fields["shift_ms"]) == 0.0
    assert float(fields["presence"]) == pytest.approx(_FIELD_LO[1])
    assert float(fields["runner_up_presence"]) == pytest.approx(_FIELD_HI[1])
    # The losing interpretation has the higher confidence, and the line must show it.
    assert float(fields["runner_up"]) > float(fields["confidence"])


def test_a_measure_capture_with_both_pilots_present_keeps_its_timeline():
    from jasper.active_speaker.crossover_v2 import capture_dispatch as _dispatch

    prog = _measure_program()
    cap = _measure_room(prog)

    offset, segment, _stimuli, anchor = locate_global_offset(prog, cap, SR)
    assert segment.segment_id == "pilot_woofer_lo"
    assert anchor.ambiguous is False
    assert abs(offset - GLOBAL_OFFSET) < 0.030 * SR
    assert _anchor_separation(prog, cap) > ANCHOR_DISCRIMINATION_RATIO * 3

    analysis = analyze_program_capture(
        prog, cap, SR, priors=MeasurementPriors(crossover_fc_hz=FC_HZ),
    )
    assert _dispatch._sweep_schedule_ok(analysis, SR) is True
    # The programmed 10 dB; a slid timeline inverts it.
    for pilot in analysis.pilots:
        assert pilot.captured_delta_db == pytest.approx(10.0, abs=1.0)


def test_a_capture_that_really_started_late_is_still_re_anchored():
    """The case that the correction exists for."""
    from jasper.active_speaker.crossover_v2 import capture_dispatch as _dispatch

    prog = _measure_program()
    spacing = _measure_pilot_spacing(prog)
    full = _measure_room(prog)
    # What is left opens on the gap before pilot_woofer_hi.
    lo = prog.segment("pilot_woofer_lo")
    late = full[GLOBAL_OFFSET + lo.start_sample + lo.n_samples:]

    offset, segment, stimuli, anchor = locate_global_offset(prog, late, SR)
    assert segment.segment_id == "pilot_woofer_hi", "the correction must still fire"
    assert anchor.ambiguous is False
    assert _anchor_separation(prog, late) > ANCHOR_DISCRIMINATION_RATIO * 3

    analysis = analyze_program_capture(
        prog, late, SR, priors=MeasurementPriors(crossover_fc_hz=FC_HZ),
    )
    assert _dispatch._sweep_schedule_ok(analysis, SR) is True
    # Without the correction every sweep is far outside the schedule gate.
    pre_fix = locate_segments(prog, late, SR, offset - spacing, dict(stimuli))
    worst = max(abs(loc.residual_samples) for loc in pre_fix
                if loc.kind == KIND_SWEEP)
    assert worst / SR * 1000.0 > _dispatch.SWEEP_SCHEDULE_RESIDUAL_CEILING_MS


def test_the_seam_returns_both_of_the_aligners_scores():
    from jasper.audio_measurement.alignment import cross_correlation_alignment

    prog = _measure_program()
    cap = _measure_room(prog)
    sweep = prog.segment("sweep_w")
    stim = np.asarray(segment_stimulus(sweep), dtype=np.float64)
    search = int(round(SEGMENT_SEARCH_S * SR))
    on_sweep = GLOBAL_OFFSET + sweep.start_sample
    # One pilot spacing earlier, which on this program is guard silence.
    on_silence = on_sweep - _measure_pilot_spacing(prog)

    scores = {}
    for label, scheduled in (("sweep", on_sweep), ("silence", on_silence)):
        located, confidence, presence = _locate_in_window(
            cap, stim, scheduled, sweep.n_samples, sample_rate=SR,
        )
        window = cap[max(0, scheduled - search):
                     min(cap.size, scheduled + sweep.n_samples + search)]
        expected = cross_correlation_alignment(
            window, stim, sample_rate=SR, max_capture_s=window.size / SR + 1.0,
        )
        assert confidence == pytest.approx(expected.confidence), label
        assert presence == pytest.approx(expected.peak), label
        assert abs(located - scheduled) <= search, label
        scores[label] = (confidence, presence)

    # Returning one score twice cannot satisfy both lines.
    assert scores["sweep"][1] > scores["silence"][1] * ANCHOR_DISCRIMINATION_RATIO
    assert scores["silence"][0] > scores["silence"][1] * ANCHOR_DISCRIMINATION_RATIO


@pytest.mark.parametrize(("full", "banded", "kept", "reads"), [
    (SWEEP_LOCATE_CONFIDENCE_FLOOR - 0.25, SWEEP_LOCATE_CONFIDENCE_FLOOR - 0.1, "full", 2),
    (SWEEP_LOCATE_CONFIDENCE_FLOOR - 0.25, SWEEP_LOCATE_CONFIDENCE_FLOOR, "banded", 2),
    (SWEEP_LOCATE_CONFIDENCE_FLOOR, SWEEP_LOCATE_CONFIDENCE_FLOOR + 0.2, "full", 1),
], ids=["both_under_floor", "in_band_clears", "full_band_clears"])
def test_the_in_band_sweep_reading_counts_only_when_it_clears_the_floor(monkeypatch, full, banded, kept, reads):
    """The in-band read is above the modal tails (#5632)."""
    sweep = _verify_program().segment("sweep_verify")
    readings = {"full": (101, full, 0.5), "banded": (102, banded, 0.6)}
    bands = []

    def locate(capture, stim, scheduled, n, *, sample_rate, band_hz=None):
        bands.append(band_hz)
        return readings["full" if band_hz is None else "banded"]

    monkeypatch.setattr(locate_mod, "_locate_in_window", locate)
    assert locate_mod._locate_sweep(np.zeros(1), np.zeros(1), 100, sweep, sample_rate=SR) == readings[kept]
    assert [band is None for band in bands] == [True, False][:reads]


@pytest.mark.parametrize(
    ("confidence", "step", "corroborated"),
    [(0.18, -1066.7, False),
     (SWEEP_LOCATE_CONFIDENCE_FLOOR, -1066.7, True),
     (SWEEP_LOCATE_CONFIDENCE_FLOOR, DISCONTINUITY_UNRESOLVED, True)],
)
def test_measure_analysis_carries_anchor_and_drift_evidence(monkeypatch, confidence, step, corroborated):
    locate = locate_mod._locate_in_window
    readings = iter([(confidence, 0.0156), (0.1, 0.001)])

    def witness(capture, stim, scheduled, n, *, sample_rate, band_hz=None):
        if band_hz is not None:
            return scheduled, 0.0, 0.0
        reading = next(readings, None)
        if reading is not None:
            return scheduled, *reading
        return locate(capture, stim, scheduled, n, sample_rate=sample_rate, band_hz=band_hz)

    monkeypatch.setattr(locate_mod, "_locate_in_window", witness)
    monkeypatch.setattr(
        "jasper.audio_measurement.program_analysis.dispatch.estimate_drift",
        lambda *args, **kwargs: DriftEstimate(
            -3106.0, 1066.7, True, discontinuity_samples=step,
        ),
    )
    program = _measure_program()
    analysis = analyze_program_capture(
        program, _measure_room(program, room_rms=1e-6) * 0.1, SR,
        priors=MeasurementPriors(crossover_fc_hz=FC_HZ),
    )
    assert analysis.anchor.corroborated is corroborated
    assert analysis.anchor_ambiguous is False
    assert analysis.anchor.presence == 0.0156
    assert analysis.anchor.confidence == confidence
    assert analysis.discontinuity_samples == (step if isinstance(step, float) else None)
    screen = cd.assess(analysis, phase="measure")
    assert screen.fault == ("drift_baselines_disagree" if corroborated else "anchor_too_quiet")
    if corroborated and isinstance(step, float):
        assert type(screen.evidence["discontinuity_samples"]) is float
    elif not corroborated:
        assert type(screen.evidence["anchor_corroborated"]) is bool
        assert type(screen.evidence["anchor_presence"]) is float
        assert type(screen.evidence["anchor_confidence"]) is float
    else:
        assert "discontinuity_samples" not in screen.evidence


def test_measure_without_anchor_evidence_has_no_anchor_rung():
    program = build_measure_program(
        {"woofer": -11.0}, _check_roles()[:1], sweep_durations={"woofer": 1.0},
    )
    analysis = analyze_program_capture(program, _measure_room(program, room_rms=1e-6), SR)
    assert analysis.anchor is None
    assert analysis.anchor_ambiguous is False
    screen = cd.assess(analysis, phase="measure")
    assert screen.fault is None
    assert screen.evidence["mic_meter_status"] == "unmeasured"


# #5632: seat takes had witness leads of 22-49x over a runner-up that cleared the locate
# floor at 0.316-0.394. That runner-up is one spacing early: its window holds guard silence
# and a part of the sweep, not a copy of the witness. The seat scores are scripted onto the
# witness locates; everything else reads the real samples.


#: ``(confidence, presence)``, best first: a 41x lead whose runner-up cleared the floor.
_SEAT_READINGS = ((0.8, 0.290), (0.316, 0.00709))

#: Programs whose witness has no twin: program, capture, witness, priors.
_PAIRED = {
    "verify": (_verify_program, _pristine, "sweep_verify", None),
    "measure": (_measure_program, _measure_room, "sweep_w", MeasurementPriors(crossover_fc_hz=FC_HZ)),
}


def _anchor_pair(program):
    first = next(s for s in program.segments if s.kind in STIMULUS_KINDS)
    lo, hi = (s for s in program.segments
              if s.kind in STIMULUS_KINDS and _stimulus_shape(s) == _stimulus_shape(first))
    return lo, hi


def _script_witness(monkeypatch, program, capture, readings, witness_id):
    locate = locate_mod._locate_in_window
    offset, _, _, _ = locate_global_offset(program, capture, SR)
    lo, hi = _anchor_pair(program)
    witness = program.segment(witness_id)
    slots = dict(zip((offset + witness.start_sample,
                      offset + witness.start_sample - (hi.start_sample - lo.start_sample)), readings))

    def scripted(capture, stim, scheduled, n, *, sample_rate, band_hz=None):
        if band_hz is None and n == witness.n_samples and scheduled in slots:
            return (scheduled, *slots[scheduled])
        return locate(capture, stim, scheduled, n, sample_rate=sample_rate, band_hz=band_hz)

    monkeypatch.setattr(locate_mod, "_locate_in_window", scripted)


def _witness_alone_is_a_near_tie(anchor) -> bool:
    return (anchor.runner_up_confidence >= SWEEP_LOCATE_CONFIDENCE_FLOOR
            and anchor.presence < anchor.runner_up_presence * ANCHOR_DISCRIMINATION_RATIO)


@pytest.mark.parametrize("phase", sorted(_PAIRED))
def test_a_seat_near_tie_is_cleared_by_the_pilot_the_schedule_predicts(monkeypatch, phase):
    build, record, witness_id, priors = _PAIRED[phase]
    prog = build()
    cap = record(prog)
    _script_witness(monkeypatch, prog, cap, _SEAT_READINGS, witness_id)

    analysis = analyze_program_capture(prog, cap, SR, priors=priors)
    anchor = analysis.anchor
    assert _witness_alone_is_a_near_tie(anchor), "the fixture must be #5632's shape"
    assert anchor.ambiguous is False
    assert anchor.pair_presence > anchor.pair_runner_up_presence * ANCHOR_DISCRIMINATION_RATIO ** 0.5
    offset = analysis.locations[0].scheduled_start - prog.segments[0].start_sample
    assert abs(offset - GLOBAL_OFFSET) < 0.030 * SR
    verdict = cd.assess(analysis, phase=phase, program=prog)
    assert (verdict.ok, verdict.fault, verdict.next) == (True, None, "accept")


@pytest.mark.parametrize("phase", sorted(_PAIRED))
@pytest.mark.parametrize("spoiler", ["runner_up_segment_off_schedule", "recording_starts_late", "unknown_competitor"])
def test_a_near_tie_the_schedule_does_not_explain_is_still_refused(monkeypatch, phase, spoiler):
    build, record, witness_id, priors = _PAIRED[phase]
    prog = build()
    cap = record(prog)
    lo, hi = _anchor_pair(prog)
    spacing = hi.start_sample - lo.start_sample
    if spoiler == "runner_up_segment_off_schedule":
        start, span = GLOBAL_OFFSET + hi.start_sample, hi.n_samples + 2400
        piece = cap[start:start + span].copy()
        cap[start:start + span] = 0.0
        cap[start + 4800:start + 4800 + span] += piece
    elif spoiler == "recording_starts_late":
        cap = cap[GLOBAL_OFFSET + lo.start_sample - spacing // 2:]
    else:
        witness = prog.segment(witness_id)
        start, span = GLOBAL_OFFSET + witness.start_sample, witness.n_samples + 2400
        cap[start - spacing:start - spacing + span] += 0.5 * cap[start:start + span]
    if spoiler != "unknown_competitor":
        _script_witness(monkeypatch, prog, cap, _SEAT_READINGS, witness_id)

    analysis = analyze_program_capture(prog, cap, SR, priors=priors)
    assert _witness_alone_is_a_near_tie(analysis.anchor)
    assert analysis.anchor.ambiguous is True
    assert (analysis.anchor.pair_presence is None) is (spoiler == "recording_starts_late")
    assert cd.assess(analysis, phase=phase, program=prog).fault == "anchor_ambiguous"


@pytest.mark.parametrize(("seed", "played"), [(0, False), (11, False), (0, True)])
def test_a_take_whose_sweep_never_played_is_refused_as_missing(seed, played):
    """Refused wherever the noise-only locate scores fall against their floors (#5672)."""
    prog = _verify_program()
    cap = _pristine(prog, seed=seed)
    if not played:
        sweep = prog.segment("sweep_verify")
        start, span = GLOBAL_OFFSET + sweep.start_sample, sweep.n_samples + 4800
        cap[start:start + span] = np.random.default_rng(seed + 100).normal(0.0, 1e-4, span)

    verdict = cd.assess(analyze_program_capture(prog, cap, SR), phase="verify", program=prog)
    refused = ("sweep_missing", "retake_same", "speaker")
    assert (verdict.fault, verdict.next, verdict.charge) == ((None, "accept", "none") if played else refused)
    assert (verdict.evidence["sweep_over_ambient_db"] >= cd.SWEEP_OVER_AMBIENT_MIN_DB) is played


def test_check_keeps_the_witness_only_guard_where_its_witness_has_a_twin(monkeypatch):
    """CHECK's witness has a same-shape twin one spacing away (#2644), so a rival reading can
    land on a real copy of it. The pilot pair alone would clear this near-tie."""
    prog = _incident_program()
    cap = _incident_room(prog, tone_rms=QUIET_TONE_RMS)
    offset, lo, stimuli, _ = locate_global_offset(prog, cap, SR)
    hi = prog.segment("pilot_woofer_hi")
    readings = ((0.8, 0.29), (0.316, 0.0145))
    (lo_confidence, lo_presence), (hi_confidence, hi_presence) = readings
    pair = locate_mod._pair_presences(
        cap, stimuli[lo.segment_id], (lo_presence, lo_confidence, lo, offset),
        (hi_presence, hi_confidence, hi, offset + lo.start_sample - hi.start_sample), SR,
    )
    assert pair[0] > pair[1] * ANCHOR_DISCRIMINATION_RATIO
    _script_witness(monkeypatch, prog, cap, readings, "pilot_tweeter_lo")

    _, segment, _, anchor = locate_global_offset(prog, cap, SR)
    assert segment.segment_id == "pilot_woofer_lo"
    assert anchor.ambiguous is True
    assert anchor.pair_presence is None
