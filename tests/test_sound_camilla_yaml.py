# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import pytest

from jasper.camilla.emit import FLAT_PROGRAM_WIDTH
from jasper.output.topology_store import new_topology_draft
from jasper.platform.biquad import PeqFilter
from jasper.active_speaker.graph.emit.flat import (
    emit_sound_config,
    extract_room_peqs_from_config_text,
)
from jasper.sound.profile import SimpleEq, SoundProfile, build_sound_filters
from tests.output_topology_fixtures import saved_group, saved_hardware, saved_topology


def test_sound_config_preserves_room_peqs_before_preference_eq():
    profile = SoundProfile(
        enabled=True,
        curve_id="harman",
        simple_eq=SimpleEq(bass_db=2.0, mid_db=-1.0, treble_db=1.5),
    )
    yaml = emit_sound_config(
        profile,
        room_peqs=[PeqFilter(freq=80.0, q=4.0, gain=-3.0)],
        profile_id="abc123",
    )

    assert "Source: jasper.sound.camilla_yaml.emit_sound_config" in yaml
    assert "volume_limit: 0.0" in yaml
    assert 'device: "jts_ring_playback"' in yaml
    assert "room_peq_1:" in yaml
    assert "  sound_preamp:" in yaml  # default trim is 0
    assert "sound_curve_bass:" in yaml
    assert "type: Lowshelf" in yaml
    assert "type: Highshelf" in yaml
    assert "sound_simple_mid:" in yaml
    assert "names: [room_peq_1, sound_preamp, sound_curve_bass" in yaml
    assert yaml.count("channels: [0]") == 1
    assert yaml.count("channels: [1]") == 1


def test_emit_sound_config_writes_group_readable_file(tmp_path):
    # The non-root jasper-control reads this file for /state. With 0600 it
    # reported a healthy bond as "degraded".
    import os
    import stat

    profile = SoundProfile(
        enabled=True,
        curve_id="harman",
        simple_eq=SimpleEq(bass_db=2.0, mid_db=-1.0, treble_db=1.5),
    )
    out = tmp_path / "grouping_leader.yml"
    emit_sound_config(profile, out_path=out)

    mode = stat.S_IMODE(os.stat(out).st_mode)
    assert mode == 0o640, f"expected 0o640 (group-readable), got {oct(mode)}"
    assert mode & stat.S_IRGRP, "config must be group-readable for non-root jasper-control"


def test_disabled_sound_config_bypasses_preference_eq_but_keeps_room_peqs():
    profile = SoundProfile(enabled=False, curve_id="bk", simple_eq=SimpleEq(bass_db=6.0))
    yaml = emit_sound_config(
        profile,
        room_peqs=[PeqFilter(freq=120.0, q=3.0, gain=-2.0)],
    )

    assert "room_peq_1:" in yaml
    # The filters stay in the graph at 0 dB, so bypass is a parameter write, not a
    # pipeline change.
    assert "sound_curve_bass:" in yaml
    assert not [
        spec for spec in build_sound_filters(profile)
    ], "a bypassed profile must have nothing active"
    assert "  sound_preamp:" in yaml
    assert _room_prefix(yaml) == ["room_peq_1"]


def test_output_trim_emits_single_preamp_before_filters():
    profile = SoundProfile(
        enabled=True, curve_id="harman", simple_eq=SimpleEq(bass_db=6.0)
    )
    yaml = emit_sound_config(profile, output_trim_db=4.0)

    assert "sound_preamp:" in yaml
    assert "gain: -4.0000" in yaml
    assert "names: [sound_preamp, sound_curve_bass" in yaml


def test_default_preamp_is_inert_so_boosts_boost():
    profile = SoundProfile(enabled=True, simple_eq=SimpleEq(bass_db=6.0))
    yaml = emit_sound_config(profile)

    assert "  sound_preamp:" in yaml
    assert "gain: 0.0000" in yaml
    assert "gain: -" not in yaml.split("sound_preamp:")[1].split("filters:")[0]
    assert "sound_simple_bass:" in yaml


def test_a_configured_trim_applies_even_on_a_flat_profile():
    yaml = emit_sound_config(
        SoundProfile(enabled=True, curve_id="flat"), output_trim_db=6.0
    )

    assert "  sound_preamp:" in yaml
    assert "gain: -6.0000" in yaml


