# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Pure analysis of an excitation-program capture (crossover conductor W1)."""

from __future__ import annotations

import dataclasses
import json
import logging
import functools
import math
from types import SimpleNamespace
from fractions import Fraction

import numpy as np
import pytest

from jasper.audio_measurement.program_analysis.response import (
    _aligned_branch_tf,
    _gate_floor_hz,
    _ripple_db,
    branch_level_bands_hz,
    predicted_branch_sum,
    summed_model_residual_delay_us,
    driver_response,
)
from scipy.signal import butter, fftconvolve, resample_poly, sosfilt, sosfreqz

from jasper.active_speaker.run.analysis_record import analysis_json
from jasper.active_speaker.plan.programs import POSE_KIND_SEAT, SEAT_LEVEL
from jasper.audio_measurement.response import deconv, gating, snr_policy
from jasper.audio_measurement import program_analysis
from jasper.audio_measurement.program_analysis import dispatch as program_analysis_dispatch
from jasper.audio_measurement.program_analysis import model as program_analysis_model
from jasper.audio_measurement.response.alignment import (
    GCC_UPSAMPLE,
    _gcc_correlation,
    _gcc_local_peak_snap,
    gcc_phat,
)
from jasper.audio_measurement.response.quality_model import DRIVER
from jasper.audio_measurement.mic.wired_capture import WIRED_POST_ROLL_S
from jasper.audio_measurement.stimulus.frequency_band import FrequencyBand
from jasper.audio_measurement.mic.calibration import MicSensitivity
from jasper.audio_measurement.response.level import stimulus_level
from jasper.audio_measurement.stimulus.program import (
    AMBIENT_SEGMENT_ID,
    KIND_SUMMED_SWEEP,
    KIND_SWEEP,
    PROGRAM_PHASE_MEASURE,
    RoleBand,
    _finalize,
    _occurrence_suffix,
    build_check_program,
    build_level_probe_program,
    build_measure_program,
    build_summed_level_probe_program,
    build_verify_program,
    occurrence_index,
    render_program_pcm,
)
from jasper.audio_measurement.response.comparison_bands import branch_snr_band_hz, overlap_band_hz
from jasper.audio_measurement.program_analysis import alignment_pairs, dispatch
from jasper.audio_measurement.program_analysis.summary import timing_fit_json as summary_timing_fit_json
from jasper.audio_measurement.program_analysis.timing_verification import timing_next_action
from jasper.audio_measurement.program_analysis.summed_fit import alignment_delay_grid, fit_summed_alignment, summed_fit_comparator
from jasper.audio_measurement.program_analysis.model import (
    ANALYSIS_NFFT,
    AppliedAlignment,
    DriverResponse,
    SummedAlignmentReference,
    ALIGNMENT_DELAY_EXCEEDS_SEARCH_WINDOW,
    ALIGNMENT_FLATNESS_MAX_STEPS,
    ALIGNMENT_FLATNESS_STEP_US,
    ALIGNMENT_SNR_REFUSAL_VERDICT,
    AMBIENT_NONSTATIONARITY_DB,
    CAPTURE_BOUND_MARGIN_S,
    GAIN_MAX_DIGITAL_PEAK_DBFS,
    GCC_SNAP_RADIUS_PERIODS,
    SWEEP_LOCATE_CONFIDENCE_FLOOR,
    ILL_CONDITIONED_PROTECTION_DEEMBEDDING,
    GAIN_BOUND_CAPTURE_FLOOR,
    GAIN_BOUND_DEGENERATE_AMBIENT,
    GAIN_BOUND_FLAT_TARGET,
    GAIN_BOUND_NO_AMBIENT_EVIDENCE,
    GAIN_BOUND_PILOT_SNR,
    GAIN_BOUND_ROOM_SNR,
    LINEARITY_SNR_BIAS_BUDGET_FRACTION,
    LINEARITY_TOLERANCE_DB,
    MEASURE_SNR_SOLVE_MARGIN_DB,
    PILOT_MIN_SNR_DB,
    SWEEP_PEAK_TO_RMS_DB,
    AlignmentEstimate,
    PilotObservation,
    DRIVER_SNR_ALIGNMENT_KEY,
    CHANNEL_MAP_TARGET_RISE_DB,
    CHANNEL_MAP_MIN_ISOLATION_DB,
    MAX_DRIFT_PPM,
    GLITCH_RESIDUAL_SAMPLES,
    DriftEstimate,
    DISCONTINUITY_UNRESOLVED,
    sweep_band_crest_factor_db,
)
from jasper.audio_measurement.program_analysis.model import (
    ALIGNMENT_OK,
    IR_POST_MS,
    IR_PRE_MS,
    ConfiguredPathConditioningError,
    MeasurementGeometry,
    MeasurementPriors,
)
from jasper.audio_measurement.program_analysis.response import deconvolve_window, solve_branch_trims
from jasper.audio_measurement.program_analysis.summary import analysis_diagnostic_summary
from jasper.audio_measurement.program_analysis.dispatch import analyze_program_capture
from jasper.audio_measurement.program_analysis.locate import locate_global_offset, locate_segments
from jasper.audio_measurement.program_analysis.summary import (
    driver_alignment_snr_verdict,
    driver_snr_verdict,
)
from jasper.audio_measurement.program_analysis.check import (
    _ambient_from_capture,
    _band_exclusive_pieces,
    _solve_gain_plan,
    AMBIENT_MIN_USABLE_FRACTION,
    clears_snr_floor,
    ambient_rows_in_band,
    channel_map_isolation_db,
)
from jasper.audio_measurement.program_analysis.dispatch import (
    _build_candidate,
    _compose_configured_path_ir,
)
from jasper.audio_measurement.program_analysis.drift import estimate_drift
from jasper.audio_measurement.program_analysis.signals import _band_average_db, _complex_tf, _peak_dbfs
from jasper.active_speaker.graph.branch_chain import crossover_response_complex, radiating_band_hz
from jasper.active_speaker.declaration.crossover_section import CrossoverSection
from jasper.active_speaker.run import take_verdict as _capture_dispatch
from jasper.active_speaker.refusals import REASON_CAPTURE_OVERRUN, REASON_LOCATE_FAILED
from jasper.active_speaker.declaration.driver_protection import driver_protection_profile
from jasper.active_speaker.declaration.excitation_limits import resolve_driver_excitation_ceilings
from tests._flat_lin_corpus import (
    CDHORN_CALIBRATION,
    CDHORN_ROOT,
    CORPUS_CALIBRATION_SIGN_CONVENTION,
    requires_cdhorn,
    sweep_anchored_global_offset,
)
from tests._log_events import event_field_maps, event_fields

SR = 48_000
FC_HZ = 1600.0
GLOBAL_OFFSET = 1234


def _roles() -> list[RoleBand]:
    return [
        RoleBand("woofer", 0, FrequencyBand(150.0, 6000.0)),
        RoleBand("tweeter", 1, FrequencyBand(300.0, 20000.0)),
    ]


def _band_impulse(delay: int, f_lo: float, f_hi: float, amp: float, n: int = 4096) -> np.ndarray:
    """A band-passed impulse at ``delay`` samples — a synthetic driver IR."""
    imp = np.zeros(n)
    imp[delay] = amp
    spectrum = np.fft.rfft(imp)
    freqs = np.fft.rfftfreq(n, 1.0 / SR)
    spectrum[(freqs < f_lo) | (freqs > f_hi)] = 0.0
    return np.fft.irfft(spectrum, n)


def _synthesize(
    program,
    *,
    woofer_ir: np.ndarray,
    tweeter_ir: np.ndarray,
    global_offset: int = GLOBAL_OFFSET,
    epsilon: float = 0.0,
    noise: float = 1e-4,
    seed: int = 0,
) -> np.ndarray:
    pcm = render_program_pcm(program)
    mono = np.zeros(pcm.shape[0], dtype=np.float64)
    if pcm.shape[1] >= 1:
        mono += fftconvolve(pcm[:, 0], woofer_ir)[: pcm.shape[0]]
    if pcm.shape[1] >= 2:
        mono += fftconvolve(pcm[:, 1], tweeter_ir)[: pcm.shape[0]]
    cap = np.concatenate([np.zeros(global_offset), mono, np.zeros(20_000)])
    if epsilon != 0.0:
        frac = Fraction(1.0 + epsilon).limit_denominator(500_000)
        cap = resample_poly(cap, frac.numerator, frac.denominator)
    if noise:
        cap = cap + np.random.default_rng(seed).normal(0.0, noise, cap.size)
    return cap


def _transfers(sections_by_role):
    """What the HOST hands the kernel: per-role ``freqs -> complex response``."""
    return {
        role: functools.partial(crossover_response_complex, sections=sections)
        for role, sections in sections_by_role.items()
    }


def _configured_path_priors(protection, configured, *, tweeter_sign=-1):
    return MeasurementPriors(
        crossover_fc_hz=FC_HZ,
        measurement_protection_response_by_role=protection,
        configured_crossover_response_by_role=configured,
        configured_polarity_sign_by_role={"woofer": 1, "tweeter": tweeter_sign},
    )


@pytest.mark.parametrize("polarity_amp,expected_polarity", [(0.7, "normal"), (-0.7, "inverted")])
def test_measure_round_trip_recovers_drift_delay_polarity_trims(forecast_trims, polarity_amp, expected_polarity):
    # The 2 dB gain-plan asymmetry makes the trim assertion fail if the
    # deconvolution stops dividing the drive out.
    prog = build_measure_program(
        {"woofer": -11.0, "tweeter": -13.0}, _roles(),
        sweep_durations={"woofer": 0.8, "tweeter": 0.6},
    )
    d_w = 200
    tau_true = 25  # tweeter arrives 25 samples LATER than the woofer
    eps = 80e-6
    woofer_ir = _band_impulse(d_w, 150.0, 6000.0, 1.0)
    tweeter_ir = _band_impulse(d_w + tau_true, 300.0, 20000.0, polarity_amp)
    cap = _synthesize(prog, woofer_ir=woofer_ir, tweeter_ir=tweeter_ir, epsilon=eps)

    res = analyze_program_capture(
        prog, cap, SR,
        priors=MeasurementPriors(crossover_fc_hz=FC_HZ),
        geometry=MeasurementGeometry(),  # d=0 ⇒ no parallax
    )

    assert res.drift is not None
    assert res.drift.epsilon_ppm == pytest.approx(eps * 1e6, abs=2.0)
    assert not res.glitch_detected

    # Tweeter LATER ⇒ delay_us = D_w − D_t < 0.
    expected_delay_us = -tau_true / SR * 1e6
    assert res.alignment is not None
    assert res.alignment.delay_us == pytest.approx(expected_delay_us, abs=5.0)

    assert res.alignment.polarity == expected_polarity

    trims = forecast_trims
    assert trims["woofer"] == pytest.approx(20.0 * np.log10(0.7), abs=0.3)
    assert trims["tweeter"] == pytest.approx(0.0, abs=0.3)


@pytest.fixture
def forecast_trims(monkeypatch) -> dict[str, float]:
    """The trims the candidate's forecast last used: the candidate stores none (ADR-0466)."""
    seen: dict[str, float] = {}
    solve = dispatch.solve_branch_trims

    def spy(*args, **kwargs):
        result = solve(*args, **kwargs)
        seen["woofer"], seen["tweeter"] = float(result[0]), float(result[1])
        return result

    monkeypatch.setattr(dispatch, "solve_branch_trims", spy)
    return seen


def test_configured_path_conditioning_accepts_both_inclusive_boundaries():
    floor = 10.0 ** (-12.0 / 20.0)
    limit = 10.0 ** (12.0 / 20.0)

    impulse = np.zeros(64)
    impulse[3] = 1.0
    priors = _configured_path_priors(
        {"woofer": lambda f: np.full(f.shape, floor, dtype=np.complex128)},
        {"woofer": lambda f: np.full(f.shape, floor * limit, dtype=np.complex128)},
        tweeter_sign=1,
    )
    composed = _compose_configured_path_ir(
        "woofer", impulse, SR, (0.0, SR / 2), priors
    )
    np.testing.assert_allclose(composed, impulse * limit, rtol=1e-12, atol=1e-12)


@pytest.mark.parametrize("edge", ["lo", "hi"])
def test_configured_path_required_mask_frequency_edges_are_inclusive(edge):
    # The edge must land exactly ON an FFT bin: off-grid, >= and > agree and
    # this test cannot see the difference.
    n = 64
    freqs = np.fft.rfftfreq(n, 1.0 / SR)  # 750.0 Hz bins at SR = 48 kHz
    lo_hz, hi_hz = float(freqs[4]), float(freqs[8])  # 3000.0, 6000.0
    violating_hz = lo_hz if edge == "lo" else hi_hz
    assert np.count_nonzero(freqs == violating_hz) == 1, "edge is not on a bin"
    outside_hz = float(freqs[3] if edge == "lo" else freqs[9])

    floor = 10.0 ** (-12.0 / 20.0)

    def _priors_with_p_underfloor_at(bad_hz):
        def protection(f):
            out = np.ones(f.shape, dtype=np.complex128)
            out[f == bad_hz] = floor * 0.5  # one bin, clearly under the floor
            return out
        return _configured_path_priors(
            {"woofer": protection},
            {"woofer": lambda f: np.ones(f.shape, dtype=np.complex128)},
            tweeter_sign=1,
        )

    impulse = np.zeros(n)
    impulse[3] = 1.0

    with pytest.raises(ConfiguredPathConditioningError, match="P below -12 dB"):
        _compose_configured_path_ir(
            "woofer", impulse, SR, (lo_hz, hi_hz),
            _priors_with_p_underfloor_at(violating_hz),
        )
    # One bin outside: without this half, a mask one bin too wide would pass.
    composed = _compose_configured_path_ir(
        "woofer", impulse, SR, (lo_hz, hi_hz),
        _priors_with_p_underfloor_at(outside_hz),
    )
    assert np.all(np.isfinite(composed))


@pytest.mark.parametrize(
    ("case", "message"),
    [
        ("p_nonfinite", "non-finite P"),
        ("c_nonfinite", "non-finite C"),
        ("p_underfloor", "P below -12 dB"),
        ("ratio_over", r"C/P above \+12 dB"),
        ("s_nonfinite", "non-finite S"),
    ],
)
def test_configured_path_conditioning_refuses_without_clipping(case, message):
    floor = 10.0 ** (-12.0 / 20.0)
    limit = 10.0 ** (12.0 / 20.0)
    p_value, c_value = 1.0, 1.0
    if case == "p_nonfinite": p_value = np.nan
    if case == "c_nonfinite": c_value = np.inf
    if case == "p_underfloor": p_value = floor * (1.0 - 1e-6)
    if case == "ratio_over": c_value = limit * (1.0 + 1e-6)

    impulse = np.zeros(64)
    impulse[3] = np.nan if case == "s_nonfinite" else 1.0
    priors = _configured_path_priors(
        {"woofer": lambda f: np.full(f.shape, p_value, dtype=np.complex128)},
        {"woofer": lambda f: np.full(f.shape, c_value, dtype=np.complex128)},
        tweeter_sign=1,
    )
    with pytest.raises(
        ConfiguredPathConditioningError,
        match=f"{ILL_CONDITIONED_PROTECTION_DEEMBEDDING}.*{message}",
    ) as exc_info:
        _compose_configured_path_ir("woofer", impulse, SR, (0.0, SR / 2), priors)
    assert exc_info.value.slug == ILL_CONDITIONED_PROTECTION_DEEMBEDDING
    # Only the |P| < floor branch may set the flag: it selects the household copy.
    assert exc_info.value.protection_floor is (case == "p_underfloor")


def test_conditioning_binds_on_candidate_required_bins_not_the_driven_band():
    def priors(candidate_band):
        # P = HP4@1200, C = HP4@2400: |P| crosses the -12 dB floor at ~918 Hz.
        return dataclasses.replace(
            _configured_path_priors(
                _transfers({"woofer": (CrossoverSection(1200.0, 4, True),)}),
                _transfers({"woofer": (CrossoverSection(2400.0, 4, True),)}),
                tweeter_sign=1,
            ),
            candidate_required_band_hz_by_role={"woofer": candidate_band},
        )

    impulse = np.zeros(4096)
    impulse[7] = 1.0
    driven = (600.0, 20000.0)

    # The driven bins under the floor are not candidate-required.
    composed = _compose_configured_path_ir(
        "woofer", impulse, SR, driven, priors((1200.0, 20000.0)),
    )
    assert np.all(np.isfinite(composed))

    with pytest.raises(ConfiguredPathConditioningError, match="P below -12 dB"):
        _compose_configured_path_ir(
            "woofer", impulse, SR, driven, priors((600.0, 20000.0)),
        )


# The live fixed-Fc checkpoint, from jts3's own declarations. The driven bands
# are derived on every run, so a change of the sweep-floor derivation fails here
# and not on the bench. The ±12 dB limits and the required-bin mask are copies
# here: the conditioning tests above guard those.
_CHECKPOINT_FC_HZ = 2000.0
# ``max_effective_peak_dbfs`` is filler: the band derivation never reads it.
_CHECKPOINT_DECLARED_TARGETS = {
    "woofer": {
        "target_id": "mono:woofer",
        "target_fingerprint": "checkpoint-woofer",
        "role": "woofer",
        "hard_excitation_band_hz": [45, 4000],
        "measurement_band_hz": [60, 4000],
        "required_protection_filters": [],
        "level_duration_limits": {"max_effective_peak_dbfs": -65.0},
    },
    "tweeter": {
        "target_id": "mono:tweeter",
        "target_fingerprint": "checkpoint-tweeter",
        "role": "tweeter",
        # Makes a 2000 Hz high-pass legal: exactly this style's class minimum.
        "driver_style": "compression_driver",
        "hard_excitation_band_hz": [1600, 20_000],
        "measurement_band_hz": [2000, 18_000],
        "required_protection_filters": [
            {"kind": "highpass", "cutoff_hz": 2000,
             "minimum_slope_db_per_octave": 24},
        ],
        "level_duration_limits": {"max_effective_peak_dbfs": -65.0},
    },
}
# The realized graph is LR4; the declaration states only a MINIMUM slope.
_CHECKPOINT_PROTECTION = {
    "woofer": (), "tweeter": (CrossoverSection(2000.0, 4, True),),
}


def _checkpoint_driven_hz():
    """Each role's swept band, derived the way a live session derives it."""
    profile = {"targets": list(_CHECKPOINT_DECLARED_TARGETS.values())}
    roles = [
        RoleBand(
            role, channel,
            resolve_driver_excitation_ceilings(
                profile, target["target_fingerprint"],
            )[0],
        )
        for channel, (role, target) in enumerate(
            _CHECKPOINT_DECLARED_TARGETS.items()
        )
    ]
    program = build_measure_program(
        {"woofer": -11.0, "tweeter": -13.0}, roles,
        sweep_durations={"woofer": 0.8, "tweeter": 0.6},
    )
    return {
        seg.role: (seg.f1_hz, seg.f2_hz)
        for seg in (program.segment("sweep_w"), program.segment("sweep_t"))
    }


_CHECKPOINT_DRIVEN_HZ = _checkpoint_driven_hz()


def _checkpoint_priors(fc_hz, protection):
    configured = {"woofer": (CrossoverSection(fc_hz, 4, False),),
                  "tweeter": (CrossoverSection(fc_hz, 4, True),)}
    lo, hi = overlap_band_hz(fc_hz)
    return dataclasses.replace(
        _configured_path_priors(
            _transfers(protection), _transfers(configured), tweeter_sign=1,
        ),
        crossover_fc_hz=fc_hz,
        # An independent copy of ``crossover.analysis_priors.candidate_required_band_hz``:
        # a drift in the owner must disagree here.
        candidate_required_band_hz_by_role={
            role: (min(radiating_band_hz(sec)[0], lo),
                   max(radiating_band_hz(sec)[1], hi))
            for role, sec in configured.items()
        },
    )


def test_the_live_checkpoint_declarations_compose():
    # Left: derived from the declaration. Right: what jts3 was read to sweep.
    assert _CHECKPOINT_DRIVEN_HZ == {
        "woofer": (150.0, 4000.0), "tweeter": (1600.0, 20000.0),
    }
    declared_hp = _CHECKPOINT_DECLARED_TARGETS["tweeter"]
    corner_hz = declared_hp["required_protection_filters"][0]["cutoff_hz"]
    assert _CHECKPOINT_PROTECTION["tweeter"][0].fc_hz == corner_hz
    assert driver_protection_profile(
        "tweeter", driver_style=declared_hp["driver_style"],
    ).min_highpass_hz == corner_hz

    impulse = np.zeros(16_384)
    impulse[9] = 1.0
    priors = _checkpoint_priors(_CHECKPOINT_FC_HZ, _CHECKPOINT_PROTECTION)
    for role, driven in _CHECKPOINT_DRIVEN_HZ.items():
        composed = _compose_configured_path_ir(role, impulse, SR, driven, priors)
        assert np.all(np.isfinite(composed)), role

    # The tweeter's driven floor (1600 Hz) is 0.8x its 2000 Hz protection corner,
    # where an LR4 is at -10.79 dB: 1.21 dB over the -12 dB refusal. That margin
    # limits how low an Fc candidate may go.
    floor_db = -12.0
    at_floor = np.abs(crossover_response_complex(
        np.array([_CHECKPOINT_DRIVEN_HZ["tweeter"][0]]),
        _CHECKPOINT_PROTECTION["tweeter"]))[0]
    assert 20 * np.log10(at_floor) == pytest.approx(-10.786, abs=0.01)
    assert 20 * np.log10(at_floor) - floor_db == pytest.approx(1.214, abs=0.01)
    # On the analysis grid the edge is the first bin at or above 1600 Hz
    # (1602.54 Hz), so the refusal sees 1.25 dB.
    freqs = np.fft.rfftfreq(impulse.size, 1.0 / SR)
    edge = freqs[freqs >= _CHECKPOINT_DRIVEN_HZ["tweeter"][0]][0]
    on_grid = np.abs(crossover_response_complex(
        np.array([edge]), _CHECKPOINT_PROTECTION["tweeter"]))[0]
    assert on_grid == pytest.approx(0.290190, abs=1e-6)
    assert 20 * np.log10(on_grid) - floor_db == pytest.approx(1.254, abs=0.01)
    assert 20 * np.log10(on_grid) - floor_db > 0.0, "the checkpoint must admit"
    woofer_p = np.abs(crossover_response_complex(
        freqs, _CHECKPOINT_PROTECTION["woofer"]))
    assert woofer_p.min() == pytest.approx(1.0, abs=1e-12)


@pytest.mark.parametrize(
    ("corner_hz", "admits"),
    # |P| at the 1602.54 Hz edge bin hits the -12 dB floor at a 2100.15 Hz corner.
    [(2000.0, True), (2100.0, True), (2200.0, False), (2617.0, False)],
)
def test_a_higher_declared_protection_corner_is_the_refusing_direction(
    corner_hz, admits,
):
    impulse = np.zeros(16_384)
    impulse[9] = 1.0
    protection = {"woofer": (), "tweeter": (CrossoverSection(corner_hz, 4, True),)}
    priors = _checkpoint_priors(_CHECKPOINT_FC_HZ, protection)
    call = functools.partial(
        _compose_configured_path_ir, "tweeter", impulse, SR,
        _CHECKPOINT_DRIVEN_HZ["tweeter"], priors,
    )
    if admits:
        assert np.all(np.isfinite(call()))
    else:
        with pytest.raises(ConfiguredPathConditioningError, match="P below -12 dB"):
            call()


def test_configured_path_refuses_a_segment_with_no_declared_band():
    """No declared sweep band is missing evidence, not ill-conditioning."""
    priors = _configured_path_priors(
        _transfers({"woofer": (CrossoverSection(300.0, 4, True),)}),
        _transfers({"woofer": (CrossoverSection(FC_HZ, 4, True),)}), tweeter_sign=1,
    )
    with pytest.raises(ValueError, match="woofer sweep segment has no declared band") as exc:
        _compose_configured_path_ir("woofer", np.zeros(64), SR, None, priors)
    assert not isinstance(exc.value, ConfiguredPathConditioningError)


def test_measure_negative_drift_round_trip():
    """ε < 0 is a slow capture clock."""
    prog = build_measure_program(
        {"woofer": -11.0, "tweeter": -13.0}, _roles(),
        sweep_durations={"woofer": 0.8, "tweeter": 0.6},
    )
    tau_true = 25
    eps = -80e-6
    cap = _synthesize(
        prog,
        woofer_ir=_band_impulse(200, 150.0, 6000.0, 1.0),
        tweeter_ir=_band_impulse(200 + tau_true, 300.0, 20000.0, 0.7),
        epsilon=eps,
    )
    res = analyze_program_capture(prog, cap, SR, priors=MeasurementPriors(crossover_fc_hz=FC_HZ))
    assert res.drift.epsilon_ppm == pytest.approx(eps * 1e6, abs=2.0)
    assert not res.glitch_detected
    assert res.alignment.delay_us == pytest.approx(-tau_true / SR * 1e6, abs=5.0)
    assert res.alignment.status == ALIGNMENT_OK


def test_delay_beyond_search_window_is_refused():
    """A delay outside ±search_window is refused, not clamped with some confidence."""
    prog = build_measure_program(
        {"woofer": -11.0, "tweeter": -13.0}, _roles(),
        sweep_durations={"woofer": 0.8, "tweeter": 0.6},
    )
    tau_true = 110  # beyond the default 2 ms ⇒ 96-sample window
    cap = _synthesize(
        prog,
        woofer_ir=_band_impulse(200, 150.0, 6000.0, 1.0),
        tweeter_ir=_band_impulse(200 + tau_true, 300.0, 20000.0, 0.7),
        epsilon=0.0,
    )
    res = analyze_program_capture(prog, cap, SR, priors=MeasurementPriors(crossover_fc_hz=FC_HZ))
    assert res.alignment.status == ALIGNMENT_DELAY_EXCEEDS_SEARCH_WINDOW
    assert res.alignment.confidence == 0.0
    assert res.candidate.confidence == 0.0


def test_delay_near_search_window_edge_is_accurate():
    prog = build_measure_program(
        {"woofer": -11.0, "tweeter": -13.0}, _roles(),
        sweep_durations={"woofer": 0.8, "tweeter": 0.6},
    )
    tau_true = 90  # inside the 96-sample window, 6 samples from the edge
    cap = _synthesize(
        prog,
        woofer_ir=_band_impulse(200, 150.0, 6000.0, 1.0),
        tweeter_ir=_band_impulse(200 + tau_true, 300.0, 20000.0, 0.7),
        epsilon=0.0,
    )
    res = analyze_program_capture(prog, cap, SR, priors=MeasurementPriors(crossover_fc_hz=FC_HZ))
    assert res.alignment.status == ALIGNMENT_OK
    assert res.alignment.confidence > 0.0
    assert res.alignment.delay_us == pytest.approx(-tau_true / SR * 1e6, abs=5.0)


def test_oversized_capture_is_bounded_and_still_analyzes():
    """A stuck recording is cut to program + margin before any full-rate FFT (1 GB Pi)."""
    prog = build_measure_program(
        {"woofer": -11.0, "tweeter": -13.0}, _roles(),
        sweep_durations={"woofer": 0.6, "tweeter": 0.5},
    )
    tau_true = 30
    cap = _synthesize(
        prog,
        woofer_ir=_band_impulse(200, 150.0, 6000.0, 1.0),
        tweeter_ir=_band_impulse(200 + tau_true, 300.0, 20000.0, 0.8),
        epsilon=0.0,
    )
    bound_samples = prog.total_samples + int(CAPTURE_BOUND_MARGIN_S * SR)
    stuck = np.concatenate([
        cap, np.random.default_rng(9).normal(0.0, 1e-4, 30 * SR)
    ])
    assert stuck.size > bound_samples
    res = analyze_program_capture(prog, stuck, SR, priors=MeasurementPriors(crossover_fc_hz=FC_HZ))
    assert not res.glitch_detected
    assert res.alignment.delay_us == pytest.approx(-tau_true / SR * 1e6, abs=5.0)


