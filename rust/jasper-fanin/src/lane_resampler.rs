// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

//! Adaptive resampler for the fan-in lane that reads the USB gadget.
//!
//! The fan-in work loop runs at the local DAC's clock. A renderer writes its snd-aloop
//! lane at the speed fan-in drains it, so that lane needs no rate work. The USB gadget
//! is filled at the host's clock instead, so a small rate gap accumulates in its
//! buffer. This windowed-sinc resampler reconciles the host rate to the DAC rate at the
//! lane's input edge without dropping a frame, which is also what lets CamillaDSP stay
//! DAC-paced without `rate_adjust`. The control law lives entirely inside
//! [`RateController`].
//!
//! ## Capture-follower sign
//!
//! The error fed to the controller is the raw `fill - target`; the controller negates
//! internally. A too-full ring settles to `ratio > 1`, which consumes the host's
//! faster-arriving input FASTER and drains the ring back to target.
//!
//! ## Real-time safety
//!
//! No allocation, no blocking, no ALSA I/O and no clock reads on the hot path;
//! `render_period` does a fixed amount of work.

use std::sync::atomic::{AtomicBool, AtomicI64, AtomicU64, Ordering};
use std::sync::Arc;

use log::info;

use jasper_resampler::{clamp_i32, AudioRing, RateController, SincTable, RADIUS_FRAMES};

pub use decay::{
    CushionDecay, DecayFrozenReason, DecayParams, DecaySignals, LatencyMode, BUFFER_ADJUST_PPM,
};

const CHANNELS: usize = jasper_pcm::CHANNELS as usize;

#[derive(Default)]
pub struct LaneResamplerObservability {
    pub locked: AtomicBool,
    pub input_frames: AtomicU64,
    pub output_frames: AtomicU64,
    /// Cumulative silence frames emitted while unlocked/underfilled.
    pub silence_frames: AtomicU64,
    /// Cumulative frames dropped by ring overrun. Growth means the ring is undersized
    /// or the host is wildly off-rate.
    pub overrun_frames: AtomicU64,
    /// Last bounded ratio in milli-ppm: signed, stored as i64 bits.
    pub ratio_milli_ppm: AtomicU64,
    /// Times the controller's output ppm clamp engaged. Lifetime count, survives
    /// `reset()`.
    pub clamp_count: AtomicU64,
    /// See `jasper_resampler::RateController::anti_windup_count`. Lifetime count.
    pub anti_windup_count: AtomicU64,
    /// A value past 1 means the lane keeps re-locking (host discontinuities /
    /// under-provisioned ring).
    pub lock_count: AtomicU64,
    /// Underfill unlocks: the resampler starved and fell back to silence rather than
    /// reading past the buffer.
    pub unlock_count: AtomicU64,
    /// While locked the cursor-relative fill; while priming the buffered-input depth.
    pub fill_frames: AtomicU64,
    /// The acquisition CEILING (base target plus the full warm-up cushion), static for
    /// the lane's life.
    pub target_fill_frames: u64,
    /// The LIVE held target: `target_fill_frames` unless the cushion decay has lowered
    /// it. The ONE authoritative value; the render loop and the host-clock thread both
    /// read this atomic.
    pub held_target_frames: AtomicU64,
    /// Whether the decay is configured on.
    pub decay_enabled: bool,
    pub decay_active: AtomicBool,
    pub decay_floor_frames: u64,
    pub learned_floor_frames: AtomicU64,
    pub warm_resumes: AtomicU64,
    pub latency_backoffs: AtomicU64,
    pub decay_frozen_reason: AtomicU64,
    /// Buffer motion in signed milli-ppm, added after clock correction.
    pub decay_demand_milli_ppm: AtomicI64,
    /// The decay's DECLARED refill window (ADR-0214).
    pub decay_refilling: AtomicBool,
}

enum RenderPlan {
    /// Fill the caller's period with digital zero, or with the shutdown tail.
    Silence,
    /// Advance the cursor by `ratio` input frames per output frame.
    Emit { ratio: f64 },
}

/// Turns a free-running (host-clocked) lane into a DAC-paced one.
pub struct LaneResampler {
    channels: usize,
    period_frames: usize,
    ring: AudioRing,
    sinc_table: SincTable,
    controller: RateController,
    reopen_checkpoint: Option<(RateController, CushionDecay)>,
    reopening: bool,
    /// Base configured target, below the warm-up cushion.
    target_fill_frames: usize,
    /// Extra frames held above the base target, so the first jittery seconds of host
    /// arrival cannot dip the cursor-relative fill below `minimum_safe_fill` and thrash
    /// lock→silence→relock. Draining it all at once over-consumes the bursty USB cold
    /// feed; only [`CushionDecay`] lowers it.
    warmup_cushion_frames: usize,
    /// Output ppm safety bound (also drives the minimum safe fill).
    max_adjust_ppm: f64,
    /// Fractional read cursor in the ring's monotonic frame space.
    next_input_frame: f64,
    locked: bool,
    /// One second of real playback before an underfill clears stale input.
    acquisition_grace_periods: u32,
    /// Frames left in the startup de-click ramp, one render period per lock.
    startup_ramp_frames_remaining: usize,
    /// Frames left in the SHUTDOWN de-click ramp, armed when a session ends: the lane
    /// glides its last emitted frame to zero, because a host that stops mid-waveform
    /// would otherwise step to zero in one sample, an audible click.
    shutdown_ramp_frames_remaining: usize,
    /// The last frame emitted, per channel, at spine scale: what the shutdown ramp
    /// decays.
    last_frame: Vec<i32>,
    /// Consecutive real render periods since the most recent lock. An underfill inside
    /// `acquisition_grace_periods` keeps the buffered input so the lane can go on
    /// priming; a later one is a real discontinuity and clears it.
    real_periods_since_lock: u32,
    obs: Arc<LaneResamplerObservability>,
    /// Owns the LIVE held target. Disabled, it pins the target at the ceiling.
    decay: CushionDecay,
    /// Periods the OPEN window has run, for its leave log only.
    refill_window_periods: u64,
}

impl LaneResampler {
    /// `ring_frames` MUST hold `target_fill_frames` + `warmup_cushion_frames` + one
    /// render period + the kernel radius, or the prefill could never seat. A
    /// construction failure must degrade to "no resampler", never crash the daemon.
    #[allow(clippy::too_many_arguments)]
    pub fn new(
        channels: usize,
        period_frames: u32,
        sample_rate: u32,
        target_fill_frames: usize,
        warmup_cushion_frames: usize,
        max_adjust_ppm: f64,
        ring_frames: usize,
        decay_params: DecayParams,
    ) -> Result<Self, String> {
        if channels != CHANNELS {
            return Err(format!("lane resampler channels must be {CHANNELS}"));
        }
        let period_frames = period_frames as usize;
        if period_frames == 0 {
            return Err("lane resampler period_frames must be > 0".to_string());
        }
        let radius = RADIUS_FRAMES as usize;
        let min_ring = target_fill_frames + warmup_cushion_frames + period_frames + radius + 1;
        if ring_frames < min_ring {
            return Err(format!(
                "lane resampler ring_frames={ring_frames} too small; need >= {min_ring} \
                 (target_fill={target_fill_frames} + warmup_cushion={warmup_cushion_frames} \
                 + period={period_frames} + radius={radius} + 1)"
            ));
        }
        let ring = AudioRing::new(ring_frames, channels)
            .map_err(|e| format!("lane resampler ring: {e}"))?;
        let acquisition_grace_periods = (sample_rate / period_frames.max(1) as u32).max(1);
        let ceiling = (target_fill_frames + warmup_cushion_frames) as u64;
        let decay = decay_params.build(ceiling, period_frames as u32, sample_rate, max_adjust_ppm);
        Ok(Self {
            channels,
            period_frames,
            ring,
            sinc_table: SincTable::new(),
            controller: RateController::new(max_adjust_ppm, period_frames as u32, sample_rate),
            reopen_checkpoint: None,
            reopening: false,
            target_fill_frames,
            warmup_cushion_frames,
            max_adjust_ppm,
            next_input_frame: 0.0,
            locked: false,
            acquisition_grace_periods,
            startup_ramp_frames_remaining: 0,
            shutdown_ramp_frames_remaining: 0,
            last_frame: vec![0; channels],
            real_periods_since_lock: 0,
            obs: Arc::new(LaneResamplerObservability {
                target_fill_frames: ceiling,
                held_target_frames: AtomicU64::new(ceiling),
                decay_enabled: decay.enabled(),
                decay_floor_frames: decay.floor(),
                learned_floor_frames: AtomicU64::new(decay.floor()),
                decay_frozen_reason: AtomicU64::new(DecayFrozenReason::code(decay.frozen_reason())),
                ..Default::default()
            }),
            refill_window_periods: 0,
            decay,
        })
    }

    pub fn observability(&self) -> Arc<LaneResamplerObservability> {
        Arc::clone(&self.obs)
    }

    /// Push this lane's just-read interleaved **spine-scale `i32`** frames. A producer
    /// that outruns the ring drops oldest-first and counts the overrun.
    pub fn push_input(&mut self, samples: &[i32]) {
        let frames = samples.len() / self.channels;
        if frames == 0 {
            return;
        }
        self.obs
            .input_frames
            .fetch_add(frames as u64, Ordering::Relaxed);
        let dropped = self
            .ring
            .push_interleaved(&samples[..frames * self.channels]);
        if dropped > 0 {
            self.obs
                .overrun_frames
                .fetch_add(dropped, Ordering::Relaxed);
        }
    }

