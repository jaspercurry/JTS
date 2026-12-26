# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import numpy as np
import pytest

from jasper.active_speaker.graph.branch_chain import (
    chain_response,
    crossover_response_db,
    radiating_band_hz,
)
from jasper.active_speaker.declaration.crossover_section import CrossoverSection
from jasper.active_speaker.graph.branch_target import (
    SIGNIFICANT_GAIN_DB,
    STOPBAND_GAIN_MARGIN_OCTAVES,
    branch_target,
)
from jasper.active_speaker.drivers.fit import (
    _MIN_FILTER_GAIN_DB,
    SHELF_SLOPE_THRESHOLD_DB_PER_OCT,
    FitVocabulary,
    _lift_stage,
    fit_driver_linearization,
)
from jasper.active_speaker.drivers.envelope import compose_envelope
from jasper.audio_measurement.program_analysis.model import DriverResponse

_FREQS_HZ = np.linspace(100.0, 22_000.0, 4096)
_FC_HZ = 2000.0
_LOWPASS = (CrossoverSection(fc_hz=_FC_HZ, order=4, highpass=False),)
_HIGHPASS = (CrossoverSection(fc_hz=_FC_HZ, order=4, highpass=True),)


def _driver_response(
    role: str, magnitude_db: np.ndarray, *, n_repeats: int = 2,
) -> DriverResponse:
    def make() -> DriverResponse:
        return DriverResponse(
            role=role, freqs_hz=_FREQS_HZ, magnitude_db=magnitude_db,
            complex_tf=(10.0 ** (magnitude_db / 20.0)).astype(complex),
            gating={}, snr=None, validity_floor_hz=140.0,
        )

    return DriverResponse(
        role=role, freqs_hz=_FREQS_HZ, magnitude_db=magnitude_db,
        complex_tf=(10.0 ** (magnitude_db / 20.0)).astype(complex),
        gating={}, snr=None, validity_floor_hz=140.0,
        repeat_responses=tuple(make() for _ in range(n_repeats)),
    )


def _bell(center_hz: float, height_db: float, width_oct: float) -> np.ndarray:
    return height_db * np.exp(
        -0.5 * ((np.log2(_FREQS_HZ / center_hz) / width_oct) ** 2)
    )


def test_a_branch_with_no_committed_crossover_has_no_target():
    assert branch_target((), _FREQS_HZ) is None


def test_the_target_shape_is_the_committed_crossovers_own_magnitude():
    """The digital filter that CamillaDSP realizes, not a second derivation."""
    target = branch_target(_LOWPASS, _FREQS_HZ)
    assert target is not None
    np.testing.assert_allclose(
        target.shape_db, crossover_response_db(_FREQS_HZ, _LOWPASS),
    )


def test_centring_moves_shape_not_level():
    target = branch_target(_LOWPASS, _FREQS_HZ)
    assert target is not None
    level_mask = (_FREQS_HZ >= 200.0) & (_FREQS_HZ <= 1600.0)
    centred = target.centred_on(level_mask)

    assert float(np.median(centred.shape_db[level_mask])) == pytest.approx(0.0)
    curve = centred.target_curve_db(-12.5)
    assert float(np.median(curve[level_mask])) == pytest.approx(-12.5)
    np.testing.assert_allclose(
        np.diff(centred.shape_db), np.diff(target.shape_db), atol=1e-12,
    )


def test_an_empty_level_mask_centres_nothing():
    """A median over no bins is NaN, not a level."""
    target = branch_target(_LOWPASS, _FREQS_HZ)
    assert target is not None
    assert target.centred_on(np.zeros_like(_FREQS_HZ, dtype=bool)) is target


def test_contribution_is_an_amplitude_fraction_that_falls_through_the_crossover():
    target = branch_target(_LOWPASS, _FREQS_HZ)
    assert target is not None
    assert np.all(target.contribution >= 0.0)
    assert np.all(target.contribution <= 1.0)

    def at(hz: float) -> float:
        return float(target.contribution[int(np.argmin(np.abs(_FREQS_HZ - hz)))])

    assert at(200.0) == pytest.approx(1.0, abs=1e-3)
    assert at(_FC_HZ) == pytest.approx(0.5, abs=0.02)  # LR4 is -6 dB at Fc
    assert at(4.0 * _FC_HZ) < 0.02
    assert np.all(np.diff(target.contribution) <= 1e-9)


