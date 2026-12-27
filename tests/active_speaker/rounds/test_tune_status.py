# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""``jts-tune status``: where tuning stands, read from the records (ADR-0460 §10).

The logic is pinned on the library (:mod:`jasper.active_speaker.rounds.status`); a few tests pin the verb.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from jasper.active_speaker.tune import applied as tune_applied, base as tune_base
from jasper.active_speaker import state_paths
from jasper.active_speaker.rounds import status as rounds_status
from jasper.active_speaker.tune import rear_recipe as rear_recipe_mod
from jasper.active_speaker.tune.applied_identity import applied_identity
from jasper.active_speaker.takes.bundle import open_bundle
from jasper.active_speaker.state_paths import SESSIONS_DIR_ENV
from jasper.active_speaker.rounds.setup_steps import build_commissioning_view
from jasper.active_speaker.takes import round_inputs as round_inputs_mod
from jasper.active_speaker.rounds.evidence import document as evidence_packet_document
from jasper.active_speaker.plan.vocabulary import POLARITY_INVERT
from jasper.active_speaker.takes.round_inputs import CLASSIFICATION_ARTIFACT
from jasper.active_speaker.refusals import (
    REASON_MEASURE_SPL_CALIBRATION_REQUIRED, REASON_MEASUREMENT_BASELINE_UNAVAILABLE,
    REASON_REGISTRY, SETUP_CALLS,
)
from jasper.active_speaker.declaration.driver_safety import DriverSafetyProfileError
from jasper.active_speaker.tune.candidate import MeasuredCrossoverAlignment
from jasper.active_speaker.capture.session_volume import MAX_WALL_CLOCK_CEILING_S
from jasper.active_speaker.tuning_calls import BIN, TUNE
from jasper.audio_measurement.geometry import rig
from jasper.audio_measurement.mic.calibration import store_calibration
from jasper.audio_measurement.evidence_reasons import TAKE_CURVES_NOT_BANKED, unavailable
from jasper.audio_measurement.mic.household import save_household_mic
from jasper.audio_measurement.geometry.rig import DeclaredGeometry
from jasper.cli import tune
from jasper.active_speaker.takes.round_inputs import default_out
from jasper.cli._refusal import EXIT_REFUSED, EXIT_UNREADABLE
from jasper.identity.reader import CROSSOVER_PAGE_PATH, SPEAKER_SETUP_PAGE_PATH
from jasper.output.topology import OutputTopology
from jasper.platform.json_fields import parse_utc_iso
from jasper.web import __main__ as web_main
from tests import nginx_site
from tests.active_speaker_fixtures import _candidate, _full_range_stereo, mono_output_topology, standard_design_draft
from tests.banked_round import store_banked_evidence
from tests.run_manifest_fixture import write_manifest
from tests.active_speaker.rounds.test_commissioning_coordinator import _applied_anchor
from tests.active_speaker.capture.test_program_admission import _profile_and_targets
from tests.active_speaker.crossover.test_blend_prescription import _bank_take_with_diagnostic, _bundle
from tests.active_speaker.tune.test_candidate_republish import _publish
from tests.active_speaker.drivers.test_driver_prescription import TWEETER_BAND, WOOFER_BAND, _classification, _draft, applied_profile
from tests.active_speaker.takes.test_round_inputs import _bank_packet

#: No test may read whatever sits at the on-Pi SSOT paths of the box running pytest.
pytestmark = pytest.mark.usefixtures("no_real_pi_paths")

#: The short answer's keys beside the envelope, held as a literal so a key dropped from the library
#: cannot vanish from both sides of a comparison.
_SHORT_KEYS = {"speaker", "stages", "tune", "base", "declared", "setup", "notes", "next"}
_ENVELOPE = {"view", "schema", "subject", "parameters"}
#: The call each program's next step starts with: a round, or for the rear the recipe, which needs no microphone.
STARTS = {**{program: ["plan", "--program", program] for program in ("speaker", "bass", "room")},
          "rear": ["fit", "rear", "--out", "<document.json>"]}


@pytest.fixture(autouse=True)
def bank(tmp_path, monkeypatch) -> Path:
    """The stores this suite reads: never the box's own, whose contents would move every answer."""
    root = tmp_path / "sessions"
    monkeypatch.setenv("JASPER_ACTIVE_SPEAKER_BASELINE_PROFILE_STATE", str(tmp_path / "unset-applied.json"))
    monkeypatch.setenv("JASPER_ACTIVE_SPEAKER_DESIGN_DRAFT_STATE", str(tmp_path / "unset-draft.json"))
    monkeypatch.setenv("JASPER_HOSTNAME", "jts3.local")
    monkeypatch.setattr("jasper.active_speaker.state_paths.sessions_dir", lambda: root)
    monkeypatch.setattr(rounds_status, "load_output_topology", mono_output_topology)
    monkeypatch.setattr(state_paths, "DEFAULT_CAMPAIGN_ROOT", tmp_path / "campaigns")
    _declare_setup(tmp_path, monkeypatch, mic=True, geometry=True)
    return root


#: A speaker and a microphone placed, and the cabinet that a rear stage is computed from.
_PLACED = DeclaredGeometry(speaker_height_m=0.9, mic_height_m=0.9, distance_m=1.0, cabinet_depth_m=0.25,
                           cabinet_width_m=0.2, cabinet_height_m=0.35, toe_in_degrees=0.0)


def _declare_setup(tmp_path: Path, monkeypatch, *, mic: bool, geometry: bool, sensitivity: bool = True) -> None:
    """The setup facts a run needs, each declared through its owner, or absent."""
    record = tmp_path / "household_mic.json"
    record.unlink(missing_ok=True)
    monkeypatch.setenv("JASPER_CORRECTION_HOUSEHOLD_MIC_PATH", str(record))
    monkeypatch.setenv("JASPER_CORRECTION_CALIBRATION_DIR", str(tmp_path / "cal"))
    monkeypatch.setattr(rig, "DEFAULT_PATH", str(tmp_path / "geometry.json"))
    if mic:
        header = "Sens Factor =-1.0dB\n" if sensitivity else ""
        save_household_mic(store_calibration(text=f"{header}20 -1\n100 0\n1000 1\n", provider="manual_upload", model="other",
                                             label="Lab mic", source="uploaded:lab.txt", sign_convention="response", root=tmp_path / "cal"))
    if geometry:
        _PLACED.save(tmp_path / "geometry.json")
    else:
        (tmp_path / "geometry.json").unlink(missing_ok=True)


