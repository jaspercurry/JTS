# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Metrics of a predicted crossover sum: the corner shortlist of a forecast grid (ADR-0401) and the first round's
corner table (ADR-0469). Pure: no file, no policy, no refusal."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, NamedTuple

import numpy as np

from jasper.audio_measurement.analysis import crossover_null_depth_db, shoulder_span, smooth_fractional_octave
from jasper.audio_measurement.comparison_bands import OVERLAP_OCTAVE_RATIO, overlap_band_hz
from jasper.audio_measurement.evidence_reasons import REASON_COVERAGE_SHORT, unavailable
from jasper.audio_measurement.program_analysis.model import VERIFY_TRACKING_SMOOTHING_FRACTION
from jasper.audio_measurement.program_analysis.response import (
    predicted_branch_sum, solve_branch_trims, summed_model_residual_delay_us,
)
from jasper.audio_measurement.series_stats import curve_difference, deviation_summary

from ..branch_chain import crossover_response_complex
from ..crossover_section import CrossoverSection

#: The corner ladder: one-sixth-octave steps from the floor, at most this many rows (ADR-0469).
LADDER_STEP = 2.0 ** (1.0 / 6.0)
LADDER_ROWS = 9


def sum_flatness(freqs: np.ndarray, predicted_db: np.ndarray, band_hz: tuple[float, float]) -> dict[str, Any] | None:
    """THE flatness of a predicted sum: its deviation from a flat line over ``band_hz`` after ADR-0358's level
    rule; ``None`` when no bin is in the band."""
    difference = curve_difference(freqs, predicted_db, freqs, np.zeros(freqs.size), band_hz=band_hz)
    return None if difference is None else deviation_summary(difference.freqs_hz, difference.delta_db)


def rank_corners(
    forecasts: Sequence[tuple[float, Mapping[str, Any]]],
) -> tuple[list[float] | None, list[dict[str, Any]]]:
    """``forecasts`` are ``(fc_hz, prediction)`` pairs of one take's grid. Returns the band
    every row is read over and each row's ``flatness`` and ``rank`` (1 = lowest ``rms_db``)."""
    lo = max(min(fc for fc, _ in forecasts) / OVERLAP_OCTAVE_RATIO,
             *(prediction["sum_band_hz"][0] for _, prediction in forecasts))
    hi = min(max(fc for fc, _ in forecasts) * OVERLAP_OCTAVE_RATIO,
             *(prediction["sum_band_hz"][1] for _, prediction in forecasts))
    band = [lo, hi] if lo < hi else None
    figures: list[dict[str, Any]] = []
    for _, prediction in forecasts:
        freqs = np.asarray(prediction["freqs_hz"], dtype=float)
        summary = None if band is None else sum_flatness(freqs, np.asarray(prediction["predicted_db"], dtype=float), (lo, hi))
        figures.append({"flatness": unavailable(REASON_COVERAGE_SHORT, {"band_hz": [lo, hi]}) if summary is None
                        else {"status": "available", **summary}})
    ranked = sorted((row for row in figures if row["flatness"]["status"] == "available"),
                    key=lambda row: row["flatness"]["rms_db"])
    for rank, row in enumerate(ranked, 1):
        row["rank"] = rank
    return band, figures


def corner_ladder(floor_hz: float, ceiling_hz: float, base_hz: float) -> list[float]:
    """The corners a table prices: one-sixth-octave steps from ``floor_hz`` to ``ceiling_hz``, whole Hz above the
    floor, at most :data:`LADDER_ROWS`, the base's corner always one of them."""
    steps = [floor_hz, *(float(round(floor_hz * LADDER_STEP ** k)) for k in range(1, LADDER_ROWS))]
    steps = [hz for hz in steps if hz <= ceiling_hz]
    if base_hz not in steps:
        steps = [*steps[:LADDER_ROWS - 1], base_hz]
    return sorted(steps)


class Corner(NamedTuple):
    fc_hz: float
    order: int


class BankedPair(NamedTuple):
    """Both drivers' banked complex curves (``M·C_base/P``) on one grid, with their driven bands."""

    freqs_hz: np.ndarray
    woofer: np.ndarray
    tweeter: np.ndarray
    woofer_band_hz: tuple[float, float]
    tweeter_band_hz: tuple[float, float]


