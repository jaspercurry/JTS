"""The trim give-back is measured in the band the verdict grades.
"""

from __future__ import annotations

import numpy as np
import pytest

from jasper.active_speaker.crossover_v2.intervention import anchor_trims
from jasper.audio_measurement.program_analysis import solve_branch_trims
from jasper.audio_measurement.program_analysis.model import REALIZED_LEVEL_MATCH_TOLERANCE_DB

WOOFER = "woofer"
TWEETER = "tweeter"

#: The jts3 geometry the incident was measured on, rounded to the values the
#: journal printed.
FC_HZ = 1648.7
WOOFER_SPAN_HZ = (824.4, 1648.7)
TWEETER_SPAN_HZ = (1648.7, 3297.4)

#: The tweeter's own core band on that speaker — where ``correction_giveback_db``
#: is averaged, and the band whose mismatch with the graded span is the defect.
TWEETER_CORE_BAND_HZ = (2077.2, 7949.3)
WOOFER_CORE_BAND_HZ = (150.0, 1291.4)

#: A compression-horn tweeter sitting this far above the woofer for the same
#: electrical drive. Declared on the box as 108.5 - 83.3 dB sensitivity minus a
#: 14.4 dB L-pad = +10.80 dB; measured by the trim solve as 10.85 dB.
TWEETER_EXCESS_DB = 10.8


def _grid() -> np.ndarray:
    """A linear-frequency bin grid, the shape the FFT estimator reads."""
    return np.linspace(100.0, 9000.0, 8901)


def _flat(freqs: np.ndarray, level_db: float) -> np.ndarray:
    return np.full(freqs.size, 10.0 ** (level_db / 20.0), dtype=complex)


def _shelf(
    freqs: np.ndarray, *, corner_hz: float, depth_db: float,
) -> np.ndarray:
    """A cut of ``depth_db`` applied only ABOVE ``corner_hz``.
    """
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
    """The OLD rule's give-back: the power-domain before-vs-after level delta
    over the driver's own CORE band.
    """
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
    """The NEW rule's give-back, through the production estimator.
    """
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
    """The verdict: how far apart the two branches actually land, each read
    by the trim solve's own estimator after its committed trim."""
    _rw, _rt, level_w, level_t = solve_branch_trims(
        freqs,
        w_lin * 10.0 ** (committed[WOOFER] / 20.0),
        t_lin * 10.0 ** (committed[TWEETER] / 20.0),
        FC_HZ,
        woofer_span_hz=WOOFER_SPAN_HZ, tweeter_span_hz=TWEETER_SPAN_HZ,
    )
    return float(level_t - level_w)


def _horn_case() -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """A hot horn tweeter whose correction lives ABOVE the graded span.
    """
    freqs = _grid()
    W = _flat(freqs, 0.0)
    T = _flat(freqs, TWEETER_EXCESS_DB)
    # 8 dB of cut starting above the graded span's top edge — the shape of a
    # CD-horn's HF correction, which is where a horn's linearization spends.
    correction = _shelf(freqs, corner_hz=TWEETER_SPAN_HZ[1], depth_db=8.0)
    return freqs, W, T, W, T * correction


# --------------------------------------------------------------------------- #
# the invariant
# --------------------------------------------------------------------------- #


def test_the_committed_pair_lands_level_when_the_giveback_shares_the_verdicts_band():
    """The invariant, stated as the outcome it exists to produce.
    """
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
    """THE DEFECT, pinned so it cannot come back through this route.
    """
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

    # The fix: the committed pair is the measured pair, and it grades level.
    assert committed_new[TWEETER] == pytest.approx(raw[TWEETER], abs=1e-9)
    assert _realized_error_db(freqs, w_lin, t_lin, committed_new) == pytest.approx(
        0.0, abs=1e-9
    )

    # The defect: the old rule ships the tweeter hot by the give-back
    # differential, and the verdict sees every dB of it.
    hot_by_db = committed_old[TWEETER] - committed_new[TWEETER]
    assert hot_by_db > 3.0
    assert _realized_error_db(
        freqs, w_lin, t_lin, committed_old
    ) == pytest.approx(hot_by_db, abs=1e-6)


