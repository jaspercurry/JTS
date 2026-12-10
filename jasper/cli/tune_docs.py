# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""``jts-tune docs``: the tuning Skill's pages, read on the speaker (ADR-0463)."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from jasper.active_speaker.answer_schemas import ANSWER_SCHEMAS
from jasper.active_speaker.tuning_calls import TUNE, tune_call

from ._refusal import EXIT_OK, ArgumentRefused, answer

VERB = "docs"
NO_STATE_VERBS = (VERB,)
#: The Skill ships inside the ``jasper`` package, so a speaker's pages match its code (ADR-0463).
SKILL_DIR = Path(__file__).resolve().parents[1] / "skills" / "jts-tuning"
SKILL = "skill"


def pages() -> dict[str, Path]:
    """Each page by the name ``docs`` takes: ``skill`` for SKILL.md, a reference page by its stem."""
    return {SKILL: SKILL_DIR / "SKILL.md", **{path.stem: path for path in sorted((SKILL_DIR / "reference").glob("*.md"))}}


def _about(path: Path) -> str:
    """The page's own title line."""
    return next(line.removeprefix("# ") for line in path.read_text().splitlines() if line.startswith("# "))


def _page(name: str) -> Path:
    if (path := pages().get(name)) is None:
        raise ArgumentRefused("usage", f"no page is named {name!r}", evidence={"names": list(pages())},
                              next_call=((TUNE, VERB), "lists the pages"))
    return path


def _cmd_docs(args: argparse.Namespace) -> int:
    if args.page is not None:
        # A page is a document, not an answer: it prints as the file holds it (ADR-0463).
        sys.stdout.flush()
        sys.stdout.buffer.write(args.page.read_bytes())
        sys.stdout.buffer.flush()
        return EXIT_OK
    docs = [{"name": name, "about": _about(path), "bytes": path.stat().st_size} for name, path in pages().items()]
    return answer(VERB, schema=ANSWER_SCHEMAS[VERB], subject={}, parameters={}, line="", docs=docs, next=[
        {"call": tune_call(VERB, SKILL, installed=True), "why": "the Skill: read it first"},
        {"call": tune_call("status", installed=True), "why": "where tuning stands and what to do next"}])


def add_parser(sub: argparse._SubParsersAction) -> None:
    docs = sub.add_parser(VERB, help="list the tuning Skill's pages, or print one; reads no speaker state")
    docs.add_argument("page", nargs="?", metavar="NAME", type=_page,
                      help=f"the page to print as it is: {SKILL} (SKILL.md) or a reference page; none lists them")
    docs.set_defaults(func=_cmd_docs, command=VERB)
