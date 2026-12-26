// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

//! Shared assistant/content loudness policy. The control target is K-weighted loudness,
//! not raw PCM RMS.

use std::collections::VecDeque;

use jasper_daemon::json::round_to;
use serde_json::{json, Value};

use crate::{
    assistant_profile_confidence_in_range, assistant_profile_db_in_range, AssistantProfile,
    VolumeContext,
};
use jasper_pcm::{CHANNELS, SAMPLE_RATE};

pub const MIN_TTS_GAIN_DB: f32 = -60.0;

const FULL_SCALE: f64 = 32768.0;
const FULL_SCALE_SQ: f64 = FULL_SCALE * FULL_SCALE;
const BS1770_OFFSET_DB: f64 = -0.691;
/// BS.1770 K-weighting pre-filter coefficients, normalized to `a0 = 1`.
pub const K_WEIGHTING_PRE_COEFFICIENTS: [f64; 5] = [
    1.53512485958697,
    -2.69169618940638,
    1.19839281085285,
    -1.69065929318241,
    0.73248077421585,
];
/// BS.1770 RLB high-pass coefficients, normalized to `a0 = 1`.
pub const K_WEIGHTING_RLB_COEFFICIENTS: [f64; 5] =
    [1.0, -2.0, 1.0, -1.99004745483398, 0.99007225036621];
const MOMENTARY_FRAMES: u64 = (SAMPLE_RATE as u64) * 400 / 1000;
const SHORT_TERM_FRAMES: u64 = (SAMPLE_RATE as u64) * 3;
const CONTENT_ANCHOR_FRAMES: u64 = (SAMPLE_RATE as u64) * 12;

/// How far the assistant sits above the program.
const ASSISTANT_OFFSET_LU: f32 = 1.5;
/// Hearing: the gain never lifts the source peak above this.
const MAX_PEAK_DBFS: f32 = -3.0;
const FALLBACK_SOURCE_LUFS: f32 = -24.0;
const FALLBACK_SOURCE_PEAK_DBFS: f32 = -6.0;
/// The quiet-room target of a segment that no volume context and no turn announced.
const DEFAULT_TTS_ENVELOPE_LUFS: f32 = -41.0;
const CONTENT_SILENCE_LUFS: f32 = -60.0;
const HELD_CONTENT_TTL_FRAMES: u64 = (SAMPLE_RATE as u64) * 600;

#[derive(Debug, Clone, PartialEq)]
pub struct AssistantContext {
    pub provider: String,
    pub model: String,
    pub voice: String,
    pub baseline_lufs: Option<f32>,
    pub tts_envelope_lufs: f32,
    pub volume_context: Option<VolumeContext>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ReferenceKind {
    LiveContent,
    HeldContent,
    QuietRoom,
}

impl ReferenceKind {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::LiveContent => "live_content",
            Self::HeldContent => "held_content",
            Self::QuietRoom => "quiet_room",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq)]
pub struct HeldLoudnessReference {
    /// Achieved loudness after downstream Camilla attenuation.
    pub speaker_lufs: f32,
    /// Canonical user-volume dB when ``speaker_lufs`` was achieved.
    pub canonical_db: f32,
}

/// Where in the output chain the assistant audio is mixed: the one difference between
/// fan-in and outputd. `canonical_db`, `tts_envelope_lufs` and `muted` count the same in
/// both.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum MixStage {
    /// Assistant audio is mixed before CamillaDSP (fan-in), whose gain
    /// ([`VolumeContext::downstream_db`]) then attenuates the lane and is compensated
    /// for.
    PreDsp,
    /// Assistant audio is mixed after CamillaDSP (outputd on the leader of a bonded
    /// pair). No stage applies volume after the mix, so `downstream_db` counts as 0.0 in
    /// every mixer-to-speaker conversion, and speech without a volume context is silent.
    PostDsp,
}

#[derive(Debug, Clone, Copy, PartialEq)]
pub struct AssistantGainDecision {
    pub calibrated: bool,
    pub profile_confidence: f32,
    pub baseline_lufs: f32,
    pub target_lufs: f32,
    pub source_lufs: f32,
    pub source_peak_dbfs: f32,
    pub requested_gain_db: f32,
    pub peak_cap_gain_db: f32,
    pub final_gain_db: f32,
    pub clamp_reason: &'static str,
    pub reference_kind: ReferenceKind,
    pub target_speaker_lufs: Option<f32>,
    pub volume_context: Option<VolumeContext>,
}

pub struct AssistantLoudness {
    mix_stage: MixStage,
    content: KWeightedWindow,
    pending_context: Option<AssistantContext>,
    last_decision: Option<AssistantGainDecision>,
    current_volume_context: Option<VolumeContext>,
    held_content: Option<HeldLoudnessReference>,
    content_currently_audible: bool,
    content_audible_frames: u64,
    content_silence_frames: u64,
}

impl AssistantLoudness {
    pub fn new(mix_stage: MixStage) -> Self {
        Self {
            mix_stage,
            content: KWeightedWindow::new(CONTENT_ANCHOR_FRAMES),
            pending_context: None,
            last_decision: None,
            current_volume_context: None,
            held_content: None,
            content_currently_audible: false,
            content_audible_frames: 0,
            content_silence_frames: 0,
        }
    }

    /// The downstream attenuation at this mix stage (see [`MixStage`]). The stored wire
    /// value stays untouched, so `/state` still reports the real Camilla gain.
    fn effective_downstream_db(&self, context: &VolumeContext) -> f32 {
        match self.mix_stage {
            MixStage::PreDsp => context.downstream_db,
            MixStage::PostDsp => 0.0,
        }
    }

    pub fn mix_stage(&self) -> MixStage {
        self.mix_stage
    }

