# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Target-identity helpers for ``runtime_contract``: the targets of a topology
and of a staged startup config, and the software-guard readiness read off
staged metadata."""

from __future__ import annotations

from typing import Any

from jasper.audio_routes.output_topology import OutputTopology

from ._common import software_guard_needed


def topology_target_signature(topology: OutputTopology) -> list[dict[str, Any]]:
    """Return the sorted target identity of every channel in a topology."""

    targets: list[dict[str, Any]] = []
    for group in topology.speaker_groups:
        for channel in group.channels:
            targets.append({
                "speaker_group_id": group.id,
                "role": channel.role,
                **({"output_variant": channel.output_variant} if channel.output_variant != "primary" else {}),
                "physical_output_index": channel.physical_output_index,
                "startup_muted": bool(channel.startup_muted),
                "protection_required": bool(channel.protection_required),
            })
    return sorted(targets, key=lambda item: (item["speaker_group_id"], item["role"], item.get("output_variant", "primary")))


def staged_target_signature(staged_config: dict[str, Any]) -> list[dict[str, Any]]:
    """Return the target identity recorded in a staged startup config."""

    targets = staged_config.get("targets")
    if not isinstance(targets, list):
        return []
    out: list[dict[str, Any]] = []
    for raw in targets:
        if not isinstance(raw, dict):
            continue
        out.append({
            "speaker_group_id": raw.get("speaker_group_id"),
            "role": raw.get("role"),
            **({"output_variant": raw["output_variant"]} if raw.get("output_variant", "primary") != "primary" else {}),
            "physical_output_index": raw.get("physical_output_index"),
            "startup_muted": bool(raw.get("startup_muted")),
            "protection_required": bool(raw.get("protection_required")),
        })
    return sorted(
        out,
        key=lambda item: (str(item["speaker_group_id"]), str(item["role"]), str(item.get("output_variant", "primary"))),
    )


def software_guard_ready_for_startup(
    topology: OutputTopology,
    staged_config: dict[str, Any],
) -> bool:
    """Return whether software-only compression-driver guard evidence is ready."""

    if not software_guard_needed(topology.speaker_groups):
        return True
    guard = staged_config.get("software_guard")
    if not isinstance(guard, dict):
        return False
    return (
        staged_config.get("status") == "staged"
        and bool(guard.get("passed"))
        and bool(guard.get("no_load"))
        and bool(guard.get("no_playback"))
    )
