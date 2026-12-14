# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from copy import deepcopy
from pathlib import Path

import numpy as np
import pytest
import yaml

from jasper.active_speaker.program_headroom import program_peak
from jasper.active_speaker import camilla_yaml as emit
from jasper.active_speaker.camilla_yaml.gates import _assert_tweeter_outputs_protected
from jasper.active_speaker import graph_safety as gs
from jasper.active_speaker.graph_transfer import complex_channel_transfer
from jasper.active_speaker.crossover_section import sections_by_role
from jasper.active_speaker.measurement import active_driver_targets
from jasper.active_speaker.path_safety import staged_target_signature, topology_target_signature
from jasper.active_speaker.profile import ActiveSpeakerConfigError, ActiveSpeakerPreset, SpeakerBaselineProfile
from jasper.active_speaker.audition import rear_compare_yaml
from jasper.active_speaker.rear_calibration import rear_is_silent, rear_off, rear_stage_mixer_names
from jasper.active_speaker.measurement_programs import PURPOSE_REAR, programs_for_topology
from jasper.active_speaker.output_contract import (
    active_ring_channels_for_topology, classify_output_contract, rear_cabinets, topology_rear_cabinets,
)
from jasper.active_speaker.safe_playback import playback_target_signature
from jasper.bass_extension.dynamic_graph import validated_base_graph
from jasper.platform.speaker_layout import cardioid_cabinets
from jasper.active_speaker.preset_binding import _bind_preset_to_topology, compile_preset_from_crossover_preview
from jasper.audio_routes.output_topology import (
    OutputTopology, OutputTopologyError,
    topology_config_fingerprint,
)
from tests.test_active_speaker_profile import _two_way_preset
from tests.test_active_speaker_runtime_contract import (
    _classify_staged_active, _dynamic_bass_descriptor, _staged_metadata, classify_camilla_graph,
)
from tests.active_speaker_fixtures import _active_topology, rear_recipe_document, schema_one_rear_document
from tests.test_active_speaker_staging import _crossover_preview


def _rear_pair(layout):
    raw = _two_way_preset(layout)
    topology = _active_topology(layout, "active_2_way").to_dict()
    raw["artifact_schema_version"] = topology["artifact_schema_version"] = 2
    outputs = raw["channel_map"]["outputs"]
    # Synthetic wiring, preserving the original primary indices.
    for group in topology["speaker_groups"]:
        index = len(outputs)
        outputs.append({
            "index": index, "side": group["kind"], "driver_role": "woofer",
            "output_variant": "rear", "label": f"{group['kind']} rear", "startup_muted": True,
        })
        group["channels"].append({
            "role": "woofer", "output_variant": "rear", "physical_output_index": index,
            "startup_muted": True, "identity_verified": False,
        })
    return ActiveSpeakerPreset.from_mapping(raw), OutputTopology.from_mapping(topology)


_PROGRAM_KWARGS = {
    "role_channels": {"woofer": 0, "tweeter": 1},
    "protection_sections_by_role": sections_by_role(_rear_pair("mono")[0].crossover_regions),
}


@pytest.mark.parametrize("layout,width", [("mono", 3), ("stereo", 6)])
def test_rear_identity_roundtrip_and_width(layout, width):
    preset, topology = _rear_pair(layout)
    assert preset.way_count == 2
    assert len(preset.crossover_regions) == 1
    assert not topology.evaluation()["blockers"]
    assert active_ring_channels_for_topology(topology) == width
    assert ActiveSpeakerPreset.from_mapping(preset.to_dict()) == preset
    assert OutputTopology.from_mapping(topology.to_dict()) == topology
    baseline = SpeakerBaselineProfile.from_preset(preset, baseline_id="rear")
    assert SpeakerBaselineProfile.from_mapping(baseline.to_dict()) == baseline
    targets = active_driver_targets(topology)
    old_targets = active_driver_targets(_active_topology(layout, "active_2_way"))
    assert {t["target_id"]: t["target_fingerprint"] for t in old_targets}.items() <= {
        t["target_id"]: t["target_fingerprint"] for t in targets
    }.items()
    assert len({t["target_id"] for t in targets}) == width
    assert len({t["target_fingerprint"] for t in targets}) == width
    for group in topology.speaker_groups:
        assert f"{group.id}:woofer" in {t["target_id"] for t in targets}
        assert f"{group.id}:woofer:rear" in {t["target_id"] for t in targets}
    bound, issues, _, _ = _bind_preset_to_topology(preset, topology)
    assert not [i for i in issues if i["severity"] == "blocker"]
    assert [(o.index, o.side, o.driver_role, o.output_variant) for o in bound.channel_map.outputs] == [
        (o.index, o.side, o.driver_role, o.output_variant) for o in preset.channel_map.outputs
    ]
    preview = _crossover_preview(topology, frequency_hz=2370, way_count=2)
    compiled, issues, _ = compile_preset_from_crossover_preview(topology, preview)
    assert compiled.channel_map == bound.channel_map
    assert compiled.crossover_regions[0].fc_hz == 2370