def _legacy_correction_config_text(
    peqs: list[PeqFilter],
    *,
    peqs_right: list[PeqFilter] | None = None,
) -> str:
    """The `peq_` names of the older correction config, which the parser accepts."""
    lines = ["---", "filters:"]
    for prefix, filters in (("peq_", peqs), ("peq_r", peqs_right or [])):
        for i, peq in enumerate(filters, start=1):
            lines.extend([
                f"  {prefix}{i}:",
                "    type: Biquad",
                "    parameters:",
                "      type: Peaking",
                f"      freq: {peq.freq:.4f}",
                f"      q: {peq.q:.4f}",
                f"      gain: {peq.gain:.4f}",
            ])
    lines.append("mixers:")
    return "\n".join(lines)


def test_extract_room_peqs_from_legacy_correction_config():
    old_yaml = _legacy_correction_config_text([
        PeqFilter(freq=80.0, q=4.0, gain=-3.0),
        PeqFilter(freq=140.0, q=2.0, gain=-1.5),
    ])

    assert extract_room_peqs_from_config_text(old_yaml) == [
        PeqFilter(freq=80.0, q=4.0, gain=-3.0),
        PeqFilter(freq=140.0, q=2.0, gain=-1.5),
    ]


def test_extract_room_peqs_from_legacy_right_channel_config_warns(caplog):
    import logging

    old_yaml = _legacy_correction_config_text(
        [PeqFilter(freq=80.0, q=4.0, gain=-3.0)],
        peqs_right=[PeqFilter(freq=120.0, q=3.0, gain=-2.0)],
    )

    with caplog.at_level(logging.WARNING):
        extracted = extract_room_peqs_from_config_text(old_yaml)

    assert extracted == [PeqFilter(freq=80.0, q=4.0, gain=-3.0)]
    assert any(
        "event=sound.extract_room_peqs" in record.message
        and "result=right_channel_ignored" in record.message
        for record in caplog.records
    )


def test_extract_room_peqs_ignores_sound_peaking_filters():
    profile = SoundProfile.from_mapping({
        "simple_eq": SimpleEq().to_dict(),
        "parametric_bands": [
            {"type": "peaking", "freq_hz": 2000, "gain_db": -2, "q": 2},
        ],
    })
    yaml = emit_sound_config(
        profile,
        room_peqs=[PeqFilter(freq=90.0, q=4.0, gain=-3.5)],
    )

    assert "sound_advanced_1:" in yaml
    assert extract_room_peqs_from_config_text(yaml) == [
        PeqFilter(freq=90.0, q=4.0, gain=-3.5),
    ]


# room_peqs_right: only the ROOM segment differs per channel. Preference EQ is the
# same on both.


def _pipeline_chains(yaml: str) -> list[str]:
    return [
        line for line in yaml.splitlines() if line.startswith("    names: [")
    ]


def test_solo_sound_pipeline_unchanged_without_room_peqs_right():
    profile = SoundProfile(
        enabled=True,
        curve_id="harman",
        simple_eq=SimpleEq(bass_db=2.0),
    )
    yaml = emit_sound_config(
        profile, room_peqs=[PeqFilter(freq=80.0, q=4.0, gain=-3.0)]
    )
    chains = _pipeline_chains(yaml)
    assert len(chains) == 2
    assert chains[0] == chains[1]
    assert "room_peq_r" not in yaml


def test_room_peqs_right_bakes_per_seat_room_segment_with_shared_tail():
    profile = SoundProfile(
        enabled=True,
        curve_id="harman",
        simple_eq=SimpleEq(bass_db=2.0),
    )
    yaml = emit_sound_config(
        profile,
        room_peqs=[PeqFilter(freq=80.0, q=4.0, gain=-3.0)],
        room_peqs_right=[
            PeqFilter(freq=120.0, q=3.0, gain=-2.0),
            PeqFilter(freq=4000.0, q=2.0, gain=1.0),
        ],
        output_trim_db=4.0,
    )
    left, right = _pipeline_chains(yaml)
    # The right seat has a +1 dB boost, so both chains share one room_headroom.
    assert left.startswith("    names: [room_peq_1, room_headroom, sound_preamp,")
    assert right.startswith(
        "    names: [room_peq_r1, room_peq_r2, room_headroom, sound_preamp,"
    )
    assert left.split("sound_preamp", 1)[1] == right.split("sound_preamp", 1)[1]
    assert yaml.count("sound_preamp:") == 1
    assert yaml.count("room_headroom:") == 1
    assert "room_peq_r1:" in yaml and "room_peq_r2:" in yaml


