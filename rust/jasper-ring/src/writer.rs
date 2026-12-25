// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

//! The production Rust ring **writer** ([`RingWriter`]), which `jasper-fanin` uses on
//! Ring A; CamillaDSP reads that ring through the `jts_ring` ALSA ioplug's capture
//! direction. The header and the publish discipline are the ones the [`crate`] module
//! doc states.
//!
//! Per [`RingWriter::publish_bytes`] on a full ring:
//!
//! - **Live reader:** back-pressure. Clamped nanosleep (`min(period/4, 2 ms)`),
//!   re-checked up to [`MAX_FULL_WAIT_TICKS`] times, then
//!   [`PublishOutcome::DroppedStuck`].
//! - **Dead reader:** free-run, dropping the OLDEST slot
//!   ([`PublishOutcome::DroppedNoReader`]).
//! - **Stuck reader:** one that keeps stamping its heartbeat but never advances
//!   `read_seq` (CamillaDSP wedged in Prepared, polling without `readi`). The bounded
//!   wait would run fan-in at ~1/9 real time and back-pressure the input lanes. So once
//!   `read_seq` has not advanced for [`STUCK_READER_GRACE_NS`], the writer free-runs
//!   without waiting ([`PublishOutcome::DroppedStuckDemoted`]).
//!
//! The demotion is derived, not latched: the age resets the instant the reader advances
//! `read_seq`, and the writer's own drop-oldest stores never count (see
//! [`RingWriter::note_reader_progress`]). A DAC-paced reader that back-pressures a full
//! ring still advances every period, so it never crosses the grace. The torn-slot race
//! is the one the crate module doc describes for a resuming stale reader.

use std::io;
use std::sync::atomic::Ordering;

use crate::layout::{self, Geometry};
use crate::{monotonic_ns, RingMapping, RingRole, WRITER_LIVENESS_TIMEOUT_NS};

/// Full-ring wait ticks before a live-reader publish gives up and drops: ~21 ms with a
/// 128-frame slot at 48 kHz (~0.667 ms tick), ~64 ms at the 2 ms tick clamp. The C
/// writer's `JTS_RING_MAX_FULL_WAIT_TICKS` is the same.
pub const MAX_FULL_WAIT_TICKS: u32 = 32;

/// Upper clamp on one full-ring wait tick.
const MAX_TICK_NS: u64 = 2_000_000;

/// How long `read_seq` may go without a *reader* advance, on a full ring with a
/// live-looking heartbeat, before the writer free-runs instead of back-pressuring. 1 s
/// sits above a normal CamillaDSP reload/reattach turn (sub-second) and below the 5 s
/// progress staleness of fan-in's watchdog. It is also fan-in's stall EVENT threshold,
/// so both fire at the same instant.
pub const STUCK_READER_GRACE_NS: u64 = 1_000_000_000;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PublishOutcome {
    Published,
    /// Full ring, NO live reader: the writer free-ran. The frames were written, so the
    /// pointer stays honest, but no live reader will consume them.
    DroppedNoReader,
    /// Full ring, live reader that did not advance `read_seq` within the bounded wait:
    /// this period was dropped.
    DroppedStuck,
    /// Full ring, reader stuck past [`STUCK_READER_GRACE_NS`]: the writer free-ran
    /// WITHOUT the bounded wait. Counts toward `stuck_reader_drops`, like
    /// [`Self::DroppedStuck`].
    DroppedStuckDemoted,
}

/// Writer-side counters for STATUS.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct WriterMetrics {
    pub published_slots: u64,
    pub drop_no_reader: u64,
    /// Slots a heartbeating reader did not consume: [`PublishOutcome::DroppedStuck`]
    /// and [`PublishOutcome::DroppedStuckDemoted`].
    pub stuck_reader_drops: u64,
    /// Publish attempts that waited at least one tick for space, counted ONCE each.
    pub full_waits: u64,
    pub occupancy: u64,
    pub n_slots: u32,
    pub slot_frames: u32,
}

/// Reader liveness + identity for the labels of fan-in's stall event.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ReaderLiveness {
    /// 0 = detached.
    pub pid: u64,
    /// `u64::MAX` = never stamped.
    pub heartbeat_age_ms: u64,
    pub live: bool,
}

