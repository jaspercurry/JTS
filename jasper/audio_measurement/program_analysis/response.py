# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Per-driver gated response, tweeter/woofer alignment and the crossover candidate."""

from __future__ import annotations

import math
from typing import Any, Mapping, TYPE_CHECKING

import numpy as np

from jasper.audio_measurement import deconv, gating, snr_policy
from jasper.audio_measurement.alignment import _bandlimit
from jasper.audio_measurement.evidence_grid import evidence_bins
from jasper.audio_measurement.excitation import DECONV_PRE_GUARD_S
from jasper.audio_measurement.comparison_bands import (
    branch_snr_band_hz,
    OVERLAP_OCTAVE_RATIO,
)
from jasper.audio_measurement.program import (
    DEFAULT_VERIFY_TAIL_S,
    ProgramSegment,
    segment_stimulus,
)
from jasper.audio_measurement.quality_model import DRIVER
from jasper.audio_measurement.recorded_impulse import kept_end
from jasper.platform.driver_gain import DRIVER_TRIM_MIN_DB
from .model import (
    DRIVER_SNR_ALIGNMENT_KEY,
    DriverResponse,
    RecordedImpulse,
    IR_POST_MS,
    IR_PRE_MS,
    MeasurementGeometry,
    RIPPLE_TRIM_FLAT_MINIMUM_EPSILON_DB,
    RIPPLE_TRIM_MAX_DB,
    RIPPLE_TRIM_SEARCH_STEP_DB,
    RIPPLE_TRIM_SEARCH_WINDOW_DB,
    SEGMENT_SEARCH_S,
)
from .signals import _above_modal_tails_hz, _band_average_db, _complex_tf

if TYPE_CHECKING:
    from jasper.audio_measurement.calibration import CalibrationCurve


def deconvolve_window(
    capture: np.ndarray,
    segment: ProgramSegment,
    anchor: int,
    sample_rate: int,
    *,
    epsilon: float = 0.0,
    pre_guard_s: float = DECONV_PRE_GUARD_S,
    tail_s: float = DEFAULT_VERIFY_TAIL_S,
) -> tuple[np.ndarray, int]:
    """Deconvolve one sweep → ``(full_ir, pre_guard_samples)``.

    The window starts ``pre_guard_samples`` before ``anchor`` (the scheduled
    capture position ``global_offset + start``), so it fully contains the sweep
    even though the global offset folds in the first driver's small acoustic
    delay. With a shared anchor + pre-guard across drivers, each deconvolved IR's
    direct peak lands at ``pre_guard_samples`` ± the relative delay.

    ``epsilon`` divides the measured clock drift out (design §3.1): the captured
    sweep is stretched by ``(1+ε)``, so the reference is resampled to match
    before inversion — keeping the deconvolution sharp (and the delay estimate
    accurate) under drift instead of smearing the IR.
    """
    stim = segment_stimulus(segment)
    if epsilon != 0.0:
        from scipy.signal import resample

        stretched_len = int(round(stim.size * (1.0 + epsilon)))
        if stretched_len > 0:
            stim = resample(np.asarray(stim, dtype=np.float64), stretched_len)
    pre = int(round(pre_guard_s * sample_rate))
    tail = int(round(tail_s * sample_rate))
    window_start = anchor - pre
    lo = max(0, window_start)
    pre_effective = anchor - lo  # shrinks if the window clamps at the capture head
    hi = min(capture.size, anchor + segment.n_samples + tail)
    window = np.asarray(capture[lo:hi], dtype=np.float64)
    if window.size < stim.size:
        raise ValueError(f"deconvolution window for {segment.segment_id!r} too short")
    full_ir = deconv.regularized_deconvolution_full(
        window, np.asarray(stim, dtype=np.float64), sample_rate
    )
    return full_ir, pre_effective


