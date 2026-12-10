# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""What every view here shares: the artifact table, the round reader, the
publisher, and the flags more than one subcommand takes.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any

from jasper.active_speaker import round_bank
from jasper.active_speaker.answer_schemas import ANSWER_SCHEMAS as ANSWER_SCHEMAS
from jasper.active_speaker.candidate_bank import CandidateBankRefusal, named_candidate_fingerprint
from jasper.active_speaker.round_view_artifacts import (
    PROG as PROG, ARTIFACT_BY_VIEW as ARTIFACT_BY_VIEW, CATALOG as CATALOG,
    view_rows as view_rows,
)
from jasper.active_speaker.crossover_v2.gate_sweep import DEFAULT_RUNGS_MS
from jasper.active_speaker.crossover_v2.refusal_copy import NEXT_CALLS
from jasper.active_speaker.crossover_v2.round_inputs import (
    RoundSetRefused as RoundSetRefused, SetTakes as SetTakes, read_run_manifest as read_run_manifest,
    resolve_set as resolve_set, ROUND_INPUT_ERRORS,
    default_out as default_out, set_artifact_name as set_artifact_name, set_view_out as set_view_out,
    round_artifact_dir as round_artifact_dir, subject as subject,
    RoundViewsError, named_set_id, named_take_id, round_inputs,
)
from jasper.audio_measurement.evidence_reasons import (
    REASON_REFUSED as REASON_REFUSED,
    REASON_UNREADABLE as REASON_UNREADABLE,
    REASON_UNWRITABLE as REASON_UNWRITABLE,
)
from jasper.cli._refusal import (
    answer as answer,
    ArgumentRefused,
    EXIT_REFUSED,
    EXIT_UNREADABLE,
    EXIT_WRITE_FAILED,
    failed,
    stage,
)
from jasper.cli._report import write_report
from jasper.platform.id_prefix import ID_AMBIGUOUS

_ROUND_TOOL_ERRORS = ROUND_INPUT_ERRORS

#: What every round-directory positional takes, said once. Both shapes: the
#: live one is what a round leaves on the speaker, the banked one is what the
#: bank made of it, named by its id or its directory.
_ROUND_DIR_HELP = "a banked round id or directory, or a live session bundle"

#: What the usage line calls a directory positional, so ``--help`` reads as
#: the shape to type rather than as this module's own parameter names.
_ROUND_DIR_METAVAR = "<round-dir>"
_BUNDLE_DIR_METAVAR = "<bundle-dir>"

#: Every argument, by dest, that names a round; ``add_parser`` lets each take
#: a banked round id through :func:`round_ref`.
ROUND_ARGUMENTS = frozenset({
    "round_dir", "round_dirs", "baseline_dir", "target_dir", "bundle_dir",
    "source_a", "source_b", "before", "after", "far_round", "close_round",
})


def round_ref(convert: Callable[[str], Any], value: str) -> Any:
    """``value`` as ``convert`` reads it, a banked round id first swapped for
    its directory. A ref that names nothing passes as typed, so the view says
    what it could not read; an id that is also another path, or a start of
    several ids, is a usage error that names them."""
    try:
        return convert(str(round_bank.resolve_round(value)))
    except round_bank.RoundBankError as exc:
        if exc.reason in (round_bank.REASON_ROUND_AMBIGUOUS, ID_AMBIGUOUS):
            raise ArgumentRefused(exc.reason, str(exc), evidence=exc.evidence,
                                  next_call=NEXT_CALLS[round_bank.REASON_ROUND_NOT_FOUND]) from exc
        return convert(value)


#: Each argument that names a set or a take by its id, and the arguments naming its round, the first given first.
_ID_ARGUMENTS = {
    "set": ("round_dir", "round_dirs", "bundle_dir"), "incumbent": ("round_dir",),
    "take": ("round_dir", "bundle_dir"), "a_set": ("source_a",), "a_take": ("source_a",),
    "b_set": ("source_b", "source_a"), "b_take": ("source_b", "source_a"),
}
_TAKE_ARGUMENTS = frozenset({"take", "a_take", "b_take"})


def expand_ids(args: argparse.Namespace) -> int | None:
    """Swap each typed unique start of a set, take or tune id in ``args`` for its full id, in place (ADR-0460
    §5). An ambiguous start refuses with its matches: the refusal's exit code, else ``None``. A start that names
    nothing, or a round with no manifest, passes as typed, for the view to refuse."""
    for dest, rounds in _ID_ARGUMENTS.items():
        typed = getattr(args, dest, None)
        where = next((value for name in rounds if (value := getattr(args, name, None))), None)
        if not isinstance(typed, str) or where is None:
            continue
        try:
            inputs = round_inputs(Path(where[0] if isinstance(where, list) else where))
            setattr(args, dest, (named_take_id if dest in _TAKE_ARGUMENTS else named_set_id)(inputs, typed))
        except RoundSetRefused as refusal:
            if refusal.reason == ID_AMBIGUOUS:
                raise
        except _ROUND_TOOL_ERRORS:
            pass
    if isinstance(candidate := getattr(args, "candidate", None), str):
        try:
            args.candidate = named_candidate_fingerprint(candidate)
        except CandidateBankRefusal as refusal:
            if refusal.code == ID_AMBIGUOUS:
                return failed(EXIT_REFUSED, ID_AMBIGUOUS, refusal.detail, evidence=refusal.evidence)
    return None


