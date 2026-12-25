// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

//! A pure, arbitrary-ratio windowed-sinc resampler and the rate controller
//! that drives it.
//!
//! This crate is the ONE shared resampling algorithm in the JTS audio
//! daemons. Three composable pieces — [`SincTable`] (the precomputed
//! Blackman-Harris windowed-sinc interpolation kernel), [`RateController`]
//! (a delay-locked loop wired to a buffer-fill error and bounded
//! by an output ppm clamp), and [`AudioRing`] (the phase-continuous input
//! buffer the kernel interpolates against) — each with its constraints on its
//! own item.
//!
//! `jasper-fanin`'s `lane_resampler.rs` is the sole consumer of the resampling
//! algorithm itself ([`AudioRing`] + [`SincTable`] + [`RateController`]).
//!
//! # What this crate is NOT
//!
//! No I/O, no ALSA, no threads, no allocation on the hot path. It is fed interleaved samples and a ratio and
//! returns interleaved samples; *where* they come from and *how* the ratio is
//! decided (a queue depth, an `snd_pcm_delay` reading) are the caller's
//! concern, so it compiles and unit-tests on any host.
//!
//! # Sample width
//!
//! [`AudioRing`] stores i32 spine-scale samples. [`SincTable::interpolate_frame`]
//! accumulates in `f64` and rounds once with [`clamp_i32`].
//!
//! # The capture-follower ratio convention
//!
//! The [`RateController`] sign follows PipeWire's *capture* direction: it
//! feeds the DLL the **negated** fill error (`fill - target`), so a too-full
//! ring (`error_frames > 0`) settles to `ratio > 1`. A caller advancing its
//! own read cursor by `ratio` input frames per output frame consumes input
//! **faster** and emits **fewer** output frames at `ratio > 1` — draining the
//! ring. This is mathematically PipeWire's capture `1.0 / corr`, located as
//! the single inversion at the DLL's error input.
//!
//! ```
//! use jasper_resampler::{AudioRing, SincTable};
//!
//! // A stereo ramp interpolated at unity, well past the kernel's warm-up
//! // radius, is a faithful copy to within 1 LSB.
//! let table = SincTable::new();
//! let mut ring = AudioRing::new(4096, 2).unwrap();
//! let input: Vec<i32> = (0..2048).flat_map(|n| [n, -n]).collect();
//! ring.push_interleaved(&input);
//! let [left, right] = table.interpolate_frame(&ring, 100.0);
//! assert!((left - 100).abs() <= 1 && (right + 100).abs() <= 1);
//! ```

#![forbid(unsafe_code)]

mod dll;

use dll::{Dll, DllConfig};

/// Half-width of the interpolation kernel, in input frames. The kernel spans
/// `[-RADIUS_FRAMES, +RADIUS_FRAMES]` around the fractional read position.
pub const RADIUS_FRAMES: i64 = 16;
/// Number of FIR taps per row (`2 * RADIUS_FRAMES + 1`).
const TAPS: usize = (RADIUS_FRAMES as usize) * 2 + 1;
/// Steps the table divides one input frame into. The kernel between two steps is
/// a linear blend of their rows.
const PHASES: usize = 256;

/// Minimum buffered frames to safely render one period at the worst-case
/// (max-ppm) ratio with kernel headroom, given a lane's period size and
/// max-adjust authority. This is the physical lock floor: a locked lane whose
/// cursor-relative fill drops below this cannot interpolate one more period
/// without reading past the newest written frame, so it must unlock into
/// silence. Any held-target setpoint at or below this value is churn-by-
/// construction (it sits on the underfill-unlock threshold). Pure — the single
/// source of truth for the formula, shared by the resampler's own underfill
/// gate and by config-time floor validation.
pub fn minimum_safe_fill_frames(period_frames: u32, max_adjust_ppm: f64) -> usize {
    let max_ratio = 1.0 + max_adjust_ppm / 1_000_000.0;
    (period_frames as f64 * max_ratio).ceil() as usize + RADIUS_FRAMES as usize + 1
}
/// Sinc cutoff as a fraction of Nyquist — slightly below 1.0 to tame the
/// passband edge of the windowed kernel.
const CUTOFF: f64 = 0.97;

fn sinc(x: f64) -> f64 {
    if x.abs() < 1.0e-8 {
        1.0
    } else {
        let pix = std::f64::consts::PI * x;
        pix.sin() / pix
    }
}

fn blackman_harris(x: f64) -> f64 {
    const A0: f64 = 0.35875;
    const A1: f64 = 0.48829;
    const A2: f64 = 0.14128;
    const A3: f64 = 0.01168;
    let phase = 2.0 * std::f64::consts::PI * x;
    A0 - A1 * phase.cos() + A2 * (2.0 * phase).cos() - A3 * (3.0 * phase).cos()
}

