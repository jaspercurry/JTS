// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

//! Host-slaved USB clock: steers the UAC2 gadget's asynchronous feedback endpoint, the
//! writable ALSA control `"Capture Pitch 1000000"` (iface=PCM), so the HOST (Mac /
//! Windows PC) matches OUR DAC rate. Default OFF. A per-session compliance probe
//! refuses to trust a host that ignores the feedback.
//!
//! This module holds the I/O-free ladder/servo ([`HostClock`]) and the ALSA actuator
//! (`AlsaPitchCtl`); [`super`] drives them from one thread, the ONLY writer of the
//! pitch ctl. Its input is the audio thread's existing atomics via [`Obs`].
//!
//! # Two controllers in cascade
//!
//! The fan-in `lane_resampler` (fast inner loop, `jasper_resampler::RateController`,
//! bandwidth clamped to `[0.016, 0.128] Hz`) absorbs residual + jitter, while this
//! pitch servo (slow outer loop, [`CORRECTION_INTEGRAL_GAIN`] ticked once per
//! [`TICK_INTERVAL_MS`]) removes the standing rate offset at the host. Deliberately not
//! a DLL: see ADR-0109.
//!
//! On entering `L0_LOCKED` the commanded bias is seeded with the negated baseline
//! correction, because the slow integral alone cannot null a standing offset before the
//! 3×256-frame gadget ring rails. The commanded bias is itself the integrator, clamped
//! on every step to ±[`MAX_BIAS_PPM`], so it cannot wind up past the actuator
//! (ADR-0516).
//!
//! # Cross-platform conditions
//!
//! - **macOS**: honors asynchronous feedback well (the gold path).
//! - **Windows** (`usbaudio2.sys`): honors feedback dynamically but with a ~163 ppm
//!   reaction deadband, and IGNORES commanded values outside roughly nominal ±1
//!   sample/interval, so the steady-state commanded bias MUST stay inside a ±1000 ppm
//!   validity window (enforced by [`MAX_BIAS_PPM`]).
//!
//! Compliance is re-measured on every session edge, since the host OS or app can change
//! between sessions.

use jasper_daemon::json::round_to;
use serde_json::{json, Value};

/// 1× nominal, no bias: writing this un-slaves the host. The ctl range is
/// 750000..1005000 (kernel 6.12.75).
pub const PITCH_NEUTRAL: i64 = 1_000_000;

/// Servo clamp in ppm: the Windows validity window, INTENTIONALLY tighter than the
/// hardware ctl range (−250000 to +5000 ppm). `usbaudio2.sys` silently ignores a value
/// outside it.
pub const MAX_BIAS_PPM: f64 = 1000.0;

/// A new command within this many ppm of the last WRITTEN value is not written. Reset
/// paths bypass this.
pub const WRITE_EPSILON_PPM: f64 = 10.0;

/// Minimum interval between non-reset ctl writes. Reset paths (startup / shutdown /
/// demotion / idle / probe edges) bypass this.
pub const WRITE_MIN_INTERVAL_MS: u64 = 1000;

/// The owning thread wakes more often; the ladder advances once per this interval.
pub const TICK_INTERVAL_MS: u64 = 1000;

/// Mid-stream demotion evidence: this many consecutive ticks with a SATURATED command
/// AND a correction still past the L2 threshold in the uncorrected direction mean the
/// host is not honoring the command.
pub const L2_SUSTAIN_TICKS: u32 = 10;

/// Absolute floor of the mid-stream demotion threshold, in ppm: the effective threshold
/// is `max(probe_ppm/2, L2_SLOPE_FLOOR_PPM)`. Whether a railed command is being
/// followed has nothing to do with how large a probe STEP was chosen, so a small probe
/// must not make demotion hair-trigger. It only bites for `probe_ppm < 200`.
pub const L2_SLOPE_FLOOR_PPM: f64 = 100.0;

/// Outer-loop integral gain (ppm of command per ppm of smoothed correction error, per 1
/// s tick).
///
/// NOT a DLL: the plant is near-unity DC gain through the inner resampler's lag, and a
/// third-order DLL around it has loop gain > 1 past 180° of phase (inner lag τ≈10 s at
/// its 0.016 Hz floor + the 0.3-α estimator + 1 s sampling + host lag), so it
/// limit-cycles: a compliant Mac at +20 ppm railed correction ±460 ppm on a ~21 s
/// period. One integrator plus one dominant pole is stable for a small enough gain.
///
/// 0.05 was measured against the REAL inner `RateController`: `Ki ≳ 0.25` begins to
/// ring and `≥ 0.5` limit-cycles, while 0.05 settles a 100–250 ppm seed miss in ~30–90
/// s with no overshoot.
pub const CORRECTION_INTEGRAL_GAIN: f64 = 0.05;

// A healthy factor below the ~0.25 ring threshold; a zero/negative gain would freeze or
// reverse the servo.
// PANIC-AUDITED: const context: a violation fails the build, so this never runs
const _: () = assert!(CORRECTION_INTEGRAL_GAIN > 0.0 && CORRECTION_INTEGRAL_GAIN <= 0.1);

/// Probe step-phase duration, in seconds.
///
/// The probe reads how far the inner resampler's correction MOVES under a pitch step,
/// and at its locked floor (bw = 0.016 Hz, τ ≈ 10 s) that is slow. Measured against the
/// real inner loop, a compliant −250 ppm host reads response_ratio ≈ +0.16 (FAIL) after
/// 6 s and +0.84 (PASS) after 15 s; no offset out to ±250 ppm reads lower at 15 s.
pub const CORRECTION_PROBE_STEP_SECS: u64 = 15;

/// How far above zero (ppm) the baseline correction must be before the probe steps DOWN
/// instead of `+probe_ppm`.
///
/// The inner resampler's correction authority is only ±500 ppm, so a `+probe_ppm` step
/// on a host already near the + rail would clamp the observable and false-negative a
/// compliant host. Stepping away from the rail keeps headroom for a compliant response,
/// while a non-compliant host's own drift runs opposite the step.
pub const CORRECTION_PROBE_FLIP_DEADBAND_PPM: f64 = 150.0;

/// The lock authority: THIS enum decides whether the speaker trusts the host to follow
/// the feedback.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Ladder {
    /// Feature off, no session yet, or shut down. Pitch neutral, no servo, no probe.
    Disabled,
    /// Running the compliance probe before trusting the host, or armed and idle between
    /// sessions.
    Probing,
    /// Probe passed; the servo is steering the host.
    L0Locked,
    /// Pitch is neutral. Host evidence stays latched for the stream, while an actuator
    /// outage may recover and re-probe the same stream.
    L2Fallback,
}

/// Why the ladder is in [`Ladder::L2Fallback`]: latched host evidence and a recoverable
/// local actuator outage are the same level but different causes.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum FallbackReason {
    None,
    /// Both probe attempts showed that the host ignored the pitch step.
    ProbeNoncompliant,
    /// A host trusted in L0 stopped following a saturated command mid-stream.
    LostAuthority,
    /// The local pitch control is absent, stale, or failed a write.
    ActuatorUnavailable,
}

impl FallbackReason {
    /// Stable STATUS token.
    pub fn as_str(self) -> Option<&'static str> {
        match self {
            Self::None => None,
            Self::ProbeNoncompliant => Some("probe_noncompliant"),
            Self::LostAuthority => Some("lost_authority"),
            Self::ActuatorUnavailable => Some("actuator_unavailable"),
        }
    }
}

/// Snapshot of the actuator's pitch-control lifecycle. `control_generation` is `Some`
/// only after the named control has opened and a forced-neutral write has succeeded for
/// that capture generation.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ControlStatus {
    pub capture_generation: u64,
    pub control_generation: Option<u64>,
    pub refreshes: u64,
    pub open_failures: u64,
    pub write_failures: u64,
}

impl ControlStatus {
    pub fn ready(self) -> bool {
        self.capture_generation != 0 && self.control_generation == Some(self.capture_generation)
    }

    fn unavailable() -> Self {
        Self {
            capture_generation: 0,
            control_generation: None,
            refreshes: 0,
            open_failures: 0,
            write_failures: 0,
        }
    }

    #[cfg(test)]
    fn assumed_ready() -> Self {
        Self {
            capture_generation: 1,
            control_generation: Some(1),
            refreshes: 0,
            open_failures: 0,
            write_failures: 0,
        }
    }
}

impl Ladder {
    /// The STATUS `host_clock.ladder` token.
    pub fn as_str(self) -> &'static str {
        match self {
            Ladder::Disabled => "disabled",
            Ladder::Probing => "probing",
            Ladder::L0Locked => "l0_locked",
            Ladder::L2Fallback => "l2_fallback",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum ProbePhase {
    /// Commanding neutral until the lane has been locked for [`PROBE_SETTLE_SECS`] and
    /// its fill has come to rest, so the baseline measures clock drift and not the
    /// resampler's fill ramp.
    AwaitLock,
    /// Commanding neutral, measuring the host's natural rate offset.
    Baseline,
    /// Commanding the signed probe step, measuring the response.
    Step,
    /// First attempt failed; pitch is neutral during one fixed recovery dwell.
    RetryWait,
}

impl ProbePhase {
    fn as_str(self) -> &'static str {
        match self {
            Self::AwaitLock => "await_lock",
            Self::Baseline => "baseline",
            Self::Step => "step",
            Self::RetryWait => "retry_wait",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ProbeResult {
    None,
    Pass,
    Fail,
    Aborted,
}

impl ProbeResult {
    fn as_str(self) -> &'static str {
        match self {
            ProbeResult::None => "none",
            ProbeResult::Pass => "pass",
            ProbeResult::Fail => "fail",
            ProbeResult::Aborted => "aborted",
        }
    }
}

/// Result of the most recently completed *attempt*, distinct from the session verdict.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ProbeAttemptResult {
    None,
    Pass,
    RetryableFail,
    Fail,
    Aborted,
}

impl ProbeAttemptResult {
    fn as_str(self) -> &'static str {
        match self {
            Self::None => "none",
            Self::Pass => "pass",
            Self::RetryableFail => "retryable_fail",
            Self::Fail => "fail",
            Self::Aborted => "aborted",
        }
    }
}

/// Built by [`super::build_config`].
#[derive(Debug, Clone, Copy)]
pub struct HostClockConfig {
    /// When `false`, a tick commands nothing.
    pub enabled: bool,
    /// Probe step magnitude in ppm.
    pub probe_ppm: f64,
}

/// One control tick's observation; [`super::build_obs`] maps it from the lane's
/// atomics.
#[derive(Debug, Clone, Copy)]
pub struct Obs {
    pub playing: bool,
    pub host_connected: bool,
    pub preempted: bool,
    /// No DECLARED fill ramp is in progress: the lane's own machinery is not currently
    /// commanding its buffer toward a new depth.
    ///
    /// While a ramp IS in flight the rate correction is that commanded ramp, usually
    /// railed against the lane's own authority bound, and the fill is a slope rather
    /// than a level. Neither is a clock measurement, so the ladder HOLDS on `!steady`.
    /// The probe's own gates deliberately do NOT consume it (see `settle_regime_ok`).
    pub steady: bool,
    /// Lane fill in frames, relative to the read cursor.
    pub fill_frames: f64,
    /// The lane resampler's LIVE correction ppm, `(ratio − 1) × 1e6`, without the
    /// buffer motion a cushion decay adds. A host running FAST fills the ring and
    /// drives it POSITIVE; slaving the host to the DAC drives it toward 0.
    pub correction_ppm: f64,
}

/// An action for the owning thread, which holds the single ctl handle.
#[derive(Debug, Clone, Copy, PartialEq)]
pub enum Action {
    /// Command this signed ppm bias. `reset` forces the write past the epsilon/cadence
    /// gate.
    WritePitch { ppm: f64, reset: bool },
}

/// EW means of the gadget fill and of the resampler correction, so a single jittery
/// tick does not move the probe verdict, plus the raw one-tick fill step.
#[derive(Debug, Clone)]
struct Smoother {
    alpha: f64,
    fill_mean: f64,
    have_fill: bool,
    // RAW one-tick fill delta: the AwaitLock settle gate's motion signal (#4659).
    last_fill_raw: Option<f64>,
    fill_delta_frames: f64,
    correction_mean_ppm: f64,
    have_correction: bool,
}

impl Smoother {
    fn new(alpha: f64) -> Self {
        Self {
            alpha,
            fill_mean: 0.0,
            have_fill: false,
            last_fill_raw: None,
            fill_delta_frames: 0.0,
            correction_mean_ppm: 0.0,
            have_correction: false,
        }
    }

    fn update(&mut self, fill_frames: f64, correction_ppm: f64) {
        // Ignore a bad observation rather than poison every later sample.
        if fill_frames.is_finite() {
            if self.have_fill {
                self.fill_mean += self.alpha * (fill_frames - self.fill_mean);
            } else {
                self.fill_mean = fill_frames;
                self.have_fill = true;
            }
            // UNSMOOTHED (#4659): an EW statistic would stay elevated after real motion
            // stops, and a small standing drift of k frames/tick reads as k here on
            // every tick.
            if let Some(prev) = self.last_fill_raw {
                self.fill_delta_frames = fill_frames - prev;
            }
            self.last_fill_raw = Some(fill_frames);
        }

        if correction_ppm.is_finite() {
            if self.have_correction {
                self.correction_mean_ppm +=
                    self.alpha * (correction_ppm - self.correction_mean_ppm);
            } else {
                self.correction_mean_ppm = correction_ppm;
                self.have_correction = true;
            }
        }
    }

