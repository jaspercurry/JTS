# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Room statistics over one selected set of banked seat measurements."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np

from jasper.active_speaker.room.analysis import room_analysis_bounds
from jasper.active_speaker.room.limits import spatial_support
from jasper.active_speaker.room.prescription import read_room_median
from jasper.active_speaker.room.selection import SeatTake
from jasper.active_speaker.takes.manifest import view_sets
from jasper.active_speaker.tune.candidate import ROOM_MEDIAN_FIELD
from jasper.active_speaker.tune.incumbent import applied_profile_source
from jasper.audio_measurement.evidence_identity import json_fingerprint
from jasper.audio_measurement.evidence_reasons import REASON_COVERAGE_SHORT, EvidenceUnavailable
from jasper.audio_measurement.geometry.rig import boundary_prior, load_declared_geometry
from jasper.audio_measurement.response.band_ladders import ROOM_BAND_SPLITS_HZ
from jasper.audio_measurement.response.room_boundary import (
    CEILING_SOURCE_APPLIED, CEILING_SOURCE_FALLBACK, ROOM_BOUNDARY_MAX_HZ, ROOM_BOUNDARY_MIN_HZ, ROOM_FLOOR_HZ,
    ROOM_MEDIAN_WINDOW, room_ceiling_hz,
)
from jasper.audio_measurement.response.seat_figures import spread_rms_db
from jasper.platform.json_fields import finite_float


def band_edges(ceiling_hz: float, floor_hz: float = ROOM_FLOOR_HZ) -> tuple[tuple[float, float], ...]:
    edges = (floor_hz, *(split for split in ROOM_BAND_SPLITS_HZ if floor_hz < split < ceiling_hz), ceiling_hz)
    return tuple(zip(edges, edges[1:]))


def band_masks(
    freqs_hz: Any, ceiling_hz: float,
) -> tuple[tuple[float, float, np.ndarray], ...]:
    """Each band's bins on ``freqs_hz``: half-open below a split and closed at
    the ceiling, so a bin sitting on a split is counted once."""
    freqs = np.asarray(freqs_hz, dtype=float)
    edges = band_edges(ceiling_hz, float(freqs[0]))
    return tuple(
        (lo, hi, (freqs >= lo) & ((freqs <= hi) if index == len(edges) - 1 else (freqs < hi)))
        for index, (lo, hi) in enumerate(edges)
    )


@dataclass(frozen=True)
class Ceiling:
    """Where the room layer stops, and where that number came from."""

    ceiling_hz: float
    source: str
    trusted_floor_hz: float | None
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ceiling_hz": self.ceiling_hz,
            "ceiling_source": self.source,
            "trusted_floor_hz": self.trusted_floor_hz,
            "clamp_hz": [ROOM_BOUNDARY_MIN_HZ, ROOM_BOUNDARY_MAX_HZ],
            "reason": self.reason,
        }


def room_ceiling(profile: Mapping[str, Any] | None) -> Ceiling:
    """Where the room layer stops: the applied tune's trusted floor, clamped,
    else the default, disclosed (ADR-0256 rule 1, ADR-0424)."""
    snapshot = (profile or {}).get("recomposition_snapshot") or {}
    floor = finite_float((snapshot.get("exclusion_evidence") or {}).get("trusted_floor_hz"))
    if floor is None:
        return Ceiling(ceiling_hz=room_ceiling_hz(None), source=CEILING_SOURCE_FALLBACK, trusted_floor_hz=None,
                       reason="the applied tune carries no trusted floor")
    return Ceiling(ceiling_hz=room_ceiling_hz(floor), source=CEILING_SOURCE_APPLIED, trusted_floor_hz=floor, reason="")


def _stacked(
    takes: Sequence[SeatTake], lo_hz: float, hi_hz: float,
) -> tuple[np.ndarray, np.ndarray]:
    """Interpolate only within the band every selected take measured."""
    lo_hz = max(lo_hz, *(take.band_hz[0] for take in takes))
    hi_hz = min(hi_hz, *(take.band_hz[1] for take in takes))
    grid = takes[0].freqs_hz
    keep = (grid >= lo_hz) & (grid <= hi_hz)
    freqs = grid[keep]
    if lo_hz >= hi_hz:
        raise EvidenceUnavailable(REASON_COVERAGE_SHORT, {
            "band_hz": [lo_hz, hi_hz], "take_bands_hz": {take.take_id: list(take.band_hz) for take in takes}})
    freqs = np.unique(np.concatenate(([lo_hz], freqs, [hi_hz])))
    rows = np.vstack([
        np.interp(freqs, take.freqs_hz, take.magnitude_db) for take in takes
    ])
    return freqs, rows


