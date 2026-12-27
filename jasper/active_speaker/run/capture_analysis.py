# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Analyse one capture with the calibration of the microphone that recorded it."""

from __future__ import annotations

import dataclasses
import logging
from typing import TYPE_CHECKING, Any, Callable, Mapping

from jasper.active_speaker.bass.evidence import bass_evidence
from jasper.active_speaker.diagnosis.harmonics import distortion_evidence
from jasper.active_speaker.run.analysis_provenance import analysis_provenance
from jasper.audio_measurement.mic.calibration import CalibrationCurve, configured_calibration_root
from jasper.audio_measurement.mic.household import (
    household_mic_path,
    resolve_setup_calibration as resolve_household_setup_calibration,
)
from jasper.audio_measurement.mic.identity import mic_tier_for_model
from jasper.audio_measurement.mic.wired_capture import decode_wav_to_mono
from jasper.audio_measurement.program_analysis import dispatch as _pa_dispatch
from jasper.platform.log_event import log_event

if TYPE_CHECKING:
    from jasper.active_speaker.run.analysis_session import AnalyzeCapture

logger = logging.getLogger(__name__)


def resolve_setup_calibration(setup: Any, device: Any) -> Any:
    """The production mic-calibration resolver for a v2 capture: the stored
    ``CalibrationRecord`` its ``setup.calibration`` names, or ``None`` when it
    declared none or when its reference names a DIFFERENT mic than ``device``, the
    input device this capture realized."""
    return resolve_household_setup_calibration(
        setup if isinstance(setup, Mapping) else None,
        device=device if isinstance(device, Mapping) else None,
        root=configured_calibration_root(),
        path=household_mic_path(),
    )


def _setup_calibration_observation(setup: Any) -> tuple[str, str]:
    """``(mode, calibration_id)`` for the uncalibrated-capture WARN, so the journal
    tells a capture with NO setup (``"absent"``) from one whose calibration didn't
    resolve. Only these two are extracted; the id is a stored-record id, not a
    secret."""
    if not isinstance(setup, Mapping):
        return "absent", ""
    calibration = setup.get("calibration")
    if not isinstance(calibration, Mapping):
        return "absent", ""
    return (
        str(calibration.get("mode") or ""),
        str(calibration.get("calibration_id") or ""),
    )


def bind_production_analyze(
    *,
    resolve_calibration: Callable[[Any, Any], Any] | None = resolve_setup_calibration,
    meta: dict[str, Any] | None = None,
) -> "AnalyzeCapture":
    """The real ``analyze`` seam: a capture's answer → ``analyze_program_capture``.

    Without a resolved calibration the analysis still runs, since relative timing and
    level stay valid, but never silently: a WARN ``event=`` fires and ``meta``
    records the per-phase ``{"applied": False}``.

    ``phase`` is the conductor's flow phase, NOT ``program.phase``: a timing take
    plays VERIFY's summed sweep, so ``program.phase == "verify"`` for it.
    """

    def _analyze(
        program: Any, result: Any, priors: Any, geometry: Any, *, phase: str,
    ) -> Any:
        wav = getattr(result, "wav", result)
        samples, rate = decode_wav_to_mono(wav)
        setup = getattr(result, "setup", None)
        record = None
        if resolve_calibration is not None:
            try:
                record = resolve_calibration(
                    setup, getattr(result, "device", None)
                )
            except (OSError, RuntimeError, TypeError, ValueError):
                # A resolver failure downgrades to an annotated-uncalibrated
                # analysis, never a crashed capture — but it is logged.
                log_event(
                    logger,
                    "correction.crossover_v2_calibration_resolve_failed",
                    level=logging.WARNING,
                    phase=phase,
                )
                record = None
        curve = getattr(record, "curve", None)
        if record is not None and curve is None:
            # A bare CalibrationCurve is accepted; anything else is uncalibrated.
            if isinstance(record, CalibrationCurve):
                curve = record
        if curve is None:
            setup_mode, setup_calibration_id = _setup_calibration_observation(
                setup
            )
            log_event(
                logger,
                "correction.crossover_v2_uncalibrated_capture",
                level=logging.WARNING,
                phase=phase,
                setup_mode=setup_mode,
                setup_calibration_id=setup_calibration_id,
            )
        priors = dataclasses.replace(
            priors,
            mic_tier=mic_tier_for_model(getattr(record, "model", None)),
            mic_calibrated=curve is not None,
        )
        analysis = _pa_dispatch.analyze_program_capture(
            program,
            samples,
            rate,
            calibration=curve,
            geometry=geometry,
            priors=priors,
            capture_report=getattr(result, "capture_integrity", None),
        )
        if (bass := bass_evidence(program, analysis, samples, curve)) is not None:
            analysis = dataclasses.replace(analysis, bass=bass)
        if (distortion := distortion_evidence(program, analysis, samples, curve)) is not None:
            analysis = dataclasses.replace(analysis, distortion=distortion)
        fields = analysis_provenance(program, analysis, record, curve, geometry)
        if meta is not None:
            meta.setdefault("calibration", {})[phase] = fields["capture_calibration"]
            meta.setdefault("capture_provenance", {})[phase] = fields
        return analysis

    return _analyze
