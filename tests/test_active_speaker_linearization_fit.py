# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from collections import Counter

import math

import numpy as np
import pytest

from jasper.active_speaker.drivers.envelope import (
    DEFAULT_ENVELOPE_GRID_HZ,
    ReasonCode,
    compose_envelope,
)
from jasper.active_speaker.declaration.driver_fields import DRIVER_CLASSES
from jasper.active_speaker.tune.candidate import linearization_filters_by_role
from jasper.active_speaker.drivers.fit import (
    CUT_ONLY_VOCABULARY,
    HF_CONTINUATION_POLICY,
    HF_REALIZATION_TOLERANCE_DB,
    HF_SINGLE_SHELF_SPEND_CAP_DB,
    HF_TAPER_MAX_DB,
    MAX_FILTERS_PER_DRIVER,
    MAX_NORMALIZATION_SPEND_DB,
    PER_FILTER_CUT_CAP_DB,
    _CUT_REDUCTION_EPS_DB,
    ENVELOPE_NONZERO_EPS_DB,
    _HF_TAPER_CORNER_RATIO,
    _HF_TAPER_NYQUIST_HZ,
    _MIN_FILTER_GAIN_DB,
    _PEAKING_Q_MAX,
    _PEAKING_Q_MIN,
    FitVocabulary,
    LinearizationFilter,
    LinearizationFit,
    _HF_MIN_OCCURRENCES,
    _hf_confidence_ceiling_and_knee_hz,
    _boost_exclusion_verdicts,
    _core_or_fallback_mask,
    _lift_stage,
    _power_band_average_db,
    _shelf_stage,
    _solve_band_mask,
    complex_correction_response,
    fit_driver_linearization,
    reduce_cuts_for_lift,
)
from jasper.active_speaker.drivers.envelope import ladder_smooth
from jasper.active_speaker.graph.branch_target import (
    SIGNIFICANT_GAIN_DB,
    STOPBAND_GAIN_MARGIN_OCTAVES,
)
from jasper.active_speaker.graph.branch_chain import (
    branch_headroom_db,
    crossover_response_db,
    radiating_band_hz,
)
from jasper.active_speaker.graph.emit.filters import linearization_slot
from jasper.audio_measurement.response.magnitude import smooth_fractional_octave
from jasper.audio_measurement.response.peq import PEQ, predicted_response
from jasper.audio_measurement.program_analysis.model import DriverResponse
from jasper.platform.biquad import HEADROOM_MARGIN_DB, SHELF_Q, filter_response_db
from jasper.active_speaker.declaration.crossover_section import CrossoverSection

_NATIVE_FREQS_HZ = np.linspace(100.0, 22_000.0, 4096)


def _hf_spend_db(fit: LinearizationFit) -> float:
    """The CD-horn give-back: its backbone Lowshelf's cut, 0 when it did not fire."""
    return -next((f.gain for f in fit.filters if f.biquad_type == "Lowshelf"), 0.0)


def _mic_ceiling_hz(envelope) -> float:
    return _hf_confidence_ceiling_and_knee_hz(
        envelope.freqs_hz, envelope.terms[ReasonCode.LIMITED_BY_MIC_TIER],
    )[0]


def _driver_response(
    role: str,
    magnitude_db: np.ndarray,
    *,
    freqs_hz: np.ndarray = _NATIVE_FREQS_HZ,
    n_repeats: int = 2,
    validity_floor_hz: float | None = 140.0,
) -> DriverResponse:
    """Identical repeats keep the repeatability term out of play: only mic trust,
    class prior and band coverage shape the envelope."""

    def make(m: np.ndarray) -> DriverResponse:
        return DriverResponse(
            role=role, freqs_hz=freqs_hz, magnitude_db=m,
            complex_tf=(10.0 ** (m / 20.0)).astype(complex),
            gating={}, snr=None, validity_floor_hz=validity_floor_hz,
        )

    repeats = tuple(make(magnitude_db) for _ in range(n_repeats))
    return DriverResponse(
        role=role, freqs_hz=freqs_hz, magnitude_db=magnitude_db,
        complex_tf=(10.0 ** (magnitude_db / 20.0)).astype(complex),
        gating={}, snr=None, validity_floor_hz=validity_floor_hz,
        repeat_responses=repeats,
    )


def _bell(freqs_hz: np.ndarray, center_hz: float, height_db: float, width_oct: float) -> np.ndarray:
    return height_db * np.exp(-0.5 * ((np.log2(freqs_hz / center_hz) / width_oct) ** 2))


def _envelope(
    role: str,
    resp: DriverResponse,
    *,
    excited_band_hz: tuple[float, float],
    mic_tier: str = "reference",
    driver_class: str = "unknown",
):
    return compose_envelope(
        role, resp, excited_band_hz=excited_band_hz,
        mic_tier=mic_tier, driver_class=driver_class,
    )


def test_flat_response_yields_no_filters():
    resp = _driver_response("woofer", np.zeros_like(_NATIVE_FREQS_HZ))
    envelope = _envelope("woofer", resp, excited_band_hz=(150.0, 4000.0))
    fit = fit_driver_linearization(resp, envelope)
    assert fit.filters == ()
    assert fit.target_level_db == pytest.approx(0.0, abs=1e-6)
    assert fit.residual_rms_db == pytest.approx(0.0, abs=1e-6)
    assert fit.residual_max_db == pytest.approx(0.0, abs=1e-6)


def test_single_narrow_peak_yields_one_filter():
    db = _bell(_NATIVE_FREQS_HZ, 1000.0, 8.0, 0.15)
    resp = _driver_response("woofer", db)
    envelope = _envelope("woofer", resp, excited_band_hz=(150.0, 4000.0))
    fit = fit_driver_linearization(resp, envelope)
    assert len(fit.filters) == 1
    f = fit.filters[0]
    assert f.biquad_type == "Peaking"
    assert f.freq == pytest.approx(1000.0, rel=0.05)
    assert f.gain < 0.0
    assert fit.residual_max_db < 8.0


def test_cd_horn_two_bump_shape_yields_multiple_peaking_filters_no_shelf():
    """A rise THEN a fall, the shape of a real compression-driver capture: no
    single cut-only Highshelf can fit it."""
    db = _bell(_NATIVE_FREQS_HZ, 2500.0, 6.0, 0.2) + _bell(_NATIVE_FREQS_HZ, 6000.0, 5.0, 0.2)
    resp = _driver_response("tweeter", db)
    envelope = _envelope("tweeter", resp, excited_band_hz=(2000.0, 8000.0))
    fit = fit_driver_linearization(resp, envelope)
    assert len(fit.filters) >= 2
    assert all(f.biquad_type == "Peaking" for f in fit.filters)
    assert all(f.gain <= 0.0 for f in fit.filters)
    assert fit.residual_max_db < 6.0


def test_monotonic_rising_slope_triggers_highshelf():
    """The rise spans nearly the whole fit band: long flat shoulders would dilute
    the slope below the gate."""
    rise_lo, rise_hi, rise_db = 1300.0, 6200.0, 10.0
    frac = np.log2(np.clip(_NATIVE_FREQS_HZ, rise_lo, rise_hi) / rise_lo) / np.log2(rise_hi / rise_lo)
    db = np.where(_NATIVE_FREQS_HZ < rise_lo, 0.0, np.where(_NATIVE_FREQS_HZ > rise_hi, rise_db, rise_db * frac))
    resp = _driver_response("tweeter", db)
    envelope = _envelope("tweeter", resp, excited_band_hz=(1000.0, 6500.0), mic_tier="phone")
    fit = fit_driver_linearization(resp, envelope)
    shelves = [f for f in fit.filters if f.biquad_type == "Highshelf"]
    assert len(shelves) == 1
    shelf = shelves[0]
    assert shelf.gain < 0.0
    assert shelf.freq == pytest.approx(fit.fit_band_hz[1], rel=1e-6)
    assert shelf.q == pytest.approx(1.0 / np.sqrt(2.0))
    assert fit.residual_rms_db < 2.0


def test_envelope_zero_bins_never_get_filters():
    db = _bell(_NATIVE_FREQS_HZ, 10_000.0, 20.0, 0.1)
    resp = _driver_response("woofer", db)
    envelope = _envelope("woofer", resp, excited_band_hz=(150.0, 4000.0))
    fit = fit_driver_linearization(resp, envelope)
    for f in fit.filters:
        assert f.freq < 4000.0, f"filter placed outside the excited band: {f}"
    assert fit.filters == ()


def test_per_bin_caps_respected_in_a_tapering_region():
    center_hz = 7000.0
    db = _bell(_NATIVE_FREQS_HZ, center_hz, 15.0, 0.15)
    resp = _driver_response("tweeter", db)
    envelope = _envelope("tweeter", resp, excited_band_hz=(300.0, 9000.0), mic_tier="phone")
    grid = envelope.freqs_hz
    idx = int(np.argmin(np.abs(grid - center_hz)))
    local_cap_db = float(envelope.allowed_depth_db[idx])
    assert 0.0 < local_cap_db < PER_FILTER_CUT_CAP_DB, "fixture must land inside the taper, not the core"

    fit = fit_driver_linearization(resp, envelope)
    near = [f for f in fit.filters if abs(f.freq - center_hz) < 500.0]
    assert near, "expected at least one filter near the tapered peak"
    for f in near:
        local_allowed = float(np.interp(f.freq, grid, envelope.allowed_depth_db))
        assert -f.gain <= local_allowed + 1e-6, (
            f"filter {f} cut past the local envelope cap {local_allowed}"
        )
    assert all(-f.gain < 12.0 for f in near)


def test_cut_only_invariant_holds_across_peaks_and_dips():
    db = _bell(_NATIVE_FREQS_HZ, 800.0, 8.0, 0.15) + _bell(_NATIVE_FREQS_HZ, 2000.0, -8.0, 0.15)
    resp = _driver_response("woofer", db)
    envelope = _envelope("woofer", resp, excited_band_hz=(150.0, 4000.0))
    fit = fit_driver_linearization(resp, envelope)
    assert fit.filters, "expected the 800 Hz peak to attract at least one filter"
    assert all(f.gain <= 0.0 for f in fit.filters)
    assert not any(abs(f.freq - 2000.0) < 200.0 for f in fit.filters)


def test_adaptive_band_trim_pulls_edge_in_from_a_steep_rolloff():
    """The shape of a real woofer capture: flat, then its own steep rolloff."""
    db = np.where(
        _NATIVE_FREQS_HZ < 1500.0, 0.0,
        np.where(
            _NATIVE_FREQS_HZ < 3000.0,
            -40.0 * (np.log2(np.clip(_NATIVE_FREQS_HZ, 1500.0, 3000.0) / 1500.0) / np.log2(2.0)),
            -40.0,
        ),
    )
    resp = _driver_response("woofer", db)
    envelope = _envelope("woofer", resp, excited_band_hz=(150.0, 4000.0))
    fit = fit_driver_linearization(resp, envelope)
    assert fit.fit_band_hz[1] < 3000.0, (
        f"expected the trim to pull the high edge in below 3000 Hz, got {fit.fit_band_hz}"
    )
    assert fit.fit_band_hz[0] == pytest.approx(150.0, rel=0.05)


def test_empty_envelope_returns_degenerate_no_op_fit():
    """With no in-capture repeats the repeatability limit sets the allowed depth
    to zero everywhere."""
    db = _bell(_NATIVE_FREQS_HZ, 1000.0, 10.0, 0.15)
    resp = _driver_response("woofer", db, n_repeats=0)
    assert resp.repeat_responses == ()
    envelope = _envelope("woofer", resp, excited_band_hz=(150.0, 4000.0))
    assert np.all(envelope.allowed_depth_db == 0.0)
    fit = fit_driver_linearization(resp, envelope)
    assert fit.filters == ()
    assert fit.fit_band_hz == (0.0, 0.0)
    assert fit.residual_rms_db == 0.0
    assert fit.residual_max_db == 0.0


def test_normalization_budget_clamps_shelf_gain():
    grid = np.geomspace(1000.0, 4000.0, 200)
    slope_db_per_oct = 5.0
    smoothed = slope_db_per_oct * np.log2(grid / 1000.0)
    band_mask = np.ones_like(grid, dtype=bool)
    target = 0.0
    total_drop_db = 10.0  # the ramp's own value at 4 kHz

    # 6 dB left is below the total drop and the per-filter cap, so only the
    # budget binds.
    remaining_target_db = 6.0
    plateau_spent = MAX_NORMALIZATION_SPEND_DB - remaining_target_db
    assert remaining_target_db < min(total_drop_db, PER_FILTER_CUT_CAP_DB)
    shelf_budget_bound = _shelf_stage(
        grid, smoothed, band_mask, 1000.0, 4000.0, target, plateau_spent,
    )
    assert shelf_budget_bound is not None
    assert shelf_budget_bound.gain == pytest.approx(-remaining_target_db)

    remaining_smaller_db = 2.0
    plateau_spent_more = MAX_NORMALIZATION_SPEND_DB - remaining_smaller_db
    shelf_partial = _shelf_stage(
        grid, smoothed, band_mask, 1000.0, 4000.0, target, plateau_spent_more,
    )
    assert shelf_partial is not None
    assert shelf_partial.gain == pytest.approx(-remaining_smaller_db)

    shelf_exhausted = _shelf_stage(
        grid, smoothed, band_mask, 1000.0, 4000.0, target,
        MAX_NORMALIZATION_SPEND_DB + 0.5,
    )
    assert shelf_exhausted is None


