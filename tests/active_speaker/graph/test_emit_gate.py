# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from typing import Callable

import pytest
import yaml

from jasper.active_speaker.graph.emit.baseline import emit_active_speaker_baseline_config
from jasper.active_speaker.graph.emit.program import emit_active_speaker_program_config
from jasper.active_speaker.declaration.crossover_section import sections_by_role
from jasper.active_speaker.declaration.preset import ActiveSpeakerConfigError, ActiveSpeakerPreset, required_driver_roles
from jasper.active_speaker.graph.emit import (
    dynamic_bass, baseline as emit_baseline, program as emit_program,
    pipeline,
)
from jasper.active_speaker.graph.emit import program as camilla_yaml_emit_program
from jasper.active_speaker.graph.emit.parked import emit_active_speaker_parked_config
from jasper.active_speaker.graph.emit.document import _read_graph
from jasper.active_speaker.graph.emit.gates import (
    _assert_parked_outputs_muted, _assert_pipeline_references_closed,
    _assert_tweeter_outputs_protected,
)
from jasper.active_speaker.graph.names import program_protection_name
from jasper.active_speaker.graph.predicates import (
    TWEETER_PROTECTIVE_HP_MIN_CORNER_HZ,
    output_highpass_protected,
    pipeline_reference_closure_errors,
    unprotected_tweeter_outputs,
    view_from_yaml_dict,
)
from jasper.active_speaker.graph.proof.verdict import GRAPH_APPROVED_ACTIVE_RUNTIME
from jasper.active_speaker.graph.proof.dynamic_bass import classify_bass_extension_graph

from tests._log_events import event_fields
from tests.active_speaker.graph.test_runtime_contract import _dynamic_bass_descriptor
from tests.active_speaker_fixtures import _active_topology, _rear_pair, _three_way_preset, _two_way_preset
from jasper.bass_extension.dynamic_graph import PREFIX, validated_base_graph
from jasper.active_speaker.graph.emit.flat import emit_sound_config
from jasper.sound.profile import SoundProfile

ACTIVE_PCM = "hw:CARD=DAC8x,DEV=0"


def _preset(layout: str = "mono", way: int = 2) -> ActiveSpeakerPreset:
    raw = _two_way_preset(layout) if way == 2 else _three_way_preset(layout)
    return ActiveSpeakerPreset.from_mapping(raw)


def _view(text: str):
    return view_from_yaml_dict(yaml.safe_load(text))


def _program_protection(preset: ActiveSpeakerPreset) -> dict:
    return {role: () for role in required_driver_roles(preset.way_count)} | sections_by_role(
        preset.crossover_regions
    )


def _one_way_stereo_preset() -> ActiveSpeakerPreset:
    # The narrowest program graph that the emitter can build: one role, one capture
    # channel.
    return ActiveSpeakerPreset.from_mapping({
        "artifact_schema_version": 1,
        "kind": "jts_active_speaker_preset",
        "preset_id": "oneway-emit-gate-probe",
        "name": "one-way stereo probe",
        "way_count": 1,
        "channel_map": {
            "layout": "stereo",
            "outputs": [
                {"index": 0, "side": "left", "driver_role": "full_range", "label": "L"},
                {"index": 1, "side": "right", "driver_role": "full_range", "label": "R"},
            ],
        },
        "drivers": {"full_range": {"manufacturer": "Example", "model": "FR"}},
    })


def _hp_stripping(original: Callable[..., list[str]]) -> Callable[..., list[str]]:
    def _stripped(
        preset: ActiveSpeakerPreset, role: str, *args, **kwargs
    ) -> list[str]:
        names = original(preset, role, *args, **kwargs)
        if role == "tweeter":
            return [name for name in names if not name.endswith("_hp")]
        return names

    return _stripped


_FLAT_TWEETER_GRAPH = """\
filters:
  flat:
    type: Gain
    parameters: { gain: 0.0, mute: false }
pipeline:
  - type: Filter
    channels: [0, 1]
    names: [flat]
"""

