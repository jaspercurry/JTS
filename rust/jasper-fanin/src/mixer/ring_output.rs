// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

//! Ring A's publish side: the slot publish, the pacing floor under it, and the
//! ring-stall edge. Nothing here holds an ALSA handle.

use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::Arc;

use jasper_ring::{PublishOutcome, RingWriter};
use log::{info, warn};

use super::dsp::BYTES_PER_SAMPLE;
use crate::config::RING_SLOT_FRAMES;
use jasper_pcm::CHANNELS;

/// How far SHORT of one nominal period the pacer aims, in percent, which is how far
/// fan-in may RUN AHEAD of real time while nothing downstream blocks.
///
/// Two things bound this. It must be well clear of any crystal error (real pairs sit
/// within a few hundred ppm): the DAC clock reaches this loop ONLY as ring
/// back-pressure (CamillaDSP's rate adjuster is off for a ring sink, ADR-0218, and
/// jasper-outputd owns no resampler), so a pacer slower than the DAC would drain the
/// ring until CamillaDSP short-reads. And it must refill the ring quickly after a
/// drain: 25% refills the deepest supported ring ([`crate::config::RING_SLOTS_MAX`]
/// slots, 42.7 ms) in ~128 ms and the 4-slot default in ~32 ms. A free-run tops out at
/// 1.33x real time.
const PACE_HEADROOM_PERCENT: u64 = 25;

/// The shortest sleep the pacer will take on a CLOCKLESS period (see [`PeriodPacer`]).
/// `RLIMIT_RTTIME` counts RT CPU BETWEEN blocking calls, so a period that overran its
/// deadline must still end in a real `nanosleep`.
const PACE_MIN_SLEEP_NS: u64 = 100_000;

/// Absolute-deadline floor under the work loop's period.
///
/// jasper-fanin runs SCHED_FIFO under `LimitRTTIME=200000` with soft == hard
/// (deploy/systemd/jasper-fanin.service), so 200 ms of RT CPU without a blocking
/// syscall is a SIGKILL (`status=9/KILL` in the journal). Every input is NON-BLOCKING
/// and the ring publish blocks only while the ring is FULL, so a downstream reader that
/// FREE-RUNS (CamillaDSP still up and reading after jasper-outputd stops) would leave
/// the loop with nothing that blocks.
pub(super) struct PeriodPacer {
    nominal_ns: u64,
    /// One nominal period less [`PACE_HEADROOM_PERCENT`].
    target_ns: u64,
    /// End of the period in flight; `None` until the first period anchors it.
    deadline_ns: Option<u64>,
}

impl PeriodPacer {
    pub(super) fn new(period_ns: u64) -> Self {
        Self {
            nominal_ns: period_ns,
            target_ns: period_ns * (100 - PACE_HEADROOM_PERCENT) / 100,
            deadline_ns: None,
        }
    }

    fn set_nominal(&mut self, nominal: bool) {
        // Snapcast consumes at wall-clock rate. DAC refill headroom would fill
        // its FIFO, then stall USB capture whenever a whole pipe page drains.
        let target = if nominal {
            self.nominal_ns
        } else {
            self.nominal_ns * (100 - PACE_HEADROOM_PERCENT) / 100
        };
        if target != self.target_ns {
            self.target_ns = target;
            self.deadline_ns = None;
        }
    }

    /// Close the period ending at `now_ns` (`CLOCK_MONOTONIC`), open the next, and
    /// return the nanoseconds to sleep: zero when the period already spent its own wall
    /// time downstream.
    ///
    /// Deadlines are ABSOLUTE, so per-period scheduling jitter cannot accumulate into a
    /// rate error. A period that OVERRAN its deadline re-anchors on `now`: the
    /// back-to-back catch-up periods of a carried backlog would be unpaced, which is
    /// the burst `LimitRTTIME` kills.
    fn pace(&mut self, now_ns: u64) -> u64 {
        match self.deadline_ns {
            Some(deadline_ns) if now_ns < deadline_ns => {
                self.deadline_ns = Some(deadline_ns + self.target_ns);
                deadline_ns - now_ns
            }
            _ => {
                self.deadline_ns = Some(now_ns + self.target_ns);
                0
            }
        }
    }
}

