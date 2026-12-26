# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import math

import pytest
import yaml
from yaml.nodes import MappingNode, ScalarNode

from jasper.output.topology_store import new_topology_draft
from jasper.active_speaker.graph.emit.flat import render_flat_cutover_configs
from tests.output_topology_fixtures import saved_group, saved_hardware, saved_topology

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
