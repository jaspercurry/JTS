# SPDX-FileCopyrightText: 2026 Jasper Curry
# SPDX-License-Identifier: Apache-2.0

"""Execute planned captures with one retry owner and one evidence manifest (ADR-0296)."""

from __future__ import annotations

import asyncio
import logging
import sys
import time
from collections import Counter
from contextlib import AbstractAsyncContextManager, AsyncExitStack
from dataclasses import dataclass, field, replace
from functools import partial
from itertools import accumulate, groupby
from threading import Event, Lock
from types import SimpleNamespace
from typing import Any, Awaitable, Callable, Mapping, Sequence

from jasper.active_speaker.capture.door import IsolationHold, MeasurementDoorRefused, OpenMeasurementDoor, level_window
from jasper.active_speaker.capture.failures import classify_program_failure
from jasper.active_speaker.capture.program_transaction import StimulusCaptureStopped, playback_observer
from jasper.active_speaker.capture.session import TuningSession
from jasper.active_speaker.declaration.driver_fields import MeasurementGraphRefused
from jasper.active_speaker.plan.phases import PHASE_CHECK
from jasper.active_speaker.plan.programs import BASE_CANDIDATE
from jasper.active_speaker.plan.spec import MeasureSpec, branch_probes, solo_target
from jasper.active_speaker.plan.stimuli import predictive_program_for_spec
from jasper.active_speaker.refusals import (
    CAPTURE_QUALITY_REFUSAL_CODES, REASON_INTERNAL_ERROR, REASON_LEVEL_UNSOLVED, REASON_REGISTRY, REASON_RETRIES_SPENT,
    REASON_USER_STOPPED, TakeVerdict, channel_map_failed_roles, exception_detail,
)
from jasper.active_speaker.run.capture_source import CaptureBeginDeferred, CaptureBeginRefused, CaptureStopped
from jasper.active_speaker.run.position_gate import POSITION_HOLD_POLL_S, PositionGate
from jasper.active_speaker.run.retakes import LEVEL_RETAKES as _LEVEL_RETAKES, SlotAttempts
from jasper.active_speaker.run.schedule import PlanCapture, run_probe_index
from jasper.active_speaker.run.stops import (
    WALK_COMMISSIONING_STOP_UNSET, WALK_LEVEL_POLICY_INVALID, WALK_SPL_CALIBRATION_REQUIRED, AngleCaptureRequest,
    LateralWalkRefused, level_sets, resolve_request, take_level,
)
from jasper.active_speaker.run.take_levels import TakeLevels, Work
from jasper.active_speaker.run.take_verdict import assess, level_drift_verdict
from jasper.active_speaker.run.walk import announce_run, pose_batch_screens, position_geometry, position_screen_keys
from jasper.active_speaker.run.words import PLACE_MICROPHONE, take_counts
from jasper.active_speaker.takes.manifest import RunManifest, driver_level_mismatches
from jasper.active_speaker.tune.apply.restore_wait import resilient_restore
from jasper.audio_measurement.mic.identity import SUPPORTED_MODELS
from jasper.audio_measurement.mic.wired_capture import WIRED_POST_ROLL_S, WiredSplMonitor
from jasper.audio_measurement.program_analysis.model import ProgramAnalysis
from jasper.audio_measurement.stimulus.program import KIND_PILOT, KIND_SUMMED_SWEEP, ExcitationProgram, is_level_probe
from jasper.measurement_window.window import MeasurementWindowError
from jasper.platform.log_event import log_event

logger = logging.getLogger(__name__)
_OWN_CODE = (CaptureBeginRefused, StimulusCaptureStopped)
Analyze = Callable[[Mapping[str, Any]], ProgramAnalysis]
#: What a take's assessment may raise and still answer with a stop; any other ends the run.
_ASSESSMENT_FAILURES = (ValueError, KeyError, OSError)

@dataclass
class RunSignals:
    """Thread-safe host inputs, consumed only by the executor."""

    retake: Event = field(default_factory=Event)
    complete: Event = field(default_factory=Event)
    stop: Event = field(default_factory=Event)
    stop_reason: str = field(init=False, default=REASON_USER_STOPPED)
    _stop_lock: Any = field(init=False, default_factory=Lock, repr=False)

    def request_stop(self, reason: str = REASON_USER_STOPPED) -> None:
        with self._stop_lock:
            if not self.stop.is_set():
                self.stop_reason = reason
                self.stop.set()


