# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Impulse-response gating: the search-bound window, its floors and the block shapes."""
from __future__ import annotations

import numpy as np
import pytest

from jasper.audio_measurement import gating

SR = 48000


def _delta_ir(n_samples: int, peak_idx: int, *, amplitude: float = 1.0) -> np.ndarray:
    ir = np.zeros(n_samples, dtype=np.float64)
    ir[peak_idx] = amplitude
    return ir


def _decaying_ir() -> np.ndarray:
    """A smooth arrival at sample 500 with a 2 ms decay and no reflection."""
    ir = np.zeros(int(0.030 * SR))
    t = np.arange(ir.size - 500) / SR
    ir[500:] = np.exp(-t / 0.002) - 0.5 * np.exp(-t / 0.0004)
    return ir


# ---------- the floors ------------------------------------------------------


def test_f_valid_floor_hz_4ms_window_is_250hz():
    assert gating.f_valid_floor_hz(0.004) == pytest.approx(250.0)


@pytest.mark.parametrize("bad", [0.0, -0.001, float("nan"), float("inf")])
def test_both_window_floors_guard_nonpositive_and_nonfinite(bad):
    assert gating.f_valid_floor_hz(bad) == float("inf")
    assert gating.f_trusted_floor_hz(bad) == float("inf")


def test_f_trusted_floor_is_two_and_a_half_times_the_nominal_one():
    assert gating.f_trusted_floor_hz(0.004) == pytest.approx(625.0)
    assert gating.f_trusted_floor_hz(0.007) == pytest.approx(1000.0 / 7.0 * 2.5)


@pytest.mark.parametrize(
    ("t_first_bounce_s", "expected_hz"), [(0.0025, 1000.0), (0.003, 2500.0 / 3.0)]
)
def test_f_entanglement_floor_divides_the_multiplier_by_the_bounce_time(
    t_first_bounce_s, expected_hz
):
    assert gating.f_entanglement_floor_hz(t_first_bounce_s) == pytest.approx(expected_hz)


@pytest.mark.parametrize("bad", [0.0, -0.001, float("nan"), float("inf")])
def test_f_entanglement_floor_refuses_rather_than_returning_a_floor(bad):
    """Not its siblings' ``+inf``: an absent or non-physical bounce time has no
    floor, and the caller reaches for ``ENTANGLEMENT_SOURCE_UNKNOWN``."""
    with pytest.raises(ValueError):
        gating.f_entanglement_floor_hz(bad)


@pytest.mark.parametrize(
    ("hz", "source"),
    [
        (1000.0, "measured_reflection"),
        (1000.0, ""),
        (1000.0, 3),
        (1000.0, None),
        (1000.0, gating.ENTANGLEMENT_SOURCE_UNKNOWN),
        (None, gating.ENTANGLEMENT_SOURCE_DECLARED),
        (0.0, gating.ENTANGLEMENT_SOURCE_DECLARED),
        (-1.0, gating.ENTANGLEMENT_SOURCE_DECLARED),
        (float("nan"), gating.ENTANGLEMENT_SOURCE_DECLARED),
        (float("inf"), gating.ENTANGLEMENT_SOURCE_DECLARED),
        ("not a number", gating.ENTANGLEMENT_SOURCE_DECLARED),
    ],
)
def test_an_entanglement_pair_that_cannot_be_true_raises(hz, source):
    with pytest.raises((TypeError, ValueError)):
        gating.EntanglementFloor(hz, source)


# ---------- gate_impulse_response ------------------------------------------


@pytest.mark.parametrize(
    ("bounce_s", "window_ms", "trusted_hz", "gated_sum", "bound_source"),
    [
        (None, 7.0, 1000.0 / 7.0 * 2.5, 83.0131264444035, gating.SEARCH_BOUND_DEFAULT),
        (0.0025, 2.5, 1000.0, 61.03285013564164, gating.SEARCH_BOUND_DECLARED),
    ],
)
def test_the_gate_reads_the_same_numbers_as_before_the_detector_went(
    bounce_s, window_ms, trusted_hz, gated_sum, bound_source
):
    """Values computed by the gate with the reflection detector, on this
    fixture, which that detector found no reflection in."""
    gated, fragment = gating.gate_impulse_response(
        _decaying_ir(), SR, declared_first_bounce_s=bounce_s
    )
    assert fragment["floor_source"] == gating.FLOOR_SEARCH_BOUND
    assert fragment["window_ms"] == pytest.approx(window_ms, rel=1e-12)
    assert fragment["f_trusted_hz"] == pytest.approx(trusted_hz, rel=1e-12)
    assert fragment["search_bound_ms"] == pytest.approx(window_ms, rel=1e-12)
    assert fragment["search_bound_source"] == bound_source
    assert float(np.sum(gated, dtype=np.float64)) == pytest.approx(gated_sum, rel=1e-9)


