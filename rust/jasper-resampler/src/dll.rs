// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

//! A pure, allocation-free clock-tracking delay-locked loop: the JTS port of PipeWire's
//! `spa_dll` (`spa/include/spa/utils/dll.h`, MIT, © 2019 Wim Taymans), plus the
//! variance-driven adaptive bandwidth PipeWire's ALSA plugin wraps around it.
//! PipeWire's `max_resync` hard-jump is absent: a large but valid buffer-fill excursion
//! must slew back, not restart the loop.
//!
//! A first-order "nudge the rate by the buffer error" loop leaves a *standing* offset
//! under a constant rate error and tends to oscillate. The third integrator (`z3`)
//! gives **zero steady-state frequency AND phase error**: a constant ppm offset settles
//! to a steady ratio with no residual drift.
//!
//! The loop is dimensionless: feed it the same error units every cycle and it returns a
//! unitless ratio centred on 1.0. The ratio must drive the clock whose error it is fed.
//! Driven open loop with a fixed non-zero error, the integrators ramp without bound.

/// PipeWire's bandwidth clamp (`SPA_DLL_BW_MAX` / `SPA_DLL_BW_MIN`). Wide to
/// acquire lock fast, narrow once locked to reject jitter.
const BW_MAX: f64 = 0.128;
const BW_MIN: f64 = 0.016;

/// The bare `spa_dll` port: three cascaded integrators, lifted verbatim and kept apart
/// from the bandwidth policy in [`Dll`], so it stays auditable against upstream line
/// for line.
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

    /// `spa_dll_set_bw`: recompute the loop coefficients. The integrator state stays,
    /// so a live retune causes no phase glitch.
    fn set_bw(&mut self, bw: f64, period: f64, rate: f64) {
        let w = 2.0 * std::f64::consts::PI * bw * period / rate;
        self.w0 = 1.0 - (-20.0 * w).exp();
        self.w1 = w * 1.5 / period;
        self.w2 = w / 1.5;
    }

    /// `spa_dll_update`: advance the integrators by one error sample.
    fn update(&mut self, err: f64) -> f64 {
        self.z1 += self.w0 * (self.w1 * err - self.z1);
        self.z2 += self.w0 * (self.z1 - self.z2);
        self.z3 += self.w2 * self.z2;
        1.0 - (self.z2 + self.z3)
    }
}

#[derive(Debug, Clone, Copy)]
pub(crate) struct DllConfig {
    /// Nominal cycle size in error-unit samples (PipeWire's quantum). With `rate` it
    /// sets the loop timescale; it is not a buffer bound.
    pub period: f64,
    pub rate: f64,
    /// Bandwidth used to acquire lock, clamped to `[BW_MIN, BW_MAX]`.
    pub initial_bw: f64,
    /// `update` calls between adaptive-bandwidth retunes (PipeWire: 3–5 s of cycles).
    /// `0` fixes the bandwidth.
    pub bw_retune_period: u64,
    /// Slew clamp: the error fed to the integrators is limited to
    /// `[-max_error, max_error]`, which keeps the conditionally-stable loop stable
    /// under a big fill excursion. This is PipeWire's `max_error`
    /// (`SPA_MAX(256, (threshold+headroom)/2)`). `0` (or non-finite) disables it.
    pub max_error: f64,
}