def test_normalization_budget_never_lets_shelf_exceed_per_filter_cut_cap():
    """A plateau below target leaves 28 dB of budget, more than the per-filter
    cap, so only the cap binds."""
    grid = np.geomspace(1000.0, 4000.0, 200)
    smoothed = 20.0 * np.log2(grid / 1000.0)
    band_mask = np.ones_like(grid, dtype=bool)
    shelf = _shelf_stage(grid, smoothed, band_mask, 1000.0, 4000.0, 0.0, -10.0)
    assert shelf is not None
    assert shelf.gain == pytest.approx(-PER_FILTER_CUT_CAP_DB)


def test_falling_slope_never_fires_a_shelf():
    """A falling slope needs a boost, and the shelf only cuts."""
    grid = np.geomspace(1000.0, 4000.0, 200)
    smoothed = -8.0 * np.log2(grid / 1000.0)
    band_mask = np.ones_like(grid, dtype=bool)
    shelf = _shelf_stage(grid, smoothed, band_mask, 1000.0, 4000.0, -8.0, 0.0)
    assert shelf is None


def test_linearization_fit_to_dict_is_json_safe():
    fit = LinearizationFit(
        role="tweeter",
        filters=(
            LinearizationFilter(biquad_type="Highshelf", freq=6000.0, q=0.707, gain=-2.0),
            LinearizationFilter(biquad_type="Peaking", freq=2000.0, q=2.0, gain=-3.5),
        ),
        fit_band_hz=(1000.0, 8000.0),
        target_level_db=-1.5,
        residual_rms_db=0.8,
        residual_max_db=1.9,
        reason_summary={"1000": ReasonCode.FITTED.value, "8000": ReasonCode.LIMITED_BY_MIC_TIER.value},
        mic_tier="reference",
        driver_class="unknown",
        n_repeats=2,
    )
    data = fit.to_dict()
    assert isinstance(data["filters"], list)
    assert all(isinstance(x, dict) for x in data["filters"])
    assert isinstance(data["fit_band_hz"], list)
    for value in data["filters"][0].values():
        assert type(value) in (str, float, int)
    assert type(data["target_level_db"]) is float
    assert type(data["n_repeats"]) is int


def test_reason_summary_values_are_plain_strings_not_enum_members():
    """The candidate artifact's JSON freeze refuses a StrEnum member: each value
    must be exactly ``str``."""
    resp = _driver_response("woofer", np.zeros_like(_NATIVE_FREQS_HZ))
    envelope = _envelope("woofer", resp, excited_band_hz=(150.0, 4000.0))
    fit = fit_driver_linearization(resp, envelope)
    assert fit.reason_summary
    for value in fit.reason_summary.values():
        assert type(value) is str


def test_complex_correction_response_magnitude_matches_filter_response_db():
    q_shelf = 1.0 / np.sqrt(2.0)
    filters = (
        LinearizationFilter(biquad_type="Peaking", freq=803.0, q=1.35, gain=-5.57),
        LinearizationFilter(biquad_type="Peaking", freq=4064.0, q=2.0, gain=-2.92),
        LinearizationFilter(biquad_type="Highshelf", freq=6000.0, q=q_shelf, gain=-3.0),
    )
    freqs = np.geomspace(30.0, 20000.0, 512)
    H = complex_correction_response(filters, freqs)
    mag_db = np.zeros_like(freqs)
    for f in filters:
        mag_db = mag_db + np.asarray(filter_response_db(f, freqs))
    np.testing.assert_allclose(np.abs(H), 10.0 ** (mag_db / 20.0), atol=1e-6, rtol=0)


def test_complex_correction_response_empty_filters_is_unity():
    """Unity in the linear domain, because callers multiply by it."""
    freqs = np.array([100.0, 1000.0, 10000.0])
    H = complex_correction_response((), freqs)
    np.testing.assert_allclose(H, np.ones_like(freqs, dtype=np.complex128))


def test_complex_correction_response_carries_minimum_phase():
    """A zero-phase model would return phase 0 everywhere."""
    filters = (LinearizationFilter(biquad_type="Peaking", freq=1000.0, q=1.0, gain=-6.0),)
    freqs = np.array([500.0, 1000.0, 2000.0])
    H = complex_correction_response(filters, freqs)
    assert abs(np.angle(H[1])) < 1e-9
    assert abs(np.degrees(np.angle(H[0]))) > 5.0
    assert abs(np.degrees(np.angle(H[2]))) > 5.0


def test_complex_correction_response_phase_sensitivity_two_branch_sum():
    """A magnitude-only correction mispredicts the branch sum near the crossover (#1667)."""
    from jasper.audio_measurement.program_analysis.response import predicted_branch_sum

    fc = 2000.0
    freqs = np.geomspace(500.0, 8000.0, 4096)
    s = 1j * (freqs / fc)
    bw2 = 1.0 / (1.0 + np.sqrt(2.0) * s + s * s)
    w_branch = bw2 * bw2                                        # LR4 lowpass (woofer)
    t_branch = (s * s / (1.0 + np.sqrt(2.0) * s + s * s)) ** 2  # LR4 highpass (tweeter)
    sign = -1  # inverted polarity: the branches null at Fc

    # The skirt of this correction reaches the crossover, so its phase moves the sum.
    corr = (LinearizationFilter(biquad_type="Peaking", freq=1600.0, q=1.5, gain=-6.0),)
    H_complex = complex_correction_response(corr, freqs)
    mag_db = np.asarray(filter_response_db(corr[0], freqs))
    H_zero_phase = 10.0 ** (mag_db / 20.0)

    to_db = lambda z: 20.0 * np.log10(np.maximum(np.abs(z), 1e-12))
    # The emitted graph applies the complex correction, so this sum is the truth.
    true_db = to_db(predicted_branch_sum(w_branch * H_complex, t_branch, 0.0, 0.0, sign))
    zero_phase_db = to_db(predicted_branch_sum(w_branch * H_zero_phase, t_branch, 0.0, 0.0, sign))

    # Skip the crossover's own deep null: every model is hypersensitive there.
    band = (freqs >= fc / 2.0) & (freqs <= fc * 2.0)
    keep = band & (true_db >= np.median(true_db[band]) - 12.0)
    error = (zero_phase_db - true_db)[keep]
    zero_phase_err = float(np.max(np.abs(error - np.mean(error))))
    assert zero_phase_err > 1.0, f"zero-phase should mispredict by >1 dB, got {zero_phase_err}"


def test_ladder_smooth_matches_hand_rolled_reference():
    grid = DEFAULT_ENVELOPE_GRID_HZ
    magnitude = np.linspace(-3.0, 3.0, grid.size)
    fine = smooth_fractional_octave(grid, magnitude, fraction=6)
    mid = smooth_fractional_octave(grid, magnitude, fraction=3)
    coarse = smooth_fractional_octave(grid, magnitude, fraction=2)
    expected = np.where(grid < 4_000.0, fine, np.where(grid < 10_000.0, mid, coarse))
    np.testing.assert_array_equal(ladder_smooth(grid, magnitude), expected)


def test_reported_residual_grades_the_realized_biquad_not_the_lorentzian():
    """The reported numbers grade the curve that the graph emits, not the
    Lorentzian model of it."""
    db = (
        _bell(_NATIVE_FREQS_HZ, 3000.0, 6.0, 0.12)
        + _bell(_NATIVE_FREQS_HZ, 6000.0, 6.0, 0.12)
        + _bell(_NATIVE_FREQS_HZ, 11000.0, 7.0, 0.12)
        + _bell(_NATIVE_FREQS_HZ, 17000.0, 8.0, 0.12)
    )
    resp = _driver_response("tweeter", db)
    envelope = _envelope(
        "tweeter", resp, excited_band_hz=(2000.0, 20000.0), driver_class="unknown",
    )
    fit = fit_driver_linearization(resp, envelope)

    assert fit.fit_band_hz != (0.0, 0.0)
    assert fit.filters, "fixture must place filters for the evaluators to differ"
    assert all(f.biquad_type == "Peaking" for f in fit.filters), (
        "this fixture is the peaking path; a shelf would fold in exactly and "
        "dilute what the test is pinning"
    )
    grid_hz = envelope.freqs_hz
    smoothed_db = ladder_smooth(
        grid_hz, np.interp(grid_hz, resp.freqs_hz, resp.magnitude_db)
    )
    exact_db = smoothed_db + 20.0 * np.log10(
        np.maximum(np.abs(complex_correction_response(fit.filters, grid_hz)), 1e-12)
    )
    lorentzian_db = smoothed_db + predicted_response(
        [PEQ(freq=f.freq, q=f.q, gain=f.gain) for f in fit.filters], grid_hz
    )
    assert np.max(np.abs(lorentzian_db - exact_db)) > 0.5

    fit_lo_hz, fit_hi_hz = fit.fit_band_hz
    band_mask = (
        (grid_hz >= fit_lo_hz)
        & (grid_hz <= fit_hi_hz)
        & (envelope.allowed_depth_db > ENVELOPE_NONZERO_EPS_DB)
    )
    target_db = fit.target_level_db  # no BranchTarget: a flat target

    def rms_max(curve, mask):
        r = (curve - target_db)[mask]
        return float(np.sqrt(np.mean(r ** 2))), float(np.max(np.abs(r)))

    exact_rms, exact_max = rms_max(exact_db, band_mask)
    lorentzian_rms, lorentzian_max = rms_max(lorentzian_db, band_mask)

    assert fit.residual_rms_db == pytest.approx(exact_rms, abs=1e-9)
    assert fit.residual_max_db == pytest.approx(exact_max, abs=1e-9)
    assert abs(lorentzian_rms - exact_rms) > 0.05
    assert abs(lorentzian_max - exact_max) > 0.05

    # The published core-band give-back follows the same rule.
    level_mask = _core_or_fallback_mask(
        envelope, envelope.allowed_depth_db > ENVELOPE_NONZERO_EPS_DB,
    )
    exact_giveback = (
        _power_band_average_db(smoothed_db, level_mask)
        - _power_band_average_db(exact_db, level_mask)
    )
    lorentzian_giveback = (
        _power_band_average_db(smoothed_db, level_mask)
        - _power_band_average_db(lorentzian_db, level_mask)
    )
    assert fit.correction_giveback_db == pytest.approx(exact_giveback, abs=1e-9)
    assert abs(lorentzian_giveback - exact_giveback) > 0.05


def test_every_stage_combination_reports_the_realized_cascades_residual():
    fixtures = (
        ("woofer", (150.0, 4000.0), _bell(_NATIVE_FREQS_HZ, 1000.0, 8.0, 0.15)),
        ("woofer", (150.0, 4000.0),
         _bell(_NATIVE_FREQS_HZ, 400.0, 6.0, 0.2)
         + _bell(_NATIVE_FREQS_HZ, 1800.0, 7.0, 0.18)),
        ("tweeter", (2000.0, 20000.0),
         _bell(_NATIVE_FREQS_HZ, 3000.0, 6.0, 0.12)
         + _bell(_NATIVE_FREQS_HZ, 11000.0, 7.0, 0.12)),
        # A downward-sloping tweeter: reaches the CD-horn and lift stages.
        ("tweeter", (2000.0, 20000.0),
         -6.0 * np.log2(_NATIVE_FREQS_HZ / 2000.0)),
    )
    boost = FitVocabulary(allow_boost=True)
    graded = 0
    for role, band, db in fixtures:
        resp = _driver_response(role, db)
        envelope = _envelope(role, resp, excited_band_hz=band, driver_class="unknown")
        for vocabulary in (CUT_ONLY_VOCABULARY, boost):
            fit = fit_driver_linearization(
                resp, envelope, vocabulary=vocabulary,
            )
            for f in fit.filters:
                assert f.biquad_type in {"Peaking", "Highshelf", "Lowshelf"}
            if not fit.filters or fit.fit_band_hz == (0.0, 0.0):
                continue
            grid_hz = envelope.freqs_hz
            smoothed_db = ladder_smooth(
                grid_hz, np.interp(grid_hz, resp.freqs_hz, resp.magnitude_db)
            )
            exact_db = smoothed_db + 20.0 * np.log10(
                np.maximum(
                    np.abs(complex_correction_response(fit.filters, grid_hz)), 1e-12,
                )
            )
            lo, hi = fit.fit_band_hz
            mask = (
                (grid_hz >= lo) & (grid_hz <= hi)
                & (envelope.allowed_depth_db > ENVELOPE_NONZERO_EPS_DB)
            )
            frame_db = fit.target_level_db - _hf_spend_db(fit)
            residual = (exact_db - frame_db)[mask]
            assert fit.residual_rms_db == pytest.approx(
                float(np.sqrt(np.mean(residual ** 2))), abs=1e-9,
            ), f"{role}/{band}/{vocabulary}"
            graded += 1

    # The `continue` above could leave this test with nothing to assert.
    assert graded == 2 * len(fixtures), (
        f"only {graded} of {2 * len(fixtures)} runs placed filters — the "
        "fixtures no longer exercise what this test claims to cover"
    )


