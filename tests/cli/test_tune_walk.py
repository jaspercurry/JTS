# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""A first session walks from ``status`` to its tune by ``next`` alone (ADR-0465, issue #6400): every call
after ``status`` is a ``next[].call`` of an earlier answer, word for word, and no step names an id by hand."""
from __future__ import annotations

import json
import shlex
import time
from functools import partial
from pathlib import Path
from typing import Any
from unittest.mock import ANY

import pytest

from jasper.active_speaker.declaration import draft as declaration_draft
from jasper.active_speaker.run import wizard_client as wc
from jasper.active_speaker.tune import applied as tune_applied
from jasper.active_speaker.tune.review import compile_commissioning_profile
from jasper.active_speaker.takes.bundle import mark_state, open_bundle
from jasper.active_speaker.takes.round_inputs import PACKET_FILENAME
from jasper.active_speaker.state_paths import SESSIONS_DIR_ENV
from jasper.active_speaker.refusals import (
    REASON_SAVED_TUNE_UNAVAILABLE, REASON_SPEAKER_SHAPE_UNSUPPORTED, CrossoverV2Refused,
)
from jasper.active_speaker.plan.programs import first_plan, preset
from jasper.active_speaker.capture.session_volume import MAX_WALL_CLOCK_CEILING_S
from jasper.active_speaker.tuning_calls import BIN, TUNE
from jasper.grouping.config import GroupingConfig
from jasper.output.topology_store import save_output_topology
from jasper.web.sound_speaker_setup import load_setup_view
from jasper.cli import tune, tune_apply, tune_fit
from jasper.identity.reader import SPEAKER_SETUP_PAGE_PATH, speaker_url
from jasper.active_speaker.run import state as run_state
from jasper.active_speaker.run import host
from tests.active_speaker_fixtures import _active_topology, _full_range_stereo, mono_output_topology, standard_design_draft
from tests.web.test_measurement_endpoints import _FakeApplyCam
from tests.active_speaker.tune.test_tune_apply import _apply, _refusing
from tests.active_speaker.tune.test_tune_fit import _FEATURED, _bank_room_round
from tests.active_speaker.drivers.test_tune_fit_driver import SHAPES, _driver_round
from tests.cli.test_tune_run import _opener
from tests.active_speaker.rounds.test_tune_status import _declare_setup, _rear_topology

#: The placeholder a ``next`` call leaves for the file the agent names.
DOCUMENT = "<document.json>"


def _speaker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, topology: Any) -> None:
    """A speaker with nothing applied and nothing saved, its setup done, and its stores under ``tmp_path``."""
    if topology is not None:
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


@pytest.mark.parametrize(("program", "stage", "topology", "first_round"), [
    ("speaker", "driver", mono_output_topology, lambda tmp_path: _first_speaker_round(tmp_path)),
    ("room", "room", _full_range_stereo, lambda tmp_path: _bank_room_round(tmp_path, _FEATURED)),
])
def test_a_call_that_leaves_out_its_round_is_led_to_the_same_call_on_the_current_round(
        program, stage, topology, first_round, tmp_path, monkeypatch, capsys):
    """Neither the document nor the speaker's setup is at fault: no person has anything to do."""
    _speaker(tmp_path, monkeypatch, topology())
    document = tmp_path / "tune.json"
    fit = ["fit", stage, "--out", str(document)]
    assert [shlex.split(one["call"])[2:] for one in _refused(fit, capsys)["next"]] == [["plan", "--program", first_plan(program).preset]]
    first_round(tmp_path)
    walk = _Walk(capsys, document)
    for words in (fit, ["check", str(document)], ["save", str(document)]):
        refused = _refused(words, capsys)
        assert refused["code"] == "round_required" and "person" not in refused["next"][0]
        walk.call(shlex.split(refused["next"][0]["call"])[2:])
    assert walk.verbs == ["fit", "check", "save"]


