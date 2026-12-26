# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The capture-source seam's contract (#2662, decision 13)."""
from __future__ import annotations

from jasper.web import correction_crossover_v2_evidence as v2evidence

import io
import wave
from dataclasses import dataclass
from typing import Any, Mapping

from jasper.active_speaker.run.capture_source import CaptureAnswer
from jasper.audio_measurement.mic.wired_capture import WiredCaptureAnswer


def _mono_wav_bytes(n: int = 4800) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(48000)
        w.writeframes(b"\x00\x00" * n)
    return buf.getvalue()


@dataclass(frozen=True)
class _WiredShapedAnswer:
    """Exactly the contract, nothing else — the shape a second source mints."""

    wav: bytes
    device: Mapping[str, Any] | None = None
    setup: Mapping[str, Any] | None = None
    capture_integrity: Mapping[str, Any] | None = None


def test_the_wired_providers_shipped_answer_satisfies_the_contract():
    """``WiredCaptureAnswer`` IS a ``CaptureAnswer`` as it stands."""
    assert isinstance(WiredCaptureAnswer(wav=b""), CaptureAnswer)
    assert isinstance(_WiredShapedAnswer(wav=b""), CaptureAnswer)


def test_a_contract_only_answer_satisfies_the_production_analyze_seam(
    monkeypatch,
):
    """The analyze seam reads NOTHING beyond the contract's four attributes."""
    from jasper.audio_measurement.program_analysis import dispatch as pa_mod_dispatch
    from jasper.audio_measurement.stimulus.program import build_verify_program
    from jasper.audio_measurement.program_analysis.model import MeasurementGeometry, MeasurementPriors

    seen: dict[str, Any] = {}

    def spy(program, samples, rate, *, calibration=None, geometry=None,
            priors=None, capture_report=None):
        seen.update(rate=rate, capture_report=capture_report)
        return "analysis"

    monkeypatch.setattr(pa_mod_dispatch, "analyze_program_capture", spy)
    monkeypatch.setattr(v2evidence, "bass_evidence", lambda *_args: None)

    resolved: list = []

    def resolver(setup, device):
        resolved.append((setup, device))
        return None

    report = {"capture_gaps": 7, "capture_gap_frames": 7}
    answer = _WiredShapedAnswer(
        wav=_mono_wav_bytes(),
        device={"label": "UMIK-2"},
        setup={"calibration": {"mode": "serial"}},
        capture_integrity=report,
    )
    assert isinstance(answer, CaptureAnswer)

    analyze = v2evidence.bind_production_analyze(
        resolve_calibration=resolver, meta={},
    )
    out = analyze(
        build_verify_program(2000.0, sweep_s=0.5),
        answer,
        MeasurementPriors(crossover_fc_hz=2000.0),
        MeasurementGeometry(driver_spacing_m=0.15, mic_distance_m=1.0),
        phase="verify",
    )

    assert out == "analysis"
    assert resolved == [(answer.setup, answer.device)]
    assert seen["rate"] == 48000
    assert seen["capture_report"] is report