def test_empty_fit_has_an_empty_observe_summary():
    db = _bell(_NATIVE_FREQS_HZ, 1000.0, 10.0, 0.15)
    resp = _driver_response("woofer", db, n_repeats=0)
    envelope = _envelope("woofer", resp, excited_band_hz=(150.0, 4000.0))
    assert np.all(envelope.allowed_depth_db == 0.0)
    fit = fit_driver_linearization(resp, envelope)
    assert fit.fit_band_hz == (0.0, 0.0)
    assert fit.observe_octave_summary == {}


def test_observe_octave_summary_keys_match_reason_summary_octave_centers():
    db = _bell(_NATIVE_FREQS_HZ, 1000.0, 8.0, 0.15)
    resp = _driver_response("woofer", db)
    envelope = _envelope("woofer", resp, excited_band_hz=(150.0, 4000.0))
    fit = fit_driver_linearization(resp, envelope)
    assert set(fit.observe_octave_summary) == set(fit.reason_summary)
    assert len(fit.observe_octave_summary) > 0


def test_observe_octave_summary_reaches_above_the_fit_band_top():
    db = _bell(_NATIVE_FREQS_HZ, 1000.0, 8.0, 0.15)
    resp = _driver_response("woofer", db)
    envelope = _envelope("woofer", resp, excited_band_hz=(150.0, 4000.0))
    fit = fit_driver_linearization(resp, envelope)
    observed_hz = {int(k) for k in fit.observe_octave_summary}
    assert any(hz > 2.0 * fit.fit_band_hz[1] for hz in observed_hz)


def test_to_dict_serializes_the_observe_summary():
    db = _bell(_NATIVE_FREQS_HZ, 1000.0, 8.0, 0.15)
    resp = _driver_response("woofer", db)
    envelope = _envelope("woofer", resp, excited_band_hz=(150.0, 4000.0))
    fit = fit_driver_linearization(resp, envelope)
    d = fit.to_dict()
    assert d["observe_octave_summary"] == dict(fit.observe_octave_summary)


def test_linearization_filters_by_role_reduces_rich_shape_to_filter_lists():
    rich = {
        "woofer": {
            "role": "woofer",
            "filters": [{"biquad_type": "Peaking", "freq": 900.0, "q": 3.0, "gain": -1.2}],
            "fit_band_hz": [150.0, 3951.5], "target_level_db": -20.22,
            "residual_rms_db": 0.4, "residual_max_db": 1.1,
            "reason_summary": {"250": "envelope_fitted"},
            "mic_tier": "reference", "driver_class": "unknown", "n_repeats": 2,
        },
    }
    reduced = linearization_filters_by_role(rich)
    assert reduced == {
        "woofer": [{"biquad_type": "Peaking", "freq": 900.0, "q": 3.0, "gain": -1.2}],
    }


def test_linearization_filters_by_role_empty_input_is_empty_output():
    assert linearization_filters_by_role({}) == {}
    assert linearization_filters_by_role(None) == {}  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "malformed",
    [
        {"woofer": "not-a-mapping"},
        {"woofer": {"filters": "not-a-list"}},
        {"woofer": {"no_filters_key": True}},
        {"woofer": None},
    ],
)
def test_linearization_filters_by_role_drops_malformed_role_entries(malformed):
    """A persisted candidate can be malformed: the reader degrades, it does not raise."""
    assert linearization_filters_by_role(malformed) == {}


def test_linearization_filters_by_role_drops_non_mapping_filter_entries():
    rich = {"woofer": {"filters": ["not-a-mapping", {"biquad_type": "Peaking"}]}}
    reduced = linearization_filters_by_role(rich)
    assert reduced == {"woofer": [{"biquad_type": "Peaking"}]}


def test_linearization_filters_by_role_on_already_reduced_shape_is_empty():
    already_reduced = {
        "woofer": [{"biquad_type": "Peaking", "freq": 900.0, "q": 3.0, "gain": -1.2}],
    }
    assert linearization_filters_by_role(already_reduced) == {}


def test_hf_min_occurrences_matches_flow_paired_gate():
    """LOCKSTEP pin: the fit engine and the conductor must agree on the N>=3
    paired gate."""
    from jasper.active_speaker.drivers.branch_fit import LINEARIZATION_MIN_PAIRED_OCCURRENCES
    assert _HF_MIN_OCCURRENCES == LINEARIZATION_MIN_PAIRED_OCCURRENCES


def test_core_falls_back_to_full_envelope_mask_when_core_is_empty():
    """A taper that starts below the grid floor leaves no core, and an empty mask
    would crash the median and max."""
    resp = _driver_response("tweeter", np.zeros_like(_NATIVE_FREQS_HZ))
    envelope = _envelope(
        "tweeter", resp, excited_band_hz=(150.0, 20000.0),
        mic_tier="phone", driver_class="compression_horn",
    )
    envelope_mask = envelope.allowed_depth_db > 0.05
    assert envelope_mask.any()
    core = _core_or_fallback_mask(envelope, envelope_mask)
    assert core.any()


def test_woofer_within_class_and_tier_full_to_has_a_full_width_core():
    """The whole band is below every full_to breakpoint, so the core IS the
    envelope: _adaptive_band_trim must not seed from the core's extremes."""
    resp = _driver_response("woofer", np.zeros_like(_NATIVE_FREQS_HZ))
    envelope = _envelope(
        "woofer", resp, excited_band_hz=(150.0, 4000.0),
        mic_tier="reference", driver_class="unknown",
    )
    envelope_mask = envelope.allowed_depth_db > 0.05
    core = _core_or_fallback_mask(envelope, envelope_mask)
    assert np.array_equal(core, envelope_mask)


# A compression driver on a horn: the constant-directivity top-octave rolloff,
# relative to the trusted 4-8 kHz band.
_CD_HORN_ANCHOR_HZ = np.array(
    [2000.0, 4000.0, 8000.0, 10000.0, 12000.0, 14000.0, 16000.0, 18000.0, 20000.0]
)
_CD_HORN_ANCHOR_DB = np.array([0.0, 0.0, 0.0, -2.5, -5.8, -8.6, -11.5, -13.5, -15.0])
# Shape of a live JTS3 capture. Its deficit exceeds PER_FILTER_CUT_CAP_DB, so it
# exercises the Lowshelf clamp and the peaking-residual path.
_CD_HORN_LIVE_ANCHOR_DB = np.array([0.0, 0.0, 0.0, -3.2, -7.4, -11.0, -14.3, -16.0, -17.0])


def _cd_horn_db(freqs_hz: np.ndarray, anchor_db: np.ndarray = _CD_HORN_ANCHOR_DB) -> np.ndarray:
    return np.interp(np.log2(freqs_hz), np.log2(_CD_HORN_ANCHOR_HZ), anchor_db)


def _tweeter_response(magnitude_db, *, repeat_mags=None, role="tweeter", freqs_hz=_NATIVE_FREQS_HZ):
    """``repeat_mags=None`` gives two identical repeats, which pass the agreement gate."""
    def mk(m):
        return DriverResponse(
            role=role, freqs_hz=freqs_hz, magnitude_db=m,
            complex_tf=(10.0 ** (m / 20.0)).astype(complex),
            gating={}, snr=None, validity_floor_hz=140.0,
        )

    if repeat_mags is None:
        repeat_mags = [magnitude_db, magnitude_db]
    return DriverResponse(
        role=role, freqs_hz=freqs_hz, magnitude_db=magnitude_db,
        complex_tf=(10.0 ** (magnitude_db / 20.0)).astype(complex),
        gating={}, snr=None, validity_floor_hz=140.0,
        repeat_responses=tuple(mk(m) for m in repeat_mags),
    )


def _cd_horn_fit(driver_class="compression_horn", *, anchor_db=_CD_HORN_ANCHOR_DB, role="tweeter", repeat_mags=None):
    mag = _cd_horn_db(_NATIVE_FREQS_HZ, anchor_db)
    resp = _tweeter_response(mag, repeat_mags=repeat_mags, role=role)
    envelope = compose_envelope(
        role, resp, excited_band_hz=(2000.0, 20000.0),
        mic_tier="reference", driver_class=driver_class,
    )
    return fit_driver_linearization(resp, envelope)


def test_cd_horn_falling_top_octave_fires_lowshelf_give_back():
    fit = _cd_horn_fit("compression_horn")
    assert fit.filters[0].biquad_type == "Lowshelf"
    assert all(f.gain <= 0.0 for f in fit.filters)
    assert _hf_spend_db(fit) == pytest.approx(HF_SINGLE_SHELF_SPEND_CAP_DB)
    assert fit.residual_max_db < HF_REALIZATION_TOLERANCE_DB


def test_cd_horn_realized_cascade_tracks_cut_target_within_tolerance():
    """The emitted filters, applied to the smoothed curve, are flat in the
    give-back frame (target - spend) across the trusted band."""
    mag = _cd_horn_db(_NATIVE_FREQS_HZ)
    resp = _tweeter_response(mag)
    envelope = compose_envelope(
        "tweeter", resp, excited_band_hz=(2000.0, 20000.0),
        mic_tier="reference", driver_class="compression_horn",
    )
    fit = fit_driver_linearization(resp, envelope)
    assert _hf_spend_db(fit) > 0.0
    grid = envelope.freqs_hz
    smoothed = ladder_smooth(grid, np.interp(grid, resp.freqs_hz, resp.magnitude_db))
    realized = 20.0 * np.log10(
        np.abs(complex_correction_response(fit.filters, grid))
    )
    working = smoothed + realized
    frame_target = fit.target_level_db - _hf_spend_db(fit)
    # This grades the raw curve plus the whole cascade, not the stage's own gate
    # (HF_REALIZATION_TOLERANCE_DB). The residual grows to about 2.93 dB at the
    # 20 kHz ceiling.
    band = (grid >= 4000.0) & (grid <= _mic_ceiling_hz(envelope))
    assert float(np.max(np.abs(working - frame_target)[band])) < 3.5


def _giveback_fixture_family() -> dict[str, LinearizationFit]:
    bumped_horn = _cd_horn_db(_NATIVE_FREQS_HZ) + _bell(_NATIVE_FREQS_HZ, 3000.0, 9.0, 0.12)
    bumped_horn_resp = _tweeter_response(bumped_horn)
    bumped_woofer = _driver_response("woofer", _bell(_NATIVE_FREQS_HZ, 900.0, 8.0, 0.15))
    flat_woofer = _driver_response("woofer", np.zeros_like(_NATIVE_FREQS_HZ))
    return {
        "canonical": _cd_horn_fit("compression_horn"),
        "live-rig": _cd_horn_fit("compression_horn", anchor_db=_CD_HORN_LIVE_ANCHOR_DB),
        "budget-bound": fit_driver_linearization(
            bumped_horn_resp,
            compose_envelope(
                "tweeter", bumped_horn_resp, excited_band_hz=(2000.0, 20000.0),
                mic_tier="reference", driver_class="compression_horn",
            ),
        ),
        "flattening-cuts-only": fit_driver_linearization(
            bumped_woofer,
            _envelope("woofer", bumped_woofer, excited_band_hz=(150.0, 4000.0)),
        ),
        "flat": fit_driver_linearization(
            flat_woofer,
            _envelope("woofer", flat_woofer, excited_band_hz=(150.0, 4000.0)),
        ),
    }


@pytest.mark.parametrize("row,expected", [
    ("canonical", (11.000, 10.735, 3)),
    ("live-rig", (11.000, 10.683, 3)),
    ("budget-bound", (9.867, 11.922, 6)),
    ("flattening-cuts-only", (0.000, 1.444, 1)),
    ("flat", (0.000, 0.000, 0)),
])
def test_correction_giveback_fixture_family(row, expected):
    fit = _giveback_fixture_family()[row]
    assert (_hf_spend_db(fit), fit.correction_giveback_db,
            len(fit.filters)) == pytest.approx(expected, abs=5e-4)


def test_correction_giveback_is_zero_without_filters_and_positive_with_them():
    """Flattening cuts alone also report a give-back, so the flow has an
    audible-band number for both branches."""
    family = _giveback_fixture_family()
    flat_fit = family["flat"]
    assert flat_fit.filters == ()
    assert flat_fit.correction_giveback_db == 0.0

    woofer_fit = family["flattening-cuts-only"]
    assert woofer_fit.filters
    assert _hf_spend_db(woofer_fit) == 0.0  # CD-horn stage never ran
    assert woofer_fit.correction_giveback_db > 0.0


