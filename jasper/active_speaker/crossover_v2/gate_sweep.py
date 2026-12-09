# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Room or speaker: the same feature read through a ladder of gate windows.

The discriminator is across-pose sigma that GROWS with window length, not
sigma that is large: an azimuth-only pose cloud produces big, window-invariant
HF scatter that is pure directivity. ``sigma_growth_ratio`` spans the
resolution-valid rungs only; the published delta is null-model corrected; every
result carries the frame descriptor that produced it. Poses are keyed on the
full declared (azimuth, elevation, distance) triple.

One engine, two doors: :func:`sweep_round` reads a banked round directory,
:func:`sweep_features` reads captures a caller already holds. The
ROOM/SPEAKER rule lives here: ``window_verdict`` and its routes are published
per feature, and callers do not re-apply the thresholds. Pipeline stage:
diagnose, offline and read-only.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import numpy as np

from jasper.active_speaker.flat_spec import SPEC_BANDS
from jasper.audio_measurement.analysis import smooth_fractional_octave
from jasper.audio_measurement.band_ladders import GATE_SWEEP_REFERENCE_BAND_HZ
from jasper.audio_measurement.calibration import CalibrationCurve, apply_calibration_curve
from jasper.audio_measurement.evidence_reasons import EvidenceUnavailable
from jasper.audio_measurement.excess_phase import MAGNITUDE_SMOOTH_FRACTION
from jasper.audio_measurement.gating import (
    PHASE_GATE_LEAD_MS,
    SEARCH_T_MAX_MS,
    TAPER_FRACTION,
    TRUSTED_FLOOR_MULTIPLIER,
    gated_segment,
    intersect_bands,
)

from .feature_classification import UNCERTAINTY_UNSEPARATED
from .feature_optics import (
    CENTRE_SEARCH_OCT, DETREND_FRACTION,
    biquad_peaking,
    detrend,
    feature_q,
)
from .round_captures import PoseCapture, discover_captures, document_capture_id, played_graph_fingerprint

GENERATED_BY = "jasper.active_speaker.crossover_v2.gate_sweep"

#: The ladder, shortest first. It reaches 20 ms because the contested
#: sub-500 Hz features do not clear the cycles bars below ~12 ms.
#: Short rungs test resolution validity, long rungs probe room admittance,
#: and the two are never averaged.
DEFAULT_RUNGS_MS: tuple[float, ...] = (3.0, 4.0, 5.0, 7.0, 9.0, 12.0, 20.0)

#: Cycles-in-window bars. Below the invalid bar the read is under the gate's
#: trusted floor (:data:`~jasper.audio_measurement.gating.TRUSTED_FLOOR_MULTIPLIER`);
#: below the grey bar it is merely doubtful. Flags, not filters, except that
#: the invalid bar bounds which rungs a sensitivity is computed across.
RESOLUTION_INVALID_CYCLES = TRUSTED_FLOOR_MULTIPLIER
RESOLUTION_GREY_CYCLES = 5.0

#: One normalisation constant per capture, from THIS band at THIS rung,
#: applied to every rung of that capture: per-window normalisation would
#: poison the cross-rung deltas. Not
#: :data:`~jasper.audio_measurement.excess_phase.NORMALISE_BAND_HZ`, because
#: 400-1200 Hz moves most with the rung and a reference must not drift with
#: what it references; not
#: :data:`~jasper.active_speaker.flat_spec.REFERENCE_BAND_HZ`, which grades.
REFERENCE_BAND_HZ = GATE_SWEEP_REFERENCE_BAND_HZ
#: The reference rung is the shipped window: the pipeline's own gate sits at
#: ``search_span_bound`` (7 ms).
REFERENCE_RUNG_MS = SEARCH_T_MAX_MS

#: Analysis grid. Deliberately NOT
#: :func:`~jasper.audio_measurement.excess_phase.classification_grid`, whose floor is 300 Hz:
#: the lowest spec band starts at 250 Hz and the features under
#: investigation sit at 358 and 441.6 Hz.
GRID_LO_HZ = 200.0
GRID_HI_HZ = 20000.0
GRID_FRACTION = 48

#: Fixed for every rung and pose, so the smoother sees the same bin density
#: at 3 ms as at 20 ms. Zero-padding is interpolation, not resolution — the
#: real resolution limit is the window, which the cycles flags carry.
N_FFT = 1 << 16

#: Length of the null model's host array, in seconds. Long enough for a
#: high-Q notch's own ringing to finish well inside it.
NULL_MODEL_HOST_S = 0.2

#: Q multiplier for the disclosure-only narrow bracket on the window bias. It
#: corrects nothing — it is published beside the fitted-Q bias so a reader
#: can see how much of the correction the width choice is worth.
NARROW_Q_BRACKET = 1.5


#: Across-pose sigma growth, longest valid rung over shortest, at or above
#: which the feature is the room's. It sits in a wide measured gap: on the
#: banked validation corpus the three sub-1.2 kHz room features read 3.6x /
#: 5.5x / 5.1x and every HF feature 0.94x to 1.4x.
SIGMA_GROWTH_ROOM_RATIO = 2.0

#: ...and below this much across-pose sigma at the LONGEST valid rung, the
#: ratio above is not read at all. The floor is on the long rung because a room
#: feature is a tiny short-rung sigma that grows; a floor on the denominator
#: would delete the signal. Repeat takes at ONE pose give sigma ~1e-4 dB (ratio
#: noise); real across-pose disagreement in the banked corpus is 0.13-2.9 dB.
SIGMA_GROWTH_MIN_SIGMA_DB = 0.2

