# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import re
from typing import Any, Collection, Mapping

from jasper.active_speaker.declaration.preset import ActiveSpeakerConfigError, ActiveSpeakerPreset
from jasper.active_speaker.graph.emit.topology import _output_count
from jasper.active_speaker.graph.names import STARTUP_MUTE_GAIN_DB, output_rear_pending_mute_name
from jasper.active_speaker.graph.rear_stage import (
    REAR_CALIBRATION_INVALID, RearCalibrationError, compile_rear_stages, read_rear_calibration,
)
from jasper.camilla.emit import emit_gain_filter
from jasper.output.speaker_layout import CardioidCabinet, cardioid_cabinets, measurement_target_id


def _rear_stage_channels(preset: ActiveSpeakerPreset) -> dict[str, CardioidCabinet]:
    """Each side's cabinet, or ``{}`` when this preset is not a cardioid speaker (ADR-0481)."""
    return cardioid_cabinets(
        (output.side, output.driver_role, output.output_variant, output.index)
        for output in preset.channel_map.outputs
    )


def _validated_rear_calibration(
    document: Mapping[str, Any] | None, *, sample_rate: int
) -> dict[str, Any] | None:
    if not document:
        return None
    try:
        return read_rear_calibration(document, sample_rate=sample_rate)
    except RearCalibrationError as exc:
        raise ActiveSpeakerConfigError(f"rear calibration is invalid: {exc}", code=REAR_CALIBRATION_INVALID) from exc


def _rear_calibration_graph(
    base: dict[str, Any], preset: ActiveSpeakerPreset, document: Mapping[str, Any]
) -> dict[str, Any]:
    """Splice each side's cardioid stage in after the split, before every role chain."""
    cabinets = _rear_stage_channels(preset)
    if not cabinets:
        raise ActiveSpeakerConfigError(
            "rear calibration requires every side to be a cabinet of one front woofer, "
            "one rear woofer and one tweeter"
        )
    try:
        stage = compile_rear_stages(document, cabinets.values(), channel_count=_output_count(preset))
    except RearCalibrationError as exc:
        raise ActiveSpeakerConfigError(f"rear calibration is invalid: {exc}", code=REAR_CALIBRATION_INVALID) from exc
    for section, additions in (("filters", stage["filters"]), ("mixers", stage["mixers"])):
        if set(base[section]) & set(additions):
            raise ActiveSpeakerConfigError("rear calibration conflicts with the static speaker tune")
        base[section].update(additions)
    split = [
        index
        for index, step in enumerate(base["pipeline"])
        if step.get("type") == "Mixer" and str(step.get("name", "")).startswith("split_active_")
    ]
    if len(split) != 1:
        raise ActiveSpeakerConfigError("rear calibration needs exactly one active split mixer to follow")
    base["pipeline"][split[0] + 1 : split[0] + 1] = stage["pipeline"]
    return base


def _mute_unfitted_rear_outputs(
    text: str,
    preset: ActiveSpeakerPreset,
    *,
    excited_target_ids: Collection[str] = (),
) -> str:
    # Remove when the typed branch-transfer section owns rear protection and routing/polarity qualification (issue
    # #5161). A tune with no rear document has no rear stage (ADR-0483).
    #
    # ``excited_target_ids`` names the physical targets a measurement take drives on their own program channel: muting
    # one would record silence. Measurement graphs only.
    rear = [output.index for output in preset.channel_map.outputs
            if output.output_variant == "rear"
            and measurement_target_id(output.driver_role, output.output_variant)
            not in excited_target_ids]
    if not rear:
        return text
    head, pipeline = text.split("\npipeline:\n", 1)
    parts = re.split(r"\n(?=[A-Za-z_][A-Za-z_0-9]*:)", pipeline, maxsplit=1)
    first_line = parts[0].splitlines()[0]
    indent = " " * (len(first_line) - len(first_line.lstrip(" ")))
    tail: list[str] = []
    for index in rear:
        name = output_rear_pending_mute_name(index)
        head = head.replace("\nfilters:\n", "\nfilters:\n" + "\n".join(
            emit_gain_filter(name, STARTUP_MUTE_GAIN_DB, mute=True)
        ) + "\n", 1)
        tail.extend((f"{indent}- type: Filter", f"{indent}  channels: [{index}]", f"{indent}  names: [{name}]"))
    parts[0] = parts[0].rstrip() + "\n" + "\n".join(tail) + "\n"
    return head + "\npipeline:\n" + "\n".join(parts)
