# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Compile and bind speaker presets from crossover previews and output topology."""

from __future__ import annotations

import re
from typing import Any

from jasper.active_speaker.declaration.driver_protection import declared_protection_highpass_floor_hz
from jasper.active_speaker.declaration.preset import (
    ActiveChannelMap, ActiveSpeakerConfigError, ActiveSpeakerPreset, CrossoverRegion, DriverSpec, LocalSubwoofer,
    OutputChannel, SafetyEnvelope, required_driver_roles,
)
from jasper.active_speaker.declaration.vocabulary import (
    _normalise_filter_type, _slope_to_lr_order, supported_declaration_filter_types,
    supported_declaration_slopes_db_per_octave,
)
from jasper.output.speaker_layout import ADJACENT_PAIRS_BY_MAIN_MODE, DEFAULT_SUB_CROSSOVER_HZ, WAY_COUNT_BY_MAIN_MODE
from jasper.output.topology import OutputTopology, SpeakerChannel, main_speaker_groups, subwoofer_speaker_groups
from jasper.platform.json_fields import issue as _issue

_SAFE_STEM_RE = re.compile(r"[^A-Za-z0-9_.:-]+")


def _safe_stem(value: str) -> str:
    token = _SAFE_STEM_RE.sub("_", str(value or "").strip()).strip("_")
    return token[:80] or "active_speaker"


def _driver_spec_from_preview(role: str, driver: dict[str, Any]) -> DriverSpec:
    model = str(driver.get("model") or role).strip() or role
    manufacturer = str(driver.get("manufacturer") or "Operator research").strip()
    try:
        # The raw datasheet value; level_trim.declared_driver_gains() folds pad attenuation into the trims (#1665).
        sensitivity = driver.get("sensitivity_db_2v83_1m")
        sensitivity_db = float(sensitivity) if sensitivity is not None else None
    except (TypeError, ValueError):
        sensitivity_db = None
    return DriverSpec(
        role=role,
        manufacturer=manufacturer or "Operator research",
        model=model,
        sensitivity_db=sensitivity_db,
        # The ONE point that reads the confirmed ``required_protection_filters`` into the preset, so every floor gate
        # compares with the same number (#2491).
        protection_highpass_floor_hz=declared_protection_highpass_floor_hz(driver),
    )


def _output_channel(side: str, channel: SpeakerChannel, index: int) -> OutputChannel:
    return OutputChannel(
        index=index, side=side, driver_role=channel.role, output_variant=channel.output_variant,
        label=channel.human_output_label or f"DAC output {index + 1}", startup_muted=True,
    )


def _local_subwoofer_from_topology(
    topology: OutputTopology,
    *,
    main_output_count: int,
) -> tuple[LocalSubwoofer | None, list[dict[str, str]]]:
    """Derive the local-subwoofer lane from a routed subwoofer group.

    ``(None, issues)`` for a sub that is not exactly one group on one assigned output next to the mains: a sub output
    must never carry a full-range feed. The corner is the channel's own ``crossover_fc_hz``, or
    :data:`DEFAULT_SUB_CROSSOVER_HZ` when it leaves that unset.
    """
    sub_groups = subwoofer_speaker_groups(topology)
    if not sub_groups:
        return None, []
    issues: list[dict[str, str]] = []
    if len(sub_groups) != 1:
        issues.append(_issue(
            "blocker",
            "active_subwoofer_single_group_required",
            "active profile supports exactly one local subwoofer group",
        ))
        return None, issues
    group = sub_groups[0]
    sub_channels = [
        channel for channel in group.channels if channel.role == "subwoofer"
    ]
    if len(sub_channels) != 1:
        issues.append(_issue(
            "blocker",
            "active_subwoofer_channel_unresolved",
            f"{group.label} must have exactly one subwoofer channel",
        ))
        return None, issues
    sub_channel = sub_channels[0]
    output_index = sub_channel.physical_output_index
    crossover_fc_hz = (
        sub_channel.crossover_fc_hz
        if sub_channel.crossover_fc_hz is not None
        else DEFAULT_SUB_CROSSOVER_HZ
    )
    if output_index is None:
        issues.append(_issue(
            "blocker",
            "active_subwoofer_output_unassigned",
            f"{group.label} subwoofer is not assigned to a DAC output",
        ))
        return None, issues
    # The sub output MUST be the next contiguous channel after the mains: a misrouted index would mute the wrong
    # output, or leave the sub channel un-band-limited.
    if output_index != main_output_count:
        issues.append(_issue(
            "blocker",
            "active_subwoofer_output_not_contiguous",
            (
                f"{group.label} subwoofer must be on DAC output "
                f"{main_output_count + 1} (the next channel after the mains)"
            ),
        ))
        return None, issues
    try:
        sub = LocalSubwoofer(
            physical_output_index=output_index,
            label=group.label or "subwoofer",
            crossover_fc_hz=crossover_fc_hz,
        )
        sub.validate()
    except ActiveSpeakerConfigError as exc:
        issues.append(_issue(
            "blocker",
            "active_subwoofer_invalid",
            f"could not resolve a safe local subwoofer lane: {exc}",
        ))
        return None, issues
    return sub, issues


