// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

//! A pure, allocation-free clock-tracking delay-locked loop.
//!
//! This is the JTS port of PipeWire's `spa_dll`
//! (`spa/include/spa/utils/dll.h`, MIT, © 2019 Wim Taymans) — the ~20-line
//! second-order DLL it uses to reconcile two free-running audio clocks into a
//! rate ratio near 1.0. The math is lifted verbatim (see [`SpaDll`]); this
//! module adds, on top of the bare loop, the variance-driven adaptive bandwidth
//! PipeWire's ALSA plugin wraps around it. Its `max_resync` hard-jump is absent:
//! a large but valid buffer-fill excursion must slew back, not restart the loop.
//!
//! # Why a DLL and not a PI nudge
//!
//! Keeping two free-running clocks sample-aligned is a delay-locked-loop
//! problem by definition. A naïve first-order "nudge the rate by the buffer
//! error" loop leaves a *standing* offset under a constant rate error and
//! tends to oscillate. The DLL's third integrator (`z3`) gives **zero
//! steady-state frequency AND phase error** — a constant ppm offset settles to
//! a steady ratio with no residual drift. That property is the whole reason
//! this exists; it is pinned by the unit tests.
//!
//! # What this module is NOT
//!
//! No I/O, no ALSA, no threads, no PipeWire dependency. It is fed a scalar
//! error each cycle and returns a scalar ratio. The *error source* (a buffer
//! fill delta, an `snd_pcm_delay` reading, a reference-vs-output timing gap)
//! and what to *do* with the ratio (drive a resampler, or merely observe) are
//! the caller's concern — this module is the single shared loop primitive that
//! every clock-domain boundary composes.
//!
//! # Units
//!
//! The loop is dimensionless: feed it the same error units every cycle and it
//! returns a unitless ratio centred on 1.0 (`> 1.0` = run faster, `< 1.0` =
//! slower).
//!
//! A DLL is meant to run *in a feedback loop*: the ratio it returns drives the
//! clock whose error it is fed, so at lock the error is nulled. Drive it open
//! loop with a fixed non-zero error and the integrators ramp without bound —
//! that is unphysical, not a bug. The closed-loop convergence (a constant
//! offset → steady ratio, zero residual) is exercised by the module's tests.

/// PipeWire's bandwidth clamp (`SPA_DLL_BW_MAX` / `SPA_DLL_BW_MIN`). Wide to
/// acquire lock fast, narrow once locked to reject jitter.
const BW_MAX: f64 = 0.128;
const BW_MIN: f64 = 0.016;

/// The faithful `spa_dll` port: three cascaded integrators, lifted verbatim
/// from `spa/include/spa/utils/dll.h`. Holds ONLY the loop state; the adaptive
/// bandwidth policy lives in [`Dll`]. Keeping the bare loop separate
/// keeps the port auditable against upstream line-for-line.
///
/// Upstream also caches the last-set `bw` in the struct for its own retune
/// bookkeeping; here the [`Dll`] wrapper owns the live bandwidth, so this bare
/// struct carries only the integrator/coefficient state to stay DRY.
#[derive(Debug, Clone, Copy)]
struct SpaDll {
    z1: f64,
    z2: f64,
    z3: f64,
    w0: f64,
    w1: f64,
    w2: f64,
}

impl SpaDll {
    /// `spa_dll_init`: zero the integrators.
    fn new() -> Self {
        Self {
            z1: 0.0,
            z2: 0.0,
            z3: 0.0,
            w0: 0.0,
            w1: 0.0,
            w2: 0.0,
        }
    }

    /// `spa_dll_set_bw`: recompute the loop coefficients for a bandwidth.
    ///
    /// `w = 2*PI*bw*period/rate`, `w0 = 1 - exp(-20*w)`, `w1 = w*1.5/period`,
    /// `w2 = w/1.5`. Setting the bandwidth does NOT disturb the integrator
    /// state, so it can be retuned live without a phase glitch.
    fn set_bw(&mut self, bw: f64, period: f64, rate: f64) {
        let w = 2.0 * std::f64::consts::PI * bw * period / rate;
        self.w0 = 1.0 - (-20.0 * w).exp();
        self.w1 = w * 1.5 / period;
        self.w2 = w / 1.5;
    }

    /// `spa_dll_update`: advance the three integrators by one error sample and
    /// return the corrected ratio (`1.0 - (z2 + z3)`).
    fn update(&mut self, err: f64) -> f64 {
        self.z1 += self.w0 * (self.w1 * err - self.z1);
        self.z2 += self.w0 * (self.z1 - self.z2);
        self.z3 += self.w2 * self.z2;
        1.0 - (self.z2 + self.z3)
    }
}

