// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

//! The daemon's one off-thread log writer, `fanin-ring-log`. A SCHED_FIFO
//! thread hands its log events here instead of formatting or writing them.

use std::sync::atomic::Ordering;
use std::sync::mpsc::{Receiver, SyncSender};
use std::sync::Arc;

use jasper_tts_protocol::loudness::{AssistantGainDecision, SegmentKind};
use log::{info, warn};

use crate::lane_resampler::RefillEdge;
use crate::mixer::ring_output::{format_ring_stall_event, RingObservability, RingStallEvent};
use crate::tts::log_assistant_loudness_decision;

/// Bounded capacity of the `fanin-ring-log` channel (`RingOutput::stall_log`
/// and `TtsMixer`'s clone of the same sender). Sized for segment, flush and
/// starvation events alongside ring-stall edges during response bursts.
/// Overflow past this is drop-and-count, never a block (ADR-0254).
pub(crate) const FANIN_LOG_CHANNEL_CAPACITY: usize = 64;

/// Forward one event to an off-thread writer with `try_send`, calling
/// `note_dropped` instead of blocking the SCHED_FIFO work loop on the writer's
/// I/O. EVERY failure counts, `Disconnected` included: a writer thread that
/// returned early (its artifact would not open) leaves the gauge as the only
/// evidence, and a gauge reading 0 while 100% of events are lost is the wrong
/// answer. See ADR-0254.
///
/// `pub(crate)`: `tts.rs` sends [`FaninLogEvent`]s over the same shape from
/// the TTS mixer thread side (issue #4787).
pub(crate) fn send_drop_counted<T>(tx: &SyncSender<T>, event: T, note_dropped: impl FnOnce()) {
    if tx.try_send(event).is_err() {
        note_dropped();
    }
}

/// Everything this daemon's SCHED_FIFO mixer thread hands to `fanin-ring-log`
/// instead of formatting or writing itself (issue #4787). `RingOutput` and
/// `TtsMixer` share one sender and one writer thread.
#[derive(Debug, Clone, PartialEq)]
pub(crate) enum FaninLogEvent {
    RingStall(RingStallEvent),
    /// From `begin_segment_gain`, once per TTS segment start. `decision` is
    /// the SAME `Arc` `TtsMixer` keeps as `active_segment_decision` — sending
    /// it is an atomic refcount bump, not a clone of its `String` fields.
    AssistantLoudness {
        kind: SegmentKind,
        decision: Arc<AssistantGainDecision>,
    },
    /// From `drain_flushes`, once per batch of FLUSH_SYNC requests.
    TtsFlush {
        requests: usize,
        pending_frames: u64,
        flushed_frames: u64,
        segments: usize,
        max_audio_played_ms: u64,
    },
    TtsStarved {
        frames: u64,
        ms: u64,
        segment: u64,
        queued_frames_at_resume: u64,
    },
    /// A lane edge from the mixer thread; `label` is the lane's `INPUT_LANES` name.
    Lane {
        label: &'static str,
        event: LaneEvent,
    },
}

/// Mixer-thread lane edges: xruns, wake ramps, catch-up drops, USB direct
/// transitions and cushion refill.
#[derive(Debug, Clone, PartialEq)]
pub(crate) enum LaneEvent {
    Xrun {
        count: u64,
        suppressed: u64,
    },
    DirectXrun {
        count: u64,
        op: &'static str,
        suppressed: u64,
    },
    WakeRamp,
    Catchup {
        discarded_frames: u64,
        avail_frames: i64,
        target_frames: usize,
        events: u64,
        total_resync_frames: u64,
    },
    DirectAbsent {
        retry_periods: u64,
    },
    DirectZombieReopen {
        reopens: u64,
        zero_avail_periods: u64,
    },
    DirectCardGenerationReopen {
        card_gen_reopens: u64,
    },
    DirectReopened {
        buffer_frames: u32,
        opens: u64,
        retries: u64,
    },
    DirectDrainStats {
        drains: u64,
        mean_avail: f64,
        max_avail: u64,
        hist: [u64; 6],
    },
    DecayRefill(RefillEdge),
}

