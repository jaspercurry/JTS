# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""What one ``measure`` asks for (ADR-0228)."""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from typing import Any, Mapping, Sequence

from jasper.audio_measurement.stimulus.excitation import SWEEPS_PER_TAKE
from jasper.platform.json_fields import finite_float
from jasper.audio_measurement.geometry.design_axis import DESIGN_AXIS_DEG
from jasper.output.speaker_layout import measurement_target_id

from .programs import (
    BRANCH_PAIR_FRONT_REAR, CANDIDATE_LAYERS, MARK_DISTANCE_M, POSE_KIND_BEARING, Pose,
    validated_stimulus,
)
from ..declaration.sweep_bounds import MAX_DRIVER_TEST_FREQUENCY_HZ, MIN_DRIVER_TEST_FREQUENCY_HZ
from .vocabulary import (
    DRIVER_ROLE_WOOFER,
    MEASURE_KIND_CANDIDATE,
    MEASURE_KINDS,
    POSITION_AXES,
    POSITION_AXIS_HORIZONTAL,
    POSITION_AXIS_VERTICAL,
)
from .phases import CAPTURE_PHASES

__all__ = [
    "MeasureSpec",
    "CANDIDATE_SCOPES",
    "GRAPH_SCOPES",
    "GRAPH_SCOPE_DRIVERS",
    "branch_channels_for",
    "branch_probes",
    "branch_target_ids_for",
]

GRAPH_SCOPE_DRIVERS = "drivers"
CANDIDATE_SCOPES = frozenset({"candidate", "candidate_branches", "timing"})
GRAPH_SCOPES = (GRAPH_SCOPE_DRIVERS, *sorted(CANDIDATE_SCOPES))

# The named question each prompted position answers, persisted with the
# position.
#
#   ONAX  — inside the design-axis window (lateral offset < WIDE_OFFSET_MIN_CM)
#   OFFAX — out at the coverage edge (lateral offset >= WIDE_OFFSET_MIN_CM)
#   XOVR  — vertical offset: the axis the woofer/tweeter crossover lobes on;
#           ``angle_capture.pose_at_angle`` never assigns it
#
# An absent role is unsampled, never null evidence.
POSITION_ROLE_ONAX = "onax"
POSITION_ROLE_OFFAX = "offax"
POSITION_ROLE_XOVR = "xovr"
POSITION_ROLES = (POSITION_ROLE_ONAX, POSITION_ROLE_OFFAX, POSITION_ROLE_XOVR)


@dataclass(frozen=True)
class PositionGeometry:
    """WHERE a prompted capture was taken.

    ``degrees`` is the signed whole-degree HORIZONTAL bearing from the speaker,
    negative LEFT of the design axis as seen from the microphone looking at the
    speaker; ``vertical_deg`` is the signed whole-degree ELEVATION above mark
    height, negative BELOW; ``axis`` is which of :data:`POSITION_AXES` the move
    was on; ``mark_distance_m`` is the speaker-to-MARK distance both angles are
    DERIVED AGAINST, a reference length and never a surveyed capsule distance.

    ``degrees`` is ``None`` wherever no signed bearing was commanded (a
    vertical pose, or a horizontal one whose record declares no side), because
    ``0`` would read as "on the design axis". A pose nobody raised is at mark
    height. A compound pose states both. Whole degrees, because the poses come
    from tape-measure offsets to a mark placed "about" 1 m out.

    ``kind`` categorizes the pose (ADR-0260). A ``seat`` pose is stated from the
    listener's head as ``seat_offset_m`` ``(right, forward, up)``, so its
    ``mark_distance_m`` is ``None``; a ``close`` pose states its own standoff
    there.
    """

    axis: str
    degrees: int | None
    mark_distance_m: float | None
    vertical_deg: int = 0
    kind: str = POSE_KIND_BEARING
    seat_offset_m: tuple[float, float, float] | None = None

    def __post_init__(self) -> None:
        if self.axis not in POSITION_AXES:
            raise ValueError(
                f"a pose axis must be one of {POSITION_AXES}, got {self.axis!r}"
            )
        object.__setattr__(
            self, "seat_offset_m", Pose(0, 0, kind=self.kind, seat_offset_m=self.seat_offset_m).seat_offset_m,
        )
        # `bool` is an `int` and is never an elevation.
        if isinstance(self.vertical_deg, bool) or not isinstance(
            self.vertical_deg, int
        ):
            raise ValueError(
                "a pose elevation is a whole number of degrees above mark "
                f"height, got {self.vertical_deg!r}"
            )