def test_cd_horn_deep_deficit_is_bounded_by_the_single_shelf_cap():
    """A 16 dB deficit at the 20 kHz ceiling (the 16 kHz anchor is only 14.3 dB): the
    single-shelf cap bounds the spend, and the stage still fires."""
    fit = _cd_horn_fit("compression_horn", anchor_db=_CD_HORN_LIVE_ANCHOR_DB)
    assert _hf_spend_db(fit) == pytest.approx(HF_SINGLE_SHELF_SPEND_CAP_DB)
    assert HF_SINGLE_SHELF_SPEND_CAP_DB < PER_FILTER_CUT_CAP_DB
    assert HF_SINGLE_SHELF_SPEND_CAP_DB < MAX_NORMALIZATION_SPEND_DB
    assert all(f.gain >= -PER_FILTER_CUT_CAP_DB - 1e-6 for f in fit.filters)
    assert fit.filters[0].biquad_type == "Lowshelf"
    assert fit.filters[0].gain == pytest.approx(-HF_SINGLE_SHELF_SPEND_CAP_DB)
    assert all(f.gain <= 0.0 for f in fit.filters)
    assert len(fit.filters) <= MAX_FILTERS_PER_DRIVER
    assert fit.correction_giveback_db == pytest.approx(_hf_spend_db(fit), abs=1.0)


def test_single_shelf_cap_binds_in_the_spend_min_chain():
    deep = np.array([0.0, 0.0, 0.0, -4.5, -10.5, -15.5, -20.0, -22.0, -23.0])
    fit = _cd_horn_fit("compression_horn", anchor_db=deep)
    assert _hf_spend_db(fit) == pytest.approx(HF_SINGLE_SHELF_SPEND_CAP_DB)


def test_cd_horn_disagreeing_repeats_suppress_the_stage():
    """The agreement limit is 2 dB over [10 kHz, ceiling]."""
    mag = _cd_horn_db(_NATIVE_FREQS_HZ)
    disagree = mag + 3.0 * _bell(_NATIVE_FREQS_HZ, 12000.0, 1.0, 0.15)
    fit = _cd_horn_fit("compression_horn", repeat_mags=[mag, disagree])
    assert fit.filters == ()


def test_cd_horn_primary_outlier_is_caught_by_the_agreement_gate():
    """The spread must include the PRIMARY, not only the repeats."""
    primary_mag = _cd_horn_db(
        _NATIVE_FREQS_HZ,
        np.array([0.0, 0.0, 0.0, -2.5, -6.0, -9.0, -12.0, -13.0, -13.5]),
    )
    repeat_mag = _cd_horn_db(
        _NATIVE_FREQS_HZ,
        np.array([0.0, 0.0, 0.0, -1.0, -2.5, -4.0, -5.0, -5.5, -6.0]),
    )
    resp = _tweeter_response(primary_mag, repeat_mags=[repeat_mag, repeat_mag])
    envelope = compose_envelope(
        "tweeter", resp, excited_band_hz=(2000.0, 20000.0),
        mic_tier="reference", driver_class="compression_horn",
    )
    fit = fit_driver_linearization(resp, envelope)
    assert fit.filters == ()


def test_cd_horn_insufficient_occurrences_suppress_the_stage():
    """The gate needs 3 occurrences (primary + repeats); one repeat gives 2."""
    mag = _cd_horn_db(_NATIVE_FREQS_HZ)
    fit = _cd_horn_fit("compression_horn", repeat_mags=[mag])
    assert fit.filters == ()


def test_cd_horn_adds_nothing_when_slots_are_exhausted(monkeypatch):
    """The flattening loop has already spent every filter slot."""
    import jasper.active_speaker.drivers.fit as fit_mod
    from jasper.audio_measurement.response.peq import PEQ
    eight = [
        PEQ(freq=1000.0 + 100.0 * i, q=2.0, gain=-1.0)
        for i in range(MAX_FILTERS_PER_DRIVER)
    ]
    monkeypatch.setattr(fit_mod, "design_peq", lambda *a, **k: eight)
    fit = _cd_horn_fit("compression_horn")
    assert len(fit.filters) == MAX_FILTERS_PER_DRIVER
    assert all(f.biquad_type == "Peaking" for f in fit.filters)


def test_cd_horn_fit_quality_suppresses_when_realization_cannot_track(monkeypatch):
    """Without the peaking residual fit, the Lowshelf alone cannot match the
    corner: the whole stage must go, not ship a wrong shape."""
    import jasper.active_speaker.drivers.fit as fit_mod
    monkeypatch.setattr(fit_mod, "design_peq", lambda *a, **k: [])
    fit = _cd_horn_fit("compression_horn")
    assert fit.filters == ()


def test_cd_horn_sizing_is_class_blind():
    """Two classes with the same continuation policy get the same filters: a
    class decides only what happens above the ceiling."""
    a = _cd_horn_fit("compression_horn")
    b = _cd_horn_fit("soft_dome")
    assert [f.to_dict() for f in a.filters] == [f.to_dict() for f in b.filters]


@pytest.mark.parametrize(
    "mic_tier,designed_corner_fits",
    [("consumer", True), ("reference", False)],
)
def test_cd_horn_taper_corner_is_clamped_below_nyquist_never_skipped(
    mic_tier, designed_corner_fits,
):
    """metal_dome is a "taper" class: a trailing Highshelf cut walks the lift
    back down across the band no mic resolves."""
    resp = _tweeter_response(_cd_horn_db(_NATIVE_FREQS_HZ))
    envelope = compose_envelope(
        "tweeter", resp, excited_band_hz=(2000.0, 20000.0),
        mic_tier=mic_tier, driver_class="metal_dome",
    )
    fit = fit_driver_linearization(resp, envelope)

    assert fit.filters[0].biquad_type == "Lowshelf"
    ceiling_hz = _mic_ceiling_hz(envelope)
    designed_hz = ceiling_hz * _HF_TAPER_CORNER_RATIO
    assert (designed_hz < _HF_TAPER_NYQUIST_HZ) is designed_corner_fits

    taper = fit.filters[-1]
    assert taper.biquad_type == "Highshelf"
    assert taper.gain <= 0.0
    assert taper.gain == pytest.approx(
        -min(_hf_spend_db(fit) / 2.0, HF_TAPER_MAX_DB)
    )
    # Below the ceiling the shelf's transition would land inside the graded band;
    # at or above Nyquist the emitter refuses the filter.
    assert ceiling_hz < taper.freq < _HF_TAPER_NYQUIST_HZ
    if designed_corner_fits:
        assert taper.freq == pytest.approx(ceiling_hz * 1.25)
    # An RBJ shelf collapses toward a pass-through as its corner nears Nyquist,
    # so a legal corner does not prove that the shelf does anything.
    above_ceiling_hz = np.geomspace(
        ceiling_hz, _HF_TAPER_NYQUIST_HZ * 0.9999, 400,
    )
    realized_db = 20.0 * np.log10(
        np.abs(complex_correction_response((taper,), above_ceiling_hz))
    )
    assert float(np.mean(realized_db)) <= taper.gain / 2.0
    for f in fit.filters:
        assert f.freq < _HF_TAPER_NYQUIST_HZ


def test_cd_horn_hold_policy_appends_no_shelf():
    """The negative case for the taper test above."""
    hold_fit = _cd_horn_fit("compression_horn")
    assert all(f.biquad_type != "Highshelf" for f in hold_fit.filters)


def test_cd_horn_taper_stays_trailing_when_the_lift_stage_boosts():
    """The taper keeps the emitter's last slot, also when the lift stage adds a boost."""
    freqs = _NATIVE_FREQS_HZ
    magnitude_db = (
        -1.8 * np.clip(np.log2(freqs / 10_000.0), 0.0, None)
        - 4.0 * np.exp(-0.5 * (np.log2(freqs / 3000.0) / 0.12) ** 2)
    )
    resp = _tweeter_response(magnitude_db)
    envelope = compose_envelope(
        "tweeter", resp, excited_band_hz=(2000.0, 20000.0),
        mic_tier="reference", driver_class="metal_dome",
    )
    fit = fit_driver_linearization(
        resp, envelope, vocabulary=FitVocabulary(allow_boost=True),
    )

    entries = [f.to_dict() for f in fit.filters]
    assert any(f.gain > 0.0 for f in fit.filters)  # a lift boost survived
    slots = [linearization_slot(i, len(entries), entries) for i in range(len(entries))]
    assert slots[0] == "shelf"
    assert slots[-1] == "taper"
    assert slots.count("taper") == 1


def test_a_fit_band_above_the_mic_ceiling_gets_no_horn_lift():
    resp = _tweeter_response(_cd_horn_db(_NATIVE_FREQS_HZ))
    envelope = compose_envelope(
        "tweeter", resp, excited_band_hz=(2000.0, 20000.0), mic_tier="consumer",
        driver_class="compression_horn", excluded_bands_hz=((13000.0, 16000.0),),
    )
    fit = fit_driver_linearization(resp, envelope, vocabulary=FitVocabulary(band_hz=(13000.0, 16000.0)))
    assert fit.fit_band_hz[0] > _mic_ceiling_hz(envelope)
    assert _hf_spend_db(fit) == 0.0


def test_cd_horn_continuation_policy_covers_every_driver_class():
    assert set(HF_CONTINUATION_POLICY) == set(DRIVER_CLASSES)
    assert set(HF_CONTINUATION_POLICY.values()) == {"hold", "taper"}


def test_cd_horn_mutually_exclusive_with_rising_highshelf_shelf():
    """A rising response has no top-octave deficit to compensate."""
    rise_lo, rise_hi, rise_db = 2000.0, 16000.0, 12.0
    frac = np.log2(np.clip(_NATIVE_FREQS_HZ, rise_lo, rise_hi) / rise_lo) / np.log2(rise_hi / rise_lo)
    db = np.where(
        _NATIVE_FREQS_HZ < rise_lo, 0.0,
        np.where(_NATIVE_FREQS_HZ > rise_hi, rise_db, rise_db * frac),
    )
    resp = _tweeter_response(db)
    envelope = compose_envelope(
        "tweeter", resp, excited_band_hz=(2000.0, 20000.0),
        mic_tier="reference", driver_class="compression_horn",
    )
    fit = fit_driver_linearization(resp, envelope)
    assert any(f.biquad_type == "Highshelf" for f in fit.filters)
    assert _hf_spend_db(fit) == 0.0


def test_cd_horn_woofer_shape_is_ineligible_and_byte_stable():
    """The woofer's fit band never reaches the confidence ceiling."""
    db = _bell(_NATIVE_FREQS_HZ, 900.0, 8.0, 0.15)
    resp = _driver_response("woofer", db)
    envelope = _envelope("woofer", resp, excited_band_hz=(150.0, 4000.0))
    fit = fit_driver_linearization(resp, envelope)
    assert fit.filters
    assert all(f.biquad_type == "Peaking" for f in fit.filters)


def test_cd_horn_residual_and_observe_are_in_the_give_back_frame():
    fit = _cd_horn_fit("compression_horn")
    assert _hf_spend_db(fit) > 5.0
    # In the original frame the trusted band would read about -spend (< -5).
    assert abs(fit.observe_octave_summary["4000"]) < 3.0
    assert fit.residual_max_db < 3.0
    # target_level_db still reports the ORIGINAL median (0 for a flat core).
    assert fit.target_level_db == pytest.approx(0.0, abs=0.5)


def test_cd_horn_reason_override_above_ceiling_is_beyond_confidence():
    resp = _tweeter_response(_cd_horn_db(_NATIVE_FREQS_HZ))
    envelope = compose_envelope(
        "tweeter", resp, excited_band_hz=(2000.0, 20000.0),
        mic_tier="consumer", driver_class="compression_horn",
    )
    fit = fit_driver_linearization(resp, envelope)
    assert _hf_spend_db(fit) > 0.0
    # 20 kHz is above the consumer tier's ceiling of about 12.1 kHz.
    assert fit.reason_summary["20000"] == ReasonCode.BEYOND_MEASUREMENT_CONFIDENCE.value
    # 8 kHz is below it and keeps its ordinary reason.
    assert fit.reason_summary["8000"] != ReasonCode.BEYOND_MEASUREMENT_CONFIDENCE.value


def test_cd_horn_reference_tier_never_discloses_beyond_confidence_after_ruling():
    """The reference-tier ceiling is the grid's own top edge (20 kHz), so no
    in-grid frequency is above it."""
    fit = _cd_horn_fit("compression_horn")
    assert _hf_spend_db(fit) > 0.0
    assert ReasonCode.BEYOND_MEASUREMENT_CONFIDENCE.value not in set(
        fit.reason_summary.values()
    )


def test_cd_horn_stage_is_role_agnostic():
    fit = _cd_horn_fit("compression_horn", role="supertweeter")
    assert fit.role == "supertweeter"
    assert _hf_spend_db(fit) > 0.0
    assert fit.filters[0].biquad_type == "Lowshelf"


def _dip_response(depth_db: float = 6.0, center_hz: float = 1500.0, width=0.4):
    db = -_bell(_NATIVE_FREQS_HZ, center_hz, depth_db, width)
    resp = _driver_response("woofer", db)
    return resp, _envelope("woofer", resp, excited_band_hz=(150.0, 4000.0))


