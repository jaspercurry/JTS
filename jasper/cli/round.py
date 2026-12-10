# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""List banked rounds."""
from __future__ import annotations

import argparse
from typing import Collection, Sequence

from jasper.audio_measurement.household_mic import household_mic_path
from jasper.audio_routes.output_topology_store import topology_path
from jasper.active_speaker.answer_schemas import ANSWER_SCHEMAS
from jasper.active_speaker.measurement_programs import RUNNABLE_PROGRAMS
from jasper.active_speaker.state_paths import baseline_profile_state_path
from jasper.active_speaker.tuning_calls import ROUND

from ._refusal import (
    EXIT_OK as EXIT_OK,
    NextCall, answer, refuse_unreadable_paths,
)

PROG = ROUND
AUTHORITY_TIER = "advisory (`list` reads)"


def _cmd_list(args: argparse.Namespace) -> int:
    from jasper.active_speaker.round_bank import list_rounds  # lazy: keeps the CLI parser numpy-free

    rows = list_rounds(program=args.program, limit=args.limit + 1)
    shown = rows[:args.limit]
    return answer("list", schema=ANSWER_SCHEMAS[f"{PROG} list"], subject={},
                  parameters={"program": args.program, "limit": args.limit},
                  line=f"{len(shown)} banked round(s)" + (f", newest {shown[0]['round_id']}" if shown else ""),
                  rounds=shown, truncated=len(rows) > args.limit)


def connection_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--hostname", help="Host header override (default: derived from --base-url)",
    )
    parser.add_argument("--base-url", default="http://127.0.0.1", help="wizard address")


def _limit(value: str) -> int:
    result = int(value)
    if result < 1:
        raise argparse.ArgumentTypeError("limit must be at least 1")
    return result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=PROG, description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    list_help = "List banked rounds, newest first: id, directory, program, result, sets and applied identity."
    listing = sub.add_parser("list", help=list_help, description=list_help)
    listing.add_argument("--program", choices=RUNNABLE_PROGRAMS, help="only rounds that count for this program")
    listing.add_argument("--limit", type=_limit, default=20, help="at most this many rounds (default 20)")
    listing.set_defaults(func=_cmd_list)
    return parser


#: The speaker's local state the tuning CLIs read, each resolved at call time.
LOCAL_STATE_PATHS = (topology_path, baseline_profile_state_path, household_mic_path)


def refuse_unreadable_state(command: str, no_state: Collection[str] = (), *, next_call: NextCall | None = None) -> int | None:
    """The refusal exit code when this user cannot read the speaker's local state, else ``None``.

    The tuning CLIs call it at entry with their verb. A verb in ``no_state`` reads none of that state and is
    never refused.
    """
    if command in no_state:
        return None
    return refuse_unreadable_paths((resolve() for resolve in LOCAL_STATE_PATHS), next_call=next_call)


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if (refused := refuse_unreadable_state(args.command)) is not None:
        return refused
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