def _save_starting_tune(monkeypatch, topology: OutputTopology) -> dict[str, Any]:
    """The design a person saves on the speaker page: a call then has a base, so its setup calls come first."""
    draft = standard_design_draft(topology)
    monkeypatch.setattr(tune_base, "load_output_topology_strict", lambda: topology)
    monkeypatch.setattr(tune_base, "load_design_draft", lambda **_kw: draft)
    return draft


def _rear_topology() -> OutputTopology:
    """The mono speaker with a rear woofer."""
    topology = mono_output_topology()
    group, = topology.speaker_groups
    channel = replace(group.channels[0], output_variant="rear", physical_output_index=2)
    return replace(topology, speaker_groups=(replace(group, channels=(*group.channels, channel)),))


def _speaker_dirs(tmp_path: Path, *, classification: dict[str, Any] | None = None, live: bool = False) -> Path:
    """A round: nested under bank/bundle/ like a real bank, or a live session's bare bundle."""
    session = _bundle(tmp_path / "live" if live else tmp_path / "bank" / "bundle")
    write_manifest(session)
    if classification is not None:
        default_out(round_inputs_mod.round_inputs(session), session, CLASSIFICATION_ARTIFACT
                                ).write_text(json.dumps(classification))
    if not live:
        store_banked_evidence(session.parent.parent)
    return session


def _tune(argv: list[str], capsys) -> tuple[int, dict[str, Any]]:
    code = tune.main(["status", *argv])
    return code, json.loads(capsys.readouterr().out)


def _tree(root: Path) -> dict[str, bytes]:
    return {str(path.relative_to(root)): path.read_bytes() for path in sorted(root.rglob("*")) if path.is_file()}


def _local(call: str) -> list[str]:
    """A printed call's words after its installed program: what ``jts-tune``'s parser reads."""
    words = shlex.split(call)
    assert words[:2] == ["sudo", f"{BIN}/{TUNE}"]
    return words[2:]


def _write_profile(tmp_path: Path, monkeypatch, profile: dict[str, Any]) -> None:
    path = tmp_path / "applied.json"
    path.write_text(json.dumps({**profile, "artifact_schema_version": tune_applied.SCHEMA_VERSION,
                                "kind": tune_applied.BASELINE_PROFILE_KIND}))
    monkeypatch.setenv("JASPER_ACTIVE_SPEAKER_BASELINE_PROFILE_STATE", str(path))


# --------------------------------------------------------------------------- #
# 1. one round, as three sections
# --------------------------------------------------------------------------- #


def test_a_round_status_offers_the_calls_that_read_it(tmp_path, capsys):
    source = _speaker_dirs(tmp_path / "source")
    rounds = []
    for index in (1, 2):
        destination = tmp_path / "rounds with spaces" / f"r{index}"
        shutil.copytree(source.parent.parent, destination)
        info_path = destination / "bundle" / source.name / "info.json"
        info = json.loads(info_path.read_text())
        info_path.write_text(json.dumps({**info, "started_at": index, "session_id": f"s{index}"}))
        rounds.append(destination)

    _, answer = rounds_status.round_status(rounds[1], detail=True)

    assert [_local(one["call"])[0] for one in answer["next"]] == ["view", "schema"]
    assert tune.main(_local(answer["next"][0]["call"])) == 0
    capsys.readouterr()


def test_a_fully_evidenced_round_reports_each_section_from_its_own_evidence(tmp_path):
    session = _speaker_dirs(tmp_path, classification=_classification())
    draft, applied = tmp_path / "draft.json", tmp_path / "applied-profile.json"
    draft.write_text(json.dumps(_draft()))
    applied.write_text(json.dumps(applied_profile(blend=[{"freq": 1000.0}])))
    packet = evidence_packet_document.build_crossover_evidence_packet(session, driver_draft_path=draft,
                                                            applied_profile_path=applied)

    sections = rounds_status.round_sections(packet, None)

    assert (sections["declared"]["status"], sections["declared"]["roles"]) == ("available", ["tweeter", "woofer"])
    assert sections["declared"]["passbands_hz"] == {"tweeter": list(TWEETER_BAND), "woofer": list(WOOFER_BAND)}
    assert (sections["banked"]["status"], sections["banked"]["classification"]["n_verdicts"]) == ("available", 2)
    assert sections["applied"]["from_applied_profile"] == {"status": "available", "n_filters": 1}


def test_a_live_round_is_built_from_the_resolvers_defaults(tmp_path, monkeypatch):
    session = _speaker_dirs(tmp_path, live=True)
    seen: dict[str, Any] = {}
    build = evidence_packet_document.build_crossover_evidence_packet

    def _spy(session_dir: Path, **kwargs: Any) -> dict[str, Any]:
        seen.update(kwargs, session_dir=session_dir)
        return build(session_dir, **kwargs)

    monkeypatch.setattr(evidence_packet_document, "build_crossover_evidence_packet", _spy)
    _, answer = rounds_status.round_status(session)

    assert seen == {
        "session_dir": session, "round_context": round_inputs_mod.round_inputs(session),
        "driver_draft_path": round_inputs_mod.DRIVERS_DEFAULT_PATH,
        "applied_profile_path": round_inputs_mod.APPLIED_PROFILE_DEFAULT_PATH,
        "declared_geometry_path": round_inputs_mod.DECLARED_GEOMETRY_DEFAULT_PATH,
    }
    # The default was read and found absent: the packet's own word, not a bespoke "not supplied".
    assert (answer["declared"]["status"], answer["declared"]["reason"]) == ("unavailable", "source_absent")
    assert answer["banked"]["classification"]["reason"] == "source_absent"
    assert answer["applied"]["from_applied_profile"]["reason"] == "source_absent"


