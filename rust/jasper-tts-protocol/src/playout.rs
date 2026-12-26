// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

//! Assistant/cue playout ledger: the per-segment accounting behind the `FLUSH_SYNC`
//! barge-in acknowledgement (ADR-0115). It counts two points of the same frames:
//! "written", when [`crate::mixer::TtsMixer`] pops them into the program sum, and
//! "played".
//!
//! After the DSP (outputd) "played" is DAC-true: the written frames less those that the
//! DAC still holds.
//!
//! Before the DSP (fan-in) nothing reports how much is still on its way, so "played" is
//! "written". The pop is paced by the ring publish, which blocks while Ring A is full,
//! so the count is DAC-rate-paced. With no reader attached the publish free-runs at
//! nominal rate; `ring.clockless_paces` in STATUS is the tell. It OVER-reads true
//! playout by the depth of everything downstream:
//!
//! - Ring A, 4 slots × 128 frames = 512 frames ≈ 10.7 ms;
//! - one CamillaDSP chunk of 128 frames
//!   (`jasper.fanin.coupling.RING_CAMILLA_GEOMETRY`), 2.7 ms;
//! - Ring B, 2 slots = 256 frames ≈ 5.3 ms;
//! - outputd's DAC buffer, `DEFAULT_DAC_BUFFER_FRAMES` 3072 frames = 64 ms, the
//!   dominant term.
//!
//! ≈ 83 ms, plus the DAC's own hardware delay. That is the conservative direction for
//! truncation: slightly more "heard" than reality, so the assistant will not wrongly
//! repeat.

use std::collections::VecDeque;

use jasper_pcm::SAMPLE_RATE;

use crate::flush::FlushEvent;
use crate::SegmentKind;

/// Backstop against a flood of never-ended segments. A segment is pruned once it is
/// fully played AND ended, so the ledger typically holds one.
const MAX_SEGMENTS: usize = 1024;

#[derive(Debug)]
struct Segment {
    id: u64,
    provider_item_id: Option<String>,
    kind: SegmentKind,
    /// `queued_total` when this segment opened: its start position on the FIFO
    /// timeline.
    queue_start: u64,
    queued_frames: u64,
    ended: bool,
}

impl Segment {
    /// How many of its frames lie before `total` on the FIFO timeline.
    fn frames_before(&self, total: u64) -> u64 {
        total
            .saturating_sub(self.queue_start)
            .min(self.queued_frames)
    }
}

/// Three monotonic watermarks on one FIFO timeline: frames accepted onto the audio
/// queue, frames popped into the program, and frames played. A segment occupies
/// `[queue_start, queue_start + queued_frames)`.
#[derive(Default)]
pub struct PlayoutLedger {
    last_id: u64,
    queued_total: u64,
    written_total: u64,
    played_total: u64,
    /// Frames without assistant audio written since its last frame.
    silence_since_written: u64,
    segments: VecDeque<Segment>,
}

impl PlayoutLedger {
    /// Open a new segment, ending any still-open predecessor, so an implicit cue
    /// segment cannot strand the ledger.
    pub fn start_segment(&mut self, provider_item_id: Option<String>, kind: SegmentKind) {
        self.end_segment();
        self.last_id = self.last_id.wrapping_add(1);
        self.segments.push_back(Segment {
            id: self.last_id,
            provider_item_id,
            kind,
            queue_start: self.queued_total,
            queued_frames: 0,
            ended: false,
        });
        // The front is the closest-to-drained, so dropping it is the least lossy.
        if self.segments.len() > MAX_SEGMENTS {
            self.segments.pop_front();
        }
    }

    /// Call only for frames that actually enqueue, so the ledger total stays equal to
    /// the live queue depth. Opens an implicit Assistant segment for audio that came
    /// without a `SEGMENT_START`.
    pub fn note_queued(&mut self, frames: u64) {
        if frames == 0 {
            return;
        }
        if self.segments.back().is_none_or(|segment| segment.ended) {
            self.start_segment(None, SegmentKind::Assistant);
        }
        if let Some(segment) = self.segments.back_mut() {
            segment.queued_frames += frames;
        }
        self.queued_total += frames;
    }

