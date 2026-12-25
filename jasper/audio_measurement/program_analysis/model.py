# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Tuning constants and the result records of a program-capture analysis."""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

import numpy as np

from jasper.audio_measurement.frame_ledger import FrameLedger, LOST_AT_CAPTURE_OVERRUN
from jasper.audio_measurement.level import LevelReading
from jasper.audio_measurement.null_walk import DEFAULT_SOUND_SPEED_M_S
from jasper.audio_measurement.quality_model import DRIVER, TRUST_UNAVAILABLE
from jasper.audio_measurement.recorded_impulse import RecordedImpulse


# ``__package__``, not ``__name__``: every submodule logs under the one name that
# caplog filters cite.
logger = logging.getLogger(__package__)

# --- locator / drift / alignment tuning ---
# Per-segment search half-window, s, around the drift-free scheduled offset:
# a few-hundred-ppm drift over a ~25 s program is ≈6 ms, plus acoustic delay.
SEGMENT_SEARCH_S = 0.030
# A stuck recording is truncated to program duration + this margin (1 GB Pi;
# mirrors deconv.cap_capture_length) before any full-rate FFT runs.
CAPTURE_BOUND_MARGIN_S = 10.0
# Downsampled rate for the global-offset locate: keeps the whole-capture correlation
# from allocating hundreds of MB.
LOCATOR_RATE_HZ = 16_000
# Room modal tails below ~200 Hz put tall competitors inside the ±30 ms
# search window; the witness only needs to prove the timeline.
WITNESS_BAND_FLOOR_HZ = 200.0
# Clip run: consecutive samples at/above full scale (threshold owned by quality_model).
CLIP_RUN_SAMPLES = 3
CLIP_ABS_THRESHOLD = DRIVER.clip_abs_threshold
DBFS_FLOOR = DRIVER.dbfs_floor
ILL_CONDITIONED_PROTECTION_DEEMBEDDING = "ill_conditioned_protection_deembedding"
# Conditioning floor on the emitted protection `P`, dB: below it, dividing it
# out amplifies noise faster than it recovers signal.
CONFIGURED_PATH_PROTECTION_FLOOR_DB: float = -12.0


class ConfiguredPathConditioningError(ValueError):
    slug = ILL_CONDITIONED_PROTECTION_DEEMBEDDING

    def __init__(self, detail: str, *, protection_floor: bool = False) -> None:
        self.protection_floor = protection_floor
        super().__init__(f"{self.slug}: {detail}")


# Max disagreement between drift baselines, samples-equivalent:
# measured floor of `drift._separations` over a 28-capture corpus is
# 0.04-0.30 samples; a +4-sample insertion rejects, +2 passes.
GLITCH_RESIDUAL_SAMPLES = 1.5
MAX_DRIFT_PPM = 500.0

# Confidence floor for VERIFY summed sweeps, drift step fits, and anchor witnesses;
# also routes a failed sweep schedule to locate failure instead of a glitch retry.
SWEEP_LOCATE_CONFIDENCE_FLOOR = 0.3

# A level probe's burst is heard at its anchor when its best match within SEGMENT_SEARCH_S
# of it stands this many times over its best match BURST_FAR_LAGS_S (s) away, above the
# room's modal tails; ADR-0442 holds the measured margins.
BURST_PRESENCE_RATIO = 3.0
BURST_FAR_LAGS_S = (0.1, 0.5)

# How many TIMES more present the winning anchor hypothesis's evidence must be than its
# runner-up's before `_resolve_anchor` calls it RESOLVED. Cannot-discriminate readings
# measure 1.07-12.4 (CHECK's twin 3.5). The witness alone separated 42-505x on 70 resolved
# jts3 VERIFY takes at 1 m but 22-49x at seats (#5632), so a twin-free near-tie also
# scores the anchor pair.
ANCHOR_DISCRIMINATION_RATIO = 50.0

# Max residual, ms, between a located sweep and its scheduled slot:
# measured glitches at -25..-28 ms vs clean captures at <=1.5 ms.
SWEEP_SCHEDULE_RESIDUAL_CEILING_MS = 5.0

# "No located sweeps were trustworthy enough to fit a step", distinct from 0.0
# ("confidently no step"); a str so it cannot be mistaken for a vanishingly small step.
DISCONTINUITY_UNRESOLVED = "unresolved"

# --- VERIFY capture integrity ---
# Checks without enough captured evidence report `not_evaluated`, never a pass.
INTEGRITY_PASS = "pass"
INTEGRITY_FAIL = "fail"
INTEGRITY_NOT_EVALUATED = "not_evaluated"

INTEGRITY_CHECK_CAPTURE_OVERRUN = LOST_AT_CAPTURE_OVERRUN
INTEGRITY_CHECK_SWEEP_HEARD = "summed_sweep_heard"
INTEGRITY_CHECK_SWEEP_SCHEDULE = "summed_sweep_schedule"
INTEGRITY_CHECK_CLIPPED_RUN = "clipped_run"

