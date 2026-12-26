# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0


"""The walk a session will do, decided before anything plays: where the
microphone goes, in what order, and with what words on the screen.

It decides; it does not act: no I/O, no session state, no fader, no graph.
Positions are degrees and centimetres: nothing here knows whether a human or an
arm moves the microphone (ADR-0228 §8).
"""
from __future__ import annotations

import math
from dataclasses import dataclass, replace
from itertools import accumulate, groupby
from typing import Sequence

from jasper.active_speaker.capture.session_volume import DEFAULT_WALL_CLOCK_CEILING_S, MAX_WALL_CLOCK_CEILING_S
from jasper.active_speaker.plan.programs import (
    MARK_DISTANCE_M, POSE_KIND_BEHIND, POSE_KIND_CLOSE, POSE_KIND_SEAT, Pose,
)
from jasper.active_speaker.plan.spec import MeasureSpec
from jasper.active_speaker.refusals import REASON_WALK_OVER_CAPTURE_CAPACITY, CrossoverV2Refused
from jasper.active_speaker.run.retakes import MAX_EXTRA_ATTEMPTS_PER_POSITION
from jasper.active_speaker.run.words import millimetres
from jasper.audio_measurement.geometry.rig import METERS_PER_INCH
from jasper.output.speaker_layout import measurement_target_name

# Metadata/index budget; WAVs are stored per take. Supports 11 poses × 3 candidates × 3 levels.
MAX_CAPTURE_PLAN_ATTEMPTS = 128


def announce_run(specs: Sequence[MeasureSpec]) -> tuple[MeasureSpec, ...]:
    """A run announces itself once: its first take carries the courtesy prelude,
    after the level probe that may open it (ADR-0417)."""
    return tuple(replace(spec, courtesy_prelude=index == 0) for index, spec in enumerate(specs))


CAPTURE_PLAN_TARGET = 3

# A spread of ~30 cm or more supports the LF edge.
WIDE_OFFSET_MIN_CM = 30.0


def format_position_distance(offset_cm: float) -> str:
    """One prompted distance, in inches with the metric value beside it."""
    inches = round(float(offset_cm) / (METERS_PER_INCH * 100.0))
    return f"{inches:g} in ({float(offset_cm):g} cm)"


@dataclass(frozen=True)
class Placement:
    """Where one capture's microphone goes, in the words that ask for it, and its place in the pose batch:
    consecutive captures at one ``place`` play under the first one's grant."""

    pose: Pose
    title: str
    body: str
    batch_start: int = 1
    batch_size: int = 1
    ordinal: int = 1

    @property
    def text(self) -> str:
        return f"{self.title} {self.body}".strip()

    @property
    def role(self) -> str:
        """``offax`` at the coverage edge, else ``onax``: the sideways offset alone decides."""
        return "offax" if _offset_cm(self.pose.azimuth_deg, mark_distance_m(self.pose)) >= WIDE_OFFSET_MIN_CM else "onax"

    @property
    def prompt(self) -> dict[str, str]:
        return {"progress": f"Measurement {self.ordinal} of {self.batch_size} at this position — keep the mic still.",
                "title": self.title, "body": self.body}


def mark_distance_m(pose: Pose) -> float:
    """The reference length the pose's bearings are derived against."""
    return MARK_DISTANCE_M if pose.distance_m is None else pose.distance_m


def _offset_cm(degrees: int, distance_m: float) -> float:
    """The displacement one bearing names in the mark's own plane, cm."""
    return 100.0 * distance_m * math.tan(math.radians(abs(degrees)))


def placement(pose: Pose) -> Placement:
    title, body = _pose_words(pose)
    return Placement(pose, pose.headline or title, pose.detail or body)


def place_captures(poses: Sequence[Pose]) -> tuple[Placement, ...]:
    """Every capture's placement, in run order, each in its pose's batch."""
    batches = [list(batch) for _place, batch in groupby(poses, key=lambda pose: pose.place)]
    if len(poses) + len(batches) * MAX_EXTRA_ATTEMPTS_PER_POSITION > MAX_CAPTURE_PLAN_ATTEMPTS:
        raise CrossoverV2Refused("The prepared plan exceeds capture capacity", code=REASON_WALK_OVER_CAPTURE_CAPACITY)
    return tuple(replace(placement(pose), batch_start=start, batch_size=len(batch), ordinal=ordinal)
                 for start, batch in zip(accumulate(map(len, batches), initial=1), batches)
                 for ordinal, pose in enumerate(batch, 1))


