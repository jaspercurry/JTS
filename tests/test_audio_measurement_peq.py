# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""PEQ designer: greedy peak-fit on synthetic frequency responses.

The PEQ designer is the "make it audibly better" step. If it picks
filters that don't match the dominant peaks, the corrected room
sounds the same as the uncorrected one. These tests pin the
behavior on synthetic curves with known peak structure.
"""
from __future__ import annotations

import math

import numpy as np
import pytest

from jasper.audio_measurement import peq
from jasper.platform.biquad import total_positive_boost_db


def _flat_target(freqs: np.ndarray) -> np.ndarray:
    """0 dB at every frequency — the reference the designer fits against."""
    return np.zeros_like(freqs)


def _log_freqs(n: int = 480) -> np.ndarray:
    """480 log-spaced points 20 Hz – 20 kHz."""
    return np.geomspace(20.0, 20000.0, n)


def _bell(freqs: np.ndarray, fc: float, q: float, gain_db: float) -> np.ndarray:
    """Synthetic bell-shape used to construct test responses with
    known peaks. Same shape PEQ uses internally for residual
    estimation, so the designer's answer should be very close to the
    truth here."""
    return peq._bell_response_db(freqs, fc, q, gain_db)


def _rbj_peaking_db(
    freqs: np.ndarray, fc: float, q: float, gain_db: float, fs: float = 48000.0,
) -> np.ndarray:
    """TRUE RBJ peaking-EQ biquad magnitude in dB — the actual shape
    CamillaDSP realizes from (freq, q, gain). Used to build test rooms
    and to realize designed filters, so a pin is NOT self-referential
    with peq._bell_response_db (the internal model bell)."""
    A = 10.0 ** (gain_db / 40.0)
    w0 = 2.0 * np.pi * fc / fs
    alpha = np.sin(w0) / (2.0 * q)
    cw = np.cos(w0)
    b0, b1, b2 = 1.0 + alpha * A, -2.0 * cw, 1.0 - alpha * A
    a0, a1, a2 = 1.0 + alpha / A, -2.0 * cw, 1.0 - alpha / A
    z1 = np.exp(-1j * 2.0 * np.pi * freqs / fs)
    z2 = z1 * z1
    h = (b0 + b1 * z1 + b2 * z2) / (a0 + a1 * z1 + a2 * z2)
    return 20.0 * np.log10(np.abs(h))


def test_flat_response_yields_no_peqs():
    freqs = _log_freqs()
    measured = np.zeros_like(freqs)
    target_db = _flat_target(freqs)
    peqs = peq.design_peq(measured, target_db, freqs)
    assert peqs == []


def test_single_peak_identified():
    """Synthetic response with a single +6 dB bell at 80 Hz, Q=4.
    The designer should pick a filter near 80 Hz, negative gain."""
    freqs = _log_freqs()
    target_db = _flat_target(freqs)
    measured = _bell(freqs, fc=80.0, q=4.0, gain_db=6.0)
    peqs = peq.design_peq(measured, target_db, freqs)
    assert len(peqs) >= 1
    p = peqs[0]
    # Picked center frequency should be close to 80 Hz (within an
    # eighth-octave on the log-spaced grid).
    assert abs(np.log2(p.freq / 80.0)) < 0.125
    # Cuts only ⇒ negative gain.
    assert p.gain < 0
    # Magnitude near the synthetic peak height (clamped to max_cut).
    assert -8 < p.gain < -3


def test_cuts_only_skips_dips():
    """A response with a -6 dB dip and no peaks should yield zero
    PEQs when cuts_only=True (default)."""
    freqs = _log_freqs()
    target_db = _flat_target(freqs)
    measured = -_bell(freqs, fc=120.0, q=3.0, gain_db=6.0)  # dip
    peqs = peq.design_peq(measured, target_db, freqs)
    assert peqs == []


def test_cuts_and_boosts_handles_dip():
    """With cuts_only=False, the designer is allowed to fill a dip
    with a boost. With max_boost=+3 dB and a 6 dB dip, the algorithm
    may stack two +3 dB filters at the same frequency to fully fill
    the dip — that's expected greedy behavior; refining 'don't
    redundantly stack' is Phase 2."""
    freqs = _log_freqs()
    target_db = _flat_target(freqs)
    measured = -_bell(freqs, fc=120.0, q=3.0, gain_db=6.0)  # dip
    peqs = peq.design_peq(
        measured, target_db, freqs,
        cuts_only=False, max_boost_db=3.0,
    )
    assert 1 <= len(peqs) <= 2
    # All filters should be boosts (non-negative gain).
    assert all(p.gain > 0 for p in peqs)
    # Picked frequencies cluster around the dip center.
    for p in peqs:
        assert abs(np.log2(p.freq / 120.0)) < 0.125
    # Per-filter cap respected.
    assert all(p.gain <= 3.0 + 1e-3 for p in peqs)


