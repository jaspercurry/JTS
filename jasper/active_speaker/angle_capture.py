# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Capture a stated set of ANGLES, in a stated stimulus regime, by a stated mover: ``{per-driver | summed | branches}
x {angles} x {arm | human-guided}``. It returns poses and refusals; the session host gives each take its phase.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, fields, replace
from types import MappingProxyType
from typing import Any, Mapping, Sequence

from jasper.platform.json_fields import finite_float
from jasper.audio_measurement.excitation import SWEEPS_PER_TAKE
from jasper.audio_measurement.program import RoleBand

from .crossover_v2.refusal_copy import REASON_MEASUREMENT_CANDIDATE_REQUIRED, REASON_WALK_MOVER_MISMATCH
from .movers import MOVER_ARM, MOVER_HUMAN, MOVER_CONFIRMED, MOVERS
from .fader_hold import EMERGENCY_MEASUREMENT_VOLUME_DB
from .crossover_v2.contracts import (
    MEASURE_KIND_CANDIDATE,
    MEASURE_KIND_VERIFY,
)
from .crossover_v2.measure_spec import MeasureSpec, branch_target_ids_for
from .measurement_programs import (
    BASE_CANDIDATE, POSE_KIND_BEARING,
    BRANCH_PAIR_DRIVERS,
    candidate_identity,
    cleared_layers,
    Pose,
    PoseLevel,
    Preset,
    plan_poses,
    pose_level,
    REGIME_PER_DRIVER,
    REGIME_SUMMED,
    REGIME_BRANCHES,
    REGIMES,
    SPOT_LEVEL,
    UnknownPresetError,
    preset,
    run_level,
    validated_branch_pair,
    validated_capture_purpose,
    validated_purposes,
    validated_angle,
    validated_stimulus,
)
from .crossover_v2.spatial import (
    POSITION_AXIS_HORIZONTAL,
    POSITION_AXIS_VERTICAL,
)
from jasper.active_speaker.crossover_v2.spatial import (
    MARK_DISTANCE_M,
    POSITION_ROLE_OFFAX,
    POSITION_ROLE_ONAX,
)
from jasper.active_speaker.crossover_v2.capture_plan import (
    POSITION_DEG_KEY,
    POSITION_ROLE_KEY,
    WIDE_OFFSET_MIN_CM,
    AUTO_ADVANCE_COUNTDOWN,
    AUTO_ADVANCE_COUNTDOWN_S,
    AUTO_ADVANCE_TAP,
    CloudPositionPrompt,
    position_angle_deg,
    remote_position_prompt,
)
from jasper.active_speaker.crossover_v2.contracts import CrossoverV2FlowError

__all__ = [
    "REGIME_PER_DRIVER",
    "REGIME_SUMMED",
    "REGIME_BRANCHES",
    "REGIMES",
    "MOVER_ARM",
    "MOVER_HUMAN",
    "MOVER_CONFIRMED",
    "MOVERS",
    "MAX_ANGLE_DEG",
    "MAX_ELEVATION_DEG",
    "ARM_ENVELOPE_DEG",
    "MOVER_MAX_ANGLE_DEG",
    "MOVER_MAX_ELEVATION_DEG",
    "LevelPolicy",
    "BASE_CANDIDATE",
    "candidate_identity",
    "AngleStop",
    "AngleCaptureRequest",
    "ResolvedStop",
    "TEMPLATE_SWEEP_SCOPE",
    "pose_at_angle",
    "stop_specs",
    "request_for_preset",
    "resolve_request",
    "WALK_OVER_MOVER_ENVELOPE",
    "WALK_LEVEL_POLICY_INVALID",
    "WALK_SPL_CALIBRATION_REQUIRED",
    "WALK_COMMISSIONING_STOP_UNSET",
    "WALK_STIMULUS_NOT_ACCEPTED",
    "WALK_OVER_CAPTURE_CAPACITY",
    "WALK_REFUSAL_REASONS",
    "LateralWalkRefused",
]


LEVEL_SOURCES = ("program_default", "operator")


#: How far off the design axis a stop may be asked for, degrees. A bearing's offset is a tangent: 80 deg puts the
#: microphone 5.7 m off a 1 m mark, past any room this measures in. :data:`MOVER_MAX_ANGLE_DEG` holds a mover's
#: narrower bound.
MAX_ANGLE_DEG = 80