_INTEGRITY_NO_SUMMED_SWEEP = "no summed sweep located in this capture"
_INTEGRITY_NO_STIMULUS = "no stimulus segment located in this capture"
_INTEGRITY_NO_CAPTURE_REPORT = "the recorder reported no capture-gap counters"
_INTEGRITY_SWEEP_NOT_HEARD = (
    "the summed sweep was not confidently located, so its schedule residual "
    "is not evidence"
)

DEFAULT_ALIGN_SEARCH_MS = 2.0  # geometry prior bound on |relative delay|

# Gated local-peak snap radius, as a fraction of the crossover period at Fc.
# period/6 = lambda/6 is the GPS integer-ambiguity lobe-selection budget (Teunissen):
# error <= lambda/6 picks the correct comb lobe with >=99.7% probability. PROVISIONAL.
GCC_SNAP_RADIUS_PERIODS = 1.0 / 6.0

ALIGNMENT_OK = "ok"
ALIGNMENT_DELAY_EXCEEDS_SEARCH_WINDOW = "delay_exceeds_search_window"

# The timing fit's coarse search span: +/- one period at Fc.
ALIGNMENT_FLATNESS_SPAN_PERIODS = 1.0
ALIGNMENT_FLATNESS_STEP_US = 10.0
# Point-count cap for bounded CPU: a low Fc widens the step instead of adding points.
# Inactive at Fc >= ~500 Hz.
ALIGNMENT_FLATNESS_MAX_STEPS = 200

ALIGNMENT_COMMITTED_SUMMED_FIT = "summed_fit_committed"
ALIGNMENT_SAVED_TIMING = "saved_timing"
TIMING_MEASURED = "measured"
TIMING_NEEDS_MEASUREMENT = "needs_measurement"
TIMING_SAVED = "saved"
#: Why a candidate's timing ``needs_measurement`` before any fit ran (``CrossoverCandidate.timing_needs``).
TIMING_NO_SUMMED_CAPTURE = "no_summed_capture"
TIMING_BAND_NOT_COVERED = "band_not_covered"
#: Why the commit rule holds a fresh fit back (ADR-0464 decision 5).
FIT_ONE_REPEAT = "fit_one_repeat"
FIT_MARGIN_NOT_ABOVE_SPREAD = "fit_margin_not_above_spread"
FIT_LEFT_SEED_LOBE = "fit_left_seed_lobe"
#: Why a fit the rule passes is not the timing: a saved timing stays (ADR-0464 decision 3).
FIT_SAVED_TIMING_KEPT = "saved_timing_kept"


def fit_held_back(margin_db: float, repeat_spread_db: float | None, left_seed_lobe: bool) -> str | None:
    """The commit rule (ADR-0464 decision 5): ``None`` when a fresh fit may become the timing, else why not."""
    if repeat_spread_db is None:
        return FIT_ONE_REPEAT
    if not margin_db > repeat_spread_db:
        return FIT_MARGIN_NOT_ABOVE_SPREAD
    return FIT_LEFT_SEED_LOBE if left_seed_lobe else None


#: Verdict at which a branch stops being evidence a polarity flip may rest on
#: (the ALIGNMENT decision class, 35 dB ``DRIVER.alignment_snr_ok_db``, no
#: ``reduced`` rung); ``unknown``/absent means never computed.
ALIGNMENT_SNR_REFUSAL_VERDICT = "insufficient"

DRIVER_SNR_ALIGNMENT_KEY = "alignment"

# Direct-arrival window, ms, isolating each driver's IR before deconvolution magnitude
# and alignment (mirrors the deconv defaults).
IR_PRE_MS = 5.0
IR_POST_MS = 60.0

#: Points of every program-analysis FFT, so MEASURE and VERIFY share one grid. The longest window
#: transformed is 505 ms, 24,240 samples at 48 kHz; more points only pad it with zeros.
ANALYSIS_NFFT = 1 << 16

# Gain solve: land the MEASURE capture peak in [-12, -9] dBFS with >=6 dB guard. A
# CEILING rather than a target: see `_solve_role_gain`.
DEFAULT_TARGET_CAPTURE_DBFS = -10.5
GAIN_GUARD_DB = 6.0
GAIN_MAX_DIGITAL_PEAK_DBFS = -GAIN_GUARD_DB  # digital peak must sit ≤ this

# The MEASURE level solve's own insurance on top of a band's SNR requirement.
MEASURE_SNR_SOLVE_MARGIN_DB = 6.0

# Peak-to-RMS of the excitation, dB: every stimulus is a constant-amplitude
# synchronized swept sine, so peak sits 10*log10(2) dB above full-band RMS.
# Measured at 3.02-3.03 dB on both real MEASURE sweeps.
SWEEP_PEAK_TO_RMS_DB = 3.0103