# 2-way: the woofer is on ch0 and the tweeter on ch1.
_PROTECTED_ACTIVE_GRAPH = """\
filters:
  as_woofer_lp:
    type: BiquadCombo
    parameters: { type: LinkwitzRileyLowpass, freq: 1600.0, order: 4 }
  as_tweeter_hp:
    type: BiquadCombo
    parameters: { type: LinkwitzRileyHighpass, freq: 1600.0, order: 4 }
pipeline:
  - type: Filter
    channels: [0]
    names: [as_woofer_lp]
  - type: Filter
    channels: [1]
    names: [as_tweeter_hp]
"""


def test_predicate_flat_graph_with_tweeter_role_is_flagged() -> None:
    view = _view(_FLAT_TWEETER_GRAPH)
    assert unprotected_tweeter_outputs(view, tweeter_channels={1}) == (1,)


def test_predicate_protected_active_graph_is_allowed() -> None:
    view = _view(_PROTECTED_ACTIVE_GRAPH)
    assert output_highpass_protected(view, channel=1, allowed_channels={1}) is True
    assert unprotected_tweeter_outputs(view, tweeter_channels={1}) == ()


def test_predicate_passive_full_range_graph_is_not_over_blocked() -> None:
    view = _view(_FLAT_TWEETER_GRAPH)
    assert unprotected_tweeter_outputs(view, tweeter_channels=set()) == ()


def test_predicate_lowpass_does_not_satisfy_highpass_protection() -> None:
    # A low-pass leaves the low-frequency energy on the driver.
    view = _view(_PROTECTED_ACTIVE_GRAPH)
    assert output_highpass_protected(view, channel=0, allowed_channels={0}) is False


def test_predicate_fails_closed_on_empty_graph() -> None:
    view = _view("")
    assert unprotected_tweeter_outputs(view, tweeter_channels={1}) == (1,)


@pytest.mark.parametrize("text", ["", "pipeline: ["], ids=["empty", "not_yaml"])
def test_the_emit_gates_refuse_text_that_holds_no_graph(text) -> None:
    for gate, subject in (
        (_assert_tweeter_outputs_protected, _preset()), (_assert_pipeline_references_closed, _preset()),
        (_assert_parked_outputs_muted, 2),
    ):
        with pytest.raises(ActiveSpeakerConfigError):
            gate(_read_graph(text), subject)


_TOO_LOW_CORNER_GRAPH = """\
filters:
  as_tweeter_hp:
    type: BiquadCombo
    parameters: { type: LinkwitzRileyHighpass, freq: 100.0, order: 4 }
pipeline:
  - type: Filter
    channels: [1]
    names: [as_tweeter_hp]
"""


def test_predicate_too_low_tweeter_corner_is_flagged() -> None:
    # A tweeter driven at 100 Hz can move too far, and this one is about 25 dB more
    # sensitive than the woofer.
    assert TWEETER_PROTECTIVE_HP_MIN_CORNER_HZ == 400.0
    view = _view(_TOO_LOW_CORNER_GRAPH)
    assert unprotected_tweeter_outputs(view, tweeter_channels={1}) == (1,)


def test_predicate_corner_at_floor_is_allowed() -> None:
    graph = _TOO_LOW_CORNER_GRAPH.replace("freq: 100.0", "freq: 400.0")
    view = _view(graph)
    assert unprotected_tweeter_outputs(view, tweeter_channels={1}) == ()


def test_predicate_real_1600hz_preset_is_well_above_floor() -> None:
    view = _view(emit_active_speaker_baseline_config(_preset("mono", 2), playback_device=ACTIVE_PCM))
    assert unprotected_tweeter_outputs(view, tweeter_channels={1}) == ()


_PRE_SPLIT_PROGRAM_HP_GRAPH = """\
filters:
  program_hp:
    type: BiquadCombo
    parameters: { type: LinkwitzRileyHighpass, freq: 1600.0, order: 4 }
pipeline:
  - type: Filter
    channels: [0, 1]
    names: [program_hp]
"""


