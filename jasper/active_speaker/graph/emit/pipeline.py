# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from typing import Any, Collection, Mapping, Sequence

from jasper.active_speaker.declaration.crossover_section import CrossoverSection
from jasper.active_speaker.declaration.preset import (
    ActiveSpeakerConfigError, ActiveSpeakerPreset, required_driver_roles,
)
from jasper.active_speaker.graph.emit.filters import _crossover_filter_name, _driver_linearization_chain_names
from jasper.active_speaker.graph.emit.topology import (
    _bass_management_active, _channels_for_role, _ordered_regions, _output_count, role_polarity,
)
from jasper.active_speaker.graph.names import (
    bass_management_hp_name, driver_baseline_gain_name, driver_baseline_limiter_name, driver_delay_name,
    driver_limiter_name, output_commission_mute_name, program_protection_name, sub_baseline_gain_name,
    sub_baseline_limiter_name, sub_lowpass_name,
)
from jasper.camilla.emit import emit_mixer, mono_sum_sources
from jasper.fanin.coupling import RING_A_CHANNELS
from jasper.output.speaker_layout import measurement_target_id


def _mixer_sources(side: str, layout: str) -> list[tuple[int, float, bool]]:
    if layout == "stereo":
        if side == "left":
            return [(0, 0.0, False)]
        if side == "right":
            return [(1, 0.0, False)]
        raise ActiveSpeakerConfigError(f"unsupported stereo side {side!r}")
    if layout == "mono":
        # L+R summed to each driver, clip-safe.
        return mono_sum_sources()
    raise ActiveSpeakerConfigError(f"unsupported layout {layout!r}")


def _emit_split_mixer(preset: ActiveSpeakerPreset) -> str:
    # Raises when a role is inverted in one region but not in another. The emitters carry polarity through
    # ``corrections``, so the mixer never inverts: the two would cancel out.
    role_polarity(preset)
    outputs = sorted(preset.channel_map.outputs, key=lambda item: item.index)
    output_count = _output_count(preset)
    mapping: list[tuple[int, list[tuple[int, float, bool]]]] = [
        (output.index, _mixer_sources(output.side, preset.channel_map.layout))
        for output in outputs
    ]
    labels = [output.label for output in outputs]
    sub = preset.local_subwoofer
    if sub is not None:
        # The local subwoofer taps the SAME full-range program as the mains, mono-summed with the clip-safe -6.02 dB
        # recipe; its per-output chain band-limits and clip-limits it.
        mapping.append((sub.physical_output_index, mono_sum_sources()))
        labels.append(sub.label)
    return emit_mixer(
        f"split_active_{preset.way_count}way",
        channels_in=2,
        channels_out=output_count,
        mapping=mapping,
        description=(
            f"{preset.channel_map.layout} source -> "
            f"{output_count} protected active outputs"
        ),
        labels=labels,
    )


def _driver_baseline_filter_chain(
    preset: ActiveSpeakerPreset,
    role: str,
    linearization: dict[str, list[dict[str, Any]]] | None = None,
) -> list[str]:
    names: list[str] = []
    # Bass-management high-pass FIRST; the sub low-pass at the same corner is the complementary lower half.
    if _bass_management_active(preset, role):
        names.append(bass_management_hp_name(role))
    for region in _ordered_regions(preset):
        if region.lower_driver == role:
            names.append(_crossover_filter_name(role, region, highpass=False))
        if region.upper_driver == role:
            names.append(_crossover_filter_name(role, region, highpass=True))
    names.extend(
        _driver_linearization_chain_names(linearization or {}, role)
    )
    names.append(driver_delay_name(role))
    names.append(driver_baseline_gain_name(role))
    names.append(driver_baseline_limiter_name(role))
    return names


def _sub_baseline_filter_chain(
) -> list[str]:
    return [
        sub_lowpass_name(),
        sub_baseline_gain_name(),
        sub_baseline_limiter_name(),
    ]


