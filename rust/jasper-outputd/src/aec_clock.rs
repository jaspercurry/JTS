// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

//! Passive sample-rate-offset (SRO) estimator for the chip-AEC reference. The output
//! DAC and the XVF3800 mic can run on different physical clocks; when the DAC drifts,
//! the 16 kHz chip reference de-aligns from what the mic hears and hardware echo
//! cancellation degrades. This module only MEASURES that drift, for `/state` and
//! `jasper-doctor`.
//!
//! Consumed frames = `frames_written - snd_pcm_delay_frames`, converted to seconds in
//! each endpoint's OWN nominal clock. `sro_ppm = (slope - 1) * 1e6`, where
//! `slope = d(dac_seconds) / d(chip_ref_seconds)`. **Positive ppm means the DAC clock
//! runs fast relative to the XVF clock**; a shared physical clock reads ~0.
//!
//! A least-squares fit over a window, so one bad sample does not dominate. Not
//! `jasper_resampler`'s delay-locked loop: its slew clamp collapses offsets of
//! ~500-5000 ppm toward zero, which would report a compensable mismatch as coherent.

/// Up to this absolute ppm the chip reference needs no compensation. PROVISIONAL: tune
/// per DAC profile on hardware. The HiFiBerry DAC8x measured 0.157 ppm mean over ~18
/// min.
pub const SRO_COHERENT_PPM: f64 = 5.0;

/// At one sample per ~second a ~32 s window: long enough that frame-counter
/// quantization averages out to a sub-ppm slope, short enough to follow a genuine clock
/// change.
const WINDOW: usize = 32;

/// Fewer samples than this do not give a trustworthy slope.
const MIN_SAMPLES: usize = 8;

/// Real clock pairs are within a few hundred ppm, so a slope beyond this means a
/// counter glitched.
const MAX_PLAUSIBLE_PPM: f64 = 5_000.0;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SroStatus {
    /// Not enough samples yet; estimate is `None`.
    Observing,
    /// A trusted slope estimate is available.
    Locked,
    /// Counters went non-monotonic or a sample was implausible; estimate is
    /// `None` and downstream should fall back rather than trust drift.
    Untrusted,
}

impl SroStatus {
    pub fn as_str(self) -> &'static str {
        match self {
            SroStatus::Observing => "observing",
            SroStatus::Locked => "locked",
            SroStatus::Untrusted => "untrusted",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum AecClockVerdict {
    /// Locked and within `SRO_COHERENT_PPM`: the reference needs no
    /// compensation.
    Coherent,
    /// A real, steady offset beyond `SRO_COHERENT_PPM`.
    Compensable,
    /// Untrusted estimate: drift cannot be measured right now.
    Fallback,
}

impl AecClockVerdict {
    pub fn as_str(self) -> &'static str {
        match self {
            AecClockVerdict::Coherent => "coherent",
            AecClockVerdict::Compensable => "compensable",
            AecClockVerdict::Fallback => "fallback",
        }
    }
}

#[derive(Debug, Clone, Copy)]
struct Sample {
    dac_seconds: f64,
    chip_ref_seconds: f64,
}

/// Never panics; fails soft to `Untrusted` + `None` on bad input.
#[derive(Debug)]
pub struct SroEstimator {
    ring: [Sample; WINDOW],
    len: usize,
    next: usize,
    status: SroStatus,
    sro_ppm: Option<f64>,
    last_dac_consumed: Option<f64>,
    last_chip_ref_consumed: Option<f64>,
}

impl Default for SroEstimator {
    fn default() -> Self {
        Self::new()
    }
}

impl SroEstimator {
    pub fn new() -> Self {
        Self {
            ring: [Sample {
                dac_seconds: 0.0,
                chip_ref_seconds: 0.0,
            }; WINDOW],
            len: 0,
            next: 0,
            status: SroStatus::Observing,
            sro_ppm: None,
            last_dac_consumed: None,
            last_chip_ref_consumed: None,
        }
    }