def compile_preset_from_crossover_preview(
    topology: OutputTopology,
    preview: dict[str, Any],
) -> tuple[ActiveSpeakerPreset | None, list[dict[str, str]]]:
    """Compile a crossover preview into active-speaker preset intent. No YAML, no CamillaDSP load, no playback."""

    issues: list[dict[str, str]] = []

    if preview.get("status") != "ready":
        # The two sides of a pair name the same crossover.
        reasons = dict.fromkeys(entry["message"] for group in preview.get("groups", [])
                                for crossover in group["crossovers"] for entry in crossover["issues"]
                                if entry["severity"] == "blocker")
        issues.append(_issue(
            "blocker",
            "crossover_preview_not_ready",
            " ".join(reasons) or "a preset requires a ready crossover preview",
        ))
        return None, issues

    if preview["source"]["topology_id"] != topology.topology_id:
        issues.append(_issue(
            "blocker",
            "crossover_preview_topology_mismatch",
            "crossover declaration is for a different output topology",
        ))
        return None, issues

    # "left" before "right".
    preview_groups = sorted(preview["groups"], key=lambda group: group["kind"])
    active_modes = {group["mode"] for group in preview_groups if ADJACENT_PAIRS_BY_MAIN_MODE[group["mode"]]}
    if len(active_modes) != 1:
        issues.append(_issue(
            "blocker",
            "crossover_preview_single_active_mode_required",
            "a preset requires one active speaker mode",
        ))
        return None, issues
    mode = next(iter(active_modes))
    way_count = WAY_COUNT_BY_MAIN_MODE[mode]

    kinds = [group["kind"] for group in preview_groups]
    if kinds == ["mono"]:
        layout = "mono"
    elif kinds == ["left", "right"]:
        layout = "stereo"
    else:
        issues.append(_issue(
            "blocker",
            "crossover_preview_layout_unsupported",
            "a preset supports one mono speaker or a left/right stereo pair",
        ))
        return None, issues

    roles = required_driver_roles(way_count)
    topology_groups = {
        group.id: group
        for group in topology.speaker_groups
        if group.mode == mode and group.kind in {"mono", "left", "right"}
    }
    outputs: list[OutputChannel] = []
    for preview_group in preview_groups:
        group_id = preview_group["group_id"]
        group = topology_groups.get(group_id)
        if group is None:
            issues.append(_issue(
                "blocker",
                "crossover_preview_group_missing",
                'The driver values are for another speaker layout. Check the drivers in "2. Driver details", then press "Save details".',
            ))
            continue
        for channel in group.channels:
            if channel.physical_output_index is None:
                issues.append(_issue(
                    "blocker",
                    "crossover_preview_channel_unassigned",
                    f"{group.label} {channel.role} is not assigned to a DAC output",
                ))
                continue
            outputs.append(_output_channel(group.kind, channel, channel.physical_output_index))
    if not issues and {output.index for output in outputs} != set(range(len(outputs))):
        issues.append(_issue(
            "blocker",
            "crossover_preview_outputs_gap",
            f'The drivers need outputs 1 to {len(outputs)}, without a gap. Choose them in "1. Speaker layout".',
        ))

    regions: list[CrossoverRegion] = []
    # Both sides of a pair name the same crossover.
    for crossover in preview_groups[0]["crossovers"]:
        lower_role, upper_role = crossover["between_roles"]
        # Zero is a declared corner below 0.005 Hz: the preview rounds it.
        frequency = crossover["proposed_frequency_hz"]
        filter_type = _normalise_filter_type(crossover["filter_type"])
        order = _slope_to_lr_order(crossover["slope_db_per_octave"])
        if frequency <= 0 or filter_type is None or order is None:
            # The vocabulary is READ, not spelled, so this message names the sets the entry gate offers.
            issues.append(_issue(
                "blocker",
                "crossover_preview_filter_unsupported",
                f"preview filter for {lower_role}/{upper_role} is not one of: "
                + ", ".join(supported_declaration_filter_types())
                + " at "
                + ", ".join(
                    f"{slope:g}"
                    for slope in supported_declaration_slopes_db_per_octave()
                )
                + " dB/octave",
            ))
            continue
        regions.append(CrossoverRegion(
            id=f"{lower_role}_{upper_role}_{int(round(frequency))}hz",
            lower_driver=lower_role,
            upper_driver=upper_role,
            fc_hz=frequency,
            target_type=filter_type,
            order=order,
            lower_polarity=crossover.get("lower_polarity") or "non-inverted",
            upper_polarity=crossover.get("upper_polarity") or "non-inverted",
            delay_ms=crossover.get("delay_ms"),
            delay_target_driver=crossover.get("delay_target_role"),
        ))

    # A routed local subwoofer is the lower half of the bass-management crossover; the mains' lowest driver carries
    # the complementary high-pass.
    local_subwoofer, sub_issues = _local_subwoofer_from_topology(
        topology, main_output_count=len(outputs)
    )
    issues.extend(sub_issues)

    if issues:
        return None, issues

    try:
        preset = ActiveSpeakerPreset(
            preset_id=f"preview-{_safe_stem(topology.topology_id)}-{way_count}way",
            name=f"{topology.name} preview-derived active {way_count}-way",
            way_count=way_count,
            channel_map=ActiveChannelMap(layout=layout, outputs=tuple(sorted(outputs, key=lambda item: item.index))),
            drivers={role: _driver_spec_from_preview(role, preview["drivers"][role]) for role in roles},
            crossover_regions=tuple(regions),
            local_subwoofer=local_subwoofer,
            safety=SafetyEnvelope(),
            notes="Derived from jts_active_speaker_crossover_preview; review before load.",
        )
        preset.validate()
    except ActiveSpeakerConfigError as exc:
        issues.append(_issue(
            "blocker",
            "crossover_preview_preset_invalid",
            f"JTS cannot build this speaker: {exc}",
        ))
        return None, issues

    return preset, issues