def test_the_gain_band_is_the_passband_widened_by_the_declared_margin():
    """#1968: gain may reach half an octave past the acoustic passband edge. That
    edge is the -3 dB span, not Fc and not the fit band."""
    for sections in (_LOWPASS, _HIGHPASS):
        target = branch_target(sections, _FREQS_HZ)
        assert target is not None
        lo_hz, hi_hz = radiating_band_hz(sections)
        assert target.passband_hz == (lo_hz, hi_hz)

        widen = 2.0 ** STOPBAND_GAIN_MARGIN_OCTAVES
        expected_lo = lo_hz / widen if lo_hz > 0.0 else lo_hz
        expected_hi = hi_hz * widen if np.isfinite(hi_hz) else hi_hz
        assert target.gain_band_hz[0] == pytest.approx(expected_lo)
        assert target.gain_band_hz[1] == pytest.approx(expected_hi)
        np.testing.assert_array_equal(
            target.gain_permitted,
            (_FREQS_HZ >= expected_lo) & (_FREQS_HZ <= expected_hi),
        )


def test_the_lowpass_gain_band_ends_where_the_research_says_it_should():
    """For LR4 the -3 dB edge is 0.801*Fc, so half an octave past it is 1.133*Fc,
    where the crossover is 8.46 dB down."""
    target = branch_target(_LOWPASS, _FREQS_HZ)
    assert target is not None
    assert target.passband_hz[1] == pytest.approx(0.8012 * _FC_HZ, rel=1e-3)
    assert target.gain_band_hz[1] == pytest.approx(1.1331 * _FC_HZ, rel=1e-3)

    edge_db = float(crossover_response_db(
        np.array([target.gain_band_hz[1]]), _LOWPASS,
    )[0])
    assert edge_db == pytest.approx(-8.46, abs=0.15)


def test_a_negative_gain_margin_is_a_caller_bug():
    """It would put the gain band INSIDE the passband that the fit may correct."""
    with pytest.raises(ValueError, match="gain_margin_octaves"):
        branch_target(_LOWPASS, _FREQS_HZ, gain_margin_octaves=-0.1)


def test_the_records_arrays_cannot_be_mutated_in_place():
    """Four consumers in one fit read these arrays; a write would re-grade the later stages."""
    target = branch_target(_LOWPASS, _FREQS_HZ)
    assert target is not None
    for array in (target.shape_db, target.contribution, target.gain_permitted):
        with pytest.raises(ValueError):
            array[0] = 0.0


def test_the_significant_gain_epsilon_is_the_fits_own_minimum_filter_gain():
    """LOCKSTEP pin: ``branch_target`` states this value, because the import runs
    the other way."""
    assert SIGNIFICANT_GAIN_DB == _MIN_FILTER_GAIN_DB


def _perfect_branch_env():
    """A driver that is FLAT behind its own LR4 low-pass."""
    magnitude_db = crossover_response_db(_FREQS_HZ, _LOWPASS)
    resp = _driver_response("woofer", magnitude_db)
    envelope = compose_envelope(
        "woofer", resp, excited_band_hz=(150.0, 6000.0),
        mic_tier="reference", driver_class="unknown",
    )
    return resp, envelope


def _perfect_branch_fit(*, shaped: bool):
    resp, envelope = _perfect_branch_env()
    # The ENVELOPE's grid is the fit's own.
    target = branch_target(_LOWPASS, envelope.freqs_hz) if shaped else None
    return fit_driver_linearization(
        resp, envelope,
        # A cut-only fit places nothing on this low-pass branch, so #1817 shows here
        # only with the boost vocabulary.
        vocabulary=FitVocabulary(allow_boost=True),
        radiating_band_hz=radiating_band_hz(_LOWPASS),
        target=target,
    )


def test_a_target_built_on_the_wrong_grid_is_refused_loudly():
    """The composer has the driver response's native grid and the envelope's in
    scope, and only the envelope's is the fit's."""
    resp, envelope = _perfect_branch_env()
    wrong_grid = branch_target(_LOWPASS, _FREQS_HZ)
    assert wrong_grid is not None
    assert wrong_grid.shape_db.shape != envelope.freqs_hz.shape
    with pytest.raises(ValueError, match="different grid"):
        fit_driver_linearization(resp, envelope, target=wrong_grid)


def test_a_flat_driver_behind_its_crossover_attracts_no_correction():
    """The #1817 keystone."""
    shaped = _perfect_branch_fit(shaped=True)
    assert shaped.filters == ()
    assert shaped.residual_rms_db == pytest.approx(0.0124, abs=0.002)