    pub fn observe_content_period(&mut self, samples: &[i16]) {
        let period_lufs = self.content.push_interleaved(samples);
        self.content_currently_audible =
            period_lufs.is_some_and(|value| value.is_finite() && value >= CONTENT_SILENCE_LUFS);
        if !self.content_currently_audible {
            self.content_audible_frames = 0;
            self.content_silence_frames = self
                .content_silence_frames
                .saturating_add((samples.len() / (CHANNELS as usize)) as u64);
            if self.content_silence_frames >= HELD_CONTENT_TTL_FRAMES {
                self.held_content = None;
            }
            return;
        }
        self.content_silence_frames = 0;
        self.content_audible_frames = self
            .content_audible_frames
            .saturating_add((samples.len() / (CHANNELS as usize)) as u64);
        if self.content_audible_frames < SHORT_TERM_FRAMES {
            return;
        }
        let (Some(context), Some(content_lufs)) =
            (self.current_volume_context, self.content.full_short_lufs())
        else {
            return;
        };
        if context.muted {
            return;
        }
        // Content loudness on the achieved-at-the-speaker scale: outputd observes
        // content that is ALREADY post-Camilla. The HeldContent branch of `decide_gain`
        // must subtract the same effective downstream, so that a stale Camilla gain
        // cannot inflate the held-content target.
        self.held_content = Some(HeldLoudnessReference {
            speaker_lufs: content_lufs + self.effective_downstream_db(&context),
            canonical_db: context.canonical_db,
        });
    }

    pub fn prepare_context(
        &mut self,
        provider: String,
        model: String,
        voice: String,
        tts_envelope_lufs: f32,
    ) {
        let baseline_lufs = self.observed_content_lufs();
        self.pending_context = Some(AssistantContext {
            provider,
            model,
            voice,
            baseline_lufs,
            tts_envelope_lufs,
            volume_context: self.current_volume_context,
        });
    }

    /// Accept an absolute context unless a newer boot-clock stamp already won.
    pub fn update_volume_context(&mut self, context: VolumeContext) -> bool {
        if context.canonical_db.is_finite()
            && context.downstream_db.is_finite()
            && context.tts_envelope_lufs.is_finite()
            && self
                .current_volume_context
                .is_none_or(|current| context.stamp_boot_ns >= current.stamp_boot_ns)
        {
            self.current_volume_context = Some(context);
            true
        } else {
            false
        }
    }

    pub fn pending_context(&self) -> Option<&AssistantContext> {
        self.pending_context.as_ref()
    }

    pub fn current_volume_context(&self) -> Option<VolumeContext> {
        self.current_volume_context
    }

    pub fn clear_volume_context(&mut self) {
        self.current_volume_context = None;
    }

    pub fn clear_context(&mut self) {
        self.pending_context = None;
    }

    /// What the next segment is matched to: the reference, then the baseline, the target
    /// at the mixer and the target at the speaker.
    fn target(
        &self,
        volume_context: Option<VolumeContext>,
    ) -> (ReferenceKind, f32, f32, Option<f32>) {
        let context = self.pending_context.as_ref();
        let downstream_db =
            volume_context.map_or(0.0, |context| self.effective_downstream_db(&context));
        if let Some(baseline) = context
            .and_then(|context| context.baseline_lufs)
            .or_else(|| self.observed_content_lufs())
        {
            let target = baseline + ASSISTANT_OFFSET_LU;
            let speaker = volume_context.map(|_| target + downstream_db);
            return (ReferenceKind::LiveContent, baseline, target, speaker);
        }
        if let (Some(reference), Some(current)) = (self.held_content, volume_context) {
            let speaker = reference.speaker_lufs
                + (current.canonical_db - reference.canonical_db)
                + ASSISTANT_OFFSET_LU;
            let target = speaker - downstream_db;
            let baseline = target - ASSISTANT_OFFSET_LU;
            return (ReferenceKind::HeldContent, baseline, target, Some(speaker));
        }
        let envelope = volume_context
            .map(|context| context.tts_envelope_lufs)
            .or(context.map(|context| context.tts_envelope_lufs))
            .unwrap_or(DEFAULT_TTS_ENVELOPE_LUFS);
        let speaker = volume_context.map(|_| envelope);
        let target = envelope - downstream_db;
        (ReferenceKind::QuietRoom, envelope, target, speaker)
    }

    pub fn decide_gain(&mut self, profile: Option<&AssistantProfile>) -> AssistantGainDecision {
        let volume_context = self
            .pending_context
            .as_ref()
            .and_then(|context| context.volume_context)
            .or(self.current_volume_context);
        let (reference_kind, baseline_lufs, target_lufs, target_speaker_lufs) =
            self.target(volume_context);
        let profile_source_lufs = profile
            .and_then(|profile| profile.source_lufs)
            .filter(|value| assistant_profile_db_in_range(*value));
        let source_lufs = profile_source_lufs.unwrap_or(FALLBACK_SOURCE_LUFS);
        let source_peak_dbfs = profile
            .and_then(|profile| profile.source_peak_dbfs)
            .filter(|value| assistant_profile_db_in_range(*value))
            .unwrap_or(FALLBACK_SOURCE_PEAK_DBFS);
        let requested_gain_db = target_lufs - source_lufs;
        let peak_cap_gain_db = MAX_PEAK_DBFS - source_peak_dbfs;
        let limited_gain_db = requested_gain_db.min(peak_cap_gain_db);
        let final_gain_db = sanitize_tts_gain_db(limited_gain_db);
        let clamp_reason = if final_gain_db != limited_gain_db {
            "gain_floor"
        } else if limited_gain_db != requested_gain_db {
            "peak_cap"
        } else if profile_source_lufs.is_none() {
            "fallback_profile"
        } else {
            "target"
        };
        let decision = AssistantGainDecision {
            calibrated: profile_source_lufs.is_some(),
            profile_confidence: profile
                .map(|profile| profile.confidence)
                .filter(|value| assistant_profile_confidence_in_range(*value))
                .unwrap_or(0.0),
            baseline_lufs,
            target_lufs,
            source_lufs,
            source_peak_dbfs,
            requested_gain_db,
            peak_cap_gain_db,
            final_gain_db,
            clamp_reason,
            reference_kind,
            target_speaker_lufs,
            volume_context,
        };
        self.last_decision = Some(decision);
        decision
    }

