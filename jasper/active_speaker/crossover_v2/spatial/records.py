# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from jasper.audio_measurement.program import KIND_SUMMED_SWEEP, KIND_SWEEP, PROGRAM_PHASE_MEASURE

from ...measurement_programs import POSE_KIND_BEARING, Pose
from ..contracts import POSITION_AXES
from ..pose_curve import lateral_pose_curve, pose_curve_record


def _primary_sweep_bands(program: Any) -> dict[str, tuple[float, float]]:
    """Each role's PRIMARY sweep band, read off the program that played.

    ``kind == KIND_SWEEP`` matters: a MEASURE program opens with a leading
    pilot pair that carries a role and a band too, and a role-only match would
    take the pilot's.
    """
    bands: dict[str, tuple[float, float]] = {}
    for segment in program.segments:
        if segment.kind != KIND_SWEEP or segment.role is None:
            continue
        if segment.f1_hz is None or segment.f2_hz is None:
            continue
        bands.setdefault(segment.role, (float(segment.f1_hz), float(segment.f2_hz)))
    return bands


def _summed_sweep_band_hz(program: Any) -> tuple[float, float] | None:
    """The band a SUMMED sweep drove, the one segment the map above cannot key
    (``role=None``). ``None`` for a program that plays no summed sweep, which a
    MEASURE program is.
    """
    for segment in program.segments:
        if segment.kind != KIND_SUMMED_SWEEP:
            continue
        if segment.f1_hz is None or segment.f2_hz is None:
            continue
        return (float(segment.f1_hz), float(segment.f2_hz))
    return None


@dataclass(frozen=True)
class PositionGeometry:
    """WHERE a prompted capture was taken, as numbers instead of a sentence.

    ``degrees`` is the signed whole-degree HORIZONTAL bearing from the speaker,
    negative LEFT of the design axis as seen from the microphone looking at the
    speaker; ``vertical_deg`` is the signed whole-degree ELEVATION above mark
    height, negative BELOW; ``axis`` is which of :data:`POSITION_AXES` the move
    was on; ``mark_distance_m`` is the speaker-to-MARK distance both angles are
    DERIVED AGAINST, a reference length and never a surveyed capsule distance.

    ``degrees`` is ``None`` wherever no signed bearing was commanded (a
    vertical pose, or a horizontal one whose record declares no side), because
    ``0`` would read as "on the design axis". ``vertical_deg`` has no such
    case: a pose nobody raised is at mark height. A compound pose states both.

    Whole degrees, because the poses come from tape-measure offsets to a mark
    placed "about" 1 m out. No axis/angle combination is refused here; the
    automation that cannot swing in elevation refuses at
    ``capture_plan.position_angle_deg``.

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


def phase_composition(analysis: Any, *, protection_emitted: bool) -> str:
    """Which composition the curves on this analysis carry, or ``""``.

    ``crossover_composed``: §4.2's ``M*C/P`` ran, so the curve carries the
    configured crossover's phase rather than the emitted protection's.
    ``protection_retained``: protection WAS emitted and no composition removed
    it (the lateral walk's deliberate case).

    ``""`` (unstated) wherever the question was not put: a CHECK or VERIFY
    capture, whose analyzer never composes, and a box that emitted no
    protection. Both would otherwise read as ``protection_retained``, a
    contamination claim true of neither (docs/tuning-methodology.md §4 step 1).

    ``protection_emitted`` is the SESSION's fact (whether the capture graph
    carried a protective high-pass) and is not derivable from the analysis.
    """
    if getattr(analysis, "branch_diagnostic", None):
        return "complete_tune_measured"
    if analysis.phase != PROGRAM_PHASE_MEASURE:
        return ""
    if analysis.configured_path_composed:
        return "crossover_composed"
    return "protection_retained" if protection_emitted else ""


def analysis_curve_records(analysis: Any, program: Any) -> list[dict[str, Any]]:
    """One analysis's PRIMARY complex responses, in the banked curve shape.

    BOTH response fields are read, since
    :mod:`~jasper.audio_measurement.program_analysis` fills them on different
    paths: a per-driver analysis fills ``driver_responses``, a summed-sweep
    analysis ``summed_response``. CHECK fills neither.

    One record per PRIMARY response and window: each response's own curve,
    then, for each response whose gate applied, that arrival read ungated
    (ADR-0383 §2). A role's repeat occurrences ride nested on their own primary
    (:func:`pose_curve_record`); they are diagnostic and feed no
    candidate/trim/alignment math. A role whose band the program does not
    declare is SKIPPED (outside the driven band the samples are noise). An
    empty list means NO CURVE WAS BANKED, never "this capture was clean".
    """
    bands = _primary_sweep_bands(program)
    primaries = [
        (response, bands[response.role]) for response in analysis.driver_responses
        if response.repeat_index is None and response.role in bands
    ]
    summed = analysis.summed_response
    summed_band = _summed_sweep_band_hz(program)
    if summed is not None and summed_band is not None:
        primaries.append((summed, summed_band))
    return [
        pose_curve_record(lateral_pose_curve(response, band, ungated=ungated))
        for ungated in (False, True) for response, band in primaries
        if not ungated or (response.gating or {}).get("applied")
    ]


# The named question each prompted position answers, persisted with the
# position; profile-independent.
#
#   ONAX  — inside the design-axis window (lateral offset < WIDE_OFFSET_MIN_CM)
#   OFFAX — out at the coverage edge (lateral offset >= WIDE_OFFSET_MIN_CM)
#   XOVR  — vertical offset: the axis the woofer/tweeter crossover lobes on;
#           ``angle_capture.pose_at_angle``, the only prompt builder, never
#           assigns it
#
# A CONSUMER MUST NOT ASSUME a walk carries every role. An absent role is
# unsampled, never null evidence.
POSITION_ROLE_ONAX = "onax"
POSITION_ROLE_OFFAX = "offax"
POSITION_ROLE_XOVR = "xovr"
POSITION_ROLES = (POSITION_ROLE_ONAX, POSITION_ROLE_OFFAX, POSITION_ROLE_XOVR)