/// The Ring A output, the daemon's ONLY final-output transport (ADR-0100). The blocking
/// ring publish owns the work loop's timing whenever a paced reader is draining;
/// [`PeriodPacer`] is the floor under the other periods.
pub(super) struct RingOutput {
    pub(super) writer: RingWriter,
    pub(super) obs: Arc<RingObservability>,
    pub(super) pace: PeriodPacer,
    /// Edge detector for the ring stall event (#1524).
    pub(super) stall: RingStallTracker,
}

/// Turn a `RingWriter::create_or_attach` failure into the error `Mixer::new` returns,
/// logging the matching journal event. `config_error` means the declared geometry
/// cannot work, and carries the [`crate::ConfigClassError`] marker that parks the unit;
/// `open_error` means the ring could not be opened right now.
///
/// Apart from `Mixer::new`, which needs ALSA, so a hardware-free test reaches the park
/// decision.
pub(crate) fn ring_open_error(path: &str, error: std::io::Error) -> anyhow::Error {
    if jasper_ring::ring_open_error_is_config_class(&error) {
        warn!(
            "event=fanin.ring.config_error path={} detail={}",
            path, error,
        );
        anyhow::Error::new(error).context(crate::ConfigClassError)
    } else {
        warn!(
            "event=fanin.ring.open_error path={} kind={:?} detail={} — \
             transient class, the unit restarts (not a config park)",
            path,
            error.kind(),
            error,
        );
        anyhow::Error::new(error)
    }
}

/// Ring A's gauges and geometry. The mixer thread writes the gauges (from the
/// writer's [`jasper_ring::WriterMetrics`], a value snapshot); STATUS reads the
/// same atomics.
#[derive(Default)]
pub struct RingObservability {
    pub path: String,
    pub slots: u32,
    /// Read back from the header the writer attached against, not from config.
    pub channels: u32,
    pub nominal_clock: AtomicBool,
    pub published: AtomicU64,
    pub full_waits: AtomicU64,
    /// Live-but-STUCK reader drops (#1524): `DroppedStuck` plus `DroppedStuckDemoted`.
    /// Separate from `drop_no_reader`, so a wedge is distinguishable from a benign
    /// reload.
    pub stuck_reader_drops: AtomicU64,
    /// Dead/absent-reader free-run drops (`DroppedNoReader`) — the normal
    /// CamillaDSP-reload transient.
    pub drop_no_reader: AtomicU64,
    pub occupancy: AtomicU64,
    /// A ring stall episode is in progress (see [`RING_STALL_EVENT_NS`]).
    pub stall_active: AtomicBool,
    /// Duration of the current or most-recent stall episode; 0 if none has ever
    /// occurred.
    pub last_stall_ms: AtomicU64,
    /// Periods whose ONLY pacer was [`PeriodPacer`]. It climbs in bursts whenever the
    /// ring has room (a cold start, a CamillaDSP reattach). Climbing at the PERIOD RATE
    /// while `full_waits` stays flat means the pacer, not the DAC, is the metronome:
    /// the free-running-reader shape.
    pub clockless_paces: AtomicU64,
}

/// How long the ring must stay full-and-not-draining before the mixer emits ONE
/// `event=fanin.ring.stall_detected`. Deliberately EQUAL to the writer's grace, so its
/// sticky-stuck demotion and this event fire together: above a normal reload/reattach
/// turn, below the 5 s progress watchdog.
const RING_STALL_EVENT_NS: u64 = jasper_ring::STUCK_READER_GRACE_NS;

/// Minimum gap between two `stall_detected` events, so a flapping reader cannot spam
/// the journal. The first-ever episode always arms.
const RING_STALL_REARM_MIN_GAP_NS: u64 = 10_000_000_000; // 10 s

/// A logged stall episode that lasts this long emits ONE
/// `event=fanin.ring.stall_unrecovered`. Pure observability: fan-in owns the ring, not
/// the CamillaDSP lifecycle, so it NEVER restarts the DSP.
const RING_STALL_UNRECOVERED_NS: u64 = 10_000_000_000; // 10 s

/// Why the ring is not draining, for the stall event's `reason=` field.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum StallReason {
    /// Reader heartbeat is live but `read_seq` is frozen: CamillaDSP polling in
    /// Prepared without calling `readi`.
    StuckReader,
    /// Reader is dead/absent past the threshold, longer than a normal reload transient.
    NoReader,
}

