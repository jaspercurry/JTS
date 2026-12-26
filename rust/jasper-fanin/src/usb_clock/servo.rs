// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

//! Host-slaved USB clock: steers the UAC2 gadget's asynchronous feedback endpoint, the
//! writable ALSA control `"Capture Pitch 1000000"` (iface=PCM), so the HOST (Mac /
//! Windows PC) matches OUR DAC rate.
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
//! On entering `L0_LOCKED` the commanded bias is seeded with the negated correction,
//! because the slow integral alone cannot null a standing offset before the 3×256-frame
//! gadget ring rails. The commanded bias is itself the integrator, clamped on every
//! step to ±[`MAX_BIAS_PPM`], so it cannot wind up past the actuator (ADR-0516).
//!
//! No test signal asks whether the host follows: a host that ignores the feedback
//! drives the command to its limit with the error still there, and that demotes it
//! (ADR-0523).
//!
//! # Cross-platform conditions
//!
//! - **macOS**: honors asynchronous feedback well (the gold path).
//! - **Windows** (`usbaudio2.sys`): honors feedback dynamically but with a ~163 ppm
//!   reaction deadband, and IGNORES commanded values outside roughly nominal ±1
//!   sample/interval, so the steady-state commanded bias MUST stay inside a ±1000 ppm
//!   validity window (enforced by [`MAX_BIAS_PPM`]).

use jasper_daemon::json::round_to;
use serde_json::{json, Value};

/// 1× nominal, no bias: writing this un-slaves the host. The ctl range is
/// 750000..1005000 (kernel 6.12.75).
pub const PITCH_NEUTRAL: i64 = 1_000_000;
pub const PITCH_CONTROL: &str = "Capture Pitch 1000000";

/// Servo clamp in ppm: the Windows validity window, INTENTIONALLY tighter than the
/// hardware ctl range (−250000 to +5000 ppm). `usbaudio2.sys` silently ignores a value
/// outside it.
pub const MAX_BIAS_PPM: f64 = 1000.0;

/// A new command within this many ppm of the last WRITTEN value is not written. Reset
/// paths bypass this.
pub const WRITE_EPSILON_PPM: f64 = 10.0;

/// Minimum interval between non-reset ctl writes. Reset paths (startup / shutdown /
/// demotion / idle / lock) bypass this.
pub const WRITE_MIN_INTERVAL_MS: u64 = 1000;

/// The owning thread wakes more often; the ladder advances once per this interval.
pub const TICK_INTERVAL_MS: u64 = 1000;

/// This many consecutive ticks with a SATURATED command and a correction still past
/// [`LOST_AUTHORITY_PPM`] in the uncorrected direction demote the ladder.
pub const L2_SUSTAIN_TICKS: u32 = 10;

/// The correction that a saturated command may leave behind, in ppm. A host that ignores
/// the command keeps its whole crystal offset, so this must be smaller than most of
/// them. The lane resampler carries what stays below it.
pub const LOST_AUTHORITY_PPM: f64 = 20.0;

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

/// The lock authority: THIS enum decides whether the speaker trusts the host to follow
/// the feedback.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Ladder {
    /// Feature off, no session yet, or shut down. Pitch neutral, no servo.
    Disabled,
    /// Idle between sessions, or in a session whose lane fill still moves. Pitch
    /// neutral.
    Waiting,
    /// The servo is steering the host.
    L0Locked,
    /// Pitch is neutral. Host evidence stays latched for the stream, while an actuator
    /// outage may recover inside the same stream.
    L2Fallback,
}

/// Why the ladder is in [`Ladder::L2Fallback`]: latched host evidence and a recoverable
/// local actuator outage are the same level but different causes.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum FallbackReason {
    None,
    /// The host does not follow a saturated command.
    LostAuthority,
    /// The local pitch control is absent, stale, or failed a write.
    ActuatorUnavailable,
}

impl FallbackReason {
    /// Stable STATUS token.
    pub fn as_str(self) -> Option<&'static str> {
        match self {
            Self::None => None,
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
            Ladder::Waiting => "waiting",
            Ladder::L0Locked => "l0_locked",
            Ladder::L2Fallback => "l2_fallback",
        }
    }
}