def spl_monitor_note(ceiling_db_spl: float) -> str:
    return f"ceiling_{float(ceiling_db_spl):g}_db_spl"


def spl_watch(*, ceiling_db_spl: float, sensitivity: Any | None, device: Any) -> tuple[WiredSplMonitor, str]:
    """Require a calibrated watch at the commissioning stop."""
    if sensitivity is None:
        raise LateralWalkRefused(
            WALK_SPL_CALIBRATION_REQUIRED,
            "an SPL ceiling requires a resolvable microphone sensitivity",
        )
    channel = int(SUPPORTED_MODELS[device.model_key].get("capture_channel", 0))
    return WiredSplMonitor(sensitivity, ceiling_db_spl, channel), spl_monitor_note(ceiling_db_spl)


@dataclass
class RunDoor:
    hold: AbstractAsyncContextManager[IsolationHold]
    build_session: Callable[[OpenMeasurementDoor, Callable[[], str]], TuningSession]
    sensitivity: Any
    device: Any
    ceiling_db_spl: float | None
    isolation: IsolationHold | None = None
    program_for_spec: Callable[..., ExcitationProgram] | None = None
    #: The session's driver caps; a door that states them finds its run's fader (ADR-0403 §4).
    caps_dbfs: Mapping[str, float] | None = None


def _pose(stop: Any) -> dict[str, Any]:
    pose = stop.pose
    return {"kind": pose.kind, "azimuth_deg": pose.azimuth_deg, "elevation_deg": pose.elevation_deg,
            "distance_m": pose.distance_m, "place": pose.place, "seat_offset_m": pose.seat_offset_m,
            **({"driver": pose.driver} if pose.driver else {}), **({"side": pose.side} if pose.side else {})}


def _planned_row(index: int, stop: Any) -> dict[str, Any]:
    return {"index": index, "pose": _pose(stop),
            "candidate_id": stop.candidate_id, "purpose": stop.purpose, "purposes": list(stop.purposes)}


# Allow a person to move the stand and confirm placement between pose batches.
HUMAN_MOVE_ALLOWANCE_S = 30


def schedule_facts(captures: Sequence[tuple[Mapping[str, Any], MeasureSpec]], program_for_spec: Callable[..., ExcitationProgram],
                   *, mover: str, program: str = "") -> dict[str, Any]:
    poses, pose_sweeps, work_sweeps, measurements_per_pose = [], [], [], []
    played_s = 0.0
    for _, batch in groupby(captures, key=lambda capture: capture[0]["place"]):
        details: list[dict[str, Any]] = []
        keys = []
        for measurement, (pose, spec) in enumerate(batch, 1):
            if not details:
                poses.append(dict(pose))
            first = program_for_spec(spec)
            # A take that finds its level or its run's fader plays its probe first (ADR-0365,
            # ADR-0403 §4), and a branch set's first take one probe of each branch alone (§3).
            probe = first if is_level_probe(first) else None
            excitation = first if probe is None else program_for_spec(spec, stimulus_dbfs=0.0)
            for play in (*([] if probe is None else [probe]), *map(program_for_spec, branch_probes(spec)), excitation):
                played_s += play.total_samples / play.sample_rate_hz + WIRED_POST_ROLL_S
            segments = excitation.stimulus_segments()
            work_sweeps.append(len(segments))
            for segment in segments:
                keys.append((spec.graph_scope, spec.candidate_id, spec.program_phase, segment.role, segment.kind))
                details.append({"role": segment.role or "summed", "kind": segment.kind, "phase": spec.program_phase,
                                "scope": spec.graph_scope})
        totals = Counter(keys)
        seen: Counter[tuple[str, str | None, str | None, str | None, str]] = Counter()
        for key, row in zip(keys, details):
            seen[key] += 1
            row.update(repeat=seen[key], repeats=totals[key])
        measurements_per_pose.append(measurement)
        pose_sweeps.append(details)
    rows = [row for pose_rows in pose_sweeps for row in pose_rows]
    counts = [len(pose_rows) for pose_rows in pose_sweeps]
    return {"program": program, "mover": mover, "poses": len(poses), "pose_details": poses,
            "measurements": len(captures), "measurements_per_pose": measurements_per_pose,
            "sweeps_per_pose": counts, "sweeps": len(rows), "work_sweeps": work_sweeps,
            "timing_sweeps": sum(row["scope"] == "timing" and row["kind"] == KIND_SUMMED_SWEEP for row in rows),
            "preparation_sweeps": sum(row["kind"] == KIND_PILOT for row in rows),
            "estimated_seconds": played_s + (len(poses) * HUMAN_MOVE_ALLOWANCE_S if mover == "human" else 0),
            "pose_sweeps": pose_sweeps}