#: How far the null-model-corrected depth may move between the shortest and
#: longest resolution-valid rung before the window is judged to have been
#: reading the room. dB on the CORRECTED quantity, which is smaller than a raw
#: swing: docs/tuning-methodology.md sec 6's ~1-2 dB prudence bar carried onto
#: it. Window-invariant HF bins correct to 0.06-0.11 dB, room features to
#: 1.7-3.2 dB.
GATE_DELTA_SLACK_DB = 0.5

#: Centre movement between the shortest and longest valid rung, in octaves,
#: past which the feature has moved. A quarter of the centre search span, so a
#: shift this size is a real walk rather than the span's own edge.
CENTRE_SHIFT_OCT = CENTRE_SEARCH_OCT / 4.0

#: The three words a feature's ladder can say. ``unresolved`` is the test not
#: answering; it is never ``stable``, which is a finding.
WINDOW_STABLE = "stable"
WINDOW_MOVED = "moved"
WINDOW_UNRESOLVED = "unresolved"

#: Which route put a feature at :data:`WINDOW_MOVED`. Any one alone is enough,
#: and a room feature usually trips more than one.
ROUTE_SIGMA_GROWTH = "sigma_growth"
ROUTE_DEPTH_DELTA = "depth_delta"
ROUTE_CENTRE_SHIFT = "centre_shift"

#: The two axes a pose can vary along, each naming its own sigma family. An
#: azimuth-only cloud cannot attribute a feature it flags: every pose shares
#: one floor and ceiling path.
AXIS_AZIMUTH = "azimuth"
AXIS_ELEVATION = "elevation"

#: Why an axis family has no spread to publish. Both are UNMEASURED
#: dimensions, never evidence a feature does not move along them.
AXIS_NOT_VARIED = "axis_took_one_value"
AXIS_NOT_DECLARED = "no_pose_declared_on_this_axis"


REFUSE_REFERENCE_BAND_EMPTY = "gate_sweep_reference_band_empty"
REFUSE_SINGLE_POSE = "gate_sweep_single_pose"


NULL_INSUFFICIENT_VALID_RUNGS = "insufficient_valid_rungs"
NULL_BAND_NOT_RADIATED = "band_outside_radiated_band"
NULL_BAND_BELOW_GRID_RESOLUTION = "graded_band_narrower_than_grid"
NULL_DEGENERATE_SHORT_RUNG = "short_rung_sigma_is_zero"


def analysis_grid() -> np.ndarray:
    """Log grid at :data:`GRID_FRACTION` points per octave."""
    n = int(round(GRID_FRACTION * np.log2(GRID_HI_HZ / GRID_LO_HZ))) + 1
    return GRID_LO_HZ * 2.0 ** (np.arange(n) / GRID_FRACTION)


def gated_curve(
    ir: np.ndarray,
    sample_rate: int,
    *,
    gate_ms: float,
    peak_idx: int,
    grid: np.ndarray,
    calibration: CalibrationCurve | None = None,
) -> np.ndarray:
    """A rung's smoothed magnitude, in dB on ``grid``. Not normalised."""
    segment, _ = gated_segment(ir, sample_rate, gate_ms=gate_ms, peak_idx=peak_idx)
    spectrum = np.fft.rfft(segment, n=N_FFT)
    freqs = np.fft.rfftfreq(N_FFT, d=1.0 / sample_rate)
    db = apply_calibration_curve(freqs, 20.0 * np.log10(np.maximum(np.abs(spectrum), 1e-15)), calibration)
    keep = np.isfinite(db) & (freqs >= GRID_LO_HZ * 0.7) & (freqs <= GRID_HI_HZ * 1.3)
    smoothed = smooth_fractional_octave(
        freqs[keep], db[keep], MAGNITUDE_SMOOTH_FRACTION
    )
    return np.interp(grid, freqs[keep], smoothed)


def _band_mean_db(
    curve: np.ndarray, grid: np.ndarray, band: tuple[float, float]
) -> float:
    mask = (grid >= band[0]) & (grid <= band[1])
    return float(np.mean(curve[mask])) if mask.any() else float("nan")


@dataclass(frozen=True)
class SweepCurves:
    """One capture read through the whole ladder — this sweep's own scratch.

    Held beside the capture, not written onto it, so two readers of one round
    never see each other's derived curves.
    """

    capture: PoseCapture
    reference_const_db: float
    #: Normalised dB on the analysis grid, keyed by rung in ms.
    curves: dict[float, np.ndarray]
    #: The same curves with their one-octave broad tilt removed.
    detrended: dict[float, np.ndarray]


def _read_curves(
    captures: Sequence[PoseCapture], grid: np.ndarray, rungs_ms: Sequence[float]
) -> tuple[SweepCurves, ...]:
    """Every capture's normalised and detrended curves, in capture order."""
    reads: list[SweepCurves] = []
    for capture in captures:
        reference_band = intersect_bands(REFERENCE_BAND_HZ, capture.radiated_band_hz)
        if reference_band is None:
            raise EvidenceUnavailable(
                REFUSE_REFERENCE_BAND_EMPTY,
                {
                    "capture": capture.capture_id,
                    "radiated_band_hz": list(capture.radiated_band_hz),
                    "reference_band_hz": list(REFERENCE_BAND_HZ),
                    "note": "the reference band and the radiated band do not overlap",
                },
            )
        # Computed whether or not it is a requested rung: the constant must be
        # the same on every ladder.
        reference_curve = gated_curve(
            capture.ir,
            capture.sample_rate,
            gate_ms=REFERENCE_RUNG_MS,
            peak_idx=capture.peak_idx,
            grid=grid,
        )
        reference_const_db = _band_mean_db(reference_curve, grid, reference_band)
        curves: dict[float, np.ndarray] = {}
        detrended: dict[float, np.ndarray] = {}
        for rung in rungs_ms:
            raw = (
                reference_curve
                if rung == REFERENCE_RUNG_MS
                else gated_curve(
                    capture.ir,
                    capture.sample_rate,
                    gate_ms=rung,
                    peak_idx=capture.peak_idx,
                    grid=grid,
                )
            )
            curves[rung] = raw - reference_const_db
            detrended[rung] = detrend(curves[rung], grid)
        reads.append(
            SweepCurves(
                capture=capture,
                reference_const_db=reference_const_db,
                curves=curves,
                detrended=detrended,
            )
        )
    return tuple(reads)


