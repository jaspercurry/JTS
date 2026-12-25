// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

//! The assistant-audio render engine `OutputCore` runs each period: gain ramp,
//! mute, and the playout facts of a drained segment.

use std::collections::VecDeque;
use std::sync::Arc;

use crate::ledger::SegmentId;
use jasper_pcm::ProgramSample;
use jasper_tts_protocol::loudness::{
    apply_gain, gain_db_to_linear, sanitize_tts_gain_db, AssistantGainDecision, AssistantLoudness,
    GainRamp, MIN_TTS_GAIN_DB,
};
use jasper_tts_protocol::VolumeContext;

/// What completes a segment's learned quiet-room reference: the decision, the linear
/// gain of its last frame (after any live re-gain), and the volume context at that
/// frame.
#[derive(Debug, Clone)]
pub struct SegmentPlayback {
    pub decision: Arc<AssistantGainDecision>,
    pub last_gain_linear: f32,
    pub context: VolumeContext,
}

/// An assistant segment that drained this period. `playback` is `None` when it must NOT
/// train the reference: it was muted at some point, or had no volume context.
/// `OutputCore` pairs this with SEGMENT_END before committing.
#[derive(Debug, Clone)]
pub struct DrainedPlayback {
    pub id: SegmentId,
    pub playback: Option<SegmentPlayback>,
}

/// The assistant playout source. Gain is resolved PER PERIOD, as fan-in's `mix_period`
/// does, so a grouped follower's replies track volume and mute like a solo speaker's.
pub struct AssistantSource {
    segments: VecDeque<AssistantSegment>,
    channels: usize,
    /// One ramp across segment boundaries: a mid-turn volume change glides, and unmute
    /// always ramps from silence.
    gain_ramp: GainRamp,
}

struct AssistantSegment {
    id: SegmentId,
    samples: Vec<ProgramSample>,
    cursor_samples: usize,
    /// Loudness-decided gain, before any live adjustment.
    base_gain_db: f32,
    peak_cap_gain_db: f32,
    /// A hard per-frame ceiling for hearing/clip safety: a ramp can never overshoot it.
    peak_cap_linear: f32,
    /// `None` means no live tracking.
    decision: Option<Arc<AssistantGainDecision>>,
    /// True only for Assistant segments; cues and chirps never train the reference.
    reference_eligible: bool,
    /// Of the last rendered frame; the reference is computed from it.
    last_gain_linear: f32,
    /// At the last rendered frame; no reference is learned without one.
    last_context: Option<VolumeContext>,
    /// Any muted frame: a silenced reply must never train loudness.
    disqualified: bool,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct SegmentWrite {
    pub id: SegmentId,
    pub frames: u64,
}

impl AssistantSource {
    pub fn new(channels: usize) -> Self {
        // PANIC-AUDITED: channels is the daemon's own CHANNELS constant at every real call site
        assert!(channels > 0, "channels must be > 0");
        Self {
            segments: VecDeque::new(),
            channels,
            gain_ramp: GainRamp::new(),
        }
    }

    pub fn enqueue_segment(
        &mut self,
        id: SegmentId,
        samples: Vec<ProgramSample>,
        base_gain_db: f32,
        peak_cap_gain_db: f32,
        decision: Option<Arc<AssistantGainDecision>>,
        reference_eligible: bool,
    ) {
        self.segments.push_back(AssistantSegment {
            id,
            samples,
            cursor_samples: 0,
            base_gain_db,
            peak_cap_gain_db,
            peak_cap_linear: gain_db_to_linear(peak_cap_gain_db),
            decision,
            reference_eligible,
            last_gain_linear: 0.0,
            last_context: None,
            disqualified: false,
        });
    }

