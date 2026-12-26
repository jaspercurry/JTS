# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import logging

import numpy as np
import pytest
from scipy.signal import fftconvolve

from jasper.audio_measurement.response import deconv
from jasper.audio_measurement.stimulus import sweep
from tests._deconvolve import deconvolve


def test_synchronized_swept_sine_basic_shape():
    sig, meta = sweep.synchronized_swept_sine(
        f1=20.0, f2=20000.0, duration_approx_s=2.0,
        sample_rate=48000, amplitude_dbfs=-12.0,
    )
    assert sig.dtype == np.float32
    assert sig.ndim == 1
    # Duration is rounded for synchronization, not exact 2.0 s.
    assert abs(meta.duration_s - 2.0) < 0.5
    assert meta.sample_rate == 48000
    assert len(sig) == meta.n_samples
    expected_peak = 10 ** (-12.0 / 20)  # ≈ 0.251
    actual_peak = float(np.max(np.abs(sig)))
    assert actual_peak <= expected_peak + 0.01
    assert actual_peak > expected_peak * 0.85  # allow fade-edge dip


def test_synchronized_sweep_metadata_matches_realized_generator_plan():
    planned = sweep.synchronized_sweep_metadata(
        f1=500.0,
        f2=8000.0,
        duration_approx_s=3.7,
        sample_rate=48000,
        amplitude_dbfs=-12.0,
    )
    signal, realized = sweep.synchronized_swept_sine(
        f1=500.0,
        f2=8000.0,
        duration_approx_s=3.7,
        sample_rate=48000,
        amplitude_dbfs=-12.0,
    )

    assert planned == realized
    assert planned.n_samples == len(signal)


def test_synchronized_sweep_metadata_does_not_allocate_pcm(monkeypatch):
    monkeypatch.setattr(
        np,
        "arange",
        lambda *_args, **_kwargs: pytest.fail("metadata planning allocated PCM"),
    )

    meta = sweep.synchronized_sweep_metadata(
        f1=500.0,
        f2=8000.0,
        duration_approx_s=4.0,
    )

    assert meta.n_samples > 0


def test_synchronized_swept_sine_starts_and_ends_near_zero():
    """A step at either end is a click, so the sweep has a 5 ms fade at each end."""
    sig, _ = sweep.synchronized_swept_sine(
        duration_approx_s=2.0, sample_rate=48000,
    )
    assert abs(float(sig[0])) < 1e-3
    assert abs(float(sig[-1])) < 1e-3


def test_synchronized_swept_sine_rejects_invalid_params():
    with pytest.raises(ValueError, match="f1 must be positive"):
        sweep.synchronized_swept_sine(f1=-1, f2=20000)
    with pytest.raises(ValueError, match="must be > f1"):
        sweep.synchronized_swept_sine(f1=20000, f2=20)
    with pytest.raises(ValueError, match="Nyquist"):
        sweep.synchronized_swept_sine(
            f1=20.0, f2=24000.0, sample_rate=48000,
        )


def test_synchronized_swept_sine_instantaneous_frequency_monotonic():
    sig, meta = sweep.synchronized_swept_sine(
        f1=100.0, f2=2000.0, duration_approx_s=1.0,
        sample_rate=48000, amplitude_dbfs=-3.0,
    )
    # Frequency = zero-crossings / (2 * window_s).
    sr = meta.sample_rate
    win = sr // 50  # 20 ms windows
    freqs_est = []
    for start in range(0, len(sig) - win, win):
        chunk = sig[start:start + win]
        zcs = int(np.sum(np.diff(np.sign(chunk)) != 0))
        freqs_est.append(zcs * sr / (2 * win))
    freqs_est = np.array(freqs_est[2:-2])  # drop edges (fades skew the count)
    # The zero-crossing count is quantized, so a small downward jitter is OK.
    diffs = np.diff(freqs_est)
    assert (diffs >= -5).mean() > 0.8


def _convolve_with_ir(signal: np.ndarray, ir: np.ndarray) -> np.ndarray:
    return fftconvolve(signal, ir, mode="full")