def test_an_early_reflection_does_not_shorten_the_window():
    """The window ends at the search bound even with a strong reflection
    inside it: the reading keeps the declared room's span."""
    ir = _delta_ir(int(0.030 * SR), 500)
    ir[500 + 192] = 10 ** (-6.0 / 20)  # -6 dB at 4 ms
    gated, fragment = gating.gate_impulse_response(ir, SR)
    assert fragment["floor_source"] == gating.FLOOR_SEARCH_BOUND
    assert fragment["window_ms"] == pytest.approx(gating.SEARCH_T_MAX_MS)
    assert gated[500 + 192] == pytest.approx(ir[500 + 192], abs=1e-6)


def test_the_window_is_flat_then_a_half_hann_taper_to_zero_at_the_bound():
    n_samples, p_idx = 2000, 500
    ir = np.full(n_samples, 1e-3)
    ir[:p_idx] = 0.0
    ir[p_idx] = 1.0
    gated, fragment = gating.gate_impulse_response(ir, SR)
    span = round(fragment["window_ms"] * 1e-3 * SR)
    end = p_idx + span
    taper_len = max(1, round(gating.TAPER_FRACTION * span))
    flat_end = end - taper_len

    def win_at(i: int) -> float:
        return float(gated[i] / ir[i])

    assert win_at(p_idx) == pytest.approx(1.0, abs=1e-4)
    assert win_at(flat_end - 1) == pytest.approx(1.0, abs=1e-4)
    assert win_at(flat_end + taper_len // 2) == pytest.approx(0.5, abs=0.05)
    assert win_at(end) == pytest.approx(0.0, abs=1e-4)
    assert win_at(end + 5) == 0.0


def test_a_window_that_runs_past_the_ir_ends_at_the_ir():
    ir = _delta_ir(400, 300)
    _gated, fragment = gating.gate_impulse_response(ir, SR)
    assert fragment["window_ms"] == pytest.approx(1000.0 * 99 / SR)


@pytest.mark.parametrize(
    ("ir", "rate", "bounce_s"),
    [
        (np.zeros(2000), SR, None),
        (np.full(2000, np.nan), SR, None),
        (np.array([], dtype=np.float64), SR, None),
        (_delta_ir(2000, 200), 0, None),
        (_delta_ir(2000, 1999), SR, None),
        (_delta_ir(2000, 200), SR, 0.0),
    ],
    ids=["silent", "nan", "empty", "no_rate", "peak_at_end", "zero_bounce"],
)
def test_an_ungateable_ir_is_returned_unchanged_with_no_floor(ir, rate, bounce_s):
    gated, fragment = gating.gate_impulse_response(ir, rate, declared_first_bounce_s=bounce_s)
    assert np.array_equal(gated, ir.astype(np.float32), equal_nan=True)
    assert fragment["floor_source"] is None
    assert fragment["window_ms"] is None
    assert fragment["f_valid_floor_hz"] is None
    assert fragment["f_trusted_hz"] is None


def test_every_gating_block_has_one_shape():
    keys = {
        "direct_peak_ms", "window_ms", "window", "f_valid_floor_hz", "f_trusted_hz",
        "floor_source", "search_bound_ms", "search_bound_source",
    }
    _g, gated = gating.gate_impulse_response(_delta_ir(2000, 200), SR)
    _g, ungated = gating.gate_impulse_response(np.zeros(2000), SR)
    exempt = gating.exempt_gating_block(_delta_ir(1000, 240, amplitude=0.5), SR)
    assert set(gated) == set(ungated) == keys
    assert exempt == {
        "applied": False,
        "exempt_reason": gating.NEAR_FIELD_EXEMPT,
        "direct_peak_ms": pytest.approx(240 / SR * 1000),
        "window_ms": None,
        "window": gating.WINDOW_KIND,
        "f_valid_floor_hz": None,
        "f_trusted_hz": None,
        "floor_source": None,
        "search_bound_ms": None,
        "search_bound_source": None,
    }


def test_exempt_gating_block_takes_a_reason_and_an_empty_ir():
    block = gating.exempt_gating_block(np.array([], dtype=np.float64), SR, reason="other")
    assert block["exempt_reason"] == "other"
    assert block["direct_peak_ms"] == 0.0
    assert block["applied"] is False