/// Tuning for a [`Dll`].
#[derive(Debug, Clone, Copy)]
pub(crate) struct DllConfig {
    /// Nominal cycle size in error-unit samples (PipeWire's quantum/period).
    /// Only sets the loop timescale with `rate`; it is not a buffer bound.
    pub period: f64,
    /// Nominal rate the period is measured against (e.g. 48000). With `period`
    /// this fixes the loop's natural timescale.
    pub rate: f64,
    /// Initial bandwidth, used to acquire lock before the adaptive retune
    /// narrows it. Clamped to `[BW_MIN, BW_MAX]`.
    pub initial_bw: f64,
    /// How many `update` calls between adaptive-bandwidth retunes. PipeWire
    /// retunes every 3–5 s; at one error sample per cycle this is that window
    /// expressed in cycles. `0` disables the adaptive retune (fixed bandwidth).
    pub bw_retune_period: u64,
    /// Slew clamp: the error fed to the integrators is limited to
    /// `[-max_error, max_error]` so a single large transient produces a bounded
    /// correction rather than slamming the loop. This is PipeWire's `max_error`
    /// (`SPA_MAX(256, (threshold+headroom)/2)`), and it is what keeps the
    /// conditionally-stable loop stable under a big fill excursion. The raw
    /// (unclamped) error still drives the error statistics.
    /// `0` (or non-finite) disables the clamp.
    pub max_error: f64,
}

impl DllConfig {
    /// Default tuning for an audio clock at `rate` Hz scheduled in `period`
    /// frames. Acquires at the max bandwidth and retunes roughly every
    /// `rate / period` cycles (≈ 1 s).
    pub fn for_rate(period: u32, rate: u32) -> Self {
        let period = period.max(1) as f64;
        let rate = rate.max(1) as f64;
        // ≈ 1 s of cycles, floored at 1 so the retune always eventually runs.
        let bw_retune_period = (rate / period).round().max(1.0) as u64;
        // PipeWire's max_error floor is 256 frames or half a quantum, whichever
        // is larger; the slew clamp keeps the loop stable under a fill spike.
        let max_error = 256.0_f64.max(period / 2.0);
        Self {
            period,
            rate,
            initial_bw: BW_MAX,
            bw_retune_period,
            max_error,
        }
    }
}

/// The shared clock-tracking loop: a [`SpaDll`] plus the adaptive bandwidth and
/// the running error statistics that steer it. One scalar error per cycle in,
/// the corrected ratio out. Allocation-free.
#[derive(Debug, Clone)]
pub(crate) struct Dll {
    config: DllConfig,
    dll: SpaDll,
    // Exponential running error statistics. The averaging constant is the
    // loop's own w0 so the stats track the loop's settling timescale.
    err_avg: f64,
    err_var: f64,
    avg_coeff: f64,
    ratio: f64,
    bandwidth: f64,
    updates_since_retune: u64,
}

impl Dll {
    /// Construct a loop with the given tuning and acquire-bandwidth.
    pub fn new(config: DllConfig) -> Self {
        let initial_bw = clamp_bw(config.initial_bw);
        let mut dll = SpaDll::new();
        dll.set_bw(initial_bw, config.period, config.rate);
        // Track the error statistics on the loop's own settling timescale.
        // w0 is the loop's per-cycle averaging weight; reuse it so the stats
        // and the loop agree on "recent".
        let avg_coeff = dll.w0.clamp(1e-4, 1.0);
        Self {
            config,
            dll,
            err_avg: 0.0,
            err_var: 0.0,
            avg_coeff,
            ratio: 1.0,
            bandwidth: initial_bw,
            updates_since_retune: 0,
        }
    }

    /// Re-initialise the loop, discarding integrator and statistics state but
    /// keeping the configuration. This is `spa_dll_init` + a bandwidth reset —
    /// call it on a hard discontinuity (xrun recovery, device re-open) so the
    /// loop re-locks from scratch instead of slewing from a stale operating point.
    pub fn reset(&mut self) {
        let initial_bw = clamp_bw(self.config.initial_bw);
        self.dll = SpaDll::new();
        self.dll
            .set_bw(initial_bw, self.config.period, self.config.rate);
        self.avg_coeff = self.dll.w0.clamp(1e-4, 1.0);
        self.err_avg = 0.0;
        self.err_var = 0.0;
        self.ratio = 1.0;
        self.bandwidth = initial_bw;
        self.updates_since_retune = 0;
    }

