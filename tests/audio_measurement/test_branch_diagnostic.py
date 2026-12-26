# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Complete-tune capture keeps one stimulus level and one clock."""

import json

import numpy as np
import pytest

from jasper.active_speaker.takes.impulses import analysis_impulses
from jasper.audio_measurement.stimulus.branch_program import build_branch_program
from jasper.audio_measurement.stimulus.program import build_verify_program, segment_stimulus
from jasper.active_speaker.plan.programs import POSE_KIND_SEAT
from jasper.audio_measurement.program_analysis.model import MeasurementGeometry, MeasurementPriors
from jasper.audio_measurement.program_analysis.dispatch import analyze_program_capture
from jasper.audio_measurement.program_analysis import branches as branches_mod, locate as locate_mod
from tests._log_events import event_fields
from tests.audio_measurement.test_audio_measurement_program_analysis import SR, _band_impulse, _synthesize


@pytest.mark.parametrize("deciding_witness", [0, 1, 4, None])
def test_anchor_tries_scheduled_witnesses_only_until_one_discriminates(monkeypatch, caplog, deciding_witness):
    base = build_verify_program(1600, sweep_s=.6, courtesy_prelude=False,
                                leading_pilot_gains_db=(-22, -12), pilot_duration_s=.2)
    program = build_branch_program(base, {"woofer": 0, "woofer:rear": 1})
    witnesses = [seg for seg in program.stimulus_segments() if seg.kind != "pilot"]
    first, second = program.segment("pilot_woofer_lo"), program.segment("pilot_woofer_hi")
    spacing = second.start_sample - first.start_sample
    calls = []

    def locate(capture, stim, scheduled, n, *, sample_rate, band_hz=None):
        calls.append((scheduled, band_hz is not None))
        index = next(i for i, seg in enumerate(witnesses) if stim is cached.get(seg.segment_id))
        if index == deciding_witness:
            return scheduled, .9, .8 if scheduled == witnesses[index].start_sample else .001
        return scheduled, .4, .01 + index * .001

    cached = {}
    monkeypatch.setattr(locate_mod, "_locate_in_window", locate)
    with caplog.at_level("INFO", logger="jasper.audio_measurement.program_analysis"):
        anchor, offset, evidence = locate_mod._resolve_anchor(
            program, np.zeros(1), SR, first.start_sample, first, cached,
        )
    tried = len(witnesses) if deciding_witness is None else deciding_witness + 1
    chosen = witnesses[deciding_witness or 0]
    assert anchor == first and offset == 0
    assert evidence.ambiguous is (deciding_witness is None)
    assert evidence.presence == (.01 if deciding_witness is None else .8)
    assert evidence.confidence == (.4 if deciding_witness is None else .9)
    assert evidence.witnesses_tried == tried
    assert calls == [
        (seg.start_sample + shift, False)
        for seg in witnesses[:tried] for shift in (0, -spacing)
    ] + [(chosen.start_sample, True)]
    fields = event_fields(caplog, "program_analysis.anchor")
    assert fields["witness"] == chosen.segment_id
    assert fields["witnesses_tried"] == str(tried)
    assert fields["anchor"] == first.segment_id and float(fields["shift_ms"]) == 0.0


