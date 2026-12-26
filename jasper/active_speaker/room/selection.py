# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Select one compatible set of seat records before computing room views."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

import numpy as np

from jasper.active_speaker.plan.phases import PHASE_LATERAL
from jasper.active_speaker.plan.programs import PURPOSE_ROOM, Pose
from jasper.active_speaker.takes.banked_analysis import analyzed_measurements
from jasper.active_speaker.takes.capture_basis import capture_basis, shaped_capture_basis
from jasper.active_speaker.takes.captures import doc_pose_key
from jasper.active_speaker.takes.curves import parse_curve_magnitude, take_curve
from jasper.active_speaker.takes.index import Measurement, record_path
from jasper.active_speaker.takes.manifest import kept_measurements
from jasper.active_speaker.takes.pose_curve import WINDOW_UNGATED
from jasper.audio_measurement.evidence_identity import json_fingerprint
from jasper.audio_measurement.evidence_reasons import EvidenceUnavailable
from jasper.platform.json_fields import finite_float

REFUSE_ROOM_SELECTION = "room_capture_selection_required"
REFUSE_ROOM_CAPTURE = "room_capture_not_found"
SEAT_UNUSABLE = "seat_curve_or_pose_unusable"


@dataclass(frozen=True)
class SeatTake:
    take_id: str
    pose_key: str
    freqs_hz: np.ndarray
    magnitude_db: np.ndarray
    band_hz: tuple[float, float]
    late_energy: Mapping[str, float] | None = None


@dataclass(frozen=True)
class SeatSelection:
    takes: tuple[SeatTake, ...]
    evidence: Mapping[str, Any]


def _take(row: Measurement, record: Mapping[str, Any]) -> SeatTake | None:
    try:
        offset = Pose(0, 0, kind=row.pose_kind, seat_offset_m=record.get("seat_offset_m"),
                      distance_m=record.get("mark_distance_m")).seat_offset_m
    except (ValueError, TypeError):
        return None
    if offset is None and finite_float(record.get("position_deg")) is None:
        return None
    if record.get("incident") or record.get("measurement_status") == "incomplete":
        return None
    summed = take_curve(record, "summed", WINDOW_UNGATED)
    parsed = parse_curve_magnitude(summed) if summed is not None else None
    if parsed is None:
        return None
    freqs, magnitude, band = parsed
    if not np.all(np.isfinite(magnitude)) or not np.all(np.diff(freqs) > 0) or freqs[0] <= 0:
        return None
    floor = finite_float(summed.get("validity_floor_hz")) if summed else None
    lo, hi = max(band[0], float(freqs[0]), floor or 0.0), min(band[1], float(freqs[-1]))
    if not np.isfinite([lo, hi]).all() or lo >= hi:
        return None
    return SeatTake(
        str(record.get("take_id") or row.path), doc_pose_key(record), freqs, magnitude, (lo, hi),
        late_energy=summed.get("late_energy") if summed else None,
    )

def purpose_take_records(
    bundle_dir: Path, *, purpose: str = PURPOSE_ROOM,
) -> list[tuple[Measurement, Mapping[str, Any]]]:
    """This round's kept lateral take records of ONE purpose, exactly as banked.
    :func:`~jasper.active_speaker.takes.banked_analysis.analyzed_measurements` refuses
    a branch take (two channels, ``candidate_branches`` scope), so its readers come
    here."""
    return list(kept_measurements(bundle_dir, phases=(PHASE_LATERAL,), purposes=(purpose,)))


def analyzed_purpose_takes(
    bundle_dir: Path, *, purpose: str = PURPOSE_ROOM,
    purposes: tuple[str, ...] | None = None,
    take_ids: tuple[str, ...] | None = None,
) -> list[tuple[Measurement, Mapping[str, Any], SeatTake | None]]:
    """The round's kept lateral takes of these purposes; a missing WAV or a
    failed analysis yields a ``None`` take for the caller to disclose."""
    documents = {record_path(row): (row, record) for row, record in kept_measurements(
        bundle_dir, phases=(PHASE_LATERAL,), purposes=purposes if purposes is not None else (purpose,))
                 if take_ids is None or record.get("take_id") in take_ids}
    analyzed: set[str] = set()
    for measurement in analyzed_measurements(bundle_dir, paths=documents):
        row, _ = documents[measurement.record_path]
        analyzed.add(measurement.record_path)
        documents[measurement.record_path] = row, measurement.document()
    return [(row, record, _take(row, record) if path in analyzed else None) for path, (row, record) in documents.items()]


def select_seat_takes(
    bundle_dir: Path, *, capture_id: str | None = None,
    purposes: tuple[str, ...] = (PURPOSE_ROOM,),
    take_ids: tuple[str, ...] | None = None, basis: Mapping[str, Any] | None = None,
) -> SeatSelection:
    """A capture id selects its whole compatible set; no selector may mix sets.

    Unknown identity stays unknown. Within a set, use the newest readable
    take per physical pose and disclose older and unusable records.
    """
    groups: dict[str, list[tuple[Measurement, Mapping[str, Any], SeatTake | None]]] = {}
    bases: dict[str, dict[str, Any]] = {}
    for row, record, take in analyzed_purpose_takes(bundle_dir, purposes=purposes, take_ids=take_ids):
        row_basis = dict(basis) if basis is not None else capture_basis(record)
        key = "manifest" if take_ids is not None else json_fingerprint(row_basis)
        # Each graph's set levels itself, so medians compare by its stimulus's shape (ADR-0423).
        bases[key] = shaped_capture_basis(record, row_basis)
        groups.setdefault(key, []).append((row, record, take))
    matches = [
        key for key, rows in groups.items()
        if capture_id is None or any(record.get("take_id") == capture_id for _, record, _ in rows)
    ]
    if (capture_id is not None and not matches) or len(matches) > 1:
        raise EvidenceUnavailable(
            REFUSE_ROOM_CAPTURE if not matches else REFUSE_ROOM_SELECTION,
            {"capture_id": capture_id, "groups": [
                {"basis": bases[key], "capture_ids": [record.get("take_id") for _, record, _ in rows]}
                for key, rows in groups.items()
            ]},
        )
    if not matches:
        return SeatSelection((), {})
    key, = matches
    rows = sorted(groups[key], key=lambda item: (
        item[0].captured_at or "", finite_float(item[1].get("attempt")) or 0, item[0].path,
    ), reverse=True)
    latest: dict[str, SeatTake] = {}
    # The reader passes over a take with no WAV; disclose it within its selected group.
    omitted = []
    repeats: list[str] = []
    for row, record, take in rows:
        take_id = str(record.get("take_id") or row.path)
        if take is None:
            omitted.append({"take_id": take_id, "record": row.path, "reason": SEAT_UNUSABLE})
        elif take.pose_key in latest:
            repeats.append(take_id)
        else:
            latest[take.pose_key] = take
    takes = tuple(reversed(latest.values()))
    selected_ids = {take.take_id for take in takes}
    return SeatSelection(takes, {
        "basis": bases[key],
        "unknown_fields": [name for name, value in bases[key].items() if value is None],
        "take_ids": [take.take_id for take in takes],
        "pose_keys": sorted(take.pose_key for take in takes),
        "omitted_takes": omitted,
        "superseded_take_ids": repeats,
        "observed_levels_db": [
            {"take_id": record.get("take_id"), "level_db": record.get("level_db"),
             "main_volume_db": (record.get("provenance") or {}).get("main_volume_db")}
            for _, record, _ in rows if record.get("take_id") in selected_ids
        ],
    })