def test_the_flat_target_is_what_put_a_filter_on_a_perfect_driver():
    """The contrast arm of the test above."""
    flat = _perfect_branch_fit(shaped=False)
    shaped = _perfect_branch_fit(shaped=True)

    assert len(flat.filters) == 1, (
        "the flat-target arm must correct this perfect driver for the "
        "contrast to mean anything"
    )
    defect = flat.filters[0]
    assert defect.biquad_type == "Peaking"
    assert defect.gain == pytest.approx(2.3786, abs=0.001)
    assert defect.freq == pytest.approx(1570.6, rel=1e-3)
    # Inside the radiating band, so #1809's bound does not catch it.
    assert defect.freq < radiating_band_hz(_LOWPASS)[1]

    assert shaped.filters == ()
    assert shaped.residual_rms_db < flat.residual_rms_db


def test_no_target_is_the_pre_r10a_fit_byte_for_byte():
    """``None`` is the target of a role with no committed crossover."""
    magnitude_db = crossover_response_db(_FREQS_HZ, _LOWPASS) + _bell(600.0, 5.0, 0.3)
    resp = _driver_response("woofer", magnitude_db)
    envelope = compose_envelope(
        "woofer", resp, excited_band_hz=(150.0, 6000.0),
        mic_tier="reference", driver_class="unknown",
    )
    implicit = fit_driver_linearization(resp, envelope)
    explicit = fit_driver_linearization(resp, envelope, target=None)
    assert implicit.to_dict() == explicit.to_dict()


#: Where this fixture's fit band stops, Hz: inside the gain band on purpose.
_FIXTURE_BAND_HI_HZ = 2000.0


def _lift_inputs():
    """A deficit right at the radiating edge, so that a boost's SKIRT reaches into
    the stopband."""
    grid_hz = np.geomspace(150.0, 20_000.0, 512)
    shape_db = crossover_response_db(grid_hz, _LOWPASS)
    edge_hz = radiating_band_hz(_LOWPASS)[1]
    dip_db = -8.0 * np.exp(-0.5 * ((np.log2(grid_hz / edge_hz) / 0.35) ** 2))
    working_db = shape_db + dip_db

    target = branch_target(_LOWPASS, grid_hz)
    assert target is not None
    band_mask = (grid_hz >= 150.0) & (grid_hz <= _FIXTURE_BAND_HI_HZ)
    lift_mask = band_mask & (grid_hz <= edge_hz)

    class _Env:
        allowed_depth_db = np.full_like(grid_hz, 12.0)

    return grid_hz, working_db, target, band_mask, lift_mask, _Env()


def _run_lift(*, guarded: bool):
    grid_hz, working_db, target, band_mask, lift_mask, env = _lift_inputs()
    return grid_hz, target, band_mask, _lift_stage(
        grid_hz, working_db, target.target_curve_db(0.0), env,
        band_mask, (), FitVocabulary(allow_boost=True),
        # No cut stage ran, so the working curve IS the measurement and #2599's
        # measured-target bound abstains.
        measured_db=working_db,
        lift_mask=lift_mask,
        contribution=target.contribution,
        gain_permitted=target.gain_permitted if guarded else None,
    )


def _realized_db(filters, grid_hz):
    biquads = [
        {"biquad_type": f.biquad_type, "freq": f.freq, "q": f.q, "gain": f.gain}
        for f in filters
    ]
    return 20.0 * np.log10(
        np.maximum(np.abs(chain_response(biquads, grid_hz)), 1e-12)
    )


def test_the_guard_is_load_bearing_a_boost_skirt_does_reach_the_stopband():
    grid_hz, target, band_mask, unguarded = _run_lift(guarded=False)
    assert unguarded, "the fixture must emit a boost to mean anything"

    realized_db = _realized_db(unguarded, grid_hz)
    stopband = ~target.gain_permitted
    worst_db = float(np.max(realized_db[stopband]))
    assert worst_db > SIGNIFICANT_GAIN_DB, (
        f"unguarded lift put only {worst_db:.3f} dB past the gain band; the "
        "fixture no longer exercises the defect"
    )


def test_a_mask_limited_guard_would_miss_these_bins_entirely():
    """Why the guard looks past the fit band."""
    grid_hz, target, band_mask, unguarded = _run_lift(guarded=False)
    realized_db = _realized_db(unguarded, grid_hz)
    stopband = ~target.gain_permitted

    shipped = realized_db[stopband] > SIGNIFICANT_GAIN_DB
    mask_limited = realized_db[band_mask & stopband] > SIGNIFICANT_GAIN_DB

    assert int(shipped.sum()) > 0, "the fixture must offend for this to mean anything"
    assert int(mask_limited.sum()) == 0, (
        "the offending bins must lie OUTSIDE band_mask, or this fixture cannot "
        "distinguish the shipped guard from a mask-limited one"
    )
    # The geometric reason: the fit band ends inside the gain band.
    assert float(np.max(grid_hz[band_mask])) < target.gain_band_hz[1]