def test_room_peqs_right_empty_bakes_flat_right_room_segment():
    """[] is not None: a follower with no calibration gets a FLAT room segment,
    never the leader's curve."""
    profile = SoundProfile(
        enabled=False, curve_id="bk", simple_eq=SimpleEq(bass_db=6.0)
    )
    yaml = emit_sound_config(
        profile,
        room_peqs=[PeqFilter(freq=120.0, q=3.0, gain=-2.0)],
        room_peqs_right=[],
    )
    assert _room_prefix(yaml) == ["room_peq_1"]
    assert _room_prefix(yaml, 1) == []
    assert "room_peq_r" not in yaml


# A room BOOST can clip above full scale. The emitter lowers the whole signal by
# the netted peak of the room chain plus a 1.0 dB margin (ADR-0399). Cuts alone
# never go above unity, so they emit nothing.
def test_cuts_only_room_correction_emits_no_headroom():
    profile = SoundProfile(enabled=False, curve_id="bk", simple_eq=SimpleEq())
    yaml = emit_sound_config(
        profile,
        room_peqs=[
            PeqFilter(freq=60.0, q=3.0, gain=-6.0),
            PeqFilter(freq=120.0, q=4.0, gain=-3.0),
        ],
    )
    assert "room_headroom" not in yaml
    assert _room_prefix(yaml) == ["room_peq_1", "room_peq_2"]


def test_room_boost_emits_headroom_preamp_so_net_gain_stays_at_unity():
    profile = SoundProfile(enabled=False, curve_id="bk", simple_eq=SimpleEq())
    yaml = emit_sound_config(
        profile,
        room_peqs=[
            PeqFilter(freq=45.0, q=5.0, gain=2.0),   # boost
            PeqFilter(freq=80.0, q=6.0, gain=-4.0),  # cut, netted against both
            PeqFilter(freq=120.0, q=4.0, gain=1.0),  # boost
        ],
    )
    # The netted peak is 1.9355 dB, less than the 3 dB sum of the boosts. With the
    # 1.0 dB margin the preamp is -2.9355 dB.
    assert "room_headroom:" in yaml
    assert "gain: -2.9355" in yaml
    assert _room_prefix(yaml) == [
        "room_peq_1", "room_peq_2", "room_peq_3", "room_headroom",
    ]


def test_room_headroom_trims_by_the_louder_channel_for_leader_bake():
    """The louder channel sets the shared headroom, so that neither can clip."""
    profile = SoundProfile(enabled=False, curve_id="bk", simple_eq=SimpleEq())
    yaml = emit_sound_config(
        profile,
        room_peqs=[PeqFilter(freq=50.0, q=4.0, gain=1.0)],        # +1 left
        room_peqs_right=[PeqFilter(freq=90.0, q=4.0, gain=3.0)],  # +3 right (louder)
    )
    # +3 dB plus the 1.0 dB margin.
    assert yaml.count("room_headroom:") == 1
    assert "gain: -4.0000" in yaml
    left, right = _pipeline_chains(yaml)
    assert "room_headroom" in left and "room_headroom" in right


def test_extract_room_peqs_skips_right_channel_filters_and_warns(caplog):
    import logging

    yaml = emit_sound_config(
        SoundProfile(enabled=False),
        room_peqs=[PeqFilter(freq=80.0, q=4.0, gain=-3.0)],
        room_peqs_right=[PeqFilter(freq=120.0, q=3.0, gain=-2.0)],
    )
    with caplog.at_level(logging.WARNING):
        extracted = extract_room_peqs_from_config_text(yaml)
    assert extracted == [PeqFilter(freq=80.0, q=4.0, gain=-3.0)]
    assert any(
        "event=sound.extract_room_peqs" in record.message
        and "result=right_channel_ignored" in record.message
        for record in caplog.records
    )


def test_extract_room_peqs_stays_quiet_on_solo_configs(caplog):
    import logging

    yaml = emit_sound_config(
        SoundProfile(enabled=False),
        room_peqs=[PeqFilter(freq=80.0, q=4.0, gain=-3.0)],
    )
    with caplog.at_level(logging.WARNING):
        extract_room_peqs_from_config_text(yaml)
    assert not any(
        "event=sound.extract_room_peqs" in record.message
        for record in caplog.records
    )