#: The named ``reason`` each failing stage publishes. The bucket is the STAGE,
#: never the exception type — one ``RoundViewsError`` is raised both for a
#: round that could not be read and for a view that declined one, so a
#: type-based split answers the operator's "where do I go" wrong.

_REASON_BY_CODE = {
    EXIT_REFUSED: REASON_REFUSED,
    EXIT_UNREADABLE: REASON_UNREADABLE,
    EXIT_WRITE_FAILED: REASON_UNWRITABLE,
}


def _write(
    payload: Mapping[str, Any], out: str | Path | None, default_path: Path, *, schema: str,
    make_parents: bool = False,
) -> Path:
    """Publish one view under the schema its answer carries; only filesystem
    errors become write refusals."""

    return stage(
        EXIT_WRITE_FAILED, (OSError,), write_report, {**payload, "schema": schema}, out, default_path,
        make_parents=make_parents,
    )


def resolve_set_take(
    round_dir: Path, set_id: str | None, take: str | None, role: str | None,
) -> tuple[dict[str, Any], str, str, Mapping[str, Any]]:
    """One take of a set: the subject naming it, its id, ``role`` or else the
    response the set measured, and the take read with its record."""
    inputs = round_inputs(round_dir)
    # A named take the run did not keep refuses with its record's verdict (#6067).
    selected = resolve_set(inputs, set_id, take=take).with_records(inputs.session_dir, every_take=take is not None)
    take_id = selected.take_id(take)
    joined = next(one for one in selected.takes if one["take_id"] == take_id)
    return subject(inputs, selected, take_ids=[take_id]), take_id, role or selected.role, joined


def calibration_id(calibration: Mapping[str, Any] | None) -> str | None:
    """The microphone calibration a capture was read through, when one was applied."""
    return calibration.get("calibration_id") if calibration and calibration.get("applied") else None


def omitted_note(omitted: Iterable[Mapping[str, str]]) -> str:
    """The human line's tail naming each take a view left out, when any was."""
    ids = [entry["capture_id"] for entry in omitted]
    return f" ({len(ids)} omitted: {', '.join(ids)})" if ids else ""


def refused_by_name(
    reason: str, detail: Mapping[str, Any] | str, *, code: int = EXIT_REFUSED
) -> int:
    """An instrument that refuses BY NAME publishes its own name and its
    evidence here — fields, or a sentence — never this tool's stage bucket."""
    return failed(code, reason, detail)


def resolved_out(round_dir: Path, artifact: str, set_id: str | None = None) -> Path:
    """Where a view lands beside a round it read WITHOUT the round resolver.

    A round the resolver cannot place still gets its artifact, beside itself.
    """
    try:
        return default_out(round_inputs(round_dir), round_dir, artifact, set_id)
    except RoundViewsError:
        return round_dir / set_artifact_name(artifact, set_id)


def add_set_argument(
    parser: argparse.ArgumentParser, *, name: str = "--set", required: bool = False,
    take: bool = False,
) -> None:
    flag = name.removesuffix("set") + "take"
    parser.add_argument(name, required=required, help="set in the run manifest; optional for a one-set round"
                                                      + (f" and with {flag}" if take else ""))
    if take:
        parser.add_argument(flag, help=f"selected take, which names its set (a take two sets hold needs {name}); "
                                       "default: the set's unique on-axis take")


def add_rungs_ms_argument(
    parser: argparse.ArgumentParser, *, flag: str = "--rungs-ms",
    dest: str | None = None, repeatable: bool = False,
) -> None:
    """The gate ladder flag, so the shipped ladder has one owner.

    ``repeatable=True`` defaults to ``None``, never the shipped rungs: an
    argparse ``append`` over a non-empty default ADDS to it, not replaces it.
    """
    shipped = " ".join(f"{r:g}" for r in DEFAULT_RUNGS_MS)
    if repeatable:
        parser.add_argument(
            flag, type=float, action="append", default=None, dest=dest,
            metavar="MS",
            help=f"one rung in ms, repeatable; replaces the ladder ({shipped})",
        )
        return
    parser.add_argument(
        flag, type=float, nargs="+", default=list(DEFAULT_RUNGS_MS), dest=dest,
        metavar="MS", help=f"gate ladder, in milliseconds (default: {shipped})",
    )

