# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Translate saved measurement or analysis JSON into the frequency view."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import replace
from typing import Any, NamedTuple

from jasper.active_speaker.diagnosis.prediction_document import (
    CAPTURE_PREDICTION_KIND, frequency_run_from_capture_prediction,
)
from jasper.active_speaker.plan.vocabulary import POSITION_EVIDENCE_KIND
from jasper.active_speaker.takes.captures import doc_pose_key
from jasper.active_speaker.takes.index import played_graph_fingerprint, whole_degrees
from jasper.active_speaker.takes.pose_label import position_label, seat_label
from jasper.audio_measurement.charts.frequency_view import FrequencyRun, FrequencySeries, frequency_series
from jasper.audio_measurement.charts.reference_level import band_limited_curve, share_run_reference
from jasper.output.speaker_layout import measurement_target_name
from jasper.platform.json_fields import finite_float

_WHOLE_SPEAKER = "Whole speaker"


class _CurveFacts(NamedTuple):
    """What a curve's label can say, in its order; an unknown fact is empty."""

    played: str
    place: str
    candidate: str
    level: str
    phase: str
    window: str


def _facts(record: Mapping[str, Any], curve: Mapping[str, Any], role: str, fallback: str) -> _CurveFacts:
    played = _WHOLE_SPEAKER if role == "summed" else measurement_target_name(role).capitalize()
    place = (seat_label(record["seat_offset_m"]) if record.get("seat_offset_m") else
             position_label(record) if whole_degrees(record.get("position_deg")) is not None else "")
    level = finite_float(record.get("level_db"))
    return _CurveFacts(
        played or fallback, place,
        f"candidate {str(record['candidate_id'])[:8]}" if record.get("candidate_id") else "",
        "" if level is None else f"{round(level, 1):g} dB",
        str(record.get("phase") or "").replace("_", " ").title(),
        str(curve.get("window") or "").title())


def _labels(facts: Sequence[_CurveFacts]) -> list[str]:
    """A different name for each curve of a run: the driver it plays, each next fact that tells more curves apart,
    and a take number for the curves that are still equal."""
    def groups(columns: tuple[int, ...]) -> int:
        return len({tuple(row[i] for i in columns) for row in facts})

    told = () if all(row.played == _WHOLE_SPEAKER for row in facts) else (0,)
    for column in range(1, len(_CurveFacts._fields)):
        if groups((*told, column)) > groups(told):
            told = (*told, column)
    names = [" · ".join(row[i] for i in told if row[i]) or row.played for row in facts]
    counts, seen = Counter(names), Counter[str]()
    for index, name in enumerate(names):
        if counts[name] > 1:
            seen[name] += 1
            names[index] = f"{name} · take {seen[name]}"
    return names


def _stored_reference_db(curve: Mapping[str, Any]) -> float | None:
    return finite_float(curve.get("reference_db"))


def _curve_nodes(value: Any, path: str = "") -> Iterable[tuple[str, Mapping[str, Any]]]:
    """Yield curve-shaped mappings from a JSON measurement or analysis."""

    if isinstance(value, Mapping):
        if "freqs_hz" in value and "magnitude_db" in value:
            yield path or "curve", value
            return
        for key, child in value.items():
            if isinstance(child, (Mapping, list, tuple)):
                child_path = f"{path}.{key}" if path else str(key)
                yield from _curve_nodes(child, child_path)
    elif isinstance(value, (list, tuple)):
        for index, child in enumerate(value):
            if isinstance(child, Mapping):
                yield from _curve_nodes(child, f"{path}[{index}]")


