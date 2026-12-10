# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""``jts-tune status``: where tuning stands and the calls to make next (ADR-0460)."""
from __future__ import annotations

import argparse
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any

from jasper.active_speaker.answer_schemas import ANSWER_SCHEMAS
from jasper.active_speaker.crossover_v2.round_inputs import subject
from jasper.active_speaker.measurement_programs import RUNNABLE_PROGRAMS
from jasper.active_speaker.round_view_artifacts import view_rows
from jasper.active_speaker.crossover_v2.refusal_copy import NEXT_CALLS
from jasper.active_speaker.tuning_calls import TUNE
from jasper.audio_measurement.evidence_reasons import REASON_UNREADABLE
from jasper.active_speaker.tuning_status import round_rows, round_status, speaker_status

from ._refusal import EXIT_OK, EXIT_UNREADABLE, answer, failed, help_from_rows
from .round_views._common import _ROUND_DIR_HELP, round_ref

VERB = "status"
#: ``--rounds`` lists this many rounds unless ``--limit`` says otherwise.
ROUNDS_LIMIT = 10


def _cmd_status(args: argparse.Namespace) -> int:
    """Writes nothing. A round it cannot find refuses as the views do; a round it finds but cannot read
    fully is a gap it reports."""
    parameters: dict[str, Any] = {"detail": args.detail}
    if args.rounds:
        limit = ROUNDS_LIMIT if args.limit is None else args.limit
        return answer("status", schema=ANSWER_SCHEMAS["status --rounds"], subject={},
                      parameters={"program": args.program, "limit": limit}, line="",
                      **round_rows(program=args.program, limit=limit))
    if args.round is not None:
        inputs, fields = round_status(Path(args.round), detail=args.detail)
        if inputs is None:
            gap = fields["context_error"]
            return failed(EXIT_UNREADABLE, REASON_UNREADABLE, gap.get("detail"), code=gap["reason"],
                          next_call=NEXT_CALLS.get(gap["reason"]))
        return answer("status", schema=ANSWER_SCHEMAS["status --round"], subject=subject(inputs),
                      parameters=parameters, line="", **fields)
    return answer("status", schema=ANSWER_SCHEMAS["status"], subject={}, parameters=parameters, line="",
                  **speaker_status(detail=args.detail))


def add_parser(sub: argparse._SubParsersAction, *, resolve_rounds: bool = True) -> None:
    round_type: Callable[[str], Any] = partial(round_ref, str) if resolve_rounds else str
    status = sub.add_parser(VERB, help="where tuning stands and the calls to make next; writes nothing")
    mode = status.add_mutually_exclusive_group()
    mode.add_argument("--round", metavar="DIR", type=round_type, help=f"read this round's evidence: {_ROUND_DIR_HELP}")
    mode.add_argument("--rounds", action="store_true", help="list the banked rounds, newest first")
    status.add_argument("--program", choices=RUNNABLE_PROGRAMS, help="with --rounds, only this program's rounds")
    status.add_argument("--limit", type=int, help=f"with --rounds, at most this many (default {ROUNDS_LIMIT})")
    status.add_argument("--detail", action="store_true", help="the full answer")
    status.set_defaults(func=_cmd_status, command=VERB)
    help_from_rows(status, view_rows(VERB, TUNE), codes=(EXIT_OK, EXIT_UNREADABLE), tune=True,
                   note="A round it cannot find refuses; a round it finds but cannot fully read shows as an "
                        "unavailable gap, with a reason code and its detail, in each section it feeds.")


def usage_error(args: argparse.Namespace) -> str | None:
    """The flags that do nothing in this mode, as a usage error; else ``None``."""
    if not args.rounds and (args.program is not None or args.limit is not None):
        return "--program and --limit need --rounds"
    if args.rounds and args.detail:
        return "--rounds has no --detail; status --round <id> --detail reads one round in full"
    return None

