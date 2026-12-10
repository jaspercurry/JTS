# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Metrics of a predicted crossover sum: the corner shortlist of a forecast grid (ADR-0401) and the first round's
corner table (ADR-0469). Pure: no file, no policy, no refusal."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, NamedTuple

import numpy as np

from jasper.audio_measurement.analysis import crossover_null_depth_db, shoulder_span
from jasper.audio_measurement.comparison_bands import OVERLAP_OCTAVE_RATIO, overlap_band_hz
from jasper.audio_measurement.evidence_reasons import REASON_COVERAGE_SHORT, unavailable
from jasper.audio_measurement.program_analysis.model import SummedAlignmentReference
from jasper.audio_measurement.program_analysis.response import (
    predicted_branch_sum, summed_model_residual_delay_us,
)
from jasper.audio_measurement.program_analysis.summed_fit import summed_fit_comparator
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
    floor, at most :data:`LADDER_ROWS`; the base's corner takes the place of the step nearest it."""
    steps = [hz for hz in (floor_hz, *(float(round(floor_hz * LADDER_STEP ** k)) for k in range(1, LADDER_ROWS)))
             if hz <= ceiling_hz]
    nearest = min(range(len(steps)), key=lambda i: abs(np.log(steps[i] / base_hz)), default=None)
    return sorted({*(hz for i, hz in enumerate(steps) if i != nearest), base_hz})


class Corner(NamedTuple):
    fc_hz: float
    order: int


class BankedPair(NamedTuple):
    """Both drivers' ungated banked complex curves of one take on one grid (``M·C_round/P``: the round's crossover
    composed in), with their driven bands."""

    freqs_hz: np.ndarray
    woofer: np.ndarray
    tweeter: np.ndarray
    woofer_band_hz: tuple[float, float]
    tweeter_band_hz: tuple[float, float]


def _crossover(freqs: np.ndarray, corner: Corner, highpass: bool) -> np.ndarray:
    return crossover_response_complex(freqs, (CrossoverSection(corner.fc_hz, corner.order, highpass),))


def moved(freqs: np.ndarray, curve: np.ndarray, measured: Corner, row: Corner, *, highpass: bool) -> np.ndarray:
    """A banked curve moved from the crossover composed into it to the row's: ``S·C_row/C_round`` (exact filter
    math)."""
    if row == measured:
        return curve
    return curve * _crossover(freqs, row, highpass) / _crossover(freqs, measured, highpass)


def tweeter_travel_db(freqs: np.ndarray, base: Corner, row: Corner) -> float:
    """The tweeter's cone travel for the same loudness at the row against the base, dB: travel goes as pressure
    over f² above the tweeter's resonance, so ``max |HP(f)|/f²`` of each crossover."""
    def peak(corner: Corner) -> float:
        return float(np.max(np.abs(_crossover(freqs, corner, True)) / freqs ** 2))
    return 0.0 if row == base else float(20.0 * np.log10(peak(row) / peak(base)))


class Timing(NamedTuple):
    """The tune's delay pair on the banked curves: the signed applied delay (positive delays the tweeter), the
    tweeter's polarity sign, and the take's arrival gap the curves are referenced to."""

    delay_us: float
    sign: int
    anchor_delay_us: float


def predicted_sum(pair: BankedPair, measured: Corner, row: Corner, trims_db: tuple[float, float], timing: Timing,
                  sign: int) -> np.ndarray:
    """The predicted complex sum at the row: both curves moved there, the ``(woofer, tweeter)`` trims, the delay of
    ``timing`` and the tweeter's polarity ``sign``."""
    freqs = pair.freqs_hz
    return predicted_branch_sum(
        moved(freqs, pair.woofer, measured, row, highpass=False), moved(freqs, pair.tweeter, measured, row, highpass=True),
        *trims_db, sign, freqs_hz=freqs,
        residual_delay_us=summed_model_residual_delay_us(timing.anchor_delay_us, timing.delay_us))


def _overlap(pair: BankedPair, fc_hz: float) -> tuple[float, float]:
    return overlap_band_hz(fc_hz, tweeter_sweep_lo_hz=pair.tweeter_band_hz[0], woofer_sweep_hi_hz=pair.woofer_band_hz[1])


def corner_row(pair: BankedPair, measured: Corner, base: Corner, row: Corner, trims_db: tuple[float, float],
               timing: Timing | None) -> dict[str, Any]:
    """One row of the corner table: the tune with only its crossover moved to the row (the same trims and timing);
    no ``timing`` leaves the sum metrics ``None``."""
    freqs = pair.freqs_hz
    figures: dict[str, Any] = {"fc_hz": row.fc_hz, "order": row.order, "flatness_db": None, "reverse_null_db": None,
                               "tweeter_travel_db": round(tweeter_travel_db(freqs, base, row), 2)}
    if timing is None:
        return figures

    def db(sign: int) -> np.ndarray:
        return 20.0 * np.log10(np.maximum(np.abs(predicted_sum(pair, measured, row, trims_db, timing, sign)), 1e-12))

    band = _overlap(pair, row.fc_hz)
    flat = sum_flatness(freqs, db(timing.sign), band)
    shoulders = shoulder_span(freqs, crossover_fc_hz=row.fc_hz, overlap_hz=band).used_hz
    return {**figures, "flatness_db": None if flat is None else round(flat["rms_db"], 2),
            "reverse_null_db": round(crossover_null_depth_db(freqs, db(-timing.sign), row.fc_hz, shoulders_hz=shoulders), 2)}


def model_error_db(pair: BankedPair, measured: Corner, anchor_delay_us: float, played: SummedAlignmentReference) -> float:
    """How far the table's model, through the chain a timing take played (``played``: its crossover, trims, delay
    and polarity), is from that take's measured sum over the overlap band: the timing fit's score (ADR-0464)."""
    freqs = pair.freqs_hz
    score = summed_fit_comparator(freqs, pair.woofer * played.response_by_role["woofer"](freqs),
                                  pair.tweeter * played.response_by_role["tweeter"](freqs), played,
                                  _overlap(pair, measured.fc_hz), anchor_delay_us)
    return float(score(1, 0.0))
