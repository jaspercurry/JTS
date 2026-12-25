//! Fan-in assistant/cue playout ledger: the per-segment accounting behind the
//! `FLUSH_SYNC` barge-in acknowledgement. In the solo topology TTS is mixed here,
//! before CamillaDSP, and `jasper-outputd` sees only the summed program, so the ledger
//! has to live here.
//!
//! ## What "played" means
//!
//! A frame counts as "played" the instant [`crate::tts::TtsMixer::mix_period`] pops it
//! into the program sum bound for Ring A. That pop is paced by the ring publish, which
//! blocks while Ring A is full, so the count is DAC-rate-paced, NOT a queued-frame
//! estimate. With no reader attached the publish free-runs on `PeriodPacer` at nominal
//! rate instead; `ring.clockless_paces` in STATUS is the tell.
//!
//! It OVER-reads true acoustic playout by the depth of everything downstream of the
//! commit:
//!
//! - Ring A, 4 slots × [`crate::config::RING_SLOT_FRAMES`] = 512 frames ≈ 10.7 ms;
//! - one CamillaDSP chunk of 128 frames
//!   (`jasper.fanin.coupling.RING_CAMILLA_GEOMETRY`), 2.7 ms;
//! - Ring B, 2 slots = 256 frames ≈ 5.3 ms;
//! - outputd's DAC buffer, `DEFAULT_DAC_BUFFER_FRAMES` 3072 frames = 64 ms, the
//!   dominant term.
//!
//! ≈ 83 ms, plus the DAC's own hardware delay. That is the conservative direction for
//! truncation: slightly more "heard" than reality, so the assistant will not wrongly
//! repeat.
//!
//! The emitted events mirror `jasper-outputd`'s `PlayoutEvent` JSON, so the FLUSH_SYNC
//! ack is the same shape whichever daemon owns playout.

use std::collections::VecDeque;

use jasper_tts_protocol::SegmentKind;

/// Backstop against a flood of never-ended segments. A segment is pruned once it is
/// fully played AND ended, so the ledger typically holds one.
const MAX_SEGMENTS: usize = 1024;

/// One flushed assistant/cue segment in the `FLUSH_SYNC` ack's `events` array.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PlayoutEvent {
    pub local_segment_id: u64,
    pub provider_item_id: Option<String>,
    pub kind: SegmentKind,
    pub queued_frames: u64,
    /// Frames committed downstream at the mix point.
    pub played_frames: u64,
    /// Queued frames dropped by the flush, never heard.
    pub flushed_frames: u64,
    pub audio_played_ms: u64,
}

#[derive(Debug)]
struct Segment {
    local_segment_id: u64,
    provider_item_id: Option<String>,
    kind: SegmentKind,
    /// `queued_total` when this segment opened: its start position on the FIFO
    /// timeline.
    queue_start: u64,
    queued_frames: u64,
    ended: bool,
}

impl Segment {
    fn played(&self, played_total: u64) -> u64 {
        played_total
            .saturating_sub(self.queue_start)
            .min(self.queued_frames)
    }

    fn fully_played(&self, played_total: u64) -> bool {
        played_total >= self.queue_start.saturating_add(self.queued_frames)
    }
}

/// Per-segment playout accounting for the solo fan-in TTS path.
///
/// Two monotonic watermarks on one FIFO timeline: `queued_total` (frames accepted onto
/// the audio queue) and `played_total` (frames popped into the program). A segment
/// occupies `[queue_start, queue_start + queued_frames)`.
pub struct PlayoutLedger {
    sample_rate: u32,
    next_id: u64,
    queued_total: u64,
    played_total: u64,
    segments: VecDeque<Segment>,
}

impl PlayoutLedger {
    pub fn new(sample_rate: u32) -> Self {
        // PANIC-AUDITED: sample_rate is the daemon's fixed SAMPLE_RATE constant at every call site
        assert!(sample_rate > 0, "sample rate must be > 0");
        Self {
            sample_rate,
            next_id: 1,
            queued_total: 0,
            played_total: 0,
            segments: VecDeque::new(),
        }
    }

    /// Open a new segment, ending any still-open predecessor, so an implicit cue
    /// segment cannot strand the ledger.
    pub fn start_segment(&mut self, provider_item_id: Option<String>, kind: SegmentKind) {
        self.end_open_segment();
        let id = self.next_id;
        self.next_id = self.next_id.wrapping_add(1);
        self.segments.push_back(Segment {
            local_segment_id: id,
            provider_item_id,
            kind,
            queue_start: self.queued_total,
            queued_frames: 0,
            ended: false,
        });
        self.enforce_cap();
    }