def test_predicate_pre_split_program_bus_hp_does_not_false_pass_tweeter() -> None:
    # GraphView drops the split Mixer, so channels [0, 1] here are the stereo
    # PROGRAM bus, and its high-pass proves nothing about the tweeter output.
    view = _view(_PRE_SPLIT_PROGRAM_HP_GRAPH)
    assert (
        output_highpass_protected(view, channel=1, allowed_channels={1}) is False
    )
    assert unprotected_tweeter_outputs(view, tweeter_channels={1}) == (1,)


def test_predicate_folded_per_role_step_covers_both_stereo_tweeters() -> None:
    # The emitter writes one step for the tweeters of both sides.
    graph = """\
filters:
  as_tweeter_hp:
    type: BiquadCombo
    parameters: { type: LinkwitzRileyHighpass, freq: 1600.0, order: 4 }
pipeline:
  - type: Filter
    channels: [1, 3]
    names: [as_tweeter_hp]
"""
    view = _view(graph)
    assert unprotected_tweeter_outputs(view, tweeter_channels={1, 3}) == ()


def test_native_bass_preserves_static_graph_on_solo():
    preset = _preset("stereo", 2)
    descriptor = _dynamic_bass_descriptor()
    base = yaml.safe_load(emit_active_speaker_baseline_config(preset, playback_device=ACTIVE_PCM))
    text = emit_active_speaker_baseline_config(preset, playback_device=ACTIVE_PCM, bass_extension=descriptor)
    payload = yaml.safe_load(text)
    assert validated_base_graph(payload, descriptor, (0, 2)) == base
    assert payload["devices"]["volume_limit"] == 0.0
    assert payload["filters"]["as_woofer_baseline_limiter"]["parameters"] == {"clip_limit": -1.0, "soft_clip": False}
    proof = classify_bass_extension_graph(
        _active_topology("stereo", "active_2_way"), evidence_source="desired",
        graph_text=text, applied_baseline_state={"recomposition_snapshot": {"bass_extension": descriptor}},
    )
    assert proof.allowed and proof.classification == GRAPH_APPROVED_ACTIVE_RUNTIME
    assert proof.details["bass_output_channels"] == [0, 2]


def test_native_bass_tamper_is_rejected_at_emit_and_runtime_boundaries(monkeypatch):
    preset = _preset("stereo", 2)
    descriptor = _dynamic_bass_descriptor()
    text = emit_active_speaker_baseline_config(preset, playback_device=ACTIVE_PCM, bass_extension=descriptor)
    tampered = text.replace("freq_target: 48.0", "freq_target: 45.0")
    assert tampered != text
    proof = classify_bass_extension_graph(
        _active_topology("stereo", "active_2_way"), evidence_source="desired", graph_text=tampered,
        applied_baseline_state={"recomposition_snapshot": {"bass_extension": descriptor}},
    )
    assert not proof.allowed
    assert "bass_extension_block_invalid" in {issue["code"] for issue in proof.issues}
    original = dynamic_bass.apply_dynamic_bass_graph

    def missing_detector(*args):
        payload = original(*args)
        del payload["filters"][f"{PREFIX}_detector_lowpass"]
        return payload

    monkeypatch.setattr(dynamic_bass, "apply_dynamic_bass_graph", missing_detector)
    with pytest.raises(ValueError):
        emit_active_speaker_baseline_config(preset, playback_device=ACTIVE_PCM, bass_extension=descriptor)


@pytest.mark.parametrize("descriptor", [None, {}])
def test_absent_bass_extension_preserves_ordinary_baseline_bytes(descriptor):
    preset = _preset("stereo", 2)
    ordinary = emit_active_speaker_baseline_config(preset, playback_device=ACTIVE_PCM)
    assert emit_active_speaker_baseline_config(preset, playback_device=ACTIVE_PCM, bass_extension=descriptor) == ordinary


def test_emit_gate_refuses_a_tweeter_without_its_highpass(monkeypatch) -> None:
    # DAC outputs are counted from 1; the mono 2-way preset has its tweeter on 2.
    original = pipeline._driver_baseline_filter_chain
    monkeypatch.setattr(
        pipeline, "_driver_baseline_filter_chain", _hp_stripping(original)
    )
    with pytest.raises(ActiveSpeakerConfigError, match=r"output\(s\) 2"):
        emit_active_speaker_baseline_config(
            _preset("mono", 2), playback_device=ACTIVE_PCM
        )