impl DllConfig {
    /// Tuning for an audio clock at `rate` Hz scheduled in `period` frames: acquire at
    /// the max bandwidth, retune about every second.
    pub fn for_rate(period: u32, rate: u32) -> Self {
        let period = period.max(1) as f64;
        let rate = rate.max(1) as f64;
        let bw_retune_period = (rate / period).round().max(1.0) as u64;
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

#[derive(Debug, Clone)]
pub(crate) struct Dll {
    config: DllConfig,
    dll: SpaDll,
    // Exponential running error statistics, on the loop's own per-cycle averaging
    // weight (`w0`) so that they track its settling timescale.
    err_avg: f64,
    err_var: f64,
    avg_coeff: f64,
    ratio: f64,
    bandwidth: f64,
    updates_since_retune: u64,
}

impl Dll {
    pub fn new(config: DllConfig) -> Self {
        let initial_bw = clamp_bw(config.initial_bw);
        let mut dll = SpaDll::new();
        dll.set_bw(initial_bw, config.period, config.rate);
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

    /// Discard integrator and statistics state and return to the acquire bandwidth. For
    /// a hard discontinuity (xrun recovery, device re-open), where the loop must not
    /// slew from a stale operating point.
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

    /// Feed one error sample and return the corrected ratio. A non-finite error is
    /// ignored, so one bad reading cannot poison the integrators. The integrators see
    /// the clamped error; the statistics see the RAW error.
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

    fn accumulate_error(&mut self, err: f64) {
        let delta = err - self.err_avg;
        self.err_avg += self.avg_coeff * delta;
        // West-style EW variance: non-negative by construction.
        self.err_var = (1.0 - self.avg_coeff) * (self.err_var + self.avg_coeff * delta * delta);
    }

    /// PipeWire's variance-driven retune: wide while acquiring (large error or
    /// variance), narrow once locked.
    fn maybe_retune_bandwidth(&mut self) {
        let retune_period = self.config.bw_retune_period;
        if retune_period == 0 || self.updates_since_retune < retune_period {
            return;
        }
        self.updates_since_retune = 0;
        let target_bw = clamp_bw((self.err_avg.abs() + self.err_var.max(0.0).sqrt()) / 1000.0);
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

    /// Closed-loop clock simulator. A producer writes `PERIOD * (1 + ppm/1e6)` frames
    /// per cycle into a ring held at `TARGET` fill; the consumer drains
    /// `PERIOD * ratio`. The loop is fed `TARGET - fill`: a too-full ring gives a
    /// negative error, a ratio above 1 and a faster consumer. Returns the per-cycle
    /// ratio history.
    fn run_closed_loop(dll: &mut Dll, ppm: f64, cycles: usize) -> Vec<f64> {
        const TARGET: f64 = 4096.0;
        let producer_per_cycle = PERIOD * (1.0 + ppm / 1.0e6);
        let mut fill = TARGET;
        let mut ratio = 1.0_f64;
        let mut ratios = Vec::with_capacity(cycles);
        for _ in 0..cycles {
            fill += producer_per_cycle - ratio * PERIOD;
            ratio = dll.update(TARGET - fill);
            ratios.push(ratio);
        }
        ratios
    }

    #[test]
    fn constant_offset_converges_to_zero_residual() {
        let mut dll = audio_dll();
        run_closed_loop(&mut dll, 50.0, 60_000);
        // Only the phase and frequency integrators can do this under a constant +50 ppm
        // forcing; a first-order loop keeps a standing offset.
        assert!(
            dll.err_avg.abs() < 1e-2,
            "residual error should vanish, got mean={}",
            dll.err_avg
        );
    }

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
            // SAME direction as the source offset: a faster producer needs a faster
            // consumer to hold the fill steady.
            assert!(
                ((dll.ratio - 1.0) * 1.0e6 - ppm).abs() < 3.0,
                "ratio should match ~{ppm} ppm, got {}",
                dll.ratio
            );
        }
    }

    /// A badly-tuned first-order loop ping-pongs across its target.
    #[test]
    fn does_not_oscillate_under_constant_forcing() {
        let mut dll = audio_dll();
        let ratios = run_closed_loop(&mut dll, 50.0, 80_000);
        let tail = &ratios[70_000..];
        let target: f64 = tail.iter().sum::<f64>() / tail.len() as f64;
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
        assert!(
            sign_flips < 50,
            "settled ratio oscillates ({sign_flips} sign flips across target)"
        );
        let var: f64 = tail
            .iter()
            .map(|r| (r - target) * (r - target))
            .sum::<f64>()
            / tail.len() as f64;
        assert!(var < 1e-16, "settled ratio variance too large: {var}");
    }

    #[test]
    fn acquisition_does_not_wildly_overshoot() {
        let mut dll = audio_dll();
        let ratios = run_closed_loop(&mut dll, 50.0, 80_000);
        let target_ppm = (ratios.last().unwrap() - 1.0) * 1.0e6;
        let peak_ppm = ratios
            .iter()
            .map(|r| (r - 1.0) * 1.0e6)
            .fold(0.0_f64, |m, p| m.max(p.abs()));
        // A critically or over-damped DLL overshoots modestly.
        assert!(
            peak_ppm <= target_ppm.abs() * 3.0 + 1.0,
            "acquisition overshoot too large: peak={peak_ppm} ppm target={target_ppm} ppm"
        );
    }

    #[test]
    fn bandwidth_narrows_after_lock() {
        let mut dll = audio_dll();
        assert!(
            (dll.bandwidth - BW_MAX).abs() < 1e-9,
            "should acquire at BW_MAX, got {}",
            dll.bandwidth
        );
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

    #[test]
    fn slew_clamp_bounds_a_spike() {
        let cfg = DllConfig::for_rate(1024, 48_000);
        let spike = cfg.max_error * 4.0;
        let mut clamped_dll = Dll::new(cfg);
        let r_clamped = clamped_dll.update(spike);
        assert_ne!(r_clamped, 1.0, "a spike must still move the ratio");

        let mut unclamped_cfg = cfg;
        unclamped_cfg.max_error = 0.0;
        let mut unclamped_dll = Dll::new(unclamped_cfg);
        let r_unclamped = unclamped_dll.update(spike);
        assert!(
            (r_clamped - 1.0).abs() < (r_unclamped - 1.0).abs(),
            "clamp must bound the correction: clamped={r_clamped} unclamped={r_unclamped}"
        );
        // The clamp must not hide the RAW spike from the error statistics.
        assert!(clamped_dll.err_avg.abs() > 0.0);
    }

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
        assert!(d.update(1.0).is_finite());
    }

    /// The statistics must never feed a NaN into the bandwidth retune.
    #[test]
    fn error_statistics_stay_finite_and_nonnegative() {
        let mut dll = audio_dll();
        for i in 0..50_000 {
            let x = ((i as f64) * 0.7).sin() * 4.0;
            dll.update(x);
        }
        assert!(dll.err_avg.is_finite());
        assert!(dll.err_var.is_finite());
        assert!(dll.err_var >= 0.0);
        assert!(dll.bandwidth >= BW_MIN && dll.bandwidth <= BW_MAX);
    }
}