def test_channel_map_fails_on_swapped_channels():
    """A driver fed out-of-band content gives no linear output, so its pilot
    window holds noise and not in-band energy."""
    roles = [
        RoleBand("woofer", 0, FrequencyBand(150.0, 1200.0)),
        RoleBand("tweeter", 1, FrequencyBand(2500.0, 20000.0)),
    ]
    chk = build_check_program(roles, ambient_s=1.0, pilot_duration_s=0.5)
    pcm = render_program_pcm(chk)

    def _deep_plant(delay, f_lo, f_hi, amp):
        single = _band_impulse(delay, f_lo, f_hi, 1.0)
        return amp * fftconvolve(single, single)  # stopband dB doubles

    woofer_plant = _deep_plant(200, 150.0, 1200.0, 1.0)
    tweeter_plant = _deep_plant(225, 2500.0, 20000.0, 0.8)

    def _capture(ch0_plant, ch1_plant, seed):
        mono = (
            fftconvolve(pcm[:, 0], ch0_plant)[: pcm.shape[0]]
            + fftconvolve(pcm[:, 1], ch1_plant)[: pcm.shape[0]]
        )
        cap = np.concatenate([np.zeros(500), mono, np.zeros(5000)])
        return cap + np.random.default_rng(seed).normal(0.0, 3e-5, cap.size)

    correct = analyze_program_capture(
        chk, _capture(woofer_plant, tweeter_plant, 11), SR, priors=MeasurementPriors(),
    )
    assert correct.channel_map_ok is True

    swapped = analyze_program_capture(
        chk, _capture(tweeter_plant, woofer_plant, 12), SR, priors=MeasurementPriors(),
    )
    assert swapped.channel_map_ok is False


def test_measure_uses_check_ambient_for_snr_verdicts():
    prog = build_measure_program(
        {"woofer": -11.0, "tweeter": -13.0}, _roles(),
        sweep_durations={"woofer": 0.6, "tweeter": 0.5},
    )
    cap = _synthesize(
        prog,
        woofer_ir=_band_impulse(200, 150.0, 6000.0, 1.0),
        tweeter_ir=_band_impulse(225, 300.0, 20000.0, 0.7),
        epsilon=0.0,
    )
    ambient = {
        "schema_version": 1,
        "bands": [
            {"band_id": "mid", "band_hz": [1000.0, 4000.0], "level_dbfs": -90.0},
        ],
    }
    res = analyze_program_capture(
        prog, cap, SR,
        priors=MeasurementPriors(crossover_fc_hz=FC_HZ, ambient_report=ambient),
    )
    woofer = next(r for r in res.driver_responses if r.role == "woofer")
    assert woofer.snr is not None
    assert woofer.snr["decision_class"] == "magnitude"
    res_none = analyze_program_capture(
        prog, cap, SR, priors=MeasurementPriors(crossover_fc_hz=FC_HZ),
    )
    assert all(r.snr is None for r in res_none.driver_responses)


# #1830: the per-driver SNR verdict must measure the level played. Deconvolution
# cancels the drive, so a verdict read from that domain cannot see the level.

# The CROSSOVER_SNR_BANDS_HZ entries that overlap (FC_HZ/2, FC_HZ*2).
SNR_RELEVANT_BAND_IDS = ("transition", "mid")
SNR_DRIVE_BACKOFF_DB = -20.0


def _check_measured_ambient(sigma: float, seed: int = 7) -> dict:
    chk = build_check_program(_roles(), ambient_s=4.0, pilot_duration_s=0.5)
    pcm = render_program_pcm(chk)
    mono = (
        fftconvolve(pcm[:, 0], _band_impulse(200, 150.0, 6000.0, 1.0))[: pcm.shape[0]]
        + fftconvolve(pcm[:, 1], _band_impulse(225, 300.0, 20000.0, 0.7))[: pcm.shape[0]]
    )
    cap = np.concatenate([np.zeros(500), mono, np.zeros(5000)])
    cap = cap + np.random.default_rng(seed).normal(0.0, sigma, cap.size)
    res = analyze_program_capture(chk, cap, SR, priors=MeasurementPriors())
    assert res.ambient_report is not None and res.ambient_report["bands"]
    # A RAW-domain report. If CHECK ever emits a deconvolved one, the verdict's
    # signal side must change with it.
    assert snr_policy.unwrap_noise_report(res.ambient_report)[0] == "raw"
    return res.ambient_report


def _measure_snr_bands(ambient_report, *, drive_offset_db: float, sigma: float):
    """{band_id: entry} of the woofer's per-band SNR at a given drive level."""
    prog = build_measure_program(
        {"woofer": -11.0 + drive_offset_db, "tweeter": -13.0 + drive_offset_db},
        _roles(), sweep_durations={"woofer": 0.6, "tweeter": 0.5},
    )
    cap = _synthesize(
        prog,
        woofer_ir=_band_impulse(200, 150.0, 6000.0, 1.0),
        tweeter_ir=_band_impulse(225, 300.0, 20000.0, 0.7),
        epsilon=0.0,
        noise=sigma,
    )
    res = analyze_program_capture(
        prog, cap, SR,
        priors=MeasurementPriors(crossover_fc_hz=FC_HZ, ambient_report=ambient_report),
        geometry=MeasurementGeometry(),
    )
    woofer = next(r for r in res.driver_responses if r.role == "woofer")
    assert woofer.snr is not None
    return woofer.snr, {b["band_id"]: b for b in woofer.snr["bands"]}


def test_measure_snr_verdict_moves_with_the_measurement_level():
    """A 20 dB quieter MEASURE into an unchanged room must read 20 dB worse."""
    sigma = 3e-4
    ambient = _check_measured_ambient(sigma)

    loud_block, loud = _measure_snr_bands(ambient, drive_offset_db=0.0, sigma=sigma)
    _quiet_block, quiet = _measure_snr_bands(
        ambient, drive_offset_db=SNR_DRIVE_BACKOFF_DB, sigma=sigma,
    )

    assert loud_block["relevant_hz"] == [FC_HZ / 2.0, FC_HZ * 2.0]
    for band_id in SNR_RELEVANT_BAND_IDS:
        lo, hi = loud[band_id]["band_hz"]
        assert hi > FC_HZ / 2.0 and lo < FC_HZ * 2.0

    # Per band_id, not `worst_relevant`: which band wins a tie is not the subject.
    for band_id in SNR_RELEVANT_BAND_IDS:
        moved = quiet[band_id]["estimated_snr_db"] - loud[band_id]["estimated_snr_db"]
        assert moved == pytest.approx(SNR_DRIVE_BACKOFF_DB, abs=0.5), (
            f"{band_id} SNR moved {moved:.2f} dB for a "
            f"{SNR_DRIVE_BACKOFF_DB:.0f} dB quieter measurement — the verdict is "
            "being read out of the drive-invariant deconvolved domain again"
        )
        assert loud[band_id]["method"] == "fft_band_power_difference"


def test_measure_backed_off_into_a_noisy_room_reports_insufficient():
    # Chosen so the loud arm clears `snr_ok_db` in both bands and the 20 dB
    # back-off puts both under `snr_warn_db`.
    sigma = 1.2e-2
    room = _check_measured_ambient(sigma)

    loud_block, loud = _measure_snr_bands(room, drive_offset_db=0.0, sigma=sigma)
    quiet_block, quiet = _measure_snr_bands(
        room, drive_offset_db=SNR_DRIVE_BACKOFF_DB, sigma=sigma,
    )

    assert loud_block["verdict"] == "ok", (
        "control arm must pass, or the failing arm proves nothing"
    )
    assert quiet_block["verdict"] == "insufficient"
    for band_id in SNR_RELEVANT_BAND_IDS:
        assert loud[band_id]["estimated_snr_db"] >= DRIVER.snr_ok_db
        assert loud[band_id]["verdict"] == "ok"
        entry = quiet[band_id]
        assert entry["estimated_snr_db"] < DRIVER.snr_warn_db
        assert entry["verdict"] == "insufficient"
        assert entry["shortfall_db"] > 0.0


def test_driver_snr_verdict_is_absent_rather_than_computed_across_domains():
    """A raw noise report with no raw capture gives NO verdict, never a
    cross-domain one."""
    ir = _band_impulse(200, 150.0, 6000.0, 1.0)
    raw_report = {"schema_version": 1, "bands": [
        {"band_id": "mid", "band_hz": [1000.0, 4000.0], "level_dbfs": -90.0},
    ]}

    unpaired = driver_response(
        "woofer", ir, SR, calibration=None, ambient_report=raw_report,
        fc_hz=FC_HZ, capture_segment=None,
    )
    assert unpaired.snr is None

    deconvolved = driver_response(
        "woofer", ir, SR, calibration=None,
        ambient_report={**raw_report, "domain": "deconvolved"},
        fc_hz=FC_HZ, capture_segment=None,
    )
    assert deconvolved.snr is not None
    mid = next(b for b in deconvolved.snr["bands"] if b["band_id"] == "mid")
    assert mid["method"] == "deconvolved_band_difference"

    # A capture truncated before this sweep.
    degenerate = driver_response(
        "woofer", ir, SR, calibration=None, ambient_report=raw_report,
        fc_hz=FC_HZ, capture_segment=np.zeros(0),
    )
    assert degenerate.snr is not None
    assert degenerate.snr["bands"] == []
    assert degenerate.snr["verdict"] == "unknown"
    assert degenerate.snr["worst_relevant"] is None


def test_diagnostic_summary_names_the_band_behind_each_driver_snr_pair():
    """#2613"""
    ir = _band_impulse(200, 150.0, 6000.0, 1.0)
    ambient = {"schema_version": 1, "domain": "deconvolved", "bands": [
        {"band_id": "mid", "band_hz": [1000.0, 4000.0], "level_dbfs": -90.0},
    ]}
    resp = driver_response(
        "woofer", ir, SR, calibration=None, ambient_report=ambient,
        fc_hz=FC_HZ, capture_segment=None,
    )
    worst = resp.snr["worst_relevant"]
    assert worst["band_id"] == "mid"

    summary = analysis_diagnostic_summary(program_analysis_model.ProgramAnalysis(
        phase=PROGRAM_PHASE_MEASURE, stimulus_id="test", locations=(),
        driver_responses=(resp,),
    ))
    assert summary["woofer_snr_band"] == worst["band_id"]
    assert summary["woofer_snr_db"] == worst["estimated_snr_db"]
    assert summary["woofer_snr_verdict"] == worst["verdict"]


def test_diagnostic_summary_snr_band_is_none_not_a_stand_in_label():
    """`worst_band_verdict` can select a band that carries no `band_id`."""
    resp = program_analysis_model.DriverResponse(
        role="tweeter",
        freqs_hz=np.linspace(100.0, 20000.0, 64),
        magnitude_db=np.zeros(64),
        complex_tf=np.ones(64, dtype=complex),
        gating={"applied": True, "window_ms": 8.0},
        snr={"worst_relevant": {
            "band_id": None, "estimated_snr_db": -1.2, "verdict": "insufficient",
        }},
        validity_floor_hz=None,
    )
    summary = analysis_diagnostic_summary(program_analysis_model.ProgramAnalysis(
        phase=PROGRAM_PHASE_MEASURE, stimulus_id="test", locations=(),
        driver_responses=(resp,),
    ))
    assert summary["tweeter_snr_band"] is None
    # Present with None, not absent.
    assert "tweeter_snr_band" in summary
    assert summary["tweeter_snr_verdict"] == "insufficient"


def test_diagnostic_summary_alignment_snr_trio_is_none_when_the_block_predates_it():
    """A ``snr`` dict with no ``"alignment"`` key must not raise: the three keys
    are present with ``None``."""
    resp = program_analysis_model.DriverResponse(
        role="tweeter",
        freqs_hz=np.linspace(100.0, 20000.0, 64),
        magnitude_db=np.zeros(64),
        complex_tf=np.ones(64, dtype=complex),
        gating={"applied": True, "window_ms": 8.0},
        snr={"worst_relevant": {
            "band_id": "mid", "estimated_snr_db": 30.0, "verdict": "ok",
        }},
        validity_floor_hz=None,
    )
    summary = analysis_diagnostic_summary(program_analysis_model.ProgramAnalysis(
        phase=PROGRAM_PHASE_MEASURE, stimulus_id="test", locations=(),
        driver_responses=(resp,),
    ))
    assert summary["tweeter_alignment_snr_db"] is None
    assert summary["tweeter_alignment_snr_verdict"] is None
    assert summary["tweeter_alignment_snr_band"] is None
    assert "tweeter_alignment_snr_db" in summary
    assert "tweeter_alignment_snr_verdict" in summary
    assert "tweeter_alignment_snr_band" in summary


@pytest.mark.parametrize(
    "label,capture_len,anchor,expected",
    [
        ("anchor past the capture end", 1000, 5_000_000, 0),
        # numpy clamps a stop more negative than -size to an empty slice, so this
        # case passes with a naive `min(size, anchor + n)` stop too.
        ("anchor far before the capture", 1000, -10**6, 0),
        # `anchor + n_samples` lands in (-capture_len, 0): a naive stop is then an
        # offset from the END, and returns the wrong region as if it were the sweep.
        ("anchor before the capture, stop lands negative", 1000, -29_000, 0),
        ("partial overlap at the capture tail", 1000, 998, 2),
    ],
)
def test_raw_sweep_segment_clamps_instead_of_raising(
    label, capture_len, anchor, expected,
):
    prog = build_measure_program(
        {"woofer": -11.0, "tweeter": -13.0}, _roles(),
        sweep_durations={"woofer": 0.6, "tweeter": 0.5},
    )
    seg = prog.segment("sweep_w")
    got = program_analysis.response._raw_sweep_segment(np.zeros(capture_len), seg, anchor)
    assert got.size == expected, label


def test_raw_sweep_segment_returns_the_whole_scheduled_segment():
    prog = build_measure_program(
        {"woofer": -11.0, "tweeter": -13.0}, _roles(),
        sweep_durations={"woofer": 0.6, "tweeter": 0.5},
    )
    seg = prog.segment("sweep_w")
    full = np.zeros(seg.n_samples + 200)
    assert program_analysis.response._raw_sweep_segment(full, seg, 100).size == seg.n_samples


def test_measure_no_drift_delay_is_tight():
    prog = build_measure_program(
        {"woofer": -11.0, "tweeter": -13.0}, _roles(),
        sweep_durations={"woofer": 0.8, "tweeter": 0.6},
    )
    tau_true = 40
    cap = _synthesize(
        prog,
        woofer_ir=_band_impulse(200, 150.0, 6000.0, 1.0),
        tweeter_ir=_band_impulse(200 + tau_true, 300.0, 20000.0, 0.9),
        epsilon=0.0,
    )
    res = analyze_program_capture(prog, cap, SR, priors=MeasurementPriors(crossover_fc_hz=FC_HZ))
    assert res.alignment.delay_us == pytest.approx(-tau_true / SR * 1e6, abs=5.0)
    assert res.drift.epsilon_ppm == pytest.approx(0.0, abs=2.0)


@pytest.mark.parametrize("sweeps", [1, 2, 3])
def test_measure_repeat_responses_recover_the_primary_magnitude(sweeps):
    """The stimuli are identical through one synthetic IR, so the repeats agree."""
    prog = build_measure_program(
        {"woofer": -11.0, "tweeter": -13.0}, _roles(),
        sweep_durations={"woofer": 0.6, "tweeter": 0.5}, repeat_count=sweeps,
    )
    cap = _synthesize(
        prog,
        woofer_ir=_band_impulse(200, 150.0, 6000.0, 1.0),
        tweeter_ir=_band_impulse(225, 300.0, 20000.0, 0.7),
        epsilon=0.0,
    )
    res = analyze_program_capture(prog, cap, SR, priors=MeasurementPriors(crossover_fc_hz=FC_HZ))
    assert not res.glitch_detected
    # One sweep of a driver has no second one to read a drift from.
    assert set(res.drift.per_role_epsilon_ppm) == ({"woofer", "tweeter"} if sweeps > 1 else set())

    by_role = {resp.role: resp for resp in res.driver_responses}
    assert set(by_role) == {"woofer", "tweeter"}
    for role, resp in by_role.items():
        assert resp.repeat_index is None
        assert [r.repeat_index for r in resp.repeat_responses] == list(range(1, sweeps))
        mask = (resp.freqs_hz > 500.0) & (resp.freqs_hz < 2000.0)
        assert mask.any()
        for repeat in resp.repeat_responses:
            assert repeat.role == role
            assert repeat.repeat_responses == ()
            diff_db = np.abs(resp.magnitude_db[mask] - repeat.magnitude_db[mask])
            assert float(diff_db.max()) < 0.5  # bit-identical stimuli, noise-level agreement


@pytest.mark.parametrize("n", [0, 1, 2, 5])
def test_sweep_occurrence_index_round_trips_through_occurrence_suffix(n):
    """``_sweep_occurrences_by_role`` groups the located sweeps by this inverse."""
    assert occurrence_index(f"sweep_w{_occurrence_suffix(n)}") == n


def test_dropped_buffer_glitch_is_detected():
    prog = build_measure_program(
        {"woofer": -11.0, "tweeter": -13.0}, _roles(),
        sweep_durations={"woofer": 0.8, "tweeter": 0.6},
    )
    cap = _synthesize(
        prog,
        woofer_ir=_band_impulse(200, 150.0, 6000.0, 1.0),
        tweeter_ir=_band_impulse(225, 300.0, 20000.0, 0.7),
        epsilon=0.0,
    )
    # Cut between the two woofer sweeps: their separation shrinks ⇒ out-of-band ε.
    mid = cap.size // 2
    glitched = np.concatenate([cap[:mid], cap[mid + 128:]])
    res = analyze_program_capture(prog, glitched, SR, priors=MeasurementPriors(crossover_fc_hz=FC_HZ))
    assert res.glitch_detected
    assert res.drift.glitch_detected


def test_clean_capture_is_not_flagged_as_glitch():
    prog = build_measure_program(
        {"woofer": -11.0, "tweeter": -13.0}, _roles(),
        sweep_durations={"woofer": 0.8, "tweeter": 0.6},
    )
    cap = _synthesize(
        prog,
        woofer_ir=_band_impulse(200, 150.0, 6000.0, 1.0),
        tweeter_ir=_band_impulse(260, 300.0, 20000.0, 0.7),
        epsilon=40e-6,
    )
    res = analyze_program_capture(prog, cap, SR, priors=MeasurementPriors(crossover_fc_hz=FC_HZ))
    assert not res.glitch_detected
    # Real drift must not read as a timeline step (#1765).
    assert res.drift.glitch_inputs == ()
    assert res.drift.discontinuity_samples == 0.0
    assert res.drift.discontinuity_after_segment == ""


def test_midcapture_splice_is_attributed_to_a_discontinuity_not_drift():
    prog = build_measure_program(
        {"woofer": -11.0, "tweeter": -13.0}, _roles(),
        sweep_durations={"woofer": 0.8, "tweeter": 0.6},
    )
    cap = _synthesize(
        prog,
        woofer_ir=_band_impulse(200, 150.0, 6000.0, 1.0),
        tweeter_ir=_band_impulse(225, 300.0, 20000.0, 0.7),
        epsilon=0.0,
    )
    # Splice in the quiet gap between sweep_w and sweep_t (#1765).
    sweep_w = prog.segment("sweep_w")
    cut = GLOBAL_OFFSET + sweep_w.start_sample + sweep_w.n_samples + 4_000
    spliced = np.concatenate([cap[:cut], np.zeros(64), cap[cut:]])

    res = analyze_program_capture(
        prog, spliced, SR, priors=MeasurementPriors(crossover_fc_hz=FC_HZ),
    )
    assert res.glitch_detected
    # The residual guard catches this class; the ppm bound does not.
    assert "residual_desync" in res.drift.glitch_inputs
    assert "epsilon_out_of_bound" not in res.drift.glitch_inputs
    assert abs(res.drift.epsilon_ppm) < MAX_DRIFT_PPM
    assert res.drift.discontinuity_samples == pytest.approx(64.0, abs=2.0)
    assert res.drift.discontinuity_after_segment == "sweep_w"


def _pre_d7_max_residual(prog, locations, epsilon):
    """Reads the residual off the INTEGER locate."""
    groups: dict[str, list[float]] = {}
    for loc in locations:
        if loc.kind != KIND_SWEEP:
            continue
        start = prog.segment(loc.segment_id).start_sample
        groups.setdefault(loc.role, []).append(
            loc.located_start - start * (1.0 + epsilon)
        )
    out = 0.0
    for resids in groups.values():
        mean = sum(resids) / len(resids)
        out = max(out, max(abs(r - mean) for r in resids))
    return out


def test_integer_locate_lobe_hop_on_a_clean_capture_is_not_a_desync():
    """The guard must not fire below the resolution of its own estimator: an
    integer argmax hops between early lobes by a few samples."""
    prog = build_measure_program(
        {"woofer": -11.0, "tweeter": -13.0}, _roles(),
        sweep_durations={"woofer": 0.8, "tweeter": 0.6},
    )
    cap = _synthesize(
        prog,
        woofer_ir=_band_impulse(200, 150.0, 6000.0, 1.0),
        tweeter_ir=_band_impulse(260, 300.0, 20000.0, 0.7),
        epsilon=40e-6,
    )
    res = analyze_program_capture(
        prog, cap, SR, priors=MeasurementPriors(crossover_fc_hz=FC_HZ),
    )
    assert not res.glitch_detected

    # On a TWEETER occurrence: on this fixture the tweeter owns the reported max,
    # so a woofer hop would leave `max_residual_samples` untouched.
    hopped_locations = [
        dataclasses.replace(loc, located_start=loc.located_start + 4)
        if loc.segment_id == "sweep_t_rep"
        else loc
        for loc in res.locations
    ]
    clean = estimate_drift(prog, cap, SR, res.locations)
    hopped = estimate_drift(prog, cap, SR, hopped_locations)

    # A residual read off the integer locates does trip the gate.
    pre_d7 = _pre_d7_max_residual(prog, hopped_locations, hopped.epsilon_ppm / 1e6)
    assert pre_d7 == pytest.approx(3.0, abs=0.05)
    assert pre_d7 > GLITCH_RESIDUAL_SAMPLES

    # abs=1e-5 is about 6x the worst measured movement (1.65e-6 samples).
    assert hopped.max_residual_samples == pytest.approx(
        clean.max_residual_samples, abs=1e-5
    )
    assert hopped.max_residual_samples < 0.5
    assert "residual_desync" not in hopped.glitch_inputs
    assert not hopped.glitch_detected


@pytest.mark.parametrize(
    "after_segment, insert_samples, expect_rejected, expect_spread",
    [
        # #2533: a ~128-sample playback insertion after the SECOND tweeter sweep.
        ("sweep_t_rep", 128, True, 42.667),
        # The gate's small end.
        ("sweep_w", 4, True, 2.0),
        ("sweep_w", 2, False, 1.0),
    ],
)
def test_desync_guard_keeps_its_teeth_after_d7(
    after_segment, insert_samples, expect_rejected, expect_spread
):
    prog = build_measure_program(
        {"woofer": -11.0, "tweeter": -13.0}, _roles(),
        sweep_durations={"woofer": 0.8, "tweeter": 0.6},
    )
    cap = _synthesize(
        prog,
        woofer_ir=_band_impulse(200, 150.0, 6000.0, 1.0),
        tweeter_ir=_band_impulse(225, 300.0, 20000.0, 0.7),
        epsilon=0.0,
    )
    seg = prog.segment(after_segment)
    cut = GLOBAL_OFFSET + seg.start_sample + seg.n_samples + 4_000
    spliced = np.concatenate([cap[:cut], np.zeros(insert_samples), cap[cut:]])

    res = analyze_program_capture(
        prog, spliced, SR, priors=MeasurementPriors(crossover_fc_hz=FC_HZ),
    )
    assert res.drift.max_residual_samples == pytest.approx(expect_spread, abs=0.05)
    assert ("residual_desync" in res.drift.glitch_inputs) is expect_rejected
    # On a real step both estimators agree; they differ only on noise.
    assert _pre_d7_max_residual(
        prog, res.locations, res.drift.epsilon_ppm / 1e6
    ) == pytest.approx(res.drift.max_residual_samples, abs=0.01)


@pytest.mark.parametrize(
    "insert_samples, expect_slip, expect_residual_desync",
    [
        # At 48 kHz, +2 and +3 samples are 41 and 62 us of woofer-to-tweeter
        # error against a 20 us relative-phase budget.
        (0, False, False),
        # One sample is NOT caught. SLIP_GATE_SAMPLES says why.
        (1, False, False),
        (2, True, False),
        (3, True, False),
        # The spread guard fires too from +4.
        (4, True, True),
        (7, True, True),
    ],
)
def test_timeline_slip_gate_moves_the_floor_from_four_samples_to_two(
    insert_samples, expect_slip, expect_residual_desync
):
    prog = build_measure_program(
        {"woofer": -11.0, "tweeter": -13.0}, _roles(),
        sweep_durations={"woofer": 0.8, "tweeter": 0.6},
    )
    cap = _synthesize(
        prog,
        woofer_ir=_band_impulse(200, 150.0, 6000.0, 1.0),
        tweeter_ir=_band_impulse(225, 300.0, 20000.0, 0.7),
        epsilon=0.0,
    )
    seg = prog.segment("sweep_w")
    cut = GLOBAL_OFFSET + seg.start_sample + seg.n_samples + 4_000
    spliced = (
        np.concatenate([cap[:cut], np.zeros(insert_samples), cap[cut:]])
        if insert_samples
        else cap
    )

    res = analyze_program_capture(
        prog, spliced, SR, priors=MeasurementPriors(crossover_fc_hz=FC_HZ),
    )
    inputs = res.drift.glitch_inputs
    assert ("timeline_slip" in inputs) is expect_slip, (
        f"+{insert_samples} samples: glitch_inputs={inputs}, "
        f"step={res.drift.discontinuity_samples}"
    )
    assert ("residual_desync" in inputs) is expect_residual_desync
    if expect_slip:
        # A forensic reader needs the rejected size, not only the reject.
        assert res.drift.discontinuity_samples == pytest.approx(
            insert_samples, abs=0.5
        )
        assert res.drift.discontinuity_after_segment == "sweep_w"


def test_diagnostic_summary_says_WHY_the_gate_window_is_what_it_is():
    prog = build_measure_program(
        {"woofer": -11.0, "tweeter": -13.0}, _roles(),
        sweep_durations={"woofer": 0.8, "tweeter": 0.6},
    )
    cap = _synthesize(
        prog,
        woofer_ir=_band_impulse(200, 150.0, 6000.0, 1.0),
        tweeter_ir=_band_impulse(225, 300.0, 20000.0, 0.7),
        epsilon=0.0,
    )
    res = analyze_program_capture(
        prog, cap, SR, priors=MeasurementPriors(crossover_fc_hz=FC_HZ),
    )
    summary = analysis_diagnostic_summary(res)

    assert summary["woofer_gate_floor_source"] == gating.FLOOR_SEARCH_BOUND
    assert summary["tweeter_gate_floor_source"] == gating.FLOOR_SEARCH_BOUND
    assert summary["woofer_gate_window_ms"] == pytest.approx(
        gating.SEARCH_T_MAX_MS, abs=0.05
    )
    assert summary["woofer_validity_floor_hz"] == pytest.approx(
        1000.0 / gating.SEARCH_T_MAX_MS, rel=0.02
    )


def test_discontinuity_reaches_the_durable_diagnostic_summary():
    """#1765"""
    prog = build_measure_program(
        {"woofer": -11.0, "tweeter": -13.0}, _roles(),
        sweep_durations={"woofer": 0.8, "tweeter": 0.6},
    )
    cap = _synthesize(
        prog,
        woofer_ir=_band_impulse(200, 150.0, 6000.0, 1.0),
        tweeter_ir=_band_impulse(225, 300.0, 20000.0, 0.7),
        epsilon=0.0,
    )
    sweep_w = prog.segment("sweep_w")
    cut = GLOBAL_OFFSET + sweep_w.start_sample + sweep_w.n_samples + 4_000
    spliced = np.concatenate([cap[:cut], np.zeros(64), cap[cut:]])

    res = analyze_program_capture(
        prog, spliced, SR, priors=MeasurementPriors(crossover_fc_hz=FC_HZ),
    )
    summary = analysis_diagnostic_summary(res)
    assert summary["glitch_detected"] is True
    assert "residual_desync" in summary["glitch_inputs"]
    assert summary["discontinuity_samples"] == pytest.approx(64.0, abs=2.0)
    assert summary["discontinuity_after_segment"] == "sweep_w"