@pytest.mark.parametrize("epsilon,polarity", [(0.0, 1), (80e-6, -1), (-60e-6, 1)])
@pytest.mark.parametrize("branches", [("woofer", "tweeter"), ("left:woofer", "left:woofer:rear")])
def test_solo_and_sum_keep_measured_level_phase_and_recording_clock(epsilon, polarity, branches):
    base = build_verify_program(1600, measurement_band_hz=(150, 20000), gain_db=-20, sweep_s=.6, courtesy_prelude=False)
    program = build_branch_program(base, dict(zip(branches, (0, 1))))
    sweeps = [s for s in program.stimulus_segments() if s.kind != "pilot"]
    assert len(sweeps) == 6
    assert {s.gain_db for s in sweeps} == {-20}
    for sweep in sweeps:
        np.testing.assert_array_equal(segment_stimulus(sweep), segment_stimulus(base.segment("sweep_verify")))
    capture = _synthesize(
        program, woofer_ir=_band_impulse(200, 150, 20000, 1),
        tweeter_ir=_band_impulse(212, 150, 20000, .7 * polarity),
        epsilon=epsilon, noise=1e-7,
    )
    result = analyze_program_capture(program, capture, SR, priors=MeasurementPriors(crossover_fc_hz=1600))
    assert result.candidate is None and result.alignment is None
    assert result.drift.epsilon_ppm == pytest.approx(epsilon * 1e6, abs=2)
    assert not result.glitch_detected
    lower, upper = result.driver_responses
    mask = (lower.freqs_hz >= 1200) & (lower.freqs_hz <= 4000)
    freqs = lower.freqs_hz[mask]
    # Both windows keep the recording clock (ADR-0383 §2).
    for ratio in (upper.complex_tf[mask] / lower.complex_tf[mask], upper.ungated_tf[mask] / lower.ungated_tf[mask]):
        phase = np.unwrap(np.angle(ratio / polarity))
        delay = -np.polyfit(freqs, phase, 1)[0] / (2 * np.pi)
        assert delay * 1e6 == pytest.approx(250, abs=5)
        assert np.median(20 * np.log10(abs(ratio))) == pytest.approx(20 * np.log10(.7), abs=.08)
    predicted = lower.complex_tf[mask] + upper.complex_tf[mask]
    summed = result.summed_response.complex_tf[mask]
    assert np.percentile(abs(20 * np.log10(abs(predicted / summed))), 95) < .2
    assert {r["role"] for r in result.branch_diagnostic["responses"]} == {*branches, "summed"}
    # The samples are kept once, beside the record (ADR-0511).
    assert {one.role for one in analysis_impulses(result)} == {*branches, "summed"}
    assert len(json.dumps(result.branch_diagnostic, default=float)) < 5_000


@pytest.mark.parametrize("band", [(40, 20000), None])
def test_a_gate_exemption_reaches_every_branch_segment_of_one_capture(monkeypatch, band):
    """Rear pair takes need the band below the reflection gate's floor (issue #5330)."""
    monkeypatch.setattr(branches_mod, "_radiated_band_hz", lambda _: band)
    base = build_verify_program(1600, measurement_band_hz=(40, 20000), gain_db=-20,
                                sweep_s=.6, courtesy_prelude=False)
    program = build_branch_program(base, {"woofer": 0, "woofer:rear": 1})
    capture = _synthesize(program, woofer_ir=_band_impulse(200, 40, 20000, 1),
                          tweeter_ir=_band_impulse(212, 40, 20000, .7), noise=1e-7)
    priors = MeasurementPriors(crossover_fc_hz=1600)
    gated, exempt = (
        analyze_program_capture(program, capture, SR, priors=priors, geometry=geometry)
        for geometry in (None, MeasurementGeometry(gate_exempt_reason=POSE_KIND_SEAT))
    )
    for result in (gated, exempt):
        assert [r["band_hz"] for r in result.branch_diagnostic["responses"]] == [list(band) if band else None] * 3
    rows = {name: (*result.driver_responses, result.summed_response)
            for name, result in (("gated", gated), ("exempt", exempt))}

    assert [r.role for r in rows["exempt"]] == ["woofer", "woofer:rear", "summed"]
    assert [r.gating["applied"] for r in rows["exempt"]] == [False] * 3
    assert {r.gating["exempt_reason"] for r in rows["exempt"]} == {POSE_KIND_SEAT}
    assert [r.validity_floor_hz for r in rows["exempt"]] == [None] * 3
    assert [r.gating["applied"] for r in rows["gated"]] == [True] * 3
    assert {r.gating["exempt_reason"] for r in rows["gated"]} == {None}
    floor = rows["gated"][0].gating["f_trusted_hz"]
    assert floor > 300 and all(r.validity_floor_hz for r in rows["gated"])
    errors = [
        abs(float(r.magnitude_db[int(np.argmin(abs(r.freqs_hz - floor / 6)))]))
        for r in (rows["gated"][0], rows["exempt"][0])
    ]
    assert errors[0] - errors[1] > 2.0
