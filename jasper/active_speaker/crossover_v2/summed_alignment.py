# SPDX-FileCopyrightText: 2026 Jasper Curry
# SPDX-License-Identifier: Apache-2.0

"""Bind a same-pose summed capture to the static chain that played it."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from functools import partial
import logging
import math
from pathlib import Path
from typing import Any, Callable, Mapping, cast

import numpy as np

from jasper.active_speaker.graph_transfer import GraphTransferError, complex_channel_transfer, filter_transfer, mixer_mapping
from jasper.active_speaker.camilla_names import driver_baseline_gain_name, driver_delay_name
from jasper.active_speaker.graph_safety import view_from_camilla_dict
from jasper.audio_measurement.household_mic import resolve_setup_calibration
from jasper.audio_measurement.program import ExcitationProgram
from jasper.audio_measurement.program_analysis import analyze_program_capture
from jasper.audio_measurement.program_analysis.model import SummedAlignmentReference
from jasper.audio_measurement.wired_capture import decode_wav_to_mono
from jasper.platform.log_event import log_event
from jasper.platform.speaker_layout import measurement_target_id

from .contracts import REFERENCE_MARK_DESIGN_AXIS, on_design_axis
from .measurement_context import capture_basis
from .priors import configured_crossover_transfers
from .record_index import Measurement, measurement_documents, played_graph_fingerprint, record_path, reopen_measurement_capture
from .round_evidence import measured_response_from_analysis


def timing_prior(record: Mapping[str, Any], analysis: Any) -> str | None:
    """The timing take's id when it can be MEASURE's prior (ADR-0319): played on
    the timing graph at the mark, with a graph fingerprint and a summed response
    whose stimulus id and reduced curve are whole. ``None`` otherwise, so a later
    take can still set it."""
    if record.get("graph_scope") != "timing":
        _unreadable("timing_take_scope")
        return None
    if (not on_design_axis(record.get("position_deg"), record.get("vertical_deg")) or not played_graph_fingerprint(record)
            or measured_response_from_analysis(analysis, reference_mark=REFERENCE_MARK_DESIGN_AXIS) is None):
        return None
    return str(record["take_id"])


def reference_from_graph(
    freqs_hz: np.ndarray, magnitude_db: np.ndarray, graph: Mapping[str, Any], *,
    output_channels: Mapping[str, int], configured_response_by_role: Mapping[str, Any],
    configured_polarity_by_role: Mapping[str, int], band_hz: tuple[float, float],
    unmodelled_channels: Mapping[str, int] | None = None,
) -> SummedAlignmentReference | None:
    try:
        filters = deepcopy(graph["filters"])
        view = view_from_camilla_dict(graph)
        for step in graph.get("pipeline", ()):
            if step["type"] != "Mixer":
                continue
            mixer = graph["mixers"][step["name"]]
            _, mapping = mixer_mapping(mixer, mixer["channels"]["in"], step["name"])
            if any(gain.real < 0 for dest, sources in mapping
                   if dest in output_channels.values() for _, gain in sources):
                return _unreadable("mixer_polarity")
        transfers = {}
        for role, channel in output_channels.items():
            names = tuple(name for step in view.pipeline_steps if channel in step.channels for name in step.names)
            gain_name, delay_name = driver_baseline_gain_name(role), driver_delay_name(role)
            if any(name not in names or filters.get(name, {}).get("type") != kind
                   for name, kind in ((gain_name, "Gain"), (delay_name, "Delay"))):
                return _unreadable("missing_alignment_filter")
            filters[gain_name]["parameters"]["inverted"] = configured_polarity_by_role[role] < 0
            transfer = filter_transfer(tuple(name for name in names if name != delay_name), filters, freqs_hz)
            configured = configured_response_by_role[role](freqs_hz) * configured_polarity_by_role[role]
            correction = np.divide(transfer, configured, out=np.zeros_like(transfer), where=abs(configured) > 1e-12)
            transfers[role] = cast(Callable[[np.ndarray], np.ndarray], partial(np.interp, xp=freqs_hz, fp=correction))
        audible = complex_channel_transfer(
            graph, freqs_hz, input_weights=dict.fromkeys(range(graph["devices"]["capture"]["channels"]), 1.0),
            output_channels=unmodelled_channels, allow_limiter_passthrough=True, dynamic_bass_at_rest=True,
        ) if unmodelled_channels else {}
        return SummedAlignmentReference(freqs_hz, magnitude_db, transfers, band_hz, unmodelled_targets=tuple(
            sorted(target for target, response in audible.items() if np.any(response))))
    except (KeyError, TypeError, ValueError, GraphTransferError):
        return _unreadable("unsupported_graph")


def played_reference(freqs_hz: np.ndarray, magnitude_db: np.ndarray, graph: Mapping[str, Any], preset: Any,
                     band_hz: tuple[float, float]) -> SummedAlignmentReference | None:
    """A summed capture bound to the whole chain that played it beyond ``preset``'s crossover: the static chain of
    :func:`reference_from_graph` with the played delay and polarity folded back in (ADR-0469)."""
    configured, polarity = configured_crossover_transfers(preset)
    reference = reference_from_graph(
        freqs_hz, magnitude_db, graph, output_channels=preset.channel_map.primary_index_by_role,
        configured_response_by_role=configured, configured_polarity_by_role=polarity, band_hz=band_hz)
    if reference is None:
        return None
    played: dict[str, Callable[[np.ndarray], np.ndarray]] = {}
    try:
        filters = graph["filters"]
        for role, chain in reference.response_by_role.items():
            flipped = bool(filters[driver_baseline_gain_name(role)]["parameters"].get("inverted")) != (polarity[role] < 0)
            extra = filter_transfer((driver_delay_name(role),), filters, freqs_hz) * (-1.0 if flipped else 1.0)
            played[role] = cast(Callable[[np.ndarray], np.ndarray],
                                partial(np.interp, xp=freqs_hz, fp=chain(freqs_hz) * extra))
    except (KeyError, TypeError, ValueError, GraphTransferError):
        return _unreadable("unsupported_graph")
    return replace(reference, response_by_role=played)


def _unreadable(reason: str) -> SummedAlignmentReference | None:
    log_event(logging.getLogger(__name__), "active_speaker.summed_reference_unreadable",
              code="summed_reference_unreadable", reason=reason)
    return None


def session_reference(bundle_dir: Path, take_id: str, preset: Any) -> SummedAlignmentReference | None:
    documents = list(measurement_documents(bundle_dir))
    anchor = next(((row, doc) for row, doc in documents if doc.get("take_id") == take_id), None)
    if (anchor is None or not on_design_axis(anchor[0].position_deg, anchor[0].vertical_deg)
            or anchor[0].graph_scope != "timing"):
        return None
    anchor_row, anchor_doc = anchor
    selected: dict[str, Measurement] = {}
    for row, doc in documents:
        if (not on_design_axis(row.position_deg, row.vertical_deg) or row.graph_scope != "timing"
                or (row.run_id, row.phase) != (anchor_row.run_id, anchor_row.phase)
                or capture_basis(doc) != capture_basis(anchor_doc)):
            continue
        selected[doc["take_id"]] = row
    references = tuple(reference for row in selected.values()
                       if (reference := _capture_reference(bundle_dir, row, preset)) is not None)
    return replace(references[0], repeat_responses=references[1:]) if references else None


def _capture_reference(bundle_dir: Path, row: Measurement, preset: Any) -> SummedAlignmentReference | None:
    record, wav = reopen_measurement_capture(bundle_dir, record_path(row))
    graph = (record.get("provenance") or {}).get("graph", {}).get("config")
    if graph is None or wav is None:
        return _unreadable("missing_capture_graph")
    calibration = resolve_setup_calibration(record.get("capture_setup"), device=record.get("capture_device"))
    program = ExcitationProgram.from_dict(record["program"])
    samples, rate = decode_wav_to_mono(wav)
    summed = analyze_program_capture(
        program, samples, rate, calibration=calibration.curve if calibration else None,
    ).summed_response
    if summed is None:
        return None
    configured, polarity = configured_crossover_transfers(preset)
    reference = reference_from_graph(
        summed.freqs_hz, summed.magnitude_db, graph,
        output_channels=preset.channel_map.primary_index_by_role,
        unmodelled_channels={measurement_target_id(output.driver_role, output.output_variant): output.index
                             for output in preset.channel_map.variant_outputs},
        configured_response_by_role=configured, configured_polarity_by_role=polarity,
        band_hz=(summed.validity_floor_hz or 0.0, math.inf),
    )
    return replace(reference, graph_fingerprint=played_graph_fingerprint(record)) if reference else None