def test_the_drivers_and_applied_profile_defaults_are_read(tmp_path, monkeypatch):
    """An empty incumbent is ``available`` with zero filters, never merged with a missing one: a
    prescription is a TOTAL."""
    draft, applied = tmp_path / "design_draft.json", tmp_path / "applied-profile.json"
    draft.write_text(json.dumps(_draft()))
    applied.write_text(json.dumps(applied_profile()))
    monkeypatch.setattr(round_inputs_mod, "DRIVERS_DEFAULT_PATH", draft)
    monkeypatch.setattr(round_inputs_mod, "APPLIED_PROFILE_DEFAULT_PATH", applied)

    _, answer = rounds_status.round_status(_speaker_dirs(tmp_path, live=True))

    assert (answer["declared"]["status"], answer["declared"]["roles"]) == ("available", ["tweeter", "woofer"])
    assert answer["applied"]["from_applied_profile"] == {"status": "available", "n_filters": 0}


def test_a_round_status_reads_the_builder_the_doors_read(tmp_path, monkeypatch):
    """Move the builder, and the status moves with it."""
    session = _speaker_dirs(tmp_path)
    monkeypatch.setattr(evidence_packet_document, "round_evidence", lambda *a, **k: {"session": {"bundle_session_id": "built"}})

    assert rounds_status.round_status(session)[1]["banked"]["bundle_session_id"] == "built"


@pytest.mark.parametrize("lateral, walk", [
    ({"status": "available", "n_takes": 8, "angles_deg": [-20, 0, 20]},
     {"status": "available", "n_takes": 8, "angles_deg": [-20, 0, 20], "elevations_deg": []}),
    ({"status": "available", "n_takes": 2, "angles_deg": [0], "elevations_deg": [0, 10]},
     {"status": "available", "n_takes": 2, "angles_deg": [0], "elevations_deg": [0, 10]}),
    (None, {"status": "unavailable", "reason": "source_absent", "n_takes": 0, "angles_deg": [], "elevations_deg": []}),
], ids=["flat walk", "raised walk", "no walk"])
def test_a_walk_is_read_from_its_accepted_takes(lateral, walk):
    packet = {"lateral_poses": lateral} if lateral else None
    assert rounds_status.round_sections(packet, None)["banked"]["walk"] == walk


@pytest.mark.parametrize("packet, packet_gap", [
    (None, unavailable("evidence_not_banked", "why the packet did not build")),
    ({"drivers": unavailable("source_absent", "why the drivers block is empty")}, None),
], ids=["the packet did not build", "a block is empty"])
def test_a_gap_reaches_status_as_its_code_and_its_detail(packet, packet_gap):
    declared = rounds_status.round_sections(packet, packet_gap)["declared"]

    expected = packet_gap or packet["drivers"]
    assert (declared["status"], declared["reason"], declared["detail"]) == ("unavailable", expected["reason"], expected["detail"])


def test_a_take_banked_before_its_pose_kind_is_a_gap_status_names(tmp_path):
    """Status refuses nothing: a packet a take cannot build is a gap naming the field (#2902)."""
    session = _speaker_dirs(tmp_path, live=True)
    take = _bank_take_with_diagnostic(session, "measure_01_a01")
    take.write_text(json.dumps({key: value for key, value in json.loads(take.read_text()).items() if key != "pose_kind"}))

    _, answer = rounds_status.round_status(session)

    assert (answer["declared"]["reason"], answer["declared"]["detail"]["field"], answer["next"]) == (
        TAKE_CURVES_NOT_BANKED, "pose_kind", [])


@pytest.mark.parametrize("named", ["no-such-round", "zz"])
def test_a_round_status_cannot_find_refuses_as_the_views_do(capsys, named):
    code, refusal = _tune(["--round", named], capsys)
    viewed_code = tune.main(["view", "--round", named])
    viewed = json.loads(capsys.readouterr().out)

    assert (code, refusal["code"]) == (viewed_code, "round_not_found")
    assert {key: refusal[key] for key in ("reason", "next")} == {key: viewed[key] for key in ("reason", "next")}
    assert _local(refusal["next"][0]["call"]) == ["status", "--rounds"]


def test_a_bank_input_the_currency_check_cannot_read_is_a_gap_with_a_registered_code(tmp_path, monkeypatch):
    session = _speaker_dirs(tmp_path)

    def unreadable(*_args, **_kwargs):
        raise OSError("no such design draft")

    monkeypatch.setattr(evidence_packet_document, "_contract_digests", unreadable)
    _, answer = rounds_status.round_status(session, detail=True)

    gap = answer["packet_contracts"]["error"]
    assert (answer["contract_current"], gap["status"], gap["detail"]) == (None, "unavailable", "no such design draft")
    assert gap["reason"] in REASON_REGISTRY


@pytest.mark.parametrize("reader, replacement, section, expected", [
    ("packet_driver_passbands_hz", lambda p: {"midrange": (300.0, 3000.0)}, lambda s: s["declared"]["roles"], ["midrange"]),
    ("packet_feature_classifications", lambda p: ("one", "two", "three"),
     lambda s: s["banked"]["classification"]["n_verdicts"], 3),
])
def test_each_state_comes_from_the_named_reader_its_gate_uses(tmp_path, monkeypatch, reader, replacement, section, expected):
    """The packet owns its layout; status asks it through the named readers."""
    session = _speaker_dirs(tmp_path, classification=_classification())
    monkeypatch.setattr(rounds_status, reader, replacement)

    assert section(rounds_status.round_status(session)[1]) == expected


def test_a_speaker_with_no_crossover_has_the_one_door_it_has(tmp_path):
    from jasper.active_speaker.declaration.draft import build_design_draft

    draft = tmp_path / "draft.json"
    draft.write_text(json.dumps(build_design_draft(mono_output_topology(mode="full_range_passive"), manual_settings={
        "drivers": [{"role": "full_range", "target_id": "mono:full_range", "measurement_band_hz": [45, 18000],
                     "hard_excitation_band_hz": [40, 20000], "required_protection_filters": []}]})))
    session = _speaker_dirs(tmp_path, classification=_classification())
    packet = evidence_packet_document.build_crossover_evidence_packet(session, driver_draft_path=draft)

    sections = rounds_status.round_sections(packet, None)

    assert (sections["declared"]["status"], sections["declared"]["roles"]) == ("available", ["full_range"])