def test_max_filters_cap_respected():
    """Multiple peaks shouldn't blow past max_filters."""
    freqs = _log_freqs()
    target_db = _flat_target(freqs)
    measured = (
        _bell(freqs, fc=40.0, q=4, gain_db=6) +
        _bell(freqs, fc=80.0, q=4, gain_db=5) +
        _bell(freqs, fc=120.0, q=4, gain_db=4) +
        _bell(freqs, fc=180.0, q=4, gain_db=4) +
        _bell(freqs, fc=250.0, q=4, gain_db=3) +
        _bell(freqs, fc=320.0, q=4, gain_db=3)
    )
    peqs = peq.design_peq(
        measured, target_db, freqs,
        max_filters=3,
    )
    assert len(peqs) <= 3


def test_band_limited_to_modal_range():
    """A peak above the f_high cutoff should be ignored. We don't
    correct above ~Schroeder by default — that's the whole 20-350 Hz
    rule from Toole."""
    freqs = _log_freqs()
    target_db = _flat_target(freqs)
    # +6 dB peak at 1500 Hz — above the default f_high=350.
    measured = _bell(freqs, fc=1500.0, q=4.0, gain_db=6.0)
    peqs = peq.design_peq(measured, target_db, freqs)
    # No PEQs should be placed for this peak.
    assert peqs == []


def test_max_cut_db_clamps():
    """A 30 dB peak should be clamped to the max_cut limit (-10 dB
    by default). Bigger cuts than that are a sign the room needs
    acoustic treatment, not EQ."""
    freqs = _log_freqs()
    target_db = _flat_target(freqs)
    measured = _bell(freqs, fc=100.0, q=4.0, gain_db=30.0)
    peqs = peq.design_peq(measured, target_db, freqs)
    assert len(peqs) >= 1
    p = peqs[0]
    assert p.gain >= -10.0


def test_q_clamped_to_range():
    """Q outside [q_min, q_max] should be clamped. A very narrow
    peak (Q=20) should land at q_max=8.0."""
    freqs = _log_freqs()
    target_db = _flat_target(freqs)
    measured = _bell(freqs, fc=100.0, q=20.0, gain_db=6.0)
    peqs = peq.design_peq(
        measured, target_db, freqs, q_min=1.0, q_max=8.0,
    )
    assert len(peqs) >= 1
    assert all(1.0 <= p.q <= 8.0 for p in peqs)


# ---------- max_cut_db per-bin array (#1668 PR-C) --------------------------
#
# jasper.active_speaker.linearization_fit's peaking loop needs a per-bin cut
# ceiling (the correction envelope's allowed_depth_db), not one scalar floor
# for the whole design band. These tests pin two things: every existing
# SCALAR caller stays byte-identical, and the new array path actually
# applies a LOCAL (interpolated-at-the-peak) cap rather than one shared
# number.