@dataclass(frozen=True)
class MeasureSpec:
    """The parameter bundle one ``measure`` runs.

    ``position_deg`` is a signed whole-degree bearing on ``position_axis``, in
    the frame :class:`PositionGeometry` owns: negative is LEFT of the
    design axis as seen from the microphone looking at the speaker. ``prompt``
    is what the mover was TOLD.

    ``vertical_deg`` is the signed whole-degree elevation above mark height.
    Nothing on this rig swings in elevation, so a vertical walk commands no
    bearing and states ``None``, not ``0``: a raised take stays out of every
    pooled horizontal bearing set.

    ``level_dbfs`` is the stimulus level in dBFS a take was levelled to: it
    moves the STIMULUS and never the claim. ``None`` means the stimulus the
    program declares, or with ``level_probe`` its level probe (ADR-0365,
    ADR-0403).
    """

    kind: str
    position_deg: int | None = DESIGN_AXIS_DEG
    prompt: str = ""
    position_axis: str = POSITION_AXIS_HORIZONTAL
    vertical_deg: int = 0
    level_dbfs: float | None = None
    sweep_band_hz: tuple[float, float] | tuple[()] = ()
    sweep_s: float | None = None
    candidate_id: str = ""
    graph_scope: str = GRAPH_SCOPE_DRIVERS
    #: Per-target level offsets, dB, of this take's graph against the level
    #: anchor's. None: no reference is known, so blind pilots keep their fixed cut.
    scope_gains_db: Mapping[str, float] | None = None
    program_phase: str = ""
    stimulus: Mapping[str, Any] | None = None
    #: The measurement target ids this take excites, in program-channel order:
    #: two on a ``candidate_branches`` take (the declared driver pair, or a
    #: cabinet's front and rear woofer), or ONE on a drivers take that plays that
    #: target alone, every other declared target parked. Empty otherwise.
    branch_target_ids: tuple[str, ...] = ()
    #: The applied candidate layers this take's purpose clears (ADR-0370).
    #: Candidate graphs only.
    cleared_layers: tuple[str, ...] = ()
    #: Whether this take finds its level, playing its level probe when no level
    #: is asked: a driver's take, the first take of a driverless summed set closer
    #: than the mark, or a candidate graph's first summed take at any spot
    #: (ADR-0365, ADR-0403, ADR-0423). The first take of a branch set plays its
    #: branches' probes instead (:func:`branch_probes`).
    level_probe: bool = False
    #: The level each branch of a ``candidate_branches`` take plays alone at, in
    #: ``branch_target_ids`` order, in dBFS; ``level_dbfs`` plays their sum. Set
    #: from the branches' probes (ADR-0407).
    branch_levels_dbfs: tuple[float, ...] = ()
    #: What this take's graph keeps on each output for its dynamic bass boost, dB, by
    #: measurement target: each branch alone plays under the tightest of the take's
    #: caps less it (ADR-0359, ADR-0407).
    bass_reserve_db: Mapping[str, float] | None = None
    #: Whether this take plays the courtesy prelude: its run's first take. A level
    #: probe never plays it (ADR-0417).
    courtesy_prelude: bool = False
    #: How many sweeps each driver plays in this take: MEASURE and a driver's take
    #: read it; a summed or branch take plays its own shape (ADR-0434).
    sweeps_per_take: int = SWEEPS_PER_TAKE
    #: The one side whose outputs this take plays, every other side parked. Only a
    #: take that plays one target alone or a branch pair names one (ADR-0482).
    side: str = ""

    def __post_init__(self) -> None:
        if self.stimulus is not None:
            validated_stimulus(self.stimulus)
            if not solo_target(self):
                raise ValueError("a planned stimulus plays on one driver alone")
        if self.graph_scope not in GRAPH_SCOPES:
            raise ValueError(f"graph_scope must be one of {GRAPH_SCOPES}")
        if self.graph_scope in CANDIDATE_SCOPES and not self.candidate_id.strip():
            raise ValueError(f"{self.graph_scope} graph_scope requires candidate_id")
        ids = self.branch_target_ids
        if self.graph_scope == "candidate_branches":
            if len(ids) != 2 or len(set(ids)) != 2 or not all(ids):
                raise ValueError(
                    "a candidate_branches capture names two distinct measurement "
                    f"target ids, got {ids!r}"
                )
        elif self.graph_scope == GRAPH_SCOPE_DRIVERS:
            if len(ids) > 1 or not all(ids):
                raise ValueError(f"a drivers capture excites at most one named target, got {ids!r}")
        elif ids:
            raise ValueError(
                f"branch_target_ids requires the candidate_branches or drivers graph_scope, got {self.graph_scope!r}"
            )
        if self.side and not (solo_target(self) or self.graph_scope == "candidate_branches"):
            raise ValueError("a take names a side only when it plays one target alone or a branch pair")
        if self.branch_levels_dbfs and (self.graph_scope != "candidate_branches"
                                        or len(self.branch_levels_dbfs) != len(ids)):
            raise ValueError(f"branch_levels_dbfs names one level per branch of a candidate_branches take, "
                             f"got {self.branch_levels_dbfs!r} on {self.graph_scope!r}")
        if self.bass_reserve_db is not None and not (isinstance(self.bass_reserve_db, Mapping) and all(
                isinstance(target, str) and finite_float(reserve) is not None and reserve >= 0.0
                for target, reserve in self.bass_reserve_db.items())):
            raise ValueError(f"bass_reserve_db names a finite reserve of 0 dB or more per target, "
                             f"got {self.bass_reserve_db!r}")
        if self.cleared_layers and (self.graph_scope not in CANDIDATE_SCOPES
                                    or not set(self.cleared_layers) <= set(CANDIDATE_LAYERS)):
            raise ValueError(f"cleared_layers names layers of a candidate graph, each one of {CANDIDATE_LAYERS}, "
                             f"got {self.cleared_layers!r} on {self.graph_scope!r}")
        if self.sweep_band_hz:
            if self.graph_scope == GRAPH_SCOPE_DRIVERS and not solo_target(self):
                raise ValueError("sweep_band_hz requires a summed graph_scope or one driver alone")
            if len(self.sweep_band_hz) != 2 or not (
                0 < self.sweep_band_hz[0] < self.sweep_band_hz[1] < 24_000
            ):
                raise ValueError("sweep_band_hz must be two ascending values below Nyquist")
        if self.sweep_s is not None:
            if self.graph_scope == GRAPH_SCOPE_DRIVERS:
                raise ValueError("sweep_s requires a summed graph_scope")
            if isinstance(self.sweep_s, bool) or not math.isfinite(self.sweep_s) or self.sweep_s <= 0:
                raise ValueError("sweep_s must be finite and positive")
        if self.program_phase and self.program_phase not in CAPTURE_PHASES:
            raise ValueError(f"program_phase must be one of {CAPTURE_PHASES}")
        if self.kind not in MEASURE_KINDS:
            raise ValueError(
                f"a measure kind must be one of {MEASURE_KINDS}, got {self.kind!r}"
            )
        if (self.position_deg is None) != (self.position_axis == POSITION_AXIS_VERTICAL):
            raise ValueError(f"only a {POSITION_AXIS_VERTICAL!r} walk commands no horizontal bearing, "
                             f"got {self.position_deg!r} on {self.position_axis!r}")
        # `bool` is an `int` and is never a bearing.
        if self.position_deg is not None and type(self.position_deg) is not int:
            raise ValueError(f"a pose bearing is a whole number of degrees, got {self.position_deg!r}")
        PositionGeometry(axis=self.position_axis, degrees=self.position_deg, mark_distance_m=MARK_DISTANCE_M,
                         vertical_deg=self.vertical_deg)


