# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The physical driver targets a measurement addresses, and their fingerprints."""

from __future__ import annotations

from typing import Any, Mapping

from jasper.output.topology import (
    OutputTopology,
    canonical_fingerprint,
    crossover_speaker_groups,
    main_speaker_groups,
    topology_is_subless_passive_mains,
)


def measured_speaker_groups(topology: OutputTopology) -> list[Any]:
    """The groups whose drivers need per-driver measurement evidence.

    Every crossover group, PLUS a subless passive main, whose one full-range
    driver a recommissioning session measures with one routed solo and so needs
    the same target, safety limits and ceilings. Passive mains WITH a sub are
    bass management, not this session.
    """
    groups = crossover_speaker_groups(topology)
    if topology_is_subless_passive_mains(topology):
        groups = groups + main_speaker_groups(topology)
    return groups


def _target_fingerprint(
    topology: OutputTopology,
    target: Mapping[str, Any],
) -> str:
    """Fingerprint the physical output target that measurement evidence proves."""

    return canonical_fingerprint({
        "topology_id": topology.topology_id,
        "hardware": topology.hardware.to_dict(),
        "speaker_group_id": target.get("speaker_group_id"),
        "speaker_group_kind": target.get("speaker_group_kind"),
        "speaker_group_mode": target.get("speaker_group_mode"),
        "role": target.get("role"),
        **({"output_variant": target["output_variant"]} if target.get("output_variant", "primary") != "primary" else {}),
        "output_index": target.get("output_index"),
    })


def physical_driver_target(
    topology: OutputTopology,
    group: Any,
    channel: Any,
) -> dict[str, Any]:
    """Describe and fingerprint one physical driver channel.

    Eligibility remains the owning workflow's decision: measurement calls this
    only for active groups, while driver research may also describe a passive
    full-range component. Keeping construction here gives both workflows one
    target-identity contract without widening measurement eligibility.
    """

    target = {
        "target_id": channel.target_id(group.id),
        **({"output_variant": channel.output_variant} if channel.output_variant != "primary" else {}),
        "speaker_group_id": group.id,
        "speaker_group_label": group.label,
        "speaker_group_kind": group.kind,
        "speaker_group_mode": group.mode,
        "role": channel.role,
        "output_index": channel.physical_output_index,
        "output_label": (
            channel.human_output_label
            or (
                f"DAC output {channel.physical_output_index + 1}"
                if channel.physical_output_index is not None
                else None
            )
        ),
    }
    target["target_fingerprint"] = _target_fingerprint(topology, target)
    return target


def active_driver_targets(topology: OutputTopology, side: str = "") -> list[dict[str, Any]]:
    """Return the driver targets that need measurement evidence, of ``side`` only when it names one.

    Eligibility is :func:`measured_speaker_groups`, WIDER than "has a crossover".
    """
    targets = [
        physical_driver_target(topology, group, channel)
        for group in measured_speaker_groups(topology)
        for channel in group.channels
    ]
    return [target for target in targets if target["speaker_group_kind"] == side] if side else targets


def side_outputs(topology: OutputTopology, side: str = "") -> frozenset[int] | None:
    """The physical output indexes a take of ``side`` may play; ``None`` (every output) for no side.

    A side the topology lacks holds no output (ADR-0484).
    """
    return frozenset(target["output_index"] for target in active_driver_targets(topology, side)) if side else None