def recorded_impulse(
    full_ir: np.ndarray,
    origin_index: int,
    segment: ProgramSegment,
    sample_rate: int,
    *,
    clock_shift_samples: float = 0.0,
) -> RecordedImpulse:
    """The part of one deconvolved sweep a later reader can use.

    Kept through :data:`DEFAULT_VERIFY_TAIL_S` past the sweep's scheduled start,
    which its direct peak follows by milliseconds: the recording ends that long
    after the sweep, so the highest frequencies hold no decay beyond it. The
    schedule, not the loudest sample, bounds it, so a capture of noise keeps
    no more. Everything before the start is kept, the deconvolution pre-guard
    included, as the noise a reader measures the peak against.
    """
    samples = np.asarray(full_ir[:kept_end(origin_index, full_ir.size, sample_rate)], dtype=np.float32)
    return RecordedImpulse(
        samples=samples,
        sample_rate_hz=int(sample_rate),
        origin_index=int(origin_index),
        segment_id=segment.segment_id,
        clock_shift_samples=float(clock_shift_samples),
    )


def _sweep_over_ambient_db(
    full_ir: np.ndarray, origin_index: int, segment: ProgramSegment, ambient: np.ndarray, sample_rate: int,
) -> float | None:
    """dB by which one deconvolved sweep's peak within :data:`SEGMENT_SEARCH_S` of its
    scheduled start clears the loudest sample, over the span :func:`recorded_impulse`
    keeps, of the take's ambient window repeated to the same length and deconvolved the
    same way (#5672). Read above :data:`WITNESS_BAND_FLOOR_HZ` where the sweep reaches
    past it: below it, the floor a take hears after its pilots can sit well above the
    floor of its ambient window. Not ``impulse_shape``'s peak-to-noise (ADR-0355): its noise
    is the 40 ms before an onset that noise alone can place, and this needs a scheduled silence.
    """
    tail = round(DEFAULT_VERIFY_TAIL_S * sample_rate)
    room, _ = deconvolve_window(np.resize(ambient, origin_index + segment.n_samples + tail),
                                 segment, origin_index, sample_rate)
    band = _above_modal_tails_hz(segment)
    if band is not None:
        full_ir, room = (_bandlimit(ir, sample_rate, *band) for ir in (full_ir, room))
    search = round(SEGMENT_SEARCH_S * sample_rate)
    peak = float(np.max(np.abs(full_ir[max(0, origin_index - search):origin_index + search + 1])))
    floor = float(np.max(np.abs(room[:kept_end(origin_index, room.size, sample_rate)])))
    return 20.0 * math.log10(peak / floor) if peak > 0 and floor > 0 else None


def _gate_floor_hz(fragment: Mapping[str, Any]) -> float | None:
    """Validity floor from a gate fragment, or ``None`` when ungateable.

    Shared by every caller that windows an IR through
    :func:`gating.gate_impulse_response`: ``floor_source is None`` means the
    IR was never gated (silent/NaN capture, no room to search), so the
    fragment's ``f_valid_floor_hz`` key is not a real floor even though it's
    present — mirrors :mod:`gating`'s own ``applied`` rule.
    """
    if fragment.get("floor_source") is None:
        return None
    floor = fragment.get("f_valid_floor_hz")
    return float(floor) if isinstance(floor, (int, float)) else None


def _radiated_band_hz(segment: Any) -> tuple[float, float] | None:
    """The band a sweep segment actually drove, or ``None`` for a segment that
    declares no sweep bounds, so no reader works over a made-up band."""
    lo, hi = getattr(segment, "f1_hz", None), getattr(segment, "f2_hz", None)
    if not isinstance(lo, (int, float)) or not isinstance(hi, (int, float)):
        return None
    lo, hi = float(lo), float(hi)
    if not (math.isfinite(lo) and math.isfinite(hi)) or lo >= hi:
        return None
    return lo, hi


