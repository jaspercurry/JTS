# SPDX-FileCopyrightText: 2026 Jasper Curry
# SPDX-License-Identifier: Apache-2.0

"""Timing evidence shared by the round packet, ``facts``, ``fit alignment`` and the alignment door (ADR-0464)."""

from typing import Any, Mapping, Sequence

from jasper.active_speaker.plan.programs import PURPOSE_SPEAKER, UnknownPresetError, first_plan, preset
from jasper.active_speaker.plan.speaker_inputs import driver_spacing_source
from jasper.active_speaker.takes.curve_records import primary_sweep_bands
from jasper.active_speaker.takes.round_inputs import SetTakes, capture_identity, latest_measure_takes, take_order
from jasper.active_speaker.tune.applied import profile_driver_corrections
from jasper.active_speaker.tune.applied_identity import applied_identity
from jasper.active_speaker.tuning_calls import tune_call
from jasper.audio_measurement.geometry.design_axis import on_design_axis
from jasper.audio_measurement.program_analysis.model import TIMING_NO_SUMMED_CAPTURE, fit_held_back
from jasper.audio_measurement.stimulus.program import ExcitationProgram


def alignment_evidence(
    take: Mapping[str, Any], sources: Mapping[str, Any],
) -> dict[str, Any]:
    """One joined take's saved timing evidence (ADR-0395)."""
    analysis = take.get("analysis") or {}
    evidence = (take.get("verdict") or {}).get("evidence") or {}
    roles = pair_roles(take)
    profile = sources.get("applied_profile")
    corrections = profile_driver_corrections(profile)
    return {
        "roles": roles, "objective": analysis.get("alignment_objective"),
        "confidence": analysis.get("alignment_confidence"), "status": analysis.get("alignment_status"),
        **{key: analysis.get(key) for key in (
            "residual_rms_db", "margin_db", "repeat_spread_db", "repeat_spread_us", "repeat_count",
            "fit_delay_us", "fit_polarity", "fit_band_hz", "repeat_fits", "fit_minus_saved_us", "timing_needs",
            "timing_verdict", "timing_saved", "timing_verification", "parallax_us",
            "refinement_delta_us", "epsilon_ppm", "anchor_delay_us", "snap_delta_us",
            "polarity_agrees_with_sum", "left_anchor_lobe",
        )},
        "gcc_seed_delay_us": analysis.get("gcc_delay_us"),
        "committed": {"delay_us": analysis.get("delay_us"), "polarity": analysis.get("polarity")},
        "seed": {"delay_us": analysis.get("alignment_seed_delay_us"), "polarity": analysis.get("seed_polarity")},
        "driver_spacing_source": driver_spacing_source(sources.get("draft") or {}),
        "snr": {role: {key: evidence.get(f"snr.{role}.alignment.{key}") for key in ("verdict", "shortfall_db")}
                for role in roles},
        "levels": (take.get("level") or {}).get("alignment"),
        "applied": {**(applied_identity(profile) or {}),
                    "corrections": {role: {key: corrections.get(role, {}).get(key) for key in ("delay_ms", "inverted")}
                                    for role in roles}},
    }


def pair_roles(take: Mapping[str, Any]) -> list[str]:
    """The driver roles the take's program swept, when its analysis held the pair's candidate."""
    if (take.get("analysis") or {}).get("predicted_ripple_db") is None or "program" not in take:
        return []
    return sorted(primary_sweep_bands(ExcitationProgram.from_dict(take["program"])))


