# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Single-audio-path commissioning config emission."""
from __future__ import annotations

import stat

import pytest
import yaml as yaml_lib

from jasper.active_speaker.camilla_yaml.emit_commissioning import (
    emit_active_speaker_commissioning_config,
)
from jasper.active_speaker.camilla_names import STARTUP_MUTE_GAIN_DB, output_commission_mute_name
from jasper.active_speaker.camilla_yaml.topology import audible_outputs_for_role
from jasper.active_speaker.graph_safety import (
    output_hard_muted_and_wired,
    tweeter_guard_present,
    view_from_yaml_dict,
)
from jasper.active_speaker.profile import ActiveSpeakerConfigError, ActiveSpeakerPreset
from jasper.active_speaker.environment import classify_camilla_config_text
from jasper.active_speaker.camilla_yaml import APPLIED_RESPONSE_FILTER_MODE
from jasper.camilla.emit import MONO_SUM_GAIN_DB

# Reuse the canonical preset fixtures.
from tests.test_active_speaker_profile import _three_way_preset, _two_way_preset

ACTIVE_PCM = "hw:CARD=DAC8x,DEV=0"


def _preset(builder) -> ActiveSpeakerPreset:
    return ActiveSpeakerPreset.from_mapping(builder)


def _mutes(parsed: dict) -> dict[int, bool]:
    """Map output index -> its commission-mute `mute` flag from parsed YAML."""
    out: dict[int, bool] = {}
    for name, spec in parsed["filters"].items():
        if "_commission_mute" not in name:
            continue
        index = int(name.split("as_out")[1].split("_")[0])
        out[index] = bool(spec["parameters"]["mute"])
    return out


def test_commissioning_config_isolates_one_output():
    preset = _preset(_two_way_preset("stereo"))  # 4 outputs: 0..3
    out = emit_active_speaker_commissioning_config(
        preset, playback_device=ACTIVE_PCM, audible_outputs={0}
    )
    parsed = yaml_lib.safe_load(out)
    mutes = _mutes(parsed)
    assert mutes == {0: False, 1: True, 2: True, 3: True}


def test_commissioning_config_empty_mask_is_fully_muted():
    preset = _preset(_two_way_preset("stereo"))
    out = emit_active_speaker_commissioning_config(
        preset, playback_device=ACTIVE_PCM
    )
    mutes = _mutes(yaml_lib.safe_load(out))
    assert set(mutes.values()) == {True}
    assert len(mutes) == 4


def test_commissioning_config_full_mask_all_audible():
    preset = _preset(_three_way_preset("stereo"))  # 6 outputs
    out = emit_active_speaker_commissioning_config(
        preset, playback_device=ACTIVE_PCM, audible_outputs={0, 1, 2, 3, 4, 5}
    )
    mutes = _mutes(yaml_lib.safe_load(out))
    assert set(mutes.values()) == {False}
    assert len(mutes) == 6


def test_commissioning_config_preserves_production_safety():
    preset = _preset(_two_way_preset("stereo"))
    out = emit_active_speaker_commissioning_config(
        preset, playback_device=ACTIVE_PCM, audible_outputs={1}
    )
    parsed = yaml_lib.safe_load(out)
    # 0 dB ceiling preserved.
    assert parsed["devices"]["volume_limit"] == 0.0
    # No per-role startup mute survives (isolation is per-output now).
    assert not any("_startup_mute" in name for name in parsed["filters"])
    # Protective tweeter high-pass is present AND correct: a Linkwitz-Riley
    # high-pass an octave above the crossover (1600 Hz * 2.0 = 3200 Hz). Assert
    # the parameters, not just the name — a HP at the wrong frequency is a
    # driver-damage hazard the name alone would not catch.
    hp = parsed["filters"]["as_tweeter_protective_hp"]["parameters"]
    assert hp["type"] == "LinkwitzRileyHighpass"
    assert hp["freq"] == 3200.0
    assert hp["order"] == 4
    # Per-driver limiters preserved at the startup clip ceiling.
    for role in ("woofer", "tweeter"):
        limiter = parsed["filters"][f"as_{role}_startup_limiter"]["parameters"]
        assert limiter["clip_limit"] == -12.0
        assert limiter["soft_clip"] is False


@pytest.mark.parametrize(
    ("audible", "unwire", "muted", "tweeter_guarded"),
    [
        (frozenset(), None, {0, 1, 2, 3}, True),
        ({1}, None, {0, 2, 3}, True),
        (frozenset(), "as_out0_commission_mute", {1, 2, 3}, True),
        (frozenset(), "as_tweeter_protective_hp", {0, 1, 2, 3}, False),
    ],
    ids=["muted", "one-audible", "mute-unwired", "protection-unwired"],
)
def test_commissioning_config_wires_its_mutes_and_tweeter_protection(
    audible, unwire, muted, tweeter_guarded
):
    """A filter that is defined but not in the pipeline protects nothing."""
    parsed = yaml_lib.safe_load(emit_active_speaker_commissioning_config(
        _preset(_two_way_preset("stereo")),
        playback_device=ACTIVE_PCM,
        audible_outputs=audible,
    ))
    parsed["pipeline"] = [
        step for step in parsed["pipeline"] if unwire not in step.get("names", [])
    ]
    view = view_from_yaml_dict(parsed)

    assert {
        index
        for index in range(4)
        if output_hard_muted_and_wired(
            view,
            index,
            mute_name=output_commission_mute_name(index),
            mute_gain_db=STARTUP_MUTE_GAIN_DB,
        )
    } == muted
    assert tweeter_guard_present(
        view,
        channels={1, 3},
        hp_name="as_tweeter_protective_hp",
        limiter_name="as_tweeter_startup_limiter",
        limiter_clip_ceiling_db=-12.0,
    ) is tweeter_guarded