@pytest.mark.parametrize(
    "confidence,expect_unresolved",
    [
        pytest.param(0.0298, True, id="real-incident-0.0298"),
        # The boundary itself: pins the exact comparison operator.
        pytest.param(0.3, False, id="at-floor-0.3-is-trusted"),
        pytest.param(0.2999, True, id="just-below-floor-0.2999-is-not"),
    ],
)
def test_unlocatable_sweeps_report_unresolved_not_a_fabricated_discontinuity(
    confidence, expect_unresolved,
):
    """#1839"""
    prog = build_measure_program(
        {"woofer": -11.0, "tweeter": -13.0}, _roles(),
        sweep_durations={"woofer": 0.8, "tweeter": 0.6},
    )
    cap = _synthesize(
        prog,
        woofer_ir=_band_impulse(200, 150.0, 6000.0, 1.0),
        tweeter_ir=_band_impulse(225, 300.0, 20000.0, 0.7),
        epsilon=0.0,
    )
    sweep_w = prog.segment("sweep_w")
    cut = GLOBAL_OFFSET + sweep_w.start_sample + sweep_w.n_samples + 4_000
    spliced = np.concatenate([cap[:cut], np.zeros(64), cap[cut:]])

    res = analyze_program_capture(
        prog, spliced, SR, priors=MeasurementPriors(crossover_fc_hz=FC_HZ),
    )
    # With trusted sweeps this fixture does resolve a step.
    assert res.drift.discontinuity_samples == pytest.approx(64.0, abs=2.0)

    sweep_locs = [
        dataclasses.replace(loc, confidence=confidence)
        for loc in res.locations
        if loc.kind == KIND_SWEEP
    ]
    drift = estimate_drift(prog, spliced, SR, sweep_locs)
    if expect_unresolved:
        assert drift.discontinuity_samples == DISCONTINUITY_UNRESOLVED
        assert drift.discontinuity_after_segment == ""
    else:
        assert drift.discontinuity_samples == pytest.approx(64.0, abs=2.0)
        assert drift.discontinuity_after_segment == "sweep_w"


def test_discontinuity_unresolved_survives_the_durable_diagnostic_summary():
    drift = DriftEstimate(
        epsilon_ppm=0.0,
        max_residual_samples=0.0,
        glitch_detected=False,
        discontinuity_samples=DISCONTINUITY_UNRESOLVED,
        discontinuity_after_segment="",
    )
    analysis = program_analysis_model.ProgramAnalysis(
        phase=PROGRAM_PHASE_MEASURE, stimulus_id="test", locations=(), drift=drift,
    )
    summary = analysis_diagnostic_summary(analysis)
    assert summary["discontinuity_samples"] == DISCONTINUITY_UNRESOLVED


def test_glitch_log_event_survives_an_unresolved_discontinuity(caplog):
    prog = build_measure_program(
        {"woofer": -11.0, "tweeter": -13.0}, _roles(),
        sweep_durations={"woofer": 0.8, "tweeter": 0.6},
    )
    cap = _synthesize(
        prog,
        woofer_ir=_band_impulse(200, 150.0, 6000.0, 1.0),
        tweeter_ir=_band_impulse(225, 300.0, 20000.0, 0.7),
        epsilon=0.0,
        noise=5.0,  # deliberately buries the sweeps far under the noise floor
    )
    with caplog.at_level(logging.WARNING, logger="jasper.audio_measurement.program_analysis"):
        res = analyze_program_capture(
            prog, cap, SR, priors=MeasurementPriors(crossover_fc_hz=FC_HZ),
        )
    assert res.glitch_detected
    assert res.drift.discontinuity_samples == DISCONTINUITY_UNRESOLVED
    fields = event_fields(caplog, "program_analysis.glitch")
    assert fields["discontinuity_samples"] == "unresolved"


def test_clip_run_detection():
    prog = build_measure_program(
        {"woofer": -11.0, "tweeter": -13.0}, _roles(),
        sweep_durations={"woofer": 0.6, "tweeter": 0.5},
    )
    cap = _synthesize(
        prog,
        woofer_ir=_band_impulse(200, 150.0, 6000.0, 1.0),
        tweeter_ir=_band_impulse(225, 300.0, 20000.0, 0.7),
        epsilon=0.0,
    )
    sweep_w = prog.segment("sweep_w")
    start = GLOBAL_OFFSET + sweep_w.start_sample + 500
    cap[start:start + 8] = 1.0
    res = analyze_program_capture(prog, cap, SR, priors=MeasurementPriors(crossover_fc_hz=FC_HZ))
    clipped = {loc.segment_id: loc.clipped for loc in res.locations}
    assert clipped["sweep_w"] is True
    assert clipped["sweep_t"] is False


def test_locator_robust_to_large_global_offset():
    prog = build_measure_program(
        {"woofer": -11.0, "tweeter": -13.0}, _roles(),
        sweep_durations={"woofer": 0.6, "tweeter": 0.5},
    )
    tau_true = 30
    for offset in (0, int(0.5 * SR)):
        cap = _synthesize(
            prog,
            woofer_ir=_band_impulse(200, 150.0, 6000.0, 1.0),
            tweeter_ir=_band_impulse(200 + tau_true, 300.0, 20000.0, 0.8),
            global_offset=offset,
            epsilon=0.0,
        )
        res = analyze_program_capture(prog, cap, SR, priors=MeasurementPriors(crossover_fc_hz=FC_HZ))
        assert res.alignment.delay_us == pytest.approx(-tau_true / SR * 1e6, abs=5.0)


def test_gcc_confidence_is_never_nan_even_for_a_silent_capture():
    """A downstream gate relies on no NaN from either block."""
    silence = np.zeros(2048, dtype=np.float64)

    cc, m = _gcc_correlation(
        silence, silence, sample_rate=SR, band_hz=(800.0, 3200.0), upsample=16,
    )
    assert cc.size == m
    assert np.all(np.isfinite(cc)), "the magnitude clamp is what keeps this finite"

    _lag, _sign, conf, _at_edge = gcc_phat(
        silence, silence, sample_rate=SR, band_hz=(800.0, 3200.0),
        upsample=16, max_lag_samples=200,
    )
    assert not np.isnan(conf)
    assert conf == 0.0, "no evidence at all reads as no confidence, not as NaN"

    base = _band_impulse(400, 800.0, 3200.0, 1.0, n=2048)
    _l, _s, real_conf, _e = gcc_phat(
        np.roll(base, 30), base, sample_rate=SR, band_hz=(800.0, 3200.0),
        upsample=16, max_lag_samples=200,
    )
    assert not np.isnan(real_conf)
    assert 0.0 <= real_conf <= 1.0


def test_delay_sign_convention_tweeter_earlier_is_positive():
    """positive delay_us ⇒ tweeter arrives EARLIER ⇒ delay the tweeter branch."""
    prog = build_measure_program(
        {"woofer": -11.0, "tweeter": -13.0}, _roles(),
        sweep_durations={"woofer": 0.6, "tweeter": 0.5},
    )
    d_w, d_t = 260, 200
    cap = _synthesize(
        prog,
        woofer_ir=_band_impulse(d_w, 150.0, 6000.0, 1.0),
        tweeter_ir=_band_impulse(d_t, 300.0, 20000.0, 0.9),
        epsilon=0.0,
    )
    res = analyze_program_capture(prog, cap, SR, priors=MeasurementPriors(crossover_fc_hz=FC_HZ))
    # D_w − D_t = 60 samples.
    assert res.alignment.delay_us > 0
    assert res.alignment.delay_us == pytest.approx((d_w - d_t) / SR * 1e6, abs=5.0)


def _alignment_capture(sweep_count, eps, *, noise=0.0):
    prog = build_measure_program(
        {"woofer": -11.0, "tweeter": -13.0}, _roles(),
        sweep_durations={"woofer": 0.8, "tweeter": 0.6},
    )
    sweeps = [seg for seg in prog.segments if seg.kind == KIND_SWEEP]
    omitted = {seg.segment_id for seg in sweeps[sweep_count:]}
    prog = _finalize(prog.phase, prog.channels, [
        seg for seg in prog.segments if seg.segment_id not in omitted
    ], prog.total_samples)
    tau_true = 25
    cap = _synthesize(
        prog,
        woofer_ir=_band_impulse(200, 150.0, 6000.0, 1.0),
        tweeter_ir=_band_impulse(200 + tau_true, 300.0, 20000.0, 0.7),
        epsilon=eps, noise=noise,
    )
    offset, *_ = locate_global_offset(prog, cap, SR)
    irs = {seg.segment_id: deconvolve_window(
        cap, seg, offset + seg.start_sample, SR, epsilon=eps,
    ) for seg in sweeps[:sweep_count]}
    return prog, cap, offset, irs, -tau_true / SR * 1e6


def test_single_pair_anchor_corrects_clock_drift_with_noise():
    eps = 80e-6
    prog, cap, offset, irs, expected_delay_us = _alignment_capture(2, eps, noise=1e-4)
    geometry = MeasurementGeometry(driver_spacing_m=0.15)
    result = alignment_pairs.estimate_adjacent_alignment(
        cap, prog, SR, offset, eps, FC_HZ, geometry, MeasurementPriors(), irs,
        woofer_role="woofer",
    )
    seg_w, seg_t = prog.segment("sweep_w"), prog.segment("sweep_t")
    measured_gap = (alignment_pairs._rectified_peak_sample(irs[seg_t.segment_id][0])
                    - alignment_pairs._rectified_peak_sample(irs[seg_w.segment_id][0]))
    drift = eps * (seg_t.start_sample - seg_w.start_sample)
    expected_anchor_us = -(measured_gap - drift) / SR * 1e6 - geometry.parallax_us()
    assert result.anchor_delay_us == pytest.approx(expected_anchor_us, abs=1e-9)
    assert result.snapped_delay_us == pytest.approx(expected_delay_us - geometry.parallax_us(), abs=2.0)
    assert result.alignment_pair_count == 1
    assert result.alignment_drift_residual_us is None


@pytest.mark.parametrize("sweep_count,eps", [(2, 80e-6), (3, 80e-6), (4, -80e-6)])
def test_adjacent_alignment_cancels_clock_drift(sweep_count, eps):
    """The schedule epsilon is wrong; the known sweep stretch keeps deconvolution sharp."""
    prog, cap, offset, irs, expected_delay_us = _alignment_capture(sweep_count, eps)
    result = alignment_pairs.estimate_adjacent_alignment(
        cap, prog, SR, offset, 0.0, FC_HZ, MeasurementGeometry(), MeasurementPriors(), irs,
        woofer_role="woofer",
    )
    sweeps = [seg for seg in prog.segments if seg.kind == KIND_SWEEP]
    first_drift_us = eps * (sweeps[1].start_sample - sweeps[0].start_sample) / SR * 1e6
    assert result.status == ALIGNMENT_OK
    if sweep_count == 2:
        assert result.snapped_delay_us - expected_delay_us == pytest.approx(-first_drift_us, abs=2.0)
        assert abs(result.snapped_delay_us - expected_delay_us) > 100.0
    else:
        assert result.snapped_delay_us == pytest.approx(expected_delay_us, abs=2.0)
        assert result.delay_us == pytest.approx(expected_delay_us, abs=2.0)
        expected_residual = -eps * (sweeps[2].start_sample - sweeps[0].start_sample) / SR * 1e6
        assert result.alignment_drift_residual_us == pytest.approx(expected_residual, abs=3.0)
    analysis = program_analysis_model.ProgramAnalysis(prog.phase, prog.stimulus_id, (), alignment=result)
    for fields in (analysis_diagnostic_summary(analysis), analysis_json(analysis)):
        assert fields["alignment_pair_count"] == sweep_count - 1
        assert fields["alignment_pair_spread_us"] == pytest.approx(result.alignment_pair_spread_us, abs=.0005)
        if sweep_count == 2:
            assert fields["alignment_drift_residual_us"] is None
        else:
            assert fields["alignment_drift_residual_us"] == pytest.approx(result.alignment_drift_residual_us, abs=.0005)
        assert "inter_sweep_drift_us" not in fields
    assert result.alignment_pair_spread_us == pytest.approx(
        0.0 if sweep_count == 2 else abs(expected_residual), abs=3.0,
    )


def _combine_test_pairs(monkeypatch, pairs):
    prog = build_measure_program({"woofer": -11.0, "tweeter": -13.0}, _roles())
    irs = {seg.segment_id: (np.zeros(32), 0) for seg in prog.segments if seg.kind == KIND_SWEEP}
    estimates = iter(pairs)
    monkeypatch.setattr(alignment_pairs, "_estimate_alignment", lambda *a, **kw: next(estimates))
    return alignment_pairs.estimate_adjacent_alignment(
        np.zeros(32), prog, SR, 0, 0.0, FC_HZ, MeasurementGeometry(), MeasurementPriors(), irs,
        woofer_role="woofer",
    )


def _test_pair_estimates():
    return [AlignmentEstimate(
        delay_us=-130.0, raw_delay_us=-100.0, parallax_us=30.0,
        polarity="inverted", polarity_sign=-1, confidence=.9 - .05 * i,
        anchor_delay_us=140.0, snapped_delay_us=194.0,
    ) for i in range(5)]


@pytest.mark.parametrize("refused", [(0,), (1,), (2,), (3,), (4,), (1, 3), (0, 1, 2, 3, 4)])
def test_adjacent_alignment_excludes_refused_pairs(monkeypatch, refused):
    pairs = _test_pair_estimates()
    for i in refused:
        pairs[i] = dataclasses.replace(
            pairs[i], status=ALIGNMENT_DELAY_EXCEEDS_SEARCH_WINDOW, confidence=0.0,
            delay_us=9999.0, raw_delay_us=10029.0, anchor_delay_us=None, snapped_delay_us=None,
        )
    result = _combine_test_pairs(monkeypatch, pairs)
    if refused in ((1, 3), (0, 1, 2, 3, 4)):
        first = pairs[0]
        assert result == dataclasses.replace(
            first, alignment_pair_count=int(first.status == ALIGNMENT_OK),
            alignment_pair_spread_us=0.0 if first.status == ALIGNMENT_OK else None,
        )
    else:
        assert result == dataclasses.replace(
            next(pair for pair in pairs if pair.status == ALIGNMENT_OK),
            confidence=min(pair.confidence for pair in pairs if pair.status == ALIGNMENT_OK),
            alignment_pair_count=4, alignment_pair_spread_us=0.0, alignment_drift_residual_us=0.0,
        )


@pytest.mark.parametrize("outlier", [0, 2, 4])
def test_adjacent_alignment_median_resists_a_comb_hop(monkeypatch, outlier):
    pairs = _test_pair_estimates()
    shifted = pairs[outlier]
    pairs[outlier] = dataclasses.replace(shifted, **{
        field: getattr(shifted, field) + 400.0
        for field in ("delay_us", "raw_delay_us", "anchor_delay_us", "snapped_delay_us")
    })
    result = _combine_test_pairs(monkeypatch, pairs)
    for field in ("delay_us", "raw_delay_us", "anchor_delay_us", "snapped_delay_us"):
        assert getattr(result, field) == pytest.approx(getattr(shifted, field), abs=2.0)
    assert result.alignment_pair_count == 5
    assert result.alignment_pair_spread_us == pytest.approx(400.0)
    assert result.alignment_drift_residual_us == pytest.approx(0.0)


@pytest.mark.parametrize("missing", [(0,), (1,), (0, 2, 4), (1, 3), (0, 1, 2, 3, 4)])
def test_adjacent_alignment_uses_available_snaps(monkeypatch, missing):
    pairs = _test_pair_estimates()
    for i in missing:
        pairs[i] = dataclasses.replace(pairs[i], snapped_delay_us=None)
    result = _combine_test_pairs(monkeypatch, pairs)
    assert result.snapped_delay_us == (None if len(missing) == 5 else 194.0)
    assert result.anchor_delay_us == 140.0
    assert result.alignment_pair_count == (5 if len(missing) == 5 else 5 - len(missing))
    assert result.alignment_pair_spread_us == 0.0
    assert result.alignment_drift_residual_us == (0.0 if len(missing) == 1 else None)


@pytest.mark.parametrize("missing", [("sweep_w",), ("sweep_t",), ("sweep_w", "sweep_t")])
def test_measure_deconvolves_primaries_even_when_not_located(monkeypatch, missing):
    prog, cap, _, irs, _ = _alignment_capture(6, 0.0)
    locate = program_analysis.dispatch.locate_segments
    deconvolve = program_analysis.dispatch.deconvolve_window
    calls = []

    def located(*args):
        return [loc for loc in locate(*args) if loc.segment_id not in missing]

    def recorded(capture, segment, *args, **kwargs):
        calls.append(segment.segment_id)
        return deconvolve(capture, segment, *args, **kwargs)

    monkeypatch.setattr(program_analysis.dispatch, "locate_segments", located)
    monkeypatch.setattr(program_analysis.dispatch, "deconvolve_window", recorded)
    result = analyze_program_capture(prog, cap, SR, priors=MeasurementPriors(crossover_fc_hz=FC_HZ))
    assert sorted(calls) == sorted(irs)
    assert result.alignment.status == ALIGNMENT_OK
    assert result.alignment.alignment_pair_count == 5


def _fractional_band_impulse(
    delay: float, f_lo: float, f_hi: float, amp: float, n: int = 4096
) -> np.ndarray:
    """`_band_impulse` at a FRACTIONAL delay, built as a linear-phase ramp."""
    freqs = np.fft.rfftfreq(n, 1.0 / SR)
    spectrum = amp * np.exp(-2j * np.pi * freqs * delay / SR)
    spectrum[(freqs < f_lo) | (freqs > f_hi)] = 0.0
    return np.fft.irfft(spectrum, n)


@pytest.mark.parametrize("frac", [0.0, 0.2, 0.35, 0.5, 0.6, 0.8])
def test_alignment_anchor_resolves_below_one_sample(frac):
    lo, hi = 800.0, 3200.0
    true_gap = 9.0 + frac
    woofer_ir = _fractional_band_impulse(400.0, lo, hi, 1.0)
    tweeter_ir = _fractional_band_impulse(400.0 + true_gap, lo, hi, 0.8)

    argmax_gap = float(
        int(np.argmax(np.abs(tweeter_ir))) - int(np.argmax(np.abs(woofer_ir)))
    )
    assert argmax_gap.is_integer(), "premise: the bare argmax gap IS quantised"

    refined = (
        alignment_pairs._rectified_peak_sample(tweeter_ir)
        - alignment_pairs._rectified_peak_sample(woofer_ir)
    )
    # 0.05 samples is 1.04 us at 48 kHz — a twentieth of the argmax quantum.
    assert refined == pytest.approx(true_gap, abs=0.05)
    assert abs(refined - true_gap) <= abs(argmax_gap - true_gap)


def test_gcc_local_peak_snap_stays_near_anchor_despite_taller_far_peak():
    """A TALLER correlation peak ~250 µs from the anchor must not steer the snap."""
    fc_hz = 1600.0
    lo, hi = 800.0, 3200.0
    near = 8  # samples: the true near-anchor peak
    far = near + 12  # ~250 µs away at 48 kHz — well outside ±(period/6) ≈ 104 µs
    base = 400
    woofer_ir = _band_impulse(base, lo, hi, 1.0, n=4096)
    # A SMALLER near component plus a LARGER far one (the echo).
    tweeter_ir = (
        _band_impulse(base + near, lo, hi, 0.55, n=4096)
        + _band_impulse(base + far, lo, hi, 1.0, n=4096)
    )
    radius = SR / fc_hz * GCC_SNAP_RADIUS_PERIODS

    global_lag, _sign, _conf, _edge = gcc_phat(
        tweeter_ir, woofer_ir, sample_rate=SR, band_hz=(lo, hi),
        upsample=GCC_UPSAMPLE, max_lag_samples=200,
    )
    assert global_lag == pytest.approx(far, abs=1.5)

    # The main lobe blends toward the taller far peak, so the near maximum sits
    # a little past `near`, but inside the radius.
    snapped = _gcc_local_peak_snap(
        tweeter_ir, woofer_ir, sample_rate=SR, band_hz=(lo, hi),
        upsample=GCC_UPSAMPLE, anchor_lag_samples=float(near), radius_samples=radius,
    )
    assert snapped is not None
    assert abs(snapped - near) <= radius
    assert abs(snapped - far) > radius
    assert snapped < (near + far) / 2


def test_gcc_local_peak_snap_heals_anchor_jitter():
    """The integer argmax anchor moves ±1–2 samples between back-to-back captures."""
    fc_hz = 1600.0
    lo, hi = 800.0, 3200.0
    true_lag = 9
    base = 400
    woofer_ir = _band_impulse(base, lo, hi, 1.0, n=4096)
    tweeter_ir = _band_impulse(base + true_lag, lo, hi, 0.8, n=4096)
    radius = SR / fc_hz * GCC_SNAP_RADIUS_PERIODS

    snap_lo = _gcc_local_peak_snap(
        tweeter_ir, woofer_ir, sample_rate=SR, band_hz=(lo, hi),
        upsample=GCC_UPSAMPLE, anchor_lag_samples=float(true_lag - 1),
        radius_samples=radius,
    )
    snap_hi = _gcc_local_peak_snap(
        tweeter_ir, woofer_ir, sample_rate=SR, band_hz=(lo, hi),
        upsample=GCC_UPSAMPLE, anchor_lag_samples=float(true_lag + 1),
        radius_samples=radius,
    )
    assert snap_lo is not None and snap_hi is not None
    # 1 sample of jitter is 20.8 µs.
    assert abs(snap_lo - snap_hi) * 1e6 / SR < 3.0  # µs
    assert snap_lo == pytest.approx(true_lag, abs=0.5)


def test_gcc_local_peak_snap_falls_back_when_no_local_max_in_radius():
    """``None`` makes the caller keep the bare anchor."""
    lo, hi = 800.0, 3200.0
    base = 400
    woofer_ir = _band_impulse(base, lo, hi, 1.0, n=4096)
    tweeter_ir = _band_impulse(base + 6, lo, hi, 0.8, n=4096)  # peak at lag 6
    # Anchor on the rising flank: the apex at 6 is outside the ±2-sample window.
    snapped = _gcc_local_peak_snap(
        tweeter_ir, woofer_ir, sample_rate=SR, band_hz=(lo, hi),
        upsample=GCC_UPSAMPLE, anchor_lag_samples=3.0, radius_samples=2.0,
    )
    assert snapped is None


@pytest.mark.parametrize("snapped", [None, -30.0])
def test_build_candidate_banks_the_seed_it_scored(snapped):
    woofer_ir = np.zeros(8192)
    tweeter_ir = np.zeros(8192)
    woofer_ir[1000] = 1.0
    tweeter_ir[1011] = 1.0
    physical_gap_us = 3 / SR * 1e6
    # Argmax gap 11 samples minus drift 8 samples, no parallax.
    alignment = AlignmentEstimate(
        delay_us=-650.0, raw_delay_us=-650.0, parallax_us=0.0,
        polarity="normal", polarity_sign=1, polarity_agrees_with_sum=True,
        confidence=0.9, status=ALIGNMENT_OK,
        anchor_delay_us=-physical_gap_us, snapped_delay_us=snapped,
    )
    candidate = _build_candidate(
        woofer_ir, tweeter_ir, SR, 2000.0, "woofer", "tweeter",
        alignment, None, alignment_delay_bounds_us=(0.0, 1000.0),
    )
    assert candidate.snap_found is (snapped is not None)
    assert candidate.anchor_delay_us == pytest.approx(-physical_gap_us, abs=1e-9)
    if snapped is None:
        assert candidate.delay_us == pytest.approx(-physical_gap_us, abs=1e-9)
    assert candidate.snap_delta_us == pytest.approx(
        candidate.delay_us - candidate.anchor_delay_us, abs=1e-9,
    )

    seed = -physical_gap_us if snapped is None else snapped
    evidence = analysis_json(program_analysis_model.ProgramAnalysis(phase="measure", stimulus_id="seed", locations=(), candidate=candidate,
        alignment=dataclasses.replace(alignment, delay_us=candidate.delay_us, seed_delay_us=alignment.delay_us)))
    assert evidence["alignment_seed_delay_us"] == seed
    assert evidence["gcc_delay_us"] == -650.0
    assert evidence["refinement_delta_us"] == pytest.approx(candidate.delay_us - seed, abs=.001)


def test_build_candidate_anchor_overrides_wrong_periodic_gcc_lobe():
    woofer_ir = np.zeros(8192)
    tweeter_ir = np.zeros(8192)
    # Both peaks sit past IR_PRE_MS, so the direct-arrival windows share one
    # local origin and do not clip at index zero.
    woofer_ir[1000] = 1.0
    tweeter_ir[1011] = 1.0
    physical_gap_us = 3 / SR * 1e6
    gcc_seed_us = -650.0
    alignment = AlignmentEstimate(
        delay_us=gcc_seed_us,
        raw_delay_us=gcc_seed_us,
        parallax_us=0.0,
        polarity="normal",
        polarity_sign=1,
        polarity_agrees_with_sum=True,
        confidence=0.9,
        status=ALIGNMENT_OK,
        anchor_delay_us=-physical_gap_us,
        snapped_delay_us=None,
    )

    candidate = _build_candidate(
        woofer_ir,
        tweeter_ir,
        SR,
        2000.0,
        "woofer",
        "tweeter",
        alignment,
        None,
        alignment_delay_bounds_us=(0.0, 1000.0),
    )

    assert candidate.delay_us == pytest.approx(-physical_gap_us, abs=1e-9)
    assert candidate.anchor_delay_us == pytest.approx(-physical_gap_us, abs=1e-9)
    assert candidate.snap_found is False
    # The delta is ``committed − anchor``: an absent snap does not pin it.
    assert candidate.snap_delta_us == pytest.approx(
        candidate.delay_us - candidate.anchor_delay_us, abs=1e-9,
    )
    assert candidate.snap_delta_us == pytest.approx(0.0, abs=1e-9)
    assert candidate.predicted_ripple_db < 0.1


def _lr4_branches(fc_hz=2000.0, n_bins=4097, f_max_hz=24_000.0):
    """An LR4 pair: sums FLAT in matched polarity, nulls at the corner in reverse."""
    freqs = np.linspace(0.0, f_max_hz, n_bins)
    s = 1j * freqs / fc_hz
    butter2 = s * s + np.sqrt(2.0) * s + 1.0
    W = (1.0 / butter2) ** 2
    T = ((s * s) / butter2) ** 2
    return freqs, W, T


def test_the_timing_fit_bounds_its_grid_at_a_low_corner():
    high, step = alignment_delay_grid(2000.0, 0, 0, None)
    low, low_step = alignment_delay_grid(80.0, 0, 0, None)
    assert step == pytest.approx(ALIGNMENT_FLATNESS_STEP_US, rel=0.02)
    assert len(low) <= 2 * ALIGNMENT_FLATNESS_MAX_STEPS + 2
    assert low_step > step
    assert low_step * ALIGNMENT_FLATNESS_MAX_STEPS == pytest.approx(1e6 / 80, rel=1e-6)


def test_retention_sidecar_carries_the_alignment_decision_record():
    """The retained capture's sidecar says which objective committed the pair,
    what correlation answered, and whether the two agreed."""
    prog = build_measure_program(
        {"woofer": -11.0, "tweeter": -13.0}, _roles(),
        sweep_durations={"woofer": 0.8, "tweeter": 0.6},
    )
    cap = _synthesize(
        prog,
        woofer_ir=_band_impulse(200, 150.0, 6000.0, 1.0),
        tweeter_ir=_band_impulse(225, 300.0, 20000.0, -0.7),
        epsilon=0.0,
    )
    res = analyze_program_capture(
        prog, cap, SR, priors=MeasurementPriors(crossover_fc_hz=FC_HZ),
        geometry=MeasurementGeometry(),
    )
    summary = analysis_diagnostic_summary(res)
    # No summed capture, so no fit ran and nothing was committed (ADR-0464).
    assert (summary["alignment_objective"], summary["timing_verdict"]) == ("needs_measurement", "needs_measurement")
    assert summary["timing_needs"] == {"reason": "no_summed_capture"}
    assert summary["delay_us"] is None and summary["repeat_fits"] is None
    assert summary["seed_polarity"] == "inverted"
    assert summary["polarity_agrees_with_sum"] is None
    assert summary["left_anchor_lobe"] is False


def _refused_two_way_analysis(applied_alignment=None, *, ambient=None):
    ambient = ambient or {
        "schema_version": 1,
        "bands": [
            {"band_id": "low", "band_hz": [150.0, 1000.0], "level_dbfs": -90.0},
            {"band_id": "mid", "band_hz": [1000.0, 4000.0], "level_dbfs": -90.0},
            {"band_id": "high", "band_hz": [4000.0, 16000.0], "level_dbfs": -90.0},
        ],
    }
    prog = build_measure_program(
        {"woofer": -11.0, "tweeter": -48.0}, _roles(),
        sweep_durations={"woofer": 0.8, "tweeter": 0.6},
    )
    cap = _synthesize(
        prog,
        woofer_ir=_band_impulse(200, 150.0, 6000.0, 1.0),
        tweeter_ir=_band_impulse(225, 300.0, 20000.0, -0.7),
        epsilon=80e-6,
    )
    return analyze_program_capture(
        prog, cap, SR,
        priors=MeasurementPriors(
            crossover_fc_hz=FC_HZ, ambient_report=ambient,
            applied_alignment=applied_alignment,
        ),
        geometry=MeasurementGeometry(),
    )