#: How far the lab positioner travels, degrees: the adapter (``jasper/turntable/jts_turntable.py``) refuses a
#: ``position`` outside it. The adapter runs under system Python; ``tests/test_arm_walk.py`` pins this bound to it.
ARM_ENVELOPE_DEG = 45

#: How far ABOVE or BELOW mark height a person may be asked to hold the microphone, degrees: a +/-20 deg vertical walk
#: with margin.
MAX_ELEVATION_DEG = 30

#: The per-mover bound, checked when the walk is STATED: a target the mover cannot reach would stall a session for the
#: whole ``REMOTE_POSITION_HOLD_BUDGET_S`` (600 s) per stop.
MOVER_MAX_ANGLE_DEG: Mapping[str, int] = MappingProxyType({
    MOVER_ARM: ARM_ENVELOPE_DEG,
    MOVER_HUMAN: MAX_ANGLE_DEG,
    MOVER_CONFIRMED: MAX_ANGLE_DEG,
})

#: The same for elevation. The arm rotates about the vertical axis and cannot tilt.
MOVER_MAX_ELEVATION_DEG: Mapping[str, int] = MappingProxyType({
    MOVER_ARM: 0,
    MOVER_HUMAN: MAX_ELEVATION_DEG,
    MOVER_CONFIRMED: MAX_ELEVATION_DEG,
})


def _validated_angle(angle_deg: object) -> int:
    try:
        degrees = validated_angle(angle_deg)
    except ValueError as exc:
        raise CrossoverV2FlowError(str(exc)) from None
    if abs(degrees) > MAX_ANGLE_DEG:
        raise CrossoverV2FlowError(
            f"an angle must be within +/-{MAX_ANGLE_DEG} deg of the design "
            f"axis, got {degrees:+d} deg"
        )
    return degrees


@dataclass(frozen=True)
class AngleStop:
    """One stop: a pose, and what is played there.

    The pose's angles are signed WHOLE degrees (negative LEFT of the design axis and BELOW mark height): a tenth of a
    degree claims precision the ~1 m mark placement does not have. ``candidate_id`` is the banked candidate's
    fingerprint, ``""`` for the program's baseline layer. ``branch_pair`` is which two targets a ``branches`` stop
    excites. A pose that names its driver plays that one target alone (ADR-0366). A stop is one take: a pose's repeats
    are duplicate stops.
    """

    pose: Pose
    regime: str
    candidate_id: str = BASE_CANDIDATE
    purpose: str | None = None
    #: Every purpose its takes serve, :attr:`purpose` first (ADR-0383).
    purposes: tuple[str, ...] = ()
    stimulus: Mapping[str, Any] | None = None
    branch_pair: str = BRANCH_PAIR_DRIVERS
    sweeps_per_take: int = SWEEPS_PER_TAKE

    def __post_init__(self) -> None:
        object.__setattr__(self, "candidate_id", candidate_identity(self.candidate_id, for_spec=True))
        _validated_angle(self.pose.azimuth_deg)
        _validated_angle(self.pose.elevation_deg)
        try:
            purpose = validated_capture_purpose(self.purpose, self.regime)
            purposes = validated_purposes(self.purposes or (purpose,), self.regime, (self.pose,))
            if purposes[0] != purpose:
                raise ValueError(f"a stop's purposes start with its purpose {purpose!r}, got {list(purposes)}")
            object.__setattr__(self, "purposes", purposes)
            validated_branch_pair(self.branch_pair, self.regime)
            if self.pose.driver and self.candidate_id:
                raise ValueError("a driver's pose plays the neutral drivers graph; it measures no candidate")
            if self.pose.repeats != 1:
                raise ValueError("a stop is one take of its pose; its repeats are duplicate stops")
        except ValueError as exc:
            raise CrossoverV2FlowError(str(exc)) from None
        if self.stimulus is not None:
            try:
                if not self.pose.driver:
                    raise ValueError("a stop plays a stimulus only on the driver its pose names")
                validated_stimulus(self.stimulus)
            except ValueError as exc:
                raise LateralWalkRefused(WALK_STIMULUS_NOT_ACCEPTED, str(exc)) from None

    @property
    def plays_summed(self) -> bool:
        """Whether this stop plays a summed graph; a stop that names its driver plays that driver alone."""
        return self.regime in (REGIME_SUMMED, REGIME_BRANCHES) and not self.pose.driver

    @property
    def level(self) -> PoseLevel | None:
        """The level rule of this stop's takes, ``None`` for a take that levels nothing. A driver's pose always levels
        itself (ADR-0365), and so does a branch take, whose branches each play alone. Another driverless stop does
        only with the summed sweep, whose probe summed admission reads (ADR-0403).
        """
        if self.regime == REGIME_BRANCHES and not self.pose.driver:
            return SPOT_LEVEL
        if self.pose.driver or self.regime == REGIME_SUMMED:
            return pose_level(self.pose)
        return None