    /// 0 until the first finite sample.
    fn correction_mean_ppm(&self) -> f64 {
        if self.have_correction {
            self.correction_mean_ppm
        } else {
            0.0
        }
    }

    /// 0 until a second sample lands.
    fn fill_delta_frames(&self) -> f64 {
        self.fill_delta_frames
    }

    /// Skip this tick's sample (see [`Obs::steady`]). The means are kept, so the loop
    /// resumes rather than re-acquires.
    fn hold(&mut self) {
        // A declared ramp moves fill on purpose: re-anchor rather than difference
        // across the held gap.
        self.last_fill_raw = None;
    }

    /// Drop the history at a measurement boundary.
    fn rearm(&mut self) {
        self.fill_mean = 0.0;
        self.have_fill = false;
        self.last_fill_raw = None;
        self.fill_delta_frames = 0.0;
        self.correction_mean_ppm = 0.0;
        self.have_correction = false;
    }
}

/// The host-clock ladder + servo. Pure logic: a tick returns the actions to perform.
pub struct HostClock {
    cfg: HostClockConfig,

    smoothed: Smoother,
    /// The clamped bias in force, and the servo's one integrator state: seeded on L0
    /// entry from the probe baseline, stepped on each locked tick, forced to 0 on every
    /// session/probe boundary.
    commanded_ppm: f64,
    /// Last value actually WRITTEN to the ctl.
    last_written_ppm: f64,
    last_write_ms: Option<u64>,
    saturated: bool,

    ladder: Ladder,
    probe_phase: ProbePhase,
    probe_started_ms: u64,
    /// When the lane was first seen locked in the current AwaitLock wait.
    lock_since_ms: Option<u64>,
    /// When [`HostClock::fill_ready`] most recently became continuously true in the
    /// current AwaitLock wait (#4659).
    fill_ready_since_ms: Option<u64>,
    /// The correction mean at the end of the baseline and step phases.
    probe_baseline_obs_ppm: f64,
    probe_step_obs_ppm: f64,
    /// The SIGNED pitch step applied in this probe: `−probe_ppm` near the + rail (see
    /// [`CORRECTION_PROBE_FLIP_DEADBAND_PPM`]).
    probe_step_ppm: f64,
    probe_result: ProbeResult,
    response_ratio: Option<f64>,
    /// One-based attempt in flight (or most recently completed).
    probe_attempt: u32,
    last_attempt_result: ProbeAttemptResult,
    last_attempt_ratio: Option<f64>,
    /// Lifetime count of second attempts scheduled.
    probe_retries: u64,
    l2_evidence_ticks: u32,
    /// Consecutive ticks held on `!obs.steady`. In STATUS it is the ONLY signal that
    /// the frozen gauges are frozen on purpose.
    hold_ticks: u64,
    /// The most recent smoothed correction; ~0 when the host is truly slaved.
    last_correction_ppm: f64,

    session_active: bool,
    last_tick_ms: Option<u64>,

    // Generation equality and readiness gate every trusted/probing state transition.
    control_status: ControlStatus,
    /// Capture generation whose probe/L0 trust is currently being evaluated.
    active_capture_generation: Option<u64>,
    fallback_reason: FallbackReason,

    demotions: u64,
    transitions: u64,
    last_transition_reason: &'static str,

    startup_neutralized: bool,
}

/// Neutral baseline before the step.
const PROBE_BASELINE_SECS: u64 = 4;

/// Continuous lock required before the probe's baseline. The lock edge means "fill ramp
/// done", but the inner rate controller can still be trimming the last of it. On the
/// tick clock, never wall time.
pub const PROBE_SETTLE_SECS: u64 = 2;

/// One retry after a completed failed measurement.
pub const MAX_PROBE_ATTEMPTS: u32 = 2;

/// Neutral recovery dwell before attempt 2, in seconds: about one dominant time
/// constant of the correction inner loop. Capture/control refresh measures ~2 s on
/// hardware.
pub const PROBE_RETRY_SETTLE_SECS: u64 = 10;

/// Maximum wait, measured from `probe_started_ms`, for the fill to come to rest before
/// the AwaitLock gate baselines anyway. A host beyond the lane's rate authority can
/// leave the fill perpetually moving, and an unconditional wait would deadlock its
/// probe.
///
/// The largest deficit the tests pin (2000 frames) settles at ~85 s. A deficit this
/// bound does cut off lands the baseline on a stationary correction rail, which is
/// fail-biased (see `settle_regime_ok`), so the timeout cannot reopen the #4659 false
/// pass. Re-derive it if the AwaitLock wait changes shape.
pub const PROBE_FILL_SETTLE_TIMEOUT_SECS: u64 = 120;

/// Ceiling (frames) on the RAW one-tick fill step for the fill to count as at rest
/// (#4659). 8 frames/tick is ~170 ppm at 48 kHz: above ordinary jitter and well below a
/// live recovery step (tens of frames/tick). Re-derive it for another period or rate.
pub const FILL_READY_DELTA_FRAMES: f64 = 8.0;

impl HostClock {
    pub fn new(cfg: HostClockConfig) -> Self {
        // ≈ 3-tick memory: the probe can measure within its phase windows, but a single
        // jittery tick can't flip a verdict.
        let smoothed = Smoother::new(0.3);
        Self {
            cfg,
            smoothed,
            commanded_ppm: 0.0,
            last_written_ppm: 0.0,
            last_write_ms: None,
            saturated: false,
            ladder: Ladder::Disabled,
            probe_phase: ProbePhase::AwaitLock,
            probe_started_ms: 0,
            lock_since_ms: None,
            fill_ready_since_ms: None,
            probe_baseline_obs_ppm: 0.0,
            probe_step_obs_ppm: 0.0,
            probe_step_ppm: 0.0,
            probe_result: ProbeResult::None,
            response_ratio: None,
            probe_attempt: 1,
            last_attempt_result: ProbeAttemptResult::None,
            last_attempt_ratio: None,
            probe_retries: 0,
            l2_evidence_ticks: 0,
            hold_ticks: 0,
            last_correction_ppm: 0.0,
            session_active: false,
            last_tick_ms: None,
            control_status: ControlStatus::unavailable(),
            active_capture_generation: None,
            fallback_reason: FallbackReason::None,
            demotions: 0,
            transitions: 0,
            last_transition_reason: "startup",
            startup_neutralized: false,
        }
    }

    pub fn ladder(&self) -> Ladder {
        self.ladder
    }
    #[cfg(test)]
    pub fn commanded_ppm(&self) -> f64 {
        self.commanded_ppm
    }

    #[cfg(test)]
    pub fn probe_result(&self) -> ProbeResult {
        self.probe_result
    }
    #[cfg(test)]
    pub fn fallback_reason(&self) -> FallbackReason {
        self.fallback_reason
    }
    #[cfg(test)]
    pub fn probe_attempt(&self) -> u32 {
        self.probe_attempt
    }
    #[cfg(test)]
    pub fn probe_retries(&self) -> u64 {
        self.probe_retries
    }
    /// True iff a LIVE session's probe is still in [`ProbePhase::AwaitLock`].
    ///
    /// Gated on `session_active`, because `end_session` parks the ladder in
    /// `Probing`/`AwaitLock`: an enabled-but-idle box would otherwise publish
    /// `waiting_for_lock:true` forever with nothing playing.
    pub fn probe_waiting_for_lock(&self) -> bool {
        self.session_active
            && self.ladder == Ladder::Probing
            && self.probe_phase == ProbePhase::AwaitLock
    }
    #[cfg(test)]
    pub fn response_ratio(&self) -> Option<f64> {
        self.response_ratio
    }
    #[cfg(test)]
    pub fn demotions(&self) -> u64 {
        self.demotions
    }
    #[cfg(test)]
    pub fn transitions(&self) -> u64 {
        self.transitions
    }

    pub fn set_control_status(&mut self, status: ControlStatus) {
        self.control_status = status;
    }

    /// A ctl write failed during this tick. Falls back at once, so STATUS never
    /// publishes `L0` with an actuator that is not ready.
    pub fn invalidate_control(&mut self, status: ControlStatus) {
        self.control_status = status;
        if self.session_active
            && !matches!(
                self.fallback_reason,
                FallbackReason::ProbeNoncompliant | FallbackReason::LostAuthority
            )
        {
            let mut ignored_actions = Vec::new();
            self.enter_actuator_fallback("pitch_write_failed", &mut ignored_actions);
        }
    }

    /// The startup neutralize, `Some` ONCE: it heals a stale pitch left by a crashed
    /// predecessor.
    pub fn startup_neutralize(&mut self) -> Option<Action> {
        if self.startup_neutralized {
            return None;
        }
        self.startup_neutralized = true;
        self.commanded_ppm = 0.0;
        Some(Action::WritePitch {
            ppm: 0.0,
            reset: true,
        })
    }

    /// The exit neutralize. Always emits the reset write, even if the last command was
    /// already neutral.
    pub fn neutralize_for_exit(&mut self, reason: &'static str) -> Action {
        self.transition_to(Ladder::Disabled, reason);
        self.fallback_reason = FallbackReason::None;
        self.commanded_ppm = 0.0;
        Action::WritePitch {
            ppm: 0.0,
            reset: true,
        }
    }

    #[cfg(test)]
    pub fn tick(&mut self, obs: Obs, now_ms: u64) -> Vec<Action> {
        self.tick_with_control(obs, now_ms, ControlStatus::assumed_ready())
    }

    /// Advance one control tick; at most one pitch write. `now_ms` is a monotonic
    /// millisecond clock.
    pub fn tick_with_control(
        &mut self,
        obs: Obs,
        now_ms: u64,
        control: ControlStatus,
    ) -> Vec<Action> {
        self.control_status = control;
        self.last_tick_ms = Some(now_ms);

        if !self.cfg.enabled {
            return Vec::new();
        }

        let session = obs.host_connected && obs.playing && !obs.preempted;
        if obs.steady {
            self.smoothed.update(obs.fill_frames, obs.correction_ppm);
            self.hold_ticks = 0;
        } else {
            self.smoothed.hold();
            // Counted only inside a session: idle, `steady` is false because nothing is
            // playing, and an ungated counter would report a stuck refill hold.
            self.hold_ticks = if session {
                self.hold_ticks.saturating_add(1)
            } else {
                0
            };
        }
        self.last_correction_ppm = self.smoothed.correction_mean_ppm();

        let mut actions = Vec::new();

        if session && !self.session_active {
            self.session_active = true;
            self.active_capture_generation = Some(control.capture_generation);
            self.reset_probe_budget();
            if control.ready() {
                self.begin_probe(now_ms, "session_start", &mut actions);
            } else {
                self.enter_actuator_fallback("session_start_unavailable", &mut actions);
            }
        } else if !session && self.session_active {
            self.session_active = false;
            let reason = if obs.preempted {
                "preempted"
            } else if !obs.host_connected {
                "host_disconnected"
            } else {
                "stream_stop"
            };
            self.end_session(reason, &mut actions);
            return actions;
        }

        if !self.session_active {
            return actions;
        }

        // A successful capture reopen is a new hardware epoch. Old probe or L0 trust
        // cannot cross it, even if the stale control handle would still report
        // successful writes.
        if self.active_capture_generation != Some(control.capture_generation) {
            let previous = self.active_capture_generation;
            self.active_capture_generation = Some(control.capture_generation);
            self.reset_probe_budget();
            log::warn!(
                "event=fanin.host_clock_generation_invalidated previous_capture_generation={} capture_generation={} control_generation={} ladder={}",
                previous.map_or_else(|| "none".to_string(), |v| v.to_string()),
                control.capture_generation,
                control.control_generation.map_or_else(|| "none".to_string(), |v| v.to_string()),
                self.ladder.as_str(),
            );
            if control.ready() {
                self.begin_probe(now_ms, "capture_generation_changed", &mut actions);
            } else {
                self.enter_actuator_fallback("capture_generation_unbound", &mut actions);
            }
            return actions;
        }

        // A missing, stale, or write-failed control is local infrastructure, never host
        // evidence. A terminal host verdict stays latched.
        if !control.ready() {
            if !matches!(
                self.fallback_reason,
                FallbackReason::ProbeNoncompliant | FallbackReason::LostAuthority
            ) {
                self.enter_actuator_fallback("actuator_unavailable", &mut actions);
            }
            return actions;
        }

        // Preserve the attempt number: an actuator abort consumes no measurement
        // attempt.
        if self.ladder == Ladder::L2Fallback
            && self.fallback_reason == FallbackReason::ActuatorUnavailable
        {
            log::info!(
                "event=fanin.host_clock_infrastructure_recovered capture_generation={} control_generation={} attempt={}",
                control.capture_generation,
                control.control_generation.unwrap_or(0),
                self.probe_attempt,
            );
            self.begin_probe(now_ms, "actuator_recovered", &mut actions);
            return actions;
        }

        match self.ladder {
            Ladder::Probing => self.tick_probe(obs, now_ms, &mut actions),
            Ladder::L0Locked => self.tick_locked(obs, &mut actions),
            // L2 holds neutral until an epoch boundary re-probes.
            Ladder::Disabled | Ladder::L2Fallback => {}
        }
        actions
    }

