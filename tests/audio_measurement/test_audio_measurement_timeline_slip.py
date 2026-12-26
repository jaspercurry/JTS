# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import numpy as np
import pytest

from jasper.audio_measurement.program_analysis.timeline_slip import (
    SLIP_GATE_SAMPLES,
    STEP_RSS_RATIO,
    TimelineStepFit,
    fit_timeline_step,
    slip_rejects_capture,
)

# The interleaved MEASURE layout, in samples at 48 kHz: 2 s guard, 4 s woofer, 3 s
# tweeter, ~1 s gaps. The interleave matters, the exact spacing does not.
_ROLES = ("woofer", "tweeter", "woofer", "tweeter", "woofer", "tweeter")
_STARTS = (96_000, 336_000, 528_000, 768_000, 960_000, 1_200_000)

# Samples. ~0.6 ms between the drivers is an ordinary two-way value, not a slip.
_ACOUSTIC = {"woofer": 40.0, "tweeter": 11.0}

# Mic-vs-playback clock offset: +32 ppm was measured on this rig class.
_EPSILON = 32e-6

# Locate noise on the hardware, in samples; the calibration test below ties it down.
_HARDWARE_SD = 0.10

# The shipped spread statistic's range on 28 real captures, in samples.
_D7_SPREAD_MIN, _D7_SPREAD_MAX = 0.038, 0.299


def _capture(
    *,
    step: float = 0.0,
    cut: int = 0,
    noise_sd: float = 0.0,
    seed: int = 0,
    epsilon: float = _EPSILON,
) -> tuple[tuple[int, ...], tuple[float, ...], tuple[str, ...]]:
    rng = np.random.default_rng(seed)
    located = []
    for index, (start, role) in enumerate(zip(_STARTS, _ROLES)):
        value = _ACOUSTIC[role] + start * (1.0 + epsilon)
        if cut and index >= cut:
            value += step
        if noise_sd:
            value += float(rng.normal(0.0, noise_sd))
        located.append(value)
    return _STARTS, tuple(located), _ROLES


def _fit(**kwargs) -> TimelineStepFit:
    starts, located, roles = _capture(**kwargs)
    return fit_timeline_step(starts, located, roles)


def _spread_statistic(located: tuple[float, ...]) -> float:
    """The SHIPPED guard's statistic: max demeaned within-role deviation."""
    worst = 0.0
    for role in ("woofer", "tweeter"):
        idx = [i for i, r in enumerate(_ROLES) if r == role]
        scheduled = np.array([_STARTS[i] - _STARTS[idx[0]] for i in idx], float)
        measured = np.array([located[i] - located[idx[0]] for i in idx], float)
        resid = measured - scheduled * (1.0 + _EPSILON)
        worst = max(worst, float(np.abs(resid - resid.mean()).max()))
    return worst


def test_simulated_noise_reproduces_the_hardware_statistic():
    """Anchor the battery to hardware before reading anything off it."""
    values = []
    for seed in range(4000):
        _, located, _ = _capture(noise_sd=_HARDWARE_SD, seed=seed)
        values.append(_spread_statistic(located))
    values = np.array(values)
    assert _D7_SPREAD_MIN < values.mean() < 0.20, (
        f"simulated spread mean {values.mean():.3f} no longer sits inside "
        f"D7's measured hardware range {_D7_SPREAD_MIN}-{_D7_SPREAD_MAX}"
    )
    # The hardware maximum must sit inside this distribution, not past its tail.
    assert np.percentile(values, 99) > _D7_SPREAD_MAX * 0.7


def test_clean_capture_is_not_rejected():
    fit = _fit(noise_sd=_HARDWARE_SD, seed=11)
    assert fit.resolvable
    assert not slip_rejects_capture(fit)


def test_real_driver_delay_is_absorbed_not_reported():
    starts, located, roles = _capture(noise_sd=0.0)
    inflated = tuple(
        value + (96.0 if role == "woofer" else 0.0)
        for value, role in zip(located, roles)
    )
    assert not slip_rejects_capture(fit_timeline_step(starts, inflated, roles))


def test_pure_clock_drift_is_not_a_slip():
    """Drift is a slope, a slip is a step."""
    assert not slip_rejects_capture(
        _fit(noise_sd=0.05, epsilon=400e-6, seed=5)
    )