_CABINET = (("woofer", "primary"), ("tweeter", "primary"), ("woofer", "rear"))


@pytest.mark.parametrize("outputs,expected", [
    ([("mono", role, variant, i) for i, (role, variant) in enumerate(_CABINET)], {"mono": (0, 2, 1)}),
    ([(side, role, variant, 3 * s + i) for s, side in enumerate(("left", "right"))
      for i, (role, variant) in enumerate(_CABINET)], {"left": (0, 2, 1), "right": (3, 5, 4)}),
    ([("mono", "woofer", "primary", 0), ("mono", "tweeter", "primary", 1)], {}),
    ([("mono", role, variant, i) for i, (role, variant) in enumerate(_CABINET)]
     + [("sub", "subwoofer", "primary", 3)], {"mono": (0, 2, 1)}),
    ([("left", role, variant, i) for i, (role, variant) in enumerate(_CABINET)]
     + [("right", "woofer", "primary", 3), ("right", "tweeter", "primary", 4)], {}),
    ([("mono", "woofer", "primary", 0), ("mono", "woofer", "rear", 2)], {}),
    ([], {}),
])
def test_cardioid_cabinets_resolves_every_side_or_none(outputs, expected):
    assert cardioid_cabinets(outputs) == expected


@pytest.mark.parametrize("reader,index", [(ActiveSpeakerPreset.from_mapping, 0), (OutputTopology.from_mapping, 1)])
def test_variant_records_require_version_two(reader, index):
    raw = _rear_pair("mono")[index].to_dict()
    raw["artifact_schema_version"] = 1
    with pytest.raises((ActiveSpeakerConfigError, OutputTopologyError)):
        reader(raw)


@pytest.mark.parametrize("variant,role", [("rear", "tweeter"), ("other", "woofer"), ("primary", "woofer")])
def test_invalid_or_duplicate_variant_refuses(variant, role):
    raw = _rear_pair("mono")[0].to_dict()
    raw["channel_map"]["outputs"][-1].update(output_variant=variant, driver_role=role)
    with pytest.raises(ActiveSpeakerConfigError):
        ActiveSpeakerPreset.from_mapping(raw)


def test_target_evidence_does_not_transfer_between_variants():
    _, recorded = _rear_pair("mono")
    raw = recorded.to_dict()
    channels = raw["speaker_groups"][0]["channels"]
    channels[0]["output_variant"], channels[-1]["output_variant"] = "rear", "primary"
    swapped = OutputTopology.from_mapping(raw)
    assert topology_config_fingerprint(swapped) != topology_config_fingerprint(recorded)
    assert topology_target_signature(swapped) != topology_target_signature(recorded)
    staged = {"targets": topology_target_signature(recorded)[::-1]}
    assert staged_target_signature(staged) == topology_target_signature(recorded)
    front = {"speaker_group_id": "mono", "role": "woofer", "output_index": 0}
    assert playback_target_signature(front) != playback_target_signature(dict(front, output_variant="rear"))
    original_targets = {t["target_id"]: t["target_fingerprint"] for t in active_driver_targets(recorded)}
    assert all(t["target_fingerprint"] != original_targets[t["target_id"]]
               for t in active_driver_targets(swapped) if t["role"] == "woofer")


