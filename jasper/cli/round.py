# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""List and show banked rounds, and apply or reset candidates."""
from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any, Collection, Sequence

from jasper.audio_measurement.evidence_reasons import REASON_UNREADABLE
from jasper.audio_measurement.household_mic import household_mic_path
from jasper.audio_routes.output_topology_store import topology_path
from jasper.active_speaker.answer_schemas import ANSWER_SCHEMAS
from jasper.active_speaker.measurement_programs import RUNNABLE_PROGRAMS
from jasper.active_speaker.state_paths import baseline_profile_state_path
from jasper.active_speaker.tuning_calls import ROUND
from jasper.active_speaker.wizard_client import (
    CSRF_PAGE_PATH, REASON_ANSWER_LOST, WizardClient, apply_by_fingerprint, error_of,
)

from ._refusal import (
    EXIT_OK as EXIT_OK,
    EXIT_REFUSED, EXIT_UNREADABLE, EXIT_WRITE_FAILED, NextCall, answer, failed, refuse_unreadable_paths,
)

PROG = ROUND
AUTHORITY_TIER = "mutating-with-gates (`apply`/`reset` write; `list`/`show` read)"
LOST_ANSWER_ADVICE = "the apply may have taken effect; read the live candidate before trying again"


class _RoundSubparser(argparse.ArgumentParser):
    def format_help(self) -> str:
        if self.prog.endswith(" reset"):
            from jasper.active_speaker.crossover_v2.refusal_copy import TIMING_RESET_NOTE  # lazy: help-only operator copy
            self.description = TIMING_RESET_NOTE
        return super().format_help()


def _wizard_failure(exit_code: int, reason: str, detail: dict, payload: Any) -> int:
    error = error_of(payload)
    fields = error if isinstance(error, dict) else {}
    return failed(
        exit_code, str(fields.get("code") or reason), {**detail, "error": error},
        code=fields.get("code"), next_action=fields.get("next_action"),
    )


def _cmd_apply(client: WizardClient, args: argparse.Namespace) -> int:
    result = apply_by_fingerprint(client, args.fingerprint)
    fingerprint = str(result["candidate_fingerprint"])
    if result["status"] == "applied":
        return answer("apply", schema=ANSWER_SCHEMAS[f"{PROG} apply"], subject={"candidate_id": fingerprint},
                      parameters={}, line=f"applied {fingerprint}", http=result["http"], outcome=result["outcome"])
    lost = result["reason"] == REASON_ANSWER_LOST
    return _wizard_failure(
        EXIT_UNREADABLE if lost else EXIT_WRITE_FAILED if result["status"] == "needs_attention" else EXIT_REFUSED,
        str(result["reason"]),
        {
            "refused_by": result["refused_by"],
            "expected_candidate_fingerprint":
                result["expected_candidate_fingerprint"],
            "candidate_fingerprint": fingerprint,
            "http": result["http"],
            "outcome": result["outcome"],
            **({"advice": LOST_ANSWER_ADVICE} if lost else {}),
        },
        result["payload"] if result["payload"] is not None
        else "refused before any request left this speaker",
    )


def _cmd_reset(client: WizardClient, args: argparse.Namespace) -> int:
    from jasper.active_speaker.baseline_profile import load_applied_baseline_profile_state  # lazy: reset-only state
    from jasper.active_speaker.candidate_bank import (  # lazy: reset-only bank
        CandidateBankRefusal, publish_authored_candidate,
    )
    from jasper.active_speaker.crossover_v2.prescription_document import (  # lazy: reset-only prescription stack imports NumPy
        PrescriptionDocumentRefused, judge_prescription_document, reset_prescription_document, saved_base,
    )
    from jasper.audio_measurement.bundles import BundleError  # lazy: reset-only bank writer

    try:
        base, applied = saved_base()
        corrections = applied.get("corrections") or {}
        trims_db = {role: values["gain_db"] for role, values in corrections.items()}
        document = reset_prescription_document(
            keep_timing=args.keep_timing, trims_db=trims_db, program=args.program,
        )
        candidate = judge_prescription_document(document, base=base, base_profile=applied)
        published = publish_authored_candidate(candidate)
    except PrescriptionDocumentRefused as exc:
        return failed(EXIT_UNREADABLE if exc.code == REASON_UNREADABLE else EXIT_REFUSED, exc.code,
                      exc.failure_detail(), code=exc.code)
    except (CandidateBankRefusal, BundleError, OSError, TypeError, ValueError) as exc:
        return failed(EXIT_UNREADABLE, "reset_compose_failed", str(exc))
    result = apply_by_fingerprint(client, published.fingerprint)
    fingerprint = str(result["candidate_fingerprint"])
    if result["status"] != "applied":
        return _wizard_failure(EXIT_WRITE_FAILED if result["status"] == "needs_attention" else EXIT_REFUSED,
                               str(result["reason"]),
                               {"candidate_fingerprint": fingerprint}, result.get("payload"))
    timing = (load_applied_baseline_profile_state() or {}).get("timing")
    return answer(
        "reset", schema=ANSWER_SCHEMAS[f"{PROG} reset"], subject={"candidate_id": fingerprint},
        parameters={"program": args.program, "keep_timing": args.keep_timing}, line=f"applied {fingerprint}",
        http=result["http"], outcome=result["outcome"], trims_db=trims_db,
        timing={"saved": timing is not None,
                "provenance": timing.get("provenance") if isinstance(timing, dict) else None},
    )