@dataclass(frozen=True)
class NotchFit:
    """The band's worst feature, fitted across poses at the longest rung."""

    centre_hz: float
    depth_db: float
    q: float
    per_pose_centre_hz: tuple[float, ...]
    per_pose_depth_db: tuple[float, ...]
    per_pose_q: tuple[float, ...]


def fit_notch(
    reads: Sequence[SweepCurves],
    grid: np.ndarray,
    *,
    rung_ms: float,
    nominal_hz: float,
) -> NotchFit:
    """Centre, depth and Q of the feature at ``nominal_hz``, median of poses.

    The centre is searched over +/-:data:`.feature_optics.CENTRE_SEARCH_OCT`
    (1/6 octave); the classifier's wider 1/3-octave span walked onto a
    neighbouring feature.
    """
    lo = nominal_hz * 2.0**-CENTRE_SEARCH_OCT
    hi = nominal_hz * 2.0**CENTRE_SEARCH_OCT
    mask = (grid >= lo) & (grid <= hi)
    centres: list[float] = []
    depths: list[float] = []
    qs: list[float] = []
    for read in reads:
        curve = read.detrended[rung_ms]
        index = int(np.argmax(np.abs(curve[mask])))
        centre = float(grid[mask][index])
        centres.append(centre)
        depths.append(float(curve[mask][index]))
        qs.append(feature_q(curve, grid, centre))
    return NotchFit(
        centre_hz=float(np.median(centres)),
        depth_db=float(np.median(depths)),
        q=float(np.median(qs)),
        per_pose_centre_hz=tuple(centres),
        per_pose_depth_db=tuple(depths),
        per_pose_q=tuple(qs),
    )


def null_model_hosts(
    capture: PoseCapture, *, host_rung_ms: float
) -> dict[str, tuple[np.ndarray, int]]:
    """The two hosts a synthesized notch is injected into, as ``(ir, peak)``.

    ``real`` is the capture's own IR pre-gated to ``host_rung_ms``: the host the
    published correction uses. ``synthetic`` is a bare impulse, disclosed beside
    it because injection stops being additive when the host already has a
    feature at that frequency; agreement of the two means the correction is in
    its regime.
    """
    rate = capture.sample_rate
    segment, lead = gated_segment(
        capture.ir, rate, gate_ms=host_rung_ms, peak_idx=capture.peak_idx
    )
    n = max(int(NULL_MODEL_HOST_S * rate), segment.size + 1)
    real = np.zeros(n, dtype=np.float64)
    real[: segment.size] = segment
    synthetic = np.zeros(n, dtype=np.float64)
    synthetic[lead] = 1.0
    return {"real": (real, lead), "synthetic": (synthetic, lead)}


def window_bias_db(
    host: np.ndarray,
    sample_rate: int,
    *,
    peak_idx: int,
    grid: np.ndarray,
    fit: NotchFit,
    rungs_ms: Sequence[float],
    host_detrended_by_rung: Mapping[float, np.ndarray] | None = None,
) -> dict[float, float]:
    """How much of a feature of ``fit``'s shape each rung's WINDOW invents.

    The fitted notch is synthesized as a minimum-phase RBJ peaking section
    (:func:`.feature_optics.biquad_peaking`), injected into ``host`` and
    re-read at every rung; with-notch minus without-notch through identical
    windows leaves the window's doing. ``host_detrended_by_rung`` supplies the
    without-notch half when the caller already holds it.
    """
    from scipy.signal import lfilter

    b, a = biquad_peaking(fit.centre_hz, fit.depth_db, fit.q, sample_rate)
    clean = np.asarray(host, dtype=np.float64)
    notched = np.asarray(lfilter(b, a, clean), dtype=np.float64)

    bias: dict[float, float] = {}
    for rung in rungs_ms:
        with_notch = gated_curve(
            notched, sample_rate, gate_ms=rung, peak_idx=peak_idx, grid=grid
        )
        if host_detrended_by_rung is None:
            without = detrend(
                gated_curve(
                    clean, sample_rate, gate_ms=rung, peak_idx=peak_idx, grid=grid
                ),
                grid,
            )
        else:
            without = host_detrended_by_rung[rung]
        read_with = float(np.interp(fit.centre_hz, grid, detrend(with_notch, grid)))
        read_without = float(np.interp(fit.centre_hz, grid, without))
        bias[rung] = read_with - read_without
    return bias


#: Memo of the without-notch host reads, keyed by (host name, host rung, rung).
HostCurves = dict[tuple[str, float, float], np.ndarray]