# --------------------------------------------------------------------------- #
# 2. the speaker
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("refusal, expected", [
    (None, {"mono:woofer": {"role": "woofer", "cap_dbfs": 0.0, "cap_source": "class_default"},
            "mono:tweeter": {"role": "tweeter", "cap_dbfs": pytest.approx(-25.2),
                             "cap_source": "sensitivity_delta:class_default"}}),
    (DriverSafetyProfileError("manual_settings.drivers[0] names no output", code="manual_target_missing"), {}),
], ids=["published", "declaration-refused"])
def test_status_declares_each_drivers_cap_or_the_declarations_refusal(monkeypatch, refusal, expected):
    _topology, safety, _targets = _profile_and_targets(
        woofer_peak=None, tweeter_peak=None, sensitivities={"woofer": 84.0, "tweeter": 109.2})

    def load():
        if refusal is not None:
            raise refusal
        return {"driver_safety_profile": safety}

    monkeypatch.setattr(rounds_status, "load_design_draft", load)
    declared = rounds_status.speaker_status(detail=True)["declared"]

    assert {target: {key: one[key] for key in ("role", "cap_dbfs", "cap_source")}
            for target, one in declared["drivers"].items()} == expected
    assert declared.get("error") == (refusal.code if refusal else None)


def test_status_lists_the_banked_tunes_a_document_can_name(tmp_path, bank):
    plain = _candidate()
    flipped = _candidate(alignment=MeasuredCrossoverAlignment(delay_us=250.0, delay_role="tweeter", polarity=POLARITY_INVERT))
    filtered = _candidate(linearization={"woofer": {"filters": []}})
    for index, candidate in enumerate((plain, flipped, filtered)):
        _publish(bank, candidate, capture=f"capture-{index}")

    short = rounds_status.speaker_status()["base"]
    detail = rounds_status.speaker_status(detail=True)

    names = {one.fingerprint for one in (plain, flipped, filtered)}
    assert (short["n_banked"], set(short["banked"]) <= names) == (3, True)
    listed = {record["fingerprint"]: record for record in detail["banked_tunes"]}
    assert set(listed) == set(detail["base"]["banked"]) == names
    assert listed[flipped.fingerprint]["corner"] == {
        "between_roles": ["woofer", "tweeter"], "fc_hz": 1600.0, "filter_type": "Linkwitz-Riley",
        "slope_db_per_octave": 24.0}
    assert listed[flipped.fingerprint]["alignment"] == {"polarity": POLARITY_INVERT, "delay_us": 250.0, "delay_role": "tweeter"}


@pytest.mark.parametrize("trial", [False, True])
def test_status_names_the_last_saved_tune_or_the_trial_banked_after_it(tmp_path, monkeypatch, bank, trial):
    """The trial ranks below the older pair round, which alone the rear is designed on; no round bundle on disk
    hides it."""
    topology = _rear_topology()
    monkeypatch.setattr(rounds_status, "load_output_topology", lambda: topology)
    draft = _save_starting_tune(monkeypatch, topology)
    identity = {"layer_fingerprints": tune_base.declared_layer_fingerprints()}
    tune_ = replace(tune_base.candidate_from_design_draft(topology, draft), analysis={"evidence": {"prescriptions": {}}})
    _bank_packet(tmp_path / "campaigns" / "pair", identity, "rear/pair",
                 sets=[{"takes": [{"selected": True, "cleared_layers": ["rear_calibration"]}]}])
    if trial:
        _bank_packet(tmp_path / "campaigns" / "trial", identity, "rear/express",
                     sets=[{"candidate_id": name, "takes": [{"selected": True}]} for name in ("a", "b")])
        os.utime(tmp_path / "campaigns" / "trial", (3, 3))
    os.utime(tmp_path / "campaigns" / "pair", (1, 1))
    os.utime(_publish(bank, tune_), (2, 2))

    answer = rounds_status.speaker_status()

    assert answer["stages"]["rear"]["round"] == "pair"
    calls = [_local(one["call"]) for one in answer["next"]]
    applies, measure = [["apply", tune_.fingerprint]], ["plan", "--program", "speaker"]
    assert calls == [["facts", "--round", "pair"], *([] if trial else applies), measure,
                     *([["view", "candidates", "--round", "trial"]] if trial else [])]


@pytest.mark.parametrize("layers,after_apply_s,named", [((), 10, 1), (("speaker",), 10, 1), (("speaker",), -10, 0)],
                         ids=["waits-with-no-base", "decided-layer", "older-than-the-apply"])
def test_status_names_a_trial_once_until_an_apply(tmp_path, monkeypatch, layers, after_apply_s, named):
    profile = _applied_anchor(layers=layers)
    _write_profile(tmp_path, monkeypatch, profile)
    directory = tmp_path / "campaigns" / "trial"
    _bank_packet(directory, applied_identity(profile), "speaker/mark",
                 sets=[{"candidate_id": name, "takes": [{"selected": True}]} for name in ("a", "b")])
    banked_at = parse_utc_iso(profile["applied_at"]) + after_apply_s
    os.utime(directory, (banked_at, banked_at))

    calls = [_local(one["call"]) for one in rounds_status.speaker_status()["next"]]

    assert calls.count(["view", "candidates", "--round", "trial"]) == named


@pytest.mark.parametrize("hostname", ["jts.local", "jts3.local", "kitchen.local"])
def test_every_printed_url_follows_the_configured_hostname(monkeypatch, hostname):
    """A hard-coded name sends its reader to another box."""
    monkeypatch.setenv("JASPER_HOSTNAME", hostname)

    answer = rounds_status.speaker_status(detail=True)

    assert answer["speaker"]["hostname"] == hostname
    assert answer["speaker"]["crossover_url"] == f"http://{hostname}/sound/speaker/crossover/"
    assert answer["speaker"]["declaration_url"] == answer["base"]["person_saves_tune_at"] == f"http://{hostname}/sound/speaker/"
    for other in {"jts.local", "jts3.local", "kitchen.local"} - {hostname}:
        assert f"http://{other}" not in json.dumps(answer)


def test_the_handoff_url_survives_an_unset_hostname(monkeypatch):
    monkeypatch.delenv("JASPER_HOSTNAME", raising=False)

    assert rounds_status.speaker_status(detail=True)["speaker"]["crossover_url"].startswith("http://jts.local/")