    fn reset_probe_budget(&mut self) {
        self.probe_attempt = 1;
        self.last_attempt_result = ProbeAttemptResult::None;
        self.last_attempt_ratio = None;
        self.probe_result = ProbeResult::None;
        self.response_ratio = None;
        self.fallback_reason = FallbackReason::None;
    }

    fn reset_probe_measurement(&mut self, actions: &mut Vec<Action>) {
        self.probe_phase = ProbePhase::AwaitLock;
        self.lock_since_ms = None;
        self.fill_ready_since_ms = None;
        self.probe_baseline_obs_ppm = 0.0;
        self.probe_step_obs_ppm = 0.0;
        self.probe_step_ppm = 0.0;
        self.smoothed.rearm();
        self.command(0.0, true, actions);
    }

    fn begin_probe(&mut self, now_ms: u64, reason: &'static str, actions: &mut Vec<Action>) {
        self.transition_to(Ladder::Probing, reason);
        self.fallback_reason = FallbackReason::None;
        self.probe_result = ProbeResult::None;
        self.response_ratio = None;
        // Re-seated at the AwaitLock → Baseline transition, so the baseline window is
        // measured from there.
        self.probe_started_ms = now_ms;
        self.reset_probe_measurement(actions);
        log::info!(
            "event=fanin.host_clock_probe_wait reason=await_lock settle_s={} attempt={}",
            PROBE_SETTLE_SECS,
            self.probe_attempt,
        );
    }

    /// Abort any in-flight measurement into local-infrastructure fallback. Consumes no
    /// attempt and no demotion; a ready control re-enters the same attempt.
    fn enter_actuator_fallback(
        &mut self,
        transition_reason: &'static str,
        actions: &mut Vec<Action>,
    ) {
        if self.ladder == Ladder::L2Fallback
            && self.fallback_reason == FallbackReason::ActuatorUnavailable
        {
            return;
        }
        if self.ladder == Ladder::Probing
            && matches!(self.probe_phase, ProbePhase::Baseline | ProbePhase::Step)
        {
            self.last_attempt_result = ProbeAttemptResult::Aborted;
            self.last_attempt_ratio = None;
            log::warn!(
                "event=fanin.host_clock_probe_aborted reason=actuator_unavailable attempt={} capture_generation={} control_generation={}",
                self.probe_attempt,
                self.control_status.capture_generation,
                self.control_status.control_generation.map_or_else(|| "none".to_string(), |v| v.to_string()),
            );
        }
        self.fallback_reason = FallbackReason::ActuatorUnavailable;
        self.probe_result = ProbeResult::None;
        self.response_ratio = None;
        self.l2_evidence_ticks = 0;
        self.smoothed.rearm();
        self.transition_to(Ladder::L2Fallback, transition_reason);
        self.command(0.0, true, actions);
        log::warn!(
            "event=fanin.host_clock_infrastructure_fallback reason=actuator_unavailable capture_generation={} control_generation={} attempt={}",
            self.control_status.capture_generation,
            self.control_status.control_generation.map_or_else(|| "none".to_string(), |v| v.to_string()),
            self.probe_attempt,
        );
    }

    /// At neutral this is the host's natural excess rate; a compliant host commanded
    /// +probe_ppm moves it by +probe_ppm.
    fn probe_observable_ppm(&self) -> f64 {
        self.smoothed.correction_mean_ppm()
    }

    /// Whether the pre-probe settle window accrues this tick. Lock-only: a rail check
    /// here would be wrong.
    ///
    /// - A railed baseline is still measurable: the probe steps AWAY from the rail, so
    ///   a compliant response is visible. Measured on a speaker: baseline 500 stepped
    ///   to 258, `response_ratio=0.807`, PASS.
    /// - A STATIONARY rail is fail-biased: a noncompliant host reads 500 → 500, a ratio
    ///   near 0. A DECAYING rail can inflate the ratio, which is what
    ///   [`HostClock::fill_ready`] waits out.
    /// - A rail guard would deadlock a host beyond the ±500 ppm inner authority (one
    ///   Mac runs ~+600 ppm fast): it rails under neutral pitch, only the servo can
    ///   take it off the rail, and the servo waits for the probe.
    ///
    /// NOT [`Obs::steady`] either: a declared ramp is the same "railed but legitimate"
    /// regime.
    fn settle_regime_ok(&self, obs: Obs) -> bool {
        obs.playing
    }

    /// Whether the fill is at rest, the fill-side half of the AwaitLock gate (#4659).
    ///
    /// A startup deficit's recovery moves the fill tick over tick, overshoot and
    /// snap-back included, and swings the correction with it. A stationary rail reads
    /// as ready, which `settle_regime_ok` shows is fail-biased.
    fn fill_ready(&self) -> bool {
        self.smoothed.fill_delta_frames().abs() <= FILL_READY_DELTA_FRAMES
    }

    fn tick_probe(&mut self, obs: Obs, now_ms: u64, actions: &mut Vec<Action>) {
        // A lane that stops ends the session before this runs, so this guards a
        // measurement only against a caller that skips the session edge.
        if !obs.playing && matches!(self.probe_phase, ProbePhase::Baseline | ProbePhase::Step) {
            self.restart_probe_wait("lock_lost", actions);
            return;
        }

        let elapsed_ms = now_ms.saturating_sub(self.probe_started_ms);
        let baseline_ms = PROBE_BASELINE_SECS * 1000;
        let step_secs = CORRECTION_PROBE_STEP_SECS;
        let step_ms = baseline_ms + step_secs * 1000;

        match self.probe_phase {
            ProbePhase::RetryWait => {
                if elapsed_ms >= PROBE_RETRY_SETTLE_SECS * 1000 {
                    self.restart_probe_wait("retry_recovery_complete", actions);
                    log::info!(
                        "event=fanin.host_clock_probe_retry_start attempt={} max_attempts={} recovery_s={}",
                        self.probe_attempt,
                        MAX_PROBE_ATTEMPTS,
                        PROBE_RETRY_SETTLE_SECS,
                    );
                }
            }
            ProbePhase::AwaitLock => {
                if self.settle_regime_ok(obs) {
                    let since = *self.lock_since_ms.get_or_insert(now_ms);
                    let locked_for_ms = now_ms.saturating_sub(since);

                    // Bounded, so a fill that never comes to rest cannot deadlock here.
                    if self.fill_ready() {
                        self.fill_ready_since_ms.get_or_insert(now_ms);
                    } else {
                        self.fill_ready_since_ms = None;
                    }
                    let fill_ready_for_ms = self
                        .fill_ready_since_ms
                        .map_or(0, |since| now_ms.saturating_sub(since));
                    let fill_ready = fill_ready_for_ms >= PROBE_SETTLE_SECS * 1000
                        || elapsed_ms >= PROBE_FILL_SETTLE_TIMEOUT_SECS * 1000;

                    if locked_for_ms >= PROBE_SETTLE_SECS * 1000 && fill_ready {
                        // Drop the history, so the next tick's sample is the baseline's
                        // first.
                        self.probe_phase = ProbePhase::Baseline;
                        self.probe_started_ms = now_ms;
                        self.smoothed.rearm();
                        log::info!(
                            "event=fanin.host_clock_probe_start ppm={:.0} baseline_s={} step_s={} attempt={}",
                            self.cfg.probe_ppm,
                            PROBE_BASELINE_SECS,
                            step_secs,
                            self.probe_attempt,
                        );
                    }
                } else {
                    // The settle window requires CONTINUOUS lock.
                    self.lock_since_ms = None;
                    self.fill_ready_since_ms = None;
                }
            }
            ProbePhase::Baseline => {
                if elapsed_ms >= baseline_ms {
                    self.probe_baseline_obs_ppm = self.probe_observable_ppm();
                    self.probe_step_ppm = self.choose_probe_step_ppm();
                    self.probe_phase = ProbePhase::Step;
                    self.command(self.probe_step_ppm, true, actions);
                }
            }
            ProbePhase::Step => {
                if elapsed_ms >= step_ms {
                    self.probe_step_obs_ppm = self.probe_observable_ppm();
                    self.finish_probe(actions);
                }
            }
        }
    }

    /// The signed pitch step: AWAY from the + rail when the baseline is near it,
    /// `+probe_ppm` otherwise.
    fn choose_probe_step_ppm(&self) -> f64 {
        if self.probe_baseline_obs_ppm > CORRECTION_PROBE_FLIP_DEADBAND_PPM {
            -self.cfg.probe_ppm
        } else {
            self.cfg.probe_ppm
        }
    }

    /// Drop back to the AwaitLock wait at neutral, with the settle timer cleared. Stays
    /// in [`Ladder::Probing`]: a lost lane is not a compliance failure.
    fn restart_probe_wait(&mut self, wait_reason: &'static str, actions: &mut Vec<Action>) {
        self.reset_probe_measurement(actions);
        log::info!(
            "event=fanin.host_clock_probe_wait reason={} settle_s={} attempt={}",
            wait_reason,
            PROBE_SETTLE_SECS,
            self.probe_attempt,
        );
    }

    fn finish_probe(&mut self, actions: &mut Vec<Action>) {
        // Normalized by the SIGNED step, so a compliant host reads ≈ +1 in either
        // direction and one that ignores the step reads ≈ 0 (negative when its own
        // drift runs opposite). Pass is >= 0.5.
        let ratio = if self.probe_step_ppm.abs() > f64::EPSILON {
            (self.probe_step_obs_ppm - self.probe_baseline_obs_ppm) / self.probe_step_ppm
        } else {
            0.0
        };
        self.last_attempt_ratio = Some(ratio);
        if ratio >= 0.5 {
            self.last_attempt_result = ProbeAttemptResult::Pass;
            self.probe_result = ProbeResult::Pass;
            self.response_ratio = Some(ratio);
            self.fallback_reason = FallbackReason::None;
            // Seed the bias to cancel the measured baseline offset. A host running FAST
            // shows a POSITIVE baseline and must be commanded SLOWER ⇒ negative.
            self.transition_to(Ladder::L0Locked, "probe_pass");
            self.command(-self.probe_baseline_obs_ppm, true, actions);
            log::info!(
                "event=fanin.host_clock_probe_result result=pass attempt={} response_ratio={:.3} baseline_obs_ppm={:.1} step_obs_ppm={:.1}",
                self.probe_attempt,
                ratio,
                self.probe_baseline_obs_ppm,
                self.probe_step_obs_ppm,
            );
        } else if self.probe_attempt < MAX_PROBE_ATTEMPTS {
            // Non-terminal: stay in Probing at neutral and schedule the one retry.
            self.last_attempt_result = ProbeAttemptResult::RetryableFail;
            let failed_attempt = self.probe_attempt;
            self.probe_attempt += 1;
            self.probe_retries = self.probe_retries.saturating_add(1);
            self.probe_phase = ProbePhase::RetryWait;
            self.probe_started_ms = self.last_tick_ms.unwrap_or(0);
            self.lock_since_ms = None;
            self.fill_ready_since_ms = None;
            self.smoothed.rearm();
            self.command(0.0, true, actions);
            log::warn!(
                "event=fanin.host_clock_probe_retryable_failure attempt={} next_attempt={} max_attempts={} recovery_s={} response_ratio={:.3} baseline_obs_ppm={:.1} step_obs_ppm={:.1}",
                failed_attempt,
                self.probe_attempt,
                MAX_PROBE_ATTEMPTS,
                PROBE_RETRY_SETTLE_SECS,
                ratio,
                self.probe_baseline_obs_ppm,
                self.probe_step_obs_ppm,
            );
        } else {
            self.last_attempt_result = ProbeAttemptResult::Fail;
            self.probe_result = ProbeResult::Fail;
            self.response_ratio = Some(ratio);
            self.fallback_reason = FallbackReason::ProbeNoncompliant;
            self.demotions += 1;
            self.transition_to(Ladder::L2Fallback, "probe_fail");
            self.command(0.0, true, actions);
            log::warn!(
                "event=fanin.host_clock_probe_terminal_failure reason=probe_noncompliant attempt={} max_attempts={} response_ratio={:.3} baseline_obs_ppm={:.1} step_obs_ppm={:.1}",
                self.probe_attempt,
                MAX_PROBE_ATTEMPTS,
                ratio,
                self.probe_baseline_obs_ppm,
                self.probe_step_obs_ppm,
            );
        }
    }