    /// Render exactly one period of DAC-paced output into `out` (interleaved
    /// **spine-scale `i32`**, `period_frames × channels`). Returns the frames the
    /// caller must mix: `period_frames`, or `0` when silent.
    ///
    /// There is no `>> 16` anywhere on this route, so a hi-res source's low bits reach
    /// the mixer's sum intact.
    pub fn render_period(&mut self, out: &mut [i32]) -> usize {
        // PANIC-AUDITED: out is the caller's own period buffer, sized period_frames x channels
        debug_assert_eq!(out.len(), self.period_frames * self.channels);
        let ratio = match self.plan_period() {
            RenderPlan::Silence => {
                return self.render_silence(out);
            }
            RenderPlan::Emit { ratio } => ratio,
        };
        for frame in out.chunks_exact_mut(self.channels) {
            let ramp_gain = self.frame_ramp_gain();
            let rendered: [i32; CHANNELS] = self
                .sinc_table
                .interpolate_frame(&self.ring, self.next_input_frame);
            for (out, sample) in frame.iter_mut().zip(rendered) {
                *out = if ramp_gain < 1.0 {
                    clamp_i32(f64::from(sample) * ramp_gain)
                } else {
                    sample
                };
            }
            self.advance_cursor(ratio);
        }
        self.remember_last_frame(out);
        self.finish_period()
    }

    /// The startup de-click gain for the frame about to be emitted. MUST be read BEFORE
    /// [`Self::advance_cursor`] decrements the counter.
    fn frame_ramp_gain(&self) -> f64 {
        if self.startup_ramp_frames_remaining > 0 {
            let frames_done = self.period_frames - self.startup_ramp_frames_remaining;
            (frames_done + 1) as f64 / self.period_frames as f64
        } else {
            1.0
        }
    }

    fn advance_cursor(&mut self, ratio: f64) {
        self.next_input_frame += ratio;
        self.startup_ramp_frames_remaining = self.startup_ramp_frames_remaining.saturating_sub(1);
    }

    /// Falls from unity to exactly zero over the period, so what follows the tail has
    /// no residual step.
    fn shutdown_gain(&self, frame: usize) -> f64 {
        1.0 - (frame + 1) as f64 / self.period_frames as f64
    }

    /// Arm the shutdown de-click tail, unless the lane was already silent.
    fn arm_shutdown_ramp(&mut self) {
        if self.last_frame.iter().any(|&s| s != 0) {
            self.shutdown_ramp_frames_remaining = self.period_frames;
        }
    }

    /// Only the final frame of a period is ever read back.
    fn remember_last_frame(&mut self, out: &[i32]) {
        let base = (self.period_frames - 1) * self.channels;
        self.last_frame
            .copy_from_slice(&out[base..base + self.channels]);
    }

    /// Every later silent period is true digital zero.
    fn finish_shutdown_tail(&mut self) {
        self.shutdown_ramp_frames_remaining = 0;
        self.last_frame.fill(0);
    }

    /// Frees ring history behind the cursor while keeping the kernel's left taps.
    fn finish_period(&mut self) -> usize {
        let keep_from = self.next_input_frame.floor() as i64 - RADIUS_FRAMES - 1;
        self.ring.drop_before(keep_from);
        self.obs
            .output_frames
            .fetch_add(self.period_frames as u64, Ordering::Relaxed);
        self.real_periods_since_lock = self.real_periods_since_lock.saturating_add(1);
        self.period_frames
    }

    /// Lock acquisition, the fail-closed underfill and read-past-the-edge gates, and
    /// the DLL ratio.
    fn plan_period(&mut self) -> RenderPlan {
        if !self.locked {
            // While priming, STATUS shows the lane filling toward the prefill.
            self.publish_fill(self.ring.fill_frames() as u64);
            self.try_lock();
        }
        if !self.locked {
            return RenderPlan::Silence;
        }

        // After a ring overrun, skip forward to the oldest live frame, or the cursor
        // would read zeros.
        let read = self.ring.read_frame() as f64;
        if self.next_input_frame < read {
            self.next_input_frame = read;
        }

        let fill = self.ring.write_frame() as f64 - self.next_input_frame;
        self.publish_fill(fill.max(0.0) as u64);
        let minimum_safe_fill = self.minimum_safe_fill_frames() as f64;
        if fill < minimum_safe_fill {
            self.unlock_for_underfill();
            return RenderPlan::Silence;
        }

        let error_frames = fill - self.decay.held_exact();
        let ratio = self.controller.next_ratio(error_frames) + self.decay.demand_ppm() / 1e6;
        self.publish_ratio();

        // Emitting one period at this ratio must not read past the newest written
        // frame, the kernel's rightmost tap included.
        let required_end = self.next_input_frame + ratio * self.period_frames as f64;
        if required_end + RADIUS_FRAMES as f64 > self.ring.write_frame() as f64 {
            self.unlock_for_underfill();
            return RenderPlan::Silence;
        }

        RenderPlan::Emit { ratio }
    }

    pub fn reset(&mut self) {
        self.reopen_checkpoint = None;
        self.reopening = false;
        self.controller.reset();
        self.snap_decay_back(DecayFrozenReason::Unlocked);
        self.discard_input();
        self.publish_ratio();
    }

    // A dead handle is detected after the underfill it caused: recover the clock state
    // from before that underfill. See #5735.
    pub fn reopen(&mut self) {
        if let Some((controller, decay)) = self.reopen_checkpoint.take() {
            self.controller = controller;
            self.decay = decay;
        }
        self.reopening = true;
        self.decay.hold_for_reopen();
        self.discard_input();
        self.publish_ratio();
        self.publish_decay_gauges();
    }

    fn discard_input(&mut self) {
        self.ring.clear();
        self.next_input_frame = 0.0;
        self.locked = false;
        self.obs.locked.store(false, Ordering::Relaxed);
        self.startup_ramp_frames_remaining = 0;
        self.arm_shutdown_ramp();
        self.real_periods_since_lock = 0;
        self.publish_fill(0);
    }

    pub fn output_published(&mut self, frames: u32) {
        // Dropped output has no DAC clock: re-prime before trusting its rate or fill.
        if frames < self.period_frames as u32 {
            self.reset();
            self.decay.output_lost();
            self.publish_decay_gauges();
        }
    }

    // Seats the cursor at the held target: a shallow start makes buffer refill saturate
    // the correction gauge the host-clock probe reads.
    fn try_lock(&mut self) {
        if self.ring.fill_frames() < self.startup_prefill_frames() {
            return;
        }
        let seat = self.hold_fill_frames();
        self.next_input_frame = (self.ring.write_frame() - seat as u64) as f64;
        let keep_from = self.next_input_frame.floor() as i64 - RADIUS_FRAMES - 1;
        self.ring.drop_before(keep_from);
        self.locked = true;
        self.obs.locked.store(true, Ordering::Relaxed);
        self.startup_ramp_frames_remaining = self.period_frames;
        // The startup ramp owns the return to audio; a stale tail must not play under
        // it.
        self.shutdown_ramp_frames_remaining = 0;
        // Not redundant: `plan_period` can lock here and unlock in the SAME call
        // without emitting a frame, and that unlock would arm a tail from the PREVIOUS
        // session's frame.
        self.last_frame.fill(0);
        self.real_periods_since_lock = 0;
        if !self.reopening {
            self.controller.reset();
        }
        self.reopening = false;
        self.reopen_checkpoint = None;
        self.obs.lock_count.fetch_add(1, Ordering::Relaxed);
    }

    fn unlock_for_underfill(&mut self) {
        self.reopen_checkpoint = Some((self.controller.clone(), self.decay.clone()));
        self.locked = false;
        self.obs.locked.store(false, Ordering::Relaxed);
        self.obs.unlock_count.fetch_add(1, Ordering::Relaxed);
        let acquisition_underfill = self.real_periods_since_lock < self.acquisition_grace_periods;
        if !acquisition_underfill {
            self.ring.clear();
        }
        self.controller.reset();
        self.next_input_frame = 0.0;
        self.startup_ramp_frames_remaining = 0;
        self.arm_shutdown_ramp();
        self.real_periods_since_lock = 0;
        self.snap_decay_back(DecayFrozenReason::Unlocked);
        self.publish_fill(if acquisition_underfill {
            self.ring.fill_frames() as u64
        } else {
            0
        });
        self.publish_ratio();
    }

    fn snap_decay_back(&mut self, reason: DecayFrozenReason) {
        self.decay.snap_back(reason);
        self.publish_decay_gauges();
    }

