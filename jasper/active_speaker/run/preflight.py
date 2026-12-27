# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace
from typing import TYPE_CHECKING, Any, Mapping

from jasper.active_speaker.declaration.preset import DRIVER_ROLES_BY_WAY
from jasper.active_speaker.plan.movers import MOVER_ARM
from jasper.active_speaker.plan.programs import (
    BASE_CANDIDATE, BRANCH_PAIR_FRONT_REAR, PURPOSE_REAR, REGIME_BRANCHES, UnknownPresetError, candidate_identity,
    layouts_without_arm, mic_moves, run_purposes,
)
from jasper.active_speaker.plan.spec import branch_target_ids_for
from jasper.active_speaker.plan.vocabulary import CrossoverV2FlowError
from jasper.active_speaker.refusals import (
    REASON_MEASUREMENT_OUTPUT_MUTED, REASON_MEASUREMENT_PROGRAM_NOT_OFFERED, REASON_MEASUREMENT_SIDE_UNKNOWN,
    REASON_MEASURE_SPL_CALIBRATION_REQUIRED, REASON_REGISTRY, REASON_WALK_BRANCH_PAIR_UNDECLARED,
    REASON_WALK_COMMISSIONING_STOP_UNSET, REASON_WALK_LAYOUT_UNSUPPORTED_FOR_PER_DRIVER_PROGRAMS,
    REASON_WALK_MOVER_UNAVAILABLE, REASON_WALK_OVER_CAPTURE_CAPACITY, REASON_WALK_RIG_CLEAR_NOT_ATTESTED,
)
from jasper.active_speaker.run.runner import preview_schedule
from jasper.active_speaker.run.schedule import prepare_plan_captures
from jasper.active_speaker.run.stops import AngleCaptureRequest
from jasper.active_speaker.run.walk import MAX_CAPTURE_PLAN_ATTEMPTS
from jasper.active_speaker.tune.candidate import (
    MeasuredCrossoverCandidate, candidate_room_peqs, compile_candidate_config, prove_candidate_config,
)
from jasper.audio_measurement.geometry.rig import DECLARED_GEOMETRY_UNREADABLE
from jasper.audio_measurement.stimulus.program import RoleBand
from jasper.platform.json_fields import finite_float

if TYPE_CHECKING:
    from jasper.active_speaker.plan.speaker_inputs import V2ConductorContext
    from jasper.audio_measurement.mic.calibration import MicSensitivity

# Rechecked at participation; a dry run reserves none of these resources.
LIVE_ADMISSION = (
    "wired_capture.require_wired_mic",
    "session_volume.live_measurement_session",
    "door.level_window",
    "volume_claim.MeasurementVolumeClaim.prove",
)


@dataclass(frozen=True)
class PreflightIssue:
    code: str
    detail: str
    next_action: Mapping[str, Any]
    blocking: bool = True
    evidence: Mapping[str, Any] = field(default_factory=dict)

    @classmethod
    def from_code(cls, code: str, detail: str) -> PreflightIssue:
        spec = REASON_REGISTRY[code]
        return cls(code, detail, spec.own_action or {
            "id": "review_plan", "label": "Review measurement settings", "href": "/sound/speaker/crossover/",
        })


def mover_unavailable_issue(program: str) -> PreflightIssue:
    """A missing arm's refusal, naming the way on: this program's layouts that need no arm."""
    try:
        layouts = layouts_without_arm(program)
    except UnknownPresetError:
        layouts = ()
    copy = REASON_REGISTRY[REASON_WALK_MOVER_UNAVAILABLE].message
    detail = f"{copy} Or measure at a layout without the arm: {', '.join(layouts)}." if layouts else copy
    return replace(PreflightIssue.from_code(REASON_WALK_MOVER_UNAVAILABLE, detail),
                   evidence={"layouts_without_arm": list(layouts)})


@dataclass(frozen=True)
class PreflightFacts:
    candidates: Mapping[str, MeasuredCrossoverCandidate | PreflightIssue]
    mic_present: bool
    mic_sensitivity: MicSensitivity | None
    commissioning_stop_db_spl: float | None
    mover: str
    rig_clear_attested: bool | None = None
    mover_available: bool = True
    issues: tuple[PreflightIssue, ...] = ()
    #: The declared room's unreadable field, ``None`` when it reads (ADR-0388).
    geometry_unreadable: str | None = None
    declared_target_ids: tuple[str, ...] | None = None
    #: The drivers this plan's poses may play alone here, by side (``""`` for a pose that names none);
    #: read only for a plan naming a driver.
    near_field_drivers: Mapping[str, tuple[str, ...]] | None = None
    #: The speaker's sides (``mono``, or ``left`` and ``right``).
    sides: tuple[str, ...] = ()
    roles_bands: tuple[RoleBand, ...] = ()
    output_volume: Mapping[str, float | bool] = field(default_factory=dict)
    #: Each driver's program-path ``cap_dbfs`` and ``cap_source`` (ADR-0382).
    driver_caps: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    #: The context these facts were read from, which composes the run's programs to price it.
    context: V2ConductorContext | None = None


