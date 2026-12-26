# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Exact complete-tune captures in one clock, window and level reference."""

from __future__ import annotations

from dataclasses import dataclass, replace
from functools import cached_property
from pathlib import Path
from typing import Any, Mapping

import numpy as np

from jasper.active_speaker.crossover.corner_admissibility import recornered_preset
from jasper.active_speaker.crossover.topology_prescription import candidate_topology
from jasper.active_speaker.diagnosis.gate_sweep import N_FFT, REFERENCE_RUNG_MS
from jasper.active_speaker.diagnosis.prediction_document import CAPTURE_PREDICTION_KIND
from jasper.active_speaker.graph.running_graph import parse_running_graph
from jasper.active_speaker.graph.transfer_change import GraphPredictionError, relative_branch_response
from jasper.active_speaker.takes.captures import PoseCapture, capture_fingerprint, capture_row, select_capture_roles
from jasper.active_speaker.tune.candidate import MeasuredCrossoverCandidate, compile_candidate_config
from jasper.audio_measurement.evidence_identity import json_fingerprint
from jasper.audio_measurement.response.alignment import fractional_shift
from jasper.audio_measurement.response.gating import (
    PHASE_GATE_LEAD_MS, f_trusted_floor_hz, f_valid_floor_hz, gated_segment,
)
from jasper.audio_measurement.response.series_stats import curve_difference, deviation_summary, magnitude_db
from jasper.output.speaker_layout import measurement_target_id

#: The branches a forecast composes, in the order it sums them.
BRANCHES = ("woofer", "tweeter")

PREDICTION_KIND = "jts_forward_model_prediction"
PREDICTION_SCHEMA_VERSION = 1


class ForwardModelError(ValueError):
    """The banked take cannot support a predicted sum."""

    def __init__(self, message: str, *, reason: str = "forward_model_unsupported",
                 detail: Mapping[str, Any] | None = None) -> None:
        super().__init__(message)
        self.refusal_reason = reason
        self.detail: dict[str, Any] = dict(detail or {})


@dataclass(frozen=True)
class DiagnosticBasis:
    captures: Mapping[str, PoseCapture]
    freqs_hz: np.ndarray
    transfers: Mapping[str, np.ndarray]
    band_hz: tuple[float, float]
    window: Mapping[str, Any]

    @property
    def document(self) -> Mapping[str, Any]:
        return self.captures["summed"].record_document

    @cached_property
    def source(self) -> dict[str, Any]:
        capture = self.captures["summed"]
        return {**capture_row(capture), "record_path": str(capture.record_path),
                "capture_fingerprint": capture_fingerprint(capture)}


def read_diagnostic(round_dir: Path, capture_id: str, window_ms: float,
                    *, omitted: list[dict[str, str]] | None = None) -> DiagnosticBasis:
    if not np.isfinite(window_ms) or window_ms <= 0:
        raise ForwardModelError("window_ms must be positive and finite", detail={"field": "window_ms", "capture_id": capture_id})
    captures = select_capture_roles(round_dir, capture_id=capture_id, roles=(*BRANCHES, "summed"), omitted=omitted)
    summed = captures["summed"]
    rate = summed.sample_rate
    pre = max(float(c.preprocessing["pre_guard_samples"]) for c in captures.values())
    shifts = {
        role: pre - float(c.preprocessing["pre_guard_samples"])
        - float(c.preprocessing["clock_shift_samples"])
        for role, c in captures.items()
    }
    if not all(np.isfinite(value) for value in shifts.values()):
        raise ForwardModelError("the diagnostic clock reference is incomplete", detail={"field": "clock_shift_samples", "capture_id": capture_id})
    margin = int(np.ceil(max(abs(value) for value in shifts.values()))) + 1
    length = max(c.ir.size for c in captures.values())
    aligned = {}
    for role, capture in captures.items():
        if not np.all(np.isfinite(capture.ir)) or not np.any(capture.ir):
            raise ForwardModelError("no finite nonzero impulse", detail={"role": role, "capture_id": capture_id})
        aligned[role] = fractional_shift(
            np.pad(capture.ir, (margin, length - capture.ir.size + margin)), shifts[role],
        )
    # The basis branches choose the window; the measured sum never fits its own reference.
    anchor = min(int(np.argmax(abs(aligned[role]))) for role in BRANCHES)
    span = round(window_ms * rate / 1000)
    lead = round(PHASE_GATE_LEAD_MS * rate / 1000)
    end = anchor + span + 1
    if span < 1 or span + lead + 1 > N_FFT or any(
        end > margin + c.ir.size + shifts[role] for role, c in captures.items()
    ):
        raise ForwardModelError("the common window exceeds the retained impulse or FFT span", detail={"field": "window_ms", "capture_id": capture_id, "window_ms": window_ms})
    if any(int(np.argmax(abs(aligned[role]))) >= end for role in BRANCHES):
        raise ForwardModelError("the common window does not contain both direct arrivals", detail={"field": "window_ms", "capture_id": capture_id, "window_ms": window_ms})
    freqs = np.fft.rfftfreq(N_FFT, 1 / rate)
    band = (
        max(f_trusted_floor_hz(window_ms / 1000), *(c.radiated_band_hz[0] for c in captures.values())),
        min(rate / 2, *(c.radiated_band_hz[1] for c in captures.values())),
    )
    mask = (freqs >= band[0]) & (freqs <= band[1])
    if not np.any(mask):
        raise ForwardModelError("the common window and swept bands have no trusted overlap", detail={"capture_id": capture_id, "band_hz": list(band)})
    transfers = {
        role: np.fft.rfft(gated_segment(
            ir, rate, gate_ms=window_ms, peak_idx=anchor,
        )[0], n=N_FFT)[mask]
        for role, ir in aligned.items()
    }
    return DiagnosticBasis(captures, freqs[mask], transfers, band, {
        "window_ms": window_ms, "anchor_sample": anchor - margin,
        "lead_ms": PHASE_GATE_LEAD_MS,
        "validity_floor_hz": f_valid_floor_hz(window_ms / 1000),
        "trusted_floor_hz": f_trusted_floor_hz(window_ms / 1000),
        "timing_reference": "shared schedule after clock correction; one branch-derived window",
        "normalization": "exact emitted stimulus; no branch or sum level fitting; uncalibrated IR",
    })