    /// MUST be called by every path that mutates the decay's held target, so STATUS and
    /// the host-clock thread never read a stale one.
    fn publish_decay_gauges(&self) {
        self.obs
            .learned_floor_frames
            .store(self.decay.learned_floor(), Ordering::Relaxed);
        self.obs
            .warm_resumes
            .store(self.decay.resumes(), Ordering::Relaxed);
        self.obs
            .latency_backoffs
            .store(self.decay.backoffs(), Ordering::Relaxed);
        // Refill flag BEFORE the raised held target: a servo tick between these
        // unordered stores must never see the raised target with the window still
        // closed, which would feed the ladder a railed refill as a measurement
        // (ADR-0214).
        self.obs
            .decay_refilling
            .store(self.decay.refilling(), Ordering::Relaxed);
        self.obs
            .held_target_frames
            .store(self.decay.held(), Ordering::Relaxed);
        self.obs
            .decay_active
            .store(self.decay.active(), Ordering::Relaxed);
        let demand_ppm = self.decay.demand_ppm();
        self.obs
            .decay_demand_milli_ppm
            .store((demand_ppm * 1000.0).round() as i64, Ordering::Relaxed);
        self.obs.decay_frozen_reason.store(
            DecayFrozenReason::code(self.decay.frozen_reason()),
            Ordering::Relaxed,
        );
    }

    #[cfg(test)]
    pub fn is_locked(&self) -> bool {
        self.locked
    }

    /// Render one period of silence, or the shutdown de-click tail. The tail is real
    /// audio and must report `period_frames`: reported as 0, the mixer's
    /// `sum_buf[..active]` slice would drop it.
    fn render_silence(&mut self, out: &mut [i32]) -> usize {
        if self.shutdown_ramp_frames_remaining > 0 {
            for frame in 0..self.period_frames {
                let gain = self.shutdown_gain(frame);
                for channel in 0..self.channels {
                    out[frame * self.channels + channel] =
                        (self.last_frame[channel] as f64 * gain) as i32;
                }
            }
            self.finish_shutdown_tail();
            self.obs
                .output_frames
                .fetch_add(self.period_frames as u64, Ordering::Relaxed);
            return self.period_frames;
        }
        out.fill(0);
        self.count_silence_period();
        0
    }

    fn count_silence_period(&mut self) {
        self.obs
            .silence_frames
            .fetch_add(self.period_frames as u64, Ordering::Relaxed);
    }

    /// Minimum buffered frames to render one period at the worst-case ratio with kernel
    /// headroom. The config-time floor validation uses the same helper.
    fn minimum_safe_fill_frames(&self) -> usize {
        jasper_resampler::minimum_safe_fill_frames(
            self.period_frames as u32,
            self.max_adjust_ppm + decay::BUFFER_ADJUST_PPM,
        )
    }

    /// Frames the ring must hold before lock seats the cursor at the LIVE held target
    /// with kernel headroom.
    fn startup_prefill_frames(&self) -> usize {
        self.hold_fill_frames() + RADIUS_FRAMES as usize + 1
    }

    /// Read from the published gauge, so the lock seat and STATUS cannot disagree.
    fn hold_fill_frames(&self) -> usize {
        self.obs.held_target_frames.load(Ordering::Relaxed) as usize
    }

    /// The static acquisition ceiling, whatever the decay has done.
    fn ceiling_fill_frames(&self) -> usize {
        self.target_fill_frames + self.warmup_cushion_frames
    }

    pub fn latency_context(&mut self, connection: u64, failed: bool) {
        if self.decay.context(connection, failed, self.locked) {
            self.reopen_checkpoint = None;
            if self.reopening {
                self.reset();
            }
        } else if let Some((_, decay)) = self.reopen_checkpoint.as_mut() {
            decay.context(connection, failed, false);
        }
        self.publish_decay_gauges();
    }

    /// Advance the cushion decay one period, logging a refill edge.
    pub fn tick_decay(&mut self, dll_l0_locked: bool) {
        if self.reopening {
            return;
        }
        let was_refilling = self.decay.refilling();
        self.decay.tick(DecaySignals {
            locked: self.locked,
            dll_l0_locked,
            // Allow one capture period of delivery jitter, but preserve the floor.
            buffer_low: (self.obs.fill_frames.load(Ordering::Relaxed) as f64)
                < (self.decay.held_exact() - self.period_frames as f64).max(
                    self.decay.learned_floor() as f64
                        - crate::config::CUSHION_DECAY_FLOOR_MARGIN_FRAMES as f64,
                ),
        });
        self.publish_decay_gauges();
        self.note_refill_edge(was_refilling);
    }

    fn note_refill_edge(&mut self, was_refilling: bool) {
        match (was_refilling, self.decay.refilling()) {
            (false, true) => {
                self.refill_window_periods = 0;
                info!(
                    "event=fanin.decay_refill state=enter reason=not_l0 deficit_frames={}",
                    (self.ceiling_fill_frames() as u64)
                        .saturating_sub(self.obs.fill_frames.load(Ordering::Relaxed)),
                );
            }
            (true, false) => info!(
                "event=fanin.decay_refill state=leave periods={}",
                self.refill_window_periods
            ),
            (true, true) => {
                self.refill_window_periods = self.refill_window_periods.saturating_add(1);
            }
            (false, false) => {}
        }
    }

    fn publish_ratio(&self) {
        let milli_ppm = (self.controller.ratio_ppm() * 1000.0).round() as i64;
        self.obs
            .ratio_milli_ppm
            .store(milli_ppm as u64, Ordering::Relaxed);
        // Published with the ratio they qualify, so STATUS can show that it was pinned
        // at ±max_adjust_ppm (#3464).
        self.obs
            .clamp_count
            .store(self.controller.clamp_count(), Ordering::Relaxed);
        self.obs
            .anti_windup_count
            .store(self.controller.anti_windup_count(), Ordering::Relaxed);
    }

    fn publish_fill(&self, frames: u64) {
        self.obs.fill_frames.store(frames, Ordering::Relaxed);
    }
}

#[path = "decay.rs"]
mod decay;

#[cfg(test)]
mod tests {
    use super::*;
    use crate::usb_clock::servo::{Action, HostClock, HostClockConfig, Ladder, Obs, ProbeResult};

    const RATE: u32 = 48_000;
    const PERIOD: u32 = 256;
    const TARGET: usize = 512;
    /// One period keeps the fixtures compact; the real cushions are six or eight.
    const CUSHION: usize = PERIOD as usize;
    const MAX_PPM: f64 = 500.0;
    const RING: usize = 8192;

    fn build() -> LaneResampler {
        LaneResampler::new(
            2,
            PERIOD,
            RATE,
            TARGET,
            CUSHION,
            MAX_PPM,
            RING,
            DecayParams::disabled(),
        )
        .expect("resampler builds")
    }

    /// Frames that must be buffered for the lock to seat.
    fn deep_prefill() -> usize {
        TARGET + CUSHION + RADIUS_FRAMES as usize + 1
    }

    /// Deterministic interleaved stereo tone at spine scale, drawn on the i16 grid.
    fn tone(frames: usize) -> Vec<i32> {
        tone_at(0, frames)
    }

    /// Phase-continuous, so successive pushes are one signal.
    fn tone_at(phase: usize, frames: usize) -> Vec<i32> {
        let mut out = Vec::with_capacity(frames * 2);
        for n in 0..frames {
            let t = (phase + n) as f64;
            for sample in [8000.0 * (t * 0.013).sin(), 7000.0 * (t * 0.019).cos()] {
                out.push(jasper_pcm::widen_i16_to_i32(sample.round() as i16));
            }
        }
        out
    }

    /// One i16 LSB at spine scale.
    const I16_STEP: i32 = 1 << 16;

    #[test]
    fn rejects_undersized_ring_and_zero_dims() {
        let d = DecayParams::disabled;
        assert!(
            LaneResampler::new(2, PERIOD, RATE, TARGET, CUSHION, MAX_PPM, TARGET, d()).is_err()
        );
        assert!(LaneResampler::new(0, PERIOD, RATE, TARGET, CUSHION, MAX_PPM, RING, d()).is_err());
        assert!(LaneResampler::new(2, 0, RATE, TARGET, CUSHION, MAX_PPM, RING, d()).is_err());
        assert!(LaneResampler::new(2, PERIOD, RATE, TARGET, CUSHION, MAX_PPM, RING, d()).is_ok());
        // Fits target+period+radius but NOT the cushion.
        let just_under = TARGET + PERIOD as usize + RADIUS_FRAMES as usize + 1;
        assert!(
            LaneResampler::new(2, PERIOD, RATE, TARGET, CUSHION, MAX_PPM, just_under, d()).is_err(),
            "ring must include the warm-up cushion in its minimum"
        );
    }

    #[test]
    fn silent_until_prefilled_then_locks_and_renders() {
        let mut r = build();
        let mut out = vec![0i32; PERIOD as usize * 2];
        assert_eq!(r.render_period(&mut out), 0);
        assert!(out.iter().all(|&s| s == 0));
        assert_eq!(r.obs.lock_count.load(Ordering::Relaxed), 0);

        r.push_input(&tone(deep_prefill() + 64));
        let n = r.render_period(&mut out);
        assert_eq!(n, PERIOD as usize, "locked render emits a full period");
        assert_eq!(r.obs.lock_count.load(Ordering::Relaxed), 1);
        assert!(out.iter().any(|&s| s != 0), "real audio, not silence");
    }

    #[test]
    fn unity_rate_steady_state_holds_fill_near_target() {
        // A producer that is exactly on-rate.
        let mut r = build();
        let mut out = vec![0i32; PERIOD as usize * 2];
        let block = tone(PERIOD as usize);
        r.push_input(&tone(deep_prefill()));
        for _ in 0..2000 {
            r.push_input(&block);
            r.render_period(&mut out);
        }
        assert!(r.locked, "on-rate lane must stay locked");
        let ppm = r.controller.ratio_ppm();
        assert!(ppm.abs() <= MAX_PPM + 1e-6, "ratio within clamp: {ppm}");
    }