def test_max_cut_db_array_of_uniform_scalar_is_byte_identical_to_scalar():
    """A per-bin array that is the SAME value everywhere must produce
    EXACTLY the same result as passing that value as the plain scalar —
    proves the new array machinery doesn't perturb the pre-existing scalar
    code path at all."""
    freqs = _log_freqs()
    target_db = _flat_target(freqs)
    measured = (
        _bell(freqs, fc=40.0, q=4, gain_db=14)
        + _bell(freqs, fc=90.0, q=3, gain_db=9)
        + _bell(freqs, fc=200.0, q=5, gain_db=6)
    )
    scalar_result = peq.design_peq(
        measured, target_db, freqs, max_filters=5, max_cut_db=-10.0,
    )
    array_result = peq.design_peq(
        measured, target_db, freqs, max_filters=5,
        max_cut_db=np.full_like(freqs, -10.0),
    )
    assert len(scalar_result) == len(array_result)
    assert len(scalar_result) >= 1
    for a, b in zip(scalar_result, array_result):
        assert a.freq == b.freq
        assert a.q == b.q
        assert a.gain == b.gain


def test_max_cut_db_array_applies_a_local_cap_not_a_shared_one():
    """Two equal-height peaks, but the per-bin cap array is much tighter
    around the SECOND peak than the first (and than the scalar default) —
    the first peak's cut should land near its natural (uncapped) depth,
    the second must clamp to its own local ceiling."""
    freqs = _log_freqs()
    target_db = _flat_target(freqs)
    measured = (
        _bell(freqs, fc=60.0, q=4.0, gain_db=8.0)
        + _bell(freqs, fc=250.0, q=4.0, gain_db=8.0)
    )
    # -12 dB everywhere except a tight -2 dB ceiling around 250 Hz.
    cap = np.full_like(freqs, -12.0)
    cap[np.abs(np.log2(freqs / 250.0)) < 0.3] = -2.0
    peqs = peq.design_peq(
        measured, target_db, freqs, max_filters=5, max_cut_db=cap, f_high=400.0,
    )
    near_60 = [p for p in peqs if abs(np.log2(p.freq / 60.0)) < 0.2]
    near_250 = [p for p in peqs if abs(np.log2(p.freq / 250.0)) < 0.2]
    assert near_60 and near_250
    assert near_60[0].gain < -3.0  # not locally capped — free to cut deep
    assert near_250[0].gain >= -2.0 - 1e-6  # clamped to the tight local ceiling


def test_max_cut_db_array_interpolated_between_breakpoints():
    """The per-bin cap is np.interp'd at each candidate peak's OWN
    frequency, so a coarse cap array (far fewer points than the design
    grid) still applies the correctly-interpolated value at a peak that
    doesn't land exactly on one of the cap array's own samples."""
    freqs = _log_freqs()
    target_db = _flat_target(freqs)
    measured = _bell(freqs, fc=100.0, q=4.0, gain_db=20.0)
    # A cap that is -1 dB at 20 Hz and -20 dB at 20 kHz, linear in this
    # array's own (non-design) domain -- interpolated onto `freqs` at
    # whatever frequency the greedy loop actually proposes.
    coarse_freqs = np.array([20.0, 20000.0])
    coarse_cap = np.array([-1.0, -20.0])
    cap_on_design_grid = np.interp(freqs, coarse_freqs, coarse_cap)
    peqs = peq.design_peq(
        measured, target_db, freqs, max_filters=1, max_cut_db=cap_on_design_grid,
    )
    assert len(peqs) == 1
    expected_cap = float(np.interp(peqs[0].freq, coarse_freqs, coarse_cap))
    assert peqs[0].gain == pytest.approx(expected_cap, abs=1e-6)