def played_layers(stop: AngleStop) -> tuple[str, ...]:
    """The candidate layers a stop's summed take plays cleared (ADR-0370)."""
    return cleared_layers(stop.purpose, base=not stop.candidate_id, regime=stop.regime)


def take_level(stop: AngleStop, *, scope: str) -> PoseLevel | None:
    """The level rule of a take of ``stop`` on graph ``scope``: its stop's own, else, for a summed take on a candidate
    graph, its pose's run level, since a probe reads only the graph it plays (ADR-0408, ADR-0423).
    """
    if stop.level is None and scope == TEMPLATE_SWEEP_SCOPE:
        return run_level(stop.pose.kind)
    return stop.level


def level_sets(stops: Sequence[AngleStop], scopes: Sequence[str]) -> tuple[int | None, ...]:
    """For each take in run order, the index of the take whose level it shares, or ``None`` when it plays at its run's
    fader (ADR-0366 §2).

    A driver's takes share a level within their placement (ADR-0361), and so does a branch take of one pair, since
    each placement probes what it plays (ADR-0407). A summed take shares one with the next takes at its pose's kind
    and distance, set by set (ADR-0403, ADR-0408, ADR-0423). A summed set is one candidate graph (its candidate and
    ``played_layers``), levelled by that graph's own first take; a branch set's probes play the drivers graph, so its
    candidates share them (ADR-0406).
    """

    def key(stop: AngleStop) -> tuple[object, ...]:
        if stop.pose.driver:
            return stop.pose.place
        if stop.regime == REGIME_BRANCHES:
            return (stop.regime, stop.branch_pair, stop.pose.place)
        return (stop.regime, stop.branch_pair, stop.pose.kind, stop.pose.distance_m)

    starts: list[int | None] = []
    firsts: dict[tuple[object, ...], int] = {}
    for index, (stop, scope) in enumerate(zip(stops, scopes, strict=True)):
        if take_level(stop, scope=scope) is None:
            starts.append(None)
            continue
        if not (index > 0 and starts[-1] is not None and key(stops[index - 1]) == key(stop)):
            firsts = {}
        summed = stop.regime == REGIME_SUMMED and not stop.pose.driver
        graph = (stop.candidate_id, played_layers(stop)) if summed else ()
        starts.append(firsts.setdefault(graph, index))
    return tuple(starts)


def _stated(record: Any, always: tuple[str, ...]) -> dict[str, Any]:
    """A record's fields that ``always`` names or that differ from their defaults, tuples as lists."""
    return {f.name: list(value) if isinstance(value, tuple) else value
            for f in fields(record) for value in (getattr(record, f.name),)
            if f.name in always or value != f.default}


TEMPLATE_SWEEP_SCOPE = "candidate"


@dataclass(frozen=True)
class LevelPolicy:
    """The fader every take of a run holds: the one its probe finds, capped at a stated ``level_db``, dB; a run with
    no probe holds the stated level (ADR-0403 §4).
    """

    level_db: float | None = None

    def __post_init__(self) -> None:
        if self.level_db is not None and (finite_float(self.level_db) is None
                or not EMERGENCY_MEASUREMENT_VOLUME_DB < self.level_db <= 0):
            raise LateralWalkRefused(WALK_LEVEL_POLICY_INVALID, "level_db is outside the measurement fader range")

    def to_dict(self) -> dict[str, Any]:
        return {"level_db": self.level_db}