def predict_transfer(basis: DiagnosticBasis, changes: Mapping[str, np.ndarray]) -> np.ndarray:
    return np.sum([basis.transfers[role] * changes.get(role, 1) for role in BRANCHES], axis=0)


def compare_transfer(basis: DiagnosticBasis, transfer: np.ndarray) -> dict[str, Any]:
    """The predicted-minus-measured sum over the basis, as facts and no verdict; its level offset is taken off."""
    actual = basis.transfers["summed"]
    difference = curve_difference(basis.freqs_hz, magnitude_db(transfer), basis.freqs_hz, magnitude_db(actual),
                                  band_hz=basis.band_hz)
    assert difference is not None  # the basis grid lies in its own band
    delta, offset = difference.delta_db, difference.level_offset_db
    summary = deviation_summary(basis.freqs_hz, delta)
    raw = delta + offset
    # Deep cancellations and weak bins cannot support a confident phase error.
    reference = np.sum([abs(basis.transfers[role]) for role in BRANCHES], axis=0)
    reliable = (np.minimum(abs(transfer), abs(actual)) > np.max(reference) * 1e-3)
    reliable &= np.minimum(abs(transfer), abs(actual)) > reference * .01
    phase = np.degrees(np.angle(transfer * actual.conjugate()))
    return {
        "schema_version": PREDICTION_SCHEMA_VERSION,
        "compared_band_hz": [float(basis.freqs_hz[0]), float(basis.freqs_hz[-1])],
        "compared_points": summary["bins"],
        "level_offset_db": offset,
        "freqs_hz": basis.freqs_hz.tolist(),
        "predicted_db": difference.curve_db.tolist(),
        "measured_db": difference.against_db.tolist(),
        "delta_db": delta.tolist(),
        "max_abs_db": summary["max_abs_db"],
        "rms_db": summary["rms_db"],
        "take_path": str(basis.captures["summed"].record_path),
        "raw_rms_db": float(np.sqrt(np.mean(raw**2))),
        "raw_max_abs_db": float(np.max(abs(raw))),
        "level_comparability": {
            "verified": True, "reasons": [],
            "raw_metrics": "observed level differences; configuration-only attribution requires comparable capture gain and volume",
        },
        "phase": {
            "status": "available" if np.any(reliable) else "unavailable",
            "rms_deg": float(np.sqrt(np.mean(phase[reliable]**2))) if np.any(reliable) else None,
            "max_abs_deg": float(np.max(abs(phase[reliable]))) if np.any(reliable) else None,
            "included_points": int(np.sum(reliable)), "excluded_points": int(np.sum(~reliable)),
            "limits": "exclude below -60 dB of peak branch sum or -40 dB relative cancellation; SNR is not established",
        },
    }


def _require_recorded_graph(basis: DiagnosticBasis) -> None:
    graph = (basis.document.get("provenance") or {}).get("graph") or {}
    config = graph.get("config")
    if not isinstance(config, Mapping) or json_fingerprint(config) != graph.get("fingerprint"):
        raise ForwardModelError(
            "the take has no intact played graph snapshot; retain a new diagnostic take",
            reason="forward_model_graph_mismatch",
            detail={"capture_id": basis.source["capture_id"], "graph_fingerprint": graph.get("fingerprint")},
        )