    /// Call only for frames that actually enqueue, so the ledger total stays equal to
    /// the live queue depth. Opens an implicit Assistant segment for audio that came
    /// without a `SEGMENT_START`.
    pub fn note_queued(&mut self, frames: u64) {
        if frames == 0 {
            return;
        }
        if self.open_segment_mut().is_none() {
            self.start_segment(None, SegmentKind::Assistant);
        }
        if let Some(seg) = self.open_segment_mut() {
            seg.queued_frames = seg.queued_frames.saturating_add(frames);
        }
        self.queued_total = self.queued_total.saturating_add(frames);
    }

    pub fn end_segment(&mut self) {
        self.end_open_segment();
    }

    /// Advance the mix-commit watermark, then prune.
    pub fn advance_played(&mut self, frames: u64) {
        if frames == 0 {
            return;
        }
        self.played_total = self
            .played_total
            .saturating_add(frames)
            .min(self.queued_total);
        self.prune_terminal();
    }

    /// Report every live segment and reset. The caller clears the audio queue with it,
    /// so both stay consistent.
    pub fn flush(&mut self) -> Vec<PlayoutEvent> {
        let played_total = self.played_total;
        let sample_rate = self.sample_rate;
        // `drain` MOVES each segment's `provider_item_id` instead of cloning it: this
        // runs on the SCHED_FIFO mixer thread.
        let events = self
            .segments
            .drain(..)
            .map(|seg| {
                let played = seg.played(played_total);
                PlayoutEvent {
                    local_segment_id: seg.local_segment_id,
                    provider_item_id: seg.provider_item_id,
                    kind: seg.kind,
                    queued_frames: seg.queued_frames,
                    played_frames: played,
                    flushed_frames: seg.queued_frames.saturating_sub(played),
                    audio_played_ms: frames_to_ms(played, sample_rate),
                }
            })
            .collect();
        self.queued_total = 0;
        self.played_total = 0;
        events
    }

    fn open_segment_mut(&mut self) -> Option<&mut Segment> {
        match self.segments.back_mut() {
            Some(seg) if !seg.ended => Some(seg),
            _ => None,
        }
    }

    fn end_open_segment(&mut self) {
        if let Some(seg) = self.segments.back_mut() {
            seg.ended = true;
        }
    }

    fn prune_terminal(&mut self) {
        let played_total = self.played_total;
        while let Some(front) = self.segments.front() {
            if front.ended && front.fully_played(played_total) {
                self.segments.pop_front();
            } else {
                break;
            }
        }
    }

    fn enforce_cap(&mut self) {
        // The front is the closest-to-drained, so dropping it is the least lossy.
        while self.segments.len() > MAX_SEGMENTS {
            self.segments.pop_front();
        }
    }

    #[cfg(test)]
    fn segment_count(&self) -> usize {
        self.segments.len()
    }
}

/// Saturating, so a degenerate frame count can never panic.
pub(crate) fn frames_to_ms(frames: u64, sample_rate: u32) -> u64 {
    frames.saturating_mul(1000) / (sample_rate as u64)
}

#[cfg(test)]
mod tests {
    use super::*;

    const RATE: u32 = 48_000;

    fn item(id: &str) -> Option<String> {
        Some(id.to_string())
    }

    #[test]
    fn flush_reports_played_and_unheard_frames_mid_segment() {
        let mut ledger = PlayoutLedger::new(RATE);
        ledger.start_segment(item("item-1"), SegmentKind::Assistant);
        ledger.note_queued(48_000); // 1000 ms
        ledger.advance_played(14_400); // 300 ms

        let events = ledger.flush();

        assert_eq!(events.len(), 1);
        let e = &events[0];
        assert_eq!(e.provider_item_id.as_deref(), Some("item-1"));
        assert_eq!(e.queued_frames, 48_000);
        assert_eq!(e.played_frames, 14_400);
        assert_eq!(e.flushed_frames, 33_600);
        assert_eq!(e.audio_played_ms, 300);
    }

