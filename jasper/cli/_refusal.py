# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The tuning CLIs' shared source reader, exit-code rule, its output, and the
``--help`` they render from their catalog rows (ADR-0393).

A failure is an output, not an error, and there are three of them: the
instrument REFUSED a round it could read, the input was UNREADABLE, or the
result was UNWRITABLE. The machine-readable record goes to stdout, one
sentence goes to stderr, and the exit code says which of the three it was,
because that is what tells an operator where to go. The refusal record's own
fields and each tool's ``--help`` are the reference.

Every tool in the runbook's tool menu takes its codes from here; a tool whose
own failures are finer-grained than three says so in its ``reason`` slug,
never by numbering them itself.
"""
from __future__ import annotations

import argparse
import json
import sys
import textwrap
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Collection, Iterable, Iterator, Mapping, Sequence, TypeVar

from jasper.active_speaker import round_bank
from jasper.active_speaker.crossover_v2.refusal_copy import NEXT_CALLS
from jasper.active_speaker.state_paths import baseline_profile_state_path
from jasper.active_speaker.tuning_calls import TUNE, program_call
from jasper.active_speaker.wizard_client import error_of
from jasper.audio_measurement.household_mic import household_mic_path
from jasper.audio_routes.output_topology_store import topology_path
from jasper.platform.id_prefix import ID_AMBIGUOUS

from ._report import render_report

if TYPE_CHECKING:  # type only: the catalog loads NumPy (ADR-0393)
    from jasper.active_speaker.round_view_artifacts import CatalogRow

_T = TypeVar("_T")

EXIT_OK = 0
EXIT_REFUSED = 1
EXIT_UNREADABLE = 2
EXIT_WRITE_FAILED = 3

#: What each code tells the caller; a tool's ``--help`` lists them from here.
EXIT_MEANINGS = {
    EXIT_OK: "the answer",
    EXIT_REFUSED: "it read its input and cannot grade it; the reason names why",
    EXIT_UNREADABLE: "it cannot read its input, malformed input included",
    EXIT_WRITE_FAILED: "it did the work, but cannot write its artifact",
}

#: The word each failing code publishes as ``status``: callers name the CODE
#: and this picks the word, so the two can never disagree.
STATUS_BY_CODE = {
    EXIT_REFUSED: "refused",
    EXIT_UNREADABLE: "unreadable",
    EXIT_WRITE_FAILED: "unwritable",
}


def exit_codes_help(codes: Sequence[int] = tuple(EXIT_MEANINGS), *, tune: bool = False) -> str:
    """The ``EXIT CODES`` block of a ``--help``, each failure under the ``status`` its record carries;
    ``tune`` words it as ``jts-tune`` answers (:func:`tune_answers`)."""
    failing = [code for code in codes if code in STATUS_BY_CODE]
    return "\n".join((
        "EXIT CODES",
        *(f"  {code}  {STATUS_BY_CODE[code] + ': ' if code in failing else ''}{EXIT_MEANINGS[code]}"
          for code in codes),
        *([f'  a failure prints "<status> (<reason>): <detail>" on stderr and the\n'
           f'  same record as JSON on stdout, {_NEXT_HELP[tune]}'] if failing else []),
    ))


#: True while ``jts-tune`` answers: a refusal names its facts and the next call, never a web page (ADR-0460 §6).
#: Remove it when ``jts-tune`` is the only program on this envelope (plan #6400, slice C6).
_TUNE_ANSWER: ContextVar[bool] = ContextVar("tune_answer", default=False)
_NEXT_HELP = {False: 'with a "next_action" when its code\n  has one',
              True: 'with "evidence", the facts it read,\n  and "next", the call to make next'}

#: A call's program and words, and why to make it; only the tuning speller spells it (``program_call``).
NextCall = tuple[Sequence[str], str]
#: One next call, or a list of them when the refusal offers each.
NextCalls = NextCall | list[NextCall]


@contextmanager
def tune_answers() -> Iterator[None]:
    """Answer each refusal inside as ``jts-tune``'s (ADR-0460 §6)."""
    token = _TUNE_ANSWER.set(True)
    try:
        yield
    finally:
        _TUNE_ANSWER.reset(token)