@pytest.mark.parametrize("layout", ["mono", "stereo"])
@pytest.mark.parametrize("emitter,kwargs", [
    (emit.emit_active_speaker_startup_config, {}),
    (emit.emit_active_speaker_commissioning_config, {"audible_outputs": None}),
    (emit.emit_active_speaker_baseline_config, {}),
    (emit.emit_active_speaker_baseline_config, {"bass_extension": _dynamic_bass_descriptor()}),
    (emit.emit_active_speaker_program_config, _PROGRAM_KWARGS),
])
def test_every_emit_keeps_rear_muted_and_primary_filters_unchanged(layout, emitter, kwargs):
    preset, _ = _rear_pair(layout)
    kwargs = dict(kwargs, playback_device="jts_ring_active_playback")
    if "audible_outputs" in kwargs:
        kwargs["audible_outputs"] = frozenset(o.index for o in preset.channel_map.outputs)
    text = emitter(preset, **kwargs)
    payload = yaml.safe_load(text)
    view = gs.view_from_yaml_dict(payload)
    assert payload["devices"]["capture"]["channels"] == 2
    assert payload["devices"]["playback"]["channels"] == len(preset.channel_map.outputs)
    assert payload["devices"]["volume_limit"] == 0.0
    assert payload["devices"]["samplerate"] == 48000
    for output in preset.channel_map.outputs:
        if output.output_variant == "rear":
            assert gs.output_terminally_muted(payload, view, output.index,
                mute_name=f"as_out{output.index}_rear_pending_mute", mute_gain_db=-120.0)
    legacy = ActiveSpeakerPreset.from_mapping(_two_way_preset(layout))
    if "audible_outputs" in kwargs:
        kwargs["audible_outputs"] = frozenset(o.index for o in legacy.channel_map.outputs)
    old = yaml.safe_load(emitter(legacy, **kwargs))
    assert {k: payload["filters"][k] for k in old["filters"]} == old["filters"]
    assert "output_variant" not in legacy.to_dict()["channel_map"]["outputs"][0]
    assert legacy.to_dict()["artifact_schema_version"] == 1


@pytest.mark.parametrize("mutation", ["unmute", "unwire", "reinject"])
def test_runtime_refuses_audible_rear_graph(mutation):
    preset, topology = _rear_pair("mono")
    text = emit.emit_active_speaker_commissioning_config(
        preset, playback_device="jts_ring_active_playback", audible_outputs=frozenset(),
    )
    clean = _classify_staged_active(topology, text)
    assert clean.allowed, clean.issues
    payload = yaml.safe_load(text)
    name = "as_out2_rear_pending_mute"
    if mutation == "unmute":
        payload["filters"][name]["parameters"].update(gain=0.0, mute=False)
    elif mutation == "unwire":
        payload["pipeline"] = [p for p in payload["pipeline"] if name not in p.get("names", [])]
    else:
        payload["pipeline"].append({"type": "Mixer", "name": "split_active_2way"})
    result = _classify_staged_active(topology, yaml.safe_dump(payload))
    assert "rear_output_not_muted" in {i["code"] for i in result.issues}


ACTIVE_PCM = "jts_ring_active_playback"


def _rear_document(**overrides) -> dict:
    """The computed recipe, audible unless a case asks otherwise; its cancellation branch is delayed 1 ms
    unless the case sets ``rear``."""
    document = rear_recipe_document(**overrides)
    if "rear" not in overrides:
        document["rear"]["cancellation"]["delay_ms"] = 1.0
    return document


def _cardioid_baseline(document: dict | None = None, layout: str = "mono",
                       **kwargs) -> tuple[ActiveSpeakerPreset, OutputTopology, str]:
    preset, topology = _rear_pair(layout)
    return preset, topology, emit.emit_active_speaker_baseline_config(
        preset, playback_device=ACTIVE_PCM, rear_calibration=document or _rear_document(), **kwargs,
    )


def _classify(topology, text: str, *, document: dict | None = None):
    """The staged-active door, with the saved rear calibration section (or none)."""
    config_path = Path("/var/lib/camilladsp/configs/test-staged-active.yml")
    return classify_camilla_graph(
        topology=topology, text=text, config_path=str(config_path),
        staged_config=_staged_metadata(topology, config_path),
        rear_calibration=document,
    )


def _mixer_names(payload: dict) -> list[str]:
    return [step["name"] for step in payload["pipeline"] if step["type"] == "Mixer"]


def _reserialized(text: str, payload: dict) -> str:
    """The mutated graph, keeping the comment header its source marker lives in."""
    header = "\n".join(line for line in text.splitlines() if line.startswith("#"))
    return header + "\n" + yaml.safe_dump(payload)


def _post_split_names(payload: dict, channel: int) -> list[str]:
    """Filter names the pipeline wires to one channel after the active split."""
    split_seen = False
    names: list[str] = []
    for step in payload["pipeline"]:
        if step["type"] == "Mixer":
            split_seen = split_seen or str(step["name"]).startswith("split_active_")
            continue
        if split_seen and channel in step["channels"]:
            names.extend(step["names"])
    return names


