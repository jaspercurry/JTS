# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Window ladders, timing, pose persistence and decay readings."""

from __future__ import annotations

import math
from collections.abc import (
    Mapping,
    Sequence,
)
from dataclasses import dataclass
from typing import Any

import numpy as np

from jasper.audio_measurement.evidence_reasons import REASON_NO_REPEATS, REASON_TOO_FEW_POSITIONS, EvidenceUnavailable, unavailable
from jasper.audio_measurement.excess_phase import (
    FEATURE_HALF_OCT,
    NEIGHBOURHOOD_OCT,
)
from jasper.audio_measurement.gating import analytic_envelope
from jasper.audio_measurement.impulse_reading import NOISE_BEFORE_ONSET_MS, impulse_shape

from ..feature_classification import (
    GATE_MOVED,
    GATE_STABLE,
    UNRESOLVED,
)
from ..feature_optics import (
    CENTRE_SEARCH_OCT,
    detrend,
    read_feature,
)
from ..gate_sweep import (
    GATE_DELTA_SLACK_DB,
    SIGMA_GROWTH_MIN_SIGMA_DB,
    WINDOW_MOVED,
    WINDOW_STABLE,
    analysis_grid,
    frame_descriptor,
    sweep_features,
)
from ..round_captures import PoseCapture
from ..take_reading import TakeRead
from .captures import RoundPoseCurve

#: A ladder of one rung: the window verdict compares the shortest and longest
#: resolution-valid rung, so one rung compares with nothing. Costs only the
#: window verdict.
GATE_LADDER_NEEDS_TWO_RUNGS = "gate_ladder_needs_two_rungs"

#: The engine declined this ladder or a bin on it (:exc:`ValueError`); carried
#: through rather than raised, like the rung above.
GATE_LADDER_UNUSABLE = "gate_ladder_unusable"


#: Half-width of the direct-sound window the timing residual is measured over.
#: Wide enough to hold the arrival's own main lobe, narrow enough to exclude
#: the first reflection at any usable gate.
DIRECT_SOUND_HALF_WINDOW_MS = 1.0


#: The drop time-to-decay is measured against; ``time_to_neg20_db_ms`` and
#: ``below_floor`` read the same number.
DECAY_TARGET_DROP_DB = 20.0

#: How far beyond a feature's own +/-``FEATURE_HALF_OCT`` skirts a flanking
#: decay band's matching skirt sits: one third-octave, so the flanks show
#: whether ringing is peculiar to the resonance or the room's tail nearby.
#: Each flank is the SAME width as the centre band.
DECAY_FLANK_SKIRT_OFFSET_OCT = 1.0 / 3.0


def _sweep_ladder(
    captures: Sequence[PoseCapture],
    features: Sequence[float],
    rungs_ms: Sequence[float],
) -> tuple[
    dict[str, dict[str, Any]],
    dict[str, Any],
    list[dict[str, Any]],
    dict[str, Any] | None,
]:
    """Every feature through :func:`~.gate_sweep.sweep_features`, plus its frame.

    Returns ``(by_feature, frame, poses, refusal)``. ``refusal`` is ``None``
    when the ladder ran; otherwise it names why and ``by_feature`` is empty:
    the LADDER is refused for the round, never the classification, and every
    row says so by name rather than reading :data:`GATE_STABLE` off a test that
    never ran. ``poses`` is who each pose row of every feature IS, in row order.
    """
    rungs = tuple(sorted(float(rung) for rung in rungs_ms))
    frame = frame_descriptor(rungs, analysis_grid())
    banked_poses = [
        {
            "pose_key": pose.pose_key,
            "capture_id": pose.capture_id,
            "phase": pose.phase,
            "azimuth_deg": pose.azimuth_deg,
            "vertical_deg": pose.vertical_deg,
            "mark_distance_m": pose.mark_distance_m,
            "capture_wav": pose.wav.name if pose.wav is not None else None,
        }
        for pose in captures
    ]
    if len(rungs) < 2:
        # The engine raises on this; a one-rung ladder still leaves every other fact.
        return (
            {},
            frame,
            banked_poses,
            {
                "reason": GATE_LADDER_NEEDS_TWO_RUNGS,
                "rungs_ms": list(rungs),
                "note": (
                    "the window verdict compares the shortest and longest "
                    "resolution-valid rung, so one rung compares with nothing"
                ),
            },
        )
    try:
        swept = sweep_features(captures, rungs_ms=rungs, at_hz=list(features))
    except EvidenceUnavailable as refusal:
        return {}, frame, banked_poses, {"reason": refusal.reason, **refusal.detail}
    except ValueError as exc:
        # Anything else the engine's input check refuses; today only a bin off
        # its 200-20000 Hz grid, reachable with a long enough `gate_ms`. The
        # message rides the refusal into the artifact.
        return (
            {},
            frame,
            banked_poses,
            {"reason": GATE_LADDER_UNUSABLE, "detail": str(exc)},
        )
    return (
        {f"{fc:.0f}": result for fc, result in zip(features, swept)},
        frame,
        banked_poses,
        None,
    )