def test_emit_gate_logs_before_raising(monkeypatch, caplog) -> None:
    original = pipeline._driver_baseline_filter_chain
    monkeypatch.setattr(
        pipeline, "_driver_baseline_filter_chain", _hp_stripping(original)
    )
    with caplog.at_level("ERROR"):
        with pytest.raises(ActiveSpeakerConfigError):
            emit_active_speaker_baseline_config(
                _preset("mono", 2), playback_device=ACTIVE_PCM
            )
    fields = event_fields(caplog, "active_speaker.emit_gate")
    assert fields["result"] == "blocked_unprotected_tweeter"


@pytest.mark.parametrize("layout", ["mono", "stereo"])
@pytest.mark.parametrize("way", [2, 3])
def test_emit_gate_allows_protected_active_baseline(layout: str, way: int) -> None:
    yaml = emit_active_speaker_baseline_config(
        _preset(layout, way),
        playback_device=ACTIVE_PCM,
    )
    assert "pipeline:" in yaml


@pytest.mark.parametrize(
    "corrections",
    [
        {"woofer": {"gain_db": 0.01}},
        {"woofer": {"delay_ms": -0.01}},
        {"woofer": {"delay_ms": 20.01}},
    ],
)
def test_baseline_correction_safety_gate(
    corrections: dict[str, dict[str, float | bool]],
) -> None:
    with pytest.raises(ActiveSpeakerConfigError):
        emit_active_speaker_baseline_config(
            _preset("mono", 2),
            playback_device=ACTIVE_PCM,
            corrections=corrections,
        )


# CamillaDSP refuses a graph whose pipeline names a mixer that does not exist. The
# predicates above cannot see that, because GraphView drops the Mixer steps.
ROLE_CHANNELS = {"woofer": 0, "tweeter": 1}

_CLOSED_GRAPH = {
    "mixers": {"split_active_2way": {"channels": {"in": 2, "out": 2}}},
    "filters": {
        "active_startup_headroom": {"type": "Gain", "parameters": {"gain": 0.0}},
    },
    "pipeline": [
        {"type": "Filter", "channels": [0, 1], "names": ["active_startup_headroom"]},
        {"type": "Mixer", "name": "split_active_2way"},
    ],
}


def test_pipeline_reference_closure_errors_passes_a_closed_graph() -> None:
    assert pipeline_reference_closure_errors(_CLOSED_GRAPH) == ()


def test_pipeline_reference_closure_errors_catches_the_w6_run4_shape() -> None:
    broken = {
        **_CLOSED_GRAPH,
        "mixers": {"program_route_2way": {"channels": {"in": 2, "out": 2}}},
    }
    errors = pipeline_reference_closure_errors(broken)
    assert len(errors) == 1
    assert "split_active_2way" in errors[0]


def test_pipeline_reference_closure_errors_catches_dangling_filter() -> None:
    broken = {**_CLOSED_GRAPH, "filters": {}}
    errors = pipeline_reference_closure_errors(broken)
    assert len(errors) == 1
    assert "active_startup_headroom" in errors[0]


def test_pipeline_reference_closure_errors_reports_every_dangling_name_at_once() -> None:
    # CamillaDSP reports only the first missing name.
    broken = {**_CLOSED_GRAPH, "mixers": {}, "filters": {}}
    errors = pipeline_reference_closure_errors(broken)
    assert len(errors) == 2


def test_pipeline_reference_closure_errors_fails_closed_on_bad_shapes() -> None:
    assert pipeline_reference_closure_errors({"mixers": {}, "filters": {}}) != ()
    assert pipeline_reference_closure_errors("not a mapping") != ()