impl StallReason {
    fn as_str(self) -> &'static str {
        match self {
            StallReason::StuckReader => "stuck_reader",
            StallReason::NoReader => "no_reader",
        }
    }
}

/// One period's stall signals. The clocks are injected, so the edge detector is a PURE
/// function of its inputs.
#[derive(Debug, Clone, Copy)]
struct RingStallInput {
    /// For the re-arm rate limit only.
    now_ns: u64,
    /// Time since the READER last advanced `read_seq`: the authoritative stall
    /// duration.
    stall_ns: u64,
    /// This period had at least one full-ring drop (the ring was not draining).
    dropped_this_period: bool,
    /// Reader heartbeat looked live this period → `stuck_reader`, else `no_reader`.
    reader_live: bool,
    full_waits: u64,
    occupancy: u64,
    reader_pid: u64,
    /// `u64::MAX` = never.
    reader_heartbeat_age_ms: u64,
}

/// Emitted at most once per transition, never per period.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum RingStallEvent {
    Detected {
        reason: StallReason,
        duration_ms: u64,
        dropped_periods: u64,
        occupancy: u64,
        reader_pid: u64,
        reader_heartbeat_age_ms: u64,
        full_waits: u64,
    },
    /// A logged episode has persisted past [`RING_STALL_UNRECOVERED_NS`]. Once per
    /// episode.
    Unrecovered {
        reason: StallReason,
        duration_ms: u64,
        dropped_periods: u64,
    },
    Cleared {
        reason: StallReason,
        duration_ms: u64,
        dropped_periods: u64,
    },
}

/// Edge detector for the ring stall event (#1524). A "drop run" is a contiguous
/// sequence of dropped periods; its duration is the writer's `stall_ns`, not a count of
/// periods. Each event fires at most once per run.
#[derive(Debug, Clone)]
pub(super) struct RingStallTracker {
    run_active: bool,
    run_reason: StallReason,
    run_dropped_periods: u64,
    logged: bool,
    unrecovered_logged: bool,
    last_stall_ms: u64,
    /// The re-arm rate limit anchor.
    last_detected_ns: u64,
    ever_detected: bool,
}

impl RingStallTracker {
    pub(super) fn new() -> Self {
        Self {
            run_active: false,
            run_reason: StallReason::StuckReader,
            run_dropped_periods: 0,
            logged: false,
            unrecovered_logged: false,
            last_stall_ms: 0,
            last_detected_ns: 0,
            ever_detected: false,
        }
    }

    fn stall_active(&self) -> bool {
        self.logged
    }

    fn last_stall_ms(&self) -> u64 {
        self.last_stall_ms
    }

    fn observe(&mut self, input: RingStallInput) -> Option<RingStallEvent> {
        if !input.dropped_this_period {
            if self.run_active {
                self.run_active = false;
            }
            let dropped = self.run_dropped_periods;
            self.run_dropped_periods = 0;
            self.unrecovered_logged = false;
            if self.logged {
                self.logged = false;
                let reason = self.run_reason;
                return Some(RingStallEvent::Cleared {
                    reason,
                    duration_ms: self.last_stall_ms,
                    dropped_periods: dropped,
                });
            }
            return None;
        }

        let reason = if input.reader_live {
            StallReason::StuckReader
        } else {
            StallReason::NoReader
        };
        if !self.run_active {
            self.run_active = true;
            self.run_dropped_periods = 0;
        }
        self.run_reason = reason;
        self.run_dropped_periods = self.run_dropped_periods.saturating_add(1);

        let stall_ms = input.stall_ns / 1_000_000;
        if input.stall_ns < RING_STALL_EVENT_NS {
            // A normal reload/reattach transient stays silent.
            return None;
        }

        if !self.logged {
            let armed = !self.ever_detected
                || input.now_ns.saturating_sub(self.last_detected_ns)
                    >= RING_STALL_REARM_MIN_GAP_NS;
            if !armed {
                return None;
            }
            self.logged = true;
            self.ever_detected = true;
            self.last_detected_ns = input.now_ns;
            self.unrecovered_logged = false;
            self.last_stall_ms = stall_ms;
            return Some(RingStallEvent::Detected {
                reason,
                duration_ms: stall_ms,
                dropped_periods: self.run_dropped_periods,
                occupancy: input.occupancy,
                reader_pid: input.reader_pid,
                reader_heartbeat_age_ms: input.reader_heartbeat_age_ms,
                full_waits: input.full_waits,
            });
        }

        self.last_stall_ms = stall_ms;
        if !self.unrecovered_logged && input.stall_ns >= RING_STALL_UNRECOVERED_NS {
            self.unrecovered_logged = true;
            return Some(RingStallEvent::Unrecovered {
                reason,
                duration_ms: stall_ms,
                dropped_periods: self.run_dropped_periods,
            });
        }
        None
    }
}