def test_playback_pipe_path_emits_file_sink_for_the_bonded_leader():
    yaml = emit_sound_config(
        SoundProfile(enabled=True, curve_id="harman", simple_eq=SimpleEq()),
        room_peqs=[PeqFilter(freq=80.0, q=4.0, gain=-3.0)],
        room_peqs_right=[PeqFilter(freq=120.0, q=2.0, gain=-2.0)],
        enable_rate_adjust=False,
        playback_pipe_path="/run/jasper-snapserver/snapfifo",
    )
    assert "type: File" in yaml
    assert 'filename: "/run/jasper-snapserver/snapfifo"' in yaml
    assert "enable_rate_adjust: false" in yaml
    assert 'device: "jts_ring_playback"' not in yaml
    assert 'device: "jts_ring_capture"' in yaml
    assert "volume_limit: 0.0" in yaml


def test_playback_pipe_path_none_is_byte_identical_solo():
    profile = SoundProfile(
        enabled=True, curve_id="harman", simple_eq=SimpleEq(bass_db=2.0)
    )
    kwargs = dict(
        room_peqs=[PeqFilter(freq=80.0, q=4.0, gain=-3.0)],
        profile_id="solo-bytes",
    )
    without_axis = emit_sound_config(profile, **kwargs)
    with_default = emit_sound_config(profile, playback_pipe_path=None, **kwargs)
    assert without_axis == with_default
    assert 'device: "jts_ring_playback"' in without_axis
    assert "type: File" not in without_axis


def test_playback_pipe_path_requires_rate_adjust_off():
    """A File sink has no output clock, and snapclient is the only rate tracker of
    the synced chain."""
    import pytest

    with pytest.raises(ValueError, match="enable_rate_adjust=False"):
        emit_sound_config(
            SoundProfile(enabled=False),
            enable_rate_adjust=True,
            playback_pipe_path="/run/jasper-snapserver/snapfifo",
        )


def test_playback_pipe_path_format_stays_pinned_regardless_of_playback_format():
    yaml = emit_sound_config(
        SoundProfile(enabled=False),
        enable_rate_adjust=False,
        playback_pipe_path="/run/jasper-snapserver/snapfifo",
    )
    # Look only at the playback block: capture always has format S32_LE.
    playback_block = yaml.split("playback:", 1)[1]
    assert "type: File" in playback_block
    assert "format: S16_LE" in playback_block


def test_playback_pipe_path_with_explicit_playback_format_raises_regardless_of_value():
    """The guard looks at whether the argument is given, not at its value."""
    import pytest

    with pytest.raises(ValueError, match="different axes"):
        emit_sound_config(
            SoundProfile(enabled=False),
            enable_rate_adjust=False,
            playback_format="S16_LE",
            playback_pipe_path="/run/jasper-snapserver/snapfifo",
        )


def test_playback_pipe_path_omitted_never_raises_even_after_the_default_rebinds(
    monkeypatch,
):
    """A `!= DEFAULT_PLAYBACK_FORMAT` check would compare the live global with the
    default bound at definition time, and refuse callers that pass nothing."""
    import jasper.active_speaker.graph.emit.flat as camilla_yaml

    monkeypatch.setattr(camilla_yaml, "DEFAULT_PLAYBACK_FORMAT", "S32_LE")
    yaml = emit_sound_config(
        SoundProfile(enabled=False),
        enable_rate_adjust=False,
        playback_pipe_path="/run/jasper-snapserver/snapfifo",
    )
    playback_block = yaml.split("playback:", 1)[1]
    assert "format: S16_LE" in playback_block  # DEFAULT_PIPE_SINK_FORMAT


def test_channel_delays_emit_delay_filters_only_on_distinct_room_chains():
    yaml = emit_sound_config(
        SoundProfile(enabled=False),
        room_peqs=[],
        room_peqs_right=[],
        channel_delays_ms=(1.25, 0.0),
    )

    assert "room_delay_l:" in yaml
    assert "type: Delay" in yaml
    assert "delay: 1.2500" in yaml
    assert "unit: ms" in yaml
    assert "gain: 1.2500" not in yaml
    assert "volume_limit: 0.0" in yaml
    assert _room_prefix(yaml, 0) == ["room_delay_l"]
    assert _room_prefix(yaml, 1) == []