def test_max_cut_db_array_shape_mismatch_raises():
    freqs = _log_freqs()
    target_db = _flat_target(freqs)
    measured = _bell(freqs, fc=100.0, q=4.0, gain_db=6.0)
    with pytest.raises(ValueError, match="max_cut_db"):
        peq.design_peq(
            measured, target_db, freqs, max_cut_db=np.array([-10.0, -10.0]),
        )


# ---------- max_boost_db per-bin array ------------------------------------
#
# The room layer's boost ceiling tapers to zero below the correction ceiling
# (jasper.audio_measurement.room_limits.boost_cap_db), so the boost bound is
# per-bin for the same reason max_cut_db is.


def test_max_boost_db_array_of_uniform_scalar_is_byte_identical_to_scalar():
    """A uniform per-bin boost ceiling must produce EXACTLY the scalar
    result, so the array machinery cannot perturb the scalar path."""
    freqs = _log_freqs()
    target_db = _flat_target(freqs)
    measured = -(
        _bell(freqs, fc=45.0, q=4.0, gain_db=10.0)
        + _bell(freqs, fc=120.0, q=3.0, gain_db=9.0)
    )
    scalar_result = peq.design_peq(
        measured, target_db, freqs, max_filters=5, cuts_only=False,
        f_high=400.0, max_boost_db=6.0,
    )
    array_result = peq.design_peq(
        measured, target_db, freqs, max_filters=5, cuts_only=False,
        f_high=400.0, max_boost_db=np.full_like(freqs, 6.0),
    )
    assert len(scalar_result) == len(array_result)
    assert len(scalar_result) >= 1
    for a, b in zip(scalar_result, array_result):
        assert a.freq == b.freq
        assert a.q == b.q
        assert a.gain == b.gain


def test_max_boost_db_array_applies_a_local_cap_not_a_shared_one():
    """Two equal dips, but the per-bin ceiling is tight only around the
    second: the first fills to its natural depth, the second clamps."""
    freqs = _log_freqs()
    target_db = _flat_target(freqs)
    measured = -(
        _bell(freqs, fc=60.0, q=4.0, gain_db=5.0)
        + _bell(freqs, fc=250.0, q=4.0, gain_db=5.0)
    )
    cap = np.full_like(freqs, 6.0)
    cap[np.abs(np.log2(freqs / 250.0)) < 0.3] = 2.0
    peqs = peq.design_peq(
        measured, target_db, freqs, max_filters=5, cuts_only=False,
        f_high=400.0, max_boost_db=cap,
    )
    near_60 = [p for p in peqs if abs(np.log2(p.freq / 60.0)) < 0.2]
    near_250 = [p for p in peqs if abs(np.log2(p.freq / 250.0)) < 0.2]
    assert near_60 and near_250
    assert near_60[0].gain > 3.0  # not locally capped — free to fill the dip
    assert all(p.gain <= 2.0 + 1e-6 for p in near_250)


def test_max_boost_db_array_shape_mismatch_raises():
    freqs = _log_freqs()
    target_db = _flat_target(freqs)
    measured = _bell(freqs, fc=100.0, q=4.0, gain_db=6.0)
    with pytest.raises(ValueError, match="max_boost_db"):
        peq.design_peq(
            measured, target_db, freqs, max_boost_db=np.array([3.0, 3.0]),
        )


def test_predicted_response_zero_for_empty_peqs():
    freqs = _log_freqs()
    pred = peq.predicted_response([], freqs)
    assert pred.shape == freqs.shape
    assert (pred == 0).all()


def test_predicted_response_negates_measured_peak_approximately():
    """If we synthesize a response with a +6 dB peak and run the
    designer, applying its predicted response back should mostly
    cancel the peak (residual within ~2 dB at the peak)."""
    freqs = _log_freqs()
    target_db = _flat_target(freqs)
    measured = _bell(freqs, fc=80.0, q=4.0, gain_db=6.0)
    peqs = peq.design_peq(measured, target_db, freqs)
    pred_shift = peq.predicted_response(peqs, freqs)
    corrected = measured + pred_shift
    # Corrected response should be flatter — peak < 2 dB residual.
    band_mask = (freqs >= 40.0) & (freqs <= 200.0)
    assert float(np.max(np.abs(corrected[band_mask]))) < 2.0