def preview_schedule(request: AngleCaptureRequest, captures: Sequence[PlanCapture], context: Any) -> dict[str, Any]:
    specs = list(announce_run([capture.spec for capture in captures]))
    shared = level_sets([capture.stop for capture in captures], [capture.spec.graph_scope for capture in captures])
    probed = run_probe_index([(capture.spec.graph_scope, start is not None) for capture, start in zip(captures, shared)])
    if probed is not None:
        specs[probed] = replace(specs[probed], level_probe=True)
    return schedule_facts([(_pose(c.stop), spec) for c, spec in zip(captures, specs)], predictive_program_for_spec(context),
                          mover=request.mover, program=request.program or "")


async def publish_sweeps(progress: dict[str, Any], gate: PositionGate, before: int,
                         program: ExcitationProgram, play: Callable[[], Awaitable[Any]]) -> Any:
    handles = []
    def publish(index: int) -> None:
        try:
            row = progress["pose_sweeps"][progress["pose"] - 1][before + index - 1]
        except (KeyError, IndexError):
            return
        progress.update(sweep=before + index, role=row["role"], sweep_kind=row["kind"],
                        repeat=row["repeat"], repeats=row["repeats"])
        gate.publish(progress)
    try:
        for index, segment in enumerate(program.stimulus_segments(), 1):
            handles.append(asyncio.get_running_loop().call_later(segment.start_sample / program.sample_rate_hz,
                                                                 publish, index))
        return await play()
    finally:
        for handle in handles:
            handle.cancel()


async def run_plan(
    request: AngleCaptureRequest, *, manifest: RunManifest, door: RunDoor,
    analyze: Analyze, gate: PositionGate | None = None,
    signals: RunSignals | None = None,
    clock: Callable[[], float] = time.monotonic,
    gain_ceiling_db: Mapping[str, float] | None = None,
    captures: Sequence[PlanCapture],
    admit: Callable[[int, int, Any, SlotAttempts], None] | None = None,
    assessor: Callable[..., TakeVerdict] | None = None,
    measure: Callable[[TuningSession, MeasureSpec], Awaitable[Any]] | None = None,
) -> RunManifest:
    from jasper.active_speaker.tune.base import baseline_candidate_id  # lazy: baseline composition loads DSP analysis

    manifest.preset, manifest.layout = request.program, request.layout
    manifest.planned = [_planned_row(index, stop) for index, stop in enumerate(request.stops, 1)]
    try:
        resolve_request(request)
        try:
            baseline_id = (baseline_candidate_id()
                           if any(capture.spec.candidate_id == BASE_CANDIDATE for capture in captures) else "")
        except MeasurementGraphRefused as exc:
            raise LateralWalkRefused(exc.code, str(exc)) from exc
    except LateralWalkRefused as exc:
        manifest.reason, manifest.detail, manifest.finalized = exc.reason, exc.detail, True
        await manifest.persist()
        return manifest

    # Every take is a prepared capture, so each take that levels itself is marked to probe (ADR-0405).
    specs = tuple(replace(capture.spec, candidate_id=baseline_id)
                  if capture.spec.candidate_id == BASE_CANDIDATE else capture.spec for capture in captures)
    stops = [capture.resolved(request) for capture in captures]
    level_starts = level_sets([capture.stop for capture in captures], [spec.graph_scope for spec in specs])
    level = request.level.level_db
    if level is None and not door.caps_dbfs:
        raise LateralWalkRefused(WALK_LEVEL_POLICY_INVALID, "The plan needs a level or a probe to find one")
    manifest.level = {"run": {"level_db": level, "level_source": request.level_source}}
    manifest.planned = [{**_planned_row(index, capture.stop), "capture_index": index}
                        for index, capture in enumerate(captures, 1)]
    for row, stop in zip(manifest.planned, stops):
        row["pose"]["distance_m"] = position_geometry(stop.prompt).mark_distance_m
    screens = pose_batch_screens(list(range(1, len(stops) + 1)), [stop.prompt for stop in stops],
                                 [stop.candidate_id for stop in stops])
    work: list[Work] = []
    for pose_index, (_place, batch) in enumerate(groupby(enumerate(announce_run(specs)),
                                                         key=lambda row: captures[row[0]].stop.pose.place)):
        rows = list(batch)
        for config, (index, spec) in enumerate(rows, 1):
            prompt = stops[index].prompt
            entry = SimpleNamespace(screen={**stops[index].screen, "title": prompt.headline, "body": prompt.detail,
                                            **position_screen_keys(prompt), **screens.get(index + 1, {})})
            rule = take_level(captures[index].stop, scope=spec.graph_scope) if spec.level_probe else None
            work.append(Work(spec, manifest.planned[index], pose_index, config, len(rows), entry, rule, level_starts[index]))
    return await _run(work, door=door, level=level, manifest=manifest, analyze=analyze, gate=gate,
                      mover=request.mover, signals=signals or RunSignals(),
                      clock=clock, gain_ceiling_db=gain_ceiling_db, admit=admit, assessor=assessor, measure=measure)


