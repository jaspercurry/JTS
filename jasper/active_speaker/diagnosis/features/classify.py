# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""What KIND of feature is that: measured, from a round's own banked captures.

The INSTRUMENT behind the verdict names and row schema of
:mod:`jasper.active_speaker.diagnosis.feature_verdicts`. It runs over the
impulses a round's kept takes banked (ADR-0392).

**Three tests.** EXCESS GROUP DELAY: minimum-phase (a driver defect, so a filter
is the right kind of tool) or non-minimum-phase (a cancellation, where a filter
lowers the direct sound and its delayed copy together), read as a fraction of
what a genuine same-frequency cancellation produces through this exact pipeline,
which the C4 control measures. GATE INVARIANCE: the window ladder, run by
:mod:`jasper.active_speaker.diagnosis.gate_sweep`. TIMING SCATTER: the
sub-sample arrival residual between captures at the same pose; needs a repeated
pose and never reads its own absence as evidence of tight timing.

**The controls certify the PHASE test, and only it.** Four known answers are
pushed through the identical pipeline on the round's own measured IR. A run
whose controls fail still writes its artifact and a real ``gate_verdict``; it
loses the phase class, which every row reports as ``ambiguous`` beside
``controls_ok: false`` and the raw reading in ``egd_verdict_raw``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

import numpy as np

from jasper.active_speaker.diagnosis.feature_optics import detrend, feature_q, read_feature
from jasper.active_speaker.diagnosis.features.captures import RoundPoseCurve
from jasper.active_speaker.diagnosis.features.compose import (
    FEATURE_MIN_DEPARTURE_DB, FEATURE_MIN_SEPARATION_OCT, FEATURE_STABILITY_Z, FRAC_NMP_MIN_PHASE,
    FRAC_NMP_NON_MIN_PHASE, MAX_FEATURES, Z_LOCAL_FLAT, _compose, _detect_features, classifiable_band_hz,
)
from jasper.active_speaker.diagnosis.features.controls import CONTROLS_FAILED_DISCLOSURE, _run_controls
from jasper.active_speaker.diagnosis.features.ladders import (
    DECAY_TARGET_DROP_DB, FDW_CYCLES, FDW_TAPER, _decay_bands_hz, _decay_read, _DecayHost, _fdw_rungs, _gate_call,
    _pose_bank_block, _pose_persistence_block, _pose_reading, _sweep_ladder, _timing_scatter,
)
from jasper.active_speaker.diagnosis.gate_sweep import (
    CENTRE_SHIFT_OCT, DEFAULT_RUNGS_MS, GATE_DELTA_SLACK_DB, SIGMA_GROWTH_MIN_SIGMA_DB, SIGMA_GROWTH_ROOM_RATIO,
)
from jasper.active_speaker.takes.captures import PoseCapture
from jasper.audio_measurement.evidence_reasons import NO_ADMISSIBLE_CAPTURES, NO_FEATURES_DETECTED, EvidenceUnavailable
from jasper.audio_measurement.response.excess_phase import (
    COMPLEX_SMOOTH_OCT, MAGNITUDE_SMOOTH_FRACTION, classification_grid, egd_excursion, excess_group_delay, gate,
    smoothed_curve,
)
from jasper.audio_measurement.response.gating import PHASE_GATE_LEAD_MS, SEARCH_T_MAX_MS, f_trusted_floor_hz

GENERATED_BY = "jasper.active_speaker.diagnosis.features"


#: The primary analysis window, ms: the longest the product calls
#: reflection-free without a declared room.
DEFAULT_GATE_MS = SEARCH_T_MAX_MS

#: What :func:`excess_group_delay` windows with. A SHORT gate biases the Hilbert
#: min-phase reconstruction, but :data:`DEFAULT_GATE_MS` is already the longest
#: reflection-free window without a declared room, and the window the C1/C3
#: controls are calibrated on.
EGD_WINDOW_KIND = "fixed_reflection_free_gate"

TRUSTED_CEILING_HZ = 16000.0