    /// `*_delay_frames` is `snd_pcm_delay`. The estimate is `None` while observing or
    /// untrusted.
    pub fn update(
        &mut self,
        dac_frames_written: u64,
        dac_delay_frames: u64,
        chip_ref_frames_written: u64,
        chip_ref_delay_frames: u64,
        chip_ref_rate: u32,
    ) -> (Option<f64>, SroStatus) {
        if chip_ref_rate == 0 {
            return self.mark_untrusted();
        }
        // Delay greater than written is implausible; fail soft.
        let dac_consumed = match (dac_frames_written).checked_sub(dac_delay_frames) {
            Some(v) => v as f64,
            None => return self.mark_untrusted(),
        };
        let chip_ref_consumed = match (chip_ref_frames_written).checked_sub(chip_ref_delay_frames) {
            Some(v) => v as f64,
            None => return self.mark_untrusted(),
        };

        // Consumed counts only advance: a decrease is a counter reset or a snapshot
        // tear, so drop the history.
        if let (Some(prev_dac), Some(prev_chip)) =
            (self.last_dac_consumed, self.last_chip_ref_consumed)
        {
            if dac_consumed < prev_dac || chip_ref_consumed < prev_chip {
                self.reset_window();
                self.last_dac_consumed = Some(dac_consumed);
                self.last_chip_ref_consumed = Some(chip_ref_consumed);
                return (self.sro_ppm, self.status);
            }
        }
        self.last_dac_consumed = Some(dac_consumed);
        self.last_chip_ref_consumed = Some(chip_ref_consumed);

        // u64->f64 is lossless below 2^53 frames (~6000 years at 48 kHz).
        let sample = Sample {
            dac_seconds: dac_consumed / f64::from(jasper_pcm::SAMPLE_RATE),
            chip_ref_seconds: chip_ref_consumed / f64::from(chip_ref_rate),
        };
        self.ring[self.next] = sample;
        self.next = (self.next + 1) % WINDOW;
        if self.len < WINDOW {
            self.len += 1;
        }

        self.recompute();
        (self.sro_ppm, self.status)
    }

    pub fn status(&self) -> SroStatus {
        self.status
    }

    pub fn sro_ppm(&self) -> Option<f64> {
        self.sro_ppm
    }

    pub fn verdict(&self) -> AecClockVerdict {
        verdict_for(self.status, self.sro_ppm)
    }

    fn recompute(&mut self) {
        if self.len < MIN_SAMPLES {
            self.status = SroStatus::Observing;
            self.sro_ppm = None;
            return;
        }
        match self.least_squares_slope() {
            Some(slope) => {
                let ppm = (slope - 1.0) * 1.0e6;
                if !ppm.is_finite() || ppm.abs() > MAX_PLAUSIBLE_PPM {
                    self.status = SroStatus::Untrusted;
                    self.sro_ppm = None;
                } else {
                    self.status = SroStatus::Locked;
                    self.sro_ppm = Some(ppm);
                }
            }
            // No spread on the x axis.
            None => {
                self.status = SroStatus::Observing;
                self.sro_ppm = None;
            }
        }
    }

    /// Least-squares slope of `dac_seconds` (y) vs `chip_ref_seconds` (x).
    fn least_squares_slope(&self) -> Option<f64> {
        let n = self.len as f64;
        let mut sum_x = 0.0;
        let mut sum_y = 0.0;
        for s in self.iter() {
            sum_x += s.chip_ref_seconds;
            sum_y += s.dac_seconds;
        }
        let mean_x = sum_x / n;
        let mean_y = sum_y / n;
        let mut sxx = 0.0;
        let mut sxy = 0.0;
        for s in self.iter() {
            let dx = s.chip_ref_seconds - mean_x;
            sxx += dx * dx;
            sxy += dx * (s.dac_seconds - mean_y);
        }
        if sxx <= 0.0 {
            return None;
        }
        Some(sxy / sxx)
    }

    fn iter(&self) -> impl Iterator<Item = &Sample> {
        self.ring.iter().take(self.len)
    }

    fn reset_window(&mut self) {
        self.len = 0;
        self.next = 0;
        self.status = SroStatus::Observing;
        self.sro_ppm = None;
    }

