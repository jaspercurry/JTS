# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import copy

import pytest
import yaml

from jasper.active_speaker.camilla_yaml.emit_baseline import emit_active_speaker_baseline_config
from jasper.active_speaker.profile import (
    ActiveSpeakerConfigError,
    ActiveSpeakerPreset,
    BaselineVerification,
    SpeakerBaselineProfile,
)


def _two_way_preset(layout: str = "mono") -> dict:
    sides = ["mono"] if layout == "mono" else ["left", "right"]
    outputs = []
    index = 0
    for side in sides:
        for role in ("woofer", "tweeter"):
            outputs.append({
                "index": index,
                "side": side,
                "driver_role": role,
                "label": f"{side} {role}",
                "startup_muted": True,
            })
            index += 1
    return {
        "artifact_schema_version": 1,
        "kind": "jts_active_speaker_preset",
        "preset_id": "DE250-E150HE44-v1",
        "name": "DE250 + E150HE-44 test preset",
        "way_count": 2,
        "channel_map": {
            "layout": layout,
            "outputs": outputs,
        },
        "drivers": {
            "woofer": {
                "manufacturer": "Dayton Audio",
                "model": "Epique E150HE-44",
            },
            "tweeter": {
                "manufacturer": "B&C Speakers",
                "model": "DE250",
            },
        },
        "crossover_regions": [{
            "id": "woofer_tweeter",
            "lower_driver": "woofer",
            "upper_driver": "tweeter",
            "fc_hz": 1600,
            "target_type": "LinkwitzRiley",
            "order": 4,
            "lower_polarity": "non-inverted",
            "upper_polarity": "non-inverted",
            "delay_target_driver": "woofer",
            "delay_range_ms": [0.05, 0.30],
            "null_depth_threshold_db": 25,
        }],
        "safety": {
            "max_commissioning_level_db_spl": 85,
            "require_physical_tweeter_protection": True,
            "require_channel_identity_before_drivers": True,
            "emergency_stop_required": True,
        },
    }


def _three_way_preset(layout: str = "stereo") -> dict:
    sides = ["mono"] if layout == "mono" else ["left", "right"]
    outputs = []
    index = 0
    for side in sides:
        for role in ("woofer", "mid", "tweeter"):
            outputs.append({
                "index": index,
                "side": side,
                "driver_role": role,
                "label": f"{side} {role}",
                "startup_muted": True,
            })
            index += 1
    return {
        "artifact_schema_version": 1,
        "kind": "jts_active_speaker_preset",
        "preset_id": "test-3way-v1",
        "name": "Test 3-way preset",
        "way_count": 3,
        "channel_map": {"layout": layout, "outputs": outputs},
        "drivers": {
            "woofer": {"manufacturer": "Example", "model": "Woofer"},
            "mid": {"manufacturer": "Example", "model": "Midrange"},
            "tweeter": {"manufacturer": "Example", "model": "Tweeter"},
        },
        "crossover_regions": [
            {
                "id": "woofer_mid",
                "lower_driver": "woofer",
                "upper_driver": "mid",
                "fc_hz": 350,
                "target_type": "LinkwitzRiley",
                "order": 4,
                "lower_polarity": "non-inverted",
                "upper_polarity": "non-inverted",
                "delay_range_ms": [0.0, 0.5],
                "null_depth_threshold_db": 25,
            },
            {
                "id": "mid_tweeter",
                "lower_driver": "mid",
                "upper_driver": "tweeter",
                "fc_hz": 2500,
                "target_type": "LinkwitzRiley",
                "order": 4,
                "lower_polarity": "non-inverted",
                "upper_polarity": "non-inverted",
                "delay_range_ms": [0.0, 0.5],
                "null_depth_threshold_db": 25,
            },
        ],
        "safety": _two_way_preset()["safety"],
    }


def test_two_way_active_speaker_preset_round_trips():
    preset = ActiveSpeakerPreset.from_mapping(_two_way_preset())

    assert preset.way_count == 2
    assert preset.channel_map.layout == "mono"
    assert [o.driver_role for o in preset.channel_map.outputs] == ["woofer", "tweeter"]
    assert preset.crossover_regions[0].fc_hz == 1600

    assert ActiveSpeakerPreset.from_mapping(preset.to_dict()) == preset