def _phase_reading(led: Sequence[Mapping[str, Any]], unled: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """One feature's excess group delay over the captures, each read through the
    phase gate's lead and again without it."""
    values = np.array([read["excursion_us"] for read in led])
    pooled = float(values.mean())
    return {
        "pooled_excursion_us": pooled,
        "sd_us": float(values.std(ddof=1)) if values.size > 1 else 0.0,
        "p2p_us": float(np.mean([read["p2p_us"] for read in led])),
        "nbhd_sd_us": float(np.mean([read["nbhd_sd_us"] for read in led])),
        "lead_sensitivity_us": pooled - float(np.mean([read["excursion_us"] for read in unled])),
        "clean": all(bool(read["clean"]) for read in led),
    }


def classify_round(
    captures: Sequence[PoseCapture],
    *,
    at: Sequence[float] | None = None,
    gate_ms: float = DEFAULT_GATE_MS,
    gates_ms: Sequence[float] | None = None,
    pose_curves: Sequence[RoundPoseCurve] = (),
) -> dict[str, Any]:
    """Classify one round's features and return the artifact to bank.

    ``captures`` are the round's kept takes (:func:`load_kept_captures`). ``at``
    pins the frequencies to classify, the last one for each whole Hz; omitted,
    they are detected from the round's pooled response. ``gate_ms`` is the
    PRIMARY window (phase test, feature detector and trusted band); ``gates_ms``
    is the window LADDER. Without ``pose_curves`` the artifact carries a
    ``pose_bank``/``pose_persistence`` NOT-RUN pair rather than a refusal.

    Raises :class:`EvidenceUnavailable` with :data:`NO_FEATURES_DETECTED` when
    nothing stood above the round's own scatter.
    """
    if not captures:
        raise EvidenceUnavailable(NO_ADMISSIBLE_CAPTURES, {"n_captures": 0})
    ladder = tuple(sorted(float(g) for g in (gates_ms or DEFAULT_RUNGS_MS)))
    primary = float(gate_ms)
    trusted_band_hz = (f_trusted_floor_hz(primary * 1e-3), TRUSTED_CEILING_HZ)
    grid = classification_grid()

    sample_rate = captures[0].sample_rate
    for capture in captures:
        if capture.sample_rate != sample_rate:
            raise ValueError(
                f"{capture.capture_id}: {capture.sample_rate} Hz among {sample_rate} Hz captures"
            )

    def gated(capture: PoseCapture, lead_ms: float = 0.0) -> np.ndarray:
        return gate(capture.ir, sample_rate, gate_ms=primary, lead_ms=lead_ms, peak=capture.peak_idx)

    curves = np.array([smoothed_curve(gated(capture), sample_rate, grid) for capture in captures])
    detrended = np.array([detrend(curve, grid) for curve in curves])
    band_hz = classifiable_band_hz(trusted_band_hz)
    if at is None:
        features = _detect_features(detrended, curves.mean(axis=0), grid, band_hz)
    else:
        # The controls file each reading under its whole Hz.
        features = sorted({
            f"{fc:.0f}": float(fc) for fc in at if band_hz[0] <= float(fc) <= band_hz[1]
        }.values())
    if not features:
        raise EvidenceUnavailable(
            NO_FEATURES_DETECTED,
            {
                "n_captures": len(captures),
                "classifiable_band_hz": list(band_hz),
                "trusted_band_hz": list(trusted_band_hz),
                "stability_z": FEATURE_STABILITY_Z,
                "min_departure_db": FEATURE_MIN_DEPARTURE_DB,
                "requested": list(at) if at is not None else None,
            },
        )

    # One capture hosts every control and the decay read, so each inherits this
    # round's noise floor.
    host = captures[0]
    controls = _run_controls(
        host.ir,
        sample_rate,
        features,
        gate_ms=primary,
        trusted_band_hz=trusted_band_hz,
    )
    controls_ok = bool(controls["verdict"]["passes"])

    def excursions(lead_ms: float) -> list[list[dict[str, Any]]]:
        """Each capture's reading of every feature, off one transform."""
        read = []
        for capture in captures:
            phase = excess_group_delay(gated(capture, lead_ms), sample_rate, trusted_band_hz=trusted_band_hz)
            read.append([egd_excursion(phase, fc, trusted_band_hz) for fc in features])
        return read

    # Off the PRIMARY window, not the ladder's, which reports what changes
    # across windows.
    pooled_curve = detrended.mean(axis=0)
    swept, frame, ladder_poses, ladder_refusal = _sweep_ladder(captures, features, ladder)
    timing = _timing_scatter(captures, trusted_band_hz)
    pose_detrended = [
        detrend(curve.magnitude_db, curve.freqs_hz) for curve in pose_curves
    ]
    decay_host = _DecayHost.of(host.ir, sample_rate)

    rows = []
    for fc, sweep, led, unled in zip(
        features, swept, zip(*excursions(PHASE_GATE_LEAD_MS)), zip(*excursions(0.0))
    ):
        pooled_db = read_feature(pooled_curve, grid, fc)
        gate_call = _gate_call(sweep, ladder_refusal)
        row = _compose(
            fc,
            _phase_reading(led, unled),
            gate_call,
            controls["C4_pair"]["at"][f"{fc:.0f}"],
            pooled_db,
            feature_q(pooled_curve, grid, fc),
            controls_ok=controls_ok,
            timing_available=timing["status"] == "available",
        )
        row["gate_rungs"] = gate_call["gate_rungs"]
        row["gate_sensitivity"] = gate_call["gate_sensitivity"]
        row["pose_persistence"] = _pose_persistence_block([
            _pose_reading(curve, pose_db, fc, pooled_db < 0)
            for curve, pose_db in zip(pose_curves, pose_detrended)
        ])
        row["decay"] = {
            name: _decay_read(decay_host, band)
            for name, band in _decay_bands_hz(fc).items()
        }
        row["fdw_rungs"] = _fdw_rungs(captures, fc, pooled_db < 0)
        # A feature at 2-3 cycles inside the gate has a taper-biased,
        # low-resolution magnitude estimate. Nothing refuses or grades on it.
        row["cycles_in_primary_gate"] = fc * primary * 1e-3
        rows.append(row)

    return {
        "generated_by": GENERATED_BY,
        "thresholds": {
            "frac_nmp_min_phase": FRAC_NMP_MIN_PHASE,
            "frac_nmp_non_min_phase": FRAC_NMP_NON_MIN_PHASE,
            "z_local_flat": Z_LOCAL_FLAT,
            "sigma_growth_room_ratio": SIGMA_GROWTH_ROOM_RATIO,
            "sigma_growth_min_sigma_db": SIGMA_GROWTH_MIN_SIGMA_DB,
            "gate_delta_slack_db": GATE_DELTA_SLACK_DB,
            "centre_shift_oct": CENTRE_SHIFT_OCT,
            "feature_stability_z": FEATURE_STABILITY_Z,
            "feature_min_departure_db": FEATURE_MIN_DEPARTURE_DB,
            "feature_min_separation_oct": FEATURE_MIN_SEPARATION_OCT,
            "max_features": MAX_FEATURES,
            "decay_target_drop_db": DECAY_TARGET_DROP_DB,
        },
        "measurement": {
            "sample_rate": sample_rate,
            "gate_ms_primary": primary,
            "gate_ladder_ms": list(ladder),
            "gate_ladder_frame": frame,
            "gate_ladder_poses": ladder_poses,
            "gate_ladder_refused": ladder_refusal,
            "phase_gate_lead_ms": PHASE_GATE_LEAD_MS,
            "egd_window_source": {
                "kind": EGD_WINDOW_KIND,
                "gate_ms": primary,
                "lead_ms": PHASE_GATE_LEAD_MS,
            },
            "trusted_band_hz": list(trusted_band_hz),
            "classifiable_band_hz": list(band_hz),
            "magnitude_smooth_fraction": MAGNITUDE_SMOOTH_FRACTION,
            "complex_smooth_oct": COMPLEX_SMOOTH_OCT,
            "fdw_cycles": list(FDW_CYCLES),
            "fdw_taper": FDW_TAPER,
            "n_captures": len(captures),
            "phases": sorted({c.phase for c in captures}),
            "captures": [c.capture_id for c in captures],
            "features_requested": list(at) if at is not None else None,
        },
        "controls_ok": controls_ok,
        "controls_disclosure": None if controls_ok else CONTROLS_FAILED_DISCLOSURE,
        "controls": controls,
        "timing_scatter": timing,
        "pose_bank": _pose_bank_block(pose_curves),
        "rows": rows,
    }