class _Control(Exception):
    pass


def _is_replay(attempt: int, ledger: SlotAttempts, spent: int) -> bool:
    """A take after the first that spent no retry, such as the play after a level probe (#5722)."""
    return attempt > 1 and ledger.by_household + ledger.by_speaker == spent


async def _grant(gate: PositionGate | None, index: int, attempt: int, entry: Any, signals: RunSignals,
                 admit: Callable[[], None] | None = None) -> None:
    while True:
        if signals.stop.is_set():
            raise CaptureStopped("capture stopped")
        if signals.complete.is_set() or signals.retake.is_set():
            raise _Control
        try:
            if gate:
                gate.gate(index, attempt, entry)
            if admit:
                admit()
            return
        except CaptureBeginDeferred:
            await asyncio.sleep(POSITION_HOLD_POLL_S)


def _failure_reason(exc: BaseException) -> str:
    classified = classify_program_failure(exc)
    code = classified[0] if classified else getattr(exc, "code", None) or getattr(exc, "reason", None)
    return code if isinstance(code, str) and code in REASON_REGISTRY else REASON_INTERNAL_ERROR


class _TakeJudge:
    """Grades each take before the bank writes its record (ADR-0383)."""

    def __init__(self, manifest: RunManifest, analyze: Analyze, assessor: Callable[..., TakeVerdict],
                 gain_ceiling_db: Mapping[str, float] | None) -> None:
        self._manifest, self._analyze, self._assessor, self._ceiling = manifest, analyze, assessor, gain_ceiling_db
        self._run_task = asyncio.current_task()
        self._drift: dict[str, TakeVerdict] = {}
        self.failures: dict[str, Exception] = {}

    def drift(self, item: Work, record: Mapping[str, Any]) -> TakeVerdict:
        take_id = str(record["take_id"])
        if take_id not in self._drift:
            observation = self._manifest.level_observation(record)
            if item.pose_level is not None:
                # A take at a pose that levels itself answers to its target, never its repeats (ADR-0361).
                observation["level_reference_db_spl"] = None
            self._drift[take_id] = level_drift_verdict(**observation)
        return self._drift[take_id]

    def _grade(self, item: Work, spec: MeasureSpec, record: Mapping[str, Any], drift: TakeVerdict) -> TakeVerdict:
        try:
            analysis = self._analyze(record)
            program = ExcitationProgram.from_dict(record["program"]) if record.get("program") else None
            assessed = self._assessor(
                analysis, phase=program.phase if program else spec.program_phase or "verify",
                spl=(record.get("capture_integrity") or {}).get("spl"), program=program,
                gain_ceiling_db=self._ceiling, level_verdict=drift, level_asked_dbfs=spec.level_dbfs,
                # A branch take is levelled by its branches' probes, never by its own reading (ADR-0403 §3).
                pose_level=None if spec.graph_scope == "candidate_branches" else item.pose_level)
            if program is not None and is_level_probe(program):
                log_event(logger, "active_speaker.level_probe", fields={
                    "pose": item.pose_index + 1, "driver": solo_target(spec) or None,
                    "distance_m": item.stop["pose"].get("distance_m"), "fault": assessed.fault,
                    "next_gain_db": assessed.next_gain_db,
                    **{key: value for key, value in assessed.evidence.items()
                       if key.startswith("level_")}})
            return assessed
        except Exception as exc:  # noqa: BLE001 - the take banks a stop; the loop raises an unexpected error after measure
            self.failures[str(record["take_id"])] = exc
            log_event(logger, "active_speaker.take_assessment_failed", level=logging.WARNING,
                      take_id=record["take_id"], error_type=type(exc).__name__)
            return TakeVerdict(False, fault=REASON_INTERNAL_ERROR, next="stop", evidence={"error_type": type(exc).__name__})

    async def __call__(self, item: Work, spec: MeasureSpec, record: Mapping[str, Any]) -> tuple[TakeVerdict, Mapping[str, Any]]:
        drift = self.drift(item, record)
        # Grading a take banked as its run is cancelled would hold the cancel, and one
        # after its capture's assessment raised would run host effects for a capture
        # the run abandons (ADR-0383).
        if ((self._run_task is not None and self._run_task.cancelling())
                or any(not isinstance(failure, _ASSESSMENT_FAILURES) for failure in self.failures.values())):
            unassessed = TakeVerdict(False, fault=REASON_INTERNAL_ERROR, next="stop", evidence={"assessed": False})
            return unassessed, drift.evidence
        return await asyncio.to_thread(self._grade, item, spec, record, drift), drift.evidence

    def answer(self, outcome: Any, record: Mapping[str, Any], record_id: str) -> TakeVerdict:
        """The verdict of a played take: its banked record's, or a stop when none was banked."""
        if record_id:
            if (failure := self.failures.pop(str(record["take_id"]), None)) is not None:
                if not isinstance(failure, _ASSESSMENT_FAILURES):
                    raise failure
                self._manifest.detail = exception_detail(failure)
            verdict = TakeVerdict(**record["verdict"])
        else:
            verdict = TakeVerdict(False, fault=outcome.incident if outcome.incident in REASON_REGISTRY
                                  else REASON_INTERNAL_ERROR,
                                  next="stop", evidence={"incident": outcome.incident, **outcome.evidence})
        if outcome.complete:
            return verdict
        incident = str(record.get("incident") or outcome.incident)
        return replace(verdict, ok=False,
                       fault=verdict.fault or (incident if incident in REASON_REGISTRY else REASON_INTERNAL_ERROR),
                       next="stop" if verdict.next == "accept" else verdict.next,
                       evidence={**verdict.evidence, "incident": incident})


