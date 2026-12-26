# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The recorder's lost-frame counters, from its report to the verdict (issue #2094)."""
from __future__ import annotations

import json
import logging

import numpy as np
import pytest
from scipy.signal import fftconvolve

from jasper.audio_measurement.mic.frame_ledger import (
    LOST_AT_CAPTURE_OVERRUN,
    reconcile_capture_frames,
)
from jasper.audio_measurement.stimulus.program import (
    build_measure_program,
    build_verify_program,
    render_program_pcm,
)
from jasper.audio_measurement.program_analysis.model import MeasurementPriors
from jasper.audio_measurement.program_analysis.summary import analysis_diagnostic_summary
from jasper.audio_measurement.program_analysis.dispatch import analyze_program_capture
from jasper.audio_measurement.program_analysis.model import (
    CAPTURE_BOUND_MARGIN_S,
    INTEGRITY_CHECK_CAPTURE_OVERRUN,
    INTEGRITY_FAIL,
    INTEGRITY_NOT_EVALUATED,
    INTEGRITY_PASS,
)
from jasper.audio_measurement.stimulus.frequency_band import FrequencyBand
from jasper.audio_measurement.stimulus.program import RoleBand
from tests._log_events import event_fields, event_records

SR = 48_000
FC_HZ = 1_800.0
GLOBAL_OFFSET = 3_000
#: A loss too small for the analyzer to see.
LOST_FRAMES = 128
_ANALYSIS_LOGGER = "jasper.audio_measurement.program_analysis"


# --------------------------------------------------------------------------- #
# fixtures
# --------------------------------------------------------------------------- #


def _driver_ir(seed: int = 3) -> np.ndarray:
    rng = np.random.default_rng(seed)
    ir = rng.normal(0.0, 1.0, 256) * np.exp(-np.arange(256) / 40.0)
    ir[0] += 1.0
    return ir / np.max(np.abs(ir))


def _synthesize(program, seed: int = 3) -> np.ndarray:
    pcm = render_program_pcm(program)
    mono = pcm.sum(axis=1) if pcm.ndim > 1 else pcm
    body = fftconvolve(mono, _driver_ir(seed))[: mono.size]
    out = np.zeros(GLOBAL_OFFSET + body.size)
    out[GLOBAL_OFFSET:] = body * 0.4
    return out


def _verify_program():
    return build_verify_program(
        FC_HZ, sweep_s=1.5, leading_pilot_gains_db=(-22.0, -12.0),
        pilot_duration_s=0.5,
    )


def _measure_program():
    return build_measure_program(
        {"woofer": -11.0, "tweeter": -13.0},
        [
            RoleBand("woofer", 0, FrequencyBand(150.0, 6000.0)),
            RoleBand("tweeter", 1, FrequencyBand(300.0, 20000.0)),
        ],
        sweep_durations={"woofer": 1.0, "tweeter": 0.8},
        leading_pilot_gains_db=(-22.0, -12.0), pilot_duration_s=0.5,
    )


def _report(**overrides) -> dict:
    """What the recorder reports about a take, clean unless overridden."""
    return {"capture_gaps": 0, "capture_gap_frames": 0, **overrides}


_LOSSY = _report(capture_gaps=1, capture_gap_frames=LOST_FRAMES)


def _analyze(program, capture, report=None):
    return analyze_program_capture(
        program, capture, SR,
        priors=MeasurementPriors(crossover_fc_hz=FC_HZ),
        capture_report=report,
    )


def test_the_analyzer_alone_cannot_see_a_small_loss():
    """Why the recorder counts: this capture lost frames inside its sweep and grades clean."""
    prog = _verify_program()
    cap = _synthesize(prog)
    at = GLOBAL_OFFSET + prog.segment("sweep_verify").start_sample + 20_000
    res = _analyze(prog, np.delete(cap, slice(at, at + LOST_FRAMES)))
    assert res.capture_integrity is not None
    assert res.capture_integrity.failed == ()


# --------------------------------------------------------------------------- #
# the ledger itself
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("report", [
    None, "not a dict", [1, 2, 3], {},
    {"capture_gap_frames": "128"}, {"capture_gap_frames": 128.0}, {"capture_gap_frames": True},
    {"capture_gap_frames": -1}, {"capture_gap_frames": None},
])
def test_an_absent_or_untrustworthy_count_is_unreported_never_zero(report):
    ledger = reconcile_capture_frames(report, received_frames=480_000)
    assert ledger.capture_gap_frames is None
    assert ledger.capture_gap_evaluated is False
    assert ledger.lost_at == ()


@pytest.mark.parametrize("report, lost_at", [(_report(), []), (_LOSSY, [LOST_AT_CAPTURE_OVERRUN])])
def test_to_dict_is_json_safe_and_carries_every_count(report, lost_at):
    ledger = reconcile_capture_frames(report, received_frames=480_000)
    assert ledger.capture_gap_evaluated is True
    assert json.loads(json.dumps(ledger.to_dict())) == {
        "received_frames": 480_000, **report, "lost_at": lost_at}


