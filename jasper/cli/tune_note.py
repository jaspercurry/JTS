# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""``jts-tune note``: one line on the speaker for the next session (ADR-0460)."""
from __future__ import annotations

import argparse

from jasper.active_speaker.answer_schemas import ANSWER_SCHEMAS
from jasper.active_speaker.tuning_calls import TUNE, tune_call
from jasper.active_speaker.tuning_notes import MAX_NOTE_CHARS, NoteRefused, append_note, notes_path, read_notes

from ._refusal import EXIT_REFUSED, EXIT_WRITE_FAILED, answer, failed

VERB = "note"


def _cmd_note(args: argparse.Namespace) -> int:
    try:
        noted = append_note(args.text)
    except NoteRefused as exc:
        return failed(EXIT_REFUSED, "note_shape_invalid",
                      {"error": str(exc), "value": exc.value, "limit": exc.limit, "unit": exc.unit},
                      next_call=((TUNE, VERB, "--help"), "shows what a note takes"))
    except OSError as exc:
        return failed(EXIT_WRITE_FAILED, "note_unwritable", {"error": f"{notes_path()}: {exc.strerror or exc}"})
    notes = read_notes(1)
    return answer(VERB, schema=ANSWER_SCHEMAS[VERB], subject={}, parameters={}, line="",
                  noted=noted, path=notes["path"], notes=notes["n"],
                  next=[{"call": tune_call("status", installed=True), "why": "where tuning stands, with the last notes"}])


def add_parser(sub: argparse._SubParsersAction) -> None:
    note = sub.add_parser(VERB, help="append one line to the speaker's notes, for the next session; status shows "
                                     "the last ones")
    note.add_argument("text", help=f"one line, at most {MAX_NOTE_CHARS} characters; quote it")
    note.set_defaults(func=_cmd_note, command=VERB)