def _take_progress(schedule: Mapping[str, Any], manifest: RunManifest, item: Work, spec: MeasureSpec, *, offset: int,
                   attempt: int, before: int, sweeps: int, retry: TakeVerdict | None) -> dict[str, Any]:
    """What the page shows of the take about to play; ``before`` counts its pose's sweeps ahead of it."""
    notices: dict[str, Any] = {}
    if retry:
        reason = retry.fault or ("operator" if retry.next == "fix_and_retake" and retry.charge == "operator" else None)
        notices = dict(retake_measurement=offset + 1, retake_sweep=before + 1, retake_pose=item.pose_index + 1,
                       retake_action=retry.next, retake_sweep_end=before + sweeps,
                       **({"retake_reason": reason} if reason else {}),
                       **({"level_raise_dbfs": retry.next_gain_db} if retry.next == "retake_louder" else {}))
    if item.pose_level is not None:
        notices["level_step"] = "levelled" if spec.level_dbfs is not None else "probe"
    return {**schedule, **notices, "pose": item.pose_index + 1,
            "level": manifest.level, "config": item.config, "configs": item.size, "attempt": attempt,
            "fault": retry.fault if retry else None, "next_action": retry.next if retry else None,
            "sweep": before + 1, "measurement": offset + 1,
            "level_mismatches": driver_level_mismatches(manifest.joined())}


