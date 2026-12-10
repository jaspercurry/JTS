# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""A first session walks from ``status`` to a banked tune by ``next`` alone (ADR-0465, issue #6400): every call
after ``status`` is a ``next[].call`` of an earlier answer, word for word, and no step names an id by hand."""
from __future__ import annotations

import json
import shlex
from pathlib import Path
from typing import Any

import pytest

from jasper.active_speaker.applied_tune import compile_commissioning_profile
from jasper.active_speaker.bundles import SESSIONS_DIR_ENV
from jasper.active_speaker.tuning_calls import BIN, TUNE
from jasper.audio_routes.output_topology_store import save_output_topology
from jasper.cli import tune
from tests.active_speaker_fixtures import _full_range_mono, _full_range_stereo, mono_output_topology, standard_design_draft
from tests.test_tune_fit import _FEATURED, _bank_room_round
from tests.test_tune_fit_driver import SHAPES, _driver_round
from tests.test_tune_status import _declare_setup

#: The placeholder a ``next`` call leaves for the file the agent names.
DOCUMENT = "<document.json>"


def _speaker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, topology: Any) -> None:
    """A speaker with nothing applied and nothing saved, its setup done, and its stores under ``tmp_path``."""
    save_output_topology(topology, tmp_path / "output_topology.json")
    for name, path in (("JASPER_OUTPUT_TOPOLOGY_PATH", "output_topology.json"), (SESSIONS_DIR_ENV, "sessions"),
                       ("JASPER_ACTIVE_SPEAKER_BASELINE_PROFILE_STATE", "applied.json"),
                       ("JASPER_ACTIVE_SPEAKER_DESIGN_DRAFT_STATE", "draft.json")):
        monkeypatch.setenv(name, str(tmp_path / path))
    monkeypatch.setenv("JASPER_HOSTNAME", "jts.local")
    _declare_setup(tmp_path, monkeypatch, mic=True, geometry=True)


class _Walk:
    """The answers read so far, newest last, and the verbs called."""

    def __init__(self, capsys: pytest.CaptureFixture[str], document: Path) -> None:
        self.capsys, self.document = capsys, document
        self.answers: list[dict[str, Any]] = []
        self.verbs: list[str] = []

    def call(self, argv: list[str]) -> dict[str, Any]:
        code = tune.main(argv)
        answer = json.loads(self.capsys.readouterr().out)
        assert code == 0, answer
        self.answers.append(answer)
        self.verbs.append(argv[0])
        return answer

    def next(self, verb: str, *, having: str = "") -> dict[str, Any]:
        """The newest answer's first ``next`` call of ``verb`` (holding ``having``), made as printed; only the
        document placeholder is filled, as the agent names its own file."""
        call = next(one["call"] for answer in reversed(self.answers) for one in answer["next"]
                    if shlex.split(one["call"])[2] == verb and having in one["call"])
        words = shlex.split(call.replace(DOCUMENT, str(self.document)))
        assert words[:2] == ["sudo", f"{BIN}/{TUNE}"]
        return self.call(words[2:])


def _first_speaker_round(tmp_path: Path) -> None:
    (tmp_path / "draft.json").write_text(json.dumps(standard_design_draft(mono_output_topology())))
    _driver_round(tmp_path, [SHAPES])


@pytest.mark.parametrize(("stage", "topology", "first_round"), [
    ("speaker", mono_output_topology, _first_speaker_round),
    ("room", _full_range_mono, lambda tmp_path: _bank_room_round(tmp_path, _FEATURED)),
])
def test_a_first_session_walks_to_a_banked_tune_by_next_alone(stage, topology, first_round, tmp_path, monkeypatch,
                                                               capsys):
    _speaker(tmp_path, monkeypatch, topology())
    first_round(tmp_path)
    walk = _Walk(capsys, tmp_path / "work" / f"{stage}.json")

    status = walk.call(["status"])
    walk.next("facts")
    walk.next("fit")
    walk.next("fit", having=DOCUMENT)
    walk.next("check", having=str(walk.document))
    saved = walk.next("save")

    assert walk.verbs == ["status", "facts", "fit", "fit", "check", "save"]
    assert (status["base"]["source"], status["stages"][stage]["stale"]) == ("declared", False)
    assert [shlex.split(one["call"])[2] for one in saved["next"]] == ["measure", "apply"]


def _status(capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    assert tune.main(["status"]) == 0
    return json.loads(capsys.readouterr().out)


def test_a_round_on_the_declared_tune_stays_current_when_that_tune_is_applied(tmp_path, monkeypatch, capsys):
    """ADR-0465 §4: the same tune is the same base; a round goes stale when the tune under it changes."""
    _speaker(tmp_path, monkeypatch, _full_range_stereo())
    _bank_room_round(tmp_path, _FEATURED)
    record = compile_commissioning_profile(applied_profile=None)
    assert record["recomposition_snapshot"]
    applied = tmp_path / "applied.json"

    applied.write_text(json.dumps({**record, "status": "applied"}))
    assert {key: _status(capsys)["stages"]["room"].get(key) for key in ("stale", "stale_by")} == {
        "stale": False, "stale_by": None}

    snapshot = record["recomposition_snapshot"]
    moved = {**snapshot, "corrections": {role: {**one, "gain_db": one["gain_db"] - 1.0}
                                         for role, one in snapshot["corrections"].items()}}
    applied.write_text(json.dumps({**record, "status": "applied", "recomposition_snapshot": moved}))
    assert {key: _status(capsys)["stages"]["room"].get(key) for key in ("stale", "stale_by")} == {
        "stale": True, "stale_by": ["speaker"]}