def sweep_band_crest_factor_db(
    sweep_hz: tuple[float, float], band_hz: tuple[float, float]
) -> float:
    """dB from a swept sine's PEAK down to its RMS inside ``band_hz``.

    Two terms, exact for the constant-amplitude exponential sweep
    ``program.segment_stimulus`` renders: :data:`SWEEP_PEAK_TO_RMS_DB` (peak to
    full-band RMS) plus ``10*log10(ln(f2/f1) / ln(hi/lo))`` (band occupancy: the
    sweep dwells in ``[lo, hi]`` for that fraction of its duration, and dilution
    does not cancel after deconvolution). ``band_hz`` is clipped to ``sweep_hz``.

    Validated against the rendered stimulus to within 0.03 dB on both
    production MEASURE sweeps. An ambient row wider than the sweep's slice of it
    (`snr_policy.CROSSOVER_SNR_BANDS_HZ`) over-states the demand, keeping MEASURE
    louder: the safe direction.
    """
    lo = max(float(band_hz[0]), float(sweep_hz[0]))
    hi = min(float(band_hz[1]), float(sweep_hz[1]))
    f1, f2 = float(sweep_hz[0]), float(sweep_hz[1])
    if not (hi > lo > 0.0 and f2 > f1 > 0.0):
        # No overlap, or a degenerate band: no occupancy term to compute.
        return SWEEP_PEAK_TO_RMS_DB
    return SWEEP_PEAK_TO_RMS_DB + 10.0 * math.log10(
        math.log(f2 / f1) / math.log(hi / lo)
    )


# `RoleGainSolve.bound_by`: which limit chose the level.
GAIN_BOUND_FLAT_TARGET = "flat_target"          # room too noisy to back off
GAIN_BOUND_ROOM_SNR = "room_snr"                # the fit's own SNR need
GAIN_BOUND_PILOT_SNR = "pilot_snr"              # the quiet pilot's SNR guard
GAIN_BOUND_CAPTURE_FLOOR = "capture_floor"      # `DRIVER.peak_too_low_dbfs`
GAIN_BOUND_NO_AMBIENT_EVIDENCE = "no_ambient_evidence"  # disclosed fallback
# Every SNR arm resolved below `DRIVER.peak_too_low_dbfs`: a disclosed refusal to
# solve, never a shipped level.
GAIN_BOUND_DEGENERATE_AMBIENT = "degenerate_ambient"

# Behavioral linearity tolerance, dB. Measured band-relative + ambient-compensated
# (`_pilot_observations`), never full-band peak: LF room rumble inflates the quiet
# pilot's peak and compresses the delta.
LINEARITY_TOLERANCE_DB = 0.5

# Pilot edge-fade trim, s: `sweep.synchronized_swept_sine` fades every stimulus in and
# out over 5 ms; trimming it keeps the RMS estimate to the pilot's steady-state portion.
PILOT_FADE_TRIM_S = 0.005

# Ambient power subtraction removes the room's bias only while the quiet pilot's in-band
# power clears ambient power by enough that ambient nonstationarity stays a small
# fraction of `LINEARITY_TOLERANCE_DB`. That minimum is `PILOT_MIN_SNR_DB` ≈ 12.4 dB: it
# routes a step that fails, and sets the CHECK gain solve's pilot arm.
# `PILOT_STEP_MIN_SNR_DB` ≈ 9.4 dB is where the same bias spends the whole tolerance:
# from it up, a step read inside tolerance keeps a take (#6113); under it the step is
# unknown, because an AGC that lifts the silent window and squeezes the step can cancel.
AMBIENT_NONSTATIONARITY_DB = 3.0
LINEARITY_SNR_BIAS_BUDGET_FRACTION = 0.5
_pilot_snr_k = 10.0 ** (AMBIENT_NONSTATIONARITY_DB / 10.0)
_pilot_snr_linear_min = (10.0 / math.log(10.0)) * (_pilot_snr_k - 1.0) / (
    LINEARITY_TOLERANCE_DB * LINEARITY_SNR_BIAS_BUDGET_FRACTION
)
PILOT_MIN_SNR_DB = 10.0 * math.log10(_pilot_snr_linear_min)
PILOT_STEP_MIN_SNR_DB = 10.0 * math.log10(_pilot_snr_linear_min * LINEARITY_SNR_BIAS_BUDGET_FRACTION)

# Channel-map discriminator TARGET rise, dB (`_channel_map_ok`): an absolute floor. A
# driver whose declared band never rose over the room did not play. Derived from a jts3
# hardware table (woofer +22-30 dB, tweeter +27 dB).
CHANNEL_MAP_TARGET_RISE_DB = 12.0

# The CROSS test is a RATIO: an additive bound tuned against one frame's room floor fails
# a healthy speaker at a louder session level (measured: target/cross rise tracks a
# roughly fixed relative level across a 10.5 dB level span). It guards abnormal
# cross-band energy (bleed, skirt, nonlinearity), not mis-wiring, which the TARGET floor
# catches (seven wiring shapes moved cross rise by only +/-0.4 dB). 12.0 gives >=32 dB
# margin under the hardware table and still refuses the degenerate both-bands case.
# PROVISIONAL.
CHANNEL_MAP_MIN_ISOLATION_DB = 12.0


