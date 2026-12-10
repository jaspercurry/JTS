# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The tool catalog: one complete row per tool, each row a call its parser accepts,
each view's and prescriber verb's --help rendered from its rows, and the view list:
every view, or with a round the views that read it."""

import argparse
import json
import shlex
from pathlib import Path

import pytest

from jasper.active_speaker.answer_schemas import ANSWER_SCHEMAS
from jasper.active_speaker.crossover_v2.round_inputs import INDEX_FILENAME
from jasper.active_speaker.measurement_programs import PURPOSES, available_presets, preset
from jasper.active_speaker.round_catalog import round_calls
from jasper.active_speaker.round_view_artifacts import CATALOG, PROG, READS, READS_LAPTOP, bookkeeping_views
from jasper.active_speaker.tuning_calls import TUNE, tune_call
from jasper.cli import crossover_prescriber, round as round_cli, round_views, tune
from tests.crossover_v2_banked_round import bank_seat_round, located_calls
from tests.run_manifest_fixture import write_manifest
from tests.test_round_views_rear import packet_of

ROOT = Path(__file__).resolve().parents[1]
_PARSERS = {TUNE: tune.build_parser(), **{module.PROG: module.build_parser() for module in (crossover_prescriber, round_cli)}}


def _subcommands(parser: argparse.ArgumentParser) -> argparse._SubParsersAction:
    return next(action for action in parser._actions if isinstance(action, argparse._SubParsersAction))


_VIEWS = _subcommands(_subcommands(_PARSERS[TUNE]).choices["view"])
#: The tools whose verbs' --help renders from their rows.
_VERBS = {PROG: _VIEWS, crossover_prescriber.PROG: _subcommands(_PARSERS[crossover_prescriber.PROG])}
#: A value each placeholder's parser accepts; any other placeholder takes "value".
_VALUES = {"<db>": "1", "<start>": "0", "<stop>": "1", "<change>": "candidate", "<program>": "room",
           "<section>": "room"}
#: The list answer stays small: names and questions only (ADR-0460 §3), counted as bytes / 4.
_LIST_TOKENS = 800


@pytest.mark.parametrize("command", CATALOG)
def test_every_row_is_complete_and_its_call_parses_for_each_program_it_names(command):
    row = CATALOG[command]
    assert row.question and "\n" not in row.question and row.needs and row.reads in READS
    assert (row.avoid or not command.startswith(tuple(_VERBS))) and "\n" not in row.avoid
    assert bool(row.schema) == bool(row.answer_fields)
    prog, *words = command.split()
    for program in row.programs or PURPOSES:
        values = {**_VALUES, "<program>": program}
        argv = [*words, *(values.get(token, "value") if token.startswith("<") else token for token in row.argv)]
        if prog in _PARSERS:
            _PARSERS[prog].parse_args(argv)
        else:
            assert row.reads == READS_LAPTOP and (ROOT / words[0]).is_file()


def test_every_view_has_a_row_and_every_view_row_a_view():
    assert set(_VIEWS.choices) == {command.split()[2] for command in CATALOG if command.startswith(f"{PROG} ")}
    assert all(choice.help.startswith("[") for choice in _VIEWS._choices_actions)


@pytest.mark.parametrize("prog, verb", [(prog, verb) for prog, verbs in _VERBS.items() for verb in verbs.choices])
def test_every_verbs_help_has_a_description_and_examples_its_parser_accepts(prog, verb):
    parser = _VERBS[prog].choices[verb]
    examples = [line.split()[1:] for line in parser.format_help().splitlines() if line.startswith(f"  {prog} ")]
    assert parser.description and examples
    for argv in examples:
        _PARSERS[prog.split()[0]].parse_args(
            [_VALUES.get(token, "value") if token.startswith("<") else token for token in argv])


def _listed(capsys, *argv: str) -> dict:
    assert tune.main(["view", *argv]) == round_views.EXIT_OK
    printed = capsys.readouterr().out
    assert len(printed.encode()) / 4 < _LIST_TOKENS
    return json.loads(printed)


@pytest.mark.parametrize("program", [None, *PURPOSES])
def test_the_list_names_every_view_a_programs_rounds_can_use_within_its_bound(program, capsys):
    """The rows naming the program, and every view its rounds' bookkeeping publishes:
    a rear seat round is read by the room views too."""
    published = {f"{PROG} {name}" for row in map(preset, available_presets()) if row.purpose == program
                 for name, _, _ in bookkeeping_views(row.purposes)}
    own = {command for command, row in CATALOG.items() if not program or not row.programs or program in row.programs}
    answer = _listed(capsys, *(("--program", program) if program else ()))
    assert (answer["view"], answer["schema"], answer["subject"], answer["parameters"]) == (
        "view", ANSWER_SCHEMAS["view"], {}, {"program": program, "round": None})
    assert {command for command in own | (published & CATALOG.keys()) if command.startswith(f"{PROG} ")} <= {
        f"{PROG} {name}" for name in answer["views"]}
    assert answer["views"] == {name: CATALOG[f"{PROG} {name}"].question for name in answer["views"]}


def test_a_rounds_index_and_its_view_list_name_what_reads_it_from_one_function(tmp_path, capsys):
    """The index names the list call, then each call the round alone fills; the list
    names the views among them, and those that also need another round."""
    root = bank_seat_round(tmp_path / "rounds 'quoted' $(x)")
    write_manifest(root, program="room")
    packet_of(root)

    index = (root / INDEX_FILENAME).read_text().splitlines()
    first, *calls = [shlex.split(line[3:-1]) for line in index[index.index("## Tools"):] if line.startswith("- `")]
    assert first == shlex.split(tune_call("view", "--round", str(root)))
    answer = _listed(capsys, *first[2:])
    assert (answer["subject"], answer["parameters"]["program"]) == ({"round_id": root.name}, None)
    assert {argv[2] for argv in calls if argv[:2] == first[:2]} | {"repeat", "compare"} == {
        name.split()[0] for name in answer["views"]}

    view, = (call["out"] for call in located_calls(root) if call["tool"] == f"{PROG} frequency")
    banked = view.read_bytes()
    assert tune.main(["view", "frequency", str(root)]) == round_views.EXIT_OK
    assert "out" not in json.loads(capsys.readouterr().out) and view.read_bytes() == banked
    grade = next(argv for argv in calls if argv[:3] == [*first[:2], "room-grade"])
    assert tune.main(grade[1:]) == round_views.EXIT_OK
    capsys.readouterr()
    assert _listed(capsys, *first[2:], "--program", "speaker")["views"] == {}


def _one_set(preset: str, role: str) -> dict:
    """A one-set round of ``preset`` whose set measured ``role``: one kept take in front and one behind."""
    return {"preset": preset, "sets": [{"set_id": "s", "capture_basis": {"role": role},
            "takes": [{"take_id": kind, "selected": True, "pose": {"kind": kind, "azimuth_deg": 0, "elevation_deg": 0},
                       "curves": [{"role": role, "window": "gated" if role != "summed" else "ungated"}]}
                      for kind in ("bearing", "behind")]}]}


@pytest.mark.parametrize("preset,role", [("speaker/mark", "woofer"), ("speaker/mark", "summed"), ("room/seat", "summed")])
def test_a_one_set_rounds_calls_parse_name_their_set_and_file_apart(preset, role):
    """Every call that takes a set names it, and a view the bank publishes names the file the
    bank files. speaker-fit reads only a set that measured one driver, and each take's call
    files its own artifact."""
    ready = [call for call in round_calls(Path("round"), _one_set(preset, role)) if not call["needs"]]
    for call in ready:
        _PARSERS[call["argv"][0]].parse_args(call["argv"][1:])
        row = CATALOG[call["tool"]]
        assert ("--set" in call["argv"]) == ("<set-id>" in row.argv)
        if "<set-id>" in row.argv and row.bookkeeping:
            assert call["artifact"] == row.artifact
    artifacts = [call["artifact"] for call in ready if call["take_id"] and call["artifact"]]
    assert artifacts and len(set(artifacts)) == len(artifacts)
    assert {call["take_id"] for call in ready if call["tool"] == f"{PROG} speaker-fit"} == (
        {"bearing", "behind"} if preset == "speaker/mark" and role != "summed" else set())