pub struct RingWriter {
    map: RingMapping,
    write_seq: u64,
    /// The highest `read_seq` the writer has accounted for. The writer's own
    /// drop-oldest stores advance it too, but without a stamp in
    /// `last_read_seq_advance_ns`, so they never read as reader progress.
    last_read_seq: u64,
    /// `monotonic_ns()` of the last `read_seq` advance attributed to the READER; seeded
    /// at attach.
    last_read_seq_advance_ns: u64,
    metrics: WriterMetrics,
}

// SAFETY: the SPSC discipline makes this the sole producer and the atomics carry the
// cross-process synchronization. A single owner may move it between threads.
unsafe impl Send for RingWriter {}

impl RingWriter {
    /// Attach to (or create) the ring as the WRITER and continue from the stored
    /// `write_seq`. A geometry mismatch fails loud.
    pub fn create_or_attach(path: &str, expected: Geometry) -> io::Result<Self> {
        expected.validate_self()?;
        let map = crate::attach_or_create(path, expected, RingRole::Writer)?;

        let write_seq = map.attach_writer();

        // A fresh stamp: a freshly-attached writer starts its grace clock now.
        let read_seq = map
            .header_atomic(layout::OFF_READ_SEQ)
            .load(Ordering::Acquire);

        let metrics = WriterMetrics {
            n_slots: expected.n_slots,
            slot_frames: expected.period_frames,
            ..WriterMetrics::default()
        };
        Ok(Self {
            map,
            write_seq,
            last_read_seq: read_seq,
            last_read_seq_advance_ns: monotonic_ns(),
            metrics,
        })
    }

    pub fn metrics(&self) -> WriterMetrics {
        self.metrics
    }

    pub fn geometry(&self) -> Geometry {
        self.map.geometry
    }

    pub fn write_seq(&self) -> u64 {
        self.write_seq
    }

    /// Publish exactly one slot from `payload` (`payload.len()` must equal
    /// [`Geometry::slot_bytes`]). ALWAYS returns within the bounded wait cap (see
    /// [`MAX_FULL_WAIT_TICKS`]), so the caller's watchdog stays fresh. On a dropped
    /// publish the caller must pace itself: nothing here sleeps for an absent reader.
    pub fn publish_bytes(&mut self, payload: &[u8]) -> PublishOutcome {
        let g = self.map.geometry;
        // PANIC-AUDITED: both fanin callers slice the payload from a buffer sized off this geometry
        assert_eq!(
            payload.len(),
            self.map.slot_bytes(),
            "ring publish requires exactly one complete slot"
        );

        // Up front, so the reader sees us alive even if this call blocks.
        let now = monotonic_ns();
        self.map
            .header_atomic(layout::OFF_WRITER_HEARTBEAT_NS)
            .store(now, Ordering::Relaxed);

        let w = self.write_seq;
        let mut waited = 0u32;
        let mut dropped_oldest = false;
        let mut demoted = false;

        loop {
            let now_check = monotonic_ns();
            let r = self
                .map
                .header_atomic(layout::OFF_READ_SEQ)
                .load(Ordering::Acquire);
            self.note_reader_progress(r, now_check);
            if w.wrapping_sub(r) < g.n_slots as u64 {
                break;
            }

            // See the crate module doc's "Writer free-run".
            if !self.reader_is_live(now_check) {
                self.free_run_drop_oldest(r);
                dropped_oldest = true;
                break;
            }

            // Heartbeat-live but not consuming: demote it instead of paying the bounded
            // wait. See the module doc.
            if now_check.saturating_sub(self.last_read_seq_advance_ns) > STUCK_READER_GRACE_NS {
                self.free_run_drop_oldest(r);
                dropped_oldest = true;
                demoted = true;
                break;
            }

            if waited == 0 {
                self.metrics.full_waits = self.metrics.full_waits.saturating_add(1);
            }
            waited += 1;
            if waited > MAX_FULL_WAIT_TICKS {
                // Still inside the grace: drop this period rather than stall.
                self.metrics.stuck_reader_drops = self.metrics.stuck_reader_drops.saturating_add(1);
                self.metrics.occupancy = w.wrapping_sub(r);
                return PublishOutcome::DroppedStuck;
            }
            clamped_nanosleep(g.period_frames);
            self.map
                .header_atomic(layout::OFF_WRITER_HEARTBEAT_NS)
                .store(monotonic_ns(), Ordering::Relaxed);
        }

        // Plain stores, then write_seq+1 with Release, so the reader's Acquire load of
        // write_seq sees the complete payload.
        self.map.write_slot_bytes(w, payload);
        let next = w.wrapping_add(1);
        self.write_seq = next;
        self.map
            .header_atomic(layout::OFF_WRITE_SEQ)
            .store(next, Ordering::Release);

        // Re-read read_seq: it may have advanced while we wrote.
        let r_after = self
            .map
            .header_atomic(layout::OFF_READ_SEQ)
            .load(Ordering::Acquire);
        self.metrics.occupancy = next.wrapping_sub(r_after);

        if demoted {
            self.metrics.stuck_reader_drops = self.metrics.stuck_reader_drops.saturating_add(1);
            PublishOutcome::DroppedStuckDemoted
        } else if dropped_oldest {
            // The payload was written, but the displaced frames will never reach a
            // reader.
            self.metrics.drop_no_reader = self.metrics.drop_no_reader.saturating_add(1);
            PublishOutcome::DroppedNoReader
        } else {
            self.metrics.published_slots = self.metrics.published_slots.saturating_add(1);
            PublishOutcome::Published
        }
    }