# A captured/programmed pilot-delta gap past this is not evidence about wiring (#2647): a
# wiring fault can mute or misdirect the commanded step (measured shapes moved cross rise
# by only +/-0.4 dB) but not invert it by tens of dB. Double the two channel-map margins
# stacked: above any measured wiring effect, below the 77 dB gap a mis-anchored capture
# measured (+10 dB commanded, -67 dB captured). NOT gated on pilot SNR validity: that
# capture's SNR came from the same wrong window. PROVISIONAL.
DELTA_IMPLAUSIBLE_GAP_DB = 2.0 * (CHANNEL_MAP_TARGET_RISE_DB + CHANNEL_MAP_MIN_ISOLATION_DB)

# VERIFY tracking-error smoothing: 1/6-octave.
VERIFY_TRACKING_SMOOTHING_FRACTION = 6

# VERIFY tracking MAX comparator: a bin is excluded when the predicted sum sits more than
# this many dB below its own median over the tracking band. Inside a predicted notch,
# depth agreement is hypersensitive (one hardware reading of 3.05 dB rms / 27.83 dB max
# was a shifted predicted notch, not a broadband divergence). RMS stays full-band.
VERIFY_NOTCH_EXCLUSION_DB = 12.0


@dataclass(frozen=True)
class MeasurementGeometry:
    """Declared physical geometry the analysis corrects for.

    ``mic_distance_m`` is the on-axis mic distance; ``driver_spacing_m`` is the
    woofer-tweeter spacing. Both feed :meth:`parallax_us`.
    """

    driver_spacing_m: float = 0.0
    mic_distance_m: float = 1.0
    speed_of_sound_m_s: float = DEFAULT_SOUND_SPEED_M_S
    #: ``None`` gates each response (summed, driver or branch) to the direct
    #: sound; a reason (why the pose reads ungated, ADR-0400) analyzes each
    #: ungated and says so in its gating block.
    gate_exempt_reason: str | None = None
    #: The declared room's first bounce at this capture's distance, in seconds:
    #: the gate searches for a reflection up to it, and to
    #: ``gating.SEARCH_T_MAX_MS`` with no room declared (#3665 item 10).
    declared_first_bounce_s: float | None = None
    position_deg: float | None = None
    vertical_deg: float | None = None

    def parallax_us(self) -> float:
        """The deterministic mic-parallax term, in µs.

        The mic is assumed on the tweeter axis at distance ``r``, so the
        woofer's off-axis excess ``sqrt(r^2+d^2) - r`` inflates the measured
        arrival difference; subtracting it leaves the electrical branch delay.
        """
        r = float(self.mic_distance_m)
        d = float(self.driver_spacing_m)
        c = float(self.speed_of_sound_m_s)
        if r <= 0 or c <= 0 or d <= 0:
            return 0.0
        extra_m = math.sqrt(r * r + d * d) - r
        return extra_m / c * 1e6


@dataclass(frozen=True)
class AppliedAlignment:
    """Saved inter-driver timing in the signed analysis frame. See ADR-0319."""

    delay_us: float
    polarity: str
    provenance: str
    measured: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class SummedAlignmentReference:
    """Same-pose measured sum and the played chain beyond the configured crossover."""

    freqs_hz: np.ndarray
    magnitude_db: np.ndarray
    response_by_role: Mapping[str, Callable[[np.ndarray], np.ndarray]]
    #: Where this capture is trusted: its validity floor up; the fit band is cut to it (ADR-0464).
    band_hz: tuple[float, float]
    position_deg: float = 0.0
    vertical_deg: float = 0.0
    repeat_responses: tuple["SummedAlignmentReference", ...] = ()
    graph_fingerprint: str = ""
    #: Measurement targets the played graph left audible that ``response_by_role`` does not model.
    unmodelled_targets: tuple[str, ...] = ()


@dataclass(frozen=True)
class RepeatFit:
    """One repeat's timing fit. The delay and residual are at the fit's polarity;
    ``prefers_polarity`` is the sign this repeat alone would choose."""

    delay_us: float
    prefers_polarity: int
    residual_rms_db: float


@dataclass(frozen=True)
class SummedFit:
    """The timing fit's numbers (ADR-0464). A spread is ``None`` with one repeat.
    ``saved_*`` score a given pair (the saved timing) on the same captures and band."""

    delay_us: float
    polarity_sign: int
    residual_rms_db: float
    margin_db: float
    band_hz: tuple[float, float]
    repeats: tuple[RepeatFit, ...]
    repeat_spread_us: float | None
    repeat_spread_db: float | None
    saved_residual_rms_db: float | None = None
    saved_repeat_noise_db: float | None = None

    @property
    def repeat_count(self) -> int:
        return len(self.repeats)