    fn tick_locked(&mut self, obs: Obs, actions: &mut Vec<Action>) {
        // The L2 evidence is DISCARDED, not held: a demotion needs CONSECUTIVE
        // evidence, and a part-built run must not resume across a minutes-long hold.
        if !obs.steady {
            self.l2_evidence_ticks = 0;
            return;
        }
        // A POSITIVE error means "host too fast" and steps the command SLOWER. Clamping
        // the STATE, not only the output, is the anti-windup: the command leaves the
        // rail on the first tick after the error reverses (ADR-0516).
        let err = self.probe_observable_ppm();
        let demand = clamp_bias(self.commanded_ppm - CORRECTION_INTEGRAL_GAIN * err);

        // Mid-stream demotion (ADR-0214).
        let saturated = demand.abs() >= MAX_BIAS_PPM;
        let l2_slope_threshold = (self.cfg.probe_ppm / 2.0).max(L2_SLOPE_FLOOR_PPM);
        // Commanding slower while the host is still too fast, or the reverse.
        let uncorrected = (demand < 0.0 && err > l2_slope_threshold)
            || (demand > 0.0 && err < -l2_slope_threshold);
        if saturated && uncorrected {
            self.l2_evidence_ticks += 1;
        } else {
            self.l2_evidence_ticks = 0;
        }
        if self.l2_evidence_ticks >= L2_SUSTAIN_TICKS {
            self.l2_evidence_ticks = 0;
            self.demotions += 1;
            self.fallback_reason = FallbackReason::LostAuthority;
            self.transition_to(Ladder::L2Fallback, "saturated_slope");
            self.command(0.0, true, actions);
            log::warn!(
                "event=fanin.host_clock_lost_authority reason=lost_authority capture_generation={} control_generation={} observable_ppm={:.1}",
                self.control_status.capture_generation,
                self.control_status.control_generation.unwrap_or(0),
                err,
            );
            return;
        }

        self.command(demand, false, actions);
    }

    fn end_session(&mut self, reason: &'static str, actions: &mut Vec<Action>) {
        // "aborted" is for a probe that was MEASURING. One that never left AwaitLock
        // took no baseline and gets its own token, so a box stuck there stays visible
        // in the journal; `probe_result` is untouched.
        if self.ladder == Ladder::Probing {
            match self.probe_phase {
                ProbePhase::AwaitLock => {
                    log::info!(
                        "event=fanin.host_clock_probe_result result=await_lock_ended response_ratio=null baseline_slope_ppm=null step_slope_ppm=null",
                    );
                }
                ProbePhase::Baseline | ProbePhase::Step => {
                    self.probe_result = ProbeResult::Aborted;
                    self.response_ratio = None;
                    self.last_attempt_result = ProbeAttemptResult::Aborted;
                    self.last_attempt_ratio = None;
                    log::info!(
                        "event=fanin.host_clock_probe_result result=aborted response_ratio=null baseline_slope_ppm=null step_slope_ppm=null",
                    );
                }
                ProbePhase::RetryWait => {
                    self.probe_result = ProbeResult::Aborted;
                    self.response_ratio = None;
                    log::info!(
                        "event=fanin.host_clock_probe_result result=retry_wait_ended response_ratio=null baseline_slope_ppm=null step_slope_ppm=null",
                    );
                }
            }
        }
        self.l2_evidence_ticks = 0;
        self.probe_attempt = 1;
        self.fallback_reason = FallbackReason::None;
        self.active_capture_generation = None;
        // Rearms a terminal host-evidence L2 for the next session.
        self.transition_to(Ladder::Probing, reason);
        self.probe_phase = ProbePhase::AwaitLock;
        self.lock_since_ms = None;
        self.fill_ready_since_ms = None;
        self.smoothed.rearm();
        self.command(0.0, true, actions);
        log::info!("event=fanin.host_clock_pitch_reset reason=idle",);
    }

    /// Clamp the demand and (unless suppressed) emit a `WritePitch`. `reset=true`
    /// bypasses the epsilon + cadence gate.
    fn command(&mut self, demand_ppm: f64, reset: bool, actions: &mut Vec<Action>) {
        let clamped = clamp_bias(demand_ppm);
        let was_saturated = self.saturated;
        self.saturated = clamped.abs() >= MAX_BIAS_PPM;
        // Edge-triggered: once per episode.
        if self.saturated && !was_saturated {
            log::info!("event=fanin.host_clock_saturated ppm={:.0}", clamped);
        }
        self.commanded_ppm = clamped;

        let now_ms = self.last_tick_ms.unwrap_or(0);
        if !reset {
            if (clamped - self.last_written_ppm).abs() < WRITE_EPSILON_PPM {
                return;
            }
            if let Some(last) = self.last_write_ms {
                if now_ms.saturating_sub(last) < WRITE_MIN_INTERVAL_MS {
                    return;
                }
            }
        }
        self.last_written_ppm = clamped;
        self.last_write_ms = Some(now_ms);
        actions.push(Action::WritePitch {
            ppm: clamped,
            reset,
        });
    }

    fn transition_to(&mut self, to: Ladder, reason: &'static str) {
        if self.ladder == to {
            // Not a transition, but telemetry still reports the latest cause.
            self.last_transition_reason = reason;
            return;
        }
        log::info!(
            "event=fanin.host_clock_transition from={} to={} reason={}",
            self.ladder.as_str(),
            to.as_str(),
            reason,
        );
        self.ladder = to;
        self.last_transition_reason = reason;
        self.transitions += 1;
    }

    /// The `host_clock` STATUS block.
    pub fn status_fragment(&self) -> Value {
        let probing = self.session_active && self.ladder == Ladder::Probing;
        let holding = self.hold_ticks > 0;
        json!({
            "enabled": self.cfg.enabled,
            "ladder": self.ladder.as_str(),
            "fallback_reason": self.fallback_reason.as_str(),
            "pitch_ppm_commanded": round_to(self.commanded_ppm, 1),
            "fill_frames": self.published_fill_frames().round_ties_even() as i64,
            "correction_ppm": round_to(self.published_correction_ppm(), 2),
            "hold": {
                "active": holding,
                "ticks": self.hold_ticks,
                "reason": holding.then_some("not_steady"),
            },
            "actuator": {
                "ready": self.control_status.ready(),
                "capture_generation": self.control_status.capture_generation,
                "control_generation": self.control_status.control_generation,
                "refreshes": self.control_status.refreshes,
                "open_failures": self.control_status.open_failures,
                "write_failures": self.control_status.write_failures,
            },
            "probe": {
                "phase": probing.then(|| self.probe_phase.as_str()),
                "attempt": self.probe_attempt,
                "max_attempts": MAX_PROBE_ATTEMPTS,
                "last_attempt_result": self.last_attempt_result.as_str(),
                "last_attempt_response_ratio": self.last_attempt_ratio.map(|r| round_to(r, 4)),
                "final_result": self.probe_result.as_str(),
                "final_response_ratio": self.response_ratio.map(|r| round_to(r, 4)),
                "retries": self.probe_retries,
                "waiting_for_lock": self.probe_waiting_for_lock(),
            },
            "demotions": self.demotions,
            "transitions": self.transitions,
            "last_transition_reason": self.last_transition_reason,
        })
    }

    /// 0 between sessions, like the published fill.
    fn published_correction_ppm(&self) -> f64 {
        if self.session_active {
            self.last_correction_ppm
        } else {
            0.0
        }
    }

    /// The smoothed lane fill while a session is active, else 0.
    fn published_fill_frames(&self) -> f64 {
        if self.session_active {
            self.smoothed.fill_mean
        } else {
            0.0
        }
    }
}

/// NaN clamps to 0.
fn clamp_bias(ppm: f64) -> f64 {
    if !ppm.is_finite() {
        return 0.0;
    }
    ppm.clamp(-MAX_BIAS_PPM, MAX_BIAS_PPM)
}

/// Writes the pitch ctl; tests use a recording fake.
pub trait PitchCtl {
    /// Write the raw ctl value (1_000_000 + round(ppm)). A failure must NOT crash the
    /// thread.
    fn write(&mut self, value: i64) -> Result<(), String>;
}

/// Convert a signed ppm bias to the ctl integer value, clamped to the hardware range as
/// a final defense.
pub fn ppm_to_ctl_value(ppm: f64) -> i64 {
    let v = PITCH_NEUTRAL + ppm.round() as i64;
    v.clamp(750_000, 1_005_000)
}

/// Derive the ctl card spec (e.g. `hw:UAC2Gadget`) from the capture device. A form it
/// can't parse is returned verbatim, and ALSA rejects a bad name at open.
pub fn ctl_card_from_capture(capture_device: &str) -> String {
    let trimmed = capture_device.trim();
    if let Some(rest) = trimmed.strip_prefix("plughw:") {
        return format!("hw:{}", card_token(rest));
    }
    if let Some(rest) = trimmed.strip_prefix("hw:") {
        return format!("hw:{}", card_token(rest));
    }
    trimmed.to_string()
}

/// Handles both `UAC2Gadget` and `CARD=UAC2Gadget,DEV=0`.
fn card_token(rest: &str) -> String {
    let rest = rest.trim();
    if let Some(after) = rest.strip_prefix("CARD=") {
        after.split(',').next().unwrap_or(after).trim().to_string()
    } else {
        rest.split(',').next().unwrap_or(rest).trim().to_string()
    }
}

mod alsa_ctl {
    use super::PitchCtl;
    use alsa::ctl::{Ctl, ElemId, ElemIface, ElemType, ElemValue};
    use std::ffi::CString;

    /// Real ALSA pitch actuator. `ElemValue` is reused for every write.
    pub struct AlsaPitchCtl {
        ctl: Ctl,
        value: ElemValue,
    }

    impl AlsaPitchCtl {
        /// Open `card` (e.g. `hw:UAC2Gadget`).
        ///
        /// Resolution is by the (iface, name) tuple ONLY, deliberately NOT by numid:
        /// with a nonzero numid the kernel's `snd_ctl_find_id` matches purely on numid
        /// and IGNORES the name. The pitch ctl's numid is a registration-order artifact
        /// of `u_audio.c`, not ABI, so a pinned one could silently write another
        /// control (`PCM Capture Volume`, the host slider that drives
        /// `listening_level`, is on the same card). The unit's `ExecStopPost` helper
        /// also matches by name.
        pub fn open(card: &str) -> Result<Self, String> {
            let ctl = Ctl::new(card, false).map_err(|e| format!("open ctl {card}: {e}"))?;
            let mut id = ElemId::new(ElemIface::PCM);
            let name = CString::new("Capture Pitch 1000000")
                .map_err(|e| format!("ctl name cstring: {e}"))?;
            id.set_name(&name);
            let mut value =
                ElemValue::new(ElemType::Integer).map_err(|e| format!("elem value: {e}"))?;
            value.set_id(&id);
            Ok(Self { ctl, value })
        }
    }

    impl PitchCtl for AlsaPitchCtl {
        fn write(&mut self, value: i64) -> Result<(), String> {
            self.value.set_integer(0, value as i32);
            self.ctl
                .elem_write(&self.value)
                .map(|_| ())
                .map_err(|e| format!("elem_write({value}): {e}"))
        }
    }
}

pub use alsa_ctl::AlsaPitchCtl;

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn smoother_ignores_non_finite_fill_samples() {
        let mut smoothed = Smoother::new(0.3);
        smoothed.update(400.0, 0.0);
        smoothed.update(f64::NAN, 0.0);
        smoothed.update(f64::INFINITY, 0.0);
        assert_eq!(smoothed.fill_mean, 400.0);
        assert_eq!(smoothed.fill_delta_frames, 0.0);
    }

    fn enabled_cfg() -> HostClockConfig {
        HostClockConfig {
            enabled: true,
            probe_ppm: 300.0,
        }
    }

    fn ready_control(generation: u64) -> ControlStatus {
        ControlStatus {
            capture_generation: generation,
            control_generation: Some(generation),
            refreshes: generation,
            open_failures: 0,
            write_failures: 0,
        }
    }

    fn unavailable_control(generation: u64) -> ControlStatus {
        ControlStatus {
            capture_generation: generation,
            control_generation: None,
            refreshes: 0,
            open_failures: 1,
            write_failures: 0,
        }
    }

    /// A lane that is LOCKED and steady.
    fn obs(playing: bool, host: bool, fill: f64) -> Obs {
        obs_steady(playing, host, fill, true)
    }

    /// A lane with a DECLARED fill ramp in flight.
    fn obs_not_steady(playing: bool, host: bool, fill: f64) -> Obs {
        obs_steady(playing, host, fill, false)
    }

    fn obs_steady(playing: bool, host: bool, fill: f64, steady: bool) -> Obs {
        Obs {
            playing,
            host_connected: host,
            preempted: false,
            steady,
            fill_frames: fill,
            correction_ppm: 0.0,
        }
    }

    // These tests close the ladder against the REAL inner loop,
    // `jasper_resampler::RateController` built as `lane_resampler` builds it. The
    // fidelity matters: against a one-pole model an outer DLL looks convergent, while
    // against the real loop (locked-floor τ ≈ 10 s, adaptive bandwidth, clamps) it
    // LIMIT-CYCLES.
    //
    // The host honors `Action::WritePitch` the way hardware does: after the 10 ppm
    // epsilon, the 1 Hz cadence, integer ctl resolution and a lag.

    /// The real inner lane plus the fill integration `fill += period·(host − consume)`.
    struct RealLane {
        ctl: jasper_resampler::RateController,
        fill: f64,
        corr_ppm: f64,
    }