def test_diagnostic_summary_alignment_snr_trio_is_distinct_from_the_magnitude_one():
    """#2640"""
    res = _refused_two_way_analysis()
    tweeter = next(r for r in res.driver_responses if r.role == "tweeter")
    alignment_worst = tweeter.snr[DRIVER_SNR_ALIGNMENT_KEY]["worst_relevant"]

    summary = analysis_diagnostic_summary(res)
    assert summary["tweeter_alignment_snr_db"] == alignment_worst["estimated_snr_db"]
    assert summary["tweeter_alignment_snr_verdict"] == alignment_worst["verdict"]
    assert summary["tweeter_alignment_snr_band"] == alignment_worst["band_id"]

    # At a -48 dB tweeter drive the two laws disagree.
    assert summary["tweeter_snr_verdict"] == "ok"
    assert summary["tweeter_alignment_snr_verdict"] == "insufficient"
    assert summary["tweeter_snr_verdict"] != summary["tweeter_alignment_snr_verdict"]


# `_driver_snr_block`'s six acoustic rows. Written out here, not imported, so that
# a renamed row fails. Most moved edges do not fail. #2613: a row that only
# OVERLAPS the decision window was admitted to the veto.
_SNR_ROWS_HZ = (
    ("sub_bass", 20.0, 80.0),
    ("bass", 80.0, 160.0),
    ("upper_bass", 160.0, 350.0),
    ("transition", 350.0, 1000.0),
    ("mid", 1000.0, 4000.0),
    ("treble", 4000.0, 12000.0),
)

# jts3's commissioned geometry, as in
# tests/fixtures/crossover_v2_alignment_incident_20260816/session_context.json.
# #2613 depends on Fc, the sweep edges and the SNR rows together: do not round Fc.
_JTS3_FC_HZ = 1648.7
_JTS3_WOOFER_BAND_HZ = (45.0, 4000.0)     # Epique E150HE-44; swept 150-4000
_JTS3_TWEETER_BAND_HZ = (1600.0, 20000.0)  # DE250-8; swept 1600-20000

# Flat, so a row's SNR says only whether the stimulus put energy in it.
_FLAT_AMBIENT = {
    "schema_version": 1,
    "bands": [
        {"band_id": band_id, "band_hz": [lo, hi], "level_dbfs": -90.0}
        for band_id, lo, hi in _SNR_ROWS_HZ
    ],
}


def _band_limited_two_way(
    *, fc_hz, woofer_band, tweeter_band, tweeter_drive_db=-13.0,
):
    """Each driver is swept over its OWN declared band."""
    prog = build_measure_program(
        {"woofer": -11.0, "tweeter": tweeter_drive_db},
        [
            RoleBand("woofer", 0, FrequencyBand(*woofer_band)),
            RoleBand("tweeter", 1, FrequencyBand(*tweeter_band)),
        ],
        sweep_durations={"woofer": 0.8, "tweeter": 0.6},
    )
    cap = _synthesize(
        prog,
        woofer_ir=_band_impulse(200, woofer_band[0], woofer_band[1], 1.0),
        tweeter_ir=_band_impulse(225, tweeter_band[0], tweeter_band[1], -0.7),
    )
    return prog, analyze_program_capture(
        prog, cap, SR,
        priors=MeasurementPriors(
            crossover_fc_hz=fc_hz, ambient_report=_FLAT_AMBIENT,
        ),
        geometry=MeasurementGeometry(),
    )


def _alignment_rows(response):
    block = (response.snr or {}).get("alignment") or {}
    return (
        block.get("relevant_hz"),
        block.get("worst_relevant") or {},
        {b["band_id"]: (b["estimated_snr_db"], b["verdict"]) for b in block["bands"]},
    )


def test_branch_snr_band_hz_clamps_the_window_to_the_stimulus_own_edges():
    """``[Fc/ρ, Fc·ρ]`` ∩ the radiated band."""
    assert branch_snr_band_hz(1600.0, (1500.0, 20000.0)) == (1500.0, 3200.0)
    assert branch_snr_band_hz(1600.0, (150.0, 2000.0)) == (800.0, 2000.0)
    assert branch_snr_band_hz(1600.0, (150.0, 20000.0)) == (800.0, 3200.0)
    # An undeclared band does not clamp.
    assert branch_snr_band_hz(1600.0, None) == (800.0, 3200.0)


def _alignment_block_for(fc_hz, radiated_band_hz, capture_dbfs):
    lo, hi = branch_snr_band_hz(fc_hz, radiated_band_hz)
    return (lo, hi), snr_policy.band_snr_verdicts(
        decision_class=snr_policy.DECISION_CLASS_ALIGNMENT,
        capture_bands=[
            {"band_id": band_id, "band_hz": [row_lo, row_hi],
             "level_dbfs": capture_dbfs}
            for band_id, row_lo, row_hi in _SNR_ROWS_HZ
        ],
        noise_bands=_FLAT_AMBIENT["bands"],
        noise_floor_dbfs_scalar=None,
        relevant_hz=(lo, hi),
        model=DRIVER,
        band_method="fft_band_power_difference",
    )


@pytest.mark.parametrize(
    "fc_hz,radiated_band_hz,capture_dbfs,expected_verdict,expected_band",
    [
        # No row spans the inverted interval.
        (1600.0, (8000.0, 20000.0), -20.0, "unknown", None),
        # `mid` [1000, 4000] spans the inverted (3000, 2000) interval.
        (1000.0, (3000.0, 20000.0), -20.0, "ok", "mid"),
        (1000.0, (3000.0, 20000.0), -88.0, ALIGNMENT_SNR_REFUSAL_VERDICT, "mid"),
        # The mirror geometry: a woofer far below Fc.
        (6000.0, (150.0, 2000.0), -20.0, "ok", "mid"),
    ],
)
def test_branch_snr_band_hz_empty_window_can_still_return_a_real_verdict(
    fc_hz, radiated_band_hz, capture_dbfs, expected_verdict, expected_band,
):
    """An empty window is NOT "no verdict"."""
    (lo, hi), block = _alignment_block_for(fc_hz, radiated_band_hz, capture_dbfs)
    assert lo >= hi, "these geometries must produce an EMPTY window"
    assert block["verdict"] == expected_verdict
    worst = block["worst_relevant"]
    assert (worst["band_id"] if worst else None) == expected_band


def test_branch_snr_band_hz_never_admits_a_row_outside_the_radiated_band():
    fc_values = [80.0, 250.0, 700.0, 1000.0, 1648.7, 2500.0, 6000.0, 9000.0]
    lo_edges = [20.0, 150.0, 1600.0, 3000.0, 8000.0]
    hi_edges = [500.0, 2000.0, 4000.0, 12000.0, 20000.0]
    empty_windows = admitted_through_empty = 0

    for fc_hz in fc_values:
        for rad_lo in lo_edges:
            for rad_hi in hi_edges:
                if rad_hi <= rad_lo:
                    continue
                lo, hi = branch_snr_band_hz(fc_hz, (rad_lo, rad_hi))
                if lo >= hi:
                    empty_windows += 1
                for band_id, row_lo, row_hi in _SNR_ROWS_HZ:
                    if not snr_policy._band_overlaps([row_lo, row_hi], lo, hi):
                        continue
                    if lo >= hi:
                        admitted_through_empty += 1
                    assert row_hi > rad_lo and row_lo < rad_hi, (
                        f"row {band_id} [{row_lo}, {row_hi}] was admitted for "
                        f"fc={fc_hz} radiated=({rad_lo}, {rad_hi}) window="
                        f"({lo}, {hi}) but the stimulus never entered it"
                    )

    # Without these the loop above can pass and never see an empty window.
    assert empty_windows > 0
    assert admitted_through_empty > 0


def test_measure_snr_verdict_ignores_a_row_the_tweeter_sweep_never_entered():
    _prog, res = _band_limited_two_way(
        fc_hz=_JTS3_FC_HZ,
        woofer_band=_JTS3_WOOFER_BAND_HZ,
        tweeter_band=_JTS3_TWEETER_BAND_HZ,
    )
    tweeter = next(r for r in res.driver_responses if r.role == "tweeter")
    window, worst, rows = _alignment_rows(tweeter)

    # The empty row must be inside the nominal window, or the test is a tautology.
    assert 1000.0 > _JTS3_FC_HZ / 2.0
    assert window == [1600.0, _JTS3_FC_HZ * 2.0]
    assert rows["transition"][1] == "insufficient"
    assert rows["transition"][0] < 10.0
    assert worst["band_id"] == "mid"
    assert worst["verdict"] == "ok"
    assert rows["mid"][0] > DRIVER.alignment_snr_ok_db
    assert driver_alignment_snr_verdict(tweeter) == "ok"
    assert driver_snr_verdict(tweeter) == "ok"


    woofer = next(r for r in res.driver_responses if r.role == "woofer")
    # The magnitude class keeps the full nominal window.
    w_window = woofer.snr["relevant_hz"]
    assert w_window == [_JTS3_FC_HZ / 2.0, _JTS3_FC_HZ * 2.0]
    assert _alignment_rows(woofer)[0] == [1600.0, _JTS3_FC_HZ * 2.0]
    assert driver_alignment_snr_verdict(woofer) == "ok"


def test_measure_snr_verdict_ignores_a_row_above_the_woofer_sweep():
    _prog, res = _band_limited_two_way(
        fc_hz=2500.0, woofer_band=(150.0, 4000.0), tweeter_band=(1500.0, 20000.0),
    )
    woofer = next(r for r in res.driver_responses if r.role == "woofer")
    window, worst, rows = _alignment_rows(woofer)

    assert window == [1500.0, 4000.0]
    assert rows["treble"][1] == "insufficient"
    assert worst["band_id"] == "mid"
    assert driver_alignment_snr_verdict(woofer) == "ok"


@pytest.mark.parametrize(
    "tweeter_drive_db,expected_magnitude_verdict",
    [
        # The magnitude law (25/20 dB) passes; the 35 dB alignment law does not.
        (-48.0, "ok"),
        (-70.0, "insufficient"),
    ],
)
def test_measure_snr_verdict_still_refuses_a_noisy_occupied_row(
    tweeter_drive_db, expected_magnitude_verdict,
):
    """The window's scope does not weaken the law."""
    _prog, res = _band_limited_two_way(
        fc_hz=_JTS3_FC_HZ,
        woofer_band=_JTS3_WOOFER_BAND_HZ,
        tweeter_band=_JTS3_TWEETER_BAND_HZ,
        tweeter_drive_db=tweeter_drive_db,
    )
    tweeter = next(r for r in res.driver_responses if r.role == "tweeter")
    _window, worst, rows = _alignment_rows(tweeter)

    assert worst["band_id"] == "mid"
    assert rows["mid"][0] < DRIVER.alignment_snr_ok_db
    assert driver_alignment_snr_verdict(tweeter) == ALIGNMENT_SNR_REFUSAL_VERDICT
    assert driver_snr_verdict(tweeter) == expected_magnitude_verdict
    assert res.candidate.timing_verdict == "needs_measurement"


_IMPULSE_GAP_SAMPLES = 11
# The anchor of an aligner with NO drift and NO parallax: the raw argmax gap,
# negated into the signed candidate convention.
_IMPULSE_ANCHOR_US = -_IMPULSE_GAP_SAMPLES / SR * 1e6


def _impulse_branches(*, woofer_idx=1000, gap_samples=_IMPULSE_GAP_SAMPLES, n=8192):
    woofer_ir = np.zeros(n)
    tweeter_ir = np.zeros(n)
    woofer_ir[woofer_idx] = 1.0
    tweeter_ir[woofer_idx + gap_samples] = 1.0
    return woofer_ir, tweeter_ir


def test_summed_model_residual_delay_us_is_applied_minus_anchor():
    """The one derivation of the model's delay term."""
    assert summed_model_residual_delay_us(120.0, 120.0) == 0.0
    assert summed_model_residual_delay_us(120.0, 180.0) == pytest.approx(60.0)
    assert summed_model_residual_delay_us(120.0, 60.0) == pytest.approx(-60.0)
    assert summed_model_residual_delay_us(-120.0, -180.0) == pytest.approx(-60.0)
    # No trusted anchor ⇒ no term.
    assert summed_model_residual_delay_us(None, 999.0) == 0.0


def test_predicted_ripple_reads_the_aligned_sum_not_the_committed_delays(forecast_trims):
    """It asks how coherently the branches can sum at all."""
    fc_hz = 2000.0
    woofer_ir, tweeter_ir = _impulse_branches()
    anchor_us = _IMPULSE_ANCHOR_US
    # Inside the ±(period/6) radius at Fc (83.3 us), so a snap can reach it.
    snapped_us = anchor_us + 60.0
    alignment = AlignmentEstimate(
        delay_us=-650.0, raw_delay_us=-650.0, parallax_us=0.0,
        polarity="normal", polarity_sign=1,
        confidence=0.9, status=ALIGNMENT_OK,
        anchor_delay_us=anchor_us, snapped_delay_us=snapped_us,
    )
    candidate = _build_candidate(
        woofer_ir, tweeter_ir, SR, fc_hz, "woofer", "tweeter",
        alignment, None,
        # A |delay| ceiling BELOW the anchor's magnitude (229 us). Without it the
        # search commits at the anchor and both sums agree to 0.06 dB.
        alignment_delay_bounds_us=(0.0, 175.0),
    )
    assert candidate.delay_us == pytest.approx(snapped_us, abs=1e-9)
    assert candidate.snap_delta_us == pytest.approx(60.0, abs=1e-9)

    freqs, W, gate_w = _aligned_branch_tf(woofer_ir, SR, calibration=None)
    _f2, T, gate_t = _aligned_branch_tf(tweeter_ir, SR, calibration=None)
    trim_w = forecast_trims["woofer"]
    trim_t = forecast_trims["tweeter"]
    aligned = predicted_branch_sum(W, T, trim_w, trim_t, 1)
    applied = predicted_branch_sum(
        W, T, trim_w, trim_t, 1,
        freqs_hz=freqs, residual_delay_us=candidate.snap_delta_us,
    )

    lo, hi = overlap_band_hz(fc_hz)
    branch_floor_hz = max(
        (f for f in (_gate_floor_hz(gate_w), _gate_floor_hz(gate_t)) if f is not None),
        default=None,
    )
    lo_clamped = max(lo, branch_floor_hz) if branch_floor_hz is not None else lo
    assert candidate.predicted_ripple_db == pytest.approx(
        _ripple_db(freqs, aligned, lo_clamped, hi), abs=1e-12,
    )
    assert candidate.predicted_ripple_db != pytest.approx(
        _ripple_db(freqs, applied, lo_clamped, hi), abs=0.5,
    )


def test_the_branch_sum_under_an_applied_delay_is_the_physical_sum():
    """:func:`summed_model_residual_delay_us` puts a delay in the frame of the
    peak-referenced branches."""
    woofer_ir, tweeter_ir = _impulse_branches()
    applied_us = _IMPULSE_ANCHOR_US + 60.0
    freqs, W, _gw = _aligned_branch_tf(woofer_ir, SR, calibration=None)
    _f2, T, _gt = _aligned_branch_tf(tweeter_ir, SR, calibration=None)
    physical = (
        np.fft.rfft(woofer_ir, n=ANALYSIS_NFFT)
        * np.exp(-1j * 2.0 * np.pi * freqs * max(0.0, -applied_us) * 1e-6)
        + np.fft.rfft(tweeter_ir, n=ANALYSIS_NFFT)
        * np.exp(-1j * 2.0 * np.pi * freqs * max(0.0, applied_us) * 1e-6)
    )
    lo, hi = overlap_band_hz(2000.0)
    band = (freqs >= lo) & (freqs <= hi)

    def centred_rms(residual_delay_us):
        model = predicted_branch_sum(W, T, 0.0, 0.0, 1, freqs_hz=freqs, residual_delay_us=residual_delay_us)
        err = 20.0 * np.log10(np.abs(model[band]) / np.abs(physical[band]))
        return float(np.sqrt(np.mean((err - np.mean(err)) ** 2)))

    assert centred_rms(summed_model_residual_delay_us(_IMPULSE_ANCHOR_US, applied_us)) == pytest.approx(0.0, abs=1e-6)
    assert centred_rms(0.0) > 0.5


@pytest.mark.parametrize(
    ("d_w", "d_t"),
    [
        (230, 200),
        (200, 230),
    ],
)
def test_snap_production_path_preserves_parallax_contract(
    forecast_trims, d_w, d_t,
):
    """Raw and corrected frames, on both lobes."""
    prog = build_measure_program(
        {"woofer": -11.0, "tweeter": -13.0},
        _roles(),
        sweep_durations={"woofer": 0.6, "tweeter": 0.5},
    )
    woofer_ir = _band_impulse(d_w, 150.0, 6000.0, 1.0)
    tweeter_ir = _band_impulse(d_t, 300.0, 20000.0, 0.9)
    cap = _synthesize(
        prog,
        woofer_ir=woofer_ir,
        tweeter_ir=tweeter_ir,
        epsilon=30e-6,
        noise=1e-4,
    )
    geometry = MeasurementGeometry(driver_spacing_m=0.15, mic_distance_m=1.0)
    result = analyze_program_capture(
        prog,
        cap,
        SR,
        geometry=geometry,
        priors=MeasurementPriors(
            crossover_fc_hz=FC_HZ,
            alignment_delay_bounds_us=(0.0, 1000.0),
        ),
    )

    expected_raw_us = (d_w - d_t) / SR * 1e6
    expected_delay_us = expected_raw_us - geometry.parallax_us()
    assert result.drift.epsilon_ppm == pytest.approx(30.0, abs=2.0)
    assert result.alignment.seed_delay_us == pytest.approx(expected_delay_us, abs=5.0)
    physical_seed_us = result.alignment.anchor_delay_us
    snap_radius_us = 1e6 / FC_HZ * GCC_SNAP_RADIUS_PERIODS
    assert result.candidate.anchor_delay_us == physical_seed_us
    assert physical_seed_us == pytest.approx(expected_delay_us, abs=5.0)
    assert abs(result.alignment.delay_us - physical_seed_us) <= snap_radius_us + 1e-6
    assert math.copysign(1.0, result.alignment.delay_us) == math.copysign(
        1.0,
        physical_seed_us,
    )
    # The band-limited synthetic IR peaks a fraction of a sample off the impulse
    # placement, and the selector works in that peak frame.
    assert result.alignment.delay_us == pytest.approx(
        expected_delay_us, abs=8.0,
    )
    assert result.alignment.raw_delay_us == pytest.approx(
        result.alignment.delay_us + result.alignment.parallax_us, abs=1e-9,
    )
    assert result.alignment.confidence_source == "gcc_phat_seed"
    assert result.candidate.delay_us == result.alignment.delay_us
    responses = {response.role: response for response in result.driver_responses}
    lo_hz, hi_hz = overlap_band_hz(
        FC_HZ,
        tweeter_sweep_lo_hz=prog.segment("sweep_t").f1_hz,
        woofer_sweep_hi_hz=prog.segment("sweep_w").f2_hz,
    )
    floors = [
        response.validity_floor_hz
        for response in responses.values()
        if response.validity_floor_hz is not None
    ]
    lo_hz = max([lo_hz, *floors])
    predicted_aligned = predicted_branch_sum(
        responses["woofer"].complex_tf,
        responses["tweeter"].complex_tf,
        forecast_trims["woofer"],
        forecast_trims["tweeter"],
        result.alignment.polarity_sign,
    )
    assert result.candidate.predicted_ripple_db == pytest.approx(
        _ripple_db(
            responses["woofer"].freqs_hz,
            predicted_aligned,
            lo_hz,
            hi_hz,
        ),
        abs=1e-9,
    )
    assert result.candidate.snap_delta_us != pytest.approx(0.0, abs=1e-6)

    # The physics loop, in the common time origin: fails if production discards the
    # physical peak gap while its peak-referenced objective still looks flat.
    freqs_hz = responses["woofer"].freqs_hz
    g_w = 10.0 ** (forecast_trims["woofer"] / 20.0)
    g_t = 10.0 ** (forecast_trims["tweeter"] / 20.0)

    def physical_sum(applied_delay_us: float) -> np.ndarray:
        W_physical = np.fft.rfft(woofer_ir, n=ANALYSIS_NFFT) * g_w
        T_physical = np.fft.rfft(tweeter_ir, n=ANALYSIS_NFFT) * g_t
        W_physical *= np.exp(
            -1j * 2.0 * np.pi * freqs_hz
            * max(0.0, -applied_delay_us) * 1e-6
        )
        T_physical *= np.exp(
            -1j * 2.0 * np.pi * freqs_hz
            * max(0.0, applied_delay_us) * 1e-6
        )
        return W_physical + result.alignment.polarity_sign * T_physical

    applied_ripple_db = _ripple_db(
        freqs_hz,
        physical_sum(result.candidate.delay_us),
        lo_hz,
        hi_hz,
    )
    unapplied_ripple_db = _ripple_db(
        freqs_hz,
        physical_sum(0.0),
        lo_hz,
        hi_hz,
    )
    assert applied_ripple_db < 1.0
    assert unapplied_ripple_db > 5.0
    diagnostic = analysis_diagnostic_summary(result)
    assert diagnostic["alignment_confidence_source"] == "gcc_phat_seed"
    assert diagnostic["alignment_seed_delay_us"] == pytest.approx(
        result.candidate.alignment_seed_delay_us,
        abs=0.001,
    )
    assert diagnostic["alignment_refinement_delta_us"] == pytest.approx(
        result.alignment.delay_us - result.candidate.alignment_seed_delay_us,
        abs=0.001,
    )
    assert diagnostic["anchor_delay_us"] == pytest.approx(
        result.candidate.anchor_delay_us, abs=0.001,
    )
    assert diagnostic["snap_delta_us"] == pytest.approx(
        result.candidate.snap_delta_us, abs=0.001,
    )
    assert diagnostic["snap_found"] is result.candidate.snap_found


def test_parallax_is_subtracted():
    geo = MeasurementGeometry(driver_spacing_m=0.15, mic_distance_m=1.0)
    parallax = geo.parallax_us()
    assert parallax > 0
    prog = build_measure_program(
        {"woofer": -11.0, "tweeter": -13.0}, _roles(),
        sweep_durations={"woofer": 0.6, "tweeter": 0.5},
    )
    cap = _synthesize(
        prog,
        woofer_ir=_band_impulse(230, 150.0, 6000.0, 1.0),
        tweeter_ir=_band_impulse(200, 300.0, 20000.0, 0.9),
        epsilon=0.0,
    )
    res = analyze_program_capture(
        prog, cap, SR,
        priors=MeasurementPriors(crossover_fc_hz=FC_HZ), geometry=geo,
    )
    assert res.alignment.delay_us == pytest.approx(
        res.alignment.raw_delay_us - parallax, abs=1e-6
    )


def _check_roles() -> list[RoleBand]:
    return [
        RoleBand("woofer", 0, FrequencyBand(150.0, 1200.0)),
        RoleBand("tweeter", 1, FrequencyBand(2500.0, 20000.0)),
    ]


def _check_capture(program, *, compress_hi: bool = False, seed: int = 3):
    pcm = render_program_pcm(program)
    woofer_ir = _band_impulse(200, 150.0, 1200.0, 1.0)
    tweeter_ir = _band_impulse(225, 2500.0, 20000.0, 0.7)
    mono = (
        fftconvolve(pcm[:, 0], woofer_ir)[: pcm.shape[0]]
        + fftconvolve(pcm[:, 1], tweeter_ir)[: pcm.shape[0]]
    )
    cap = np.concatenate([np.zeros(500), mono, np.zeros(5000)])
    if compress_hi:
        # An AGC: the captured 10 dB delta is compressed to ~4 dB.
        for role in ("woofer", "tweeter"):
            seg = program.segment(f"pilot_{role}_hi")
            lo = 500 + seg.start_sample
            cap[lo:lo + seg.n_samples] *= 10 ** (-6.0 / 20.0)
    cap = cap + np.random.default_rng(seed).normal(0.0, 3e-5, cap.size)
    return cap


def test_check_linearity_and_channel_map_pass_for_clean_capture():
    prog = build_check_program(_check_roles(), ambient_s=2.0, pilot_duration_s=0.6)
    cap = _check_capture(prog)
    res = analyze_program_capture(prog, cap, SR, priors=MeasurementPriors())
    assert res.linearity_ok is True
    assert res.channel_map_ok is True
    for pilot in res.pilots:
        assert pilot.captured_delta_db == pytest.approx(10.0, abs=0.5)


def test_check_linearity_fails_under_simulated_agc():
    prog = build_check_program(_check_roles(), ambient_s=2.0, pilot_duration_s=0.6)
    cap = _check_capture(prog, compress_hi=True)
    res = analyze_program_capture(prog, cap, SR, priors=MeasurementPriors())
    assert res.linearity_ok is False


def test_check_gain_plan_targets_measure_window_with_guard():
    prog = build_check_program(_check_roles(), ambient_s=2.0, pilot_duration_s=0.6)
    cap = _check_capture(prog)
    res = analyze_program_capture(
        prog, cap, SR, priors=MeasurementPriors(target_capture_dbfs=-10.5),
    )
    plan = res.gain_plan
    assert plan is not None
    for gain in plan.gain_db.values():
        assert gain <= -6.0 + 1e-9
    assert plan.predicted_peak_dbfs <= -6.0 + 1e-9
    assert plan.snr_floor_ok is True


def test_check_gain_plan_uses_peak_referenced_level_not_ambient_subtracted():
    """`_solve_gain_plan` uses the pilot level as an ABSOLUTE value. The
    ambient-subtracted `level_*_dbfs` (for the linearity verdict) would solve hotter
    than `MeasurementPriors.target_capture_dbfs`, a capture-PEAK target."""
    prog = build_check_program(_check_roles(), ambient_s=2.0, pilot_duration_s=0.6)
    cap = _check_capture(prog)
    res = analyze_program_capture(
        prog, cap, SR, priors=MeasurementPriors(target_capture_dbfs=-10.5),
    )
    plan = res.gain_plan
    assert plan is not None
    for role in ("woofer", "tweeter"):
        pilot = next(p for p in res.pilots if p.role == role)
        lo_seg = prog.segment(f"pilot_{role}_lo")
        hi_seg = prog.segment(f"pilot_{role}_hi")
        expected_k = (
            (pilot.peak_lo_dbfs - lo_seg.gain_db)
            + (pilot.peak_hi_dbfs - hi_seg.gain_db)
        ) / 2.0
        expected_gain = min(-10.5 - expected_k, GAIN_MAX_DIGITAL_PEAK_DBFS)
        # Clear of the cap: when both clamp to -6 dB, ANY k passes.
        assert expected_gain < GAIN_MAX_DIGITAL_PEAK_DBFS - 0.5
        solve = plan.role_solves[role]
        assert solve.flat_target_gain_db == pytest.approx(expected_gain, abs=1e-6)

        # The ambient-subtracted level would give another gain on this fixture.
        buggy_k = (
            (pilot.level_lo_dbfs - lo_seg.gain_db)
            + (pilot.level_hi_dbfs - hi_seg.gain_db)
        ) / 2.0
        buggy_gain = min(-10.5 - buggy_k, GAIN_MAX_DIGITAL_PEAK_DBFS)
        assert abs(solve.flat_target_gain_db - buggy_gain) > 2.0


# CHECK's ambient window CLIPS on a late capture, never SLIDES (#1818).
#
# The -18 dBFS courtesy beeps start exactly where the ambient window ends
# (12 s in the shipped program, 2 s here), so a window that slides forward
# measures the beeps, and then the pilots, and refuses a quiet room.

AMBIENT_FIXTURE_FLOOR_DBFS = -70.0


def _check_ambient_program(*, ambient_s: float = 2.0):
    """The courtesy prelude directly after the ambient window, as shipped."""
    return build_check_program(
        _check_roles(), ambient_s=ambient_s, pilot_duration_s=0.6,
        courtesy_prelude=True,
    )


def _ambient_fixture_capture(program, *, seed: int = 11) -> np.ndarray:
    """The program's own PCM over a known -70 dBFS room floor."""
    mono = render_program_pcm(program).sum(axis=1).astype(np.float64)
    floor = np.random.default_rng(seed).normal(
        0.0, 10 ** (AMBIENT_FIXTURE_FLOOR_DBFS / 20.0), mono.size
    )
    return mono + floor


def _rms_dbfs(samples: np.ndarray) -> float:
    return 20.0 * math.log10(max(float(np.sqrt(np.mean(samples ** 2))), 1e-12))


def test_check_ambient_window_clips_on_a_late_capture_never_slides_onto_the_beeps():
    """#1818"""
    prog = _check_ambient_program()
    amb = prog.segment(AMBIENT_SEGMENT_ID)
    cap = _ambient_fixture_capture(prog)

    late = int(round(0.6 * SR))
    samples, report = _ambient_from_capture(cap[late:], SR, amb, -late)

    assert samples is not None
    # Shorter by exactly the head the capture missed. A slid window would be
    # `amb.n_samples` long.
    assert samples.size == amb.n_samples - late
    # The beep would raise this by tens of dB.
    assert _rms_dbfs(samples) == pytest.approx(AMBIENT_FIXTURE_FLOOR_DBFS, abs=1.5)
    worst = max(b["level_dbfs"] for b in report["bands"])
    assert worst < AMBIENT_FIXTURE_FLOOR_DBFS + 15.0


