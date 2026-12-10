# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""One gate ladder, read over a round set or one take."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any, Mapping

from jasper.active_speaker.crossover_v2.gate_sweep import summary_lines, sweep_round
from jasper.active_speaker.crossover_v2.round_captures import discover_captures
from jasper.active_speaker.crossover_v2.round_inputs import take_artifact_name
from jasper.active_speaker.crossover_v2.window_view import window_view
from .frequency import add_image_args, render_image
from jasper.cli._refusal import EXIT_UNREADABLE, stage

from ._common import (
    ARTIFACT_BY_VIEW,
    _ROUND_DIR_HELP,
    _ROUND_DIR_METAVAR,
    _ROUND_TOOL_ERRORS,
    resolve_set, resolve_set_take, read_run_manifest, round_inputs,
    _write,
    add_rungs_ms_argument,
    add_set_argument, answer,
    omitted_note,
    resolved_out,
    subject,
)


def _frame_parameters(frame: Mapping[str, Any]) -> dict[str, Any]:
    """The ladder and smoothing a sweep's own frame states it used."""
    return {"rungs_ms": frame["rungs_ms"], "smoothing_fraction": frame["smoothing"]["magnitude_fraction"]}


def _cmd_gate_sweep(args: argparse.Namespace) -> int:
    round_dir = Path(args.round_dir)
    inputs = round_inputs(round_dir)
    manifest = read_run_manifest(inputs)
    selected = resolve_set(inputs, args.set, manifest=manifest) if args.set else None
    role = selected.role if selected else "summed"
    report = stage(
        EXIT_UNREADABLE, _ROUND_TOOL_ERRORS, sweep_round, round_dir,
        rungs_ms=args.rungs_ms, at_hz=args.at_hz or (),
        candidate_id=args.candidate, graph_fingerprint=args.graph, take_ids=selected.selected_ids if selected else None,
        role=role,
    )
    spec = ARTIFACT_BY_VIEW[f"sweep --scope {args.scope}"]
    written = _write(report, args.out, resolved_out(round_dir, spec.artifact, args.set), schema=spec.schema)
    return answer(
        args.command, schema=spec.schema,
        subject=subject(inputs, selected, take_ids=[pose["capture_id"] for pose in report["poses"]],
                        candidate_id=args.candidate),
        parameters={**_frame_parameters(report["frame"]), "at_hz": list(args.at_hz or ()), "role": role},
        out=written, scope=args.scope, poses=len(report["poses"]),
        omitted=report["omitted"], rungs_ms=report["frame"]["rungs_ms"],
        ladder=report["ladder"], bands=[
            {"band_hz": band["band_hz"], "verdict": band["window_verdict"]}
            for band in report["bands"]
        ],
        features=[
            {"bin_hz": feature["bin_hz"], "verdict": feature["window_verdict"]}
            for feature in report["features"]
        ],
        line=(
            "gate-sweep [evidence only, no grade moves]: "
            + "; ".join(summary_lines(report))
            + (f" -> {written}" if written else "")
            + omitted_note(report["omitted"])
        ),
    )


def _cmd_windows(args: argparse.Namespace) -> int:
    take_subject, take_id, role, _ = resolve_set_take(Path(args.round_dir), args.set, args.take, args.role)
    report = window_view(Path(args.round_dir), capture_id=take_id, rungs_ms=args.rungs_ms, role=role)
    spec = ARTIFACT_BY_VIEW[f"sweep --scope {args.scope}"]
    written = _write(report, args.out, resolved_out(Path(args.round_dir), take_artifact_name(spec.artifact, take_id, role)),
                     schema=spec.schema)
    run, = report["runs"]
    return answer(args.command, schema=spec.schema, subject=take_subject,
                  parameters={**_frame_parameters(run["metadata"]["frame"]), "role": role},
                  out=written, scope=args.scope, **render_image(args, report), capture_id=take_id,
                  line=f"sweep take: {take_id} -> {written}")


def _cmd_sweep(args: argparse.Namespace) -> int:
    # A round with no capture to read refuses that first: no set or take named could help.
    discover_captures(Path(args.round_dir), select=lambda _: False)
    if args.scope == "take" and not args.take:
        args.parser.error("--scope take requires --take")
    if args.scope != "take" and (args.take or args.role or args.image):
        args.parser.error("--take, --role and --image require --scope take")
    if args.scope != "round" and (args.candidate or args.graph or args.at_hz):
        args.parser.error("--candidate, --graph and --at-hz require --scope round")
    return {"round": _cmd_gate_sweep, "take": _cmd_windows}[args.scope](args)


def add_parser(sub: argparse._SubParsersAction) -> None:
    parser = sub.add_parser("sweep", help="read the window ladder over a round or take")
    parser.add_argument("--round", dest="round_dir", required=True, metavar=_ROUND_DIR_METAVAR, help=_ROUND_DIR_HELP)
    parser.add_argument("--scope", default="round", choices=("round", "take"),
                        help="round (default): each band's spread across poses, gate by gate; take: one take through "
                             "each gate")
    add_set_argument(parser)
    parser.add_argument("--take", help="selected take ID, which names its set; required for take scope")
    parser.add_argument("--role", help=("take scope: the recorded response to read, summed or a target "
                                         "such as woofer:rear; default: the set's own"))
    parser.add_argument("--candidate", help="round scope: candidate ID")
    parser.add_argument("--graph", help="round scope: played graph fingerprint")
    parser.add_argument("--at-hz", type=float, nargs="+", metavar="HZ", help="round scope: extra bins")
    add_rungs_ms_argument(parser)
    add_image_args(parser)
    parser.add_argument("--out", help="artifact destination")
    parser.set_defaults(func=_cmd_sweep, parser=parser)