def test_deconv_recovers_delta_ir():
    sig, meta = sweep.synchronized_swept_sine(
        duration_approx_s=2.0, sample_rate=48000,
    )
    delay_samples = 4800  # 100 ms at 48 kHz
    ir_truth = np.zeros(delay_samples + 100, dtype=np.float32)
    ir_truth[delay_samples] = 1.0
    captured = _convolve_with_ir(sig, ir_truth)

    ir = deconvolve(
        captured.astype(np.float64), sig.astype(np.float64),
        sample_rate=48000,
    )
    peak_idx = int(np.argmax(np.abs(ir)))
    # The IR window starts 5 ms before the peak by default.
    expected_peak = int(round(0.005 * 48000))
    assert abs(peak_idx - expected_peak) < 10
    peak_val = float(np.abs(ir[peak_idx]))
    rest = np.abs(ir).copy()
    rest[max(0, peak_idx - 5):peak_idx + 6] = 0
    assert peak_val > 5 * float(np.max(rest))


def test_deconv_recovers_short_decay_ir():
    sig, _ = sweep.synchronized_swept_sine(
        duration_approx_s=2.0, sample_rate=48000,
    )
    sr = 48000
    direct_idx = 1000
    reflection_idx = direct_idx + 1500  # ~31 ms later
    ir_truth = np.zeros(reflection_idx + 200, dtype=np.float32)
    ir_truth[direct_idx] = 1.0
    ir_truth[reflection_idx] = 0.4  # 8 dB down reflection
    captured = _convolve_with_ir(sig, ir_truth)

    ir = deconvolve(
        captured.astype(np.float64), sig.astype(np.float64),
        sample_rate=sr, post_arrival_ms=100.0,
    )
    peak_idx = int(np.argmax(np.abs(ir)))
    refl_window_start = peak_idx + 1500 - 50
    refl_window_end = peak_idx + 1500 + 50
    if refl_window_end <= len(ir):
        refl_peak = float(np.max(np.abs(ir[refl_window_start:refl_window_end])))
        direct_peak = float(np.abs(ir[peak_idx]))
        ratio = refl_peak / direct_peak
        # The ε regularizer and the finite FFT length distort the relative amplitude.
        assert 0.2 < ratio < 0.6


def test_cap_capture_length_truncates_floors_and_disables(caplog):
    """The bound is never below the sweep length, and a cap ≤ 0 disables it."""
    sr = 8000
    sweep_len = 8000

    within = np.zeros(sweep_len * 2, dtype=np.float64)  # 16000 ≤ 3 s cap
    assert deconv.cap_capture_length(
        within, sweep_len=sweep_len, sample_rate=sr, max_capture_seconds=3.0,
    ) is within

    overlong = np.zeros(int(10 * sr), dtype=np.float64)  # 80000 samples
    with caplog.at_level(logging.WARNING, logger="jasper.audio_measurement.response.deconv"):
        capped = deconv.cap_capture_length(
            overlong, sweep_len=sweep_len, sample_rate=sr, max_capture_seconds=2.0,
        )
    assert len(capped) == 2 * sr
    assert any("truncating" in r.getMessage() for r in caplog.records)

    floored = deconv.cap_capture_length(
        overlong, sweep_len=sweep_len, sample_rate=sr, max_capture_seconds=0.1,
    )
    assert len(floored) == sweep_len

    assert deconv.cap_capture_length(
        overlong, sweep_len=sweep_len, sample_rate=sr, max_capture_seconds=0,
    ) is overlong


def test_deconv_caps_overlong_capture(caplog):
    """An oversized upload must not drive a multi-GB FFT working set."""
    sr = 8000
    sig, _ = sweep.synchronized_swept_sine(
        f1=20.0, f2=3500.0, duration_approx_s=1.0, sample_rate=sr,
    )
    delay = 800  # 100 ms direct arrival
    ir_truth = np.zeros(delay + 50, dtype=np.float32)
    ir_truth[delay] = 1.0
    base = _convolve_with_ir(sig, ir_truth).astype(np.float64)

    cap_s = 2.0
    cap_samples = max(len(sig), int(round(cap_s * sr)))
    overlong = np.concatenate([base, np.zeros(20 * sr, dtype=np.float64)])
    assert len(overlong) > cap_samples

    with caplog.at_level(logging.WARNING, logger="jasper.audio_measurement.response.deconv"):
        ir_capped = deconvolve(
            overlong, sig.astype(np.float64),
            sample_rate=sr, max_capture_seconds=cap_s,
        )
    ir_pretruncated = deconvolve(
        overlong[:cap_samples], sig.astype(np.float64),
        sample_rate=sr, max_capture_seconds=cap_s,
    )

    assert np.array_equal(ir_capped, ir_pretruncated)
    assert any(
        "truncating to bound FFT memory" in r.getMessage()
        for r in caplog.records
    )