def _raw_sweep_segment(
    capture: np.ndarray, segment: ProgramSegment, anchor: int,
) -> np.ndarray:
    """The raw captured samples of one sweep segment, at the SAME schedule
    anchor :func:`deconvolve_window` uses.

    Deliberately the scheduled window rather than the located one: the SNR
    verdict describes the response this anchor produced, so a level read
    somewhere else would be describing a different capture. Clamped to the
    capture, so a short recording yields a short (or empty) segment instead
    of raising — the SNR verdict is diagnostic, and the locator is what
    fails a truncated capture.

    The ``max(lo, ...)`` in the stop is load-bearing: without it, an ``anchor``
    far enough before the capture that ``anchor + n_samples`` lands in
    ``(-capture.size, 0)`` gives a NEGATIVE stop, which numpy reads as an
    offset from the END — so the function would return a non-empty slice of
    some other part of the recording and the SNR verdict would state a
    confident number about audio this sweep never played. No production caller
    reaches that (every anchor is ``global_offset + segment.start_sample``,
    both non-negative), so this guards the contract rather than a live path.
    """
    lo = max(0, anchor)
    hi = min(capture.size, max(lo, anchor + segment.n_samples))
    return np.asarray(capture[lo:hi], dtype=np.float64)


def _driver_snr_block(
    *,
    ambient_report: Mapping[str, Any] | None,
    fc_hz: float | None,
    freqs: np.ndarray,
    mag_db: np.ndarray,
    capture_segment: np.ndarray | None,
    sample_rate: int,
    radiated_band_hz: tuple[float, float] | None,
    alignment_band_hz: tuple[float, float] | None = None,
) -> dict[str, Any] | None:
    """The per-driver magnitude SNR verdict, read in ONE domain.

    Both sides of an SNR subtraction must be the same quantity: a
    ``"deconvolved"`` noise report pairs with deconvolved transfer-function
    levels; a ``"raw"`` report (every report a v2 CHECK hands forward)
    pairs with the RAW captured sweep's band levels. This matches
    :func:`_solve_role_gain`'s own RAW-domain aim, so a raw-with-raw verdict
    reads back the exact quantity the solve targeted. Mixing domains is
    unsafe: on synthetic fixtures a MEASURE played 20 dB quieter reported
    the SAME worst-band SNR in the cross-domain reading (deconvolution
    cancels drive level, the room's dBFS floor does not) while the
    same-domain reading fell the full 20 dB.

    ``window="rectangular"`` because a sweep is non-stationary (a Hann
    window re-weights by WHEN frequencies occur); the padded-capture
    duty-cycle offset that makes rectangular unsafe elsewhere is zero here
    since :func:`_raw_sweep_segment` hands exactly ``segment.n_samples``.

    ``radiated_band_hz`` scopes the verdict to the band this branch's
    stimulus actually drove (:func:`~..comparison_bands.branch_snr_band_hz`).
    Fails closed: a raw report with no captured segment, or a branch with
    no corner/radiated band, produces no verdict at all. A present-but-degenerate
    segment instead yields ``verdict: "unknown"`` with an empty band list —
    absent means "no evidence offered", unknown means "evidence was
    unusable".
    """
    if ambient_report is None:
        return None
    relevant_hz = branch_snr_band_hz(fc_hz, radiated_band_hz)
    if relevant_hz is None:
        return None
    noise_domain, noise_bands = snr_policy.unwrap_noise_report(ambient_report)
    if noise_domain == "deconvolved":
        capture_bands = snr_policy.magnitude_band_levels(freqs, mag_db)
        band_method = "deconvolved_band_difference"
    elif capture_segment is not None:
        capture_bands = snr_policy.band_levels_dbfs(
            capture_segment,
            sample_rate,
            snr_policy.CROSSOVER_SNR_BANDS_HZ,
            window="rectangular",
        )
        band_method = "fft_band_power_difference"
    else:
        return None
    block = snr_policy.band_snr_verdicts(
        decision_class=snr_policy.DECISION_CLASS_MAGNITUDE,
        capture_bands=capture_bands,
        noise_bands=noise_bands,
        noise_floor_dbfs_scalar=None,
        relevant_hz=relevant_hz,
        model=DRIVER,
        band_method=band_method,
        ladder="crossover_snr",
    )
    # TWO decision classes off ONE set of measurements: the magnitude
    # verdict above grades ok/reduced/insufficient around 25/20 dB; a
    # POLARITY/DELAY decision is held to the stricter 35 dB
    # `DRIVER.alignment_snr_ok_db` (no reduced rung) — reusing the magnitude
    # verdict would ship an unrefused polarity read off an unusable capture.
    block[DRIVER_SNR_ALIGNMENT_KEY] = snr_policy.band_snr_verdicts(
        decision_class=snr_policy.DECISION_CLASS_ALIGNMENT,
        capture_bands=capture_bands,
        noise_bands=noise_bands,
        noise_floor_dbfs_scalar=None,
        relevant_hz=alignment_band_hz or relevant_hz,
        model=DRIVER,
        band_method=band_method,
        ladder="crossover_snr",
    )
    return block