def capture_prediction(
    round_dir: Path, *, capture_id: str,
    candidate: MeasuredCrossoverCandidate, basis_candidate: MeasuredCrossoverCandidate,
) -> dict[str, Any]:
    """``candidate``'s predicted sum on one take that ``basis_candidate`` played."""
    omitted: list[dict[str, str]] = []
    basis = read_diagnostic(round_dir, capture_id, REFERENCE_RUNG_MS, omitted=omitted)
    reconstruction = compare_transfer(basis, predict_transfer(basis, {}))
    if basis_candidate.fingerprint != basis.source["candidate_id"]:
        raise ForwardModelError("source candidate does not match the exact recorded candidate", reason="forward_model_candidate_mismatch", detail={
            "capture_id": capture_id, "expected_candidate_id": basis.source["candidate_id"], "actual_candidate_id": basis_candidate.fingerprint,
        })
    # A topology section moves the base's corner and order; nothing else in the preset may differ.
    corner = candidate_topology(candidate)
    speaker, basis_speaker = (c.source_preset if corner is None else recornered_preset(
        c.source_preset, fc_hz=corner["fc_hz"], order=corner["order"]) for c in (candidate, basis_candidate))
    if speaker != basis_speaker or candidate.room_correction or basis_candidate.room_correction:
        raise ForwardModelError("this forecast requires the same speaker base and no room correction")
    channel_map = candidate.source_preset.channel_map
    channels = channel_map.primary_index_by_role
    if len(channel_map.primary_outputs) != 2 or set(channels) != set(BRANCHES):
        raise ForwardModelError("candidate prediction needs an unambiguous output binding for each recorded branch",
                                detail={"field": "branch_output_binding", "branches": list(BRANCHES)})
    # A cardioid's rear plays no branch of a front take, so it has no transfer to scale.
    unmodelled = sorted(measurement_target_id(output.driver_role, output.output_variant)
                        for output in channel_map.variant_outputs)
    _require_recorded_graph(basis)
    source_graph, target_graph = (parse_running_graph(compile_candidate_config(c, playback_device="prediction"))
                                  for c in (basis_candidate, candidate))
    try:
        changes = relative_branch_response(source_graph, target_graph, basis.freqs_hz,
                                           role_output_channels=channels, valid_band_hz=basis.band_hz)
    except GraphPredictionError as exc:
        raise ForwardModelError(str(exc), detail={"capture_id": basis.source["capture_id"], "field": "relative_graph"}) from exc
    valid = np.logical_and.reduce(list(changes.usable_by_role.values()))
    if not np.any(valid):
        raise ForwardModelError("source graph has no usable branch overlap for replacement prediction")
    basis = replace(basis, freqs_hz=basis.freqs_hz[valid], transfers={role: tf[valid] for role, tf in basis.transfers.items()})
    transfer = predict_transfer(basis, {role: tf[valid] for role, tf in changes.responses_by_role.items()})
    prediction = {
        "schema_version": PREDICTION_SCHEMA_VERSION, "kind": PREDICTION_KIND,
        "freqs_hz": basis.freqs_hz.tolist(), "predicted_db": magnitude_db(transfer).tolist(),
        "sum_band_hz": [float(edge) for edge in basis.band_hz],
    }
    return {
        "schema_version": 1, "kind": CAPTURE_PREDICTION_KIND,
        "summary": {
            "basis": basis.source, "omitted": omitted,
            "candidate_id": candidate.fingerprint,
            "window": dict(basis.window),
            "branches": list(BRANCHES),
            "unmodelled_outputs": unmodelled,
            "reconstruction": {key: reconstruction[key] for key in (
                "compared_band_hz", "compared_points", "level_offset_db", "rms_db",
                "max_abs_db", "raw_rms_db", "raw_max_abs_db", "phase",
                "level_comparability",
            )},
            "limits": "Reconstruction checks this take only. Forecast assumes linear operation and unchanged setup; inspect window sensitivity. Magnitude errors can be dominated by low-SNR cancellation bins. This result does not authorize or block playback.",
            "prediction_fingerprint": json_fingerprint({
                "basis": basis.source["capture_fingerprint"], "candidate_id": candidate.fingerprint,
                "window": basis.window, "prediction": prediction,
            }),
        },
        "prediction": {**prediction, "take_path": str(basis.captures["summed"].record_path)},
        "reconstruction": reconstruction,
        "relative_graph": changes.to_dict(),
        "limitations": [
            "Reconstruction tests this take; a changed-candidate forecast needs its own recording.",
            "Predictions assume linear operation and unchanged speaker, placement and capture chain.",
            "A finite window can change filter transients; inspect window sensitivity before narrow correction.",
            "Fixed base protection and device settings are held.",
            "No score or mismatch here vetoes a safe experiment.",
            *([f"Outputs this take recorded no branch for ({', '.join(unmodelled)}) are not modelled; "
               "a change to them is not in this forecast."] if unmodelled else []),
        ],
    }
