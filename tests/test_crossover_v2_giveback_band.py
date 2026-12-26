"""The trim give-back is measured in the band the verdict grades."""

from __future__ import annotations

import numpy as np
import pytest

from jasper.active_speaker.crossover_v2.intervention import anchor_trims
from jasper.audio_measurement.program_analysis.response import solve_branch_trims

WOOFER = "woofer"
TWEETER = "tweeter"

#: The jts3 geometry, rounded to the values that the journal printed.
FC_HZ = 1648.7
WOOFER_SPAN_HZ = (824.4, 1648.7)
TWEETER_SPAN_HZ = (1648.7, 3297.4)

#: The tweeter's own core band on that speaker, where ``correction_giveback_db`` is averaged.
TWEETER_CORE_BAND_HZ = (2077.2, 7949.3)
WOOFER_CORE_BAND_HZ = (150.0, 1291.4)

#: Tweeter level above the woofer for the same electrical drive: 108.5 - 83.3 dB sensitivity minus
#: a 14.4 dB L-pad. The trim solve measured 10.85 dB.
TWEETER_EXCESS_DB = 10.8


def _grid() -> np.ndarray:
    """A linear-frequency bin grid, the shape the FFT estimator reads."""
    return np.linspace(100.0, 9000.0, 8901)


def _flat(freqs: np.ndarray, level_db: float) -> np.ndarray:
    return np.full(freqs.size, 10.0 ** (level_db / 20.0), dtype=complex)


def _shelf(
    freqs: np.ndarray, *, corner_hz: float, depth_db: float,
) -> np.ndarray:
    gain = np.ones(freqs.size)
    gain[freqs > corner_hz] = 10.0 ** (-abs(depth_db) / 20.0)
    return gain.astype(complex)


def _power_mean_db(values_db: np.ndarray) -> float:
    return float(10.0 * np.log10(np.mean(10.0 ** (values_db / 10.0))))


def _core_band_giveback_db(
    freqs: np.ndarray,
    before: np.ndarray,
    after: np.ndarray,
    band_hz: tuple[float, float],
) -> float:
    """The old rule's give-back: the level delta over the driver's own core band."""
    mask = (freqs >= band_hz[0]) & (freqs <= band_hz[1])
    before_db = 20.0 * np.log10(np.abs(before[mask]))
    after_db = 20.0 * np.log10(np.abs(after[mask]))
    return _power_mean_db(before_db) - _power_mean_db(after_db)


def _level_band_giveback_db(
    freqs: np.ndarray,
    w_before: np.ndarray,
    t_before: np.ndarray,
    w_after: np.ndarray,
    t_after: np.ndarray,
) -> dict[str, float]:
    """The give-back over the graded span, through the production estimator."""
    _rw, _rt, level_w_before, level_t_before = solve_branch_trims(
        freqs, w_before, t_before, FC_HZ,
        woofer_span_hz=WOOFER_SPAN_HZ, tweeter_span_hz=TWEETER_SPAN_HZ,
    )
    _rw2, _rt2, level_w_after, level_t_after = solve_branch_trims(
        freqs, w_after, t_after, FC_HZ,
        woofer_span_hz=WOOFER_SPAN_HZ, tweeter_span_hz=TWEETER_SPAN_HZ,
    )
    return {
        WOOFER: float(level_w_before - level_w_after),
        TWEETER: float(level_t_before - level_t_after),
    }


def _raw_trim_db(
    freqs: np.ndarray, W: np.ndarray, T: np.ndarray,
) -> dict[str, float]:
    trim_w, trim_t, _lw, _lt = solve_branch_trims(
        freqs, W, T, FC_HZ,
        woofer_span_hz=WOOFER_SPAN_HZ, tweeter_span_hz=TWEETER_SPAN_HZ,
    )
    return {WOOFER: float(trim_w), TWEETER: float(trim_t)}


def _realized_error_db(
    freqs: np.ndarray,
    w_lin: np.ndarray,
    t_lin: np.ndarray,
    committed: dict[str, float],
) -> float:
    """How far apart the two branches land, read by the trim solve's own estimator."""
    _rw, _rt, level_w, level_t = solve_branch_trims(
        freqs,
        w_lin * 10.0 ** (committed[WOOFER] / 20.0),
        t_lin * 10.0 ** (committed[TWEETER] / 20.0),
        FC_HZ,
        woofer_span_hz=WOOFER_SPAN_HZ, tweeter_span_hz=TWEETER_SPAN_HZ,
    )
    return float(level_t - level_w)