fn log_ring_stall_event(event: RingStallEvent) {
    match event {
        RingStallEvent::Detected {
            reason,
            duration_ms,
            dropped_periods,
            occupancy,
            reader_pid,
            reader_heartbeat_age_ms,
            full_waits,
        } => warn!(
            "event=fanin.ring.stall_detected reason={} duration_ms={duration_ms} \
             dropped_periods={dropped_periods} occupancy={occupancy} reader_pid={reader_pid} \
             reader_heartbeat_age_ms={reader_heartbeat_age_ms} full_waits={full_waits}",
            reason.as_str(),
        ),
        RingStallEvent::Unrecovered {
            reason,
            duration_ms,
            dropped_periods,
        } => warn!(
            "event=fanin.ring.stall_unrecovered reason={} duration_ms={duration_ms} \
             dropped_periods={dropped_periods}",
            reason.as_str(),
        ),
        RingStallEvent::Cleared {
            reason,
            duration_ms,
            dropped_periods,
        } => info!(
            "event=fanin.ring.stall_cleared reason={} duration_ms={duration_ms} \
             dropped_periods={dropped_periods}",
            reason.as_str(),
        ),
    }
}

/// Publish one mixer period into the SPSC SHM ring as `period_frames / 128` slots.
/// Returns the number of frames that actually ENTERED the ring, so a fully-dropped
/// period returns 0.
///
/// **Pacing.** Each `RingWriter::publish_bytes` BLOCKS (bounded: 32 ticks × the clamped
/// `min(period/4, 2 ms)` sleep, ~21 ms per full 128-frame slot) while the ring is full
/// AND a live reader (CamillaDSP) is draining. That block is the loop's pacer,
/// transitively DAC-paced through Ring B; [`PeriodPacer`] paces every OTHER period.
/// Both together keep `step()` well under the 5 s watchdog threshold.
///
/// **Stall recovery (#1524).** A reader that stays heartbeat-live but stops advancing
/// `read_seq` would pin every publish in that wait and back-pressure the input lanes.
/// The writer DEMOTES such a reader past its grace and drops, which the pacer turns
/// back into real-time pacing.
pub(super) fn write_ring_period(ring: &mut RingOutput, payload: &[u8], period_frames: u32) -> u32 {
    let slots_per_step = period_frames / RING_SLOT_FRAMES;
    let samples_per_slot = (RING_SLOT_FRAMES as usize) * (CHANNELS as usize);
    let mut dropped_this_period = false;
    let mut published_slots: u32 = 0;
    for slot in 0..slots_per_step as usize {
        let byte_start = slot * samples_per_slot * BYTES_PER_SAMPLE;
        let slot_bytes = samples_per_slot * BYTES_PER_SAMPLE;
        let outcome = ring
            .writer
            .publish_bytes(&payload[byte_start..byte_start + slot_bytes]);
        match outcome {
            PublishOutcome::Published => {
                published_slots += 1;
            }
            PublishOutcome::DroppedNoReader
            | PublishOutcome::DroppedStuck
            | PublishOutcome::DroppedStuckDemoted => {
                dropped_this_period = true;
            }
        }
    }

    let m = ring.writer.metrics();
    // Read BEFORE the store below overwrites last period's value: the delta says
    // whether this period already blocked in the back-pressure wait.
    let publish_blocked = m.full_waits > ring.obs.full_waits.load(Ordering::Relaxed);
    ring.obs
        .published
        .store(m.published_slots, Ordering::Relaxed);
    ring.obs.full_waits.store(m.full_waits, Ordering::Relaxed);
    ring.obs
        .stuck_reader_drops
        .store(m.stuck_reader_drops, Ordering::Relaxed);
    ring.obs
        .drop_no_reader
        .store(m.drop_no_reader, Ordering::Relaxed);
    ring.obs.occupancy.store(m.occupancy, Ordering::Relaxed);

    let liveness = ring.writer.reader_liveness();
    let stall_ns = ring.writer.ns_since_read_seq_advance();
    let now_ns = jasper_ring::monotonic_ns();
    if let Some(event) = ring.stall.observe(RingStallInput {
        now_ns,
        stall_ns,
        dropped_this_period,
        reader_live: liveness.live,
        full_waits: m.full_waits,
        occupancy: m.occupancy,
        reader_pid: liveness.pid,
        reader_heartbeat_age_ms: liveness.heartbeat_age_ms,
    }) {
        log_ring_stall_event(event);
    }
    ring.obs
        .stall_active
        .store(ring.stall.stall_active(), Ordering::Relaxed);
    ring.obs
        .last_stall_ms
        .store(ring.stall.last_stall_ms(), Ordering::Relaxed);

    // A CLOCKLESS period's only blocking syscall is this sleep, so it is floored at
    // `PACE_MIN_SLEEP_NS`. After back-pressure a zero sleep stands, so the DAC keeps
    // owning the rate.
    ring.pace
        .set_nominal(ring.obs.nominal_clock.load(Ordering::Relaxed));
    let mut sleep_ns = ring.pace.pace(now_ns);
    let clockless = !publish_blocked && !dropped_this_period;
    if clockless {
        ring.obs.clockless_paces.fetch_add(1, Ordering::Relaxed);
        sleep_ns = sleep_ns.max(PACE_MIN_SLEEP_NS);
    }
    if sleep_ns > 0 {
        let ts = libc::timespec {
            tv_sec: (sleep_ns / 1_000_000_000) as _,
            tv_nsec: (sleep_ns % 1_000_000_000) as _,
        };
        // SAFETY: a valid timespec pointer; NULL remainder is fine (an interrupted
        // sleep only shortens this one period, and the absolute deadline puts the next
        // one back on phase).
        unsafe {
            libc::nanosleep(&ts, std::ptr::null_mut());
        }
    }

    published_slots * RING_SLOT_FRAMES
}