    /// Feed one error sample and return the corrected ratio.
    ///
    /// A non-finite error is ignored (the prior ratio is returned) so a single
    /// bad reading can never poison the integrators. The error is clamped to
    /// `max_error` before driving the integrators (the slew clamp that keeps the
    /// conditionally-stable loop stable), while the RAW error drives the error
    /// statistics.
    pub fn update(&mut self, err: f64) -> f64 {
        if !err.is_finite() {
            return self.ratio;
        }

        let clamped = self.clamp_error(err);
        self.ratio = self.dll.update(clamped);
        self.accumulate_error(err);
        self.updates_since_retune += 1;
        self.maybe_retune_bandwidth();
        self.ratio
    }

    fn clamp_error(&self, err: f64) -> f64 {
        let max_error = self.config.max_error;
        if max_error.is_finite() && max_error > 0.0 {
            err.clamp(-max_error, max_error)
        } else {
            err
        }
    }

    /// Exponential mean/variance update on the loop's own averaging weight.
    fn accumulate_error(&mut self, err: f64) {
        let delta = err - self.err_avg;
        self.err_avg += self.avg_coeff * delta;
        // West-style EW variance: track the squared deviation from the new
        // mean toward the same coefficient. Non-negative by construction.
        self.err_var = (1.0 - self.avg_coeff) * (self.err_var + self.avg_coeff * delta * delta);
    }

    /// PipeWire's variance-driven retune: `bw = (|err_avg| + sqrt(err_var)) /
    /// 1000`, clamped to `[BW_MIN, BW_MAX]`. Wide while acquiring (large error
    /// / variance), narrow once locked (small, steady error).
    fn maybe_retune_bandwidth(&mut self) {
        let retune_period = self.config.bw_retune_period;
        if retune_period == 0 || self.updates_since_retune < retune_period {
            return;
        }
        self.updates_since_retune = 0;
        let target_bw = clamp_bw((self.err_avg.abs() + self.err_var.max(0.0).sqrt()) / 1000.0);
        // Only touch the loop coefficients if the bandwidth actually moved —
        // set_bw is cheap but this keeps the retune a no-op when settled.
        if (target_bw - self.bandwidth).abs() > f64::EPSILON {
            self.bandwidth = target_bw;
            self.dll
                .set_bw(target_bw, self.config.period, self.config.rate);
        }
    }
}

