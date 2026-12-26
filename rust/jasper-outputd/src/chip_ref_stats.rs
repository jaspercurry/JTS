// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

//! The chip-reference leg's counters and its STATUS blocks. The playout thread and the
//! writer thread mark them; neither may wait, so each lock is a `try_lock` there.

use std::collections::VecDeque;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::Mutex;

use jasper_daemon::json::{event_age_ms, round_to, NEVER_MS};
use jasper_pcm::SAMPLE_RATE;
use serde_json::{json, Value};

use crate::aec_clock::{verdict_reason_for, AecClockVerdict, SroEstimator, SroStatus};
use crate::config::CHIP_REF_SAMPLE_RATE;
use crate::state::{frames_to_ms, unpack_optional_u64, OPTIONAL_U64_NONE};

/// What one packet's write did.
#[derive(Debug, Clone, Copy, Default)]
pub struct ChipRefWrite {
    pub frames_written: u64,
    pub delay_frames: Option<u64>,
    pub reference_sequence: u64,
    pub underruns: u64,
    pub xruns: u64,
    pub recoveries: u64,
    pub write_failed: bool,
}

/// How many of the writer's most recent completed writes STATUS reports under
/// `reference_outputs.chip_ref_writer.recent_writes`.
///
/// The reader, `jasper-aec-init`, needs a RUN of per-write `snd_pcm_delay` readings to
/// resolve `SYS_DELAY = K - median(live queue)`. It cannot get that run by polling:
/// the state server is one thread that answers one command per connection. 256 entries
/// cover 0.68 s at one write per 128-frame period (375 writes/s), against a poll every
/// 0.25 s. A reader that falls further behind thins its window rather than corrupting
/// it.
pub const CHIP_REF_RECENT_WRITES: usize = 256;

/// One completed write. Raw observations only: `jasper-aec-init` owns every acceptance
/// rule over them.
#[derive(Debug, Clone, Copy)]
struct Observation {
    /// outputd uptime at write completion; published as an age.
    uptime_ms: u64,
    /// `snd_pcm_delay` read when this write returned.
    delay_frames: u64,
    /// Cumulative `frames_written` AFTER this write: strictly increasing, so it
    /// identifies the observation.
    frames_written: u64,
    /// The mix period this write carried.
    reference_sequence: u64,
}

pub struct ChipRefStats {
    queue_depth_periods: AtomicU64,
    queued_frames: AtomicU64,
    last_enqueued_sequence: AtomicU64,
    dropped_full_periods: AtomicU64,
    dropped_disconnected_periods: AtomicU64,
    dropped_unavailable_periods: AtomicU64,
    writer_active: AtomicBool,
    terminal_failure: AtomicBool,
    open_errors: AtomicU64,
    retries: AtomicU64,
    frames_written: AtomicU64,
    last_write_ms: AtomicU64,
    last_written_sequence: AtomicU64,
    snd_pcm_delay_frames: AtomicU64,
    snd_pcm_delay_sample_ms: AtomicU64,
    write_underruns: AtomicU64,
    write_xruns: AtomicU64,
    write_recoveries: AtomicU64,
    write_errors: AtomicU64,
    /// Oldest first. Holds its full capacity from the start: the writer thread is
    /// real-time and must not reach the allocator.
    recent_writes: Mutex<VecDeque<Observation>>,
    recent_writes_lock_skips: AtomicU64,
    pub(crate) sro_estimator: Mutex<SroEstimator>,
    sro_estimator_lock_skips: AtomicU64,
    /// `frames_written` at the last estimator feed.
    sro_last_fed_frames: AtomicU64,
}

fn add(counter: &AtomicU64, by: u64) {
    counter.fetch_add(by, Ordering::Relaxed);
}

fn subtract_saturating(value: &AtomicU64, delta: u64) {
    let _ = value.fetch_update(Ordering::Relaxed, Ordering::Relaxed, |current| {
        Some(current.saturating_sub(delta))
    });
}

