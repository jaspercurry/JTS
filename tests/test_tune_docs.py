# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""``jts-tune docs`` and the tuning Skill it reads (ADR-0463)."""
from __future__ import annotations

import json
import re

import pytest

from jasper.active_speaker.answer_schemas import ANSWER_SCHEMAS
from jasper.active_speaker.tuning_calls import tune_call
from jasper.cli import _refusal, tune, tune_docs

SKILL_MD = tune_docs.SKILL_DIR / "SKILL.md"


def test_the_list_names_every_page_in_the_skill_folder(capsys):
    assert tune.main(["docs"]) == _refusal.EXIT_OK
    answer = json.loads(capsys.readouterr().out)

    on_disk = {path.relative_to(tune_docs.SKILL_DIR) for path in tune_docs.SKILL_DIR.rglob("*.md")}
    assert {tune_docs.pages()[row["name"]].relative_to(tune_docs.SKILL_DIR) for row in answer["docs"]} == on_disk
    assert all(row["about"] and row["bytes"] == tune_docs.pages()[row["name"]].stat().st_size for row in answer["docs"])
    assert (answer["view"], answer["schema"]) == ("docs", ANSWER_SCHEMAS["docs"])
    assert answer["next"][0]["call"] == tune_call("docs", "skill", installed=True)


@pytest.mark.parametrize("name", list(tune_docs.pages()))
def test_a_page_prints_exactly_its_file(name, capsysbinary):
    assert tune.main(["docs", name]) == _refusal.EXIT_OK
    assert capsysbinary.readouterr().out == tune_docs.pages()[name].read_bytes()


def test_an_unknown_page_refuses_as_a_usage_error_with_the_names(capsys):
    with pytest.raises(SystemExit) as stopped:
        tune.main(["docs", "playbook"])
    refusal = json.loads(capsys.readouterr().out)

    assert (stopped.value.code, refusal["status"], refusal["reason"]) == (_refusal.EXIT_UNREADABLE, "unreadable", "usage")
    assert refusal["evidence"]["names"] == list(tune_docs.pages())
    assert [one["call"] for one in refusal["next"]] == [tune_call("docs", installed=True)]


def test_the_skills_verb_table_names_exactly_the_parsers_verbs():
    """A new verb adds its row to SKILL.md's table; a deleted one takes its row away."""
    text = SKILL_MD.read_text()
    table = text[text.index("## The verbs"):].split("\n## ", 1)[0]
    rows = set(re.findall(r"^\| `([a-z-]+)` \|", table, flags=re.MULTILINE))
    verbs = set(tune.build_parser(resolve_rounds=False)._subparsers._group_actions[0].choices)  # type: ignore[union-attr]
    assert rows == verbs


def test_the_skill_page_stays_inside_its_budget():
    """ADR-0463: under 200 lines and at most 9,500 bytes."""
    blob = SKILL_MD.read_bytes()
    assert len(blob) <= 9500 and blob.count(b"\n") < 200
