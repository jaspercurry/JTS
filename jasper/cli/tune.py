# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""``jts-tune``: the one tuning program an agent calls (ADR-0460)."""

from __future__ import annotations

import argparse
import sys
from typing import Sequence

from jasper.active_speaker.tuning_handoff import TUNE
from jasper.cli import round_views
from jasper.cli._refusal import refuse_unreadable
from jasper.cli.round import refuse_unreadable_state

AUTHORITY_TIER = "advisory (`view` reads rounds; the analysis views save artifacts)"


def build_parser(*, resolve_rounds: bool = True) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=TUNE, description="The speaker tuning program: `view` reads measured rounds.")
    sub = parser.add_subparsers(dest="verb", required=True)
    round_views.add_parser(sub, resolve_rounds=resolve_rounds)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    # Resolving a round id reads the round store, which faults for a user the
    # speaker's state is closed to: the guard runs before that parse.
    args = build_parser(resolve_rounds=False).parse_args(argv)
    if (refused := refuse_unreadable_state(args.command, round_views.NO_STATE_VERBS)) is not None:
        return refused
    try:
        args = build_parser().parse_args(argv)
    except PermissionError as exc:
        return refuse_unreadable(exc)
    return round_views.run(args)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