/// One lane's sender into `fanin-ring-log`. Drops count into the ring's
/// `stall_log_dropped` gauge, the one drop gauge for mixer-thread events.
pub(crate) struct LaneLog {
    pub(crate) label: &'static str,
    pub(crate) tx: SyncSender<FaninLogEvent>,
    /// Counts the events the channel refused in `stall_log_dropped`.
    pub(crate) ring: Arc<RingObservability>,
}

impl LaneLog {
    pub(crate) fn send(&self, event: LaneEvent) {
        let label = self.label;
        send_drop_counted(&self.tx, FaninLogEvent::Lane { label, event }, || {
            self.ring.stall_log_dropped.fetch_add(1, Ordering::Relaxed);
        });
    }
}

/// Drain `RingOutput::stall_log` off the SCHED_FIFO mixer thread: format and
/// log every [`FaninLogEvent`] the mixer or TTS thread hands off, so the
/// allocation in [`format_ring_stall_event`]/`log_assistant_loudness_decision`
/// and the synchronous write to journald's socket both happen here instead of
/// on the audio thread (issue #4787).
pub(crate) fn run_ring_stall_log_writer(receiver: Receiver<FaninLogEvent>, direct_device: String) {
    for event in receiver {
        match event {
            FaninLogEvent::RingStall(
                stall @ (RingStallEvent::Detected { .. } | RingStallEvent::Unrecovered { .. }),
            ) => {
                warn!("{}", format_ring_stall_event(&stall));
            }
            FaninLogEvent::RingStall(stall @ RingStallEvent::Cleared { .. }) => {
                info!("{}", format_ring_stall_event(&stall));
            }
            FaninLogEvent::AssistantLoudness { kind, decision } => {
                log_assistant_loudness_decision(kind, &decision);
            }
            FaninLogEvent::TtsFlush {
                requests,
                pending_frames,
                flushed_frames,
                segments,
                max_audio_played_ms,
            } => {
                info!(
                    "event=fanin.tts_flush requests={} pending_frames={} flushed_frames={} segments={} max_audio_played_ms={}",
                    requests, pending_frames, flushed_frames, segments, max_audio_played_ms,
                );
            }
            FaninLogEvent::TtsStarved {
                frames,
                ms,
                segment,
                queued_frames_at_resume,
            } => {
                warn!(
                    "event=fanin.tts_starved frames={} ms={} segment={} queued_frames_at_resume={}",
                    frames, ms, segment, queued_frames_at_resume,
                );
            }
            FaninLogEvent::Lane { label, event } => log_lane_event(label, &direct_device, event),
        }
    }
}