def test_check_ambient_window_is_unchanged_for_an_on_time_capture():
    """A capture that leads the program: the window's position is non-negative."""
    prog = _check_ambient_program()
    amb = prog.segment(AMBIENT_SEGMENT_ID)
    cap = np.concatenate([
        np.zeros(GLOBAL_OFFSET), _ambient_fixture_capture(prog),
    ])

    samples, report = _ambient_from_capture(cap, SR, amb, GLOBAL_OFFSET)

    begin = GLOBAL_OFFSET + amb.start_sample
    expected = cap[begin:begin + amb.n_samples]
    assert samples is not None
    assert np.array_equal(samples, expected)
    assert report == snr_policy.framed_ambient_band_report(expected, SR, percentile=95)


@pytest.mark.parametrize(
    "kept_samples_delta,expect_evidence", [(0, True), (-1, False)],
)
def test_check_ambient_min_usable_fraction_is_pinned_at_its_boundary(
    kept_samples_delta, expect_evidence,
):
    prog = _check_ambient_program()
    amb = prog.segment(AMBIENT_SEGMENT_ID)
    cap = _ambient_fixture_capture(prog)

    kept = int(AMBIENT_MIN_USABLE_FRACTION * amb.n_samples) + kept_samples_delta
    global_offset = -(amb.start_sample + amb.n_samples - kept)
    samples, report = _ambient_from_capture(cap, SR, amb, global_offset)

    if expect_evidence:
        assert samples is not None and samples.size == kept
        assert report["bands"]
    else:
        assert samples is None
        assert report["bands"] == []


def test_check_ambient_below_the_usable_fraction_degrades_to_disclosed_no_evidence():
    """No floor is estimated from a few hundred samples."""
    prog = _check_ambient_program()
    amb = prog.segment(AMBIENT_SEGMENT_ID)
    cap = _ambient_fixture_capture(prog)

    late = int(round(0.75 * amb.n_samples))
    samples, report = _ambient_from_capture(cap[late:], SR, amb, -late)

    assert samples is None
    assert report["bands"] == []
    assert clears_snr_floor(report, -10.5, [(150.0, 4000.0)]) is False

    # End to end, through the real offset recovery.
    res = analyze_program_capture(prog, cap[late:], SR, priors=MeasurementPriors())
    assert res.ambient_report["bands"] == []
    assert res.gain_plan is not None
    assert res.gain_plan.snr_floor_ok is False
    assert res.gain_plan.role_solves
    for solve in res.gain_plan.role_solves.values():
        assert solve.bound_by == GAIN_BOUND_NO_AMBIENT_EVIDENCE


# MEASURE level solve: as quiet as the fit's SNR need allows (#1825).
#
# These drive `_solve_gain_plan` directly, so `k`, the ambient report and Fc are
# all controlled.

# `DRIVER.peak_too_low_dbfs`, spelled out so a retune of the shared model fails here.
DRIVER_PEAK_TOO_LOW_DBFS = -45.0

_SOLVE_BANDS = (
    ("sub_bass", 20.0, 80.0),
    ("bass", 80.0, 160.0),
    ("upper_bass", 160.0, 350.0),
    ("transition", 350.0, 1000.0),
    ("mid", 1000.0, 4000.0),
    ("treble", 4000.0, 12000.0),
)


def _ambient(**levels: float) -> dict[str, object]:
    """The shape of `snr_policy.framed_ambient_band_report`."""
    return {
        "schema_version": 1,
        "bands": [
            {
                "band_id": band_id,
                "band_hz": [lo, hi],
                "level_dbfs": levels.get(band_id, -100.0),
            }
            for band_id, lo, hi in _SOLVE_BANDS
        ],
    }


def _solve_pilots(program, *, k_db: dict[str, float]) -> list[PilotObservation]:
    pilots: list[PilotObservation] = []
    for role, k in k_db.items():
        lo_seg = program.segment(f"pilot_{role}_lo")
        hi_seg = program.segment(f"pilot_{role}_hi")
        pilots.append(
            PilotObservation(
                role=role,
                level_lo_dbfs=lo_seg.gain_db + k,
                level_hi_dbfs=hi_seg.gain_db + k,
                programmed_delta_db=hi_seg.gain_db - lo_seg.gain_db,
                captured_delta_db=hi_seg.gain_db - lo_seg.gain_db,
                linearity_ok=True,
                channel_map_ok=True,
                peak_lo_dbfs=lo_seg.gain_db + k,
                peak_hi_dbfs=hi_seg.gain_db + k,
            )
        )
    return pilots


def _solve(
    ambient_report,
    *,
    k_db: dict[str, float] | None = None,
    fc_hz: float | None = 2000.0,
    pilot_levels_db: tuple[float, float] = (-10.0, 0.0),
    roles=None,
):
    program = build_check_program(
        roles or _check_roles(), ambient_s=2.0, pilot_duration_s=0.6,
        pilot_levels_db=pilot_levels_db,
    )
    pilots = _solve_pilots(
        program, k_db=k_db or {"woofer": 0.0, "tweeter": 0.0}
    )
    return _solve_gain_plan(
        program, pilots, ambient_report,
        MeasurementPriors(target_capture_dbfs=-10.5, crossover_fc_hz=fc_hz),
    )


def test_measure_level_solve_backs_off_in_a_quiet_room():
    """A quiet room meets the fit's SNR need below the flat capture target."""
    # Fc 2000 Hz ⇒ overlap window [1000, 4000]: for both drivers the `mid` band carries
    # the alignment requirement. The woofer's `transition` band ends at 1000 Hz.
    plan = _solve(_ambient(upper_bass=-62.0, transition=-64.0, mid=-70.0, treble=-78.0))
    for role in ("woofer", "tweeter"):
        solve = plan.role_solves[role]
        assert solve.bound_by == GAIN_BOUND_ROOM_SNR
        assert solve.gain_db < solve.flat_target_gain_db
        assert solve.reduction_db > 0.0
        # ``k`` is 0 here, so the digital gain IS the targeted capture peak.
        assert solve.gain_db == pytest.approx(solve.required_capture_dbfs)
    assert plan.predicted_peak_dbfs > DRIVER_PEAK_TOO_LOW_DBFS


def test_measure_level_solve_never_goes_louder_than_todays_flat_target():
    """One-way: a room that wants MORE level than the flat target gets the flat
    target."""
    plan = _solve(_ambient(upper_bass=-20.0, transition=-22.0, mid=-24.0, treble=-26.0))
    for role in ("woofer", "tweeter"):
        solve = plan.role_solves[role]
        assert solve.bound_by == GAIN_BOUND_FLAT_TARGET
        assert solve.gain_db == pytest.approx(solve.flat_target_gain_db)
        assert solve.reduction_db == pytest.approx(0.0)


@pytest.mark.parametrize(
    "ambient_report",
    [
        pytest.param({}, id="empty-report"),
        pytest.param({"schema_version": 1, "bands": []}, id="no-bands"),
        pytest.param(
            {"schema_version": 1, "bands": [{"band_id": "mid", "level_dbfs": -70.0}]},
            id="rows-without-edges",
        ),
    ],
)
def test_measure_level_solve_falls_back_with_a_disclosed_reason(ambient_report):
    """The solve is for comfort only, so lost evidence is never a refusal."""
    plan = _solve(ambient_report)
    for role in ("woofer", "tweeter"):
        solve = plan.role_solves[role]
        assert solve.bound_by == GAIN_BOUND_NO_AMBIENT_EVIDENCE
        assert solve.gain_db == pytest.approx(solve.flat_target_gain_db)
        assert solve.ambient_dbfs is None
        assert solve.required_snr_db is None
        assert solve.required_capture_dbfs is None


def test_measure_level_solve_falls_back_for_a_band_the_report_cannot_reach():
    """`CROSSOVER_SNR_BANDS_HZ` stops at 12 kHz, so this tweeter has no ambient row."""
    roles = [
        RoleBand("woofer", 0, FrequencyBand(150.0, 1200.0)),
        RoleBand("tweeter", 1, FrequencyBand(13_000.0, 20_000.0)),
    ]
    plan = _solve(_ambient(upper_bass=-60.0, transition=-62.0), roles=roles)
    assert plan.role_solves["tweeter"].bound_by == GAIN_BOUND_NO_AMBIENT_EVIDENCE
    assert plan.role_solves["tweeter"].reduction_db == pytest.approx(0.0)
    assert plan.role_solves["woofer"].bound_by == GAIN_BOUND_ROOM_SNR
    assert plan.role_solves["woofer"].reduction_db > 0.0


def test_ambient_rows_in_band_skips_rows_it_cannot_read():
    """An unreadable banked row must not raise inside CHECK's accept path."""
    rows = ambient_rows_in_band(
        (150.0, 1200.0),
        [
            {"band_id": "upper_bass", "band_hz": [160.0, 350.0], "level_dbfs": -60.0},
            "not-a-mapping",
            {"band_id": "no-edges", "level_dbfs": -10.0},
            {"band_id": "bad-level", "band_hz": [160.0, 350.0], "level_dbfs": "loud"},
            {"band_id": "nan", "band_hz": [160.0, 350.0], "level_dbfs": float("nan")},
            {"band_id": "treble", "band_hz": [4000.0, 12000.0], "level_dbfs": -70.0},
        ],
    )
    assert rows == [(160.0, 350.0, -60.0)]


@pytest.mark.parametrize(("report", "expected"), [
    ({}, False),
    ({"bands": []}, False),
    ({"bands": [{"level_dbfs": "loud"}, {"no_level_key": True}, "garbage"]}, False),
    ({"bands": [{"level_dbfs": -60.0}]}, False),
    ({"bands": [{"band_hz": [20.0, 80.0], "level_dbfs": -20.0}]}, False),
    ({"bands": [
        {"band_hz": [160.0, 350.0], "level_dbfs": -60.0},
        "not-a-mapping", {"no_level_key": True},
        {"band_hz": [160.0, 350.0], "level_dbfs": "loud"},
        {"band_hz": [160.0, 350.0], "level_dbfs": float("nan")},
    ]}, True),
    (_ambient(sub_bass=-20.0, upper_bass=-68.4, mid=-75.5), True),
    (_ambient(upper_bass=-40.0), False),
    (_ambient(mid=-40.0), False),
    (_ambient(bass=-40.0), False),
    (_ambient(upper_bass=-28.2 - DRIVER.snr_ok_db), True),
    (_ambient(upper_bass=-28.2 - DRIVER.snr_ok_db + 0.01), False),
])
def test_snr_floor_ok_uses_readable_rows_overlapping_pilot_bands(report, expected):
    program = build_check_program(_check_roles())
    plan = _solve_gain_plan(
        program, _solve_pilots(program, k_db={"woofer": 0.0, "tweeter": 0.0}), report,
        MeasurementPriors(target_capture_dbfs=-28.2),
    )
    assert plan.snr_floor_ok is expected


def test_measure_level_solve_refuses_a_degenerate_ambient_report(caplog):
    """#1838: when the capture floor wins, that is a REFUSAL, not a level."""
    with caplog.at_level(logging.WARNING, logger="jasper.audio_measurement.program_analysis"):
        plan = _solve(_ambient())  # every band at -100 dBFS
    for role in ("woofer", "tweeter"):
        solve = plan.role_solves[role]
        assert solve.bound_by == GAIN_BOUND_DEGENERATE_AMBIENT
        assert solve.gain_db == pytest.approx(solve.flat_target_gain_db)
        assert solve.reduction_db == pytest.approx(0.0)
        assert solve.gain_db > DRIVER_PEAK_TOO_LOW_DBFS
        assert solve.bound_by != GAIN_BOUND_CAPTURE_FLOOR
    # One WARNING per refused role, with the demand it refused.
    refusals = event_field_maps(caplog, "program_analysis.measure_level_solve_refused")
    assert len(refusals) == 2
    assert all(fields["reason"] == "degenerate_ambient" for fields in refusals)
    assert all("required_capture_dbfs" in fields for fields in refusals)


def test_measure_level_solve_reports_the_room_demand_even_when_it_is_refused():
    """`required_capture_dbfs` is the ROOM-SNR demand, not the final target peak."""
    # A near-silent room, so the solve is refused.
    plan = _solve(_ambient())
    for solve in plan.role_solves.values():
        assert solve.bound_by == GAIN_BOUND_DEGENERATE_AMBIENT
        assert solve.crest_factor_db is not None
        assert solve.required_capture_dbfs == pytest.approx(
            solve.ambient_dbfs + solve.required_snr_db + solve.crest_factor_db
        )
        # Below the capture floor: that is what makes it degenerate.
        assert solve.required_capture_dbfs < DRIVER_PEAK_TOO_LOW_DBFS


def test_measure_level_solve_respects_the_pilot_snr_floor():
    """MEASURE opens on a pilot pair whose quiet side sits the pair's delta below
    the sweep gain."""
    ambient = _ambient(upper_bass=-62.0, transition=-64.0, mid=-70.0, treble=-78.0)
    shipped = _solve(ambient, pilot_levels_db=(-10.0, 0.0))
    widened = _solve(ambient, pilot_levels_db=(-30.0, 0.0))
    for role in ("woofer", "tweeter"):
        assert shipped.role_solves[role].bound_by == GAIN_BOUND_ROOM_SNR
        solve = widened.role_solves[role]
        assert solve.bound_by == GAIN_BOUND_PILOT_SNR
        # The pair's worst ambient in the role's own band, plus the delta the quiet
        # pilot loses, the guard's floor and the solve's margin.
        worst_ambient = max(
            band["level_dbfs"]
            for band in ambient["bands"]
            if band["band_hz"][1] > solve.band_hz[0]
            and band["band_hz"][0] < solve.band_hz[1]
        )
        assert solve.gain_db == pytest.approx(
            worst_ambient + 30.0 + PILOT_MIN_SNR_DB + MEASURE_SNR_SOLVE_MARGIN_DB
            # A pilot sweeps the role's WHOLE band, so its occupancy term is 1 and
            # only the peak-to-RMS constant applies.
            + SWEEP_PEAK_TO_RMS_DB
        )
        assert solve.gain_db < solve.flat_target_gain_db


def test_measure_level_solve_demands_alignment_snr_inside_the_overlap_band():
    """A band inside the crossover overlap feeds delay/polarity (alignment class);
    every other band feeds magnitude and trim."""
    # `upper_bass` (160-350 Hz) is outside the Fc=2000 overlap window [1000, 4000].
    outside = _solve(_ambient(upper_bass=-60.0), fc_hz=2000.0).role_solves["woofer"]
    assert outside.required_snr_db == pytest.approx(25.0 + MEASURE_SNR_SOLVE_MARGIN_DB)

    # Fc 320 Hz ⇒ overlap [160, 640], which covers that same band.
    inside = _solve(_ambient(upper_bass=-60.0), fc_hz=320.0).role_solves["woofer"]
    assert inside.required_snr_db == pytest.approx(35.0 + MEASURE_SNR_SOLVE_MARGIN_DB)
    assert inside.gain_db == pytest.approx(outside.gain_db + 10.0)


def test_measure_level_solve_without_fc_takes_the_conservative_requirement():
    """Without Fc, the alignment requirement applies everywhere."""
    known = _solve(_ambient(upper_bass=-60.0), fc_hz=2000.0).role_solves["woofer"]
    unknown = _solve(_ambient(upper_bass=-60.0), fc_hz=None).role_solves["woofer"]
    assert unknown.required_snr_db == pytest.approx(35.0 + MEASURE_SNR_SOLVE_MARGIN_DB)
    assert unknown.gain_db > known.gain_db


def test_measure_level_solve_is_per_driver_on_the_jts3_shape():
    """Ambient levels and chain gains from a real jts3 session."""
    ambient = _ambient(
        sub_bass=-57.86, bass=-69.35, upper_bass=-68.13,
        transition=-71.24, mid=-81.51, treble=-90.99,
    )
    plan = _solve(ambient, k_db={"woofer": -6.0, "tweeter": 12.0}, fc_hz=2000.0)
    woofer, tweeter = plan.role_solves["woofer"], plan.role_solves["tweeter"]

    for solve in (woofer, tweeter):
        assert solve.bound_by == GAIN_BOUND_ROOM_SNR
        assert solve.reduction_db > 0.0

    assert tweeter.ambient_dbfs < woofer.ambient_dbfs
    assert tweeter.reduction_db > woofer.reduction_db

    assert plan.gain_db["woofer"] != pytest.approx(plan.gain_db["tweeter"])


def test_sweep_band_crest_factor_matches_the_rendered_sweep():
    """The crest law is measured against the real stimulus (#1838)."""
    from jasper.audio_measurement.stimulus.sweep import synchronized_swept_sine

    def measured_crest_db(x, sample_rate, lo, hi):
        n = x.size
        power = np.abs(np.fft.rfft(x)) ** 2 * 2.0
        power[0] /= 2.0
        if n % 2 == 0:
            power[-1] /= 2.0
        freqs = np.fft.rfftfreq(n, d=1.0 / sample_rate)
        mask = (freqs >= lo) & (freqs < hi)
        band_dbfs = 10.0 * math.log10(float(np.sum(power[mask])) / (n * n))
        peak_dbfs = 20.0 * math.log10(float(np.max(np.abs(x))))
        return peak_dbfs - band_dbfs

    sample_rate = 48000
    for (f1, f2), duration_s in (((150.0, 2000.0), 4.0), ((1500.0, 23000.0), 3.0)):
        stimulus, _ = synchronized_swept_sine(
            f1=f1, f2=f2, duration_approx_s=duration_s,
            sample_rate=sample_rate, amplitude_dbfs=0.0,
        )
        stimulus = np.asarray(stimulus, dtype=np.float64)
        # The whole sweep band: no occupancy term.
        assert measured_crest_db(stimulus, sample_rate, f1, f2) == pytest.approx(
            SWEEP_PEAK_TO_RMS_DB, abs=0.1
        )
        for _band_id, lo, hi in _SOLVE_BANDS:
            lo_clipped, hi_clipped = max(lo, f1), min(hi, f2)
            if hi_clipped <= lo_clipped:
                continue
            predicted = sweep_band_crest_factor_db(
                (f1, f2), (lo, hi)
            )
            measured = measured_crest_db(
                stimulus, sample_rate, lo_clipped, hi_clipped
            )
            # 0.7 dB is for the one 10 Hz-wide clipped sliver, where FFT bin
            # granularity is the limit; the other rows agree to 0.05 dB.
            assert measured == pytest.approx(predicted, abs=0.7), (f1, f2, lo, hi)


def test_measure_level_solve_lands_in_a_sane_regime_on_the_field_session():
    """#1838: the real inputs of a jts3 session. The solve must land between the
    flat levels and the reductions a broken solve shipped."""
    ambient = _ambient(
        sub_bass=-57.86, bass=-69.35, upper_bass=-68.13,
        transition=-71.24, mid=-81.51, treble=-90.99,
    )
    plan = _solve(ambient, k_db={"woofer": -6.0, "tweeter": 12.0}, fc_hz=2000.0)
    shipped_reduction_db = {"woofer": 33.0, "tweeter": 34.5}
    for role, solve in plan.role_solves.items():
        assert solve.bound_by == GAIN_BOUND_ROOM_SNR
        assert 0.0 < solve.reduction_db < shipped_reduction_db[role]
        # Comfortably above "too low to trust".
        assert solve.required_capture_dbfs > DRIVER_PEAK_TOO_LOW_DBFS + 10.0
    # The tweeter's band is ~12 dB quieter and carries the 41 dB alignment demand,
    # so it moves further.
    assert plan.role_solves["woofer"].reduction_db < 12.0
    assert plan.role_solves["tweeter"].reduction_db > 15.0


def test_measure_level_solve_publishes_a_json_safe_disclosure():
    """`RoleGainSolve.to_dict` lands in the session's check.json."""
    plan = _solve(_ambient(upper_bass=-62.0, mid=-70.0))
    for role, solve in plan.role_solves.items():
        payload = json.loads(json.dumps(solve.to_dict()))
        assert payload["role"] == role
        assert payload["bound_by"] == solve.bound_by
        assert payload["reduction_db"] >= 0.0
        assert payload["band_hz"] is not None


def test_check_ambient_report_present():
    prog = build_check_program(_check_roles(), ambient_s=2.0, pilot_duration_s=0.6)
    cap = _check_capture(prog)
    res = analyze_program_capture(prog, cap, SR, priors=MeasurementPriors())
    assert res.ambient_report is not None
    assert res.ambient_report["bands"]


# CHECK linearity is band-relative and ambient-compensated. A full-band PEAK
# estimate lets LF room rumble (~30 dB above the tweeter-band ambient) inflate the
# quiet pilot's peak and compress the captured 10 dB delta past the 0.5 dB
# tolerance.


def _check_rumble_capture(rumble_hz: tuple[float, ...], rumble_amp: float, *, seed: int):
    """Rumble tones run through the WHOLE capture, ambient and pilot windows alike."""
    prog = build_check_program(_check_roles(), ambient_s=2.0, pilot_duration_s=0.6)
    pcm = render_program_pcm(prog)
    woofer_ir = _band_impulse(200, 150.0, 1200.0, 1.0)
    tweeter_ir = _band_impulse(225, 2500.0, 20000.0, 0.7)
    mono = (
        fftconvolve(pcm[:, 0], woofer_ir)[: pcm.shape[0]]
        + fftconvolve(pcm[:, 1], tweeter_ir)[: pcm.shape[0]]
    )
    cap = np.concatenate([np.zeros(500), mono, np.zeros(5000)])
    t = np.arange(cap.size) / SR
    rumble = rumble_amp * sum(np.sin(2 * np.pi * f * t) for f in rumble_hz)
    return prog, cap + rumble + np.random.default_rng(seed).normal(0.0, 3e-5, cap.size)


def _old_peak_delta(prog, capture, role: str) -> float:
    """The full-band-peak delta, on the windows the band-relative estimator uses."""
    global_offset, _first, stimuli, _amb = locate_global_offset(prog, capture, SR)
    locations = locate_segments(prog, capture, SR, global_offset, stimuli)
    by_id = {loc.segment_id: loc for loc in locations}
    lo_seg = prog.segment(f"pilot_{role}_lo")
    hi_seg = prog.segment(f"pilot_{role}_hi")
    lo_loc = by_id[f"pilot_{role}_lo"]
    hi_loc = by_id[f"pilot_{role}_hi"]
    lo_samples = capture[lo_loc.located_start:lo_loc.located_start + lo_seg.n_samples]
    hi_samples = capture[hi_loc.located_start:hi_loc.located_start + hi_seg.n_samples]
    return _peak_dbfs(hi_samples) - _peak_dbfs(lo_samples)


def test_check_linearity_survives_strong_in_band_room_rumble():
    """The rumble is strong enough to fail a full-band-peak estimate (asserted)."""
    prog, cap = _check_rumble_capture((300.0, 500.0, 800.0), 0.008, seed=21)
    res = analyze_program_capture(prog, cap, SR, priors=MeasurementPriors())
    assert res.linearity_ok is True
    woofer_pilot = next(p for p in res.pilots if p.role == "woofer")
    assert woofer_pilot.snr_valid is True
    assert woofer_pilot.captured_delta_db == pytest.approx(10.0, abs=0.5)
    assert abs(_old_peak_delta(prog, cap, "woofer") - 10.0) > 0.5


def test_check_linearity_survives_strong_out_of_band_room_rumble():
    prog, cap = _check_rumble_capture((40.0, 70.0, 110.0), 0.05, seed=22)
    res = analyze_program_capture(prog, cap, SR, priors=MeasurementPriors())
    assert res.linearity_ok is True
    for pilot in res.pilots:
        assert pilot.snr_valid is True
    assert abs(_old_peak_delta(prog, cap, "woofer") - 10.0) > 0.5


def test_check_linearity_fails_under_slow_agc_gain_ride():
    """A slow gain envelope across the WHOLE lo-to-hi pilot span is a browser-AGC
    shape: it must fail with a valid SNR, not an SNR excuse."""
    prog = build_check_program(_check_roles(), ambient_s=2.0, pilot_duration_s=0.6)
    cap = _check_capture(prog)
    lo_seg = prog.segment("pilot_woofer_lo")
    hi_seg = prog.segment("pilot_woofer_hi")
    a = 500 + lo_seg.start_sample
    b = 500 + hi_seg.start_sample + hi_seg.n_samples
    depth_db = 6.0
    ramp_db = np.linspace(0.0, -depth_db, b - a)
    cap[a:b] *= 10.0 ** (ramp_db / 20.0)
    cap[b:] *= 10.0 ** (-depth_db / 20.0)
    res = analyze_program_capture(prog, cap, SR, priors=MeasurementPriors())
    woofer_pilot = next(p for p in res.pilots if p.role == "woofer")
    assert woofer_pilot.snr_valid is True
    assert res.linearity_ok is False


def test_check_linearity_fails_under_classic_agc_step_between_pilots():
    """The AGC settles fully in the gap before the hi pilot. This must fail with a
    valid SNR, not a low-SNR excuse."""
    prog = build_check_program(_check_roles(), ambient_s=2.0, pilot_duration_s=0.6)
    cap = _check_capture(prog, compress_hi=True)
    res = analyze_program_capture(prog, cap, SR, priors=MeasurementPriors())
    woofer_pilot = next(p for p in res.pilots if p.role == "woofer")
    assert woofer_pilot.snr_valid is True
    assert res.linearity_ok is False


def test_pilot_min_snr_db_matches_its_own_derivation():
    """Recomputed here, not imported, so a change of an input constant cannot move
    the derived floor silently."""
    k = 10.0 ** (AMBIENT_NONSTATIONARITY_DB / 10.0)
    snr_linear_min = (10.0 / math.log(10.0)) * (k - 1.0) / (
        LINEARITY_TOLERANCE_DB * LINEARITY_SNR_BIAS_BUDGET_FRACTION
    )
    expected = 10.0 * math.log10(snr_linear_min)
    assert PILOT_MIN_SNR_DB == pytest.approx(expected, abs=1e-9)


def test_rumble_in_one_role_band_leaves_the_other_role_trusted():
    """The woofer's quiet pilot has about 7 dB SNR, so its step is unknown."""
    prog, cap = _check_rumble_capture((300.0, 500.0, 800.0), 0.02, seed=23)
    res = analyze_program_capture(prog, cap, SR, priors=MeasurementPriors())
    woofer_pilot = next(p for p in res.pilots if p.role == "woofer")
    tweeter_pilot = next(p for p in res.pilots if p.role == "tweeter")
    assert woofer_pilot.snr_valid is False
    assert woofer_pilot.linearity_ok is None
    assert tweeter_pilot.snr_valid is True
    assert tweeter_pilot.linearity_ok is True


def test_check_buried_pilot_delta_routes_to_snr_floor_not_a_retake():
    """#2647: a quiet pilot buried by room noise (#1838: -60.9 dB captured against
    +10.0 dB programmed) is not a mis-anchored window."""
    prog, cap = _check_rumble_capture((300.0, 500.0, 800.0), 0.08, seed=23)
    res = analyze_program_capture(prog, cap, SR, priors=MeasurementPriors())
    woofer_pilot = next(p for p in res.pilots if p.role == "woofer")
    assert woofer_pilot.delta_implausible is True
    assert abs(woofer_pilot.captured_delta_db - woofer_pilot.programmed_delta_db) > 48.0
    assert res.pilot_snr_ok is False
    assert res.channel_map_ok is False, "the guard must not repair the map"

    verdict = _capture_dispatch.assess(dataclasses.replace(
        res, anchor_ambiguous=False, anchor=dataclasses.replace(res.anchor, ambiguous=False),
    ), phase="check")
    assert not verdict.ok and verdict.fault == "snr_floor"


def test_pilot_linearity_aggregate_is_tri_state():
    """FAILURE wins, then UNKNOWN, then PASS."""
    def _pilot(role, linearity_ok):
        return PilotObservation(
            role=role, level_lo_dbfs=-30.0, level_hi_dbfs=-20.0,
            programmed_delta_db=10.0, captured_delta_db=10.0,
            linearity_ok=linearity_ok, channel_map_ok=True,
        )

    aggregate = program_analysis.check._aggregate_linearity_ok
    assert aggregate([]) is None
    assert aggregate([_pilot("w", True), _pilot("t", True)]) is True
    assert aggregate([_pilot("w", True), _pilot("t", None)]) is None
    assert aggregate([_pilot("w", None), _pilot("t", None)]) is None
    # An unreadable sibling role must not hide a driver that failed.
    assert aggregate([_pilot("w", False), _pilot("t", None)]) is False
    assert aggregate([_pilot("w", False), _pilot("t", True)]) is False