def test_the_handoff_page_is_the_one_the_household_actually_opens():
    from jasper.web.nav import entry

    assert entry(CROSSOVER_PAGE_PATH).label == "Measurement"


def test_every_path_status_prints_is_a_page_the_speaker_serves():
    assert nginx_site.upstream("full", CROSSOVER_PAGE_PATH)
    assert nginx_site.upstream("full", SPEAKER_SETUP_PAGE_PATH) == (
        f"127.0.0.1:{web_main.PORT}{SPEAKER_SETUP_PAGE_PATH}"
    )
    assert any(SPEAKER_SETUP_PAGE_PATH in page.paths for page in web_main.PAGES)


def _no_call_is_status_itself(answer: dict[str, Any]) -> None:
    assert answer["next"]
    for one in answer["next"]:
        assert _local(one["call"]) != ["status"]
        tune.build_parser().parse_args(_local(one["call"]))


@pytest.mark.parametrize("designed,page", [(True, False), (False, True)], ids=["new-speaker", "no-ready-design"])
def test_status_names_the_base_a_call_uses_and_its_source(tmp_path, monkeypatch, bank, capsys, designed, page):
    """Nothing applied: the declared tune (ADR-0465); when it cannot be made, the page where the person makes one,
    and the first call says so. An applied tune that does not load is ``test_tune_walk``'s."""
    topology = mono_output_topology()
    draft = _save_starting_tune(monkeypatch, topology) if designed else standard_design_draft(topology)
    banked = _candidate()
    _publish(bank, banked, capture="capture-0")

    _, answer = _tune([], capsys)

    declared = tune_base.candidate_from_design_draft(topology, draft).fingerprint
    assert {key: answer["base"].get(key) for key in ("source", "id", "banked")} == {
        "source": "declared", "id": None if page else declared, "banked": [banked.fingerprint]}
    assert (answer["base"].get("person_saves_tune_at") == "http://jts3.local/sound/speaker/") is page
    assert _local(answer["next"][0]["call"]) == STARTS["speaker"]
    assert ("person" in answer["next"][0]) is page
    _no_call_is_status_itself(answer)
    if page:
        assert tune.main(["apply", "--reset", "room"]) == EXIT_REFUSED
        refused = json.loads(capsys.readouterr().out)
        assert refused["code"] == REASON_MEASUREMENT_BASELINE_UNAVAILABLE
        assert refused["next"][0]["person"] == answer["next"][0]["person"]


def test_an_unreadable_bank_is_a_context_error_not_an_empty_one(tmp_path, monkeypatch, capsys):
    def unreadable(**_kwargs):
        raise PermissionError(13, "Permission denied", str(tmp_path / "campaigns"))

    monkeypatch.setattr(rounds_status, "banked_candidates", unreadable)
    code, answer = _tune([], capsys)

    assert (code, answer["base"]["error"]) == (0, answer["context_error"]["reason"])
    assert answer["context_error"]["reason"] in REASON_REGISTRY


@pytest.mark.parametrize("argv", [["--program", "speaker"], ["--limit", "3"], ["--rounds", "--detail"]])
def test_a_flag_that_does_nothing_here_is_a_usage_refusal(capsys, argv):
    with pytest.raises(SystemExit) as exited:
        tune.main(["status", *argv])

    assert (exited.value.code, json.loads(capsys.readouterr().out)["code"]) == (EXIT_UNREADABLE, "usage")


@pytest.mark.parametrize("stale", [False, True])
@pytest.mark.parametrize("rear,layers,rounds,expected", [
    (False, (), {}, ("speaker", "layer_not_applied")),
    (True, ("speaker",), {"speaker": 1}, ("rear", "layer_not_applied")),
    (False, ("speaker", "bass", "room"), {"speaker": 1, "bass": 2, "room": 3}, (None, "complete")),
    (False, ("speaker", "bass", "room"), {}, (None, "complete")),
    (True, ("speaker", "rear", "bass", "room"), {}, (None, "complete")),
    (False, (), {"speaker": 1}, ("speaker", "round_available")),
])
def test_status_reports_stages_tune_and_next(tmp_path, monkeypatch, capsys, rear, layers, rounds, expected, stale):
    topology = _rear_topology() if rear else mono_output_topology()
    monkeypatch.setattr(rounds_status, "load_output_topology", lambda: topology)
    previous = {"tune": "f" * 64, "at": "2026-12-08T12:00:00Z", "graph": "e" * 64, "timing": {"delay_us": 22}}
    profile = {**_applied_anchor(layers=layers), **({"previous": previous} if stale else {})}
    _write_profile(tmp_path, monkeypatch, profile)
    programs = ("speaker", "rear", "bass", "room") if rear else ("speaker", "bass", "room")
    if stale:
        missing = next((name for name in programs if name not in layers), None)
        expected = ((missing, "round_stale" if missing in rounds else "layer_not_applied") if missing else
                    ("room", "upstream_changed") if "room" in rounds else (None, "complete"))
    recent = {}
    for name, age in rounds.items():
        directory = tmp_path / "campaigns" / name
        identity = applied_identity(profile)
        if stale:
            identity["layer_fingerprints"] = {**identity["layer_fingerprints"], "base": "previous"}
        _bank_packet(directory, identity, name)
        timestamp = parse_utc_iso(profile["applied_at"]) + age
        os.utime(directory, (timestamp, timestamp))
        recent[name] = {"round_dir": str(directory), "started_at": timestamp, "stale": stale,
                        "stale_by": ["speaker"] if stale else [], "base_stale_by": ["speaker"] if stale else []}
    packet_builder: list[Any] = []
    monkeypatch.setattr(evidence_packet_document, "round_evidence", lambda *a, **kw: packet_builder.append(kw))
    before = _tree(tmp_path)

    code, answer = _tune([], capsys)
    detail = rounds_status.speaker_status(detail=True)

    assert code == 0
    assert set(answer) == _SHORT_KEYS | _ENVELOPE
    assert answer["tune"]["id"] == "saved-speaker"
    assert answer["tune"].get("previous") == ({"tune": "f" * 12, "at": previous["at"]} if stale else None)
    assert answer["tune"]["layers"] == ["driver" if name == "speaker" else name
                                        for name in ("speaker", "room", "bass", "rear") if name in layers]
    assert {name: stage["applied"] for name, stage in answer["stages"].items()} == {name: name in layers for name in programs}
    assert {name: {key: stage.get(key) for key in ("round", "result", "stale", "stale_by", "set")}
            for name, stage in answer["stages"].items()} == {
        name: {"round": name, "result": "partial", "stale": stale, "stale_by": recent[name]["stale_by"] or None,
               "set": None} if name in rounds else dict.fromkeys(("round", "result", "stale", "stale_by", "set"))
        for name in programs}
    assert all(isinstance(stage.get("age_h", 0), int) for stage in answer["stages"].values())
    assert detail["next_program"] == dict(zip(("program", "reason_code"), expected))
    web_action = build_commissioning_view(topology, applied_profile=profile, recent_rounds=recent)["next_action"]
    assert (web_action["program"], web_action["reason_code"]) == expected
    # The applied tune is not banked here and no declared tune can be made: the first call says what the person
    # does first.
    _no_call_is_status_itself(answer)
    assert answer["next"][0]["person"]
    if expected[1] not in ("complete", "round_available"):
        assert STARTS[expected[0]] in [_local(one["call"]) for one in answer["next"]]
    assert packet_builder == []
    assert _tree(tmp_path) == before