def driver_response(
    role: str,
    full_ir: np.ndarray,
    sample_rate: int,
    *,
    calibration: "CalibrationCurve | None",
    ambient_report: Mapping[str, Any] | None,
    fc_hz: float | None,
    n_fft: int,
    radiated_band_hz: tuple[float, float] | None = None,
    capture_segment: np.ndarray | None = None,
    geometry: MeasurementGeometry = MeasurementGeometry(),
    preserve_timing: bool = False,
    alignment_band_hz: tuple[float, float] | None = None,
) -> DriverResponse:
    """One role's gated, calibrated response plus its gating block.

    ``geometry.gate_exempt_reason`` keeps the room in: the response is the
    arrival window ungated, with :func:`gating.exempt_gating_block` saying why
    and no validity floor claimed (a seat take, ADR-0260; a near-field one,
    ADR-0360). Otherwise the gate ends at ``geometry.declared_first_bounce_s``
    (:func:`gating.search_bound_ms`), and the response also
    carries that arrival read ungated, on the banked grid, as ``ungated_tf``
    (ADR-0383 §2). The SNR verdict grades the gated response only.

    ``radiated_band_hz`` is the band this capture's excitation actually drove —
    the caller's segment sweep bounds. :func:`_driver_snr_block` scopes the
    capture-SNR verdict to it, so a row this stimulus deliberately left empty
    cannot veto it (:func:`branch_snr_band_hz`).

    ``capture_segment`` is the RAW captured samples of this role's sweep —
    the signal side of the SNR verdict whenever the noise report is a raw
    one. See :func:`_driver_snr_block` for why the verdict cannot be built
    from ``full_ir`` in that case.
    """
    exempt = geometry.gate_exempt_reason
    peak_idx = int(np.argmax(np.abs(full_ir)))

    def arrival(post_arrival_ms: float) -> tuple[tuple[int, int], np.ndarray]:
        window = deconv.direct_arrival_window(
            full_ir, sample_rate, direct_peak_idx=peak_idx,
            pre_arrival_ms=IR_PRE_MS, post_arrival_ms=post_arrival_ms,
        )
        return window, deconv.apply_arrival_window(full_ir, window)

    window, ir = arrival(1000 * DEFAULT_VERIFY_TAIL_S if exempt is not None else IR_POST_MS)
    if exempt is not None:
        gated_ir = ir
        gating_block = gating.exempt_gating_block(ir, sample_rate, reason=exempt)
        validity_floor_hz = None
    else:
        gated_ir, fragment = gating.gate_impulse_response(
            ir, sample_rate, declared_first_bounce_s=geometry.declared_first_bounce_s,
        )
        gating_block = {
            "applied": fragment["floor_source"] is not None,
            "exempt_reason": None,
            **fragment,
        }
        validity_floor_hz = _gate_floor_hz(fragment)

    freqs, H = _complex_tf(gated_ir, sample_rate, n_fft=n_fft, calibration=calibration)
    shift = np.exp(-2j * np.pi * freqs * window[0] / sample_rate) if preserve_timing else None
    if shift is not None:
        H = H * shift
    ungated_tf = None
    if exempt is None:
        # Only the banked grid's bins are kept: a full spectrum per response
        # costs a Pi tens of MB per take (ADR-0226).
        bins = evidence_bins(freqs)
        ungated_tf = _complex_tf(arrival(1000 * DEFAULT_VERIFY_TAIL_S)[1], sample_rate,
                                 n_fft=n_fft, calibration=calibration, bins=bins)[1]
        if shift is not None:
            # Both windows open at the same sample, so one shift re-times both.
            ungated_tf = ungated_tf * shift[bins]
    mag_db = 20.0 * np.log10(np.maximum(np.abs(H), 1e-12))

    snr_block = _driver_snr_block(
        ambient_report=ambient_report, alignment_band_hz=alignment_band_hz,
        fc_hz=fc_hz,
        freqs=freqs,
        mag_db=mag_db,
        capture_segment=capture_segment,
        sample_rate=sample_rate,
        radiated_band_hz=radiated_band_hz,
    )
    return DriverResponse(
        role=role,
        freqs_hz=freqs,
        magnitude_db=mag_db,
        complex_tf=H,
        gating=gating_block,
        snr=snr_block,
        validity_floor_hz=validity_floor_hz,
        ungated_tf=ungated_tf,
    )