impl ChipRefStats {
    pub(crate) fn new() -> Self {
        Self {
            queue_depth_periods: AtomicU64::new(0),
            queued_frames: AtomicU64::new(0),
            last_enqueued_sequence: AtomicU64::new(OPTIONAL_U64_NONE),
            dropped_full_periods: AtomicU64::new(0),
            dropped_disconnected_periods: AtomicU64::new(0),
            dropped_unavailable_periods: AtomicU64::new(0),
            writer_active: AtomicBool::new(false),
            terminal_failure: AtomicBool::new(false),
            open_errors: AtomicU64::new(0),
            retries: AtomicU64::new(0),
            frames_written: AtomicU64::new(0),
            last_write_ms: AtomicU64::new(NEVER_MS),
            last_written_sequence: AtomicU64::new(OPTIONAL_U64_NONE),
            snd_pcm_delay_frames: AtomicU64::new(OPTIONAL_U64_NONE),
            snd_pcm_delay_sample_ms: AtomicU64::new(NEVER_MS),
            write_underruns: AtomicU64::new(0),
            write_xruns: AtomicU64::new(0),
            write_recoveries: AtomicU64::new(0),
            write_errors: AtomicU64::new(0),
            recent_writes: Mutex::new(VecDeque::with_capacity(CHIP_REF_RECENT_WRITES)),
            recent_writes_lock_skips: AtomicU64::new(0),
            sro_estimator: Mutex::new(SroEstimator::new()),
            sro_estimator_lock_skips: AtomicU64::new(0),
            sro_last_fed_frames: AtomicU64::new(0),
        }
    }

    pub fn mark_queue_admitted(&self, frames: u64) {
        add(&self.queue_depth_periods, 1);
        add(&self.queued_frames, frames);
    }

    pub fn mark_enqueued(&self, reference_sequence: u64) {
        self.last_enqueued_sequence
            .store(reference_sequence, Ordering::Relaxed);
    }

    pub fn mark_dequeued(&self, frames: u64) {
        subtract_saturating(&self.queue_depth_periods, 1);
        subtract_saturating(&self.queued_frames, frames);
    }

    pub fn mark_dropped_full(&self) {
        add(&self.dropped_full_periods, 1);
    }

    pub fn mark_dropped_disconnected(&self) {
        add(&self.dropped_disconnected_periods, 1);
    }

    pub fn mark_dropped_unavailable(&self) {
        add(&self.dropped_unavailable_periods, 1);
    }

    pub fn mark_writer_active(&self, active: bool) {
        self.writer_active.store(active, Ordering::Relaxed);
        if active {
            self.terminal_failure.store(false, Ordering::Relaxed);
        }
    }

    pub fn mark_terminal_failure(&self) {
        self.writer_active.store(false, Ordering::Relaxed);
        self.terminal_failure.store(true, Ordering::Relaxed);
    }

    pub fn mark_open_error(&self) {
        self.writer_active.store(false, Ordering::Relaxed);
        add(&self.open_errors, 1);
    }

    pub fn mark_retry(&self) {
        add(&self.retries, 1);
    }