@dataclass(frozen=True)
class ScheduledCapture:
    index: int
    pose: tuple[Any, ...]
    candidate_id: str
    graph_scope: str | None
    regime: str


@dataclass(frozen=True)
class PreflightReport:
    plan: AngleCaptureRequest
    issues: tuple[PreflightIssue, ...]
    schedule: tuple[ScheduledCapture, ...]
    spl_ceiling_db_spl: float | None
    driver_caps: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    price: Mapping[str, int] = field(default_factory=dict)

    @property
    def blocking(self) -> bool:
        return any(issue.blocking for issue in self.issues)

    @property
    def blocking_issue(self) -> PreflightIssue:
        return next(issue for issue in self.issues if issue.blocking)

    def to_dict(self) -> dict[str, Any]:
        return {
            "issues": [asdict(issue) for issue in self.issues],
            "schedule": [asdict(capture) for capture in self.schedule],
            "price": dict(self.price),
            "spl_ceiling_db_spl": self.spl_ceiling_db_spl,
            "level": self.plan.level.to_dict(),
            "live_admission": list(LIVE_ADMISSION),
            "driver_caps": {target: dict(cap) for target, cap in self.driver_caps.items()},
        }


def preflight(plan: AngleCaptureRequest, facts: PreflightFacts) -> PreflightReport:
    """Whether ``plan`` may run here, its schedule and, read with a context, its price."""
    issues = list(facts.issues)

    def add(code: str, detail: str) -> None:
        issues.append(PreflightIssue.from_code(code, detail))

    def add_known(code: str, evidence: Mapping[str, Any]) -> None:
        issues.append(replace(PreflightIssue.from_code(code, REASON_REGISTRY[code].message), evidence=evidence))

    def refused(code: str, evidence: Mapping[str, Any]) -> PreflightReport:
        add_known(code, evidence)
        return PreflightReport(plan, tuple(issues), (), facts.commissioning_stop_db_spl, driver_caps=facts.driver_caps)

    # Remove when measurement owns an explicit household-authorized unmute.
    if facts.output_volume.get("muted") is True:
        add_known(REASON_MEASUREMENT_OUTPUT_MUTED, facts.output_volume)

    # A round banks under its program id (ADR-0277).
    try:
        run_purposes(plan.program)
    except UnknownPresetError as exc:
        add(REASON_MEASUREMENT_PROGRAM_NOT_OFFERED, str(exc))
    valid_shape = True
    try:
        replace(plan, mover=facts.mover)
    except CrossoverV2FlowError as exc:
        add(getattr(exc, "reason", "program_plan_shape_invalid"), str(exc))
        valid_shape = False
    if facts.mover == MOVER_ARM:
        if facts.rig_clear_attested is False:
            add(REASON_WALK_RIG_CLEAR_NOT_ATTESTED, REASON_REGISTRY[REASON_WALK_RIG_CLEAR_NOT_ATTESTED].message)
        if not facts.mover_available:
            issues.append(mover_unavailable_issue(plan.program))
    captures = len(plan.stops) if valid_shape else 0
    if captures > MAX_CAPTURE_PLAN_ATTEMPTS:
        add(REASON_WALK_OVER_CAPTURE_CAPACITY, f"captures={captures}; limit={MAX_CAPTURE_PLAN_ATTEMPTS}")
        valid_shape = False

    # Remove once three-way CHECK graphs and MEASURE are supported (#5396).
    if (valid_shape and {role.role for role in facts.roles_bands} == set(DRIVER_ROLES_BY_WAY[3])
            and any(not stop.plays_summed for stop in plan.stops)):
        return refused(REASON_WALK_LAYOUT_UNSUPPORTED_FOR_PER_DRIVER_PROGRAMS, {"driver_roles": DRIVER_ROLES_BY_WAY[3]})

    # Remove when plans can only name declared capture targets.
    if valid_shape and facts.declared_target_ids is not None:
        pairs = {branch_target_ids_for(capture.branch_pair, facts.roles_bands)
                 for capture in plan.stops if capture.regime == REGIME_BRANCHES and not capture.pose.driver}
        if any(capture.purpose == PURPOSE_REAR for capture in plan.stops):
            pairs.add(branch_target_ids_for(BRANCH_PAIR_FRONT_REAR, facts.roles_bands))
        missing = tuple(sorted({target for pair in pairs for target in pair} - set(facts.declared_target_ids)))
        invalid_pairs = tuple(sorted(pair for pair in pairs if len(pair) != 2 or len(set(pair)) != 2 or not all(pair)))
        if missing or invalid_pairs:
            return refused(REASON_WALK_BRANCH_PAIR_UNDECLARED, {
                "missing_target_ids": missing, "declared_target_ids": facts.declared_target_ids,
                "invalid_branch_target_ids": invalid_pairs})

    # A pose names a side of a speaker with two sides; a stereo pair plays a driver alone only on the
    # side its pose names (ADR-0482).
    unknown_sides = tuple(sorted({stop.pose.side for stop in plan.stops if stop.pose.side}
                                 - set(facts.sides if len(facts.sides) > 1 else ())))
    if valid_shape and facts.sides and unknown_sides:
        return refused(REASON_MEASUREMENT_SIDE_UNKNOWN, {"unknown_sides": unknown_sides, "sides": facts.sides})
    offered = facts.near_field_drivers or {}
    unoffered = tuple(sorted({stop.pose.driver for stop in plan.stops
                              if stop.pose.driver and stop.pose.driver not in offered.get(stop.pose.side, ())}))
    if valid_shape and facts.near_field_drivers is not None and unoffered:
        offering = tuple(side for side in facts.sides if {*unoffered} <= {*offered.get(side, ())})
        return refused(REASON_MEASUREMENT_SIDE_UNKNOWN if offering else REASON_MEASUREMENT_PROGRAM_NOT_OFFERED, {
            "unoffered_drivers": unoffered, "near_field_drivers": dict(offered), "sides": offering or facts.sides})

    scopes: dict[str, str] = {}
    for name in dict.fromkeys(candidate_identity(stop.candidate_id) for stop in plan.stops):
        candidate = facts.candidates.get(name)
        if name == BASE_CANDIDATE and candidate is None:
            continue
        if isinstance(candidate, PreflightIssue):
            issues.append(candidate)
            continue
        if candidate is None:
            add("not_found", name)
            continue
        try:
            graph = compile_candidate_config(candidate, playback_device="null", room_peqs=candidate_room_peqs(candidate))
            prove_candidate_config(candidate, graph)
            scopes[name] = "candidate"
        except ValueError as exc:
            add("measurement_candidate_invalid", f"{name}: {exc}")

    if not facts.mic_present:
        add_known("wired_mic_missing", {})
    # An absent microphone is the one blocker it causes: its sensitivity is read off the device plugged in.
    if facts.mic_present and facts.mic_sensitivity is None:
        add_known(REASON_MEASURE_SPL_CALIBRATION_REQUIRED, {})
    # Every take gates to the declared room and banks its band from it, so an unreadable one refuses the run (ADR-0388).
    if unreadable := facts.geometry_unreadable:
        add_known(DECLARED_GEOMETRY_UNREADABLE, {"field": unreadable})
    stop = finite_float(facts.commissioning_stop_db_spl)
    ceiling = None
    if stop is None or stop <= 0:
        if not facts.issues:
            add(REASON_WALK_COMMISSIONING_STOP_UNSET, "The commissioning stop cannot be resolved")
    else:
        ceiling = stop

    schedule = tuple(
        ScheduledCapture(index, stop.pose.place,
                         candidate_identity(stop.candidate_id),
                         ("candidate_branches" if stop.regime == REGIME_BRANCHES and not stop.pose.driver else
                          scopes.get(stop.candidate_id) if stop.candidate_id else
                          "candidate" if stop.plays_summed else "drivers"), stop.regime)
        for index, stop in enumerate(plan.stops, 1)
    ) if valid_shape else ()
    preparable = valid_shape and all(stop.regime != REGIME_BRANCHES or stop.pose.driver or facts.roles_bands
                                     for stop in plan.stops)
    prepared = prepare_plan_captures(plan, roles_bands=facts.roles_bands) if preparable else ()
    return PreflightReport(plan, tuple(issues), schedule, ceiling, facts.driver_caps, {
        "captures": len(prepared), "seconds": round(preview_schedule(plan, prepared, facts.context)["estimated_seconds"]),
        "mic_moves": mic_moves(capture.stop.pose for capture in prepared)} if facts.context is not None and prepared else {})