# Passive mains (full_range_passive) carry NO inter-driver crossover, so there is no preview to compile: their 1-way
# preset is built from the saved topology.
_PASSIVE_MAIN_ROLE = "full_range"


def build_passive_mains_preset(
    topology: OutputTopology,
) -> tuple[ActiveSpeakerPreset | None, list[dict[str, str]]]:
    """Build the 1-way (passive full-range mains, optional local sub) preset from the saved topology. A declared sub
    that cannot be resolved returns ``(None, issues)``, never a mains-only graph that leaves it un-band-limited. No
    YAML, no CamillaDSP load, no playback.
    """
    issues: list[dict[str, str]] = []

    mains = main_speaker_groups(topology)
    by_kind = {group.kind: group for group in mains}
    if set(by_kind) == {"mono"} and len(mains) == 1:
        layout = "mono"
        ordered = [by_kind["mono"]]
    elif set(by_kind) == {"left", "right"} and len(mains) == 2:
        layout = "stereo"
        ordered = [by_kind["left"], by_kind["right"]]
    else:
        issues.append(_issue(
            "blocker",
            "passive_mains_layout_unsupported",
            "passive mains must be one mono speaker or a left/right pair",
        ))
        return None, issues

    outputs: list[OutputChannel] = []
    for group in ordered:
        channel = next(
            (c for c in group.channels if c.role == _PASSIVE_MAIN_ROLE), None
        )
        if channel is None or channel.physical_output_index is None:
            issues.append(_issue(
                "blocker",
                "passive_main_output_unassigned",
                f"{group.label} full-range driver is not assigned to a DAC output",
            ))
            continue
        outputs.append(_output_channel(group.kind, channel, channel.physical_output_index))

    # A declared sub that does not resolve always brings an issue, so the mains never build without it.
    local_subwoofer, sub_issues = _local_subwoofer_from_topology(
        topology, main_output_count=len(outputs)
    )
    issues.extend(sub_issues)

    if issues:
        return None, issues

    try:
        preset = ActiveSpeakerPreset(
            # The with-sub id is banked on candidates already measured, and a rename would read as a preset mismatch
            # at apply time.
            preset_id=(
                f"passive-sub-{_safe_stem(topology.topology_id)}"
                if local_subwoofer is not None
                else f"passive-{_safe_stem(topology.topology_id)}"
            ),
            name=(
                f"{topology.name} passive full-range"
                + (" + local sub" if local_subwoofer is not None else "")
            ),
            way_count=1,
            channel_map=ActiveChannelMap(
                layout=layout,
                outputs=tuple(sorted(outputs, key=lambda item: item.index)),
            ),
            drivers={
                _PASSIVE_MAIN_ROLE: DriverSpec(
                    role=_PASSIVE_MAIN_ROLE,
                    manufacturer="Operator research",
                    model=_PASSIVE_MAIN_ROLE,
                ),
            },
            crossover_regions=(),
            local_subwoofer=local_subwoofer,
            safety=SafetyEnvelope(),
            notes="Derived from a passive-mains topology; no inter-driver crossover.",
        )
        preset.validate()
    except ActiveSpeakerConfigError as exc:
        issues.append(_issue(
            "blocker",
            "passive_mains_preset_invalid",
            f"could not build a passive-mains preset: {exc}",
        ))
        return None, issues

    return preset, issues
