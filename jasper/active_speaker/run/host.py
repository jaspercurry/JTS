# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""One measurement run on this speaker: admit it, bind it to the microphone, the graph and
the volume, play it through the shared executor, and bank its round."""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import Any

from jasper.active_speaker.capture import wiring as capture_wiring
from jasper.active_speaker.capture.door import bind_measurement_graph, isolation_hold
from jasper.active_speaker.capture.play_context import CaptureProvenanceRecorder, record_capture_provenance
from jasper.active_speaker.capture.session import TuningSession
from jasper.active_speaker.capture.session_volume import SessionVolumeRestoreResult, session_volume_plan
from jasper.active_speaker.capture.volume_claim import camilla_fader_reader
from jasper.active_speaker.capture.wired_stimulus import CapturedRecordStore, WiredStimulusCapture
from jasper.active_speaker.crossover.summed_alignment import session_reference
from jasper.active_speaker.graph import branch_chain
from jasper.active_speaker.plan.programs import SPOT_LEVEL, near_field_drivers
from jasper.active_speaker.plan.speaker_inputs import resolve_conductor_context
from jasper.active_speaker.plan.stimuli import predictive_program_for_spec, probe_fader_db
from jasper.active_speaker.plan.vocabulary import CrossoverV2FlowError
from jasper.active_speaker.refusals import (
    CrossoverV2Refused, REASON_COMPLETE_REQUESTED, REASON_REGISTRY, REASON_VOLUME_UNRESOLVED,
    exception_detail, failure_message, refusal_copy_for,
)
from jasper.active_speaker.rounds.bank import finish_round
from jasper.active_speaker.run import preflight_facts, runner, state as run_state
from jasper.active_speaker.run.analysis_session import CrossoverV2Session
from jasper.active_speaker.run.arm_walk import mover_present
from jasper.active_speaker.run.capture_analysis import bind_production_analyze
from jasper.active_speaker.run.capture_source import CaptureBeginRefused, CaptureStopped, refusal_envelope
from jasper.active_speaker.run.mover_screens import unfinished_fault
from jasper.active_speaker.run.position_gate import PositionGate
from jasper.active_speaker.run.preflight import PreflightIssue, preflight
from jasper.active_speaker.run.request import RunRequest, resolve_plan, run_envelope
from jasper.active_speaker.run.runner import RunDoor, RunSignals, preview_schedule
from jasper.active_speaker.run.schedule import prepare_plan_captures
from jasper.active_speaker.run.stops import LateralWalkRefused
from jasper.active_speaker.run.take_binding import TakeBinding
from jasper.active_speaker.run.walk import Placement, place_captures, wall_clock_ceiling_s
from jasper.active_speaker.takes.bundle import mark_state
from jasper.active_speaker.takes.evidence_store import create_evidence_store
from jasper.active_speaker.takes.manifest import RunManifest, incumbent_fingerprints
from jasper.active_speaker.takes.store import BankedRecordStore
from jasper.active_speaker.tune import compile as tune_compile
from jasper.active_speaker.tune.applied import load_applied_baseline_profile_state
from jasper.active_speaker.tune.base import named_base
from jasper.audio_measurement.mic.household import resolved_household_sensitivity, stored_setup_reference
from jasper.audio_measurement.mic.wired_capture import WiredCaptureError, WiredMicDevice, require_wired_mic
from jasper.audio_measurement.program_analysis.model import SWEEP_PEAK_TO_RMS_DB
from jasper.fanin.route_health import snapshot_route_health
from jasper.platform.log_event import log_event

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PreparedRun:
    """One admitted run. ``open`` binds the hardware and returns the walk to play."""

    session_id: str
    open: Callable[[], Callable[[], Awaitable[None]]]
    signals: RunSignals
    position_gate: PositionGate
    first: Placement
    #: What the answer states of this run: its subject, parameters and preflight (ADR-0389).
    staged: Mapping[str, Any]


def _refused(exc: Exception) -> CrossoverV2Refused:
    if isinstance(exc, LateralWalkRefused):
        return CrossoverV2Refused(exc.detail, code=exc.reason)
    return CrossoverV2Refused(str(exc), code=getattr(exc, "reason", None) or "program_plan_shape_invalid")


def prepare(raw: Mapping[str, Any], *, status: Mapping[str, Any], camilla_factory: Any) -> PreparedRun:
    if set(raw) - {"request", "attest_rig_clear"} or not isinstance(raw.get("request"), Mapping):
        raise CrossoverV2Refused("A run request is required", code="program_plan_shape_invalid")
    try:
        source = RunRequest.from_mapping(raw["request"])
    except ValueError as exc:
        raise _refused(exc) from exc
    if session_volume_plan().needs_recovery:
        raise CrossoverV2Refused(
            "the measurement volume needs recovery; recover it before starting "
            "a new session", code=REASON_VOLUME_UNRESOLVED,
        )
    try:
        context = resolve_conductor_context(status)
    except CrossoverV2Refused as exc:  # answered as the preflight reports it, default action included
        refusal = PreflightIssue.from_code(exc.code, str(exc))
        raise CrossoverV2Refused(refusal.detail, code=refusal.code, next_action=refusal.next_action) from exc
    try:
        request = resolve_plan(source, targets=lambda side: near_field_drivers(context.topology, side))
    except (ValueError, CrossoverV2FlowError) as exc:
        raise _refused(exc) from exc
    # An arm plan plays only on the operator's word that the arm's path is clear.
    facts = preflight_facts.read_preflight_facts(request, context=context,
                                                mover_available=mover_present(request.mover),
                                                rig_clear_attested=raw.get("attest_rig_clear") is True)
    report = preflight(request, facts)
    issue = next((issue for issue in report.issues if issue.blocking), None)
    if issue is not None:
        raise CrossoverV2Refused(issue.detail, code=issue.code, next_action=issue.next_action)
    for name in facts.candidates:
        named_base(name)  # banks the declared tune a run names, as the run then reads it by its whole id
    request = report.plan
    captures = prepare_plan_captures(request, roles_bands=context.roles_bands)
    try:
        protection = branch_chain.confirmed_protection_sections(context.safety_profile, context.role_targets)
    except ValueError as exc:
        raise CrossoverV2Refused("The confirmed driver protection cannot be used for this measurement.",
                                 code="driver_protection_invalid") from exc

    signals = RunSignals()
    position_gate = PositionGate(mover=request.mover)
    session_id = "wired-" + secrets.token_hex(8)
    placements = place_captures([capture.stop.pose for capture in captures])
    position_gate.publish(preview_schedule(request, captures, context))

    def _open() -> Callable[[], Awaitable[None]]:
        device = _wired_mic(session_id)
        evidence_store = create_evidence_store(context.topology)
        bundle = Path(evidence_store.bundle_dir)
        ceiling_s = wall_clock_ceiling_s(len(placements))
        session_volume_plan().set_wall_clock_ceiling_s(ceiling_s)
        refs: dict[str, Any] = {}
        provenance = CaptureProvenanceRecorder()
        conductor = CrossoverV2Session(
            session_id=session_id,
            source_preset=context.preset,
            roles_bands=context.roles_bands,
            fc_hz=context.fc_hz,
            driver_caps_dbfs=context.driver_caps_dbfs,
            driver_sweep_duration_limits_s=context.driver_sweep_duration_limits_s,
            target_bands=context.driver_bands,
            # The fader a run opens at when no level is asked; the run door replaces it at the first level window.
            session_volume_db=probe_fader_db(context.driver_caps_dbfs),
            analyze=bind_production_analyze(meta=refs),
            read_reference=partial(session_reference, bundle),
            index_phase_map={index: capture.spec.program_phase for index, capture in enumerate(captures, 1)},
            driver_spacing_m=context.driver_spacing_m,
            measure_specs_by_index={index: capture.spec for index, capture in enumerate(captures, 1)},
            measurement_protection_sections_by_role=protection,
        )
        graph, compose = bind_production_play(
            context, protection=protection, evidence_store=evidence_store, session_id=session_id,
            provenance=provenance, program_for_spec=conductor.compose_program, camilla_factory=camilla_factory,
        )
        run_state.persist_failure(session_id, None)
        manifest = RunManifest(session_id, BankedRecordStore(evidence=evidence_store, capture_session_id=session_id),
                               incumbent=incumbent_fingerprints(load_applied_baseline_profile_state()))
        door, grade = bind_run_door(
            context, conductor, manifest, device=device, bundle=bundle, graph=graph, compose=compose, refs=refs,
            provenance=provenance, ceiling_s=ceiling_s, ceiling_db_spl=report.spl_ceiling_db_spl,
            camilla_factory=camilla_factory,
        )
        walk = bind_walk(
            conductor, door=door, signals=signals, position_gate=position_gate, ceiling_s=ceiling_s,
            manifest=manifest, grade=grade, request=request, captures=captures,
        )
        return partial(_walk_and_bank, walk, session_id, bundle, position_gate)

    subject, parameters = run_envelope(request)
    return PreparedRun(
        session_id=session_id, open=_open, signals=signals, position_gate=position_gate, first=placements[0],
        staged={"subject": subject, "parameters": parameters, "schedule": report.to_dict()},
    )


async def _walk_and_bank(walk: Callable[[], Awaitable[None]], session_id: str, bundle: Path, gate: PositionGate) -> None:
    """Bank the round only once this run's own record says that the volume is settled: Start over
    removes that record, and an unsettled fader leaves the bundle open."""
    completed = False
    try:
        await walk()
        completed = True
    finally:
        state = run_state.load() or {}
        if state.get("session_id") == session_id and (state.get("execution") or {}).get("volume_restore") in {
            SessionVolumeRestoreResult.EXACT_RESTORED, SessionVolumeRestoreResult.EMERGENCY_ATTENUATED,
            SessionVolumeRestoreResult.ALREADY_RESOLVED, "not_opened",
        }:
            closed = mark_state(bundle, "closed")
            if closed is None and completed:
                raise OSError("the measurement bundle could not be closed")
            if closed is not None:
                progress = gate.published().get("run") or {}
                banked, _ = await asyncio.to_thread(finish_round, bundle)
                gate.publish({**progress, **({"round_dir": str(banked.path)} if banked
                                             else {"packet_error": "packet_save_failed"})})


def _wired_mic(session_id: str) -> WiredMicDevice:
    """The microphone this run records on; a missing one keeps its refusal code."""
    try:
        device = require_wired_mic()
    except WiredCaptureError as exc:
        raise CrossoverV2Refused(str(exc), code=str(getattr(exc, "code", "") or "")) from exc
    log_event(logger, "correction.crossover_v2_wired_selected",
              card=device.card_id, usb_id=device.usb_id, model=device.model_key)
    log_event(logger, "correction.crossover_v2_wired_open",
              session_id=session_id, card=device.card_id, model=device.model_key)
    return device


def household_setup_reference() -> Mapping[str, Any] | None:
    """The ``setup`` a capture carries, from the household's remembered microphone.
    Fail-soft: a miss leaves the take uncalibrated."""
    try:
        return stored_setup_reference()
    except (OSError, RuntimeError, ValueError):
        log_event(logger, "correction.crossover_v2_default_calibration_hint_failed", level=logging.WARNING)
        return None


def bind_production_play(
    context: Any, *, protection: Mapping[str, Sequence[Any]], evidence_store: Any, session_id: str,
    provenance: CaptureProvenanceRecorder | None, program_for_spec: Callable[[Any, Any], Any], camilla_factory: Any,
) -> tuple[Any, Any]:
    """The measurement graph this run plays through, and what composes each stimulus for it."""
    graph = bind_measurement_graph(
        tune_compile.MeasurementGraphProfile(
            preset=context.preset, topology=context.topology, role_channels=context.role_channels,
            playback_device=context.playback_device, protection_sections_by_role=protection,
        ), camilla_factory=camilla_factory,
    )

    async def _before_play(spec: Any, program: Any, artifact: Any, phase: str) -> None:
        await session_volume_plan().hold_measurement_volume(
            camilla_fader_reader(camilla_factory), context=f"capture:{phase}",
        )
        await record_capture_provenance(
            provenance, open_cam=camilla_factory, graph_kind="tuning_measurement", program=program,
            phase=phase, artifact=artifact, read_volume_plan=session_volume_plan,
        )

    return graph, capture_wiring.bind_program_composer(
        program_for_spec=program_for_spec, store=evidence_store, capture_session_id=session_id,
        cam_factory=camilla_factory, topology=context.topology, safety_profile=context.safety_profile,
        role_targets=context.role_targets, before_play=_before_play, graph_yaml=graph.installed_graph_yaml,
        level_reference_yaml=graph.level_reference_yaml, roles=context.roles_bands,
        graph_evidence_for_spec=lambda spec: tune_compile.measurement_graph_evidence(
            scope=spec.graph_scope, candidate_id=spec.candidate_id, cleared_layers=spec.cleared_layers),
    )


def bind_run_door(
    context: Any, conductor: Any, manifest: Any, *, device: WiredMicDevice, bundle: Path, graph: Any, compose: Any,
    refs: dict[str, Any], ceiling_s: float, ceiling_db_spl: float | None, camilla_factory: Any,
    provenance: CaptureProvenanceRecorder | None = None,
) -> tuple[RunDoor, runner.Grade]:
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
        records.capture = WiredStimulusCapture(
            device=device, bundle_dir=bundle, setup_reference=household_setup_reference,
            spl_monitor=door.spl_monitor, read_route_health=snapshot_route_health,
        )
        conductor.set_excitation(replace(conductor.excitation, session_volume_db=door.measurement_volume_db))
        return TuningSession(
            manifest.run_id, capture_wiring.bind_engine_seams(
                session_graph=door.graph, compose_stimulus=compose,
                capture_stimulus=records.capture, records=records, volume_claim=door.claim,
                session_volume_plan=session_volume_plan(),
            ), door.measurement_volume_db, allocate_take_id,
        )

    door = RunDoor(
        isolation_hold(graph=graph, camilla_factory=camilla_factory,
                       action="measuring", plan=session_volume_plan(), wall_clock_ceiling_s=ceiling_s),
        build, sensitivity, device, ceiling_db_spl, conductor.caps_dbfs,
        program_for_spec=predictive_program_for_spec(context),
    )
    return door, takes.grade


@contextmanager
def _terminal_persist(terminal: BaseException, **fields: Any) -> Iterator[None]:
    """A persist on a terminal arm: its own failure is logged, never raised in
    place of ``terminal``, which is the run's answer (a cancellation above all)."""
    try:
        yield
    except Exception as failed:  # noqa: BLE001 - the terminal exception outranks it
        log_event(
            logger, "correction.crossover_v2_terminal_persist_failed", level=logging.WARNING,
            terminal=type(terminal).__name__,
            reason=getattr(failed, "code", None) or type(failed).__name__, **fields,
        )