def test_driver_spec_drops_removed_legacy_fields():
    """``fs_hz``/``rated_power_w``/``expected_nearfield_response`` were removed
    from ``DriverSpec`` -- schema-complete but never read by any consumer.
    """
    raw = _two_way_preset()
    raw["drivers"]["woofer"]["fs_hz"] = 40
    raw["drivers"]["woofer"]["rated_power_w"] = 60
    raw["drivers"]["woofer"]["expected_nearfield_response"] = "legacy text"

    preset = ActiveSpeakerPreset.from_mapping(raw)
    woofer = preset.drivers["woofer"]

    assert not hasattr(woofer, "fs_hz")
    assert not hasattr(woofer, "rated_power_w")
    assert not hasattr(woofer, "expected_nearfield_response")
    woofer_dict = preset.to_dict()["drivers"]["woofer"]
    assert "fs_hz" not in woofer_dict
    assert "rated_power_w" not in woofer_dict
    assert "expected_nearfield_response" not in woofer_dict


def test_driver_bring_up_note_is_identity_inert():
    """A per-driver ``bring_up_note`` string must never change preset identity."""
    raw_without_note = _two_way_preset()
    raw_with_note = copy.deepcopy(raw_without_note)
    raw_with_note["drivers"]["woofer"]["bring_up_note"] = (
        "Smooth usable response through the planned crossover; suppress "
        "known upper breakup by crossover design."
    )
    raw_with_note["drivers"]["tweeter"]["bring_up_note"] = (
        "Compression-driver horn response must be measured with the "
        "final horn or waveguide attached."
    )

    preset_without_note = ActiveSpeakerPreset.from_mapping(raw_without_note)
    preset_with_note = ActiveSpeakerPreset.from_mapping(raw_with_note)

    # baseline_profile's measured_candidate_preset_mismatch: the speaker identity
    assert preset_with_note == preset_without_note
    assert preset_with_note.speaker_identity() == preset_without_note.speaker_identity()
    assert preset_with_note.to_dict() == preset_without_note.to_dict()


def test_active_speaker_preset_requires_versioned_artifact_metadata():
    raw = _two_way_preset()
    del raw["artifact_schema_version"]

    with pytest.raises(ActiveSpeakerConfigError, match="schema version"):
        ActiveSpeakerPreset.from_mapping(raw)

    raw = _two_way_preset()
    del raw["kind"]

    with pytest.raises(ActiveSpeakerConfigError, match="preset kind"):
        ActiveSpeakerPreset.from_mapping(raw)


def test_stereo_channel_map_requires_each_driver_on_each_side():
    raw = _two_way_preset(layout="stereo")
    raw["channel_map"]["outputs"] = raw["channel_map"]["outputs"][:-1]

    with pytest.raises(ActiveSpeakerConfigError, match="missing output channels"):
        ActiveSpeakerPreset.from_mapping(raw)


def test_crossover_regions_must_match_adjacent_driver_pairs():
    raw = _two_way_preset()
    raw["crossover_regions"][0]["lower_driver"] = "tweeter"
    raw["crossover_regions"][0]["upper_driver"] = "woofer"

    with pytest.raises(ActiveSpeakerConfigError, match="crossover regions"):
        ActiveSpeakerPreset.from_mapping(raw)


def test_safety_envelope_rejects_levels_above_commissioning_cap():
    raw = _two_way_preset()
    raw["safety"]["max_commissioning_level_db_spl"] = 95

    with pytest.raises(ActiveSpeakerConfigError, match="max commissioning"):
        ActiveSpeakerPreset.from_mapping(raw)


def test_channel_map_requires_muted_startup_outputs():
    raw = _two_way_preset()
    raw["channel_map"]["outputs"][1]["startup_muted"] = False

    with pytest.raises(ActiveSpeakerConfigError, match="must start muted"):
        ActiveSpeakerPreset.from_mapping(raw)


def test_channel_map_requires_contiguous_camilla_output_indexes():
    raw = _two_way_preset()
    raw["channel_map"]["outputs"][1]["index"] = 3

    with pytest.raises(ActiveSpeakerConfigError, match="contiguous"):
        ActiveSpeakerPreset.from_mapping(raw)


def test_driver_polarity_must_be_consistent_across_regions():
    raw = _three_way_preset()
    raw["crossover_regions"][1]["lower_polarity"] = "inverted"

    with pytest.raises(ActiveSpeakerConfigError, match="inconsistent polarity"):
        ActiveSpeakerPreset.from_mapping(raw)