    /// Record an observed `read_seq` value. Only an advance past `last_read_seq` is
    /// READER progress and resets the stall clock: [`RingWriter::free_run_drop_oldest`]
    /// folds the writer's own stores into it WITHOUT stamping, or the demotion would
    /// clear itself.
    fn note_reader_progress(&mut self, observed_read_seq: u64, now_ns: u64) {
        if observed_read_seq > self.last_read_seq {
            self.last_read_seq = observed_read_seq;
            self.last_read_seq_advance_ns = now_ns;
        }
    }

    /// Advance `read_seq` on the (dead or demoted) reader's behalf so a full ring frees
    /// a slot. `r` is the `read_seq` the caller just loaded with Acquire.
    fn free_run_drop_oldest(&mut self, r: u64) {
        let advanced = r.wrapping_add(1);
        self.map
            .header_atomic(layout::OFF_READ_SEQ)
            .store(advanced, Ordering::Release);
        if advanced > self.last_read_seq {
            self.last_read_seq = advanced;
        }
    }

    /// Nanoseconds since a READER last advanced `read_seq` (or since attach). Drives
    /// fan-in's stall event.
    pub fn ns_since_read_seq_advance(&self) -> u64 {
        monotonic_ns().saturating_sub(self.last_read_seq_advance_ns)
    }

    pub fn reader_liveness(&self) -> ReaderLiveness {
        let now = monotonic_ns();
        let pid = self
            .map
            .header_atomic(layout::OFF_READER_PID)
            .load(Ordering::Relaxed);
        let hb = self
            .map
            .header_atomic(layout::OFF_READER_HEARTBEAT_NS)
            .load(Ordering::Relaxed);
        let heartbeat_age_ms = if hb == 0 {
            u64::MAX
        } else {
            now.saturating_sub(hb) / 1_000_000
        };
        ReaderLiveness {
            pid,
            heartbeat_age_ms,
            live: self.reader_is_live(now),
        }
    }

    /// Test-only seam: pretend the reader's last `read_seq` advance happened
    /// `elapsed_ns` ago, so a test in another crate can cross [`STUCK_READER_GRACE_NS`]
    /// without a real wait.
    #[doc(hidden)]
    pub fn set_read_seq_advance_age_for_test(&mut self, elapsed_ns: u64) {
        self.last_read_seq_advance_ns = monotonic_ns().saturating_sub(elapsed_ns);
    }

    fn reader_is_live(&self, now_ns: u64) -> bool {
        let pid = self
            .map
            .header_atomic(layout::OFF_READER_PID)
            .load(Ordering::Relaxed);
        if pid == 0 {
            return false;
        }
        let hb = self
            .map
            .header_atomic(layout::OFF_READER_HEARTBEAT_NS)
            .load(Ordering::Relaxed);
        if hb == 0 {
            return false;
        }
        // Saturating: the reader stamps its heartbeat concurrently, so one taken AFTER
        // we sampled now_ns would underflow and read as dead.
        let age = now_ns.saturating_sub(hb);
        age < WRITER_LIVENESS_TIMEOUT_NS
    }
}