def bind_walk(
    conductor: Any, *, signals: RunSignals, ceiling_s: float,
    door: RunDoor, manifest: Any, request: Any, captures: Any, grade: runner.Grade,
    position_gate: PositionGate,
    monotonic: Callable[[], float] = time.monotonic,
) -> Callable[[], Awaitable[None]]:
    """The run through the shared executor, with each way it can end written to the run state."""
    session_id = conductor.session_id

    async def walk() -> None:
        deadline = monotonic() + ceiling_s

        def admit(index: int, attempt: int, entry: Any, ledger: Any) -> None:
            if signals.stop.is_set():
                raise CaptureStopped("capture stopped")
            if monotonic() > deadline:
                raise CaptureBeginRefused("session_ceiling_expired", "The run exceeded its time limit")
            index = manifest.planned[index - 1].get("capture_index", index)
            phase = conductor.phase_of_index(index)
            ledger.admit()
            log_event(logger, "correction.crossover_v2_authorized", session_id=session_id,
                      phase=phase, index=index, attempt=attempt, charge=ledger.charge,
                      extra_used=ledger.by_household, extra_by_speaker=ledger.by_speaker)

        def publish_failure(exc: BaseException) -> str:
            code = refusal_envelope(exc)["code"]
            if isinstance(exc, (asyncio.CancelledError, CaptureStopped)):
                code = signals.stop_reason
            elif code not in REASON_REGISTRY:
                code = "internal_error"
            position_gate.abandon_hold()
            position_gate.publish({"status": "failed", "fault": code, "next_action": refusal_copy_for(code)[1]})
            return str(code)

        def record_restore() -> None:
            restore = door.isolation.restore_result if door.isolation else None
            run_state.persist_execution_result(session_id, volume_restore=restore or "not_opened")

        result = None
        try:
            try:
                result = await runner.run_plan(
                    request, door=door, manifest=manifest, grade=grade, gate=position_gate, captures=captures,
                    signals=signals, admit=admit,
                )
            except BaseException as exc:  # record the restore on every terminal arm
                with _terminal_persist(exc, persist="execution_result", session_id=session_id):
                    record_restore()
                raise
            record_restore()
            if result.reason and result.reason != REASON_COMPLETE_REQUESTED:
                if result.reason == signals.stop_reason or result.cancelled:
                    raise CaptureStopped("capture stopped")
                code = result.reason if result.reason in REASON_REGISTRY else "internal_error"
                detail = result.detail if code == result.reason else ": ".join(filter(None, (result.reason, result.detail)))
                raise CrossoverV2Refused(failure_message(code, detail=detail, failed_roles=result.failed_roles), code=code)
        except BaseException as exc:  # persist every terminal arm
            code = publish_failure(exc)
            detail = result.detail if result is not None else ""
            with _terminal_persist(exc, persist="terminal_failure", session_id=session_id):
                run_state.persist_terminal_failure(session_id, code, detail=detail or exception_detail(exc),
                                                   failed_roles=result.failed_roles if result is not None else ())
            raise
        else:
            try:
                fault = unfinished_fault(position_gate.published().get("run") or {})
                run_state.persist_failure(session_id, fault or None, detail=result.detail if fault else "",
                                          failed_roles=result.failed_roles if fault else ())
            except BaseException as exc:  # publish persistence faults
                publish_failure(exc)
                raise

    return walk