def test_channel_delays_default_and_zero_are_solo_byte_identical():
    profile = SoundProfile(enabled=True, simple_eq=SimpleEq(bass_db=2.0))
    base = emit_sound_config(profile, room_peqs=[PeqFilter(freq=80, q=4, gain=-3)])
    explicit_zero = emit_sound_config(
        profile,
        room_peqs=[PeqFilter(freq=80, q=4, gain=-3)],
        channel_delays_ms=(0.0, 0.0),
    )

    assert explicit_zero == base
    assert "room_delay_" not in base


def test_nonzero_channel_delay_requires_leader_bake_right_chain():
    import pytest

    with pytest.raises(ValueError, match="requires room_peqs_right"):
        emit_sound_config(
            SoundProfile(enabled=False),
            room_peqs=[],
            channel_delays_ms=(0.0, 1.0),
        )


def test_channel_delays_reject_negative_or_non_finite_values():
    import math
    import pytest

    with pytest.raises(ValueError, match="positive-only"):
        emit_sound_config(
            SoundProfile(enabled=False),
            room_peqs_right=[],
            channel_delays_ms=(-0.1, 0.0),
        )
    with pytest.raises(ValueError, match="finite"):
        emit_sound_config(
            SoundProfile(enabled=False),
            room_peqs_right=[],
            channel_delays_ms=(math.nan, 0.0),
        )


def test_solo_default_uses_alsa_capture_without_resampler():
    yaml = emit_sound_config(SoundProfile(enabled=False))
    assert "resampler:" not in yaml
    assert "type: Alsa" in yaml
    assert "type: File" not in yaml


def test_the_flat_startup_graph_names_both_ring_devices_s32le(monkeypatch):
    # Without this patch, resolve_ring_wire() reads the host's own
    # /etc/jasper/jasper.env and /var/lib/jasper/fanin.env.
    import jasper.fanin.coupling as fc
    import jasper.active_speaker.graph.ring_wire as ring_wire
    from jasper.active_speaker.graph.emit.flat import emit_flat_outputd_cutover_config

    monkeypatch.setattr(
        ring_wire,
        "resolve_ring_wire",
        lambda topology=None: fc.RingWire(
            sample_format=fc.RING_WIRE_FORMAT_WIDE,
            ring_a_channels=2,
            ring_b_channels=2,
            period_frames=fc.RING_SLOT_FRAMES,
        ),
    )
    yaml = emit_flat_outputd_cutover_config()
    capture = yaml.split("  capture:\n", 1)[1].split("\n  playback:\n", 1)[0]
    playback = yaml.split("\n  playback:\n", 1)[1].split("\nfilters:\n", 1)[0]
    assert 'device: "jts_ring_capture"' in capture
    assert "format: S32_LE" in capture
    assert "type: Alsa" in capture
    assert 'device: "jts_ring_playback"' in playback
    assert "format: S32_LE" in playback
    assert "type: Alsa" in playback
    assert "chunksize: 128" in yaml
    assert "queuelimit: 1" in yaml
    assert "target_level: 128" in yaml
    assert "enable_rate_adjust: false" in yaml
    assert "volume_limit: 0.0" in yaml


def _mono_topology(output_index: int, hardware: dict | None = None):
    return saved_topology(
        saved_group("mono", first=output_index),
        hardware=hardware or saved_hardware("innomaker_hifi_amp_pro", card_id="sndrpimerusamp"),
    )


def _stereo_topology():
    return saved_topology(
        saved_group("left"), saved_group("right", first=1),
        hardware=saved_hardware("innomaker_hifi_amp_pro", card_id="sndrpimerusamp"),
    )


def _room_prefix(yaml_text: str, channel: int = 0) -> list[str]:
    names = _pipeline_names(yaml_text, channel)
    inner = names.split("[", 1)[1].rsplit("]", 1)[0]
    chain = [n.strip() for n in inner.split(",")]
    return [n for n in chain if not n.startswith("sound_") and n != "flat"]


def _pipeline_names(yaml_text: str, channel: int) -> str:
    lines = yaml_text.splitlines()
    for index, line in enumerate(lines):
        if line.strip() == f"channels: [{channel}]":
            return lines[index + 1].strip()
    raise AssertionError(f"no Filter step for channel {channel} in:\n{yaml_text}")