def test_channel_map_exclusive_pieces_subtract_overlap():
    """Declared bands overlap around the crossover, so the CROSS test looks only at
    the part of the OTHER role's band that this role's own band does not cover."""
    assert _band_exclusive_pieces((300.0, 20000.0), (150.0, 6000.0)) == [(6000.0, 20000.0)]
    assert _band_exclusive_pieces((150.0, 6000.0), (300.0, 20000.0)) == [(150.0, 300.0)]
    assert _band_exclusive_pieces((2500.0, 20000.0), (150.0, 1200.0)) == [(2500.0, 20000.0)]
    assert _band_exclusive_pieces((1000.0, 2000.0), (150.0, 6000.0)) == []


def test_channel_map_survives_concurrent_room_rumble():
    """A cap-clamped tweeter pilot (~25 dB of rise over its ambient) under a strong,
    CONTINUOUS low-frequency rumble, as measured on jts3."""
    roles = _check_roles()
    chk = build_check_program(roles, ambient_s=1.0, pilot_duration_s=0.5)
    pcm = render_program_pcm(chk)

    # Cap-clamped: the pilot plays, but quietly.
    tweeter_gain = 0.05
    mono = pcm[:, 0] + tweeter_gain * pcm[:, 1]
    cap = np.concatenate([np.zeros(500), mono, np.zeros(5000)])

    # The rumble covers the ambient window and every pilot window alike.
    t = np.arange(cap.size) / SR
    rumble = 0.02 * (
        np.sin(2 * np.pi * 40.0 * t) + np.sin(2 * np.pi * 70.0 * t) + np.sin(2 * np.pi * 110.0 * t)
    )
    full_cap = cap + rumble + np.random.default_rng(30).normal(0.0, 3e-4, cap.size)

    res = analyze_program_capture(chk, full_cap, SR, priors=MeasurementPriors())
    assert res.channel_map_ok is True
    for pilot in res.pilots:
        assert pilot.channel_map_ok is True

    # A bound on the TOTAL in-band energy fraction would fail this capture.
    global_offset, _first, stimuli, _amb = locate_global_offset(chk, full_cap, SR)
    locations = locate_segments(chk, full_cap, SR, global_offset, stimuli)
    by_id = {loc.segment_id: loc for loc in locations}
    hi_seg = chk.segment("pilot_tweeter_hi")
    hi_loc = by_id["pilot_tweeter_hi"]
    hi_samples = full_cap[hi_loc.located_start:hi_loc.located_start + hi_seg.n_samples]
    window = np.hanning(hi_samples.size)
    spectrum = np.abs(np.fft.rfft(hi_samples * window)) ** 2
    freqs = np.fft.rfftfreq(hi_samples.size, 1.0 / SR)
    in_band = (freqs >= hi_seg.f1_hz) & (freqs <= hi_seg.f2_hz)
    old_fraction = float(np.sum(spectrum[in_band])) / float(np.sum(spectrum))
    assert old_fraction < 0.5


def test_channel_map_fails_when_one_driver_never_played():
    roles = _check_roles()
    chk = build_check_program(roles, ambient_s=1.0, pilot_duration_s=0.5)
    pcm = render_program_pcm(chk)
    mono = pcm[:, 0]
    cap = np.concatenate([np.zeros(500), mono, np.zeros(5000)])
    cap = cap + np.random.default_rng(5).normal(0.0, 3e-5, cap.size)

    res = analyze_program_capture(chk, cap, SR, priors=MeasurementPriors())

    # A real ambient window, so the rise test ran.
    assert res.ambient_report["bands"]
    by_role = {p.role: p for p in res.pilots}
    assert by_role["tweeter"].channel_map_ok is False
    assert by_role["tweeter"].channel_map_target_rise_db == pytest.approx(0.0, abs=1.0)
    assert by_role["woofer"].channel_map_ok is True
    assert by_role["woofer"].channel_map_target_rise_db > 20.0
    assert res.channel_map_ok is False


def test_check_refuses_a_capture_with_no_program_in_it_at_all():
    roles = _check_roles()
    chk = build_check_program(roles, ambient_s=1.0, pilot_duration_s=0.5)
    pcm = render_program_pcm(chk)
    n = pcm.shape[0] + 500 + 5000
    cap = np.random.default_rng(31).normal(0.0, 3e-4, n)

    res = analyze_program_capture(chk, cap, SR, priors=MeasurementPriors())

    assert res.ambient_report["bands"] == []
    assert res.channel_map_ok is False
    assert res.linearity_ok is None
    assert res.gain_plan is not None
    assert res.gain_plan.snr_floor_ok is False


# CHECK channel map: the CROSS test is an ISOLATION RATIO (target rise minus cross
# rise). A flat cross-rise bound refuses a healthy speaker at a louder session,
# because the level lifts the cross-band content above the room floor.


#: Centre of `_band_impulse`'s default 4096-tap buffer — see `_isolation_pilot`.
_MASK_DELAY = 2048


def _isolation_pilot(
    seg,
    other_band: tuple[float, float],
    ambient: np.ndarray,
    *,
    target_rise_db: float,
    cross_rise_db: float,
    seed: int,
) -> np.ndarray:
    """A pilot window built to a COMMANDED pair of rises over ``ambient``."""
    own_band = (float(seg.f1_hz), float(seg.f2_hz))
    rng = np.random.default_rng(seed)
    out = np.zeros(seg.n_samples)
    commands = (
        (own_band, target_rise_db),
        (other_band, cross_rise_db),
    )
    for band, rise_db in commands:
        want = program_analysis.check._band_rms_dbfs(ambient, SR, *band) + rise_db
        content = fftconvolve(
            rng.normal(0.0, 1.0, seg.n_samples),
            _deep_plant(_MASK_DELAY, band[0], band[1], 1.0),
        )[: seg.n_samples]
        have = program_analysis.check._band_rms_dbfs(content, SR, *band)
        out = out + content * 10.0 ** ((want - have) / 20.0)
    return out


def _isolation_case(role: str, target_rise_db: float, cross_rise_db: float, seed: int):
    roles = _check_roles()
    chk = build_check_program(roles, ambient_s=1.0, pilot_duration_s=0.5)
    seg = chk.segment(f"pilot_{role}_hi")
    bands = {r.role: (r.band.lower_hz, r.band.upper_hz) for r in roles}
    other_band = bands["tweeter" if role == "woofer" else "woofer"]
    ambient = np.random.default_rng(seed).normal(0.0, 3e-4, SR)
    pilot = _isolation_pilot(
        seg, other_band, ambient,
        target_rise_db=target_rise_db, cross_rise_db=cross_rise_db, seed=seed + 1,
    )
    return program_analysis.check._channel_map_ok(
        pilot, SR, seg, ambient_samples=ambient, other_bands=(other_band,),
    )


#: Measured on ONE healthy jts3 at three session levels, one graph:
#: `(label, role, target_rise_db, cross_rise_db)`. The cross energy is skirt content
#: plus modest driver nonlinearity, at a roughly FIXED level relative to the target.
_MEASURED_HEALTHY_ROWS = (
    ("ref -27.5, seat 68.1 dB SPL", "woofer", 53.4, -0.79),
    ("ref -9.77, seat 73.3 dB SPL", "woofer", 48.5, 4.13),
    ("ref -9.77, seat 73.3 dB SPL", "tweeter", 71.7, 10.81),
    ("ref -6.80, seat 78.6 dB SPL", "woofer", 51.4, 7.27),
    ("ref -6.80, seat 78.6 dB SPL", "tweeter", 73.1, 15.23),
)


@pytest.mark.parametrize(
    "label,role,target_rise_db,cross_rise_db",
    _MEASURED_HEALTHY_ROWS,
    ids=[f"{row[0]}-{row[1]}" for row in _MEASURED_HEALTHY_ROWS],
)
def test_channel_map_accepts_every_measured_session_level(
    label, role, target_rise_db, cross_rise_db,
):
    ok, target_rise, cross_rise = _isolation_case(
        role, target_rise_db, cross_rise_db, seed=821,
    )
    # The production code reads back what was commanded.
    assert target_rise == pytest.approx(target_rise_db, abs=0.5), label
    assert cross_rise == pytest.approx(cross_rise_db, abs=0.5), label

    isolation = channel_map_isolation_db(target_rise, cross_rise)
    assert isolation == pytest.approx(target_rise_db - cross_rise_db, abs=1.0), label
    assert isolation > CHANNEL_MAP_MIN_ISOLATION_DB, label
    assert ok is True, (
        f"{label}: {role} isolation {isolation:.1f} dB refused — a healthy "
        "speaker measured at an honest level is being told to rewire itself"
    )


def test_channel_map_refuses_abnormal_cross_band_energy():
    """The two shapes the CROSS test exists to catch, at any level."""
    floor = CHANNEL_MAP_TARGET_RISE_DB

    both_bands_ok, both_target, both_cross = _isolation_case("woofer", 50.0, 50.0, seed=901)
    assert channel_map_isolation_db(
        both_target, both_cross,
    ) == pytest.approx(0.0, abs=1.0)
    assert both_cross > floor, (
        "the fixture must clear the judged threshold, or the CROSS half never "
        "looked and this proves nothing"
    )
    assert both_bands_ok is False

    bleed_ok, bleed_target, bleed_cross = _isolation_case("woofer", 50.0, 40.0, seed=902)
    assert channel_map_isolation_db(
        bleed_target, bleed_cross,
    ) == pytest.approx(10.0, abs=1.0)
    assert bleed_cross > floor
    assert bleed_ok is False

    neg_ok, neg_target, neg_cross = _isolation_case("woofer", 13.5, 38.5, seed=903)
    assert neg_target == pytest.approx(13.5, abs=0.5)
    assert neg_cross == pytest.approx(38.5, abs=0.5)
    assert channel_map_isolation_db(
        neg_target, neg_cross,
    ) < 0.0
    assert neg_ok is False


def test_channel_map_cross_test_never_eats_the_target_floor():
    """A quiet but correct capture must not become a rewire hard stop."""
    floor = CHANNEL_MAP_TARGET_RISE_DB
    bound = CHANNEL_MAP_MIN_ISOLATION_DB

    ok, target_rise, cross_rise = _isolation_case("woofer", 13.50, 1.72, seed=904)
    assert target_rise == pytest.approx(13.50, abs=0.5)
    assert cross_rise == pytest.approx(1.72, abs=0.5)
    isolation = channel_map_isolation_db(target_rise, cross_rise)
    assert isolation < bound, (
        "premise: this capture's ratio IS under the bound — if it were not, "
        "the guard below would be untested"
    )
    assert target_rise >= floor, "premise: it cleared the TARGET floor"
    assert ok is True, (
        "a quiet-but-correct capture must not be refused by the CROSS half; "
        "the honest, retriable finding is snr_floor"
    )


def test_channel_map_isolation_boundary_is_inclusive_at_the_bound(monkeypatch):
    seg = build_check_program(
        _check_roles(), ambient_s=1.0, pilot_duration_s=0.5,
    ).segment("pilot_woofer_hi")
    own = (float(seg.f1_hz), float(seg.f2_hz))
    other = (2500.0, 20000.0)
    # The stub tells pilot from ambient by value: `np.asarray` may copy.
    ambient = np.full(64, 1.0)
    pilot = np.full(64, 2.0)
    bound = CHANNEL_MAP_MIN_ISOLATION_DB
    # Keep the scripted cross rises well above the TARGET floor, so the ratio is
    # judged at all (#2801).
    target_rise = CHANNEL_MAP_TARGET_RISE_DB + bound + 30.0

    def _script(cross_rise: float):
        def _rms(samples, sample_rate, f1, f2):
            if float(np.asarray(samples).flat[0]) == 1.0:
                return -80.0
            return -80.0 + (target_rise if (f1, f2) == own else cross_rise)
        return _rms

    def _run(cross_rise: float):
        monkeypatch.setattr(program_analysis.check, "_band_rms_dbfs", _script(cross_rise))
        return program_analysis.check._channel_map_ok(
            pilot, SR, seg, ambient_samples=ambient, other_bands=(other,),
        )

    at_bound = _run(target_rise - bound)
    assert at_bound[0] is True
    assert channel_map_isolation_db(
        at_bound[1], at_bound[2],
    ) == pytest.approx(bound)

    under = _run(target_rise - bound + 0.001)
    assert under[0] is False


def test_channel_map_isolation_is_one_definition_not_two():
    """``None`` in gives ``None`` out: fail closed."""
    assert channel_map_isolation_db(48.5, 4.13) == pytest.approx(44.37)
    assert channel_map_isolation_db(53.4, -0.79) == pytest.approx(54.19)
    assert channel_map_isolation_db(None, 1.0) is None
    assert channel_map_isolation_db(20.0, None) is None
    assert channel_map_isolation_db(None, None) is None


# CHECK channel map without a usable ambient window (#2052): the fallback's PASS is
# not evidence, so it is UNKNOWN; its FAIL is a finding.


def _deep_plant(delay: int, f_lo: float, f_hi: float, amp: float) -> np.ndarray:
    """A synthetic driver IR with a ~-88 dB stopband."""
    single = _band_impulse(delay, f_lo, f_hi, 1.0)
    return amp * fftconvolve(single, single)


def _degraded_check_capture(
    woofer_plant: np.ndarray | None,
    tweeter_plant: np.ndarray | None,
    seed: int,
    *,
    late_samples: int = 0,
):
    """A CHECK capture whose ambient window is gone, so the fallback runs."""
    roles = [
        RoleBand("woofer", 0, FrequencyBand(150.0, 1200.0)),
        RoleBand("tweeter", 1, FrequencyBand(2500.0, 20000.0)),
    ]
    chk = build_check_program(roles, ambient_s=1.0, pilot_duration_s=0.5)
    pcm = render_program_pcm(chk)
    mono = np.zeros(pcm.shape[0])
    for channel, plant in ((0, woofer_plant), (1, tweeter_plant)):
        if plant is not None:
            mono = mono + fftconvolve(pcm[:, channel], plant)[: pcm.shape[0]]
    cap = np.concatenate([np.zeros(500), mono, np.zeros(5000)])
    cap = cap + np.random.default_rng(seed).normal(0.0, 3e-5, cap.size)
    return chk, (cap[late_samples:] if late_samples else cap)


#: 0.9 s of a 1.0 s scheduled window, plus the fixture's own 500-sample lead —
#: comfortably under `AMBIENT_MIN_USABLE_FRACTION` (0.5).
_LATE_SAMPLES = int(0.9 * SR) + 500


def test_channel_map_fallback_pass_is_unknown_and_fail_is_a_finding():
    """The no-ambient fallback is ONE-SIDED evidence."""
    chk = build_check_program(
        [
            RoleBand("woofer", 0, FrequencyBand(150.0, 1200.0)),
            RoleBand("tweeter", 1, FrequencyBand(2500.0, 20000.0)),
        ],
        ambient_s=1.0, pilot_duration_s=0.5,
    )
    seg = chk.segment("pilot_woofer_hi")
    noise = np.random.default_rng(2052).normal(0.0, 1.0, seg.n_samples)
    in_band = fftconvolve(noise, _band_impulse(0, 150.0, 1200.0, 1.0))[: seg.n_samples]
    out_of_band = fftconvolve(noise, _band_impulse(0, 4000.0, 20000.0, 1.0))[: seg.n_samples]

    ok, target_rise, cross_rise = program_analysis.check._channel_map_ok(
        in_band, SR, seg, ambient_samples=None,
    )
    assert ok is None
    assert target_rise is None and cross_rise is None

    ok, target_rise, cross_rise = program_analysis.check._channel_map_ok(
        out_of_band, SR, seg, ambient_samples=None,
    )
    assert ok is False
    assert target_rise is None and cross_rise is None


def test_channel_map_fallback_never_passes_a_driver_that_never_played():
    """#2052"""
    chk, cap = _degraded_check_capture(
        _deep_plant(200, 150.0, 1200.0, 1.0), None, 5, late_samples=_LATE_SAMPLES,
    )
    res = analyze_program_capture(chk, cap, SR, priors=MeasurementPriors())

    assert res.ambient_report["bands"] == []           # the fallback really ran
    by_role = {p.role: p for p in res.pilots}
    assert by_role["tweeter"].channel_map_ok is None
    assert by_role["woofer"].channel_map_ok is None
    assert all(p.channel_map_target_rise_db is None for p in res.pilots)
    assert res.channel_map_ok is None
    assert res.linearity_ok is None


def test_degraded_miswire_still_names_the_wiring_not_the_room():
    """The fallback's FAIL is the only wiring evidence a lost window leaves."""
    woofer = _deep_plant(200, 150.0, 1200.0, 1.0)
    tweeter = _deep_plant(225, 2500.0, 20000.0, 0.8)
    for tag, (ch0, ch1, seed) in {
        "swapped pair": (tweeter, woofer, 12),
        "silent anchor driver": (None, tweeter, 7),
    }.items():
        chk, cap = _degraded_check_capture(ch0, ch1, seed)
        res = analyze_program_capture(chk, cap, SR, priors=MeasurementPriors())
        assert res.ambient_report["bands"] == [], tag   # the fallback really ran
        assert res.channel_map_ok is False, tag


def test_channel_map_aggregate_is_tri_state():
    aggregate = program_analysis.check._aggregate_tri_state_ok
    assert aggregate([]) is None
    assert aggregate([True, True]) is True
    assert aggregate([True, None]) is None
    assert aggregate([None, None]) is None
    assert aggregate([False, None]) is False
    assert aggregate([False, True]) is False


def test_verify_summed_late_energy_retains_the_room_reflection():
    prog = build_verify_program(FC_HZ, sweep_band_hz=(20, 20000), sweep_s=1.5)
    figures = []
    for reflection in (0.0, 0.5):
        ir = np.zeros(SR)
        ir[200], ir[200 + round(0.020 * SR)] = 1.0, reflection
        capture = _synthesize(prog, woofer_ir=ir, tweeter_ir=ir, noise=0.0)
        response = analyze_program_capture(prog, capture, SR).summed_response
        assert response is not None
        assert response.late_energy is not None
        figures.append(response.late_energy)

    # The 90–250 Hz band-pass spreads pulse energy across the measurement windows.
    assert figures[1]["early_late_db"] == pytest.approx(2.2304, abs=0.5)
    assert figures[0]["early_late_db"] > figures[1]["early_late_db"]


def test_verify_with_no_fc_hz_still_yields_a_summed_response():
    """The cloud pipeline combines a summed response that names no corner."""
    prog = build_verify_program(FC_HZ, sweep_s=1.5)
    pcm = render_program_pcm(prog)
    ir = _band_impulse(200, 150.0, 20000.0, 1.0, n=8192)
    mono = fftconvolve(pcm[:, 0], ir)[: pcm.shape[0]]
    cap = np.concatenate([np.zeros(800), mono, np.zeros(5000)])
    cap = cap + np.random.default_rng(5).normal(0.0, 1e-4, cap.size)
    res = analyze_program_capture(prog, cap, SR, priors=MeasurementPriors())
    assert res.summed_response is not None
    assert res.summed_response.validity_floor_hz is not None