def test_the_default_vocabulary_is_cut_only():
    """A caller that does not ask for boost never gets one."""
    assert CUT_ONLY_VOCABULARY.allow_boost is False
    resp, envelope = _dip_response()
    default = fit_driver_linearization(resp, envelope)
    explicit = fit_driver_linearization(resp, envelope, vocabulary=CUT_ONLY_VOCABULARY)
    assert default.to_dict() == explicit.to_dict()
    assert all(f.gain <= 0.0 for f in default.filters)


def test_a_boost_vocabulary_fills_a_dip_a_cut_only_fit_cannot():
    resp, envelope = _dip_response(depth_db=6.0)
    cut_only = fit_driver_linearization(resp, envelope)
    boosted = fit_driver_linearization(
        resp, envelope, vocabulary=FitVocabulary(allow_boost=True),
    )
    assert cut_only.filters == ()
    assert any(f.gain > 0.0 for f in boosted.filters)
    assert boosted.residual_max_db < cut_only.residual_max_db - 3.0


def test_a_one_bin_lift_band_adds_no_boost():
    """When the radiating band meets the fit band in one grid bin, the boost
    designer has a zero-width band."""
    resp, envelope = _dip_response(depth_db=6.0, center_hz=150.0)
    grid_hz = envelope.freqs_hz

    def fit(top_bin: int, vocabulary: FitVocabulary) -> LinearizationFit:
        band = (50.0, float(grid_hz[top_bin]) * 1.001)
        return fit_driver_linearization(resp, envelope, vocabulary=vocabulary, radiating_band_hz=band)

    # Premise: one bin wider, the same deficit draws a boost.
    assert any(f.gain > 0.0 for f in fit(1, FitVocabulary(allow_boost=True)).filters)
    one_bin = fit(0, FitVocabulary(allow_boost=True))
    assert isinstance(one_bin, LinearizationFit)
    assert one_bin.filters == fit(0, CUT_ONLY_VOCABULARY).filters


def test_boost_cannot_fill_an_envelope_excluded_band():
    resp, _ = _dip_response(depth_db=8.0)
    blocked = compose_envelope(
        "woofer", resp, excited_band_hz=(150.0, 4000.0),
        mic_tier="reference", driver_class="unknown",
        excluded_bands_hz=((900.0, 2600.0),),
    )
    in_null = (blocked.freqs_hz >= 900.0) & (blocked.freqs_hz <= 2600.0)
    assert not np.any(blocked.allowed_depth_db[in_null] > 0.05)
    fit = fit_driver_linearization(
        resp, blocked, vocabulary=FitVocabulary(allow_boost=True),
    )
    assert all(f.gain <= 0.0 for f in fit.filters)


def test_skirt_spill_into_an_excluded_band_is_kept():
    """The exclusion bounds where a boost is AIMED; it does not ban its skirt (#1967)."""
    resp, envelope = _dip_response(depth_db=8.0, center_hz=1500.0)
    base = fit_driver_linearization(
        resp, envelope, vocabulary=FitVocabulary(allow_boost=True),
    )
    kept = fit_driver_linearization(
        resp, envelope,
        vocabulary=FitVocabulary(
            allow_boost=True, boost_excluded_bands_hz=((900.0, 1000.0),),
        ),
    )
    assert [f for f in base.filters if f.gain > 0.0]
    assert kept.filters == base.filters


def test_a_boost_aimed_at_an_excluded_band_is_dropped_and_its_sibling_kept():
    resp, envelope = _multi_dip_response(
        ((700.0, 12.0, 0.16), (2400.0, 10.0, 0.20)),
    )
    base = fit_driver_linearization(
        resp, envelope, vocabulary=FitVocabulary(allow_boost=True),
    )
    base_boosts = [f for f in base.filters if f.gain > 0.0]
    assert len(base_boosts) == 2

    bounded = fit_driver_linearization(
        resp, envelope,
        vocabulary=FitVocabulary(
            allow_boost=True, boost_excluded_bands_hz=((620.0, 800.0),),
        ),
    )
    kept_boosts = [f for f in bounded.filters if f.gain > 0.0]

    assert len(kept_boosts) == 1
    assert not (Counter(kept_boosts) - Counter(base_boosts))
    assert not (620.0 <= kept_boosts[0].freq <= 800.0)


def test_when_every_boost_is_aimed_the_lift_is_empty():
    resp, envelope = _dip_response(depth_db=8.0, center_hz=1500.0)
    unbounded = fit_driver_linearization(
        resp, envelope, vocabulary=FitVocabulary(allow_boost=True),
    )
    refused = fit_driver_linearization(
        resp, envelope,
        vocabulary=FitVocabulary(
            allow_boost=True, boost_excluded_bands_hz=((1300.0, 1700.0),),
        ),
    )
    assert any(f.gain > 0.0 for f in unbounded.filters)
    assert all(f.gain <= 0.0 for f in refused.filters)

    # The exclusion must not take away cut depth in the same span.
    in_band = (envelope.freqs_hz >= 1300.0) & (envelope.freqs_hz <= 1700.0)
    assert float(np.min(envelope.allowed_depth_db[in_band])) > 0.05


def test_the_action_region_depends_on_q_alone_not_on_how_big_the_boost_is():
    """Why the drop criterion is a ratio to the filter's peak, not an absolute threshold."""
    grid = DEFAULT_ENVELOPE_GRID_HZ

    def action_region_octaves(q, gain_db):
        response_db = 20.0 * np.log10(np.maximum(np.abs(
            complex_correction_response(
                (LinearizationFilter(
                    biquad_type="Peaking", freq=1000.0, q=q, gain=gain_db,
                ),), grid,
            )
        ), 1e-12))
        inside = grid[response_db >= gain_db / 2.0]
        return float(np.log2(inside.max() / inside.min()))

    widths = {}
    for q in (0.5, 1.0, 2.0, 4.0, _PEAKING_Q_MAX):
        at_gain = [action_region_octaves(q, g) for g in (1.0, 6.0, 12.0)]
        assert max(at_gain) - min(at_gain) < 1e-6, (q, at_gain)
        widths[q] = at_gain[0]

    # The span is wide enough that the criterion can tell filters apart.
    assert sorted(widths, key=lambda q: widths[q], reverse=True) == sorted(widths)
    assert widths[0.5] > 2.0 > widths[_PEAKING_Q_MAX]


#: Half-gain reach of a peaking bell, in octaves EITHER SIDE of centre, by Q.
#: It is the drop radius of :func:`_boost_exclusion_verdicts`.
_HALF_GAIN_REACH_OCT = {1.0: 0.68, 0.5: 1.25, 0.3: 1.85}

_Q_FLOOR_CONSEQUENCE = (
    "The #1967 boost-exclusion drop radius IS the emitted bell's half-gain "
    "bandwidth, which depends on Q alone: Q=1.0 reaches +/-0.68 oct, Q=0.5 "
    "+/-1.25 oct, Q=0.3 +/-1.85 oct. Lowering the boost Q floor widens every "
    "drop decision by the same factor and walks the bound back toward the "
    "whole-cascade bluntness round 2 was rejected for (94.4% of multi-dip "
    "fits lost their entire lift). If broader boost bells are genuinely "
    "wanted, re-derive the drop criterion in the SAME change."
)


def test_the_boost_path_pins_its_own_q_floor_instead_of_inheriting_one():
    """``design_peq``'s ``q_min`` is a default argument, not a clamp: a call site
    that omits it inherits another module's default."""
    import jasper.active_speaker.drivers.fit as fit_mod

    captured: list[dict] = []
    real = fit_mod.design_peq

    def _spy(*args, **kwargs):
        captured.append(kwargs)
        return real(*args, **kwargs)

    resp, envelope = _dip_response(depth_db=8.0, center_hz=1500.0)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(fit_mod, "design_peq", _spy)
        fit = fit_driver_linearization(
            resp, envelope, vocabulary=FitVocabulary(allow_boost=True),
        )
    assert [f for f in fit.filters if f.gain > 0.0], "need a boosting fit"

    boost_calls = [k for k in captured if k.get("cuts_only") is False]
    assert boost_calls, "the lift stage never ran"
    for kwargs in boost_calls:
        assert "q_min" in kwargs, (
            "the lift stage must pass q_min EXPLICITLY, not inherit "
            f"design_peq's default. {_Q_FLOOR_CONSEQUENCE}"
        )
        assert kwargs["q_min"] >= 1.0, _Q_FLOOR_CONSEQUENCE


@pytest.mark.parametrize("width_oct", [0.4, 1.0, 1.5])
def test_no_emitted_boost_is_broader_than_the_pinned_q_floor(width_oct):
    """The same invariant on the emitted filters, for a path that reaches
    ``design_peq`` some other way."""
    resp, envelope = _dip_response(
        depth_db=10.0, center_hz=1200.0, width=width_oct,
    )
    fit = fit_driver_linearization(
        resp, envelope, vocabulary=FitVocabulary(allow_boost=True),
    )
    boosts = [f for f in fit.filters if f.gain > 0.0]
    assert boosts, width_oct
    for f in boosts:
        # The LITERAL, not ``_PEAKING_Q_MIN``: a check against the constant that
        # produced the Q would move with it.
        assert f.q >= 1.0, (
            f"boost at {f.freq:.1f} Hz has Q={f.q:.3f} < 1.0. "
            f"{_Q_FLOOR_CONSEQUENCE}"
        )
        assert f.q >= _PEAKING_Q_MIN


def test_the_q_floor_buys_exactly_the_drop_radius_the_criterion_assumes():
    """Derive the reach numbers in ``_PEAKING_Q_MIN``'s comment and in the
    failure message above, so they cannot drift from the filter maths."""
    grid = DEFAULT_ENVELOPE_GRID_HZ

    def reach_octaves(q):
        gain_db = 8.0
        response_db = 20.0 * np.log10(np.maximum(np.abs(
            complex_correction_response((LinearizationFilter(
                biquad_type="Peaking", freq=1000.0, q=q, gain=gain_db,
            ),), grid)
        ), 1e-12))
        inside = grid[response_db >= gain_db / 2.0]
        return float(np.log2(inside.max() / inside.min())) / 2.0

    for q, expected_oct in _HALF_GAIN_REACH_OCT.items():
        assert reach_octaves(q) == pytest.approx(expected_oct, abs=0.02), q

    # A LITERAL: a max() over the table above would fail when someone adds a row,
    # which is not a policy change.
    assert _PEAKING_Q_MIN == 1.0
    assert reach_octaves(_PEAKING_Q_MIN) < reach_octaves(0.5)


def test_a_band_off_the_grid_decides_nothing():
    """An excluded band outside the fit's own grid is no evidence about any filter."""
    grid = DEFAULT_ENVELOPE_GRID_HZ
    boost = LinearizationFilter(
        biquad_type="Peaking", freq=1000.0, q=2.0, gain=8.0,
    )
    assert _boost_exclusion_verdicts([boost], grid, ((30_000.0, 40_000.0),)) == [boost]


def test_the_drop_criterion_is_relative_to_each_filter_s_own_peak():
    grid = DEFAULT_ENVELOPE_GRID_HZ
    small_centred = LinearizationFilter(
        biquad_type="Peaking", freq=950.0, q=2.0, gain=1.0,
    )
    large_nearby = LinearizationFilter(
        biquad_type="Peaking", freq=1485.0, q=1.7, gain=11.67,
    )
    band = ((900.0, 1000.0),)

    assert _boost_exclusion_verdicts([small_centred, large_nearby], grid, band) == [large_nearby]

    # The spill is above SIGNIFICANT_GAIN_DB, the stopband guard's absolute
    # threshold, so that constant cannot serve as this criterion.
    spill_db = 20.0 * np.log10(np.maximum(np.abs(
        complex_correction_response((large_nearby,), grid)
    ), 1e-12))
    in_band = (grid >= 900.0) & (grid <= 1000.0)
    assert float(np.max(spill_db[in_band])) > SIGNIFICANT_GAIN_DB
    assert float(np.max(spill_db[in_band])) < large_nearby.gain / 2.0


# A real JTS3 tweeter boost and the two registered nulls that bracket it, about
# 0.1 octave away on each side: the closest a real session came to the boundary.
PAIR3_BOOST = dict(freq=13148.989835978216, gain=5.82161058125954,
                   q=7.248090600565387)
PAIR3_BRACKETING_NULLS = [
    (10727.760314941406, 12189.674377441406),
    (14039.772033691406, 15388.893127441406),
]


@pytest.mark.parametrize(
    ("q", "expect_dropped"),
    [(PAIR3_BOOST["q"], False), (1.0, True)],
    ids=["session_q_7.25_kept", "counterfactual_q_1_dropped"],
)
def test_the_pair_3_boost_is_decided_by_its_own_reach_not_its_centre(q, expect_dropped):
    grid = np.geomspace(20.0, 24_000.0, 4096)
    boost = LinearizationFilter(
        freq=PAIR3_BOOST["freq"], gain=PAIR3_BOOST["gain"], q=q,
        biquad_type="Peaking",
    )

    kept = _boost_exclusion_verdicts([boost], grid, PAIR3_BRACKETING_NULLS)
    assert bool(kept) is not expect_dropped