def test_bell_half_gain_width_matches_rbj_q():
    """The model bell's half-gain octave half-width now equals the RBJ
    peaking half-bandwidth asinh(1/(2Q))/ln2, not the old (~1.4x too wide)
    1/Q. Pins the prediction-bell fix; fails on the pre-fix bw = 1/Q form."""
    fc, gain = 80.0, -6.0
    for q in (1.0, 2.0, 4.0):
        bw_oct = math.asinh(1.0 / (2.0 * q)) / math.log(2.0)
        f_half = fc * 2.0 ** bw_oct
        resp = float(peq._bell_response_db(np.array([f_half]), fc, q, gain)[0])
        # Response is exactly half the peak gain at the RBJ half-bandwidth.
        assert abs(resp - gain / 2.0) < 1e-6
        # ...and strictly narrower than the old 1/Q half-width: at the OLD
        # half-width point the new bell has already dropped past half-gain.
        f_half_old = fc * 2.0 ** (1.0 / q)
        resp_old_pt = float(
            peq._bell_response_db(np.array([f_half_old]), fc, q, gain)[0]
        )
        assert abs(resp_old_pt) < abs(gain) / 2.0


def test_design_peq_flattens_a_true_rbj_room():
    """Real validation (NOT self-referential with the model bell): synthesize
    a room from TRUE RBJ peaking responses, design PEQs, realize the chosen
    (freq,q,gain) as RBJ biquads, and confirm the ACTUAL corrected residual
    flattens in-band."""
    freqs = _log_freqs()
    fs = 48000.0
    target_db = _flat_target(freqs)
    measured = (
        _rbj_peaking_db(freqs, 63.0, 4.0, 6.0, fs)
        + _rbj_peaking_db(freqs, 160.0, 5.0, 5.0, fs)
    )
    band = (freqs >= 50.0) & (freqs <= 200.0)
    assert float(np.max(np.abs(measured[band]))) > 4.0  # uncorrected room

    peqs = peq.design_peq(measured, target_db, freqs)
    assert len(peqs) >= 2
    corrected = measured.copy()
    for p in peqs:
        corrected += _rbj_peaking_db(freqs, p.freq, p.q, p.gain, fs)
    assert float(np.max(np.abs(corrected[band]))) < 2.5


@pytest.mark.parametrize("gain_db", [4.0, 6.0, 9.0, 12.0, -9.0])
def test_estimate_q_reads_rbj_q_at_any_gain(gain_db):
    """Q is read at the half-gain width, so a true RBJ bell of Q 2 reads Q 2
    (within 5 %) at every gain, not only at 6 dB."""
    freqs = np.geomspace(20.0, 350.0, 2000)
    resp = _rbj_peaking_db(freqs, 100.0, 2.0, gain_db)
    peak_idx = int(np.argmax(np.abs(resp)))
    q = peq._estimate_q(freqs, resp, peak_idx, q_min=0.1, q_max=50.0)
    assert q == pytest.approx(2.0, rel=0.05)


def test_total_max_boost_zero_when_cuts_only():
    freqs = _log_freqs()
    measured = _bell(freqs, fc=80, q=4, gain_db=6) - _bell(freqs, fc=200, q=4, gain_db=4)
    peqs = peq.design_peq(measured, _flat_target(freqs), freqs)
    assert total_positive_boost_db(peqs) == 0.0


def test_design_peq_validates_lengths():
    import pytest
    freqs = np.linspace(20, 20000, 100)
    measured = np.zeros(100)
    bad_target = np.zeros(50)
    with pytest.raises(ValueError, match="length mismatch"):
        peq.design_peq(measured, bad_target, freqs)
