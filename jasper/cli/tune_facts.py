# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""``jts-tune facts``: a banked round's measured facts, one stage at a time (ADR-0460)."""
from __future__ import annotations

import argparse
from collections.abc import Mapping
from functools import partial
from pathlib import Path
from typing import Any, Callable

from jasper.active_speaker.answer_schemas import ANSWER_SCHEMAS
from jasper.active_speaker.bass_fit import bass_enclosures
from jasper.active_speaker.crossover_v2.round_inputs import (
    PACKET_FILENAME, ROUND_INPUT_ERRORS, RoundInputs, banked_packet, read_banked_round, read_run_manifest, round_inputs,
    with_records,
)
from jasper.active_speaker.measurement_programs import PURPOSE_SPEAKER
from jasper.active_speaker.round_bank import REASON_ROUND_NOT_FOUND
from jasper.active_speaker.round_facts import STAGES, StageNotHeld, held_stages, round_facts
from jasper.active_speaker.round_view_artifacts import view_rows
from jasper.active_speaker.run_manifest import RoundSetRefused, view_sets
from jasper.active_speaker.tuning_calls import TUNE
from jasper.audio_measurement.evidence_reasons import EVIDENCE_NOT_BANKED, REASON_UNREADABLE
from jasper.platform.atomic_io import read_json_mapping

from . import tune_fit
from ._refusal import EXIT_OK, EXIT_REFUSED, EXIT_UNREADABLE, NextCall, answered, envelope, failed, help_from_rows, round_ref

VERB = "facts"
#: A stage the round does not hold.
REASON_STAGE_NOT_HELD = "round_stage_not_held"


def add_parser(sub: argparse._SubParsersAction, *, resolve_rounds: bool = True) -> None:
    round_type: Callable[[str], Any] = partial(round_ref, str) if resolve_rounds else str
    parser = sub.add_parser(VERB)
    parser.add_argument("--round", required=True, metavar="<round-id>", type=round_type,
                        help="a banked round id, or a unique start of it")
    parser.add_argument("--stage", choices=STAGES, help="a stage the round holds; default: the round's own")
    parser.add_argument("--detail", action="store_true", help="add the stage's slice of the stored packet")
    parser.set_defaults(command=VERB)
    help_from_rows(parser, view_rows(VERB, TUNE), codes=(EXIT_OK, EXIT_REFUSED, EXIT_UNREADABLE), tune=True)
    parser.epilog += "\n\nscope: these facts come from a timing or level-probe capture that no view reads."


def _scope(row: dict[str, Any]) -> str:
    """The manifest's word for a set no view takes: its graph scope (``timing``), else ``level_probe``."""
    basis = row.get("capture_basis") or {}
    return str(basis.get("graph_scope")) if basis.get("graph_scope") == "timing" else "level_probe"


def _corner(inputs: RoundInputs, manifest: Mapping[str, Any], draft: Mapping[str, Any],
            ) -> tuple[bool, dict[str, Any] | None]:
    """Whether ``fit topology`` prices a corner on this round (its own test), and the crossover the round was
    measured with, when its draft compiles one."""
    try:
        return True, tune_fit.corner_evidence(with_records(inputs.session_dir, manifest), draft, None)[3]._asdict()
    except tune_fit.RoundTuneUnreadable:
        return False, None
    except (tune_fit.NoCornerTake, RoundSetRefused):
        pass
    try:
        return False, tune_fit.round_preset(draft)[1]._asdict()
    except tune_fit.RoundTuneUnreadable:
        return False, None


def run(args: argparse.Namespace) -> int:
    round_dir = Path(args.round)
    if not round_dir.is_dir():
        return failed(EXIT_UNREADABLE, REASON_ROUND_NOT_FOUND, f"{args.round}: no banked round has this id",
                      code=REASON_ROUND_NOT_FOUND)
    try:
        inputs = round_inputs(round_dir)
        packet = banked_packet(inputs)
        manifest = read_run_manifest(inputs)
        _, banked_at = read_banked_round(round_dir, round_dir.stat().st_mtime) or ({}, None)
    except ROUND_INPUT_ERRORS as exc:
        code = str(getattr(exc, "code", None) or getattr(exc, "reason", REASON_UNREADABLE))
        return failed(EXIT_UNREADABLE, code, str(exc), code=code)
    if not packet and (round_dir / PACKET_FILENAME).exists():
        return failed(EXIT_UNREADABLE, REASON_UNREADABLE, f"{round_dir.name}: packet.json is not a JSON object",
                      code=REASON_UNREADABLE)
    if not packet:
        return failed(EXIT_REFUSED, EVIDENCE_NOT_BANKED, f"{round_dir.name}: no banked packet.json",
                      code=EVIDENCE_NOT_BANKED)
    try:
        viewed = {row["set_id"] for row in view_sets(manifest)}
        unviewed = {row["set_id"]: _scope(row) for row in manifest.get("sets") or ()
                    if isinstance(row, dict) and isinstance(row.get("set_id"), str) and row["set_id"] not in viewed}
        draft = read_json_mapping(inputs.design_draft_path) if inputs.design_draft_path else None
        priced, measured_at = (_corner(inputs, manifest, draft or {}) if args.stage in (None, PURPOSE_SPEAKER)
                               and PURPOSE_SPEAKER in held_stages(packet) else (False, None))
        facts = round_facts(packet, banked_at=banked_at, stage=args.stage, detail=args.detail, unviewed=unviewed,
                            fit_stages=tuple(stage for stage in tune_fit.STAGES if priced or stage != "topology"),
                            enclosures=bass_enclosures(draft or {}), measured_at=measured_at)
    except StageNotHeld as exc:
        round_id = str(packet.get("round_id"))
        calls: list[NextCall] = [((TUNE, VERB, "--round", round_id, "--stage", stage), f"the round's {stage} facts")
                                 for stage in exc.held]
        return failed(EXIT_REFUSED, REASON_STAGE_NOT_HELD, f"round {round_id} holds no {exc.stage} facts",
                      evidence={"stage": exc.stage, "stages": list(exc.held)},
                      next_call=calls or [((TUNE, "view", "--round", round_id), "lists the views that read this round")])
    return answered(envelope(VERB, schema=ANSWER_SCHEMAS[VERB], subject={"round_id": facts["round"]["id"]},
                             parameters={"stage": facts["stage"], "detail": args.detail}, **facts),
                    f"{facts['round']['id']}: {facts['stage']} facts", sort_keys=False)