def test_rear_calibration_plays_the_rear_behind_the_shared_woofer_chain():
    preset, topology, text = _cardioid_baseline()
    payload = yaml.safe_load(text)
    view = gs.view_from_yaml_dict(payload)

    assert not gs.output_terminally_muted(
        payload, view, 2, mute_name="as_out2_rear_pending_mute", mute_gain_db=-120.0,
    )
    assert "as_out2_rear_pending_mute" not in payload["filters"]
    stage = [name for name in _post_split_names(payload, 2) if name.startswith("rear_out2_")]
    assert stage and _post_split_names(payload, 2)[: len(stage)] == stage
    # Downstream of the stage the rear carries the SAME crossover / delay /
    # gain / limiter chain the front woofer has always carried.
    legacy = ActiveSpeakerPreset.from_mapping(_two_way_preset("mono"))
    unfitted = yaml.safe_load(
        emit.emit_active_speaker_baseline_config(legacy, playback_device=ACTIVE_PCM)
    )
    assert _post_split_names(payload, 2)[len(stage):] == _post_split_names(unfitted, 0)
    assert _classify(topology, text, document=_rear_document()).allowed
    # No saved document, no tolerated fragment: the rear must then be muted.
    assert "rear_output_not_muted" in {i["code"] for i in _classify(topology, text).issues}


def test_the_stage_delays_the_rear_branch_without_a_subsample_allpass():
    payload = yaml.safe_load(_cardioid_baseline()[2])
    delays = {
        name for name, spec in payload["filters"].items()
        if spec["type"] == "Delay" and name.startswith("rear_out2_")
    }
    assert delays
    assert not [
        name for name, spec in payload["filters"].items()
        if spec["type"] == "Delay" and "subsample" in spec["parameters"]
    ]


@pytest.mark.parametrize("channel", [0, 1, 2])
def test_every_output_of_the_cardioid_graph_has_a_finite_exact_transfer(channel):
    payload = yaml.safe_load(_cardioid_baseline()[2])
    response = complex_channel_transfer(
        payload, np.geomspace(20.0, 20000.0, 4096), input_weights={0: 1},
        output_channels={"out": channel}, allow_limiter_passthrough=True,
    )["out"]
    assert np.isfinite(response).all()


def test_a_stored_schema_one_section_is_a_coded_refusal_at_the_emitter():
    """A tune applied before ADR-0480 stored a schema-1 section: the emitter refuses it with a code and writes
    no graph. A graph with no stage and its rear muted is not refused for that section."""
    preset, topology = _rear_pair("mono")
    with pytest.raises(ActiveSpeakerConfigError) as caught:
        emit.emit_active_speaker_baseline_config(
            preset, playback_device=ACTIVE_PCM, rear_calibration=schema_one_rear_document())
    assert caught.value.code == "rear_calibration_invalid"
    text = emit.emit_active_speaker_baseline_config(preset, playback_device=ACTIVE_PCM)
    assert _classify(topology, text, document=schema_one_rear_document()).allowed


def _changed_paths(now, was, path=()):
    if isinstance(now, dict) and isinstance(was, dict):
        return [found for key in sorted(set(now) | set(was))
                for found in _changed_paths(now.get(key), was.get(key), (*path, key))]
    return [] if now == was else [path]


def _boosted_rear_document() -> dict:
    """A stage whose branch sum peaks over unity, so its graph is charged."""
    document = _rear_document()
    for branch in ("bass", "cancellation"):
        document["rear"][branch]["filters"].append(
            {"type": "Biquad", "parameters": {"type": "Lowshelf", "freq": 16000.0, "q": 0.7071, "gain": 3.0}})
    return document


@pytest.mark.parametrize("layout,rears", [("mono", (2,)), ("stereo", (4, 5))])
@pytest.mark.parametrize("make_document", [_rear_document, _boosted_rear_document])
def test_rear_off_differs_from_on_only_in_every_rear_output_mute(layout, rears, make_document):
    """One "rear off": the emitted off graph and the listening comparison's off are the same graph,
    charged as the rear on (ADR-0483)."""
    document = make_document()
    on = _cardioid_baseline(document, layout)[2]
    off = _cardioid_baseline(rear_off(document), layout)[2]
    assert _changed_paths(yaml.safe_load(off), yaml.safe_load(on)) == [
        ("filters", f"rear_out{rear}_output_gain", "parameters", "mute") for rear in rears]
    assert yaml.safe_load(rear_compare_yaml(on, rear_muted=True, trim_db=0.0)) == yaml.safe_load(off)


@pytest.mark.parametrize("muted,silent", [
    ({}, False), ({"rear_muted": True}, True), ({"bass": True}, False), ({"bass": True, "cancellation": True}, True),
])
def test_rear_is_silent_when_the_rear_is_off_or_both_branches_mute(muted, silent):
    document = _rear_document(rear_muted=muted.get("rear_muted", False))
    for branch in ("bass", "cancellation"):
        document["rear"][branch]["muted"] = muted.get(branch, False)
    assert rear_is_silent(document) is silent


_STEREO_CABINETS = {"left": (0, 4, 1), "right": (2, 5, 3)}