def test_assert_pipeline_references_closed_passes_the_real_program_config() -> None:
    preset = _preset("mono", 2)
    yaml_text = emit_active_speaker_program_config(
        preset, role_channels=ROLE_CHANNELS, playback_device=ACTIVE_PCM,
        protection_sections_by_role=_program_protection(preset),
    )
    _assert_pipeline_references_closed(_read_graph(yaml_text), preset)


def test_assert_pipeline_references_closed_passes_the_real_baseline_config() -> None:
    preset = _preset("mono", 2)
    yaml_text = emit_active_speaker_baseline_config(
        preset, playback_device=ACTIVE_PCM
    )
    _assert_pipeline_references_closed(_read_graph(yaml_text), preset)


def test_build_and_prove_refuses_program_graph_with_dropped_mixer(monkeypatch) -> None:
    original = emit_program._emit_role_routed_mixer

    def _renamed(*args, **kwargs):
        text = original(*args, **kwargs)
        return text.replace("split_active_2way", "program_route_2way", 1)

    monkeypatch.setattr(emit_program, "_emit_role_routed_mixer", _renamed)
    with pytest.raises(ActiveSpeakerConfigError, match="undefined mixer"):
        emit_active_speaker_program_config(
            _preset("mono", 2),
            role_channels=ROLE_CHANNELS,
            playback_device=ACTIVE_PCM,
            protection_sections_by_role=_program_protection(_preset("mono", 2)),
        )


def test_the_program_emitter_refuses_a_tweeter_without_its_highpass(monkeypatch, caplog) -> None:
    # The graph proof that runs next refuses this graph too, so the event names the gate that did.
    original = emit_program._emit_program_pipeline
    monkeypatch.setattr(emit_program, "_emit_program_pipeline", lambda *args, **kwargs: original(
        *args, **kwargs).replace(f"{program_protection_name('tweeter', 0)}, ", ""))
    preset = _preset("mono", 2)
    with caplog.at_level("ERROR"), pytest.raises(ActiveSpeakerConfigError):
        emit_active_speaker_program_config(
            preset, role_channels={"woofer": 0, "tweeter": 1}, playback_device=ACTIVE_PCM,
            protection_sections_by_role=_program_protection(preset))
    assert event_fields(caplog, "active_speaker.emit_gate")["result"] == "blocked_unprotected_tweeter"


def test_build_and_prove_refuses_baseline_graph_with_dropped_mixer(monkeypatch) -> None:
    original = emit_baseline._emit_split_mixer

    def _renamed(*args, **kwargs):
        text = original(*args, **kwargs)
        return text.replace("split_active_2way", "renamed_split_mixer", 1)

    monkeypatch.setattr(emit_baseline, "_emit_split_mixer", _renamed)
    with pytest.raises(ActiveSpeakerConfigError, match="undefined mixer"):
        emit_active_speaker_baseline_config(
            _preset("mono", 2), playback_device=ACTIVE_PCM
        )


def test_program_config_mixer_is_named_split_active_not_program_route() -> None:
    """The program mixer must have the name of the baseline split mixer: the pipeline
    and _ACTIVE_SPLIT_RE in jasper.active_speaker.graph.proof.loaded_graph both use it."""
    yaml_text = emit_active_speaker_program_config(
        _preset("mono", 2), role_channels=ROLE_CHANNELS, playback_device=ACTIVE_PCM,
        protection_sections_by_role=_program_protection(_preset("mono", 2)),
    )
    assert "split_active_2way" in yaml_text
    assert "program_route_2way" not in yaml_text


def test_program_config_round_trips_through_camillas_own_check(tmp_path) -> None:
    from jasper.camilla.apply import ValidationStatus, validate_camilla_config

    yaml_text = emit_active_speaker_program_config(
        _preset("mono", 2), role_channels=ROLE_CHANNELS, playback_device=ACTIVE_PCM,
        protection_sections_by_role=_program_protection(_preset("mono", 2)),
    )
    cfg_path = tmp_path / "program.yml"
    cfg_path.write_text(yaml_text)
    result = validate_camilla_config(cfg_path)
    if result.status == ValidationStatus.MISSING:
        pytest.skip("camilladsp binary not installed in this environment")
    assert result.status == ValidationStatus.VALID, result.stderr_tail


