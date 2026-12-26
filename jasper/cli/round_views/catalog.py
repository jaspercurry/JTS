# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The view list: each view's name and question from its catalog row (ADR-0393, ADR-0460), and with a
round, only the views that read it (#5928 TB5)."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from jasper.active_speaker.answer_schemas import ANSWER_SCHEMAS
from jasper.active_speaker.diagnosis.view_catalog import CATALOG, PROG
from jasper.active_speaker.plan.programs import PURPOSES, available_presets, preset
from jasper.active_speaker.rounds.next_calls import round_calls
from jasper.active_speaker.takes.round_inputs import read_run_manifest, round_inputs, subject, with_records
from jasper.cli._refusal import _ROUND_DIR_HELP, EXIT_UNREADABLE, answer, stage
from jasper.cli.round_views._common import _ROUND_TOOL_ERRORS


def _purposes(program: str) -> set[str]:
    """The purposes whose views read a round of any preset of this program, by the
    rule the round's bookkeeping follows: a rear seat round is read by the room
    views too."""
    presets = (preset(name) for name in available_presets())
    return {program}.union(*(row.purposes for row in presets if row.purpose == program))


def _cmd_list(args: argparse.Namespace) -> int:
    wanted = _purposes(args.program) if args.program else set(PURPOSES)
    commands = [command for command, row in CATALOG.items() if wanted.intersection(row.programs or PURPOSES)]
    read: dict[str, Any] = {}
    if args.round_dir is not None:
        inputs = stage(EXIT_UNREADABLE, _ROUND_TOOL_ERRORS, round_inputs, Path(args.round_dir))
        manifest = with_records(inputs.session_dir, read_run_manifest(inputs), disclose=True)
        reading = {call["tool"] for call in round_calls(Path(args.round_dir), manifest, purposes=wanted)}
        commands, read = [command for command in commands if command in reading], subject(inputs)
    views = {command.removeprefix(f"{PROG} "): CATALOG[command].question
             for command in commands if command.startswith(f"{PROG} ")}
    return answer(args.command, schema=ANSWER_SCHEMAS[args.command], subject=read,
                  parameters={"program": args.program, "round": args.round_dir}, views=views,
                  line=f"view: {len(views)} view(s)")


def add_arguments(parser: argparse.ArgumentParser) -> None:
    """The list's own flags, on the ``view`` verb that answers with the list when given no view name."""
    parser.add_argument("--round", dest="round_dir", metavar="<round>",
                        help=f"only the views that read this round: {_ROUND_DIR_HELP}")
    parser.add_argument("--program", choices=PURPOSES, help="only the views this program's rounds can use")
    parser.set_defaults(func=_cmd_list)