def _multi_dip_response(specs, *, excited_band_hz=(150.0, 4000.0)):
    """Several dips: one dip cannot show the monotonicity fault."""
    db = np.zeros_like(_NATIVE_FREQS_HZ)
    for center_hz, depth_db, width_oct in specs:
        db = db - _bell(_NATIVE_FREQS_HZ, center_hz, depth_db, width_oct)
    resp = _driver_response("woofer", db)
    return resp, _envelope("woofer", resp, excited_band_hz=excited_band_hz)


def _realized_boost_db(fit, freqs_hz):
    boosts = tuple(f for f in fit.filters if f.gain > 0.0)
    if not boosts:
        return np.zeros_like(freqs_hz), ()
    return 20.0 * np.log10(np.maximum(
        np.abs(complex_correction_response(boosts, freqs_hz)), 1e-12,
    )), boosts


#: Two shapes that a REQUEST-mask form of the #1967 bound makes non-monotone:
#:
#: * ``unlock``: the base fit is refused WHOLESALE (its realized boost is over the
#:   envelope's allowance); less demand lets the cascade fit, so the bound turns no
#:   boost into +7.85 dB.
#: * ``greedy_relocation``: ``design_peq`` is greedy over the residue, so a
#:   changed residue moves and enlarges filters elsewhere (+3.19 dB).
#:
#: ``unlock`` asks a 30 dB boost limit: under the default 12 dB its scaled
#: demand fits the envelope, so the gate it is named for is not reached.
_NON_MONOTONE_SHAPES = (
    (
        "unlock",
        ((3011.3, 8.04, 0.236), (3265.9, 8.13, 0.416),
         (596.8, 8.86, 0.297), (2888.3, 14.41, 0.144)),
        (1499.8, 4035.1),
        30.0,
    ),
    (
        "greedy_relocation",
        ((482.8, 14.25, 0.346), (2629.5, 15.45, 0.172), (3244.0, 6.15, 0.298)),
        (1488.2, 4839.7),
        None,
    ),
)


@pytest.mark.parametrize(
    "label,specs,excluded,max_boost_db", _NON_MONOTONE_SHAPES,
    ids=[shape[0] for shape in _NON_MONOTONE_SHAPES],
)
def test_the_bound_is_monotone_on_the_shapes_that_break_a_request_mask(
    label, specs, excluded, max_boost_db,
):
    resp, envelope = _multi_dip_response(specs)
    base = fit_driver_linearization(
        resp, envelope, vocabulary=FitVocabulary(allow_boost=True, max_boost_db=max_boost_db),
    )
    bounded = fit_driver_linearization(
        resp, envelope,
        vocabulary=FitVocabulary(
            allow_boost=True, max_boost_db=max_boost_db, boost_excluded_bands_hz=(excluded,),
        ),
    )
    base_db, base_boosts = _realized_boost_db(base, envelope.freqs_hz)
    bounded_db, bounded_boosts = _realized_boost_db(bounded, envelope.freqs_hz)

    # The precondition each shape is named for, and the only check of the
    # envelope's REALIZATION gate. Without it the assertions below are vacuously
    # true when a fit is suppressed.
    assert bool(base_boosts) is (label != "unlock"), label

    assert float(np.max(bounded_db - base_db)) <= 1e-9, label
    # DROP-ONLY: a boost that moved, changed Q or grew is the fault. A Counter,
    # because a set would accept a DUPLICATED filter.
    assert not (Counter(bounded_boosts) - Counter(base_boosts)), label


def test_a_tight_boost_limit_is_met_by_bells_the_designer_would_place():
    """The designer solves the residue scaled into ``max_boost_db``: fewer,
    larger bells, not a full-depth design shrunk below the smallest bell."""
    resp, envelope = _multi_dip_response(((2885.4, 9.70, 0.200), (472.6, 7.98, 0.252), (444.9, 3.63, 0.500)))
    fit = fit_driver_linearization(resp, envelope, vocabulary=FitVocabulary(allow_boost=True, max_boost_db=1.0))
    boosts = [f.gain for f in fit.filters if f.gain > 0.0]
    assert boosts and min(boosts) >= _MIN_FILTER_GAIN_DB


def test_the_bound_is_monotone_across_a_swept_population():
    """A sweep, for a shape that the two cases above do not represent."""
    rng = np.random.default_rng(11)
    worst_rise_db = -np.inf
    for _ in range(120):
        specs = [
            (float(rng.uniform(300.0, 3500.0)),
             float(rng.uniform(3.0, 16.0)),
             float(rng.uniform(0.08, 0.5)))
            for _ in range(int(rng.integers(2, 5)))
        ]
        resp, envelope = _multi_dip_response(specs)
        center = float(rng.uniform(300.0, 3800.0))
        width = float(rng.uniform(1.03, 2.0))
        excluded = (center / width, center * width)

        base = fit_driver_linearization(
            resp, envelope, vocabulary=FitVocabulary(allow_boost=True),
        )
        bounded = fit_driver_linearization(
            resp, envelope,
            vocabulary=FitVocabulary(
                allow_boost=True, boost_excluded_bands_hz=(excluded,),
            ),
        )
        base_db, base_boosts = _realized_boost_db(base, envelope.freqs_hz)
        bounded_db, bounded_boosts = _realized_boost_db(bounded, envelope.freqs_hz)
        worst_rise_db = max(worst_rise_db, float(np.max(bounded_db - base_db)))
        assert not (Counter(bounded_boosts) - Counter(base_boosts)), (specs, excluded)

    # Every boost bell is non-negative at every bin, so removing one can raise the
    # cascade nowhere.
    assert worst_rise_db <= 1e-9


def test_an_empty_boost_exclusion_is_byte_identical_to_no_exclusion():
    """``()`` means "nothing contradicted a boost", not "no evidence was gathered"."""
    resp, envelope = _dip_response(depth_db=8.0)
    assert FitVocabulary(allow_boost=True).boost_excluded_bands_hz == ()
    before = fit_driver_linearization(
        resp, envelope, vocabulary=FitVocabulary(allow_boost=True),
    )
    after = fit_driver_linearization(
        resp, envelope,
        vocabulary=FitVocabulary(allow_boost=True, boost_excluded_bands_hz=()),
    )
    assert before.to_dict() == after.to_dict()


def test_reduce_cuts_for_lift_shrinks_a_cut_instead_of_stacking_a_boost():
    """A shrunk cut spends no filter slot and no headroom."""
    grid = DEFAULT_ENVELOPE_GRID_HZ
    cut = LinearizationFilter(biquad_type="Peaking", freq=1000.0, q=2.0, gain=-6.0)
    wanted = np.full_like(grid, 2.0)
    reduced, delivered = reduce_cuts_for_lift(
        (cut,), wanted, np.full_like(grid, 2.0), grid,
    )
    assert len(reduced) == 1
    assert reduced[0].gain > cut.gain
    assert reduced[0].gain < 0.0
    assert float(np.max(delivered)) == pytest.approx(2.0, abs=0.1)
    assert float(np.max(delivered)) <= 2.0 + _CUT_REDUCTION_EPS_DB


def test_reduce_cuts_refuses_where_the_headroom_forbids_it():
    """Raising the bin of a cut that tames a peak would bring the peak back."""
    grid = DEFAULT_ENVELOPE_GRID_HZ
    cut = LinearizationFilter(biquad_type="Peaking", freq=1000.0, q=2.0, gain=-6.0)
    reduced, delivered = reduce_cuts_for_lift(
        (cut,), np.full_like(grid, 4.0), np.zeros_like(grid), grid,
    )
    assert reduced == (cut,)
    assert float(np.max(delivered)) == 0.0


def test_reduce_cuts_leaves_non_cutting_filters_alone():
    grid = DEFAULT_ENVELOPE_GRID_HZ
    boost = LinearizationFilter(biquad_type="Peaking", freq=1000.0, q=2.0, gain=+3.0)
    reduced, delivered = reduce_cuts_for_lift(
        (boost,), np.full_like(grid, 2.0), np.full_like(grid, 2.0), grid,
    )
    assert reduced == (boost,)
    assert float(np.max(delivered)) == 0.0


def test_reduce_cuts_uses_the_real_evaluator_not_a_linear_gain_model():
    """A shelf's lift is NOT linear in its gain, and a linear model errs in the
    unsafe direction."""
    grid = DEFAULT_ENVELOPE_GRID_HZ
    shelf = LinearizationFilter(
        biquad_type="Lowshelf", freq=4000.0, q=SHELF_Q, gain=-9.0,
    )
    reduced, delivered = reduce_cuts_for_lift(
        (shelf,), np.full_like(grid, 3.0), np.full_like(grid, 3.0), grid,
    )
    before = 20.0 * np.log10(np.abs(complex_correction_response((shelf,), grid)))
    after = 20.0 * np.log10(np.abs(complex_correction_response(reduced, grid)))
    assert np.allclose(delivered, np.maximum(after - before, 0.0), atol=1e-9)


def test_the_lift_stage_does_not_unwind_the_cd_horn_give_back():
    """That Lowshelf is a deliberate level move that the give-back accounts for,
    not a cut the lift stage may reclaim."""
    mag = _cd_horn_db(_NATIVE_FREQS_HZ, _CD_HORN_ANCHOR_DB)
    resp = _tweeter_response(mag, role="tweeter")
    envelope = compose_envelope(
        "tweeter", resp, excited_band_hz=(2000.0, 20000.0),
        mic_tier="reference", driver_class="compression_horn",
    )
    cut_only = fit_driver_linearization(resp, envelope)
    boosted = fit_driver_linearization(
        resp, envelope, vocabulary=FitVocabulary(allow_boost=True),
    )
    assert cut_only.filters == boosted.filters
    assert boosted.correction_giveback_db == pytest.approx(
        cut_only.correction_giveback_db
    )


def test_reduce_cuts_survives_a_production_shaped_headroom_array():
    """The headroom test is per bin over the WHOLE grid, and a biquad's response
    never reaches zero: a 1 kHz cut leaks thousandths of a dB at 20 kHz."""
    grid = DEFAULT_ENVELOPE_GRID_HZ
    cut = LinearizationFilter(biquad_type="Peaking", freq=1000.0, q=2.0, gain=-6.0)
    headroom = np.full_like(grid, 4.0)
    headroom[grid > 15_000.0] = -0.0034  # measured leakage
    reduced, delivered = reduce_cuts_for_lift(
        (cut,), np.full_like(grid, 4.0), headroom, grid,
    )
    assert float(np.max(delivered)) > 1.0, "a sliver of residual must not veto"
    assert reduced[0].gain > cut.gain


def test_reduce_cuts_still_refuses_a_material_overshoot():
    """A headroom an order above the epsilon still forbids the shrink."""
    grid = DEFAULT_ENVELOPE_GRID_HZ
    cut = LinearizationFilter(biquad_type="Peaking", freq=1000.0, q=2.0, gain=-6.0)
    headroom = np.full_like(grid, 4.0)
    headroom[np.argmin(np.abs(grid - 1000.0))] = -1.0
    reduced, delivered = reduce_cuts_for_lift(
        (cut,), np.full_like(grid, 4.0), headroom, grid,
    )
    assert reduced == (cut,)
    assert float(np.max(delivered)) == 0.0


def test_the_cut_reduction_epsilon_is_the_modules_own_materiality_floor():
    import jasper.active_speaker.drivers.fit as fit_mod

    assert _CUT_REDUCTION_EPS_DB == fit_mod.ENVELOPE_NONZERO_EPS_DB
    # Above real biquad leakage, below the smallest gain this module emits.
    assert 0.0034 < _CUT_REDUCTION_EPS_DB < _MIN_FILTER_GAIN_DB


def _two_dip_response(depth_db: float = 3.0):
    """Two separated dips: bells at different centres never reach their combined
    height, so the sum and the realized peak diverge."""
    db = -(
        depth_db * np.exp(-0.5 * ((np.log2(_NATIVE_FREQS_HZ / 700.0) / 0.25) ** 2))
        + depth_db * np.exp(-0.5 * ((np.log2(_NATIVE_FREQS_HZ / 5000.0) / 0.25) ** 2))
    )
    resp = _driver_response("woofer", db)
    return resp, _envelope("woofer", resp, excited_band_hz=(150.0, 8000.0))


def test_headroom_cost_is_the_realized_peak_the_emitter_charges_not_the_sum():
    """The disclosed number is the number the emitter charges."""
    resp, envelope = _two_dip_response()
    fit = fit_driver_linearization(
        resp, envelope, vocabulary=FitVocabulary(allow_boost=True),
    )
    emitted = [f.to_dict() for f in fit.filters]
    boosts = [f.gain for f in fit.filters if f.gain > 0.0]
    assert len(boosts) >= 2, "the contracts only diverge with separated boosts"
    cascade_peak_db = float(np.max(20.0 * np.log10(
        np.abs(complex_correction_response(fit.filters, envelope.freqs_hz))
    )))
    assert sum(boosts) > cascade_peak_db + 1.0, (sum(boosts), cascade_peak_db)

    charge_db = branch_headroom_db(emitted)
    assert charge_db == pytest.approx(cascade_peak_db + HEADROOM_MARGIN_DB, abs=0.05)

    # Behind a low-pass far below the boosts, the same filters cost no headroom.
    lowest_boost_hz = min(f.freq for f in fit.filters if f.gain > 0.0)
    assert branch_headroom_db(
        emitted,
        sections=(
            CrossoverSection(
                fc_hz=lowest_boost_hz / 4.0, order=4, highpass=False,
            ),
        ),
    ) == 0.0