def _host_detrended(
    cache: HostCurves,
    name: str,
    host: np.ndarray,
    sample_rate: int,
    *,
    peak_idx: int,
    grid: np.ndarray,
    host_rung_ms: float,
    rungs_ms: Sequence[float],
) -> dict[float, np.ndarray]:
    """The without-notch host reads, detrended, memoised for the whole round.

    They do not depend on the feature, so a naive loop would repeat an
    :data:`N_FFT` ``rfft`` and smooth per feature per host per rung.
    """
    out: dict[float, np.ndarray] = {}
    for rung in rungs_ms:
        key = (name, host_rung_ms, rung)
        curve = cache.get(key)
        if curve is None:
            curve = detrend(
                gated_curve(
                    host, sample_rate, gate_ms=rung, peak_idx=peak_idx, grid=grid
                ),
                grid,
            )
            cache[key] = curve
        out[rung] = curve
    return out


def _cycles(freq_hz: float, rung_ms: float) -> float:
    return freq_hz * rung_ms * 1e-3


def _resolution(freq_hz: float, rung_ms: float) -> str:
    cycles = _cycles(freq_hz, rung_ms)
    if cycles < RESOLUTION_INVALID_CYCLES:
        return "invalid"
    if cycles < RESOLUTION_GREY_CYCLES:
        return "grey"
    return "ok"


def _across_pose_sigma(
    reads: Sequence[SweepCurves], rungs_ms: Sequence[float]
) -> dict[float, np.ndarray]:
    """Across-pose standard deviation of the normalised curves, per rung.

    Normalised, not detrended: one constant per capture means the spread is
    the poses disagreeing and nothing else.
    """
    return {
        rung: np.std(np.array([read.curves[rung] for read in reads]), axis=0, ddof=1)
        for rung in rungs_ms
    }


@dataclass(frozen=True)
class AxisSigma:
    """One family of poses varying along a single axis, and its sigma."""

    #: Distinct declared poses in the family, not captures: a repeat take at
    #: one pose feeds the sigma without being a second pose.
    n_poses: int
    #: Across-pose sigma over this family alone, on the whole grid, per rung,
    #: or ``None`` when the axis was not sampled.
    sigma: dict[float, np.ndarray] | None
    #: :data:`AXIS_NOT_VARIED` or :data:`AXIS_NOT_DECLARED` when ``sigma`` is
    #: ``None``, and ``None`` when it is not.
    reason: str | None


def _axis_sigmas(
    reads: Sequence[SweepCurves], rungs_ms: Sequence[float]
) -> dict[str, AxisSigma]:
    """Across-pose sigma per varied axis.

    The azimuth family is the poses declaring elevation 0, the elevation family
    the poses declaring azimuth 0; the (0, 0) anchor is in both. A spread is
    read only where the family's OWN angle takes two values. An undeclared pose
    field is never read as zero. Both axes are always returned; one that did
    not vary carries its named reason instead of a sigma.
    """
    families = {
        AXIS_AZIMUTH: [
            (read.capture.azimuth_deg, read)
            for read in reads
            if read.capture.vertical_deg == 0
        ],
        AXIS_ELEVATION: [
            (read.capture.vertical_deg, read)
            for read in reads
            if read.capture.azimuth_deg == 0
        ],
    }
    sigmas: dict[str, AxisSigma] = {}
    for axis, members in families.items():
        angles = {angle for angle, _read in members}
        family = [read for _angle, read in members]
        sampled = len(angles) >= 2
        sigmas[axis] = AxisSigma(
            n_poses=len({read.capture.pose_key for read in family}),
            sigma=_across_pose_sigma(family, rungs_ms) if sampled else None,
            reason=(
                None if sampled
                else AXIS_NOT_VARIED if angles - {None}
                else AXIS_NOT_DECLARED
            ),
        )
    return sigmas


def _axis_sigma_row(
    family: AxisSigma,
    grid_index: int,
    *,
    rungs_ms: Sequence[float],
    valid_rungs_ms: Sequence[float],
) -> dict[str, Any]:
    """One family's sigma at this bin, on the headline's own growth terms, or
    the NOT-SAMPLED block when the axis never varied."""
    if family.sigma is None:
        return {
            "sampled": False,
            "reason": family.reason,
            "n_poses": family.n_poses,
        }
    sigma = {rung: float(family.sigma[rung][grid_index]) for rung in rungs_ms}
    row: dict[str, Any] = {
        "sampled": True,
        "n_poses": family.n_poses,
        "sigma_db_by_rung": {_key(rung): sigma[rung] for rung in rungs_ms},
        "sigma_growth_ratio": None,
        "sigma_growth_readable": False,
    }
    if len(valid_rungs_ms) < 2:
        return row
    short, long_ = min(valid_rungs_ms), max(valid_rungs_ms)
    # A ratio the headline would refuse is not published here either; the two
    # fields move together so :func:`moved_routes`'s rule applies unchanged.
    if sigma[short] > 0.0:
        row["sigma_growth_ratio"] = sigma[long_] / sigma[short]
        row["sigma_growth_readable"] = sigma[long_] >= SIGMA_GROWTH_MIN_SIGMA_DB
    return row


