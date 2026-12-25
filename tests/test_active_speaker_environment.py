# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import pytest

from jasper.active_speaker.camilla_yaml.emit_program import emit_active_speaker_program_config
from jasper.active_speaker.crossover_section import sections_by_role
from jasper.active_speaker.profile import ActiveSpeakerPreset
from jasper.active_speaker.environment import (
    classify_camilla_config_text,
    parse_camilla_statefile_config_path,
)
from tests.test_active_speaker_profile import _two_way_preset
from tests.transport_camilla_fixtures import RETIRED_ALOOP_PLAYBACK_DEVICE


def _active_config_text() -> str:
    return """
---
# Source: jasper.active_speaker.camilla_yaml.emit_active_speaker_baseline_config
# preset_id=test-active-v1
devices:
  samplerate: 48000
  chunksize: 1024
  target_level: 2048
  volume_limit: 0.0
  capture:
    type: Alsa
    channels: 2
    device: "plug:jasper_capture"
  playback:
    type: Alsa
    channels: 4
    device: "hw:DAC8,0"
mixers:
  split_active_2way:
    channels: { in: 2, out: 4 }
"""


def _outputd_config_text() -> str:
    return """
---
devices:
  samplerate: 48000
  chunksize: 1024
  target_level: 2048
  volume_limit: 0.0
  capture:
    type: Alsa
    channels: 2
    device: "plug:jasper_capture"
  playback:
    type: Alsa
    channels: 2
    device: "jts_ring_playback"
"""


def test_parse_camilla_statefile_config_path_handles_quotes() -> None:
    assert (
        parse_camilla_statefile_config_path('config_path: "/tmp/active.yml"\n')
        == "/tmp/active.yml"
    )


def test_classify_camilla_config_text_distinguishes_active_outputd_and_custom() -> None:
    active = classify_camilla_config_text(_active_config_text())
    outputd = classify_camilla_config_text(_outputd_config_text())
    assert active["classification"] == "active_startup_candidate"
    assert active["active_split"]["mixer_output_channels"] == 4
    assert outputd["classification"] == "jts_outputd_stereo"
    for device in ("hw:SomeDAC,0", RETIRED_ALOOP_PLAYBACK_DEVICE):
        custom = classify_camilla_config_text(
            _outputd_config_text().replace("jts_ring_playback", device)
        )
        assert custom["classification"] == "unknown_custom"
        assert custom["issues"][0]["code"] == "unknown_custom_camilla_config"


@pytest.mark.parametrize(
    "limit_line, expected_db, expected_code",
    [
        ("  volume_limit: 0.0\n", 0.0, None),
        ("  volume_limit: -3.0\n", -3.0, None),
        ("", None, "volume_limit_missing"),
        ("  volume_limit: null\n", None, "volume_limit_missing"),
        ("  volume_limit: 6.0\n", 6.0, "volume_limit_positive"),
        ("  volume_limit: invalid\n", None, "volume_limit_missing"),
        ("  volume_limit: .nan\n", None, "volume_limit_missing"),
        ("  volume_limit: .inf\n", None, "volume_limit_missing"),
        ("  volume_limit: nan\n", None, "volume_limit_missing"),
        ("  volume_limit: inf\n", None, "volume_limit_missing"),
        ("  volume_limit: -inf\n", None, "volume_limit_missing"),
        ("  volume_limit: 0.0\n  volume_limit: 6.0\n", None, "volume_limit_missing"),
    ],
)
def test_classify_volume_limit_verdicts(limit_line, expected_db, expected_code):
    summary = classify_camilla_config_text(_outputd_config_text().replace("  volume_limit: 0.0\n", limit_line))
    codes = {issue["code"] for issue in summary["issues"]}
    assert codes == (set() if expected_code is None else {expected_code})
    assert summary["volume_limit_db"] == expected_db
    assert summary["volume_limit_ok"] is (expected_code is None)


def test_classify_active_config_blocks_playback_split_channel_mismatch() -> None:
    text = _active_config_text().replace(
        'channels: 4\n    device: "hw:DAC8,0"',
        'channels: 3\n    device: "hw:DAC8,0"',
    )

    active = classify_camilla_config_text(text)

    assert active["classification"] == "active_startup_candidate"
    assert "active_playback_channels_mismatch" in {
        issue["code"] for issue in active["issues"]
    }


def test_classify_active_config_accepts_safe_dump_block_split_channels() -> None:
    text = _active_config_text().replace(
        "    channels: { in: 2, out: 4 }",
        "    channels:\n      in: 2\n      out: 4",
    )

    active = classify_camilla_config_text(text)

    assert active["active_split"]["mixer_output_channels"] == 4
    assert "active_split_output_channels_missing" not in {
        issue["code"] for issue in active["issues"]
    }


def test_classify_active_config_rejects_block_split_with_wrong_input_count() -> None:
    text = _active_config_text().replace(
        "    channels: { in: 2, out: 4 }",
        "    channels:\n      in: 999\n      out: 4",
    )

    active = classify_camilla_config_text(text)

    assert active["active_split"]["mixer_output_channels"] is None
    assert "active_split_output_channels_missing" in {
        issue["code"] for issue in active["issues"]
    }


def test_program_config_mixer_satisfies_active_split_ecosystem_contract() -> None:
    preset = ActiveSpeakerPreset.from_mapping(_two_way_preset("mono"))
    text = emit_active_speaker_program_config(
        preset,
        role_channels={"woofer": 0, "tweeter": 1},
        playback_device="hw:CARD=DAC8x,DEV=0",
        protection_sections_by_role=sections_by_role(preset.crossover_regions),
    )

    active = classify_camilla_config_text(text)

    assert active["classification"] == "active_startup_candidate"
    assert active["active_split"]["present"] is True
    assert active["active_split"]["way_count"] == 2
    assert active["active_split"]["mixer_output_channels"] == 2
    issue_codes = {issue["code"] for issue in active["issues"]}
    assert "active_split_output_channels_missing" not in issue_codes
    assert "active_playback_channels_mismatch" not in issue_codes