    /// `volume_context_rejected` is the daemon's count: the engine keeps none.
    pub fn loudness_snapshot(&self, volume_context_rejected: u64) -> TtsLoudnessSnapshot {
        TtsLoudnessSnapshot {
            content_short_lufs: self.content.short_lufs(),
            content_anchor_lufs: self.content.anchor_lufs(),
            decision: self.last_decision,
            volume_context: self.current_volume_context,
            volume_context_rejected,
            held_content: self.held_content,
        }
    }

    /// Residual mixer gain needed after an absolute user-volume update. If Camilla
    /// already carried the change, the canonical and downstream deltas cancel.
    /// Push-mode sources leave downstream at 0 dB, so the mixer carries the canonical
    /// delta while TTS is active.
    pub fn live_gain_delta_db(&self, decision: &AssistantGainDecision) -> f32 {
        let (Some(initial), Some(current)) = (decision.volume_context, self.current_volume_context)
        else {
            return 0.0;
        };
        let downstream_delta =
            self.effective_downstream_db(&current) - self.effective_downstream_db(&initial);
        match decision.reference_kind {
            ReferenceKind::LiveContent | ReferenceKind::HeldContent => {
                (current.canonical_db - initial.canonical_db) - downstream_delta
            }
            ReferenceKind::QuietRoom => {
                (current.tts_envelope_lufs - initial.tts_envelope_lufs) - downstream_delta
            }
        }
    }

    fn observed_content_lufs(&self) -> Option<f32> {
        if !self.content_is_qualified() {
            return None;
        }
        self.content
            .short_lufs()
            .or_else(|| self.content.anchor_lufs())
            .filter(|v| v.is_finite() && *v >= CONTENT_SILENCE_LUFS)
    }

    fn content_is_qualified(&self) -> bool {
        self.content_currently_audible && self.content_audible_frames >= SHORT_TERM_FRAMES
    }
}

pub fn sanitize_tts_gain_db(gain_db: f32) -> f32 {
    if !gain_db.is_finite() {
        return MIN_TTS_GAIN_DB;
    }
    gain_db.max(MIN_TTS_GAIN_DB)
}

pub fn gain_db_to_linear(gain_db: f32) -> f32 {
    10.0_f32.powf(sanitize_tts_gain_db(gain_db) / 20.0)
}

pub fn linear_to_db(gain_linear: f32) -> f32 {
    if gain_linear <= 0.0 {
        MIN_TTS_GAIN_DB
    } else {
        20.0 * gain_linear.log10()
    }
}

/// Apply a linear gain to one spine-scale sample, rounded to nearest and saturated at
/// the spine's rails. In **f64**: an f32 mantissa is 24 bits, so `sample as f32` would
/// discard the bottom 7 bits of an i32 before the multiply.
pub fn apply_gain(sample: i32, gain_linear: f32) -> i32 {
    let scaled = (sample as f64) * f64::from(gain_linear);
    scaled.round().clamp(i32::MIN as f64, i32::MAX as f64) as i32
}

/// The assistant-loudness state both daemons surface under
/// `tts.assistant_loudness` in STATUS, through [`render_assistant_loudness`].
#[derive(Debug, Clone, Copy, PartialEq, Default)]
pub struct TtsLoudnessSnapshot {
    pub content_short_lufs: Option<f32>,
    pub content_anchor_lufs: Option<f32>,
    pub decision: Option<AssistantGainDecision>,
    pub volume_context: Option<VolumeContext>,
    pub volume_context_rejected: u64,
    pub held_content: Option<HeldLoudnessReference>,
}

/// Every field of the decision is `null`, `false` or 0 until the first decision.
pub fn render_assistant_loudness(snapshot: &TtsLoudnessSnapshot) -> Value {
    let db = |value: f32| round_to(value.into(), 1);
    let decision = snapshot.decision.as_ref();
    json!({
        "content_short_lufs": snapshot.content_short_lufs.map(db),
        "content_anchor_lufs": snapshot.content_anchor_lufs.map(db),
        "decision_seen": decision.is_some(),
        "calibrated": decision.is_some_and(|d| d.calibrated),
        "profile_confidence":
            round_to(decision.map_or(0.0, |d| d.profile_confidence.into()), 2),
        "baseline_lufs": decision.map(|d| db(d.baseline_lufs)),
        "target_lufs": decision.map(|d| db(d.target_lufs)),
        "source_lufs": decision.map(|d| db(d.source_lufs)),
        "source_peak_dbfs": decision.map(|d| db(d.source_peak_dbfs)),
        "requested_gain_db": decision.map(|d| db(d.requested_gain_db)),
        "peak_cap_gain_db": decision.map(|d| db(d.peak_cap_gain_db)),
        "final_gain_db": decision.map(|d| db(d.final_gain_db)),
        "target_speaker_lufs": decision.and_then(|d| d.target_speaker_lufs).map(db),
        "reference_kind": decision.map(|d| d.reference_kind.as_str()),
        "volume_context": snapshot.volume_context.map(|context| json!({
            "canonical_db": db(context.canonical_db),
            "downstream_db": db(context.downstream_db),
            "tts_envelope_lufs": db(context.tts_envelope_lufs),
            "muted": context.muted,
            "stamp_boot_ns": context.stamp_boot_ns,
        })),
        "volume_context_rejected": snapshot.volume_context_rejected,
        "held_content": snapshot.held_content.map(|reference| json!({
            "speaker_lufs": db(reference.speaker_lufs),
            "canonical_db": db(reference.canonical_db),
        })),
    })
}

