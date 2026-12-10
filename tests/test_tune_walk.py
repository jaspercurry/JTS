# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""A first session walks from ``status`` to its tune by ``next`` alone (ADR-0465, issue #6400): every call
after ``status`` is a ``next[].call`` of an earlier answer, word for word, and no step names an id by hand."""
from __future__ import annotations

import json
import shlex
from functools import partial
from pathlib import Path
from typing import Any

import pytest

from jasper.active_speaker import design_draft, wizard_client as wc
from jasper.active_speaker.applied_tune import compile_commissioning_profile
from jasper.active_speaker.bundles import SESSIONS_DIR_ENV
from jasper.active_speaker.measurement_programs import first_plan, preset
from jasper.active_speaker.tuning_calls import BIN, TUNE
from jasper.audio_routes.output_topology_store import save_output_topology
from jasper.cli import tune, tune_apply
from jasper.identity.reader import SPEAKER_SETUP_PAGE_PATH, speaker_url
from jasper.web import correction_crossover_v2 as v2host, correction_crossover_v2_state as v2state
from tests.active_speaker_fixtures import _full_range_stereo, mono_output_topology, standard_design_draft
from tests.test_correction_crossover_v2_endpoints import _FakeApplyCam
from tests.test_tune_apply import _apply
from tests.test_tune_fit import _FEATURED, _bank_room_round
from tests.test_tune_fit_driver import SHAPES, _driver_round
from tests.test_tune_run import _opener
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

    def next(self, verb: str, *, having: str = "", brief: str = "") -> dict[str, Any]:
        """The newest answer's first ``next`` call of ``verb`` (holding ``having``), made as printed; only the
        document placeholder is filled, as the agent names its own file, and its own ``brief`` added."""
        call = next(one["call"] for answer in reversed(self.answers) for one in answer["next"]
                    if shlex.split(one["call"])[2] == verb and having in one["call"])
        words = shlex.split(call.replace(DOCUMENT, str(self.document)))
        assert words[:2] == ["sudo", f"{BIN}/{TUNE}"]
        return self.call([*words[2:], *(("--brief", brief) if brief else ())])


def _first_speaker_round(tmp_path: Path) -> None:
    """A speaker round of two kept takes at the mark, as a run's repeat writes it."""
    (tmp_path / "draft.json").write_text(json.dumps(standard_design_draft(mono_output_topology())))
    _driver_round(tmp_path, [SHAPES, {role: 1.1 * db for role, db in SHAPES.items()}])