@pytest.mark.parametrize(("stage", "first"), [
    ("bass", ["plan", "--program", first_plan("bass").preset]),
    *((stage, ["schema"]) for stage in ("driver", "alignment", "topology")),
])
def test_a_normal_speaker_is_led_to_a_run_that_it_can_make(stage, first, tmp_path, monkeypatch, capsys):
    _speaker(tmp_path, monkeypatch, _full_range_stereo())
    assert shlex.split(_refused(["fit", stage], capsys)["next"][0]["call"])[2:] == first


def _first_speaker_round(tmp_path: Path, *, trial: bool = False) -> None:
    """A speaker round of two kept takes at the mark, as a run's repeat writes it; with ``trial``, of two tunes."""
    (tmp_path / "draft.json").write_text(json.dumps(standard_design_draft(mono_output_topology())))
    round_dir, _, base = _driver_round(tmp_path, [SHAPES, {role: 1.1 * db for role, db in SHAPES.items()}], trial=trial)
    if trial:
        packet = json.loads((round_dir / PACKET_FILENAME).read_text())
        packet["sets"][0]["candidate_id"] = base
        (round_dir / PACKET_FILENAME).write_text(json.dumps(packet))


def _corner_round(tmp_path: Path) -> None:
    from tests.active_speaker.crossover.test_tune_fit_topology import _with_corner_evidence  # lazy: that module imports this one
    _first_speaker_round(tmp_path)
    _with_corner_evidence(tmp_path)


def _led(argv: list[str], document: Path, capsys: pytest.CaptureFixture[str]) -> list[str]:
    """The first ``next`` call of the answer to ``argv``; empty at a step that is not the tool's own: the person's,
    a document or a number the agent gives, a run, or a tune that plays."""
    tune.main(argv)
    first = next(iter(json.loads(capsys.readouterr().out)["next"]), {"person": True})
    words = shlex.split(first.get("call", "").replace(f"--out {DOCUMENT}", f"--out {document}"))[2:]
    return [] if "person" in first or words[0] in ("measure", "apply") or any("<" in word for word in words) else words


@pytest.mark.parametrize("mic", [True, False], ids=["mic", "no_mic"])
@pytest.mark.parametrize(("topology", "banked"), [
    pytest.param(None, None, id="no_output"),
    pytest.param(mono_output_topology, None, id="active_no_design"),
    pytest.param(mono_output_topology, _first_speaker_round, id="active"),
    pytest.param(mono_output_topology, _corner_round, id="active_corner"),
    pytest.param(mono_output_topology, partial(_first_speaker_round, trial=True), id="active_trial"),
    pytest.param(partial(mono_output_topology, mode="active_3_way"), None, id="three_way"),
    pytest.param(_rear_topology, None, id="rear"),
    pytest.param(_full_range_stereo, None, id="normal"),
    pytest.param(_full_range_stereo, lambda tmp_path: _bank_room_round(tmp_path, _FEATURED), id="normal_room"),
])
def test_a_walk_by_the_first_next_call_never_meets_a_call_two_times(topology, banked, mic, tmp_path, monkeypatch, capsys):
    """A person step ends a walk; without one each call leads on, whatever the call that starts it."""
    _speaker(tmp_path, monkeypatch, topology and topology())
    _declare_setup(tmp_path, monkeypatch, mic=mic, geometry=mic)
    if banked:
        banked(tmp_path)
    stages = [["fit", stage] for stage in tune_fit.STAGES]
    starts = [["status"], ["plan"], ["schema"], *stages,
              *(["plan", "--program", name] for name in ("speaker", "room", "bass", "nearfield/each", "rear/pair"))]
    for packet in tmp_path.rglob("packet.json"):
        on = ["--round", packet.parent.name]
        starts += [["facts", *on], ["status", *on], *([*fit, *on] for fit in stages)]
    for call in starts:
        walked: list[list[str]] = []
        while call:
            assert call not in walked, [*walked, call]
            walked.append(call)
            call = _led(call, tmp_path / "work.json", capsys)