def _timing_scatter(
    captures: Sequence[PoseCapture],
    irs: Sequence[np.ndarray],
    peaks: Sequence[int],
    sample_rate: int,
    trusted_band_hz: tuple[float, float],
) -> dict[str, Any]:
    """Arrival-time scatter between captures at the SAME pose.

    Each raw arrival is read on its take's own clock (ADR-0355), and those
    clocks differ between takes. The SUB-SAMPLE residual, measured by
    cross-spectrum phase slope over the direct-sound window, is what survives
    into a phase comparison. Needs a pose with a declared bearing visited
    twice; with no pair the result says NOT RUN and carries no numbers.
    """
    arrivals: list[float] = []
    for capture in captures:
        arrival = TakeRead(capture, str(capture.preprocessing["role"])).arrival_ms
        assert arrival is not None
        arrivals.append(arrival)
    spread = {
        "min_ms": float(min(arrivals)),
        "max_ms": float(max(arrivals)),
        "spread_ms": float(max(arrivals) - min(arrivals)),
    }

    by_pose: dict[str, list[int]] = {}
    for index, capture in enumerate(captures):
        if capture.azimuth_deg is not None:
            by_pose.setdefault(capture.pose_key, []).append(index)

    half = int(round(DIRECT_SOUND_HALF_WINDOW_MS * 1e-3 * sample_rate))

    def _direct(index: int) -> np.ndarray:
        start = max(0, peaks[index] - half)
        return irs[index][start : peaks[index] + half]

    residuals: list[float] = []
    for indexes in (by_pose[pose] for pose in sorted(by_pose)):
        for i in range(len(indexes)):
            for j in range(i + 1, len(indexes)):
                a, b = _direct(indexes[i]), _direct(indexes[j])
                if a.size != b.size:
                    # A peak inside the first millisecond makes the two
                    # direct-sound windows differ in shape; differencing them
                    # would measure the truncation.
                    continue
                residuals.append(
                    _subsample_delay_us(a, b, sample_rate, trusted_band_hz)
                )

    if not residuals:
        return {
            **unavailable(REASON_NO_REPEATS),
            "n_pairs": 0,
            "raw_arrival_ms": spread,
            "note": (
                "NOT RUN: no pose was captured twice, so no pair of captures "
                "shares a geometry to difference. This is an unmeasured "
                "dimension, not a measured zero."
            ),
        }
    values = np.array(residuals)
    return {
        "status": "available",
        "n_pairs": int(values.size),
        "raw_arrival_ms": spread,
        "subsample_residual_us": {
            "sd": float(values.std(ddof=1)) if values.size > 1 else 0.0,
            "max_abs": float(np.abs(values).max()),
        },
        "phase_error_deg_at_2k": float(
            360 * 2000 * np.abs(values).max() * 1e-6
        ),
    }