@dataclass(frozen=True)
class MeasurementPriors:
    """Per-analysis priors the program itself does not carry.

    ``crossover_fc_hz`` scopes the overlap band and the VERIFY window;
    ``align_search_ms`` bounds the delay search; ``target_capture_dbfs`` is
    the capture-peak ceiling of the CHECK gain solve. ``predicted_sum`` is the
    summed magnitude VERIFY's tracking compares against, and
    ``measure_excited_band_hz`` the band it was built in (``None`` leaves the
    tracking band unclamped).

    ``alignment_delay_bounds_us`` is the declaration-derived applied-delay
    magnitude range the timing fit may search; ``None`` leaves the search
    unbounded and seeds it with the GCC delay.

    ``applied_alignment`` holds the saved timing record. Its absence permits
    a decision; its presence permits verification only.

    ``mic_tier`` is the correction-envelope trust tier
    (``mic_identity.MIC_TIERS``); ``None`` means "no tier known".
    """

    crossover_fc_hz: float | None = None
    align_search_ms: float = DEFAULT_ALIGN_SEARCH_MS
    target_capture_dbfs: float = DEFAULT_TARGET_CAPTURE_DBFS
    predicted_sum: tuple[np.ndarray, np.ndarray] | None = None
    ambient_report: Mapping[str, Any] | None = None
    summed_alignment: SummedAlignmentReference | None = None
    measure_excited_band_hz: tuple[float, float] | None = None
    alignment_delay_bounds_us: tuple[float, float] | None = None
    applied_alignment: AppliedAlignment | None = None
    mic_tier: str | None = None
    # Host-evaluated transfers: the kernel may not import jasper.active_speaker.
    measurement_protection_response_by_role: Mapping[
        str, Callable[[np.ndarray], np.ndarray]
    ] | None = None
    configured_crossover_response_by_role: Mapping[
        str, Callable[[np.ndarray], np.ndarray]
    ] | None = None
    configured_polarity_sign_by_role: Mapping[str, int] | None = None
    # Per role, the bins `_compose_configured_path_ir`'s conditioning policy binds on.
    candidate_required_band_hz_by_role: Mapping[
        str, tuple[float, float]
    ] | None = None
    # Whether a mic calibration curve was applied; ``None`` means "not resolved".
    mic_calibrated: bool | None = None


@dataclass(frozen=True)
class SegmentLocation:

    segment_id: str
    kind: str
    role: str | None
    scheduled_start: int
    located_start: int
    residual_samples: float
    confidence: float
    peak_dbfs: float
    clipped: bool


@dataclass(frozen=True)
class IntegrityCheck:
    """``reason`` is filled only on :data:`INTEGRITY_NOT_EVALUATED`, so "did not
    run" and "ran and passed" stay distinct."""

    name: str
    status: str
    reason: str = ""


@dataclass(frozen=True)
class CaptureIntegrity:
    """What a VERIFY capture's own timeline says about whether it is usable.

    The evidence fields are reported whether or not the check drawn from them
    ran. ``checks`` is ordered most-fundamental-first (a sweep nobody heard
    explains its own residual). ``None`` on :class:`ProgramAnalysis` means "no
    evidence", never "clean".
    """

    checks: tuple[IntegrityCheck, ...] = ()
    locate_confidence_min: float | None = None
    # SIGNED: positive means the sweep arrived LATE (the insertion shape).
    schedule_residual_ms_worst: float | None = None
    clipped_segments: tuple[str, ...] = ()

    @property
    def failed(self) -> tuple[str, ...]:
        return tuple(c.name for c in self.checks if c.status == INTEGRITY_FAIL)

    @property
    def not_evaluated(self) -> tuple[str, ...]:
        return tuple(
            c.name for c in self.checks if c.status == INTEGRITY_NOT_EVALUATED
        )

    @property
    def glitched(self) -> bool:
        """True when at least one EVALUATED check failed. A record of nothing but
        ``not_evaluated`` is unexamined, not glitched."""
        return bool(self.failed)

    def to_dict(self) -> dict[str, Any]:
        return {
            "glitched": self.glitched,
            "checks": [
                {
                    "name": c.name,
                    "status": c.status,
                    # Present only where there IS one: an empty string is not a reason.
                    **({"reason": c.reason} if c.reason else {}),
                }
                for c in self.checks
            ],
            "locate_confidence_min": self.locate_confidence_min,
            "schedule_residual_ms_worst": self.schedule_residual_ms_worst,
            "clipped_segments": list(self.clipped_segments),
        }


@dataclass(frozen=True)
class DriftEstimate:
    """In-capture clock-drift estimate + the glitch verdict.

    ``repeat_level_delta_db`` and ``per_role_epsilon_ppm`` are diagnostic only.

    ``discontinuity_samples`` is a single timeline step's signed size in
    samples (positive => LATE) and ``discontinuity_after_segment`` the segment
    id it landed after; ``0.0``/``""`` when no step is resolved. It is
    ``DISCONTINUITY_UNRESOLVED`` when a located sweep fell below
    ``SWEEP_LOCATE_CONFIDENCE_FLOOR``. Read the MAGNITUDE only (sign/segment
    ambiguous at an even schedule index).
    """

    epsilon_ppm: float
    max_residual_samples: float
    glitch_detected: bool
    repeat_level_delta_db: float = 0.0
    per_role_epsilon_ppm: Mapping[str, float] = field(default_factory=dict)
    glitch_inputs: tuple[str, ...] = ()
    discontinuity_samples: float | str = 0.0
    discontinuity_after_segment: str = ""
    discontinuity_resolvable: bool = False