_VOLUME_LIMIT_EMITTERS = [
    pytest.param(
        lambda **kw: emit_active_speaker_parked_config(output_count=2, **kw),
        id="parked",
    ),
    pytest.param(
        lambda **kw: emit_active_speaker_program_config(
            _preset(), role_channels=ROLE_CHANNELS, playback_device=ACTIVE_PCM,
            protection_sections_by_role=_program_protection(_preset()), **kw
        ),
        id="program",
    ),
    pytest.param(
        lambda **kw: emit_active_speaker_baseline_config(
            _preset(), playback_device=ACTIVE_PCM, **kw
        ),
        id="baseline",
    ),
    pytest.param(lambda **kw: emit_sound_config(SoundProfile(enabled=False), **kw), id="sound"),
    pytest.param(
        lambda **kw: emit_sound_config(
            SoundProfile(enabled=False), playback_pipe_path="/run/snapfifo", **kw
        ),
        id="sound_pipe",
    ),
]


@pytest.mark.parametrize("emit", _VOLUME_LIMIT_EMITTERS)
def test_every_emitter_writes_exactly_a_zero_volume_limit(emit: Callable[..., str]) -> None:
    """Hearing safety (non-negotiable 1): no emitter may write another limit."""
    text = emit()
    assert [line for line in text.splitlines() if "volume_limit" in line] == ["  volume_limit: 0.0"]
    assert yaml.safe_load(text)["devices"]["volume_limit"] == 0.0
    with pytest.raises(TypeError):
        emit(volume_limit_db=-3.0)


_PARK_TEST_TWO_WAY = _preset("mono", 2)
_PARK_TEST_ONE_WAY = _one_way_stereo_preset()
_PARK_TEST_REAR_PAIR = _rear_pair("mono")[0]


@pytest.mark.parametrize("preset,role_channels,parked,capture_channels", [
    pytest.param(_PARK_TEST_TWO_WAY, {"woofer": 0, "tweeter": 1}, (), 2, id="2ch"),
    pytest.param(_PARK_TEST_TWO_WAY, {"woofer": 0}, (), None, id="2ch_forgotten_role_refuses"),
    pytest.param(_PARK_TEST_TWO_WAY, {"woofer": 0}, ("tweeter",), 2, id="2ch_named_park"),
    pytest.param(_PARK_TEST_TWO_WAY, {"woofer": 0, "midrange": 1}, (), None, id="2ch_unknown_role_refuses"),
    pytest.param(_PARK_TEST_ONE_WAY, {"full_range": 0}, (), 2, id="1ch_one_way"),
    pytest.param(_PARK_TEST_REAR_PAIR, {"woofer": 0, "tweeter": 1, "woofer:rear": 2}, (), 3, id="3ch_rear_pair"),
])
def test_a_program_take_may_park_a_role_only_by_naming_it(preset, role_channels, parked, capture_channels):
    """A role with no program channel is refused, unless the take names it as parked."""
    emit = lambda: camilla_yaml_emit_program.emit_active_speaker_program_config(
        preset, role_channels=role_channels, playback_device=ACTIVE_PCM,
        protection_sections_by_role=_program_protection(preset), parked_target_ids=parked,
    )
    if capture_channels is None:
        with pytest.raises(ActiveSpeakerConfigError):
            emit()
        return
    payload = yaml.safe_load(emit())
    assert payload["devices"]["capture"]["channels"] == capture_channels

    pre_mixer_steps = []
    for step in payload["pipeline"]:
        if step.get("type") == "Mixer":
            break
        pre_mixer_steps.append(step)
    capture_range = set(range(capture_channels))
    assert all(set(step.get("channels", ())) <= capture_range for step in pre_mixer_steps)
    assert set().union(*(set(step["channels"]) for step in pre_mixer_steps)) == capture_range

    mixer_name = f"split_active_{preset.way_count}way"
    parked_dests = [entry["dest"] for entry in payload["mixers"][mixer_name]["mapping"]
                    if not entry["sources"]]
    assert parked_dests == ([1] if parked else [])