/// One control tick's observation; [`super::build_obs`] maps it from the lane's
/// atomics.
#[derive(Debug, Clone, Copy)]
pub struct Obs {
    pub playing: bool,
    pub host_connected: bool,
    /// No DECLARED fill ramp is in progress: the lane's own machinery is not currently
    /// commanding its buffer toward a new depth.
    ///
    /// While a ramp IS in flight the rate correction is that commanded ramp, usually
    /// railed against the lane's own authority bound, and the fill is a slope rather
    /// than a level. Neither is a clock measurement, so the servo HOLDS on `!steady`.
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
/// tick does not move the servo, plus the raw one-tick fill step.
#[derive(Debug, Clone)]
struct Smoother {
    alpha: f64,
    fill_mean: f64,
    have_fill: bool,
    // RAW one-tick fill delta: the motion signal of the wait (#4659).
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
    enabled: bool,

    smoothed: Smoother,
    /// The clamped bias in force, and the servo's one integrator state: seeded on L0
    /// entry, stepped on each locked tick, forced to 0 on every session boundary.
    commanded_ppm: f64,
    /// Last value actually WRITTEN to the ctl.
    last_written_ppm: f64,
    last_write_ms: Option<u64>,
    saturated: bool,

    ladder: Ladder,
    wait_since_ms: u64,
    /// Since when, in the current wait, the fill has been at rest without a break.
    at_rest_since_ms: Option<u64>,
    l2_evidence_ticks: u32,
    /// Consecutive ticks held on `!obs.steady`. In STATUS it is the ONLY signal that
    /// the frozen gauges are frozen on purpose.
    hold_ticks: u64,
    /// The most recent smoothed correction; ~0 when the host is truly slaved.
    last_correction_ppm: f64,

    session_active: bool,
    last_tick_ms: Option<u64>,

    // Generation equality and readiness gate every transition out of neutral pitch.
    control_status: ControlStatus,
    /// Capture generation that the current wait or L0 belongs to.
    active_capture_generation: Option<u64>,
    fallback_reason: FallbackReason,

    demotions: u64,
    transitions: u64,
    last_transition_reason: &'static str,