#[cfg(test)]
mod tests {
    use super::*;

    use jasper_ring::{RingReader, SlotRead};

    use crate::mixer::dsp::{apply_gain_to_sum, mix_into};
    use crate::mixer::tests::{
        cleanup_ring, payload_of, ring_geometry, samples_of, tmp_ring_output,
    };

    // These drive a real SPSC ring under the OS temp dir. `RingOutput` holds no ALSA
    // handle, so nothing is stubbed out.

    /// The ring receives the FINAL mixed period, post-duck AND post-TTS, verbatim.
    #[test]
    fn ring_output_carries_post_duck_post_tts_period() {
        let period_frames = 256u32; // 2 slots of 128 frames
        let (mut ring, path) = tmp_ring_output(8, "tts_ridealong");
        let mut reader = RingReader::create_or_attach(&path, ring_geometry(8)).unwrap();
        // Prime the reader heartbeat so the writer takes the publish path.
        let slot_bytes = (RING_SLOT_FRAMES as usize) * (CHANNELS as usize) * BYTES_PER_SAMPLE;
        let mut slot_out = vec![0u8; slot_bytes];
        assert_eq!(
            reader.try_consume_slot_bytes(&mut slot_out),
            SlotRead::Empty
        );

        // The SAME order `step()` uses.
        let total = (period_frames as usize) * (CHANNELS as usize);
        let lane = jasper_pcm::widen_i16_to_i32(10_000);
        let mut sum = vec![0i64; total];
        mix_into(&mut sum, &vec![lane; total]); // program lane
        apply_gain_to_sum(&mut sum, 0.5); // duck (TTS active)
        let tts = jasper_pcm::widen_i16_to_i32(4_000) as i64;
        for s in sum.iter_mut() {
            *s = s.saturating_add(tts); // stand-in for tts.mix_period
        }
        let payload = payload_of(&sum);

        let published_frames = write_ring_period(&mut ring, &payload, period_frames);
        assert_eq!(published_frames, period_frames);

        let mut got: Vec<u8> = Vec::with_capacity(payload.len());
        for _ in 0..(period_frames / RING_SLOT_FRAMES) {
            assert_eq!(
                reader.try_consume_slot_bytes(&mut slot_out),
                SlotRead::Filled
            );
            got.extend_from_slice(&slot_out);
        }
        assert_eq!(got, payload, "ring must carry the final mixed period");
        // 5000 + 4000 = 9000 on the i16 grid, at the wire's own scale.
        let expected = jasper_pcm::widen_i16_to_i32(9_000);
        assert!(
            samples_of(&got).iter().all(|&s| s == expected),
            "post-duck+TTS value",
        );
        assert_eq!(ring.obs.published.load(Ordering::Relaxed), 2);
        assert_eq!(ring.obs.stuck_reader_drops.load(Ordering::Relaxed), 0);
        assert_eq!(ring.obs.drop_no_reader.load(Ordering::Relaxed), 0);
        assert!(!ring.obs.stall_active.load(Ordering::Relaxed));
        cleanup_ring(&path);
    }