    /// `dac_written` and `dac_delay` are the DAC's own count and queue at this moment,
    /// the other half of the pair the drift estimate needs.
    pub(crate) fn mark_write(
        &self,
        write: ChipRefWrite,
        uptime_ms: u64,
        dac_written: u64,
        dac_delay: Option<u64>,
    ) {
        add(&self.write_underruns, write.underruns);
        add(&self.write_xruns, write.xruns);
        add(&self.write_recoveries, write.recoveries);
        add(&self.write_errors, u64::from(write.write_failed));
        if write.frames_written == 0 {
            return;
        }
        add(&self.frames_written, write.frames_written);
        let frames_written = self.frames_written.load(Ordering::Relaxed);
        self.last_write_ms.store(uptime_ms, Ordering::Relaxed);
        self.last_written_sequence
            .store(write.reference_sequence, Ordering::Relaxed);
        // A write without a delay reading carries no observation.
        let Some(delay_frames) = write.delay_frames else {
            return;
        };
        self.snd_pcm_delay_frames
            .store(delay_frames, Ordering::Relaxed);
        self.snd_pcm_delay_sample_ms
            .store(uptime_ms, Ordering::Relaxed);
        match self.recent_writes.try_lock() {
            Ok(mut writes) => {
                if writes.len() == CHIP_REF_RECENT_WRITES {
                    writes.pop_front();
                }
                writes.push_back(Observation {
                    uptime_ms,
                    delay_frames,
                    frames_written,
                    reference_sequence: write.reference_sequence,
                });
            }
            Err(_) => add(&self.recent_writes_lock_skips, 1),
        }
        let Some(dac_delay) = dac_delay else {
            return;
        };
        // Feed the estimator at the ~1 Hz its window is tuned for: faster feeds shrink
        // its slope baseline until `snd_pcm_delay` jitter swamps the ppm estimate. Only
        // the writer thread runs this gate, so it needs no compare-and-swap. A STATUS
        // read holding the estimator defers the sample to the next write.
        let last_fed = self.sro_last_fed_frames.load(Ordering::Relaxed);
        if frames_written.saturating_sub(last_fed) < u64::from(CHIP_REF_SAMPLE_RATE) {
            return;
        }
        match self.sro_estimator.try_lock() {
            Ok(mut estimator) => {
                self.sro_last_fed_frames
                    .store(frames_written, Ordering::Relaxed);
                estimator.update(
                    dac_written,
                    dac_delay,
                    frames_written,
                    delay_frames,
                    CHIP_REF_SAMPLE_RATE,
                );
            }
            Err(_) => add(&self.sro_estimator_lock_skips, 1),
        }
    }

    pub(crate) fn writer_active(&self) -> bool {
        self.writer_active.load(Ordering::Relaxed)
    }

    /// Updates skipped because the state thread held the lock: the recent-writes list,
    /// then the drift estimator.
    pub(crate) fn lock_skips(&self) -> (u64, u64) {
        (
            self.recent_writes_lock_skips.load(Ordering::Relaxed),
            self.sro_estimator_lock_skips.load(Ordering::Relaxed),
        )
    }

    /// `desired`: a chip-reference PCM is configured. `mix_sequence`: the newest period
    /// the DAC loop mixed.
    pub(crate) fn writer_json(&self, desired: bool, mix_sequence: u64, uptime_ms: u64) -> Value {
        let delay_frames = unpack_optional_u64(self.snd_pcm_delay_frames.load(Ordering::Relaxed));
        let last_written = unpack_optional_u64(self.last_written_sequence.load(Ordering::Relaxed));
        let active = self.writer_active();
        let open_errors = self.open_errors.load(Ordering::Relaxed);
        let write_errors = self.write_errors.load(Ordering::Relaxed);
        let status = if !desired {
            "disabled"
        } else if active {
            "active"
        } else if self.terminal_failure.load(Ordering::Relaxed) {
            "failed"
        } else if open_errors > 0 || write_errors > 0 {
            "degraded"
        } else {
            "connecting"
        };
        // Reserve before the lock: the writer skips an observation for as long as it is
        // held.
        let mut recent_writes = Vec::new();
        if desired {
            recent_writes.reserve(CHIP_REF_RECENT_WRITES);
            if let Ok(writes) = self.recent_writes.lock() {
                recent_writes.extend(writes.iter().copied());
            }
        }
        // Ages are relative to THIS snapshot, so the reader can place every observation
        // on its own clock from one read.
        let recent_writes: Vec<Value> = recent_writes
            .iter()
            .map(|write| {
                json!({
                    "frames_written": write.frames_written,
                    "snd_pcm_delay_frames": write.delay_frames,
                    "reference_sequence": write.reference_sequence,
                    "age_ms": uptime_ms.saturating_sub(write.uptime_ms),
                })
            })
            .collect();
        json!({
            "desired": desired,
            // AEC policy readers take `enabled` as the live writer verdict, not
            // as "a PCM name was configured".
            "enabled": active,
            "active": active,
            "status": status,
            "open_error_count": open_errors,
            "retry_count": self.retries,
            "queue_depth_periods": self.queue_depth_periods,
            "queued_frames": self.queued_frames,
            "frames_written": self.frames_written,
            "snd_pcm_delay_frames": delay_frames,
            "snd_pcm_delay_ms":
                delay_frames.map(|frames| frames_to_ms(frames, CHIP_REF_SAMPLE_RATE)),
            "snd_pcm_delay_sample_age_ms":
                event_age_ms(uptime_ms, self.snd_pcm_delay_sample_ms.load(Ordering::Relaxed)),
            "write_underrun_count": self.write_underruns,
            "write_xrun_count": self.write_xruns,
            "write_recovery_count": self.write_recoveries,
            "write_error_count": write_errors,
            "dropped_periods_due_to_full_queue": self.dropped_full_periods,
            "dropped_periods_due_to_disconnected_writer": self.dropped_disconnected_periods,
            "dropped_periods_while_unavailable": self.dropped_unavailable_periods,
            "last_write_age_ms":
                event_age_ms(uptime_ms, self.last_write_ms.load(Ordering::Relaxed)),
            "last_enqueued_reference_sequence":
                unpack_optional_u64(self.last_enqueued_sequence.load(Ordering::Relaxed)),
            "last_written_reference_sequence": last_written,
            "reference_sequence_lag":
                last_written.map(|written| mix_sequence.saturating_sub(written)),
            "recent_writes_capacity": CHIP_REF_RECENT_WRITES,
            "recent_writes": recent_writes,
        })
    }