def _horn_case() -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """A hot horn tweeter with a CD horn's HF correction, which is above the graded span."""
    freqs = _grid()
    W = _flat(freqs, 0.0)
    T = _flat(freqs, TWEETER_EXCESS_DB)
    correction = _shelf(freqs, corner_hz=TWEETER_SPAN_HZ[1], depth_db=8.0)
    return freqs, W, T, W, T * correction


def test_the_committed_pair_lands_level_when_the_giveback_shares_the_verdicts_band():
    freqs, W, T, w_lin, t_lin = _horn_case()
    raw = _raw_trim_db(freqs, W, T)
    giveback = _level_band_giveback_db(freqs, W, T, w_lin, t_lin)
    committed, _shift = anchor_trims(
        roles=(WOOFER, TWEETER), anchor_base_db=raw, giveback_db=giveback,
    )

    assert _realized_error_db(freqs, w_lin, t_lin, committed) == pytest.approx(
        0.0, abs=1e-9
    )


def test_a_correction_outside_the_graded_band_cannot_move_the_committed_pair():
    """The old rule averaged the give-back over the core band, so a cut outside the graded span
    came back as tweeter level."""
    freqs, W, T, w_lin, t_lin = _horn_case()
    raw = _raw_trim_db(freqs, W, T)

    band_matched = _level_band_giveback_db(freqs, W, T, w_lin, t_lin)
    assert band_matched[TWEETER] == pytest.approx(0.0, abs=1e-9), (
        "a cut outside the graded span changed nothing the verdict reads"
    )

    core_band = {
        WOOFER: _core_band_giveback_db(freqs, W, w_lin, WOOFER_CORE_BAND_HZ),
        TWEETER: _core_band_giveback_db(freqs, T, t_lin, TWEETER_CORE_BAND_HZ),
    }
    assert core_band[TWEETER] > 3.0, (
        "fixture check: the core band must SEE the out-of-band cut, otherwise "
        "this test is not exercising the defect at all"
    )

    committed_new, _s1 = anchor_trims(
        roles=(WOOFER, TWEETER), anchor_base_db=raw, giveback_db=band_matched,
    )
    committed_old, _s2 = anchor_trims(
        roles=(WOOFER, TWEETER), anchor_base_db=raw, giveback_db=core_band,
    )

    assert committed_new[TWEETER] == pytest.approx(raw[TWEETER], abs=1e-9)
    assert _realized_error_db(freqs, w_lin, t_lin, committed_new) == pytest.approx(
        0.0, abs=1e-9
    )

    # The old rule makes the tweeter hot by the give-back differential.
    hot_by_db = committed_old[TWEETER] - committed_new[TWEETER]
    assert hot_by_db > 3.0
    assert _realized_error_db(
        freqs, w_lin, t_lin, committed_old
    ) == pytest.approx(hot_by_db, abs=1e-6)


def test_a_correction_inside_the_graded_band_is_still_given_back():
    """The purpose of the give-back, so a fix must not make it zero."""
    freqs = _grid()
    W = _flat(freqs, 0.0)
    T = _flat(freqs, TWEETER_EXCESS_DB)
    t_lin = T * _shelf(freqs, corner_hz=0.0, depth_db=4.0)

    raw = _raw_trim_db(freqs, W, T)
    giveback = _level_band_giveback_db(freqs, W, T, W, t_lin)

    assert giveback[TWEETER] == pytest.approx(4.0, abs=1e-9), (
        "an in-band cut must be given back in full, not swallowed"
    )

    committed, _shift = anchor_trims(
        roles=(WOOFER, TWEETER), anchor_base_db=raw, giveback_db=giveback,
    )
    assert committed[TWEETER] == pytest.approx(raw[TWEETER] + 4.0, abs=1e-9)
    assert _realized_error_db(freqs, W, t_lin, committed) == pytest.approx(
        0.0, abs=1e-9
    )


def test_the_giveback_carries_no_cross_branch_coupling():
    freqs = _grid()
    W = _flat(freqs, 0.0)
    T = _flat(freqs, TWEETER_EXCESS_DB)
    w_lin = W * _shelf(freqs, corner_hz=0.0, depth_db=2.0)

    raw = _raw_trim_db(freqs, W, T)
    giveback = _level_band_giveback_db(freqs, W, T, w_lin, T)
    committed, _shift = anchor_trims(
        roles=(WOOFER, TWEETER), anchor_base_db=raw, giveback_db=giveback,
    )

    assert giveback[WOOFER] == pytest.approx(2.0, abs=1e-9)
    assert giveback[TWEETER] == pytest.approx(0.0, abs=1e-9)
    spacing = committed[TWEETER] - committed[WOOFER]
    assert spacing == pytest.approx(raw[TWEETER] - raw[WOOFER] - 2.0, abs=1e-9)
    assert _realized_error_db(freqs, w_lin, T, committed) == pytest.approx(
        0.0, abs=1e-9
    )


