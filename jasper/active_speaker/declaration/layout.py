# SPDX-FileCopyrightText: 2026 Jasper Curry
# SPDX-License-Identifier: Apache-2.0

"""Speaker setup choices translated into the output topology contract."""

from typing import Any, Mapping

from jasper.active_speaker.declaration.preset import SIDES_BY_LAYOUT, SUPPORTED_LAYOUTS
from jasper.camilla.emit import FLAT_PROGRAM_WIDTH
from jasper.output.classify import detected_hardware_adoption_precondition, load_state
from jasper.output.speaker_layout import (
    MAIN_DRIVER_ROLES_BY_MODE, OUTPUT_VARIANT_SCHEMA_VERSION, PASSIVE_MAIN_MODE, physical_target_id,
)
from jasper.output.topology import OutputTopology, OutputTopologyError
from jasper.output.topology_observation import declared_hardware_mismatch

NO_OUTPUT_DEVICE = (
    "JTS found no output device that it can use. Connect one DAC only. If you fitted an audio HAT, choose it on the "
    "Output page (/sound/output/), then come back here."
)


def output_device_remedy(topology: OutputTopology, *, reconnect: bool = False) -> str:
    """What to do when the layout names no DAC, or another DAC than the attached one; else nothing. A save keeps the
    DAC of the layout, so a reset takes the attached one (ADR-0508). ``reconnect`` offers the old one too."""
    attached, saved = load_state(), topology.hardware.physical_output_count
    other = declared_hardware_mismatch(topology, attached)
    if other is None or not detected_hardware_adoption_precondition(attached)["allowed"]:
        return "" if saved else NO_OUTPUT_DEVICE
    reset = 'press "Reset speaker setup" in "Reset setup"'
    return ((f"This speaker was set up on {other['saved_label']}. " if saved else "") + f"{other['current_label']} is connected now. "
            + (f"Connect the old one again, or {reset} to set up the new one." if saved and reconnect
               else f"To choose a layout for it, {reset}."))


def layout_choices(topology: OutputTopology) -> dict[str, Any]:
    mains = [group for group in topology.speaker_groups if group.kind != "subwoofer"]
    mode = mains[0].mode if mains else PASSIVE_MAIN_MODE
    rear = any(channel.output_variant == "rear" for group in mains for channel in group.channels)
    return {"layout": "stereo" if len(mains) > 1 else "mono",
            "crossover": "passive" if mode == PASSIVE_MAIN_MODE else "active",
            "channels": 3 if rear or mode == "active_3_way" else 2,
            "cardioid": rear}


def build_speaker_layout(topology: OutputTopology, choices: Mapping[str, Any]) -> OutputTopology:
    layout, crossover = choices.get("layout"), choices.get("crossover")
    channels, cardioid = choices.get("channels", 2), choices.get("cardioid", False)
    if layout not in SUPPORTED_LAYOUTS or crossover not in {"passive", "active"}:
        raise OutputTopologyError("Choose mono or stereo and passive or active crossover.")
    if type(channels) is not int or channels not in {2, 3} or type(cardioid) is not bool:
        raise OutputTopologyError("Choose two or three amplifier channels per speaker.")
    rear = crossover == "active" and channels == 3 and cardioid
    mode = (PASSIVE_MAIN_MODE if crossover == "passive" else
            "active_3_way" if channels == 3 and not rear else "active_2_way")
    roles = MAIN_DRIVER_ROLES_BY_MODE[mode]
    sides = SIDES_BY_LAYOUT[layout]
    subs = [group.to_dict() for group in topology.speaker_groups if group.kind == "subwoofer"]
    required = len(sides) * (len(roles) + int(rear)) + sum(len(group["channels"]) for group in subs)
    available = topology.hardware.physical_output_count
    if required > available:
        raise OutputTopologyError(output_device_remedy(topology) or f"This layout needs {required} outputs; this device has {available}.")
    previous = {channel.target_id(group.id): channel.to_dict()
                for group in topology.speaker_groups for channel in group.channels}
    groups, used, pending = [], {channel["physical_output_index"] for group in subs for channel in group["channels"]}, []
    for side in sides:
        group_id = side if layout == "stereo" else "main"
        group: dict[str, Any] = {"id": group_id, "kind": side, "mode": mode,
                                 "label": f"{side.title()} speaker" if layout == "stereo" else "Speaker",
                                 "channels": []}
        for role, variant in [(role, "primary") for role in roles] + ([("woofer", "rear")] if rear else []):
            target_id = physical_target_id(group_id, role, variant)
            channel = dict(previous.get(target_id) or {"role": role, "output_variant": variant,
                           "startup_muted": True, "protection_required": role == "tweeter"})
            index = channel.get("physical_output_index")
            # An active graph drives outputs 0 to N-1 and the flat one is two wide, so no layout can use a number above.
            if index is None or index in used or index >= max(required, FLAT_PROGRAM_WIDTH):
                pending.append(channel)
            else:
                used.add(index)
            group["channels"].append(channel)
        groups.append(group)
    free = iter(index for index in range(available) if index not in used)
    for channel in pending:
        channel["physical_output_index"] = next(free)
    raw = topology.to_dict()
    if rear:
        raw["artifact_schema_version"] = OUTPUT_VARIANT_SCHEMA_VERSION
    routing: dict[str, Any] = {"main_left_group_id": "left", "main_right_group_id": "right"} if layout == "stereo" else {"mono_group_id": "main"}
    routing["subwoofer_group_ids"] = list(topology.routing.subwoofer_group_ids)
    raw.update(speaker_groups=groups + subs, routing=routing)
    return OutputTopology.from_mapping(raw)