def _side_stage(payload: dict, rear: int) -> tuple[dict, list]:
    """One side's stage filters, renamed to a common prefix, and its pipeline steps."""
    prefix = f"rear_out{rear}_"
    filters = {name.removeprefix(prefix): spec for name, spec in payload["filters"].items()
               if name.startswith(prefix)}
    steps = [step for step in payload["pipeline"]
             if any(str(name).startswith(prefix) for name in [step.get("name"), *step.get("names", [])])]
    return filters, steps


def test_a_stereo_cardioid_plays_one_stage_per_side_from_one_document():
    """ADR-0481: each side's stage acts on that side's front woofer, rear woofer and
    tweeter only, the two stages are equal in parameters, and both rears play."""
    document = _rear_document(direct_allpass=[{"freq": 120.0, "q": 0.7}])
    preset, topology, text = _cardioid_baseline(document, "stereo")
    payload = yaml.safe_load(text)
    view = gs.view_from_yaml_dict(payload)
    width = len(preset.channel_map.outputs)
    stages = {}
    for side, (front, rear, tweeter) in _STEREO_CABINETS.items():
        filters, steps = _side_stage(payload, rear)
        stages[side] = filters
        assert {channel for step in steps if step["type"] == "Filter" for channel in step["channels"]} == {
            front, rear, tweeter, width}
        assert not gs.output_terminally_muted(
            payload, view, rear, mute_name=f"as_out{rear}_rear_pending_mute", mute_gain_db=-120.0)
        chain = [[name for name in _post_split_names(payload, channel) if not name.startswith("rear_out")]
                 for channel in (front, rear)]
        assert chain[0] == chain[1] and chain[0]
    assert stages["left"] == stages["right"] and stages["left"]
    assert _mixer_names(payload) == ["split_active_2way", *rear_stage_mixer_names(4), *rear_stage_mixer_names(5)]
    assert payload["devices"]["playback"]["channels"] == width


@pytest.mark.parametrize("layout, swap, groups", [
    ("mono", False, ((0, 2),)),
    ("mono", True, ((2, 0),)),
    ("stereo", False, ((0, 4), (2, 5))),
])
def test_dynamic_bass_owns_both_woofers_and_leaves_the_stage_alone(layout, swap, groups):
    descriptor = _dynamic_bass_descriptor()
    preset, _ = _rear_pair(layout)
    if swap:
        raw = preset.to_dict()
        for output in raw["channel_map"]["outputs"]:
            output["index"] = {0: 2, 2: 0}.get(output["index"], output["index"])
        preset = ActiveSpeakerPreset.from_mapping(raw)
    base = yaml.safe_load(emit.emit_active_speaker_baseline_config(
        preset, playback_device=ACTIVE_PCM, rear_calibration=_rear_document()))
    decorated = yaml.safe_load(emit.emit_active_speaker_baseline_config(
        preset, playback_device=ACTIVE_PCM, bass_extension=descriptor, rear_calibration=_rear_document(),
    ))
    owners = tuple(sorted(owner for group in groups for owner in group))
    assert validated_base_graph(decorated, descriptor, owners, groups) == base
    assert set(decorated["processors"]) == {f"bass_ext_dynamic_compress_{front}" for front, _ in groups}
    width = len(preset.channel_map.outputs)
    for index, (front, rear) in enumerate(groups):
        parameters = decorated["processors"][f"bass_ext_dynamic_compress_{front}"]["parameters"]
        assert parameters["monitor_channels"] == [width + len(owners) + index]
        assert parameters["process_channels"] == [width + owners.index(front), width + owners.index(rear)]
    mixers = _mixer_names(decorated)
    assert mixers == [*_mixer_names(base), "bass_ext_dynamic_expand", "bass_ext_dynamic_form_delta",
                      "bass_ext_dynamic_reduce"]


def test_the_mixer_sequence_grows_by_exactly_the_stages_split_then_sum():
    preset, topology, text = _cardioid_baseline()
    plain = yaml.safe_load(
        emit.emit_active_speaker_baseline_config(preset, playback_device=ACTIVE_PCM)
    )
    assert _mixer_names(plain) == ["split_active_2way"]
    assert _mixer_names(yaml.safe_load(text)) == ["split_active_2way", *rear_stage_mixer_names(2)]
    assert _classify(topology, text, document=_rear_document()).allowed