def moved_routes(
    *,
    sigma_growth_ratio: float,
    sigma_growth_readable: bool,
    corrected_delta_db: float,
    centre_shift_oct: float,
) -> list[str]:
    """Which routes say the window MOVED this feature. Any one alone is enough.

    Each route is blind where another sees: sigma growth needs a real pose
    cloud; a corrected depth change survives repeat takes at one pose; a
    centre that WALKS catches a feature the window re-makes without deepening.
    An empty list is :data:`WINDOW_STABLE`, a finding, not a silence.
    """
    routes: list[str] = []
    if sigma_growth_readable and sigma_growth_ratio >= SIGMA_GROWTH_ROOM_RATIO:
        routes.append(ROUTE_SIGMA_GROWTH)
    if abs(corrected_delta_db) > GATE_DELTA_SLACK_DB:
        routes.append(ROUTE_DEPTH_DELTA)
    if abs(centre_shift_oct) > CENTRE_SHIFT_OCT:
        routes.append(ROUTE_CENTRE_SHIFT)
    return routes


def _feature_result(
    reads: Sequence[SweepCurves],
    grid: np.ndarray,
    sigma: Mapping[float, np.ndarray],
    axes: Mapping[str, AxisSigma],
    hz: float,
    *,
    rungs_ms: Sequence[float],
    cache: HostCurves,
) -> dict[str, Any]:
    """One bin read through the whole ladder: table, poses, null model, verdict.

    ``hz`` is snapped to the nearest analysis-grid bin and the snapped
    ``bin_hz`` is what every number is read at. Pose rows are in capture order,
    so the join to the round's pose facts is the position. ``sigma_by_axis`` is
    published beside the all-pose spread, and an axis the round did not vary
    says ``sampled: false``.
    """
    grid_index = int(np.argmin(np.abs(grid - float(hz))))
    bin_hz = float(grid[grid_index])
    valid = [rung for rung in rungs_ms if _resolution(bin_hz, rung) != "invalid"]
    bin_sigma = {rung: float(sigma[rung][grid_index]) for rung in rungs_ms}
    result: dict[str, Any] = {
        "bin_hz": bin_hz,
        "cycles_by_rung": {_key(r): _cycles(bin_hz, r) for r in rungs_ms},
        "resolution_by_rung": {_key(r): _resolution(bin_hz, r) for r in rungs_ms},
        "sigma_db_by_rung": {_key(r): bin_sigma[r] for r in rungs_ms},
        "sigma_by_axis": {
            axis: _axis_sigma_row(
                family, grid_index, rungs_ms=rungs_ms, valid_rungs_ms=valid
            )
            for axis, family in axes.items()
        },
        "n_valid_rungs": len(valid),
        "valid_rungs_ms": list(valid),
        "poses": [
            {
                "pose_key": read.capture.pose_key,
                "value_db_by_rung": {
                    _key(r): float(read.curves[r][grid_index]) for r in rungs_ms
                },
                "detrended_db_by_rung": {
                    _key(r): float(read.detrended[r][grid_index]) for r in rungs_ms
                },
            }
            for read in reads
        ],
    }
    if len(valid) < 2:
        return _unresolved(result, NULL_INSUFFICIENT_VALID_RUNGS)

    short, long_ = min(valid), max(valid)
    if bin_sigma[short] <= 0.0:
        return _unresolved(result, NULL_DEGENERATE_SHORT_RUNG)

    pair = (short, long_)
    fit = fit_notch(reads, grid, rung_ms=long_, nominal_hz=bin_hz)
    # Fitted at the other end of the ladder too: a centre that walks between
    # the two rungs is a feature the window re-makes, which the depth routes
    # can miss.
    fit_short = fit_notch(reads, grid, rung_ms=short, nominal_hz=bin_hz)
    centre_shift_oct = float(np.log2(fit.centre_hz / fit_short.centre_hz))
    host = reads[0].capture
    hosts = null_model_hosts(host, host_rung_ms=long_)
    host_reads = {
        name: _host_detrended(
            cache,
            name,
            ir,
            host.sample_rate,
            peak_idx=peak,
            grid=grid,
            host_rung_ms=long_,
            rungs_ms=pair,
        )
        for name, (ir, peak) in hosts.items()
    }
    bias_by_host = {
        name: window_bias_db(
            ir,
            host.sample_rate,
            peak_idx=peak,
            grid=grid,
            fit=fit,
            rungs_ms=pair,
            host_detrended_by_rung=host_reads[name],
        )
        for name, (ir, peak) in hosts.items()
    }
    real_ir, real_peak = hosts["real"]
    narrow = window_bias_db(
        real_ir,
        host.sample_rate,
        peak_idx=real_peak,
        grid=grid,
        fit=replace(fit, q=fit.q * NARROW_Q_BRACKET),
        rungs_ms=pair,
        host_detrended_by_rung=host_reads["real"],
    )
    bias = bias_by_host["real"]
    raw_delta = float(
        np.median([read.detrended[long_][grid_index] for read in reads])
        - np.median([read.detrended[short][grid_index] for read in reads])
    )
    bias_delta = bias[long_] - bias[short]
    synthetic = bias_by_host["synthetic"]
    synthetic_delta = synthetic[long_] - synthetic[short]
    corrected_delta = raw_delta - bias_delta
    growth = bin_sigma[long_] / bin_sigma[short]
    sigma_readable = bin_sigma[long_] >= SIGMA_GROWTH_MIN_SIGMA_DB
    reasons = moved_routes(
        sigma_growth_ratio=growth,
        sigma_growth_readable=sigma_readable,
        corrected_delta_db=corrected_delta,
        centre_shift_oct=centre_shift_oct,
    )
    result["sensitivity"] = {
        "shortest_valid_rung_ms": short,
        "longest_valid_rung_ms": long_,
        "sigma_growth_ratio": growth,
        # False below the sigma floor: the ratio is then the captures' own noise.
        "sigma_growth_readable": sigma_readable,
        "raw_delta_db": raw_delta,
        "bias_delta_db": bias_delta,
        "corrected_delta_db": corrected_delta,
        # Disclosure only: the same bias through a bare-impulse host (is the
        # real host still additive at this depth?).
        "bias_delta_synthetic_host_db": synthetic_delta,
        # Disclosure only: a narrower notch of the same depth (what is the
        # fitted width worth?).
        "bias_delta_narrow_q_db": narrow[long_] - narrow[short],
        "centre_shift_oct": centre_shift_oct,
        "centre_hz_by_rung": {
            _key(short): fit_short.centre_hz,
            _key(long_): fit.centre_hz,
        },
        "null_model": {
            "centre_hz": fit.centre_hz,
            "depth_db": fit.depth_db,
            "q": fit.q,
            "per_pose_centre_hz": list(fit.per_pose_centre_hz),
            "per_pose_depth_db": list(fit.per_pose_depth_db),
            "per_pose_q": list(fit.per_pose_q),
            "host_capture_id": host.capture_id,
            "read_db_by_rung": {_key(r): bias[r] for r in pair},
            "synthetic_host_read_db_by_rung": {_key(r): synthetic[r] for r in pair},
        },
    }
    result["sensitivity_null_reason"] = None
    result["window_verdict"] = WINDOW_MOVED if reasons else WINDOW_STABLE
    result["window_verdict_reasons"] = reasons
    return result