@dataclass(frozen=True)
class DriverResponse:
    """One driver's gated complex response, calibrated if a cal was supplied.

    ``repeat_responses`` holds this driver's later sweep occurrences
    (``repeat_index`` 1, 2, ...), populated only on the PRIMARY response
    (``sweep_w``/``sweep_t``). The timing fit consumes every paired repeat; the
    trim solve uses the primary response.
    """

    role: str
    freqs_hz: np.ndarray
    magnitude_db: np.ndarray
    complex_tf: np.ndarray
    gating: dict[str, Any]
    snr: dict[str, Any] | None
    validity_floor_hz: float | None
    repeat_responses: tuple["DriverResponse", ...] = ()
    repeat_index: int | None = None
    late_energy: Mapping[str, float] | None = None
    impulse: RecordedImpulse | None = None
    #: The same arrival read ungated, on ``freqs_hz``, for a response on the
    #: gate path (ADR-0383 §2); ``None`` for an exempt one.
    ungated_tf: np.ndarray | None = None

    @property
    def fit_floor_hz(self) -> float | None:
        trusted: float | None = self.gating.get("f_trusted_hz")
        return self.validity_floor_hz if trusted is None else trusted


@dataclass(frozen=True)
class AlignmentEstimate:
    """Tweeter-vs-woofer relative delay + polarity.

    Sign convention: ``delay_us`` is ``(D_woofer - D_tweeter)`` after
    parallax removal: POSITIVE means the tweeter's acoustic arrival is
    EARLIER and its branch must be delayed by that amount.
    ``delay_us == raw_delay_us - parallax_us``.

    On an analyzed MEASURE, ``delay_us`` and ``polarity`` are the candidate's
    (the saved timing or this read's proposal) and ``seed_delay_us`` keeps the
    GCC delay. ``confidence_source='gcc_phat_seed'`` marks that ``confidence``
    belongs to that seed, not to the commitment.

    ``anchor_delay_us`` and ``snapped_delay_us`` combine per-order medians
    of physical peak gaps and local GCC-PHAT snaps within
    :data:`GCC_SNAP_RADIUS_PERIODS`. Missing values do not participate.
    ``alignment_pair_count`` counts contributing snaps, or anchors when no
    snap exists; ``alignment_pair_spread_us`` is their peak-to-peak span.
    ``alignment_drift_residual_us`` is forward minus reverse snap median,
    absent when only one order contributes. Gap weights cancel linear drift.

    A correlation peak at the search-window edge is a likely clamped artifact:
    ``status`` is then :data:`ALIGNMENT_DELAY_EXCEEDS_SEARCH_WINDOW` and
    ``confidence`` 0.0, and callers must not apply ``delay_us``.

    ``polarity_agrees_with_sum`` is ``None`` until a committed timing fit
    answers it; a disagreement is ordinary operation, recorded not raised.
    """

    delay_us: float
    raw_delay_us: float
    parallax_us: float
    polarity: str  # "normal" | "inverted"
    polarity_sign: int  # +1 | -1
    confidence: float
    status: str = ALIGNMENT_OK
    seed_delay_us: float | None = None
    confidence_source: str = "gcc_phat"
    anchor_delay_us: float | None = None
    snapped_delay_us: float | None = None
    polarity_agrees_with_sum: bool | None = None
    alignment_pair_count: int = 0
    alignment_pair_spread_us: float | None = None
    alignment_drift_residual_us: float | None = None


@dataclass(frozen=True)
class CrossoverCandidate:
    """The proposed measured candidate.

    ``alignment_objective`` names the joint delay/polarity commitment.
    ``seed_polarity_sign`` retains correlation's answer. ``left_anchor_lobe``
    records a fit more than half a period at Fc from the physical anchor.
    ``timing_fit`` is the measured-sum fit, also beside a saved timing;
    ``timing_needs`` says why no fit ran (ADR-0464).

    ``anchor_delay_us`` is the bare anchor; ``snap_delta_us`` is
    ``committed - anchor``; ``snap_found`` records whether a local
    correlation peak existed inside the snap radius.

    ``predicted_ripple_db`` is measured on the INDEPENDENTLY ALIGNED
    (zero-residual) branch sum at the committed polarity, not on the
    committed-delay model ``ProgramAnalysis.predicted_sum`` uses: it asks how
    coherently these branches sum at all.

    It stores no trim (ADR-0466).
    """

    polarity: str
    delay_us: float
    predicted_ripple_db: float
    confidence: float
    alignment_seed_delay_us: float | None = None
    anchor_delay_us: float | None = None
    snap_delta_us: float | None = None
    snap_found: bool = False
    alignment_objective: str = ""
    seed_polarity_sign: int | None = None
    left_anchor_lobe: bool = False
    #: Did correlation's polarity answer survive a committed timing fit? ``None`` when none committed.
    polarity_agrees_with_sum: bool | None = None
    timing_fit: SummedFit | None = None
    timing_needs: Mapping[str, Any] | None = None
    timing_verdict: str = TIMING_NEEDS_MEASUREMENT
    timing_saved: AppliedAlignment | None = None
    #: :func:`~jasper.audio_measurement.timing_verification.timing_verification`'s verdict.
    timing_verification: Mapping[str, Any] | None = None
    timing_graph_fingerprint: str | None = None