def test_the_guard_refuses_the_cascade_that_would_have_put_gain_there():
    """The stage refuses the whole boost; it does not trim it."""
    _grid_hz, _target, _band_mask, guarded = _run_lift(guarded=True)
    assert all(f.gain <= 0.0 for f in guarded)


def _lift_with(*, deficit_hz: float, contribution: bool):
    """One lift-stage run against a single dip, with or without the contribution weight."""
    grid_hz = np.geomspace(150.0, 20_000.0, 512)
    target = branch_target(_LOWPASS, grid_hz)
    assert target is not None
    shape_db = crossover_response_db(grid_hz, _LOWPASS)
    dip = -6.0 * np.exp(-0.5 * ((np.log2(grid_hz / deficit_hz) / 0.25) ** 2))
    band_mask = (grid_hz >= 150.0) & (grid_hz <= 6000.0)

    class _Env:
        allowed_depth_db = np.full_like(grid_hz, 12.0)

    return _lift_stage(
        grid_hz, shape_db + dip, target.target_curve_db(0.0), _Env(),
        band_mask, (), FitVocabulary(allow_boost=True),
        # No cut stage ran, so the measurement is the working curve.
        measured_db=shape_db + dip,
        lift_mask=band_mask,
        contribution=target.contribution if contribution else None,
    )


def _boost_db(filters) -> float:
    return max((f.gain for f in filters), default=0.0)


def test_contribution_weighting_shrinks_a_low_contribution_deficit():
    """#1968's contribution weight, on the gain side only."""
    passband_on = _boost_db(_lift_with(deficit_hz=400.0, contribution=True))
    passband_off = _boost_db(_lift_with(deficit_hz=400.0, contribution=False))
    assert passband_on == pytest.approx(passband_off, rel=0.02), (
        "in the passband the weight should be ~inert"
    )

    edge_on = _boost_db(_lift_with(deficit_hz=1500.0, contribution=True))
    edge_off = _boost_db(_lift_with(deficit_hz=1500.0, contribution=False))
    assert edge_off > 0.0
    assert edge_on < 0.8 * edge_off, (
        f"weighted {edge_on:.3f} dB vs unweighted {edge_off:.3f} dB — "
        "the weight is not biting"
    )


def test_the_shelf_slope_gate_reads_the_crossover_not_the_driver():
    """The shelf stage's own instance of #1817."""
    grid_hz = np.geomspace(150.0, 20_000.0, 512)
    measured_db = crossover_response_db(grid_hz, _HIGHPASS)
    level_mask = (grid_hz >= radiating_band_hz(_HIGHPASS)[0]) & (grid_hz <= 18_000.0)
    target = branch_target(_HIGHPASS, grid_hz)
    assert target is not None
    shape_db = target.centred_on(level_mask).shape_db

    band = (grid_hz >= 800.0) & (grid_hz <= 18_000.0)
    log2f = np.log2(grid_hz[band])
    raw_slope = float(np.polyfit(log2f, measured_db[band], 1)[0])
    deshaped_slope = float(
        np.polyfit(log2f, (measured_db - shape_db)[band], 1)[0]
    )

    assert raw_slope == pytest.approx(5.6957, abs=0.01)
    assert raw_slope > SHELF_SLOPE_THRESHOLD_DB_PER_OCT
    assert deshaped_slope == pytest.approx(0.0, abs=0.01)
    assert deshaped_slope < SHELF_SLOPE_THRESHOLD_DB_PER_OCT


def test_cuts_are_deliberately_not_contribution_weighted():
    """A deliberate departure from #1968: only GAIN is weighted and bounded out there."""
    magnitude_db = crossover_response_db(_FREQS_HZ, _LOWPASS) + _bell(2600.0, 6.0, 0.25)
    resp = _driver_response("woofer", magnitude_db)
    envelope = compose_envelope(
        "woofer", resp, excited_band_hz=(150.0, 6000.0),
        mic_tier="reference", driver_class="unknown",
    )
    fit = fit_driver_linearization(
        resp, envelope,
        vocabulary=FitVocabulary(allow_boost=True),
        radiating_band_hz=radiating_band_hz(_LOWPASS),
        target=branch_target(_LOWPASS, envelope.freqs_hz),
    )
    edge_hz = radiating_band_hz(_LOWPASS)[1]
    beyond = [f for f in fit.filters if f.freq > edge_hz and f.gain < 0.0]
    assert beyond, (
        "a bump past the radiating edge must still attract a CUT; only GAIN "
        f"is bounded out there (filters: {fit.filters})"
    )
