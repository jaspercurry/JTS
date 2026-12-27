# SPDX-FileCopyrightText: 2026 Jasper Curry
# SPDX-License-Identifier: Apache-2.0

"""Bind one run to its door, and publish the round it banks."""
from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable

from jasper.active_speaker.capture.door import isolation_hold
from jasper.active_speaker.capture.session import TuningSession
from jasper.active_speaker.capture.wired_stimulus import CapturedRecordStore
from jasper.active_speaker.capture.wiring import bind_engine_seams
from jasper.active_speaker.plan.programs import SPOT_LEVEL
from jasper.active_speaker.plan.stimuli import predictive_program_for_spec
from jasper.active_speaker.rounds.bank import finish_round
from jasper.active_speaker.run.runner import Grade, RunDoor
from jasper.active_speaker.run.take_binding import TakeBinding
from jasper.audio_measurement.mic.household import resolved_household_sensitivity
from jasper.audio_measurement.program_analysis.model import SWEEP_PEAK_TO_RMS_DB
from jasper.platform.log_event import log_event
from jasper.web import correction_crossover_v2_volume as v2volume

logger = logging.getLogger(__name__)


def bind_run_door(*, stimulus_capture: Callable[..., Any], device: Any, evidence_store: Any,
                  manifest: Any, production: Any, conductor: Any, refs: Any,
                  ceiling_s: float, ceiling_db_spl: float | None,
                  camilla_factory: Any, context: Any, provenance: Any = None) -> tuple[RunDoor, Grade]:
    sensitivity = resolved_household_sensitivity(device)
    check_target = None
    if sensitivity is not None:
        # CHECK aims at the first spot's target at the microphone (ADR-0403 §4). That
        # target is a located sweep's RMS level; CHECK's solve compares peaks.
        check_target = float(sensitivity.dbfs_from_db_spl(SPOT_LEVEL.target_db_spl)) + SWEEP_PEAK_TO_RMS_DB
        log_event(logger, "correction.check_level_target", target_db_spl=SPOT_LEVEL.target_db_spl,
                  target_capture_dbfs=check_target)
    records = CapturedRecordStore(manifest, None)
    takes = TakeBinding(conductor, records, manifest, refs, provenance=provenance, check_target_capture_dbfs=check_target,
                        diameters_mm_by_target=context.radiating_diameter_mm_by_target)

    def build(door: Any, allocate_take_id: Any) -> TuningSession:
        capture = stimulus_capture(device, evidence_store, spl_monitor=door.spl_monitor)
        records.capture = capture
        conductor.set_excitation(replace(conductor.excitation, session_volume_db=door.measurement_volume_db))
        return TuningSession(
            manifest.run_id, bind_engine_seams(
                session_graph=door.graph, compose_stimulus=production.compose,
                capture_stimulus=capture, records=records, volume_claim=door.claim,
                session_volume_plan=v2volume.session_volume_plan(),
            ), door.measurement_volume_db, allocate_take_id,
        )

    door = RunDoor(
        isolation_hold(graph=production.graph, camilla_factory=camilla_factory,
                       action="measuring", plan=v2volume.session_volume_plan(), wall_clock_ceiling_s=ceiling_s),
        build, sensitivity, device, ceiling_db_spl, conductor.caps_dbfs,
        program_for_spec=predictive_program_for_spec(context),
    )
    return door, takes.grade


async def publish_round_packet(bundle: Path, gate: Any) -> None:
    progress = gate.published().get("run") or {}
    banked, _ = await asyncio.to_thread(finish_round, bundle)
    gate.publish({**progress, **({"round_dir": str(banked.path)} if banked else {"packet_error": "packet_save_failed"})})