def _unresolved(result: dict[str, Any], null_reason: str) -> dict[str, Any]:
    """A bin the ladder could not price, and the input that was missing.

    The verdict sits beside ``sensitivity`` because there is no ``sensitivity``
    block to hold it, and a caller reads one word for every feature.
    """
    result["sensitivity"] = None
    result["sensitivity_null_reason"] = null_reason
    result["window_verdict"] = WINDOW_UNRESOLVED
    result["window_verdict_reasons"] = [null_reason]
    return result


def _band_result(
    reads: Sequence[SweepCurves],
    grid: np.ndarray,
    sigma: Mapping[float, np.ndarray],
    axes: Mapping[str, AxisSigma],
    band: tuple[float, float, float],
    *,
    rungs_ms: Sequence[float],
    cache: HostCurves,
) -> dict[str, Any]:
    lo_hz, hi_hz, tolerance_db = band
    radiated = (
        max(read.capture.radiated_band_hz[0] for read in reads),
        min(read.capture.radiated_band_hz[1] for read in reads),
    )
    graded = intersect_bands((lo_hz, hi_hz), radiated)
    result: dict[str, Any] = {
        "band_hz": [lo_hz, hi_hz],
        "tolerance_db": tolerance_db,
        "graded_band_hz": list(graded) if graded else None,
        "radiated_band_hz": list(radiated),
    }
    if graded is None:
        return _unresolved(result, NULL_BAND_NOT_RADIATED)

    mask = (grid >= graded[0]) & (grid < graded[1])
    if not mask.any():
        # A graded band narrower than one grid step is non-empty as a span and
        # empty as a set of bins. There is nothing to be worst.
        return _unresolved(result, NULL_BAND_BELOW_GRID_RESOLUTION)

    longest = max(rungs_ms)
    median_detrended = np.median(
        np.array([read.detrended[longest] for read in reads]), axis=0
    )
    worst_index = int(np.argmax(np.abs(median_detrended[mask])))
    worst_hz = float(grid[mask][worst_index])

    feature = _feature_result(
        reads, grid, sigma, axes, worst_hz, rungs_ms=rungs_ms, cache=cache
    )
    result["worst_bin_hz"] = feature.pop("bin_hz")
    # The band's deepest feature is not always its most window-divergent one,
    # so the band's mean sigma is published beside the worst bin's (``at_hz``
    # names another bin). The mean pools every graded bin at every rung,
    # including bins under their own resolution floor at short rungs. No ratio:
    # a ratio over hundreds of bins is set by its smallest denominator.
    result["band_mean_sigma_db_by_rung"] = {
        _key(r): float(np.mean(sigma[r][mask])) for r in rungs_ms
    }
    result.update(feature)
    return result


def _key(rung_ms: float) -> str:
    return f"{rung_ms:g}"


#: Kind of spread every sigma here is, in the evidence packet's register
#: (``kind`` + ``of``): the across-pose standard deviation pools real
#: pose-to-pose variation with each capture's measurement noise, so it is
#: :data:`~.feature_classification.UNCERTAINTY_UNSEPARATED`.
_SIGMA_UNSEPARATED: dict[str, dict[str, str]] = {
    "sigma_db_by_rung": {
        "kind": UNCERTAINTY_UNSEPARATED,
        "of": (
            "how far the poses disagree at this bin and rung — the sample "
            "standard deviation (ddof=1) across the normalised per-pose "
            "curves. Its GROWTH across the ladder is the discriminator; its "
            "size alone is not, because an azimuth-only cloud is large and "
            "window-invariant at HF by directivity"
        ),
    },
    "band_mean_sigma_db_by_rung": {
        "kind": UNCERTAINTY_UNSEPARATED,
        "of": (
            "the same spread averaged over every graded bin of a band, "
            "including bins below their own resolution floor at the short "
            "rungs"
        ),
    },
}

#: Shaped like an uncertainty and not one, named rather than left out.
_SIGMA_NOT_AN_UNCERTAINTY: dict[str, str] = {
    "sigma_growth_ratio": (
        "the ratio of the two spreads above at the longest and shortest "
        "resolution-valid rungs — the DISCRIMINATOR this report is built on, "
        "tested against a threshold. It is a signal, not a spread about any "
        "reading, and sigma_growth_readable says whether it was read at all"
    ),
}