    startup_neutralized: bool,
}

/// How long the fill must rest before the servo starts. The lane locks when its fill
/// ramp ends, but the inner rate controller can still trim the last of it.
pub const FILL_REST_SECS: u64 = 2;

/// Maximum wait for the fill to come to rest. A host beyond the lane's rate authority
/// can keep the fill moving for ever, and only the servo can stop that.
///
/// The largest deficit the tests pin (2000 frames) comes to rest after ~95 s.
pub const FILL_REST_TIMEOUT_SECS: u64 = 120;

/// Ceiling (frames) on the RAW one-tick fill step for the fill to count as at rest
/// (#4659). 8 frames/tick is ~170 ppm at 48 kHz: above ordinary jitter and well below a
/// live recovery step (tens of frames/tick). Re-derive it for another period or rate.
pub const FILL_REST_DELTA_FRAMES: f64 = 8.0;

impl HostClock {
    pub fn new(enabled: bool) -> Self {
        Self {
            enabled,
            // ≈ 3-tick memory.
            smoothed: Smoother::new(0.3),
            commanded_ppm: 0.0,
            last_written_ppm: 0.0,
            last_write_ms: None,
            saturated: false,
            ladder: Ladder::Disabled,
            wait_since_ms: 0,
            at_rest_since_ms: None,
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
    pub fn fallback_reason(&self) -> FallbackReason {
        self.fallback_reason
    }
    #[cfg(test)]
    pub fn demotions(&self) -> u64 {
        self.demotions
    }
    pub fn set_control_status(&mut self, status: ControlStatus) {
        self.control_status = status;
    }

    /// A ctl write failed during this tick. Falls back at once, so STATUS never
    /// publishes `L0` with an actuator that is not ready.
    pub fn invalidate_control(&mut self, status: ControlStatus) {
        self.control_status = status;
        if self.session_active && self.fallback_reason != FallbackReason::LostAuthority {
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

        if !self.enabled {
            return Vec::new();
        }

        let session = obs.host_connected && obs.playing;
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
            if control.ready() {
                self.begin_wait(now_ms, "session_start", &mut actions);
            } else {
                self.enter_actuator_fallback("session_start_unavailable", &mut actions);
            }
        } else if !session && self.session_active {
            self.session_active = false;
            let reason = if !obs.host_connected {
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

        // A successful capture reopen is a new hardware epoch. L0 and a host verdict
        // cannot cross it, even if the stale control handle would still report
        // successful writes.
        if self.active_capture_generation != Some(control.capture_generation) {
            let previous = self.active_capture_generation;
            self.active_capture_generation = Some(control.capture_generation);
            self.fallback_reason = FallbackReason::None;
            log::warn!(
                "event=fanin.host_clock_generation_invalidated previous_capture_generation={} capture_generation={} control_generation={} ladder={}",
                previous.map_or_else(|| "none".to_string(), |v| v.to_string()),
                control.capture_generation,
                control.control_generation.map_or_else(|| "none".to_string(), |v| v.to_string()),
                self.ladder.as_str(),
            );
            if control.ready() {
                self.begin_wait(now_ms, "capture_generation_changed", &mut actions);
            } else {
                self.enter_actuator_fallback("capture_generation_unbound", &mut actions);
            }
            return actions;
        }

        // A missing, stale, or write-failed control is local infrastructure, never host
        // evidence. A terminal host verdict stays latched.
        if !control.ready() {
            if self.fallback_reason != FallbackReason::LostAuthority {
                self.enter_actuator_fallback("actuator_unavailable", &mut actions);
            }
            return actions;
        }

        if self.fallback_reason == FallbackReason::ActuatorUnavailable {
            log::info!(
                "event=fanin.host_clock_infrastructure_recovered capture_generation={} control_generation={}",
                control.capture_generation,
                control.control_generation.unwrap_or(0),
            );
            self.begin_wait(now_ms, "actuator_recovered", &mut actions);
            return actions;
        }

        match self.ladder {
            Ladder::Waiting => self.tick_waiting(now_ms, &mut actions),
            Ladder::L0Locked => self.tick_locked(obs, &mut actions),
            // L2 holds neutral until an epoch boundary.
            Ladder::Disabled | Ladder::L2Fallback => {}
        }
        actions
    }

    /// Neutral pitch until the fill rests, so the seed is the clock offset and not the
    /// lane's refill (#4659).
    fn begin_wait(&mut self, now_ms: u64, reason: &'static str, actions: &mut Vec<Action>) {
        self.transition_to(Ladder::Waiting, reason);
        self.fallback_reason = FallbackReason::None;
        self.wait_since_ms = now_ms;
        self.at_rest_since_ms = None;
        self.smoothed.rearm();
        self.command(0.0, true, actions);
        log::info!("event=fanin.host_clock_wait reason={reason}");
    }

    /// Not a demotion: a ready control starts a new wait.
    fn enter_actuator_fallback(
        &mut self,
        transition_reason: &'static str,
        actions: &mut Vec<Action>,
    ) {
        if self.fallback_reason == FallbackReason::ActuatorUnavailable {
            return;
        }
        self.fallback_reason = FallbackReason::ActuatorUnavailable;
        self.l2_evidence_ticks = 0;
        self.smoothed.rearm();
        self.transition_to(Ladder::L2Fallback, transition_reason);
        self.command(0.0, true, actions);
        log::warn!(
            "event=fanin.host_clock_infrastructure_fallback reason=actuator_unavailable capture_generation={} control_generation={}",
            self.control_status.capture_generation,
            self.control_status.control_generation.map_or_else(|| "none".to_string(), |v| v.to_string()),
        );
    }

    /// The lane is playing on every call: one that stops ends the session first.
    ///
    /// Gated on neither the lane's ±500 ppm rail nor [`Obs::steady`]. A host beyond that
    /// authority (one Mac runs ~+600 ppm fast) rails under neutral pitch, and only the
    /// servo can take it off the rail.
    fn tick_waiting(&mut self, now_ms: u64, actions: &mut Vec<Action>) {
        if self.smoothed.fill_delta_frames().abs() <= FILL_REST_DELTA_FRAMES {
            self.at_rest_since_ms.get_or_insert(now_ms);
        } else {
            self.at_rest_since_ms = None;
        }
        let at_rest_ms = self
            .at_rest_since_ms
            .map_or(0, |since| now_ms.saturating_sub(since));
        let waited_ms = now_ms.saturating_sub(self.wait_since_ms);
        if at_rest_ms < FILL_REST_SECS * 1000 && waited_ms < FILL_REST_TIMEOUT_SECS * 1000 {
            return;
        }
        // A host running FAST shows a POSITIVE correction and must be commanded SLOWER.
        let correction_ppm = self.smoothed.correction_mean_ppm();
        self.transition_to(Ladder::L0Locked, "fill_at_rest");
        self.command(-correction_ppm, true, actions);
        log::info!(
            "event=fanin.host_clock_locked correction_ppm={correction_ppm:.1} waited_ms={waited_ms}"
        );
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
        let err = self.smoothed.correction_mean_ppm();
        let demand = clamp_bias(self.commanded_ppm - CORRECTION_INTEGRAL_GAIN * err);

        let saturated = demand.abs() >= MAX_BIAS_PPM;
        // Commanding slower while the host is still too fast, or the reverse.
        let uncorrected = (demand < 0.0 && err > LOST_AUTHORITY_PPM)
            || (demand > 0.0 && err < -LOST_AUTHORITY_PPM);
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
        self.l2_evidence_ticks = 0;
        self.fallback_reason = FallbackReason::None;
        self.active_capture_generation = None;
        self.transition_to(Ladder::Waiting, reason);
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
        let holding = self.hold_ticks > 0;
        json!({
            "enabled": self.enabled,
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
        /// Open the PCM element `name` of `card` (e.g. `hw:UAC2Gadget`), at `device`
        /// and `subdevice`.
        ///
        /// Resolution is by (iface, device, subdevice, name), deliberately NOT by numid:
        /// with a nonzero numid the kernel's `snd_ctl_find_id` matches purely on numid
        /// and IGNORES the name. The pitch ctl's numid is a registration-order artifact
        /// of `u_audio.c`, not ABI, so a pinned one could silently write another
        /// control (`PCM Capture Volume`, the host slider that drives
        /// `listening_level`, is on the same card). The unit's `ExecStopPost` helper
        /// also matches by name.
        pub fn open(card: &str, name: &str, device: u32, subdevice: u32) -> Result<Self, String> {
            let ctl = Ctl::new(card, false).map_err(|e| format!("open ctl {card}: {e}"))?;
            let mut id = ElemId::new(ElemIface::PCM);
            let name = CString::new(name).map_err(|e| format!("ctl name cstring: {e}"))?;
            id.set_name(&name);
            id.set_device(device);
            id.set_subdevice(subdevice);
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
        run_correction_from(0.0, crystal, compliant, lag_ms, noise_amp, secs)
    }

    fn run_correction_from(
        deficit: f64,
        crystal: f64,
        compliant: bool,
        lag_ms: u64,
        noise_amp: f64,
        secs: usize,
    ) -> (HostClock, Vec<f64>, Vec<f64>, Vec<f64>) {
        let mut hc = HostClock::new(true);
        hc.startup_neutralize();
        let mut lane = RealLane::new();
        lane.fill -= deficit;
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

    /// A crystal offset leaves the command railed and the error standing, whatever its
    /// sign or size.
    #[test]
    fn a_host_that_ignores_the_control_ends_in_l2_fallback() {
        for crystal in [58.0, -60.0, 250.0] {
            let (hc, ..) = run_correction_real(crystal, false, 200, 0.0, 400);
            assert_eq!(hc.ladder(), Ladder::L2Fallback, "crystal {crystal}");
            assert_eq!(hc.fallback_reason(), FallbackReason::LostAuthority);
            assert_eq!(hc.demotions(), 1);
            assert_eq!(hc.commanded_ppm(), 0.0, "L2 commands neutral pitch");
        }
    }

    /// The refill of a lane that starts BELOW its held target swings the correction
    /// across its whole authority (#4659). It must not become the seed.
    #[test]
    fn a_start_deficit_does_not_reach_the_servo() {
        for deficit in [0.0, 256.0, 900.0, 2000.0] {
            let (hc, _, cmd, _) = run_correction_from(deficit, 50.0, true, 200, 0.0, 400);
            assert_eq!(hc.ladder(), Ladder::L0Locked, "deficit {deficit}");
            assert_eq!(hc.demotions(), 0, "deficit {deficit}");
            let peak = cmd.iter().fold(0.0f64, |peak, c| peak.max(c.abs()));
            assert!(peak < 70.0, "deficit {deficit}: the command went to {peak}");
        }
    }

    /// A capture-device reopen is a new hardware epoch.
    #[test]
    fn capture_generation_change_ends_l0_and_starts_a_new_wait() {
        let mut hc = HostClock::new(true);
        hc.startup_neutralize();
        drive_to_l0_correction(&mut hc, 100.0);

        let actions = hc.tick_with_control(obs_corr(0.0), 100_000, ready_control(2));
        assert_eq!(hc.ladder(), Ladder::Waiting);
        assert!(matches!(
            actions.last(),
            Some(Action::WritePitch { ppm, reset: true }) if *ppm == 0.0
        ));
    }

    /// A demoted ladder never comes back mid-stream: only an idle session or a reopened
    /// capture device ends the fallback.
    #[test]
    fn l2_latches_and_rearms_only_on_a_real_epoch_boundary() {
        for rearm_by_idle in [true, false] {
            let mut hc = HostClock::new(true);
            hc.startup_neutralize();
            let mut t = 1u64;
            while t < 140 && hc.ladder() != Ladder::L2Fallback {
                hc.tick_with_control(obs_corr(200.0), t * 1000, ready_control(1));
                t += 1;
            }
            assert_eq!(hc.fallback_reason(), FallbackReason::LostAuthority);

            for _ in 0..15 {
                let actions = hc.tick_with_control(obs_corr(200.0), t * 1000, ready_control(1));
                assert!(actions.is_empty(), "no mid-stream write");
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
            assert_eq!(hc.ladder(), Ladder::Waiting);
            assert_eq!(hc.fallback_reason(), FallbackReason::None);
            assert!(matches!(
                actions.last(),
                Some(Action::WritePitch { ppm, reset: true }) if *ppm == 0.0
            ));
        }
    }

    #[test]
    fn steady_state_suppresses_writes() {
        let mut hc = HostClock::new(true);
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

    /// A host that stops following by less than [`LOST_AUTHORITY_PPM`] holds the command at
    /// the clamp without a demotion, and the command leaves the clamp as soon as the
    /// error reverses.
    #[test]
    fn a_long_unfollowed_drift_does_not_wind_the_command_past_the_clamp() {
        let mut hc = HostClock::new(true);
        hc.startup_neutralize();
        drive_to_l0_correction(&mut hc, 0.0);
        let mut t = 200u64;
        let mut hold = |hc: &mut HostClock, correction_ppm: f64, ticks: usize| {
            for _ in 0..ticks {
                hc.tick(obs_corr(correction_ppm), t * 1000);
                t += 1;
            }
        };
        hold(&mut hc, 15.0, 1500);
        assert_eq!(hc.ladder(), Ladder::L0Locked);
        assert_eq!(hc.commanded_ppm(), -MAX_BIAS_PPM);

        hold(&mut hc, -15.0, 20);
        assert!(hc.commanded_ppm() > -MAX_BIAS_PPM);
        assert_eq!(hc.ladder(), Ladder::L0Locked);
    }

    /// A declared fill ramp is not a measurement: the hold must freeze the command, the
    /// EW means and the L2 evidence.
    #[test]
    fn a_declared_ramp_holds_the_correction_servo_instead_of_winding_it() {
        let mut hc = HostClock::new(true);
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
            let mut hc = HostClock::new(true);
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

    /// The hold must NOT reach the wait: a refill window that opens while Waiting would
    /// stall it.
    #[test]
    fn a_declared_ramp_does_not_stall_the_wait() {
        let mut hc = HostClock::new(true);
        hc.startup_neutralize();
        for t in 1u64..=(FILL_REST_SECS + 2) {
            let mut o = obs_not_steady(true, true, 384.0);
            o.correction_ppm = -500.0;
            hc.tick(o, t * 1000);
        }
        assert_eq!(hc.ladder(), Ladder::L0Locked);
        assert_eq!(hc.commanded_ppm(), 0.0, "the ramp is not a seed");
    }

    #[test]
    fn correction_mode_l0_servo_drives_correction_toward_zero() {
        // 600 is beyond the lane's own ±500 ppm authority.
        for offset in [-250.0, 20.0, 250.0, 600.0] {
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
        assert_eq!(LOST_AUTHORITY_PPM, 20.0);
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
        let mut hc = HostClock::new(false);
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
    fn actuator_loss_is_not_a_demotion_and_recovers() {
        let mut hc = HostClock::new(true);
        hc.startup_neutralize();
        drive_to_l0_correction(&mut hc, 100.0);
        let actions = hc.tick_with_control(obs_corr(0.0), 100_000, unavailable_control(1));
        assert_eq!(hc.ladder(), Ladder::L2Fallback);
        assert_eq!(hc.fallback_reason(), FallbackReason::ActuatorUnavailable);
        assert_eq!(hc.demotions(), 0);
        assert!(matches!(
            actions.last(),
            Some(Action::WritePitch { ppm, reset: true }) if *ppm == 0.0
        ));

        let recovered = hc.tick_with_control(obs_corr(0.0), 101_000, ready_control(1));
        assert_eq!(hc.ladder(), Ladder::Waiting);
        assert_eq!(hc.fallback_reason(), FallbackReason::None);
        assert!(matches!(
            recovered.last(),
            Some(Action::WritePitch { ppm, reset: true }) if *ppm == 0.0
        ));
    }

    #[test]
    fn the_wait_uses_the_tick_clock_not_wall_time() {
        let mut hc = HostClock::new(true);
        hc.startup_neutralize();
        for t in 10..10 + FILL_REST_SECS {
            hc.tick(obs(true, true, 400.0), t * 1000);
            assert_eq!(hc.ladder(), Ladder::Waiting);
        }
        hc.tick(obs(true, true, 400.0), (10 + FILL_REST_SECS) * 1000);
        assert_eq!(hc.ladder(), Ladder::L0Locked);
    }

    /// A LOCKED lane with this live correction ppm.
    fn obs_corr(correction_ppm: f64) -> Obs {
        Obs {
            playing: true,
            host_connected: true,
            steady: true,
            fill_frames: 400.0,
            correction_ppm,
        }
    }

    /// A stop and a new start inside ~1 s must not leave the ladder parked with a live
    /// session. The host is beyond the lane's authority, so the lane rails until the
    /// servo starts.
    #[test]
    fn a_fast_stop_and_start_locks_again_from_the_rail() {
        let mut hc = HostClock::new(true);
        hc.startup_neutralize();
        let mut t = 0u64;
        for _session in 0..2 {
            for step in 0..=FILL_REST_SECS + 1 {
                t += 1;
                let correction = (600.0 + hc.commanded_ppm()).clamp(-500.0, 500.0);
                hc.tick(obs_corr(correction), t * 1000);
                if step == 0 {
                    assert_eq!(hc.ladder(), Ladder::Waiting);
                }
            }
            assert_eq!(hc.ladder(), Ladder::L0Locked);
            t += 1;
            let mut stop = obs_corr(100.0);
            stop.playing = false;
            hc.tick(stop, t * 1000);
            assert_eq!(hc.ladder(), Ladder::Waiting);
            assert_eq!(hc.commanded_ppm(), 0.0);
        }
    }

    #[test]
    fn reset_writes_bypass_suppression() {
        let mut hc = HostClock::new(true);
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
        let mut hc = HostClock::new(true);
        assert!(matches!(
            hc.startup_neutralize(),
            Some(Action::WritePitch { ppm, reset: true }) if ppm == 0.0
        ));

        let mut hc = HostClock::new(true);
        hc.startup_neutralize();
        assert!(matches!(
            hc.neutralize_for_exit("shutdown"),
            Action::WritePitch { ppm, reset: true } if ppm == 0.0
        ));

        // Idle boundary.
        let mut hc = HostClock::new(true);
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
        let expected: Value = serde_json::from_str(
            r#"{"enabled":false,"ladder":"disabled","fallback_reason":null,"pitch_ppm_commanded":0.0,"fill_frames":0,"correction_ppm":0.00,"hold":{"active":false,"ticks":0,"reason":null},"actuator":{"ready":false,"capture_generation":0,"control_generation":null,"refreshes":0,"open_failures":0,"write_failures":0},"demotions":0,"transitions":0,"last_transition_reason":"startup"}"#,
        )
        .unwrap();
        assert_eq!(HostClock::new(false).status_fragment(), expected);
    }

    #[test]
    fn ladder_tokens_match_contract() {
        assert_eq!(Ladder::Disabled.as_str(), "disabled");
        assert_eq!(Ladder::Waiting.as_str(), "waiting");
        assert_eq!(Ladder::L0Locked.as_str(), "l0_locked");
        assert_eq!(Ladder::L2Fallback.as_str(), "l2_fallback");
    }

    #[test]
    fn fallback_reason_tokens_match_contract() {
        assert_eq!(FallbackReason::None.as_str(), None);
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
        let mut hc = HostClock::new(true);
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

    /// A host that obeys, `offset_ppm` off: its correction follows the command one for
    /// one.
    fn drive_to_l0_correction(hc: &mut HostClock, offset_ppm: f64) {
        for t in 1u64..=FILL_REST_SECS + 3 {
            hc.tick(obs_corr(offset_ppm + hc.commanded_ppm()), t * 1000);
        }
        assert_eq!(hc.ladder(), Ladder::L0Locked);
    }
}
