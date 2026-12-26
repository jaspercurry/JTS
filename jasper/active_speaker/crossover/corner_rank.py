# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Metrics of a predicted crossover sum: the corner shortlist of a forecast grid (ADR-0401) and the first round's
corner table (ADR-0469). Pure: no file, no policy, no refusal."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, NamedTuple

import numpy as np

from jasper.active_speaker.crossover.analysis_priors import configured_crossover_transfers
from jasper.audio_measurement.evidence_reasons import REASON_COVERAGE_SHORT, unavailable
from jasper.audio_measurement.program_analysis.model import SummedAlignmentReference
from jasper.audio_measurement.program_analysis.response import predicted_branch_sum, summed_model_residual_delay_us
from jasper.audio_measurement.program_analysis.summed_fit import summed_fit_comparator
from jasper.audio_measurement.response.comparison_bands import OVERLAP_OCTAVE_RATIO, overlap_band_hz
from jasper.audio_measurement.response.magnitude import crossover_null_depth_db, shoulder_span
from jasper.audio_measurement.response.series_stats import curve_difference, deviation_summary, magnitude_db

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
    """The corners a table prices: the floor, then one-sixth-octave steps to the ceiling (wider steps that end at the
    ceiling when the band needs more than :data:`LADDER_ROWS`), whole Hz above the floor; the base's corner is always
    among them, at most :data:`LADDER_ROWS` rows, in place of the step nearest it but never of the floor."""
    count = 1 if ceiling_hz <= floor_hz else min(LADDER_ROWS, int(np.log(ceiling_hz / floor_hz) / np.log(LADDER_STEP)) + 1)
    ratio = LADDER_STEP if count < LADDER_ROWS else (ceiling_hz / floor_hz) ** (1.0 / (LADDER_ROWS - 1))
    steps = [floor_hz, *(float(round(floor_hz * ratio ** k)) for k in range(1, count))]
    if base_hz in steps:
        return steps
    if len(steps) == LADDER_ROWS:
        steps.pop(min(range(1, len(steps)), key=lambda i: abs(np.log(steps[i] / base_hz))))
    return sorted({*steps, base_hz})


class Corner(NamedTuple):
    fc_hz: float
    order: int


class Chain(NamedTuple):
    """One transfer per driver on a pair's grid."""

    woofer: np.ndarray
    tweeter: np.ndarray


def tune_crossover(freqs: np.ndarray, preset: Any) -> Chain:
    """A tune's crossover with its polarity, from the one owner of it (the transfer MEASURE composes into a curve)."""
    response, polarity = configured_crossover_transfers(preset)
    return Chain(*(response[role](freqs) * polarity[role] for role in ("woofer", "tweeter")))


class BankedPair(NamedTuple):
    """Both drivers' ungated banked complex curves of one take on one grid (``M·C_round/P``: the round's crossover
    composed in, its polarity included), with their driven bands."""

    freqs_hz: np.ndarray
    woofer: np.ndarray
    tweeter: np.ndarray
    woofer_band_hz: tuple[float, float]
    tweeter_band_hz: tuple[float, float]


def tweeter_travel_db(freqs: np.ndarray, base: Chain, row: Chain) -> float:
    """The tweeter's cone travel for the same loudness at the row against the base, dB: travel goes as pressure
    over f² above the tweeter's resonance, so ``max |HP(f)|/f²`` of each crossover."""
    base_peak, row_peak = (float(np.max(np.abs(chain.tweeter) / freqs ** 2)) for chain in (base, row))
    return float(20.0 * np.log10(row_peak / base_peak))


def recomposed(curve: np.ndarray, role: str, measured: Chain, played: Chain) -> np.ndarray:
    """``role``'s banked curve (``M·C_measured/P``) with ``played`` in place of ``measured``: the crossover the analysis
    composed in divides out exactly (ADR-0474)."""
    return curve * getattr(played, role) / getattr(measured, role)


def predicted_sum(pair: BankedPair, measured: Chain, played: Chain, trims_db: tuple[float, float], anchor_delay_us: float,
                  sign: int = 1) -> np.ndarray:
    """The predicted complex sum when ``played`` replaces the chain ``measured`` composed into the curves: the
    ``(woofer, tweeter)`` trims, the tweeter times ``sign``, the take's arrival gap."""
    return predicted_branch_sum(recomposed(pair.woofer, "woofer", measured, played),
                                recomposed(pair.tweeter, "tweeter", measured, played),
                                *trims_db, sign, freqs_hz=pair.freqs_hz,
                                residual_delay_us=summed_model_residual_delay_us(anchor_delay_us, 0.0))


def _overlap(pair: BankedPair, fc_hz: float) -> tuple[float, float]:
    return overlap_band_hz(fc_hz, tweeter_sweep_lo_hz=pair.tweeter_band_hz[0], woofer_sweep_hi_hz=pair.woofer_band_hz[1])


def corner_row(pair: BankedPair, measured: Chain, base: Chain, row: Corner, crossover: Chain, timing: Chain,
               tune: tuple[Chain, tuple[float, float]] | None, anchor_delay_us: float | None) -> dict[str, Any]:
    """One row of the corner table: the row's ``crossover``, the ``timing`` (each driver's played delay and
    polarity), and the ``tune``'s driver filters (each driver's response) and ``(woofer, tweeter)`` trims. No tune,
    no arrival gap, or no measured bin in the overlap band leaves the sum metrics ``None``."""
    freqs = pair.freqs_hz
    figures: dict[str, Any] = {"fc_hz": row.fc_hz, "order": row.order, "flatness_db": None, "reverse_null_db": None,
                               "tweeter_travel_db": round(tweeter_travel_db(freqs, base, crossover), 2)}
    if anchor_delay_us is None or tune is None:
        return figures
    filters, trims_db = tune
    played = Chain(*(getattr(crossover, role) * getattr(timing, role) * getattr(filters, role) for role in Chain._fields))

    def db(sign: int) -> np.ndarray:
        assert anchor_delay_us is not None
        return magnitude_db(predicted_sum(pair, measured, played, trims_db, anchor_delay_us, sign))

    band = _overlap(pair, row.fc_hz)
    flat = sum_flatness(freqs, db(1), band)
    if flat is None:
        return figures
    shoulders = shoulder_span(freqs, crossover_fc_hz=row.fc_hz, overlap_hz=band).used_hz
    return {**figures, "flatness_db": round(flat["rms_db"], 2),
            "reverse_null_db": round(crossover_null_depth_db(freqs, db(-1), row.fc_hz, shoulders_hz=shoulders), 2)}


def model_error_db(pair: BankedPair, measured_fc_hz: float, anchor_delay_us: float, played: SummedAlignmentReference) -> float:
    """How far the table's model, through the chain a timing take played (``played``: its crossover, trims, delay
    and polarity over the crossover composed into the curves), is from that take's measured sum over the overlap
    band: the timing fit's score (ADR-0464)."""
    freqs = pair.freqs_hz
    score = summed_fit_comparator(pair.woofer * played.response_by_role["woofer"](freqs),
                                  pair.tweeter * played.response_by_role["tweeter"](freqs), played,
                                  _overlap(pair, measured_fc_hz), anchor_delay_us)
    return float(score(1, 0.0))