@dataclass(frozen=True)
class AngleCaptureRequest:
    """One ordered walk, with adjacent candidates at each pose.

    ``program`` (the preset id) and ``layout`` (its named layout, or ``custom``) are provenance, except that the
    preset's ``timing_take`` decides the timing take; geometry and purpose come from the stops.
    """

    stops: tuple[AngleStop, ...]
    mover: str = MOVER_HUMAN
    program: str = ""
    layout: str = ""
    candidates: tuple[str, ...] = ()
    level: LevelPolicy = LevelPolicy()
    level_source: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "stops", tuple(self.stops))
        if not self.stops:
            raise CrossoverV2FlowError("an angle capture request needs at least one stop")
        if self.mover not in MOVERS:
            raise CrossoverV2FlowError(
                f"mover must be one of {MOVERS}, got {self.mover!r}"
            )
        self._refuse_beyond_reach(
            POSITION_AXIS_HORIZONTAL,
            MOVER_MAX_ANGLE_DEG[self.mover],
            tuple(stop.pose.azimuth_deg for stop in self.stops),
        )
        self._refuse_beyond_reach(
            POSITION_AXIS_VERTICAL,
            MOVER_MAX_ELEVATION_DEG[self.mover],
            tuple(stop.pose.elevation_deg for stop in self.stops),
        )
        unreachable = sorted({stop.pose.kind for stop in self.stops if stop.pose.kind != POSE_KIND_BEARING})
        if unreachable and self.externally_positioned:
            raise LateralWalkRefused(
                WALK_OVER_MOVER_ENVELOPE,
                f"mover={self.mover!r} turns bearings at the mark, so it cannot "
                f"reach a {', '.join(unreachable)} pose",
            )
        self._validate_policy()

    @property
    def takes_timing(self) -> bool:
        """Whether the run takes its preset's timing take: the base's front drivers summed at the mark (ADR-0319), so
        only with a base stop that plays every driver (ADR-0366).
        """
        try:
            timing = preset(self.program).timing_take
        except UnknownPresetError:
            return False
        return timing and any(
            candidate_identity(stop.candidate_id) == BASE_CANDIDATE and not stop.pose.driver for stop in self.stops)

    def _validate_policy(self) -> None:
        if not isinstance(self.level, LevelPolicy):
            raise LateralWalkRefused(WALK_LEVEL_POLICY_INVALID, "level must be a LevelPolicy")
        if not self.level_source:
            object.__setattr__(self, "level_source", "operator" if self.level.level_db is not None
                               else "program_default")
        if self.level_source not in LEVEL_SOURCES:
            raise LateralWalkRefused(WALK_LEVEL_POLICY_INVALID, f"level_source must be one of {LEVEL_SOURCES}")

    def to_dict(self) -> dict[str, Any]:
        return {
            **asdict(self),
            "level": self.level.to_dict(),
            "stops": [
                {**_stated(stop, ("regime", "purpose")), "candidate_id": candidate_identity(stop.candidate_id),
                 "pose": _stated(stop.pose, ("azimuth_deg", "elevation_deg"))}
                for stop in self.stops
            ],
            "candidates": list(self.candidates),
        }

    def _refuse_beyond_reach(
        self, axis: str, bound: int, asked: tuple[int, ...]
    ) -> None:
        outside = tuple(deg for deg in asked if abs(deg) > bound)
        if outside:
            raise LateralWalkRefused(
                WALK_OVER_MOVER_ENVELOPE,
                f"mover={self.mover!r} travels +/-{bound} deg on the {axis} "
                "axis, so it cannot reach "
                + ", ".join(f"{deg:+d}" for deg in outside)
                + " deg",
            )

    @property
    def externally_positioned(self) -> bool:
        """Whether an external driver moves the microphone between stops. Whether a session HOLDS each begin is a
        separate fact.
        """
        return self.mover == MOVER_ARM