    #[test]
    fn observability_publishes_fill_near_target_when_locked() {
        let mut r = build();
        let obs = r.observability();
        assert_eq!(
            obs.target_fill_frames,
            (TARGET + CUSHION) as u64,
            "target echoes the held controller setpoint"
        );
        assert_eq!(obs.fill_frames.load(Ordering::Relaxed), 0);

        let mut out = vec![0i32; PERIOD as usize * 2];
        let block = tone(PERIOD as usize);
        r.push_input(&tone(deep_prefill()));
        for _ in 0..500 {
            r.push_input(&block);
            r.render_period(&mut out);
        }
        assert!(r.locked, "on-rate lane must lock");
        let fill = obs.fill_frames.load(Ordering::Relaxed);
        // One period of slack absorbs the cursor's fractional walk.
        let target = (TARGET + CUSHION) as i64;
        assert!(
            (fill as i64 - target).abs() <= PERIOD as i64,
            "published fill={fill} must hold near target={target} when locked"
        );
    }

    #[test]
    fn observability_publishes_fill_during_prefill() {
        // "Filling toward the prefill" is distinguishable from a dead lane.
        let mut r = build();
        let obs = r.observability();
        let mut out = vec![0i32; PERIOD as usize * 2];
        let partial = TARGET / 2;
        r.push_input(&tone(partial));
        assert_eq!(r.render_period(&mut out), 0, "still priming → silence");
        assert!(!r.locked);
        assert_eq!(
            obs.fill_frames.load(Ordering::Relaxed),
            partial as u64,
            "prefill fill tracks buffered-input depth"
        );
    }

    #[test]
    fn faster_producer_drives_drain_ratio_above_unity() {
        // The capture-follower sign gate, at ~150 ppm fast.
        let mut r = build();
        let mut out = vec![0i32; PERIOD as usize * 2];
        r.push_input(&tone(deep_prefill()));
        let block = tone(PERIOD as usize);
        let extra = tone(1);
        let mut acc = 0.0f64;
        for _ in 0..20000 {
            r.push_input(&block);
            acc += PERIOD as f64 * 150.0 / 1.0e6;
            if acc >= 1.0 {
                r.push_input(&extra);
                acc -= 1.0;
            }
            r.render_period(&mut out);
        }
        assert!(r.locked, "must stay locked tracking a fast producer");
        assert!(
            r.controller.ratio_ppm() > 0.0,
            "a faster producer must drive ratio > 1 (drain), got {} ppm",
            r.controller.ratio_ppm()
        );
    }

    #[test]
    fn overrun_is_counted_not_panicked() {
        let mut r = build();
        r.push_input(&tone(RING * 2));
        assert!(
            r.obs.overrun_frames.load(Ordering::Relaxed) > 0,
            "a ring overflow must be counted"
        );
    }

    #[test]
    fn reset_reprimes_cleanly() {
        let mut r = build();
        let mut out = vec![0i32; PERIOD as usize * 2];
        r.push_input(&tone(deep_prefill() + 64));
        assert_eq!(r.render_period(&mut out), PERIOD as usize);
        r.reset();
        assert_eq!(r.render_period(&mut out), PERIOD as usize, "de-click tail");
        assert_eq!(
            r.render_period(&mut out),
            0,
            "then silent until re-prefilled"
        );
        r.push_input(&tone(deep_prefill() + 64));
        assert_eq!(
            r.render_period(&mut out),
            PERIOD as usize,
            "re-locks after reset"
        );
        assert_eq!(r.obs.lock_count.load(Ordering::Relaxed), 2);
    }

    #[test]
    fn confirmed_reopen_restores_underfill_state_unless_a_real_loss_invalidated_it() {
        for (loss, after_reopen) in [
            ("none", false),
            ("direct", false),
            ("reset", false),
            ("reset", true),
            ("output", false),
            ("output", true),
            ("connection", false),
            ("connection", true),
            ("timing", false),
            ("timing", true),
        ] {
            let mut r = build_with_decay();
            r.latency_context(1, false);
            let mut out = vec![0; PERIOD as usize * 2];
            r.push_input(&tone(deep_prefill()));
            r.render_period(&mut out);
            for _ in 0..2000 {
                r.push_input(&tone(PERIOD as usize));
                r.render_period(&mut out);
                r.tick_decay(true);
            }
            r.push_input(&tone(PERIOD as usize + 32));
            r.render_period(&mut out);
            r.tick_decay(true);
            assert_eq!(r.hold_fill_frames(), TARGET + 32);
            let mut saved_controller = r.controller.clone();
            let held = r.decay.held_exact();
            if loss != "direct" {
                for _ in 0..(RING / PERIOD as usize + 1) {
                    saved_controller = r.controller.clone();
                    r.render_period(&mut out);
                    if !r.locked {
                        break;
                    }
                }
                assert!(!r.locked);
                assert_eq!(r.controller.ratio_ppm(), 0.0);
                assert_eq!(r.hold_fill_frames(), TARGET + CUSHION);
                for _ in 0..(RATE * 2 / PERIOD) {
                    r.render_period(&mut out);
                    r.tick_decay(false);
                }
            }
            assert!(saved_controller.ratio_ppm().abs() > 0.001);
            let counters = (
                r.controller.clamp_count(),
                r.controller.anti_windup_count(),
                r.decay.resumes(),
                r.decay.backoffs(),
            );
            if after_reopen {
                r.reopen();
            }
            match loss {
                "reset" => r.reset(), // Runtime loss and xrun use this boundary.
                "output" => r.output_published(0),
                "connection" => r.latency_context(2, false),
                "timing" => r.latency_context(1, true),
                _ => {}
            }
            r.reopen();
            let expected_ppm = if matches!(loss, "none" | "direct") {
                saved_controller.ratio_ppm()
            } else {
                saved_controller.reset();
                0.0
            };
            let expected_held = if matches!(loss, "none" | "direct" | "output") {
                held
            } else {
                (TARGET + CUSHION) as f64
            };
            if loss == "direct" {
                assert_eq!(r.render_period(&mut out), PERIOD as usize);
                assert!(out.iter().any(|&s| s != 0));
                assert_eq!(&out[out.len() - 2..], &[0, 0]);
            }
            let obs = r.observability();
            for _ in 0..(RATE * 3 / PERIOD) {
                r.latency_context(if loss == "connection" { 2 } else { 1 }, loss == "timing");
                assert_eq!(r.render_period(&mut out), 0);
                r.tick_decay(false);
                r.output_published(PERIOD);
                assert!(out.iter().all(|&s| s == 0));
                assert_eq!(r.controller.ratio_ppm(), expected_ppm, "{loss}");
                assert_eq!(r.decay.held_exact(), expected_held, "{loss}");
                assert_eq!(
                    obs.ratio_milli_ppm.load(Ordering::Relaxed) as i64,
                    (expected_ppm * 1000.0).round() as i64,
                );
                assert_eq!(
                    obs.held_target_frames.load(Ordering::Relaxed),
                    expected_held as u64
                );
            }
            assert_eq!(
                (
                    obs.clamp_count.load(Ordering::Relaxed),
                    obs.anti_windup_count.load(Ordering::Relaxed),
                    obs.warm_resumes.load(Ordering::Relaxed),
                    obs.latency_backoffs.load(Ordering::Relaxed)
                ),
                counters,
            );
            assert_eq!(r.ring.fill_frames(), 0);
            r.push_input(&vec![0; (r.startup_prefill_frames() - 1) * 2]);
            assert_eq!(r.render_period(&mut out), 0);
            r.push_input(&[0, 0]);
            assert_eq!(r.render_period(&mut out), PERIOD as usize);
            assert!(out.iter().all(|&s| s == 0));
            let expected_ratio = saved_controller.next_ratio(expected_held.round() - expected_held);
            assert!((r.controller.ratio_ppm() - (expected_ratio - 1.0) * 1e6).abs() < 1e-8);
        }
    }

    #[test]
    fn acquisition_underfill_retains_buffered_input_before_reprime() {
        let mut r = build();
        let obs = r.observability();
        let mut out = vec![0i32; PERIOD as usize * 2];
        r.push_input(&tone(deep_prefill() + 64));
        assert_eq!(r.render_period(&mut out), PERIOD as usize);

        // Starving inside the acquisition window must NOT clear the buffered input, or
        // a real hardware burst could lock/unlock cycle forever.
        for _ in 0..20 {
            if !r.locked {
                break;
            }
            r.render_period(&mut out);
        }

        assert!(!r.locked, "starved acquisition must unlock");
        assert_eq!(r.obs.unlock_count.load(Ordering::Relaxed), 1);
        assert!(
            r.ring.fill_frames() > 0,
            "early acquisition underfill must retain buffered input"
        );
        assert!(
            obs.fill_frames.load(Ordering::Relaxed) > 0,
            "published fill keeps showing retained acquisition input"
        );
    }

