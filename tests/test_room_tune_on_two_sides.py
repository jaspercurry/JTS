# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""A speaker with two sides gets one room correction for both (ADR-0467): fitted, checked,
saved, emitted on both program channels, proved, charged and applied as on a mono speaker."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from jasper.active_speaker.baseline_record import recomposition_snapshot_for
from jasper.active_speaker.candidate_bank import find_banked_candidate, publish_authored_candidate
from jasper.active_speaker.candidate_parts import program_charge_db
from jasper.active_speaker.crossover_v2.round_inputs import round_artifact_dir, round_inputs
from jasper.active_speaker.graph.bass_extension import desired_graph_approved, prove_desired_graph
from jasper.active_speaker.measured_crossover_candidate import (
    candidate_room_peqs, compile_candidate_config, prove_candidate_config,
)
from jasper.active_speaker.measurement_emit import compile_tuning_graph
from jasper.active_speaker.profile import SIDES_BY_LAYOUT
from jasper.audio_routes.output_topology_store import save_output_topology
from jasper.cli import tune
from jasper.web import correction_crossover_v2 as v2host
from jasper.web import correction_crossover_v2_apply as v2apply
from jasper.web import correction_crossover_v2_state as v2state

from tests.active_speaker_fixtures import (
    _active_topology, _full_range_mono, _full_range_stereo, declared_graph_fixture, research_design_draft,
    standard_design_draft,
)
from tests.test_correction_crossover_v2_endpoints import _bg_run_async, _FakeApplyAndVolumeCam
from tests.test_crossover_v2_tuning_scope import BASS_EXTENSION
from tests.test_tune_fit import _FEATURED, _bank_room_round

_FULL_RANGE = (_full_range_stereo, lambda topology: research_design_draft(topology, None))
_ACTIVE_2WAY = (lambda: _active_topology("stereo", "active_2_way"), standard_design_draft)


def _run(capsys: pytest.CaptureFixture[str], *argv: str) -> dict:
    code = tune.main(list(argv))
    answer = json.loads(capsys.readouterr().out)
    assert code == 0, answer
    return answer


def _room_tune(tmp_path: Path, capsys, monkeypatch, speaker):
    """``fit room`` with a boost, ``check`` and ``save``: the declaration, draft and saved tune."""
    monkeypatch.setenv("JASPER_ACTIVE_SPEAKER_SESSIONS_DIR", str(tmp_path / "sessions"))
    make_topology, make_draft = speaker
    topology = make_topology()
    draft = make_draft(topology)
    declaration, base = declared_graph_fixture(topology, draft)
    root, out = tmp_path / "candidates", tmp_path / "fitted.json"
    base_fingerprint = publish_authored_candidate(base, root=root).fingerprint
    on = ("--round", str(_bank_room_round(tmp_path, _FEATURED)), "--root", str(root))
    fitted = _run(capsys, "fit", "room", *on, "--base", base_fingerprint, "--brief", '{"boost": "any"}', "--out", str(out))
    assert fitted["cost"]["boost_total_db"] > 0.0
    _run(capsys, "check", str(out), *on)
    saved = _run(capsys, "save", str(out), *on)
    return declaration, draft, find_banked_candidate(saved["candidate_fingerprint"], root=root).candidate


@pytest.mark.parametrize("make_topology, equal", [(_full_range_stereo, True), (_full_range_mono, None)])
def test_the_room_schema_says_a_two_sided_speakers_lists_must_be_equal(tmp_path, capsys, make_topology, equal):
    topology = make_topology()
    _declaration, base = declared_graph_fixture(topology, research_design_draft(topology, None))
    bank = _bank_room_round(tmp_path, _FEATURED)
    artifact_dir, _reason = round_artifact_dir(round_inputs(bank).session_dir)
    (artifact_dir / "candidate.json").write_text(json.dumps(base.to_dict()))
    bounds = _run(capsys, "schema", "room", "--round", str(bank))["bounds"]
    assert bounds["sides"] == list(SIDES_BY_LAYOUT[base.source_preset.channel_map.layout])
    assert bounds.get("sides_must_be_equal") is equal