    /// Silence, both spine rails, the two-full-scale-lanes sum that exceeds the rails,
    /// its negative twin, and ordinary program levels.
    fn representative_sum(total: usize) -> Vec<i64> {
        let full = i32::MAX as i64;
        let pattern = [
            0i64,
            2 * full,
            2 * (i32::MIN as i64),
            full,
            i32::MIN as i64,
            9_000 << 16,
            -9_000 << 16,
            1,
        ];
        (0..total).map(|i| pattern[i % pattern.len()]).collect()
    }

    /// Fails if the payload is sliced at the wrong stride, published with the wrong
    /// length, or in the wrong order.
    #[test]
    fn ring_slots_carry_the_published_period_sample_for_sample() {
        let period_frames = 256u32; // 2 slots of 128 frames
        let total = (period_frames as usize) * (CHANNELS as usize);
        let samples_per_slot = (RING_SLOT_FRAMES as usize) * (CHANNELS as usize);
        let slots = period_frames / RING_SLOT_FRAMES;
        let sum = representative_sum(total);
        let payload = payload_of(&sum);

        let (mut ring, path) = tmp_ring_output(8, "wire");
        let mut reader = RingReader::create_or_attach(&path, ring_geometry(8)).unwrap();
        let mut slot = vec![0u8; samples_per_slot * BYTES_PER_SAMPLE];
        assert_eq!(
            reader.try_consume_slot_bytes(&mut slot),
            SlotRead::Empty,
            "priming the reader heartbeat"
        );
        assert_eq!(
            write_ring_period(&mut ring, &payload, period_frames),
            period_frames
        );
        let mut read: Vec<i32> = Vec::with_capacity(total);
        for _ in 0..slots {
            assert_eq!(reader.try_consume_slot_bytes(&mut slot), SlotRead::Filled);
            read.extend_from_slice(&samples_of(&slot));
        }

        assert_eq!(read.len(), total);
        for (i, (&got, &s)) in read.iter().zip(sum.iter()).enumerate() {
            assert_eq!(
                got as i64,
                s.clamp(i32::MIN as i64, i32::MAX as i64),
                "slot sample {i}",
            );
        }
        assert!(
            read.contains(&i32::MAX) && read.contains(&i32::MIN),
            "the representative period must include both saturated rails"
        );
        cleanup_ring(&path);
    }

    /// The pacer is a FLOOR, not a rate governor: after back-pressure it sleeps zero
    /// and re-anchors, so the DAC clock keeps owning the rate.
    #[test]
    fn period_pacer_floors_idle_periods_and_yields_to_backpressure() {
        let period_ns = 256 * 1_000_000_000 / 48_000;
        let mut pacer = PeriodPacer::new(period_ns);
        let target = pacer.target_ns;

        // The first period only anchors the deadline.
        let t0 = 1_000_000_000u64;
        assert_eq!(pacer.pace(t0), 0);

        // A period that woke LATE by `jitter` still lands on the original grid.
        assert_eq!(pacer.pace(t0), target);
        let jitter = 1_000u64;
        assert_eq!(pacer.pace(t0 + target + jitter), target - jitter);

        // Back-pressure: no sleep, and no backlog of unpaced catch-up periods.
        let blocked = t0 + 10 * target;
        assert_eq!(pacer.pace(blocked), 0);
        assert_eq!(pacer.pace(blocked), target);
    }