class ArgumentRefused(argparse.ArgumentTypeError):
    """An argument type's refusal by name: argparse prints its sentence as usage, and ``jts-tune`` answers
    its reason, its evidence and the next call."""

    def __init__(self, reason: str, detail: str, *, evidence: Mapping[str, Any], next_call: NextCall) -> None:
        super().__init__(detail)
        self.reason, self.detail, self.evidence, self.next_call = reason, detail, dict(evidence), next_call


#: What every round-directory positional takes, said once. Both shapes: the
#: live one is what a round leaves on the speaker, the banked one is what the
#: bank made of it, named by its id or its directory.
_ROUND_DIR_HELP = "a banked round id or directory, or a live session bundle"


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


#: argparse wraps its own help at 78 columns on an 80-column terminal; a verb's rendered text matches it.
_HELP_WIDTH = 78


def help_from_rows(
    parser: argparse.ArgumentParser, rows: Mapping[str, CatalogRow], *,
    codes: Sequence[int] = tuple(EXIT_MEANINGS), note: str = "", tune: bool = False,
) -> None:
    """A verb's ``--help`` from its catalog rows (ADR-0393): each mode's question and
    when not to use it, its example, and the exit ``codes`` it returns.

    ``note`` says what the shared words leave out for this verb.
    """
    modes = []
    for command, row in rows.items():
        mode = command.removeprefix(parser.prog).strip()
        modes.append(textwrap.fill(f"{mode}: {row.question}" if mode else row.question, _HELP_WIDTH) + "\n"
                     + textwrap.fill(f"Not for {row.avoid}.", _HELP_WIDTH, initial_indent="  ", subsequent_indent="  "))
    examples = [f"  {' '.join((command, *row.argv))}" for command, row in rows.items()]
    exits = [exit_codes_help(codes, tune=tune)]
    if note:
        exits.append(textwrap.fill(note, _HELP_WIDTH, initial_indent="  ", subsequent_indent="  "))
    parser.formatter_class = argparse.RawDescriptionHelpFormatter
    parser.description = "\n\n".join(modes)
    parser.epilog = "\n\n".join(("\n".join(("EXAMPLES" if len(examples) > 1 else "EXAMPLE", *examples)), "\n".join(exits)))


def read_source_bytes(path: str) -> bytes:
    """The document named by ``path``, or stdin when ``path`` is ``-``."""

    return sys.stdin.buffer.read() if path == "-" else Path(path).read_bytes()


def read_json_source(path: str) -> Any:
    """The same source parsed as JSON. Unreadable and unparsable arrive as one
    ``ValueError`` naming the source, because they are the one outcome
    :data:`EXIT_UNREADABLE` publishes."""

    try:
        return json.loads(read_source_bytes(path))
    except (OSError, ValueError) as exc:
        raise ValueError(f"{path}: {exc}") from exc


def answered(document: Mapping[str, Any], line: str = "", *, sort_keys: bool = True) -> int:
    """A verb's answer on stdout and, when given, its one human line on
    stderr (ADR-0237). A success document never carries ``status``."""

    print(render_report(dict(document), sort_keys=sort_keys, compact=True))
    if line:
        print(line, file=sys.stderr)
    return EXIT_OK


def envelope(
    view: str, *, schema: str | None, subject: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    parameters: Mapping[str, Any], out: Path | None = None, **fields: Any,
) -> dict[str, Any]:
    """A success answer under the envelope every one shares: the view and its
    answer version, what it read (one subject, or a list of them as ``rounds``
    for a view that compares rounds), the parameters it used, and the
    artifact it wrote, when it wrote one."""
    # See ADR-0387
    document = {
        "view": view, "schema": schema, "parameters": dict(parameters),
        "subject": dict(subject) if isinstance(subject, Mapping) else {"rounds": [dict(one) for one in subject]},
        **fields,
    }
    if out is not None:
        document.update(out=str(out), bytes=out.stat().st_size)
    return document


def answer(
    view: str, *, schema: str | None, subject: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    parameters: Mapping[str, Any], out: Path | None = None, line: str, **fields: Any,
) -> int:
    """Print :func:`envelope`'s answer and its one human line (ADR-0237)."""
    return answered(envelope(view, schema=schema, subject=subject, parameters=parameters, out=out, **fields), line)


