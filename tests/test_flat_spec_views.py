# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Tests for jasper.active_speaker.flat_spec_views."""
from __future__ import annotations

import json
import math

import numpy as np
import pytest

from jasper.active_speaker.flat_spec_views import DirectivityTable, PositionCurve, directivity_table

ONAX = "onax"
OFFAX = "offax"

#: The arm-run's own trusted floor, and each spec band's edges on it.
FLOOR_HZ = 357.14285714285717
BANDS_HZ = ((FLOOR_HZ, 2000.0), (2000.0, 8000.0), (8000.0, 16000.0))


def _log_grid(n: int = 89, lo_hz: float = 142.8571) -> np.ndarray:
    """The corpus's own 1/12-octave grid shape: 89 points from ~143 Hz up."""
    return lo_hz * np.power(2.0, np.arange(n) / 12.0)


def _flat_curve(grid: np.ndarray, level_db: float = -24.0) -> np.ndarray:
    return np.full(len(grid), level_db, dtype=float)


def _table(*positions: PositionCurve, floor_hz: float = FLOOR_HZ) -> DirectivityTable:
    return directivity_table(positions, reference_role=ONAX, trusted_floor_hz=floor_hz)


def _hand_power_mean_db(values_db: np.ndarray) -> float:
    """``10*log10(mean(10**(dB/10)))``, re-implemented fresh in this file."""
    total = 0.0
    for value in values_db:
        total += 10.0 ** (float(value) / 10.0)
    return 10.0 * math.log10(total / len(values_db))


def _position(
    position_id: str,
    role: str,
    grid: np.ndarray,
    curve: np.ndarray,
    *,
    degrees: float | None = None,
) -> PositionCurve:
    return PositionCurve(
        position_id=position_id,
        role=role,
        freqs_hz=grid,
        magnitude_db=curve,
        smoothing_fraction=6,
        degrees=degrees,
        take_id=f"{position_id}_a01",
    )


def _cloud(
    grid: np.ndarray, offax_bump_db: float, *, with_angles: bool = False,
) -> tuple[PositionCurve, ...]:
    """Two on-axis positions (fixed) and two off-axis ones (perturbable)."""
    onax_a = _flat_curve(grid)
    onax_b = _flat_curve(grid) + 0.2
    offax = _flat_curve(grid).copy()
    # A ripple whose size the caller controls, so only the off-axis half moves.
    offax += offax_bump_db * np.sin(np.arange(len(grid), dtype=float))
    return (
        _position("p_on_a", ONAX, grid, onax_a, degrees=-7.0 if with_angles else None),
        _position("p_on_b", ONAX, grid, onax_b, degrees=7.0 if with_angles else None),
        _position("p_off_a", OFFAX, grid, offax, degrees=-22.0 if with_angles else None),
        _position("p_off_b", OFFAX, grid, offax - 0.1, degrees=22.0 if with_angles else None),
    )


# --------------------------------------------------------------------------
# not-evaluated and missing data pass through visibly
# --------------------------------------------------------------------------


def test_directivity_without_a_reference_role_keeps_every_row_and_says_why() -> None:
    grid = _log_grid()
    positions = (
        _position("p_off_a", OFFAX, grid, _flat_curve(grid)),
        _position("p_off_b", OFFAX, grid, _flat_curve(grid)),
    )
    table = _table(*positions)
    assert table.evaluable is False
    assert table.not_evaluated_reason != ""
    # Nothing is dropped: a consumer counting rows sees what it handed in.
    assert len(table.rows) == 2
    assert all(not row.evaluable and row.not_evaluated_reason for row in table.rows)
    assert all(row.level_offset_db is None for row in table.rows)


def test_a_position_off_the_shared_grid_is_reported_not_resampled() -> None:
    grid = _log_grid()
    other = _log_grid(n=64)
    positions = (
        _position("p_on", ONAX, grid, _flat_curve(grid)),
        _position("p_off", OFFAX, other, _flat_curve(other)),
    )
    table = _table(*positions)
    assert table.evaluable is True
    stray = next(row for row in table.rows if row.position_id == "p_off")
    assert stray.evaluable is False
    assert "grid" in stray.not_evaluated_reason
    assert stray.normalized_db == ()