@pytest.mark.parametrize("mutation", ["reordered", "third_mixer"])
def test_the_mixer_sequence_refuses_a_reordered_or_extra_post_split_mixer(mutation):
    _, topology, text = _cardioid_baseline()
    payload = deepcopy(yaml.safe_load(text))
    steps = payload["pipeline"]
    if mutation == "reordered":
        split, summed = (
            next(i for i, step in enumerate(steps) if step.get("name") == name)
            for name in rear_stage_mixer_names(2)
        )
        steps[split], steps[summed] = steps[summed], steps[split]
    else:
        steps.append({"type": "Mixer", "name": "rear_out2_sum"})
    result = _classify(topology, _reserialized(text, payload), document=_rear_document())
    assert "active_graph_mixer_sequence_invalid" in {issue["code"] for issue in result.issues}


def _retarget(payload: dict, name: str, channel: int) -> None:
    for step in payload["pipeline"]:
        if step.get("type") == "Filter" and name in step.get("names", []):
            step["channels"] = [channel]


@pytest.mark.parametrize("tamper", [
    "branch_gain", "boosting_filter", "repointed_channel", "subsample", "mixer", "unwire",
])
def test_runtime_refuses_a_stage_that_is_not_the_saved_document_recompiled(tamper):
    """Every tamper leaves the NAMES intact — only content differs."""
    _, topology, text = _cardioid_baseline()
    payload = yaml.safe_load(text)
    if tamper == "branch_gain":
        payload["filters"]["rear_out2_bass_gain"]["parameters"]["gain"] = 3.0
    elif tamper == "boosting_filter":
        payload["filters"]["rear_out2_bass_0"] = {
            "type": "Biquad",
            "parameters": {"type": "Peaking", "freq": 60.0, "q": 4.0, "gain": 40.0},
        }
    elif tamper == "repointed_channel":
        _retarget(payload, "rear_out2_output_gain", 1)
    elif tamper == "subsample":
        delay = next(name for name, spec in payload["filters"].items()
                     if name.startswith("rear_out2_") and spec["type"] == "Delay")
        payload["filters"][delay]["parameters"]["subsample"] = True
    elif tamper == "mixer":
        payload["mixers"]["rear_out2_sum"]["mapping"][0]["sources"].append(
            {"channel": 3, "gain": 0.0, "inverted": False}
        )
    else:
        payload["pipeline"] = [
            step for step in payload["pipeline"]
            if step.get("name") != "rear_out2_sum"
        ]
    result = _classify(topology, _reserialized(text, payload), document=_rear_document())
    assert "rear_stage_unproven" in {issue["code"] for issue in result.issues}


def test_a_rear_named_filter_smuggled_into_a_graph_without_a_rear_output_refuses():
    """The stage's name shape grants nothing: a topology with no rear output
    still refuses a `rear_out*` filter exactly as it did before the stage."""
    preset = ActiveSpeakerPreset.from_mapping(_two_way_preset("mono"))
    topology = _active_topology("mono", "active_2_way")
    text = emit.emit_active_speaker_baseline_config(preset, playback_device=ACTIVE_PCM)
    payload = yaml.safe_load(text)
    payload["filters"]["rear_out9_smuggled"] = {
        "type": "Biquad",
        "parameters": {"type": "Peaking", "freq": 60.0, "q": 4.0, "gain": 40.0},
    }
    split = next(
        index for index, step in enumerate(payload["pipeline"])
        if step.get("name") == "split_active_2way"
    )
    payload["pipeline"].insert(
        split + 1, {"type": "Filter", "channels": [0], "names": ["rear_out9_smuggled"]},
    )
    result = _classify(topology, _reserialized(text, payload))
    assert not result.allowed
    assert "active_output_driver_chain_unrecognized" in {i["code"] for i in result.issues}


@pytest.mark.parametrize("emitter,kwargs", [
    (emit.emit_active_speaker_startup_config, {}),
    (emit.emit_active_speaker_commissioning_config, {"audible_outputs": None}),
    (emit.emit_active_speaker_program_config, _PROGRAM_KWARGS),
])
def test_undecorated_emitters_keep_the_emitter_drift_guard(emitter, kwargs):
    """The tweeter gate's text view REFUSES CamillaDSP's re-serialised dialect
    — that refusal is the drift check, so only a decorated graph is read back
    parsed."""
    preset, _ = _rear_pair("mono")
    text = emitter(preset, playback_device=ACTIVE_PCM, **kwargs)
    with pytest.raises(ActiveSpeakerConfigError):
        _assert_tweeter_outputs_protected(
            yaml.safe_dump(yaml.safe_load(text)), preset,
        )


def test_the_decorated_baseline_gate_reads_the_re_serialised_graph():
    preset, _, text = _cardioid_baseline()
    _assert_tweeter_outputs_protected(text, preset, decorated=True)
    with pytest.raises(ActiveSpeakerConfigError):
        _assert_tweeter_outputs_protected("pipeline: [", preset, decorated=True)