def test_deconv_default_cap_leaves_normal_capture_untouched(caplog):
    sr = 8000
    sig, _ = sweep.synchronized_swept_sine(
        f1=20.0, f2=3500.0, duration_approx_s=1.0, sample_rate=sr,
    )
    delay = 800
    ir_truth = np.zeros(delay + 50, dtype=np.float32)
    ir_truth[delay] = 1.0
    captured = _convolve_with_ir(sig, ir_truth).astype(np.float64)
    assert len(captured) < int(deconv.DEFAULT_MAX_CAPTURE_SECONDS * sr)

    with caplog.at_level(logging.WARNING, logger="jasper.audio_measurement.response.deconv"):
        ir_default = deconvolve(
            captured, sig.astype(np.float64), sample_rate=sr,
        )
    ir_uncapped = deconvolve(
        captured, sig.astype(np.float64), sample_rate=sr,
        max_capture_seconds=0,  # cap disabled
    )
    assert np.array_equal(ir_default, ir_uncapped)
    assert not any("truncating" in r.getMessage() for r in caplog.records)


def test_magnitude_response_basic_shape():
    sr = 48000
    ir = np.zeros(8192, dtype=np.float32)
    ir[100] = 1.0
    freqs, mag_db = deconv.magnitude_response(ir, sr)
    # magnitude_response normalizes the peak to 0 dB.
    band = (freqs >= 200) & (freqs <= 10000)
    midband_mag = mag_db[band]
    assert float(np.max(midband_mag)) <= 0.001
    assert float(np.min(midband_mag)) > -0.5


@pytest.mark.parametrize(
    ("value", "expected"),
    [(0, 1), (1, 1), (2, 2), (3, 4), (8192, 8192), (8193, 16384)],
)
def test_next_power_of_two(value: int, expected: int) -> None:
    assert deconv._next_power_of_two(value) == expected


@pytest.mark.parametrize("silent", [False, True])
def test_deconv_does_not_amplify_unexcited_noise(silent):
    stimulus, _ = sweep.synchronized_swept_sine(
        f1=500, f2=2000, duration_approx_s=1, sample_rate=48000,
    )
    if silent:
        stimulus[:] = 0
    captured = np.pad(stimulus * 0.04, (800, 1000))
    captured += np.random.default_rng(9).normal(0, 1e-7, captured.size)
    recovered = deconv.regularized_deconvolution_full(captured, stimulus, 48000)
    assert np.all(np.isfinite(recovered))
    frequencies = np.fft.rfftfreq(recovered.size, 1 / 48000)
    spectrum = np.abs(np.fft.rfft(recovered))
    assert np.max(spectrum[frequencies >= 5000]) < 0.001
    if silent:
        assert np.count_nonzero(recovered) == 0


def test_deconv_of_a_full_range_sweep_reads_flat_across_its_band():
    """A log sweep's power falls as 1/f; the default floor must stay under it
    up to the top of the widest band the product sweeps."""
    stimulus, _ = sweep.synchronized_swept_sine(
        f1=20, f2=23000, duration_approx_s=6, sample_rate=48000,
    )
    recovered = deconv.regularized_deconvolution_full(
        np.pad(stimulus, (0, 48000)), stimulus, 48000,
    )
    frequencies = np.fft.rfftfreq(recovered.size, 1 / 48000)
    magnitude_db = 20 * np.log10(np.abs(np.fft.rfft(recovered)))
    band = (frequencies >= 24) & (frequencies <= 22500)
    assert np.max(np.abs(magnitude_db[band])) < 0.05
