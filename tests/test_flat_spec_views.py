# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Tests for jasper.active_speaker.flat_spec_views.

Every numeric expectation here is either hand-computed in the test from the
formula in the module's docstring, or a structural invariant. The band counts
and edges the fixtures use are the 2026-08-18 jts3 arm-run's real ones
(1121 / 4096 / 5462 bins over 357.14-2000 / 2000-8000 / 8000-16000 Hz), but
no test reads the corpus, so none of them is gated on it being present.
"""
from __future__ import annotations

import json
import math

import numpy as np
import pytest

from jasper.active_speaker.flat_spec import BandResult, FlatSpecReport
from jasper.active_speaker.flat_spec_views import (
    PositionCurve,
    directivity_table,
)

ONAX = "onax"
OFFAX = "offax"

# The arm-run's own graded geometry: (f_lo, f_hi, graded_lo, n_bins).
CORPUS_BANDS = (
    (250.0, 2000.0, 357.14285714285717, 1121),
    (2000.0, 8000.0, 2000.0, 4096),
    (8000.0, 16000.0, 8000.0, 5462),
)
TRUSTED_FLOOR_HZ = 357.14285714285717


def _report(
    rms_per_band: tuple[float | None, ...],
    *,
    excluded: int = 0,
    intervals: tuple[tuple[float, float], ...] = (),
) -> FlatSpecReport:
    """A report carrying the corpus geometry and the given per-band RMS values.

    ``None`` for a band's RMS makes it unevaluable — the shape a band left with
    no non-excluded bin produces. ``intervals`` are the report's published
    exclusion spans, which the per-position views re-apply to each member
    curve.
    """
    bands = tuple(
        BandResult(
            f_lo_hz=f_lo,
            f_hi_hz=f_hi,
            tolerance_db=2.0,
            max_deviation_db=None if rms is None else rms,
            max_deviation_hz=None if rms is None else (f_lo + f_hi) / 2.0,
            rms_deviation_db=rms,
            n_bins=n_bins,
            n_excluded=excluded,
            evaluable=rms is not None,
            within_target=None if rms is None else True,
            graded_lo_hz=graded_lo,
        )
        for (f_lo, f_hi, graded_lo, n_bins), rms in zip(CORPUS_BANDS, rms_per_band, strict=True)
    )
    return FlatSpecReport(
        reference_db=-24.0,
        bands=bands,
        overall_within_target=False,
        excluded_intervals=intervals,
        best_effort_above_hz=16000.0,
        smoothing_fraction=3,
        trusted_floor_hz=TRUSTED_FLOOR_HZ,
        reference_band_hz=(TRUSTED_FLOOR_HZ, 8000.0),
    )


def _log_grid(n: int = 89, lo_hz: float = 142.8571) -> np.ndarray:
    """The corpus's own 1/12-octave grid shape: 89 points from ~143 Hz up."""
    return lo_hz * np.power(2.0, np.arange(n) / 12.0)


def _flat_curve(grid: np.ndarray, level_db: float = -24.0) -> np.ndarray:
    return np.full(len(grid), level_db, dtype=float)


def _hand_power_mean_db(values_db: np.ndarray) -> float:
    """``10*log10(mean(10**(dB/10)))``, re-implemented fresh in this file.

    Never the module's own helper: the point is to catch a regression to the
    linear-dB-mean-vs-power-mean trap this repo has shipped at least three
    times, and a test calling the implementation it is checking would catch
    nothing. Same reason `tests/test_flat_spec.py` carries its own copy.
    """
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
    table = directivity_table(_report((0.7, 0.5, 0.9)), positions, reference_role=ONAX)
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
    table = directivity_table(_report((0.7, 0.5, 0.9)), positions, reference_role=ONAX)
    assert table.evaluable is True
    stray = next(row for row in table.rows if row.position_id == "p_off")
    assert stray.evaluable is False
    assert "grid" in stray.not_evaluated_reason
    assert stray.normalized_db == ()


def test_the_directivity_table_publishes_no_verdict() -> None:
    """The session has exactly one verdict and one producer of it (#1868)."""
    grid = _log_grid()
    report = _report((0.7, 0.5, 0.9))
    blob = json.dumps(
        directivity_table(report, _cloud(grid, 1.0), reference_role=ONAX).to_dict(),
    )
    assert '"within_target"' not in blob
    assert '"overall_within_target"' not in blob
    assert '"tolerance_db"' not in blob


# --------------------------------------------------------------------------
# angles are optional; without them the table is role-labelled only
# --------------------------------------------------------------------------