async def _finish(manifest: RunManifest, gate: PositionGate | None, progress: Mapping[str, Any],
                  last: TakeVerdict | None) -> None:
    manifest.finalized = True
    document = manifest.to_dict()
    mismatches = driver_level_mismatches(manifest.joined())
    if gate:
        gate.abandon_hold()
        gate.publish({**progress, "status": manifest.status, "manifest": manifest.path,
                      "level": manifest.level, **take_counts(document), "not_measured": manifest.takes_skipped,
                      "level_mismatches": mismatches,
                      "fault": manifest.reason or (last.fault if last else None),
                      "next_action": "accept" if manifest.status == "complete" else "stop"})
    for finding in mismatches:
        log_event(logger, "active_speaker.driver_level_mismatch", level=logging.WARNING, fields={
            "role": finding["role"], **finding["pose"], "spread_db": finding["spread_db"],
            "unit_drive_db_spl": finding["unit_drive_db_spl"]})
    log_event(logger, "active_speaker.plan_run", status=manifest.status, reason=manifest.reason,
              takes=manifest.takes_measured, skipped=manifest.takes_skipped, mic_moves=manifest.mic_moves)
    await manifest.persist()


async def _run(
    work: Sequence[Work], *, manifest: RunManifest, analyze: Analyze,
    door: RunDoor, level: float | None, mover: str,
    gate: PositionGate | None, signals: RunSignals,
    clock: Callable[[], float], gain_ceiling_db: Mapping[str, float] | None,
    admit: Callable[[int, int, Any, SlotAttempts], None] | None = None,
    assessor: Callable[..., TakeVerdict] | None = None,
    measure: Callable[[TuningSession, MeasureSpec], Awaitable[Any]] | None = None,
) -> RunManifest:
    def attempt_record() -> tuple[Mapping[str, Any], str]:
        return manifest.pending or ({"take_id": manifest.allocate_take_id()}, "")

    judge = _TakeJudge(manifest, analyze, assessor or assess, gain_ceiling_db)
    admit = admit or (lambda _index, _attempt, _entry, ledger: ledger.admit())
    ledgers = {item.pose_index: SlotAttempts() for item in work}
    attempts = [0] * len(work)
    offset, grant_epoch = 0, 0
    retry: TakeVerdict | None = None
    retry_was_measured = False
    levels = TakeLevels(work, caps_dbfs=door.caps_dbfs, level_db=level, run=manifest.level["run"])
    moved: set[int] = set()
    verdict: TakeVerdict | None = None
    schedule: dict[str, Any] = schedule_facts(
        [(item.stop["pose"], levels.playing[index] if index == levels.probe_at else item.spec)
         for index, item in enumerate(work)], door.program_for_spec,
        mover=mover, program=manifest.preset or "") if door.program_for_spec else {"poses": len(ledgers)}
    sweep_offsets = list(accumulate(schedule.get("work_sweeps", [0] * len(work)), initial=0))
    progress: dict[str, Any] = {}
    stack, window = AsyncExitStack(), AsyncExitStack()
    session: TuningSession | None = None
    try:
        await manifest.persist()
        if door.ceiling_db_spl is None:
            raise LateralWalkRefused(WALK_COMMISSIONING_STOP_UNSET, "Preflight supplied no SPL ceiling")
        hold = door.isolation = await stack.enter_async_context(door.hold)
        await stack.enter_async_context(window)
        while offset < len(work):
            if signals.complete.is_set():
                manifest.reason = "complete_requested"
                break
            if signals.retake.is_set():
                signals.retake.clear()
                pose = work[offset].pose_index
                offset = levels.first(next(i for i, row in enumerate(work) if row.pose_index == pose))
                retry, retry_was_measured = TakeVerdict(True, next="fix_and_retake", charge="operator"), False
                manifest.discard_pose(pose)
                if not attempts[offset]:
                    # Before any take played, a redo only asks for the placement again.
                    retry = None
                    grant_epoch += 1
                    if gate:
                        gate.abandon_hold()
                elif work[offset].pose_level is not None:
                    # A pose that levels itself starts over with its retries, so its redo is free (ADR-0361).
                    ledgers[pose] = SlotAttempts()
            offset = levels.first(offset)
            if offset in levels.unlevelled:
                manifest.mark_not_measured(work[offset].stop["index"], REASON_LEVEL_UNSOLVED)
                retry = None
                offset += 1
                continue
            item = replace(work[offset], pose_level=levels.rule(offset))
            ledger = ledgers[item.pose_index]
            if retry is not None:
                if not ledger.can_admit(retry.charge):
                    if (retry_was_measured and retry.fault in CAPTURE_QUALITY_REFUSAL_CODES
                            and item.spec.program_phase != PHASE_CHECK and offset != levels.probe_at):
                        manifest.mark_not_measured(item.stop["index"], retry.fault)
                        levels.give_up(offset, retry)
                        retry = None
                        offset += 1
                        continue
                    manifest.reason = retry.fault or REASON_RETRIES_SPENT
                    break
                if retry.next == "fix_and_retake":
                    if levels.probe_at is not None and session is not None:
                        # The fader sits at the probe fader only while the probe plays (ADR-0403 §4).
                        await window.aclose()
                        session = None
                    grant_epoch += 1
                    if gate:
                        gate.abandon_hold()
                    levels.new_placement(item.pose_index)
                if retry.next in _LEVEL_RETAKES:
                    if retry.next_gain_db is None:
                        manifest.reason = retry.fault or "retry_gain_missing"
                        break
                    levels.retake(offset, retry.next_gain_db)
                if retry.charge == "replay":
                    # A level probe's next play is the take, not a retake (ADR-0365).
                    retry = None
            spec = levels.playing[offset]
            attempt = attempts[offset] + 1
            before = sweep_offsets[offset] - sweep_offsets[offset - item.config + 1]
            progress = _take_progress(schedule, manifest, item, spec, offset=offset, attempt=attempt, before=before,
                                      sweeps=sweep_offsets[offset + 1] - sweep_offsets[offset], retry=retry)
            placed = levels.placed(offset)
            entry = work[placed].entry
            if retry and retry.next == "fix_and_retake" and retry.fault and entry:
                entry = SimpleNamespace(screen={**entry.screen, "body": f"{REASON_REGISTRY[retry.fault].message} {PLACE_MICROPHONE}"})
            take_started: float | None = None
            spent = ledger.by_household + ledger.by_speaker
            try:
                if signals.stop.is_set():
                    raise CaptureStopped("capture stopped")
                # A take spends a retry only when it retries a pose that already admitted one (#5722).
                ledger.charge = retry.charge if retry is not None and ledger.admitted else "replay"
                if gate:
                    gate.publish(progress)
                await _grant(gate, placed + 1, placed + 1 + grant_epoch, entry, signals,
                             lambda: admit(placed + 1, attempt, entry, ledger))
                if gate and item.pose_index not in moved:
                    manifest.mic_moves += 1
                    moved.add(item.pose_index)
                if session is None:
                    assert levels.fader is not None
                    monitor, manifest.spl_monitor = spl_watch(
                        ceiling_db_spl=door.ceiling_db_spl, sensitivity=door.sensitivity, device=door.device)
                    opened = await window.enter_async_context(level_window(levels.fader, hold=hold, spl_monitor=monitor))
                    session = door.build_session(opened, manifest.allocate_take_id)
                take_started = clock()
                attempts[offset] = attempt
                manifest.begin(item.stop, attempt=attempt, pose_index=item.pose_index,
                               replay=_is_replay(attempt, ledger, spent))
                manifest.judge = partial(judge, item, spec)
                token = playback_observer.set(partial(publish_sweeps, progress, gate, before) if gate else None)
                try:
                    outcome = await measure(session, spec) if measure else await session.measure(spec)
                finally:
                    playback_observer.reset(token)
                    manifest.judge = None
                manifest.detail = outcome.detail
                record, record_id = attempt_record()
                drift = judge.drift(item, record)
                verdict = judge.answer(outcome, record, record_id)
                await manifest.append(record, record_id, verdict, complete=outcome.complete,
                                      level_observation=drift.evidence)
                ledger.note(verdict)
                if gate:
                    gate.publish({**progress, "fault": verdict.fault, "next_action": verdict.next})
                if verdict.next == "stop":
                    manifest.reason = verdict.fault or "take_stopped"
                    manifest.failed_roles = channel_map_failed_roles(verdict.evidence)
                    break
                if signals.complete.is_set():
                    if offset + 1 < len(work):
                        manifest.reason = "complete_requested"
                    break
                if verdict.next != "accept":
                    if offset == levels.probe_at and verdict.next in _LEVEL_RETAKES and verdict.next_gain_db is not None:
                        start = levels.found_fader(ExcitationProgram.from_dict(record["program"]), verdict.next_gain_db)
                        await window.aclose()
                        # Moved on only once the window is closed: a stop while it closes is a stop at the probe.
                        session, offset, retry = None, start, None
                        continue
                    retry, retry_was_measured = levels.answered(offset, record, verdict), outcome.complete
                    continue
                retry = None
                if offset == levels.probe_at:
                    # A probe is never kept (ADR-0365): the run found no fader, so nothing else plays.
                    manifest.reason = REASON_LEVEL_UNSOLVED
                    break
                levels.landed(offset)
                if signals.retake.is_set():
                    continue
                offset += 1
            except _Control:
                continue
            except (MeasurementDoorRefused, LateralWalkRefused):
                raise
            except BaseException as exc:  # noqa: BLE001 - every end names its take (ADR-0395); an unexpected error still propagates
                manifest.reason = (signals.stop_reason if isinstance(exc, CaptureStopped) or
                                   (isinstance(exc, asyncio.CancelledError) and signals.stop.is_set()) else
                                   str(exc.code) if isinstance(exc, _OWN_CODE) else
                                   "cancelled" if isinstance(exc, asyncio.CancelledError) else _failure_reason(exc))
                manifest.detail = exception_detail(exc)
                manifest.cancelled = isinstance(exc, asyncio.CancelledError)
                manifest.stopped_at = {"pose_index": item.pose_index, "index": item.stop["index"]}
                if attempts[offset] != attempt:
                    manifest.begin(item.stop, attempt=attempt, pose_index=item.pose_index,
                                   replay=_is_replay(attempt, ledger, spent))
                if not any((take["index"], take["attempt"]) == (item.stop["index"], attempt) for take in manifest.takes):
                    fault = manifest.reason if manifest.reason in REASON_REGISTRY else REASON_INTERNAL_ERROR
                    record, record_id = attempt_record()
                    await manifest.append(record, record_id, TakeVerdict(False, fault=fault, next="stop",
                                          evidence={"incident": manifest.reason}), complete=False,
                                          level_observation=judge.drift(item, record).evidence)
                if not isinstance(exc, (*_OWN_CODE, CaptureStopped, asyncio.CancelledError)):
                    raise
                break
            finally:
                judge.failures.clear()
                if take_started is not None:
                    while len(manifest.wall_s) <= item.pose_index:
                        manifest.wall_s.append(0.0)
                    manifest.wall_s[item.pose_index] += clock() - take_started
    except (MeasurementDoorRefused, LateralWalkRefused) as exc:
        if not manifest.reason:
            manifest.reason, manifest.detail = exc.reason, exc.detail
    except BaseException as exc:  # noqa: BLE001 - finalize failure evidence, then propagate unchanged
        manifest.reason = manifest.reason or _failure_reason(exc)
        manifest.detail = manifest.detail or exception_detail(exc)
        raise
    finally:
        try:
            await resilient_restore(stack.__aexit__(*sys.exc_info()))
        except MeasurementDoorRefused as exc:
            if not manifest.reason:
                manifest.reason, manifest.detail = exc.reason, exc.detail
        except BaseException as exc:  # noqa: BLE001 - preserve cleanup failures after finalizing
            # A window that cancelled the run names why, as its page does.
            code = _failure_reason(exc)
            manifest.reason = (code if isinstance(exc, MeasurementWindowError) and manifest.cancelled
                               and code != REASON_INTERNAL_ERROR else manifest.reason or code)
            manifest.detail = manifest.detail or exception_detail(exc)
            raise
        finally:
            await _finish(manifest, gate, progress, verdict)
    return manifest