/// Frames over which a live gain change ramps to its new target (100 ms).
pub const LIVE_VOLUME_RAMP_FRAMES: u32 = SAMPLE_RATE / 10;

/// A per-frame linear gain ramp for the assistant audio and the pair-balance trim. The
/// first target snaps in (no ramp from zero); a changed target glides over
/// [`LIVE_VOLUME_RAMP_FRAMES`], so a mid-turn volume change is inaudible.
#[derive(Debug, Default, Clone, Copy)]
pub struct GainRamp {
    initialized: bool,
    current_linear: f32,
    target_linear: f32,
    step_linear: f32,
    remaining_frames: u32,
    target_db: f32,
}

impl GainRamp {
    pub fn new() -> Self {
        Self::default()
    }

    /// Force silence and re-arm: the next `retarget` always ramps up from zero, so mute
    /// → unmute never snaps loud.
    pub fn force_silent(&mut self) {
        self.initialized = true;
        self.current_linear = 0.0;
        self.target_linear = 0.0;
        self.step_linear = 0.0;
        self.remaining_frames = 0;
        // NaN forces the next `retarget` through, even when the new target is the -60
        // dB floor.
        self.target_db = f32::NAN;
    }

    pub fn retarget(&mut self, target_db: f32) {
        if self.initialized && (target_db - self.target_db).abs() < 0.01 {
            return;
        }
        let target_linear = gain_db_to_linear(target_db);
        if !self.initialized {
            self.initialized = true;
            self.current_linear = target_linear;
            self.target_linear = target_linear;
            self.target_db = target_db;
            return;
        }
        self.target_linear = target_linear;
        self.target_db = target_db;
        self.remaining_frames = LIVE_VOLUME_RAMP_FRAMES;
        self.step_linear = (target_linear - self.current_linear) / (LIVE_VOLUME_RAMP_FRAMES as f32);
    }

    pub fn next_frame(&mut self) -> f32 {
        if self.remaining_frames > 0 {
            self.current_linear += self.step_linear;
            self.remaining_frames -= 1;
            if self.remaining_frames == 0 {
                self.current_linear = self.target_linear;
            }
        }
        self.current_linear
    }

    pub fn current_linear(&self) -> f32 {
        self.current_linear
    }
}

struct KWeightedWindow {
    filters: [KWeightingChannel; CHANNELS as usize],
    periods: VecDeque<EnergyPeriod>,
    max_frames: u64,
    total_frames: u64,
    total_energy: f64,
}

impl KWeightedWindow {
    fn new(max_frames: u64) -> Self {
        Self {
            filters: [KWeightingChannel::new(), KWeightingChannel::new()],
            periods: VecDeque::new(),
            max_frames,
            total_frames: 0,
            total_energy: 0.0,
        }
    }

    fn push_interleaved(&mut self, samples: &[i16]) -> Option<f32> {
        // PANIC-AUDITED: every real producer emits whole interleaved frames
        debug_assert_eq!(samples.len() % (CHANNELS as usize), 0);
        if samples.is_empty() {
            return None;
        }
        let mut energy = 0.0f64;
        for frame in samples.chunks_exact(CHANNELS as usize) {
            for (ch, sample) in frame.iter().enumerate() {
                let weighted = self.filters[ch].process(*sample as f64);
                energy += weighted * weighted;
            }
        }
        let frames = (samples.len() / (CHANNELS as usize)) as u64;
        self.periods.push_back(EnergyPeriod { frames, energy });
        self.total_frames = self.total_frames.saturating_add(frames);
        self.total_energy += energy;
        while self.total_frames > self.max_frames {
            let Some(oldest) = self.periods.pop_front() else {
                break;
            };
            self.total_frames = self.total_frames.saturating_sub(oldest.frames);
            self.total_energy -= oldest.energy;
        }
        lufs_from_energy(energy, frames)
    }

    fn short_lufs(&self) -> Option<f32> {
        self.window_lufs(SHORT_TERM_FRAMES)
    }

    fn full_short_lufs(&self) -> Option<f32> {
        if self.total_frames < SHORT_TERM_FRAMES {
            return None;
        }
        self.window_lufs(SHORT_TERM_FRAMES)
    }

    fn anchor_lufs(&self) -> Option<f32> {
        lufs_from_energy(self.total_energy, self.total_frames)
    }

    fn window_lufs(&self, target_frames: u64) -> Option<f32> {
        let mut frames = 0u64;
        let mut energy = 0.0f64;
        for period in self.periods.iter().rev() {
            frames = frames.saturating_add(period.frames);
            energy += period.energy;
            if frames >= target_frames {
                break;
            }
        }
        if frames < MOMENTARY_FRAMES {
            return None;
        }
        lufs_from_energy(energy, frames)
    }
}

#[derive(Debug, Clone, Copy)]
struct EnergyPeriod {
    frames: u64,
    energy: f64,
}

#[derive(Debug, Clone, Copy)]
struct KWeightingChannel {
    pre: Biquad,
    rlb: Biquad,
}

impl KWeightingChannel {
    fn new() -> Self {
        let [pre_b0, pre_b1, pre_b2, pre_a1, pre_a2] = K_WEIGHTING_PRE_COEFFICIENTS;
        let [rlb_b0, rlb_b1, rlb_b2, rlb_a1, rlb_a2] = K_WEIGHTING_RLB_COEFFICIENTS;
        Self {
            pre: Biquad::new(pre_b0, pre_b1, pre_b2, pre_a1, pre_a2),
            rlb: Biquad::new(rlb_b0, rlb_b1, rlb_b2, rlb_a1, rlb_a2),
        }
    }

    fn process(&mut self, sample: f64) -> f64 {
        self.rlb.process(self.pre.process(sample))
    }
}

