# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Each measured position's departure from on-axis, over the speaker spec bands.

Nothing here grades anything: no pass/fail, no tolerance (ADR-0505).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np

from jasper.active_speaker.flat_spec import graded_lo_hz, reference_band_hz, reference_level_db
from jasper.audio_measurement.band_ladders import SPEC_BAND_EDGES_HZ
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
    f_lo_hz: float,
    f_hi_hz: float,
    trusted_floor_hz: float | None,
    freqs_hz: np.ndarray,
    position_db: np.ndarray,
    reference_db: np.ndarray,
) -> DirectivityBand:
    """One band of one row's split. See :class:`DirectivityBand` for the math."""
    graded_lo = graded_lo_hz(f_lo_hz, trusted_floor_hz)
    inside = (freqs_hz >= graded_lo) & (freqs_hz < f_hi_hz)
    n_bins = int(inside.sum())
    if n_bins == 0:
        return DirectivityBand(
            f_lo_hz=f_lo_hz,
            f_hi_hz=f_hi_hz,
            graded_lo_hz=graded_lo,
            n_bins=0,
            level_offset_db=None,
            shape_max_db=None,
            shape_max_hz=None,
            shape_rms_db=None,
            evaluable=False,
            not_evaluated_reason="no bin of this grid lies inside the graded band",
        )
    level_offset_db = power_mean_db(position_db[inside]) - power_mean_db(
        reference_db[inside],
    )
    shape = (position_db[inside] - reference_db[inside]) - level_offset_db
    worst = int(np.argmax(np.abs(shape)))
    return DirectivityBand(
        f_lo_hz=f_lo_hz,
        f_hi_hz=f_hi_hz,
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
    positions: tuple[PositionCurve, ...],
    *,
    reference_role: str,
    trusted_floor_hz: float | None = None,
    trusted_ceiling_hz: float | None = None,
) -> DirectivityTable:
    """Departure from the per-bin power mean of the ``reference_role``
    positions, split per spec band into a level difference and residual
    shape. A shared trim changes neither. All positions
    must share one frequency axis; a mismatched one is a not-evaluated
    row, never resampled. No ``reference_role`` position leaves the table
    ``evaluable=False`` with every position still listed (UNSAMPLED, never
    an implied flat reference). A shared axis that holds no bin of the
    reference band raises ``ValueError``.
    Consumed by ``jts-tune view directivity``.
    """
    reference_band = reference_band_hz(trusted_floor_hz, trusted_ceiling_hz)
    reference = [p for p in positions if p.role == reference_role]
    if not reference:
        reason = f"no position carries the reference role {reference_role!r}"
        return DirectivityTable(
            freqs_hz=(),
            reference_role=reference_role,
            reference_position_ids=(),
            reference_db=(),
            reference_band_hz=reference_band,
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
            reference_band_hz=reference_band,
            rows=tuple(_unevaluated_row(p, reason) for p in positions),
            angles_recorded=False,
            evaluable=False,
            not_evaluated_reason=reason,
        )
    reference_db = power_mean_across_db(
        np.vstack([np.asarray(p.magnitude_db, dtype=float) for p in usable_reference]),
    )
    reference_level = reference_level_db(grid, reference_db, trusted_floor_hz, trusted_ceiling_hz)
    reference_ids = tuple(p.position_id for p in usable_reference)
    # Membership by IDENTITY, never `in`: `==` on dataclasses holding numpy
    # arrays returns an array, not a bool.
    reference_identities = {id(p) for p in usable_reference}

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
        level_db = reference_level_db(grid, position_db, trusted_floor_hz, trusted_ceiling_hz)
        rows.append(
            DirectivityRow(
                position_id=position.position_id,
                role=position.role,
                degrees=position.degrees,
                take_id=position.take_id,
                in_reference=id(position) in reference_identities,
                level_offset_db=level_db - reference_level,
                normalized_db=tuple(float(v) for v in (position_db - reference_db)),
                bands=tuple(
                    _directivity_band(lo, hi, trusted_floor_hz, grid, position_db, reference_db)
                    for lo, hi in SPEC_BAND_EDGES_HZ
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
        reference_band_hz=reference_band,
        rows=tuple(rows),
        angles_recorded=bool(evaluated) and all(row.degrees is not None for row in evaluated),
        evaluable=True,
        not_evaluated_reason="",
    )