    const CORR_SIM_TARGET_FILL: f64 = 2048.0;
    const CORR_SIM_PERIOD: f64 = 256.0;
    const CORR_SIM_RATE: f64 = 48_000.0;

    impl RealLane {
        fn new() -> Self {
            let ctl = jasper_resampler::RateController::new(500.0, 256, 48_000);
            Self {
                ctl,
                fill: CORR_SIM_TARGET_FILL,
                corr_ppm: 0.0,
            }
        }

        fn step(&mut self, host_ppm: f64, noise: f64) {
            self.fill += CORR_SIM_PERIOD * (host_ppm - self.corr_ppm) / 1.0e6 + noise;
            let _ratio = self.ctl.next_ratio(self.fill - CORR_SIM_TARGET_FILL);
            self.corr_ppm = self.ctl.ratio_ppm();
        }

        /// Rounded to milli-ppm like the lane's published gauge.
        fn published_ppm(&self) -> f64 {
            ((self.corr_ppm * 1000.0).round() as i64) as f64 / 1000.0
        }
    }

    /// A host that honors the pitch commands after a lag, at integer-ppm resolution, or
    /// ignores them (non-compliant).
    struct SimHost {
        crystal_ppm: f64,
        compliant: bool,
        /// (apply-at-ms, ppm)
        pending: std::collections::VecDeque<(u64, f64)>,
        applied_ppm: f64,
        lag_ms: u64,
    }

    impl SimHost {
        fn new(crystal_ppm: f64, compliant: bool, lag_ms: u64) -> Self {
            Self {
                crystal_ppm,
                compliant,
                pending: std::collections::VecDeque::new(),
                applied_ppm: 0.0,
                lag_ms,
            }
        }
        fn write_pitch(&mut self, now_ms: u64, ppm: f64) {
            if self.compliant {
                self.pending.push_back((now_ms + self.lag_ms, ppm.round()));
            }
        }
        fn effective_ppm(&mut self, now_ms: u64) -> f64 {
            while let Some(&(at, ppm)) = self.pending.front() {
                if at <= now_ms {
                    self.applied_ppm = ppm;
                    self.pending.pop_front();
                } else {
                    break;
                }
            }
            self.crystal_ppm + self.applied_ppm
        }
    }

    /// Deterministic xorshift jitter, ±amp frames.
    fn corr_sim_noise(state: &mut u64, amp: f64) -> f64 {
        if amp == 0.0 {
            return 0.0;
        }
        *state ^= *state << 13;
        *state ^= *state >> 7;
        *state ^= *state << 17;
        ((*state as f64 / u64::MAX as f64) - 0.5) * 2.0 * amp
    }

    /// Run `secs` outer ticks, each over one second of inner render periods. Returns
    /// the ladder plus the published-correction / commanded-ppm / fill traces.
    fn run_correction_real(
        crystal: f64,
        compliant: bool,
        lag_ms: u64,
        noise_amp: f64,
        secs: usize,
    ) -> (HostClock, Vec<f64>, Vec<f64>, Vec<f64>) {
        let mut hc = HostClock::new(enabled_cfg());
        hc.startup_neutralize();
        let mut lane = RealLane::new();
        let mut host = SimHost::new(crystal, compliant, lag_ms);
        let inner_dt_ms = CORR_SIM_PERIOD / CORR_SIM_RATE * 1000.0; // ≈ 5.333 ms
        let inner_per_outer = (1000.0 / inner_dt_ms).round() as usize; // ≈ 188
        let mut rng: u64 = 0x9E37_79B9_7F4A_7C15;
        let mut now_ms = 0.0f64;
        let mut corr_trace = Vec::with_capacity(secs);
        let mut cmd_trace = Vec::with_capacity(secs);
        let mut fill_trace = Vec::with_capacity(secs);
        for sec in 1..=secs as u64 {
            for _ in 0..inner_per_outer {
                now_ms += inner_dt_ms;
                let h = host.effective_ppm(now_ms as u64);
                lane.step(h, corr_sim_noise(&mut rng, noise_amp));
            }
            let obs = Obs {
                playing: true,
                host_connected: true,
                preempted: false,
                steady: true,
                fill_frames: lane.fill,
                correction_ppm: lane.published_ppm(),
            };
            let t_ms = sec * 1000;
            for Action::WritePitch { ppm, .. } in hc.tick(obs, t_ms) {
                host.write_pitch(t_ms, ppm);
            }
            corr_trace.push(lane.published_ppm());
            cmd_trace.push(hc.commanded_ppm());
            fill_trace.push(lane.fill);
        }
        (hc, corr_trace, cmd_trace, fill_trace)
    }

    /// The oscillation magnitude that characterises a limit cycle.
    fn tail_p2p(trace: &[f64], n: usize) -> f64 {
        let tail = &trace[trace.len().saturating_sub(n)..];
        let max = tail.iter().cloned().fold(f64::MIN, f64::max);
        let min = tail.iter().cloned().fold(f64::MAX, f64::min);
        max - min
    }

    fn tail_mean(trace: &[f64], n: usize) -> f64 {
        let tail = &trace[trace.len().saturating_sub(n)..];
        tail.iter().sum::<f64>() / tail.len() as f64
    }

    #[test]
    fn correction_mode_compliant_host_probes_pass_and_locks_l0() {
        let (hc, ..) = run_correction_real(250.0, true, 200, 0.0, 40);
        assert_eq!(
            hc.probe_result(),
            ProbeResult::Pass,
            "a compliant host must pass the correction-mode probe against the real inner loop"
        );
        assert_eq!(hc.ladder(), Ladder::L0Locked);
        let ratio = hc.response_ratio().unwrap();
        assert!(
            ratio >= 0.5,
            "correction-mode response_ratio must pass (>= 0.5), got {ratio}"
        );
    }

    #[test]
    fn correction_mode_noncompliant_host_probes_fail_and_falls_to_l2() {
        // The correction stays near the crystal offset regardless of the step.
        let (hc, ..) = run_correction_real(250.0, false, 200, 0.0, 70);
        assert_eq!(
            hc.probe_result(),
            ProbeResult::Fail,
            "a non-compliant host must fail the correction-mode probe"
        );
        assert_eq!(hc.ladder(), Ladder::L2Fallback);
        assert_eq!(hc.demotions(), 1);
        assert_eq!(hc.commanded_ppm(), 0.0, "L2 commands neutral pitch");
        let ratio = hc.response_ratio().unwrap();
        assert!(
            ratio < 0.5,
            "non-compliant response_ratio must fail (< 0.5), got {ratio}"
        );
    }

    /// A lane that starts well BELOW its held target recovers by swinging the
    /// correction across its full authority. A probe window that lands inside that
    /// swing reads as a compliant response (#4659), so a host that ignores every pitch
    /// command must still reach the FAIL verdict, once the transient has settled.
    ///
    /// 2000 is large enough that a too short `PROBE_FILL_SETTLE_TIMEOUT_SECS`
    /// false-passes it.
    #[test]
    fn correction_mode_startup_deficit_never_false_passes_a_noncompliant_host() {
        for deficit in [0.0, 256.0, 900.0, 2000.0] {
            let mut hc = HostClock::new(enabled_cfg());
            hc.startup_neutralize();
            let mut lane = RealLane::new();
            lane.fill = CORR_SIM_TARGET_FILL - deficit;
            let mut host = SimHost::new(250.0, false, 200); // NON-compliant
            let inner_dt_ms = CORR_SIM_PERIOD / CORR_SIM_RATE * 1000.0;
            let inner_per_outer = (1000.0 / inner_dt_ms).round() as usize;
            let mut now_ms = 0.0f64;
            for sec in 1..=200u64 {
                for _ in 0..inner_per_outer {
                    now_ms += inner_dt_ms;
                    let h = host.effective_ppm(now_ms as u64);
                    lane.step(h, 0.0);
                }
                let obs = Obs {
                    playing: true,
                    host_connected: true,
                    preempted: false,
                    steady: true,
                    fill_frames: lane.fill,
                    correction_ppm: lane.published_ppm(),
                };
                let t_ms = sec * 1000;
                for Action::WritePitch { ppm, .. } in hc.tick(obs, t_ms) {
                    host.write_pitch(t_ms, ppm);
                }
                assert_ne!(
                    hc.ladder(),
                    Ladder::L0Locked,
                    "deficit={deficit}: a non-compliant host must never reach L0Locked via \
                     startup buffer recovery (t={sec}s fill={:.0} corr={:.1})",
                    lane.fill,
                    lane.published_ppm(),
                );
            }
            assert_eq!(
                hc.probe_result(),
                ProbeResult::Fail,
                "deficit={deficit}: once the recovery transient settles the terminal verdict \
                 must still correctly identify the non-compliant host"
            );
            assert_eq!(hc.ladder(), Ladder::L2Fallback);
        }
    }

    /// A capture-device reopen is a new hardware epoch: a FRESH probe with the full
    /// attempt budget, at neutral pitch.
    #[test]
    fn capture_generation_change_invalidates_l0_and_forces_fresh_probe() {
        let mut hc = HostClock::new(enabled_cfg());
        hc.startup_neutralize();
        drive_to_l0_correction(&mut hc, 100.0);
        assert_eq!(hc.ladder(), Ladder::L0Locked);

        let actions = hc.tick_with_control(obs_corr(0.0), 100_000, ready_control(2));
        assert_eq!(hc.ladder(), Ladder::Probing);
        assert_eq!(hc.probe_attempt(), 1);
        assert_eq!(hc.probe_retries(), 0);
        assert_eq!(hc.probe_result(), ProbeResult::None);
        assert_eq!(hc.fallback_reason(), FallbackReason::None);
        assert!(matches!(
            actions.last(),
            Some(Action::WritePitch { ppm, reset: true }) if *ppm == 0.0
        ));
    }

    /// A demoted ladder never silently re-probes mid-stream; it re-arms only when the
    /// session goes idle or the capture device reopens.
    #[test]
    fn l2_latches_and_rearms_only_on_a_real_epoch_boundary() {
        for rearm_by_idle in [true, false] {
            let mut hc = HostClock::new(enabled_cfg());
            hc.startup_neutralize();
            let mut t = 1u64;
            // The correction never moves with the step, so both attempts fail.
            while t < 140 && hc.ladder() != Ladder::L2Fallback {
                hc.tick_with_control(obs_corr(200.0), t * 1000, ready_control(1));
                t += 1;
            }
            assert_eq!(hc.ladder(), Ladder::L2Fallback);
            assert_eq!(hc.fallback_reason(), FallbackReason::ProbeNoncompliant);

            for _ in 0..15 {
                let actions = hc.tick_with_control(obs_corr(200.0), t * 1000, ready_control(1));
                assert!(actions.is_empty(), "no mid-stream re-probe or write");
                assert_eq!(hc.ladder(), Ladder::L2Fallback);
                t += 1;
            }
            let mut o = obs_corr(200.0);
            let generation = if rearm_by_idle {
                o.playing = false;
                1
            } else {
                2
            };
            let actions = hc.tick_with_control(o, t * 1000, ready_control(generation));
            assert_eq!(hc.ladder(), Ladder::Probing);
            assert_eq!(
                hc.probe_attempt(),
                1,
                "a real epoch boundary resets the attempt budget"
            );
            assert_eq!(hc.fallback_reason(), FallbackReason::None);
            assert!(matches!(
                actions.last(),
                Some(Action::WritePitch { ppm, reset: true }) if *ppm == 0.0
            ));
        }
    }

    /// Beyond the ±[`MAX_BIAS_PPM`] actuator authority, so the seed on L0 entry rails.
    const BEYOND_AUTHORITY_OFFSET_PPM: f64 = 1200.0;

    #[test]
    fn saturated_unfollowed_host_demotes_to_l2_midstream() {
        let mut hc = HostClock::new(enabled_cfg());
        hc.startup_neutralize();
        drive_to_l0_correction(&mut hc, BEYOND_AUTHORITY_OFFSET_PPM);
        assert_eq!(hc.ladder(), Ladder::L0Locked);
        assert_eq!(
            hc.commanded_ppm(),
            -MAX_BIAS_PPM,
            "a beyond-authority host rails the seed"
        );
        let demotions_before = hc.demotions();

        let mut neutral_after_demote = false;
        let mut t = 200u64;
        for _ in 0..(L2_SUSTAIN_TICKS + 5) {
            let actions = hc.tick(obs_corr(900.0), t * 1000);
            if hc.ladder() == Ladder::L2Fallback {
                neutral_after_demote = matches!(
                    actions.last(),
                    Some(Action::WritePitch { ppm, reset: true }) if *ppm == 0.0
                );
                break;
            }
            t += 1;
        }
        assert_eq!(hc.ladder(), Ladder::L2Fallback, "must demote mid-stream");
        assert_eq!(hc.demotions(), demotions_before + 1, "demotion counted");
        assert!(neutral_after_demote, "demotion forces neutral pitch");
    }

