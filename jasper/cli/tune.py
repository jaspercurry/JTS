# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""``jts-tune``: the one tuning program an agent calls (ADR-0460)."""

from __future__ import annotations

import argparse
import sys
from typing import NoReturn, Sequence

from jasper.active_speaker.tuning_calls import TUNE
from jasper.cli import (
    round_views, tune_apply, tune_docs, tune_document, tune_facts, tune_fit, tune_note, tune_run, tune_setup,
    tune_status,
)
from jasper.cli._refusal import EXIT_UNREADABLE, ArgumentRefused, failed, refuse_unreadable, tune_answers
from jasper.cli.round import refuse_unreadable_state

AUTHORITY_TIER = ("mutating-with-gates (`status`, `view`, `schema`, `check`, `fit` and `plan` read; the analysis "
                  "views save artifacts and `fit --out` a document; `save` banks a tune; `measure` plays a run and "
                  "may move the arm; `wait` confirms placements, stops runs and banks rounds; `apply` loads a tune "
                  "on the speaker; `setup geometry set` and `setup mic fetch|upload` store a setup fact; `note` "
                  "appends a note)")


class _Parser(argparse.ArgumentParser):
    """A usage error, and an argument's refusal by name, answer on stdout as a refusal; its sub-parsers share it."""

    def parse_args(self, args: Sequence[str] | None = None, namespace: None = None) -> argparse.Namespace:  # type: ignore[override]
        parsed, extras = self.parse_known_args(args, namespace)
        if extras:
            # argparse reports a sub-parser's unknown flags here, so the help named is the deepest verb's.
            verbs = dict.fromkeys(name for dest in ("verb", "setup_part", "setup_verb", "command") if (name := getattr(parsed, dest, None)))
            self._refuse(f"unrecognized arguments: {' '.join(extras)}", (self.prog, *verbs))
        return parsed

    def error(self, message: str) -> NoReturn:
        # argparse raises the ArgumentError it reports here from inside the type's own error.
        cause = getattr(sys.exc_info()[1], "__context__", None)
        if isinstance(cause, ArgumentRefused):
            failed(EXIT_UNREADABLE, cause.reason, cause.detail, evidence=cause.evidence, next_call=cause.next_call)
            self.exit(EXIT_UNREADABLE)
        self._refuse(message, self.prog.split())

    def _refuse(self, message: str, words: Sequence[str]) -> NoReturn:
        failed(EXIT_UNREADABLE, "usage", message, next_call=((*words, "--help"), "shows what it takes"))
        self.exit(EXIT_UNREADABLE)


def build_parser(*, resolve_rounds: bool = True) -> argparse.ArgumentParser:
    parser = _Parser(prog=TUNE, description="The speaker tuning program: `status` says where tuning stands; `view` reads measured rounds; `schema`, `check` and `save` write a prescription document; `fit` fits room filters to a brief; `plan`, `measure` and `wait` run a measurement; `apply` loads a tune.")
    sub = parser.add_subparsers(dest="verb", required=True)
    tune_status.add_parser(sub, resolve_rounds=resolve_rounds)
    round_views.add_parser(sub, resolve_rounds=resolve_rounds)
    tune_document.add_parsers(sub, resolve_rounds=resolve_rounds)
    tune_fit.add_parsers(sub, resolve_rounds=resolve_rounds)
    tune_run.add_parsers(sub)
    tune_facts.add_parser(sub, resolve_rounds=resolve_rounds)
    tune_apply.add_parsers(sub)
    tune_setup.add_parser(sub)
    tune_note.add_parser(sub)
    tune_docs.add_parser(sub)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    with tune_answers():
        return _main(argv)


def _main(argv: Sequence[str] | None) -> int:
    # Resolving a round id reads the round store, which faults for a user the
    # speaker's state is closed to: the guard runs before that parse.
    parser = build_parser(resolve_rounds=False)
    args = parser.parse_args(argv)
    if args.verb in tune_document.VERBS and (usage := tune_document.usage_error(args)):
        parser.error(usage)
    if args.verb == tune_status.VERB and (usage := tune_status.usage_error(args)):
        parser.error(usage)
    if args.verb in tune_apply.VERBS and args.keep_timing and args.reset not in tune_apply.TIMED_RESETS:
        parser.error("--keep-timing needs --reset speaker or --reset all")
    again = ((TUNE, *(sys.argv[1:] if argv is None else argv)), "runs the same call as root")
    if (refused := refuse_unreadable_state(args.command, (*round_views.NO_STATE_VERBS, *tune_run.NO_STATE_VERBS, *tune_setup.NO_STATE_VERBS, *tune_docs.NO_STATE_VERBS), next_call=again)) is not None:
        return refused
    try:
        args = build_parser().parse_args(argv)
    except PermissionError as exc:
        return refuse_unreadable(exc, next_call=again)
    if args.verb in (tune_status.VERB, tune_setup.VERB, tune_note.VERB, tune_docs.VERB):
        return int(args.func(args))
    if args.verb in (*tune_document.VERBS, *tune_fit.VERBS):
        return tune_document.run(args)
    if args.verb == tune_facts.VERB:
        return tune_facts.run(args)
    if args.verb in tune_apply.VERBS:
        return tune_apply.run(args)
    return tune_run.run(args) if args.verb in tune_run.VERBS else round_views.run(args)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