def _crossed_over_woofer(fc_hz: float = 2000.0, order: int = 4):
    """A flat driver measured THROUGH its own LR4 low-pass: the curve falls above
    Fc because of the crossover, not the driver."""
    sections = (CrossoverSection(fc_hz=fc_hz, order=order, highpass=False),)
    db = crossover_response_db(_NATIVE_FREQS_HZ, sections)
    resp = _driver_response("woofer", db)
    envelope = _envelope("woofer", resp, excited_band_hz=(150.0, 8000.0))
    return resp, envelope, sections


def test_the_fit_places_no_boost_in_the_drivers_own_stopband():
    """The #1809 keystone: a measured curve that extends above the crossover."""
    resp, envelope, sections = _crossed_over_woofer()
    band = radiating_band_hz(sections)
    vocabulary = FitVocabulary(allow_boost=True)

    unbounded = fit_driver_linearization(resp, envelope, vocabulary=vocabulary)
    bounded = fit_driver_linearization(
        resp, envelope, vocabulary=vocabulary, radiating_band_hz=band,
    )

    stopband_boosts = [
        f for f in unbounded.filters if f.gain > 0.0 and f.freq > band[1]
    ]
    assert stopband_boosts, "the fixture must reproduce the defect to pin the fix"
    assert max(f.gain for f in stopband_boosts) > 4.0

    assert [f for f in bounded.filters if f.gain > 0.0 and f.freq > band[1]] == []


def test_the_bound_is_boost_only_cuts_still_reach_out_of_band_leakage():
    fc_hz = 2000.0
    resp, envelope, sections = _crossed_over_woofer(fc_hz=fc_hz)
    sections_band = radiating_band_hz(sections)
    # A resonance just past the handoff: 1800 Hz, above the 1602.9 Hz radiating edge.
    peak_db = resp.magnitude_db + _bell(_NATIVE_FREQS_HZ, 1800.0, 8.0, 0.2)
    resp = _driver_response("woofer", peak_db)
    envelope = _envelope("woofer", resp, excited_band_hz=(150.0, 8000.0))

    fit = fit_driver_linearization(
        resp, envelope, vocabulary=FitVocabulary(allow_boost=True),
        radiating_band_hz=sections_band,
    )
    out_of_band = [f for f in fit.filters if f.freq > sections_band[1]]
    assert [f for f in out_of_band if f.gain > 0.0] == []
    assert [f for f in out_of_band if f.gain < 0.0], (
        "a resonance past the handoff must still be cut"
    )


def test_an_unbounded_fit_is_byte_identical_to_before_the_bound_existed():
    """The unbounded case is a one-way box, which declares no crossover."""
    resp, envelope, _sections = _crossed_over_woofer()
    vocabulary = FitVocabulary(allow_boost=True)
    assert fit_driver_linearization(
        resp, envelope, vocabulary=vocabulary,
    ).to_dict() == fit_driver_linearization(
        resp, envelope, vocabulary=vocabulary,
        radiating_band_hz=(0.0, float("inf")),
    ).to_dict()


def test_the_bound_does_not_move_the_target_level_or_the_give_back():
    resp, envelope, sections = _crossed_over_woofer()
    unbounded = fit_driver_linearization(
        resp, envelope, vocabulary=FitVocabulary(allow_boost=True),
    )
    bounded = fit_driver_linearization(
        resp, envelope, vocabulary=FitVocabulary(allow_boost=True),
        radiating_band_hz=radiating_band_hz(sections),
    )
    assert bounded.target_level_db == unbounded.target_level_db


def _solve_band_fixture(
    *,
    fc_hz: float = 1600.0,
    order: int = 4,
    stopband_floor_db: float | None = None,
    floor_from_declared_edge: bool = False,
    in_band_extra: np.ndarray | None = None,
    excited_hi_hz: float = 12_000.0,
):
    """A woofer measured THROUGH its own LR4 low-pass, with in-band shape to
    correct and, optionally, a stopband that FLOORS as a real branch's does."""
    sections = (CrossoverSection(fc_hz=fc_hz, order=order, highpass=False),)
    band = radiating_band_hz(sections)
    solve_top_hz = band[1] * 2.0 ** STOPBAND_GAIN_MARGIN_OCTAVES
    db = (
        crossover_response_db(_NATIVE_FREQS_HZ, sections)
        - _bell(_NATIVE_FREQS_HZ, 700.0, 5.0, 0.3)
        + _bell(_NATIVE_FREQS_HZ, 400.0, 3.0, 0.25)
    )
    if in_band_extra is not None:
        db = db + in_band_extra
    if stopband_floor_db is not None:
        onset_hz = band[1] if floor_from_declared_edge else solve_top_hz
        above = _NATIVE_FREQS_HZ > onset_hz
        db = db.copy()
        db[above] = np.maximum(db[above], stopband_floor_db)
    resp = _driver_response("woofer", db)
    envelope = _envelope("woofer", resp, excited_band_hz=(150.0, excited_hi_hz))
    return resp, envelope, sections, band, solve_top_hz


def _solve_band_fit(
    resp, envelope, sections, band, *,
    bounded: bool = True,
    vocabulary: FitVocabulary = FitVocabulary(allow_boost=True),
):
    """The production call shape; ``(0, inf)`` is the band a one-way box gets."""
    from jasper.active_speaker.graph.branch_target import branch_target

    return fit_driver_linearization(
        resp, envelope,
        vocabulary=vocabulary,
        radiating_band_hz=band if bounded else (0.0, float("inf")),
        target=branch_target(sections, envelope.freqs_hz),
    )


def test_the_solve_band_mask_widens_both_edges_from_one_helper():
    """0 and inf stay fixed points: a woofer has no lower bound to widen, a
    tweeter no upper one."""
    grid_hz = np.geomspace(100.0, 20_000.0, 400)
    everything = np.ones_like(grid_hz, dtype=bool)
    span = 2.0 ** STOPBAND_GAIN_MARGIN_OCTAVES

    assert _solve_band_mask(grid_hz, everything, None) is everything
    assert _solve_band_mask(
        grid_hz, everything, (0.0, float("inf")),
    ).all(), "a one-way box's band narrows nothing"

    used = grid_hz[_solve_band_mask(grid_hz, everything, (1000.0, 2000.0))]
    assert used[0] >= 1000.0 / span and used[-1] <= 2000.0 * span
    assert used[0] < 1000.0 and used[-1] > 2000.0, "both edges must widen"

    woofer = grid_hz[_solve_band_mask(grid_hz, everything, (0.0, 2000.0))]
    assert woofer[0] == grid_hz[0], "0 Hz is a fixed point — nothing below to widen"
    tweeter = grid_hz[_solve_band_mask(grid_hz, everything, (2000.0, float("inf")))]
    assert tweeter[-1] == grid_hz[-1], "inf is a fixed point"


def test_an_empty_radiating_band_falls_back_instead_of_refusing_every_bin():
    """A mid between two close crossovers has no radiating band, and
    ``radiating_band_hz`` says so with ``lo > hi``."""
    grid_hz = np.geomspace(100.0, 20_000.0, 400)
    everything = np.ones_like(grid_hz, dtype=bool)
    assert _solve_band_mask(grid_hz, everything, (4000.0, 1000.0)) is everything


@pytest.mark.parametrize(
    "fc_hz,order", [(800.0, 2), (1600.0, 4), (2500.0, 4), (4000.0, 8)],
)
def test_the_solve_band_is_the_declared_band_widened_by_the_branchs_own_margin(
    fc_hz, order,
):
    """One band vocabulary: the solve band's outer edge IS
    :attr:`~jasper.active_speaker.graph.branch_target.BranchTarget.gain_band_hz`'s."""
    from jasper.active_speaker.graph.branch_target import branch_target

    resp, envelope, sections, band, solve_top_hz = _solve_band_fixture(
        # Shallow enough to stay above the adaptive trim's floor (one cut budget
        # below target), so the unbounded walk passes the solve edge on every row;
        # an LR8 is already 16 dB down there.
        fc_hz=fc_hz, order=order, stopband_floor_db=-8.0,
        floor_from_declared_edge=True,
    )
    target = branch_target(sections, envelope.freqs_hz)
    assert target is not None
    assert solve_top_hz == pytest.approx(target.gain_band_hz[1])

    bounded = _solve_band_fit(resp, envelope, sections, band)
    unbounded = _solve_band_fit(resp, envelope, sections, band, bounded=False)
    assert unbounded.fit_band_hz[1] > solve_top_hz, (
        "the fixture must reproduce the unbounded reach to pin the fix"
    )
    grid_hz = envelope.freqs_hz
    last_in_gain_band = float(grid_hz[grid_hz <= target.gain_band_hz[1]][-1])
    assert bounded.fit_band_hz[1] == pytest.approx(last_in_gain_band)


def test_out_of_band_content_does_not_reach_the_solve():
    """The #2523 keystone: two branches that differ only above the solve band
    get the same fit."""
    clean = _solve_band_fixture()
    dirty = _solve_band_fixture(stopband_floor_db=-14.0)
    solve_top_hz = clean[4]

    inside = _NATIVE_FREQS_HZ <= solve_top_hz
    assert np.array_equal(
        clean[0].magnitude_db[inside], dirty[0].magnitude_db[inside],
    )
    assert np.max(dirty[0].magnitude_db[~inside] - clean[0].magnitude_db[~inside]) > 20.0

    clean_fit = _solve_band_fit(*clean[:2], clean[2], clean[3])
    dirty_fit = _solve_band_fit(*dirty[:2], dirty[2], dirty[3])

    assert dirty_fit.fit_band_hz == clean_fit.fit_band_hz
    # ``approx``: the 1/3-octave smoothing averages about 5e-15 dB of the
    # out-of-band floor inward, and the last bit differs between macOS and Linux.
    assert dirty_fit.target_level_db == pytest.approx(clean_fit.target_level_db)
    assert len(dirty_fit.filters) == len(clean_fit.filters)
    for got, want in zip(dirty_fit.filters, clean_fit.filters):
        assert got.biquad_type == want.biquad_type
        assert got.freq == pytest.approx(want.freq)
        assert got.q == pytest.approx(want.q, abs=1e-3)
        # The same smoothing bleed is about 1e-4 dB here.
        assert got.gain == pytest.approx(want.gain, abs=1e-3)
    assert dirty_fit.residual_rms_db == pytest.approx(clean_fit.residual_rms_db, abs=1e-3)

    # OBSERVE is whole-grid on purpose: a reader must still see the stopband.
    assert (
        dirty_fit.observe_octave_summary["8000"]
        - clean_fit.observe_octave_summary["8000"]
    ) > 20.0

    # A tolerance, because of the same smoothing bleed.
    assert dirty_fit.correction_giveback_db == pytest.approx(
        clean_fit.correction_giveback_db, abs=0.05,
    )

    # The contrast: the same dirty branch with no solve band.
    was = _solve_band_fit(*dirty[:2], dirty[2], dirty[3], bounded=False)
    assert len(was.filters) == MAX_FILTERS_PER_DRIVER
    assert was.fit_band_hz[1] > 4.0 * clean_fit.fit_band_hz[1]
    assert was.residual_rms_db > dirty_fit.residual_rms_db
    assert clean_fit.correction_giveback_db > was.correction_giveback_db


def test_a_fit_that_never_reaches_the_solve_edge_is_byte_identical():
    """A woofer swept only to its own handoff: the envelope runs out before the
    solve band does."""
    resp, envelope, sections, band, solve_top_hz = _solve_band_fixture(
        excited_hi_hz=1600.0,
    )
    bounded = _solve_band_fit(resp, envelope, sections, band)
    unbounded = _solve_band_fit(resp, envelope, sections, band, bounded=False)
    assert bounded.fit_band_hz[1] < solve_top_hz, (
        "the fixture must run out before the bound does, or it pins nothing"
    )
    assert bounded.to_dict() == unbounded.to_dict()


def test_the_solve_band_reports_the_realized_in_band_residual():
    from jasper.active_speaker.graph.branch_target import branch_target

    dip = -_bell(_NATIVE_FREQS_HZ, 600.0, 10.0, 0.2)
    resp, envelope, sections, band, _top = _solve_band_fixture(in_band_extra=dip)
    fit = _solve_band_fit(resp, envelope, sections, band, vocabulary=CUT_ONLY_VOCABULARY)
    grid = envelope.freqs_hz
    target = branch_target(sections, grid).centred_on(
        _core_or_fallback_mask(envelope, envelope.allowed_depth_db > ENVELOPE_NONZERO_EPS_DB),
    ).target_curve_db(fit.target_level_db)
    realized = ladder_smooth(grid, np.interp(grid, resp.freqs_hz, resp.magnitude_db))
    realized += 20 * np.log10(np.abs(complex_correction_response(fit.filters, grid)))
    inside = (grid >= fit.fit_band_hz[0]) & (grid <= fit.fit_band_hz[1])
    residual = realized[inside] - target[inside] + _hf_spend_db(fit)
    assert fit.residual_max_db == pytest.approx(np.max(np.abs(residual)))
    assert fit.residual_max_db > 8