def test_the_fix_can_commit_a_HOTTER_trim_and_that_is_still_correct():
    freqs = _grid()
    W = _flat(freqs, 0.0)
    T = _flat(freqs, TWEETER_EXCESS_DB)
    # A deep cut inside the graded span only.
    inside = np.ones(freqs.size)
    graded = (freqs >= TWEETER_SPAN_HZ[0]) & (freqs <= TWEETER_SPAN_HZ[1])
    inside[graded] = 10.0 ** (-9.0 / 20.0)
    t_lin = T * inside.astype(complex)

    raw = _raw_trim_db(freqs, W, T)
    level_band = _level_band_giveback_db(freqs, W, T, W, t_lin)
    core_band = {
        WOOFER: _core_band_giveback_db(freqs, W, W, WOOFER_CORE_BAND_HZ),
        TWEETER: _core_band_giveback_db(freqs, T, t_lin, TWEETER_CORE_BAND_HZ),
    }

    # The wider core band dilutes the cut.
    assert level_band[TWEETER] > core_band[TWEETER] + 3.0

    committed_new, _s1 = anchor_trims(
        roles=(WOOFER, TWEETER), anchor_base_db=raw, giveback_db=level_band,
    )
    committed_old, _s2 = anchor_trims(
        roles=(WOOFER, TWEETER), anchor_base_db=raw, giveback_db=core_band,
    )

    hotter_by_db = committed_new[TWEETER] - committed_old[TWEETER]
    assert hotter_by_db > 3.0, (
        "this fixture is supposed to demonstrate the HOTTER direction; if it "
        "stops doing so the direction claim in the invariant loses its example"
    )
    # Hotter, but still clamped at or under 0 dB.
    assert all(v <= 0.0 for v in committed_new.values())
    assert _realized_error_db(freqs, W, t_lin, committed_new) == pytest.approx(
        0.0, abs=1e-9
    )
    # The old rule commits the quieter trim, and that one is at the wrong level.
    assert abs(_realized_error_db(freqs, W, t_lin, committed_old)) == pytest.approx(
        hotter_by_db, abs=1e-6
    )


#: Three jts3 runs, from the journal's ``correction.crossover_v2_linearization_giveback`` lines.
#: ``anchored_t`` is what the old core-band rule committed: these rows show the defect, not the fix.
JTS3_RUNS = (
    # (label,          raw_t,    gb_core_w, gb_core_t, anchored_t)
    ("attempt-01",     -10.841,  2.749,     6.740,     -6.849),
    ("attempt-02",     -10.757,  2.749,     6.679,     -6.826),
    ("round-19",       -10.850,  2.985,     6.656,     -7.180),
)


@pytest.mark.parametrize("label,raw_t,gb_w,gb_t,anchored_t", JTS3_RUNS)
def test_the_banked_runs_anchor_is_exactly_raw_plus_the_giveback_differential(
    label, raw_t, gb_w, gb_t, anchored_t,
):
    committed, shift = anchor_trims(
        roles=(WOOFER, TWEETER),
        anchor_base_db={WOOFER: 0.0, TWEETER: raw_t},
        giveback_db={WOOFER: gb_w, TWEETER: gb_t},
    )
    assert shift == pytest.approx(gb_w, abs=1e-9)
    assert committed[TWEETER] == pytest.approx(raw_t + (gb_t - gb_w), abs=1e-9)

    # The journal rounds each of the three terms to 3 dp (+/-0.0005), so the budget is 1.5e-3.
    assert committed[TWEETER] == pytest.approx(anchored_t, abs=1.5e-3)


def test_the_anchor_wandered_further_than_the_measurement_it_was_built_from():
    raw_spread = max(r[1] for r in JTS3_RUNS) - min(r[1] for r in JTS3_RUNS)
    anchored_spread = max(r[4] for r in JTS3_RUNS) - min(r[4] for r in JTS3_RUNS)

    assert raw_spread == pytest.approx(0.093, abs=5e-4)
    assert anchored_spread == pytest.approx(0.354, abs=5e-4)
    assert anchored_spread > raw_spread * 3.0, (
        "the committed anchor must not be several times less repeatable than "
        "the measurement it is built from"
    )
