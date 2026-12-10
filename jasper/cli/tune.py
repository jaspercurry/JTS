# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""``jts-tune``: the one tuning program an agent calls (ADR-0460)."""

from __future__ import annotations

import argparse
import sys
from types import ModuleType
from typing import NoReturn, Sequence

from jasper.active_speaker.tuning_calls import TUNE
from jasper.cli._refusal import (
    EXIT_UNREADABLE, ArgumentRefused, failed, refuse_unreadable, refuse_unreadable_state, tune_answers,
)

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


#: Each verb in ``--help``'s order: the module group that builds and runs it, and its ``--help`` line, which
#: this table owns. A call imports only its own verb's group: most groups import the numeric stack (#6400).
_VERBS = {
    "status": ("status", "where tuning stands and the calls to make next; writes nothing"),
    "view": ("view", "the analysis views; with no name, the list of them"),
    "schema": ("document", "what a prescription document may write; with a section, its fields and bounds"),
    "check": ("document", "judge every section of a document; --preview predicts it"),
    "save": ("document", "judge, prove and bank one tune"),
    "fit": ("fit", "fit a stage's filters to a brief; the answer prints the whole brief it used"),
    "plan": ("run", "the runs this speaker can measure; with a run, its preflight and price. Plays nothing."),
    "measure": ("run", "start a run; it returns at once, except an arm run, which returns when it ends"),
    "wait": ("run", "wait until the run needs the person or ends, or the timeout passes; then say which"),
    "facts": ("facts", "a banked round's measured facts, one stage at a time"),
    "apply": ("apply", "load a banked tune on the speaker, reset one stage, or undo the last apply"),
    "setup": ("setup", "first-time steps: the microphone's calibration, the rig geometry, and what Save to "
                       "speaker applies"),
    "note": ("note", "append one line to the speaker's notes, for the next session; status shows the last ones"),
    "docs": ("docs", "list the tuning Skill's pages, or print one; reads no speaker state"),
}
#: The groups whose parsers resolve a round id.
_RESOLVES_ROUNDS = frozenset({"status", "view", "document", "fit", "facts"})


def _group(name: str) -> ModuleType:
    if name == "status":
        from jasper.cli import tune_status  # lazy: import cost
        return tune_status
    if name == "view":
        from jasper.cli import round_views  # lazy: import cost
        return round_views
    if name == "document":
        from jasper.cli import tune_document  # lazy: import cost
        return tune_document
    if name == "fit":
        from jasper.cli import tune_fit  # lazy: import cost
        return tune_fit
    if name == "run":
        from jasper.cli import tune_run  # lazy: import cost
        return tune_run
    if name == "facts":
        from jasper.cli import tune_facts  # lazy: import cost
        return tune_facts
    if name == "apply":
        from jasper.cli import tune_apply  # lazy: import cost
        return tune_apply
    if name == "setup":
        from jasper.cli import tune_setup  # lazy: import cost
        return tune_setup
    if name == "note":
        from jasper.cli import tune_note  # lazy: import cost
        return tune_note
    from jasper.cli import tune_docs  # lazy: import cost
    return tune_docs


def build_parser(*, resolve_rounds: bool = True, only: str | None = None) -> argparse.ArgumentParser:
    """Every verb's parser; with ``only``, that verb's group alone, and each other verb listed by name."""
    parser = _Parser(prog=TUNE, description="The speaker tuning program: `status` says where tuning stands; `view` reads measured rounds; `schema`, `check` and `save` write a prescription document; `fit` fits room filters to a brief; `plan`, `measure` and `wait` run a measurement; `apply` loads a tune.")
    sub = parser.add_subparsers(dest="verb", required=True)
    wanted = _VERBS[only][0] if only in _VERBS else None
    for verb, (group, line) in _VERBS.items():
        if verb in sub.choices:
            continue
        if only is None or group == wanted:
            module = _group(group)
            add = getattr(module, "add_parsers", None) or module.add_parser
            if group in _RESOLVES_ROUNDS:
                add(sub, resolve_rounds=resolve_rounds)
            else:
                add(sub)
        else:
            sub.add_parser(verb, help=line)
    for choice in sub._choices_actions:
        choice.help = _VERBS[choice.dest][1]
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    with tune_answers():
        return _main(argv)


def _main(argv: Sequence[str] | None) -> int:
    words = sys.argv[1:] if argv is None else list(argv)
    only = next((word for word in words if not word.startswith("-")), "")
    # Resolving a round id reads the round store, which faults for a user the
    # speaker's state is closed to: the guard runs before that parse.
    parser = build_parser(resolve_rounds=False, only=only)
    args = parser.parse_args(argv)
    group = _VERBS[args.verb][0]
    module = _group(group)
    if (usage_error := getattr(module, "usage_error", None)) is not None and (usage := usage_error(args)):
        parser.error(usage)
    if group == "apply" and args.keep_timing and args.reset not in module.TIMED_RESETS:
        parser.error("--keep-timing needs --reset speaker or --reset all")
    again = ((TUNE, *words), "runs the same call as root")
    if (refused := refuse_unreadable_state(args.command, getattr(module, "NO_STATE_VERBS", ()), next_call=again)) is not None:
        return refused
    try:
        args = build_parser(only=only).parse_args(argv)
    except PermissionError as exc:
        return refuse_unreadable(exc, next_call=again)
    if group in ("status", "setup", "note", "docs"):
        return int(args.func(args))
    return int(_group("document" if group == "fit" else group).run(args))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
