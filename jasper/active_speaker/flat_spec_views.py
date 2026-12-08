# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The directivity re-reading of one already-graded flat-spec evaluation.

Derived from a report
:func:`~jasper.active_speaker.flat_spec.evaluate_flat_spec` already
produced. Nothing here grades anything — no pass/fail, no tolerance, no
re-deciding band membership, the reference frame or the trusted floor
(that stays ``FlatSpecReport.overall_within_target``, #1868).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np

from jasper.active_speaker.flat_spec import BandResult, FlatSpecReport
from jasper.audio_measurement.series_stats import power_mean_across_db, power_mean_db


@dataclass(frozen=True)
class PositionCurve:
    """One cloud position's own analysed magnitude curve, ready to re-read.

    ``role`` is the cloud's own vocabulary (``onax``/``offax``/``xovr``),
    read off the record, never re-derived. ``smoothing_fraction`` is
    LOAD-BEARING for interpretation: the cloud smooths per-position curves
    finer than the pooled spec curve (1/6 vs 1/3 octave), so a per-position
    residual reads HIGHER for that reason
    alone. ``degrees=None`` means NOT RECORDED, never zero.
    """

    position_id: str
    role: str
    freqs_hz: np.ndarray
    magnitude_db: np.ndarray
    smoothing_fraction: int
    degrees: float | None = None
    take_id: str = ""


def _exclusion_mask(
    freqs_hz: np.ndarray, intervals: tuple[tuple[float, float], ...],
) -> np.ndarray | None:
    """The report's own published exclusion intervals, applied to another
    axis — a containment test against the published result, not a second
    run of the screen (which cannot even be evaluated for one position).
    Endpoints inclusive on both sides. ``None`` when nothing is excluded.
    """
    if not intervals:
        return None
    mask = np.zeros(len(freqs_hz), dtype=bool)
    for f_lo, f_hi in intervals:
        mask |= (freqs_hz >= f_lo) & (freqs_hz <= f_hi)
    if not bool(mask.any()):
        return None
    return mask


@dataclass(frozen=True)
class DirectivityBand:
    """One band's departure from on-axis: ``d_i = level_offset_db + shape_i``.

    The level difference is not sound-power DI. A shared trim changes neither
    it nor the residual shape. Negative offsets mean quieter than on-axis;
    ``None`` means the band held no bin.
    """

    f_lo_hz: float
    f_hi_hz: float
    graded_lo_hz: float
    n_bins: int
    level_offset_db: float | None
    shape_max_db: float | None
    shape_max_hz: float | None
    shape_rms_db: float | None
    evaluable: bool
    not_evaluated_reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "f_lo_hz": self.f_lo_hz,
            "f_hi_hz": self.f_hi_hz,
            "graded_lo_hz": self.graded_lo_hz,
            "n_bins": self.n_bins,
            "level_offset_db": self.level_offset_db,
            "shape_max_db": self.shape_max_db,
            "shape_max_hz": self.shape_max_hz,
            "shape_rms_db": self.shape_rms_db,
            "evaluable": self.evaluable,
            "not_evaluated_reason": self.not_evaluated_reason,
        }


@dataclass(frozen=True)
class DirectivityRow:
    """One position, normalised to the on-axis reference. ``degrees=None``
    means not recorded, never zero — the row is still a complete
    measurement. ``in_reference`` rows are kept (their departure from
    their own mean is real cloud-spread information) but must not be read
    as an off-axis measurement. ``normalized_db`` is per-bin
    ``position - reference`` on the shared grid — the curve a prescriber
    consumes; every other reduction derives from it.
    """

    position_id: str
    role: str
    degrees: float | None
    take_id: str
    in_reference: bool
    level_offset_db: float | None
    normalized_db: tuple[float, ...]
    bands: tuple[DirectivityBand, ...]
    evaluable: bool
    not_evaluated_reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "position_id": self.position_id,
            "role": self.role,
            "degrees": self.degrees,
            "take_id": self.take_id,
            "in_reference": self.in_reference,
            "level_offset_db": self.level_offset_db,
            "normalized_db": list(self.normalized_db),
            "ladder": "speaker_spec", "bands": [band.to_dict() for band in self.bands],
            "evaluable": self.evaluable,
            "not_evaluated_reason": self.not_evaluated_reason,
        }