@pytest.mark.parametrize("toe_in_degrees, plays", [(0.0, True), (25.0, True), (25.0, False)])
def test_status_discloses_a_rear_tune_fitted_to_another_cabinet_and_the_call_that_refits_it(
        tmp_path, monkeypatch, capsys, toe_in_degrees, plays):
    monkeypatch.setattr(rounds_status, "load_output_topology", _rear_topology)
    cabinet = DeclaredGeometry(speaker_height_m=0.9, mic_height_m=0.9, distance_m=1.0, cabinet_width_m=0.2,
                               cabinet_height_m=0.35, cabinet_depth_m=0.22, toe_in_degrees=0.0)
    rear = rear_recipe_mod.rear_recipe(cabinet, sides=1, sample_rate=48000)
    profile = _applied_anchor(layers=("speaker", "rear"))
    if not plays:
        monkeypatch.setenv("JASPER_CAMILLA_STATEFILE", str(tmp_path / "statefile.yml"))
        (tmp_path / "statefile.yml").write_text("config_path: /parked.yml\n")
    _write_profile(tmp_path, monkeypatch, {**profile, "config": {"path": "/tune.yml"}, "recomposition_snapshot": {
        **profile.get("recomposition_snapshot", {}), "rear_calibration": rear}})
    replace(cabinet, toe_in_degrees=toe_in_degrees).save(tmp_path / "geometry.json")

    code, answer = _tune([], capsys)

    stale = answer["tune"].get("rear_basis_stale")
    assert code == 0
    if not toe_in_degrees or not plays:
        assert stale is None and not any(_local(one["call"])[:2] == ["fit", "rear"] for one in answer["next"])
        return
    assert stale["code"] == rear_recipe_mod.REAR_BASIS_STALE
    assert stale["changed"] == [{"field": "toe_in_degrees", "was": 0.0, "now": toe_in_degrees}]
    assert _local(answer["next"][0]["call"]) == ["fit", "rear", "--out", "<document.json>"]


@pytest.mark.parametrize("count", [2, 35])
def test_detail_lists_bounded_recent_rounds_without_selecting_one(tmp_path, monkeypatch, capsys, count):
    live_root = tmp_path / "session store 'one'"
    monkeypatch.setattr("jasper.active_speaker.state_paths.sessions_dir", lambda: live_root)
    source = _speaker_dirs(tmp_path / "source")
    paths = []
    for index in range(count):
        banked = bool(index % 2)
        path = (tmp_path / "campaigns" if banked else live_root) / f"round '{index}"
        bundle = path / "bundle" / f"s{index}" if banked else path
        shutil.copytree(source, bundle)
        info = json.loads((bundle / "info.json").read_text())
        (bundle / "info.json").write_text(json.dumps({**info, "session_id": f"s{index}", "started_at": index}))
        if banked:
            store_banked_evidence(path)
        paths.append((path, bundle))
    before = _tree(tmp_path)

    answer = rounds_status.speaker_status(detail=True)

    assert len(answer["recent_rounds"]) == min(count, 32)
    for entry, (path, bundle) in zip(answer["recent_rounds"], reversed(paths), strict=False):
        assert entry == {"path": str(path), "bundle_session_dir": str(bundle)}
    assert _tree(tmp_path) == before


# --------------------------------------------------------------------------- #
# 3. the verb
# --------------------------------------------------------------------------- #


def _banked_speaker(tmp_path: Path, monkeypatch) -> None:
    """An applied tune that is banked, and its speaker round banked on it."""
    topology = mono_output_topology()
    draft = _save_starting_tune(monkeypatch, topology)
    candidate = _candidate(preset=tune_base.candidate_from_design_draft(topology, draft).source_preset)
    published = _publish(tmp_path / "sessions", candidate, capture="capture-0")
    profile = {**_applied_anchor(), "source": {"measured_candidate_fingerprint": candidate.fingerprint},
               "candidate_artifact_path": str(published)}
    _write_profile(tmp_path, monkeypatch, profile)
    _bank_packet(tmp_path / "campaigns" / "e712e1f3a23a", applied_identity(profile), "speaker")
    _bank_packet(tmp_path / "campaigns" / "e712ab000000", applied_identity(profile), "speaker")


def test_the_short_answer_is_small_and_every_next_call_runs_as_printed(tmp_path, monkeypatch, capsys):
    _banked_speaker(tmp_path, monkeypatch)

    code, answer = _tune([], capsys)
    printed = json.dumps(answer, separators=(",", ":"))

    assert code == 0 and set(answer) == _SHORT_KEYS | _ENVELOPE
    assert len(printed.encode()) <= 4000
    assert answer["base"]["source"] == "applied" and "person_saves_tune_at" not in answer["base"]
    assert len(answer["next"]) <= rounds_status.MAX_NEXT and all("person" not in one for one in answer["next"])
    _no_call_is_status_itself(answer)