def round_alignment(
    manifest: Mapping[str, Any], sources: Mapping[str, Any],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """The newest kept MEASURE take's timing evidence per pose and graph, from
    a manifest whose kept takes are read with their records."""
    pairs = latest_measure_takes(
        ((group, take) for group in manifest.get("sets", ()) for take in SetTakes.from_row(group).takes),
        key=lambda group, take: (*capture_identity(group["capture_basis"], set_id=group["set_id"]),
                                tuple(take["pose"].get(key) for key in ("kind", "azimuth_deg", "elevation_deg", "distance_m")),
                                tuple(pair_roles(take)))
        if pair_roles(take) else None,
    )
    rows = [{"candidate_id": group["capture_basis"].get("candidate_id"),
             "graph_fingerprint": (take.get("analysis") or {}).get("timing_graph_fingerprint") or group["capture_basis"].get("graph_fingerprint"),
             "side": group["capture_basis"].get("side"), "take_id": take["take_id"], "round_id": manifest.get("round_id", manifest.get("run_id")),
             "pose": take["pose"], "record_id": take["record_id"], "base": group.get("base", False),
             "captured_at": take.get("captured_at"), "attempt": take.get("attempt", 0),
             **alignment_evidence(take, sources), **_needed_measurement(take, manifest)}
            for group, take in pairs.values()]
    verified = commissioning_alignment([row for row in rows if row["timing_verification"] is not None])
    saved = (sources.get("applied_profile") or {}).get("timing")
    return rows, {
        "saved": saved,
        "verification": verified["timing_verification"] if verified and verified["timing_saved"] == saved else None,
    }


def timing_numbers(row: Mapping[str, Any] | None, saved: Mapping[str, Any] | None) -> dict[str, Any]:
    """One crossover's timing numbers: the fit with its repeat spread, the saved timing, fit minus saved, and the
    verdict with its reason (why no fit ran, or why the commit rule holds the fit back). See ADR-0464."""
    row = row or {}
    fit = None if row.get("fit_delay_us") is None else {
        "delay_us": row["fit_delay_us"], "spread_us": row.get("repeat_spread_us"), "polarity": row.get("fit_polarity"),
        "margin_db": row.get("margin_db"), "spread_db": row.get("repeat_spread_db"),
        "residual_rms_db": row.get("residual_rms_db"), "band_hz": row.get("fit_band_hz"), "repeats": row.get("repeat_count")}
    held = None if fit is None else fit_held_back(fit["margin_db"], fit["spread_db"], bool(row.get("left_anchor_lobe")))
    saved_pair = {key: saved.get(key) for key in ("delay_us", "polarity", "provenance")} if saved else None
    return {"roles": row.get("roles"), "fit": fit, "saved": saved_pair,
            "difference_us": (round(float(fit["delay_us"]) - float(saved_pair["delay_us"]), 1)
                              if fit and saved_pair and saved_pair["delay_us"] is not None else None),
            "verdict": row.get("timing_verdict"), "reason": (row.get("timing_needs") or {}).get("reason") or held}


def timing_measurement(manifest: Mapping[str, Any]) -> tuple[str, ...]:
    """The ``--program`` and ``--layout`` of the run that takes the summed capture the timing fit reads (ADR-0464)."""
    program, layout = _timing_plan(manifest)
    return ("--program", program, "--layout", layout)


def _needed_measurement(take: Mapping[str, Any], manifest: Mapping[str, Any]) -> dict[str, Any]:
    """The measurement a take with no summed capture needs for a timing fit (ADR-0464)."""
    if ((take.get("analysis") or {}).get("timing_needs") or {}).get("reason") != TIMING_NO_SUMMED_CAPTURE:
        return {}
    return {"measure": {"call": tune_call("measure", *timing_measurement(manifest), installed=True),
                        "why": "takes the summed capture at the mark that the timing fit reads"}}


def _timing_plan(manifest: Mapping[str, Any]) -> tuple[str, str]:
    """The round's own preset and layout when that preset takes the timing take, else the speaker program's first plan."""
    try:
        own = preset(str(manifest.get("preset")))
    except UnknownPresetError:
        own = first_plan(PURPOSE_SPEAKER)
    if own.timing_take:
        return own.preset, str(manifest.get("layout") or own.layout)
    plan = first_plan(PURPOSE_SPEAKER)
    return plan.preset, plan.layout


def commissioning_alignment(rows: Sequence[Mapping[str, Any]], candidate_id: str | None = None) -> Mapping[str, Any] | None:
    return max((row for row in rows if (candidate_id is None or row["base"] or row["candidate_id"] in (None, candidate_id))
                and on_design_axis(row["pose"].get("azimuth_deg"), row["pose"].get("elevation_deg"))),
               key=take_order, default=None)