/// `PHASES + 1` rows: the last is the whole-frame offset, so every position has a
/// row on each side of it. The window follows the tap's distance from the read
/// position, not the tap index, so it moves with the kernel it shapes.
fn build_sinc_table() -> Vec<[f64; TAPS]> {
    let mut table = Vec::with_capacity(PHASES + 1);
    for phase in 0..=PHASES {
        let frac = phase as f64 / PHASES as f64;
        let mut coeffs = [0.0f64; TAPS];
        let mut norm = 0.0f64;
        for (tap, coeff) in coeffs.iter_mut().enumerate() {
            let distance = frac - (tap as i64 - RADIUS_FRAMES) as f64;
            if distance <= RADIUS_FRAMES as f64 {
                let window = blackman_harris(0.5 + distance / (2 * RADIUS_FRAMES) as f64);
                *coeff = sinc(distance * CUTOFF) * CUTOFF * window;
            }
            norm += *coeff;
        }
        if norm.abs() > 1.0e-9 {
            for coeff in &mut coeffs {
                *coeff /= norm;
            }
        }
        table.push(coeffs);
    }
    table
}

/// Round-to-nearest, saturating to the `i16` range — the exact rounding the
/// daemon path uses.
pub fn clamp_i16(value: f64) -> i16 {
    value.round().clamp(i16::MIN as f64, i16::MAX as f64) as i16
}

/// Round-to-nearest, saturating to the `i32` range — the spine-scale sibling of
/// [`clamp_i16`], and the ONLY rounding applied on the wide interpolation path.
///
/// Same `f64::round` (half away from zero) as [`clamp_i16`], so the two differ
/// only in where they saturate. `i32::MAX as f64` is exactly `2147483647.0` and
/// `i32::MIN as f64` exactly `-2147483648.0`, so the clamp rails are exact and
/// the `as i32` cast never sees an out-of-range value.
pub fn clamp_i32(value: f64) -> i32 {
    value.round().clamp(i32::MIN as f64, i32::MAX as f64) as i32
}

/// The dBFS floor for empty or digitally silent samples.
pub const RMS_DBFS_FLOOR: f64 = -120.0;

/// Per-period RMS in dBFS of interleaved spine-scale i32 samples, normalized
/// by 2^31. RMS at or below 1e-9 reports [`RMS_DBFS_FLOOR`].
pub fn rms_dbfs_i32(samples: &[i32]) -> f64 {
    if samples.is_empty() {
        return RMS_DBFS_FLOOR;
    }
    let sum_sq: f64 = samples
        .iter()
        .map(|sample| {
            let normalized = (*sample as f64) / 2_147_483_648.0;
            normalized * normalized
        })
        .sum();
    let rms = (sum_sq / (samples.len() as f64)).sqrt();
    if rms <= 1.0e-9 {
        RMS_DBFS_FLOOR
    } else {
        (20.0 * rms.log10()).max(RMS_DBFS_FLOOR)
    }
}

/// A precomputed windowed-sinc interpolation table.
///
/// Built ONCE (66 KB) and held by `jasper-fanin`'s lane resampler. Never rebuild
/// it per block.
#[derive(Debug, Clone)]
pub struct SincTable {
    phases: Vec<[f64; TAPS]>,
}

impl SincTable {
    /// Build the table (the only allocating/CPU-heavy step in the crate).
    pub fn new() -> Self {
        Self {
            phases: build_sinc_table(),
        }
    }

    /// Interpolate one frame of `ring` at fractional frame position `pos`: one
    /// sample per channel, rounded with [`clamp_i32`]. `CHANNELS` must be the
    /// ring's channel count; it is a constant so that all channels share one pass
    /// over the taps.
    ///
    /// `pos` is an absolute frame index in the ring's monotonic frame space
    /// (the same space [`AudioRing::write_frame`] / [`AudioRing::read_frame`]
    /// report). Taps outside `[read_frame, write_frame)` read as zero, so the
    /// edges of a fresh stream ramp in.
    pub fn interpolate_frame<const CHANNELS: usize>(
        &self,
        ring: &AudioRing,
        pos: f64,
    ) -> [i32; CHANNELS] {
        // PANIC-AUDITED: the one caller refuses any other channel count at construction
        debug_assert_eq!(ring.channels, CHANNELS);
        let center = pos.floor();
        let row = (pos - center) * PHASES as f64;
        let near = (row as usize).min(PHASES - 1);
        let blend = row - near as f64;
        let (skipped, head, tail) = ring.span(center as i64 - RADIUS_FRAMES, TAPS);
        let mut taps = self.phases[near]
            .iter()
            .zip(&self.phases[near + 1])
            .skip(skipped);
        let mut acc = [0.0f64; CHANNELS];
        for samples in [head, tail] {
            for (frame, (near, far)) in samples.chunks_exact(CHANNELS).zip(&mut taps) {
                let coeff = near + blend * (far - near);
                for (acc, sample) in acc.iter_mut().zip(frame) {
                    *acc += f64::from(*sample) * coeff;
                }
            }
        }
        acc.map(clamp_i32)
    }
}