def test_the_directivity_table_says_whether_its_angles_are_complete() -> None:
    grid = _log_grid()
    report = _report((0.7, 0.5, 0.9))
    full = directivity_table(report, _cloud(grid, 1.0, with_angles=True), reference_role=ONAX)
    none = directivity_table(report, _cloud(grid, 1.0, with_angles=False), reference_role=ONAX)
    assert full.angles_recorded is True
    assert none.angles_recorded is False
    # A partial join is not "recorded": one missing angle makes the table
    # role-labelled, so a consumer cannot read a `None` as 0 degrees.
    mixed = list(_cloud(grid, 1.0, with_angles=True))
    mixed[2] = _position("p_off_a", OFFAX, grid, mixed[2].magnitude_db, degrees=None)
    partial = directivity_table(report, tuple(mixed), reference_role=ONAX)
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
    table = directivity_table(_report((0.7, 0.5, 0.9)), positions, reference_role=ONAX)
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
    report = _report((0.7, 0.5, 0.9))
    table = directivity_table(report, positions, reference_role=ONAX)
    off_row = next(row for row in table.rows if row.position_id == "p_off")
    normalized = np.asarray(off_row.normalized_db)
    freqs = np.asarray(table.freqs_hz)
    for band, source in zip(off_row.bands, report.bands, strict=True):
        assert band.evaluable is True
        assert band.level_offset_db is not None and band.shape_rms_db is not None
        graded_lo = source.graded_lo_hz or source.f_lo_hz
        inside = (freqs >= graded_lo) & (freqs < source.f_hi_hz)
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

    Energy-averaging −30 and −20 dB lands at −22.596 dB, pulled toward the
    louder one, because that one carries ten times the power. Averaging the
    dB numbers lands at −25.0, halfway. Every fixture whose reference
    positions sit at the same level makes those identical, which is how a
    plain-average regression hides.

    The asymmetry is the signature: against a power-mean reference the two
    positions' offsets are −7.40 and +2.60 dB and do NOT cancel; against a
    dB-average one they would be exactly ∓5.
    """
    grid = _log_grid()
    positions = (
        _position("p_quiet", ONAX, grid, _flat_curve(grid, -30.0)),
        _position("p_loud", ONAX, grid, _flat_curve(grid, -20.0)),
    )
    table = directivity_table(_report((0.7, 0.5, 0.9)), positions, reference_role=ONAX)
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

    A curve alternating between −40 and −20 dB averages to −30 dB as dB
    numbers, and to about −23 dB as energy — the loud bins dominate. So a
    position that a dB average calls "level with on-axis" is really some
    7 dB hotter, and every flat fixture reports the same number either way.
    """
    grid = _log_grid()
    swinging = np.where(np.arange(len(grid)) % 2 == 0, -40.0, -20.0)
    report = _report((0.7, 0.5, 0.9))
    positions = (
        _position("p_on", ONAX, grid, _flat_curve(grid, -30.0)),
        _position("p_swing", OFFAX, grid, swinging),
    )
    table = directivity_table(report, positions, reference_role=ONAX)
    row = next(r for r in table.rows if r.position_id == "p_swing")

    ref_lo, ref_hi = report.reference_band_hz
    in_band = (grid >= ref_lo) & (grid < ref_hi)
    expected = _hand_power_mean_db(swinging[in_band]) - _hand_power_mean_db(
        np.full(int(in_band.sum()), -30.0),
    )
    assert row.level_offset_db == pytest.approx(expected, abs=1e-9)
    # A dB average over the same bins would report roughly nothing at all.
    assert abs(float(np.mean(swinging[in_band])) - (-30.0)) < 1.0
    assert row.level_offset_db is not None and row.level_offset_db > 5.0

    # The same helper drives every per-band offset, so pin one of those too.
    band = row.bands[0]
    source = report.bands[0]
    graded_lo = source.graded_lo_hz or source.f_lo_hz
    inside = (grid >= graded_lo) & (grid < source.f_hi_hz)
    band_expected = _hand_power_mean_db(swinging[inside]) - _hand_power_mean_db(
        np.full(int(inside.sum()), -30.0),
    )
    assert band.level_offset_db == pytest.approx(band_expected, abs=1e-9)
    assert band.level_offset_db is not None and band.level_offset_db > 5.0


def test_the_reports_exclusion_intervals_are_applied_to_every_member_curve() -> None:
    """The table grades over the same region of spectrum as the pooled report."""
    grid = _log_grid()
    bumped = _flat_curve(grid)
    bumped[(grid >= 1000.0) & (grid < 2000.0)] += 8.0
    positions = (_position("p_on", ONAX, grid, bumped),)
    table_masked = directivity_table(
        _report((0.7, 0.5, 0.9), intervals=((1000.0, 2000.0),)), positions, reference_role=ONAX,
    )
    table_unmasked = directivity_table(_report((0.7, 0.5, 0.9)), positions, reference_role=ONAX)
    assert table_masked.rows[0].bands[0].n_bins < table_unmasked.rows[0].bands[0].n_bins


def test_the_table_is_json_serialisable() -> None:
    """A prescriber consumes `to_dict()`; it must contain no numpy."""
    grid = _log_grid()
    table = directivity_table(
        _report((0.7, 0.5, 0.9)), _cloud(grid, 1.0, with_angles=True), reference_role=ONAX,
    )
    blob = json.dumps(table.to_dict())
    restored = json.loads(blob)
    assert len(restored["freqs_hz"]) == len(grid)
    assert len(restored["reference_db"]) == len(grid)
    assert len(restored["rows"]) == 4
    assert restored["reference_position_ids"] == ["p_on_a", "p_on_b"]
    assert len(restored["rows"][0]["normalized_db"]) == len(grid)