def _subsample_delay_us(
    a: np.ndarray, b: np.ndarray, sample_rate: int, trusted_band_hz: tuple[float, float]
) -> float:
    n = 1 << 14
    spectrum_a = np.fft.rfft(a, n)
    spectrum_b = np.fft.rfft(b, n)
    freqs = np.fft.rfftfreq(n, 1.0 / sample_rate)
    band = (freqs >= trusted_band_hz[0]) & (freqs <= min(8000.0, trusted_band_hz[1]))
    cross = spectrum_a[band] * np.conj(spectrum_b[band])
    slope = np.polyfit(
        2 * np.pi * freqs[band], np.unwrap(np.angle(cross)), 1, w=np.abs(cross)
    )[0]
    return float(-slope * 1e6)


#: Fewest samples needed to read an extremum on the lateral walk's grid
#: (``evidence_grid.LATERAL_EVIDENCE_POINTS_PER_OCTAVE`` = 12/octave).
_POSE_MIN_CENTRE_SAMPLES = 3


def _centre_search_mask(freqs: np.ndarray, fc: float) -> np.ndarray:
    return (freqs >= fc * 2**-CENTRE_SEARCH_OCT) & (freqs <= fc * 2**CENTRE_SEARCH_OCT)


def _extremum_reading(
    values: np.ndarray, freqs: np.ndarray, fc: float, is_dip: bool
) -> tuple[float, float]:
    """The extremum inside ``fc``'s centre-search window: (value, centre_hz).

    The one definition of "where is this feature's centre", shared by the gate
    ladder and the pose-persistence read.
    """
    search = _centre_search_mask(freqs, fc)
    window = values[search]
    apex = int(np.argmin(window) if is_dip else np.argmax(window))
    return float(window[apex]), float(freqs[search][apex])


def _pose_reading(
    curve: RoundPoseCurve, detrended: np.ndarray, fc: float, is_dip: bool
) -> dict[str, Any]:
    """One pose curve's own depth/centre near ``fc``, or NOT-RESOLVED.

    Read on the curve's own banked ``(freqs_hz, magnitude_db)`` and detrended
    with this module's :func:`detrend`. NOT-RESOLVED (``resolved=False``, both
    numbers ``None``) when ``fc``'s neighbourhood is outside the curve's driven
    ``band_hz`` or too few grid points land in the centre-search span; never a
    fabricated 0 dB. ``detrended`` is computed once per curve by the caller.
    """
    lo = fc * 2**-NEIGHBOURHOOD_OCT
    hi = fc * 2**NEIGHBOURHOOD_OCT
    base: dict[str, Any] = {
        "pose_id": curve.pose_id,
        "position_deg": curve.position_deg,
        "vertical_deg": curve.vertical_deg,
        "role": curve.role,
        "resolved": False,
        "pooled_db": None,
        "centre_hz": None,
    }
    if not (curve.band_hz[0] <= lo and hi <= curve.band_hz[1]):
        return base
    search = _centre_search_mask(curve.freqs_hz, fc)
    if int(np.count_nonzero(search)) < _POSE_MIN_CENTRE_SAMPLES:
        return base
    pooled, centre = _extremum_reading(detrended, curve.freqs_hz, fc, is_dip)
    return {**base, "resolved": True, "pooled_db": pooled, "centre_hz": centre}


def _pose_persistence_block(readings: list[dict[str, Any]]) -> dict[str, Any]:
    """One feature's pose table, under the spread across the poses that RESOLVED it.

    ``sigma_pooled_db`` is the sample standard deviation (ddof=1) of those
    rows' ``pooled_db``, ``None`` under two of them (a fabricated 0.0 would
    read as perfect agreement). A statistic, never a verdict.
    """
    resolved = [row["pooled_db"] for row in readings if row["resolved"]]
    return {
        "n_poses": len(readings),
        "n_resolved": len(resolved),
        "sigma_pooled_db": (
            float(np.std(resolved, ddof=1)) if len(resolved) > 1 else None
        ),
        "poses": readings,
    }


def _pose_bank_block(pose_curves: Sequence[RoundPoseCurve]) -> dict[str, Any]:
    """This round's lateral-pose bank, once; what every row's
    ``pose_persistence`` table is read against.

    Same NOT-RUN shape as :func:`_timing_scatter`: no lateral poses banked is a
    different fact from every pose reading not-resolved.
    """
    if not pose_curves:
        return {
            **unavailable(REASON_TOO_FEW_POSITIONS),
            "n_poses": 0,
            "note": (
                "NOT RUN: this round banked no lateral-walk pose curves, so "
                "no feature's off-axis persistence can be read. This is an "
                "unmeasured dimension, not evidence a feature is on-axis only."
            ),
        }
    return {
        "status": "available",
        "n_poses": len({curve.pose_id for curve in pose_curves}),
    }