def test_a_verify_analysis_under_a_gate_exemption_keeps_the_room():
    prog = build_verify_program(FC_HZ, sweep_band_hz=(20, 20000), sweep_s=1.5)
    pcm = render_program_pcm(prog)
    ir = np.zeros(SR // 4)
    ir[200] = 0.5
    # The 120 ms reflection is outside the speaker's short arrival window.
    ir[200 + round(0.120 * SR)] = 0.2
    mono = fftconvolve(pcm[:, 0], ir)
    cap = np.concatenate([np.zeros(800), mono, np.zeros(5000)])
    cap += np.random.default_rng(5).normal(0.0, 1e-8, cap.size)
    exempt = analyze_program_capture(
        prog, cap, SR, priors=MeasurementPriors(),
        geometry=MeasurementGeometry(gate_exempt_reason=POSE_KIND_SEAT),
    )
    gated = analyze_program_capture(prog, cap, SR, priors=MeasurementPriors())

    response = exempt.summed_response
    assert response.gating["applied"] is False
    assert response.gating["exempt_reason"] == POSE_KIND_SEAT
    assert response.validity_floor_hz is None
    assert gated.summed_response.gating["applied"] is True
    bass = (response.freqs_hz >= 30) & (response.freqs_hz <= 60)
    expected = 20 * np.log10(np.abs(0.5 + 0.2 * np.exp(-2j * np.pi * response.freqs_hz[bass] * 0.120)))
    assert response.magnitude_db[bass] == pytest.approx(expected, abs=0.5)
    assert np.ptp(response.magnitude_db[bass]) > 5


@pytest.mark.parametrize("geometry,bound_ms,source", [
    (None, 7.0, gating.SEARCH_BOUND_DEFAULT),
    (MeasurementGeometry(declared_first_bounce_s=0.009), 9.0, gating.SEARCH_BOUND_DECLARED),
    (MeasurementGeometry(declared_first_bounce_s=0.0003), 0.3, gating.SEARCH_BOUND_DECLARED),
])
def test_a_take_searches_for_a_reflection_as_far_as_the_declared_rooms_first_bounce(geometry, bound_ms, source):
    """A bounce too early for the search to look still ends the window there."""
    prog = build_verify_program(FC_HZ, sweep_band_hz=(20, 20000), sweep_s=1.5)
    ir = np.zeros(SR // 4)
    ir[200] = 0.5
    cap = np.concatenate([np.zeros(800), fftconvolve(render_program_pcm(prog)[:, 0], ir), np.zeros(5000)])
    cap += np.random.default_rng(5).normal(0.0, 1e-8, cap.size)

    gate = analyze_program_capture(prog, cap, SR, priors=MeasurementPriors(), geometry=geometry).summed_response.gating

    assert (gate["window_ms"], gate["floor_source"], gate["search_bound_ms"], gate["search_bound_source"]) == (
        pytest.approx(bound_ms, abs=0.01), gating.FLOOR_SEARCH_BOUND, pytest.approx(bound_ms), source)


def test_a_one_driver_take_under_the_near_field_exemption_reads_every_sweep_ungated():
    """A near-field take is too close for the room to matter (ADR-0360)."""
    prog = build_measure_program(
        {"woofer:rear": -20.0}, (RoleBand("woofer:rear", 0, FrequencyBand(20.0, 2000.0)),),
        repeat_count=3, sweep_durations={"woofer:rear": 1.0}, sweep_band_hz=(20.0, 2000.0), gap_s=0.5,
    )
    # A vented woofer behind a 20 Hz protection high-pass: it rings past 60 ms.
    sos = np.vstack([butter(4, 38, "highpass", fs=SR, output="sos"),
                     butter(4, 20, "highpass", fs=SR, output="sos"),
                     butter(2, 1500, "lowpass", fs=SR, output="sos")])
    ir = sosfilt(sos, np.r_[1.0, np.zeros(SR // 2)])
    ir[240:] += 0.01 * ir[:-240]  # a floor bounce 40 dB down, 5 ms late
    pcm = render_program_pcm(prog)
    cap = np.concatenate([np.zeros(800), fftconvolve(pcm[:, 0], ir)[:pcm.shape[0]], np.zeros(SR)])
    cap += np.random.default_rng(7).normal(0.0, 1e-6, cap.size)
    gated, exempt = (
        analyze_program_capture(prog, cap, SR, priors=MeasurementPriors(), geometry=geometry)
        for geometry in (None, MeasurementGeometry(gate_exempt_reason=gating.NEAR_FIELD_EXEMPT))
    )
    freqs = np.array([20.0, 25.0, 50.0, 100.0, 400.0])
    truth = 20 * np.log10(np.abs(sosfreqz(sos, worN=freqs, fs=SR)[1]))

    def error_db(response):
        read = np.interp(freqs, response.freqs_hz, response.magnitude_db)
        return np.abs((read - read[-1]) - (truth - truth[-1]))

    primary = exempt.driver_responses[0]
    sweeps = (primary, *primary.repeat_responses)
    assert [(r.gating["applied"], r.gating["exempt_reason"], r.validity_floor_hz) for r in sweeps] == [
        (False, gating.NEAR_FIELD_EXEMPT, None)] * 3
    assert max(error_db(r).max() for r in sweeps) < 0.3
    assert gated.driver_responses[0].gating["applied"] is True
    assert error_db(gated.driver_responses[0])[0] > 1.0


def _reflection_branch(peak: int, f_lo: float, f_hi: float, amp: float,
                        *, reflection_delay_s: float = 0.0, reflection_amp: float = 0.0,
                        n: int = 8192) -> np.ndarray:
    """The reflection is a scaled, delayed COPY of the direct arrival, zeroed before
    its onset: this construction reproduced a real desk bounce."""
    direct = _band_impulse(peak, f_lo, f_hi, amp, n=n)
    if reflection_amp == 0.0:
        return direct
    delay_samples = int(round(reflection_delay_s * SR))
    reflection = reflection_amp * np.roll(direct, delay_samples)
    reflection[:delay_samples] = 0.0
    return direct + reflection


def _old_fixed_window_branch_tf(full_ir: np.ndarray):
    """A fixed ``IR_PRE_MS``/``IR_POST_MS`` window, no reflection gate."""
    peak_idx = int(np.argmax(np.abs(full_ir)))
    window = deconv.direct_arrival_window(
        full_ir, SR, direct_peak_idx=peak_idx,
        pre_arrival_ms=IR_PRE_MS, post_arrival_ms=IR_POST_MS,
    )
    ir = deconv.apply_arrival_window(full_ir, window)
    return _complex_tf(ir, SR, calibration=None)


#: The fixture's desk bounce, declared so the gate ends where it begins.
_DESK_BOUNCE = MeasurementGeometry(declared_first_bounce_s=0.70e-3)


def _reflection_fixture(fc_hz: float, *, peak: int = 300, n: int = 8192):
    """The woofer has a near reflection at +0.70 ms (a real desk bounce is about
    0.6-0.7 ms); the tweeter is clean."""
    woofer_ir = _reflection_branch(
        peak, 150.0, 6000.0, 1.0,
        reflection_delay_s=0.70e-3, reflection_amp=1.0, n=n,
    )
    tweeter_ir = _reflection_branch(peak, 300.0, 20000.0, 0.7, n=n)
    return woofer_ir, tweeter_ir


def test_aligned_branch_tf_applies_the_same_gate_as_driver_response():
    """The gate ends at the declared bounce, not at the fixed 65 ms window."""
    fc_hz = 2000.0
    woofer_ir, _tweeter_ir = _reflection_fixture(fc_hz)

    freqs, W_new, fragment = _aligned_branch_tf(
        woofer_ir, SR, calibration=None,
        declared_first_bounce_s=_DESK_BOUNCE.declared_first_bounce_s,
    )
    assert fragment["search_bound_source"] == gating.SEARCH_BOUND_DECLARED
    floor_hz = _gate_floor_hz(fragment)
    assert floor_hz is not None and floor_hz > fc_hz / 2.0

    _f2, W_old = _old_fixed_window_branch_tf(woofer_ir)
    # At the reflection's comb notch the fixed window reads a null.
    lo, hi = fc_hz / 2.0, fc_hz * 2.0
    band = (freqs >= lo) & (freqs <= hi)
    old_db = 20.0 * np.log10(np.maximum(np.abs(W_old[band]), 1e-12))
    new_db = 20.0 * np.log10(np.maximum(np.abs(W_new[band]), 1e-12))
    old_ripple = float(old_db.max() - old_db.min())
    new_ripple = float(new_db.max() - new_db.min())
    assert old_ripple > 5.0
    assert new_ripple < old_ripple - 4.0


def test_a_candidates_ripple_does_not_read_a_gated_reflection():
    """A fixed-window sum turns a near reflection into a notch."""
    fc_hz = 2000.0
    lo, hi = fc_hz / 2.0, fc_hz * 2.0
    woofer_ir, tweeter_ir = _reflection_fixture(fc_hz)

    alignment = AlignmentEstimate(
        delay_us=0.0, raw_delay_us=0.0, parallax_us=0.0,
        polarity="normal", polarity_sign=1, polarity_agrees_with_sum=True,
        confidence=0.9, status=ALIGNMENT_OK,
    )
    candidate = _build_candidate(
        woofer_ir, tweeter_ir, SR, fc_hz, "woofer", "tweeter", alignment, None,
        geometry=_DESK_BOUNCE,
    )
    assert candidate.predicted_ripple_db < 1.5

    freqs_old, W_old = _old_fixed_window_branch_tf(woofer_ir)
    _f2, T_old = _old_fixed_window_branch_tf(tweeter_ir)
    trim_w_old, trim_t_old, _lw, _lt = solve_branch_trims(freqs_old, W_old, T_old, fc_hz)
    old_ripple = _ripple_db(
        freqs_old, predicted_branch_sum(W_old, T_old, trim_w_old, trim_t_old, +1), lo, hi,
    )
    assert old_ripple > 5.0
    assert old_ripple > candidate.predicted_ripple_db + 4.0


def test_build_candidate_raises_when_validity_floor_consumes_whole_band():
    """A clamped low edge at or above the band's high edge gives an empty mask:
    raise, do not compute over nothing."""
    fc_hz = 100.0  # band high edge = 200 Hz
    woofer_ir = _reflection_branch(
        300, 50.0, 500.0, 1.0,
        reflection_delay_s=1.5e-3, reflection_amp=1.0,  # floor ~ 667 Hz
    )
    tweeter_ir = _reflection_branch(300, 100.0, 500.0, 0.7)
    alignment = AlignmentEstimate(
        delay_us=0.0, raw_delay_us=0.0, parallax_us=0.0,
        polarity="normal", polarity_sign=1, polarity_agrees_with_sum=True,
        confidence=0.9, status=ALIGNMENT_OK,
    )
    with pytest.raises(ValueError):
        _build_candidate(
            woofer_ir, tweeter_ir, SR, fc_hz, "woofer", "tweeter", alignment, None,
            geometry=MeasurementGeometry(declared_first_bounce_s=1.5e-3),
        )


def test_overlap_band_hz_clamps_to_true_driver_sweep():
    """Below a driver's own sweep its branch is pure deconvolution noise."""
    fc_hz = 2000.0
    # A tweeter swept only from Fc.
    lo, hi = overlap_band_hz(fc_hz, tweeter_sweep_lo_hz=2000.0, woofer_sweep_hi_hz=6000.0)
    assert lo == pytest.approx(2000.0)
    assert hi == pytest.approx(4000.0)

    # A woofer sweep that ends below 2*Fc.
    lo, hi = overlap_band_hz(fc_hz, tweeter_sweep_lo_hz=300.0, woofer_sweep_hi_hz=3000.0)
    assert lo == pytest.approx(1000.0)
    assert hi == pytest.approx(3000.0)

    assert overlap_band_hz(fc_hz) == (1000.0, 4000.0)


def test_build_candidate_threads_overlap_band_into_trim_and_ripple(monkeypatch):
    """The ripple band is `overlap_band_hz`'s, clamped to the true driver sweeps."""
    fc_hz = 2000.0
    woofer_ir = _band_impulse(300, 500.0, 6000.0, 1.0)
    tweeter_ir = _band_impulse(300, 300.0, 20000.0, 0.7)
    alignment = AlignmentEstimate(
        delay_us=0.0, raw_delay_us=0.0, parallax_us=0.0,
        polarity="normal", polarity_sign=1, polarity_agrees_with_sum=True,
        confidence=0.9, status=ALIGNMENT_OK,
    )
    seen_lo_hi = []
    real_ripple_db = program_analysis.response._ripple_db

    def _spy_ripple_db(freqs, magnitude, lo, hi):
        seen_lo_hi.append((lo, hi))
        return real_ripple_db(freqs, magnitude, lo, hi)

    # Called from both modules, so the spy sits in both.
    monkeypatch.setattr(program_analysis.dispatch, "_ripple_db", _spy_ripple_db)
    monkeypatch.setattr(program_analysis.response, "_ripple_db", _spy_ripple_db)

    _build_candidate(
        woofer_ir, tweeter_ir, SR, fc_hz, "woofer", "tweeter", alignment, None,
        tweeter_sweep_lo_hz=fc_hz, woofer_sweep_hi_hz=3000.0,
    )
    # No reflection here, so the branch-floor clamp never moves the band.
    expected_lo, expected_hi = overlap_band_hz(
        fc_hz, tweeter_sweep_lo_hz=fc_hz, woofer_sweep_hi_hz=3000.0,
    )
    assert seen_lo_hi
    assert all(entry == (expected_lo, expected_hi) for entry in seen_lo_hi)
    assert expected_lo == pytest.approx(fc_hz)
    assert expected_hi == pytest.approx(3000.0)


# The level-match frame: each branch is read on its OWN side of Fc.
#
# Over the shared overlap band, a tweeter swept from Fc upward (jts3) leaves
# [Fc, 2*Fc], which is inside the woofer's rolloff. That measures skirt depth, not
# sensitivity, and gives a ~10 dB dark tweeter.


def _lr_pair_irs(fc_hz: float, order: float, *, delay: int = 300, n: int = 8192):
    """A complementary Linkwitz-Riley-shaped split at ``fc_hz``; ``order=4`` is a
    true LR4."""
    freqs = np.fft.rfftfreq(n, 1.0 / SR)
    with np.errstate(divide="ignore"):
        ratio = np.where(freqs > 0, (freqs / fc_hz) ** order, 0.0)
    w_mag = 1.0 / (1.0 + ratio)
    t_mag = ratio / (1.0 + ratio)
    imp = np.zeros(n)
    imp[delay] = 1.0
    spectrum = np.fft.rfft(imp)
    woofer_ir = np.fft.irfft(spectrum * w_mag, n)
    tweeter_ir = np.fft.irfft(spectrum * t_mag, n)
    return woofer_ir, tweeter_ir


def _lr4_branch_magnitudes(fc_hz: float, freqs: np.ndarray, tweeter_gain_db: float = 0.0):
    ratio4 = (freqs / fc_hz) ** 4
    return (
        1.0 / (1.0 + ratio4),
        (ratio4 / (1.0 + ratio4)) * 10.0 ** (tweeter_gain_db / 20.0),
    )


# The bias of averaging BOTH branches over the one-sided [Fc, 2*Fc] band, for an
# ideal LR4 pair of EQUAL sensitivity (the true answer is 0.0 dB). Derived below;
# quoted in solve_branch_trims' docstring.
ONE_SIDED_BAND_BIAS_DB = 10.59
# The residual bias of the shipped estimator on the same pair. Not zero, because
# a linear-frequency bin grid gives the wider upper half more weight.
MIRRORED_HALVES_BIAS_DB = 0.54


def test_one_sided_overlap_band_biases_the_level_match():
    """The true level match here is exactly 0.0 dB."""
    fc_hz = 2000.0
    freqs = np.linspace(1.0, 24000.0, 262_144)
    W, T = _lr4_branch_magnitudes(fc_hz, freqs)

    lo, hi = overlap_band_hz(
        fc_hz, tweeter_sweep_lo_hz=fc_hz, woofer_sweep_hi_hz=4.0 * fc_hz,
    )
    assert (lo, hi) == pytest.approx((2000.0, 4000.0))

    def gap_db(w_band, t_band) -> float:
        w_db = 20.0 * np.log10(np.maximum(np.abs(W), 1e-12))
        t_db = 20.0 * np.log10(np.maximum(np.abs(T), 1e-12))
        return _band_average_db(freqs, t_db, *t_band) - _band_average_db(
            freqs, w_db, *w_band
        )

    assert gap_db((lo, hi), (lo, hi)) == pytest.approx(ONE_SIDED_BAND_BIAS_DB, abs=0.02)
    nominal = (fc_hz / 2.0, fc_hz * 2.0)
    assert gap_db(nominal, nominal) == pytest.approx(3.03, abs=0.02)
    trim_w, trim_t, _lw, _lt = solve_branch_trims(
        freqs, W, T, fc_hz,
        woofer_span_hz=(fc_hz / 4.0, fc_hz * 2.0),
        tweeter_span_hz=(fc_hz / 2.0, fc_hz * 4.0),
    )
    assert trim_w == pytest.approx(0.0)
    assert trim_t == pytest.approx(-MIRRORED_HALVES_BIAS_DB, abs=0.02)
    assert abs(trim_t) < ONE_SIDED_BAND_BIAS_DB / 10.0


@pytest.mark.parametrize("tweeter_gain_db", [0.0, 6.0, 10.8, 25.2])
def test_solve_branch_trims_recovers_a_known_sensitivity_gap(tweeter_gain_db):
    """The residual is INDEPENDENT of the gap, so it is a property of the frame."""
    fc_hz = 2000.0
    freqs = np.linspace(1.0, 24000.0, 262_144)
    W, T = _lr4_branch_magnitudes(fc_hz, freqs, tweeter_gain_db=tweeter_gain_db)
    _trim_w, trim_t, _lw, _lt = solve_branch_trims(
        freqs, W, T, fc_hz,
        woofer_span_hz=(fc_hz / 4.0, fc_hz * 2.0),
        tweeter_span_hz=(fc_hz / 2.0, fc_hz * 4.0),
    )
    assert trim_t == pytest.approx(
        -(tweeter_gain_db + MIRRORED_HALVES_BIAS_DB), abs=0.02
    )


def test_branch_level_bands_hz_are_mirrored_about_fc_and_clamped():
    """The branch whose span binds first narrows both halves."""
    fc = 2000.0
    wide_w, wide_t = (150.0, 4000.0), (2000.0, 20000.0)
    (w_lo, w_hi), (t_lo, t_hi) = branch_level_bands_hz(
        fc, woofer_span_hz=wide_w, tweeter_span_hz=wide_t,
    )
    assert (w_lo, w_hi, t_lo, t_hi) == pytest.approx((1000.0, 2000.0, 2000.0, 4000.0))
    # The OUTER edge that binds first sets the shared ratio.
    (w_lo, w_hi), (t_lo, t_hi) = branch_level_bands_hz(
        fc, woofer_span_hz=(1500.0, 4000.0), tweeter_span_hz=wide_t,
    )
    assert (w_lo, w_hi, t_lo, t_hi) == pytest.approx((1500.0, 2000.0, 2000.0, 2666.6667))
    (w_lo, w_hi), (t_lo, t_hi) = branch_level_bands_hz(
        fc, woofer_span_hz=wide_w, tweeter_span_hz=(2000.0, 2500.0),
    )
    assert (w_lo, w_hi, t_lo, t_hi) == pytest.approx((1600.0, 2000.0, 2000.0, 2500.0))
    assert w_hi == t_lo == fc
    assert branch_level_bands_hz(fc) == ((1000.0, 2000.0), (2000.0, 4000.0))


def test_branch_level_bands_hz_refuse_a_branch_that_does_not_reach_fc():
    """The halves meet AT Fc, so each span must reach it."""
    fc = 2000.0
    with pytest.raises(ValueError, match="tweeter span .* does not reach Fc"):
        branch_level_bands_hz(
            fc, woofer_span_hz=(150.0, 4000.0), tweeter_span_hz=(2500.0, 20000.0),
        )
    with pytest.raises(ValueError, match="woofer span .* does not reach Fc"):
        branch_level_bands_hz(
            fc, woofer_span_hz=(150.0, 1800.0), tweeter_span_hz=(2000.0, 20000.0),
        )
    # A span that starts (woofer) or ends (tweeter) AT Fc leaves no half.
    with pytest.raises(ValueError, match="woofer span .* does not reach Fc"):
        branch_level_bands_hz(
            fc, woofer_span_hz=(fc, 4000.0), tweeter_span_hz=(2000.0, 20000.0),
        )
    with pytest.raises(ValueError, match="tweeter span .* does not reach Fc"):
        branch_level_bands_hz(
            fc, woofer_span_hz=(150.0, fc), tweeter_span_hz=(fc, fc),
        )
    # To touch Fc from the correct side is enough.
    assert branch_level_bands_hz(
        fc, woofer_span_hz=(1000.0, fc), tweeter_span_hz=(fc, 4000.0),
    ) == ((1000.0, fc), (fc, 4000.0))


def test_build_candidate_refuses_a_tweeter_swept_above_fc():
    """The band helper's refusal reaches the candidate builder."""
    fc_hz = 2000.0
    woofer_ir, tweeter_ir = _lr_pair_irs(fc_hz, order=4)
    with pytest.raises(ValueError, match="does not reach Fc"):
        _build_candidate(
            woofer_ir, tweeter_ir, SR, fc_hz, "woofer", "tweeter",
            _candidate_alignment(), None,
            tweeter_sweep_lo_hz=2500.0, woofer_sweep_hi_hz=4.0 * fc_hz,
            woofer_sweep_lo_hz=150.0, tweeter_sweep_hi_hz=20000.0,
        )


def _candidate_alignment() -> AlignmentEstimate:
    return AlignmentEstimate(
        delay_us=0.0, raw_delay_us=0.0, parallax_us=0.0,
        polarity="normal", polarity_sign=1, polarity_agrees_with_sum=True,
        confidence=0.9, status=ALIGNMENT_OK,
    )


# Both sweep geometries give the same per-branch spans: the level match never
# reads the tweeter below Fc.
def _straddling_sweeps(fc_hz: float) -> dict[str, float]:
    return dict(
        tweeter_sweep_lo_hz=fc_hz / 2.0, woofer_sweep_hi_hz=4.0 * fc_hz,
        woofer_sweep_lo_hz=150.0, tweeter_sweep_hi_hz=20000.0,
    )


def _one_sided_sweeps(fc_hz: float) -> dict[str, float]:
    return dict(
        tweeter_sweep_lo_hz=fc_hz, woofer_sweep_hi_hz=4.0 * fc_hz,
        woofer_sweep_lo_hz=150.0, tweeter_sweep_hi_hz=20000.0,
    )


@pytest.mark.parametrize("sweeps", [_straddling_sweeps, _one_sided_sweeps])
def test_build_candidate_trim_is_the_branch_solver(forecast_trims, sweeps):
    """No second pass on top of ``solve_branch_trims`` (ADR-0466)."""
    fc_hz = 2000.0
    woofer_ir, tweeter_ir = _lr_pair_irs(fc_hz, order=4)
    _build_candidate(
        woofer_ir, tweeter_ir, SR, fc_hz, "woofer", "tweeter",
        _candidate_alignment(), None, **sweeps(fc_hz),
    )
    assert forecast_trims["woofer"] == 0.0
    assert forecast_trims["tweeter"] == pytest.approx(-MIRRORED_HALVES_BIAS_DB, abs=0.1)


def test_build_candidate_logs_the_level_match_frame_ledger(caplog):
    """The log carries both branch levels and their bands, so a frame defect is
    visible in the journal."""
    caplog.set_level(logging.INFO, logger="jasper.audio_measurement.program_analysis")
    fc_hz = 2000.0
    woofer_ir, tweeter_ir = _lr_pair_irs(fc_hz, order=4)
    _build_candidate(
        woofer_ir, tweeter_ir, SR, fc_hz, "woofer", "tweeter",
        _candidate_alignment(), None, **_one_sided_sweeps(fc_hz),
    )
    fields = event_fields(caplog, "program_analysis.branch_level_match")
    assert fields["woofer_band_hz"] == "(1000.0, 2000.0)"
    assert fields["tweeter_band_hz"] == "(2000.0, 4000.0)"
    assert "level_w_db" in fields
    assert "level_t_db" in fields


@pytest.mark.parametrize("geometry,woofer_band_hz", [
    (None, "(250.0, 500.0)"),
    (MeasurementGeometry(declared_first_bounce_s=0.003), "(333.3, 500.0)"),
])
def test_the_sum_prediction_gates_each_branch_as_far_as_its_take(caplog, geometry, woofer_band_hz):
    """The prediction searches as far as the take's own gate: a 3 ms first bounce
    floors the woofer band at 1/3 ms (#3665)."""
    caplog.set_level(logging.INFO, logger="jasper.audio_measurement.program_analysis")
    woofer_ir, tweeter_ir = _lr_pair_irs(500.0, order=4)
    _build_candidate(
        woofer_ir, tweeter_ir, SR, 500.0, "woofer", "tweeter",
        _candidate_alignment(), None, **_one_sided_sweeps(500.0), geometry=geometry,
    )
    assert event_fields(caplog, "program_analysis.branch_level_match")["woofer_band_hz"] == woofer_band_hz


# Drive-gain invariance. ``deconvolve_window`` builds its reference at the
# segment's own PROGRAMMED gain, and
#
#     H = Y·conj(X) / (|X|² + ε·max|X|²)
#
# does not change under X → aX, Y → aY. So MEASURE's output is a per-unit-drive
# transfer function, and CHECK may drive the woofer and tweeter at different
# levels. A unit-amplitude reference would give every consumer an inter-driver
# error equal to the gain difference.

# The size of a real gain-plan spread.
DRIVE_GAIN_SKEW_DB = -10.0
# Float rounding through the FFTs: the worst case is 1.1e-3 dB, out of band where
# |H| is near the 1e-12 magnitude floor (in band: 2.7e-5 dB).
DRIVE_GAIN_INVARIANCE_TOL_DB = 0.01


def _measure_analysis_at_gains(gain_plan, *, woofer_ir, tweeter_ir):
    prog = build_measure_program(
        gain_plan, _roles(), sweep_durations={"woofer": 0.6, "tweeter": 0.5},
    )
    cap = _synthesize(prog, woofer_ir=woofer_ir, tweeter_ir=tweeter_ir, noise=0.0)
    res = analyze_program_capture(
        prog, cap, SR,
        priors=MeasurementPriors(crossover_fc_hz=FC_HZ),
        geometry=MeasurementGeometry(),  # d=0 ⇒ no parallax
    )
    return prog, cap, res


def _segment_layout(program):
    return [(s.segment_id, s.start_sample, s.n_samples, s.channel) for s in program.segments]


def _sweep_t_peak_dbfs(result):
    (loc,) = [x for x in result.locations if x.segment_id == "sweep_t"]
    return loc.peak_dbfs


def test_measure_analysis_is_invariant_to_the_programmed_drive_gain():
    woofer_ir = _band_impulse(200, 150.0, 6000.0, 1.0)
    tweeter_ir = _band_impulse(225, 300.0, 20000.0, 0.7)
    even_gains = {"woofer": -11.0, "tweeter": -11.0}
    skewed_gains = {"woofer": -11.0, "tweeter": -11.0 + DRIVE_GAIN_SKEW_DB}

    prog_even, cap_even, even = _measure_analysis_at_gains(
        even_gains, woofer_ir=woofer_ir, tweeter_ir=tweeter_ir,
    )
    prog_skew, cap_skew, skew = _measure_analysis_at_gains(
        skewed_gains, woofer_ir=woofer_ir, tweeter_ir=tweeter_ir,
    )

    # Premise: gain_db scales a segment's PCM and changes nothing else.
    assert _segment_layout(prog_skew) == _segment_layout(prog_even)
    assert prog_skew.total_samples == prog_even.total_samples
    # ...and the drive did change, by the full skew.
    assert not np.allclose(cap_even, cap_skew)
    assert _sweep_t_peak_dbfs(skew) == pytest.approx(
        _sweep_t_peak_dbfs(even) + DRIVE_GAIN_SKEW_DB, abs=0.01
    )

    assert [r.role for r in skew.driver_responses] == [r.role for r in even.driver_responses]
    for r_even, r_skew in zip(even.driver_responses, skew.driver_responses, strict=True):
        assert np.array_equal(r_even.freqs_hz, r_skew.freqs_hz)
        worst_db = float(np.max(np.abs(
            np.asarray(r_skew.magnitude_db) - np.asarray(r_even.magnitude_db)
        )))
        assert worst_db <= DRIVE_GAIN_INVARIANCE_TOL_DB, (
            f"{r_even.role} magnitude_db moved {worst_db:.4f} dB with the "
            "drive gain — the deconvolution reference is no longer carrying "
            "the segment's programmed gain"
        )

    # A normalized reference would shift both quantities by the FULL skew.
    assert DRIVE_GAIN_INVARIANCE_TOL_DB < abs(DRIVE_GAIN_SKEW_DB) / 100.0


def test_a_two_branch_measure_still_requires_the_fc_prior():
    # ``crossover_fc_hz=None`` is legal only for a ONE-branch program. Every pair
    # quantity comes from the corner, so its absence must not read as honest.
    prog = build_measure_program({"woofer": -11.0, "tweeter": -13.0}, _roles())
    cap = _synthesize(
        prog,
        woofer_ir=_band_impulse(200, 150.0, 6000.0, 1.0),
        tweeter_ir=_band_impulse(225, 300.0, 20000.0, 0.7),
    )
    with pytest.raises(ValueError):
        analyze_program_capture(prog, cap, SR, priors=MeasurementPriors())


def test_rate_mismatch_is_rejected():
    prog = build_verify_program(FC_HZ, sweep_s=0.6)
    cap = np.zeros(10_000)
    with pytest.raises(ValueError):
        analyze_program_capture(prog, cap, 44_100)


# The jts3 cdhorn MEASURE captures are gitignored, so this skips in CI. Root, skip
# gate, calibration sign and sweep anchor come from tests/_flat_lin_corpus.py. The
# run-5 program parameters are written out here.

# The tweeter trim from a wrong level-match frame, as the run-5 session stored it.
# The fit frame on the same capture sets the two drivers 13.4440 dB apart.
L3_RUN5_BROKEN_TRIM_DB = -26.5088
L3_RUN5_FIT_FRAME_GAP_DB = 13.4440

# The run-5 topology: the woofer is swept to 4000 Hz, an octave into its own
# stopband, and the tweeter from 2000 Hz, against a 2000 Hz LR4 (#1870, #1929).
CDHORN_RUN5_FC_HZ = 2000.0
CDHORN_RUN5_BANDS_HZ = {"woofer": (150.0, 4000.0), "tweeter": (2000.0, 20000.0)}
CDHORN_RUN5_DRIVER_CLASS = {"woofer": "unknown", "tweeter": "compression_horn"}


def _cdhorn_run5_analysis(monkeypatch):
    """The archived run-5 MEASURE capture, analyzed as it was at the time."""
    import glob
    import wave

    from jasper.audio_measurement.mic.calibration import parse_calibration_text

    def load(path: str) -> np.ndarray:
        with wave.open(path) as handle:
            raw = handle.readframes(handle.getnframes())
            channels = handle.getnchannels()
        samples = np.frombuffer(raw, dtype=np.int16).astype(np.float64) / 32768.0
        return samples[::2] if channels == 2 else samples

    # The pins come from an analysis that read this UMIK-2 file on the parser's
    # "correction" default, but it is really a RESPONSE curve (#1774). See
    # tests/_flat_lin_corpus.py.
    calibration = parse_calibration_text(
        CDHORN_CALIBRATION.read_text(),
        sign_convention=CORPUS_CALIBRATION_SIGN_CONVENTION,
    )
    program = build_measure_program(
        {"woofer": -6.0005, "tweeter": -15.0105},
        [
            RoleBand("woofer", 0, FrequencyBand(*CDHORN_RUN5_BANDS_HZ["woofer"])),
            RoleBand("tweeter", 1, FrequencyBand(*CDHORN_RUN5_BANDS_HZ["tweeter"])),
        ],
        leading_pilot_gains_db=(-16.0006, -6.0005),
        leading_pilot_role="woofer",
        courtesy_prelude=True,
    )
    capture = load(sorted(glob.glob(f"{CDHORN_ROOT}/*run5_measure.wav"))[-1])
    offset = sweep_anchored_global_offset(capture, program.segment("sweep_w"))
    real_global_offset = locate_global_offset
    monkeypatch.setattr(
        program_analysis.dispatch,
        "locate_global_offset",
        lambda prog, cap, rate: (offset, *real_global_offset(prog, cap, rate)[1:]),
    )
    analysis = analyze_program_capture(
        program, capture, SR,
        calibration=calibration,
        geometry=MeasurementGeometry(driver_spacing_m=0.254, mic_distance_m=1.0),
        priors=MeasurementPriors(crossover_fc_hz=CDHORN_RUN5_FC_HZ),
    )
    return analysis, program, capture, offset, calibration


def _cdhorn_run5_envelope(role, response):
    from jasper.active_speaker.drivers.envelope import compose_envelope

    band = CDHORN_RUN5_BANDS_HZ[role]
    seed = compose_envelope(
        role, response, excited_band_hz=band, mic_tier="reference",
        driver_class=CDHORN_RUN5_DRIVER_CLASS[role], sigma_db=None,
    )
    return compose_envelope(
        role, response, excited_band_hz=band, mic_tier="reference",
        driver_class=CDHORN_RUN5_DRIVER_CLASS[role],
        sigma_db=np.full_like(seed.freqs_hz, 0.01),
    )


@requires_cdhorn
def test_level_match_frame_agrees_with_the_fit_frame_on_the_jts3_corpus(forecast_trims, monkeypatch):
    """Pinned from an offline replay of a real session."""
    from jasper.active_speaker.drivers.fit import fit_driver_linearization

    analysis, program, capture, offset, calibration = _cdhorn_run5_analysis(monkeypatch)
    candidate = analysis.candidate
    assert candidate is not None
    responses = {r.role: r for r in analysis.driver_responses}

    epsilon = analysis.drift.epsilon_ppm / 1e6
    irs = {}
    for role, seg_id in (("woofer", "sweep_w"), ("tweeter", "sweep_t")):
        segment = program.segment(seg_id)
        irs[role] = deconvolve_window(
            capture, segment, offset + segment.start_sample, SR, epsilon=epsilon,
        )[0]
    for role, ir in irs.items():
        _f, tf, _gate = _aligned_branch_tf(ir, SR, calibration=calibration)
        # Complex and BYTE-identical: a phase-only divergence must fail too.
        assert np.array_equal(tf, responses[role].complex_tf)

    fit_levels = {
        role: fit_driver_linearization(
            responses[role], _cdhorn_run5_envelope(role, responses[role]),
        ).target_level_db
        for role in CDHORN_RUN5_BANDS_HZ
    }
    fit_gap_db = fit_levels["tweeter"] - fit_levels["woofer"]
    assert fit_gap_db == pytest.approx(L3_RUN5_FIT_FRAME_GAP_DB, abs=0.01)

    trim_gap_db = -forecast_trims["tweeter"]
    assert trim_gap_db - fit_gap_db == pytest.approx(-1.08, abs=0.25)
    assert forecast_trims["tweeter"] > L3_RUN5_BROKEN_TRIM_DB + 10.0

    # The trim leaves the MEASURED sum within 1 dB of the flattest this raw pair can
    # be over 200 Hz - 16 kHz.
    freqs = np.asarray(responses["woofer"].freqs_hz, dtype=float)
    W = np.asarray(responses["woofer"].complex_tf)
    T = np.asarray(responses["tweeter"].complex_tf)
    centers = [200.0 * 2 ** (n / 3) for n in range(19)]  # 200 Hz .. 16 kHz

    def summed_spread_db(trim_t_db: float) -> float:
        summed = predicted_branch_sum(
            W, T, 0.0, trim_t_db, analysis.alignment.polarity_sign
        )
        summed_db = 20.0 * np.log10(np.maximum(np.abs(summed), 1e-12))
        levels = [
            _band_average_db(freqs, summed_db, c / 2 ** (1 / 6), c * 2 ** (1 / 6))
            for c in centers
        ]
        return max(levels) - min(levels)

    best = min(summed_spread_db(t) for t in np.arange(-40.0, 0.01, 0.5))
    assert summed_spread_db(forecast_trims["tweeter"]) <= best + 1.0
    assert summed_spread_db(L3_RUN5_BROKEN_TRIM_DB) > best + 10.0


def test_alignment_snr_uses_the_shared_sweep_band(monkeypatch):
    from jasper.audio_measurement.program_analysis.response import _driver_snr_block

    bands = [{"band_id": name, "band_hz": bounds, "level_dbfs": level}
             for name, bounds, level in (("mid", [1000, 4000], -40), ("high", [4000, 12000], -70))]
    monkeypatch.setattr(snr_policy, "band_levels_dbfs", lambda *a, **k: bands)
    block = _driver_snr_block(
        ambient_report={"bands": [{**b, "level_dbfs": -80} for b in bands]},
        fc_hz=2500, freqs=np.array([1600, 3000, 5000]), mag_db=np.zeros(3),
        capture_segment=np.ones(100), sample_rate=SR, radiated_band_hz=(1600, 20000),
        alignment_band_hz=(1600, 4000),
    )
    assert block[DRIVER_SNR_ALIGNMENT_KEY]["verdict"] == "ok"
    assert block["verdict"] == "insufficient"


@pytest.mark.parametrize("bins", [4097, 262145])
def test_summed_fit_sliced_comparator_matches_full_axis(bins):
    from jasper.audio_measurement.response import magnitude as response_magnitude
    freqs = np.linspace(0, SR / 2, bins)
    W = np.ones(bins, dtype=complex)
    T = .45 * np.exp(.02j * (freqs / FC_HZ) ** 2)
    measured = 20 * np.log10(abs(predicted_branch_sum(W, T, 0, 0, -1, freqs_hz=freqs, residual_delay_us=191)))
    reference = SummedAlignmentReference(freqs, measured, {}, (0.0, math.inf))
    score = summed_fit_comparator(W, T, reference, (1200, 5000), 0)
    predicted = 20 * np.log10(abs(predicted_branch_sum(W, T, 0, 0, 1, freqs_hz=freqs, residual_delay_us=125)))
    band = (freqs >= 1200) & (freqs <= 5000)
    error = (response_magnitude.smooth_fractional_octave(freqs, measured, 6) - response_magnitude.smooth_fractional_octave(freqs, predicted, 6))[band]
    assert score(1, 125) == pytest.approx(np.std(error), rel=0, abs=1e-9)


def _horn_two_way_takes(seed, sign, residual_us, *, measure_repeats=1, timing_repeats=0):
    """A 2**19-point FFT grid at 48 kHz, each take with its own 1% noise. The tweeter
    plays 9.5 dB down, at ``sign`` and ``residual_us`` past the anchor."""
    rng = np.random.default_rng(seed)

    def noisy(tf):
        return tf * (1 + .01 * (rng.standard_normal(tf.size) + 1j * rng.standard_normal(tf.size)))

    freqs, woofer, tweeter = _lr4_branches(FC_HZ, (1 << 18) + 1, SR / 2)
    woofer, tweeter = woofer / (1 + 1j * freqs / 6000), 3 * tweeter * (1 + .1 * np.exp(-.8e-3j * np.pi * freqs))
    (W, T), *repeats = [(noisy(woofer), noisy(tweeter)) for _ in range(1 + measure_repeats)]
    summed_db = 20 * np.log10(abs(woofer + sign * tweeter / 3 * np.exp(-2e-6j * np.pi * residual_us * freqs)))
    played = {"woofer": np.ones_like, "tweeter": lambda f: np.full(f.shape, 1 / 3)}
    references = [SummedAlignmentReference(freqs, summed_db + .05 * rng.standard_normal(freqs.size), played, (1200.0, 5000.0))
                  for _ in range(1 + timing_repeats)]
    return freqs, W, T, dataclasses.replace(references[0], repeat_responses=tuple(references[1:])), tuple(repeats)


@pytest.mark.parametrize("takes, expected", [
    ({"seed": 1, "sign": -1, "residual_us": 34.1, "measure_repeats": 2},
     (-1, 96, 3, 0, .012038688712, .656441525837, .006118892138)),
    ({"seed": 2, "sign": 1, "residual_us": -105.0, "measure_repeats": 0, "timing_repeats": 1},
     (1, -43, 2, 0, .002975309919, .617997715095, .000374018979)),
    ({"seed": 4, "sign": -1, "residual_us": 330.0},
     (-1, 392, 2, 0, .001410864292, .342458575451, .000614331329)),
], ids=["inverted", "timing_repeat", "far_lobe"])
def test_the_timing_fit_on_the_old_fixed_band_gives_the_old_numbers(takes, expected):
    """The numbers are pinned from the selection that the one estimator replaced
    (ADR-0464, #6227)."""
    freqs, W, T, reference, repeats = _horn_two_way_takes(**takes)
    fit = fit_summed_alignment(
        freqs, W, T, reference=reference, band_hz=(1200.0, 5000.0), woofer_role="woofer", tweeter_role="tweeter",
        fc_hz=FC_HZ, anchor_delay_us=61.87, seed_delay_us=61.87, delay_bounds_us=(0.0, 400.0),
        repeats=repeats, saved=(expected[0], expected[1]),
    )
    assert (fit.polarity_sign, fit.delay_us, fit.repeat_count, fit.repeat_spread_us) == expected[:4]
    assert (fit.residual_rms_db, fit.margin_db, fit.repeat_spread_db) == pytest.approx(expected[4:], rel=0, abs=1e-9)
    delays = [repeat.delay_us for repeat in fit.repeats]
    assert fit.repeat_spread_us == max(delays) - min(delays)
    assert fit.repeat_spread_db == pytest.approx(max(r.residual_rms_db for r in fit.repeats)
                                                 - min(r.residual_rms_db for r in fit.repeats), abs=1e-12)
    assert fit.band_hz == (1200.0, 5000.0)
    assert fit.saved_residual_rms_db == pytest.approx(fit.residual_rms_db, abs=1e-12)
    assert fit.saved_repeat_noise_db == pytest.approx(expected[6], abs=1e-9)
    again = fit_summed_alignment(
        freqs, W, T, reference=reference, band_hz=(1200.0, 5000.0), woofer_role="woofer", tweeter_role="tweeter",
        fc_hz=FC_HZ, anchor_delay_us=61.87, seed_delay_us=61.87, delay_bounds_us=(0.0, 400.0),
        repeats=repeats, saved=(expected[0], expected[1]),
    )
    assert again == fit


def _timing_candidate(monkeypatch, W, T, reference, *, freqs, tweeter_repeats=(), saved=None, pose=(0, 0),
                      fc_hz=FC_HZ, snr_short=()):
    """The woofer's branch and each tweeter repeat stand in as driver takes."""
    branches = iter((W, T))
    monkeypatch.setattr(dispatch, "_aligned_branch_tf", lambda *a, **k: (freqs, next(branches), {}))
    responses = tuple(DriverResponse(role, freqs, np.zeros(freqs.size), tf, {}, None, None,
                                     repeat_responses=tuple(DriverResponse(role, freqs, np.zeros(freqs.size), r, {}, None, None)
                                                            for r in rs))
                      for role, tf, rs in (("woofer", W, (W,) * len(tweeter_repeats)), ("tweeter", T, tweeter_repeats)))
    return _build_candidate(np.zeros(1), np.zeros(1), SR, fc_hz, "woofer", "tweeter",
        AlignmentEstimate(0, 0, 0, "normal", 1, .9, anchor_delay_us=0), None,
        alignment_delay_bounds_us=(0, 500), summed_alignment=reference, repeat_responses=responses,
        branch_snr_insufficient=snr_short,
        geometry=MeasurementGeometry(position_deg=pose[0], vertical_deg=pose[1]), applied_alignment=saved)


@pytest.mark.parametrize("phase_noise,verdict", [((0, .002), "measured"), ((0, 1.5), "needs_measurement"), ((0,), "needs_measurement")])
@pytest.mark.parametrize("summed_noise", [None, .002, 8.0])
def test_timing_confidence_uses_the_reads_repeats(monkeypatch, phase_noise, verdict, summed_noise):
    freqs = np.linspace(0, SR / 2, 1025)
    W = np.ones(freqs.size, dtype=complex)
    T = .45 * np.exp(.2j * (freqs / FC_HZ) ** 2)
    measured = predicted_branch_sum(W, T, 0, 0, -1, freqs_hz=freqs, residual_delay_us=40)
    reference = SummedAlignmentReference(freqs, 20 * np.log10(abs(measured)),
        {role: np.ones_like for role in ("woofer", "tweeter")}, (1200, 5000))
    if summed_noise is not None:
        reference = dataclasses.replace(reference, repeat_responses=(dataclasses.replace(reference,
            magnitude_db=reference.magnitude_db + summed_noise * np.sin(freqs / 400)),))
        if len(phase_noise) == 1 and summed_noise < 1:
            verdict = "measured"
        elif summed_noise > 1:
            verdict = "needs_measurement"
    candidate = _timing_candidate(monkeypatch, W, T, reference, freqs=freqs,
        tweeter_repeats=tuple(T * np.exp(1j * noise * (freqs / FC_HZ) ** 2) for noise in phase_noise[1:]))
    fit = candidate.timing_fit
    assert candidate.timing_verdict == verdict
    assert fit.repeat_count == len(phase_noise) * (1 if summed_noise is None else 2)
    assert fit.margin_db >= 0
    assert fit.band_hz == (1200, overlap_band_hz(FC_HZ)[1])
    if fit.repeat_count == 1:
        assert fit.repeat_spread_db is fit.repeat_spread_us is None
        assert fit.residual_rms_db == pytest.approx(0, abs=1e-10)
        assert 0 < fit.margin_db < 20 * np.log10((1 + .45) / (1 - .45))
    else:
        assert (fit.margin_db > fit.repeat_spread_db) is (verdict == "measured")
        assert fit.repeat_spread_us >= 0
    if verdict == "measured":
        assert candidate.delay_us == fit.delay_us == pytest.approx(40, abs=1)
        assert candidate.polarity == "inverted"


@pytest.mark.parametrize("true_delay_us, lobe", [(40, False), (340, True)])
def test_a_fit_outside_the_seeds_lobe_is_not_committed(monkeypatch, true_delay_us, lobe):
    freqs = np.linspace(0, SR / 2, 1025)
    W = np.ones(freqs.size, dtype=complex)
    T = .45 * np.exp(.2j * (freqs / FC_HZ) ** 2)
    measured = predicted_branch_sum(W, T, 0, 0, -1, freqs_hz=freqs, residual_delay_us=true_delay_us)
    reference = SummedAlignmentReference(freqs, 20 * np.log10(abs(measured)),
        {role: np.ones_like for role in ("woofer", "tweeter")}, (1200, 5000))
    candidate = _timing_candidate(monkeypatch, W, T, reference, freqs=freqs, tweeter_repeats=(T,))
    assert candidate.timing_fit.delay_us == pytest.approx(true_delay_us, abs=1)
    assert candidate.timing_fit.margin_db > 0 == candidate.timing_fit.repeat_spread_db
    assert candidate.left_anchor_lobe is lobe
    assert candidate.timing_verdict == ("needs_measurement" if lobe else "measured")


@pytest.mark.parametrize("fc_hz,floor_hz", [(400.0, 150.0), (1600.0, 150.0), (6000.0, 150.0), (1600.0, 1200.0), (1600.0, 1700.0)])
def test_the_timing_fit_band_follows_the_crossover(monkeypatch, fc_hz, floor_hz):
    """The fit reads this crossover's overlap band, cut to where the captures are
    trusted, and only when that band holds the corner (ADR-0464)."""
    freqs = np.linspace(0, SR / 2, 4097)
    W = np.ones(freqs.size, dtype=complex)
    T = .45 * np.exp(.2j * (freqs / fc_hz) ** 2)
    measured = predicted_branch_sum(W, T, 0, 0, -1, freqs_hz=freqs, residual_delay_us=40)
    reference = SummedAlignmentReference(freqs, 20 * np.log10(abs(measured)),
        {role: np.ones_like for role in ("woofer", "tweeter")}, (floor_hz, math.inf))
    candidate = _timing_candidate(monkeypatch, W, T, reference, freqs=freqs, tweeter_repeats=(T,), fc_hz=fc_hz)
    lo, hi = overlap_band_hz(fc_hz)
    assert (candidate.timing_fit.band_hz if candidate.timing_fit else None) == (
        (max(lo, floor_hz), hi) if floor_hz < fc_hz else None)


@pytest.mark.parametrize("floor_ratio", [.99, 1.01])
def test_a_capture_trusted_only_above_the_corner_needs_a_measurement(monkeypatch, floor_ratio):
    freqs = np.linspace(0, SR / 2, 1025)
    W = np.ones(freqs.size, dtype=complex)
    reference = SummedAlignmentReference(freqs, np.zeros(freqs.size),
        {role: np.ones_like for role in ("woofer", "tweeter")}, (FC_HZ * floor_ratio, math.inf))
    candidate = _timing_candidate(monkeypatch, W, W, reference, freqs=freqs, tweeter_repeats=(W,))
    if floor_ratio < 1:
        assert candidate.timing_fit is not None and candidate.timing_needs is None
        return
    assert (candidate.timing_verdict, candidate.timing_fit) == ("needs_measurement", None)
    assert candidate.timing_needs == {"reason": "band_not_covered", "fc_hz": FC_HZ,
                                      "overlap_band_hz": list(overlap_band_hz(FC_HZ)), "trusted_from_hz": FC_HZ * floor_ratio}


@pytest.mark.parametrize("saved", [None, AppliedAlignment(22, "normal", "measured")])
def test_without_a_summed_capture_timing_needs_one(monkeypatch, saved):
    freqs = np.linspace(0, SR / 2, 1025)
    W = np.ones(freqs.size, dtype=complex)
    candidate = _timing_candidate(monkeypatch, W, .45 * W, None, freqs=freqs, saved=saved)
    assert candidate.timing_verdict == ("saved" if saved else "needs_measurement")
    assert candidate.timing_fit is None
    assert candidate.timing_needs == {"reason": "no_summed_capture"}
    assert candidate.alignment_objective in ("saved_timing", "needs_measurement")
    assert analysis_json(SimpleNamespace(drift=None, alignment=None, candidate=candidate, stimulus_id="s",
                                         glitch_detected=False))["timing_needs"] == {"reason": "no_summed_capture"}


@pytest.mark.parametrize("saved,pose,reference_pose", [
    (True, (0, 0), (0, 0)), (True, (20, 0), (0, 0)), (True, (0, 20), (0, 0)), (True, (0, 0), (0, 20)),
    (True, (0, 0), (20, 0)), (False, (0, 0), (0, 0)),
])
@pytest.mark.parametrize("repeat_counts", [(1, 1), (1, 2), (2, 1)])
@pytest.mark.parametrize("summed_repeats", [1, 2])
def test_saved_timing_is_held_until_the_record_is_removed(
        monkeypatch, saved, pose, reference_pose, repeat_counts, summed_repeats):
    freqs = np.linspace(0, SR / 2, 1025)
    W = np.ones(freqs.size, dtype=complex)
    T = .45 * np.exp(.2j * (freqs / FC_HZ) ** 2)
    branches = iter((W, T))
    monkeypatch.setattr(dispatch, "_aligned_branch_tf", lambda *a, **k: (freqs, next(branches), {}))
    measured = predicted_branch_sum(W, T, 0, 0, -1, freqs_hz=freqs, residual_delay_us=40)
    reference = SummedAlignmentReference(freqs, 20 * np.log10(abs(measured)),
        {role: np.ones_like for role in ("woofer", "tweeter")}, (1200, 5000), graph_fingerprint="timing-graph",
        position_deg=reference_pose[0], vertical_deg=reference_pose[1])
    reference = dataclasses.replace(reference, repeat_responses=(dataclasses.replace(reference,
        magnitude_db=reference.magnitude_db + .002 * np.sin(freqs / 400)),) * (summed_repeats - 1))
    responses = tuple(DriverResponse(role, freqs, np.zeros(freqs.size), tf, {}, None, None,
        repeat_responses=(DriverResponse(role, freqs, np.zeros(freqs.size), tf, {}, None, None),) * count)
        for (role, tf), count in zip((("woofer", W), ("tweeter", T)), repeat_counts))
    timing = AppliedAlignment(22, "normal", "measured", {"take_id": "original"}) if saved else None
    candidate = _build_candidate(np.zeros(1), np.zeros(1), SR, FC_HZ, "woofer", "tweeter",
        AlignmentEstimate(0, 0, 0, "normal", 1, .9, anchor_delay_us=0), None,
        alignment_delay_bounds_us=(0, 500), summed_alignment=reference, repeat_responses=responses,
        geometry=MeasurementGeometry(position_deg=pose[0], vertical_deg=pose[1]), applied_alignment=timing)
    assert candidate.timing_verdict == ("saved" if saved else "measured")
    assert candidate.delay_us == (22 if saved else pytest.approx(40, abs=1))
    assert candidate.polarity == ("normal" if saved else "inverted")
    assert candidate.timing_saved == timing
    at_mark = pose == reference_pose == (0, 0)
    assert candidate.timing_graph_fingerprint == ("timing-graph" if at_mark else None)
    fit = candidate.timing_fit
    assert (fit and fit.repeat_count) == ((1 + min(repeat_counts)) * summed_repeats if at_mark else None)
    if at_mark:
        # The fit also runs beside a saved timing and never replaces it (ADR-0464).
        assert fit.delay_us == pytest.approx(40, abs=1) and fit.polarity_sign == -1
        assert summary_timing_fit_json(candidate)["fit_minus_saved_us"] == (
            pytest.approx(fit.delay_us - 22) if saved else None)
    if saved and at_mark:
        assert candidate.timing_verification["residual_rms_db"] > 0
        assert (candidate.timing_verification["repeat_noise_db"] > 0) == (summed_repeats > 1)
        assert candidate.timing_verification["residual_floor_db"] == .5
    else:
        assert candidate.timing_verification is None


@pytest.mark.parametrize("snr_short, unmodelled, reasons", [
    ((), (), {}),
    (("woofer", "tweeter"), (), {"snr_short": ["tweeter", "woofer"]}),
    ((), ("woofer:rear",), {"graph_mismatch": ["woofer:rear"]}),
])
def test_saved_timing_verification_names_why_it_is_not_comparable(monkeypatch, snr_short, unmodelled, reasons):
    """#5632"""
    freqs = np.linspace(0, SR / 2, 1025)
    W = np.ones(freqs.size, dtype=complex)
    T = .45 * np.exp(2j * (freqs / FC_HZ) ** 2)
    branches = iter((W, T))
    monkeypatch.setattr(dispatch, "_aligned_branch_tf", lambda *a, **k: (freqs, next(branches), {}))
    measured = predicted_branch_sum(W, T, 0, 0, -1, freqs_hz=freqs, residual_delay_us=40)
    reference = SummedAlignmentReference(freqs, 20 * np.log10(abs(measured)),
        {role: np.ones_like for role in ("woofer", "tweeter")}, (1200, 5000))
    reference = dataclasses.replace(reference, repeat_responses=(dataclasses.replace(reference, unmodelled_targets=unmodelled),))
    candidate = _build_candidate(np.zeros(1), np.zeros(1), SR, FC_HZ, "woofer", "tweeter",
        AlignmentEstimate(0, 0, 0, "normal", 1, .9, anchor_delay_us=0), None,
        alignment_delay_bounds_us=(0, 500), summed_alignment=reference, branch_snr_insufficient=snr_short,
        geometry=MeasurementGeometry(position_deg=0, vertical_deg=0),
        applied_alignment=AppliedAlignment(22, "normal", "measured", {"take_id": "original"}))
    verification = candidate.timing_verification
    assert verification["residual_rms_db"] > verification["residual_floor_db"]
    assert (verification["status"], verification["reasons"]) == ("not_comparable" if reasons else "comparable", reasons)


def test_a_wrong_saved_timing_is_judged_on_its_own_pair_not_the_good_fit_beside_it(monkeypatch):
    """The verify numbers belong to the saved pair (ADR-0464)."""
    freqs = np.linspace(0, SR / 2, 1025)
    W = np.ones(freqs.size, dtype=complex)
    T = .45 * np.exp(2j * (freqs / FC_HZ) ** 2)
    measured = predicted_branch_sum(W, T, 0, 0, -1, freqs_hz=freqs, residual_delay_us=40)
    reference = SummedAlignmentReference(freqs, 20 * np.log10(abs(measured)),
        {role: np.ones_like for role in ("woofer", "tweeter")}, (1200, 5000))
    reference = dataclasses.replace(reference, repeat_responses=(dataclasses.replace(
        reference, magnitude_db=reference.magnitude_db + .002 * np.sin(freqs / 400)),))
    saved = AppliedAlignment(22, "normal", "measured", {"take_id": "original"})
    candidate = _timing_candidate(monkeypatch, W, T, reference, freqs=freqs, tweeter_repeats=(T,), saved=saved)
    fit, verification = candidate.timing_fit, candidate.timing_verification
    assert fit.delay_us == pytest.approx(40, abs=1) and fit.residual_rms_db < .05
    assert (verification["residual_rms_db"], verification["repeat_noise_db"]) == (
        fit.saved_residual_rms_db, fit.saved_repeat_noise_db)
    assert verification["residual_rms_db"] > verification["residual_floor_db"]
    assert timing_next_action({"saved": saved, "verification": verification})["id"] == "reset_timing"


def test_a_takes_level_is_read_from_its_located_sweeps_not_the_room_before_them():
    """The floor is read in the quiet window before the take's pilots (ADR-0364)."""
    program = build_measure_program(
        {"woofer": -20.0}, (RoleBand("woofer", 0, FrequencyBand(20.0, 2000.0)),),
        sweep_durations={"woofer": 1.0}, sweep_band_hz=(20.0, 2000.0), gap_s=0.5, guard_s=0.25,
        pilot_gap_s=0.25, leading_pilot_gains_db=(-30.0, -20.0), leading_pilot_role="woofer",
    )
    quiet = _synthesize(program, woofer_ir=_band_impulse(40, 20.0, 2000.0, 0.5), tweeter_ir=np.zeros(1),
                        global_offset=SR)
    loud = quiet.copy()
    loud[:SR // 2] += np.random.default_rng(1).normal(0.0, 0.3, SR // 2)

    levels = [program_analysis_dispatch.analyze_program_capture(program, capture, SR).stimulus_levels[0]
              for capture in (quiet, loud)]

    assert levels[0].level_db - levels[0].floor_db > 40.0
    assert (levels[1].level_db, levels[1].floor_db) == pytest.approx((levels[0].level_db, levels[0].floor_db), abs=0.01)


@pytest.mark.parametrize("band_hz", [(20.0, 2000.0), (300.0, 2000.0), (1000.0, 2000.0)])
@pytest.mark.parametrize("start_s", [0.3, 1.2, 2.5])
def test_a_level_probe_reads_each_burst_it_played_at_its_own_gain(band_hz, start_s):
    """A late start, first bursts lost to an amplifier that wakes late, one burst under
    the room, and a play cut short: no level is read for a burst that never played,
    even where the room thumped (ADR-0365)."""
    gains = (-66.0, -60.0, -54.0, -48.0, -42.0, -36.0, -30.0)
    program = build_level_probe_program(RoleBand("woofer", 0, FrequencyBand(*band_hz)), gains,
                                        sweep_band_hz=band_hz, gap_s=0.5, downstream_gain_db=0.0, channels=1)
    offset = round(start_s * SR)
    capture = _synthesize(program, woofer_ir=_band_impulse(40, *band_hz, 1.0), tweeter_ir=np.zeros(1),
                          global_offset=offset, noise=0.0)
    capture[:offset + program.segment("level_probe_2").start_sample] = 0.0
    cut = program.segment("level_probe_5")
    capture[offset + cut.start_sample + cut.n_samples // 2:] = 0.0
    thump = offset + program.segment("level_probe_6").start_sample
    capture[thump:thump + SR // 20] += 0.3 * np.sin(2 * np.pi * np.sqrt(band_hz[0] * band_hz[1]) * np.arange(SR // 20) / SR)
    capture += np.random.default_rng(3).normal(0.0, 10 ** (-55 / 20), capture.size)

    analysis = program_analysis_dispatch.analyze_program_capture(program, capture, SR)

    readings = {reading.gain_db: reading for reading in analysis.stimulus_levels}
    assert -30.0 not in readings
    heard = [readings[gain] for gain in (-48.0, -42.0)]
    assert all(reading.trusted for reading in heard)
    assert abs((heard[0].level_db - heard[0].gain_db) - (heard[1].level_db - heard[1].gain_db)) < 1.0
    assert all(abs(loc.located_start - loc.scheduled_start) < SR // 100 for loc in analysis.locations
               if loc.confidence >= SWEEP_LOCATE_CONFIDENCE_FLOOR)


# A jts3 seat probe heard an arrival 8.6 ms after the first and 1.1 dB under it: the
# correlation peak then has a 0.13 margin over its neighbours, and 0.06 at 0.45 dB
# under (ADR-0442).
_PROBE_GAINS = (-60.0, -54.0, -48.0, -42.0, -36.0, -30.0, -24.0)
_PROBE_SPL = {"sens_factor_db": -12.07, "ceiling_db_spl": 85.0}
_STOPPED = {**_PROBE_SPL, "stopped_at_db_spl": 76.0}
_KNOCK = np.exp(-np.arange(SR // 20) / (0.01 * SR))


def _echoey_probe(*, stopped_in: int, dropped: int | None = None, arrival: float = 0.88):
    """One early arrival at ``arrival`` of the first; play stops in burst
    ``stopped_in`` and drops out over burst ``dropped``."""
    program = build_summed_level_probe_program(_PROBE_GAINS, sweep_band_hz=(20.0, 20000.0), gap_s=0.5,
                                               downstream_gain_db=0.0)
    room = np.zeros(SR // 50)
    room[[96, 96 + round(0.0086 * SR)]] = (1.0, arrival)
    offset = SR // 4
    capture = _synthesize(program, woofer_ir=room, tweeter_ir=np.zeros(1), global_offset=offset,
                          noise=10 ** (-70 / 20))
    if dropped is not None:
        lost = slice(offset + program.segment(f"level_probe_{dropped}").start_sample,
                     offset + program.segment(f"level_probe_{dropped + 1}").start_sample)
        capture[lost] = np.random.default_rng(1).normal(0.0, 10 ** (-70 / 20), lost.stop - lost.start)
    burst = program.segment(f"level_probe_{stopped_in}")
    return program, capture[:offset + burst.start_sample + burst.n_samples // 3 + round(WIRED_POST_ROLL_S * SR)], offset


def _probe_verdict(program, capture, spl, report=None):
    analysis = program_analysis_dispatch.analyze_program_capture(program, capture, SR, capture_report=report)
    return analysis, _capture_dispatch.assess(analysis, phase=program.phase, program=program, spl=spl,
                                              pose_level=SEAT_LEVEL)


@pytest.mark.parametrize("arrival, floor", [(0.88, SWEEP_LOCATE_CONFIDENCE_FLOOR),
                                            (0.95, _capture_dispatch.LOCATE_MIN_CONFIDENCE)])
def test_a_probe_heard_through_an_early_arrival_reads_each_burst_at_its_anchor(arrival, floor):
    """No burst has a sharp correlation peak over the arrival behind it, so the
    staircase places each burst (ADR-0442)."""
    program, capture, offset = _echoey_probe(stopped_in=5, arrival=arrival)

    analysis, verdict = _probe_verdict(program, capture, _STOPPED)

    assert max(loc.confidence for loc in analysis.locations if loc.kind == KIND_SUMMED_SWEEP) < floor
    assert (verdict.fault, verdict.next) == (None, "retake_louder")
    top = program.segment("level_probe_4")
    played = stimulus_level([capture[offset + top.start_sample + 96:][:top.n_samples]], None,
                            gain_db=top.gain_db, sample_rate=SR, band_hz=(20.0, 20000.0))
    readings = {reading.gain_db: reading for reading in analysis.stimulus_levels}
    assert max(readings) == top.gain_db and readings[top.gain_db].trusted
    assert readings[top.gain_db].level_db == pytest.approx(played.level_db, abs=0.5)
    assert verdict.evidence["level_db_spl"] == pytest.approx(
        MicSensitivity(_PROBE_SPL["sens_factor_db"]).db_spl_from_dbfs(played.level_db), abs=0.5)


def test_a_probe_whose_program_never_played_reads_nothing_where_the_room_knocked(monkeypatch):
    """A knock at each burst's start is well over the room, but no burst played
    (ADR-0442)."""
    monkeypatch.setattr(_capture_dispatch, "read_output_volume", lambda: {})
    program, capture, offset = _echoey_probe(stopped_in=5)
    rng = np.random.default_rng(1)
    room = rng.normal(0.0, 10 ** (-70 / 20), capture.size)
    for burst in program.stimulus_segments():
        start = offset + burst.start_sample
        if start + _KNOCK.size < room.size:
            room[start:start + _KNOCK.size] += 10 ** (-40 / 20) * rng.normal(size=_KNOCK.size) * _KNOCK

    analysis, verdict = _probe_verdict(program, room, _STOPPED)

    assert analysis.stimulus_levels == ()
    assert (verdict.fault, verdict.next, verdict.next_gain_db) == (REASON_LOCATE_FAILED, "fix_and_retake", None)


def test_a_probe_solves_from_the_highest_burst_it_heard_past_a_dropout():
    """The dropout leaves a knock over the room in the top burst's window, but no
    burst played there (ADR-0442, ADR-0411)."""
    program, capture, offset = _echoey_probe(stopped_in=5, dropped=4)
    lost = program.segment("level_probe_4")
    start = offset + lost.start_sample
    capture[start:start + _KNOCK.size] += 10 ** (-40 / 20) * np.random.default_rng(50).normal(size=_KNOCK.size) * _KNOCK

    analysis, verdict = _probe_verdict(program, capture, _STOPPED)

    assert stimulus_level([capture[start:start + lost.n_samples]], capture[offset:offset + SR], gain_db=lost.gain_db,
                          sample_rate=SR, band_hz=(20.0, 20000.0)).trusted
    whole = _probe_verdict(*_echoey_probe(stopped_in=5)[:2], _STOPPED)[1]
    assert verdict.fault is None and verdict.next_gain_db <= whole.next_gain_db + 0.5
    assert max(reading.gain_db for reading in analysis.stimulus_levels) == -42.0


def test_a_probe_whose_ledger_names_lost_frames_is_never_levelled():
    """Frames lost inside the top burst can make it read low (ADR-0443)."""
    program, capture, offset = _echoey_probe(stopped_in=5)
    top = program.segment("level_probe_4")
    start, lost = offset + top.start_sample + top.n_samples // 4, round(0.2 * SR)
    capture = np.delete(capture, slice(start, start + lost))

    analysis, verdict = _probe_verdict(program, capture, _STOPPED, {"capture_gaps": 1, "capture_gap_frames": lost})

    assert analysis.stimulus_levels
    assert (verdict.ok, verdict.fault, verdict.next, verdict.charge, verdict.next_gain_db) == (
        False, REASON_CAPTURE_OVERRUN, "retake_same", "speaker", None)
