# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""``jts-tune setup geometry``: store or show the declared measurement rig geometry that
:mod:`jasper.audio_measurement.measurement_geometry` derives the gate and ``entanglement_floor_hz`` from.
See issue #3502 for why: the measured reflection-finder structurally never fires on this rig class.
"""
from __future__ import annotations

import argparse

from jasper.active_speaker.answer_schemas import ANSWER_SCHEMAS
from jasper.active_speaker.tuning_calls import TUNE, tune_call
from jasper.audio_measurement.measurement_geometry import (
    DECLARED_GEOMETRY_UNREADABLE,
    DEFAULT_PATH,
    DeclaredGeometry,
    load_declared_geometry,
)

from ._refusal import EXIT_REFUSED, EXIT_UNREADABLE, EXIT_WRITE_FAILED, answer, failed
from ._unit_pair import METRES, MILLIMETRES, add_unit_pair, unit_pair_meters

_M, _MM = METRES[1], MILLIMETRES[1]
#: Each declared field's ``set`` flag, its metres per unit, and its placeholder; the first three are required.
_FLAGS = {
    "speaker_height_m": ("--speaker-height-m", _M, "<m>"), "mic_height_m": ("--mic-height-m", _M, "<m>"),
    "distance_m": ("--distance-m", _M, "<m>"), "ceiling_height_m": ("--ceiling-height-m", _M, "<m>"),
    "cabinet_back_wall_m": ("--cabinet-back-wall-mm", _MM, "<mm>"),
    "cabinet_depth_m": ("--cabinet-depth-mm", _MM, "<mm>"), "cabinet_width_m": ("--cabinet-width-mm", _MM, "<mm>"),
    "cabinet_height_m": ("--cabinet-height-mm", _MM, "<mm>"), "toe_in_degrees": ("--toe-in-degrees", 1.0, "<degrees>"),
    "side_wall_m": ("--side-wall-m", _M, "<m>"),
}


def set_words(geometry: DeclaredGeometry | None, missing: list[str]) -> tuple[str, ...]:
    """The ``setup geometry set`` call that keeps every declared field and asks for each ``missing`` one: ``set``
    replaces the whole file."""
    declared = geometry.to_dict() if geometry is not None else {}
    words: list[str] = [TUNE, "setup", "geometry", "set"]
    for index, (name, (flag, per_unit, placeholder)) in enumerate(_FLAGS.items()):
        if name in declared:
            words += [flag, f"{round(declared[name] / per_unit, 6):g}"]
        elif name in missing or index < 3:
            words += [flag, placeholder]
    return tuple(words)


def _answered(view: str, path: str, geometry: DeclaredGeometry) -> int:
    return answer(f"setup geometry {view}", schema=ANSWER_SCHEMAS["setup geometry"], subject={"path": path},
                  parameters={}, line="", **geometry.facts(),
                  next=[{"call": tune_call("status", installed=True), "why": "where tuning stands now"}])


def _cmd_set(args: argparse.Namespace) -> int:
    try:
        geometry = DeclaredGeometry(
            speaker_height_m=unit_pair_meters(args, "speaker-height"),  # type: ignore[arg-type]  # required group
            mic_height_m=unit_pair_meters(args, "mic-height"),  # type: ignore[arg-type]
            distance_m=unit_pair_meters(args, "distance"),  # type: ignore[arg-type]
            ceiling_height_m=unit_pair_meters(args, "ceiling-height"),
            cabinet_back_wall_m=unit_pair_meters(args, "cabinet-back-wall", metric=MILLIMETRES),
            cabinet_depth_m=unit_pair_meters(args, "cabinet-depth", metric=MILLIMETRES),
            cabinet_width_m=unit_pair_meters(args, "cabinet-width", metric=MILLIMETRES),
            cabinet_height_m=unit_pair_meters(args, "cabinet-height", metric=MILLIMETRES),
            toe_in_degrees=args.toe_in_degrees,
            side_wall_m=unit_pair_meters(args, "side-wall"),
        )
    except ValueError as exc:
        return failed(EXIT_REFUSED, "declared_geometry_invalid", {"error": str(exc), "field": getattr(exc, "field", None)},
                      next_call=((TUNE, "setup", "geometry", "set", "--help"), "the flags and their units"))
    try:
        geometry.save(args.path)
    except OSError as exc:
        return failed(EXIT_WRITE_FAILED, "declared_geometry_unwritable", {"error": f"{args.path}: {exc}"})
    return _answered("set", args.path, geometry)


def _cmd_show(args: argparse.Namespace) -> int:
    try:
        geometry = load_declared_geometry(args.path)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return failed(EXIT_UNREADABLE, DECLARED_GEOMETRY_UNREADABLE, {"error": f"{args.path}: {exc}"},
                      code=DECLARED_GEOMETRY_UNREADABLE)
    if geometry is None:
        return failed(EXIT_REFUSED, "declared_geometry_absent", {"error": f"No geometry is declared at {args.path}."},
                      code="declared_geometry_absent")
    return _answered("show", args.path, geometry)


def add_parser(sub: argparse._SubParsersAction) -> None:
    parser = sub.add_parser("geometry", help="the declared heights, distance, cabinet and room around the speaker: "
                                             "the gate ends at the first declared bounce, and fit rear reads the "
                                             "cabinet (issue #3502, ADR-0427, ADR-0479)")
    verbs = parser.add_subparsers(dest="setup_verb", required=True)
    set_parser = verbs.add_parser("set", help="store the declared rig geometry")
    add_unit_pair(set_parser, "speaker-height", required=True,
                  label="speaker acoustic-centre height, from the floor")
    add_unit_pair(set_parser, "mic-height", required=True, label="microphone capsule height, from the floor")
    add_unit_pair(set_parser, "distance", required=True,
                  label="horizontal distance from the speaker's acoustic centre to the microphone capsule")
    add_unit_pair(set_parser, "ceiling-height", required=False, label="ceiling height (optional)")
    add_unit_pair(set_parser, "cabinet-back-wall", required=False, metric=MILLIMETRES,
                  label="perpendicular rear-panel centre to the wall behind the speaker (optional)")
    add_unit_pair(set_parser, "cabinet-depth", required=False, metric=MILLIMETRES,
                  label="rear-to-front panel centre distance (optional)")
    add_unit_pair(set_parser, "cabinet-width", required=False, metric=MILLIMETRES,
                  label="cabinet outside width (optional)")
    add_unit_pair(set_parser, "cabinet-height", required=False, metric=MILLIMETRES,
                  label="cabinet outside height (optional)")
    set_parser.add_argument("--toe-in-degrees", type=float, default=None,
                            help="angle from wall normal; 0 faces straight away (optional)")
    add_unit_pair(set_parser, "side-wall", required=False, label="speaker to the nearest side wall (optional)")
    show_parser = verbs.add_parser("show", help="the stored declared rig geometry")
    for verb, function in ((set_parser, _cmd_set), (show_parser, _cmd_show)):
        verb.add_argument("--path", default=DEFAULT_PATH, help=f"the stored file (default: {DEFAULT_PATH})")
        verb.set_defaults(func=function, command=verb.prog.split()[-1])
