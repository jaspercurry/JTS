# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""``jts-tune note``: one line per note in the speaker's one notes file; ``status`` shows the last ones."""
from __future__ import annotations

import json
import re
import stat
from pathlib import Path

import pytest

from jasper.active_speaker.state_paths import SESSIONS_DIR_ENV
from jasper.active_speaker.state_paths import DEFAULT_CAMPAIGN_ROOT as SPEAKER_ROOT
from jasper.active_speaker.tuning_notes import MAX_NOTE_CHARS, NOTE_CHARS, NOTES_FILE, read_notes
from jasper.cli import _refusal, tune


@pytest.fixture(autouse=True)
def folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "campaigns"
    root.mkdir()
    monkeypatch.setenv(SESSIONS_DIR_ENV, str(tmp_path / "sessions"))
    return root


def _note(text: str, capsys) -> tuple[int, dict]:
    code = tune.main(["note", text])
    return code, json.loads(capsys.readouterr().out)


def test_two_notes_append_two_lines_in_order_in_a_0640_file(folder, capsys):
    code, first = _note("the person hears a boom at the couch", capsys)
    _, second = _note("woofer trim -1 dB sounded better", capsys)

    path = folder / NOTES_FILE
    lines = path.read_text().splitlines()
    assert code == _refusal.EXIT_OK
    assert [re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ (.*)", line).group(1) for line in lines] == [
        "the person hears a boom at the couch", "woofer trim -1 dB sounded better"]
    assert (second["path"], second["notes"], second["noted"]["chars"]) == (str(path), 2, 32)
    assert second["noted"]["at"] == lines[1].split(" ", 1)[0]
    assert stat.S_IMODE(path.stat().st_mode) == 0o640
    # Measured with the speaker's own path, not the test's longer temp one.
    assert len(json.dumps({**second, "path": str(SPEAKER_ROOT / NOTES_FILE)}, separators=(",", ":"))) < 400


@pytest.mark.parametrize(("text", "failed"), [
    ("  ", {"value": 0, "limit": 1, "unit": "characters"}),
    ("one\ntwo", {"value": 1, "limit": 0, "unit": "line breaks"}),
    ("x" * (MAX_NOTE_CHARS + 1), {"value": MAX_NOTE_CHARS + 1, "limit": MAX_NOTE_CHARS, "unit": "characters"}),
])
def test_a_note_of_the_wrong_shape_refuses_with_its_number(folder, capsys, text, failed):
    code, answer = _note(text, capsys)
    assert (code, answer["code"], answer["failed"]) == (_refusal.EXIT_REFUSED, "note_shape_invalid", failed)
    assert not (folder / NOTES_FILE).exists()


def test_the_tail_read_names_where_notes_go_then_the_last_ones_each_cut(folder, capsys):
    assert read_notes(3) == {"path": str(folder / NOTES_FILE), "n": 0}
    for text in ("one", "two", "three", "x" * MAX_NOTE_CHARS):
        _note(text, capsys)

    notes = read_notes(3)

    assert notes["n"] == 4
    assert [line.split(" ", 1)[-1] for line in notes["latest"][:2]] == ["two", "three"]
    assert notes["latest"][2] == "..." + "x" * NOTE_CHARS


def test_a_note_with_a_unicode_line_separator_stays_one_note(capsys):
    _note("before after", capsys)

    notes = read_notes(3)

    assert (notes["n"], [line.split(" ", 1)[-1] for line in notes["latest"]]) == (1, ["before after"])