# --------------------------------------------------------------------------- #
# the verdict — the whole point
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("report, status", [
    (_LOSSY, INTEGRITY_FAIL), (_report(), INTEGRITY_PASS), (None, INTEGRITY_NOT_EVALUATED),
])
def test_only_a_reported_loss_refuses_a_verify_take(report, status):
    prog = _verify_program()
    res = _analyze(prog, _synthesize(prog), report)
    integrity = res.capture_integrity
    assert integrity is not None
    # Asked before any signal question: missing frames are not a worse measurement.
    first = integrity.checks[0]
    assert (first.name, first.status) == (INTEGRITY_CHECK_CAPTURE_OVERRUN, status)
    assert bool(first.reason) is (status == INTEGRITY_NOT_EVALUATED)
    lost = status == INTEGRITY_FAIL
    assert integrity.failed == ((INTEGRITY_CHECK_CAPTURE_OVERRUN,) if lost else ())
    assert res.glitch_detected is lost


def test_received_frames_is_counted_before_the_analyzer_cuts_the_capture():
    prog = _verify_program()
    long_capture = np.concatenate([_synthesize(prog), np.zeros(int((CAPTURE_BOUND_MARGIN_S + 5.0) * SR))])
    assert long_capture.size > prog.total_samples + CAPTURE_BOUND_MARGIN_S * SR
    assert _analyze(prog, long_capture, _report()).frame_ledger.received_frames == long_capture.size


# --------------------------------------------------------------------------- #
# every phase reports; only VERIFY refuses
# --------------------------------------------------------------------------- #


def test_a_measure_capture_is_reported_but_not_refused_by_the_ledger():
    prog = _measure_program()
    cap = _synthesize(prog)
    res = analyze_program_capture(
        prog, cap, SR, priors=MeasurementPriors(crossover_fc_hz=FC_HZ),
        capture_report=_LOSSY,
    )
    assert res.frame_ledger.lost_at == (LOST_AT_CAPTURE_OVERRUN,)
    assert res.capture_integrity is None
    assert res.glitch_detected is False
    assert res.drift is not None


# --------------------------------------------------------------------------- #
# it says so out loud
# --------------------------------------------------------------------------- #


def test_every_analyzed_capture_emits_the_ledger_event(caplog):
    """A clean capture logs too, at INFO: "no loss was reported here" and "no
    capture was analysed" are different facts, and only a line on the clean path
    tells them apart."""
    prog = _verify_program()
    cap = _synthesize(prog)
    with caplog.at_level(logging.INFO, logger=_ANALYSIS_LOGGER):
        _analyze(prog, cap, _report())
    fields = event_fields(caplog, "program_analysis.frame_ledger")
    assert fields["received_frames"] == str(cap.size)
    assert fields["lost_at"] == ""


def test_a_lossy_capture_warns_and_names_where(caplog):
    prog = _verify_program()
    cap = _synthesize(prog)
    with caplog.at_level(logging.WARNING, logger=_ANALYSIS_LOGGER):
        _analyze(prog, cap, _LOSSY)
    fields = event_fields(caplog, "program_analysis.frame_ledger")
    assert fields["lost_at"] == LOST_AT_CAPTURE_OVERRUN
    assert fields["capture_gap_frames"] == str(LOST_FRAMES)


def test_a_clean_capture_does_not_warn(caplog):
    prog = _verify_program()
    cap = _synthesize(prog)
    with caplog.at_level(logging.WARNING, logger=_ANALYSIS_LOGGER):
        _analyze(prog, cap, _report())
    assert not event_records(caplog, "program_analysis.frame_ledger")


def test_the_retained_sidecar_summary_carries_the_ledger_flat():
    """``analysis_diagnostic_summary`` is what a retained forensic clip is
    described by. Flat, one field per fact, like every other block there."""
    prog = _verify_program()
    cap = _synthesize(prog)
    summary = analysis_diagnostic_summary(_analyze(prog, cap, _LOSSY))
    assert summary["frames_received"] == cap.size
    assert summary["frames_capture_gaps"] == 1
    assert summary["frames_capture_gap_frames"] == LOST_FRAMES
    assert summary["frames_lost_at"] == LOST_AT_CAPTURE_OVERRUN


def test_the_measure_sidecar_summary_carries_it_too():
    prog = _measure_program()
    cap = _synthesize(prog)
    summary = analysis_diagnostic_summary(analyze_program_capture(
        prog, cap, SR, priors=MeasurementPriors(crossover_fc_hz=FC_HZ),
        capture_report=_report(),
    ))
    assert summary["frames_received"] == cap.size
    assert summary["frames_lost_at"] == ""