def test_crossover_region_delay_ms_round_trips():
    raw = _two_way_preset()
    raw["crossover_regions"][0]["delay_ms"] = 0.35

    preset = ActiveSpeakerPreset.from_mapping(raw)

    assert preset.crossover_regions[0].delay_ms == 0.35
    assert preset.to_dict()["crossover_regions"][0]["delay_ms"] == 0.35
    assert ActiveSpeakerPreset.from_mapping(preset.to_dict()) == preset
    # Byte-identical for a legacy fixture with no persisted delay: the key is
    # omitted entirely rather than emitted as null.
    legacy = ActiveSpeakerPreset.from_mapping(_two_way_preset())
    assert legacy.crossover_regions[0].delay_ms is None
    assert "delay_ms" not in legacy.to_dict()["crossover_regions"][0]


def test_crossover_region_delay_ms_must_be_in_range():
    raw = _two_way_preset()
    raw["crossover_regions"][0]["delay_ms"] = 25.0

    with pytest.raises(ActiveSpeakerConfigError, match="delay_ms must be between"):
        ActiveSpeakerPreset.from_mapping(raw)

    raw = _two_way_preset()
    raw["crossover_regions"][0]["delay_ms"] = -0.1

    with pytest.raises(ActiveSpeakerConfigError, match="delay_ms must be between"):
        ActiveSpeakerPreset.from_mapping(raw)


def test_crossover_region_delay_ms_requires_delay_target_driver():
    raw = _two_way_preset()
    raw["crossover_regions"][0]["delay_ms"] = 0.2
    raw["crossover_regions"][0]["delay_target_driver"] = None

    with pytest.raises(ActiveSpeakerConfigError, match="delay_target_driver is required"):
        ActiveSpeakerPreset.from_mapping(raw)


def test_crossover_region_delay_target_driver_must_be_one_of_the_pair():
    raw = _two_way_preset()
    raw["crossover_regions"][0]["delay_target_driver"] = "mid"

    with pytest.raises(ActiveSpeakerConfigError, match="delay_target_driver must be one of"):
        ActiveSpeakerPreset.from_mapping(raw)


def test_safety_envelope_requires_physical_tweeter_protection_for_now():
    raw = _two_way_preset()
    raw["safety"]["require_physical_tweeter_protection"] = False

    with pytest.raises(ActiveSpeakerConfigError, match="physical tweeter protection"):
        ActiveSpeakerPreset.from_mapping(raw)


def test_safety_envelope_rejects_malformed_section():
    raw = _two_way_preset()
    raw["safety"] = "safe enough"

    with pytest.raises(ActiveSpeakerConfigError, match="safety must be an object"):
        ActiveSpeakerPreset.from_mapping(raw)


def test_baseline_verification_rejects_malformed_section():
    preset = ActiveSpeakerPreset.from_mapping(_two_way_preset())
    raw = SpeakerBaselineProfile.from_preset(
        preset,
        baseline_id="baseline-test",
    ).to_dict()
    raw["verification"] = "done"

    with pytest.raises(ActiveSpeakerConfigError, match="verification must be an object"):
        SpeakerBaselineProfile.from_mapping(raw)


def test_baseline_profile_requires_versioned_artifact_metadata():
    preset = ActiveSpeakerPreset.from_mapping(_two_way_preset())
    raw = SpeakerBaselineProfile.from_preset(
        preset,
        baseline_id="baseline-test",
    ).to_dict()
    del raw["artifact_schema_version"]

    with pytest.raises(ActiveSpeakerConfigError, match="schema version"):
        SpeakerBaselineProfile.from_mapping(raw)

    raw = SpeakerBaselineProfile.from_preset(
        preset,
        baseline_id="baseline-test",
    ).to_dict()
    del raw["kind"]

    with pytest.raises(ActiveSpeakerConfigError, match="baseline kind"):
        SpeakerBaselineProfile.from_mapping(raw)


def test_commissioned_baseline_requires_measurement_evidence():
    preset = ActiveSpeakerPreset.from_mapping(_two_way_preset())

    with pytest.raises(ActiveSpeakerConfigError, match="commissioned baseline"):
        SpeakerBaselineProfile.from_preset(
            preset,
            baseline_id="baseline-test",
            status="commissioned",
        )

    baseline = SpeakerBaselineProfile.from_preset(
        preset,
        baseline_id="baseline-test",
        status="commissioned",
        verification=BaselineVerification(
            all_paths_protected=True,
            per_driver_measurements_captured=True,
            crossover_nulls_captured=True,
            gated_sum_captured=True,
        ),
    )
    assert baseline.status == "commissioned"
    assert SpeakerBaselineProfile.from_mapping(baseline.to_dict()) == baseline