def test_mono_on_output_0_renders_channel_1_hard_muted():
    from jasper.active_speaker.graph.names import STARTUP_MUTE_GAIN_DB
    from jasper.active_speaker.graph.names import output_commission_mute_name
    from jasper.active_speaker.graph.emit.flat import emit_flat_outputd_cutover_config

    yaml = emit_flat_outputd_cutover_config(topology=_mono_topology(0))

    mute = output_commission_mute_name(1)
    # The device stays 2 channels wide; the graph makes the silence.
    assert "channels: 2" in yaml
    assert f"  {mute}:\n    type: Gain" in yaml
    assert f"gain: {STARTUP_MUTE_GAIN_DB:.4f}" in yaml
    assert "mute: true" in yaml
    # The mute must be the LAST name in its chain.
    assert _pipeline_names(yaml, 1).endswith(f"{mute}]")
    assert _room_prefix(yaml, 0) == []
    assert output_commission_mute_name(0) not in yaml


def test_mono_on_output_1_renders_channel_0_hard_muted():
    from jasper.active_speaker.graph.names import output_commission_mute_name
    from jasper.active_speaker.graph.emit.flat import emit_flat_outputd_cutover_config

    yaml = emit_flat_outputd_cutover_config(topology=_mono_topology(1))

    mute = output_commission_mute_name(0)
    assert _pipeline_names(yaml, 0).endswith(f"flat, {mute}]")
    assert _room_prefix(yaml, 1) == []
    assert output_commission_mute_name(1) not in yaml


def test_stereo_and_unconfigured_topologies_render_byte_identical_flat_config():
    from jasper.active_speaker.graph.emit.flat import emit_flat_outputd_cutover_config

    # The runtime contract refuses to SELECT this file for a speaker that is not
    # configured.
    baseline = emit_flat_outputd_cutover_config(topology=new_topology_draft())

    assert emit_flat_outputd_cutover_config(topology=_stereo_topology()) == baseline
    assert "commission_mute" not in baseline
    assert _room_prefix(baseline, 0) == []
    assert _pipeline_names(baseline, 0).endswith("flat]")
    assert _room_prefix(baseline, 1) == []


def _unconfigured_draft():

    return new_topology_draft()


def _mono_past_the_graph_topology():
    return _mono_topology(5, saved_hardware(card_id="DAC8"))


def _master_gain_mapping(doc) -> dict[int, list[dict]]:
    mixer = doc["mixers"]["master_gain"]
    assert mixer["channels"] == {"in": 2, "out": 2}
    return {entry["dest"]: entry["sources"] for entry in mixer["mapping"]}


def _channel_filter_names(doc, channel: int) -> list[str]:
    for step in doc["pipeline"]:
        if step.get("type") == "Filter" and step.get("channels") == [channel]:
            return step["names"]
    raise AssertionError(f"no Filter step for channel {channel}")


@pytest.mark.parametrize(
    ("make_topology", "fold_output"),
    [
        pytest.param(lambda: _mono_topology(0), 0, id="mono-on-output-0"),
        pytest.param(lambda: _mono_topology(1), 1, id="mono-on-output-1"),
        pytest.param(_stereo_topology, None, id="stereo"),
        pytest.param(_unconfigured_draft, None, id="unconfigured-draft"),
        pytest.param(_mono_past_the_graph_topology, None, id="mono-past-the-graph"),
    ],
)
def test_master_gain_folds_both_program_channels_only_onto_a_declared_mono_output(
    make_topology, fold_output
):
    import yaml as yaml_lib

    from jasper.active_speaker.graph.names import output_commission_mute_name
    from jasper.camilla.emit import MONO_SUM_GAIN_DB
    from jasper.active_speaker.graph.emit.flat import emit_flat_outputd_cutover_config

    doc = yaml_lib.safe_load(
        emit_flat_outputd_cutover_config(topology=make_topology())
    )

    # Hearing safety: the master fader can never boost.
    assert doc["devices"]["volume_limit"] == 0.0
    assert doc["devices"]["capture"]["channels"] == 2
    assert doc["devices"]["playback"]["channels"] == 2

    mapping = _master_gain_mapping(doc)
    assert sorted(mapping) == [0, 1]
    for dest, sources in mapping.items():
        if dest == fold_output:
            assert [source["channel"] for source in sources] == [0, 1]
            assert [source["gain"] for source in sources] == [
                pytest.approx(MONO_SUM_GAIN_DB, abs=1e-4)
            ] * 2
            assert [source["inverted"] for source in sources] == [False, False]
        else:
            assert sources == [{"channel": dest, "gain": 0, "inverted": False}]

    # The output that nobody claims stays muted, or it would play raw program.
    for channel in (0, 1):
        names = _channel_filter_names(doc, channel)
        expect_muted = fold_output is not None and channel != fold_output
        mute_name = output_commission_mute_name(channel)
        assert (names[-1] == mute_name) is expect_muted
        if expect_muted:
            assert doc["filters"][mute_name]["parameters"]["mute"] is True


