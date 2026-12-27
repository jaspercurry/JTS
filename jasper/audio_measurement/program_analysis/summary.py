# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The operator-facing diagnostic summary of a finished analysis."""

from __future__ import annotations

import math
from typing import Any, Mapping

from jasper.audio_measurement.program_analysis.check import channel_map_isolation_db
from jasper.audio_measurement.program_analysis.model import (
    DRIVER_SNR_ALIGNMENT_KEY, TIMING_NEEDS_MEASUREMENT, CrossoverCandidate, DriverResponse, ProgramAnalysis,
)
from jasper.audio_measurement.program_analysis.response import polarity_label


def gate_window_ms(response: "DriverResponse | None") -> float | None:
    if response is None:
        return None
    window = response.gating.get("window_ms") if response.gating else None
    return float(window) if isinstance(window, (int, float)) else None


def driver_snr_verdict(response: "DriverResponse | None") -> str | None:
    """This branch's worst relevant MAGNITUDE-class capture-SNR verdict
    (``ok``/``reduced``/``insufficient``/``unknown``), or ``None`` when none was
    computed. The alignment refusal reads :func:`driver_alignment_snr_verdict`.
    """
    return _snr_verdict_of(response.snr if response is not None else None)


def driver_alignment_snr_verdict(response: "DriverResponse | None") -> str | None:
    """This branch's worst relevant ALIGNMENT-class capture-SNR verdict: 35 dB
    (``DRIVER.alignment_snr_ok_db``), ok-or-insufficient with no reduced rung.
    ``None`` when none was computed."""
    snr = response.snr if response is not None else None
    if not snr:
        return None
    return _snr_verdict_of(snr.get(DRIVER_SNR_ALIGNMENT_KEY))


def _snr_verdict_of(block: Mapping[str, Any] | None) -> str | None:
    if not block:
        return None
    worst = block.get("worst_relevant") or {}
    verdict = worst.get("verdict")
    return verdict if isinstance(verdict, str) else None


def _gate_floor_source_of(response: "DriverResponse | None") -> str | None:
    """``FLOOR_SEARCH_BOUND`` for a gated capture; ``None`` for an ungateable one."""
    if response is None:
        return None
    source = response.gating.get("floor_source") if response.gating else None
    return str(source) if isinstance(source, str) else None


def _rounded(value: float | None, places: int = 3) -> float | None:
    return None if value is None else round(float(value), places)


def timing_fit_json(candidate: CrossoverCandidate | None) -> dict[str, Any]:
    """The candidate's timing fit as stored with a take (ADR-0464): its numbers, each repeat's
    delay and polarity, and the fit minus a saved delay; ``timing_needs`` when no fit ran."""
    out: dict[str, Any] = {"timing_needs": candidate.timing_needs if candidate else None, **dict.fromkeys((
        "residual_rms_db", "margin_db", "repeat_spread_db", "repeat_spread_us", "repeat_count", "fit_delay_us",
        "fit_polarity", "fit_band_hz", "repeat_fits", "fit_minus_saved_us"))}
    if candidate is None or (fit := candidate.timing_fit) is None:
        return out
    saved = candidate.timing_saved
    return {
        **out,
        "residual_rms_db": float(fit.residual_rms_db),
        "margin_db": float(fit.margin_db),
        "repeat_spread_db": None if fit.repeat_spread_db is None else float(fit.repeat_spread_db),
        "repeat_spread_us": None if fit.repeat_spread_us is None else float(fit.repeat_spread_us),
        "repeat_count": fit.repeat_count,
        "fit_delay_us": _rounded(fit.delay_us),
        "fit_polarity": polarity_label(fit.polarity_sign),
        "fit_band_hz": [_rounded(edge, 1) for edge in fit.band_hz],
        "repeat_fits": [{"delay_us": _rounded(one.delay_us), "prefers_polarity": polarity_label(one.prefers_polarity)}
                        for one in fit.repeats],
        "fit_minus_saved_us": None if saved is None else _rounded(float(fit.delay_us) - float(saved.delay_us)),
    }


def _response_summary(prefix: str, response: DriverResponse) -> dict[str, Any]:
    return {
        f"{prefix}_gate_window_ms": gate_window_ms(response),
        f"{prefix}_gate_floor_source": _gate_floor_source_of(response),
        f"{prefix}_validity_floor_hz": response.validity_floor_hz,
    }


def _snr_summary(prefix: str, block: Mapping[str, Any]) -> dict[str, Any]:
    worst = block.get("worst_relevant") or {}
    return {
        f"{prefix}_snr_db": worst.get("estimated_snr_db"),
        f"{prefix}_snr_verdict": _snr_verdict_of(block),
        f"{prefix}_snr_band": worst.get("band_id"),
    }