def _aligned_branch_tf(
    full_ir: np.ndarray,
    sample_rate: int,
    n_fft: int,
    *,
    calibration: "CalibrationCurve | None",
    declared_first_bounce_s: float | None = None,
):
    """Delay-referenced, gating-consistent complex TF for the sum prediction.

    :func:`deconv.direct_arrival_window` places each branch's direct peak at
    the same fixed offset inside the window (bulk delay removed) without a
    circular roll, which would inject a spurious echo. The windowed IR then
    runs through the SAME gate :func:`driver_response`
    applies — a fixed window alone bakes a room reflection into the
    predicted sum that VERIFY's measured sum has already gated out (traced
    once to a 15 cm desk-bounce producing a spurious ~1125 Hz null).
    """
    peak_idx = int(np.argmax(np.abs(full_ir)))
    window = deconv.direct_arrival_window(
        full_ir, sample_rate, direct_peak_idx=peak_idx,
        pre_arrival_ms=IR_PRE_MS, post_arrival_ms=IR_POST_MS,
    )
    ir = deconv.apply_arrival_window(full_ir, window)
    gated_ir, fragment = gating.gate_impulse_response(
        ir, sample_rate, declared_first_bounce_s=declared_first_bounce_s,
    )
    freqs, H = _complex_tf(gated_ir, sample_rate, n_fft=n_fft, calibration=calibration)
    return freqs, H, fragment


def predicted_branch_sum(
    W: np.ndarray,
    T: np.ndarray,
    trim_w_db: float,
    trim_t_db: float,
    sign: int,
    *,
    freqs_hz: np.ndarray | None = None,
    residual_delay_us: float = 0.0,
) -> np.ndarray:
    """Return the complex branch sum in the argmax-referenced frame.

    ``_aligned_branch_tf`` independently references both direct peaks, so a
    physical applied delay must enter here only as the *residual* relative
    to that frame — passing the full applied delay would count the
    measured peak gap twice. Callers compute the residual via the ONE
    owner, :func:`summed_model_residual_delay_us`. Public because the v2
    session reuses this for its LINEARIZED-branch VERIFY prediction.
    """
    g_w = 10.0 ** (trim_w_db / 20.0)
    g_t = 10.0 ** (trim_t_db / 20.0)
    tweeter = T * g_t
    if freqs_hz is not None and residual_delay_us != 0.0:
        tweeter = tweeter * np.exp(
            -1j * 2.0 * np.pi * np.asarray(freqs_hz) * residual_delay_us * 1e-6
        )
    return W * g_w + sign * tweeter