@dataclass(frozen=True)
class DirectivityTable:
    """Every position's departure from on-axis, as one consumable table.
    ``freqs_hz`` is the shared grid; this module does not resample —
    positions off it are not-evaluated rows. ``reference_position_ids``
    make the reference reproducible, not merely named.
    ``angles_recorded=False`` means the table is role-labelled only; a
    consumer must not assume ``None`` angles are zero. JSON-serialisable
    through :meth:`to_dict`.
    """

    freqs_hz: tuple[float, ...]
    reference_role: str
    reference_position_ids: tuple[str, ...]
    reference_db: tuple[float, ...]
    reference_band_hz: tuple[float, float]
    rows: tuple[DirectivityRow, ...]
    angles_recorded: bool
    evaluable: bool
    not_evaluated_reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "freqs_hz": list(self.freqs_hz),
            "reference_role": self.reference_role,
            "reference_position_ids": list(self.reference_position_ids),
            "reference_db": list(self.reference_db),
            "reference_band_hz": list(self.reference_band_hz),
            "rows": [row.to_dict() for row in self.rows],
            "angles_recorded": self.angles_recorded,
            "evaluable": self.evaluable,
            "not_evaluated_reason": self.not_evaluated_reason,
        }


def _unevaluated_row(position: PositionCurve, reason: str) -> DirectivityRow:
    """A row that carries its reason instead of a number, kept rather than
    dropped so row count always matches input count."""
    return DirectivityRow(
        position_id=position.position_id,
        role=position.role,
        degrees=position.degrees,
        take_id=position.take_id,
        in_reference=False,
        level_offset_db=None,
        normalized_db=(),
        bands=(),
        evaluable=False,
        not_evaluated_reason=reason,
    )


def _directivity_band(
    band: BandResult,
    freqs_hz: np.ndarray,
    position_db: np.ndarray,
    reference_db: np.ndarray,
    included: np.ndarray,
) -> DirectivityBand:
    """One band of one row's split. See :class:`DirectivityBand` for the math."""
    graded_lo = band.graded_lo_hz if band.graded_lo_hz is not None else band.f_lo_hz
    inside = included & (freqs_hz >= graded_lo) & (freqs_hz < band.f_hi_hz)
    n_bins = int(inside.sum())
    if n_bins == 0:
        return DirectivityBand(
            f_lo_hz=band.f_lo_hz,
            f_hi_hz=band.f_hi_hz,
            graded_lo_hz=graded_lo,
            n_bins=0,
            level_offset_db=None,
            shape_max_db=None,
            shape_max_hz=None,
            shape_rms_db=None,
            evaluable=False,
            not_evaluated_reason=(
                "no bin of this grid survives the graded edge and the exclusion mask"
            ),
        )
    level_offset_db = power_mean_db(position_db[inside]) - power_mean_db(
        reference_db[inside],
    )
    shape = (position_db[inside] - reference_db[inside]) - level_offset_db
    worst = int(np.argmax(np.abs(shape)))
    return DirectivityBand(
        f_lo_hz=band.f_lo_hz,
        f_hi_hz=band.f_hi_hz,
        graded_lo_hz=graded_lo,
        n_bins=n_bins,
        level_offset_db=level_offset_db,
        shape_max_db=float(shape[worst]),
        shape_max_hz=float(freqs_hz[inside][worst]),
        shape_rms_db=float(np.sqrt(np.mean(shape ** 2))),
        evaluable=True,
        not_evaluated_reason="",
    )