    /// Render one period of gained assistant audio into `out`. Gain is applied BEFORE
    /// the caller mixes in the content, so the DAC and the AEC reference carry the same
    /// speech. The volume context is drained before this call, so `muted` and the live
    /// residual are constant across the period; only the ramp advances per frame.
    pub fn read_period_into(
        &mut self,
        out: &mut [ProgramSample],
        writes: &mut Vec<SegmentWrite>,
        loudness: &AssistantLoudness,
        drained: &mut Vec<DrainedPlayback>,
    ) {
        out.fill(0);
        writes.clear();
        let channels = self.channels;
        let period_context = loudness.current_volume_context();
        let muted = period_context.is_none_or(|context| context.muted);

        let mut current_write: Option<SegmentWrite> = None;
        for frame in out.chunks_exact_mut(channels) {
            // Segments are popped as their last frame renders, so a finished front here
            // is defensive.
            let (target_gain_db, peak_cap_linear, seg_id) = loop {
                let Some(front) = self.segments.front() else {
                    if let Some(write) = current_write.take() {
                        writes.push(write);
                    }
                    return; // no more audio: the rest of `out` stays silent
                };
                if front.cursor_samples >= front.samples.len() {
                    self.segments.pop_front();
                    if let Some(write) = current_write.take() {
                        writes.push(write);
                    }
                    continue;
                }
                // Post-DSP, `live_gain_delta_db` zeroes the downstream term, so a
                // volume change is carried IN FULL here.
                let residual = front
                    .decision
                    .as_deref()
                    .map_or(0.0, |decision| loudness.live_gain_delta_db(decision));
                let target = sanitize_tts_gain_db(
                    (front.base_gain_db + residual).min(front.peak_cap_gain_db),
                )
                .max(MIN_TTS_GAIN_DB);
                break (target, front.peak_cap_linear, front.id);
            };

            // Clamped to the ceiling every frame, so attenuation takes effect
            // immediately.
            let gain = if muted {
                self.gain_ramp.force_silent();
                0.0
            } else {
                self.gain_ramp.retarget(target_gain_db);
                self.gain_ramp.next_frame().min(peak_cap_linear)
            };

            let finished = {
                let Some(front) = self.segments.front_mut() else {
                    if let Some(write) = current_write.take() {
                        writes.push(write);
                    }
                    return;
                };
                for (channel, slot) in frame.iter_mut().enumerate() {
                    *slot = apply_gain(front.samples[front.cursor_samples + channel], gain);
                }
                front.cursor_samples += channels;
                if front.reference_eligible {
                    if muted {
                        front.disqualified = true;
                    } else {
                        front.last_gain_linear = gain;
                    }
                    front.last_context = period_context;
                }
                front.cursor_samples >= front.samples.len()
            };
            if finished {
                self.finalize_front_completion(drained);
            }

            match current_write.as_mut() {
                Some(write) if write.id == seg_id => write.frames += 1,
                _ => {
                    if let Some(write) = current_write.take() {
                        writes.push(write);
                    }
                    current_write = Some(SegmentWrite {
                        id: seg_id,
                        frames: 1,
                    });
                }
            }
        }
        if let Some(write) = current_write.take() {
            writes.push(write);
        }
    }

    fn finalize_front_completion(&mut self, drained: &mut Vec<DrainedPlayback>) {
        let Some(front) = self.segments.pop_front() else {
            return;
        };
        if !front.reference_eligible {
            return;
        }
        let playback = match (front.decision, front.last_context, front.disqualified) {
            (Some(decision), Some(context), false) => Some(SegmentPlayback {
                decision,
                last_gain_linear: front.last_gain_linear,
                context,
            }),
            _ => None,
        };
        drained.push(DrainedPlayback {
            id: front.id,
            playback,
        });
    }

    pub fn flush(&mut self) {
        self.segments.clear();
        // The first reply after a barge-in snaps to its decided gain instead of gliding
        // from the flushed segment's level.
        self.gain_ramp = GainRamp::new();
    }

    pub fn pending_frames(&self) -> u64 {
        self.segments
            .iter()
            .map(|segment| {
                let remaining_samples = segment.samples.len() - segment.cursor_samples;
                (remaining_samples / self.channels) as u64
            })
            .sum()
    }
}