def pose_at_angle(pose: Pose) -> CloudPositionPrompt:
    """The prompt for a pose at its stated bearing, the exact inverse of :func:`position_angle_deg` for every whole
    degree this accepts.

    The bearing is carried as the cm move ``offset_cm``, and the elevation as ``vertical_offset_cm``. ``role`` follows
    from the SIDEWAYS offset alone. The words state the ANGLE for every mover: "keep it 1 m from the speaker and
    pointed at it" is what a taut string does by construction and what an arm does by its radius.
    """
    degrees = _validated_angle(pose.azimuth_deg)
    elevation = _validated_angle(pose.elevation_deg)
    distance = MARK_DISTANCE_M if pose.distance_m is None else pose.distance_m
    offset_cm = _offset_cm_at(degrees, distance)
    role = POSITION_ROLE_OFFAX if offset_cm >= WIDE_OFFSET_MIN_CM else POSITION_ROLE_ONAX
    worded = remote_position_prompt(CloudPositionPrompt(
        # Placeholder: the copy is derived from the geometry.
        headline="",
        detail="",
        offset_cm=offset_cm,
        role=role,
        lateral_sign=_sign_of(degrees),
        vertical_sign=_sign_of(elevation),
        vertical_offset_cm=_offset_cm_at(elevation, distance),
        pose=pose,
    ))
    return replace(worded, headline=pose.headline or worded.headline, detail=pose.detail or worded.detail)


def _sign_of(degrees: int) -> int:
    return 0 if degrees == 0 else (1 if degrees > 0 else -1)


def _offset_cm_at(degrees: int, distance_m: float = MARK_DISTANCE_M) -> float:
    """The displacement one bearing names in the mark's own plane, cm."""
    return 100.0 * distance_m * math.tan(math.radians(abs(degrees)))


def stop_specs(
    request: AngleCaptureRequest,
    *,
    prompts: Sequence[CloudPositionPrompt],
    baseline_id: str,
    roles_bands: Sequence[RoleBand] = (),
) -> tuple[MeasureSpec | None, ...]:
    """The spec of each summed stop, on the banked base or its named candidate; ``None`` for a per-driver take."""
    placed: list[MeasureSpec | None] = []
    for stop, prompt in zip(request.stops, prompts):
        if not stop.plays_summed:
            placed.append(None)
            continue
        placed.append(MeasureSpec(
            kind=MEASURE_KIND_CANDIDATE if stop.candidate_id else MEASURE_KIND_VERIFY,
            position_deg=stop.pose.azimuth_deg,
            vertical_deg=stop.pose.elevation_deg,
            prompt=prompt.text,
            candidate_id=stop.candidate_id or baseline_id,
            graph_scope="candidate_branches" if stop.regime == REGIME_BRANCHES else "candidate",
            branch_target_ids=(branch_target_ids_for(stop.branch_pair, roles_bands)
                               if stop.regime == REGIME_BRANCHES else ()),
            stimulus=stop.stimulus,
            cleared_layers=played_layers(stop),
            side=stop.pose.side,
        ))
    return tuple(placed)


def request_for_preset(
    preset: Preset,
    *,
    candidates: tuple[str, ...] = (),
    mover: str = MOVER_HUMAN,
    level: LevelPolicy = LevelPolicy(),
    level_source: str = "",
    targets: Sequence[str] = (),
    driver: str = "",
    side: str = "",
) -> AngleCaptureRequest:
    """One request from a preset: each pose's repeats, and at each repeat its candidates, as adjacent stops.

    ``targets`` are the outputs this speaker declares for a pose to play alone; ``driver`` narrows the run to one of
    them and ``side`` to one side.
    """
    if preset.mover is not None and preset.mover != mover:
        raise LateralWalkRefused(REASON_WALK_MOVER_MISMATCH, f"{preset.preset} requires mover={preset.mover}")
    # A pair whose takes clear a layer reads the drivers raw, so the applied base may be its one candidate (ADR-0386).
    saved = bool(candidates) and candidate_identity(candidates[0]) != BASE_CANDIDATE
    if preset.regime == REGIME_BRANCHES and (len(candidates) > 1 or not saved and not cleared_layers(
            preset.purpose, base=True, regime=REGIME_BRANCHES)):
        raise LateralWalkRefused(REASON_MEASUREMENT_CANDIDATE_REQUIRED,
                                 f"{preset.preset} plays one candidate: name one saved fingerprint")
    return AngleCaptureRequest(
        stops=tuple(
            AngleStop(
                replace(pose, repeats=1, sweeps_per_take=None),
                REGIME_SUMMED if candidates and preset.regime == REGIME_PER_DRIVER else preset.regime,
                candidate_id=candidate, purpose=preset.purpose, purposes=preset.purposes,
                stimulus=preset.stimulus, branch_pair=preset.branch_pair,
                sweeps_per_take=pose.sweeps_per_take or preset.sweeps_per_take,
            )
            for pose in plan_poses(preset, targets, driver, side)
            for _ in range(pose.repeats)
            for candidate in (candidates or (BASE_CANDIDATE,))
        ),
        mover=mover,
        candidates=candidates,
        level=level, level_source=level_source,
        program=preset.preset,
        layout=preset.layout,
    )