def _registered_action(*codes: str | None) -> Mapping[str, Any] | None:
    """The next action ``REASON_REGISTRY`` holds for the first of ``codes`` that has one (ADR-0300)."""
    from jasper.active_speaker.crossover_v2.refusal_copy import REASON_REGISTRY  # lazy: import cost (NumPy, ADR-0393)

    return next((spec.next_action for code in codes if code and (spec := REASON_REGISTRY.get(code)) and spec.next_action), None)


def _tune_record(
    record: dict[str, Any], code: str | None, evidence: Mapping[str, Any] | None, next_call: NextCalls | None,
    next_action: Mapping[str, Any] | None = None, person: str | None = None,
) -> dict[str, Any]:
    """``record`` as ``jts-tune`` answers it: ``code`` (with ``reason`` only where it differs), ``detail`` one sentence, the facts it carried in ``evidence`` (the
    id of the speaker's next action among them), a deciding ``{value, limit, unit}`` in ``failed``, and ``next``,
    never empty, whose ``person`` says what the person must confirm or give before that call (ADR-0460 §6). A code
    that means setup is missing names its setup call, whatever the caller offered: no run starts without it."""
    from jasper.active_speaker.crossover_v2.refusal_copy import NEXT_CALLS, REASON_REGISTRY, SETUP_CALLS  # lazy: import cost (NumPy)

    detail, reason = record["detail"], record["reason"]
    facts = (dict(detail) if isinstance(detail, Mapping) else {} if isinstance(detail, str) else {"detail": detail})
    sentence = detail if isinstance(detail, str) else facts.pop("error", None) or facts.pop("message", None)
    section = facts.pop("section", None)
    facts = {**(facts.pop("evidence", None) or {}), **facts, **(evidence or {}),
             **({"next_action": next_action["id"]} if next_action and next_action.get("id") else {})}
    if not isinstance(sentence, str):
        spec = next((REASON_REGISTRY[one] for one in (code, reason) if one in REASON_REGISTRY), None)
        sentence = spec.message if spec else reason.replace("_", " ").capitalize() + "."
    record["detail"] = sentence
    record["code"] = code or reason
    if reason == record["code"]:
        del record["reason"]
    if {"value", "limit"} <= facts.keys():
        record["failed"] = {key: facts.pop(key) for key in ("value", "limit", "unit") if key in facts}
    if facts:
        record["evidence"] = facts
    if (setup := next((SETUP_CALLS[one] for one in (code, reason) if one in SETUP_CALLS), None)) is not None:
        next_call, person = (setup.words, setup.why), setup.person
    if next_call is None and section:
        next_call = ((TUNE, "schema", str(section)), "prints what this section may hold")
    if next_call is None:
        next_call = next((NEXT_CALLS[one] for one in (code, reason) if one in NEXT_CALLS),
                         ((TUNE, "status"), "shows where tuning stands and what to do next"))
    record["next"] = [{"call": program_call(*words, installed=True), "why": why, **({"person": person} if person else {})}
                      for words, why in (next_call if isinstance(next_call, list) else [next_call])]
    return record


def refused(
    reason: str, detail: Any, *, exit_code: int, status: str = "refused",
    code: str | None = None, next_action: Mapping[str, Any] | None = None, line: str | None = None,
    evidence: Mapping[str, Any] | None = None, next_call: NextCalls | None = None, person: str | None = None,
) -> int:
    """Print the outcome on both streams and hand back ``exit_code``.

    ``detail`` is a sentence or the fields the failure carried -- everything the
    tool would otherwise have published as top-level keys goes here, so one
    reader parses every refusal. ``evidence`` is the structured facts beside it.
    ``line``, when given, is the stderr sentence in place of ``detail``'s own.
    ``next_action`` is the caller's, else the registry's for ``code`` or
    ``reason``, whichever has one. Under :func:`tune_answers` the record names
    ``next_call`` (the caller's, else the registry's) and only the id of ``next_action``.
    """

    record: dict[str, Any] = {"status": status, "reason": reason, "detail": detail}
    if code is not None:
        record["code"] = code
    if _TUNE_ANSWER.get():
        record = _tune_record(record, code, evidence, next_call, next_action, person)
    else:
        if evidence is not None:
            record["evidence"] = dict(evidence)
        if next_action is None:
            next_action = _registered_action(code, reason)
        if next_action is not None:
            record["next_action"] = dict(next_action)
    detail = record["detail"]
    sentence = (
        line if line is not None
        else detail if isinstance(detail, str)
        else json.dumps(detail, sort_keys=True, default=str)
    )
    print(render_report(record, compact=True))
    print(f"{status} ({reason}): {sentence}", file=sys.stderr)
    return exit_code


