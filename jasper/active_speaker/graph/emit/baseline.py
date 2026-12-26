# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from typing import Any, Collection, Mapping, Sequence

from jasper.active_speaker.declaration.crossover_section import CrossoverSection
from jasper.active_speaker.declaration.preset import ActiveSpeakerPreset
from jasper.active_speaker.graph.emit.devices import ActiveEmitDevices, _finite_float, _playing_devices_block
from jasper.active_speaker.graph.emit.document import _graph_document, _read_graph, _reserialize_keeping_header
from jasper.active_speaker.graph.emit.dynamic_bass import _dynamic_bass_graph
from jasper.active_speaker.graph.emit.filters import (
    ProgramHeadroomExhausted, _emit_baseline_filter_definitions, _validated_blend_correction,
    _validated_driver_corrections, _validated_linearization,
)
from jasper.active_speaker.graph.emit.gates import (
    _assert_pipeline_references_closed, _assert_tweeter_crossover_honours_declared_floor,
    _assert_tweeter_outputs_protected,
)
from jasper.active_speaker.graph.emit.ledger import MAX_PROGRAM_HEADROOM_DB
from jasper.active_speaker.graph.emit.pipeline import _emit_baseline_pipeline, _emit_split_mixer
from jasper.active_speaker.graph.emit.protection import _add_baseline_protection
from jasper.active_speaker.graph.emit.rear import (
    _mute_unfitted_rear_outputs, _rear_calibration_graph, _validated_rear_calibration,
)
from jasper.active_speaker.graph.emit.topology import _output_count
from jasper.active_speaker.graph.headroom import charge_db
from jasper.active_speaker.graph.names import blend_correction_name, room_peq_name
from jasper.active_speaker.graph.output_contract import ACTIVE_BASELINE_SOURCE
from jasper.camilla.config_contract import DEFAULT_SAMPLE_RATE
from jasper.platform.biquad import FilterSpec, PeqFilter


def emit_active_speaker_baseline_config(
    preset: ActiveSpeakerPreset,
    *,
    playback_device: str,
    devices: ActiveEmitDevices = ActiveEmitDevices(),
    corrections: dict[str, dict[str, float | bool]] | None = None,
    room_peqs: Sequence[PeqFilter] = (),
    preference_filters: Sequence[FilterSpec] = (),
    output_trim_db: float = 0.0,
    bass_extension: Mapping[str, Any] | None = None,
    protection_sections_by_role: Mapping[str, Sequence[CrossoverSection]] | None = None,
    linearization: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    blend_correction: Sequence[Mapping[str, Any]] | None = None,
    rear_calibration: Mapping[str, Any] | None = None,
    excited_target_ids: Collection[str] = (),
) -> str:
    """Build the active-speaker baseline graph. It plays: only an unfitted rear output is muted (ADR-0316). Callers
    own the acceptance evidence and the CamillaDSP apply.

    Every program-domain layer is emitted on channels [0, 1] strictly BEFORE the split mixer, upstream of every
    crossover, limiter and tweeter high-pass:

    * ``room_peqs`` (Layer B): charged with every other stage (``graph.headroom.charge_db``).
    * ``preference_filters`` (Layer C): emitted VERBATIM, because the live editing draft needs its idle slots.
      Preference boosts ride at unity.
    * ``output_trim_db``: the household's manual headroom + loudness-match attenuation, added to the same headroom
      gain and never netted.
    * ``blend_correction``: flat rather than per-role, because it describes the SUM.

    ``rear_calibration`` is the speaker's one rear document; it drives every side's cabinet (ADR-0481). Present, it
    compiles to the cardioid stage right after the split mixer, upstream of every role chain, and the rear outputs
    play; absent, they stay terminally muted. ``linearization`` is the per-driver stage in the REDUCED shape ``{role:
    [{biquad_type, freq, q, gain}, ...]}``.
    """

    preset.validate()
    _assert_tweeter_crossover_honours_declared_floor(preset)
    linearization = linearization or {}
    devices_yaml = _playing_devices_block(
        devices, playback_device=playback_device, output_count=_output_count(preset),
    )
    output_trim_db = _finite_float(output_trim_db, "output_trim_db")

    safe_corrections = _validated_driver_corrections(preset, corrections)
    safe_linearization = _validated_linearization(preset, linearization)
    safe_blend_correction = _validated_blend_correction(blend_correction)
    safe_rear_calibration = _validated_rear_calibration(rear_calibration, sample_rate=DEFAULT_SAMPLE_RATE)

    emitted_preference_filters = tuple(preference_filters)
    room_peqs = tuple(room_peqs)

    def _emit(headroom_db: float) -> tuple[str, Any]:
        filter_yaml = _emit_baseline_filter_definitions(
            preset,
            headroom_db=headroom_db,
            corrections=safe_corrections,
            room_peqs=room_peqs,
            preference_filters=emitted_preference_filters,
            linearization=safe_linearization,
            blend_correction=safe_blend_correction,
        )
        pipeline_yaml = _emit_baseline_pipeline(
            preset,
            room_peq_names=[room_peq_name(i) for i in range(1, len(room_peqs) + 1)],
            preference_filter_names=[spec.name for spec in emitted_preference_filters],
            linearization=safe_linearization,
            blend_correction_names=[
                blend_correction_name(i)
                for i in range(1, len(safe_blend_correction) + 1)
            ],
        )
        filter_yaml, pipeline_yaml = _add_baseline_protection(
            preset, filter_yaml, pipeline_yaml, protection_sections_by_role,
        )
        yaml = _graph_document(
            f"""# Auto-generated active-speaker baseline config.
# Source: {ACTIVE_BASELINE_SOURCE}
# preset_id={preset.preset_id}
# This is a candidate speaker baseline: crossover filters are active, outputs
# are not startup-muted, per-driver correction gain is non-positive, and the
# software volume ceiling remains non-positive.""",
            devices=devices_yaml, filters=filter_yaml, mixers=_emit_split_mixer(preset), pipeline=pipeline_yaml,
        )
        if bass_extension or safe_rear_calibration:
            graph = _read_graph(yaml)
            if bass_extension:
                graph = _dynamic_bass_graph(graph, preset, bass_extension)
            if safe_rear_calibration:
                graph = _rear_calibration_graph(graph, preset, safe_rear_calibration)
            yaml = _reserialize_keeping_header(yaml, graph)
        # The rear output plays only behind its own fitted stage (ADR-0318, issue #5161), or when a measurement take
        # names it as an excited target, which is how the stage's own transfer gets measured.
        if not safe_rear_calibration:
            yaml = _mute_unfitted_rear_outputs(yaml, preset, excited_target_ids=excited_target_ids)
        # On the FINAL graph, so every decoration is inside the gates.
        graph = _read_graph(yaml)
        _assert_tweeter_outputs_protected(graph, preset)
        _assert_pipeline_references_closed(graph, preset)
        return yaml, graph

    # The charge is measured on the graph this call emits, its headroom gain held
    # at 0 dB; only that gain's value differs between the two emits (ADR-0385).
    yaml, graph = _emit(0.0)
    charge = charge_db(graph, output_trim_db=output_trim_db)
    if charge > MAX_PROGRAM_HEADROOM_DB:
        raise ProgramHeadroomExhausted(charge)
    if charge:
        yaml, _ = _emit(charge)
    return yaml