def elevation_clause(elevation_deg: int) -> str:
    """One pose's ELEVATION, worded; empty string at mark height.

    The only generator of these words: the sentence a person reads and the
    button they press to attest it are composed from this, so the two cannot
    name one pose differently.
    """
    if not elevation_deg:
        return ""
    return f"{abs(elevation_deg)}° {'ABOVE' if elevation_deg > 0 else 'BELOW'} mark height"


def _pose_words(pose: Pose) -> tuple[str, str]:
    """One pose as the ANGLE a positioner turns to, for every mover: a taut string or an arm's radius keeps the
    distance. A raise also states its LENGTH: the person holding the microphone has a tape measure and no protractor.
    """
    if pose.kind == POSE_KIND_SEAT:
        return _seat_headline(pose.seat_offset_m), _SEAT_DETAIL
    distance = mark_distance_m(pose)
    if pose.kind == POSE_KIND_CLOSE and pose.driver:
        return (f"Put the microphone {millimetres(distance)} from the centre of the "
                f"{measurement_target_name(pose.driver)}, on its axis.",
                "Measured from the dust cap, pointed straight at it.")
    if pose.kind == POSE_KIND_CLOSE:
        return (f"Put the microphone {distance:g} m from the baffle on the design axis.",
                "Close enough that the room drops out of the read; pointed at the speaker.")
    if pose.kind == POSE_KIND_BEHIND:
        return (f"Put the microphone {distance:g} m behind the cabinet, on the axis.",
                "Between the back panel and the wall, at woofer height, pointed at the back panel.")
    degrees, elevation = pose.azimuth_deg, pose.elevation_deg
    if degrees == 0:
        bearing = f"{'Keep' if elevation else 'Leave'} the microphone on the design axis (0°)"
        detail = f"On the mark, {distance:g} m out, pointed at the speaker."
    else:
        side = "LEFT" if degrees < 0 else "RIGHT"
        bearing = f"Turn the microphone to {degrees:+d}° ({abs(degrees)}° {side} of the design axis)"
        detail = f"Keep it {distance:g} m from the speaker and pointed at it."
    if not elevation:
        return f"{bearing}.", detail
    height = format_position_distance(round(_offset_cm(elevation, distance)))
    return (f"{bearing}, and {elevation_clause(elevation)} — that is {height} at the declared {distance:g} m.", detail)


_SEAT_DETAIL = "At the listening position, pointed at the speaker."

_SEAT_AXIS_WORDS = (
    {1: "to the RIGHT of", -1: "to the LEFT of"},
    {1: "FORWARD of", -1: "BEHIND"},
    {1: "ABOVE", -1: "BELOW"},
)


def _seat_headline(offset_m: tuple[float, float, float] | None) -> str:
    """One seat pose in plain words, stated from the head centre at ear height."""
    right, forward, up = offset_m or (0.0, 0.0, 0.0)
    moves = [
        f"{format_position_distance(round(abs(v) * 100.0))} {words[1 if v > 0 else -1]}"
        for v, words in zip((right, forward, up), _SEAT_AXIS_WORDS)
        if v
    ]
    if not moves:
        return "Hold the microphone at the head centre of the listening position, at ear height."
    height = "" if up else ", at ear height"
    return f"Move the microphone {' and '.join(moves)} the head centre{height}."


def wall_clock_ceiling_s(capture_target: int) -> float:
    """The walked-away volume ceiling for a plan of ``capture_target`` captures;
    ``capture.session_volume.MAX_WALL_CLOCK_CEILING_S`` owns the hard cap."""

    extra = max(0, capture_target - CAPTURE_PLAN_TARGET)
    return min(
        MAX_WALL_CLOCK_CEILING_S,
        DEFAULT_WALL_CLOCK_CEILING_S + extra * WALL_CLOCK_CEILING_PER_ENTRY_S,
    )


# Per capture beyond the 3-entry baseline: a prompt read, a deliberate mic move,
# a tap and the ~16 s sweep entry. A budget allowance, deliberately generous,
# never a measured position time.
WALL_CLOCK_CEILING_PER_ENTRY_S = 120.0
