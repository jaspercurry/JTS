# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""``jts-tune fit topology``: the first speaker round prices each crossover corner (ADR-0469)."""

from __future__ import annotations

import numpy as np
import pytest

from jasper.active_speaker.branch_chain import crossover_response_complex
from jasper.active_speaker.crossover_section import CrossoverSection
from jasper.active_speaker.crossover_v2.corner_rank import (
    BankedPair, Corner, Timing, corner_row, moved, row_sum, tweeter_travel_db,
)
from jasper.active_speaker.crossover_v2.pose_curve import LateralPoseCurve, pose_curve_record
from jasper.active_speaker.crossover_v2.position_cycle import parse_curve_complex
from jasper.active_speaker.profile import SUPPORTED_LR_ORDERS
from jasper.audio_measurement.comparison_bands import overlap_band_hz
from jasper.audio_measurement.evidence_grid import evidence_bins
from jasper.audio_measurement.program_analysis.response import predicted_branch_sum, solve_branch_trims

BASE = Corner(2000.0, 4)
BANDS = {"woofer": (40.0, 6000.0), "tweeter": (900.0, 20000.0)}
#: Each driver's own arrival, s: the tweeter sits 0.3 ms nearer the microphone.
ARRIVAL_S = {"woofer": 2.9e-3, "tweeter": 2.6e-3}
NATIVE = np.fft.rfftfreq(65536, 1 / 48000)[1:]


def _driver(freqs: np.ndarray, role: str) -> np.ndarray:
    """A driver's own response M, no crossover: a second-order roll-off at each end of its band."""
    lo, hi = BANDS[role]
    s = 1j * freqs
    return (s / lo) ** 2 / (1 + s / (0.7 * lo) + (s / lo) ** 2) / (1 + s / (0.7 * hi) + (s / hi) ** 2)


def _crossover(freqs: np.ndarray, corner: Corner, highpass: bool) -> np.ndarray:
    return crossover_response_complex(freqs, (CrossoverSection(corner.fc_hz, corner.order, highpass),))


def _banked_pair(base: Corner) -> BankedPair:
    """Both drivers banked at ``base`` as MEASURE banks them, ``S = M·C_base`` with no protection filter, each phase
    referenced to its own arrival, through the record's one serializer and the one reader."""
    grid = NATIVE[evidence_bins(NATIVE)]
    curves = {}
    for role, highpass in (("woofer", False), ("tweeter", True)):
        record = pose_curve_record(LateralPoseCurve(role, grid, _driver(grid, role) * _crossover(grid, base, highpass),
                                                    BANDS[role]))
        parsed = parse_curve_complex(record)
        assert parsed is not None
        curves[role] = parsed[1]
    return BankedPair(grid, curves["woofer"], curves["tweeter"], BANDS["woofer"], BANDS["tweeter"])


#: The round's timing: no applied delay; the banked curves sit on their own arrivals, the arrival gap banked.
TIMING = Timing(0.0, 1, -(ARRIVAL_S["tweeter"] - ARRIVAL_S["woofer"]) * 1e6)


def test_the_base_corner_moves_no_curve():
    pair = _banked_pair(BASE)

    for curve, highpass in ((pair.woofer, False), (pair.tweeter, True)):
        assert moved(pair.freqs_hz, curve, BASE, BASE, highpass=highpass) is curve
    assert tweeter_travel_db(pair.freqs_hz, BASE, BASE) == 0.0
    assert corner_row(pair, BASE, BASE, TIMING)["trim_change_db"] == 0.0


@pytest.mark.parametrize("order", sorted(SUPPORTED_LR_ORDERS))
@pytest.mark.parametrize("fc_hz", [1260.0, 1587.0, 2520.0, 3175.0])
def test_a_row_is_the_sum_measured_at_its_own_corner(fc_hz, order):
    """Synthetic truth: two drivers with different arrivals, banked at the base corner; the row for another corner
    equals the sum built directly from ``M·C_row``, both arrivals kept, within 0.05 dB over the overlap band."""
    pair, row = _banked_pair(BASE), Corner(fc_hz, order)
    freqs = pair.freqs_hz
    woofer = _driver(freqs, "woofer") * _crossover(freqs, row, False)
    tweeter = (_driver(freqs, "tweeter") * _crossover(freqs, row, True)
               * np.exp(-2j * np.pi * freqs * (ARRIVAL_S["tweeter"] - ARRIVAL_S["woofer"])))
    trim_w, trim_t, _, _ = solve_branch_trims(freqs, woofer, tweeter, fc_hz, woofer_span_hz=BANDS["woofer"],
                                              tweeter_span_hz=BANDS["tweeter"])
    truth = predicted_branch_sum(woofer, tweeter, trim_w, trim_t, 1)

    predicted, _, _ = row_sum(pair, BASE, row, TIMING, 1)

    lo, hi = overlap_band_hz(fc_hz, tweeter_sweep_lo_hz=BANDS["tweeter"][0], woofer_sweep_hi_hz=BANDS["woofer"][1])
    band = (freqs >= lo) & (freqs <= hi)
    error = np.abs(20 * np.log10(np.abs(predicted[band])) - 20 * np.log10(np.abs(truth[band])))
    assert error.max() < 0.05