def analysis_diagnostic_summary(analysis: ProgramAnalysis) -> dict[str, Any]:
    """Flat, JSON-safe numeric diagnostics from one :class:`ProgramAnalysis`."""
    out: dict[str, Any] = {"phase": analysis.phase}
    if (drift := analysis.drift) is not None:
        lost = drift.discontinuity_samples  # DISCONTINUITY_UNRESOLVED is a str
        out.update(
            epsilon_ppm=_rounded(drift.epsilon_ppm),
            max_residual_samples=_rounded(drift.max_residual_samples),
            repeat_level_delta_db=_rounded(drift.repeat_level_delta_db),
            glitch_detected=bool(drift.glitch_detected),
            glitch_inputs=",".join(drift.glitch_inputs),
            discontinuity_samples=lost if isinstance(lost, str) else _rounded(lost),
            discontinuity_after_segment=drift.discontinuity_after_segment,
            **{f"{role}_repeat_epsilon_ppm": _rounded(eps) for role, eps in drift.per_role_epsilon_ppm.items()},
        )
    candidate = analysis.candidate
    if (alignment := analysis.alignment) is not None:
        out.update(
            alignment_confidence=_rounded(alignment.confidence, 4),
            alignment_confidence_source=alignment.confidence_source,
            alignment_status=alignment.status,
            delay_us=_rounded(alignment.delay_us),
            alignment_pair_count=alignment.alignment_pair_count,
            alignment_pair_spread_us=alignment.alignment_pair_spread_us,
            alignment_drift_residual_us=alignment.alignment_drift_residual_us,
            gcc_delay_us=_rounded(alignment.delay_us if alignment.seed_delay_us is None else alignment.seed_delay_us),
        )
        if candidate is not None and (seed_us := candidate.alignment_seed_delay_us) is not None:
            out["alignment_seed_delay_us"] = _rounded(seed_us)
            out["alignment_refinement_delta_us"] = _rounded(float(alignment.delay_us) - float(seed_us))
        # ``None`` when nothing cross-checked it, which is not "correlation agreed".
        out.update(polarity=alignment.polarity, polarity_agrees_with_sum=alignment.polarity_agrees_with_sum)
    if candidate is not None:
        seed_sign = candidate.seed_polarity_sign
        out.update(
            predicted_ripple_db=_rounded(candidate.predicted_ripple_db, 4),
            alignment_objective=candidate.alignment_objective,
            **timing_fit_json(candidate),
            timing_verdict=candidate.timing_verdict,
            timing_verification=candidate.timing_verification,
        )
        if candidate.timing_verdict == TIMING_NEEDS_MEASUREMENT:
            out["delay_us"] = None
        out["seed_polarity"] = None if seed_sign is None else polarity_label(int(seed_sign))
        out["left_anchor_lobe"] = bool(candidate.left_anchor_lobe)
        if candidate.anchor_delay_us is not None:
            out["anchor_delay_us"] = _rounded(candidate.anchor_delay_us)
            out["snap_delta_us"] = _rounded(candidate.snap_delta_us)
            out["snap_found"] = bool(candidate.snap_found)
    for response in analysis.driver_responses:
        out.update(_response_summary(response.role, response))
        if response.snr is not None:
            out.update(_snr_summary(response.role, response.snr))
            # A separate law (35 dB, no reduced rung) from magnitude's 25 dB.
            out.update(_snr_summary(f"{response.role}_alignment", response.snr.get(DRIVER_SNR_ALIGNMENT_KEY) or {}))
    for pilot in analysis.pilots:
        target_rise_db, cross_rise_db = pilot.channel_map_target_rise_db, pilot.channel_map_cross_rise_db
        out.update({
            f"{pilot.role}_pilot_snr_db": _rounded(pilot.snr_db, 2) if math.isfinite(pilot.snr_db) else None,
            f"{pilot.role}_captured_delta_db": _rounded(pilot.captured_delta_db),
            f"{pilot.role}_programmed_delta_db": _rounded(pilot.programmed_delta_db),
            f"{pilot.role}_channel_map_target_rise_db": target_rise_db,
            f"{pilot.role}_channel_map_cross_rise_db": cross_rise_db,
            f"{pilot.role}_channel_map_isolation_db": channel_map_isolation_db(target_rise_db, cross_rise_db),
        })
    if (gain_plan := analysis.gain_plan) is not None:
        out["gain_plan_snr_floor_ok"] = gain_plan.snr_floor_ok
        out["gain_plan_predicted_peak_dbfs"] = _rounded(gain_plan.predicted_peak_dbfs)
        for role, solve in gain_plan.role_solves.items():
            out[f"{role}_measure_gain_db"] = _rounded(solve.gain_db)
            out[f"{role}_measure_gain_reduction_db"] = _rounded(solve.reduction_db)
            out[f"{role}_measure_gain_bound_by"] = solve.bound_by
    for flag in ("pilot_snr_ok", "pilot_ambient", "linearity_ok", "channel_map_ok"):
        if (value := getattr(analysis, flag)) is not None:
            out[flag] = value
    if (integrity := analysis.capture_integrity) is not None:
        out.update(
            integrity_failed=",".join(integrity.failed),
            integrity_not_evaluated=",".join(integrity.not_evaluated),
            integrity_locate_confidence_min=integrity.locate_confidence_min,
            integrity_schedule_residual_ms_worst=integrity.schedule_residual_ms_worst,
            integrity_clipped_segments=",".join(integrity.clipped_segments),
        )
    if (ledger := analysis.frame_ledger) is not None:
        out.update(
            frames_received=ledger.received_frames,
            frames_capture_gaps=ledger.capture_gaps,
            frames_capture_gap_frames=ledger.capture_gap_frames,
            frames_lost_at=",".join(ledger.lost_at),
        )
    if analysis.summed_response is not None:
        out.update(_response_summary("verify", analysis.summed_response))
    return out