def _emit_baseline_pipeline(
    preset: ActiveSpeakerPreset,
    *,
    room_peq_names: Sequence[str] = (),
    preference_filter_names: Sequence[str] = (),
    linearization: dict[str, list[dict[str, Any]]] | None = None,
    blend_correction_names: Sequence[str] = (),
) -> str:
    lines: list[str] = []
    # Room PEQs (Layer B) run on the stereo program bus before active_baseline_headroom, where the charge nets them
    # with every later stage (ADR-0385).
    if room_peq_names:
        names = ", ".join(room_peq_names)
        lines.extend([
            "  - type: Filter",
            "    channels: [0, 1]",
            f"    names: [{names}]",
        ])
    # The crossover blend correction is pre-split only, for three reasons:
    #
    # 1. It describes the SUM: ONE filter for one summed fact, not one copy per role.
    # 2. Common-mode by construction. The same B(f) on every role gives Σ_r sign_r·B·C_r·D_r = B · Σ_r sign_r·C_r·D_r:
    #    the sum scales and the inter-driver complex ratio is untouched.
    # 3. Upstream of protection. In the durable baseline the tweeter's crossover high-pass IS its protection, and a
    #    pre-split filter cannot push energy past it.
    #
    # The verifier refuses room and blend filters behind active_baseline_headroom.
    if blend_correction_names:
        names = ", ".join(blend_correction_names)
        lines.extend([
            "  - type: Filter",
            "    channels: [0, 1]",
            f"    names: [{names}]",
        ])
    lines.extend([
        "  - type: Filter",
        "    channels: [0, 1]",
        "    names: [active_baseline_headroom]",
    ])
    # Preference EQ (Layer C) rides the stereo bus strictly BEFORE the split mixer, upstream of every per-driver
    # crossover, limiter and tweeter high-pass: a preference boost can neither move a crossover corner nor bypass a
    # driver limiter.
    if preference_filter_names:
        names = ", ".join(preference_filter_names)
        lines.extend([
            "  - type: Filter",
            "    channels: [0, 1]",
            f"    names: [{names}]",
        ])
    lines.extend([
        "  - type: Mixer",
        f"    name: split_active_{preset.way_count}way",
    ])
    for role in required_driver_roles(preset.way_count):
        channels = _channels_for_role(preset, role)
        chain = ", ".join(
            _driver_baseline_filter_chain(
                preset, role, linearization,
            )
        )
        lines.extend([
            "  - type: Filter",
            f"    channels: [{', '.join(str(ch) for ch in channels)}]",
            f"    names: [{chain}]",
        ])
    lines.extend(_sub_baseline_pipeline_lines(preset))
    return "\n".join(lines)


def _sub_baseline_pipeline_lines(
    preset: ActiveSpeakerPreset,
) -> list[str]:
    sub = preset.local_subwoofer
    if sub is None:
        return []
    chain = ", ".join(_sub_baseline_filter_chain())
    return [
        "  - type: Filter",
        f"    channels: [{sub.physical_output_index}]",
        f"    names: [{chain}]",
    ]


def _emit_program_pipeline(
    preset: ActiveSpeakerPreset,
    *,
    protection_sections_by_role: Mapping[str, Sequence[CrossoverSection]],
    capture_channels: int,
) -> str:
    lines = [
        "  - type: Filter",
        f"    channels: [{', '.join(str(ch) for ch in range(capture_channels))}]",
        "    names: [active_startup_headroom]",
        "  - type: Mixer",
        f"    name: split_active_{preset.way_count}way",
    ]
    for role in required_driver_roles(preset.way_count):
        channels = _channels_for_role(preset, role)
        chain = ", ".join([
            *(
                program_protection_name(role, index)
                for index, _section in enumerate(protection_sections_by_role[role])
            ),
            driver_limiter_name(role),
        ])
        lines.extend([
            "  - type: Filter",
            f"    channels: [{', '.join(str(ch) for ch in channels)}]",
            f"    names: [{chain}]",
        ])
    for index in range(_output_count(preset)):
        lines.extend([
            "  - type: Filter",
            f"    channels: [{index}]",
            f"    names: [{output_commission_mute_name(index)}]",
        ])
    return "\n".join(lines)


def program_channel_count(role_channels: Mapping[str, int]) -> int:
    """A program graph's capture width: every channel the program routes, and never fewer than Ring A carries. Capture
    is always Ring A, whose ioplug accepts only its own width, so a take routing one channel still captures the
    whole ring.
    """
    return max(RING_A_CHANNELS, 1 + max(role_channels.values()))


def _emit_role_routed_mixer(
    preset: ActiveSpeakerPreset,
    role_channels: dict[str, int],
    outputs: Collection[int] | None = None,
) -> str:
    """The program graph's split mixer, routed by PHYSICAL TARGET and not by side: a primary output's key is its role,
    a variant output's is ``role:variant`` (``woofer:rear``, ADR-0316).

    An output the map does not name is parked for this take: its dest carries no source, which is silence. So is every
    output not in ``outputs`` when it is given (ADR-0484). A rear is never reached by its role's entry: an unfitted
    rear ends in a terminal mute, and signal routed into it would record silence as if it were a measurement.

    The mixer keeps the ``split_active_{way_count}way`` name, because :func:`_emit_program_pipeline` and
    ``environment``'s active-config classifier both read it.
    """
    preset_outputs = sorted(preset.channel_map.outputs, key=lambda item: item.index)
    output_count = _output_count(preset)
    channels_in = program_channel_count(role_channels)
    mapping: list[tuple[int, list[tuple[int, float, bool]]]] = []
    for output in preset_outputs:
        channel = role_channels.get(
            measurement_target_id(output.driver_role, output.output_variant)
        ) if outputs is None or output.index in outputs else None
        mapping.append((output.index, [] if channel is None else [(channel, 0.0, False)]))
    labels = [output.label for output in preset_outputs]
    return emit_mixer(
        f"split_active_{preset.way_count}way",
        channels_in=channels_in,
        channels_out=output_count,
        mapping=mapping,
        description=(
            f"program channels -> {output_count} role-routed active outputs"
        ),
        labels=labels,
    )