@dataclass(frozen=True)
class PilotObservation:
    """One driver's CHECK pilot pair: level, linearity, channel-map sanity.

    ``level_lo_dbfs``/``level_hi_dbfs`` are band-relative and
    ambient-compensated; they feed ONLY the linearity verdict and must never
    feed an ABSOLUTE-level consumer: ambient subtraction moved
    `_solve_gain_plan`'s captured-peak target 13-17 dB hotter when tried. It
    reads the NON-ambient-subtracted ``peak_lo_dbfs``/``peak_hi_dbfs``.

    ``snr_valid`` is ``None`` without usable ambient; otherwise it reports
    whether SNR clears `PILOT_MIN_SNR_DB`.

    ``channel_map_ok`` is tri-state like ``linearity_ok``: ``None`` means
    no evidence, never a pass. The two raw rises are published because the
    isolation ratio derives from them and not the reverse; both are ``None`` on
    the fallback energy-fraction path.

    ``delta_implausible``: ``captured_delta_db`` diverges from
    ``programmed_delta_db`` by more than `DELTA_IMPLAUSIBLE_GAP_DB`, which is
    mis-anchoring evidence, not a wiring finding. UNGATED by ``snr_valid``.
    """

    role: str
    level_lo_dbfs: float
    level_hi_dbfs: float
    programmed_delta_db: float
    captured_delta_db: float
    linearity_ok: bool | None
    channel_map_ok: bool | None
    snr_valid: bool | None = True
    peak_lo_dbfs: float = DBFS_FLOOR
    peak_hi_dbfs: float = DBFS_FLOOR
    snr_db: float = math.inf
    channel_map_target_rise_db: float | None = None
    channel_map_cross_rise_db: float | None = None
    delta_implausible: bool = False
    mic_meter_status: str | None = None


@dataclass(frozen=True)
class RoleGainSolve:
    """One driver's MEASURE level solve, and the evidence it rests on.

    ``gain_db`` never exceeds ``flat_target_gain_db``, the level-only figure
    (land the capture peak on ``MeasurementPriors.target_capture_dbfs``, clamped
    by the ≥6 dB digital guard). ``bound_by`` names which ``GAIN_BOUND_*`` limit
    chose the number.

    ``ambient_dbfs``, ``required_snr_db`` and ``crest_factor_db`` are the worst
    overlapping ambient band's level, the SNR demanded above it and
    :func:`sweep_band_crest_factor_db`; ``required_capture_dbfs`` is their sum, a
    capture PEAK. They stay the ROOM demand even when a different arm won, so on
    ``GAIN_BOUND_PILOT_SNR`` or ``GAIN_BOUND_DEGENERATE_AMBIENT`` that sum is not
    the capture peak aimed at. All four are ``None`` with no ambient evidence.
    """

    role: str
    gain_db: float
    flat_target_gain_db: float
    bound_by: str
    band_hz: tuple[float, float] | None = None
    ambient_dbfs: float | None = None
    required_snr_db: float | None = None
    required_capture_dbfs: float | None = None
    crest_factor_db: float | None = None

    @property
    def reduction_db(self) -> float:
        return self.flat_target_gain_db - self.gain_db

    def to_dict(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "gain_db": round(self.gain_db, 3),
            "flat_target_gain_db": round(self.flat_target_gain_db, 3),
            "reduction_db": round(self.reduction_db, 3),
            "bound_by": self.bound_by,
            "band_hz": (
                [round(self.band_hz[0], 1), round(self.band_hz[1], 1)]
                if self.band_hz is not None else None
            ),
            "ambient_dbfs": (
                round(self.ambient_dbfs, 2) if self.ambient_dbfs is not None else None
            ),
            "required_snr_db": (
                round(self.required_snr_db, 2)
                if self.required_snr_db is not None else None
            ),
            "required_capture_dbfs": (
                round(self.required_capture_dbfs, 2)
                if self.required_capture_dbfs is not None else None
            ),
            "crest_factor_db": (
                round(self.crest_factor_db, 2)
                if self.crest_factor_db is not None else None
            ),
        }