def test_detail_keeps_the_long_answer(tmp_path, monkeypatch, capsys):
    _banked_speaker(tmp_path, monkeypatch)

    _, answer = _tune(["--detail"], capsys)

    assert {"recent_rounds", "banked_tunes", "next_program"} <= set(answer)
    assert "next_commands" not in answer


def test_a_round_is_named_by_a_unique_start_and_an_ambiguous_one_refuses_with_the_matches(tmp_path, monkeypatch, capsys):
    _banked_speaker(tmp_path, monkeypatch)
    before = _tree(tmp_path)

    code, answer = _tune(["--round", "e712e"], capsys)
    assert (code, answer["round"], answer["subject"]["round_id"]) == (0, "e712e1f3a23a", "e712e1f3a23a")
    assert _tree(tmp_path) == before

    with pytest.raises(SystemExit) as exited:
        tune.main(["status", "--round", "e712"])
    refusal = json.loads(capsys.readouterr().out)
    assert (exited.value.code, refusal["code"]) == (2, "id_ambiguous")
    assert set(refusal["evidence"]["matches"]) == {"e712e1f3a23a", "e712ab000000"}


def test_rounds_lists_one_short_row_per_banked_round(tmp_path, monkeypatch, capsys):
    _banked_speaker(tmp_path, monkeypatch)

    code, answer = _tune(["--rounds", "--program", "speaker", "--limit", "1"], capsys)

    assert (code, answer["truncated"], len(answer["rounds"])) == (0, True, 1)
    row = answer["rounds"][0]
    assert set(row) == {"round", "preset", "layout", "age_h", "result", "measured_applied_tune"}
    assert row["measured_applied_tune"] is True
    assert tune.build_parser().parse_args(_local(answer["next"][0]["call"])).round.endswith(row["round"])


# --------------------------------------------------------------------------- #
# 3. setup and notes
# --------------------------------------------------------------------------- #


def _setup_words(entry: dict[str, Any]) -> list[str]:
    """A setup call's words, after it runs through ``jts-tune``'s parser with a number for each one the person
    measures."""
    words = ["1" if word in ("<m>", "<mm>", "<degrees>") else word for word in _local(entry["call"])]
    tune.build_parser().parse_args(words)
    return words[:3]


def _flags(entry: dict[str, Any]) -> set[str]:
    return {word for word in _local(entry["call"]) if word.startswith("--")}


#: The surfaces an echo comes from: a gate counts only the declared ones.
_SURFACE_FLAGS = {"--ceiling-height-m", "--side-wall-m", "--cabinet-back-wall-mm"}
_PLACEMENT_FLAGS = {"--speaker-height-m", "--mic-height-m", "--distance-m"}


@pytest.mark.parametrize("cabinet", [None, DeclaredGeometry(cabinet_depth_m=0.22)])
def test_with_no_microphone_facts_the_setup_calls_come_first_and_say_what_the_person_gives(
        tmp_path, monkeypatch, capsys, cabinet):
    """The page declares the cabinet alone: a run still needs the heights and the distance, and the band is too good
    without the walls."""
    _save_starting_tune(monkeypatch, mono_output_topology())
    _declare_setup(tmp_path, monkeypatch, mic=False, geometry=False)
    if cabinet:
        cabinet.save(tmp_path / "geometry.json")

    _, answer = _tune([], capsys)

    assert answer["setup"] == {"mic": None, "geometry": "none"}
    assert [_setup_words(one) for one in answer["next"][:2]] == [["setup", "mic", "models"], ["setup", "geometry", "set"]]
    assert all(one["person"] for one in answer["next"][:2])
    assert _flags(answer["next"][1]) == {*_PLACEMENT_FLAGS, *_SURFACE_FLAGS, "--toe-in-degrees",
                                         *(() if cabinet else ("--cabinet-depth-mm",))}
    assert _local(answer["next"][2]["call"]) == STARTS["speaker"]


@pytest.mark.parametrize("topology, program", [
    (_full_range_stereo(), "room"),
    (replace(mono_output_topology(), speaker_groups=()), "speaker"),
], ids=["normal", "unconfigured"])
def test_only_a_speaker_known_to_be_active_is_asked_for_the_geometry(tmp_path, monkeypatch, capsys, topology, program):
    """Only a gated take uses it, and a speaker that is not configured can still turn out to be a normal one."""
    monkeypatch.setattr(rounds_status, "load_output_topology", lambda: topology)
    _declare_setup(tmp_path, monkeypatch, mic=False, geometry=False)

    _, answer = _tune([], capsys)

    assert answer["setup"]["geometry"] == "none"
    assert [_local(one["call"])[:2] for one in answer["next"]] == [STARTS[program][:2], ["setup", "mic"]]