def _crossover(freqs: np.ndarray, corner: Corner, highpass: bool) -> np.ndarray:
    return crossover_response_complex(freqs, (CrossoverSection(corner.fc_hz, corner.order, highpass),))


def moved(freqs: np.ndarray, curve: np.ndarray, base: Corner, row: Corner, *, highpass: bool) -> np.ndarray:
    """A banked curve moved from the base's crossover to the row's: ``S·C_row/C_base`` (exact filter math)."""
    if row == base:
        return curve
    return curve * _crossover(freqs, row, highpass) / _crossover(freqs, base, highpass)


def tweeter_travel_db(freqs: np.ndarray, base: Corner, row: Corner) -> float:
    """The tweeter's cone travel for the same loudness at the row against the base, dB: travel goes as pressure
    over f² above the tweeter's resonance, so ``max |HP(f)|/f²`` of each crossover."""
    def peak(corner: Corner) -> float:
        return float(np.max(np.abs(_crossover(freqs, corner, True)) / freqs ** 2))
    return 0.0 if row == base else float(20.0 * np.log10(peak(row) / peak(base)))


class Timing(NamedTuple):
    """The round's carried timing: the signed applied delay, the tweeter's polarity sign, and the take's arrival
    gap the banked curves are referenced to."""

    delay_us: float
    sign: int
    anchor_delay_us: float


def _balance_db(pair: BankedPair, woofer: np.ndarray, tweeter: np.ndarray, fc_hz: float) -> tuple[float, float]:
    trim_w, trim_t, _, _ = solve_branch_trims(pair.freqs_hz, woofer, tweeter, fc_hz, woofer_span_hz=pair.woofer_band_hz,
                                              tweeter_span_hz=pair.tweeter_band_hz)
    return trim_w, trim_t


def row_sum(pair: BankedPair, base: Corner, row: Corner, timing: Timing, sign: int) -> tuple[np.ndarray, float, float]:
    """The predicted complex sum at the row with the tweeter's polarity ``sign``: both curves moved to the row's
    crossover, the trims solved there, the round's delay; and the solved ``(trim_w, trim_t)``."""
    woofer = moved(pair.freqs_hz, pair.woofer, base, row, highpass=False)
    tweeter = moved(pair.freqs_hz, pair.tweeter, base, row, highpass=True)
    trim_w, trim_t = _balance_db(pair, woofer, tweeter, row.fc_hz)
    summed = predicted_branch_sum(woofer, tweeter, trim_w, trim_t, sign, freqs_hz=pair.freqs_hz,
                                  residual_delay_us=summed_model_residual_delay_us(timing.anchor_delay_us, timing.delay_us))
    return summed, trim_w, trim_t


def corner_row(pair: BankedPair, base: Corner, row: Corner, timing: Timing | None) -> dict[str, Any]:
    """One row of the corner table; no ``timing`` leaves every sum metric ``None``."""
    freqs = pair.freqs_hz
    figures: dict[str, Any] = {"fc_hz": row.fc_hz, "order": row.order, "flatness_db": None, "reverse_null_db": None,
                               "tweeter_travel_db": round(tweeter_travel_db(freqs, base, row), 2), "trim_change_db": None}
    if timing is None:
        return figures

    def db(summed: np.ndarray) -> np.ndarray:
        return 20.0 * np.log10(np.maximum(np.abs(summed), 1e-12))

    summed, trim_w, trim_t = row_sum(pair, base, row, timing, timing.sign)
    reverse, _, _ = row_sum(pair, base, row, timing, -timing.sign)
    base_w, base_t = _balance_db(pair, pair.woofer, pair.tweeter, base.fc_hz)
    band = overlap_band_hz(row.fc_hz, tweeter_sweep_lo_hz=pair.tweeter_band_hz[0], woofer_sweep_hi_hz=pair.woofer_band_hz[1])
    flat = sum_flatness(freqs, smooth_fractional_octave(freqs, db(summed), VERIFY_TRACKING_SMOOTHING_FRACTION), band)
    shoulders = shoulder_span(freqs, crossover_fc_hz=row.fc_hz, overlap_hz=band).used_hz
    return {**figures, "flatness_db": None if flat is None else round(flat["rms_db"], 2),
            "reverse_null_db": round(crossover_null_depth_db(freqs, db(reverse), row.fc_hz, shoulders_hz=shoulders), 2),
            "trim_change_db": round((trim_t - trim_w) - (base_t - base_w), 2)}
