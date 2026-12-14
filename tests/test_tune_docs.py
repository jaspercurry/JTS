# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""``jts-tune docs`` and the tuning Skill it reads (ADR-0463)."""
from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from jasper.active_speaker.answer_schemas import ANSWER_SCHEMAS
from jasper.active_speaker.bundles import SESSIONS_DIR_ENV
from jasper.active_speaker.tuning_calls import tune_call
from jasper.audio_routes.output_topology_store import save_output_topology
from jasper.cli import _refusal, tune, tune_docs
from tests.active_speaker_fixtures import mono_output_topology, standard_design_draft

SKILL_MD = tune_docs.SKILL_DIR / "SKILL.md"
ROOT = Path(__file__).resolve().parents[1]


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

    assert (stopped.value.code, refusal["status"], refusal["code"]) == (_refusal.EXIT_UNREADABLE, "unreadable", "usage")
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


@pytest.mark.parametrize("words", [("--help",), ("docs",), ("note", "--help"), ("note",), ("setup", "--help"), ("bogus",),
                                   ("setup", "mic", "models"), ("setup", "geometry", "show"), ("setup", "profile", "show"),
                                   ("status",), ("status", "--detail"), ("status", "--rounds")])
def test_a_call_that_needs_no_numeric_stack_imports_none(words):
    """ADR-0226: a call pays only for its own verb; on a Pi the numeric stack costs about 1.5 s a call (#6400)."""
    assert _numeric_modules(words)[1] == set()


def _numeric_modules(words: tuple[str, ...], env: dict[str, str] | None = None) -> tuple[str, set[str]]:
    """A ``jts-tune`` call's stdout and the numeric-stack modules it loads, ``env`` over this process's."""
    probe = ("import runpy, sys\nsys.argv = ['jts-tune', *sys.argv[1:]]\n"
             "try:\n    runpy.run_module('jasper.cli.tune', run_name='__main__')\nexcept SystemExit:\n    pass\n"
             "sys.stderr.write(repr(sorted({'numpy', 'scipy', 'soundfile'} & set(sys.modules))))\n")
    ran = subprocess.run([sys.executable, "-c", probe, *words], cwd=ROOT, capture_output=True, text=True, timeout=60,
                         env={**os.environ, "PYTHONPATH": str(ROOT), **(env or {})})
    return ran.stdout, set(ast.literal_eval(ran.stderr.splitlines()[-1]))


def test_status_on_a_declared_speaker_loads_no_scipy_and_no_soundfile(tmp_path):
    """The declared tune is composed to name the base (numpy), but status reads no capture and fits nothing."""
    topology = mono_output_topology()
    save_output_topology(topology, tmp_path / "output_topology.json")
    (tmp_path / "draft.json").write_text(json.dumps(standard_design_draft(topology)))
    env = {"JASPER_OUTPUT_TOPOLOGY_PATH": str(tmp_path / "output_topology.json"),
           "JASPER_ACTIVE_SPEAKER_DESIGN_DRAFT_STATE": str(tmp_path / "draft.json"),
           "JASPER_ACTIVE_SPEAKER_BASELINE_PROFILE_STATE": str(tmp_path / "applied.json"),
           SESSIONS_DIR_ENV: str(tmp_path / "sessions")}

    out, loaded = _numeric_modules(("status",), env)

    assert json.loads(out)["base"]["source"] == "declared" and "id" in json.loads(out)["base"]
    assert loaded.isdisjoint({"scipy", "soundfile"})