@pytest.mark.parametrize("bass", [False, True], ids=["room", "room_and_bass"])
@pytest.mark.parametrize("speaker", [_FULL_RANGE, _ACTIVE_2WAY], ids=["full_range_stereo", "active_stereo_2way"])
def test_a_stereo_room_tune_plays_one_list_on_both_sides_and_passes_the_graph_proofs(
        tmp_path, capsys, monkeypatch, speaker, bass):
    declaration, draft, tuned = _room_tune(tmp_path, capsys, monkeypatch, speaker)
    (filters,) = {json.dumps(side) for side in tuned.room_correction["sides"].values()}
    candidate = replace(tuned, bass_extension=BASS_EXTENSION) if bass else tuned
    text = compile_tuning_graph(declaration, candidate=candidate)
    graph = yaml.safe_load(text)
    room = [step for step in graph["pipeline"] if any(name.startswith("room_peq") for name in step.get("names", ()))]
    assert [(step["channels"], len(step["names"])) for step in room] == [([0, 1], len(json.loads(filters)))]
    assert graph["devices"]["volume_limit"] == 0.0
    prove_candidate_config(candidate, compile_candidate_config(
        candidate, playback_device="null", room_peqs=candidate_room_peqs(candidate)))
    proof = prove_desired_graph(declaration.topology, text,
                                snapshot=recomposition_snapshot_for(candidate, declaration=declaration, design_draft=draft))
    assert desired_graph_approved(proof), proof.issues


def test_the_room_lists_headroom_charge_counts_on_a_stereo_graph_as_on_a_mono_one(tmp_path, capsys, monkeypatch):
    mono_speaker = (_full_range_mono, _FULL_RANGE[1])
    charges = {}
    for name, speaker in (("stereo", _FULL_RANGE), ("mono", mono_speaker)):
        _declaration, _draft, tuned = _room_tune(tmp_path / name, capsys, monkeypatch, speaker)
        charges[name] = program_charge_db(tuned)
        assert program_charge_db(replace(tuned, room_correction={})) == 0.0
    assert charges["stereo"] == charges["mono"] > 0.0


def test_a_stereo_room_tune_applies_through_the_real_apply(tmp_path, capsys, monkeypatch):
    _declaration, _draft, tuned = _room_tune(tmp_path, capsys, monkeypatch, _FULL_RANGE)
    monkeypatch.setattr(v2state, "_state_path_override", tmp_path / "v2_state.json")
    monkeypatch.setattr(v2host, "resolve_conductor_context", lambda status: object())
    save_output_topology(tuned_topology := _full_range_stereo(), tmp_path / "output_topology.json")
    (tmp_path / "design_draft.json").write_text(json.dumps(research_design_draft(tuned_topology, None)))
    for name, file in (("OUTPUT_TOPOLOGY_PATH", "output_topology.json"),
                       ("ACTIVE_SPEAKER_DESIGN_DRAFT_STATE", "design_draft.json"),
                       ("ACTIVE_SPEAKER_MEASUREMENTS_STATE", "measurements_missing.json"),
                       ("ACTIVE_SPEAKER_BASELINE_PROFILE_STATE", "baseline_profile.json"),
                       ("ACTIVE_SPEAKER_BASELINE_CONFIG_PATH", "active_speaker_baseline.yml"),
                       ("DSP_APPLY_STATE_PATH", "dsp_apply_state.json")):
        monkeypatch.setenv(f"JASPER_{name}", str(tmp_path / file))
    publish_authored_candidate(tuned)
    cams: list[_FakeApplyAndVolumeCam] = []
    payload = v2apply.handle_v2_apply({"expected_candidate_fingerprint": tuned.fingerprint}, _bg_run_async,
                                      lambda: cams.append(_FakeApplyAndVolumeCam()) or cams[-1])
    assert payload["status"] == "applied", payload.get("issues")
    assert payload["expected_post_apply_offset_db"] == pytest.approx(-program_charge_db(tuned), abs=1e-3)
    (loaded,) = {cam.path for cam in cams if cam.path}
    graph = yaml.safe_load(Path(loaded).read_text())
    assert graph["devices"]["volume_limit"] == 0.0
    assert graph["pipeline"][0]["channels"] == [0, 1] and graph["pipeline"][0]["names"][0] == "room_peq_1"
