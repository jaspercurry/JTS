# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Exact-recording window diagnostics over the gate-sweep numerical owner."""

from __future__ import annotations

from pathlib import Path
from typing import Sequence

from jasper.active_speaker.diagnosis import gate_sweep
from jasper.active_speaker.takes.captures import capture_row, select_capture
from jasper.audio_measurement.charts.frequency_view import FrequencyRun, FrequencySeries, build_frequency_view
from jasper.audio_measurement.response.excess_phase import MAGNITUDE_SMOOTH_FRACTION
from jasper.audio_measurement.response.gating import PHASE_GATE_LEAD_MS, f_trusted_floor_hz, f_valid_floor_hz


def window_view(round_dir: Path, *, capture_id: str, rungs_ms: Sequence[float], role: str = "summed") -> dict:
    omitted: list[dict[str, str]] = []
    capture = select_capture(round_dir, capture_id=capture_id, role=role, omitted=omitted)
    rungs, _ = gate_sweep._validated(rungs_ms, ())
    longest = max(*rungs, gate_sweep.REFERENCE_RUNG_MS)
    span = round(longest * capture.sample_rate / 1000)
    lead = round(PHASE_GATE_LEAD_MS * capture.sample_rate / 1000)
    if span + lead + 1 > gate_sweep.N_FFT or capture.peak_idx + span >= len(capture.ir):
        raise ValueError("window exceeds the retained impulse or the gate-sweep FFT span")
    grid = gate_sweep.analysis_grid()
    read, = gate_sweep._read_curves((capture,), grid, rungs)
    series = tuple(FrequencySeries(
        id=f"{capture.capture_id}:{rung:g}ms", label=f"{rung:g} ms", kind="analysis",
        freqs_hz=tuple(grid), magnitude_db=tuple(read.curves[rung] + read.reference_const_db),
        reference_db=read.reference_const_db,
        smoothing_fractional_octave=MAGNITUDE_SMOOTH_FRACTION, visible_by_default=True,
        details={
            **capture_row(capture), "window_ms": rung,
            "validity_floor_hz": f_valid_floor_hz(rung / 1000),
            "trusted_floor_hz": f_trusted_floor_hz(rung / 1000),
            "band_hz": [max(capture.radiated_band_hz[0], f_valid_floor_hz(rung / 1000)),
                        min(capture.radiated_band_hz[1], capture.sample_rate / 2, float(grid[-1]))],
        },
    ) for rung in rungs)
    start = max(0, capture.peak_idx - lead)
    end = capture.peak_idx + span + 1
    return build_frequency_view(FrequencyRun(
        id=capture.capture_id, label="Same recording · alternative windows",
        measurement_family="window_diagnostic", series=series,
        metadata={
            **capture_row(capture), "omitted": omitted,
            "frame": gate_sweep.frame_descriptor(rungs, grid),
            "sample_rate_hz": capture.sample_rate, "direct_peak_sample": capture.peak_idx,
            "impulse": {
                "start_sample": start, "samples": capture.ir[start:end].tolist(),
                "time_reference_sample": capture.peak_idx,
            },
            "limitations": (
                "The impulse the take kept; no microphone correction. Timing is on the take's recording clock: "
                "preprocessing gives its pre-guard and drift shift. One reference for all windows. "
                "Usable bands describe window resolution, not freedom from reflections."
            ),
        },
    ))