    pub fn end_segment(&mut self) {
        if let Some(segment) = self.segments.back_mut() {
            segment.ended = true;
        }
    }

    /// One period went downstream: `frames` of assistant audio, then silence up to
    /// `period_frames`.
    pub fn note_written(&mut self, frames: u64, period_frames: u64) {
        self.written_total += frames;
        let silence = period_frames.saturating_sub(frames);
        self.silence_since_written = if frames > 0 {
            silence
        } else {
            self.silence_since_written.saturating_add(silence)
        };
    }

    /// Advance the played watermark: `delay_frames` of the output written so far are not
    /// played yet, the last-written first. A gap between two runs of audio inside the
    /// delay counts as audio, so the watermark can lag while that gap plays; it never
    /// leads and never goes back.
    pub fn advance_played(&mut self, delay_frames: u64) {
        let in_flight = delay_frames.saturating_sub(self.silence_since_written);
        let played = self.written_total.saturating_sub(in_flight);
        if played <= self.played_total {
            return;
        }
        self.played_total = played;
        while self
            .segments
            .front()
            .is_some_and(|s| s.ended && played >= s.queue_start + s.queued_frames)
        {
            self.segments.pop_front();
        }
    }

    /// Report every live segment and reset. The caller clears the audio queue with it,
    /// so both stay consistent.
    pub fn flush(&mut self) -> Vec<FlushEvent> {
        // `drain` MOVES each segment's `provider_item_id` instead of cloning it: this
        // runs on a SCHED_FIFO audio thread.
        let events = self
            .segments
            .drain(..)
            .map(|segment| {
                let written_frames = segment.frames_before(self.written_total);
                FlushEvent {
                    segment: segment.id,
                    kind: segment.kind,
                    queued_frames: segment.queued_frames,
                    written_frames,
                    drained_frames: segment.frames_before(self.played_total),
                    flushed_frames: segment.queued_frames - written_frames,
                    provider_item_id: segment.provider_item_id,
                }
            })
            .collect();
        self.queued_total = 0;
        self.written_total = 0;
        self.played_total = 0;
        events
    }
}