    #[test]
    fn underfill_unlock_drops_stale_tail_before_reprime() {
        let mut r = build();
        let obs = r.observability();
        let mut out = vec![0i32; PERIOD as usize * 2];
        r.push_input(&tone(deep_prefill() + 64));
        assert_eq!(r.render_period(&mut out), PERIOD as usize);

        // Past the acquisition grace window: stale pre-pause samples must not survive
        // into the next acquisition.
        let block = tone(PERIOD as usize);
        for _ in 0..r.acquisition_grace_periods {
            r.push_input(&block);
            assert_eq!(r.render_period(&mut out), PERIOD as usize);
        }
        for _ in 0..20 {
            if !r.locked {
                break;
            }
            r.render_period(&mut out);
        }
        assert!(!r.locked, "starved lane must unlock");
        assert_eq!(r.obs.unlock_count.load(Ordering::Relaxed), 1);
        assert_eq!(r.ring.fill_frames(), 0, "underfill clears stale audio");
        assert_eq!(
            obs.fill_frames.load(Ordering::Relaxed),
            0,
            "published fill resets with the cleared ring"
        );

        r.push_input(&tone(deep_prefill() - 1));
        assert_eq!(r.render_period(&mut out), 0);
        assert_eq!(r.obs.lock_count.load(Ordering::Relaxed), 1);
    }

    #[test]
    fn render_period_emits_exactly_one_period_of_samples() {
        let mut r = build();
        let mut out = vec![123i32; PERIOD as usize * 2];
        // No stale caller data left behind.
        r.render_period(&mut out);
        assert!(
            out.iter().all(|&s| s == 0),
            "silence fills the whole buffer"
        );
    }

    #[test]
    fn primes_to_target_plus_cushion_before_first_output() {
        let mut r = build();
        let mut out = vec![0i32; PERIOD as usize * 2];

        let old_threshold = TARGET + RADIUS_FRAMES as usize + 1; // enough without the cushion
        assert!(old_threshold < deep_prefill());
        r.push_input(&tone(old_threshold));
        assert_eq!(
            r.render_period(&mut out),
            0,
            "must still prime below the cushion threshold"
        );
        assert!(!r.locked, "no lock until the deep prefill seats");
        assert_eq!(r.obs.lock_count.load(Ordering::Relaxed), 0);

        r.push_input(&tone(CUSHION + PERIOD as usize));
        assert_eq!(r.render_period(&mut out), PERIOD as usize, "locks now");
        assert_eq!(r.obs.lock_count.load(Ordering::Relaxed), 1);
    }

    #[test]
    fn first_locked_period_is_ramped_from_silence() {
        let mut r = build();
        let mut out = vec![0i32; PERIOD as usize * 2];
        r.push_input(&tone_at(0, deep_prefill() + PERIOD as usize));

        assert_eq!(r.render_period(&mut out), PERIOD as usize);
        assert_eq!(r.obs.lock_count.load(Ordering::Relaxed), 1);
        let first_frame_peak = out[..2].iter().map(|&sample| sample.abs()).max().unwrap();
        let mid_period_peak = out[(PERIOD as usize)..(PERIOD as usize + 2)]
            .iter()
            .map(|&sample| sample.abs())
            .max()
            .unwrap();
        assert!(
            first_frame_peak <= 64 * I16_STEP,
            "first frame after silence must be de-click ramped, got {first_frame_peak}"
        );
        assert!(
            mid_period_peak > first_frame_peak * 16,
            "startup ramp should rise within the first real period"
        );
        assert_eq!(r.startup_ramp_frames_remaining, 0);
    }

    /// Without the tail, a host that stops mid-waveform makes a full-amplitude step.
    #[test]
    fn session_end_glides_the_last_frame_to_zero() {
        let mut r = build();
        let period = PERIOD as usize;
        let mut out = vec![0i32; period * 2];

        r.push_input(&tone_at(0, deep_prefill() + period));
        assert_eq!(r.render_period(&mut out), period);
        let last_peak = out[(period - 1) * 2..period * 2]
            .iter()
            .map(|&s| s.abs())
            .max()
            .unwrap();
        assert!(
            last_peak > 500,
            "fixture must end on real audio, got {last_peak}"
        );

        r.reset();
        assert_eq!(
            r.render_period(&mut out),
            period,
            "the tail is real audio and must be reported so the mixer sums it"
        );

        let magnitudes: Vec<i32> = (0..period)
            .map(|f| {
                out[f * 2..f * 2 + 2]
                    .iter()
                    .map(|&s| s.abs())
                    .max()
                    .unwrap()
            })
            .collect();
        assert!(
            magnitudes[0] > 0,
            "tail must start from the last emitted frame, not from zero"
        );
        assert!(
            magnitudes[0] <= last_peak,
            "tail may only attenuate: {} > {last_peak}",
            magnitudes[0]
        );
        assert_eq!(
            magnitudes[period - 1],
            0,
            "tail must land exactly on zero so the next period adds no step"
        );
        for pair in magnitudes.windows(2) {
            assert!(
                pair[1] <= pair[0],
                "tail must decay monotonically: {pair:?}"
            );
        }

        r.render_period(&mut out);
        assert!(
            out.iter().all(|&s| s == 0),
            "every period after the tail is true digital silence"
        );
    }

    #[test]
    fn a_fresh_lock_discards_a_pending_shutdown_tail() {
        let mut r = build();
        let period = PERIOD as usize;
        let mut out = vec![0i32; period * 2];

        r.push_input(&tone_at(0, deep_prefill() + period));
        assert_eq!(r.render_period(&mut out), period);
        r.reset();
        assert!(
            r.shutdown_ramp_frames_remaining > 0,
            "ending a session with real audio arms the tail"
        );

        r.push_input(&tone_at(0, deep_prefill() + period));
        assert_eq!(r.render_period(&mut out), period, "locks again");
        assert_eq!(
            r.shutdown_ramp_frames_remaining, 0,
            "the pending tail is discarded by the new lock"
        );
        assert!(
            r.last_frame.iter().any(|&s| s != 0),
            "a locked lane remembers the frame it just emitted"
        );
    }

    /// `plan_period` can lock and then unlock inside ONE call, arming a tail before any
    /// frame is emitted; a remembered frame from the previous session would decay stale
    /// audio into this one.
    #[test]
    fn a_fresh_lock_forgets_the_previous_sessions_frame() {
        let mut r = build();
        let period = PERIOD as usize;
        let mut out = vec![0i32; period * 2];

        r.push_input(&tone_at(0, deep_prefill() + period));
        assert_eq!(r.render_period(&mut out), period);
        assert!(
            r.last_frame.iter().any(|&s| s != 0),
            "session one must leave a frame that could go stale"
        );

        r.reset();
        r.push_input(&tone_at(0, deep_prefill() + period));
        r.try_lock();
        assert!(
            r.last_frame.iter().all(|&s| s == 0),
            "a fresh lock must forget the previous session's frame"
        );

        r.arm_shutdown_ramp();
        assert_eq!(
            r.shutdown_ramp_frames_remaining, 0,
            "nothing emitted this session, so nothing to decay"
        );
    }

    #[test]
    fn a_silent_lane_arms_no_tail() {
        let mut r = build();
        r.reset();
        assert_eq!(r.shutdown_ramp_frames_remaining, 0);
    }

    #[test]
    fn coldstart_steady_input_emits_zero_silence_after_prime() {
        let mut r = build();
        let mut out = vec![0i32; PERIOD as usize * 2];
        let period = PERIOD as usize;

        // Only silence AFTER lock counts; the prime's leading silence is expected.
        let mut phase = 0usize;
        let mut locked_at: Option<usize> = None;
        for i in 0..3000usize {
            r.push_input(&tone_at(phase, period));
            phase += period;
            let n = r.render_period(&mut out);
            if r.locked && locked_at.is_none() {
                locked_at = Some(i);
            }
            if let Some(lock_i) = locked_at {
                if i > lock_i {
                    assert_eq!(
                        n, period,
                        "post-lock render {i} fell back to silence (warm-up thrash)"
                    );
                }
            }
        }
        assert!(locked_at.is_some(), "must lock on a steady producer");
        assert_eq!(
            r.obs.lock_count.load(Ordering::Relaxed),
            1,
            "steady cold-start must lock exactly once"
        );
        assert_eq!(
            r.obs.unlock_count.load(Ordering::Relaxed),
            0,
            "steady cold-start must never unlock (no silence thrash)"
        );
    }

    #[test]
    fn coldstart_bursty_input_locks_once_and_ramps_first_audio() {
        let mut r = build();
        let mut out = vec![0i32; PERIOD as usize * 2];
        let period = PERIOD as usize;
        let startup_bursts = [0, period * 2, 0, period, period, 0, period * 2, period];

        let mut phase = 0usize;
        let mut locked_at: Option<usize> = None;
        let mut first_locked_period = Vec::new();
        for i in 0..3000usize {
            let frames = startup_bursts.get(i).copied().unwrap_or(period);
            if frames > 0 {
                r.push_input(&tone_at(phase, frames));
                phase += frames;
            }
            let n = r.render_period(&mut out);
            if r.locked && locked_at.is_none() {
                locked_at = Some(i);
                first_locked_period = out.clone();
                assert_eq!(n, period, "first locked bursty render emits audio");
            }
            if let Some(lock_i) = locked_at {
                if i > lock_i {
                    assert_eq!(
                        n, period,
                        "post-lock bursty render {i} fell back to silence"
                    );
                }
            }
        }

        assert!(locked_at.is_some(), "bursty cold-start must lock");
        assert_eq!(
            r.obs.lock_count.load(Ordering::Relaxed),
            1,
            "bursty cold-start must lock exactly once"
        );
        assert_eq!(
            r.obs.unlock_count.load(Ordering::Relaxed),
            0,
            "bursty cold-start must never unlock"
        );
        assert_eq!(
            r.obs.overrun_frames.load(Ordering::Relaxed),
            0,
            "bursty cold-start fixture must not hide drops in the resampler ring"
        );

        let first_frame_peak = first_locked_period[..2]
            .iter()
            .map(|&sample| sample.abs())
            .max()
            .unwrap();
        assert!(
            first_frame_peak <= 64 * I16_STEP,
            "first bursty audio frame must be ramped from silence, got {first_frame_peak}"
        );
    }