def _decay_bands_hz(fc: float) -> dict[str, tuple[float, float]]:
    """The centre band and its two flanks, every one ``FEATURE_HALF_OCT`` wide.

    The centre band is :func:`read_feature`'s. Each flank has its inner edge
    :data:`DECAY_FLANK_SKIRT_OFFSET_OCT` beyond the centre band's matching skirt.
    """
    half = FEATURE_HALF_OCT
    far = 3 * half + DECAY_FLANK_SKIRT_OFFSET_OCT
    near = half + DECAY_FLANK_SKIRT_OFFSET_OCT
    return {
        "center": (fc * 2**-half, fc * 2**half),
        "flank_lo": (fc * 2**-far, fc * 2**-near),
        "flank_hi": (fc * 2**near, fc * 2**far),
    }


@dataclass(frozen=True)
class _DecayHost:
    """One IR's forward FFT, computed once for every band read, and the noise
    before its arrival that every band's floor is read from.
    """

    sample_rate: int
    ir: tuple[np.ndarray, int]
    noise: tuple[np.ndarray, int]

    @classmethod
    def of(cls, ir: np.ndarray, sample_rate: int) -> "_DecayHost":
        """``ir`` must hold :data:`NOISE_BEFORE_ONSET_MS` before its onset (a
        kept impulse holds 250 ms before its sweep's scheduled start, ADR-0354).
        Its tail is no floor: a room can still be decaying there (ADR-0392)."""
        onset = impulse_shape(ir, sample_rate).onset_index
        far, near = (round(ms * sample_rate / 1000) for ms in NOISE_BEFORE_ONSET_MS)
        if onset < far:
            raise ValueError(f"the impulse holds {onset} samples before its onset, not the {far} its floor needs")
        return cls(sample_rate=sample_rate, ir=(np.fft.rfft(ir), ir.size),
                   noise=(np.fft.rfft(ir[onset - far:onset - near]), far - near))


def _band_limited_envelope(
    transform: tuple[np.ndarray, int], sample_rate: int, band_hz: tuple[float, float]
) -> np.ndarray:
    """The analytic envelope of a signal, given its ``(rfft, length)``,
    restricted to ``band_hz`` by an FFT-domain brick-wall mask.
    """
    spectrum, n = transform
    freqs = np.fft.rfftfreq(n, d=1.0 / sample_rate)
    mask = (freqs >= band_hz[0]) & (freqs <= band_hz[1])
    return analytic_envelope(np.fft.irfft(spectrum * mask, n=n))


def _decay_read(host: _DecayHost, band_hz: tuple[float, float]) -> dict[str, Any]:
    """Time-to-``DECAY_TARGET_DROP_DB`` in one band, or an honest non-answer.

    ``noise_floor_db`` is the band's level in the noise before the arrival, dB
    relative to THIS band's own peak. ``time_to_neg20_db_ms`` is ``None``
    when ``below_floor`` is true or the envelope never reaches the target
    within the IR's length.
    """
    envelope = _band_limited_envelope(host.ir, host.sample_rate, band_hz)
    peak_idx = int(np.argmax(envelope))
    peak_level = float(envelope[peak_idx])
    floor_level = float(np.median(_band_limited_envelope(host.noise, host.sample_rate, band_hz)))
    noise_floor_db = 20.0 * math.log10(
        max(floor_level, 1e-300) / max(peak_level, 1e-300)
    )
    below_floor = noise_floor_db > -DECAY_TARGET_DROP_DB
    target_level = peak_level * 10 ** (-DECAY_TARGET_DROP_DB / 20.0)
    crossings = np.flatnonzero(envelope[peak_idx:] <= target_level)
    time_ms = (
        float(crossings[0] / host.sample_rate * 1000.0)
        if not below_floor and crossings.size
        else None
    )
    return {
        "band_hz": [float(band_hz[0]), float(band_hz[1])],
        "noise_floor_db": noise_floor_db,
        "below_floor": bool(below_floor),
        "time_to_neg20_db_ms": time_ms,
    }