@pytest.mark.parametrize(
    "playback_device",
    ["jasper_out", "plug:jasper_out", "jts_ring_playback", "plug:jts_ring_playback"],
)
def test_active_baseline_config_rejects_full_range_playback_devices(playback_device):
    preset = ActiveSpeakerPreset.from_mapping(_two_way_preset())

    with pytest.raises(ActiveSpeakerConfigError, match="explicit active playback"):
        emit_active_speaker_baseline_config(
            preset,
            playback_device=playback_device,
        )


def _baseline_graph(raw: dict) -> dict:
    return yaml.safe_load(emit_active_speaker_baseline_config(
        ActiveSpeakerPreset.from_mapping(raw), playback_device="hw:ActiveDAC",
    ))


def _output_chain(graph: dict, output: int) -> list[str]:
    split = next(i for i, step in enumerate(graph["pipeline"]) if step["type"] == "Mixer")
    return [name for step in graph["pipeline"][split + 1:] if output in step["channels"]
            for name in step["names"]]


@pytest.mark.parametrize(("layout", "tweeters"), [("mono", {1}), ("stereo", {1, 3})])
def test_two_way_active_baseline_protects_every_tweeter_output(layout, tweeters):
    """The corner and the clip level, not only the names: a high-pass at the
    wrong frequency destroys a driver."""
    graph = _baseline_graph(_two_way_preset(layout))

    assert graph["devices"]["volume_limit"] == 0.0
    assert graph["devices"]["playback"]["device"] == "hw:ActiveDAC"
    assert graph["filters"]["as_tweeter_woofer_tweeter_hp"]["parameters"] == {
        "type": "LinkwitzRileyHighpass", "freq": 1600.0, "order": 4,
    }
    for role in ("woofer", "tweeter"):
        assert graph["filters"][f"as_{role}_baseline_limiter"] == {
            "type": "Limiter", "parameters": {"clip_limit": -1.0, "soft_clip": False},
        }
    for output in range(graph["devices"]["playback"]["channels"]):
        role, crossover = (("tweeter", "hp") if output in tweeters else ("woofer", "lp"))
        assert _output_chain(graph, output) == [
            f"as_{role}_woofer_tweeter_{crossover}", f"as_{role}_delay",
            f"as_{role}_baseline_gain", f"as_{role}_baseline_limiter",
        ]


def test_three_way_active_baseline_bandpasses_midrange():
    graph = _baseline_graph(_three_way_preset())

    assert graph["mixers"]["split_active_3way"]["channels"] == {"in": 2, "out": 6}
    for output in (1, 4):
        assert _output_chain(graph, output) == [
            "as_mid_woofer_mid_hp", "as_mid_mid_tweeter_lp", "as_mid_delay",
            "as_mid_baseline_gain", "as_mid_baseline_limiter",
        ]


@pytest.mark.parametrize("side", ["lower_polarity", "upper_polarity"])
def test_mono_split_mixer_sums_l_plus_r_to_exactly_unity_and_never_inverts(side):
    """A rounded -6.0 dB gains toward the 0 dB ceiling; an inverted source
    cancels the driver correction that carries the polarity."""
    raw = _two_way_preset("mono")
    raw["crossover_regions"][0][side] = "inverted"
    split = _baseline_graph(raw)["mixers"]["split_active_2way"]

    assert [entry["dest"] for entry in split["mapping"]] == [0, 1]
    for entry in split["mapping"]:
        assert [source["inverted"] for source in entry["sources"]] == [False, False]
        assert sum(10 ** (source["gain"] / 20.0) for source in entry["sources"]) == pytest.approx(1.0, abs=1e-4)


def test_the_emitted_graph_file_is_group_readable(tmp_path):
    """The non-root web service reads it back."""
    path = tmp_path / "active_speaker_baseline.yml"
    emit_active_speaker_baseline_config(
        ActiveSpeakerPreset.from_mapping(_two_way_preset()), playback_device="hw:ActiveDAC", out_path=path,
    )
    assert path.stat().st_mode & 0o777 == 0o640