    #[test]
    fn host_probe_distinguishes_compliance_after_a_stalled_start() {
        // `first_low_max` (seconds) bounds the first time the lane holds its low floor.
        // A row with no startup deficit locks at ~22 s; offset 50 with a deficit locks
        // at ~61 s and offset -250 at ~99 s, because AwaitLock waits for the fill to
        // come to rest (#4659).
        //
        // The pause at 170..180 s clears the slowest row, which reaches its floor at
        // ~122 s: a resume is counted only after the lane has held that floor.
        for (
            prefill,
            compliant,
            short_periods,
            offset,
            bursty,
            output_stall,
            retries,
            first_low_max,
        ) in [
            (1024, true, 4, 50.0, false, false, 0, 90),
            (1500, false, 4, 50.0, false, false, 2, 0),
            (2560, true, 4, -250.0, false, false, 0, 150),
            (2560, true, 0, 250.0, false, false, 0, 35),
            (2560, true, 0, 50.0, false, false, 0, 35),
            (2560, false, 0, -250.0, false, false, 2, 0),
            (2560, false, 0, 250.0, false, false, 2, 0),
            (2560, true, 0, 0.0, true, false, 0, 35),
            (2560, true, 0, 50.0, false, true, 0, 35),
            // #4659: a startup deficit (128 fewer frames in each of the first two
            // periods) must not alias a compliant response.
            (2560, false, 2, 50.0, false, false, 2, 0),
        ] {
            let params = DecayParams {
                enabled: true,
                floor_frames: 576,
                stability_ms: 2000,
            };
            let mut r =
                LaneResampler::new(2, PERIOD, RATE, TARGET, 2048, MAX_PPM, RING, params).unwrap();
            r.latency_context(1, false);
            let gauges = r.observability();
            let mut out = vec![0i32; PERIOD as usize * 2];
            r.push_input(&tone(prefill + RADIUS_FRAMES as usize + 1));
            for _ in 0..(RATE / PERIOD) {
                r.render_period(&mut out);
                if r.locked {
                    break;
                }
            }
            let mut clock = HostClock::new(HostClockConfig {
                enabled: true,
                probe_ppm: 300.0,
            });
            clock.startup_neutralize();
            let mut pitch = 0.0;
            let mut fractional = 0.0_f64;
            let mut first_low = None;
            let mut resumed_at_low = false;
            let mut pending = 0;
            // The mid-pause reset restarts a non-compliant row's probe at ~181 s, and
            // two attempts then take ~54 s to a terminal Fail, so the run ends at 280
            // s.
            for period in 1..=(RATE * 280 / PERIOD) {
                let seconds = period * PERIOD / RATE;
                let paused = (170..180).contains(&seconds);
                r.latency_context(
                    1,
                    !matches!(clock.ladder(), Ladder::L0Locked | Ladder::Probing),
                );
                if period == RATE * 172 / PERIOD {
                    r.reset();
                }
                let host_ppm = offset + if compliant { pitch } else { 0.0 };
                fractional += PERIOD as f64 * (1.0 + host_ppm / 1e6);
                let frames = fractional.floor() as usize;
                fractional -= frames as f64;
                let frames = frames - if period <= short_periods { 128 } else { 0 };
                let dropped_output = output_stall && seconds < 3;
                let frames = if dropped_output {
                    frames * 3 / 4
                } else {
                    frames
                };
                if !paused {
                    pending += frames;
                    if !bursty || period % 8 != 0 {
                        r.push_input(&tone(pending));
                        pending = 0;
                    }
                }
                r.render_period(&mut out);
                r.tick_decay(clock.ladder() == Ladder::L0Locked);
                r.output_published(if dropped_output { 0 } else { PERIOD });
                if compliant && r.locked && r.hold_fill_frames() == 576 {
                    first_low.get_or_insert(seconds);
                    if seconds == 180 {
                        resumed_at_low = true;
                    }
                }
                let elapsed_frames = period as u64 * PERIOD as u64;
                if elapsed_frames / RATE as u64 == (elapsed_frames - PERIOD as u64) / RATE as u64 {
                    continue;
                }
                let obs = Obs {
                    playing: r.locked,
                    host_connected: true,
                    preempted: false,
                    steady: r.locked && !gauges.decay_refilling.load(Ordering::Relaxed),
                    fill_frames: gauges.fill_frames.load(Ordering::Relaxed) as f64 + 2560.0
                        - gauges.held_target_frames.load(Ordering::Relaxed) as f64,
                    correction_ppm: (gauges.ratio_milli_ppm.load(Ordering::Relaxed) as i64) as f64
                        / 1000.0,
                };
                for Action::WritePitch { ppm, .. } in
                    clock.tick(obs, elapsed_frames * 1000 / RATE as u64)
                {
                    pitch = ppm.round();
                }
                if !compliant {
                    assert_ne!(
                        clock.ladder(),
                        Ladder::L0Locked,
                        "prefill={prefill} offset={offset} short_periods={short_periods} \
                         second={seconds}: a noncompliant host must never reach L0Locked \
                         (fill={:.0} held={} correction={:.1})",
                        obs.fill_frames,
                        gauges.held_target_frames.load(Ordering::Relaxed),
                        obs.correction_ppm,
                    );
                }
            }
            assert_eq!(
                clock.probe_result(),
                if compliant {
                    ProbeResult::Pass
                } else {
                    ProbeResult::Fail
                },
                "prefill={prefill} offset={offset} short_periods={short_periods} \
                 bursty={bursty}: no verdict by end of run (first_low={first_low:?}, \
                 hold_fill_frames={})",
                r.hold_fill_frames(),
            );
            assert_eq!(
                clock.ladder(),
                if compliant {
                    Ladder::L0Locked
                } else {
                    Ladder::L2Fallback
                },
                "prefill={prefill} offset={offset} short_periods={short_periods}: \
                 unexpected ladder state at end of run (first_low={first_low:?})"
            );
            assert_eq!(r.obs.unlock_count.load(Ordering::Relaxed), 1);
            assert_eq!(r.decay.backoffs(), 0);
            if compliant {
                assert!(
                    first_low.unwrap() < first_low_max,
                    "prefill={prefill} offset={offset} short_periods={short_periods} \
                     bursty={bursty} first_low={first_low:?}"
                );
                assert!(
                    resumed_at_low,
                    "prefill={prefill} offset={offset} short_periods={short_periods}: \
                     lane did not relock at hold_fill_frames()=576 by the pause window's end \
                     (first_low={first_low:?}, hold_fill_frames={})",
                    r.hold_fill_frames(),
                );
                assert_eq!(
                    r.decay.resumes(),
                    1,
                    "prefill={prefill} offset={offset} short_periods={short_periods}: \
                     expected exactly one decay resume across the pause/reset \
                     (first_low={first_low:?}, backoffs={})",
                    r.decay.backoffs(),
                );
            }
            assert_eq!(
                clock.probe_retries(),
                retries,
                "prefill={prefill} offset={offset} short_periods={short_periods} \
                 compliant={compliant}: unexpected retry count \
                 (first_low={first_low:?}, probe_result={:?})",
                clock.probe_result(),
            );
            assert_eq!(
                r.hold_fill_frames() < 2560,
                compliant,
                "prefill={prefill} offset={offset} short_periods={short_periods} \
                 compliant={compliant}: hold_fill_frames()={} did not match the \
                 expected decay-floor-vs-ceiling split (first_low={first_low:?})",
                r.hold_fill_frames(),
            );
        }
    }

    /// The LATENCY setpoint is identical in both; only the burst headroom differs.
    #[test]
    fn larger_ring_absorbs_a_burst_a_tight_ring_overruns() {
        let tight = TARGET + CUSHION + PERIOD as usize + RADIUS_FRAMES as usize + 1;
        let roomy = 16_384usize;
        // Exceeds the tight ring's headroom in one push, like a big catch-up read after
        // a host stall.
        let burst = tight + 1024;

        let mut tight_r = LaneResampler::new(
            2,
            PERIOD,
            RATE,
            TARGET,
            CUSHION,
            MAX_PPM,
            tight,
            DecayParams::disabled(),
        )
        .unwrap();
        let mut roomy_r = LaneResampler::new(
            2,
            PERIOD,
            RATE,
            TARGET,
            CUSHION,
            MAX_PPM,
            roomy,
            DecayParams::disabled(),
        )
        .unwrap();
        let mut out = vec![0i32; PERIOD as usize * 2];
        tight_r.push_input(&tone(deep_prefill() + 64));
        roomy_r.push_input(&tone(deep_prefill() + 64));
        tight_r.render_period(&mut out);
        roomy_r.render_period(&mut out);
        assert_eq!(tight_r.target_fill_frames, roomy_r.target_fill_frames);

        tight_r.push_input(&tone(burst));
        roomy_r.push_input(&tone(burst));
        assert!(
            tight_r.obs.overrun_frames.load(Ordering::Relaxed) > 0,
            "a burst past the tight ring's headroom must overrun"
        );
        assert_eq!(
            roomy_r.obs.overrun_frames.load(Ordering::Relaxed),
            0,
            "the larger ring must absorb the same burst with no overrun"
        );
    }