#: The two cycle counts research 03's Stage 3 names: a narrow one that best
#: rejects reflections and a wide one near the primary window's length.
#: ADR-0201: re-analysis EVIDENCE only; no FDW output feeds a target or grade.
FDW_CYCLES: tuple[float, ...] = (5.0, 15.0)

#: Half-width of the band an FDW rung is read over: :data:`NEIGHBOURHOOD_OCT`,
#: which both feature readers' search spans fit inside.
FDW_BAND_OCT = NEIGHBOURHOOD_OCT

#: Points across that band, log-spaced. FDW re-picks its window at EVERY
#: point (a direct read, not a shared FFT bin), so hundreds, not ~2000/octave.
FDW_GRID_POINTS = 300

#: Taper shape for the FDW window; Hann, the family :func:`gate`'s tail uses.
FDW_TAPER = "hann"


def _fdw_read_hz(
    ir: np.ndarray, sample_rate: int, peak: int, freq_hz: float, cycles: float
) -> float:
    """One frequency's FDW magnitude, dB, from a window of ``cycles`` cycles
    of ``freq_hz`` (``cycles / freq_hz`` seconds) CENTRED on ``peak``.

    A single-bin DFT read (the window differs per frequency), normalised by the
    taper's coherent gain so a window-LENGTH change alone cannot move the level.
    """
    half = max(1, int(round(cycles / freq_hz * sample_rate / 2.0)))
    start = max(0, peak - half)
    end = min(ir.size, peak + half)
    segment = ir[start:end]
    if segment.size < 2:
        return float("-inf")
    taper = np.hanning(segment.size)
    coherent_gain = float(taper.sum())
    if coherent_gain <= 0:
        return float("-inf")
    n = np.arange(start, end, dtype=np.float64)
    phasor = np.exp(-2j * np.pi * freq_hz * n / sample_rate)
    amplitude = abs(np.sum(segment * taper * phasor)) / coherent_gain
    return 20.0 * math.log10(max(amplitude, 1e-12))


def _fdw_local_curve(
    ir: np.ndarray, sample_rate: int, peak: int, fc: float, cycles: float
) -> tuple[np.ndarray, np.ndarray]:
    """One capture's FDW-``cycles`` curve across ``fc``'s own local band, as
    ``(grid, db)`` so :func:`detrend`, :func:`read_feature` and
    :func:`_extremum_reading` apply unmodified.
    """
    grid = np.geomspace(fc * 2**-FDW_BAND_OCT, fc * 2**FDW_BAND_OCT, FDW_GRID_POINTS)
    db = np.array(
        [_fdw_read_hz(ir, sample_rate, peak, float(f), cycles) for f in grid]
    )
    return grid, db


def _fdw_rungs(
    irs: Sequence[np.ndarray],
    peaks: Sequence[int],
    sample_rate: int,
    fc: float,
    is_dip: bool,
) -> dict[str, Any]:
    """This feature's :data:`FDW_CYCLES` variants, pooled like a gate rung.

    Diagnostic only (ADR-0201): nothing downstream reads this key for a target
    or a grade.
    """
    out: dict[str, Any] = {}
    for cycles in FDW_CYCLES:
        pooled_values: list[float] = []
        centre_values: list[float] = []
        for ir, peak in zip(irs, peaks):
            grid, db = _fdw_local_curve(ir, sample_rate, peak, fc, cycles)
            det = detrend(db, grid)
            pooled_values.append(read_feature(det, grid, fc))
            _, centre = _extremum_reading(det, grid, fc, is_dip)
            centre_values.append(centre)
        out[f"{cycles:.0f}"] = {
            "pooled_db": float(np.mean(pooled_values)),
            "centre_hz": float(np.mean(centre_values)),
        }
    return out