    #[test]
    fn nominal_clock_keeps_one_period_per_deadline_without_dac_headroom() {
        let period_ns = 256 * 1_000_000_000 / 48_000;
        let mut pacer = PeriodPacer::new(period_ns);
        pacer.set_nominal(true);
        let t0 = 1_000_000_000;
        assert_eq!(pacer.pace(t0), 0);
        for period in 0..1000 {
            assert_eq!(pacer.pace(t0 + period * period_ns), period_ns);
        }
        pacer.set_nominal(false);
        assert_eq!(
            pacer.target_ns,
            period_ns * (100 - PACE_HEADROOM_PERCENT) / 100
        );
        assert_eq!(pacer.deadline_ns, None);
    }

    /// The "CamillaDSP not yet up / reloading" turn.
    #[test]
    fn ring_output_free_runs_and_paces_without_reader() {
        let period_frames = 256u32;
        let (mut ring, path) = tmp_ring_output(2, "no_reader");
        let total = (period_frames as usize) * (CHANNELS as usize);
        let payload = vec![7u8; total * BYTES_PER_SAMPLE];

        let start = std::time::Instant::now();
        let mut per_period_published = Vec::with_capacity(4);
        for _ in 0..4 {
            per_period_published.push(write_ring_period(&mut ring, &payload, period_frames));
        }
        let elapsed = start.elapsed();
        // The first period fills the empty ring; once it is full every later period is
        // dropped entirely and counts 0.
        assert_eq!(per_period_published[0], period_frames);
        assert_eq!(
            *per_period_published.last().unwrap(),
            0,
            "a fully-dropped readerless period must count 0 frames"
        );
        assert!(
            elapsed < std::time::Duration::from_secs(1),
            "pacing must stay bounded, got {elapsed:?}"
        );
        // The reader was never live, so these are NO-READER drops.
        assert!(ring.obs.drop_no_reader.load(Ordering::Relaxed) > 0);
        assert_eq!(ring.obs.stuck_reader_drops.load(Ordering::Relaxed), 0);
        assert!(ring.obs.occupancy.load(Ordering::Relaxed) <= 2);
        cleanup_ring(&path);
    }

    fn stall_input(now_ns: u64, stall_ns: u64, dropped: bool, live: bool) -> RingStallInput {
        RingStallInput {
            now_ns,
            stall_ns,
            dropped_this_period: dropped,
            reader_live: live,
            full_waits: 32,
            occupancy: 16,
            reader_pid: 4321,
            reader_heartbeat_age_ms: 3,
        }
    }

    #[test]
    fn ring_stall_emits_event_once_and_clears() {
        let mut t = RingStallTracker::new();
        let below = RING_STALL_EVENT_NS - 1;
        // Sub-threshold buildup (a normal reload transient): silent.
        assert_eq!(t.observe(stall_input(1_000, below, true, true)), None);
        assert_eq!(t.observe(stall_input(2_000, below, true, true)), None);
        assert!(!t.stall_active());

        match t.observe(stall_input(3_000, RING_STALL_EVENT_NS, true, true)) {
            Some(RingStallEvent::Detected {
                reason,
                duration_ms,
                dropped_periods,
                occupancy,
                reader_pid,
                reader_heartbeat_age_ms,
                full_waits,
            }) => {
                assert_eq!(reason, StallReason::StuckReader);
                assert_eq!(duration_ms, RING_STALL_EVENT_NS / 1_000_000);
                assert_eq!(dropped_periods, 3); // three dropped periods so far
                assert_eq!(occupancy, 16);
                assert_eq!(reader_pid, 4321);
                assert_eq!(reader_heartbeat_age_ms, 3);
                assert_eq!(full_waits, 32);
            }
            other => panic!("expected one Detected, got {other:?}"),
        }
        assert!(t.stall_active());

        for i in 0..5 {
            assert_eq!(
                t.observe(stall_input(4_000 + i, RING_STALL_EVENT_NS + i, true, true)),
                None,
                "no per-period event spam while a stall stays active",
            );
        }

        match t.observe(stall_input(9_000, 5, false, true)) {
            Some(RingStallEvent::Cleared {
                reason,
                dropped_periods,
                ..
            }) => {
                assert_eq!(reason, StallReason::StuckReader);
                assert!(dropped_periods >= 3);
            }
            other => panic!("expected one Cleared, got {other:?}"),
        }
        assert!(!t.stall_active());
        assert_eq!(t.observe(stall_input(10_000, 0, false, true)), None);
    }