@pytest.mark.parametrize("role_channels,parked,expected,rear_muted", [
    ({"woofer": 0, "tweeter": 1}, (),
     {0: [(0, 0.0, False)], 1: [(1, 0.0, False)], 2: []}, True),
    ({"woofer": 0, "woofer:rear": 1}, ("tweeter",),
     {0: [(0, 0.0, False)], 1: [], 2: [(1, 0.0, False)]}, False),
])
def test_program_take_routes_by_physical_target_and_parks_the_rest(
    role_channels, parked, expected, rear_muted,
):
    """A take names physical targets. The crossover take names neither the rear
    nor a rear channel, so the rear is parked AND stays terminally muted — a
    routed-but-muted output would record silence as a measurement."""
    preset, _ = _rear_pair("mono")
    text = emit.emit_active_speaker_program_config(
        preset, role_channels=role_channels, playback_device="jts_ring_active_playback",
        protection_sections_by_role=sections_by_role(preset.crossover_regions), parked_target_ids=parked,
    )
    payload = yaml.safe_load(text)
    view = gs.view_from_yaml_dict(payload)
    assert {entry["dest"]: [(s["channel"], s["gain"], s["inverted"]) for s in entry["sources"]]
            for entry in payload["mixers"]["split_active_2way"]["mapping"]} == expected
    assert gs.output_terminally_muted(
        payload, view, 2, mute_name="as_out2_rear_pending_mute", mute_gain_db=-120.0,
    ) is rear_muted
    protection = next(step for step in payload["pipeline"]
                      if step.get("type") == "Filter" and step.get("channels") == [0, 2])
    assert any(payload["filters"][name]["type"] == "Limiter" for name in protection["names"])
    assert any(payload["filters"][name].get("parameters", {}).get("type")
               == "LinkwitzRileyLowpass" for name in protection["names"])


@pytest.mark.parametrize("kwargs", [{}, {"excited_target_ids": ()}, {"excited_target_ids": ("tweeter",)}])
def test_a_baseline_with_no_document_and_no_take_still_mutes_the_rear(kwargs):
    """The household path cannot drift: naming no target, or naming one that is
    not a rear, emits the same bytes as before the take existed, and the
    undocumented rear stays terminally muted (ADR-0316/ADR-0318)."""
    preset, _ = _rear_pair("mono")
    text = emit.emit_active_speaker_baseline_config(
        preset, playback_device=ACTIVE_PCM, **kwargs,
    )
    assert text == emit.emit_active_speaker_baseline_config(preset, playback_device=ACTIVE_PCM)
    payload = yaml.safe_load(text)
    assert gs.output_terminally_muted(
        payload, gs.view_from_yaml_dict(payload), 2,
        mute_name="as_out2_rear_pending_mute", mute_gain_db=-120.0,
    )


def test_a_take_that_names_the_rear_lifts_only_its_mute():
    """Naming the rear removes its pending mute and nothing else: every other
    filter and pipeline step is the household graph's."""
    preset, _ = _rear_pair("mono")
    household = yaml.safe_load(emit.emit_active_speaker_baseline_config(
        preset, playback_device=ACTIVE_PCM))
    take = yaml.safe_load(emit.emit_active_speaker_baseline_config(
        preset, playback_device=ACTIVE_PCM, excited_target_ids=("woofer", "woofer:rear")))
    assert set(household["filters"]) - set(take["filters"]) == {"as_out2_rear_pending_mute"}
    assert {name: value for name, value in household["filters"].items()
            if name in take["filters"]} == take["filters"]
    assert [step for step in household["pipeline"]
            if "as_out2_rear_pending_mute" not in (step.get("names") or [])] == take["pipeline"]


@pytest.mark.parametrize("tamper", [None, "missing", "differs"])
def test_the_verifier_proves_each_sides_stage(tamper):
    """A stereo graph passes only when both sides carry the stage the one document compiles to."""
    _, topology, text = _cardioid_baseline(layout="stereo")
    payload = yaml.safe_load(text)
    if tamper == "missing":
        _, steps = _side_stage(payload, 5)
        payload["pipeline"] = [step for step in payload["pipeline"] if step not in steps]
    elif tamper == "differs":
        payload["filters"]["rear_out5_bass_gain"]["parameters"]["gain"] = -1.0
    result = _classify(topology, _reserialized(text, payload), document=_rear_document())
    assert result.allowed == (tamper is None), result.issues
    if tamper:
        assert "rear_stage_unproven" in {issue["code"] for issue in result.issues}


