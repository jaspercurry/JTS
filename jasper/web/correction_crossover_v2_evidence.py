# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""What a measurement session plays, and where it banks its records."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Sequence

from jasper.active_speaker.capture import door as capture_door, wiring as capture_wiring
from jasper.active_speaker.capture.play_context import CaptureProvenanceRecorder, record_capture_provenance
from jasper.active_speaker.capture.volume_claim import camilla_fader_reader
from jasper.active_speaker.takes.store import BankedRecordStore
from jasper.active_speaker.tune import compile as tune_compile
from jasper.audio_measurement.mic.household import stored_setup_reference
from jasper.platform.log_event import log_event
from jasper.web import correction_crossover_v2_volume as v2volume

logger = logging.getLogger(__name__)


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


def _record_store(store: Any, capture_session_id: str) -> Any:
    """The durable-write seam for this session's evidence (ADR-0227 §12): a frozen
    dataclass over the bundle, so building it several times makes one writer, not
    several."""
    return BankedRecordStore(evidence=store, capture_session_id=capture_session_id)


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
    provenance: CaptureProvenanceRecorder | None = None,
    program_for_spec: Callable[[Any, Any], Any],
    roles: Sequence[Any],
) -> "ProductionPlay":
    """Bind the shared graph and stimulus owners to this session's state."""
    session_graph = capture_door.bind_measurement_graph(
        tune_compile.MeasurementGraphProfile(
            preset=preset, topology=topology, role_channels=role_channels,
            playback_device=playback_device,
            protection_sections_by_role=protection_sections_by_role,
        ), camilla_factory=camilla_factory,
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

    compose = capture_wiring.bind_program_composer(
        program_for_spec=program_for_spec, store=evidence_store,
        capture_session_id=capture_session_id, cam_factory=camilla_factory,
        topology=topology,
        safety_profile=safety_profile, role_targets=role_targets,
        before_play=_before_play, graph_yaml=session_graph.installed_graph_yaml,
        level_reference_yaml=session_graph.level_reference_yaml,
        roles=roles,
        graph_evidence_for_spec=lambda spec: tune_compile.measurement_graph_evidence(
            scope=spec.graph_scope, candidate_id=spec.candidate_id, cleared_layers=spec.cleared_layers),
    )

    return ProductionPlay(graph=session_graph, compose=compose)