    fn build_with_decay() -> LaneResampler {
        let params = DecayParams {
            enabled: true,
            floor_frames: (TARGET + 32) as u64,
            stability_ms: 1, // clamped up to 1 period
        };
        LaneResampler::new(2, PERIOD, RATE, TARGET, CUSHION, MAX_PPM, RING, params)
            .expect("resampler builds with decay armed")
    }

    #[test]
    fn decay_disabled_holds_target_at_ceiling_forever() {
        let mut r = build();
        let ceiling = (TARGET + CUSHION) as u64;
        assert_eq!(r.hold_fill_frames() as u64, ceiling);
        assert_eq!(r.obs.held_target_frames.load(Ordering::Relaxed), ceiling);
        r.push_input(&tone(deep_prefill() + 64));
        for _ in 0..500 {
            r.push_input(&tone(PERIOD as usize));
            r.render_period(&mut vec![0i32; PERIOD as usize * 2]);
            r.tick_decay(true);
            assert_eq!(r.hold_fill_frames() as u64, ceiling);
            assert!(!r.obs.decay_active.load(Ordering::Relaxed));
        }
    }

    #[test]
    fn decay_lowers_and_publishes_the_held_target_after_timing_passes() {
        let mut r = build_with_decay();
        let ceiling = (TARGET + CUSHION) as u64;
        let floor = (TARGET + 32) as u64;
        for _ in 0..100 {
            r.tick_decay(true);
        }
        assert_eq!(r.hold_fill_frames() as u64, ceiling, "unlocked → ceiling");

        let mut out = vec![0i32; PERIOD as usize * 2];
        r.push_input(&tone(deep_prefill() + 64));
        assert_eq!(r.render_period(&mut out), PERIOD as usize);
        assert!(r.locked);

        let block = tone(PERIOD as usize);
        for _ in 0..5000 {
            r.push_input(&block);
            r.render_period(&mut out);
            r.tick_decay(true);
            if r.hold_fill_frames() as u64 == floor {
                break;
            }
        }
        assert_eq!(
            r.hold_fill_frames() as u64,
            floor,
            "decay must descend to the floor under sustained lock+l0"
        );
        assert_eq!(r.obs.held_target_frames.load(Ordering::Relaxed), floor);
        assert_eq!(
            r.observability().held_target_frames.load(Ordering::Relaxed),
            floor
        );
        assert_eq!(r.observability().target_fill_frames, ceiling);
        assert_eq!(r.observability().decay_floor_frames, floor);
    }

    #[test]
    fn decay_frozen_without_a_timing_result_or_observed_connection() {
        let mut r = build_with_decay();
        let ceiling = (TARGET + CUSHION) as u64;
        let mut out = vec![0i32; PERIOD as usize * 2];
        r.push_input(&tone(deep_prefill() + 64));
        assert_eq!(r.render_period(&mut out), PERIOD as usize);
        let block = tone(PERIOD as usize);
        // No connection was ever observed, so the decay needs the DLL at l0.
        for _ in 0..2000 {
            r.push_input(&block);
            r.render_period(&mut out);
            r.tick_decay(false);
        }
        assert_eq!(
            r.hold_fill_frames() as u64,
            ceiling,
            "held target must stay at the ceiling while DLL is not l0"
        );
        assert!(!r.obs.decay_active.load(Ordering::Relaxed));
    }

    #[test]
    fn fast_descent_preserves_audio_and_keeps_clock_correction_separate() {
        let mut r = LaneResampler::new(
            2,
            PERIOD,
            RATE,
            TARGET,
            2048,
            MAX_PPM,
            RING,
            DecayParams {
                enabled: true,
                floor_frames: 576,
                stability_ms: 2000,
            },
        )
        .unwrap();
        r.latency_context(1, false);
        let mut phase = r.startup_prefill_frames();
        r.push_input(&tone_at(0, phase));
        let mut out = vec![0i32; PERIOD as usize * 2];
        r.render_period(&mut out);
        let mut previous = [out[out.len() - 2], out[out.len() - 1]];
        for _ in 0..(RATE * 25 / PERIOD) {
            r.push_input(&tone_at(phase, PERIOD as usize));
            phase += PERIOD as usize;
            assert_eq!(r.render_period(&mut out), PERIOD as usize);
            r.tick_decay(false);
            for frame in out.chunks_exact(2) {
                for channel in 0..2 {
                    // i64, because the difference of two spine-scale samples can exceed
                    // i32.
                    assert!(
                        (frame[channel] as i64 - previous[channel] as i64).abs()
                            < 140 * I16_STEP as i64
                    );
                    previous[channel] = frame[channel];
                }
            }
            assert!(r.controller.ratio_ppm().abs() < 1.0);
            assert!(r.decay.demand_ppm().abs() <= decay::BUFFER_ADJUST_PPM);
        }
        assert_eq!(r.hold_fill_frames(), 576);
        assert_eq!(r.decay.demand_ppm(), 0.0);
        assert_eq!(r.obs.unlock_count.load(Ordering::Relaxed), 0);
        assert_eq!(r.obs.overrun_frames.load(Ordering::Relaxed), 0);
    }

    #[test]
    fn pauses_reuse_the_buffer_but_short_stalls_and_disconnects_do_not() {
        for (idle_periods, disconnect, output_lost, expected) in [
            (2000, false, false, 544),
            (2, false, false, 768),
            (2000, true, false, 768),
            (2, false, true, 544),
            (2000, false, true, 544),
        ] {
            let mut r = build_with_decay();
            r.latency_context(1, false);
            let mut out = vec![0i32; PERIOD as usize * 2];
            r.push_input(&tone(deep_prefill()));
            r.render_period(&mut out);
            for _ in 0..2000 {
                r.push_input(&tone(PERIOD as usize));
                r.render_period(&mut out);
                r.tick_decay(true);
            }
            assert_eq!(r.hold_fill_frames(), 544);
            r.reset();
            for i in 0..idle_periods {
                if output_lost {
                    r.output_published(0);
                } else if i == 1000 {
                    r.reset();
                }
                r.render_period(&mut out);
                r.tick_decay(false);
            }
            if disconnect {
                r.latency_context(2, false);
            }
            assert_eq!(r.hold_fill_frames(), expected);
            r.push_input(&tone(r.startup_prefill_frames()));
            r.render_period(&mut out);
            r.tick_decay(false);
            assert_eq!(r.hold_fill_frames(), expected);
            let resumes = u64::from(expected == 544 && !output_lost);
            assert_eq!(r.decay.resumes(), resumes);
            assert_eq!(
                r.decay.backoffs(),
                u64::from(idle_periods == 2 && !output_lost)
            );
            if expected == 544 {
                r.latency_context(1, true);
                for _ in 0..1000 {
                    r.push_input(&tone(PERIOD as usize));
                    r.render_period(&mut out);
                    r.tick_decay(false);
                }
                assert_eq!(r.hold_fill_frames(), 768);
                assert_eq!(r.decay.resumes(), resumes);
                assert_eq!(r.obs.unlock_count.load(Ordering::Relaxed), 0);
            }
        }
    }

    /// #3464.
    #[test]
    fn a_railed_ratio_increments_the_published_clamp_counter() {
        let mut r = build();
        let mut out = vec![0i32; PERIOD as usize * 2];
        r.push_input(&tone(deep_prefill() + 64));
        assert_eq!(r.render_period(&mut out), PERIOD as usize);
        let obs = r.observability();
        assert_eq!(
            obs.clamp_count.load(Ordering::Relaxed),
            0,
            "no rail before the overfill"
        );
        // Far more than ±500 ppm can drain (±0.128 frames/period), so the output clamp
        // engages period after period.
        r.push_input(&tone(4000));
        let block = tone(PERIOD as usize);
        for _ in 0..2000 {
            r.push_input(&block);
            r.render_period(&mut out);
        }
        assert!(
            obs.clamp_count.load(Ordering::Relaxed) > 0,
            "a sustained overfill must surface on the published clamp counter"
        );
        assert_eq!(
            obs.ratio_milli_ppm.load(Ordering::Relaxed) as i64,
            (MAX_PPM * 1000.0) as i64,
            "the bounded ratio itself sits pinned at the +authority rail"
        );
    }