    /// The normal CamillaDSP-reload transient must not reach the journal.
    #[test]
    fn ring_stall_silent_below_threshold() {
        let mut t = RingStallTracker::new();
        let below = RING_STALL_EVENT_NS - 1;
        for i in 0..50 {
            assert_eq!(
                t.observe(stall_input(i, below, true, true)),
                None,
                "a sub-threshold drop must not emit",
            );
            assert!(!t.stall_active());
            assert_eq!(t.last_stall_ms(), 0);
        }
        // No Cleared for an unlogged run.
        assert_eq!(t.observe(stall_input(100, 0, false, true)), None);
    }

    /// The gap is measured from the last DETECTED.
    #[test]
    fn ring_stall_rate_limits_flapping() {
        let mut t = RingStallTracker::new();
        assert!(matches!(
            t.observe(stall_input(0, RING_STALL_EVENT_NS, true, true)),
            Some(RingStallEvent::Detected { .. }),
        ));
        assert!(matches!(
            t.observe(stall_input(1_000, 0, false, true)),
            Some(RingStallEvent::Cleared { .. }),
        ));
        let soon = RING_STALL_REARM_MIN_GAP_NS - 1;
        assert_eq!(
            t.observe(stall_input(soon, RING_STALL_EVENT_NS, true, true)),
            None,
            "a re-stall inside the re-arm gap is suppressed",
        );
        // ...and its unlogged clear is silent too (balanced).
        assert_eq!(t.observe(stall_input(soon + 100, 0, false, true)), None);
        let later = RING_STALL_REARM_MIN_GAP_NS + 1;
        assert!(
            matches!(
                t.observe(stall_input(later, RING_STALL_EVENT_NS, true, true)),
                Some(RingStallEvent::Detected { .. }),
            ),
            "past the re-arm gap a new episode logs again",
        );
    }

    /// A live but wedged reader costs bounded back-pressure waits; once the writer
    /// DEMOTES it the period collapses back to one pacer sleep.
    #[test]
    fn ring_step_returns_to_realtime_after_demotion() {
        let period_frames = 256u32; // 2 slots
        let (mut ring, path) = tmp_ring_output(2, "realtime_after_demote");
        // Attach but NEVER consume: the heartbeat looks live for the ~2 s liveness
        // window while read_seq stays frozen. Kept in scope so its Drop does not clear
        // reader_pid early.
        let _reader = RingReader::create_or_attach(&path, ring_geometry(2)).unwrap();
        let total = (period_frames as usize) * (CHANNELS as usize);
        let payload = vec![9u8; total * BYTES_PER_SAMPLE];
        assert_eq!(
            write_ring_period(&mut ring, &payload, period_frames),
            period_frames,
        );

        // Full, and wedged within grace: each publish pays the bounded ~21 ms wait.
        let pre = std::time::Instant::now();
        assert_eq!(write_ring_period(&mut ring, &payload, period_frames), 0);
        let pre = pre.elapsed();
        assert!(
            pre >= std::time::Duration::from_millis(5),
            "pre-grace period must pay the bounded back-pressure wait, got {pre:?}",
        );

        // Backdated through the writer's test seam, so there is no real 1 s wait.
        ring.writer
            .set_read_seq_advance_age_for_test(jasper_ring::STUCK_READER_GRACE_NS + 10_000_000);

        let post = std::time::Instant::now();
        assert_eq!(write_ring_period(&mut ring, &payload, period_frames), 0);
        let post = post.elapsed();
        assert!(
            post * 2 < pre,
            "demotion must collapse per-period wall time back toward real time \
             (pre={pre:?}, post={post:?})",
        );
        assert!(ring.obs.stuck_reader_drops.load(Ordering::Relaxed) > 0);
        assert_eq!(ring.obs.drop_no_reader.load(Ordering::Relaxed), 0);
        assert!(ring.obs.stall_active.load(Ordering::Relaxed));
        assert!(ring.obs.last_stall_ms.load(Ordering::Relaxed) >= 1000);
        cleanup_ring(&path);
    }
}