@dataclass(frozen=True)
class GainPlan:
    """Solved MEASURE digital gains."""

    gain_db: Mapping[str, float]
    predicted_peak_dbfs: float
    snr_floor_ok: bool
    role_solves: Mapping[str, RoleGainSolve] = field(default_factory=dict)


@dataclass(frozen=True)
class AnchorEvidence:
    ambiguous: bool = False
    presence: float | None = None
    confidence: float | None = None
    corroborated: bool | None = None
    runner_up_presence: float | None = None
    runner_up_confidence: float | None = None
    witnesses_tried: int | None = None
    # A twin-free witness near-tie only: the runner-up's anchor segment where the best
    # reading schedules it, and the best's where the runner-up reading schedules it.
    pair_presence: float | None = None
    pair_runner_up_presence: float | None = None


@dataclass(frozen=True)
class ProgramAnalysis:

    phase: str
    stimulus_id: str
    locations: tuple[SegmentLocation, ...]
    drift: DriftEstimate | None = None
    driver_responses: tuple[DriverResponse, ...] = ()
    alignment: AlignmentEstimate | None = None
    candidate: CrossoverCandidate | None = None
    ambient_report: dict[str, Any] | None = None
    # Passthrough of MeasurementPriors.mic_tier, on MEASURE and branch programs only.
    mic_tier: str | None = None
    # True when `_compose_configured_path_ir` composed ``M*C/P``, so these responses carry
    # the crossover shoulders the fitter's branch-input invariant assumes.
    configured_path_composed: bool = False
    pilots: tuple[PilotObservation, ...] = ()
    linearity_ok: bool | None = None
    channel_map_ok: bool | None = None
    pilot_snr_ok: bool | None = None

    @property
    def pilot_ambient(self) -> str:
        return "present" if self.pilots and all(p.snr_valid is not None for p in self.pilots) else TRUST_UNAVAILABLE

    gain_plan: GainPlan | None = None
    branch_diagnostic: dict[str, Any] | None = None
    summed_response: DriverResponse | None = None
    summed_ripple_db: float | None = None
    # Notch depth at Fc below the shoulders on THIS capture's summed curve.
    reverse_null_depth_db: float | None = None
    # Measured-vs-predicted scalars for one VERIFY capture, plus the "frame" the curves
    # were compared across (tilt disclosed, not corrected for).
    verify_tracking: dict[str, Any] | None = None
    # The ABSOLUTE crossover-region result: numbers or ``{"not_evaluated": <reason>}``
    # from `_analyze_verify`; ``None`` on every other analysis.
    verify_absolute: dict[str, Any] | None = None
    # Why an analysis carries no ``alignment``/``candidate``; ``None`` where it has them,
    # and on phases that never do.
    measure_pair_not_evaluated: str | None = None
    # The SMOOTHED (freqs_hz, measured_db, predicted_db) triple the tracking scalars were
    # reduced from. ``None`` whenever `verify_tracking` is.
    verify_tracking_curve: tuple[np.ndarray, np.ndarray, np.ndarray] | None = None
    # (freqs_hz, dB) of the branches summed at the candidate's COMMITTED trim and delay,
    # or of the one branch a single-driver MEASURE has.
    predicted_sum: tuple[np.ndarray, np.ndarray] | None = None
    # From `drift.glitch_detected` on MEASURE and branch programs, from
    # `capture_integrity.glitched` on VERIFY.
    glitch_detected: bool = False
    # Set by `_analyze_verify` alone. ``None`` means "no evidence", never "clean".
    capture_integrity: CaptureIntegrity | None = None
    # The recorder's lost-frame counters. ``None`` only on an analysis built without
    # `analyze_program_capture`.
    frame_ledger: FrameLedger | None = None
    anchor_ambiguous: bool = False
    anchor: AnchorEvidence | None = None
    # An unresolved drift step has no numeric measurement.
    discontinuity_samples: float | None = None
    mic_meter_status: str | None = None
    # Any pilot's `PilotObservation.delta_implausible`: beside `anchor_ambiguous`, a
    # second, independent signal that this timeline is not trustworthy. CHECK only.
    delta_implausible: bool = False
    # Passthrough of MeasurementPriors.mic_calibrated. ``None`` means "not resolved".
    mic_calibrated: bool | None = None
    # dBFS, one driver's located sweeps in their band, one reading per gain (ADR-0364);
    # empty unless one driver swept.
    stimulus_levels: tuple[LevelReading, ...] = ()
    # dB, VERIFY only: see `response._sweep_over_ambient_db`. ``None`` without an ambient window.
    sweep_over_ambient_db: float | None = None
    # The bass view's reading of a summed sweep, which the capture host's analysis seam
    # takes from the same samples. ``None`` for any other program, and outside that seam.
    bass: dict[str, Any] | None = None
    # The distortion view's reading of the per-driver sweeps, taken in the same seam
    # (ADR-0394). ``None`` for any other program, a level probe, and outside that seam.
    distortion: dict[str, Any] | None = None