def summed_model_residual_delay_us(
    anchor_delay_us: float | None, applied_delay_us: float
) -> float:
    """The ONE derivation of :func:`predicted_branch_sum`'s ``residual_delay_us``.

    ``(D_t - D_w) + applied_signed_delay``, expressed via the aligner's two
    numbers: ``-anchor_delay_us`` IS ``(D_t - D_w)``, so the residual is
    ``applied - anchor``, exactly ``0.0`` at the bare anchor.
    :func:`_aligned_branch_tf` already references each branch to its own
    direct peak, so phasing by the FULL applied delay would count the
    measured peak gap twice and inject a deep comb into the predicted sum.

    ``anchor_delay_us`` is ``None`` when the aligner refused the estimate
    (no trustworthy argmax-frame reference). That returns ``0.0``: the model keeps the independently-aligned frame
    rather than fabricate a comb the emitted graph need not have — this
    feeds VERIFY's tracking reference and prediction gate, so a speaker
    that really combs still fails honestly on the absolute claim.
    """
    if anchor_delay_us is None:
        return 0.0
    return float(applied_delay_us) - float(anchor_delay_us)


def half_period_us(fc_hz: float) -> float:
    """Half of one period at ``fc_hz``, in microseconds. ONE spelling.

    The radius of the comb lobe a crossover corner owns, and therefore the
    delay-ambiguity budget: two delays further apart than this put the
    summation on adjacent lobes. Shared by the timing commit's
    ``left_anchor_lobe`` tripwire and
    :func:`jasper.active_speaker.crossover_v2.alignment_prescription.read_alignment_prescription`'s
    bound. ``fc_hz`` must be positive and finite; callers guard first.
    """
    return 0.5e6 / float(fc_hz)


def _ripple_db(freqs: np.ndarray, magnitude: np.ndarray, lo: float, hi: float) -> float:
    mask = (freqs >= lo) & (freqs <= hi)
    if not np.any(mask):
        return float("inf")
    band = magnitude[mask]
    band_db = 20.0 * np.log10(np.maximum(np.abs(band), 1e-12))
    return float(np.max(band_db) - np.min(band_db))


def polarity_label(polarity_sign: int) -> str:
    """``+1 -> "normal"``, ``-1 -> "inverted"``. The ONE spelling of the map."""
    return "normal" if polarity_sign >= 0 else "inverted"


def polarity_sign_of(polarity: str) -> int:
    """Inverse of :func:`polarity_label`; anything but ``"inverted"`` is ``+1``."""
    return -1 if polarity == "inverted" else 1


def branch_level_bands_hz(
    fc_hz: float,
    *,
    woofer_span_hz: tuple[float, float] | None = None,
    tweeter_span_hz: tuple[float, float] | None = None,
) -> tuple[tuple[float, float], tuple[float, float]]:
    """``((woofer_lo, woofer_hi), (tweeter_lo, tweeter_hi))`` — the two
    log-symmetric half-bands the level match reads, one per branch.

    Each ``*_span_hz`` is that branch's OWN validity span (excited band,
    narrowed by any reflection-gate floor), never the shared overlap — a
    branch is read only where it played. Returns ``[Fc/rho, Fc]`` (woofer)
    and ``[Fc, Fc*rho]`` (tweeter) with the largest ``rho <=
    OVERLAP_OCTAVE_RATIO`` fitting inside BOTH spans. Both inner edges are
    load-bearing (halves meet AT Fc): a span that does not reach Fc raises,
    through the same ``internal_error`` seam as an unanalysable capture,
    never a guessed trim.

    SSOT for the band pair: :func:`solve_branch_trims` computes the levels
    and ``_build_candidate`` discloses the bands from this one derivation.
    """
    w_lo_bound, w_hi_bound = (
        woofer_span_hz
        if woofer_span_hz is not None
        else (fc_hz / OVERLAP_OCTAVE_RATIO, fc_hz)
    )
    t_lo_bound, t_hi_bound = (
        tweeter_span_hz
        if tweeter_span_hz is not None
        else (fc_hz, fc_hz * OVERLAP_OCTAVE_RATIO)
    )
    if not (w_lo_bound < fc_hz <= w_hi_bound):
        raise ValueError(
            f"woofer span [{w_lo_bound}, {w_hi_bound}] does not reach Fc={fc_hz}"
        )
    if not (t_lo_bound <= fc_hz < t_hi_bound):
        raise ValueError(
            f"tweeter span [{t_lo_bound}, {t_hi_bound}] does not reach Fc={fc_hz}"
        )
    # ratio > 1 is guaranteed by the two checks above (both quotients exceed 1).
    ratio = min(OVERLAP_OCTAVE_RATIO, fc_hz / w_lo_bound, t_hi_bound / fc_hz)
    return (fc_hz / ratio, fc_hz), (fc_hz, fc_hz * ratio)