def test_a_resonance_between_the_declared_edge_and_the_solve_edge_is_still_cut():
    """Why the solve band is WIDER than the declared -3 dB band: just past it the
    crossover is a few dB down and the branch is still most of the sum."""
    resp0, _env0, sections, band, solve_top_hz = _solve_band_fixture()
    shoulder_hz = math.sqrt(band[1] * solve_top_hz)  # dead centre, in log f
    assert band[1] < shoulder_hz < solve_top_hz

    resp, envelope, sections, band, _top = _solve_band_fixture(
        in_band_extra=_bell(_NATIVE_FREQS_HZ, shoulder_hz, 8.0, 0.2),
    )
    fit = _solve_band_fit(resp, envelope, sections, band)

    grid_hz = envelope.freqs_hz
    idx = int(np.argmin(np.abs(grid_hz - shoulder_hz)))
    realized_db = 20.0 * np.log10(np.abs(
        complex_correction_response(fit.filters, grid_hz)
    ))
    assert realized_db[idx] < -4.0, (
        "the shoulder resonance must still be cut, and by most of its height"
    )
    assert [f for f in fit.filters if f.freq > solve_top_hz] == [], (
        "…without placing a filter beyond the solve band"
    )


def test_a_demand_straddling_the_solve_band_edge_is_corrected_from_inside_it():
    """A feature centred ON the edge can only be fitted from inside, so the
    correction must land; no filter need sit on the centre."""
    _r0, _e0, _s0, band, solve_top_hz = _solve_band_fixture()
    resp, envelope, sections, band, _top = _solve_band_fixture(
        in_band_extra=_bell(_NATIVE_FREQS_HZ, solve_top_hz, 9.0, 0.25),
    )
    fit = _solve_band_fit(resp, envelope, sections, band)

    grid_hz = envelope.freqs_hz
    realized_db = 20.0 * np.log10(np.abs(
        complex_correction_response(fit.filters, grid_hz)
    ))
    edge_idx = int(np.argmin(np.abs(grid_hz - solve_top_hz)))
    assert realized_db[edge_idx] < -3.0, "a straddling demand still gets answered"
    assert all(f.freq <= solve_top_hz for f in fit.filters)
    # No filter runs away to reach the half of the bell it cannot see.
    assert all(f.gain >= -PER_FILTER_CUT_CAP_DB for f in fit.filters)


# `design_peq` picks a centre with an argmax over the grid, never an interpolation,
# so each centre it places is a bin of DEFAULT_ENVELOPE_GRID_HZ (176 log bins,
# 150 Hz to 20 kHz).


def _measured_hot_lf_woofer():
    """A broad LF rise with one narrow peak that the fit's Q cap cannot match."""
    hot = _bell(_NATIVE_FREQS_HZ, 430.0, 4.0, 0.75)
    spike = _bell(_NATIVE_FREQS_HZ, 340.0, 14.0, 0.05)
    resp = _driver_response("woofer", hot + spike)
    return resp, _envelope("woofer", resp, excited_band_hz=(150.0, 4000.0))


def test_a_boost_into_a_measured_excess_is_refused():
    """#2599: no lift where the MEASUREMENT is at or above target, whatever the
    post-cut working curve shows."""
    resp, envelope = _measured_hot_lf_woofer()
    fit = fit_driver_linearization(
        resp, envelope, vocabulary=FitVocabulary(allow_boost=True),
    )

    grid_hz = envelope.freqs_hz
    anchor = 434.01678699822264
    idx = int(np.argmin(np.abs(grid_hz - anchor)))
    smoothed_db = ladder_smooth(
        grid_hz, np.interp(grid_hz, resp.freqs_hz, resp.magnitude_db)
    )
    # The premise: the measurement is hot at the anchor bin.
    assert float(smoothed_db[idx] - fit.target_level_db) == pytest.approx(
        2.844, abs=0.01,
    )

    assert [f for f in fit.filters if f.gain > 0.0] == []


def test_a_boost_into_a_genuine_measured_deficit_still_ships():
    """The other half of #2599: only a manufactured deficit is refused."""
    dip = -_bell(_NATIVE_FREQS_HZ, 430.0, 5.0, 0.35)
    resp = _driver_response("woofer", dip)
    envelope = _envelope("woofer", resp, excited_band_hz=(150.0, 4000.0))
    fit = fit_driver_linearization(
        resp, envelope, vocabulary=FitVocabulary(allow_boost=True),
    )

    boosts = [f for f in fit.filters if f.gain > 0.0]
    assert boosts, "a measured deficit must still attract a boost"
    assert max(f.gain for f in boosts) > _MIN_FILTER_GAIN_DB


def test_the_measured_target_bound_reads_the_measurement_not_the_working_curve():
    grid_hz = np.asarray(DEFAULT_ENVELOPE_GRID_HZ, dtype=np.float64)
    band_mask = (grid_hz >= 200.0) & (grid_hz <= 1000.0)
    target_db = np.zeros_like(grid_hz)
    deficit = -_bell(grid_hz, 434.01678699822264, 3.0, 0.3)

    class _Env:
        allowed_depth_db = np.full_like(grid_hz, 12.0)

    honest = _lift_stage(
        grid_hz, target_db + deficit, target_db, _Env(),
        band_mask, (), FitVocabulary(allow_boost=True),
        measured_db=target_db + deficit,
    )
    assert max(f.gain for f in honest) > _MIN_FILTER_GAIN_DB

    # The same working curve, with a measurement 3 dB ABOVE target at the boost.
    manufactured = _lift_stage(
        grid_hz, target_db + deficit, target_db, _Env(),
        band_mask, (), FitVocabulary(allow_boost=True),
        measured_db=target_db - deficit,
    )
    assert manufactured == ()


def test_a_filter_centre_is_a_grid_bin_not_a_measurement():
    """A centre that repeats across rounds is the same bin, not the same
    measurement. rel=1e-12: the two forms reassociate floats (1.8e-15 worst)."""
    grid_hz = np.asarray(DEFAULT_ENVELOPE_GRID_HZ, dtype=np.float64)
    closed_form = 150.0 * (20000.0 / 150.0) ** (np.arange(176) / 175.0)
    assert grid_hz == pytest.approx(closed_form, rel=1e-12)
    for bin_index, frequency_hz in (
        (38, 434.01678699822264),
        (64, 897.8663826879772),
        (77, 1291.4104702195973),
        (80, 1404.4032452955714),
        (94, 2077.2411784104297),
    ):
        assert grid_hz[bin_index] == pytest.approx(frequency_hz, rel=1e-12)

    resp, envelope = _measured_hot_lf_woofer()
    fit = fit_driver_linearization(resp, envelope)
    assert fit.filters
    for emitted in fit.filters:
        assert np.min(np.abs(grid_hz - emitted.freq)) < 1e-9


def test_the_measured_target_bound_is_a_bound_and_not_a_ban():
    """A boost with a real deficit at its centre survives when its SKIRTS reach a
    hot region."""
    grid_hz = np.asarray(DEFAULT_ENVELOPE_GRID_HZ, dtype=np.float64)
    band_mask = (grid_hz >= 200.0) & (grid_hz <= 2000.0)
    target_db = np.zeros_like(grid_hz)
    # The dip is so close to the peak that any bell that fills it acts on hot bins too.
    curve_db = (
        -_bell(grid_hz, 434.01678699822264, 4.0, 0.18)
        + _bell(grid_hz, 558.1989824372294, 5.0, 0.16)
    )

    class _Env:
        allowed_depth_db = np.full_like(grid_hz, 12.0)

    lift = _lift_stage(
        grid_hz, curve_db, target_db, _Env(),
        band_mask, (), FitVocabulary(allow_boost=True),
        measured_db=curve_db,
    )
    (boost,) = [f for f in lift if f.gain > 0.0]
    assert boost.gain > _MIN_FILTER_GAIN_DB

    own_db = 20.0 * np.log10(np.abs(
        complex_correction_response((boost,), grid_hz)
    ))
    action = (own_db >= boost.gain / 2.0) & band_mask
    assert float(np.max(curve_db[action] - target_db[action])) > 0.0, (
        "the fixture must put hot bins inside the boost's own action region"
    )


def _budget_response():
    magnitude = sum(_bell(_NATIVE_FREQS_HZ, center, 10, 0.1) for center in (300, 550, 1000, 1800, 3200))
    response = _driver_response("woofer", magnitude)
    return response, _envelope("woofer", response, excited_band_hz=(150, 4000))


@pytest.mark.parametrize("field,value,shape", [
    ("max_filters", 3, "peaks"),
    ("max_filters", 1, "horn"),
    ("boost_floor_hz", 1000, "dip"),
    ("max_gain_db", 2, "peaks"),
    ("max_gain_db", 2, "dip"),
    ("max_gain_db", 2, "horn"),
    ("max_giveback_db", 1, "peaks"),
    ("max_giveback_db", 4, "horn"),
    pytest.param("max_giveback_db", 0, "horn", id="no-normalization-down"),
])
def test_declared_fit_budget_bounds_the_realized_fit(field, value, shape):
    response, envelope = _budget_response()
    if shape == "dip":
        response, envelope = _dip_response(center_hz=500)
    elif shape == "horn":
        response = _tweeter_response(_cd_horn_db(_NATIVE_FREQS_HZ))
        envelope = _envelope("tweeter", response, excited_band_hz=(2000, 20000), driver_class="compression_horn")
    vocabulary = FitVocabulary(allow_boost=shape == "dip")
    before = fit_driver_linearization(response, envelope, vocabulary=vocabulary)
    fit = fit_driver_linearization(response, envelope, vocabulary=vocabulary.with_budget({field: value}))
    assert fit.to_dict()["budget"][field] == value
    if field == "max_filters":
        assert len(fit.filters) <= value < len(before.filters)
    elif field == "boost_floor_hz":
        assert any(f.gain > 0 and f.freq < value for f in before.filters)
        assert all(f.freq >= value for f in fit.filters if f.gain > 0)
    elif field == "max_gain_db":
        assert max(abs(f.gain) for f in before.filters) > value
        assert fit.filters or shape == "horn"
        assert all(abs(f.gain) <= value for f in fit.filters)
    else:
        assert fit.correction_giveback_db <= value < before.correction_giveback_db
        assert all(abs(f.gain) >= _MIN_FILTER_GAIN_DB for f in fit.filters)
        if shape == "peaks":
            assert len(before.filters) == 8
            assert 0 < len(fit.filters) < fit.vocabulary.max_filters
        if value == 0:
            assert fit.correction_giveback_db == _hf_spend_db(fit) == 0
        measured = ladder_smooth(envelope.freqs_hz, np.interp(envelope.freqs_hz, response.freqs_hz, response.magnitude_db))
        mask = _core_or_fallback_mask(envelope, envelope.allowed_depth_db > ENVELOPE_NONZERO_EPS_DB)
        corrected = measured + 20 * np.log10(np.abs(complex_correction_response(fit.filters, envelope.freqs_hz)))
        assert fit.correction_giveback_db == pytest.approx(
            _power_band_average_db(measured, mask) - _power_band_average_db(corrected, mask), abs=1e-9,
        )


def test_absent_budget_preserves_the_existing_fit():
    response, envelope = _budget_response()
    default = fit_driver_linearization(response, envelope)
    explicit = fit_driver_linearization(response, envelope, vocabulary=FitVocabulary().with_budget({
        "max_filters": 8, "boost_floor_hz": None, "max_gain_db": 12, "max_giveback_db": 18,
    }))
    assert default.to_dict() == explicit.to_dict()
    assert len(default.filters) == 8
    assert default.correction_giveback_db == pytest.approx(4.870345031568821, abs=1e-9)
    assert default.residual_rms_db == pytest.approx(2.388350442230124, abs=1e-9)


@pytest.mark.parametrize("cap,expected_boosts", [(8.0, 2), (5.0, 1), (2.0, 0)])
def test_lift_drops_trailing_boosts_until_the_composed_charge_fits(monkeypatch, cap, expected_boosts):
    response, envelope = _dip_response(depth_db=10)
    grid = envelope.freqs_hz
    band = (grid >= 200) & (grid <= 3000)
    measured = np.full_like(grid, -10.0)
    boosts = [PEQ(freq=1400, q=2, gain=3), PEQ(freq=1600, q=2, gain=3)]
    monkeypatch.setattr("jasper.active_speaker.drivers.fit.design_peq", lambda *a, **k: boosts)
    lift = _lift_stage(grid, measured, np.zeros_like(grid), envelope, band, (),
                       FitVocabulary(allow_boost=True, composed_boost_cap_db=cap),
                       measured_db=measured)
    assert len(lift) == expected_boosts
    assert [f.freq for f in lift] == [p.freq for p in boosts[:expected_boosts]]
    assert branch_headroom_db([f.to_dict() for f in lift]) <= cap
