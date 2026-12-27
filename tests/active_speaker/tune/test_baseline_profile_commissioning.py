# SPDX-FileCopyrightText: 2026 Jasper Curry
# SPDX-License-Identifier: Apache-2.0

"""The Save-to-speaker door (the baseline-profile review and apply in
`web.sound_active_speaker`): compile, validate, verify under the DSP lock,
then load; route and composer refusals; apply outcomes and rollback."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from jasper.active_speaker.tune.apply import load as apply_load
from jasper.active_speaker.tune import applied_record
from jasper.active_speaker.tune.bank import bank_candidate


@pytest.fixture
def commissioning_box(tmp_path, monkeypatch):
    from jasper.active_speaker.declaration.draft import load_design_draft
    from tests.web.test_correction_crossover_endpoints import _seed_baseline_apply_environment, _FakeApplyCam

    topology, _ = _seed_baseline_apply_environment(monkeypatch, tmp_path)
    draft = load_design_draft()
    draft["manual_settings"]["drivers"][1]["gain_offset_db"] = -11.0
    draft["driver_research"]["crossover_candidates"][0].update(
        delay_target_role="woofer", delay_ms=0.35, upper_polarity="inverted",
    )
    (tmp_path / "design_draft.json").write_text(json.dumps(draft))
    monkeypatch.setattr("jasper.sound.settings.saved_sound_layers", lambda: ([], 0.0))
    monkeypatch.setattr("jasper.web.sound_active_speaker.mux_socket_command", AsyncMock(return_value={}))
    monkeypatch.setattr("jasper.web.sound_active_speaker.trigger_reconcile", lambda **kw: {"ok": True})
    return topology, _FakeApplyCam()


@pytest.mark.parametrize("applied", [False, True], ids=["declared", "banked"])
async def test_accepted_candidate_can_compile_without_a_banked_candidate_id(monkeypatch, commissioning_box, applied):
    from dataclasses import replace
    from jasper.active_speaker.tune import applied as tune_applied
    from jasper.platform.json_fields import sha256_text
    from jasper.active_speaker.tune.bank import find_banked_candidate
    from jasper.active_speaker.tune.base import candidate_from_design_draft
    from jasper.active_speaker.capture import door
    from jasper.active_speaker.plan.speaker_inputs import measurement_role_channels
    from jasper.active_speaker.declaration.draft import load_design_draft
    from jasper.active_speaker.tune.compile import compile_tuning_graph, load_tuning_declaration
    from jasper.web import sound_active_speaker as web

    topology, cam = commissioning_box
    draft = load_design_draft()
    profile = load_tuning_declaration(topology, design_draft=draft)
    profile = replace(profile, role_channels=measurement_role_channels(profile.preset))
    if applied:
        candidate = replace(candidate_from_design_draft(topology, draft), role_attenuations_db={"woofer": -3.0, "tweeter": -8.0},
                            blend_correction=[{"biquad_type": "Peaking", "freq": 2000, "q": 1.0, "gain": -2.0}])
        prepared = applied_record.prepare_applied_baseline_profile(bank_candidate(candidate), declaration=profile, design_draft=draft)
        apply_load.persist_applied_baseline_profile(prepared, apply_state={"result": "success"})
    reviewed = web._active_speaker_baseline_profile_payload()
    assert reviewed["status"] == "ready_to_compile", reviewed["issues"]
    if applied:
        assert reviewed["source"]["measured_candidate_fingerprint"] == candidate.fingerprint
    candidate = find_banked_candidate(reviewed["source"]["measured_candidate_fingerprint"]).candidate
    if not applied:
        assert candidate.analysis["measurement_status"] == "unmeasured"
        assert not (candidate.linearization or candidate.blend_correction or candidate.room_correction or candidate.bass_extension)
        assert candidate.driver_corrections() == {
            "woofer": {"gain_db": 0.0, "delay_ms": 0.35, "inverted": False},
            "tweeter": {"gain_db": -11.0, "delay_ms": 0.0, "inverted": True},
        }
    lookup = Mock(side_effect=AssertionError("accepted candidate went to the bank"))
    monkeypatch.setattr(door, "find_banked_candidate", lookup)
    graph = door.bind_measurement_graph(profile, candidate=candidate, camilla_factory=Mock())
    assert graph.graph_yaml() == compile_tuning_graph(profile, scope="candidate", candidate=candidate)
    assert reviewed["config"]["sha256"] == sha256_text(graph.graph_yaml())
    result = await web._active_speaker_baseline_profile_apply_payload(camilla_factory=lambda: cam)
    assert result["status"] == "applied", result
    assert Path(cam.path).read_text() == graph.graph_yaml()
    assert tune_applied.load_applied_baseline_profile_state()["source"]["measured_candidate_fingerprint"] == candidate.fingerprint
    graph.select_scope("drivers")
    from jasper.active_speaker.tune.compile import emit_measurement_graph
    assert graph.graph_yaml() == emit_measurement_graph(profile)
    lookup.assert_not_called()


async def test_commissioning_validates_before_loading(monkeypatch, commissioning_box):
    from jasper.active_speaker.tune.apply import candidate as candidate_apply
    from jasper.web import sound_active_speaker as web

    _, cam = commissioning_box
    events = []
    validate = candidate_apply.validate_camilla_config
    load = cam.set_config_file_path
    def checked(path):
        events.append("validated")
        return validate(path)
    async def loaded(path, **kwargs):
        events.append("loaded")
        return await load(path, **kwargs)
    monkeypatch.setattr(candidate_apply, "validate_camilla_config", checked)
    monkeypatch.setattr(cam, "set_config_file_path", loaded)
    result = await web._active_speaker_baseline_profile_apply_payload(camilla_factory=lambda: cam)
    assert result["status"] == "applied"
    assert events == ["validated", "loaded"]


def test_commissioning_review_compiles_without_writing_the_config(commissioning_box):
    from jasper.web.sound_active_speaker import _active_speaker_baseline_profile_payload

    profile = _active_speaker_baseline_profile_payload()
    assert profile["status"] == "ready_to_compile"
    assert profile["permissions"] == {"may_compile": True}
    assert not Path(profile["config"]["path"]).exists()


@pytest.mark.parametrize("change,code", [
    ("trim", None),
    ("protection", "tweeter:required_highpass_missing"),
    ("validation", "baseline_config_validation_failed"),
])
async def test_commissioning_uses_current_draft_and_checks_protection_before_loading(tmp_path, monkeypatch, commissioning_box, change, code):
    from jasper.active_speaker.tune import applied as tune_applied
    from jasper.camilla.apply import CamillaConfigValidationResult, ValidationStatus
    from jasper.active_speaker.tune.apply import candidate as candidate_apply
    from jasper.web import sound_active_speaker as web

    _, cam = commissioning_box
    web._active_speaker_baseline_profile_payload()
    if change == "validation":
        monkeypatch.setattr(candidate_apply, "validate_camilla_config", lambda path:
                            CamillaConfigValidationResult(ValidationStatus.INVALID_CONFIG, str(path)))
    else:
        path = tmp_path / "design_draft.json"
        draft = json.loads(path.read_text())
        if change == "protection":
            for driver in (draft["manual_settings"]["drivers"][1], *draft["driver_research"]["drivers"]):
                driver.pop("recommended_highpass_hz", None)
                driver.pop("recommended_highpass_slope_db_per_octave", None)
            draft["manual_settings"]["drivers"][1].pop("required_protection_filters", None)
        else:
            draft["manual_settings"]["drivers"][1]["gain_offset_db"] = -12.0
        path.write_text(json.dumps(draft))
    result = await web._active_speaker_baseline_profile_apply_payload(camilla_factory=lambda: cam)
    if code is None:
        assert result["status"] == "applied"
        assert result["profile"]["recomposition_snapshot"]["corrections"]["tweeter"]["gain_db"] == -12.0
        return
    assert result["status"] == "blocked"
    assert code in {issue["code"] for issue in result["issues"]}
    assert cam.path is None
    assert tune_applied.load_applied_baseline_profile_state() is None


@pytest.mark.parametrize("route,code", [
    ("narrow", "active_playback_route_too_narrow"),
    ("missing", "baseline_playback_device_missing"),
])
async def test_commissioning_and_declaration_refuse_unusable_routes(monkeypatch, commissioning_box, route, code):
    from dataclasses import replace
    from jasper.active_speaker.graph import output_route
    from jasper.active_speaker.tune.compile import load_tuning_declaration
    from jasper.active_speaker.declaration.driver_fields import MeasurementGraphRefused
    from jasper.web import sound_active_speaker as web

    topology, cam = commissioning_box
    dac = output_route._dac_by_id(topology.hardware.device_id)
    dac = replace(dac, supports_active_outputd_lane=route == "narrow",
                  active_outputd_lane_channels=1 if route == "narrow" else None)
    monkeypatch.setattr(output_route, "_dac_by_id", lambda _: dac)
    with pytest.raises(MeasurementGraphRefused) as exc:
        load_tuning_declaration(topology)
    assert exc.value.code == code
    reviewed = web._active_speaker_baseline_profile_payload()
    result = await web._active_speaker_baseline_profile_apply_payload(camilla_factory=lambda: cam)
    assert reviewed["status"] == result["status"] == "blocked"
    assert code in {issue["code"] for issue in result["issues"]}
    assert cam.path is None


def test_a_saved_graph_may_name_only_the_device_of_the_route(commissioning_box):
    from jasper.active_speaker.declaration.driver_fields import MeasurementGraphRefused
    from jasper.active_speaker.tune.compile import load_tuning_declaration

    topology, _ = commissioning_box
    device = load_tuning_declaration(topology).playback_device
    assert load_tuning_declaration(topology, playback_device=device).playback_device == device
    with pytest.raises(MeasurementGraphRefused) as exc:
        load_tuning_declaration(topology, playback_device="hw:CARD=DAC,DEV=0")
    assert exc.value.code == "baseline_output_handoff_not_supported"


@pytest.mark.parametrize("error_kind,code", [
    ("graph", "measurement_candidate_speaker_mismatch"),
    ("candidate", "attenuation_out_of_range"),
    ("bank", "not_found"),
    ("emitter", "compose_refused"),
])
@pytest.mark.parametrize("phase", ["review", "apply_preflight"])
async def test_commissioning_maps_composer_refusals(monkeypatch, commissioning_box, error_kind, code, phase):
    from jasper.active_speaker.tune import compile as tune_compile
    from jasper.active_speaker.tune.apply import candidate as candidate_apply
    from jasper.active_speaker.tune.bank import CandidateBankRefusal
    from jasper.active_speaker.tune.candidate import MeasuredCrossoverCandidateError
    from jasper.active_speaker.declaration.preset import ActiveSpeakerConfigError
    from jasper.web import sound_active_speaker as web

    _, cam = commissioning_box
    error = {
        "graph": tune_compile.MeasurementGraphRefused(code, {}),
        "candidate": MeasuredCrossoverCandidateError(code),
        "bank": CandidateBankRefusal(code, "candidate unavailable"),
        "emitter": ActiveSpeakerConfigError("invalid graph"),
    }[error_kind]
    if phase == "review":
        monkeypatch.setattr(tune_compile, "compile_tuning_graph", Mock(side_effect=error))
        monkeypatch.setattr(candidate_apply, "compile_tuning_graph", Mock(side_effect=error))
        refused = web._active_speaker_baseline_profile_payload()
        assert refused["status"] == "blocked"
        assert refused["issues"][0]["code"] == code
    else:
        monkeypatch.setattr(candidate_apply, "load_tuning_declaration", Mock(side_effect=error))
    result = await web._active_speaker_baseline_profile_apply_payload(camilla_factory=lambda: cam)
    assert result["status"] == "blocked"
    assert result["issues"][0]["code"] == code
    assert cam.path is None


@pytest.mark.parametrize("outcome", ["applied", "apply_failed"])
async def test_commissioning_records_apply_outcomes(tmp_path, monkeypatch, caplog, commissioning_box, outcome):
    from jasper.active_speaker.tune import applied as tune_applied
    from jasper.web import sound_active_speaker as web
    from tests._log_events import event_fields

    _, cam = commissioning_box
    if outcome == "apply_failed":
        first = await web._active_speaker_baseline_profile_apply_payload(camilla_factory=lambda: cam)
        assert first["status"] == "applied"
        previous = tune_applied.load_applied_baseline_profile_state()
        load = cam.set_config_file_path
        calls = 0
        async def fail_once(path, **kwargs):
            nonlocal calls
            calls += 1
            return False if calls == 1 else await load(path, **kwargs)
        monkeypatch.setattr(cam, "set_config_file_path", fail_once)
    reviewed = web._active_speaker_baseline_profile_payload()
    caplog.clear()
    caplog.set_level("INFO", logger=apply_load.__name__)
    result = await web._active_speaker_baseline_profile_apply_payload(camilla_factory=lambda: cam)
    assert result["status"] == outcome
    started = event_fields(caplog, "correction.crossover_apply_started")
    assert started["candidate_fingerprint"] == reviewed["candidate_fingerprint"]
    if outcome == "apply_failed":
        failed = json.loads((tmp_path / "baseline_profile.json").read_text())
        assert failed["status"] == "apply_failed"
        assert failed["apply"] == result["apply"]
        assert failed["issues"][-1]["code"] == "baseline_profile_apply_failed"
        assert tune_applied.load_applied_baseline_profile_state() == previous
        rolled_back = event_fields(caplog, "correction.crossover_apply_rolled_back")
        assert rolled_back["rollback_attempted"] == rolled_back["rollback_succeeded"] == "true"
    else:
        succeeded = event_fields(caplog, "correction.crossover_apply_succeeded")
        assert succeeded["candidate_fingerprint"] == succeeded["applied_fingerprint"] == reviewed["candidate_fingerprint"]
