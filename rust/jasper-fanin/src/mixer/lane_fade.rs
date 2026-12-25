// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

//! Per-lane fades around the mixer's sum (#3443): two raised-cosine windows on the
//! lane's own period, before it is summed.
//!
//! ## Wake fade-in
//!
//! A sender that resumes content mid-waveform hands the lane a hard step, captured on
//! jts3 as `[0, 0, 0, 0, -605, +1625, -1846, +1878]` at an AirPlay session start.
//! Nothing else in the chain fades in, so the step reaches the crossover, which rings
//! on it: an audible pop on the tweeter.
//!
//! Silence is a property of what a lane CAPTURES; the pop is a property of what reaches
//! the SUM. mux switches on an alert or on its 1 Hz patrol (`jasper/mux.py`
//! `POLL_INTERVAL_SEC`), so a lane can wake and play for up to a second before its
//! `SELECT` lands. So [`LaneFade::observe`] runs BEFORE the selection gate and only ARMS
//! the window (read-only: the RMS meter must keep reporting a de-selected lane's TRUE
//! level), and [`LaneFade::shape_period`] runs AFTER the gate and shapes the first
//! periods that actually enter the sum.
//!
//! ## Selection fade
//!
//! A lane that is already playing when mux switches would leave or enter the sum at
//! full amplitude between one sample and the next: the same step. So a lane keeps being
//! summed while its window walks down to zero, and rises from zero when it comes back.
//! Steady state (fully in, fully out) is bit-exact.
//!
//! Both lanes of a switch step on the same period boundary, so the two gains sum to AT
//! MOST 1.0 and the switch cannot clip. At most, not exactly: an incoming lane that is
//! also owed a wake window takes the PRODUCT of the two, so the pair dips to 0.75 (−2.5
//! dB) mid-switch, and a lane delivering a short or empty period holds its rise.
//!
//! The TTS/cue path enters post-sum via `TtsMixer` and never passes here.

use std::f64::consts::PI;

use crate::config::MEASUREMENT_LANE;
use jasper_pcm::CHANNELS;

/// Contiguous digital-zero input that must precede an onset before it is treated as a
/// session start rather than as music.
///
/// Legitimate content must NEVER be softened: quiet passages, track gaps, and the 0.5 s
/// toggle bursts of probe/test stimuli. Accepted edge: a rest of TRUE digital zero
/// longer than this inside lossless content gets its re-entry shaped by 10 ms.
const ARM_SILENCE_MS: u64 = 1_500;

/// Length of both windows. Long enough to keep a step's energy out of the crossover's
/// ringing band, short enough that a source switch still reads as instant.
const RAMP_MS: u64 = 10;

/// `gain` is in `0.0..=1.0`, so this cannot clip.
fn scaled(sample: i32, gain: f64) -> i32 {
    (f64::from(sample) * gain).round() as i32
}