def directivity_table(
    report: FlatSpecReport,
    positions: tuple[PositionCurve, ...],
    *,
    reference_role: str,
) -> DirectivityTable:
    """Departure from the per-bin power mean of the ``reference_role``
    positions, split per graded band into a level difference and residual
    shape. A shared trim changes neither. All positions
    must share one frequency axis; a mismatched one is a not-evaluated
    row, never resampled. No ``reference_role`` position leaves the table
    ``evaluable=False`` with every position still listed (UNSAMPLED, never
    an implied flat reference).
    Consumed by ``jasper-round-views directivity``.
    """
    reference = [p for p in positions if p.role == reference_role]
    if not reference:
        reason = f"no position carries the reference role {reference_role!r}"
        return DirectivityTable(
            freqs_hz=(),
            reference_role=reference_role,
            reference_position_ids=(),
            reference_db=(),
            reference_band_hz=report.reference_band_hz,
            rows=tuple(_unevaluated_row(p, reason) for p in positions),
            angles_recorded=False,
            evaluable=False,
            not_evaluated_reason=reason,
        )
    grid = np.asarray(reference[0].freqs_hz, dtype=float)

    def _on_grid(position: PositionCurve) -> bool:
        freqs = np.asarray(position.freqs_hz, dtype=float)
        magnitude = np.asarray(position.magnitude_db, dtype=float)
        return (
            freqs.shape == grid.shape
            and magnitude.shape == grid.shape
            and bool(np.allclose(freqs, grid, rtol=1e-9, atol=0.0))
        )

    usable_reference = [p for p in reference if _on_grid(p)]
    if not usable_reference:
        # Failing against the FIRST reference's own axis is only possible
        # by disagreeing with itself: mismatched magnitude/frequency lengths.
        reason = "a reference position's magnitude and frequency arrays differ in length"
        return DirectivityTable(
            freqs_hz=tuple(float(f) for f in grid),
            reference_role=reference_role,
            reference_position_ids=(),
            reference_db=(),
            reference_band_hz=report.reference_band_hz,
            rows=tuple(_unevaluated_row(p, reason) for p in positions),
            angles_recorded=False,
            evaluable=False,
            not_evaluated_reason=reason,
        )
    reference_db = power_mean_across_db(
        np.vstack([np.asarray(p.magnitude_db, dtype=float) for p in usable_reference]),
    )
    excluded = _exclusion_mask(grid, report.excluded_intervals)
    included = np.ones(len(grid), dtype=bool) if excluded is None else ~excluded
    reference_ids = tuple(p.position_id for p in usable_reference)
    # Membership by IDENTITY, never `in`: `==` on dataclasses holding numpy
    # arrays returns an array, not a bool.
    reference_identities = {id(p) for p in usable_reference}
    ref_lo, ref_hi = report.reference_band_hz

    rows: list[DirectivityRow] = []
    for position in positions:
        if not _on_grid(position):
            rows.append(
                _unevaluated_row(
                    position, "frequency grid differs from the reference positions'",
                ),
            )
            continue
        position_db = np.asarray(position.magnitude_db, dtype=float)
        in_band = included & (grid >= ref_lo) & (grid < ref_hi)
        level_offset_db: float | None = None
        if bool(in_band.any()):
            level_offset_db = power_mean_db(
                position_db[in_band],
            ) - power_mean_db(reference_db[in_band])
        rows.append(
            DirectivityRow(
                position_id=position.position_id,
                role=position.role,
                degrees=position.degrees,
                take_id=position.take_id,
                in_reference=id(position) in reference_identities,
                level_offset_db=level_offset_db,
                normalized_db=tuple(float(v) for v in (position_db - reference_db)),
                bands=tuple(
                    _directivity_band(band, grid, position_db, reference_db, included)
                    for band in report.bands
                ),
                evaluable=True,
                not_evaluated_reason="",
            ),
        )
    evaluated = [row for row in rows if row.evaluable]
    return DirectivityTable(
        freqs_hz=tuple(float(f) for f in grid),
        reference_role=reference_role,
        reference_position_ids=reference_ids,
        reference_db=tuple(float(v) for v in reference_db),
        reference_band_hz=report.reference_band_hz,
        rows=tuple(rows),
        angles_recorded=bool(evaluated) and all(row.degrees is not None for row in evaluated),
        evaluable=True,
        not_evaluated_reason="",
    )
