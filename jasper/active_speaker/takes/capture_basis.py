# SPDX-FileCopyrightText: 2026 Jasper Curry
# SPDX-License-Identifier: Apache-2.0

"""Capture context and comparison disclosures shared by Room and bass views."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from jasper.active_speaker.plan.programs import POSE_KIND_SEAT
from jasper.active_speaker.takes.index import played_graph_fingerprint
from jasper.audio_measurement.stimulus.program import stimulus_shape_id, take_stimulus_id


def capture_basis(record: Mapping[str, Any]) -> dict[str, Any]:
    provenance = record.get("provenance") or {}
    setup = record.get("capture_setup") or {}
    device = record.get("capture_device") or {}
    calibration = record.get("capture_calibration") or {}
    stimulus = provenance.get("stimulus") or {}
    return {
        "candidate_id": record.get("candidate_id") or None,
        "speaker_candidate_id": (provenance.get("graph") or {}).get("speaker_candidate_id"),
        "submitted_graph_fingerprint": record.get("graph_fingerprint") or None,
        "graph_fingerprint": played_graph_fingerprint(record) or None,
        "played_graph_recorded": bool((provenance.get("graph") or {}).get("fingerprint")),
        "graph_scope": record.get("graph_scope") or None,
        "side": record.get("side"),
        "pose_kind": record.get("pose_kind"),
        "calibration_reference": setup.get("calibration"),
        "calibration_applied": calibration.get("applied"),
        "capture_calibration": calibration or None,
        "capture_device": {k: device.get(k) for k in ("card", "usb_id", "model_key", "pcm", "channel_selected")} if device else None,
        "level_db": provenance.get("session_volume_db") if provenance.get("session_volume_db") is not None else record.get("level_db"),
        "stimulus_dbfs": record.get("stimulus_dbfs"),
        "stimulus_id": record["stimulus_id"] if "stimulus_id" in record else (
            take_stimulus_id(record["program"]) if record.get("program") else None),
        "stimulus_peak_dbfs": stimulus.get("peak_dbfs"),
    }


GRAPH_FIELDS = (
    "candidate_id", "submitted_graph_fingerprint", "graph_fingerprint", "graph_scope",
)
CAPTURE_FIELDS = (
    "side", "capture_device", "level_db", "stimulus_dbfs", "stimulus_peak_dbfs", "stimulus_id",
)
#: What two takes must share when each is deconvolved against the stimulus it played:
#: the stimulus's shape at one fader, never the level it played at (ADR-0408).
SHAPE_FIELDS = ("side", "capture_device", "level_db", "stimulus_shape_id")


def shaped_capture_basis(record: Mapping[str, Any], basis: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """``basis``, by default :func:`capture_basis`, with the shape of the stimulus the take played."""
    program = record.get("program")
    return {**(capture_basis(record) if basis is None else basis),
            "stimulus_shape_id": stimulus_shape_id(program) if program else None}


def _capture_calibration_identity(value: Any) -> tuple[bool, str | None, str | None] | None:
    if not isinstance(value, Mapping) or type(value.get("applied")) is not bool:
        return None
    calibration_id = value.get("calibration_id")
    fingerprint = value.get("curve_fingerprint")
    if calibration_id is not None and not isinstance(calibration_id, str):
        return None
    if value["applied"] and not isinstance(fingerprint, str):
        return None
    if not value["applied"] and fingerprint is not None:
        return None
    return value["applied"], calibration_id, fingerprint


def compare_capture_basis(
    now: Mapping[str, Any], was: Mapping[str, Any], *,
    interventions: Sequence[str] = GRAPH_FIELDS,
    required: Sequence[str] = CAPTURE_FIELDS,
    exempt: Sequence[str] = (),
) -> dict[str, Any]:
    changed = [
        field for field in interventions
        if field in now and field in was and now.get(field) != was.get(field)
    ]
    incompatible: list[str] = []
    mismatched: list[str] = []
    unknown: list[str] = []
    for field in required:
        left, right = now.get(field), was.get(field)
        if (field == "mark_distance_m" and left is None and right is None
                and now.get("pose_kind") == was.get("pose_kind") == POSE_KIND_SEAT):
            continue
        if left is None or right is None:
            unknown.append(field)
        elif left != right:
            (mismatched if field in exempt else incompatible).append(field)

    # Legacy medians carry only the calibration reference/applied pair.
    left_calibration = _capture_calibration_identity(now.get("capture_calibration"))
    right_calibration = _capture_calibration_identity(was.get("capture_calibration"))
    if left_calibration is not None and right_calibration is not None:
        if left_calibration != right_calibration:
            incompatible.append("capture_calibration")
    else:
        unknown.append("capture_calibration")
        for field in ("calibration_reference", "calibration_applied"):
            left, right = now.get(field), was.get(field)
            if left is None or right is None:
                unknown.append(field)
            elif left != right:
                incompatible.append(field)

    return {
        "basis_status": (
            "incompatible" if incompatible else "unknown" if unknown else "compatible"
        ),
        "intervention_fields": sorted(set(changed)),
        "incompatible_fields": sorted(set(incompatible)),
        "mismatched_fields": sorted(set(mismatched)),
        "unknown_fields": sorted(set(unknown)),
    }