impl Default for SincTable {
    fn default() -> Self {
        Self::new()
    }
}

/// A fixed-capacity interleaved **i32 spine-scale** ring addressed by a
/// monotonic frame counter.
///
/// Writes advance `write_frame`, drop oldest-first on overflow (advancing
/// `read_frame`); the frames in `[read_frame, write_frame)` are live. The
/// monotonic counters let a fractional read cursor live in the *same* coordinate
/// space as the writes, which is what makes the streaming resampler
/// phase-continuous across blocks.
#[derive(Debug, Clone)]
pub struct AudioRing {
    data: Vec<i32>,
    channels: usize,
    capacity_frames: usize,
    read_frame: u64,
    write_frame: u64,
}

impl AudioRing {
    /// Allocate a ring holding `capacity_frames` interleaved frames of
    /// `channels`. Errors on a zero capacity, zero channels, or a
    /// sample-count overflow.
    pub fn new(capacity_frames: usize, channels: usize) -> Result<Self, RingError> {
        if capacity_frames == 0 {
            return Err(RingError::ZeroCapacity);
        }
        if channels == 0 {
            return Err(RingError::ZeroChannels);
        }
        let samples = capacity_frames
            .checked_mul(channels)
            .ok_or(RingError::CapacityOverflow)?;
        Ok(Self {
            data: vec![0; samples],
            channels,
            capacity_frames,
            read_frame: 0,
            write_frame: 0,
        })
    }

    /// Frames currently buffered (`write_frame - read_frame`).
    pub fn fill_frames(&self) -> usize {
        (self.write_frame - self.read_frame) as usize
    }

    /// The oldest frame index still readable.
    pub fn read_frame(&self) -> u64 {
        self.read_frame
    }

    /// One past the newest written frame index.
    pub fn write_frame(&self) -> u64 {
        self.write_frame
    }

    /// Push interleaved **spine-scale i32** frames, dropping oldest-first on
    /// overflow. Returns the number of frames dropped (overrun).
    pub fn push_interleaved(&mut self, samples: &[i32]) -> u64 {
        let frames = samples.len() / self.channels;
        let mut dropped = 0u64;
        for frame in 0..frames {
            if self.fill_frames() == self.capacity_frames {
                self.read_frame += 1;
                dropped += 1;
            }
            let dst = (self.write_frame as usize % self.capacity_frames) * self.channels;
            let src = frame * self.channels;
            self.data[dst..dst + self.channels].copy_from_slice(&samples[src..src + self.channels]);
            self.write_frame += 1;
        }
        dropped
    }

    /// Discard everything buffered (read catches up to write).
    pub fn clear(&mut self) {
        self.read_frame = self.write_frame;
    }

    /// Advance `read_frame` up to (but not past) `frame`, freeing history the
    /// cursor no longer needs. A non-positive or already-consumed `frame` is a
    /// no-op; it never advances past `write_frame`.
    pub fn drop_before(&mut self, frame: i64) {
        if frame <= 0 {
            return;
        }
        let frame = frame as u64;
        if frame > self.read_frame {
            self.read_frame = frame.min(self.write_frame);
        }
    }

    /// The live part of the `frames` frames from `first` on: the number of frames
    /// before it that are outside the live window `[read_frame, write_frame)`, then
    /// its interleaved samples as one slice, or two when it crosses the end of the
    /// buffer.
    fn span(&self, first: i64, frames: usize) -> (usize, &[i32], &[i32]) {
        let end = first.saturating_add(frames as i64).max(0) as u64;
        let end = end.clamp(self.read_frame, self.write_frame);
        let start = (first.max(0) as u64).clamp(self.read_frame, end);
        let skipped = (start as i64).saturating_sub(first).max(0) as usize;
        let at = start as usize % self.capacity_frames;
        let live = (end - start) as usize;
        let head = live.min(self.capacity_frames - at);
        (
            skipped,
            &self.data[at * self.channels..(at + head) * self.channels],
            &self.data[..(live - head) * self.channels],
        )
    }
}

/// Construction error for [`AudioRing`].
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum RingError {
    /// `capacity_frames == 0`.
    ZeroCapacity,
    /// `channels == 0`.
    ZeroChannels,
    /// `capacity_frames * channels` overflowed `usize`.
    CapacityOverflow,
}

impl std::fmt::Display for RingError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::ZeroCapacity => write!(f, "audio ring capacity must be > 0"),
            Self::ZeroChannels => write!(f, "audio ring channel count must be > 0"),
            Self::CapacityOverflow => write!(f, "audio ring sample capacity overflow"),
        }
    }
}