    /// Passive chip-AEC clock drift: observe-only, no audio path reads it.
    pub(crate) fn aec_clock_json(&self, dac_delay: Option<u64>, dac_buffer_frames: u64) -> Value {
        // Copy out under the lock and build the text after it: the writer skips a sample
        // for as long as it is held.
        let (sro_ppm, status, verdict, poisoned) = match self.sro_estimator.lock() {
            Ok(est) => (est.sro_ppm(), est.status(), est.verdict(), false),
            Err(_) => (None, SroStatus::Untrusted, AecClockVerdict::Fallback, true),
        };
        let verdict_reason = if poisoned {
            "sro estimator lock poisoned".to_string()
        } else {
            verdict_reason_for(status, sro_ppm)
        };
        json!({
            "chip_ref_sro_ppm": sro_ppm.map(|ppm| round_to(ppm, 3)),
            "sro_estimator_status": status.as_str(),
            "verdict": verdict.as_str(),
            "verdict_reason": verdict_reason,
            "latency": {
                "dac_presentation_ms": dac_delay.map(|frames| frames_to_ms(frames, SAMPLE_RATE)),
                "playback_queue_ms": frames_to_ms(dac_buffer_frames, SAMPLE_RATE),
                "chip_ref_queue_ms": frames_to_ms(
                    self.queued_frames.load(Ordering::Relaxed),
                    CHIP_REF_SAMPLE_RATE,
                ),
            },
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const DAC_DELAY: Option<u64> = Some(1024);

    fn write(frames_written: u64) -> ChipRefWrite {
        ChipRefWrite {
            frames_written,
            delay_frames: Some(320),
            ..ChipRefWrite::default()
        }
    }

    /// The real-time writer never waits on a lock a STATUS read holds: it skips that
    /// update, counts it, and the next write feeds the estimator.
    #[test]
    fn a_held_status_lock_costs_the_writer_a_counted_skip_not_a_wait() {
        let stats = ChipRefStats::new();
        {
            let _writes = stats.recent_writes.lock().unwrap();
            let _estimator = stats.sro_estimator.lock().unwrap();
            stats.mark_write(write(16_000), 0, 48_000, DAC_DELAY);
        }
        assert_eq!(stats.lock_skips(), (1, 1));
        assert_eq!(stats.sro_last_fed_frames.load(Ordering::Relaxed), 0);

        stats.mark_write(write(1), 0, 48_003, DAC_DELAY);
        assert_eq!(stats.lock_skips(), (1, 1));
        assert_eq!(stats.sro_last_fed_frames.load(Ordering::Relaxed), 16_001);
    }

    #[test]
    fn the_queue_drains_and_the_lag_follows_the_mix() {
        let stats = ChipRefStats::new();
        stats.mark_queue_admitted(320);
        stats.mark_queue_admitted(320);
        stats.mark_dequeued(320);
        stats.mark_write(
            ChipRefWrite {
                reference_sequence: 10,
                ..write(320)
            },
            0,
            0,
            None,
        );
        stats.mark_dropped_unavailable();
        let writer = stats.writer_json(true, 12, 0);
        assert_eq!(writer["queue_depth_periods"], 1);
        assert_eq!(writer["queued_frames"], 320);
        assert_eq!(writer["reference_sequence_lag"], 2);
        assert_eq!(writer["dropped_periods_while_unavailable"], 1);
    }

    /// `jasper-aec-init` resolves SYS_DELAY from a run of per-write delay readings, and
    /// one STATUS read has to carry the run.
    #[test]
    fn status_reports_the_writers_recent_observations() {
        let stats = ChipRefStats::new();
        // The last write has no delay reading, so it is no observation.
        for (sequence, delay_frames) in [Some(400), Some(401), Some(402), None]
            .into_iter()
            .enumerate()
        {
            stats.mark_write(
                ChipRefWrite {
                    delay_frames,
                    reference_sequence: sequence as u64,
                    ..write(128)
                },
                1_000 + sequence as u64,
                0,
                None,
            );
        }
        let writer = stats.writer_json(true, 0, 1_010);
        let writes = writer["recent_writes"].as_array().unwrap();
        let column = |key: &str| -> Vec<u64> {
            writes
                .iter()
                .map(|write| write[key].as_u64().unwrap())
                .collect()
        };
        assert_eq!(column("frames_written"), [128, 256, 384]);
        assert_eq!(column("snd_pcm_delay_frames"), [400, 401, 402]);
        assert_eq!(column("reference_sequence"), [0, 1, 2]);
        assert_eq!(column("age_ms"), [10, 9, 8]);
        // The newest observation and the writer-level delay sample are the same write.
        assert_eq!(writer["snd_pcm_delay_sample_age_ms"], 8);
    }

    /// outputd runs under `mlockall`, and the writer thread is real-time.
    #[test]
    fn the_recent_writes_keep_the_newest_and_never_grow() {
        let stats = ChipRefStats::new();
        let capacity = stats.recent_writes.lock().unwrap().capacity();
        let total = CHIP_REF_RECENT_WRITES as u64 * 2 + 7;
        for _ in 0..total {
            stats.mark_write(write(1), 0, 0, None);
        }
        let writes = stats.recent_writes.lock().unwrap();
        assert_eq!(writes.capacity(), capacity);
        assert!(writes
            .iter()
            .map(|write| write.frames_written)
            .eq(total - CHIP_REF_RECENT_WRITES as u64 + 1..=total));
    }

    #[test]
    fn the_writer_status_tracks_recoverable_and_terminal_failures() {
        let stats = ChipRefStats::new();
        let writer_status = || stats.writer_json(true, 0, 0)["status"].take();
        assert_eq!(writer_status(), "connecting");

        stats.mark_write(
            ChipRefWrite {
                write_failed: true,
                ..ChipRefWrite::default()
            },
            0,
            0,
            None,
        );
        assert_eq!(writer_status(), "degraded");

        stats.mark_terminal_failure();
        assert_eq!(writer_status(), "failed");

        stats.mark_writer_active(true);
        assert_eq!(writer_status(), "active");
    }

    #[test]
    fn aec_clock_decimates_sub_interval_writes() {
        // Undecimated, 100 sub-interval feeds would be enough samples to lock.
        let stats = ChipRefStats::new();
        for step in 1..=100u64 {
            stats.mark_write(write(320), 0, step * 960, DAC_DELAY);
        }
        let clock = stats.aec_clock_json(None, 0);
        assert_eq!(clock["sro_estimator_status"], "observing");
    }
}
