# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Crossover session evidence publication and production bindings."""

from __future__ import annotations

from jasper.active_speaker.crossover_v2.capture_provenance import analysis_provenance
from jasper.active_speaker.crossover_v2.harmonic_evidence import distortion_evidence
from jasper.active_speaker.measurement_bass import bass_evidence
from jasper.active_speaker.crossover_v2.refusal_copy import CrossoverV2Refused
from jasper.active_speaker.crossover_v2.volume_claim import camilla_fader_reader
from jasper.web import correction_crossover_v2_volume as v2volume


import dataclasses
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Mapping, Sequence

from jasper.active_speaker.capture_provenance import CaptureProvenanceRecorder, record_capture_provenance
from jasper.audio_measurement.calibration import configured_calibration_root
from jasper.audio_measurement.household_mic import (
    household_mic_path,
    resolve_setup_calibration as resolve_household_setup_calibration,
    stored_setup_reference,
)
from jasper.platform.log_event import log_event

if TYPE_CHECKING:
    from jasper.active_speaker.crossover_v2_flow import AnalyzeCapture

logger = logging.getLogger(__name__)

def _wav_bytes_to_samples(wav_bytes: bytes) -> tuple[Any, int]:
    from jasper.audio_measurement.wired_capture import decode_wav_to_mono

    return decode_wav_to_mono(wav_bytes)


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


def household_setup_reference() -> Mapping[str, Any] | None:
    """The ``setup`` a capture carries, from the household's remembered microphone.

    A v2 session has no screen that picks a calibration. Fail-soft: a miss leaves
    the take uncalibrated.
    """
    try:
        return stored_setup_reference()
    except (OSError, RuntimeError, ValueError):
        log_event(
            logger,
            "correction.crossover_v2_default_calibration_hint_failed",
            level=logging.WARNING,
        )
        return None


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
        from jasper.audio_measurement import program_analysis as _pa
        from jasper.audio_measurement.calibration import mic_tier_for_model

        wav = getattr(result, "wav", result)
        samples, rate = _wav_bytes_to_samples(wav)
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
            from jasper.audio_measurement.calibration import CalibrationCurve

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
        analysis = _pa.analyze_program_capture(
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


def open_v2_evidence_store(topology: Any) -> tuple[Any, str]:
    """Open a fresh v2 commissioning bundle + its exact evidence store: its own
    retention-bounded bundle under ``sessions_dir()``. Returns ``(store,
    bundle_session_id)``."""
    from jasper.active_speaker.bundles import open_bundle
    from jasper.active_speaker.commissioning_evidence_store import (
        CommissioningEvidenceStore,
    )

    info = open_bundle(topology, calibration_id="")
    if not isinstance(info, Mapping) or not info.get("session_id"):
        raise CrossoverV2Refused(
            "could not open a commissioning evidence bundle for this session"
        )
    session_id = str(info["session_id"])
    store = CommissioningEvidenceStore.open(
        Path(str(info["bundle_dir"])), expected_session_id=session_id
    )
    return store, session_id


def _record_store(store: Any, capture_session_id: str) -> Any:
    """The durable-write seam for this session's evidence (ADR-0227 §12): a frozen
    dataclass over the bundle, so building it several times makes one writer, not
    several."""
    from jasper.active_speaker.crossover_v2.record_store import BankedRecordStore

    return BankedRecordStore(evidence=store, capture_session_id=capture_session_id)


@dataclass(frozen=True)
class _HeldSession:
    """What one prepared capture hosting holds between ``open`` and the run: the
    engine's session and the source walk, which have different lifetimes."""

    tuning: Any
    run: Any


@dataclass(frozen=True)
class ProductionPlay:
    graph: Any
    compose: Any


def bind_production_play(
    *,
    camilla_factory: Any,
    evidence_store: Any,
    capture_session_id: str,
    topology: Any,
    preset: Any,
    role_channels: Mapping[str, int],
    playback_device: str,
    safety_profile: Mapping[str, Any],
    role_targets: Mapping[str, str],
    protection_sections_by_role: Mapping[str, Sequence[Any]],
    config_dir: str | None = None,
    provenance: CaptureProvenanceRecorder | None = None,
    program_for_spec: Callable[[Any, Any], Any],
    roles: Sequence[Any],
) -> "ProductionPlay":
    """Bind the shared graph and stimulus owners to this session's state."""
    from jasper.active_speaker.crossover_v2.composition import bind_program_composer
    from jasper.active_speaker.crossover_v2.door import bind_measurement_graph
    from jasper.active_speaker.measurement_emit import MeasurementGraphProfile, measurement_graph_evidence
    from jasper.platform.paths import CANONICAL_CAMILLA_CONFIG_DIR

    resolved_config_dir = config_dir or str(CANONICAL_CAMILLA_CONFIG_DIR)
    session_graph = bind_measurement_graph(
        MeasurementGraphProfile(
            preset=preset, topology=topology, role_channels=role_channels,
            playback_device=playback_device,
            protection_sections_by_role=protection_sections_by_role,
        ), camilla_factory=camilla_factory, config_dir=resolved_config_dir,
    )

    async def _before_play(spec: Any, program: Any, artifact: Any, phase: str) -> None:
        await v2volume.session_volume_plan().hold_measurement_volume(
            camilla_fader_reader(camilla_factory), context=f"capture:{phase}",
        )
        await record_capture_provenance(
            provenance, open_cam=camilla_factory,
            graph_kind="tuning_measurement", program=program,
            phase=phase, artifact=artifact,
            read_volume_plan=v2volume.session_volume_plan,
        )

    compose = bind_program_composer(
        program_for_spec=program_for_spec, store=evidence_store,
        capture_session_id=capture_session_id, cam_factory=camilla_factory,
        config_dir=resolved_config_dir, topology=topology,
        safety_profile=safety_profile, role_targets=role_targets,
        before_play=_before_play, graph_yaml=session_graph.installed_graph_yaml,
        level_reference_yaml=session_graph.level_reference_yaml,
        roles=roles,
        graph_evidence_for_spec=lambda spec: measurement_graph_evidence(
            scope=spec.graph_scope, candidate_id=spec.candidate_id, cleared_layers=spec.cleared_layers),
    )

    return ProductionPlay(graph=session_graph, compose=compose)