def solve_branch_trims(
    freqs: np.ndarray,
    W: np.ndarray,
    T: np.ndarray,
    fc_hz: float,
    *,
    woofer_span_hz: tuple[float, float] | None = None,
    tweeter_span_hz: tuple[float, float] | None = None,
) -> tuple[float, float, float, float]:
    """Level-match trims: each branch read on ITS OWN side of Fc.

    THIS IS THE LEVEL FACT: "level-matched" means matched acoustic output
    through the HANDOVER REGION — after the target filters, the two driver
    traces are equal at Fc and each sits -6 dB against the summed target
    (the Linkwitz-Riley unity condition). The linear-frequency power mean
    over the mirrored +/-1-octave halves IS that consensus statistic —
    NOT passband-average sensitivity.

    Two constraints on the statistic: with LR4 the level-error sensitivity
    concentrates AT Fc, so +/-1-octave is right; and where woofer/horn
    directivity mismatch, no single correct level exists, so the axis
    levels were read on is stated (``active_speaker.profile.LEVEL_MATCH_AXIS``).

    Each ``*_span_hz`` is that branch's own validity span (default Fc +/- 1
    octave), turned into mirrored halves by :func:`branch_level_bands_hz` —
    never the shared both-branches-excited overlap, which on a 2-way whose
    tweeter starts AT Fc measures skirt depth (an ideal LR4 pair reads
    +10.59 dB instead of 0) or dilutes the mean with never-excited noise if
    widened back to nominal. Reading each branch on its own side removes
    both problems, leaving a KNOWN +0.54 dB linear-vs-log-frequency-bin
    systematic at rho=2 (shrinking with rho), left uncorrected so it does
    not stack with the 10-13 dB this frame already moves.

    Public as the level match's SSOT — the v2 session and contract tests
    import it.
    """
    (w_lo, w_hi), (t_lo, t_hi) = branch_level_bands_hz(
        fc_hz, woofer_span_hz=woofer_span_hz, tweeter_span_hz=tweeter_span_hz,
    )
    level_w = _band_average_db(
        freqs, 20.0 * np.log10(np.maximum(np.abs(W), 1e-12)), w_lo, w_hi
    )
    level_t = _band_average_db(
        freqs, 20.0 * np.log10(np.maximum(np.abs(T), 1e-12)), t_lo, t_hi
    )
    target = min(level_w, level_t)  # attenuate the louder branch
    return target - level_w, target - level_t, level_w, level_t


def ripple_at_trim(
    freqs: np.ndarray,
    w_tf: np.ndarray,
    t_tf: np.ndarray,
    *,
    lo_hz: float,
    hi_hz: float,
    trim_w_db: float,
    trim_t_db: float,
    sign: int,
) -> float:
    """The summed pair's ripple (max-min dB) over ``[lo_hz, hi_hz]`` at ONE trim.

    The shared computation behind the trim-rejection telemetry PAIR:
    :func:`solve_ripple_optimal_trim` evaluates every scanned candidate
    through it, and the linearization planner calls it once more at the
    ANCHORED trim, so the two logged ripples differ in exactly one
    variable. No delay term: this is the zero-residual frame the
    scan optimizes in. ``inf`` when the band holds no bins.
    """
    return _ripple_db(
        freqs,
        predicted_branch_sum(
            w_tf, t_tf, float(trim_w_db), float(trim_t_db), int(sign),
        ),
        float(lo_hz),
        float(hi_hz),
    )


