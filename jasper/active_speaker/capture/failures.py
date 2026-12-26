# SPDX-FileCopyrightText: 2026 Jasper Curry
# SPDX-License-Identifier: Apache-2.0

"""Classify measurement failures for HTTP hosts and banked runs."""

from ..declaration.driver_fields import MeasurementGraphRefused
from ..plan.vocabulary import CrossoverV2FlowError
from .program_transaction import (
    STIMULUS_LEVEL_NOT_READY, StimulusCaptureStopped, admission_incident,
)
from ..refusals import (
    REASON_MEASUREMENT_VOLUME_DRIFT, REASON_MEASUREMENT_GRAPH_UNAVAILABLE,
    REASON_PROGRAM_MEASUREMENT_INPUTS_INVALID, REASON_PROGRAM_UNPLAYABLE,
    REASON_PROTECTION_NOT_SEPARABLE, REASON_PROTECTION_SWEEP_TOO_LOW, REASON_SPL_CEILING_EXCEEDED,
)
from .session_graph import SessionGraphError
from .admission import ProgramAdmissionError, ProgramAdmissionRefusal
from .playback import ProgramPlaybackError, ProgramPlaybackRefused
from .session_volume import SessionVolumePlanError
from .fader_hold import MeasurementFaderDrift
from jasper.audio_measurement.program_analysis.model import ConfiguredPathConditioningError
from jasper.audio_measurement.mic.wired_capture import WiredSplCeilingExceeded


def classify_program_failure(exc: BaseException) -> tuple[str, tuple[str, ...]] | None:
    """Return the reason and refusal codes, or None outside the measurement family."""
    if isinstance(exc, MeasurementGraphRefused):
        return exc.code, ()
    if isinstance(exc, SessionGraphError):
        return REASON_MEASUREMENT_GRAPH_UNAVAILABLE, ()
    if (
        isinstance(exc, StimulusCaptureStopped)
        and exc.code == WiredSplCeilingExceeded.code
    ):
        return REASON_SPL_CEILING_EXCEEDED, ()
    if isinstance(exc, MeasurementFaderDrift):
        return REASON_MEASUREMENT_VOLUME_DRIFT, ()
    if isinstance(exc, ConfiguredPathConditioningError):
        return (
            REASON_PROTECTION_SWEEP_TOO_LOW if exc.protection_floor
            else REASON_PROTECTION_NOT_SEPARABLE
        ), (exc.slug,)
    if isinstance(exc, SessionVolumePlanError):
        return STIMULUS_LEVEL_NOT_READY, ()
    if not isinstance(
        exc, (ProgramPlaybackError, ProgramAdmissionError, CrossoverV2FlowError)
    ):
        return None
    refusals: tuple[str, ...] = ()
    if isinstance(exc, ProgramPlaybackRefused):
        refusals = tuple(reason.value for reason in exc.admission.refusals)
    code = (
        REASON_PROGRAM_MEASUREMENT_INPUTS_INVALID
        if ProgramAdmissionRefusal.MEASUREMENT_INPUTS_INVALID.value in refusals
        else admission_incident(exc) if isinstance(exc, ProgramPlaybackRefused)
        else REASON_PROGRAM_UNPLAYABLE
    )
    return code, refusals
