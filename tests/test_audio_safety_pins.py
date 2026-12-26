# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import math
from pathlib import Path

import pytest
import yaml
from yaml.nodes import MappingNode, ScalarNode

from jasper.voice.tts_playout import TtsPlayout

REPO = Path(__file__).resolve().parents[1]

# The two symbols commit 6304556a4 ("Remove fixed TTS gain ceiling",
# 2026-07-01) deleted: the ceiling constant itself, and the helper that
# clamped a requested gain up against it. Today's replacement is
# `sanitize_tts_gain_db` (floor + non-finite only, no ceiling). Both names
# are assembled from fragments so this file does not itself contain the
# banned text — the pin greps source, and a literal here would make the
# grep hit its own guard if the scan ever widens.
REMOVED_TTS_MAX_SYMBOL = "MAX_" + "TTS_GAIN_DB"
REMOVED_TTS_CLAMP_SYMBOL = "clamp_" + "tts_gain_db"
REMOVED_TTS_CEILING_SYMBOLS = (REMOVED_TTS_MAX_SYMBOL, REMOVED_TTS_CLAMP_SYMBOL)

# Where a fixed ceiling could live: the module that defines the gain policy, and the one
# mixer that applies it to samples in both daemons. The daemons hold no assistant gain
# code of their own (ADR-0526).
RUST_TTS_GAIN_FILES = (
    "rust/jasper-tts-protocol/src/loudness.rs",
    "rust/jasper-tts-protocol/src/mixer.rs",
)


def test_fixed_tts_gain_ceiling_is_removed() -> None:
    for rel in RUST_TTS_GAIN_FILES:
        path = REPO / rel
        assert path.is_file(), (
            f"{rel}: file in the TTS gain ban list no longer exists. If gain "
            "code moved, re-point RUST_TTS_GAIN_FILES at its new home — a "
            "silently-vanished entry is a hole in the ban, not a pass."
        )
        text = path.read_text()
        for symbol in REMOVED_TTS_CEILING_SYMBOLS:
            assert symbol not in text, (
                f"{rel}: reintroduced a fixed max TTS gain ceiling "
                f"({symbol}). Assistant loudness should be governed by the "
                "measured target plus the dynamic peak-aware cap, not a "
                "universal source-gain clamp."
            )
    assert not hasattr(TtsPlayout, REMOVED_TTS_MAX_SYMBOL)


def _single_mapping_value(node: MappingNode, key: str, *, label: str):
    values = [
        value_node
        for key_node, value_node in node.value
        if isinstance(key_node, ScalarNode) and key_node.value == key
    ]
    assert len(values) == 1, (
        f"{label}: expected exactly one {key!r} key, found {len(values)}"
    )
    return values[0]


def _static_devices_volume_limit(text: str, *, label: str) -> float:
    root = yaml.compose(text, Loader=yaml.SafeLoader)
    assert isinstance(root, MappingNode), f"{label}: root must be a YAML mapping"
    devices = _single_mapping_value(root, "devices", label=label)
    assert isinstance(devices, MappingNode), f"{label}: devices must be a mapping"
    volume_limit = _single_mapping_value(
        devices,
        "volume_limit",
        label=f"{label}: devices",
    )
    assert isinstance(volume_limit, ScalarNode), (
        f"{label}: devices.volume_limit must be a scalar"
    )
    assert volume_limit.tag in {
        "tag:yaml.org,2002:float",
        "tag:yaml.org,2002:int",
    }, f"{label}: devices.volume_limit must be a YAML number"
    try:
        value = float(volume_limit.value)
    except ValueError as exc:
        raise AssertionError(
            f"{label}: devices.volume_limit must be numeric"
        ) from exc
    assert math.isfinite(value), f"{label}: devices.volume_limit must be finite"
    return value


def test_every_static_camilladsp_config_caps_volume_at_zero_db() -> None:
    yamls = sorted((REPO / "deploy" / "camilladsp").glob("*.yml"))
    assert yamls, "deploy/camilladsp/*.yml not found (moved?)"
    for path in yamls:
        rel = path.relative_to(REPO)
        text = path.read_text()
        value = _static_devices_volume_limit(text, label=str(rel))
        assert value <= 0.0, (
            f"{rel}: devices.volume_limit {value} is positive — the project "
            "safety ceiling caps the main fader at full scale (0 dB)."
        )


@pytest.mark.parametrize(
    "text",
    [
        "filters:\n  volume_limit: 0.0\ndevices:\n  samplerate: 48000\n",
        "devices:\n  volume_limit: 0.0\ndevices: {volume_limit: 9.0}\n",
        'devices:\n  volume_limit: 0.0\n"devices":\n  volume_limit: 9.0\n',
        "devices:\n  volume_limit: 0.0\n  volume_limit: 9.0\n",
        "devices:\n  playback:\n    volume_limit: 0.0\n",
        'devices:\n  volume_limit: "0.0"\n',
        "devices:\n  volume_limit: .nan\n",
    ],
)
def test_static_camilla_volume_limit_pin_rejects_ambiguous_ownership(
    text: str,
) -> None:
    with pytest.raises(AssertionError):
        _static_devices_volume_limit(text, label="synthetic.yml")