def solve_ripple_optimal_trim(
    freqs: np.ndarray,
    w_tf: np.ndarray,
    t_tf: np.ndarray,
    fc_hz: float,
    *,
    lo_hz: float | None = None,
    hi_hz: float | None = None,
    seed_trim_db: float,
    trim_w_db: float = 0.0,
    sign: int,
    window_db: float = RIPPLE_TRIM_SEARCH_WINDOW_DB,
    step_db: float = RIPPLE_TRIM_SEARCH_STEP_DB,
    flat_minimum_epsilon_db: float = RIPPLE_TRIM_FLAT_MINIMUM_EPSILON_DB,
) -> tuple[float, float, float]:
    """Ripple-minimizing tweeter trim, scanned around the band-average seed
    and regularized toward that seed on a flat minimum.

    A flatness POLISH on an already-correct level (``_build_candidate``
    runs it only where the band straddles Fc). The woofer trim
    (``trim_w_db``) is held FIXED at 0.0 by default — ripple depends only
    on RELATIVE gain, so scanning one side explores the full space.

    Search window: ``seed_trim_db +/- window_db`` at ``step_db`` steps
    (default +/-10 dB / 0.1 dB), clamped to
    [:data:`DRIVER_TRIM_MIN_DB`, :data:`RIPPLE_TRIM_MAX_DB`] so the scan
    never evaluates an unphysical candidate.

    Selection is flat-minimum-regularized: among candidates within
    ``flat_minimum_epsilon_db`` of the global minimum, the one closest to
    the seed wins — trading inaudible flatness for session-to-session
    repeatability on a shallow bowl.

    Returns ``(trim_t_db, ripple_db, seed_trim_db)``. ``lo_hz``/``hi_hz``
    default to Fc +/- 1 octave; every caller passes its own gating-clamped
    band explicitly.
    """
    lo = lo_hz if lo_hz is not None else fc_hz / OVERLAP_OCTAVE_RATIO
    hi = hi_hz if hi_hz is not None else fc_hz * OVERLAP_OCTAVE_RATIO
    band = (freqs >= lo) & (freqs <= hi)
    if not np.any(band):
        raise ValueError("overlap band has no frequency bins")
    freqs_band = freqs[band]
    w_band = w_tf[band]
    t_band = t_tf[band]

    n_steps = int(round(window_db / step_db))
    raw_candidates = [seed_trim_db + i * step_db for i in range(-n_steps, n_steps + 1)]
    candidate_trims = [
        trim for trim in raw_candidates if DRIVER_TRIM_MIN_DB <= trim <= RIPPLE_TRIM_MAX_DB
    ]
    if not candidate_trims:
        # No physically valid value in the seed's own window: clamp the seed itself.
        candidate_trims = [min(max(seed_trim_db, DRIVER_TRIM_MIN_DB), RIPPLE_TRIM_MAX_DB)]
    ripples_db = [
        ripple_at_trim(
            freqs_band,
            w_band,
            t_band,
            lo_hz=lo,
            hi_hz=hi,
            trim_w_db=trim_w_db,
            trim_t_db=candidate_trim,
            sign=sign,
        )
        for candidate_trim in candidate_trims
    ]

    min_ripple = min(ripples_db)
    best_trim = seed_trim_db
    best_ripple = min_ripple
    best_distance = math.inf
    for candidate_trim, ripple in zip(candidate_trims, ripples_db):
        # Flat-minimum regularization: closest-to-seed within epsilon of the
        # global minimum (see docstring); a sharp minimum has only one such candidate.
        if ripple > min_ripple + flat_minimum_epsilon_db:
            continue
        distance = abs(candidate_trim - seed_trim_db)
        if distance < best_distance:
            best_distance = distance
            best_trim = candidate_trim
            best_ripple = ripple
    return best_trim, best_ripple, seed_trim_db


def n_fft_for(*irs: np.ndarray) -> int:
    longest = max(ir.size for ir in irs)
    return max(8192, 1 << (max(longest, 1) - 1).bit_length())