    /// An armed decay FROZEN by `dll_l0=false` must be BIT-IDENTICAL to decay disabled
    /// over the SAME delivery trace, which has TWO regimes, both load-bearing:
    ///
    /// 1. A COALESCING-CHURN window (every 8th period stalls) that DOES produce
    ///    unlocks, so a freeze that touched lock, silence or output accounting would
    ///    diverge.
    /// 2. A long CLEAN LOCKED TAIL, past the 10 s (~1875-period) stability window. Only
    ///    here does the freeze do any work: without it the armed run lowers `held`. The
    ///    churn window cannot catch that, since every unlock resets the stability
    ///    count.
    #[test]
    fn armed_frozen_decay_is_bit_identical_to_disabled_over_the_same_trace() {
        // 256 + a one-period cushion = 512 held, with min_safe 274: one fully withheld
        // delivery drops the fill to 256, which unlocks. The default 2560 cannot dip
        // that far on one stall.
        const CHURNY_TARGET: usize = 256;
        // Churn only here; the rest of the trace is the clean locked tail.
        const CHURN_PERIODS: usize = 1000;
        const TRACE_PERIODS: usize = 6000;
        fn run(decay_enabled: bool) -> (u64, u64, u64, u64, u64, u64) {
            let params = DecayParams {
                enabled: decay_enabled,
                floor_frames: 306,
                stability_ms: 10_000,
            };
            let mut r = LaneResampler::new(
                2,
                PERIOD,
                RATE,
                CHURNY_TARGET,
                PERIOD as usize,
                MAX_PPM,
                RING,
                params,
            )
            .expect("lane builds");
            let mut out = vec![0i32; PERIOD as usize * 2];
            let period = PERIOD as usize;
            // FNV-1a over every rendered sample, so the identity covers the emitted PCM
            // and not only the counters.
            let mut checksum: u64 = 0xcbf2_9ce4_8422_2325;
            let mut absorb = |out: &[i32]| {
                for s in out {
                    checksum ^= *s as u32 as u64;
                    checksum = checksum.wrapping_mul(0x0000_0100_0000_01b3);
                }
            };
            // The gadget's coalescing shape: the host produces one period per render,
            // but a stall withholds the delivery and the next push flushes it in one
            // burst.
            let mut phase = 0usize;
            let mut pending = 0usize; // host-produced but not yet delivered
            r.push_input(&tone_at(phase, CHURNY_TARGET + PERIOD as usize + 64));
            phase += CHURNY_TARGET + PERIOD as usize + 64;
            r.render_period(&mut out);
            absorb(&out);
            r.tick_decay(false);
            // Between stalls the on-time deliveries keep the fill tight at the
            // setpoint, so each stall reliably dips it.
            for i in 0..TRACE_PERIODS {
                pending += period;
                if i % 8 == 7 && i < CHURN_PERIODS {
                    // Stall: withhold this interval's delivery.
                } else {
                    r.push_input(&tone_at(phase, pending));
                    phase += pending;
                    pending = 0;
                }
                r.render_period(&mut out);
                absorb(&out);
                r.tick_decay(false);
            }
            let o = r.observability();
            (
                o.unlock_count.load(Ordering::Relaxed),
                o.lock_count.load(Ordering::Relaxed),
                o.held_target_frames.load(Ordering::Relaxed),
                o.silence_frames.load(Ordering::Relaxed),
                o.output_frames.load(Ordering::Relaxed),
                checksum,
            )
        }
        let disabled = run(false);
        let armed_frozen = run(true);
        assert_eq!(
            armed_frozen, disabled,
            "ARMED+frozen(not_l0) decay must be bit-identical to disabled \
             (unlocks, locks, held, silence, output, PCM checksum) — any \
             divergence means the NotL0 freeze is NOT mechanically inert (PR \
             #1141 regression). The clean locked tail is what makes deleting the \
             NotL0 snap-back diverge `held`; the churn window keeps it non-vacuous."
        );
        assert!(
            disabled.0 > 0,
            "the coalescing window must produce unlocks, or the identity proves nothing"
        );
        assert_eq!(
            disabled.2,
            (CHURNY_TARGET + PERIOD as usize) as u64,
            "the disabled run's held target must stay at the static ceiling \
             (target 256 + cushion 256 = 512); if this drifts the trace geometry \
             changed and the freeze comparison is no longer meaningful"
        );
    }

    #[test]
    fn decay_snaps_back_to_ceiling_on_reset() {
        let mut r = build_with_decay();
        let ceiling = (TARGET + CUSHION) as u64;
        let floor = (TARGET + 32) as u64;
        let mut out = vec![0i32; PERIOD as usize * 2];
        r.push_input(&tone(deep_prefill() + 64));
        assert_eq!(r.render_period(&mut out), PERIOD as usize);
        let block = tone(PERIOD as usize);
        for _ in 0..5000 {
            r.push_input(&block);
            r.render_period(&mut out);
            r.tick_decay(true);
            if r.hold_fill_frames() as u64 == floor {
                break;
            }
        }
        assert!(r.hold_fill_frames() as u64 <= floor + 16);
        // A host pause: the next lock must seat at the full cushion.
        r.reset();
        assert_eq!(
            r.hold_fill_frames() as u64,
            ceiling,
            "reset must snap the held target back to the acquisition ceiling"
        );
        assert_eq!(r.obs.held_target_frames.load(Ordering::Relaxed), ceiling);
    }

    #[test]
    fn decay_relock_after_underfill_seats_at_ceiling() {
        // Re-seating at the shallow decayed depth gives relock chatter.
        let mut r = build_with_decay();
        let ceiling = (TARGET + CUSHION) as u64;
        let floor = (TARGET + 32) as u64;
        let mut out = vec![0i32; PERIOD as usize * 2];
        r.push_input(&tone(deep_prefill() + 64));
        assert_eq!(r.render_period(&mut out), PERIOD as usize);
        let block = tone(PERIOD as usize);
        // Prove stable for the acquisition grace window, then decay down.
        for _ in 0..r.acquisition_grace_periods {
            r.push_input(&block);
            r.render_period(&mut out);
            r.tick_decay(true);
        }
        for _ in 0..5000 {
            r.push_input(&block);
            r.render_period(&mut out);
            r.tick_decay(true);
            if r.hold_fill_frames() as u64 == floor {
                break;
            }
        }
        assert!(r.hold_fill_frames() as u64 <= floor + 16);
        for _ in 0..20 {
            if !r.locked {
                break;
            }
            r.render_period(&mut out);
        }
        assert!(!r.locked, "starved lane must unlock");
        assert_eq!(
            r.hold_fill_frames() as u64,
            ceiling,
            "underfill unlock must snap the held target back to the ceiling"
        );
        assert_eq!(
            r.startup_prefill_frames(),
            ceiling as usize + RADIUS_FRAMES as usize + 1
        );
    }

    /// A known 24-bit sample in S24-in-S32 placement. A `>> 16` at the capture boundary
    /// would discard its low byte (`0x56`).
    const HIRES_PATTERN: i32 = 0x1234_5600;
    /// The positive 24-bit rail, same placement.
    const HIRES_POSITIVE_RAIL: i32 = 0x7fff_ff00;
    /// The negative 24-bit rail, same placement: exactly `i32::MIN`.
    const HIRES_NEGATIVE_RAIL: i32 = i32::MIN;

    fn wide_dc(value: i32, frames: usize) -> Vec<i32> {
        vec![value; frames * 2]
    }

    /// Drive a lane to lock on a CONSTANT spine-scale input and return a steady-state
    /// rendered period. The kernel's coefficients sum to 1, so a DC input interpolates
    /// back to itself and any bit loss is the conversion's.
    ///
    /// It keeps feeding, because a prime-once lane underfills into silence, and skips
    /// the first period, which the startup ramp scales.
    fn steady_period(value: i32) -> Vec<i32> {
        let mut r = build();
        let mut out = vec![0i32; PERIOD as usize * 2];
        r.push_input(&wide_dc(value, deep_prefill() + PERIOD as usize));
        for _ in 0..3 {
            r.push_input(&wide_dc(value, PERIOD as usize));
            assert_eq!(r.render_period(&mut out), PERIOD as usize);
        }
        out
    }

    #[test]
    fn a_hi_res_sample_keeps_its_low_bits_through_the_render() {
        for pattern in [HIRES_PATTERN, HIRES_POSITIVE_RAIL, HIRES_NEGATIVE_RAIL] {
            let rendered = steady_period(pattern);
            for (i, &s) in rendered.iter().enumerate() {
                assert_eq!(
                    s, pattern,
                    "rendered sample {i} must carry {pattern:#010x} exactly",
                );
            }
            // What a high-word-only route would land on.
            let low_word = (pattern as u32 & 0xffff) as i32;
            if low_word != 0 {
                assert_ne!(
                    rendered[0],
                    pattern.wrapping_sub(low_word),
                    "the low word must survive the render"
                );
            }
        }
    }

    /// The counters and the lock flag must move together.
    #[test]
    fn the_route_primes_locks_and_unlocks() {
        let mut r = build();
        let mut out = vec![0i32; PERIOD as usize * 2];

        assert_eq!(r.render_period(&mut out), 0);
        assert!(out.iter().all(|&s| s == 0));
        assert!(r.obs.silence_frames.load(Ordering::Relaxed) > 0);
        assert!(!r.is_locked());

        r.push_input(&tone(deep_prefill() + PERIOD as usize));
        assert_eq!(r.render_period(&mut out), PERIOD as usize);
        assert!(r.is_locked());
        assert_eq!(r.obs.lock_count.load(Ordering::Relaxed), 1);

        for _ in 0..8 {
            r.render_period(&mut out);
        }
        assert!(
            r.obs.unlock_count.load(Ordering::Relaxed) > 0,
            "starvation must actually have unlocked the lane"
        );
        assert!(!r.is_locked(), "a starved lane must end unlocked");
    }
}