def test_applied_response_mode_uses_crossover_hp_not_bringup_hp():
    preset = _preset(_two_way_preset("mono"))
    out = emit_active_speaker_commissioning_config(
        preset,
        playback_device=ACTIVE_PCM,
        audible_outputs={1},
        audible_gain_db=-9.0,
        filter_mode=APPLIED_RESPONSE_FILTER_MODE,
    )
    parsed = yaml_lib.safe_load(out)

    assert "as_tweeter_protective_hp" not in parsed["filters"]
    hp = parsed["filters"]["as_tweeter_woofer_tweeter_hp"]["parameters"]
    assert hp == {
        "type": "LinkwitzRileyHighpass",
        "freq": 1600.0,
        "order": 4,
    }
    pipeline = str(parsed["pipeline"])
    assert "as_tweeter_woofer_tweeter_hp" in pipeline
    assert "as_tweeter_startup_limiter" in pipeline
    assert parsed["filters"]["as_out1_commission_mute"]["parameters"][
        "gain"
    ] == -9.0


def test_mono_split_mixer_sums_l_plus_r_clip_safe():
    # A mono cabinet's split mixer sums L+R via the ONE shared clip-safe recipe
    # (MONO_SUM_GAIN_DB), not a rounded -6.0 that would gain +0.02 dB toward the
    # 0 dB ceiling. Pins the shared _mixer_sources mono branch through the
    # shipped production graph — polarity-agnostic (asserts the gain + the exact
    # 0 dBFS sum, not the per-driver inversion).
    out = emit_active_speaker_commissioning_config(
        _preset(_two_way_preset("mono")), playback_device=ACTIVE_PCM
    )
    split = yaml_lib.safe_load(out)["mixers"]["split_active_2way"]
    assert split["channels"] == {"in": 2, "out": 2}
    for dest in split["mapping"]:
        gains = [src["gain"] for src in dest["sources"]]
        assert gains == [pytest.approx(MONO_SUM_GAIN_DB), pytest.approx(MONO_SUM_GAIN_DB)]
        # identical L==R sums to EXACTLY unity (0 dBFS), no +0.02 dB drift.
        assert sum(10 ** (g / 20.0) for g in gains) == pytest.approx(1.0)


@pytest.mark.parametrize("gain_db", [6.0, -200.0])  # above the 0 dB ceiling; below the mute floor
def test_commissioning_config_rejects_out_of_bound_audible_gain(gain_db):
    preset = _preset(_two_way_preset())
    with pytest.raises(ActiveSpeakerConfigError):
        emit_active_speaker_commissioning_config(
            preset,
            playback_device=ACTIVE_PCM,
            audible_outputs=set(audible_outputs_for_role(preset, "woofer")),
            audible_gain_db=gain_db,
        )


def test_commissioning_config_rejects_outputd_lane():
    preset = _preset(_two_way_preset())
    # The existing stereo content lane must never be used as an active playback
    # device by accident (same guard as the startup/baseline emitters).
    for device in ("plug:jasper_out", "jasper_out"):
        with pytest.raises(ActiveSpeakerConfigError, match="existing .* lane"):
            emit_active_speaker_commissioning_config(
                preset, playback_device=device, audible_outputs={0}
            )


def test_commissioning_config_rejects_out_of_range_output():
    preset = _preset(_two_way_preset())  # mono 2-way: 2 outputs
    with pytest.raises(ActiveSpeakerConfigError):
        emit_active_speaker_commissioning_config(
            preset, playback_device=ACTIVE_PCM, audible_outputs={5}
        )


def test_audible_outputs_for_role_groups_both_sides():
    preset = _preset(_two_way_preset("stereo"))
    # Stereo 2-way: woofers on 0 and 2, tweeters on 1 and 3.
    assert audible_outputs_for_role(preset, "woofer") == frozenset({0, 2})
    assert audible_outputs_for_role(preset, "tweeter") == frozenset({1, 3})


def test_commissioning_config_is_parseable_yaml_for_all_layouts():
    for builder in (_two_way_preset("mono"), _two_way_preset("stereo"),
                    _three_way_preset("stereo")):
        preset = _preset(builder)
        out = emit_active_speaker_commissioning_config(
            preset, playback_device=ACTIVE_PCM, audible_outputs={0}
        )
        parsed = yaml_lib.safe_load(out)
        assert "filters" in parsed and "mixers" in parsed and "pipeline" in parsed


def test_commissioning_config_classifies_as_active_startup_candidate():
    # The safety classification hinges entirely on the split_active_Nway mixer
    # (classify_camilla_config_text's _active_split_summary). It drives the
    # volume-ceiling / playback-channel safety checks, so pin it directly: a
    # rename of the split mixer or its regex must NOT silently demote an active
    # graph to unknown_custom.
    for builder in (_two_way_preset("mono"), _two_way_preset("stereo"),
                    _three_way_preset("stereo")):
        preset = _preset(builder)
        out = emit_active_speaker_commissioning_config(
            preset, playback_device=ACTIVE_PCM, audible_outputs=frozenset()
        )
        result = classify_camilla_config_text(out)
        assert result["classification"] == "active_startup_candidate"
        assert result["volume_limit_ok"] is True


def test_commissioning_config_file_is_group_readable(tmp_path):
    """The web commissioning route must read the staged rollback/candidate YAML."""

    preset = _preset(_two_way_preset("mono"))
    out_path = tmp_path / "active_speaker_commissioning.yml"
    emit_active_speaker_commissioning_config(
        preset,
        playback_device=ACTIVE_PCM,
        audible_outputs={0},
        out_path=out_path,
    )

    mode = stat.S_IMODE(out_path.stat().st_mode)
    assert mode == 0o640