# --------------------------------------------------------------------------
# angles are optional; without them the table is role-labelled only
# --------------------------------------------------------------------------


def test_the_directivity_table_says_whether_its_angles_are_complete() -> None:
    grid = _log_grid()
    full = _table(*_cloud(grid, 1.0, with_angles=True))
    none = _table(*_cloud(grid, 1.0, with_angles=False))
    assert full.angles_recorded is True
    assert none.angles_recorded is False
    # A partial join is not "recorded": one missing angle makes the table
    # role-labelled, so a consumer cannot read a `None` as 0 degrees.
    mixed = list(_cloud(grid, 1.0, with_angles=True))
    mixed[2] = _position("p_off_a", OFFAX, grid, mixed[2].magnitude_db, degrees=None)
    partial = _table(*mixed)
    assert partial.angles_recorded is False
    # The numbers are unaffected by the missing label.
    assert [row.level_offset_db for row in partial.rows] == [
        row.level_offset_db for row in full.rows
    ]


# --------------------------------------------------------------------------
# directivity arithmetic
# --------------------------------------------------------------------------


def test_a_lone_reference_position_normalises_to_exactly_zero() -> None:
    """With one on-axis position the reference IS that position."""
    grid = _log_grid()
    positions = (
        _position("p_on", ONAX, grid, _flat_curve(grid)),
        _position("p_off", OFFAX, grid, _flat_curve(grid) - 3.0),
    )
    table = _table(*positions)
    reference_row = next(row for row in table.rows if row.position_id == "p_on")
    assert reference_row.in_reference is True
    assert max(abs(v) for v in reference_row.normalized_db) == pytest.approx(0.0, abs=1e-12)
    assert reference_row.level_offset_db == pytest.approx(0.0, abs=1e-12)
    # A uniformly quieter off-axis position is all level and no shape.
    off_row = next(row for row in table.rows if row.position_id == "p_off")
    assert off_row.in_reference is False
    assert off_row.level_offset_db == pytest.approx(-3.0, abs=1e-9)
    for band in off_row.bands:
        assert band.evaluable is True
        assert band.level_offset_db == pytest.approx(-3.0, abs=1e-9)
        assert band.shape_rms_db == pytest.approx(0.0, abs=1e-9)
        assert band.shape_max_db == pytest.approx(0.0, abs=1e-9)


def test_the_directivity_split_adds_back_up() -> None:
    """``normalized = level_offset + shape`` per bin, per band — the identity
    the level/shape split is only meaningful under."""
    grid = _log_grid()
    tilted = _flat_curve(grid) - np.linspace(0.0, 6.0, len(grid))
    positions = (
        _position("p_on", ONAX, grid, _flat_curve(grid)),
        _position("p_off", OFFAX, grid, tilted),
    )
    table = _table(*positions)
    off_row = next(row for row in table.rows if row.position_id == "p_off")
    normalized = np.asarray(off_row.normalized_db)
    freqs = np.asarray(table.freqs_hz)
    for band, (graded_lo, hi) in zip(off_row.bands, BANDS_HZ, strict=True):
        assert band.evaluable is True
        assert band.level_offset_db is not None and band.shape_rms_db is not None
        assert (band.graded_lo_hz, band.f_hi_hz) == (graded_lo, hi)
        inside = (freqs >= graded_lo) & (freqs < hi)
        shape = normalized[inside] - band.level_offset_db
        assert band.shape_rms_db == pytest.approx(
            float(np.sqrt(np.mean(shape ** 2))), rel=1e-12,
        )
        # A downward tilt reads as a real level drop, worse the higher it goes.
        assert band.level_offset_db < 0.0
    assert off_row.bands[0].level_offset_db > off_row.bands[-1].level_offset_db