def _rear_pair_with_sub() -> tuple[ActiveSpeakerPreset, OutputTopology]:
    preset, topology = _rear_pair("mono")
    raw, saved = preset.to_dict(), topology.to_dict()
    raw["local_subwoofer"] = {"physical_output_index": 3, "label": "Sub"}
    saved["speaker_groups"].append({"id": "sub", "label": "Subwoofer", "kind": "subwoofer", "mode": "subwoofer",
                                    "channels": [{"role": "subwoofer", "physical_output_index": 3}]})
    saved["routing"]["subwoofer_group_ids"] = ["sub"]
    return ActiveSpeakerPreset.from_mapping(raw), OutputTopology.from_mapping(saved)


def _one_sided_stereo_cardioid() -> tuple[ActiveSpeakerPreset, OutputTopology]:
    preset, topology = _rear_pair("stereo")
    raw, saved = preset.to_dict(), topology.to_dict()
    raw["channel_map"]["outputs"] = [output for output in raw["channel_map"]["outputs"]
                                     if (output["side"], output.get("output_variant")) != ("right", "rear")]
    for group in saved["speaker_groups"]:
        group["channels"] = [channel for channel in group["channels"]
                             if (group["id"], channel.get("output_variant")) != ("right", "rear")]
    return ActiveSpeakerPreset.from_mapping(raw), OutputTopology.from_mapping(saved)


@pytest.mark.parametrize("pair,cardioid", [
    (lambda: _rear_pair("mono"), True), (lambda: _rear_pair("stereo"), True), (_rear_pair_with_sub, True),
    (_one_sided_stereo_cardioid, False),
    (lambda: (ActiveSpeakerPreset.from_mapping(_two_way_preset("stereo")), _active_topology("stereo", "active_2_way")),
     False),
])
def test_the_stage_and_the_rear_program_answer_one_question(pair, cardioid):
    """The rear program is offered exactly where every side's stage can play (ADR-0481)."""
    preset, topology = pair()
    assert bool(emit._rear_stage_channels(preset)) is cardioid
    assert rear_cabinets(classify_output_contract(topology)) == topology_rear_cabinets(topology)
    assert bool(topology_rear_cabinets(topology)) is cardioid
    assert (PURPOSE_REAR in programs_for_topology(topology)) is cardioid


_WORKED_ALLPASS = [{"freq": 100.0, "q": 0.707}, {"freq": 340.0, "q": 0.707}]


@pytest.mark.parametrize("tamper", [False, True])
def test_a_local_subwoofer_is_on_the_direct_path(tamper):
    """A subwoofer is not a side, and it takes the direct all-pass once, so its relation to
    the front woofer stays as the other layers set it (ADR-0481). An all-pass charges nothing."""
    preset, topology = _rear_pair_with_sub()
    document = _rear_document(direct_allpass=_WORKED_ALLPASS)
    text = emit.emit_active_speaker_baseline_config(preset, playback_device=ACTIVE_PCM, rear_calibration=document)
    payload = yaml.safe_load(text)
    direct = [f"rear_out2_direct_allpass_{i}" for i in range(len(_WORKED_ALLPASS))]
    for channel in (0, 1, 3):
        assert [name for name in _post_split_names(payload, channel) if "direct_allpass" in name] == direct
    assert not [name for name in _post_split_names(payload, 2) if "direct_allpass" in name]
    plain = yaml.safe_load(emit.emit_active_speaker_baseline_config(
        preset, playback_device=ACTIVE_PCM, rear_calibration=_rear_document()))
    assert payload["filters"]["active_baseline_headroom"] == plain["filters"]["active_baseline_headroom"]
    if tamper:
        step = next(step for step in payload["pipeline"] if step.get("names") == direct)
        step["channels"].remove(3)
        text = _reserialized(text, payload)
    result = _classify(topology, text, document=document)
    assert result.allowed is not tamper, result.issues
    if tamper:
        assert "rear_stage_unproven" in {issue["code"] for issue in result.issues}


@pytest.mark.parametrize("layout", ["mono", "stereo"])
def test_the_emitted_baseline_absorbs_the_stages_peak_and_one_margin(layout):
    """The sides do not sum electrically: two stages charge what one does (ADR-0481)."""
    boosted = _boosted_rear_document()
    audible = yaml.safe_load(_cardioid_baseline(boosted, layout)[2])
    mono = yaml.safe_load(_cardioid_baseline(boosted)[2])
    assert audible["filters"]["active_baseline_headroom"] == mono["filters"]["active_baseline_headroom"]
    assert program_peak(audible, charged=True).db == pytest.approx(-1.0, abs=0.001)
    muted = yaml.safe_load(_cardioid_baseline(rear_off(boosted), layout)[2])
    assert muted["filters"]["active_baseline_headroom"] == audible["filters"]["active_baseline_headroom"]