def _daemon(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The speaker's apply route, served by the real apply owner on a fake DSP."""
    monkeypatch.setattr(v2state, "_state_path_override", tmp_path / "v2_state.json")
    monkeypatch.setattr(v2host, "resolve_conductor_context", lambda status: object())
    for name, file in (("JASPER_ACTIVE_SPEAKER_BASELINE_CONFIG_PATH", "baseline.yml"),
                       ("JASPER_DSP_APPLY_STATE_PATH", "dsp_apply_state.json"),
                       ("JASPER_ACTIVE_SPEAKER_MEASUREMENTS_STATE", "measurements.json")):
        monkeypatch.setenv(name, str(tmp_path / file))
    opener, cam = _opener(), _FakeApplyCam()
    served = opener.open

    def open_and_apply(request, timeout=None):
        if request.full_url.endswith(wc.APPLY_PATH):
            opener.pages[wc.APPLY_PATH] = json.dumps(_apply(cam, json.loads(request.data)["expected_candidate_fingerprint"]))
        return served(request, timeout)

    opener.open = open_and_apply
    monkeypatch.setattr(tune_apply, "WizardClient", partial(wc.WizardClient, opener=opener))


@pytest.mark.parametrize(("stage", "topology", "first_round"), [
    ("speaker", mono_output_topology, _first_speaker_round),
    ("room", _full_range_stereo, lambda tmp_path: _bank_room_round(tmp_path, _FEATURED)),
])
def test_a_first_session_walks_to_its_tune_by_next_alone(stage, topology, first_round, tmp_path, monkeypatch, capsys):
    _speaker(tmp_path, monkeypatch, topology())
    first_round(tmp_path)
    _daemon(tmp_path, monkeypatch)
    walk = _Walk(capsys, tmp_path / "work" / f"{stage}.json")

    status = walk.call(["status"])
    facts = walk.next("facts")
    fit = walk.next("fit")
    walk.next("fit", having=DOCUMENT, brief='{"max_filters": 4}')
    walk.next("check", having=str(walk.document))
    saved = walk.next("save")
    assert walk.next("apply")["base"] == {"source": "declared"}
    status_after = walk.call(["status"])
    assert (status_after["base"]["source"], status_after["stages"][stage]["applied"]) == ("applied", True)

    assert walk.verbs == ["status", "facts", "fit", "fit", "check", "save", "apply", "status"]
    assert (status["base"]["source"], status["stages"][stage]["stale"]) == ("declared", False)
    assert [shlex.split(one["call"])[2] for one in saved["next"]] == ["measure", "apply"]
    if stage == "speaker":
        assert {role["take"] for role in facts["facts"]["roles"].values()} == {fit["take"]}


def test_a_reset_with_nothing_applied_changes_no_stage_of_the_declared_tune(tmp_path, monkeypatch, capsys):
    _speaker(tmp_path, monkeypatch, mono_output_topology())
    _first_speaker_round(tmp_path)
    _daemon(tmp_path, monkeypatch)

    assert tune.main(["apply", "--reset", "room"]) == 0
    answer = json.loads(capsys.readouterr().out)

    assert (answer["changed"], answer["base"]) == ([], {"source": "declared"})
    assert [shlex.split(one["call"])[2:] for one in answer["next"]] == [["plan", "--program", first_plan("room").preset]]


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


def test_status_leads_to_every_round_that_waits_for_its_document(tmp_path, monkeypatch, capsys):
    """A speaker round and a room round wait, nothing applied: status offers a facts call for each, in tuning
    order, and the room one runs as printed; no round id is copied by hand."""
    _speaker(tmp_path, monkeypatch, mono_output_topology())
    _first_speaker_round(tmp_path)
    room = _bank_room_round(tmp_path, _FEATURED)
    walk = _Walk(capsys, tmp_path / "room.json")

    status = walk.call(["status"])
    facts = [shlex.split(one["call"])[2:] for one in status["next"] if shlex.split(one["call"])[2] == "facts"]

    assert facts == [["facts", "--round", status["stages"]["speaker"]["round"]], ["facts", "--round", room.name]]
    assert walk.next("facts", having=room.name)["subject"]["round_id"] == room.name


@pytest.mark.parametrize(("named", "refused"), [
    (None, None), (lambda id_: id_, None), (lambda id_: id_[:1], "not_found"), (lambda id_: "", "prescription_malformed"),
])
def test_a_hand_written_document_checks_on_the_base_status_names(named, refused, tmp_path, monkeypatch, capsys):
    """Nothing applied: a document that names no base is on the tuning base, and one that names the id status
    shows for it is too (ADR-0465). A base too short to name an id, or empty, refuses and leads to status."""
    _speaker(tmp_path, monkeypatch, mono_output_topology())
    _first_speaker_round(tmp_path)
    walk = _Walk(capsys, tmp_path / "hand.json")
    status = walk.call(["status"])
    base = {} if named is None else {"base": named(status["base"]["id"])}
    walk.document.write_text(json.dumps({"kind": "jts_prescription", "schema": 1, **base, "rationale": "by hand",
                                         "sections": {}}))
    argv = ["check", str(walk.document), "--round", status["stages"]["speaker"]["round"]]

    if refused is None:
        assert walk.call(argv)["resolution"]["driver"] == "base"
        return
    assert tune.main(argv) == 1
    answer = json.loads(capsys.readouterr().out)
    assert answer["code"] == refused
    assert [shlex.split(one["call"])[2:] for one in answer["next"]] == [["status"]]


@pytest.mark.parametrize("named", [(), ("--take", "no-such-take")])
def test_a_forecast_grid_that_fails_everywhere_is_refused_once(named, tmp_path, monkeypatch, capsys):
    """Every variant fails: the grid exits as the round's refusal, before any set or take it would read, counts
    each code once, names the run to plan, and prints no store path. That plan, on a speaker whose driver limits
    are not declared, names each missing limit and the page where the person sets it."""
    _speaker(tmp_path, monkeypatch, mono_output_topology())
    _first_speaker_round(tmp_path)
    document = tmp_path / "corner.json"
    document.write_text(json.dumps({"kind": "jts_prescription", "schema": 1, "rationale": "the corner",
                                    "sections": {"topology": {"fc_hz": 3000, "order": 4}}}))
    round_id = _status(capsys)["stages"]["speaker"]["round"]

    code = tune.main(["check", str(document), "--preview", "--round", round_id, "--vary", "topology.fc_hz=1800,3000",
                      "--vary", "topology.order=2,4", "--out-dir", str(tmp_path / "grid"), *named])
    printed = capsys.readouterr().out
    answer = json.loads(printed)

    assert (code, answer["code"]) == (1, "round_no_captures")
    assert answer["evidence"]["variants"] == sum(answer["evidence"]["failed"].values()) == 4
    [words] = [shlex.split(one["call"])[2:] for one in answer["next"]]
    assert words == ["plan", "--program", "branches/express", "--candidates", answer["evidence"]["base"]]
    assert preset(words[2]).regime == "branches"
    assert str(tmp_path) not in printed

    assert tune.main(words) == 1
    plan = json.loads(capsys.readouterr().out)
    assert plan["code"] == "program_measurement_inputs_invalid"
    assert plan["evidence"]["person_sets_at"] == speaker_url(SPEAKER_SETUP_PAGE_PATH)
    assert {issue.split(":")[0] for issue in plan["evidence"]["driver_issues"]} == {"woofer", "tweeter"}
    assert [shlex.split(one["call"])[2:] for one in plan["next"]] == [words]


def test_a_speaker_with_no_driver_profile_is_led_to_the_page_that_sets_it(tmp_path, monkeypatch, capsys):
    """No driver safety profile at all: the plan refusal still names the page where the person sets the limits."""
    _speaker(tmp_path, monkeypatch, mono_output_topology())
    _first_speaker_round(tmp_path)
    base = _status(capsys)["base"]["id"]
    read = design_draft.load_design_draft
    monkeypatch.setattr(design_draft, "load_design_draft",
                        lambda *args, **kwargs: {**read(*args, **kwargs), "driver_safety_profile": None})

    assert tune.main(["plan", "--program", "branches/express", "--candidates", base]) == 1
    plan = json.loads(capsys.readouterr().out)
    assert plan["code"] == "program_measurement_inputs_invalid"
    assert {key: plan["evidence"][key] for key in ("driver_issues", "person_sets_at")} == {
        "driver_issues": [], "person_sets_at": speaker_url(SPEAKER_SETUP_PAGE_PATH)}


def test_a_forecast_on_an_applied_tune_that_no_longer_loads_is_refused(tmp_path, monkeypatch, capsys):
    """The applied tune's file holds a field this code does not know: a forecast grid refuses by that, not exit 0."""
    _speaker(tmp_path, monkeypatch, mono_output_topology())
    _first_speaker_round(tmp_path)
    _daemon(tmp_path, monkeypatch)
    walk = _Walk(capsys, tmp_path / "work" / "speaker.json")
    round_id = walk.call(["status"])["stages"]["speaker"]["round"]
    for verb, having in (("facts", ""), ("fit", ""), ("fit", DOCUMENT), ("check", str(walk.document)), ("save", ""),
                         ("apply", "")):
        walk.next(verb, having=having)
    stored = Path(json.loads((tmp_path / "applied.json").read_text())["candidate_artifact_path"])
    stored.write_text(json.dumps({**json.loads(stored.read_text()), "a_field_from_another_version": 1}))
    corner = tmp_path / "corner.json"
    corner.write_text(json.dumps({"kind": "jts_prescription", "schema": 1, "rationale": "the corner",
                                  "sections": {"topology": {"fc_hz": 3000, "order": 4}}}))

    code = tune.main(["check", str(corner), "--preview", "--round", round_id, "--vary", "topology.fc_hz=1800,3000",
                      "--out-dir", str(tmp_path / "grid")])
    answer = json.loads(capsys.readouterr().out)

    assert (code, answer["code"]) == (1, "measurement_baseline_unavailable")
    assert [shlex.split(one["call"])[2:] for one in answer["next"]] == [["status"]]


def test_a_fit_sets_its_one_section_of_an_existing_document(tmp_path, monkeypatch, capsys):
    """``fit … --out`` on a document: its own section is set, the wrapper and every other section stay, and the
    answer lists the sections the file now holds; a file that is no document is refused and left as it was."""
    _speaker(tmp_path, monkeypatch, mono_output_topology())
    _first_speaker_round(tmp_path)
    room = _bank_room_round(tmp_path, _FEATURED)
    speaker = _status(capsys)["stages"]["speaker"]["round"]
    document = tmp_path / "tune.json"
    wrapper = {"kind": "jts_prescription", "schema": 1, "rationale": "mine"}
    document.write_text(json.dumps({**wrapper, "sections": {"topology": {"fc_hz": 3000, "order": 4}}}))
    walk = _Walk(capsys, document)

    driver = walk.call(["fit", "driver", "--round", speaker, "--out", str(document)])
    fitted = walk.call(["fit", "room", "--round", room.name, "--out", str(document)])
    held = json.loads(document.read_text())

    assert (driver["sections"], fitted["sections"]) == (["driver", "topology"], ["driver", "room", "topology"])
    assert held == {**wrapper, "sections": {"topology": {"fc_hz": 3000, "order": 4}, "driver": driver["driver"],
                                            "room": fitted["room"]}}
    for text, code in (('{"not": "a document"}', "prescription_kind_unknown"), ("not json", "prescription_malformed")):
        other = tmp_path / "other.json"
        other.write_text(text)
        assert tune.main(["fit", "room", "--round", room.name, "--out", str(other)]) == 1
        assert json.loads(capsys.readouterr().out)["code"] == code
        assert other.read_text() == text


@pytest.mark.parametrize("held_names_base", [True, False])
def test_a_fit_on_another_base_than_the_documents_sections_is_refused(held_names_base, tmp_path, monkeypatch, capsys):
    """The document's other sections are on one base and this fit is on another: refused with both bases, the file
    unchanged, and the next call writes a new document. A document with no section takes the fit's base."""
    _speaker(tmp_path, monkeypatch, mono_output_topology())
    _first_speaker_round(tmp_path)
    room = _bank_room_round(tmp_path, _FEATURED)
    base = _status(capsys)["base"]["id"]
    document = tmp_path / "tune.json"
    held = {"kind": "jts_prescription", "schema": 1, "rationale": "mine", **({"base": base} if held_names_base else {}),
            "sections": {"topology": {"fc_hz": 3000, "order": 4}}}
    document.write_text(text := json.dumps(held))
    fit_base = [] if held_names_base else ["--base", base]

    assert tune.main(["fit", "room", "--round", room.name, *fit_base, "--out", str(document)]) == 1
    answer = json.loads(capsys.readouterr().out)
    assert (answer["code"], document.read_text()) == ("fit_out_base_differs", text)
    assert answer["evidence"] == ({"document_base": base, "fit_base": None} if held_names_base else
                                  {"document_base": None, "fit_base": base})
    assert [shlex.split(one["call"])[2:] for one in answer["next"]] == [
        ["fit", "room", "--round", room.name, *fit_base, "--out", DOCUMENT]]

    document.write_text(json.dumps({**held, "sections": {}}))
    assert tune.main(["fit", "room", "--round", room.name, *fit_base, "--out", str(document)]) == 0
    capsys.readouterr()
    assert json.loads(document.read_text()).get("base") == (None if held_names_base else base)