def _daemon(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The speaker's apply route, served by the real apply owner on a fake DSP."""
    monkeypatch.setattr(run_state, "STATE_PATH", tmp_path / "v2_state.json")
    monkeypatch.setattr(host, "resolve_conductor_context", lambda status: object())
    for name, file in (("JASPER_ACTIVE_SPEAKER_BASELINE_CONFIG_PATH", "baseline.yml"),
                       ("JASPER_DSP_APPLY_STATE_PATH", "dsp_apply_state.json")):
        monkeypatch.setenv(name, str(tmp_path / file))
    opener, cam = _opener(), _FakeApplyCam()
    served = opener.open

    def open_and_apply(request, timeout=None):
        if request.full_url.endswith(wc.APPLY_PATH):
            posted = json.loads(request.data)
            try:
                opener.pages[wc.APPLY_PATH] = json.dumps(_apply(cam, posted.get("expected_candidate_fingerprint", ""),
                                                                undo=posted.get("undo") is True))
            except CrossoverV2Refused as exc:
                raise _refusing(exc) from exc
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
    later = walk.call(["status"])
    assert [one for one in later["next"] if "apply" in one["call"]] == [{**saved["next"][0], "why": ANY}]
    assert walk.next("apply")["base"] == {"source": "declared"}
    status_after = walk.call(["status"])
    assert (status_after["base"]["source"], status_after["stages"][stage]["applied"]) == ("applied", True)
    assert not any("apply" in one["call"] for one in status_after["next"])

    assert walk.verbs == ["status", "facts", "fit", "fit", "check", "save", "status", "apply", "status"]
    assert (status["base"]["source"], status["stages"][stage]["stale"]) == ("declared", False)
    assert [shlex.split(one["call"])[2] for one in saved["next"]] == ["apply", "measure"]
    if stage == "speaker":
        assert {role["take"] for role in facts["facts"]["roles"].values()} == {fit["take"]}


def test_a_speaker_round_with_corner_evidence_walks_through_the_table_by_next_alone(tmp_path, monkeypatch, capsys):
    from tests.active_speaker.crossover.test_tune_fit_topology import _with_corner_evidence  # lazy: that module imports this one
    _speaker(tmp_path, monkeypatch, mono_output_topology())
    _first_speaker_round(tmp_path)
    _with_corner_evidence(tmp_path)
    walk = _Walk(capsys, tmp_path / "work" / "speaker.json")

    walk.call(["status"])
    walk.next("facts")
    table = walk.next("fit")
    corner = {"fc_hz": table["table"]["rows"][1][0], "order": table["base"]["order"]}
    walk.next("fit", having=DOCUMENT, brief=json.dumps({"fc_hz": corner["fc_hz"]}))
    fitted = walk.next("fit", having=str(walk.document))
    walk.next("check", having=str(walk.document))

    assert walk.verbs == ["status", "facts", "fit", "fit", "fit", "check"]
    sections = json.loads(walk.document.read_text())["sections"]
    assert (sections["topology"], sorted(sections)) == (corner, ["driver", "topology"])
    # ADR-0475: the ready call pins the solved trims the row was priced with.
    assert sections["driver"]["pinned_trim_db"] == {role: one["trim"]["solved_db"] for role, one in fitted["roles"].items()}


def test_a_reset_with_nothing_applied_changes_no_stage_of_the_declared_tune(tmp_path, monkeypatch, capsys):
    _speaker(tmp_path, monkeypatch, mono_output_topology())
    _first_speaker_round(tmp_path)
    _daemon(tmp_path, monkeypatch)

    assert tune.main(["apply", "--reset", "room"]) == 0
    answer = json.loads(capsys.readouterr().out)

    assert (answer["changed"], answer["base"]) == ([], {"source": "declared"})
    assert [shlex.split(one["call"])[2:] for one in answer["next"]] == [["status"]]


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
    walk.call(["status", "--round", room.name])
    assert walk.next("facts")["subject"]["round_id"] == room.name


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
    each code once, names the run to plan, and prints no store path. That plan and the list of programs, on a speaker
    whose driver limits are not declared, name each missing limit and the page where the person sets it."""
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

    for asked, follows in ((words, words), (["plan"], ["status"])):
        assert tune.main(asked) == 1
        plan = json.loads(capsys.readouterr().out)
        assert plan["code"] == "program_measurement_inputs_invalid"
        assert plan["evidence"]["person_sets_at"] == speaker_url(SPEAKER_SETUP_PAGE_PATH)
        assert {issue.split(":")[0] for issue in plan["evidence"]["driver_issues"]} == {"woofer", "tweeter"}
        assert [shlex.split(one["call"])[2:] for one in plan["next"]] == [follows]
        assert speaker_url(SPEAKER_SETUP_PAGE_PATH) in plan["next"][0]["person"]


def test_a_speaker_with_no_driver_profile_is_led_to_the_page_that_sets_it(tmp_path, monkeypatch, capsys):
    """No driver safety profile at all: the plan refusal still names the page where the person sets the limits."""
    _speaker(tmp_path, monkeypatch, mono_output_topology())
    _first_speaker_round(tmp_path)
    base = _status(capsys)["base"]["id"]
    read = declaration_draft.load_design_draft
    monkeypatch.setattr(declaration_draft, "load_design_draft",
                        lambda *args, **kwargs: {**read(*args, **kwargs), "driver_safety_profile": None})

    assert tune.main(["plan", "--program", "branches/express", "--candidates", base]) == 1
    plan = json.loads(capsys.readouterr().out)
    assert plan["code"] == "program_measurement_inputs_invalid"
    assert {key: plan["evidence"][key] for key in ("driver_issues", "person_sets_at")} == {
        "driver_issues": [], "person_sets_at": speaker_url(SPEAKER_SETUP_PAGE_PATH)}


def test_a_forecast_on_an_applied_tune_that_no_longer_loads_is_refused(tmp_path, monkeypatch, capsys):
    """The applied tune's file holds a field this code does not know: a forecast grid refuses by that, not exit 0."""
    _, round_id = _stranded(tmp_path, monkeypatch, capsys)
    corner = tmp_path / "corner.json"
    corner.write_text(json.dumps({"kind": "jts_prescription", "schema": 1, "rationale": "the corner",
                                  "sections": {"topology": {"fc_hz": 3000, "order": 4}}}))

    code = tune.main(["check", str(corner), "--preview", "--round", round_id, "--vary", "topology.fc_hz=1800,3000",
                      "--out-dir", str(tmp_path / "grid")])
    answer = json.loads(capsys.readouterr().out)

    assert (code, answer["code"]) == (1, REASON_SAVED_TUNE_UNAVAILABLE)
    assert [shlex.split(one["call"])[2:] for one in answer["next"]] == [RESET_ALL]


def test_a_fit_sets_its_one_section_of_an_existing_document(tmp_path, monkeypatch, capsys):
    """``fit … --out`` on a document: its own section is set, the wrapper and every other section stay, and the
    answer lists the sections the file now holds; a file that is no document is refused and left as it was."""
    from tests.active_speaker.crossover.test_tune_fit_topology import _with_corner_evidence  # lazy: that module imports this one
    _speaker(tmp_path, monkeypatch, mono_output_topology())
    _first_speaker_round(tmp_path)
    _with_corner_evidence(tmp_path)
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


#: The call that leaves an applied tune that does not load: it plays the declared tune.
RESET_ALL = ["apply", "--reset", "all"]


def _applied(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
             stage: str = "speaker") -> tuple[_Walk, str]:
    """A walk to an applied tune, with the round it was designed on: a room tune is that of a normal stereo pair."""
    _speaker(tmp_path, monkeypatch, _full_range_stereo() if stage == "room" else mono_output_topology())
    _bank_room_round(tmp_path, _FEATURED) if stage == "room" else _first_speaker_round(tmp_path)
    _daemon(tmp_path, monkeypatch)
    walk = _Walk(capsys, tmp_path / "work" / f"{stage}.json")
    round_id = walk.call(["status"])["stages"][stage]["round"]
    for verb, having in (("facts", ""), ("fit", ""), ("fit", DOCUMENT), ("check", str(walk.document)), ("save", ""),
                         ("apply", "")):
        walk.next(verb, having=having)
    return walk, round_id


def test_undo_brings_back_the_last_other_tune_after_a_reset_that_changes_nothing(tmp_path, monkeypatch, capsys):
    walk, _ = _applied(tmp_path, monkeypatch, capsys)
    applied = walk.answers[-1]["applied"]["tune"]

    assert walk.call(["apply", "--reset", "speaker"])["changed"] == ["speaker"]
    assert walk.call(RESET_ALL)["changed"] == []

    assert walk.next("apply")["applied"]["tune"] == applied


def _stranded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> tuple[_Walk, str]:
    """A speaker whose applied tune was saved in a shape this code no longer reads (no backward support), and the
    walk that applied it; with the round it was designed on."""
    walk, round_id = _applied(tmp_path, monkeypatch, capsys)
    stored = Path(json.loads((tmp_path / "applied.json").read_text())["candidate_artifact_path"])
    stored.write_text(json.dumps({**json.loads(stored.read_text()), "a_field_from_another_version": 1}))
    return walk, round_id


def _plays(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, config: object) -> None:
    """The file that the speaker plays from now on."""
    monkeypatch.setenv("JASPER_CAMILLA_STATEFILE", str(tmp_path / "statefile.yml"))
    (tmp_path / "statefile.yml").write_text(f"config_path: {config}\n")


def _refused(argv: list[str], capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    assert tune.main(argv) == 1
    return json.loads(capsys.readouterr().out)


@pytest.mark.parametrize("first", ["status", "check"])
def test_an_applied_tune_that_no_longer_loads_is_left_by_the_first_next_call(first, tmp_path, monkeypatch, capsys):
    """``status`` and a refusal both lead to ``apply --reset all``; made as printed, it plays the declared tune and
    ``status`` is healthy again, the rounds kept; ``--reset <stage>`` leads there too."""
    walk, round_id = _stranded(tmp_path, monkeypatch, capsys)
    if first == "status":
        status = walk.call(["status"])
        assert (status["base"]["source"], status["base"]["reason"]) == ("applied", REASON_SAVED_TUNE_UNAVAILABLE)
        assert "person_saves_tune_at" not in status["base"] and "person" not in status["next"][0]
        led = status
    else:
        led = _refused(["check", str(walk.document), "--round", round_id], capsys)
        assert led["code"] == REASON_SAVED_TUNE_UNAVAILABLE and "person" not in led["next"][0]
        walk.answers.append(led)
    assert shlex.split(led["next"][0]["call"])[2:] == RESET_ALL
    for stage in (["--reset", "room"], [*RESET_ALL[1:], "--keep-timing"]):  # the timing cannot be kept from it
        refused = _refused(["apply", *stage], capsys)
        assert (refused["code"], shlex.split(refused["next"][0]["call"])[2:]) == (REASON_SAVED_TUNE_UNAVAILABLE, RESET_ALL)

    reset = walk.next("apply")
    healthy = walk.call(["status"])

    assert reset["applied"]["tune"] == healthy["tune"]["id"] == walk.answers[0]["base"]["id"]
    assert reset["base"] == {"source": "declared"} and "apply" not in [shlex.split(one["call"])[2] for one in reset["next"]]
    assert healthy["base"]["source"] == "applied" and "reason" not in healthy["base"]
    assert [shlex.split(one["call"])[2:4] for one in healthy["next"]] == [["facts", "--round"]]
    assert healthy["stages"]["speaker"]["round"] == round_id
    # The tune before the reset is the one that does not load: an undo refuses by that and leads to status.
    undo = _refused(["apply", "--undo"], capsys)
    assert undo["code"] == REASON_SAVED_TUNE_UNAVAILABLE
    assert [shlex.split(one["call"])[2:] for one in undo["next"]] == [["status"]]


@pytest.mark.parametrize(("topology", "tweeter"), [
    (mono_output_topology, "DE250"), (_rear_topology, "F110M-8"), (_full_range_stereo, ""),
], ids=["other_tweeter", "rear_woofer_added", "normal_speaker"])
def test_a_tune_made_for_another_speaker_is_no_base_and_its_reset_leads_on(topology, tweeter, tmp_path, monkeypatch, capsys):
    """Its drivers or its layout changed after the apply. The first call plays the declared tune, and each call that
    answer names is one that this speaker offers. The old tune is not offered, also not after a setup reset, which
    deletes the record and keeps the saved tunes."""
    walk, _ = _applied(tmp_path, monkeypatch, capsys)
    tune_id = walk.answers[-1]["applied"]["tune"]
    save_output_topology(topology(), tmp_path / "output_topology.json")
    if tweeter:
        (tmp_path / "draft.json").write_text(json.dumps(standard_design_draft(topology())).replace("F110M-8", tweeter))
    _plays(tmp_path, monkeypatch, tmp_path / "parked.yml")

    status = walk.call(["status"])
    assert (status["tune"]["layers"], [name for name, stage in status["stages"].items() if stage["applied"]]) == ([], [])
    assert (status["base"]["source"], status["base"]["reason"]) == ("applied", REASON_SAVED_TUNE_UNAVAILABLE)
    assert shlex.split(status["next"][0]["call"])[2:] == RESET_ALL
    refused = _refused(["apply", "--reset", "room"], capsys)
    assert (refused["code"], shlex.split(refused["next"][0]["call"])[2:]) == (REASON_SAVED_TUNE_UNAVAILABLE, RESET_ALL)

    reset = walk.next("apply")
    plans = [preset(shlex.split(one["call"])[4]).purpose for one in reset["next"] if shlex.split(one["call"])[2] == "plan"]
    healthy = walk.call(["status"])
    assert set(plans) <= set(healthy["speaker"]["programs"])
    assert healthy["base"]["source"] == "applied" and "reason" not in healthy["base"]
    (tmp_path / "applied.json").unlink()
    for answer in (status, walk.call(["status"])):
        assert ["apply", tune_id] not in [shlex.split(one["call"])[2:] for one in answer["next"]]


@pytest.mark.parametrize(("plays", "applied"), [
    ("applied", True), ("another", False), ("pair", True), ("unknown", True),
])
def test_a_tune_that_the_speaker_does_not_play_is_not_applied(plays, applied, tmp_path, monkeypatch, capsys):
    """A layout change and back leaves the record of a tune that does not play. The pair's own file keeps its layers."""
    walk, _ = _applied(tmp_path, monkeypatch, capsys, "room")
    tune_id = walk.answers[-1]["applied"]["tune"]
    _plays(tmp_path, monkeypatch, {"applied": json.loads((tmp_path / "applied.json").read_text())["config"]["path"],
                                   "unknown": ""}.get(plays, tmp_path / "other.yml"))
    monkeypatch.setattr(tune_applied, "load_config", lambda: GroupingConfig(
        enabled=plays == "pair", role="leader", channel="left", bond_id="b", leader_addr="", buffer_ms=400, codec="flac", error=None))

    status = walk.call(["status"])
    shown = {program["id"]: program["applied"] for program in load_setup_view()["programs"]}

    assert (status["stages"]["room"]["applied"], "room" in status["tune"]["layers"], shown["room"]) == (applied,) * 3
    assert (["apply", tune_id] in [shlex.split(one["call"])[2:] for one in status["next"]]) is not applied


def test_a_mono_speaker_with_the_tune_of_a_stereo_pair_is_told_that_its_tuning_is_not_built(tmp_path, monkeypatch, capsys):
    """It plays flat, so no call is to leave that tune."""
    walk, _ = _applied(tmp_path, monkeypatch, capsys, "room")
    save_output_topology(mono_output_topology(mode="full_range_passive"), tmp_path / "output_topology.json")

    assert [shlex.split(one["call"])[2:] for one in walk.call(["status"])["next"]] == [["status", "--rounds"]]
    assert _refused(RESET_ALL, capsys)["code"] == REASON_SPEAKER_SHAPE_UNSUPPORTED


@pytest.mark.parametrize("stage", ["speaker", "room"])
def test_a_damaged_applied_record_is_no_base_and_the_reset_replaces_it(stage, tmp_path, monkeypatch, capsys):
    """The tune that plays is unknown, so no run or document builds on the declared tune in its place, and the last
    saved tune is offered. A normal speaker needs no readable draft for that."""
    walk, _ = _applied(tmp_path, monkeypatch, capsys, stage)
    tune_id = walk.answers[-1]["applied"]["tune"]
    (tmp_path / "applied.json").write_bytes(b"\xff\xfe\x80")
    if stage == "room":
        (tmp_path / "draft.json").write_text("{")

    status = walk.call(["status"])
    assert (status["base"]["source"], status["base"]["reason"]) == ("applied", REASON_SAVED_TUNE_UNAVAILABLE)
    assert ["apply", tune_id] in [shlex.split(one["call"])[2:] for one in status["next"]]
    assert _refused(["apply", "--reset", "room"], capsys)["code"] == REASON_SAVED_TUNE_UNAVAILABLE

    reset = walk.next("apply")
    healthy = walk.call(["status"])

    assert reset["applied"]["tune"] == healthy["tune"]["id"] == walk.answers[0]["base"]["id"]
    assert healthy["base"]["source"] == "applied" and "reason" not in healthy["base"]


@pytest.mark.parametrize("change", ["no_declared_tune", "a_driver_is_not_declared", "a_driver_of_the_last_layout",
                                    "research_of_the_last_layout"])
def test_an_applied_tune_that_is_no_base_leads_to_the_page_until_the_speaker_is_declared(change, tmp_path, monkeypatch, capsys):
    """``apply --reset all`` cannot help before that: ``status`` keeps the page, and the reset and ``plan`` refuse with it."""
    _stranded(tmp_path, monkeypatch, capsys)
    if change == "no_declared_tune":
        (tmp_path / "draft.json").unlink()
    elif change == "a_driver_is_not_declared":
        save_output_topology(_rear_topology(), tmp_path / "output_topology.json")
    elif change == "research_of_the_last_layout":
        save_output_topology(_active_topology("stereo", "active_2_way"), tmp_path / "output_topology.json")
    else:
        draft = json.loads((tmp_path / "draft.json").read_text())
        draft["manual_settings"] = {"drivers": [{"role": "woofer", "target_id": "mono:woofer:rear", "gain_offset_db": -1}]}
        (tmp_path / "draft.json").write_text(json.dumps(draft))

    status = _status(capsys)
    for argv in (RESET_ALL, ["plan"], ["plan", "--program", "speaker"]):
        assert _refused(argv, capsys)["next"][0]["person"]

    assert status["base"]["person_saves_tune_at"] and status["next"][0]["person"]
    assert RESET_ALL not in [shlex.split(one["call"])[2:] for one in status["next"]]


def test_a_reset_with_nothing_applied_and_no_declared_tune_refuses_to_status(tmp_path, monkeypatch, capsys):
    _speaker(tmp_path, monkeypatch, mono_output_topology())

    refused = _refused(RESET_ALL, capsys)

    assert refused["code"] == "measurement_baseline_unavailable"
    assert [shlex.split(one["call"])[2:] for one in refused["next"]] == [["status"]]


@pytest.mark.parametrize("age_s", [0.0, MAX_WALL_CLOCK_CEILING_S + 60])
def test_a_run_a_restart_cut_leads_status_to_wait(age_s, tmp_path, monkeypatch, capsys):
    """A bundle left open on disk is a live run or a cut one while a run could still be held open: status names
    it and asks ``wait`` first. Older than that, or closed, status is as before."""
    _speaker(tmp_path, monkeypatch, mono_output_topology())
    _first_speaker_round(tmp_path)
    before = _status(capsys)
    info = open_bundle(mono_output_topology(), sessions_dir=tmp_path / "sessions",
                       now=time.time() - age_s)
    assert info is not None

    opened = _status(capsys)
    mark_state(Path(info["bundle_dir"]), "closed")
    closed = _status(capsys)

    if age_s:
        assert "run" not in opened and opened["next"] == before["next"]
    else:
        assert opened["run"] == {"open": info["session_id"], "started_at": info["started_at"]}
        assert shlex.split(opened["next"][0]["call"])[2:] == ["wait", "--timeout", "0"]
        assert opened["next"][1:] == before["next"][:3]
    assert "run" not in closed and closed["next"] == before["next"]