def _coverage_hz(takes: Sequence[SeatTake], ceiling: Ceiling) -> list[float]:
    return [max(ROOM_FLOOR_HZ, *(take.band_hz[0] for take in takes)),
            min(ceiling.ceiling_hz, *(take.band_hz[1] for take in takes))]


def room_median(takes: Sequence[SeatTake], ceiling: Ceiling) -> dict[str, Any]:
    """The contract a room candidate reads: median, spread, deviations."""
    coverage_hz = _coverage_hz(takes, ceiling)
    freqs, rows = _stacked(takes, coverage_hz[0], ceiling.ceiling_hz)
    median = np.median(rows, axis=0)
    support = spatial_support(len(takes))
    return {
        "freqs_hz": freqs.tolist(),
        "median_db": median.tolist(),
        "spread_db": np.std(rows, axis=0).tolist() if support["sufficient"] else None,
        "spatial_support": support,
        "n_positions": len(takes),
        "positions": [
            {
                "id": take.take_id,
                "pose_key": take.pose_key,
                "deviation_db": (row - median).tolist(),
            }
            for take, row in zip(takes, rows)
        ],
        "ceiling_hz": ceiling.ceiling_hz,
        "ceiling_source": ceiling.source,
        "window": ROOM_MEDIAN_WINDOW,
        "coverage_hz": coverage_hz,
    }


def incumbent_room(
    profile: Mapping[str, Any] | None, manifest: Mapping[str, Any], *, set_id: str | None = None,
) -> tuple[dict[str, Any] | None, str]:
    profile = profile or {}
    snapshot = profile.get("recomposition_snapshot") or {}
    correction = snapshot.get("room_correction") or {}
    basis = correction.get("basis") or {}
    matches = [row["set_id"] for row in view_sets(manifest) if row.get("base")]
    if len(matches) != 1:
        return None, "room_incumbent_set_ambiguous" if matches else "room_incumbent_set_unavailable"
    return {
        "round_id": basis.get("round_id"), ROOM_MEDIAN_FIELD: basis.get(ROOM_MEDIAN_FIELD),
        "set_id": matches[0],
    }, ""


def room_median_sha256(median: Mapping[str, Any]) -> str:
    """Bind the measured median independently of the document's current incumbent."""
    return json_fingerprint(median, field_name="room median")


def room_document(
    takes: Sequence[SeatTake], *, set_id: str, evidence: Mapping[str, Any],
    applied_profile_path: Path | None, geometry_path: Path | None,
    manifest: Mapping[str, Any],
) -> dict[str, Any]:
    profile, _ = applied_profile_source(applied_profile_path)
    ceiling = room_ceiling(profile)
    median = {**room_median(takes, ceiling), "set_id": set_id, "evidence": dict(evidence)}
    value = read_room_median(median)
    limits = room_analysis_bounds(value)
    geometry = load_declared_geometry(geometry_path) if geometry_path is not None else None
    walls, boundary_reason = geometry.boundary_walls() if geometry else ({}, "geometry_undeclared")
    boundary = {"advisory": True, **boundary_prior(value.freqs_hz, walls=walls)} if walls else None
    if boundary is not None and geometry is not None and geometry.cabinet_back_wall_m is not None:
        boundary["geometry"] = geometry.to_dict()
        boundary["front_reference"] = "front_panel_centre" if "front" in walls else None
    incumbent, incumbent_reason = incumbent_room(profile, manifest, set_id=set_id)
    return {
        "ceiling": {"hz": ceiling.ceiling_hz, "provenance": ceiling.to_dict()},
        "median": median,
        "spread_rms_db": spread_rms_db(
            median["spread_db"], median["freqs_hz"],
            band_hz=[median["coverage_hz"][0], ceiling.ceiling_hz]),
        ROOM_MEDIAN_FIELD: room_median_sha256(median),
        "admit_boost": limits.pop("admit_boost"),
        "limits": limits,
        "incumbent": incumbent,
        "incumbent_reason": incumbent_reason,
        "boundary": boundary,
        "boundary_reason": boundary_reason,
    }