def frame_descriptor(rungs_ms: Sequence[float], grid: np.ndarray) -> dict[str, Any]:
    """The frame every number in this report is stated in.

    A sensitivity without its frame is the frame's number, not the room's.
    """
    return {
        "window": {
            "owner": "jasper.audio_measurement.gating.build_gate_window",
            "kind": "rect_head_flat_plateau_half_hann_tail",
            "taper_fraction": TAPER_FRACTION,
            "lead_ms": PHASE_GATE_LEAD_MS,
            "lead_shape": "raised_cosine",
        },
        "rungs_ms": list(rungs_ms),
        "smoothing": {
            "magnitude_fraction": MAGNITUDE_SMOOTH_FRACTION,
            "detrend_fraction": DETREND_FRACTION,
            "kind": "power_mean_fractional_octave",
        },
        "grid": {
            "lo_hz": GRID_LO_HZ,
            "hi_hz": GRID_HI_HZ,
            "fraction": GRID_FRACTION,
            "points": int(grid.size),
        },
        "n_fft": N_FFT,
        "reference": {
            "policy": "one constant per capture, applied to every rung",
            "band_hz": list(REFERENCE_BAND_HZ),
            "rung_ms": REFERENCE_RUNG_MS,
            "statistic": "arithmetic mean of the smoothed dB curve",
            "intersected_with_radiated_band": True,
        },
        "deconvolution": "jasper.audio_measurement.deconv.regularized_deconvolution_full",
        "direct_peak": "integer argmax(|ir|)",
        "centre_search_oct": CENTRE_SEARCH_OCT,
        "resolution_bars_cycles": {
            "invalid_below": RESOLUTION_INVALID_CYCLES,
            "grey_below": RESOLUTION_GREY_CYCLES,
        },
        "uncertainty": {
            # Empty: a pooled spread is neither a random nor a systematic
            # uncertainty.
            "fields": {},
            "unseparated": {
                field: dict(entry)
                for field, entry in sorted(_SIGMA_UNSEPARATED.items())
            },
            "not_uncertainties": dict(sorted(_SIGMA_NOT_AN_UNCERTAINTY.items())),
        },
    }


def _spec_band_of(hz: float) -> list[float] | None:
    """The spec band ``hz`` falls in, on the table's own edge rule."""
    for lo_hz, hi_hz, _tolerance in SPEC_BANDS:
        if lo_hz <= hz < hi_hz:
            return [lo_hz, hi_hz]
    return None


def _feature_at(
    reads: Sequence[SweepCurves],
    grid: np.ndarray,
    sigma: Mapping[float, np.ndarray],
    axes: Mapping[str, AxisSigma],
    hz: float,
    *,
    rungs_ms: Sequence[float],
    cache: HostCurves,
) -> dict[str, Any]:
    result = _feature_result(
        reads, grid, sigma, axes, hz, rungs_ms=rungs_ms, cache=cache
    )
    return {
        "requested_hz": hz,
        "band_hz": _spec_band_of(result["bin_hz"]),
        **result,
    }


def _sigma_map(
    grid: np.ndarray, sigma: Mapping[float, np.ndarray], rungs_ms: Sequence[float]
) -> dict[str, Any]:
    """The whole across-pose sigma surface, so no reader has to re-run this.

    Any bin's growth across any pair of rungs, including pairs ``sensitivity``
    refuses as resolution-invalid, is a subtraction away.
    """
    return {
        "grid_hz": np.round(grid, 3).tolist(),
        "sigma_db_by_rung": {
            _key(rung): np.round(sigma[rung], 3).tolist() for rung in rungs_ms
        },
    }


def _validated(
    rungs_ms: Sequence[float], at_hz: Sequence[float]
) -> tuple[tuple[float, ...], tuple[float, ...]]:
    """The ladder sorted and the requested bins bounds-checked, for any door."""
    rungs = tuple(sorted(float(rung) for rung in rungs_ms))
    if len(rungs) < 2:
        raise ValueError("a gate sweep needs at least two rungs")
    wanted = tuple(float(hz) for hz in at_hz)
    for hz in wanted:
        if not GRID_LO_HZ <= hz <= GRID_HI_HZ:
            raise ValueError(
                f"{hz:g} Hz is outside the analysis grid "
                f"({GRID_LO_HZ:g}-{GRID_HI_HZ:g} Hz)"
            )
    return rungs, wanted


def _prepare(
    captures: Sequence[PoseCapture], rungs_ms: Sequence[float]
) -> tuple[
    np.ndarray,
    tuple[SweepCurves, ...],
    dict[float, np.ndarray],
    dict[str, AxisSigma],
]:
    """The grid, every capture's curves on it, and the across-pose sigmas.

    Both doors go through here so neither grows a window shape, grid or
    normalisation the other lacks.
    """
    identities = {(cap.candidate_id, cap.graph_fingerprint) for cap in captures}
    if len(identities) > 1:
        raise EvidenceUnavailable("gate_sweep_mixed_graphs", {
            "graphs": sorted(identities),
            "action": "Select one candidate/graph, or use windows with an exact capture ID.",
        })
    if len(captures) < 2:
        raise EvidenceUnavailable(
            REFUSE_SINGLE_POSE,
            {
                "captures": [cap.capture_id for cap in captures],
                "note": "across-pose sigma needs at least two poses",
            },
        )
    grid = analysis_grid()
    reads = _read_curves(captures, grid, rungs_ms)
    return (
        grid,
        reads,
        _across_pose_sigma(reads, rungs_ms),
        _axis_sigmas(reads, rungs_ms),
    )


