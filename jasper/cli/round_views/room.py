# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""One room document over the selected manifest set."""

from __future__ import annotations

import argparse
from dataclasses import replace
from pathlib import Path
from typing import Any

from jasper.active_speaker.diagnosis.view_catalog import ARTIFACT_BY_VIEW
from jasper.active_speaker.room.analysis import median_features
from jasper.active_speaker.room.prescription import read_room_median
from jasper.active_speaker.rounds.view_builders import room_payload
from jasper.active_speaker.takes.manifest import RoundSetRefused
from jasper.active_speaker.takes.round_inputs import RoundInputs, round_inputs, set_view_out, subject
from jasper.cli._refusal import _ROUND_DIR_HELP, EXIT_UNREADABLE, StageFailed, answer, stage
from jasper.cli.round_views._common import (
    _ROUND_DIR_METAVAR, _ROUND_TOOL_ERRORS, _write, add_set_argument, calibration_id,
)


def write_room(inputs: RoundInputs, set_id: str | None) -> tuple[dict[str, Any], Path]:
    try:
        payload = room_payload(inputs, set_id)
    except RoundSetRefused:
        raise
    except _ROUND_TOOL_ERRORS as exc:
        raise StageFailed(EXIT_UNREADABLE, exc) from exc
    spec = ARTIFACT_BY_VIEW["room"]
    return payload, _write(payload, None, set_view_out(inputs, spec.artifact, set_id), schema=spec.schema)


def _cmd_room(args: argparse.Namespace) -> int:
    inputs = stage(EXIT_UNREADABLE, _ROUND_TOOL_ERRORS, round_inputs, Path(args.round_dir))
    if args.applied_profile:
        inputs = replace(inputs, applied_profile_path=Path(args.applied_profile))
    payload, written = write_room(inputs, args.set)
    median = payload["median"]
    features = median_features(read_room_median(median))
    evidence = median["evidence"]
    return answer(
        args.command, schema=ARTIFACT_BY_VIEW[args.command].schema,
        subject=subject(inputs, set_id=median["set_id"], take_ids=evidence["take_ids"],
                        candidate_id=evidence["basis"].get("candidate_id")),
        parameters={"calibration_id": calibration_id(evidence["basis"].get("capture_calibration"))},
        out=written, set_id=median["set_id"], ceiling_hz=median["ceiling_hz"],
        n_positions=median["n_positions"], spatial_support=median["spatial_support"],
        coverage_hz=median["coverage_hz"], features=len(features), incumbent=payload["incumbent"],
        incumbent_reason=payload["incumbent_reason"],
        line=f"room: {median['n_positions']} positions, {len(features)} features -> {written}",
    )


def add_parser(sub: argparse._SubParsersAction) -> None:
    parser = sub.add_parser("room", help="ceiling, median, limits, incumbent and boundary")
    parser.add_argument("--round", dest="round_dir", required=True, metavar=_ROUND_DIR_METAVAR, help=_ROUND_DIR_HELP)
    parser.add_argument("--applied-profile", metavar="PATH", help="applied profile for this room")
    add_set_argument(parser)
    parser.set_defaults(func=_cmd_room)