/// Saturating, so a degenerate frame count can never panic.
pub(crate) fn frames_to_ms(frames: u64) -> u64 {
    frames.saturating_mul(1000) / u64::from(SAMPLE_RATE)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn ledger_with(segments: &[(&str, u64)]) -> PlayoutLedger {
        let mut ledger = PlayoutLedger::default();
        for (id, frames) in segments {
            ledger.start_segment(Some(id.to_string()), SegmentKind::Assistant);
            ledger.note_queued(*frames);
        }
        ledger
    }

    /// Write `frames` in one full period, with `delay` frames of output still to play.
    fn write(ledger: &mut PlayoutLedger, frames: u64, delay: u64) {
        ledger.note_written(frames, frames);
        ledger.advance_played(delay);
    }

    fn event(ledger: &mut PlayoutLedger) -> FlushEvent {
        let mut events = ledger.flush();
        assert_eq!(events.len(), 1);
        events.remove(0)
    }

    #[test]
    fn flush_reports_played_and_unheard_frames_mid_segment() {
        let mut ledger = ledger_with(&[("item-1", 48_000)]);
        write(&mut ledger, 14_400, 0);

        let e = event(&mut ledger);
        assert_eq!(e.provider_item_id.as_deref(), Some("item-1"));
        assert_eq!(e.queued_frames, 48_000);
        assert_eq!(e.written_frames, 14_400);
        assert_eq!(e.drained_frames, 14_400);
        assert_eq!(e.flushed_frames, 33_600);
    }

    #[test]
    fn frames_that_the_dac_still_holds_are_written_but_not_played() {
        let mut ledger = ledger_with(&[("cut", 9_600)]);
        write(&mut ledger, 4_800, 3_072);
        let e = event(&mut ledger);
        assert_eq!((e.written_frames, e.drained_frames), (4_800, 1_728));
        assert_eq!(e.flushed_frames, 4_800);

        // The last reply's tail plays out while the DAC is fed silence.
        let mut ledger = ledger_with(&[("tail", 4_800)]);
        ledger.end_segment();
        write(&mut ledger, 4_800, 3_072);
        ledger.note_written(0, 3_071);
        ledger.advance_played(3_072);
        assert_eq!(ledger.segments.len(), 1);
        // A longer delay reading never takes back what has played.
        ledger.advance_played(9_600);
        assert_eq!(ledger.played_total, 4_799);
        ledger.note_written(0, 1);
        ledger.advance_played(3_072);
        assert_eq!(ledger.segments.len(), 0);
    }

    #[test]
    fn flush_resets_watermarks_for_next_batch() {
        let mut ledger = ledger_with(&[("a", 9_600)]);
        write(&mut ledger, 4_800, 0);
        ledger.flush();

        // Accounted from zero, not from the prior batch's frame positions.
        ledger.start_segment(None, SegmentKind::Assistant);
        ledger.note_queued(9_600);
        write(&mut ledger, 2_400, 0);
        assert_eq!(event(&mut ledger).drained_frames, 2_400);
    }

    #[test]
    fn implicit_segment_opens_for_legacy_cue_audio_without_segment_start() {
        let mut ledger = PlayoutLedger::default();
        ledger.note_queued(2_400);
        let e = event(&mut ledger);
        assert_eq!(e.provider_item_id, None);
        assert_eq!(e.kind, SegmentKind::Assistant);
        assert_eq!(e.flushed_frames, 2_400);
    }

    #[test]
    fn multiple_segments_attribute_played_frames_in_order() {
        let mut ledger = ledger_with(&[("first", 4_800), ("second", 4_800)]);
        write(&mut ledger, 7_200, 0);

        let e = event(&mut ledger);
        assert_eq!(e.provider_item_id.as_deref(), Some("second"));
        assert_eq!(e.drained_frames, 2_400);
        assert_eq!(e.flushed_frames, 2_400);
    }

    #[test]
    fn fully_played_ended_segment_is_pruned_without_a_flush() {
        // A normal turn never flushes, so pruning is what empties the ledger.
        let mut ledger = ledger_with(&[("done", 4_800)]);
        ledger.end_segment();
        write(&mut ledger, 4_800, 0);
        assert_eq!(ledger.segments.len(), 0);

        // More audio may still arrive for an open segment, so it is retained.
        ledger.start_segment(None, SegmentKind::Assistant);
        ledger.note_queued(4_800);
        write(&mut ledger, 4_800, 0);
        assert_eq!(ledger.segments.len(), 1);
    }

    #[test]
    fn pathological_segment_flood_is_capped_by_dropping_oldest() {
        let mut ledger = PlayoutLedger::default();
        let extra = 3u64;
        let last = MAX_SEGMENTS as u64 + extra;
        for _ in 0..last {
            ledger.start_segment(None, SegmentKind::Assistant);
        }

        let events = ledger.flush();
        assert_eq!(events.len(), MAX_SEGMENTS);
        assert_eq!(events.first().unwrap().segment, extra + 1);
        assert_eq!(events.last().unwrap().segment, last);
    }

    #[test]
    fn flush_of_empty_ledger_is_empty() {
        assert!(PlayoutLedger::default().flush().is_empty());
    }

    #[test]
    fn frames_to_ms_matches_sample_rate() {
        assert_eq!(frames_to_ms(48_000), 1000);
        assert_eq!(frames_to_ms(24_000), 500);
        assert_eq!(frames_to_ms(0), 0);
    }
}