def test_a_correction_inside_the_graded_band_is_still_given_back():
    """THE PURPOSE, pinned so the fix cannot be "make the give-back zero".
    """
    freqs = _grid()
    W = _flat(freqs, 0.0)
    T = _flat(freqs, TWEETER_EXCESS_DB)
    # A 4 dB cut across the whole tweeter, so it is unambiguously inside the
    # graded span as well as everywhere else.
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
    """The woofer's own correction must not move the tweeter's committed trim.
    """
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
    """The direction claim, made reproducible instead of asserted.
    """
    freqs = _grid()
    W = _flat(freqs, 0.0)
    T = _flat(freqs, TWEETER_EXCESS_DB)
    # A deep cut confined to the graded span. `_shelf` cuts ABOVE its corner, so
    # two of them subtract to leave a band-limited notch over [Fc, 2Fc].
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

    # The graded band sees the whole cut; the wider core band dilutes it.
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
    # Still clamped, and still the level-correct pair — hotter is not unsafe.
    assert all(v <= 0.0 for v in committed_new.values())
    assert _realized_error_db(freqs, W, t_lin, committed_new) == pytest.approx(
        0.0, abs=1e-9
    )
    # …and the OLD rule, which committed the quieter trim, is the one that
    # mis-levels here. Quieter was never the safe direction; correct was.
    assert abs(_realized_error_db(freqs, W, t_lin, committed_old)) == pytest.approx(
        hotter_by_db, abs=1e-6
    )


# --------------------------------------------------------------------------- #
# the invariant's PRECONDITION — a polished base passes straight through
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "polish_delta_db",
    [
        # The LARGEST polish the coupled admission can hand over, read from the
        # constant rather than typed as a literal so this case moves if the
        # tolerance ever does.
        REALIZED_LEVEL_MATCH_TOLERANCE_DB,
        0.0,   # what a REJECTED polish hands over — the band-average seed
    ],
)
def test_a_polished_base_passes_its_delta_straight_through(polish_delta_db):
    """The give-back cannot repair a base it was not calibrated to.
    """
    freqs, W, T, w_lin, t_lin = _horn_case()
    band_average = _raw_trim_db(freqs, W, T)
    giveback = _level_band_giveback_db(freqs, W, T, w_lin, t_lin)

    # The unpolished base lands level — the invariant, restated as the control.
    committed_clean, _s = anchor_trims(
        roles=(WOOFER, TWEETER), anchor_base_db=band_average, giveback_db=giveback,
    )
    assert _realized_error_db(freqs, w_lin, t_lin, committed_clean) == pytest.approx(
        0.0, abs=1e-9
    )

    # Now hand the anchor a POLISHED base, exactly as MEASURE may.
    polished = dict(band_average)
    polished[TWEETER] = band_average[TWEETER] + polish_delta_db
    committed_polished, _s2 = anchor_trims(
        roles=(WOOFER, TWEETER), anchor_base_db=polished, giveback_db=giveback,
    )
    realized = _realized_error_db(freqs, w_lin, t_lin, committed_polished)

    # δ in, δ out. Not "about δ" — exactly δ.
    assert realized == pytest.approx(polish_delta_db, abs=1e-9)
    # So the largest polish the admission can pass through lands EXACTLY on the
    # level check's bound and never past it.
    #
    # What this does and does NOT pin, stated because the difference matters:
    # it is the identity's consequence at a δ this file supplies, not a guard
    # on the admission bound. Patching that bound back to 6.0 in
    # ``program_analysis`` leaves every case here green, because the δ values
    # come from the parametrize list above. The coupling's mutation guard lives
    # at the admission site — ``test_build_candidate_rejects_a_polish_the_
    # level_gate_could_not_grade`` and its admitting sibling, in
    # ``tests/test_audio_measurement_program_analysis.py`` — where a re-widened
    # bound does fail.
    #
    # The slop is one ulp's worth, not a loosened bound: the largest admissible
    # δ lands ON the tolerance, and a bare ``<=`` would fail at 3.0000000000004
    # on float rounding rather than on anything about the coupling.
    assert abs(realized) <= REALIZED_LEVEL_MATCH_TOLERANCE_DB + 1e-9