/// Allocation-free Direct-Form-I biquad. Coefficients are normalized (`a0 = 1`).
#[derive(Debug, Clone, Copy)]
pub struct Biquad {
    b0: f64,
    b1: f64,
    b2: f64,
    a1: f64,
    a2: f64,
    x1: f64,
    x2: f64,
    y1: f64,
    y2: f64,
}

impl Biquad {
    pub fn new(b0: f64, b1: f64, b2: f64, a1: f64, a2: f64) -> Self {
        Self {
            b0,
            b1,
            b2,
            a1,
            a2,
            x1: 0.0,
            x2: 0.0,
            y1: 0.0,
            y2: 0.0,
        }
    }

    #[inline]
    pub fn process(&mut self, x0: f64) -> f64 {
        let y0 = self.b0 * x0 + self.b1 * self.x1 + self.b2 * self.x2
            - self.a1 * self.y1
            - self.a2 * self.y2;
        self.x2 = self.x1;
        self.x1 = x0;
        self.y2 = self.y1;
        self.y1 = y0;
        y0
    }
}

fn lufs_from_energy(energy: f64, frames: u64) -> Option<f32> {
    if frames == 0 || energy <= 0.0 || !energy.is_finite() {
        return None;
    }
    let mean_square_sum = energy / (frames as f64);
    let relative = mean_square_sum / FULL_SCALE_SQ;
    if relative <= 0.0 || !relative.is_finite() {
        return None;
    }
    Some((BS1770_OFFSET_DB + 10.0 * relative.log10()) as f32)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn stereo_sine(amplitude: f32, frames: usize) -> Vec<i16> {
        let mut samples = Vec::with_capacity(frames * (CHANNELS as usize));
        for n in 0..frames {
            let phase = 2.0 * std::f32::consts::PI * 1000.0 * (n as f32) / (SAMPLE_RATE as f32);
            let sample = (amplitude * 32767.0 * phase.sin()).round() as i16;
            samples.push(sample);
            samples.push(sample);
        }
        samples
    }

    #[test]
    fn silence_has_no_loudness() {
        let mut meter = KWeightedWindow::new(SHORT_TERM_FRAMES);
        let silence = vec![0i16; (SAMPLE_RATE as usize) * (CHANNELS as usize)];
        meter.push_interleaved(&silence);
        assert!(meter.short_lufs().is_none());
    }

    #[test]
    fn bs1770_impulse_matches_cross_language_golden() {
        // Shared with `tests/voice/test_assistant_loudness.py`.
        let mut meter = KWeightedWindow::new(256);
        let mut samples = vec![0i16; 256 * (CHANNELS as usize)];
        samples[0] = 1000;
        samples[1] = 1000;
        let lufs = meter.push_interleaved(&samples).unwrap();
        assert!((lufs - -48.243_145).abs() < 0.000_01, "lufs={lufs}");
    }

    #[test]
    fn steady_tone_reports_plausible_loudness() {
        let mut meter = KWeightedWindow::new(SHORT_TERM_FRAMES);
        for _ in 0..3 {
            meter.push_interleaved(&stereo_sine(0.25, SAMPLE_RATE as usize));
        }
        let lufs = meter.short_lufs().unwrap();
        // A 0.25-amplitude sine is ~-15.05 dBFS RMS per channel; 1 kHz K-weighting adds
        // ~0.7 dB, two identical channels +3.01 dB, and the BS.1770 offset -0.691 dB:
        // ~-12.03 LUFS.
        assert!((-13.0..-11.0).contains(&lufs), "lufs={lufs}");
    }

    /// Speech, cues and chirps take the same path; `None` is no turn or no profile.
    #[test]
    fn a_quiet_room_decision_is_the_envelope_within_the_peak_cap_and_the_floor() {
        for (envelope_lufs, source, requested_gain_db, final_gain_db, clamp_reason) in [
            (None, None, -17.0, -17.0, "fallback_profile"),
            (None, Some((-24.0, -8.0)), -17.0, -17.0, "target"),
            (Some(-38.0), Some((-25.0, -8.0)), -13.0, -13.0, "target"),
            (Some(-30.0), Some((-35.0, -2.0)), 5.0, -1.0, "peak_cap"),
            (Some(-90.0), None, -66.0, MIN_TTS_GAIN_DB, "gain_floor"),
        ] {
            let mut loudness = AssistantLoudness::new(MixStage::PreDsp);
            if let Some(envelope_lufs) = envelope_lufs {
                prepare(&mut loudness, envelope_lufs, None);
            }
            let source = source.map(|(lufs, peak)| profile(lufs, peak));
            let decision = loudness.decide_gain(source.as_ref());
            let target_lufs = envelope_lufs.unwrap_or(-41.0);
            assert_eq!(decision.baseline_lufs, target_lufs);
            assert_eq!(decision.target_lufs, target_lufs);
            assert_eq!(decision.requested_gain_db, requested_gain_db);
            assert_eq!(decision.final_gain_db, final_gain_db);
            assert_eq!(decision.clamp_reason, clamp_reason);
            assert_eq!(decision.calibrated, source.is_some());
        }
    }

    #[test]
    fn a_profile_with_impossible_values_counts_as_none() {
        let impossible = AssistantProfile {
            confidence: 99.0,
            ..profile(-1000.0, -1000.0)
        };
        let decide = |profile| AssistantLoudness::new(MixStage::PreDsp).decide_gain(profile);
        let decision = decide(Some(&impossible));
        assert_eq!(decision, decide(None));
        assert_eq!(decision.peak_cap_gain_db, 3.0);
    }

    #[test]
    fn tts_gain_sanitize_allows_positive_and_rejects_nonfinite_values() {
        assert_eq!(sanitize_tts_gain_db(0.0), 0.0);
        assert_eq!(sanitize_tts_gain_db(12.0), 12.0);
        assert_eq!(sanitize_tts_gain_db(f32::NAN), MIN_TTS_GAIN_DB);
        assert_eq!(sanitize_tts_gain_db(f32::INFINITY), MIN_TTS_GAIN_DB);
    }

    #[test]
    fn tts_gain_sanitize_preserves_safe_range_and_floor() {
        assert_eq!(sanitize_tts_gain_db(-12.5), -12.5);
        assert_eq!(sanitize_tts_gain_db(-100.0), MIN_TTS_GAIN_DB);
    }

    fn profile(source_lufs: f32, source_peak_dbfs: f32) -> AssistantProfile {
        AssistantProfile {
            provider: "openai".to_string(),
            model: "gpt-realtime-2".to_string(),
            voice: "marin".to_string(),
            source_lufs: Some(source_lufs),
            source_peak_dbfs: Some(source_peak_dbfs),
            confidence: 1.0,
        }
    }

    fn prepare(
        loudness: &mut AssistantLoudness,
        tts_envelope_lufs: f32,
        volume_context: Option<VolumeContext>,
    ) {
        if let Some(context) = volume_context {
            loudness.update_volume_context(context);
        }
        let [provider, model, voice] = ["openai", "gpt-realtime-2", "marin"].map(String::from);
        loudness.prepare_context(provider, model, voice, tts_envelope_lufs);
    }

    fn volume_context(
        canonical_db: f32,
        downstream_db: f32,
        tts_envelope_lufs: f32,
        stamp_boot_ns: u64,
    ) -> VolumeContext {
        VolumeContext {
            canonical_db,
            downstream_db,
            tts_envelope_lufs,
            muted: false,
            stamp_boot_ns,
        }
    }

    #[test]
    fn the_quiet_room_target_compensates_downstream_at_the_speaker_boundary() {
        let mut loudness = AssistantLoudness::new(MixStage::PreDsp);
        let context = volume_context(-36.4, -36.4, -46.7, 1);
        prepare(&mut loudness, -46.7, Some(context));
        let decision = loudness.decide_gain(Some(&profile(-25.0, -30.0)));

        assert_eq!(decision.reference_kind, ReferenceKind::QuietRoom);
        assert!((decision.target_speaker_lufs.unwrap() - -46.7).abs() < 0.01);
        assert!((decision.target_lufs - -10.3).abs() < 0.01);
        let achieved = decision.source_lufs + decision.final_gain_db + context.downstream_db;
        assert!((achieved - -46.7).abs() < 0.01);
    }

    #[test]
    fn content_reference_requires_three_seconds_and_silence_cannot_overwrite_it() {
        let mut loudness = AssistantLoudness::new(MixStage::PreDsp);
        loudness.update_volume_context(volume_context(-20.0, -20.0, -38.0, 1));
        loudness.observe_content_period(&stereo_sine(0.08, (SAMPLE_RATE as usize) * 29 / 10));
        assert_eq!(loudness.held_content, None);
        loudness.observe_content_period(&stereo_sine(0.08, (SAMPLE_RATE as usize) / 10));
        let held = loudness.held_content.expect("qualified music reference");

        let silence = vec![0i16; (SAMPLE_RATE as usize) * 12 * (CHANNELS as usize)];
        loudness.observe_content_period(&silence);
        assert_eq!(loudness.held_content, Some(held));
    }

    #[test]
    fn held_content_expires_after_sustained_silence() {
        let mut loudness = AssistantLoudness::new(MixStage::PreDsp);
        loudness.update_volume_context(volume_context(-20.0, -20.0, -38.0, 1));
        loudness.observe_content_period(&stereo_sine(0.08, (SAMPLE_RATE as usize) * 3));
        loudness.observe_content_period(&vec![0i16; SAMPLE_RATE as usize]);

        loudness.content_silence_frames = HELD_CONTENT_TTL_FRAMES - 2;
        loudness.observe_content_period(&[0i16; 2]);
        assert!(loudness.held_content.is_some());
        loudness.observe_content_period(&[0i16; 2]);
        assert_eq!(loudness.held_content, None);
        prepare(&mut loudness, -38.0, None);
        let decision = loudness.decide_gain(Some(&profile(-24.0, -12.0)));
        assert_eq!(decision.reference_kind, ReferenceKind::QuietRoom);
    }

    #[test]
    fn brief_sound_after_silence_does_not_qualify_as_music() {
        let mut loudness = AssistantLoudness::new(MixStage::PreDsp);
        loudness.update_volume_context(volume_context(-20.0, -20.0, -38.0, 1));
        loudness.observe_content_period(&vec![
            0i16;
            (SAMPLE_RATE as usize) * 3 * (CHANNELS as usize)
        ]);
        loudness.observe_content_period(&stereo_sine(0.08, (SAMPLE_RATE as usize) / 10));
        assert_eq!(loudness.held_content, None);
        loudness.observe_content_period(&stereo_sine(0.08, (SAMPLE_RATE as usize) * 29 / 10));
        assert!(loudness.held_content.is_some());
    }

    /// Speech sits 1.5 LU above the program, or above the last program at the volume of
    /// now, and nothing but the curve decides after that.
    #[test]
    fn reference_priority_is_live_then_held_content_then_the_quiet_room() {
        let mut loudness = AssistantLoudness::new(MixStage::PreDsp);
        loudness.update_volume_context(volume_context(-30.0, -30.0, -41.0, 1));
        loudness.observe_content_period(&stereo_sine(0.08, (SAMPLE_RATE as usize) * 3));
        let program_lufs = loudness.content.short_lufs().unwrap();
        let live = loudness.decide_gain(None);
        assert_eq!(live.reference_kind, ReferenceKind::LiveContent);
        assert_eq!(live.target_lufs, program_lufs + 1.5);

        let half_second = vec![0i16; (SAMPLE_RATE as usize) / 2 * (CHANNELS as usize)];
        loudness.observe_content_period(&half_second);
        loudness.update_volume_context(volume_context(-24.0, -20.0, -38.0, 2));
        let held = loudness.decide_gain(None);
        assert_eq!(held.reference_kind, ReferenceKind::HeldContent);
        let speaker_lufs = program_lufs - 30.0 + 6.0 + 1.5;
        assert!((held.target_speaker_lufs.unwrap() - speaker_lufs).abs() < 0.001);
        assert!((held.target_lufs - (speaker_lufs + 20.0)).abs() < 0.001);

        loudness.content_silence_frames = HELD_CONTENT_TTL_FRAMES;
        loudness.observe_content_period(&half_second);
        let quiet = loudness.decide_gain(None);
        assert_eq!(quiet.reference_kind, ReferenceKind::QuietRoom);
        assert_eq!(quiet.target_speaker_lufs, Some(-38.0));
    }

    #[test]
    fn stale_volume_context_cannot_overwrite_newer_absolute_state() {
        let mut loudness = AssistantLoudness::new(MixStage::PreDsp);
        let newer = volume_context(-20.0, -20.0, -38.0, 20);
        let older = volume_context(-40.0, -40.0, -48.0, 10);
        assert!(loudness.update_volume_context(newer));
        assert!(!loudness.update_volume_context(older));
        assert_eq!(loudness.current_volume_context(), Some(newer));
    }

    #[test]
    fn quiet_live_gain_delta_follows_the_same_silence_curve() {
        let mut loudness = AssistantLoudness::new(MixStage::PreDsp);
        prepare(
            &mut loudness,
            -41.0,
            Some(volume_context(-30.0, -30.0, -41.0, 1)),
        );
        let decision = loudness.decide_gain(Some(&profile(-24.0, -12.0)));
        loudness.update_volume_context(volume_context(-24.0, -24.0, -39.44, 2));
        assert!((loudness.live_gain_delta_db(&decision) - -4.44).abs() < 0.01);

        loudness.update_volume_context(volume_context(-18.0, -24.0, -37.88, 3));
        assert!((loudness.live_gain_delta_db(&decision) - -2.88).abs() < 0.01);
    }

    #[test]
    fn post_dsp_decide_gain_zeroes_downstream_but_honors_the_canonical_volume_and_envelope() {
        // A PRE-DSP engine would add |downstream| back and target -11 LUFS.
        let mut loudness = AssistantLoudness::new(MixStage::PostDsp);
        prepare(
            &mut loudness,
            -41.0,
            Some(volume_context(-30.0, -30.0, -41.0, 1)),
        );
        let decision = loudness.decide_gain(Some(&profile(-25.0, -30.0)));
        assert_eq!(decision.reference_kind, ReferenceKind::QuietRoom);
        assert_eq!(decision.target_speaker_lufs, Some(-41.0));
        assert_eq!(decision.target_lufs, -41.0);
        assert_eq!(decision.requested_gain_db, -16.0);

        prepare(
            &mut loudness,
            -35.0,
            Some(volume_context(-30.0, -30.0, -35.0, 2)),
        );
        let louder = loudness.decide_gain(Some(&profile(-25.0, -30.0)));
        assert_eq!(louder.target_lufs, -35.0);

        // Canonical user-delta still tracks through a held-content reference: the knob
        // at +6 dB raises the target +6 dB, and the downstream term is zeroed at BOTH
        // the store (observe) and the decide.
        let mut held = AssistantLoudness::new(MixStage::PostDsp);
        held.update_volume_context(volume_context(-30.0, -30.0, -41.0, 1));
        held.observe_content_period(&stereo_sine(0.08, (SAMPLE_RATE as usize) * 3));
        // A brief silence ends "currently audible" without expiry, so the next decision
        // uses HeldContent, not LiveContent.
        held.observe_content_period(&vec![
            0i16;
            (SAMPLE_RATE as usize) / 2 * (CHANNELS as usize)
        ]);
        prepare(&mut held, -41.0, None);
        let at_low = held.decide_gain(Some(&profile(-25.0, -30.0)));
        assert_eq!(at_low.reference_kind, ReferenceKind::HeldContent);

        held.update_volume_context(volume_context(-24.0, -30.0, -41.0, 2));
        held.observe_content_period(&vec![
            0i16;
            (SAMPLE_RATE as usize) / 2 * (CHANNELS as usize)
        ]);
        prepare(&mut held, -41.0, None);
        let at_high = held.decide_gain(Some(&profile(-25.0, -30.0)));
        assert_eq!(at_high.reference_kind, ReferenceKind::HeldContent);
        assert!(
            (at_high.target_lufs - at_low.target_lufs - 6.0).abs() < 0.01,
            "canonical +6 must move the held-content target +6: {} vs {}",
            at_high.target_lufs,
            at_low.target_lufs,
        );
    }

    #[test]
    fn post_dsp_and_pre_dsp_decide_differently_with_nonzero_downstream() {
        // Pre-DSP compensates for Camilla (+14 dB); post-DSP must not (-16 dB).
        let ctx = volume_context(-30.0, -30.0, -41.0, 1);
        let decide = |stage| {
            let mut loudness = AssistantLoudness::new(stage);
            prepare(&mut loudness, -41.0, Some(ctx));
            loudness
                .decide_gain(Some(&profile(-25.0, -30.0)))
                .final_gain_db
        };
        let pre = decide(MixStage::PreDsp);
        let post = decide(MixStage::PostDsp);
        assert_eq!(pre, 14.0);
        assert_eq!(post, -16.0);
        assert_ne!(pre, post);
    }

    #[test]
    fn gain_ramp_snaps_first_target_then_ramps_from_silence_on_unmute() {
        let mut ramp = GainRamp::new();
        ramp.retarget(0.0);
        assert_eq!(ramp.next_frame(), 1.0);

        // Unmute ramps up from zero even when the new target is the -60 dB floor.
        ramp.force_silent();
        ramp.retarget(MIN_TTS_GAIN_DB);
        let first = ramp.next_frame();
        assert!(first > 0.0);
        assert!(first < gain_db_to_linear(MIN_TTS_GAIN_DB));
        for _ in 1..LIVE_VOLUME_RAMP_FRAMES {
            ramp.next_frame();
        }
        assert!((ramp.current_linear() - gain_db_to_linear(MIN_TTS_GAIN_DB)).abs() < 1e-9);
    }

    /// The only pin on the keys inside `volume_context` and `held_content`: both
    /// daemons' committed contracts see those as `null`.
    #[test]
    fn assistant_loudness_renders_every_key_at_its_decimals() {
        let rendered = render_assistant_loudness(&TtsLoudnessSnapshot {
            content_short_lufs: Some(-18.04),
            content_anchor_lufs: Some(-19.0),
            decision: Some(AssistantGainDecision {
                calibrated: true,
                profile_confidence: 0.904,
                baseline_lufs: -41.0,
                target_lufs: -40.0,
                source_lufs: -25.0,
                source_peak_dbfs: -8.0,
                requested_gain_db: -15.0,
                peak_cap_gain_db: 5.0,
                final_gain_db: -14.96,
                clamp_reason: "target",
                reference_kind: ReferenceKind::QuietRoom,
                target_speaker_lufs: Some(-40.0),
                volume_context: None,
            }),
            volume_context: Some(VolumeContext {
                canonical_db: -30.3,
                downstream_db: -31.0,
                tts_envelope_lufs: -41.0,
                muted: false,
                stamp_boot_ns: 7,
            }),
            volume_context_rejected: 2,
            held_content: Some(HeldLoudnessReference {
                speaker_lufs: -20.0,
                canonical_db: -30.0,
            }),
        });
        assert_eq!(
            rendered,
            json!({
                "content_short_lufs": -18.0,
                "content_anchor_lufs": -19.0,
                "decision_seen": true,
                "calibrated": true,
                "profile_confidence": 0.9,
                "baseline_lufs": -41.0,
                "target_lufs": -40.0,
                "source_lufs": -25.0,
                "source_peak_dbfs": -8.0,
                "requested_gain_db": -15.0,
                "peak_cap_gain_db": 5.0,
                "final_gain_db": -15.0,
                "target_speaker_lufs": -40.0,
                "reference_kind": "quiet_room",
                "volume_context": {
                    "canonical_db": -30.3,
                    "downstream_db": -31.0,
                    "tts_envelope_lufs": -41.0,
                    "muted": false,
                    "stamp_boot_ns": 7,
                },
                "volume_context_rejected": 2,
                "held_content": {
                    "speaker_lufs": -20.0,
                    "canonical_db": -30.0,
                },
            })
        );
    }

    #[test]
    fn assistant_loudness_renders_every_non_finite_number_as_null() {
        let mut rendered = render_assistant_loudness(&TtsLoudnessSnapshot {
            content_short_lufs: Some(f32::NAN),
            content_anchor_lufs: Some(f32::INFINITY),
            volume_context: Some(VolumeContext {
                canonical_db: f32::NAN,
                downstream_db: f32::INFINITY,
                tts_envelope_lufs: f32::NEG_INFINITY,
                muted: false,
                stamp_boot_ns: 7,
            }),
            held_content: Some(HeldLoudnessReference {
                speaker_lufs: f32::NAN,
                canonical_db: f32::INFINITY,
            }),
            ..TtsLoudnessSnapshot::default()
        });
        assert_eq!(
            rendered["held_content"].take(),
            json!({ "speaker_lufs": null, "canonical_db": null })
        );
        assert_eq!(
            rendered["volume_context"].take(),
            json!({
                "canonical_db": null, "downstream_db": null, "tts_envelope_lufs": null,
                "muted": false, "stamp_boot_ns": 7,
            })
        );
        assert_eq!(
            rendered,
            render_assistant_loudness(&TtsLoudnessSnapshot::default())
        );
    }

    #[test]
    fn gain_converts_between_db_and_linear() {
        assert_eq!(linear_to_db(0.0), MIN_TTS_GAIN_DB);
        assert!((gain_db_to_linear(-6.0) - 0.5011872).abs() < 0.000001);
    }

    #[test]
    fn wide_gain_scales_and_saturates_at_the_i32_rails() {
        assert_eq!(apply_gain(10_000 << 16, 0.5), 5000 << 16);
        assert_eq!(apply_gain(i32::MAX, 2.0), i32::MAX);
        assert_eq!(apply_gain(i32::MIN, 2.0), i32::MIN);
        assert_eq!(apply_gain(0, 0.5), 0, "silence stays silent");
        assert_eq!(apply_gain(12_345, 1.0), 12_345, "unity is the identity");
    }

    #[test]
    fn wide_gain_carries_the_low_bits_f32_would_have_discarded() {
        let sample = i32::MAX - 3; // 0x7FFF_FFFC — needs all 31 significant bits
        assert_eq!(apply_gain(sample, 1.0), sample);
        let via_f32 = ((sample as f32) * 1.0f32).round() as i64;
        assert_ne!(
            via_f32, sample as i64,
            "f32 must be shown to lose the low bits, else this guard is vacuous"
        );
    }

    fn representative_sequence_decisions() -> Vec<AssistantGainDecision> {
        let mut loudness = AssistantLoudness::new(MixStage::PreDsp);
        let content = stereo_sine(0.08, (SAMPLE_RATE as usize) / 2);
        loudness.observe_content_period(&content);
        prepare(&mut loudness, -41.0, None);
        let first = loudness.decide_gain(Some(&profile(-25.0, -8.0)));
        loudness.clear_context();
        loudness.observe_content_period(&vec![0i16; content.len()]);
        let second = loudness.decide_gain(None);
        vec![first, second]
    }

    #[test]
    fn representative_gain_sequence_is_deterministic() {
        let first_path = representative_sequence_decisions();
        let second_path = representative_sequence_decisions();

        assert_eq!(first_path, second_path);
    }
}