impl Drop for RingWriter {
    fn drop(&mut self) {
        // Clear writer_pid only if it is ours: a re-attached writer owns it now.
        let slot = self.map.header_atomic(layout::OFF_WRITER_PID);
        let mine = std::process::id() as u64;
        let _ = slot.compare_exchange(mine, 0, Ordering::Relaxed, Ordering::Relaxed);
    }
}

fn clamped_nanosleep(period_frames: u32) {
    let period_ns = (period_frames as u64) * 1_000_000_000 / u64::from(jasper_pcm::SAMPLE_RATE);
    let mut nap_ns = period_ns / 4;
    if nap_ns > MAX_TICK_NS {
        nap_ns = MAX_TICK_NS;
    }
    if nap_ns == 0 {
        nap_ns = 1_000; // never spin hot
    }
    let ts = libc::timespec {
        tv_sec: 0,
        tv_nsec: nap_ns as _,
    };
    // SAFETY: a valid timespec pointer; a NULL remainder is fine, because the caller
    // re-loops and re-checks.
    unsafe {
        libc::nanosleep(&ts, std::ptr::null_mut());
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::layout::SAMPLE_FORMAT_S16LE;
    use crate::{RingReader, SlotRead};
    use std::sync::atomic::AtomicU64;

    static RING_TEST_SEQ: AtomicU64 = AtomicU64::new(0);

    fn tmp_ring_path(tag: &str) -> String {
        let dir = std::env::temp_dir().join(format!(
            "jts-ring-writer-test-{}-{}-{}",
            tag,
            std::process::id(),
            RING_TEST_SEQ.fetch_add(1, Ordering::Relaxed)
        ));
        std::fs::create_dir_all(&dir).unwrap();
        dir.join("program.ring").to_string_lossy().into_owned()
    }

    fn proto_geometry() -> Geometry {
        Geometry {
            rate: jasper_pcm::SAMPLE_RATE,
            channels: 2,
            sample_format: SAMPLE_FORMAT_S16LE,
            period_frames: 128,
            n_slots: 2,
        }
    }

    fn publish(writer: &mut RingWriter, samples: &[i16]) -> PublishOutcome {
        writer.publish_bytes(crate::i16_samples_as_bytes(samples))
    }

    fn cleanup(path: &str) {
        let _ = std::fs::remove_file(path);
        if let Some(parent) = std::path::Path::new(path).parent() {
            let _ = std::fs::remove_dir(parent);
        }
    }

    #[test]
    fn writer_to_reader_roundtrips_payload() {
        let path = tmp_ring_path("roundtrip");
        let g = proto_geometry();
        let mut writer = RingWriter::create_or_attach(&path, g).unwrap();
        let mut reader = RingReader::create_or_attach(&path, g).unwrap();
        // Prime the reader's heartbeat so the writer takes the publish path, not
        // free-run.
        let n = g.samples_per_slot();
        let mut out = vec![0i16; n];
        assert_eq!(reader.try_consume_slot(&mut out), SlotRead::Empty);

        let payload: Vec<i16> = (0..n)
            .map(|i| (i as i16).wrapping_mul(7).wrapping_sub(11))
            .collect();
        assert_eq!(publish(&mut writer, &payload), PublishOutcome::Published);
        assert_eq!(writer.metrics().published_slots, 1);

        assert_eq!(reader.try_consume_slot(&mut out), SlotRead::Filled);
        assert_eq!(out, payload);
        assert_eq!(reader.try_consume_slot(&mut out), SlotRead::Empty);
        cleanup(&path);
    }

    #[test]
    #[should_panic(expected = "ring publish requires exactly one complete slot")]
    fn publish_rejects_short_slot_in_release_builds() {
        let path = tmp_ring_path("short-slot");
        let g = proto_geometry();
        let mut writer = RingWriter::create_or_attach(&path, g).unwrap();
        let short = vec![0i16; g.samples_per_slot() - 1];
        let _ = publish(&mut writer, &short);
    }

    #[test]
    fn full_ring_live_reader_back_pressures_then_publishes() {
        let path = tmp_ring_path("backpressure");
        let g = proto_geometry(); // n_slots = 2
        let mut writer = RingWriter::create_or_attach(&path, g).unwrap();
        let mut reader = RingReader::create_or_attach(&path, g).unwrap();
        let n = g.samples_per_slot();
        let mut out = vec![0i16; n];
        // Prime the reader heartbeat so the writer sees it live.
        reader.try_consume_slot(&mut out);
        let s = vec![3i16; n];

        assert_eq!(publish(&mut writer, &s), PublishOutcome::Published);
        assert_eq!(publish(&mut writer, &s), PublishOutcome::Published);
        assert_eq!(writer.metrics().full_waits, 0);

        // A third publish with a live reader would block. Drain one slot FIRST, as the
        // DAC-paced reader would, to stay single-threaded.
        assert_eq!(reader.try_consume_slot(&mut out), SlotRead::Filled);
        assert_eq!(publish(&mut writer, &s), PublishOutcome::Published);
        assert_eq!(writer.metrics().stuck_reader_drops, 0);
        assert_eq!(writer.metrics().drop_no_reader, 0);
        cleanup(&path);
    }

    #[test]
    fn full_ring_stuck_reader_drops_after_bounded_wait() {
        let path = tmp_ring_path("stuck");
        let g = proto_geometry(); // n_slots = 2
        let mut writer = RingWriter::create_or_attach(&path, g).unwrap();
        // Keep the heartbeat FRESH without ever advancing read_seq: a wedged reader.
        let reader = RingReader::create_or_attach(&path, g).unwrap();
        let n = g.samples_per_slot();
        let s = vec![5i16; n];
        assert_eq!(publish(&mut writer, &s), PublishOutcome::Published);
        assert_eq!(publish(&mut writer, &s), PublishOutcome::Published);
        reader
            .map
            .header_atomic(layout::OFF_READER_HEARTBEAT_NS)
            .store(monotonic_ns(), Ordering::Relaxed);

        // Sanity bound on the ~21 ms cap.
        let start = std::time::Instant::now();
        assert_eq!(publish(&mut writer, &s), PublishOutcome::DroppedStuck);
        let elapsed = start.elapsed();
        assert!(
            elapsed < std::time::Duration::from_millis(500),
            "bounded wait must be well under the watchdog threshold, got {elapsed:?}"
        );
        assert_eq!(writer.metrics().stuck_reader_drops, 1);
        assert_eq!(writer.metrics().full_waits, 1);
        assert_eq!(writer.metrics().drop_no_reader, 0);
        cleanup(&path);
    }

    #[test]
    fn stuck_reader_demotes_to_freerun_after_grace() {
        let path = tmp_ring_path("demote");
        let g = proto_geometry(); // n_slots = 2
        let mut writer = RingWriter::create_or_attach(&path, g).unwrap();
        let reader = RingReader::create_or_attach(&path, g).unwrap();
        let n = g.samples_per_slot();
        let s = vec![5i16; n];
        let stamp_reader_heartbeat = || {
            reader
                .map
                .header_atomic(layout::OFF_READER_HEARTBEAT_NS)
                .store(monotonic_ns(), Ordering::Relaxed);
        };
        // Fill both slots, then wedge the reader: fresh heartbeat, never consume.
        assert_eq!(publish(&mut writer, &s), PublishOutcome::Published);
        assert_eq!(publish(&mut writer, &s), PublishOutcome::Published);
        stamp_reader_heartbeat();

        let start = std::time::Instant::now();
        assert_eq!(publish(&mut writer, &s), PublishOutcome::DroppedStuck);
        let pre = start.elapsed();
        assert!(
            pre >= std::time::Duration::from_millis(3),
            "pre-grace publish must pay the bounded back-pressure wait, got {pre:?}",
        );
        assert_eq!(writer.metrics().stuck_reader_drops, 1);

        // Backdate the reader-advance stamp instead of a real wait. read_seq is still
        // frozen, so the next publish leaves the stamp intact.
        stamp_reader_heartbeat();
        writer.last_read_seq_advance_ns =
            monotonic_ns().saturating_sub(STUCK_READER_GRACE_NS + 10_000_000);

        let start = std::time::Instant::now();
        assert_eq!(
            publish(&mut writer, &s),
            PublishOutcome::DroppedStuckDemoted
        );
        let post = start.elapsed();
        assert!(
            post < std::time::Duration::from_millis(3),
            "demoted publish must NOT pay the bounded wait, got {post:?}",
        );
        assert_eq!(writer.metrics().stuck_reader_drops, 2);
        assert_eq!(writer.metrics().drop_no_reader, 0);
        assert!(writer.metrics().occupancy <= g.n_slots as u64);
        cleanup(&path);
    }

    /// The distinction between "wedged" and "merely back-pressuring": a reader that
    /// drains one slot per period resets the stall clock on every advance.
    #[test]
    fn stuck_reader_resets_on_advance() {
        let path = tmp_ring_path("resets");
        let g = proto_geometry(); // n_slots = 2
        let mut writer = RingWriter::create_or_attach(&path, g).unwrap();
        let mut reader = RingReader::create_or_attach(&path, g).unwrap();
        let n = g.samples_per_slot();
        let mut out = vec![0i16; n];
        reader.try_consume_slot(&mut out); // prime the reader heartbeat
        let s = vec![7i16; n];
        assert_eq!(publish(&mut writer, &s), PublishOutcome::Published);
        assert_eq!(publish(&mut writer, &s), PublishOutcome::Published);

        // Backdate the stamp to LOOK past-grace, then consume one slot: the advance
        // must reset the clock before the demotion check fires.
        writer.last_read_seq_advance_ns =
            monotonic_ns().saturating_sub(STUCK_READER_GRACE_NS + 10_000_000);
        assert_eq!(reader.try_consume_slot(&mut out), SlotRead::Filled);
        assert_eq!(publish(&mut writer, &s), PublishOutcome::Published);

        assert_eq!(
            writer.metrics().stuck_reader_drops,
            0,
            "a reader that keeps advancing must never be demoted/stuck-dropped",
        );
        assert_eq!(writer.metrics().drop_no_reader, 0);
        assert!(
            writer.ns_since_read_seq_advance() < STUCK_READER_GRACE_NS,
            "the reader advance must reset the stall clock",
        );
        cleanup(&path);
    }

    #[test]
    fn demoted_reader_resumes_publishing_when_unstuck() {
        let path = tmp_ring_path("resume_unstuck");
        let g = proto_geometry();
        let mut writer = RingWriter::create_or_attach(&path, g).unwrap();
        let mut reader = RingReader::create_or_attach(&path, g).unwrap();
        let n = g.samples_per_slot();
        let mut out = vec![0i16; n];
        reader.try_consume_slot(&mut out); // prime the reader heartbeat
        let s = vec![3i16; n];
        assert_eq!(publish(&mut writer, &s), PublishOutcome::Published);
        assert_eq!(publish(&mut writer, &s), PublishOutcome::Published);
        reader
            .map
            .header_atomic(layout::OFF_READER_HEARTBEAT_NS)
            .store(monotonic_ns(), Ordering::Relaxed);
        writer.last_read_seq_advance_ns =
            monotonic_ns().saturating_sub(STUCK_READER_GRACE_NS + 10_000_000);
        assert_eq!(
            publish(&mut writer, &s),
            PublishOutcome::DroppedStuckDemoted
        );
        assert_eq!(
            publish(&mut writer, &s),
            PublishOutcome::DroppedStuckDemoted
        );
        assert!(writer.metrics().stuck_reader_drops >= 2);

        // One consume drift-resyncs read_seq to the write tip, which the next publish
        // observes as an advance.
        let _ = reader.try_consume_slot(&mut out);
        assert_eq!(
            publish(&mut writer, &s),
            PublishOutcome::Published,
            "once read_seq advances again the writer resumes normal publishing",
        );
        assert!(
            writer.ns_since_read_seq_advance() < STUCK_READER_GRACE_NS,
            "the reader advance reset the stall clock",
        );
        cleanup(&path);
    }

    #[test]
    fn full_ring_dead_reader_free_runs_bounded() {
        let path = tmp_ring_path("freerun");
        let g = proto_geometry(); // n_slots = 2
        let mut writer = RingWriter::create_or_attach(&path, g).unwrap();
        let n = g.samples_per_slot();
        let s = vec![9i16; n];

        assert_eq!(publish(&mut writer, &s), PublishOutcome::Published);
        assert_eq!(publish(&mut writer, &s), PublishOutcome::Published);
        for _ in 0..10 {
            assert_eq!(publish(&mut writer, &s), PublishOutcome::DroppedNoReader);
            assert_eq!(writer.metrics().occupancy, g.n_slots as u64);
        }
        assert_eq!(writer.metrics().drop_no_reader, 10);
        assert_eq!(writer.metrics().published_slots, 2);
        cleanup(&path);
    }

    #[test]
    fn dead_reader_then_reattach_resumes_publishing() {
        let path = tmp_ring_path("reattach");
        let g = proto_geometry();
        let mut writer = RingWriter::create_or_attach(&path, g).unwrap();
        let n = g.samples_per_slot();
        let s = vec![2i16; n];
        publish(&mut writer, &s);
        publish(&mut writer, &s);
        publish(&mut writer, &s);
        assert!(writer.metrics().drop_no_reader >= 1);

        let mut reader = RingReader::create_or_attach(&path, g).unwrap();
        let mut out = vec![0i16; n];
        assert_eq!(reader.try_consume_slot(&mut out), SlotRead::Empty);

        let payload: Vec<i16> = (0..n).map(|i| (i as i16).wrapping_add(1)).collect();
        assert_eq!(publish(&mut writer, &payload), PublishOutcome::Published);
        assert_eq!(reader.try_consume_slot(&mut out), SlotRead::Filled);
        assert_eq!(out, payload);
        cleanup(&path);
    }

    /// The resync signal across a fan-in restart.
    #[test]
    fn writer_reattach_bumps_epoch_observed_by_reader() {
        let path = tmp_ring_path("epoch");
        let g = proto_geometry();
        let mut reader = RingReader::create_or_attach(&path, g).unwrap();
        let n = g.samples_per_slot();
        let mut out = vec![0i16; n];
        {
            let mut w1 = RingWriter::create_or_attach(&path, g).unwrap();
            assert_eq!(publish(&mut w1, &vec![1i16; n]), PublishOutcome::Published);
        }
        reader.try_consume_slot(&mut out);
        let e1 = reader.metrics().epoch_resets;
        {
            let mut w2 = RingWriter::create_or_attach(&path, g).unwrap();
            assert_eq!(publish(&mut w2, &vec![2i16; n]), PublishOutcome::Published);
        }
        reader.try_consume_slot(&mut out);
        assert!(
            reader.metrics().epoch_resets > e1,
            "epoch_resets should advance on writer reattach: {} !> {}",
            reader.metrics().epoch_resets,
            e1
        );
        cleanup(&path);
    }

    #[test]
    fn writer_resumes_write_seq_across_reattach() {
        let path = tmp_ring_path("resume");
        let g = proto_geometry();
        let n = g.samples_per_slot();
        let s = vec![4i16; n];
        {
            let mut w1 = RingWriter::create_or_attach(&path, g).unwrap();
            publish(&mut w1, &s);
            publish(&mut w1, &s);
            assert_eq!(w1.write_seq(), 2);
        }
        let w2 = RingWriter::create_or_attach(&path, g).unwrap();
        assert_eq!(w2.write_seq(), 2, "write_seq must resume, not reset to 0");
        cleanup(&path);
    }

    #[test]
    fn geometry_mismatch_on_writer_attach_is_fatal() {
        let path = tmp_ring_path("mismatch");
        let g = proto_geometry();
        let _reader = RingReader::create_or_attach(&path, g).unwrap();
        let wrong = Geometry {
            period_frames: 256,
            ..g
        };
        let err = match RingWriter::create_or_attach(&path, wrong) {
            Ok(_) => panic!("geometry mismatch must be fatal"),
            Err(e) => e,
        };
        assert_eq!(err.kind(), io::ErrorKind::InvalidData);
        cleanup(&path);
    }
}