fn clamp_bw(bw: f64) -> f64 {
    if !bw.is_finite() {
        return BW_MIN;
    }
    bw.clamp(BW_MIN, BW_MAX)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn audio_dll() -> Dll {
        Dll::new(DllConfig::for_rate(1024, 48_000))
    }

    const PERIOD: f64 = 1024.0;

    /// Closed-loop clock simulator — the faithful test harness for a DLL.
    ///
    /// A DLL is meant to live in a feedback loop: the ratio it returns *drives*
    /// the clock whose error it is fed, so a settled loop has its error nulled.
    /// Testing it open-loop (handing it a fixed error forever) is unphysical —
    /// the third integrator ramps without bound because nothing cancels the
    /// forcing.
    ///
    /// Model (PipeWire's capture / negative-feedback convention): a producer
    /// writes `PERIOD * (1 + ppm/1e6)` frames per cycle into a ring held at
    /// `TARGET` fill; our consumer drains `PERIOD * ratio`. The error the loop
    /// is fed is `TARGET - fill` (negative feedback: fill too high → positive
    /// error → speed the consumer up). At lock the consumer ratio matches the
    /// producer's `ppm` and the fill error nulls — the z3 property. Returns the
    /// per-cycle ratio history.
    fn run_closed_loop(dll: &mut Dll, ppm: f64, cycles: usize) -> Vec<f64> {
        const TARGET: f64 = 4096.0;
        let producer_per_cycle = PERIOD * (1.0 + ppm / 1.0e6);
        let mut fill = TARGET;
        let mut ratio = 1.0_f64;
        let mut ratios = Vec::with_capacity(cycles);
        for _ in 0..cycles {
            // Producer writes; consumer drains at the previous ratio.
            fill += producer_per_cycle - ratio * PERIOD;
            // Negative feedback: error pushes the consumer toward target fill.
            ratio = dll.update(TARGET - fill);
            ratios.push(ratio);
        }
        ratios
    }

    /// The defining property: a constant clock offset settles to a steady ratio
    /// with ZERO residual phase error (the z3 third-integrator property). A
    /// first-order loop CANNOT do this — it leaves a standing offset.
    #[test]
    fn constant_offset_converges_to_zero_residual() {
        let mut dll = audio_dll();
        run_closed_loop(&mut dll, 50.0, 60_000);
        // The loop drove its own residual phase error to ~0 despite the
        // constant +50 ppm forcing — only possible with the phase+frequency
        // integrators. A first-order nudge loop would sit at a standing offset.
        assert!(
            dll.err_avg.abs() < 1e-2,
            "residual error should vanish, got mean={}",
            dll.err_avg
        );
    }

    /// The ratio tracks the offset with the right magnitude AND sign: a source
    /// running +50 ppm fast is matched by an output ratio ~50 ppm fast (SAME
    /// direction). A faster-filling ring needs a faster consumer to hold the
    /// fill level steady — the ratio nulls the standing error, it does not
    /// invert the offset.
    #[test]
    fn tracks_a_constant_offset_without_standing_error() {
        for ppm in [-120.0, -50.0, 50.0, 120.0] {
            let mut dll = audio_dll();
            run_closed_loop(&mut dll, ppm, 80_000);
            assert!(
                dll.err_avg.abs() < 1e-2,
                "standing error should be driven out at {ppm} ppm, got {}",
                dll.err_avg
            );
            // Output ratio runs the SAME direction as the source offset: a
            // faster producer needs a faster consumer to hold the fill steady.
            assert!(
                ((dll.ratio - 1.0) * 1.0e6 - ppm).abs() < 3.0,
                "ratio should match ~{ppm} ppm, got {}",
                dll.ratio
            );
        }
    }

    /// The failure mode the DLL exists to avoid: NO sustained oscillation. In a
    /// closed loop the settled ratio must converge monotonically to its target,
    /// not ring around it — once settled, the ratio's sign of change must not
    /// keep flipping. (A badly-tuned first-order loop ping-pongs across target.)
    #[test]
    fn does_not_oscillate_under_constant_forcing() {
        let mut dll = audio_dll();
        let ratios = run_closed_loop(&mut dll, 50.0, 80_000);
        // Look only at the settled tail.
        let tail = &ratios[70_000..];
        let target: f64 = tail.iter().sum::<f64>() / tail.len() as f64;
        // Count sign flips of (ratio - target). Sustained oscillation produces
        // many; a settled, jitter-free loop produces ~none.
        let mut sign_flips = 0usize;
        let mut prev_sign = 0i8;
        for r in tail {
            let s = ((r - target).signum()) as i8;
            if s != 0 && prev_sign != 0 && s != prev_sign {
                sign_flips += 1;
            }
            if s != 0 {
                prev_sign = s;
            }
        }
        // Allow a handful from f64 rounding at the noise floor; reject ringing.
        assert!(
            sign_flips < 50,
            "settled ratio oscillates ({sign_flips} sign flips across target)"
        );
        // And the settled spread is tiny.
        let var: f64 = tail
            .iter()
            .map(|r| (r - target) * (r - target))
            .sum::<f64>()
            / tail.len() as f64;
        assert!(var < 1e-16, "settled ratio variance too large: {var}");
    }

    /// Overshoot bound: acquiring the lock from cold must not wildly overshoot
    /// the target ratio (an unstable / under-damped loop would). The peak
    /// correction stays within a small multiple of the steady-state target.
    #[test]
    fn acquisition_does_not_wildly_overshoot() {
        let mut dll = audio_dll();
        let ratios = run_closed_loop(&mut dll, 50.0, 80_000);
        let target_ppm = (ratios.last().unwrap() - 1.0) * 1.0e6;
        let peak_ppm = ratios
            .iter()
            .map(|r| (r - 1.0) * 1.0e6)
            .fold(0.0_f64, |m, p| m.max(p.abs()));
        // A critically/over-damped DLL overshoots modestly; cap at 3x target.
        assert!(
            peak_ppm <= target_ppm.abs() * 3.0 + 1.0,
            "acquisition overshoot too large: peak={peak_ppm} ppm target={target_ppm} ppm"
        );
    }

    /// The adaptive bandwidth must NARROW after lock: it acquires wide (to lock
    /// fast) then shrinks toward BW_MIN once the closed-loop error and its
    /// variance are small (to reject jitter).
    #[test]
    fn bandwidth_narrows_after_lock() {
        let mut dll = audio_dll();
        // Starts at the acquire (max) bandwidth.
        assert!(
            (dll.bandwidth - BW_MAX).abs() < 1e-9,
            "should acquire at BW_MAX, got {}",
            dll.bandwidth
        );
        // A locked closed loop drives the error → 0, so |avg| and variance
        // shrink → the retune narrows the bandwidth to the BW_MIN floor.
        run_closed_loop(&mut dll, 50.0, 80_000);
        assert!(
            dll.bandwidth < BW_MAX,
            "bandwidth should narrow after lock, still {}",
            dll.bandwidth
        );
        assert!(
            dll.bandwidth >= BW_MIN,
            "bandwidth must respect BW_MIN, got {}",
            dll.bandwidth
        );
    }

    /// The slew clamp (`max_error`) bounds the per-cycle correction when a
    /// transient error spikes: the loop slews, it does not slam and it does not
    /// restart.
    #[test]
    fn slew_clamp_bounds_a_spike() {
        let cfg = DllConfig::for_rate(1024, 48_000);
        let spike = cfg.max_error * 4.0;
        let mut clamped_dll = Dll::new(cfg);
        let r_clamped = clamped_dll.update(spike);
        assert_ne!(r_clamped, 1.0, "a spike must still move the ratio");

        // The same spike with the clamp disabled moves the ratio much further.
        let mut unclamped_cfg = cfg;
        unclamped_cfg.max_error = 0.0;
        let mut unclamped_dll = Dll::new(unclamped_cfg);
        let r_unclamped = unclamped_dll.update(spike);
        assert!(
            (r_clamped - 1.0).abs() < (r_unclamped - 1.0).abs(),
            "clamp must bound the correction: clamped={r_clamped} unclamped={r_unclamped}"
        );
        // But the RAW spike is still visible in the error statistics (it is not
        // hidden by the clamp), so telemetry still sees the excursion.
        assert!(clamped_dll.err_avg.abs() > 0.0);
    }

    /// A non-finite error is ignored, never poisoning the integrators.
    #[test]
    fn non_finite_error_is_ignored() {
        let mut dll = audio_dll();
        for _ in 0..1000 {
            dll.update(1.0);
        }
        let ratio_before = dll.ratio;
        let mean_before = dll.err_avg;
        let r = dll.update(f64::NAN);
        assert_eq!(r, ratio_before, "NaN returns the prior ratio unchanged");
        assert_eq!(dll.err_avg, mean_before, "NaN does not count as an update");
        let r = dll.update(f64::INFINITY);
        assert_eq!(r, ratio_before, "inf returns the prior ratio unchanged");
    }

    /// Zero error keeps the ratio at exactly unity (no spurious correction).
    #[test]
    fn zero_error_holds_unity() {
        let mut dll = audio_dll();
        for _ in 0..10_000 {
            let r = dll.update(0.0);
            assert!(
                (r - 1.0).abs() < 1e-12,
                "zero error must hold unity, got {r}"
            );
        }
    }

    #[test]
    fn reset_clears_the_loop_and_the_statistics() {
        let mut dll = audio_dll();
        for _ in 0..40_000 {
            dll.update(2.0);
        }
        dll.reset();
        assert_eq!(dll.ratio, 1.0);
        assert_eq!(dll.err_avg, 0.0);
        assert!(
            (dll.bandwidth - BW_MAX).abs() < 1e-9,
            "reset returns to acquire bandwidth"
        );
        assert_eq!(dll.update(0.0), 1.0, "no integrator survives a reset");
    }

    /// The bare spa_dll port reproduces the upstream coefficients exactly.
    #[test]
    fn spa_dll_coefficients_match_upstream_formula() {
        let mut d = SpaDll::new();
        let bw = 0.05;
        let period = 1024.0;
        let rate = 48_000.0;
        d.set_bw(bw, period, rate);
        let w = 2.0 * std::f64::consts::PI * bw * period / rate;
        assert!((d.w0 - (1.0 - (-20.0 * w).exp())).abs() < 1e-15);
        assert!((d.w1 - (w * 1.5 / period)).abs() < 1e-15);
        assert!((d.w2 - (w / 1.5)).abs() < 1e-15);
        // The bare update returns 1 - (z2 + z3) and is finite for a finite err.
        assert!(d.update(1.0).is_finite());
    }

    /// Error statistics stay non-negative (variance) and finite under a noisy
    /// error stream — they must never feed a NaN into the bandwidth retune.
    #[test]
    fn error_statistics_stay_finite_and_nonnegative() {
        let mut dll = audio_dll();
        for i in 0..50_000 {
            // Pseudo-noise: deterministic, bounded, sign-alternating.
            let x = ((i as f64) * 0.7).sin() * 4.0;
            dll.update(x);
        }
        assert!(dll.err_avg.is_finite());
        assert!(dll.err_var.is_finite());
        assert!(dll.err_var >= 0.0);
        assert!(dll.bandwidth >= BW_MIN && dll.bandwidth <= BW_MAX);
    }
}