    /// Drift beyond authority AFTER the probe passed: the seed is small, so only the
    /// integral can rail the command (#3609, ADR-0214).
    #[test]
    fn beyond_authority_drift_after_a_passed_probe_still_demotes_to_l2() {
        let mut hc = HostClock::new(enabled_cfg());
        hc.startup_neutralize();
        // No crystal offset, so the seed is ~0.
        drive_to_l0_correction(&mut hc, 0.0);
        assert_eq!(hc.ladder(), Ladder::L0Locked);

        let mut demoted = false;
        for t in 200u64..800 {
            hc.tick(obs_corr(-500.0), t * 1000);
            if hc.ladder() == Ladder::L2Fallback {
                demoted = true;
                break;
            }
        }
        assert!(
            demoted,
            "a wrong-way host past the actuator bound must demote"
        );
        assert_eq!(hc.commanded_ppm(), 0.0, "demotion forces neutral pitch");
    }

    /// With a small probe the FLOOR governs. The command is railed in BOTH cases, so
    /// only the floor separates a sub-floor drift from an above-floor one.
    #[test]
    fn l2_demotion_threshold_is_floored_independent_of_probe_magnitude() {
        // probe_ppm/2 = 50 ppm, below the 100 ppm floor.
        for (drift_ppm, expect_demote) in [(70.0, false), (250.0, true)] {
            let mut cfg = enabled_cfg();
            cfg.probe_ppm = 100.0;
            let mut hc = HostClock::new(cfg);
            hc.startup_neutralize();
            // Lock beyond the actuator authority so the seed rails; the residual is the
            // drift under test.
            drive_to_l0_correction(&mut hc, MAX_BIAS_PPM + drift_ppm);
            assert_eq!(hc.ladder(), Ladder::L0Locked);
            assert_eq!(hc.commanded_ppm(), -MAX_BIAS_PPM, "the command is railed");

            // Settle the EW mean onto the drift. The lock transient decays through the
            // floor FROM ABOVE, so discard the evidence it accrues on the way down.
            let mut t = 200u64;
            for _ in 0..40 {
                hc.tick(obs_corr(drift_ppm), t * 1000);
                hc.l2_evidence_ticks = 0;
                t += 1;
            }
            assert_eq!(hc.ladder(), Ladder::L0Locked, "still locked and railed");

            for _ in 0..(L2_SUSTAIN_TICKS + 5) {
                hc.tick(obs_corr(drift_ppm), t * 1000);
                t += 1;
            }
            assert_eq!(
                hc.ladder() == Ladder::L2Fallback,
                expect_demote,
                "a {drift_ppm} ppm drift against the {L2_SLOPE_FLOOR_PPM} ppm floor"
            );
        }
    }

    #[test]
    fn steady_state_suppresses_writes() {
        let mut hc = HostClock::new(enabled_cfg());
        hc.startup_neutralize();
        drive_to_l0_correction(&mut hc, 0.0);
        assert_eq!(hc.ladder(), Ladder::L0Locked);

        let mut writes = 0usize;
        let mut t = 200u64;
        for _ in 0..60 {
            let actions = hc.tick(obs_corr(0.0), t * 1000);
            writes += actions
                .iter()
                .filter(|a| matches!(a, Action::WritePitch { reset: false, .. }))
                .count();
            t += 1;
        }
        assert!(
            writes <= 5,
            "steady state should barely write, got {writes}"
        );
    }

    /// A host that stops following by less than the L2 threshold holds the command at
    /// the clamp without a demotion, and the command leaves the clamp as soon as the
    /// error reverses.
    #[test]
    fn a_long_unfollowed_drift_does_not_wind_the_command_past_the_clamp() {
        let mut hc = HostClock::new(enabled_cfg());
        hc.startup_neutralize();
        drive_to_l0_correction(&mut hc, 0.0);
        let mut t = 200u64;
        let mut hold = |hc: &mut HostClock, correction_ppm: f64, ticks: usize| {
            for _ in 0..ticks {
                hc.tick(obs_corr(correction_ppm), t * 1000);
                t += 1;
            }
        };
        hold(&mut hc, 100.0, 1200);
        assert_eq!(hc.ladder(), Ladder::L0Locked);
        assert_eq!(hc.commanded_ppm(), -MAX_BIAS_PPM);

        hold(&mut hc, -100.0, 10);
        assert!(hc.commanded_ppm() > -MAX_BIAS_PPM);
        assert_eq!(hc.ladder(), Ladder::L0Locked);
    }

    #[test]
    fn first_probe_failure_is_retryable_neutral_and_nonterminal() {
        let mut hc = HostClock::new(enabled_cfg());
        hc.startup_neutralize();
        let mut failure_actions = Vec::new();
        for t in 1u64..60 {
            let actions = hc.tick(obs_corr(200.0), t * 1000);
            if hc.last_attempt_result == ProbeAttemptResult::RetryableFail {
                failure_actions = actions;
                break;
            }
        }
        assert_eq!(hc.ladder(), Ladder::Probing);
        assert_eq!(hc.probe_phase, ProbePhase::RetryWait);
        assert_eq!(hc.probe_attempt(), 2);
        assert_eq!(hc.probe_retries(), 1);
        assert_eq!(hc.probe_result(), ProbeResult::None);
        assert_eq!(hc.demotions(), 0);
        assert_eq!(hc.fallback_reason(), FallbackReason::None);
        assert!(matches!(
            failure_actions.last(),
            Some(Action::WritePitch { ppm, reset: true }) if *ppm == 0.0
        ));
    }

    /// A host that only starts following after the first attempt.
    #[test]
    fn second_attempt_can_pass_after_one_retry() {
        let mut hc = HostClock::new(enabled_cfg());
        hc.startup_neutralize();
        let mut follow_command = false;
        for t in 1u64..120 {
            let corr = 200.0
                + if follow_command {
                    hc.commanded_ppm()
                } else {
                    0.0
                };
            hc.tick(obs_corr(corr), t * 1000);
            if hc.last_attempt_result == ProbeAttemptResult::RetryableFail {
                follow_command = true;
            }
            if hc.probe_result() == ProbeResult::Pass {
                break;
            }
        }
        assert_eq!(hc.probe_result(), ProbeResult::Pass);
        assert_eq!(hc.ladder(), Ladder::L0Locked);
        assert_eq!(hc.probe_attempt(), 2);
        assert_eq!(hc.probe_retries(), 1);
        assert_eq!(hc.demotions(), 0);
    }

    /// A declared fill ramp is not a measurement: the hold must freeze the command, the
    /// EW means and the L2 evidence.
    #[test]
    fn a_declared_ramp_holds_the_correction_servo_instead_of_winding_it() {
        let mut hc = HostClock::new(enabled_cfg());
        hc.startup_neutralize();
        drive_to_l0_correction(&mut hc, 0.0);
        assert_eq!(hc.ladder(), Ladder::L0Locked, "must lock before the hold");

        // Wind the integrator, then seed a PART-BUILT demotion run, which the hold must
        // DISCARD.
        let mut t = 100u64;
        for _ in 0..20 {
            let mut o = obs(true, true, 384.0);
            o.correction_ppm = -500.0;
            hc.tick(o, t * 1000);
            t += 1;
        }
        assert!(hc.commanded_ppm().abs() > 1.0, "the servo built no command");
        hc.l2_evidence_ticks = L2_SUSTAIN_TICKS - 1;

        let held_cmd = hc.commanded_ppm();
        let held_corr = hc.last_correction_ppm;
        // A still-locked snap-back: the lane's ratio railed at its own authority for a
        // long window.
        for t in 500u64..560 {
            let mut o = obs_not_steady(true, true, 5_000.0);
            o.correction_ppm = -500.0;
            hc.tick(o, t * 1000);
        }
        assert_eq!(hc.ladder(), Ladder::L0Locked, "a hold must not demote");
        assert_eq!(hc.commanded_ppm(), held_cmd, "the last command must stand");
        assert_eq!(
            hc.last_correction_ppm, held_corr,
            "a held tick must not move the EW correction mean"
        );
        assert_eq!(
            hc.l2_evidence_ticks, 0,
            "a hold discards the part-built demotion run rather than resuming it"
        );

        for t in 560u64..565 {
            let mut o = obs(true, true, 384.0);
            o.correction_ppm = 500.0;
            hc.tick(o, t * 1000);
        }
        assert_ne!(
            hc.last_correction_ppm, held_corr,
            "a measured tick must move the EW correction mean"
        );
        assert_ne!(
            hc.commanded_ppm(),
            held_cmd,
            "a measured tick must move the servo"
        );
    }

    /// An idle lane is never `steady`.
    #[test]
    fn hold_is_reported_only_inside_a_session() {
        for (label, session, steady, active, ticks) in [
            ("idle", false, false, false, 0u64),
            ("session_steady", true, true, false, 0),
            ("session_not_steady", true, false, true, 30),
        ] {
            let mut hc = HostClock::new(enabled_cfg());
            hc.startup_neutralize();
            for t in 1u64..=30 {
                let o = obs_steady(session, session, 384.0, steady);
                hc.tick(o, t * 1000);
            }
            let parsed = hc.status_fragment();
            assert_eq!(parsed["hold"]["active"].as_bool(), Some(active), "{label}");
            assert_eq!(parsed["hold"]["ticks"].as_u64(), Some(ticks), "{label}");
            assert_eq!(
                parsed["hold"]["reason"].as_str(),
                if active { Some("not_steady") } else { None },
                "{label}"
            );
        }
    }

    /// The hold must NOT reach the probe's gates: a refill window that opens while
    /// Probing would stall the re-probe a demotion just asked for.
    #[test]
    fn a_declared_ramp_while_probing_does_not_stall_the_probe() {
        let mut hc = HostClock::new(enabled_cfg());
        hc.startup_neutralize();
        // Never steady, for the whole settle + baseline window.
        for t in 1u64..=(PROBE_SETTLE_SECS + PROBE_BASELINE_SECS + 2) {
            let mut o = obs_not_steady(true, true, 384.0);
            o.correction_ppm = -500.0;
            hc.tick(o, t * 1000);
        }
        assert!(
            !hc.probe_waiting_for_lock(),
            "a declared ramp must not hold the probe in AwaitLock"
        );
        assert_eq!(hc.ladder(), Ladder::Probing, "the probe is still measuring");
    }

    #[test]
    fn correction_mode_l0_servo_drives_correction_toward_zero() {
        for offset in [-250.0, 20.0, 250.0] {
            let (hc, corr, cmd, _fill) = run_correction_real(offset, true, 200, 0.0, 900);
            assert_eq!(
                hc.ladder(),
                Ladder::L0Locked,
                "must stay L0 through convergence at crystal {offset}"
            );
            let tail_corr = tail_mean(&corr, 300).abs();
            assert!(
                tail_corr < offset.abs() * 0.25 + 5.0,
                "L0 servo must drive |correction| well below the initial offset \
                 {offset}; tail |correction| mean was {tail_corr}"
            );
            let corr_p2p = tail_p2p(&corr, 300);
            let cmd_p2p = tail_p2p(&cmd, 300);
            assert!(
                corr_p2p < 40.0,
                "correction must not limit-cycle at crystal {offset}; tail corr_p2p={corr_p2p} ppm"
            );
            assert!(
                cmd_p2p < 40.0,
                "command must not limit-cycle at crystal {offset}; tail cmd_p2p={cmd_p2p} ppm"
            );
            let tail_cmd = tail_mean(&cmd, 300);
            assert!(
                (tail_cmd + offset).abs() < 60.0,
                "settled command {tail_cmd} should ~cancel the crystal offset {offset}"
            );
            assert!(cmd.iter().all(|c| c.abs() <= MAX_BIAS_PPM + 1e-6));
        }
    }

    #[test]
    fn correction_mode_l0_does_not_limit_cycle_under_lag_noise_and_long_soak() {
        // The noise variant is allowed a wider (but still bounded) band, because the
        // injected jitter itself propagates into the observable.
        struct Case {
            crystal: f64,
            lag_ms: u64,
            noise: f64,
            secs: usize,
            corr_p2p_max: f64,
            cmd_p2p_max: f64,
        }
        let cases = [
            Case {
                crystal: 20.0,
                lag_ms: 0,
                noise: 0.0,
                secs: 900,
                corr_p2p_max: 40.0,
                cmd_p2p_max: 40.0,
            },
            Case {
                crystal: 20.0,
                lag_ms: 200,
                noise: 0.0,
                secs: 900,
                corr_p2p_max: 40.0,
                cmd_p2p_max: 40.0,
            },
            Case {
                crystal: -250.0,
                lag_ms: 200,
                noise: 0.0,
                secs: 900,
                corr_p2p_max: 40.0,
                cmd_p2p_max: 40.0,
            },
            Case {
                crystal: 250.0,
                lag_ms: 1000,
                noise: 0.0,
                secs: 900,
                corr_p2p_max: 40.0,
                cmd_p2p_max: 40.0,
            },
            // Near the ±500 ppm inner authority.
            Case {
                crystal: 450.0,
                lag_ms: 200,
                noise: 0.0,
                secs: 900,
                corr_p2p_max: 40.0,
                cmd_p2p_max: 40.0,
            },
            Case {
                crystal: 250.0,
                lag_ms: 200,
                noise: 0.5,
                secs: 900,
                corr_p2p_max: 250.0,
                cmd_p2p_max: 120.0,
            },
            // Long soak.
            Case {
                crystal: 20.0,
                lag_ms: 200,
                noise: 0.0,
                secs: 3600,
                corr_p2p_max: 40.0,
                cmd_p2p_max: 40.0,
            },
        ];
        for c in cases {
            let (hc, corr, cmd, _fill) =
                run_correction_real(c.crystal, true, c.lag_ms, c.noise, c.secs);
            assert_eq!(
                hc.ladder(),
                Ladder::L0Locked,
                "must stay L0 (no spurious demotion) at crystal {} lag {}ms noise {}",
                c.crystal,
                c.lag_ms,
                c.noise
            );
            let corr_p2p = tail_p2p(&corr, 300);
            let cmd_p2p = tail_p2p(&cmd, 300);
            assert!(
                corr_p2p < c.corr_p2p_max,
                "correction limit-cycles at crystal {} lag {}ms noise {}: tail corr_p2p={corr_p2p} ppm (max {})",
                c.crystal, c.lag_ms, c.noise, c.corr_p2p_max
            );
            assert!(
                cmd_p2p < c.cmd_p2p_max,
                "command limit-cycles at crystal {} lag {}ms noise {}: tail cmd_p2p={cmd_p2p} ppm (max {})",
                c.crystal, c.lag_ms, c.noise, c.cmd_p2p_max
            );
        }
    }

