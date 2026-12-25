# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Shared topology declarations and observed hardware inputs."""

from jasper.output.dac import label_for, physical_output_count_for
from jasper.output.speaker_layout import PASSIVE_MAIN_MODE, REQUIRED_ROLES_BY_MODE
from jasper.output.topology import (
    OUTPUT_TOPOLOGY_KIND,
    OutputTopology,
)

_ROUTE_BY_KIND = {
    "left": "main_left_group_id", "right": "main_right_group_id", "mono": "mono_group_id",
}


def saved_hardware(device_id: str = "hifiberry_dac8x", **fields) -> dict:
    """A saved layout's ``hardware``; a DAC from the profile table brings its label and width."""
    return {
        "device_id": device_id,
        "device_label": label_for(device_id) or device_id,
        "physical_output_count": physical_output_count_for(device_id),
        **fields,
    }


def saved_group(kind: str, mode: str = PASSIVE_MAIN_MODE, first: int = 0, **channel) -> dict:
    """One saved speaker group: the roles of ``mode`` on consecutive outputs from ``first``."""
    if kind == "subwoofer":
        mode = kind
    return {
        "id": "sub" if kind == "subwoofer" else kind,
        "label": "Subwoofer" if kind == "subwoofer" else f"{kind.title()} speaker",
        "kind": kind,
        "mode": mode,
        "channels": [
            {
                "role": role,
                "physical_output_index": first + offset,
                **({"startup_muted": True, "protection_required": True} if role == "tweeter" else {}),
                **channel,
            }
            for offset, role in enumerate(REQUIRED_ROLES_BY_MODE[mode])
        ],
    }


def saved_layout(
    *groups: dict, hardware: dict | None = None, routing: dict | None = None,
    topology_id: str = "bench", name: str = "Bench speaker",
) -> dict:
    """A saved output layout as raw JSON; the routing follows the groups' kinds."""
    if routing is None:
        routing = {_ROUTE_BY_KIND[group["kind"]]: group["id"] for group in groups if group["kind"] != "subwoofer"}
        if subs := [group["id"] for group in groups if group["kind"] == "subwoofer"]:
            routing["subwoofer_group_ids"] = subs
    return {
        "artifact_schema_version": 1,
        "kind": OUTPUT_TOPOLOGY_KIND,
        "topology_id": topology_id,
        "name": name,
        "status": "draft",
        "hardware": saved_hardware() if hardware is None else hardware,
        "speaker_groups": list(groups),
        "routing": routing,
    }


def saved_topology(*groups: dict, **layout) -> OutputTopology:
    return OutputTopology.from_mapping(saved_layout(*groups, **layout))


def _topology(
    *,
    groups: list[dict],
    routing: dict | None = None,
    hardware: dict | None = None,
) -> OutputTopology:
    return saved_topology(
        *groups, routing=routing or {}, hardware=hardware,
        topology_id="living_room", name="Living room",
    )


def _passive_sub_topology_raw(fc: object) -> dict:
    corner = {} if fc is None else {"crossover_fc_hz": fc}
    return saved_layout(
        saved_group("left"), saved_group("right", first=1), saved_group("subwoofer", first=2, **corner),
        hardware=saved_hardware(card_id="DAC8"),
    )


def _fingerprint_topology() -> OutputTopology:
    """The layout behind the pinned v1 digest, which covers the group labels."""
    return saved_topology(
        {**saved_group("left"), "label": "Left"}, {**saved_group("right", first=1), "label": "Right"})