def sweep_features(
    captures: Sequence[PoseCapture],
    *,
    rungs_ms: Sequence[float] = DEFAULT_RUNGS_MS,
    at_hz: Sequence[float],
) -> list[dict[str, Any]]:
    """Named bins read through the ladder, from captures already in memory.

    :func:`sweep_round`'s ``features`` block, same engine. Reads
    ``capture_id``, ``radiated_band_hz``, ``sample_rate``, ``ir`` and
    ``peak_idx`` only (``wav``, ``program_sha256`` and ``phase`` may be
    ``None``). Banked numbers need :func:`frame_descriptor`'s block beside them.

    Raises :class:`EvidenceUnavailable` on fewer than two poses,
    :exc:`ValueError` on an unusable ladder or an off-grid bin.
    """
    rungs, wanted = _validated(rungs_ms, at_hz)
    grid, reads, sigma, axes = _prepare(captures, rungs)
    cache: HostCurves = {}
    return [
        _feature_at(reads, grid, sigma, axes, hz, rungs_ms=rungs, cache=cache)
        for hz in wanted
    ]


def sweep_round(
    round_dir: Path,
    *,
    rungs_ms: Sequence[float] = DEFAULT_RUNGS_MS,
    at_hz: Sequence[float] = (),
    candidate_id: str | None = None,
    graph_fingerprint: str | None = None,
    take_ids: Sequence[str] | None = None,
    role: str = "summed",
) -> dict[str, Any]:
    """Sweep one banked round's gate and report what moved with the window.

    ``at_hz`` names bins the caller cares about (the spec verdict's worst bin,
    typically); each is read as a band's worst bin is and reported under
    ``features``. A selected capture that fails its binding is named under
    ``omitted``.

    Raises :class:`EvidenceUnavailable` naming the missing input.
    """
    rungs, wanted = _validated(rungs_ms, at_hz)
    omitted: list[dict[str, str]] = []
    captures = discover_captures(Path(round_dir), select=lambda doc: (
        (take_ids is None or document_capture_id(doc) in take_ids)
        and (candidate_id is None or str(doc.get("candidate_id") or "") == candidate_id)
        and (graph_fingerprint is None or played_graph_fingerprint(doc) == graph_fingerprint)
    ), role=role, omitted=omitted)
    try:
        grid, reads, sigma, axes = _prepare(captures, rungs)
    except EvidenceUnavailable as exc:
        exc.detail["omitted"] = omitted
        raise
    cache: HostCurves = {}
    return {
        "generated_by": GENERATED_BY,
        "round_dir": str(Path(round_dir)),
        "frame": frame_descriptor(rungs, grid),
        "poses": [
            {
                "candidate_id": read.capture.candidate_id,
                "graph_fingerprint": read.capture.graph_fingerprint,
                "capture_wav_sha256": read.capture.capture_sha256,
                "pose_key": read.capture.pose_key,
                "capture_id": read.capture.capture_id,
                "phase": read.capture.phase,
                "azimuth_deg": read.capture.azimuth_deg,
                "vertical_deg": read.capture.vertical_deg,
                "mark_distance_m": read.capture.mark_distance_m,
                "capture_wav": read.capture.wav.name if read.capture.wav else None,
                "program_sha256_12": read.capture.program_sha256[:12],
                "sample_rate_hz": read.capture.sample_rate,
                "direct_peak_ms": (
                    1000.0 * read.capture.peak_idx / read.capture.sample_rate
                ),
                "reference_const_db": read.reference_const_db,
                "radiated_band_hz": list(read.capture.radiated_band_hz),
            }
            for read in reads
        ],
        "omitted": omitted,
        "ladder": "speaker_spec", "bands": [
            _band_result(reads, grid, sigma, axes, band, rungs_ms=rungs, cache=cache)
            for band in SPEC_BANDS
        ],
        "features": [
            _feature_at(reads, grid, sigma, axes, hz, rungs_ms=rungs, cache=cache)
            for hz in wanted
        ],
        "sigma_map": _sigma_map(grid, sigma, rungs),
    }


def summary_lines(report: Mapping[str, Any]) -> list[str]:
    """One line per swept band and per named bin, for a caller to print.

    Each label carries the bin actually READ (a band's deepest bin; an
    ``at_hz`` request snapped to the grid). Routes print with the verdict.
    """
    labelled: list[tuple[str, Mapping[str, Any]]] = []
    for band in report["bands"]:
        label = f"{band['band_hz'][0]:g}-{band['band_hz'][1]:g} Hz"
        worst_bin_hz = band.get("worst_bin_hz")
        if worst_bin_hz is not None:
            label += f" (worst bin {worst_bin_hz:.1f} Hz)"
        labelled.append((label, band))
    labelled += [
        (f"{feature['requested_hz']:g} Hz (bin {feature['bin_hz']:.1f} Hz)", feature)
        for feature in report["features"]
    ]

    lines = []
    for label, entry in labelled:
        verdict = entry["window_verdict"].upper()
        reasons = ", ".join(entry["window_verdict_reasons"])
        sensitivity = entry["sensitivity"]
        if sensitivity is None:
            lines.append(f"{label} {verdict} (no sensitivity: {reasons})")
            continue
        lines.append(
            f"{label} {verdict} sigma x{sensitivity['sigma_growth_ratio']:.2f}, "
            f"window {sensitivity['corrected_delta_db']:+.2f} dB"
            + (f" ({reasons})" if reasons else "")
        )
    return lines