    #[test]
    fn pinned_constants_match_contract() {
        assert_eq!(PITCH_NEUTRAL, 1_000_000);
        assert_eq!(MAX_BIAS_PPM, 1000.0);
        assert_eq!(WRITE_EPSILON_PPM, 10.0);
        assert_eq!(WRITE_MIN_INTERVAL_MS, 1000);
        assert_eq!(TICK_INTERVAL_MS, 1000);
        assert_eq!(L2_SUSTAIN_TICKS, 10);
        assert_eq!(L2_SLOPE_FLOOR_PPM, 100.0);
        assert_eq!(MAX_PROBE_ATTEMPTS, 2);
        assert_eq!(PROBE_RETRY_SETTLE_SECS, 10);
    }

    #[test]
    fn ctl_value_neutral_and_clamped() {
        assert_eq!(ppm_to_ctl_value(0.0), 1_000_000);
        assert_eq!(ppm_to_ctl_value(300.0), 1_000_300);
        assert_eq!(ppm_to_ctl_value(-300.0), 999_700);
        assert_eq!(ppm_to_ctl_value(1.0e9), 1_005_000);
        assert_eq!(ppm_to_ctl_value(-1.0e9), 750_000);
    }

    #[test]
    fn ctl_card_derivation_handles_common_forms() {
        assert_eq!(ctl_card_from_capture("hw:UAC2Gadget"), "hw:UAC2Gadget");
        assert_eq!(ctl_card_from_capture("plughw:UAC2Gadget"), "hw:UAC2Gadget");
        assert_eq!(
            ctl_card_from_capture("hw:CARD=UAC2Gadget,DEV=0"),
            "hw:UAC2Gadget"
        );
        assert_eq!(ctl_card_from_capture("hw:UAC2Gadget,0"), "hw:UAC2Gadget");
        assert_eq!(ctl_card_from_capture("hw:UAC2Gadget,0,0"), "hw:UAC2Gadget");
    }

    #[test]
    fn clamp_bias_bounds_and_handles_nonfinite() {
        assert_eq!(clamp_bias(1500.0), 1000.0);
        assert_eq!(clamp_bias(-1500.0), -1000.0);
        assert_eq!(clamp_bias(f64::NAN), 0.0);
        assert_eq!(clamp_bias(250.0), 250.0);
    }

    #[test]
    fn disabled_feature_only_neutralizes_at_startup() {
        let mut cfg = enabled_cfg();
        cfg.enabled = false;
        let mut hc = HostClock::new(cfg);
        assert_eq!(
            hc.startup_neutralize(),
            Some(Action::WritePitch {
                ppm: 0.0,
                reset: true
            })
        );
        assert_eq!(hc.startup_neutralize(), None, "startup neutralize is once");
        for t in 0..50 {
            let a = hc.tick(obs(true, true, 400.0), t * 1000);
            assert!(a.is_empty(), "disabled feature must not command");
        }
        assert_eq!(hc.ladder(), Ladder::Disabled);
    }

    #[test]
    fn actuator_loss_aborts_measurement_without_consuming_attempt_and_recovers() {
        let mut hc = HostClock::new(enabled_cfg());
        hc.startup_neutralize();
        let mut t = 1u64;
        while hc.probe_phase != ProbePhase::Baseline {
            hc.tick_with_control(obs(true, true, 400.0), t * 1000, ready_control(1));
            t += 1;
        }
        let actions =
            hc.tick_with_control(obs(true, true, 400.0), t * 1000, unavailable_control(1));
        assert_eq!(hc.ladder(), Ladder::L2Fallback);
        assert_eq!(hc.fallback_reason(), FallbackReason::ActuatorUnavailable);
        assert_eq!(hc.probe_attempt(), 1);
        assert_eq!(hc.probe_retries(), 0);
        assert_eq!(hc.demotions(), 0);
        assert_eq!(hc.probe_result(), ProbeResult::None);
        assert_eq!(hc.last_attempt_result, ProbeAttemptResult::Aborted);
        assert!(matches!(
            actions.last(),
            Some(Action::WritePitch { ppm, reset: true }) if *ppm == 0.0
        ));

        t += 1;
        let recovered = hc.tick_with_control(obs(true, true, 400.0), t * 1000, ready_control(1));
        assert_eq!(hc.ladder(), Ladder::Probing);
        assert_eq!(hc.fallback_reason(), FallbackReason::None);
        assert_eq!(hc.probe_attempt(), 1);
        assert!(matches!(
            recovered.last(),
            Some(Action::WritePitch { ppm, reset: true }) if *ppm == 0.0
        ));
    }

    #[test]
    fn every_session_reprobes() {
        let mut hc = HostClock::new(enabled_cfg());
        hc.startup_neutralize();
        hc.tick(obs(true, true, 400.0), 1000);
        assert_eq!(hc.ladder(), Ladder::Probing);
        hc.tick(obs(false, true, 400.0), 2000);
        assert_eq!(hc.ladder(), Ladder::Probing);
        let t1 = hc.transitions();
        hc.tick(obs(true, true, 400.0), 3000);
        assert!(hc.transitions() >= t1, "a new session re-probes");
    }

    #[test]
    fn preempt_mid_measurement_aborts() {
        let mut hc = HostClock::new(enabled_cfg());
        hc.startup_neutralize();
        let mut t = 0u64;
        // Lock + settle + one baseline tick, so the probe is measuring.
        for _ in 0..(PROBE_SETTLE_SECS + 1) {
            t += 1;
            hc.tick(obs(true, true, 400.0), t * 1000);
        }
        assert_eq!(hc.ladder(), Ladder::Probing);
        assert!(!hc.probe_waiting_for_lock(), "baseline is in flight");
        t += 1;
        let mut ob = obs(true, true, 400.0);
        ob.preempted = true;
        let actions = hc.tick(ob, t * 1000);
        assert_eq!(hc.probe_result(), ProbeResult::Aborted);
        assert!(
            matches!(actions.last(), Some(Action::WritePitch { ppm, reset: true }) if *ppm == 0.0),
            "abort forces neutral pitch"
        );
    }

    /// No baseline was ever taken, so there is nothing to abort; the neutral pitch
    /// write still fires.
    #[test]
    fn end_session_in_await_lock_does_not_mark_aborted() {
        let mut hc = HostClock::new(enabled_cfg());
        hc.startup_neutralize();
        hc.tick(obs(true, true, 400.0), 1000);
        assert!(hc.probe_waiting_for_lock(), "still in AwaitLock");
        assert_eq!(hc.probe_result(), ProbeResult::None);
        let mut ob = obs(true, true, 400.0);
        ob.preempted = true;
        let actions = hc.tick(ob, 2000);
        assert_eq!(
            hc.probe_result(),
            ProbeResult::None,
            "await-lock end is not an abort (no measurement was in flight)"
        );
        assert!(
            matches!(actions.last(), Some(Action::WritePitch { ppm, reset: true }) if *ppm == 0.0),
            "session end still forces neutral pitch"
        );
    }

    /// On hardware the warmup fill ramp reads as a +1460 ppm rate. The lane does not
    /// report `playing` until that ramp has seated, so no session exists while it runs.
    #[test]
    fn probe_does_not_baseline_during_the_warmup_ramp() {
        let mut hc = HostClock::new(enabled_cfg());
        hc.startup_neutralize();
        for t in 1u64..=20 {
            let actions = hc.tick(obs(false, true, 70.0 * t as f64), t * 1000);
            assert_ne!(hc.ladder(), Ladder::L0Locked, "warmup ⇒ never locks");
            assert!(
                !hc.probe_waiting_for_lock(),
                "no session while the lane warms up"
            );
            if let Some(Action::WritePitch { ppm, .. }) = actions.last() {
                assert_eq!(*ppm, 0.0, "await-lock commands only neutral pitch");
            }
        }
        assert_eq!(
            hc.probe_result(),
            ProbeResult::None,
            "no verdict is reached while the lane never locks"
        );
    }

    #[test]
    fn settle_timer_uses_tick_clock_not_wall_time() {
        let mut hc = HostClock::new(enabled_cfg());
        hc.startup_neutralize();
        let mut t = 10u64;
        hc.tick(obs(true, true, 400.0), t * 1000);
        assert!(hc.probe_waiting_for_lock(), "just entered await-lock");
        t += 1;
        hc.tick(obs(true, true, 400.0), t * 1000);
        assert!(
            hc.probe_waiting_for_lock(),
            "1 s of lock is below the {PROBE_SETTLE_SECS}s settle ⇒ still waiting"
        );
        t += 1;
        hc.tick(obs(true, true, 400.0), t * 1000);
        assert!(
            !hc.probe_waiting_for_lock(),
            "at the settle boundary the baseline starts"
        );
        assert_eq!(hc.ladder(), Ladder::Probing, "baselining is still Probing");
    }

    /// A LOCKED lane with this live correction ppm.
    fn obs_corr(correction_ppm: f64) -> Obs {
        Obs {
            playing: true,
            host_connected: true,
            preempted: false,
            steady: true,
            fill_frames: 400.0,
            correction_ppm,
        }
    }

    /// A rail gate on the settle would deadlock a host beyond the ±500 ppm inner
    /// authority (see `settle_regime_ok`).
    #[test]
    fn correction_probe_settle_accrues_at_the_rail() {
        let mut hc = HostClock::new(enabled_cfg());
        hc.startup_neutralize();
        let mut t = 0u64;
        // Locked AND railed from the first tick, whatever the step ⇒ FAIL; what is
        // pinned is that a VERDICT is reached. A COMPLIANT railed host is covered by
        // `beyond_authority_railed_host_probes_pass_then_fail`.
        let window = (PROBE_SETTLE_SECS + PROBE_BASELINE_SECS + CORRECTION_PROBE_STEP_SECS)
            * MAX_PROBE_ATTEMPTS as u64
            + PROBE_RETRY_SETTLE_SECS
            + 5;
        for step in 0..window {
            t += 1;
            hc.tick(obs_corr(-500.0), t * 1000);
            if step == PROBE_SETTLE_SECS {
                assert!(
                    !hc.probe_waiting_for_lock(),
                    "lock-only settle: a railed-but-locked correction leaves AwaitLock \
                     after the settle window (it does NOT deadlock)"
                );
            }
        }
        assert_eq!(
            hc.probe_result(),
            ProbeResult::Fail,
            "a non-responsive pinned rail baselines, steps, and FAILS (fail-biased) — \
             a verdict IS reached, no deadlock"
        );
        assert_eq!(hc.ladder(), Ladder::L2Fallback);
        assert_eq!(hc.demotions(), 1);
    }

    /// A host +600 ppm fast is BEYOND the ±500 ppm inner authority, so its correction
    /// (`excess + applied pitch`, clamped) rails at +500 under neutral pitch. Commanded
    /// −300, a COMPLIANT one shows +300, a visible response; a NON-compliant one stays
    /// pinned at +500, ratio ≈ 0.
    #[test]
    fn beyond_authority_railed_host_probes_pass_then_fail() {
        fn run(excess_ppm: f64, compliant: bool) -> HostClock {
            let mut hc = HostClock::new(enabled_cfg());
            hc.startup_neutralize();
            let total = (PROBE_SETTLE_SECS + PROBE_BASELINE_SECS + CORRECTION_PROBE_STEP_SECS)
                * MAX_PROBE_ATTEMPTS as u64
                + PROBE_RETRY_SETTLE_SECS
                + 6;
            for t in 1u64..=total {
                let applied = if compliant { hc.commanded_ppm() } else { 0.0 };
                let corr = (excess_ppm + applied).clamp(-500.0, 500.0);
                hc.tick(obs_corr(corr), t * 1000);
            }
            hc
        }

        // Hardware analogue: baseline 500 → step 258, ratio 0.807.
        let hc_ok = run(600.0, true);
        assert_eq!(
            hc_ok.probe_result(),
            ProbeResult::Pass,
            "a COMPLIANT beyond-authority host must PASS from a railed baseline — \
             the away-from-rail step makes the clipped baseline measurable"
        );
        assert_eq!(hc_ok.ladder(), Ladder::L0Locked);
        assert!(
            !hc_ok.probe_waiting_for_lock(),
            "the railed settle accrued and the probe ran (no deadlock)"
        );
        let ratio_ok = hc_ok.response_ratio().unwrap();
        assert!(
            ratio_ok >= 0.5,
            "compliant railed response_ratio must pass (>= 0.5), got {ratio_ok}"
        );

        let hc_bad = run(600.0, false);
        assert_eq!(
            hc_bad.probe_result(),
            ProbeResult::Fail,
            "a NON-compliant beyond-authority host must still FAIL — a clipped \
             baseline understates demand and is fail-biased, never pass-biased"
        );
        assert_eq!(hc_bad.ladder(), Ladder::L2Fallback);
        assert_eq!(hc_bad.commanded_ppm(), 0.0, "L2 commands neutral pitch");
        let ratio_bad = hc_bad.response_ratio().unwrap();
        assert!(
            ratio_bad < 0.5,
            "non-compliant railed response_ratio must fail (< 0.5), got {ratio_bad}"
        );
    }