def branch_target_ids_for(branch_pair: str, roles_bands: Sequence[Any]) -> tuple[str, ...]:
    """The two measurement targets one branch pair excites, in channel order.
    ``rear`` is a woofer-only output variant by schema (ADR-0316); every other
    pair is the box's declared driver roles, lowest first."""
    if branch_pair == BRANCH_PAIR_FRONT_REAR:
        return (DRIVER_ROLE_WOOFER, measurement_target_id(DRIVER_ROLE_WOOFER, "rear"))
    return tuple(band.role for band in roles_bands)


def branch_probes(spec: MeasureSpec) -> tuple[MeasureSpec, ...]:
    """What a branch take that finds its level plays before it: each branch
    alone on the drivers graph, over the take's own band, as a near-field probe
    sweeps its row's (ADR-0360 §4, ADR-0365, ADR-0403 §3). A take that states no
    band sweeps every role's whole band, so each probe then sweeps its own
    driver's. Empty for any other take."""
    if not (spec.level_probe and spec.graph_scope == "candidate_branches"):
        return ()
    band_hz = spec.sweep_band_hz or (MIN_DRIVER_TEST_FREQUENCY_HZ, MAX_DRIVER_TEST_FREQUENCY_HZ)
    return tuple(replace(spec, kind=MEASURE_KIND_CANDIDATE, graph_scope=GRAPH_SCOPE_DRIVERS, candidate_id="",
                         branch_target_ids=(target,), sweep_band_hz=band_hz, sweep_s=None, cleared_layers=(),
                         scope_gains_db=None, level_dbfs=None)
                 for target in spec.branch_target_ids)


def solo_target(spec: MeasureSpec) -> str:
    """The one target a drivers take plays alone, or ``""`` when it plays the
    session's own driver roles."""
    return spec.branch_target_ids[0] if spec.graph_scope == GRAPH_SCOPE_DRIVERS and spec.branch_target_ids else ""


def branch_channels_for(spec: MeasureSpec) -> dict[str, int]:
    """Which program channel carries each target this take names. Empty when it
    names none: one mono program then reaches every driver, or a drivers take
    plays the session's own roles."""
    return {target_id: channel for channel, target_id in enumerate(spec.branch_target_ids)}