    fn mark_untrusted(&mut self) -> (Option<f64>, SroStatus) {
        self.status = SroStatus::Untrusted;
        self.sro_ppm = None;
        (self.sro_ppm, self.status)
    }
}

/// Free function so the `/state` serializer can classify a snapshot without an
/// `SroEstimator`.
pub fn verdict_for(status: SroStatus, sro_ppm: Option<f64>) -> AecClockVerdict {
    match status {
        SroStatus::Untrusted | SroStatus::Observing => AecClockVerdict::Fallback,
        SroStatus::Locked => match sro_ppm {
            Some(ppm) if ppm.abs() < SRO_COHERENT_PPM => AecClockVerdict::Coherent,
            Some(_) => AecClockVerdict::Compensable,
            // Locked-without-estimate is unreachable, but never panic.
            None => AecClockVerdict::Fallback,
        },
    }
}

/// Allocates, so call it OUTSIDE any estimator lock.
pub fn verdict_reason_for(status: SroStatus, sro_ppm: Option<f64>) -> String {
    match verdict_for(status, sro_ppm) {
        AecClockVerdict::Coherent => format!(
            "sro {:.1} ppm within coherent threshold ({:.1} ppm)",
            sro_ppm.unwrap_or(0.0),
            SRO_COHERENT_PPM,
        ),
        AecClockVerdict::Compensable => format!(
            "sro {:.1} ppm exceeds coherent threshold ({:.1} ppm)",
            sro_ppm.unwrap_or(0.0),
            SRO_COHERENT_PPM,
        ),
        AecClockVerdict::Fallback => match status {
            SroStatus::Observing => format!("observing: need {} samples to lock", MIN_SAMPLES),
            _ => "drift untrusted (counter non-monotonic or implausible)".to_string(),
        },
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const CHIP_RATE: u32 = 16_000;

    /// Each step advances ~1 s of XVF time; the DAC clock runs `ppm` fast.
    fn drive(estimator: &mut SroEstimator, samples: usize, ppm: f64) -> (Option<f64>, SroStatus) {
        let mut chip_written: u64 = 0;
        // A constant in-flight depth does not affect the slope.
        let dac_delay: u64 = 1024;
        let chip_delay: u64 = 320;
        let mut out = (None, SroStatus::Observing);
        for step in 1..=samples {
            chip_written += u64::from(CHIP_RATE);
            // Round the CUMULATIVE target, not the per-step increment, or the counter
            // accumulates a one-sided rounding bias.
            let dac_written = (48_000.0 * step as f64 * (1.0 + ppm / 1.0e6)).round() as u64;
            out = estimator.update(dac_written, dac_delay, chip_written, chip_delay, CHIP_RATE);
        }
        out
    }

    #[test]
    fn coherent_clocks_read_near_zero_ppm() {
        let mut est = SroEstimator::new();
        let (ppm, status) = drive(&mut est, WINDOW, 0.0);
        assert_eq!(status, SroStatus::Locked);
        let ppm = ppm.expect("locked estimate present");
        assert!(ppm.abs() < 0.5, "expected ~0 ppm, got {ppm}");
        assert_eq!(est.verdict(), AecClockVerdict::Coherent);
    }

    #[test]
    fn fast_dac_reads_positive_fifty_ppm() {
        let mut est = SroEstimator::new();
        let (ppm, status) = drive(&mut est, WINDOW, 50.0);
        assert_eq!(status, SroStatus::Locked);
        let ppm = ppm.expect("locked estimate present");
        assert!((ppm - 50.0).abs() < 2.0, "expected ~+50 ppm, got {ppm}");
        assert_eq!(est.verdict(), AecClockVerdict::Compensable);
    }

    #[test]
    fn non_monotonic_counter_marks_untrusted_or_resets() {
        let mut est = SroEstimator::new();
        let (_, status) = drive(&mut est, WINDOW, 50.0);
        assert_eq!(status, SroStatus::Locked);
        // Delay exceeds written.
        let (ppm, status) = est.update(100, 200, 16_000, 320, CHIP_RATE);
        assert_eq!(status, SroStatus::Untrusted);
        assert!(ppm.is_none());
        assert_eq!(est.verdict(), AecClockVerdict::Fallback);
    }

    #[test]
    fn too_few_samples_stay_observing() {
        let mut est = SroEstimator::new();
        let (ppm, status) = drive(&mut est, MIN_SAMPLES - 1, 50.0);
        assert_eq!(status, SroStatus::Observing);
        assert!(ppm.is_none());
        assert_eq!(est.verdict(), AecClockVerdict::Fallback);
        assert!(verdict_reason_for(est.status(), est.sro_ppm()).contains("observing"));
    }

    #[test]
    fn zero_chip_rate_is_untrusted_not_panic() {
        let mut est = SroEstimator::new();
        let (ppm, status) = est.update(48_000, 1024, 16_000, 320, 0);
        assert_eq!(status, SroStatus::Untrusted);
        assert!(ppm.is_none());
    }

    #[test]
    fn implausible_slope_is_untrusted() {
        let mut est = SroEstimator::new();
        // 50000 ppm (5%) is far beyond any real crystal pair.
        let (ppm, status) = drive(&mut est, WINDOW, 50_000.0);
        assert_eq!(status, SroStatus::Untrusted);
        assert!(ppm.is_none());
        assert_eq!(est.verdict(), AecClockVerdict::Fallback);
    }
}