#: The engine's three words in the register's own. ``unresolved`` becomes
#: :data:`UNRESOLVED`, never :data:`GATE_STABLE`, which is a finding.
_GATE_VERDICT_OF = {WINDOW_STABLE: GATE_STABLE, WINDOW_MOVED: GATE_MOVED}


def _gate_call(
    sweep: Mapping[str, Any] | None, refusal: Mapping[str, Any] | None
) -> dict[str, Any]:
    """One feature's window verdict and its working, off the engine's result.

    Which routes fired and their thresholds are the engine's, carried through
    in ``gate_sensitivity`` rather than re-derived here.
    """
    notes: list[str] = []
    if refusal is not None:
        notes.append(f"gate ladder refused: {refusal['reason']}")
    sensitivity = None if sweep is None else sweep.get("sensitivity")
    if sweep is not None and sensitivity is None:
        notes.append(
            f"no window sensitivity: {sweep.get('sensitivity_null_reason')}"
        )

    excess_loss: dict[str, float] = {}
    slack_by_rung: dict[str, float] = {}
    tension = False
    if sweep is None:
        gate_verdict = UNRESOLVED
    else:
        gate_verdict = _GATE_VERDICT_OF.get(sweep["window_verdict"], UNRESOLVED)
    if sweep is not None and sensitivity is not None:
        long_key = f"{sensitivity['longest_valid_rung_ms']:g}"
        delta = float(sensitivity["corrected_delta_db"])
        # Keyed by the rung the delta was read AT, against the shortest valid
        # one; both endpoints are named in `gate_sensitivity`.
        excess_loss[long_key] = delta
        slack_by_rung[long_key] = GATE_DELTA_SLACK_DB
        if not sensitivity["sigma_growth_readable"]:
            long_sigma = float(sweep["sigma_db_by_rung"][long_key])
            notes.append(
                f"across-pose sigma is {long_sigma:.3f} dB at {long_key} ms, "
                f"under the {SIGMA_GROWTH_MIN_SIGMA_DB:g} dB floor: these "
                "captures did not disagree, so the growth ratio is their own "
                "noise and is not read"
            )
        tension = (
            gate_verdict == GATE_STABLE and abs(delta) > 0.5 * GATE_DELTA_SLACK_DB
        )

    rungs = _gate_rungs(sweep)
    for rung_key, entry in rungs.items():
        if not entry["resolved"]:
            notes.append(
                f"{rung_key} ms is resolution-invalid at {entry['cycles']:.1f} "
                "cycles in the window: it is read but it bounds no sensitivity"
            )
    return {
        "gate_verdict": gate_verdict,
        "excess_loss_vs_null": excess_loss,
        "gate_slack": slack_by_rung,
        "gate_notes": notes,
        "resolved_gates": 0 if sweep is None else int(sweep["n_valid_rungs"]),
        "gate_rungs": rungs,
        "gate_sensitivity": (
            {"ladder_refused": dict(refusal or {})}
            if sweep is None
            else {
                "bin_hz": sweep["bin_hz"],
                "window_verdict": sweep["window_verdict"],
                "window_verdict_reasons": list(sweep["window_verdict_reasons"]),
                "sensitivity": sensitivity,
                "null_reason": sweep.get("sensitivity_null_reason"),
                "poses": sweep["poses"],
            }
        ),
        "tension": tension,
    }


def _gate_rungs(sweep: Mapping[str, Any] | None) -> dict[str, Any]:
    """Every rung's own facts, additive to the verdict the ladder composed.

    Includes rungs whose resolution bars them from bounding a sensitivity; the
    per-pose values are in ``gate_sensitivity``, this is their pooled form.
    """
    if sweep is None:
        return {}
    poses = sweep["poses"]
    return {
        rung_key: {
            "pooled_db": float(
                np.median([pose["detrended_db_by_rung"][rung_key] for pose in poses])
            ),
            "sigma_db": sigma,
            "cycles": sweep["cycles_by_rung"][rung_key],
            "resolution": sweep["resolution_by_rung"][rung_key],
            "resolved": sweep["resolution_by_rung"][rung_key] != "invalid",
        }
        for rung_key, sigma in sweep["sigma_db_by_rung"].items()
    }