impl std::error::Error for RingError {}

/// Drives a resampler ratio that holds a buffer at its target fill.
///
/// The loop math is `dll::Dll` (the spa_dll second-order DLL). Its third
/// integrator gives zero steady-state fill error, and its `max_error` slew clamp
/// brings a large but valid buffer-fill excursion back without a restart.
///
/// Site-specific I/O stays at the call site: the *source* of `error_frames`
/// (a queue depth, a ring fill delta) and what the ratio *drives* are the
/// caller's concern. The caller's `max_adjust_ppm` safety bound on how far the
/// resampler may ever warp pitch is preserved as an OUTPUT clamp around the DLL
/// ratio, independent of loop state.
#[derive(Debug, Clone)]
pub struct RateController {
    dll: Dll,
    max_adjust_ppm: f64,
    anti_windup_threshold_frames: f64,
    ratio_ppm: f64,
    clamp_count: u64,
    anti_windup_count: u64,
}

impl RateController {
    /// Construct a controller whose loop timescale is `period_frames` at `rate`
    /// Hz and whose output ratio is clamped to `±max_adjust_ppm`.
    ///
    /// `rate` is explicit (not hardcoded) so each consumer passes its own
    /// nominal rate rather than inheriting a 48 kHz assumption.
    pub fn new(max_adjust_ppm: f64, period_frames: u32, rate: u32) -> Self {
        Self {
            dll: Dll::new(DllConfig::for_rate(period_frames, rate)),
            max_adjust_ppm,
            anti_windup_threshold_frames: (period_frames.max(1) as f64 / 2.0).max(1.0),
            ratio_ppm: 0.0,
            clamp_count: 0,
            anti_windup_count: 0,
        }
    }

    /// Re-initialise the loop (discard integrators, return to acquire
    /// bandwidth) while keeping the lifetime counters. Call on a hard
    /// discontinuity.
    pub fn reset(&mut self) {
        self.dll.reset();
        self.ratio_ppm = 0.0;
    }

    /// Feed one fill error and return the bounded resampler ratio.
    ///
    /// `error_frames = fill - target`. Negative feedback: a ring that is too
    /// full (`error_frames > 0`) must be drained by reading FASTER (ratio > 1).
    /// The DLL's `corr = 1 - (z2 + z3)` produces ratio > 1 for a NEGATIVE input
    /// error, so feed `-error_frames`. The result is then clamped to
    /// `±max_adjust_ppm` (counting when the clamp engages) so the resampler can
    /// never warp pitch past the safety bound regardless of loop state.
    pub fn next_ratio(&mut self, error_frames: f64) -> f64 {
        let mut raw_ppm = (self.dll.update(-error_frames) - 1.0) * 1_000_000.0;
        if self.is_wound_against_error(raw_ppm, error_frames) {
            // The output clamp is a safety bound, not an integrator bound. A
            // long excursion can leave the DLL hidden behind the clamp still
            // demanding drain after the buffer has crossed below target (or
            // the inverse). Reset to acquire bandwidth and re-apply the current
            // error so the first bounded output points back toward the target.
            self.dll.reset();
            self.anti_windup_count += 1;
            raw_ppm = (self.dll.update(-error_frames) - 1.0) * 1_000_000.0;
        }
        let clamped_ppm = raw_ppm.clamp(-self.max_adjust_ppm, self.max_adjust_ppm);
        if (raw_ppm - clamped_ppm).abs() > f64::EPSILON {
            self.clamp_count += 1;
        }
        self.ratio_ppm = clamped_ppm;
        1.0 + clamped_ppm / 1_000_000.0
    }

    fn is_wound_against_error(&self, raw_ppm: f64, error_frames: f64) -> bool {
        raw_ppm.is_finite()
            && error_frames.is_finite()
            && self.max_adjust_ppm.is_finite()
            && self.max_adjust_ppm > 0.0
            && raw_ppm.abs() > self.max_adjust_ppm
            && error_frames.abs() >= self.anti_windup_threshold_frames
            && raw_ppm.signum() != 0.0
            && error_frames.signum() != 0.0
            && raw_ppm.signum() != error_frames.signum()
    }

    /// The last bounded ratio in ppm (`(ratio - 1) * 1e6`).
    pub fn ratio_ppm(&self) -> f64 {
        self.ratio_ppm
    }

    /// Times the output ppm clamp engaged (the loop wanted to warp past the
    /// safety bound).
    pub fn clamp_count(&self) -> u64 {
        self.clamp_count
    }