    /// A stop and a new start inside ~1 s must not leave the ladder parked in AwaitLock
    /// with a live session. Each of the two sessions, railed beyond the inner
    /// authority, must reach a verdict on its own.
    #[test]
    fn defect_f_fast_stop_start_does_not_deadlock_await_lock() {
        // Rails at +500 at the baseline and unrails under the servo.
        let excess = 600.0;
        let mut hc = HostClock::new(enabled_cfg());
        hc.startup_neutralize();
        let mut t = 0u64;
        let tick_corr = |hc: &mut HostClock, t: &mut u64| {
            *t += 1;
            let applied = hc.commanded_ppm();
            let corr = (excess + applied).clamp(-500.0, 500.0);
            hc.tick(obs_corr(corr), *t * 1000)
        };

        let window = PROBE_SETTLE_SECS + PROBE_BASELINE_SECS + CORRECTION_PROBE_STEP_SECS + 4;
        for step in 0..window {
            tick_corr(&mut hc, &mut t);
            if step >= PROBE_SETTLE_SECS {
                assert!(
                    !hc.probe_waiting_for_lock(),
                    "F: a railing-but-locked session must LEAVE AwaitLock after the \
                     settle window — the #1167 fix; the old guard deadlocked here"
                );
            }
        }
        assert_ne!(
            hc.ladder(),
            Ladder::Probing,
            "F: session 1 reached a verdict (L0/L2), not stuck Probing/AwaitLock"
        );

        // ONE stop tick, immediately followed by a start.
        let mut stop = obs_corr(500.0);
        stop.playing = false;
        t += 1;
        hc.tick(stop, t * 1000);
        assert!(
            !hc.probe_waiting_for_lock(),
            "F: the stop tick ended the active session (armed for the next, idle)"
        );

        // `transitions()` is not the re-arm signal: the ladder is already Probing.
        tick_corr(&mut hc, &mut t);
        assert!(
            hc.probe_waiting_for_lock(),
            "F: session 2's rising edge re-armed the probe (session_active + AwaitLock \
             live) — a fresh session_start, not a dead-in-await_lock carryover"
        );
        for step in 1..window {
            tick_corr(&mut hc, &mut t);
            if step >= PROBE_SETTLE_SECS {
                assert!(
                    !hc.probe_waiting_for_lock(),
                    "F: session 2 also leaves AwaitLock — the observation feed is \
                     alive, NOT dead-in-await_lock as the incident showed"
                );
            }
        }
        assert_ne!(
            hc.ladder(),
            Ladder::Probing,
            "F: session 2 reached a verdict — no perpetual AwaitLock deadlock"
        );
    }

    /// A lane that unlocks DURING the baseline ends the session at neutral pitch
    /// without a demotion, and the next one needs a full settle before it baselines
    /// again.
    #[test]
    fn lock_loss_during_baseline_restarts_the_wait() {
        let mut hc = HostClock::new(enabled_cfg());
        hc.startup_neutralize();
        let mut t = 0u64;
        for _ in 0..(PROBE_SETTLE_SECS + 1) {
            t += 1;
            hc.tick(obs(true, true, 400.0), t * 1000);
        }
        assert!(!hc.probe_waiting_for_lock(), "baseline has started");
        assert_eq!(hc.ladder(), Ladder::Probing);
        t += 1;
        let actions = hc.tick(obs(false, true, 400.0), t * 1000);
        assert!(
            !hc.probe_waiting_for_lock(),
            "the lane stopping ends the session outright"
        );
        assert_eq!(
            hc.ladder(),
            Ladder::Probing,
            "no demotion to L2 on warmup re-entry"
        );
        assert_ne!(hc.ladder(), Ladder::L2Fallback);
        assert!(
            matches!(actions.last(), Some(Action::WritePitch { ppm, reset: true }) if *ppm == 0.0),
            "restart forces neutral pitch"
        );
        t += 1;
        hc.tick(obs(true, true, 400.0), t * 1000);
        assert!(
            hc.probe_waiting_for_lock(),
            "one lock tick after a restart is below the settle window"
        );
    }

    #[test]
    fn waiting_for_lock_is_false_when_not_probing() {
        let hc = HostClock::new(enabled_cfg());
        assert!(
            !hc.probe_waiting_for_lock(),
            "Disabled ladder is not waiting for lock"
        );
        assert_eq!(hc.status_fragment()["probe"]["waiting_for_lock"], false);
    }

    #[test]
    fn waiting_for_lock_is_false_while_idle_between_sessions() {
        let mut hc = HostClock::new(enabled_cfg());
        hc.startup_neutralize();
        hc.tick(obs(true, true, 400.0), 1000);
        assert!(
            hc.probe_waiting_for_lock(),
            "live session ⇒ waiting is true"
        );
        hc.tick(obs(false, true, 400.0), 2000);
        assert_eq!(hc.ladder(), Ladder::Probing, "parked in Probing while idle");
        assert!(
            !hc.probe_waiting_for_lock(),
            "idle box is NOT waiting for lock (no live session)"
        );
        assert_eq!(hc.status_fragment()["probe"]["waiting_for_lock"], false);
        hc.tick(obs(true, true, 400.0), 3000);
        assert!(
            hc.probe_waiting_for_lock(),
            "next session's rising edge re-enters the wait"
        );
    }

    #[test]
    fn reset_writes_bypass_suppression() {
        let mut hc = HostClock::new(enabled_cfg());
        // A forced write even though last==0.
        let a = hc.startup_neutralize().unwrap();
        assert_eq!(
            a,
            Action::WritePitch {
                ppm: 0.0,
                reset: true
            }
        );
        let exit = hc.neutralize_for_exit("shutdown");
        assert_eq!(
            exit,
            Action::WritePitch {
                ppm: 0.0,
                reset: true
            }
        );
        assert_eq!(hc.ladder(), Ladder::Disabled);
    }

    #[test]
    fn every_exit_path_forces_neutral_write() {
        let mut hc = HostClock::new(enabled_cfg());
        assert!(matches!(
            hc.startup_neutralize(),
            Some(Action::WritePitch { ppm, reset: true }) if ppm == 0.0
        ));

        let mut hc = HostClock::new(enabled_cfg());
        hc.startup_neutralize();
        assert!(matches!(
            hc.neutralize_for_exit("shutdown"),
            Action::WritePitch { ppm, reset: true } if ppm == 0.0
        ));

        // Demotion.
        let (hc, ..) = run_correction_real(250.0, false, 200, 0.0, 70);
        assert_eq!(hc.ladder(), Ladder::L2Fallback);
        assert_eq!(hc.commanded_ppm(), 0.0, "demotion forces neutral pitch");

        // (d) idle boundary forces neutral.
        let mut hc = HostClock::new(enabled_cfg());
        hc.startup_neutralize();
        hc.tick(obs(true, true, 400.0), 1000);
        let idle = hc.tick(obs(false, true, 400.0), 2000);
        assert!(
            matches!(idle.last(), Some(Action::WritePitch { ppm, reset: true }) if *ppm == 0.0),
            "idle forces neutral pitch"
        );
    }

    // ---- STATUS fragment ---------------------------------------------------

    #[test]
    fn host_clock_fragment_shape_is_stable() {
        let mut cfg = enabled_cfg();
        cfg.enabled = false;
        let expected: Value = serde_json::from_str(
            r#"{"enabled":false,"ladder":"disabled","fallback_reason":null,"pitch_ppm_commanded":0.0,"fill_frames":0,"correction_ppm":0.00,"hold":{"active":false,"ticks":0,"reason":null},"actuator":{"ready":false,"capture_generation":0,"control_generation":null,"refreshes":0,"open_failures":0,"write_failures":0},"probe":{"phase":null,"attempt":1,"max_attempts":2,"last_attempt_result":"none","last_attempt_response_ratio":null,"final_result":"none","final_response_ratio":null,"retries":0,"waiting_for_lock":false},"demotions":0,"transitions":0,"last_transition_reason":"startup"}"#,
        )
        .unwrap();
        assert_eq!(HostClock::new(cfg).status_fragment(), expected);
    }

    #[test]
    fn ladder_tokens_match_contract() {
        assert_eq!(Ladder::Disabled.as_str(), "disabled");
        assert_eq!(Ladder::Probing.as_str(), "probing");
        assert_eq!(Ladder::L0Locked.as_str(), "l0_locked");
        assert_eq!(Ladder::L2Fallback.as_str(), "l2_fallback");
    }

    #[test]
    fn probe_result_tokens_match_contract() {
        assert_eq!(ProbeResult::None.as_str(), "none");
        assert_eq!(ProbeResult::Pass.as_str(), "pass");
        assert_eq!(ProbeResult::Fail.as_str(), "fail");
        assert_eq!(ProbeResult::Aborted.as_str(), "aborted");
        assert_eq!(ProbeAttemptResult::RetryableFail.as_str(), "retryable_fail");
        assert_eq!(ProbePhase::AwaitLock.as_str(), "await_lock");
        assert_eq!(ProbePhase::Baseline.as_str(), "baseline");
        assert_eq!(ProbePhase::Step.as_str(), "step");
        assert_eq!(ProbePhase::RetryWait.as_str(), "retry_wait");
        assert_eq!(FallbackReason::None.as_str(), None);
        assert_eq!(
            FallbackReason::ProbeNoncompliant.as_str(),
            Some("probe_noncompliant")
        );
        assert_eq!(
            FallbackReason::LostAuthority.as_str(),
            Some("lost_authority")
        );
        assert_eq!(
            FallbackReason::ActuatorUnavailable.as_str(),
            Some("actuator_unavailable")
        );
    }

    // ---- Ctl-write serialization (mock) ------------------------------------

    struct MockPitchCtl {
        writes: Vec<i64>,
    }
    impl PitchCtl for MockPitchCtl {
        fn write(&mut self, value: i64) -> Result<(), String> {
            self.writes.push(value);
            Ok(())
        }
    }

    /// All writes flow through ONE PitchCtl handle; the ladder emits at most one
    /// WritePitch per tick, and the actuator translates each to a single ctl
    /// write. This mirrors the owning thread's single-writer structure.
    #[test]
    fn all_writes_go_through_one_ctl_at_one_per_tick() {
        let mut hc = HostClock::new(enabled_cfg());
        let mut ctl = MockPitchCtl { writes: Vec::new() };
        // Startup neutralize → one write.
        if let Some(Action::WritePitch { ppm, .. }) = hc.startup_neutralize() {
            ctl.write(ppm_to_ctl_value(ppm)).unwrap();
        }
        for t in 1u64..40 {
            let actions = hc.tick(obs(true, true, 400.0), t * 1000);
            // At most one pitch write per tick.
            assert!(
                actions
                    .iter()
                    .filter(|a| matches!(a, Action::WritePitch { .. }))
                    .count()
                    <= 1,
                "at most one ctl write per tick"
            );
            for a in actions {
                let Action::WritePitch { ppm, .. } = a;
                ctl.write(ppm_to_ctl_value(ppm)).unwrap();
            }
        }
        // First write is neutral.
        assert_eq!(ctl.writes[0], 1_000_000);
        // Every written value is inside the hw range.
        assert!(ctl
            .writes
            .iter()
            .all(|&v| (750_000..=1_005_000).contains(&v)));
    }

    // ---- Helpers -----------------------------------------------------------

    /// Fast-forward a HostClock into L0_LOCKED with a compliant probe at the
    /// given crystal offset, so servo tests can isolate the locked loop. The
    /// compliant host's resampler correction follows the commanded pitch
    /// one-for-one (`correction = crystal + commanded`), so the probe reads a
    /// response ratio of ~1 and passes.
    fn drive_to_l0_correction(hc: &mut HostClock, offset_ppm: f64) {
        let ticks = PROBE_SETTLE_SECS + PROBE_BASELINE_SECS + CORRECTION_PROBE_STEP_SECS + 3;
        for t in 1u64..=ticks {
            let mut o = obs(true, true, 384.0);
            o.correction_ppm = offset_ppm + hc.commanded_ppm();
            hc.tick(o, t * 1000);
        }
    }
}