def failed(
    exit_code: int, reason: str, detail: Any, *,
    code: str | None = None, next_action: Mapping[str, Any] | None = None, line: str | None = None,
    evidence: Mapping[str, Any] | None = None, next_call: NextCalls | None = None, person: str | None = None,
) -> int:
    """One failing stage, published under the word its code owns."""

    return refused(
        reason, detail, exit_code=exit_code, status=STATUS_BY_CODE[exit_code],
        code=code, next_action=next_action, line=line, evidence=evidence, next_call=next_call, person=person,
    )


def refuse_unreadable(exc: PermissionError, *, next_call: NextCall | None = None) -> int:
    """The refusal for local state this user cannot read: the path ``exc`` names."""
    return failed(EXIT_REFUSED, "local_state_unreadable", {"evidence": {"path": exc.filename}},
                  code="local_state_unreadable", next_call=next_call)


def refuse_unreadable_paths(paths: Iterable[Path], *, next_call: NextCall | None = None) -> int | None:
    """The refusal exit code when this user cannot read one of ``paths``, else ``None``.

    Shared loaders suppress read faults, so a non-root run would otherwise answer from a speaker
    that seems to hold nothing; drop this when they expose them.
    """
    for path in paths:
        try:
            with path.open("rb"):
                pass
        except PermissionError as exc:
            return refuse_unreadable(exc, next_call=next_call)
        except OSError:
            pass
    return None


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


#: A next action the refused call answers itself, with one more flag that states the person's word: the call
#: carries ``person``, what they confirm first.
_FLAG_ACTIONS = {"attest_rig_clear": "--attest-rig-clear"}


def speaker_refused(
    exit_code: int, reason: str, payload: Any, *, detail: Mapping[str, Any] | None = None,
    retry: Sequence[str] = (), next_call: NextCall | None = None, evidence: Mapping[str, Any] | None = None,
) -> int:
    """The speaker's refusal, by its own code and with its own next action. ``retry`` is the refused call: a next
    action that is one of its flags names that call with the flag; any other names ``next_call`` after it."""
    error = error_of(payload)
    fields = error if isinstance(error, dict) else {}
    action = fields.get("next_action") if isinstance(fields.get("next_action"), Mapping) else None
    facts = dict(evidence or {})
    issues = payload.get("issues") if isinstance(payload, Mapping) else None
    if isinstance(issues, list) and issues and isinstance(issues[0], Mapping):
        facts |= {**(issues[0].get("evidence") or {}), "issues": [issue.get("code") for issue in issues]}
    person = None
    if action:
        label = str(action.get("label") or "")
        flag = _FLAG_ACTIONS.get(str(action.get("id")))
        if flag and retry and flag not in retry:
            person = label or str(action.get("id"))
            next_call = ((*retry, flag), "only after the person confirms it: starts the run with their word")
        elif next_call and label:
            next_call = (next_call[0], f"{next_call[1]} after: {label[0].lower()}{label[1:]}")
    return failed(exit_code, str(fields.get("code") or reason),
                  {**(detail or {}), "error": fields.get("error", error) if _TUNE_ANSWER.get() else error},
                  code=fields.get("code"), next_action=action, evidence=facts or None, next_call=next_call,
                  person=person)


class StageFailed(Exception):
    """A failure a stage claimed, carrying that stage's exit code."""

    def __init__(self, code: int, cause: Exception) -> None:
        super().__init__(str(cause))
        self.code = code


def stage(
    code: int,
    errors: tuple[type[Exception], ...],
    fn: Callable[..., _T],
    *args: Any,
    **kwargs: Any,
) -> _T:
    """Run one stage; what it raises from ``errors`` gets that stage's code."""

    try:
        return fn(*args, **kwargs)
    except errors as exc:
        raise StageFailed(code, exc) from exc