/// The raised-cosine window at `pos` of `n`: 0 at `pos == 0`, 1 at `pos == n`.
fn window_gain(pos: u32, n: u32) -> f64 {
    0.5 * (1.0 - (PI * f64::from(pos) / f64::from(n)).cos())
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum RampState {
    /// No window owed; silence is being counted toward the arm threshold.
    Idle,
    /// An onset was seen at `onset_frame` of the captured period, but no period
    /// carrying it has reached the sum yet. Waits as long as mux takes.
    Pending { onset_frame: u32 },
    /// In flight, `done` frames of the window applied so far.
    Running { done: u32 },
}

/// One lane's fade state. Each render period calls [`Self::observe`] once, then
/// [`Self::shape_period`] once.
pub(super) struct LaneFade {
    /// [`ARM_SILENCE_MS`] at the live sample rate.
    arm_frames: u64,
    /// [`RAMP_MS`] at the live sample rate; at least 1 so a window is total.
    ramp_frames: u32,
    /// Contiguous frames of digital zero, in WALL-CLOCK periods: a lane that reads
    /// nothing still renders a silent period.
    zero_frames: u64,
    state: RampState,
    /// Whether the period `observe` last saw held any content: a silent period must not
    /// consume the wake window.
    period_had_content: bool,
    /// Whether `observe` armed the wake window on THIS period. The onset offset
    /// describes only this period's leading silence; on a later one it would skip real
    /// content.
    armed_this_period: bool,
    /// Selection window position: 0 = fully out of the sum, `ramp_frames` =
    /// fully in. Starts out, because mux holds every lane out at startup.
    select_pos: u32,
    /// False on [`MEASUREMENT_LANE`], where every call is a no-op.
    enabled: bool,
}

impl LaneFade {
    pub(super) fn for_lane(label: &str, sample_rate: u32) -> Self {
        let rate = sample_rate.max(1) as u64;
        let arm_frames = rate * ARM_SILENCE_MS / 1000;
        Self {
            arm_frames,
            ramp_frames: (rate * RAMP_MS / 1000).max(1) as u32,
            // ARMED AT BOOT: a restart can re-enter a stream mid-waveform at full
            // amplitude, the same step as a session start.
            zero_frames: arm_frames,
            state: RampState::Idle,
            period_had_content: false,
            armed_this_period: false,
            select_pos: 0,
            enabled: label != MEASUREMENT_LANE,
        }
    }

    /// TRACK one render period, BEFORE the selection gate. Read-only.
    ///
    /// `period_frames` is what a silent period is worth in wall clock even when the
    /// lane captured nothing (`period` is then empty). Returns `true` on the period the
    /// wake window is ARMED.
    pub(super) fn observe(&mut self, period: &[i32], period_frames: u32) -> bool {
        if !self.enabled {
            return false;
        }
        self.armed_this_period = false;
        let first_sample = period.iter().position(|s| *s != 0);
        self.period_had_content = first_sample.is_some();
        let Some(first_sample) = first_sample else {
            self.zero_frames = self.zero_frames.saturating_add(period_frames as u64);
            // What resumes after this is a NEW session start and is owed the whole
            // ramp.
            if self.zero_frames >= self.arm_frames {
                self.state = RampState::Idle;
            }
            return false;
        };
        let armed = self.zero_frames >= self.arm_frames;
        self.zero_frames = 0;
        if !armed || self.state != RampState::Idle {
            return false;
        }
        // Both channels of the onset frame take the same gain, so the ramp cannot shift
        // the stereo image.
        self.state = RampState::Pending {
            onset_frame: (first_sample / (CHANNELS as usize)) as u32,
        };
        self.armed_this_period = true;
        true
    }

    /// Shape one period AFTER the selection gate and report whether the lane still
    /// reaches the sum. `contributes` is the gate's verdict; a lane that has just lost
    /// it keeps being summed until its selection window closes.
    pub(super) fn shape_period(
        &mut self,
        period: &mut [i32],
        period_frames: u32,
        contributes: bool,
    ) -> bool {
        if !self.enabled {
            return contributes;
        }
        // Every unselected lane, every period.
        if !contributes && self.select_pos == 0 {
            return false;
        }
        // Deliberately NOT gated on `contributes`: stripping a wake window in flight on
        // the period mux drops the lane would jump the sum straight back to unity.
        self.apply_wake(period);
        self.apply_select(period, period_frames, contributes);
        true
    }

    /// A silent period holds the wake window, so a renderer that stalls mid-ramp
    /// resumes softly.
    fn apply_wake(&mut self, period: &mut [i32]) {
        if !self.period_had_content {
            return;
        }
        self.state = match self.state {
            RampState::Idle => RampState::Idle,
            // On the onset's own period the window opens on the first real sample. On
            // any LATER one the sum never saw the onset, and its step is at this
            // period's own boundary.
            RampState::Pending { onset_frame } => {
                let start = if self.armed_this_period {
                    onset_frame
                } else {
                    0
                };
                self.shape(period, start, 0)
            }
            // Advances by the frames this period actually carries, so a short period
            // stretches the ramp slightly in time.
            RampState::Running { done } => self.shape(period, 0, done),
        };
    }

    /// The selection window. Bit-exact in the steady state.
    ///
    /// The two directions do NOT advance the same way:
    ///
    /// * Fading IN advances only on periods that carry content. A renderer whose ring
    ///   is still empty when `SELECT` lands (a fresh AirPlay session) would otherwise
    ///   spend the window before its first real samples, which would then enter at
    ///   unity.
    /// * Fading OUT advances on every period, or a lane that delivers empty periods
    ///   would linger in the sum.
    fn apply_select(&mut self, period: &mut [i32], period_frames: u32, contributes: bool) {
        let n = self.ramp_frames;
        if contributes && (self.select_pos == n || !self.period_had_content) {
            return;
        }
        let start = self.select_pos;
        let mut pos = start;
        for frame in period.chunks_exact_mut(CHANNELS as usize) {
            if contributes && pos == n {
                // The rest of the period passes at unity, untouched.
                break;
            }
            // Exact at zero, and the closing period of every fade-out sits there.
            let gain = if pos == 0 { 0.0 } else { window_gain(pos, n) };
            for sample in frame.iter_mut() {
                *sample = scaled(*sample, gain);
            }
            pos = self.advanced(pos, 1, contributes);
        }
        // The gain is indexed per SAMPLE, but the window ADVANCES IN WALL CLOCK, so
        // both lanes of a switch step by the same amount. On delivered frames, an
        // outgoing lane that short-reads would fall slower than the incoming lane
        // rises: the gains would sum ABOVE 1.0 and the sum would clip.
        self.select_pos = self.advanced(start, period_frames, contributes);
    }

    /// `pos` moved `frames` toward fully-in or fully-out, clamped to the window.
    fn advanced(&self, pos: u32, frames: u32, contributes: bool) -> u32 {
        if contributes {
            pos.saturating_add(frames).min(self.ramp_frames)
        } else {
            pos.saturating_sub(frames)
        }
    }

    /// Returns where the window now stands.
    fn shape(&self, period: &mut [i32], start_frame: u32, done: u32) -> RampState {
        let n = self.ramp_frames;
        let mut pos = done;
        for frame in period
            .chunks_exact_mut(CHANNELS as usize)
            .skip(start_frame as usize)
        {
            if pos >= n {
                return RampState::Idle;
            }
            let gain = window_gain(pos, n);
            for sample in frame.iter_mut() {
                *sample = scaled(*sample, gain);
            }
            pos += 1;
        }
        if pos < n {
            RampState::Running { done: pos }
        } else {
            RampState::Idle
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const RATE: u32 = 48_000;
    /// SHORTER than the window, so every case here also exercises the cross-period
    /// continuation.
    const PERIOD: u32 = 256;
    /// Spelled out, so the 10 ms is pinned here rather than re-derived from the code
    /// under test.
    const RAMP_FRAMES: usize = 480;
    const SAMPLES: usize = (PERIOD as usize) * (CHANNELS as usize);

    /// One period on a lane that CONTRIBUTES this period: tracked, then shaped.
    fn contributing(fade: &mut LaneFade, period: &mut [i32]) -> bool {
        let armed = fade.observe(period, PERIOD);
        assert!(
            fade.shape_period(period, PERIOD, true),
            "a contributing lane always reaches the sum"
        );
        armed
    }

    /// One period on a lane mux is holding OUT of the sum. Returns (armed, still
    /// reaches the sum).
    fn deselected(fade: &mut LaneFade, period: &mut [i32]) -> (bool, bool) {
        let armed = fade.observe(period, PERIOD);
        let mixes = fade.shape_period(period, PERIOD, false);
        (armed, mixes)
    }

    /// Drive `frames` of digital zero through a lane, in or out of the sum.
    fn drive_silence(fade: &mut LaneFade, frames: u32, contributes: bool) {
        let mut silent = [0i32; SAMPLES];
        for _ in 0..(frames / PERIOD) {
            let armed = if contributes {
                contributing(fade, &mut silent[..])
            } else {
                deselected(fade, &mut silent[..]).0
            };
            assert!(!armed);
            assert!(silent.iter().all(|s| *s == 0));
        }
    }

    /// A lane already fully in the sum, with both windows spent.
    fn settled_lane(label: &str) -> LaneFade {
        let mut fade = LaneFade::for_lane(label, RATE);
        for _ in 0..(RAMP_FRAMES / (PERIOD as usize) + 2) {
            let mut warm = [i32::MAX; SAMPLES];
            contributing(&mut fade, &mut warm[..]);
        }
        fade
    }

    /// Silence, then a constant level from mid-period: the captured onset shape.
    fn onset_period(lead_zero_frames: usize, level: i32) -> Vec<i32> {
        let mut buf = vec![0i32; SAMPLES];
        for sample in buf.iter_mut().skip(lead_zero_frames * (CHANNELS as usize)) {
            *sample = level;
        }
        buf
    }

    fn expected_gain(frame: usize) -> f64 {
        0.5 * (1.0 - (PI * (frame as f64) / (RAMP_FRAMES as f64)).cos())
    }

    /// Every `CHANNELS`-th sample: one channel of an interleaved period.
    fn one_channel(period: &[i32]) -> Vec<i32> {
        period.iter().step_by(CHANNELS as usize).copied().collect()
    }

    #[test]
    fn wake_onset_is_ramped() {
        const LEAD: usize = 4;
        let mut fade = settled_lane("airplay");
        drive_silence(&mut fade, 2 * RATE, true);

        let mut first = onset_period(LEAD, i32::MAX);
        assert!(
            contributing(&mut fade, &mut first[..]),
            "the onset after 2 s of silence must arm a window"
        );
        let mut second = [i32::MAX; SAMPLES];
        assert!(!contributing(&mut fade, &mut second[..]));
        let out: Vec<i32> = first.iter().chain(second.iter()).copied().collect();

        assert!(out[..LEAD * (CHANNELS as usize)].iter().all(|s| *s == 0));
        assert_eq!(
            out[LEAD * (CHANNELS as usize)],
            0,
            "the window starts at zero gain"
        );
        // One channel: the window is per frame, so both match.
        let ramped: Vec<i32> = one_channel(&out[LEAD * (CHANNELS as usize)..])
            .into_iter()
            .take(RAMP_FRAMES + 1)
            .collect();
        for pair in ramped.windows(2) {
            assert!(pair[0] <= pair[1], "window must rise: {:?}", pair);
        }
        let unity_from = (LEAD + RAMP_FRAMES) * (CHANNELS as usize);
        assert!(
            out[unity_from..].iter().all(|s| *s == i32::MAX),
            "content past the window is untouched"
        );
    }

    /// The gap of a probe toggle burst, below the arm threshold.
    #[test]
    fn half_second_gap_passes_the_onset_bit_exact() {
        let mut fade = settled_lane("airplay");
        drive_silence(&mut fade, RATE / 2, true);
        let mut onset = [i32::MAX; SAMPLES];
        assert!(
            !contributing(&mut fade, &mut onset[..]),
            "a 0.5 s gap must not arm the window"
        );
        assert!(
            onset.iter().all(|s| *s == i32::MAX),
            "onset must pass unaltered"
        );
    }

    /// Including the zero samples every waveform crosses.
    #[test]
    fn continuous_audio_is_bit_exact() {
        let mut fade = settled_lane("airplay");
        let source: Vec<i32> = (0..SAMPLES)
            .map(|i| [0i32, 12_000, -12_000, i32::MIN][i % 4])
            .collect();
        for _ in 0..(4 * RATE / PERIOD) {
            let mut period = source.clone();
            assert!(!contributing(&mut fade, &mut period[..]));
            assert_eq!(period, source, "continuous audio must not be shaped");
        }
    }

    /// The measurement lane is exempt from BOTH windows, however long it was silent.
    #[test]
    fn measurement_lane_stimulus_is_never_shaped() {
        let mut fade = LaneFade::for_lane(MEASUREMENT_LANE, RATE);
        drive_silence(&mut fade, 4 * RATE, true);
        let mut stimulus = [i32::MAX; SAMPLES];
        assert!(!contributing(&mut fade, &mut stimulus[..]));
        assert!(stimulus.iter().all(|s| *s == i32::MAX));

        let (_, mixes) = deselected(&mut fade, &mut stimulus[..]);
        assert!(!mixes, "the exempt lane is gated, not faded");
        assert!(stimulus.iter().all(|s| *s == i32::MAX));
    }

    /// A lane that wakes while mux has it out spends its window on the first period
    /// that actually contributes.
    #[test]
    fn window_waits_for_the_selection_gate() {
        const LEAD: usize = 7;
        let mut fade = LaneFade::for_lane("airplay", RATE);
        drive_silence(&mut fade, 2 * RATE, false);

        // The onset, and a second of playing, all discarded by the gate.
        let mut onset = onset_period(LEAD, i32::MAX);
        let (armed, mixes) = deselected(&mut fade, &mut onset[..]);
        assert!(armed, "arming is pre-gate");
        assert!(
            !mixes,
            "an out lane with a closed selection window is skipped"
        );
        for _ in 0..(RATE / PERIOD) {
            let mut playing = [i32::MAX; SAMPLES];
            assert!(!deselected(&mut fade, &mut playing[..]).0);
        }

        let mut selected = [i32::MAX; SAMPLES];
        contributing(&mut fade, &mut selected[..]);
        assert!(
            selected[0] == 0,
            "the first period to reach the sum must start at the bottom of the window"
        );
        // Both windows rise together, so nothing in this period reaches full scale.
        assert!(selected.iter().all(|s| *s < i32::MAX));
        for pair in one_channel(&selected[..]).windows(2) {
            assert!(pair[0] <= pair[1], "the opening must rise: {:?}", pair);
        }
    }

    #[test]
    fn silence_mid_window_holds_then_re_arms() {
        let mut fade = settled_lane("airplay");
        drive_silence(&mut fade, 2 * RATE, true);
        let mut onset = [i32::MAX; SAMPLES];
        assert!(contributing(&mut fade, &mut onset[..]));
        let held = PERIOD as usize; // one period of the window is spent

        // A stalled renderer, well under the arm threshold.
        let mut stalled = [0i32; SAMPLES];
        contributing(&mut fade, &mut stalled[..]);

        let mut resumed = [i32::MAX; SAMPLES];
        contributing(&mut fade, &mut resumed[..]);
        let expected = (f64::from(i32::MAX) * expected_gain(held)).round() as i32;
        assert_eq!(
            resumed[0], expected,
            "the window must resume at its held position"
        );

        drive_silence(&mut fade, 2 * RATE, true);
        let mut restart = [i32::MAX; SAMPLES];
        assert!(contributing(&mut fade, &mut restart[..]));
        assert!(restart[0] == 0, "a re-armed window starts over");
    }

    #[test]
    fn a_fresh_lane_is_armed_at_boot() {
        let mut fade = LaneFade::for_lane("airplay", RATE);
        let mut mid_stream = [i32::MAX; SAMPLES];
        assert!(contributing(&mut fade, &mut mid_stream[..]));
        assert!(mid_stream[0] == 0);
    }

    #[test]
    fn a_dropped_lane_fades_out_before_it_leaves_the_sum() {
        let mut fade = settled_lane("usbsink");

        let mut out: Vec<i32> = Vec::new();
        for periods in 0.. {
            assert!(periods < 16, "the fade must terminate");
            let mut period = [i32::MAX; SAMPLES];
            if !deselected(&mut fade, &mut period[..]).1 {
                break;
            }
            out.extend_from_slice(&period);
        }

        let fell = one_channel(&out[..]);
        assert_eq!(
            fell.first().copied(),
            Some(i32::MAX),
            "the fade starts at unity — no step at the switch"
        );
        for pair in fell.windows(2) {
            assert!(pair[0] >= pair[1], "the fade must fall: {:?}", pair);
        }
        assert!(
            fell[RAMP_FRAMES..].iter().all(|s| *s == 0),
            "the lane reaches digital zero by the end of the window and stays there"
        );
        // The rest of the closing period is summed as the zeros it now is; the lane is
        // skipped from the NEXT period on.
        assert!(
            fell.len() < RAMP_FRAMES + (PERIOD as usize),
            "the lane must leave the sum within one period of closing: {}",
            fell.len()
        );
    }

    /// The lane never went silent, so the wake window cannot cover this.
    #[test]
    fn an_already_playing_lane_fades_in_when_selected() {
        let mut fade = settled_lane("airplay");
        // The source the owner switched AWAY from keeps streaming.
        for periods in 0.. {
            assert!(periods < 16, "the fade-out must terminate");
            let mut playing = [i32::MAX; SAMPLES];
            if !deselected(&mut fade, &mut playing[..]).1 {
                break;
            }
        }

        let mut selected = [i32::MAX; SAMPLES];
        contributing(&mut fade, &mut selected[..]);
        assert!(
            selected[0] == 0,
            "an already-playing lane must not appear at full scale"
        );
        let rising = one_channel(&selected[..]);
        for pair in rising.windows(2) {
            assert!(pair[0] <= pair[1], "the entry must rise: {:?}", pair);
        }
        assert!(
            rising.iter().all(|s| *s < i32::MAX),
            "the window is longer than one period"
        );
    }

    /// Otherwise the lane would be handed to the sum forever.
    #[test]
    fn a_dropped_lane_that_reads_nothing_still_closes() {
        let mut fade = settled_lane("airplay");
        let mut empty: [i32; 0] = [];
        let mut periods = 0;
        while fade.shape_period(&mut empty[..], PERIOD, false) {
            periods += 1;
            assert!(periods < 16, "an empty-period fade must terminate");
        }
        assert!(periods > 0, "the window was open and had to close");
    }

    /// Spending the window on empty periods would open the lane at unity on its first
    /// real samples, as at a first AirPlay session start. The gap is far under
    /// `ARM_SILENCE_MS`, so the wake window cannot cover it.
    #[test]
    fn an_empty_capture_at_select_holds_the_selection_window() {
        let mut fade = settled_lane("airplay");
        for periods in 0.. {
            assert!(periods < 16, "the fade-out must terminate");
            let mut playing = [i32::MAX; SAMPLES];
            if !deselected(&mut fade, &mut playing[..]).1 {
                break;
            }
        }
        let mut empty: [i32; 0] = [];
        for _ in 0..(2 * RAMP_FRAMES / (PERIOD as usize) + 2) {
            assert!(!fade.observe(&empty[..], PERIOD));
            assert!(fade.shape_period(&mut empty[..], PERIOD, true));
        }
        let mut first = [i32::MAX; SAMPLES];
        contributing(&mut fade, &mut first[..]);
        assert!(
            first[0] == 0,
            "the window must open on the first sample the sum hears"
        );
        assert!(
            first.iter().all(|s| *s < i32::MAX),
            "the window is longer than one period"
        );
    }

    /// The same hold for a period that is present but digitally SILENT: an attached
    /// renderer sitting idle.
    #[test]
    fn a_silent_period_at_select_holds_the_selection_window() {
        let mut fade = settled_lane("airplay");
        for periods in 0.. {
            assert!(periods < 16, "the fade-out must terminate");
            let mut playing = [i32::MAX; SAMPLES];
            if !deselected(&mut fade, &mut playing[..]).1 {
                break;
            }
        }
        drive_silence(&mut fade, 4 * (RAMP_FRAMES as u32), true);
        let mut first = [i32::MAX; SAMPLES];
        contributing(&mut fade, &mut first[..]);
        assert!(first[0] == 0, "silence must not spend the window");
    }

    /// A renderer handing over half-periods on its way out would otherwise fall more
    /// slowly than the incoming lane rises.
    #[test]
    fn a_dropped_lane_closes_in_wall_clock_not_captured_frames() {
        let mut fade = settled_lane("usbsink");
        let half = SAMPLES / 2;
        let mut periods = 0;
        loop {
            let mut short = [i32::MAX; SAMPLES];
            if !deselected(&mut fade, &mut short[..half]).1 {
                break;
            }
            periods += 1;
            assert!(periods < 8, "a short-read fade must still close");
        }
        let allowed = RAMP_FRAMES.div_ceil(PERIOD as usize);
        assert!(
            periods <= allowed,
            "the fade took {periods} periods of short reads; \
             wall clock allows at most {allowed}"
        );
    }

    /// The outgoing lane short-reads, which is the case that can desynchronise the
    /// pair.
    #[test]
    fn two_lanes_across_a_switch_never_sum_above_unity() {
        let mut outgoing = settled_lane("usbsink");
        let mut incoming = settled_lane("airplay");
        // Park the incoming lane fully out, still streaming.
        for periods in 0.. {
            assert!(periods < 16, "the fade-out must terminate");
            let mut playing = [i32::MAX; SAMPLES];
            if !deselected(&mut incoming, &mut playing[..]).1 {
                break;
            }
        }

        const LEVEL: i32 = 16_000;
        let half = SAMPLES / 2;
        for period in 0..8 {
            let n_out = if period == 0 { half } else { SAMPLES };
            let mut out = [LEVEL; SAMPLES];
            let mut inc = [LEVEL; SAMPLES];
            let out_mixes = deselected(&mut outgoing, &mut out[..n_out]).1;
            incoming.observe(&inc[..], PERIOD);
            let in_mixes = incoming.shape_period(&mut inc[..], PERIOD, true);
            assert!(in_mixes, "the incoming lane always reaches the sum");
            // Past the frames the outgoing lane delivered it contributes nothing.
            for f in 0..(n_out / (CHANNELS as usize)) {
                let a = if out_mixes {
                    out[f * (CHANNELS as usize)]
                } else {
                    0
                };
                let b = inc[f * (CHANNELS as usize)];
                assert!(
                    a + b <= LEVEL + 1,
                    "period {period} frame {f}: {a} + {b} exceeds one lane at full gain"
                );
            }
        }
    }

    /// Stripping the attenuation would jump the sum from the ramp's position straight
    /// back to unity.
    #[test]
    fn a_running_wake_window_survives_being_dropped() {
        let mut fade = LaneFade::for_lane("airplay", RATE);
        drive_silence(&mut fade, 2 * RATE, true);

        let mut onset = [i32::MAX; SAMPLES];
        assert!(contributing(&mut fade, &mut onset[..]));
        let last = onset[(PERIOD as usize - 1) * (CHANNELS as usize)];
        assert!(last < i32::MAX, "the window is longer than one period");

        let mut dropped = [i32::MAX; SAMPLES];
        assert!(deselected(&mut fade, &mut dropped[..]).1);
        // Both windows are mid-flight at the same position, so this frame takes their
        // PRODUCT.
        let g = expected_gain(PERIOD as usize);
        let expected = (f64::from(i32::MAX) * g * g).round() as i32;
        let wake_stripped = (f64::from(i32::MAX) * g).round() as i32;
        assert_eq!(
            dropped[0], expected,
            "the wake window must carry across the flip (it was at {last}; \
             stripping it would give {wake_stripped})"
        );
    }

    /// The algebra only: `w(p) + w(n-p) == 1`. The stepping of two real lanes is pinned
    /// by [`two_lanes_across_a_switch_never_sum_above_unity`].
    #[test]
    fn the_two_halves_of_a_switch_sum_to_unity() {
        let n = RAMP_FRAMES as u32;
        for pos in 0..=n {
            let total = window_gain(pos, n) + window_gain(n - pos, n);
            assert!(
                (total - 1.0).abs() < 1e-12,
                "gains must sum to unity at {pos}: {total}"
            );
        }
    }

    /// The onset offset describes the leading silence of the period it was seen in and
    /// NOTHING else. Applied to a later period it would pass that many full-scale
    /// frames and then step to zero gain.
    #[test]
    fn a_stale_onset_offset_never_skips_real_content() {
        const LEAD: usize = 7;
        let mut fade = LaneFade::for_lane("airplay", RATE);
        drive_silence(&mut fade, 2 * RATE, false);

        let mut onset = onset_period(LEAD, i32::MAX);
        assert!(
            deselected(&mut fade, &mut onset[..]).0,
            "arming is pre-gate"
        );

        // SELECT lands while the renderer is still silent: the wake window is HELD, not
        // spent.
        drive_silence(&mut fade, 2 * (RAMP_FRAMES as u32), true);

        let mut first = [i32::MAX; SAMPLES];
        contributing(&mut fade, &mut first[..]);
        assert!(
            first[0] == 0,
            "the window must open on the first sample the sum sees"
        );
        for pair in one_channel(&first[..]).windows(2) {
            assert!(pair[0] <= pair[1], "the opening must rise: {:?}", pair);
        }
    }
}