    /// Times the controller reset a clamped DLL whose raw output was pushing
    /// away from the current fill error. Non-zero means the caller hit the
    /// safety clamp hard enough to require anti-windup.
    pub fn anti_windup_count(&self) -> u64 {
        self.anti_windup_count
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use jasper_pcm::{s32_high_word_to_s16, widen_i16_to_i32};

    const RATE: u32 = 48_000;
    const PERIOD: u32 = 480; // 10 ms at 48 kHz streaming-block example.

    #[test]
    fn sinc_table_has_expected_shape() {
        let table = SincTable::new();
        assert_eq!(RADIUS_FRAMES, 16, "the lane's latency floor counts on it");
        // Phase 0 (zero fractional offset) is a unit impulse at the center tap
        // after normalization: the center coefficient dominates and the row
        // sums to ~1.
        let row0 = &table.phases[0];
        let sum: f64 = row0.iter().sum();
        assert!(
            (sum - 1.0).abs() < 1e-9,
            "phase 0 must be normalized: {sum}"
        );
        // The center tap dominates phase 0 (a near-impulse). It sits at ~CUTOFF
        // (0.97) before normalization brings the row to sum 1; after
        // normalization it stays the dominant tap by a wide margin over its
        // neighbours.
        let center = row0[RADIUS_FRAMES as usize];
        let neighbour = row0[RADIUS_FRAMES as usize - 1].abs();
        assert!(
            center > 0.9,
            "phase 0 center tap should dominate, got {center}"
        );
        assert!(
            center > neighbour * 10.0,
            "phase 0 center tap must dwarf its neighbour: {center} vs {neighbour}"
        );
    }

    /// One channel of one frame, 0 outside the live window.
    fn sample(ring: &AudioRing, frame: i64, channel: usize) -> i32 {
        let (_, live, _) = ring.span(frame, 1);
        live.get(channel).copied().unwrap_or(0)
    }

    fn tone(frequency: f64, frames: usize) -> Vec<i32> {
        (0..frames)
            .flat_map(|n| {
                let phase = 2.0 * std::f64::consts::PI * frequency * n as f64 / f64::from(RATE);
                let sample = clamp_i32(0.5 * i32::MAX as f64 * phase.sin());
                [sample, -sample]
            })
            .collect()
    }

    /// The error of `signal` against its best-fit sine at `omega` rad/sample, in
    /// dB relative to that sine.
    fn thd_n_db(signal: &[f64], omega: f64) -> f64 {
        let basis = |n: usize| (omega * n as f64).sin_cos();
        let (mut ss, mut sc, mut cc, mut ys, mut yc) = (0.0, 0.0, 0.0, 0.0, 0.0);
        for (n, y) in signal.iter().enumerate() {
            let (s, c) = basis(n);
            ss += s * s;
            sc += s * c;
            cc += c * c;
            ys += y * s;
            yc += y * c;
        }
        let det = ss * cc - sc * sc;
        let (a, b) = ((ys * cc - yc * sc) / det, (yc * ss - ys * sc) / det);
        let error: f64 = signal
            .iter()
            .enumerate()
            .map(|(n, y)| {
                let (s, c) = basis(n);
                (y - a * s - b * c).powi(2)
            })
            .sum();
        let mean_square = error / signal.len() as f64;
        10.0 * (mean_square / ((a * a + b * b) / 2.0)).log10()
    }

    #[test]
    fn a_resampled_10_khz_tone_keeps_its_error_below_minus_110_db() {
        const FRAMES: usize = 48_000;
        let table = SincTable::new();
        let mut ring = AudioRing::new(FRAMES + 200, 2).unwrap();
        ring.push_interleaved(&tone(10_000.0, FRAMES + 200));
        let ratio = 1.0 + 37.0e-6;
        let left: Vec<f64> = (0..FRAMES)
            .map(|n| {
                let [left, _] = table.interpolate_frame(&ring, 100.0 + n as f64 * ratio);
                f64::from(left)
            })
            .collect();
        let omega = 2.0 * std::f64::consts::PI * 10_000.0 * ratio / f64::from(RATE);
        let error = thd_n_db(&left, omega);
        assert!(error < -110.0, "THD+N {error:.1} dB");
    }

    /// At unity and whole-frame positions both channels come through in place.
    #[test]
    fn a_unity_ratio_hands_the_frames_through() {
        let table = SincTable::new();
        let mut ring = AudioRing::new(256, 2).unwrap();
        let ramp: Vec<i32> = (0..256).flat_map(|n| [n * 70_001, 9 - n]).collect();
        ring.push_interleaved(&ramp);
        for n in RADIUS_FRAMES as i32..256 - RADIUS_FRAMES as i32 {
            assert_eq!(
                table.interpolate_frame(&ring, f64::from(n)),
                [n * 70_001, 9 - n]
            );
        }
    }

    /// A ring that has wrapped, and whose live window is shorter than the kernel
    /// at both ends, reads as the same signal with zeros around it.
    #[test]
    fn the_ring_seam_and_the_window_edges_read_as_the_padded_signal() {
        const CAPACITY: usize = 50;
        let input = tone(997.0, 3 * CAPACITY + 7);
        let mut ring = AudioRing::new(CAPACITY, 2).unwrap();
        ring.push_interleaved(&input);
        let (read, write) = (ring.read_frame() as usize, ring.write_frame() as usize);

        let mut padded = vec![0; input.len() + 200];
        padded[2 * read..2 * write].copy_from_slice(&input[2 * read..2 * write]);
        let mut flat = AudioRing::new(padded.len() / 2, 2).unwrap();
        flat.push_interleaved(&padded);

        let table = SincTable::new();
        for step in 0..=(4 * (CAPACITY + 60)) {
            let pos = read as f64 - 30.0 + step as f64 / 4.0;
            assert_eq!(
                table.interpolate_frame::<2>(&ring, pos),
                table.interpolate_frame(&flat, pos),
                "at {pos}"
            );
        }
        assert_eq!(table.interpolate_frame(&ring, -100.0), [0, 0]);
    }

    /// `RateController` sign + convergence, exercised in the SAME closed-loop
    /// model the `dll` module's `tracks_a_constant_offset_without_standing_error`
    /// uses: a producer fills a ring at +ppm, the controller drives the
    /// consumer. At lock the ratio matches the producer's ppm (SAME sign) and
    /// the fill holds at target — the capture-follower sign gate.
    fn run_rate_loop(ctl: &mut RateController, ppm: f64, cycles: usize) -> (f64, f64) {
        const TARGET: f64 = 1920.0; // 40 ms at 48 kHz, the usbsink target.
        let period = PERIOD as f64;
        let producer_per_cycle = period * (1.0 + ppm / 1.0e6);
        let mut fill = TARGET;
        let mut ratio = 1.0_f64;
        for _ in 0..cycles {
            fill += producer_per_cycle - ratio * period;
            // error_frames = fill - target (the controller negates internally).
            ratio = ctl.next_ratio(fill - TARGET);
        }
        (ratio, fill - TARGET)
    }

    #[test]
    fn rate_controller_tracks_offset_with_capture_follower_sign() {
        for ppm in [-120.0, -50.0, 50.0, 120.0] {
            let mut ctl = RateController::new(500.0, PERIOD, RATE);
            let (_ratio, residual) = run_rate_loop(&mut ctl, ppm, 80_000);
            // Standing fill error is driven out (the z3 property).
            assert!(
                residual.abs() < 1.0,
                "standing fill error should vanish at {ppm} ppm, got {residual}"
            );
            // Output ratio runs the SAME direction as the producer offset: a
            // faster-filling ring needs a faster consumer to hold fill steady.
            assert!(
                (ctl.ratio_ppm() - ppm).abs() < 3.0,
                "ratio should track ~{ppm} ppm, got {} ppm",
                ctl.ratio_ppm()
            );
        }
    }

    /// A too-full ring (positive fill error) drives ratio > 1 (drain faster);
    /// a too-empty ring drives ratio < 1. The single-step sign, made explicit.
    #[test]
    fn rate_controller_single_step_sign_is_drain_on_overfill() {
        let mut ctl = RateController::new(500.0, PERIOD, RATE);
        // Warm a few cycles at zero error so the loop is past warmup.
        for _ in 0..200 {
            ctl.next_ratio(0.0);
        }
        let before = ctl.ratio_ppm();
        ctl.next_ratio(64.0);
        assert!(
            ctl.ratio_ppm() >= before,
            "overfill must not lower the consume rate: {} -> {}",
            before,
            ctl.ratio_ppm()
        );
    }

    /// The output ppm clamp engages and counts when the loop wants to warp
    /// past `max_adjust_ppm`. Drive a large sustained offset against a tight
    /// clamp; the reported ratio saturates at the bound and clamp_count climbs.
    #[test]
    fn rate_controller_output_clamp_bounds_ratio() {
        let mut ctl = RateController::new(10.0, PERIOD, RATE);
        let _ = run_rate_loop(&mut ctl, 400.0, 5_000);
        assert!(
            ctl.ratio_ppm().abs() <= 10.0 + 1e-9,
            "ratio must respect the ±10 ppm clamp, got {}",
            ctl.ratio_ppm()
        );
        assert!(
            ctl.clamp_count() > 0,
            "the clamp should have engaged under a 400 ppm forcing"
        );
    }

    #[test]
    fn rate_controller_anti_windup_reverses_after_crossing_target() {
        // Hardware failure mode: a long overfill pins the bounded output at the
        // positive clamp. Without anti-windup the hidden DLL integrators can
        // keep demanding "drain faster" after the buffer has crossed below
        // target, walking the lane into underfill.
        let mut ctl = RateController::new(10.0, PERIOD, RATE);
        for _ in 0..5_000 {
            ctl.next_ratio(PERIOD as f64 * 4.0);
        }
        assert_eq!(ctl.ratio_ppm(), 10.0, "precondition: pinned high");
        let anti_windups = ctl.anti_windup_count();

        ctl.next_ratio(-(PERIOD as f64));

        assert!(
            ctl.ratio_ppm() < 0.0,
            "after crossing below target the bounded output must reverse, got {} ppm",
            ctl.ratio_ppm()
        );
        assert_eq!(
            ctl.anti_windup_count(),
            anti_windups + 1,
            "wrong-way saturated output must trigger anti-windup"
        );
    }

    #[test]
    fn rate_controller_slews_a_large_fill_error() {
        let mut ctl = RateController::new(10.0, PERIOD, RATE);
        let ratio = ctl.next_ratio(PERIOD as f64 * 4.0);
        assert!(
            ratio > 1.0,
            "positive fill error must consume input faster even past one period"
        );
        assert_eq!(ctl.ratio_ppm(), 10.0, "safety clamp still applies");
    }

    #[test]
    fn rate_controller_reset_returns_to_unity() {
        let mut ctl = RateController::new(500.0, PERIOD, RATE);
        run_rate_loop(&mut ctl, 80.0, 40_000);
        assert!(ctl.ratio_ppm().abs() > 1.0, "precondition: nonzero ratio");
        ctl.reset();
        assert_eq!(ctl.ratio_ppm(), 0.0, "reset zeroes the reported ppm");
    }

    #[test]
    fn audio_ring_rejects_zero_capacity_and_channels() {
        assert_eq!(AudioRing::new(0, 2).unwrap_err(), RingError::ZeroCapacity);
        assert_eq!(AudioRing::new(16, 0).unwrap_err(), RingError::ZeroChannels);
        assert!(AudioRing::new(16, 2).is_ok());
    }

    #[test]
    fn minimum_safe_fill_is_period_scaled_ratio_plus_kernel_headroom() {
        // = ceil(period × (1 + max_ppm/1e6)) + RADIUS_FRAMES + 1. This is the
        // physical underfill-unlock floor shared by the fan-in lane's render gate
        // and the cushion-decay floor validation, so pin the exact arithmetic.
        // period 256 / +500 ppm: ceil(256 * 1.0005) = ceil(256.128) = 257; + 16
        // radius + 1 = 274.
        assert_eq!(minimum_safe_fill_frames(256, 500.0), 274);
        // period 480 / +500 ppm: ceil(480 * 1.0005) = ceil(480.24) = 481; + 17 =
        // 498.
        assert_eq!(minimum_safe_fill_frames(480, 500.0), 498);
        // Zero max-ppm: unity ratio, so exactly period + radius + 1.
        assert_eq!(
            minimum_safe_fill_frames(256, 0.0),
            256 + RADIUS_FRAMES as usize + 1
        );
        // Monotone in both arguments.
        assert!(minimum_safe_fill_frames(256, 1000.0) >= minimum_safe_fill_frames(256, 500.0));
        assert!(minimum_safe_fill_frames(512, 500.0) > minimum_safe_fill_frames(256, 500.0));
    }

    #[test]
    fn clamp_i16_rounds_nearest_and_saturates_at_sample_bounds() {
        assert_eq!(clamp_i16(1.49), 1);
        assert_eq!(clamp_i16(1.5), 2);
        assert_eq!(clamp_i16(-1.5), -2);
        assert_eq!(clamp_i16(-0.5), -1);
        assert_eq!(clamp_i16(i16::MAX as f64), i16::MAX);
        assert_eq!(clamp_i16(i16::MAX as f64 + 0.5), i16::MAX);
        assert_eq!(clamp_i16(1.0e12), i16::MAX);
        assert_eq!(clamp_i16(i16::MIN as f64), i16::MIN);
        assert_eq!(clamp_i16(i16::MIN as f64 - 0.5), i16::MIN);
        assert_eq!(clamp_i16(-1.0e12), i16::MIN);
    }

    // ---- The widened DIRECT-lane path (#2223) -----------------------------
    // jasper-pcm's sign-boundary vectors pin what the NARROW capture route does to
    // a gadget sample. These pin what the WIDE route does with the same values:
    // it carries them, unchanged, all the way into the interpolation ring.

    /// The sign-boundary vectors, on the widened side. Every value the narrow
    /// route truncates through `s32_high_word_to_s16` reaches the ring
    /// BIT-EXACT on the wide route — including the S24-in-S32 placements and
    /// both 24-bit sign rails.
    #[test]
    fn the_wide_capture_route_carries_every_sign_boundary_sample_unchanged() {
        // (raw gadget sample, what the NARROW route would keep)
        let vectors: [(i32, i16); 8] = [
            (0, 0),
            (0x7fff_ffff, 0x7fff),
            (i32::MIN, i16::MIN),
            (-1, -1),
            (-65_536, -1),
            (-65_537, -2),
            // 0x123456 in S24-in-S32 placement (24-bit value left-justified
            // into 32 bits): the low byte is exactly what the narrow route
            // discards.
            (0x1234_5600, 0x1234),
            // The positive 24-bit rail 0x7FFFFF, same placement.
            (0x7fff_ff00, 0x7fff),
        ];
        let mut ring = AudioRing::new(64, 1).unwrap();
        for (raw, narrow_keeps) in vectors {
            assert_eq!(
                s32_high_word_to_s16(raw),
                narrow_keeps,
                "narrow route vector drifted for {raw:#x}"
            );
            let before = ring.write_frame() as i64;
            ring.push_interleaved(&[raw]);
            assert_eq!(
                sample(&ring, before, 0),
                raw,
                "wide route must carry {raw:#x} into the ring bit-exact"
            );
        }
    }

    /// `clamp_i32` is `clamp_i16`'s rounding at the i32 rails: same
    /// half-away-from-zero `f64::round`, different saturation.
    #[test]
    fn clamp_i32_rounds_half_away_from_zero_and_saturates_at_the_i32_rails() {
        assert_eq!(clamp_i32(0.0), 0);
        assert_eq!(clamp_i32(0.5), 1);
        assert_eq!(clamp_i32(-0.5), -1);
        assert_eq!(clamp_i32(1.4), 1);
        assert_eq!(clamp_i32(-1.4), -1);
        assert_eq!(clamp_i32(i32::MAX as f64), i32::MAX);
        assert_eq!(clamp_i32(i32::MIN as f64), i32::MIN);
        assert_eq!(clamp_i32(1.0e12), i32::MAX);
        assert_eq!(clamp_i32(-1.0e12), i32::MIN);
    }

    #[test]
    fn rms_dbfs_i32_silence_is_the_floor() {
        for samples in [&[][..], &[0; 64], &[0; 512]] {
            assert_eq!(rms_dbfs_i32(samples), RMS_DBFS_FLOOR);
        }
    }

    #[test]
    fn rms_dbfs_i32_full_scale_is_zero_dbfs() {
        for full in [vec![i32::MIN; 64], vec![i32::MIN; 256]] {
            assert!(
                (rms_dbfs_i32(&full) - 0.0).abs() < 1e-9,
                "full-scale ⇒ 0 dBFS"
            );
        }
    }

    #[test]
    fn rms_dbfs_i32_known_sine_matches_expected_dbfs() {
        let n = 480usize;
        let sine: Vec<i32> = (0..n)
            .map(|i| {
                let phase = 2.0 * std::f64::consts::PI * (i as f64) / (n as f64);
                widen_i16_to_i32((32767.0 * phase.sin()).round() as i16)
            })
            .collect();
        let dbfs = rms_dbfs_i32(&sine);
        assert!(
            (dbfs - (-3.01)).abs() < 0.1,
            "full-scale sine ⇒ ~-3.01 dBFS, got {dbfs}"
        );
    }

    #[test]
    fn rms_dbfs_i32_low_level_is_below_the_combo_gate() {
        let quiet: Vec<i32> = (0..512)
            .map(|i| widen_i16_to_i32(if i % 2 == 0 { 1 } else { -1 }))
            .collect();
        assert!(
            rms_dbfs_i32(&quiet) < -60.0,
            "a ±1-LSB lane must sit under the -60 dBFS combo gate"
        );
    }

    /// Overflow drops the oldest complete frames, reports the exact overrun,
    /// and leaves the newest stereo window readable in channel order.
    #[test]
    fn audio_ring_overflow_drops_oldest_and_keeps_newest_frames() {
        let mut ring = AudioRing::new(3, 2).unwrap();
        let samples = [10, -10, 20, -20, 30, -30, 40, -40, 50, -50];

        let dropped = ring.push_interleaved(&samples);

        assert_eq!(dropped, 2);
        assert_eq!(ring.fill_frames(), 3);
        assert_eq!(ring.read_frame(), 2);
        assert_eq!(ring.write_frame(), 5);
        assert_eq!(sample(&ring, 1, 0), 0, "dropped history is unreadable");
        assert_eq!(sample(&ring, 2, 0), 30);
        assert_eq!(sample(&ring, 2, 1), -30);
        assert_eq!(sample(&ring, 3, 0), 40);
        assert_eq!(sample(&ring, 3, 1), -40);
        assert_eq!(sample(&ring, 4, 0), 50);
        assert_eq!(sample(&ring, 4, 1), -50);
    }
}