def _cmd_list(args: argparse.Namespace) -> int:
    from jasper.active_speaker.round_bank import list_rounds  # lazy: keeps the CLI parser numpy-free

    rows = list_rounds(program=args.program, limit=args.limit + 1)
    shown = rows[:args.limit]
    return answer("list", schema=ANSWER_SCHEMAS[f"{PROG} list"], subject={},
                  parameters={"program": args.program, "limit": args.limit},
                  line=f"{len(shown)} banked round(s)" + (f", newest {shown[0]['round_id']}" if shown else ""),
                  rounds=shown, truncated=len(rows) > args.limit)


def _cmd_show(args: argparse.Namespace) -> int:
    from jasper.active_speaker.crossover_v2.round_inputs import (  # lazy: keeps the CLI parser numpy-free
        ROUND_INPUT_ERRORS, RoundSetRefused, round_inputs, subject,
    )
    from jasper.active_speaker.round_bank import RoundBankError, show_round  # lazy: keeps the CLI parser numpy-free

    try:
        shown = show_round(args.round)
    except RoundBankError as exc:
        return failed(EXIT_UNREADABLE, exc.reason, str(exc), evidence=exc.evidence or None)
    except RoundSetRefused as exc:
        return failed(EXIT_REFUSED, exc.reason, exc.detail)
    except ROUND_INPUT_ERRORS as exc:
        return failed(EXIT_UNREADABLE, getattr(exc, "code", REASON_UNREADABLE), str(exc))
    takes = sum(len(group["takes"]) for group in shown["sets"])
    return answer("show", schema=ANSWER_SCHEMAS[f"{PROG} show"], subject=subject(round_inputs(Path(shown["round_dir"]))),
                  parameters={}, line=f"{shown['round_id']}: {len(shown['sets'])} set(s), {takes} take(s)", **shown)


def _connection_args(parser: argparse.ArgumentParser) -> None:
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
    sub = parser.add_subparsers(dest="command", required=True, parser_class=_RoundSubparser)
    apply = sub.add_parser("apply", help="apply the named banked candidate")
    _connection_args(apply)
    apply.add_argument("fingerprint", help="banked candidate fingerprint")
    apply.set_defaults(func=_cmd_apply)
    reset = sub.add_parser("reset", help="reset one program or all tuning")
    _connection_args(reset)
    reset.add_argument("--program", choices=RUNNABLE_PROGRAMS, help="reset only this program; omitted resets everything")
    reset.add_argument("--keep-timing", action="store_true", help="keep saved timing and its provenance (all tuning or speaker only)")
    reset.set_defaults(func=_cmd_reset)
    list_help = "List banked rounds, newest first: id, directory, program, result, sets and applied identity."
    listing = sub.add_parser("list", help=list_help, description=list_help)
    listing.add_argument("--program", choices=RUNNABLE_PROGRAMS, help="only rounds that count for this program")
    listing.add_argument("--limit", type=_limit, default=20, help="at most this many rounds (default 20)")
    listing.set_defaults(func=_cmd_list)
    show_help = "Show one round's sets and selected takes, by the ids every jts-tune view accepts."
    show = sub.add_parser("show", help=show_help, description=show_help)
    show.add_argument("round", metavar="<round-id|path>", help="a banked round id from list, or a round directory")
    show.set_defaults(func=_cmd_show)
    return parser


#: The speaker's local state the tuning CLIs read, each resolved at call time.
LOCAL_STATE_PATHS = (topology_path, baseline_profile_state_path, household_mic_path)

#: The verbs that read none of it: each only calls the speaker's web service.
NO_STATE_VERBS = ("apply",)


def refuse_unreadable_state(command: str, no_state: Collection[str] = (), *, next_call: NextCall | None = None) -> int | None:
    """The refusal exit code when this user cannot read the speaker's local state, else ``None``.

    The tuning CLIs call it at entry with their verb. A verb in ``no_state`` reads none of that state and is
    never refused.
    """
    if command in no_state:
        return None
    return refuse_unreadable_paths((resolve() for resolve in LOCAL_STATE_PATHS), next_call=next_call)


def main(argv: Sequence[str] | None = None, *, opener: Any | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "reset" and args.keep_timing and args.program not in (None, "speaker"):
        parser.error("--keep-timing requires resetting everything or --program speaker")
    if (refused := refuse_unreadable_state(args.command, NO_STATE_VERBS)) is not None:
        return refused
    if args.command in ("list", "show"):
        return int(args.func(args))
    client = WizardClient(
        host_header=args.hostname,
        base_url=args.base_url, csrf_page_path=CSRF_PAGE_PATH, opener=opener,
    )
    return int(args.func(client, args))


if __name__ == "__main__":
    raise SystemExit(main())