def test_mono_fold_is_refused_when_it_would_leave_an_output_live():
    with pytest.raises(ValueError):
        emit_sound_config(SoundProfile(enabled=False), mono_fold_output=0)
    # A destination outside the width needs no guard of its own: it leaves a
    # channel unmuted.
    with pytest.raises(ValueError):
        emit_sound_config(
            SoundProfile(enabled=False),
            muted_outputs=[0],
            mono_fold_output=FLAT_PROGRAM_WIDTH,
        )


def test_emit_sound_config_rejects_muting_every_channel():
    with pytest.raises(ValueError):
        emit_sound_config(
            SoundProfile(enabled=False), muted_outputs=range(FLAT_PROGRAM_WIDTH)
        )


def test_emit_sound_config_rejects_out_of_range_muted_output():
    import pytest

    with pytest.raises(ValueError, match="playback channels"):
        emit_sound_config(SoundProfile(enabled=False), muted_outputs=[2])


def test_muted_outputs_none_and_empty_are_byte_identical_to_default():
    profile = SoundProfile(enabled=False)
    baseline = emit_sound_config(profile)

    assert emit_sound_config(profile, muted_outputs=None) == baseline
    assert emit_sound_config(profile, muted_outputs=[]) == baseline


def test_muted_outputs_leaves_the_CLAIMED_channel_byte_identical():
    profile = SoundProfile(enabled=False)
    baseline = emit_sound_config(profile)
    width_matched = emit_sound_config(profile, muted_outputs=[1])

    assert _pipeline_names(width_matched, 0) == _pipeline_names(baseline, 0)
    assert width_matched.split("filters:")[0] == baseline.split("filters:")[0]
    assert width_matched.split("mixers:")[1].split("pipeline:")[0] == (
        baseline.split("mixers:")[1].split("pipeline:")[0]
    )


def _write_topology_artifact(tmp_path, monkeypatch, payload) -> None:
    import json

    artifact = tmp_path / "output_topology.json"
    artifact.write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setenv("JASPER_OUTPUT_TOPOLOGY_PATH", str(artifact))


def test_production_call_shape_reads_the_saved_topology_from_disk(
    tmp_path, monkeypatch
):
    from jasper.active_speaker.graph.names import output_commission_mute_name
    from jasper.active_speaker.graph.emit.flat import emit_flat_outputd_cutover_config

    _write_topology_artifact(tmp_path, monkeypatch, _mono_topology(0).to_dict())

    yaml = emit_flat_outputd_cutover_config()

    assert _pipeline_names(yaml, 1).endswith(
        f"flat, {output_commission_mute_name(1)}]"
    )
    assert output_commission_mute_name(0) not in yaml


def test_production_call_shape_missing_topology_renders_the_golden(
    tmp_path, monkeypatch
):
    from jasper.active_speaker.graph.emit.flat import emit_flat_outputd_cutover_config

    monkeypatch.setenv(
        "JASPER_OUTPUT_TOPOLOGY_PATH", str(tmp_path / "does-not-exist.json")
    )

    assert emit_flat_outputd_cutover_config() == emit_flat_outputd_cutover_config(
        topology=new_topology_draft()
    )


def test_production_call_shape_corrupt_topology_renders_the_golden_without_raising(
    tmp_path, monkeypatch
):
    from jasper.active_speaker.graph.emit.flat import emit_flat_outputd_cutover_config

    artifact = tmp_path / "output_topology.json"
    artifact.write_text("{not json", encoding="utf-8")
    monkeypatch.setenv("JASPER_OUTPUT_TOPOLOGY_PATH", str(artifact))

    assert emit_flat_outputd_cutover_config() == emit_flat_outputd_cutover_config(
        topology=new_topology_draft()
    )