def frequency_run_from_documents(
    *,
    run_id: str,
    documents: Sequence[Mapping[str, Any]],
    started_at: Any = None,
    state: str | None = None,
) -> FrequencyRun:
    """Adapt saved measurement or analysis JSON without knowing its producer."""

    if len(documents) == 1 and documents[0].get("kind") == CAPTURE_PREDICTION_KIND:
        return frequency_run_from_capture_prediction(
            run_id=run_id,
            document=documents[0],
            started_at=started_at,
            state=state,
        )

    series: list[FrequencySeries] = []
    facts: list[_CurveFacts] = []
    seen_ids: set[str] = set()
    angles: set[int] = set()
    phases: set[str] = set()
    graphs: set[str] = set()
    takes: set[str] = set()
    poses: set[str] = set()

    for document_index, document in enumerate(documents):
        take_id = str(document.get("take_id") or document.get("id") or "")
        source_id = take_id or f"document_{document_index + 1}"
        if take_id:
            takes.add(take_id)
        # A take names its pose (#2902); any other document names none.
        pose_id = doc_pose_key(document) if document.get("kind") == POSITION_EVIDENCE_KIND else None
        if pose_id is not None and (document.get("position_deg") is not None or document.get("seat_offset_m") is not None):
            poses.add(pose_id)
        degrees = whole_degrees(document.get("position_deg"))
        if degrees is not None:
            angles.add(degrees)
        phase = str(document.get("phase") or "")
        graph = played_graph_fingerprint(document)
        if phase:
            phases.add(phase)
        if graph:
            graphs.add(graph)

        for curve_index, (path, curve) in enumerate(_curve_nodes(document)):
            role = str(curve.get("role") or document.get("role") or "")
            # See ADR-0400.
            window = curve.get("window")
            base_id = f"{source_id}:{role or path or curve_index}" + (f":{window}" if window else "")
            series_id = base_id
            suffix = 2
            while series_id in seen_ids:
                series_id = f"{base_id}:{suffix}"
                suffix += 1
            declared_kind = str(curve.get("kind") or document.get("kind") or "")
            kind = (
                declared_kind if declared_kind in {"measurement", "analysis"}
                else "analysis" if path.split(".", 1)[0] == "analysis"
                else "measurement"
            )
            fallback_label = str(
                curve.get("label") or path.replace(".", " · ").replace("_", " ")
            )
            freqs_hz, magnitude_db = band_limited_curve(curve)
            item = frequency_series(
                series_id=series_id,
                label="",
                kind=kind,
                freqs_hz=freqs_hz,
                magnitude_db=magnitude_db,
                reference_db=_stored_reference_db(curve),
                visible_by_default=False,
                role=role or None,
                position={
                    "id": pose_id,
                    "seat_offset_m": document.get("seat_offset_m"),
                    "axis": document.get("position_axis"),
                    "azimuth_deg": document.get("position_deg"),
                    "vertical_deg": whole_degrees(document.get("vertical_deg")) or 0,
                    "mark_distance_m": document.get("mark_distance_m"),
                },
                take_id=take_id or None,
                phase=phase or None,
                candidate_id=document.get("candidate_id"),
                configuration_kind=document.get("kind"),
                graph_scope=document.get("graph_scope"),
                level_db=document.get("level_db"),
                stimulus_dbfs=document.get("stimulus_dbfs"),
                calibration=document.get("calibration"),
                graph_fingerprint=graph or None,
                window=window,
                validity_floor_hz=curve.get("validity_floor_hz", document.get("validity_floor_hz")),
                gate_window_ms=curve.get("gate_window_ms", document.get("gate_window_ms", (document.get("diagnostic") or {}).get("verify_gate_window_ms") if role == "summed" else None)),
                smoothing_fractional_octave=curve.get("smoothing_fractional_octave"),
                band_hz=curve.get("band_hz"),
            )
            if item is not None:
                series.append(item)
                facts.append(_facts(document, curve, role, fallback_label))
                seen_ids.add(series_id)

    normalized = share_run_reference([replace(item, label=label) for item, label in zip(series, _labels(facts))])
    if normalized:
        normalized = (replace(normalized[0], visible_by_default=True), *normalized[1:])
    return FrequencyRun(
        id=run_id,
        measurement_family="speaker_response",
        started_at=started_at,
        state=state,
        series=normalized,
        metadata={
            "position_count": len(poses), "take_count": len(takes),
            "angles_deg": sorted(angles),
            "phases": sorted(phases),
            "graph_fingerprints": sorted(graphs),
            "source": "banked measurement and analysis records",
        },
    )