def test_the_identity_is_the_two_role_difference_not_the_tweeters_term_alone():
    """``realized == polish_t − polish_w``, pinned as the difference it is.
    """
    freqs, W, T, w_lin, t_lin = _horn_case()
    band_average = _raw_trim_db(freqs, W, T)
    giveback = _level_band_giveback_db(freqs, W, T, w_lin, t_lin)
    delta = 2.0

    def _realized_for(polish: dict[str, float]) -> float:
        base = {role: band_average[role] + polish[role] for role in band_average}
        committed, _s = anchor_trims(
            roles=(WOOFER, TWEETER), anchor_base_db=base, giveback_db=giveback,
        )
        return _realized_error_db(freqs, w_lin, t_lin, committed)

    # Tweeter only — the shipped shape, and the shorthand's case.
    assert _realized_for({WOOFER: 0.0, TWEETER: delta}) == pytest.approx(
        delta, abs=1e-9
    )
    # Woofer only — the sign the shorthand cannot show, and the reason the
    # identity is a DIFFERENCE rather than one role's term.
    assert _realized_for({WOOFER: delta, TWEETER: 0.0}) == pytest.approx(
        -delta, abs=1e-9
    )
    # Both, equally — common mode, which cancels.
    assert _realized_for({WOOFER: delta, TWEETER: delta}) == pytest.approx(
        0.0, abs=1e-9
    )


# --------------------------------------------------------------------------- #
# the banked jts3 runs — the wander was the differential, and nothing else
# --------------------------------------------------------------------------- #

#: Three banked stage-1 runs on jts3, 2026-08-19, read from the journal's own
#: ``correction.crossover_v2_linearization_giveback`` lines. ``anchored`` is
#: what the OLD cross-band rule committed.
#:
#: **These are OLD-anchor values, and that is deliberate — they are the
#: DEFECT's signature, not the fix's.** The banked corpus predates the fix, so
#: no new-anchor value exists for these runs to compare against; re-deriving one
#: would need the per-driver responses these sessions did not retain. What this
#: table can therefore pin is that the old anchor carried the give-back
#: differential and wandered with it, which is exactly what the two tests below
#: assert. The FIX's own arithmetic is pinned on synthetic branches above, where
#: the truth is known rather than banked.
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
    """The decomposition that identified the defect, pinned on real data.
    """
    committed, shift = anchor_trims(
        roles=(WOOFER, TWEETER),
        anchor_base_db={WOOFER: 0.0, TWEETER: raw_t},
        giveback_db={WOOFER: gb_w, TWEETER: gb_t},
    )
    # The identity itself is exact — no tolerance is being spent on it.
    assert shift == pytest.approx(gb_w, abs=1e-9)
    assert committed[TWEETER] == pytest.approx(raw_t + (gb_t - gb_w), abs=1e-9)

    # Against the JOURNAL's own committed value the budget is rounding, and it
    # is the DERIVED budget rather than a round number chosen to pass: the
    # journal rounds every term to 3 dp independently, so `raw_t`, `gb_t` and
    # `gb_w` each carry +/-0.0005 and their combination carries at most
    # +/-0.0015 against a separately-rounded `anchored_t`. attempt-02 lands
    # exactly at that bound (-6.827 recomputed against a printed -6.826), which
    # is the rounding showing, not the identity failing. Asserted AT 1.5e-3 and
    # not a hair above it, so a real drift cannot hide in slack.
    assert committed[TWEETER] == pytest.approx(anchored_t, abs=1.5e-3)


def test_the_anchor_wandered_further_than_the_measurement_it_was_built_from():
    """Why the fix is a stability fix as well as a level fix.
    """
    raw_spread = max(r[1] for r in JTS3_RUNS) - min(r[1] for r in JTS3_RUNS)
    anchored_spread = max(r[4] for r in JTS3_RUNS) - min(r[4] for r in JTS3_RUNS)

    assert raw_spread == pytest.approx(0.093, abs=5e-4)
    assert anchored_spread == pytest.approx(0.354, abs=5e-4)
    assert anchored_spread > raw_spread * 3.0, (
        "the committed anchor must not be several times less repeatable than "
        "the measurement it is built from"
    )