fn log_lane_event(label: &str, device: &str, event: LaneEvent) {
    match event {
        LaneEvent::Xrun { count, suppressed } => warn!(
            "event=fanin.xrun source=input label={} count={} suppressed={}",
            label, count, suppressed,
        ),
        LaneEvent::DirectXrun {
            count,
            op,
            suppressed,
        } => warn!(
            "event=fanin.xrun source=input label={} count={} op={} suppressed={} (usb_direct lane)",
            label, count, op, suppressed,
        ),
        LaneEvent::WakeRamp => info!("event=fanin.lane_wake_ramp label={}", label),
        LaneEvent::Catchup {
            discarded_frames,
            avail_frames,
            target_frames,
            events,
            total_resync_frames,
        } => warn!(
            "event=fanin.input.catchup label={} discarded_frames={} avail_frames={} \
             target_frames={} events={} total_resync_frames={} \
             (free-running lane drop-resync; not drop-free)",
            label, discarded_frames, avail_frames, target_frames, events, total_resync_frames,
        ),
        LaneEvent::DirectAbsent { retry_periods } => warn!(
            "event=fanin.usb_direct.absent device={} reason=runtime_loss (will retry ~every {} periods)",
            device, retry_periods,
        ),
        LaneEvent::DirectZombieReopen {
            reopens,
            zero_avail_periods,
        } => warn!(
            "event=fanin.usb_direct.reopen device={} reason=zombie_handle reopens={} (avail=0 for ~{} periods after frames flowed; gadget rebuilt underneath — closing + re-opening the capture)",
            device, reopens, zero_avail_periods,
        ),
        LaneEvent::DirectCardGenerationReopen { card_gen_reopens } => warn!(
            "event=fanin.usb_direct.reopen device={} reason=card_generation card_gen_reopens={} (snd_pcm_status reported the open handle dead — ENODEV/Disconnected — while avail_update still returned Ok(0); gadget function rebuilt with no frames flowed — closing + re-opening the capture)",
            device, card_gen_reopens,
        ),
        LaneEvent::DirectReopened {
            buffer_frames,
            opens,
            retries,
        } => info!(
            "event=fanin.usb_direct.present device={} buffer_frames={} opens={} retries={} (reopened)",
            device, buffer_frames, opens, retries,
        ),
        LaneEvent::DirectDrainStats {
            drains,
            mean_avail,
            max_avail,
            hist,
        } => info!(
            "event=fanin.direct.drain_stats device={} drains={} mean_avail={:.1} max_avail={} \
             hist=[{},{},{},{},{},{}] (frames; buckets [0,64,128,192,256,320,+))",
            device, drains, mean_avail, max_avail, hist[0], hist[1], hist[2], hist[3], hist[4], hist[5],
        ),
        LaneEvent::DecayRefill(RefillEdge::Enter { deficit_frames }) => info!(
            "event=fanin.decay_refill state=enter reason=not_l0 deficit_frames={}",
            deficit_frames,
        ),
        LaneEvent::DecayRefill(RefillEdge::Leave { periods }) => {
            info!("event=fanin.decay_refill state=leave periods={}", periods);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::AtomicU64;

    // ---- Bounded log channel (must never block the SCHED_FIFO work loop) ----

    #[test]
    fn send_drop_counted_counts_a_full_channel_and_a_gone_writer_alike() {
        // Nothing draining: the bound-2 channel fills on the first two sends,
        // so the third must drop-and-count rather than block this (the
        // calling) thread. Then the receiver goes, which is what a writer
        // thread that could not open its artifact leaves behind — every event
        // is lost from there on, and the gauge is the only place that shows it.
        let (tx, rx) = std::sync::mpsc::sync_channel::<u32>(2);
        let dropped = AtomicU64::new(0);
        let event = || 7u32;
        let bump = || {
            dropped.fetch_add(1, Ordering::Relaxed);
        };
        send_drop_counted(&tx, event(), bump);
        send_drop_counted(&tx, event(), bump);
        send_drop_counted(&tx, event(), bump);
        assert_eq!(dropped.load(Ordering::Relaxed), 1);

        drop(rx);
        send_drop_counted(&tx, event(), bump);
        assert_eq!(dropped.load(Ordering::Relaxed), 2);
    }

    #[test]
    fn lane_log_ships_its_label_and_counts_a_full_channel() {
        let (tx, rx) = std::sync::mpsc::sync_channel::<FaninLogEvent>(1);
        let log = LaneLog {
            label: "usbsink",
            tx,
            ring: Arc::new(RingObservability::default()),
        };
        log.send(LaneEvent::Xrun {
            count: 3,
            suppressed: 0,
        });
        log.send(LaneEvent::WakeRamp);
        assert_eq!(log.ring.stall_log_dropped.load(Ordering::Relaxed), 1);
        assert_eq!(
            rx.try_recv().unwrap(),
            FaninLogEvent::Lane {
                label: "usbsink",
                event: LaneEvent::Xrun {
                    count: 3,
                    suppressed: 0,
                },
            }
        );
    }
}
