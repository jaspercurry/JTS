# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import math
import re
from pathlib import Path

import pytest
import yaml
from yaml.nodes import MappingNode, ScalarNode

from jasper.output.topology_store import new_topology_draft
from jasper.sound.camilla_yaml import render_flat_cutover_configs
from jasper.voice.tts_playout import TtsPlayout
from tests.output_topology_fixtures import saved_group, saved_hardware, saved_topology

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

# Files the ban covers, in three groups — every entry is a place a fixed
# ceiling could live, and the group says why.
#
#   DEFINE the shared gain policy (2). Where the removed ceiling was
#   declared, and the module re-exporting that policy. Both daemons now
#   import `jasper_tts_protocol::loudness` directly, so there is one
#   definition site and no per-daemon copy to police.
#
#   APPLY the policy to samples (3). A ceiling reintroduced at an
#   application site never touches a policy module, so covering only the
#   definers would leave a reintroduced fixed ceiling free to evade the
#   ban pin.
#
#   CARRY the TTS command stream (1). outputd's TTS bridge held
#   `fallback_gain_db: MAX_TTS_GAIN_DB` until 6304556a4 removed it, and
#   still dispatches every TTS command, which makes it the natural place
#   for fallback-gain state to grow back. Local gain math has in fact grown
#   here before (deep-audit DA-0590: a private `db_to_linear` duplicating
#   the shared helper).
#
# Of these six, 6304556a4 deleted ceiling references from five — and not
# uniformly, which is itself the argument for banning both symbols rather
# than one: tts-protocol/loudness.rs (which declared them), outputd/mixer.rs
# (which re-exported them) and fanin/tts.rs carried BOTH; outputd/tts.rs
# carried only the MAX_ constant; core.rs carried only the clamp helper. A
# one-symbol ban would have missed a file either way round.
#
# The sixth is covered structurally, not historically: assistant_source.rs
# postdates the removal — created later by 2ac841f24 (#2063) — so it is
# covered because it applies gain today, not because it ever carried a
# ceiling.
#
# Deliberately NOT covered: fanin/state.rs and outputd/state.rs. They are
# pure STATUS renderers — they read a decided gain and serialize it, and
# have no authority to cap one. Adding them would widen the ban past what
# it can honestly claim to guard.
RUST_TTS_GAIN_FILES = (
    "rust/jasper-tts-protocol/src/loudness.rs",
    "rust/jasper-outputd/src/mixer.rs",
    "rust/jasper-fanin/src/tts.rs",
    "rust/jasper-outputd/src/assistant_source.rs",
    "rust/jasper-outputd/src/core.rs",
    "rust/jasper-outputd/src/tts.rs",
)

RUST_OUTPUTD_MIXER = "rust/jasper-outputd/src/mixer.rs"

RUST_OUTPUTD_MIXER_GAIN_SYMBOLS = (
    "apply_gain",
    "sanitize_tts_gain_db",
    "gain_db_to_linear",
    "DEFAULT_TTS_GAIN_DB",
    "MIN_TTS_GAIN_DB",
)

_RUST_SHARED_LOUDNESS_USE_PAT = re.compile(
    r"^pub use jasper_tts_protocol::loudness::\{(?P<body>[^}]+)\};",
    re.MULTILINE | re.DOTALL,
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


def test_outputd_mixer_reexports_shared_tts_gain_helpers() -> None:
    text = (REPO / RUST_OUTPUTD_MIXER).read_text()
    match = _RUST_SHARED_LOUDNESS_USE_PAT.search(text)
    assert match, (
        f"{RUST_OUTPUTD_MIXER}: outputd mixer no longer re-exports TTS gain "
        "helpers from jasper_tts_protocol::loudness. If this is intentional, "
        "update the safety pin and explain how outputd helper callers still "
        "cannot drift from the shared assistant loudness policy."
    )
    exported = set(re.findall(r"\b[A-Za-z_][A-Za-z0-9_]*\b", match.group("body")))
    missing = sorted(set(RUST_OUTPUTD_MIXER_GAIN_SYMBOLS) - exported)
    assert not missing, (
        f"{RUST_OUTPUTD_MIXER}: missing shared TTS gain re-export(s): "
        f"{', '.join(missing)}"
    )
    for symbol in RUST_OUTPUTD_MIXER_GAIN_SYMBOLS:
        assert not re.search(rf"^(?:pub\s+)?fn\s+{symbol}\b", text, re.MULTILINE), (
            f"{RUST_OUTPUTD_MIXER}: {symbol} is locally defined instead of "
            "re-exported from jasper_tts_protocol::loudness."
        )
        assert not re.search(
            rf"^(?:pub\s+)?const\s+{symbol}\b", text, re.MULTILINE
        ), (
            f"{RUST_OUTPUTD_MIXER}: {symbol} is locally defined instead of "
            "re-exported from jasper_tts_protocol::loudness."
        )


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


def _devices_volume_limit(text: str, *, label: str) -> float:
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


@pytest.mark.parametrize(
    ("topology", "mutes_output_1"),
    [
        (new_topology_draft(), False),
        (saved_topology(saved_group("mono"), hardware=saved_hardware("innomaker_hifi_amp_pro")), True),
    ],
    ids=["default", "mono"],
)
def test_the_flat_startup_graph_caps_volume_at_zero_db(
    tmp_path, topology, mutes_output_1
) -> None:
    render_flat_cutover_configs(config_dir=tmp_path, topology=topology)
    (path,) = tmp_path.iterdir()
    text = path.read_text(encoding="utf-8")
    assert ("as_out1_commission_mute" in text) is mutes_output_1
    assert _devices_volume_limit(text, label=path.name) == 0.0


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
def test_the_volume_limit_pin_rejects_ambiguous_ownership(
    text: str,
) -> None:
    with pytest.raises(AssertionError):
        _devices_volume_limit(text, label="synthetic.yml")