@dataclass(frozen=True)
class ResolvedStop:
    """One stop, resolved into what the runner consumes. ``index`` is the 1-based capture index."""

    index: int
    regime: str
    prompt: CloudPositionPrompt
    screen: Mapping[str, str]
    candidate_id: str = ""

    def __post_init__(self) -> None:
        # Read-only, and still equal to a plain dict.
        object.__setattr__(self, "screen", MappingProxyType(dict(self.screen)))


def _screen_policy(request: AngleCaptureRequest, prompt: CloudPositionPrompt) -> dict[str, str]:
    """One stop's advance policy and, for an arm, its target position; :func:`position_angle_deg` refuses a vertical
    row. A hand-guided stop declares no target.
    """
    if not request.externally_positioned:
        return {"auto_advance": AUTO_ADVANCE_TAP}
    return {
        "auto_advance": AUTO_ADVANCE_COUNTDOWN,
        "countdown_s": str(AUTO_ADVANCE_COUNTDOWN_S),
        POSITION_DEG_KEY: str(position_angle_deg(prompt)),
        POSITION_ROLE_KEY: prompt.role,
    }


def resolve_request(request: AngleCaptureRequest) -> tuple[ResolvedStop, ...]:
    resolved: list[ResolvedStop] = []
    for offset, stop in enumerate(request.stops):
        prompt = pose_at_angle(stop.pose)
        resolved.append(
            ResolvedStop(
                index=offset + 1,
                regime=stop.regime,
                prompt=prompt,
                screen=_screen_policy(request, prompt),
                candidate_id=stop.candidate_id,
            )
        )
    return tuple(resolved)


#: A stop is outside the stated mover's own reach on one AXIS.
WALK_OVER_MOVER_ENVELOPE = "walk_over_mover_envelope"

WALK_LEVEL_POLICY_INVALID = "walk_level_policy_invalid"

#: The walk states an SPL ceiling and no microphone sensitivity resolves, so nothing could turn a recording into dB
#: SPL to watch it.
WALK_SPL_CALIBRATION_REQUIRED = "measure_spl_calibration_required"

#: The walk states an SPL ceiling and the box's own commissioning preset declares no finite stop to bound it.
WALK_COMMISSIONING_STOP_UNSET = "walk_commissioning_stop_unset"

#: A stop's stimulus is one its pose and regime cannot play.
WALK_STIMULUS_NOT_ACCEPTED = "walk_stimulus_not_accepted"

#: The composed session would need more capture blob indexes than exist.
WALK_OVER_CAPTURE_CAPACITY = "walk_over_capture_capacity"

WALK_REFUSAL_REASONS = frozenset({
    REASON_WALK_MOVER_MISMATCH,
    REASON_MEASUREMENT_CANDIDATE_REQUIRED,
    WALK_OVER_MOVER_ENVELOPE,
    WALK_LEVEL_POLICY_INVALID,
    WALK_SPL_CALIBRATION_REQUIRED,
    WALK_COMMISSIONING_STOP_UNSET,
    WALK_STIMULUS_NOT_ACCEPTED,
    WALK_OVER_CAPTURE_CAPACITY,
})


class LateralWalkRefused(CrossoverV2FlowError):
    """A walk may not run, as STATED or in THIS session. ``reason`` is from :data:`WALK_REFUSAL_REASONS`; ``detail``
    is the sentence a person reads.
    """

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(f"{reason}: {detail}")
        self.reason = reason
        self.detail = detail