def test_the_reference_is_a_power_mean_across_positions_not_a_db_average() -> None:
    """Two on-axis positions at UNEQUAL levels, which is the only case that
    can tell the two means apart.
    """
    grid = _log_grid()
    positions = (
        _position("p_quiet", ONAX, grid, _flat_curve(grid, -30.0)),
        _position("p_loud", ONAX, grid, _flat_curve(grid, -20.0)),
    )
    table = _table(*positions)
    expected = _hand_power_mean_db(np.array([-30.0, -20.0]))
    assert expected == pytest.approx(-22.5963731, abs=1e-6)
    assert min(table.reference_db) == pytest.approx(expected, abs=1e-9)
    assert max(table.reference_db) == pytest.approx(expected, abs=1e-9)
    # Unmistakably not the dB average, which is what the trap produces.
    assert abs(expected - (-25.0)) > 2.0

    quiet = next(row for row in table.rows if row.position_id == "p_quiet")
    loud = next(row for row in table.rows if row.position_id == "p_loud")
    assert quiet.level_offset_db == pytest.approx(-30.0 - expected, abs=1e-9)
    assert loud.level_offset_db == pytest.approx(-20.0 - expected, abs=1e-9)
    assert quiet.level_offset_db is not None and loud.level_offset_db is not None
    # They sum to -4.807 dB, not to zero: the reference sits nearer the louder
    # position, so the quiet one is further from it than the loud one is.
    assert quiet.level_offset_db + loud.level_offset_db == pytest.approx(-4.807, abs=1e-2)


def test_the_level_offset_is_a_power_mean_across_frequency_not_a_db_average() -> None:
    """A position whose level swings inside the band, which is the only case
    that can tell those two apart along the frequency axis.
    """
    grid = _log_grid()
    swinging = np.where(np.arange(len(grid)) % 2 == 0, -40.0, -20.0)
    positions = (
        _position("p_on", ONAX, grid, _flat_curve(grid, -30.0)),
        _position("p_swing", OFFAX, grid, swinging),
    )
    table = _table(*positions)
    row = next(r for r in table.rows if r.position_id == "p_swing")

    # The low-mid band is the reference band, so one split pins the row's offset and that band's.
    in_band = (grid >= FLOOR_HZ) & (grid < 2000.0)
    expected = _hand_power_mean_db(swinging[in_band]) - _hand_power_mean_db(
        np.full(int(in_band.sum()), -30.0),
    )
    assert row.level_offset_db == pytest.approx(expected, abs=1e-9)
    # A dB average over the same bins would report roughly nothing at all.
    assert abs(float(np.mean(swinging[in_band])) - (-30.0)) < 1.0
    assert row.level_offset_db is not None and row.level_offset_db > 5.0

    assert row.bands[0].level_offset_db == pytest.approx(expected, abs=1e-9)


def test_a_band_the_curves_do_not_reach_is_named_and_not_measured() -> None:
    grid = _log_grid()
    grid = grid[grid < 5000.0]
    row, = _table(_position("p_on", ONAX, grid, _flat_curve(grid))).rows
    assert [band.evaluable for band in row.bands] == [True, True, False]
    top = row.bands[2]
    assert (top.n_bins, top.level_offset_db, top.shape_rms_db) == (0, None, None) and top.not_evaluated_reason


def test_curves_that_miss_the_reference_band_are_refused() -> None:
    grid = _log_grid()
    with pytest.raises(ValueError):
        _table(_position("p_on", ONAX, grid, _flat_curve(grid)), floor_hz=2000.0)


def test_the_table_is_json_serialisable() -> None:
    """A prescriber consumes `to_dict()`; it must contain no numpy."""
    grid = _log_grid()
    table = _table(*_cloud(grid, 1.0, with_angles=True))
    blob = json.dumps(table.to_dict())
    restored = json.loads(blob)
    assert len(restored["freqs_hz"]) == len(grid)
    assert len(restored["reference_db"]) == len(grid)
    assert len(restored["rows"]) == 4
    assert restored["reference_position_ids"] == ["p_on_a", "p_on_b"]
    assert len(restored["rows"][0]["normalized_db"]) == len(grid)
