# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Read measured evidence and write the registered round views: ``jts-tune view`` (ADR-0237, ADR-0460)."""

from __future__ import annotations

import argparse
from typing import Any
from functools import partial
from importlib import import_module
from pathlib import Path

from jasper.active_speaker.crossover_v2.round_inputs import round_inputs
from jasper.active_speaker.tuning_calls import TUNE
from jasper.audio_measurement.evidence_reasons import SET_REQUIRED, EvidenceUnavailable
from jasper.platform.id_prefix import ID_AMBIGUOUS
from jasper.cli._report import output_path
from jasper.cli._refusal import (
    EXIT_OK,
    EXIT_REFUSED,
    EXIT_UNREADABLE,
    EXIT_WRITE_FAILED,
    NextCall,
    StageFailed,
    exit_codes_help,
    failed,
    help_from_rows,
)

from ._common import (
    ARTIFACT_BY_VIEW,
    PROG,
    ROUND_ARGUMENTS,
    RoundSetRefused,
    REASON_REFUSED,
    REASON_UNREADABLE,
    REASON_UNWRITABLE,
    _REASON_BY_CODE,
    _ROUND_TOOL_ERRORS,
    add_rungs_ms_argument,
    default_out,
    expand_ids,
    refused_by_name,
    round_ref,
    view_rows,
)
from .catalog import add_arguments as add_list_arguments
from jasper.active_speaker.round_bookkeeping import run_bookkeeping as run_bookkeeping

__all__ = [
    "ARTIFACT_BY_VIEW",
    "EXIT_OK",
    "EXIT_REFUSED",
    "EXIT_UNREADABLE",
    "EXIT_WRITE_FAILED",
    "NO_STATE_VERBS",
    "PROG",
    "REASON_REFUSED",
    "REASON_UNREADABLE",
    "REASON_UNWRITABLE",
    "add_parser",
    "add_rungs_ms_argument",
    "default_out",
    "run",
]

#: The view families, in the order their subcommands are offered.
_FAMILIES = tuple(import_module(f".{name}", __name__) for name in (
    "repeat", "candidates", "directivity", "sweeps", "impulse", "compare",
    "frequency", "distortion", "dsp_replay", "classify_features",
    "delay", "room", "room_grade", "bass", "bass_alignment", "nearfield",
    "rear_fit",
))

#: The calls that read none of the speaker's local state: the list reads the catalog, and the two
#: renders read the files they are given.
NO_STATE_VERBS = ("view", "dsp-replay", "dsp-levels")


#: A view's round, named as every other verb names a round: ``--round``; a second round ``--b-round``.
_ROUND_FLAGS = {"round_dir": "--round", "bundle_dir": "--round", "round_dirs": "--round", "source_a": "--round",
                "source_b": "--b-round"}


class _RoundFlags(argparse.ArgumentParser):
    """A view's parser: a family's round positional is taken as its flag."""

    def add_argument(self, *names: Any, **kwargs: Any) -> argparse.Action:
        if len(names) == 1 and (flag := _ROUND_FLAGS.get(names[0])):
            required = kwargs.get("nargs") != "?"
            if not required:
                del kwargs["nargs"]
            return super().add_argument(flag, dest=names[0], required=required, **kwargs)
        return super().add_argument(*names, **kwargs)


def add_parser(sub: argparse._SubParsersAction, *, resolve_rounds: bool = True) -> None:
    """The ``view`` verb: each view by name, and with no name the list of them."""
    parser = sub.add_parser(
        "view", help="the analysis views; with no name, the list of them",
        description=(
            "Read measured round evidence. With no name, list each view with the\n"
            "question it answers; --round keeps the views that read that round. Each\n"
            "view's --help adds when not to use it, an example and its exit codes.\n"
            "Answers use stdout; detailed reports use files."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "EXAMPLES\n"
            f"  {PROG} --round <round-dir>\n"
            f"  {PROG} directivity --help\n"
            "\n"
            "ANSWER\n"
            "  One JSON document: \"view\"; \"schema\", the answer version its\n"
            "  artifact also carries; \"subject\", the round, set, take and\n"
            "  candidate ids it read (\"rounds\" lists one per round for a view\n"
            "  that compares rounds); \"parameters\", the analysis settings it\n"
            "  used; \"out\" and \"bytes\" for its artifact; then its own fields.\n"
            "  A set, take or tune is named by its id or a unique start of it:\n"
            "  --set, --take, or --<side>-take where a view reads two (jts-tune\n"
            "  facts lists them).\n"
            "\n"
            f"{exit_codes_help(tune=True)}"
        ),
    )
    add_list_arguments(parser)
    views = parser.add_subparsers(dest="command", metavar="<name>", 
                                  parser_class=type("_ViewParser", (_RoundFlags, type(parser)), {}))
    parser.set_defaults(command="view")

    for family in _FAMILIES:
        family.add_parser(views)

    for choice in views._choices_actions:
        if rows := view_rows(choice.dest):
            every = any(not row.programs for row in rows.values())
            programs = "all" if every else "/".join(dict.fromkeys(p for row in rows.values() for p in row.programs))
            choice.help = f"[{programs}] {choice.help}"
            writes = any(row.artifact for row in rows.values())
            help_from_rows(views.choices[choice.dest], rows,
                           codes=(EXIT_OK, EXIT_REFUSED, EXIT_UNREADABLE, *((EXIT_WRITE_FAILED,) if writes else ())), tune=True)

    for child in (parser, *views.choices.values()):
        child.allow_abbrev = False
        for action in child._actions:
            if "--out" in action.option_strings:
                action.type = output_path
            elif resolve_rounds and action.dest in ROUND_ARGUMENTS:
                action.type = partial(round_ref, action.type if callable(action.type) else str)


#: The refusals that the round's own sets and takes answer.
_SHOWS_THE_ROUND = frozenset({SET_REQUIRED, ID_AMBIGUOUS, "round_set_unknown", "round_take_unknown",
                              "round_take_selection_required"})


def _show_round(args: argparse.Namespace) -> NextCall | None:
    """The call that lists the sets and takes of the one banked round ``args`` names."""
    rounds = [value for dest in sorted(ROUND_ARGUMENTS) if isinstance(value := getattr(args, dest, None), (str, Path))]
    if len(rounds) != 1 or not round_inputs(path := Path(rounds[0])).banked:
        return None
    return (TUNE, "facts", "--round", path.name), "lists this round's sets and takes"


def run(args: argparse.Namespace) -> int:
    """One parsed view call, each failure under the exit code its stage owns."""
    try:
        if (refused := expand_ids(args)) is not None:
            return refused
        return int(args.func(args))
    except RoundSetRefused as refusal:
        shown = _show_round(args) if refusal.reason in _SHOWS_THE_ROUND else None
        return failed(EXIT_REFUSED, refusal.reason, refusal.detail, next_call=shown)
    except StageFailed as staged:
        return failed(staged.code, _REASON_BY_CODE[staged.code], str(staged), code=getattr(staged.__cause__, "code", None))
    except EvidenceUnavailable as refusal:
        # Its own reason, never this tool's stage bucket.
        return refused_by_name(refusal.reason, refusal.detail)
    except _ROUND_TOOL_ERRORS as exc:
        # What no stage claimed: the round READ, and the view then declined to
        # grade it. That is the refusal exit, not an unreadable one.
        return failed(EXIT_REFUSED, REASON_REFUSED, str(exc))