@pytest.mark.parametrize(
    "noise_sd, max_false_rejection_pct",
    [
        (0.05, 0.0),
        (_HARDWARE_SD, 0.0),   # the hardware operating point: none, ever
        (0.20, 0.0),           # 2x worse than anything observed
        (0.30, 2.0),           # 3x worse; the gate is allowed to fray here
    ],
)
def test_false_rejection_rate_on_clean_captures(noise_sd, max_false_rejection_pct):
    rejected = 0
    worst = 0.0
    for seed in range(1000):
        fit = _fit(noise_sd=noise_sd, seed=seed)
        worst = max(worst, abs(fit.step_samples))
        if slip_rejects_capture(fit):
            rejected += 1
    pct = 100.0 * rejected / 1000
    assert pct <= max_false_rejection_pct, (
        f"{pct:.2f}% of clean captures rejected at locate-noise sd={noise_sd} "
        f"(bound {max_false_rejection_pct}%); worst spurious step "
        f"{worst:.3f} vs gate {SLIP_GATE_SAMPLES}"
    )


@pytest.mark.parametrize("step", [2.0, -2.0, 7.0, -7.0])
@pytest.mark.parametrize("cut", [1, 2, 3, 4, 5])
def test_detects_slips_at_every_interior_cut(step, cut):
    """Between two per-driver segments a slip biases the woofer-vs-tweeter comparison."""
    fit = _fit(step=step, cut=cut, noise_sd=_HARDWARE_SD, seed=3)
    assert slip_rejects_capture(fit), (
        f"missed a {step:+g}-sample slip at cut {cut}: "
        f"step={fit.step_samples:.3f} rss_ratio={fit.rss_ratio:.3f}"
    )
    # The sign is not recoverable at even cuts: see the next test.
    assert abs(fit.step_samples) == pytest.approx(abs(step), abs=0.5)


def test_slip_location_and_sign_are_ambiguous_at_even_cuts():
    def attribution(cut: int) -> float:
        agree = total = 0
        for seed in range(200):
            fit = _fit(step=3.0, cut=cut, noise_sd=_HARDWARE_SD, seed=seed)
            if slip_rejects_capture(fit):
                total += 1
                agree += fit.cut_index == cut
        return agree / max(total, 1)

    for odd_cut in (1, 3, 5):
        assert attribution(odd_cut) > 0.95, (
            f"cut {odd_cut} used to attribute exactly and no longer does"
        )
    for even_cut in (2, 4):
        assert attribution(even_cut) < 0.90, (
            f"cut {even_cut} now attributes better than the mirror-solution "
            "degeneracy allows — if a model change earned that, the "
            "TimelineStepFit docstring's 'read the magnitude' rule is stale"
        )


@pytest.mark.parametrize(
    "step, label",
    [
        (1.986, "Stage-0 p001A — the slip the spread guard passes"),
        (7.008, "Stage-0 p004B — one whole USB isochronous packet"),
    ],
)
def test_detects_the_two_real_stage0_slips(step, label):
    detected = sum(
        slip_rejects_capture(
            _fit(step=step, cut=2, noise_sd=_HARDWARE_SD, seed=seed)
        )
        for seed in range(1000)
    )
    assert detected >= 950, (
        f"{label}: detected {detected}/1000 at the hardware operating point"
    )


def test_one_sample_slip_is_honestly_out_of_reach():
    detected = sum(
        slip_rejects_capture(
            _fit(step=1.0, cut=2, noise_sd=_HARDWARE_SD, seed=seed)
        )
        for seed in range(500)
    )
    assert detected < 100, (
        f"one-sample slips are now detected {detected}/500 — if this is real, "
        "SLIP_GATE_SAMPLES' stated limit and its false-rejection evidence both "
        "need re-deriving, not just this bound relaxing"
    )


def test_detection_control_pair_shares_everything_but_the_step():
    """If the pair agrees, the tests above measure their own scaffolding."""
    common = dict(cut=2, noise_sd=_HARDWARE_SD, seed=42)
    assert not slip_rejects_capture(_fit(step=0.0, **common))
    assert slip_rejects_capture(_fit(step=3.0, **common))


def test_unresolvable_fit_never_rejects():
    """Too few sweeps is missing evidence, never a fault."""
    fit = fit_timeline_step(
        (96_000.0, 336_000.0, 528_000.0),
        (40.0, 11.0, 500.0),
        ("woofer", "tweeter", "woofer"),
    )
    assert not fit.resolvable
    assert not slip_rejects_capture(fit)
    assert fit.step_samples == 0.0


def test_parallel_sequence_lengths_are_enforced():
    with pytest.raises(ValueError):
        fit_timeline_step((1.0, 2.0), (1.0,), ("woofer", "tweeter"))


def test_both_admission_rules_are_required():
    """The RSS ratio stops a step-sized wobble that explains nothing."""
    assert not slip_rejects_capture(
        TimelineStepFit(
            step_samples=5.0, cut_index=2, rss_ratio=0.9, resolvable=True
        )
    )
    assert slip_rejects_capture(
        TimelineStepFit(
            step_samples=5.0, cut_index=2, rss_ratio=STEP_RSS_RATIO,
            resolvable=True,
        )
    )