@pytest.mark.parametrize("mode", ["active_3_way", "full_range_passive"])
def test_a_speaker_that_no_program_can_tune_is_sent_to_no_setup_and_no_run(mode, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(rounds_status, "load_output_topology", lambda: mono_output_topology(mode=mode))
    _declare_setup(tmp_path, monkeypatch, mic=False, geometry=False)

    _, answer = _tune([], capsys)

    assert [_local(one["call"]) for one in answer["next"]] == [["status", "--rounds"]]


_CABINET_FLAGS = {"--cabinet-width-mm", "--cabinet-height-mm", "--cabinet-depth-mm", "--toe-in-degrees"}


@pytest.mark.parametrize("geometry, asked", [
    (_PLACED, set()),
    (DeclaredGeometry(speaker_height_m=0.9, mic_height_m=0.9, distance_m=1.0), {*_SURFACE_FLAGS, *_CABINET_FLAGS}),
    (None, {*_PLACEMENT_FLAGS, *_SURFACE_FLAGS, *_CABINET_FLAGS}),
], ids=["all", "placement", "none"])
def test_an_empty_rear_stage_asks_for_the_cabinet_before_its_recipe_and_the_mic_after(
        tmp_path, monkeypatch, capsys, geometry, asked):
    """The recipe computes from the declared cabinet and refuses without it; it plays nothing. One call asks for all
    that is missing, so the person measures one time."""
    monkeypatch.setattr(rounds_status, "load_output_topology", _rear_topology)
    monkeypatch.setattr(rounds_status, "tuning_base", lambda **_kw: (None, None, "applied"))
    _write_profile(tmp_path, monkeypatch, _applied_anchor(layers=("speaker",)))
    _declare_setup(tmp_path, monkeypatch, mic=False, geometry=False)
    if geometry:
        geometry.save(tmp_path / "geometry.json")

    _, answer = _tune([], capsys)

    assert [_setup_words(one) for one in answer["next"]] == [
        *([["setup", "geometry", "set"]] if asked else []), ["fit", "rear", "--out"], ["setup", "mic", "models"]]
    assert not asked or _flags(answer["next"][0]) == asked


def test_with_both_declared_the_setup_key_is_small_and_next_is_the_run(capsys):
    _, answer = _tune([], capsys)

    assert answer["setup"] == {"mic": {"model": "other", "calibrated": True, "sensitivity": True}, "geometry": "declared"}
    assert _local(answer["next"][0]["call"]) == STARTS["speaker"]


def test_a_mic_whose_calibration_is_gone_is_uncalibrated_and_names_the_mic_call(tmp_path, monkeypatch, capsys):
    _save_starting_tune(monkeypatch, mono_output_topology())
    for stale in (tmp_path / "cal").rglob("*.json"):
        stale.unlink()

    _, answer = _tune([], capsys)

    assert answer["setup"]["mic"] == {"model": "other", "calibrated": False, "sensitivity": False}
    assert _setup_words(answer["next"][0]) == ["setup", "mic", "models"]


def test_a_calibration_with_no_sensitivity_puts_the_mic_step_first_with_the_preflight_s_person_text(
        tmp_path, monkeypatch, capsys):
    _save_starting_tune(monkeypatch, mono_output_topology())
    _declare_setup(tmp_path, monkeypatch, mic=True, geometry=True, sensitivity=False)

    _, answer = _tune([], capsys)

    assert answer["setup"]["mic"] == {"model": "other", "calibrated": True, "sensitivity": False}
    assert _setup_words(answer["next"][0]) == ["setup", "mic", "models"]
    assert answer["next"][0]["person"] == SETUP_CALLS[REASON_MEASURE_SPL_CALIBRATION_REQUIRED].person


def test_the_person_s_save_step_comes_before_the_missing_setup(tmp_path, monkeypatch, capsys):
    """No run starts before the person saves a starting tune, whatever the microphone and the placement are."""
    _declare_setup(tmp_path, monkeypatch, mic=False, geometry=False)

    _, answer = _tune([], capsys)

    assert answer["base"]["person_saves_tune_at"]
    assert _local(answer["next"][0]["call"]) == STARTS["speaker"] and answer["next"][0]["person"]
    assert [_setup_words(one) for one in answer["next"][1:]] == [["setup", "mic", "models"], ["setup", "geometry", "set"]]


def test_status_quotes_the_last_three_notes_and_detail_the_last_twenty(tmp_path, capsys):
    (tmp_path / "campaigns").mkdir()
    for index in range(25):
        assert tune.main(["note", f"note {index}"]) == 0
    capsys.readouterr()

    _, short = _tune([], capsys)
    _, detail = _tune(["--detail"], capsys)

    assert (short["notes"]["n"], [line.split(" ", 1)[1] for line in short["notes"]["latest"]]) == (
        25, ["note 22", "note 23", "note 24"])
    assert len(detail["notes"]["latest"]) == 20
    assert detail["setup"]["geometry_facts"]["declared"] == _PLACED.to_dict()
    assert detail["setup"]["calibration"]["provider"] == "manual_upload"
    assert "curve" not in detail["setup"]["calibration"]


@pytest.mark.parametrize("age_s, open_run", [(None, False), ("not-a-number", False),
                                             (MAX_WALL_CLOCK_CEILING_S + 60, False), (0.0, True)])
def test_an_open_bundle_is_a_run_only_while_its_start_reads_as_recent(age_s, open_run, tmp_path, monkeypatch):
    """A start stamp that cannot be read is no open run, as a missing one is: status answers, it never raises."""
    monkeypatch.setenv(SESSIONS_DIR_ENV, str(tmp_path / "sessions"))
    info = open_bundle(mono_output_topology(), sessions_dir=tmp_path / "sessions")
    assert info is not None
    path = Path(info["bundle_dir"]) / "info.json"
    stored = {key: value for key, value in json.loads(path.read_text()).items() if key != "started_at"}
    if age_s is not None:
        stored["started_at"] = age_s if isinstance(age_s, str) else time.time() - age_s
    path.write_text(json.dumps(stored))

    assert ("run" in rounds_status.speaker_status()) is open_run


@pytest.mark.parametrize("bass_round, bass_applied, trial, names_bass", [
    ("r3", False, False, True), ("r2", False, False, False), (None, False, False, False), ("r3", True, False, False),
    (None, False, True, False),
])
def test_the_room_row_names_the_bass_stage_designed_on_its_round(tmp_path, bass_round, bass_applied, trial, names_bass):
    """A trial is compared before anything is designed on it."""
    speaker = object.__new__(rounds_status._Speaker)
    row = {"set_id": "s", "stale": False, "banked_at": 0, "round_dir": str(tmp_path / "r3")}
    speaker.programs, speaker.untuned = ("speaker", "bass", "room"), False
    speaker.rounds = {"room": {**row, "round_id": "r3"}, **({"bass": {**row, "round_id": bass_round}} if bass_round else {})}
    speaker.layers = {"speaker": True, "bass": bass_applied}
    speaker.action, speaker.base = {"program": "room", "reason_code": "layer_not_applied"}, {}
    speaker.playing, speaker.tunes = None, []
    (tmp_path / "r3").mkdir()
    (tmp_path / "r3" / "packet.json").write_text(json.dumps({"sets": [
        {"candidate_id": tune_id, "takes": [{"selected": True}]} for tune_id in ("a", "b" if trial else "a")]}))

    first = [call for call in speaker.next([], []) if "--round r3" in call["call"]]

    assert [_local(call["call"]) for call in first] == [
        [*(["view", "candidates"] if trial else ["facts"]), "--round", "r3"]]
    assert ("bass" in first[0]["why"]) is names_bass