    #[test]
    fn flush_resets_watermarks_for_next_batch() {
        let mut ledger = PlayoutLedger::new(RATE);
        ledger.start_segment(item("a"), SegmentKind::Assistant);
        ledger.note_queued(9_600);
        ledger.advance_played(4_800);
        let _ = ledger.flush();

        // Accounted from zero, not from the prior batch's frame positions.
        ledger.start_segment(item("b"), SegmentKind::Assistant);
        ledger.note_queued(9_600);
        ledger.advance_played(2_400); // 50 ms
        let events = ledger.flush();
        assert_eq!(events.len(), 1);
        assert_eq!(events[0].played_frames, 2_400);
        assert_eq!(events[0].audio_played_ms, 50);
    }

    #[test]
    fn played_is_capped_at_queued_even_if_mixer_overshoots() {
        let mut ledger = PlayoutLedger::new(RATE);
        ledger.start_segment(None, SegmentKind::Cue);
        ledger.note_queued(4_800);
        ledger.advance_played(9_600);

        let events = ledger.flush();
        assert_eq!(events[0].played_frames, 4_800);
        assert_eq!(events[0].flushed_frames, 0);
        assert_eq!(events[0].audio_played_ms, 100);
    }

    #[test]
    fn implicit_segment_opens_for_legacy_cue_audio_without_segment_start() {
        let mut ledger = PlayoutLedger::new(RATE);
        ledger.note_queued(2_400);
        let events = ledger.flush();
        assert_eq!(events.len(), 1);
        assert_eq!(events[0].provider_item_id, None);
        assert_eq!(events[0].kind, SegmentKind::Assistant);
        assert_eq!(events[0].flushed_frames, 2_400);
    }

    #[test]
    fn multiple_segments_attribute_played_frames_in_order() {
        let mut ledger = PlayoutLedger::new(RATE);
        ledger.start_segment(item("first"), SegmentKind::Assistant);
        ledger.note_queued(4_800); // [0, 4800)
        ledger.end_segment();
        ledger.start_segment(item("second"), SegmentKind::Assistant);
        ledger.note_queued(4_800); // [4800, 9600)

        ledger.advance_played(7_200);

        let events = ledger.flush();
        assert_eq!(events.len(), 1);
        assert_eq!(events[0].provider_item_id.as_deref(), Some("second"));
        assert_eq!(events[0].played_frames, 2_400);
        assert_eq!(events[0].flushed_frames, 2_400);
    }

    #[test]
    fn fully_played_ended_segment_is_pruned_without_a_flush() {
        // A normal turn never flushes, so pruning is what empties the ledger.
        let mut ledger = PlayoutLedger::new(RATE);
        ledger.start_segment(item("done"), SegmentKind::Assistant);
        ledger.note_queued(4_800);
        ledger.end_segment();
        ledger.advance_played(4_800);
        assert_eq!(ledger.segment_count(), 0);

        // More audio may still arrive for an open segment, so it is retained.
        ledger.start_segment(item("open"), SegmentKind::Assistant);
        ledger.note_queued(4_800);
        ledger.advance_played(4_800);
        assert_eq!(ledger.segment_count(), 1);
    }

    #[test]
    fn pathological_segment_flood_is_capped_by_dropping_oldest() {
        let mut ledger = PlayoutLedger::new(RATE);
        let extra = 3usize;

        for n in 0..(MAX_SEGMENTS + extra) {
            ledger.start_segment(Some(format!("item-{n}")), SegmentKind::Assistant);
        }

        assert_eq!(ledger.segment_count(), MAX_SEGMENTS);
        let events = ledger.flush();
        assert_eq!(events.len(), MAX_SEGMENTS);
        assert_eq!(events.first().unwrap().local_segment_id, (extra + 1) as u64);
        assert_eq!(
            events.first().unwrap().provider_item_id.as_deref(),
            Some("item-3"),
        );
        assert_eq!(
            events.last().unwrap().local_segment_id,
            (MAX_SEGMENTS + extra) as u64,
        );
    }

    #[test]
    fn flush_of_empty_ledger_is_empty() {
        let mut ledger = PlayoutLedger::new(RATE);
        assert!(ledger.flush().is_empty());
    }

    #[test]
    fn frames_to_ms_matches_sample_rate() {
        assert_eq!(frames_to_ms(48_000, 48_000), 1000);
        assert_eq!(frames_to_ms(24_000, 48_000), 500);
        assert_eq!(frames_to_ms(0, 48_000), 0);
    }
}
