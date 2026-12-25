// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

//! Local control socket for outputd observability and cheap runtime knobs.
//!
//! The socket mirrors the fan-in daemon's shape: one command per
//! connection. `STATUS\n` returns a compact JSON snapshot, trim-only
//! pair-balance updates use `SET_DAC_CONTENT_TRIM_DB <db>\n`, and malformed
//! commands return a JSON error. `jasper-control /state`,
//! `jasper-doctor`, and an operator can all consume the same surface.

#[path = "snapshot.rs"]
mod snapshot;

use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, AtomicI32, AtomicU32, AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use anyhow::{Context, Result};

use crate::aec_clock::SroEstimator;
use crate::alsa_backend::{IoCounters, NegotiatedPcm};
use crate::config::Config;
use crate::dac_content::DacContentMetrics;
use crate::tts::TtsMetrics;
use crate::types::SampleFormat;
use jasper_daemon::json::{round_to, NEVER_MS};
use jasper_daemon::uds::{CommandLimits, UdsCommandServer};
use jasper_daemon::Heartbeat;
use jasper_ring::RingMetrics;
use serde_json::json;
use std::sync::OnceLock;

/// What one control exchange may cost outputd's single server thread. The
/// longest production command is a short trim update, so 256 bytes leaves
/// ample diagnostic margin while keeping an idle/hostile local client from
/// growing the state thread's buffer without bound.
const COMMAND_LIMITS: CommandLimits = CommandLimits {
    max_command_bytes: 256,
    read_timeout: Duration::from_secs(2),
};
const OPTIONAL_U64_NONE: u64 = u64::MAX;
const DAC_CONTENT_TRIM_DB_MIN_TENTHS: i32 = -240;
const DAC_CONTENT_TRIM_DB_MAX_TENTHS: i32 = 0;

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

/// How many of the chip-reference writer's most recent completed writes STATUS
/// reports under `reference_outputs.chip_ref_writer.recent_writes`.
///
/// The reader is `jasper-aec-init`, which needs a RUN of per-write
/// `snd_pcm_delay` readings to resolve `SYS_DELAY = K - median(live queue)`.
/// It cannot get that run by polling: this state server is a single thread
/// answering one command per connection, so a sequential reader's rate is
/// bounded by its own round trips (measured on jts3: 11 reads in 5.14 s, when
/// the accept still paid a blind 500 ms sleep). Publishing the writer's own
/// recent observations decouples how fast the reader polls from how many
/// readings it sees, so one read carries seconds of history.
///
/// What the ring has to cover is the GAP BETWEEN two reads, since the reader
/// only counts writes made while it was watching. 256 covers it at both ends of
/// the fleet's mix cadences: 5.5 s at jts3's 1024-frame period (46.9 writes/s)
/// and 0.68 s at jts.local's 128-frame period (375 writes/s), against a poll
/// gap near 0.5 s. A reader that falls further behind than that thins its
/// window rather than corrupting it — the cumulative error counters it compares
/// read to read still span every gap. The ring is a fixed array inside the
/// state object (256 x 32 B = 8 KiB, allocated once at construction), because
/// outputd runs under `mlockall` and must not grow its resident set at runtime.
pub const CHIP_REF_RECENT_WRITES: usize = 256;

/// One completed chip-reference write, as the writer thread observed it.
///
/// Raw observations only: outputd reports what it saw and `jasper-aec-init`
/// owns every acceptance rule over them. Duplicating the statistics here would
/// give the window two definitions.
#[derive(Debug, Clone, Copy)]
struct ChipRefObservation {
    /// outputd uptime at write completion. Published as an age relative to the
    /// snapshot instant, which is the vocabulary the rest of this block uses.
    uptime_ms: u64,
    /// `snd_pcm_delay` read when this write returned.
    delay_frames: u64,
    /// Cumulative `frames_written` AFTER this write. Strictly increasing across
    /// entries, so it is the writer's own identity for an observation.
    frames_written: u64,
    /// The mix period this write carried.
    reference_sequence: u64,
}

/// Bounded ring of the most recent [`ChipRefObservation`]s, oldest first.
struct ChipRefWriteRing {
    entries: [ChipRefObservation; CHIP_REF_RECENT_WRITES],
    len: usize,
    next: usize,
}

impl ChipRefWriteRing {
    fn new() -> Self {
        Self {
            entries: [ChipRefObservation {
                uptime_ms: 0,
                delay_frames: 0,
                frames_written: 0,
                reference_sequence: OPTIONAL_U64_NONE,
            }; CHIP_REF_RECENT_WRITES],
            len: 0,
            next: 0,
        }
    }

    fn push(&mut self, observation: ChipRefObservation) {
        self.entries[self.next] = observation;
        self.next = (self.next + 1) % CHIP_REF_RECENT_WRITES;
        if self.len < CHIP_REF_RECENT_WRITES {
            self.len += 1;
        }
    }

    /// Append the ring oldest-first. `out` must already own its capacity: this
    /// runs under the ring lock, and the writer thread must never wait on the
    /// state thread's heap allocator.
    fn copy_into(&self, out: &mut Vec<ChipRefObservation>) {
        let start = (self.next + CHIP_REF_RECENT_WRITES - self.len) % CHIP_REF_RECENT_WRITES;
        for offset in 0..self.len {
            out.push(self.entries[(start + offset) % CHIP_REF_RECENT_WRITES]);
        }
    }
}

pub struct OutputdState {
    started_at: Instant,
    backend: String,
    /// The scheduler policy the KERNEL gave this process, latched once at
    /// startup (`jasper_daemon::sched_policy_name`). The unit asks for
    /// `CPUSchedulingPolicy=fifo`; a daemon that silently landed on `SCHED_OTHER`
    /// has a jitter budget nobody is holding it to.
    sched_policy: OnceLock<String>,
    /// The DECLARED wire of the post-DSP content hop — the RING's wire, which
    /// `ShmRingSource` builds its geometry from (`Config::content_format`). The
    /// reconciler (`jasper-audio-hardware-reconcile`) emits `S32_LE`,
    /// the fixed program wire; `S16_LE` means an unreconciled box.
    ///
    /// It is the whole answer for `content.format`: nothing here negotiates,
    /// because the ring's own attach is what validates the declaration against
    /// the writer's header. `shm_ring.format` falls back to this value before
    /// the reader attaches for the same reason — one declaration, read at the
    /// other hop.
    declared_content_format: String,
    /// The DECLARED content-hop channel count (`Config::content_channels`) — the
    /// other axis of the same declaration as [`Self::declared_content_format`],
    /// and the pre-attach half of `shm_ring.channels` for the same reason. It
    /// lives here rather than pre-seeded into the wire cell so each declared
    /// axis has exactly one home, and the cell holds only what the reader
    /// reported.
    declared_content_channels: u64,
    dac_pcm: String,
    /// The registry-DECLARED format of the final hardware edge — what the
    /// reconciler says the DAC's `hw:` device is at. It is what `dac.format`
    /// reports only UNTIL outputd opens an edge of its own; the fake backend
    /// never does, so there it is the whole answer.
    declared_dac_format: String,
    /// The format outputd's ALSA sink actually NEGOTIATED, read back from the
    /// installed `hw_params` (`SampleFormat::as_str`, hence `&'static str`).
    /// Written exactly once, at open, and it is what `dac.format` reports from
    /// then on — the chip-AEC alignment identity must certify against the edge
    /// outputd is running, never against a declaration it could disagree with.
    negotiated_dac_format: OnceLock<&'static str>,
    negotiated_dac_channels: OnceLock<u32>,
    chip_ref_pcm: Option<String>,
    reference_udp_target: Option<String>,
    reference_udp_active: AtomicBool,
    reference_udp_error_count: AtomicU64,
    // Datagrams the socket refused with `WouldBlock` — the tap is
    // nonblocking BECAUSE it must never stall the DAC, so a full send
    // buffer drops the period. Counted, not recovered: the count is the
    // whole difference between a reference stream with holes in it and
    // one that looks complete (#3509).
    reference_udp_dropped_count: AtomicU64,
    sample_rate: AtomicU64,
    content_period_frames: AtomicU64,
    dac_period_frames: AtomicU64,
    content_buffer_frames: AtomicU64,
    dac_buffer_frames: AtomicU64,
    // The resolved outputd content source: `shm_ring`, or `dac_content_ring`
    // (an armed round-trip marker, whose return lane is the whole source — no
    // central hop attaches beside it). Published as a plain mode string; the
    // ring's own health lives in the `shm_ring` block below and the return
    // lane's in `dac_content`.
    content_bridge_mode: String,
    // SHM ping-pong ring reader health. `shm_ring_path` is Some iff the
    // content source is the shm ring; the block is enabled:false with no
    // further fields otherwise. Counters mirror jasper_ring::RingMetrics.
    shm_ring_path: Option<String>,
    shm_ring_slots: AtomicU64,
    shm_ring_slot_frames: AtomicU64,
    /// The attached ring's WIRE — the two axes ring v2 made per-box, published
    /// so an operator reads what the ring lane is running instead of inferring
    /// it from the env. Both come from the reader
    /// (`ShmRingSource::wire_format`/`channels`) via [`Self::mark_shm_ring_wire`],
    /// which is the point: the value is sourced from the ring outputd holds,
    /// not from a second copy of the declaration. They cannot disagree with
    /// that declaration — attach validates every geometry field against it and
    /// refuses any other outcome — so this is the wire, not a drift detector.
    ///
    /// ONE cell for the one fact-pair, and `OnceLock` because a wire cannot
    /// change while a reader lives (a re-attach is a new process). A pair in a
    /// single cell cannot half-publish: a reader that reached this block between
    /// two separate stores would otherwise have seen one axis attached and the
    /// other still declared. **Marking it twice is a programming error** — the
    /// second `set` is dropped, deliberately, because a spurious re-mark must
    /// not be able to REPLACE the wire a live reader is running; the one call
    /// site is beside the reader's construction in `run_alsa`.
    ///
    /// Before a reader exists, both axes report the DECLARATION —
    /// `declared_content_format` and [`Self::declared_content_channels`], the
    /// same two keys the ring geometry is built from, so what they report is the
    /// wire the reader will attach at or exit 78 trying. That window is real,
    /// not theoretical: the control socket is served before `run_alsa` builds
    /// the reader, and the fake backend never builds one at all.
    shm_ring_wire: OnceLock<(&'static str, u64)>,
    shm_ring_attached: AtomicBool,
    shm_ring_occupancy: AtomicU64,
    shm_ring_frames_read: AtomicU64,
    shm_ring_startup_empty_reads: AtomicU64,
    shm_ring_empty_reads: AtomicU64,
    shm_ring_epoch_resets: AtomicU64,
    shm_ring_reader_resyncs: AtomicU64,
    shm_ring_writer_pid: AtomicU64,
    shm_ring_writer_heartbeat_age_ms: AtomicU64,
    shm_ring_writer_alive: AtomicBool,
    /// The armed round-trip lane's ring path. `None` = solo.
    dac_content_lane: Option<String>,
    dac_content_channel: String,
    dac_content_trim_db_tenths: AtomicI32,
    dac_content_trim_gain_bits: AtomicU32,
    dac_content_serving_fifo: AtomicBool,
    dac_content_fifo_periods: AtomicU64,
    chip_ref_sample_rate: AtomicU64,
    chip_ref_period_frames: AtomicU64,
    chip_ref_buffer_frames: AtomicU64,
    dac_snd_pcm_delay_frames: AtomicU64,
    dac_snd_pcm_delay_sample_ms: AtomicU64,
    chip_ref_queue_depth_periods: AtomicU64,
    chip_ref_queued_frames: AtomicU64,
    chip_ref_frames_written: AtomicU64,
    chip_ref_snd_pcm_delay_frames: AtomicU64,
    chip_ref_snd_pcm_delay_sample_ms: AtomicU64,
    chip_ref_write_underrun_count: AtomicU64,
    chip_ref_write_xrun_count: AtomicU64,
    chip_ref_write_recovery_count: AtomicU64,
    chip_ref_write_error_count: AtomicU64,
    chip_ref_writer_active: AtomicBool,
    chip_ref_terminal_failure: AtomicBool,
    chip_ref_open_error_count: AtomicU64,
    chip_ref_retry_count: AtomicU64,
    chip_ref_dropped_unavailable_periods: AtomicU64,
    chip_ref_dropped_full_periods: AtomicU64,
    chip_ref_dropped_disconnected_periods: AtomicU64,
    chip_ref_last_write_ms: AtomicU64,
    chip_ref_last_enqueued_reference_sequence: AtomicU64,
    chip_ref_last_written_reference_sequence: AtomicU64,
    // The writer's own recent per-write observations (see
    // `CHIP_REF_RECENT_WRITES`), pushed once per completed write (47 Hz at a
    // 1024-frame mix period, 375 Hz at 128). The chip-ref writer is a
    // real-time thread and the state server is not, so the writer only ever
    // `try_lock`s it and this and `sro_estimator` count what it skipped.
    chip_ref_writes: Mutex<ChipRefWriteRing>,
    chip_ref_writes_lock_skips: AtomicU64,
    // Passive SRO (sample-rate-offset) drift estimator (chip-AEC Layer 0).
    // Ticked from `mark_chip_ref_write` — i.e. wherever the chip-ref delay is
    // already sampled — reading the already-stored DAC counters. Observe-only:
    // it never warps audio. Mutex (not atomics) because the estimate is a
    // small struct with a ring buffer.
    sro_estimator: Mutex<SroEstimator>,
    sro_estimator_lock_skips: AtomicU64,
    // Last cumulative `chip_ref_frames_written` fed to the SRO estimator.
    // Decimates the ~50 Hz `mark_chip_ref_write` ticks down to ~1 Hz (the rate
    // the estimator's slope window is tuned for).
    sro_last_fed_chip_ref_frames: AtomicU64,
    content_frames_read: AtomicU64,
    content_empty_period_count: AtomicU64,
    // The live content source's CURRENT run of zero-filled periods and the
    // verdict `ContentFill` draws from it. The cumulative counters above and
    // in `shm_ring`/`dac_content` cannot say "right now", which is what a
    // deaf chain needs a surface to read (#3458).
    content_consecutive_empty_periods: AtomicU64,
    content_deaf: AtomicBool,
    content_partial_period_count: AtomicU64,
    content_eagain_count: AtomicU64,
    dac_frames_written: AtomicU64,
    dac_xrun_count: AtomicU64,
    last_dac_xrun_ms: AtomicU64,
    total_clipped_samples: AtomicU64,
    last_period_clipped_samples: AtomicU64,
    reference_sequence: AtomicU64,
    /// Shares `started_at` as its epoch, so progress is in uptime terms.
    heartbeat: Arc<Heartbeat>,
    // Bonded-member TTS lane. Set once at startup when the
    // socket env is configured; the state server may briefly read
    // enabled:false before run_alsa sets it — harmless.
    tts: OnceLock<(String, TtsMetrics)>,
}

fn trim_db_tenths(trim_db: f32) -> i32 {
    (trim_db * 10.0).round() as i32
}

fn validate_trim_db_tenths(trim_db: f32) -> Result<i32> {
    if !trim_db.is_finite() {
        anyhow::bail!("trim_db must be finite");
    }
    let tenths = trim_db_tenths(trim_db);
    if !(DAC_CONTENT_TRIM_DB_MIN_TENTHS..=DAC_CONTENT_TRIM_DB_MAX_TENTHS).contains(&tenths) {
        anyhow::bail!(
            "trim_db must be between {:.1} and {:.1} dB",
            DAC_CONTENT_TRIM_DB_MIN_TENTHS as f32 / 10.0,
            DAC_CONTENT_TRIM_DB_MAX_TENTHS as f32 / 10.0,
        );
    }
    Ok(tenths)
}

fn trim_gain_bits(trim_db_tenths: i32) -> u32 {
    let trim_db = trim_db_tenths as f32 / 10.0;
    let gain = if trim_db < 0.0 {
        10f32.powf(trim_db / 20.0)
    } else {
        1.0
    };
    gain.to_bits()
}

impl OutputdState {
    /// Latch the kernel-reported scheduling policy. Once per process, from
    /// `main` at startup; later calls are ignored.
    pub fn latch_sched_policy(&self, policy: String) {
        let _ = self.sched_policy.set(policy);
    }

    pub fn sched_policy(&self) -> &str {
        self.sched_policy.get().map_or("unknown", String::as_str)
    }

    pub fn new(config: &Config) -> Self {
        let started_at = Instant::now();
        Self {
            started_at,
            backend: config.backend.as_str().to_string(),
            sched_policy: OnceLock::new(),
            declared_content_format: config.content_format.as_str().to_string(),
            declared_content_channels: u64::from(config.content_channels),
            dac_pcm: config.dac_pcm.clone(),
            declared_dac_format: config.declared_dac_format.as_str().to_string(),
            negotiated_dac_format: OnceLock::new(),
            negotiated_dac_channels: OnceLock::new(),
            chip_ref_pcm: config.chip_ref_pcm.clone(),
            reference_udp_target: config.reference_udp_target.clone(),
            reference_udp_active: AtomicBool::new(false),
            reference_udp_error_count: AtomicU64::new(0),
            reference_udp_dropped_count: AtomicU64::new(0),
            sample_rate: AtomicU64::new(config.sample_rate as u64),
            content_period_frames: AtomicU64::new(config.period_frames as u64),
            dac_period_frames: AtomicU64::new(config.period_frames as u64),
            // Seeded to the period, which is what `set_negotiated` installs at
            // open: there is no ALSA capture ring on the content side any more
            // (ADR-0100), so the honest depth is the SHM ring's own
            // `content.ring.capacity_frames`, published beside this.
            content_buffer_frames: AtomicU64::new(config.period_frames as u64),
            dac_buffer_frames: AtomicU64::new(config.dac_buffer_frames as u64),
            content_bridge_mode: config.content_bridge_mode.as_str().to_string(),
            shm_ring_path: config.shm_ring.clone(),
            shm_ring_slots: AtomicU64::new(
                config
                    .shm_ring
                    .as_ref()
                    .map(|_| u64::from(jasper_ring::RING_SLOTS))
                    .unwrap_or(0),
            ),
            shm_ring_slot_frames: AtomicU64::new(
                config
                    .shm_ring
                    .as_ref()
                    .map(|_| config.period_frames as u64)
                    .unwrap_or(0),
            ),
            shm_ring_wire: OnceLock::new(),
            shm_ring_attached: AtomicBool::new(false),
            shm_ring_occupancy: AtomicU64::new(0),
            shm_ring_frames_read: AtomicU64::new(0),
            shm_ring_startup_empty_reads: AtomicU64::new(0),
            shm_ring_empty_reads: AtomicU64::new(0),
            shm_ring_epoch_resets: AtomicU64::new(0),
            shm_ring_reader_resyncs: AtomicU64::new(0),
            shm_ring_writer_pid: AtomicU64::new(0),
            shm_ring_writer_heartbeat_age_ms: AtomicU64::new(0),
            shm_ring_writer_alive: AtomicBool::new(false),
            dac_content_lane: config.dac_content_ring.clone(),
            dac_content_channel: config.dac_content_channel.as_str().to_string(),
            dac_content_trim_db_tenths: AtomicI32::new(trim_db_tenths(config.dac_content_trim_db)),
            dac_content_trim_gain_bits: AtomicU32::new(trim_gain_bits(trim_db_tenths(
                config.dac_content_trim_db,
            ))),
            dac_content_serving_fifo: AtomicBool::new(false),
            dac_content_fifo_periods: AtomicU64::new(0),
            chip_ref_sample_rate: AtomicU64::new(config.chip_ref_sample_rate as u64),
            chip_ref_period_frames: AtomicU64::new(config.chip_ref_period_frames as u64),
            chip_ref_buffer_frames: AtomicU64::new(config.chip_ref_buffer_frames as u64),
            dac_snd_pcm_delay_frames: AtomicU64::new(OPTIONAL_U64_NONE),
            dac_snd_pcm_delay_sample_ms: AtomicU64::new(NEVER_MS),
            chip_ref_queue_depth_periods: AtomicU64::new(0),
            chip_ref_queued_frames: AtomicU64::new(0),
            chip_ref_frames_written: AtomicU64::new(0),
            chip_ref_snd_pcm_delay_frames: AtomicU64::new(OPTIONAL_U64_NONE),
            chip_ref_snd_pcm_delay_sample_ms: AtomicU64::new(NEVER_MS),
            chip_ref_write_underrun_count: AtomicU64::new(0),
            chip_ref_write_xrun_count: AtomicU64::new(0),
            chip_ref_write_recovery_count: AtomicU64::new(0),
            chip_ref_write_error_count: AtomicU64::new(0),
            chip_ref_writer_active: AtomicBool::new(false),
            chip_ref_terminal_failure: AtomicBool::new(false),
            chip_ref_open_error_count: AtomicU64::new(0),
            chip_ref_retry_count: AtomicU64::new(0),
            chip_ref_dropped_unavailable_periods: AtomicU64::new(0),
            chip_ref_dropped_full_periods: AtomicU64::new(0),
            chip_ref_dropped_disconnected_periods: AtomicU64::new(0),
            chip_ref_last_write_ms: AtomicU64::new(NEVER_MS),
            chip_ref_last_enqueued_reference_sequence: AtomicU64::new(OPTIONAL_U64_NONE),
            chip_ref_last_written_reference_sequence: AtomicU64::new(OPTIONAL_U64_NONE),
            chip_ref_writes: Mutex::new(ChipRefWriteRing::new()),
            chip_ref_writes_lock_skips: AtomicU64::new(0),
            sro_estimator: Mutex::new(SroEstimator::new()),
            sro_estimator_lock_skips: AtomicU64::new(0),
            sro_last_fed_chip_ref_frames: AtomicU64::new(0),
            content_frames_read: AtomicU64::new(0),
            content_empty_period_count: AtomicU64::new(0),
            content_consecutive_empty_periods: AtomicU64::new(0),
            content_deaf: AtomicBool::new(false),
            content_partial_period_count: AtomicU64::new(0),
            content_eagain_count: AtomicU64::new(0),
            dac_frames_written: AtomicU64::new(0),
            dac_xrun_count: AtomicU64::new(0),
            last_dac_xrun_ms: AtomicU64::new(NEVER_MS),
            total_clipped_samples: AtomicU64::new(0),
            last_period_clipped_samples: AtomicU64::new(0),
            reference_sequence: AtomicU64::new(0),
            heartbeat: Arc::new(Heartbeat::starting_at("outputd", started_at)),
            tts: OnceLock::new(),
        }
    }

    pub fn set_tts(&self, socket: String, metrics: TtsMetrics) {
        let _ = self.tts.set((socket, metrics));
    }

    pub fn dac_content_trim_gain(&self) -> f32 {
        f32::from_bits(self.dac_content_trim_gain_bits.load(Ordering::Relaxed))
    }

    pub fn dac_content_trim_db(&self) -> f32 {
        self.dac_content_trim_db_tenths.load(Ordering::Relaxed) as f32 / 10.0
    }

    pub fn set_dac_content_trim_db(&self, trim_db: f32) -> Result<f32> {
        if self.dac_content_lane.is_none() {
            anyhow::bail!("dac_content lane is not enabled");
        }
        let tenths = validate_trim_db_tenths(trim_db)?;
        self.dac_content_trim_db_tenths
            .store(tenths, Ordering::Relaxed);
        self.dac_content_trim_gain_bits
            .store(trim_gain_bits(tenths), Ordering::Relaxed);
        Ok(tenths as f32 / 10.0)
    }

    pub fn set_negotiated(&self, content: NegotiatedPcm, dac: NegotiatedPcm) {
        self.sample_rate
            .store(dac.sample_rate as u64, Ordering::Relaxed);
        self.content_period_frames
            .store(content.period_frames as u64, Ordering::Relaxed);
        self.dac_period_frames
            .store(dac.period_frames as u64, Ordering::Relaxed);
        self.content_buffer_frames
            .store(content.buffer_frames as u64, Ordering::Relaxed);
        self.dac_buffer_frames
            .store(dac.buffer_frames as u64, Ordering::Relaxed);
    }

    /// Record the sample format the final sink negotiated at open.
    ///
    /// Set-once by construction (the ALSA run loop calls it once, right after
    /// the sink opens). A repeat call is ignored rather than fought over:
    /// there is no second negotiation, and `dac.format` is an identity input —
    /// a value that could change under a reader is worse than a stale one.
    pub fn set_dac_format(&self, format: SampleFormat) {
        let _ = self.negotiated_dac_format.set(format.as_str());
    }

    pub fn set_dac_channels(&self, channels: u32) {
        let _ = self.negotiated_dac_channels.set(channels);
    }

    pub fn mark_period(&self, counters: IoCounters, reference_sequence: u64, clipped_samples: u32) {
        let uptime_ms = self.uptime_ms();
        self.content_frames_read
            .store(counters.content_frames_read, Ordering::Relaxed);
        self.content_empty_period_count
            .store(counters.content_empty_period_count, Ordering::Relaxed);
        self.content_partial_period_count
            .store(counters.content_partial_period_count, Ordering::Relaxed);
        self.content_eagain_count
            .store(counters.content_eagain_count, Ordering::Relaxed);
        self.dac_frames_written
            .store(counters.dac_frames_written, Ordering::Relaxed);
        let previous_dac_xruns = self
            .dac_xrun_count
            .swap(counters.dac_xrun_count, Ordering::Relaxed);
        if counters.dac_xrun_count > previous_dac_xruns {
            self.last_dac_xrun_ms.store(uptime_ms, Ordering::Relaxed);
        }
        self.reference_sequence
            .store(reference_sequence, Ordering::Relaxed);
        self.last_period_clipped_samples
            .store(clipped_samples as u64, Ordering::Relaxed);
        self.total_clipped_samples
            .fetch_add(clipped_samples as u64, Ordering::Relaxed);
        self.heartbeat
            .record_progress_at(Duration::from_millis(uptime_ms));
    }

    /// Publish the live content source's zero-fill run (see
    /// [`crate::content_fill::ContentFill`]). Separate from `mark_period`
    /// because the sink's `IoCounters` cannot see the content source at all.
    pub fn mark_content_fill(&self, consecutive_empty_periods: u64, deaf: bool) {
        self.content_consecutive_empty_periods
            .store(consecutive_empty_periods, Ordering::Relaxed);
        self.content_deaf.store(deaf, Ordering::Relaxed);
    }

    /// The watchdog every period path feeds through [`Self::mark_period`].
    pub fn heartbeat(&self) -> &Arc<Heartbeat> {
        &self.heartbeat
    }

    pub fn mark_dac_delay(&self, delay_frames: u64) {
        let uptime_ms = self.uptime_ms();
        self.dac_snd_pcm_delay_frames
            .store(delay_frames, Ordering::Relaxed);
        self.dac_snd_pcm_delay_sample_ms
            .store(uptime_ms, Ordering::Relaxed);
    }

    pub fn mark_chip_ref_queue_admitted(&self, frames: u64) {
        self.chip_ref_queue_depth_periods
            .fetch_add(1, Ordering::Relaxed);
        self.chip_ref_queued_frames
            .fetch_add(frames, Ordering::Relaxed);
    }

    pub fn mark_chip_ref_enqueued(&self, reference_sequence: u64) {
        self.chip_ref_last_enqueued_reference_sequence
            .store(reference_sequence, Ordering::Relaxed);
    }

    pub fn mark_chip_ref_dequeued(&self, frames: u64) {
        subtract_saturating(&self.chip_ref_queue_depth_periods, 1);
        subtract_saturating(&self.chip_ref_queued_frames, frames);
    }

    pub fn mark_chip_ref_dropped_full(&self) {
        self.chip_ref_dropped_full_periods
            .fetch_add(1, Ordering::Relaxed);
    }

    pub fn mark_chip_ref_dropped_disconnected(&self) {
        self.chip_ref_dropped_disconnected_periods
            .fetch_add(1, Ordering::Relaxed);
    }

    pub fn mark_reference_udp_active(&self, active: bool) {
        self.reference_udp_active.store(active, Ordering::Relaxed);
    }

    /// One datagram dropped by a full send buffer. The tap stays ACTIVE: it is
    /// still publishing, just with a hole, and reporting it as inactive would
    /// point an operator at a socket that is working.
    pub fn mark_reference_udp_dropped(&self) {
        self.reference_udp_dropped_count
            .fetch_add(1, Ordering::Relaxed);
    }

    pub fn mark_reference_udp_error(&self) {
        self.reference_udp_active.store(false, Ordering::Relaxed);
        self.reference_udp_error_count
            .fetch_add(1, Ordering::Relaxed);
    }

    pub fn mark_chip_ref_writer_active(&self, active: bool) {
        self.chip_ref_writer_active.store(active, Ordering::Relaxed);
        if active {
            self.chip_ref_terminal_failure
                .store(false, Ordering::Relaxed);
        }
    }

    pub fn mark_chip_ref_terminal_failure(&self) {
        self.chip_ref_writer_active.store(false, Ordering::Relaxed);
        self.chip_ref_terminal_failure
            .store(true, Ordering::Relaxed);
    }

    pub fn mark_chip_ref_open_error(&self) {
        self.chip_ref_writer_active.store(false, Ordering::Relaxed);
        self.chip_ref_open_error_count
            .fetch_add(1, Ordering::Relaxed);
    }

    pub fn mark_chip_ref_retry(&self) {
        self.chip_ref_retry_count.fetch_add(1, Ordering::Relaxed);
    }

    pub fn mark_chip_ref_dropped_unavailable(&self) {
        self.chip_ref_dropped_unavailable_periods
            .fetch_add(1, Ordering::Relaxed);
    }

    pub fn mark_chip_ref_write(&self, event: ChipRefWrite) {
        let ChipRefWrite {
            frames_written,
            delay_frames,
            reference_sequence,
            underruns,
            xruns,
            recoveries,
            write_failed,
        } = event;
        if frames_written > 0 {
            let uptime_ms = self.uptime_ms();
            self.chip_ref_frames_written
                .fetch_add(frames_written, Ordering::Relaxed);
            self.chip_ref_last_write_ms
                .store(uptime_ms, Ordering::Relaxed);
            self.chip_ref_last_written_reference_sequence
                .store(reference_sequence, Ordering::Relaxed);
            if let Some(delay_frames) = delay_frames {
                self.chip_ref_snd_pcm_delay_frames
                    .store(delay_frames, Ordering::Relaxed);
                self.chip_ref_snd_pcm_delay_sample_ms
                    .store(uptime_ms, Ordering::Relaxed);
                // Keep the observation itself, not just the latest value. A
                // reader capped at ~2 STATUS reads/s cannot otherwise see a run
                // of per-write readings on a box whose writer runs at 47-375 Hz
                // (see `CHIP_REF_RECENT_WRITES`). Only writes that produced a
                // delay reading are recorded — a write without one carries no
                // observation. A /state read holding the ring costs this one
                // observation, never a wait.
                match self.chip_ref_writes.try_lock() {
                    Ok(mut ring) => ring.push(ChipRefObservation {
                        uptime_ms,
                        delay_frames,
                        frames_written: self.chip_ref_frames_written.load(Ordering::Relaxed),
                        reference_sequence,
                    }),
                    Err(_) => {
                        self.chip_ref_writes_lock_skips
                            .fetch_add(1, Ordering::Relaxed);
                    }
                }
                // Tick the passive SRO estimator here — the chip-ref delay is
                // freshly sampled. Read the already-stored DAC counters; this
                // never touches the audio path. A fresh chip-ref consumed
                // count (frames_written includes this write) pairs with the
                // most recent DAC snapshot. Both deltas are well below the
                // estimator's monotonicity/plausibility guards.
                let dac_written = self.dac_frames_written.load(Ordering::Relaxed);
                let dac_delay =
                    unpack_optional_u64(self.dac_snd_pcm_delay_frames.load(Ordering::Relaxed));
                let chip_ref_written = self.chip_ref_frames_written.load(Ordering::Relaxed);
                let chip_ref_rate = self.chip_ref_sample_rate.load(Ordering::Relaxed) as u32;
                // Only feed once the DAC has a real delay sample; otherwise the
                // pair is incomplete and the estimator should keep observing.
                if let Some(dac_delay) = dac_delay {
                    // Decimate to ~1 sample/sec. `mark_chip_ref_write` runs once
                    // per chip-ref period (~50 Hz); feeding the estimator that
                    // fast collapses its slope baseline to a fraction of a
                    // second, where snd_pcm_delay measurement jitter swamps the
                    // ppm estimate. The estimator's window is tuned for ~1 Hz,
                    // so only feed once ~1 s of chip-ref frames has elapsed.
                    // `mark_chip_ref_write` is called only from the single
                    // chip-ref writer thread, so this load/compare/store gate
                    // needs no compare-and-swap.
                    // A /state read holding the estimator defers the sample to
                    // the next write: `sro_last_fed` only advances on a feed.
                    let interval = u64::from(chip_ref_rate.max(1));
                    let last_fed = self.sro_last_fed_chip_ref_frames.load(Ordering::Relaxed);
                    if chip_ref_written.saturating_sub(last_fed) >= interval {
                        match self.sro_estimator.try_lock() {
                            Ok(mut est) => {
                                self.sro_last_fed_chip_ref_frames
                                    .store(chip_ref_written, Ordering::Relaxed);
                                est.update(
                                    dac_written,
                                    dac_delay,
                                    chip_ref_written,
                                    delay_frames,
                                    chip_ref_rate,
                                );
                            }
                            Err(_) => {
                                self.sro_estimator_lock_skips
                                    .fetch_add(1, Ordering::Relaxed);
                            }
                        }
                    }
                }
            }
        }
        if underruns > 0 {
            self.chip_ref_write_underrun_count
                .fetch_add(underruns, Ordering::Relaxed);
        }
        if xruns > 0 {
            self.chip_ref_write_xrun_count
                .fetch_add(xruns, Ordering::Relaxed);
        }
        if recoveries > 0 {
            self.chip_ref_write_recovery_count
                .fetch_add(recoveries, Ordering::Relaxed);
        }
        if write_failed {
            self.chip_ref_write_error_count
                .fetch_add(1, Ordering::Relaxed);
        }
    }

    pub fn mark_dac_content(&self, metrics: DacContentMetrics) {
        self.dac_content_serving_fifo
            .store(metrics.serving_fifo, Ordering::Relaxed);
        self.dac_content_fifo_periods
            .store(metrics.fifo_periods, Ordering::Relaxed);
    }

    /// Publish the SHM ring reader's
    /// per-period metrics for `/state.shm_ring`. No-op cost when the ring is
    /// unconfigured (the caller only calls this in the ShmRing arm).
    pub fn mark_shm_ring(&self, metrics: RingMetrics) {
        self.shm_ring_attached
            .store(metrics.attached, Ordering::Relaxed);
        self.shm_ring_occupancy
            .store(metrics.occupancy, Ordering::Relaxed);
        self.shm_ring_frames_read
            .store(metrics.frames_read, Ordering::Relaxed);
        self.shm_ring_startup_empty_reads
            .store(metrics.startup_empty_reads, Ordering::Relaxed);
        self.shm_ring_empty_reads
            .store(metrics.empty_reads, Ordering::Relaxed);
        self.shm_ring_epoch_resets
            .store(metrics.epoch_resets, Ordering::Relaxed);
        self.shm_ring_reader_resyncs
            .store(metrics.reader_resyncs, Ordering::Relaxed);
        self.shm_ring_writer_pid
            .store(metrics.writer_pid, Ordering::Relaxed);
        self.shm_ring_writer_heartbeat_age_ms
            .store(metrics.writer_heartbeat_age_ms, Ordering::Relaxed);
        self.shm_ring_writer_alive
            .store(metrics.writer_alive, Ordering::Relaxed);
        if metrics.slot_frames != 0 {
            self.shm_ring_slot_frames
                .store(metrics.slot_frames as u64, Ordering::Relaxed);
        }
        if metrics.n_slots != 0 {
            self.shm_ring_slots
                .store(metrics.n_slots as u64, Ordering::Relaxed);
        }
    }

    /// Publish the attached ring's wire — see the [`Self::shm_ring_wire`] field
    /// for where the two values come from, why they cannot disagree with the
    /// declaration, and why marking it a second time is a programming error
    /// rather than an update.
    ///
    /// Called ONCE, beside the first [`Self::mark_shm_ring`], rather than per
    /// period: the wire is fixed for the reader's lifetime, so re-publishing it
    /// 375 times a second would be a store that can never change a byte.
    pub fn mark_shm_ring_wire(&self, format: SampleFormat, channels: u16) {
        let _ = self
            .shm_ring_wire
            .set((format.as_str(), u64::from(channels)));
    }

    pub fn snapshot_json(&self) -> String {
        self.snapshot(self.uptime_ms()).to_string()
    }

    fn uptime_ms(&self) -> u64 {
        self.started_at.elapsed().as_millis() as u64
    }
}

pub struct StateServer {
    transport: UdsCommandServer,
    state: Arc<OutputdState>,
}

impl StateServer {
    pub fn bind(socket_path: PathBuf, state: Arc<OutputdState>) -> Result<Self> {
        if let Some(parent) = socket_path.parent() {
            std::fs::create_dir_all(parent).with_context(|| {
                format!("creating outputd state socket parent {}", parent.display())
            })?;
        }
        let transport = UdsCommandServer::bind(socket_path.clone(), "outputd", COMMAND_LIMITS)
            .with_context(|| format!("binding outputd STATUS socket {}", socket_path.display()))?;
        Ok(Self { transport, state })
    }

    pub fn run(&self, shutdown: &AtomicBool) -> Result<()> {
        self.transport
            .serve(shutdown, |command| self.response_for_command(command));
        Ok(())
    }

    fn response_for_command(&self, command: &str) -> String {
        if command == "STATUS" {
            self.state.snapshot_json()
        } else if let Some(raw) = command.strip_prefix("SET_DAC_CONTENT_TRIM_DB ") {
            let raw = raw.trim();
            match raw.parse::<f32>() {
                Ok(trim_db) => match self.state.set_dac_content_trim_db(trim_db) {
                    Ok(applied) => json!({ "ok": true, "trim_db": round_to(applied.into(), 1) }),
                    Err(e) => json!({ "error": e.to_string() }),
                },
                Err(_) => json!({ "error": "trim_db must be a number", "received": raw }),
            }
            .to_string()
        } else {
            json!({ "error": "unknown command", "received": command }).to_string()
        }
    }
}

fn unpack_optional_u64(value: u64) -> Option<u64> {
    if value == OPTIONAL_U64_NONE {
        None
    } else {
        Some(value)
    }
}

/// Milliseconds at three decimals, `None` while the sample rate is unknown.
fn frames_to_ms_opt(frames: Option<u64>, sample_rate: u64) -> Option<f64> {
    if sample_rate == 0 {
        return None;
    }
    frames.map(|frames| round_to(frames as f64 * 1000.0 / sample_rate as f64, 3))
}

fn subtract_saturating(value: &AtomicU64, delta: u64) {
    let _ = value.fetch_update(Ordering::Relaxed, Ordering::Relaxed, |current| {
        Some(current.saturating_sub(delta))
    });
}

fn rate_per_hour(count: u64, uptime_ms: u64) -> f64 {
    if count == 0 || uptime_ms == 0 {
        return 0.0;
    }
    (count as f64) * 3_600_000.0 / (uptime_ms as f64)
}

#[cfg(test)]
pub(crate) mod tests {
    use super::*;
    use crate::config::{BackendMode, Config, ContentBridgeMode};
    use serde_json::Value;

    pub(crate) fn test_config() -> Config {
        Config {
            backend: BackendMode::Alsa,
            content_channels: 2,
            content_format: SampleFormat::S16Le,
            dac_pcm: "outputd_dac".to_string(),
            declared_dac_format: SampleFormat::S16Le,
            sample_rate: 48_000,
            period_frames: 1024,
            dac_buffer_frames: 3072,
            // The one transport, deliberately left UNATTACHED: `shm_ring:
            // None` is what makes the default-off blocks below reachable.
            content_bridge_mode: ContentBridgeMode::ShmRing,
            shm_ring: None,
            chip_ref_pcm: None,
            chip_ref_sample_rate: 16_000,
            chip_ref_period_frames: crate::config::CHIP_REF_PERIOD_FRAMES,
            chip_ref_buffer_frames: crate::config::CHIP_REF_BUFFER_FRAMES,
            reference_udp_target: None,
            control_socket_path: None,
            dac_content_ring: None,
            dac_content_channel: crate::dac_content::ChannelPick::Stereo,
            dac_content_trim_db: 0.0,
            tts_socket_path: None,
            tts_program_duck_db: -25.0,
            active_lane: false,
            ring_active_endpoint: false,
        }
    }

    fn test_state_server(state: Arc<OutputdState>) -> StateServer {
        static NEXT_SOCKET_ID: AtomicU64 = AtomicU64::new(0);

        let id = NEXT_SOCKET_ID.fetch_add(1, Ordering::Relaxed);
        // Keep the AF_UNIX path short on macOS (sun_path is only 104 bytes).
        let path = PathBuf::from(format!("/tmp/jts-outputd-{}-{id}.sock", std::process::id()));
        let server = StateServer::bind(path.clone(), state).expect("bind test state server");
        // handle_connection only needs the state; unlink the otherwise-unused
        // listener path immediately so a test panic cannot leave filesystem
        // residue behind. The bound listener remains valid until server drops.
        std::fs::remove_file(path).expect("unlink test state socket");
        server
    }

    fn exchange_command(server: &StateServer, command: &[u8]) -> String {
        use std::io::{Read, Write};
        use std::net::Shutdown;
        use std::os::unix::net::UnixStream;

        let (mut client, server_stream) = UnixStream::pair().expect("socket pair");
        client.write_all(command).expect("write command");
        client
            .shutdown(Shutdown::Write)
            .expect("finish command write");
        COMMAND_LIMITS
            .handle_connection(server_stream, |cmd| server.response_for_command(cmd))
            .expect("handle command");

        let mut response = String::new();
        client.read_to_string(&mut response).expect("read response");
        response
    }

    fn parse(json: &str) -> Value {
        serde_json::from_str(json).expect("valid JSON")
    }

    fn status(state: &OutputdState) -> Value {
        parse(&state.snapshot_json())
    }

    #[test]
    fn negotiated_dac_channels_leave_the_ring_at_the_lane_width() {
        let state = OutputdState::new(&Config {
            content_channels: 3,
            shm_ring: Some("/dev/shm/jts-ring/active-content.ring".to_string()),
            ..test_config()
        });
        let before = status(&state);
        assert_eq!(before["dac"]["channels"], 3);
        assert_eq!(before["shm_ring"]["channels"], 3);
        state.set_dac_channels(4);
        state.mark_shm_ring_wire(SampleFormat::S32Le, 3);
        let after = status(&state);
        assert_eq!(after["dac"]["channels"], 4);
        assert_eq!(after["shm_ring"]["channels"], 3);
    }

    /// The fixture's lines are also what the committed contract is derived from.
    #[test]
    fn scripted_snapshots_match_the_committed_fixture() {
        let mut expected = include_str!("../../../tests/fixtures/outputd-snapshots.jsonl").lines();
        let mut capture = |state: &OutputdState| {
            assert_eq!(expected.next().map(parse), Some(state.snapshot(120_000)));
        };
        for cfg in [
            test_config(),
            Config {
                shm_ring: Some("/dev/shm/jts-ring/content.ring".to_string()),
                ..test_config()
            },
            Config {
                content_bridge_mode: ContentBridgeMode::DacContentRing,
                dac_content_ring: Some("/dev/shm/jts-ring/dac-content.ring".to_string()),
                dac_content_channel: crate::dac_content::ChannelPick::Right,
                dac_content_trim_db: -3.5,
                ..test_config()
            },
            Config {
                shm_ring: Some("/dev/shm/jts-ring/active-content.ring".to_string()),
                chip_ref_pcm: Some("hw:CARD=Array,DEV=0".to_string()),
                reference_udp_target: Some("127.0.0.1:18200".to_string()),
                ring_active_endpoint: true,
                content_channels: 4,
                ..test_config()
            },
        ] {
            let state = OutputdState::new(&cfg);
            capture(&state);
            state.latch_sched_policy("SCHED_FIFO".to_string());
            state.set_dac_format(SampleFormat::S24_3Le);
            state.set_dac_channels(4);
            state.mark_period(
                IoCounters {
                    content_frames_read: 8192,
                    dac_frames_written: 12288,
                    content_empty_period_count: 3,
                    content_partial_period_count: 5,
                    content_eagain_count: 7,
                    dac_xrun_count: 13,
                },
                41,
                17,
            );
            state.mark_content_fill(19, true);
            state.mark_dac_delay(257);
            state.mark_shm_ring_wire(SampleFormat::S32Le, 4);
            state.mark_shm_ring(RingMetrics {
                attached: true,
                occupancy: 1,
                frames_read: 8192,
                startup_empty_reads: 3,
                empty_reads: 5,
                epoch_resets: 7,
                reader_resyncs: 11,
                writer_pid: 4242,
                writer_heartbeat_age_ms: u64::MAX,
                writer_alive: false,
                n_slots: 2,
                slot_frames: 1024,
                ..RingMetrics::default()
            });
            state.mark_dac_content(DacContentMetrics {
                serving_fifo: true,
                fifo_periods: 23,
            });
            let metrics = TtsMetrics::new(96_000);
            metrics.pending_frames.store(123, Ordering::Relaxed);
            metrics.flushed_frames.store(7, Ordering::Relaxed);
            state.set_tts("/run/jasper-outputd/tts.sock".to_string(), metrics);
            state.mark_reference_udp_active(true);
            state.mark_reference_udp_dropped();
            state.mark_chip_ref_queue_admitted(320);
            state.mark_chip_ref_enqueued(41);
            state.mark_chip_ref_dropped_full();
            state.mark_chip_ref_dropped_disconnected();
            state.mark_chip_ref_write(ChipRefWrite {
                frames_written: 640,
                delay_frames: Some(83),
                reference_sequence: 37,
                underruns: 3,
                xruns: 5,
                recoveries: 7,
                write_failed: false,
            });
            for timestamp in [
                &state.last_dac_xrun_ms,
                &state.dac_snd_pcm_delay_sample_ms,
                &state.chip_ref_snd_pcm_delay_sample_ms,
                &state.chip_ref_last_write_ms,
            ] {
                timestamp.store(119_000, Ordering::Relaxed);
            }
            state
                .heartbeat()
                .record_progress_at(Duration::from_millis(119_000));
            {
                let mut ring = state.chip_ref_writes.lock().unwrap();
                for entry in &mut ring.entries {
                    entry.uptime_ms = 119_000;
                }
            }
            capture(&state);
            state.mark_chip_ref_open_error();
            state.mark_chip_ref_retry();
            capture(&state);
            state.mark_chip_ref_terminal_failure();
            capture(&state);
            state.mark_chip_ref_writer_active(true);
            {
                let mut estimator = state.sro_estimator.lock().unwrap();
                for step in 1..=40u64 {
                    estimator.update(step * 48_000, 257, step * 16_000, 83, 16_000);
                }
            }
            capture(&state);
        }
        assert!(expected.next().is_none());
    }

    /// What the Python STATUS readers are checked against.
    #[test]
    fn status_contract_is_committed() {
        let derived = jasper_daemon::json::status_contract(
            include_str!("../../../tests/fixtures/outputd-snapshots.jsonl").lines(),
        )
        .unwrap();
        assert_eq!(derived, include_str!("../status-contract.json"));
    }

    /// The real-time chip-ref writer never waits on a lock a /state read holds:
    /// it skips that update, counts it, and the next write feeds the estimator.
    #[test]
    fn a_held_status_lock_costs_the_chip_ref_writer_a_counted_skip_not_a_wait() {
        let state = OutputdState::new(&test_config());
        state.mark_dac_delay(257);
        let write = ChipRefWrite {
            frames_written: 16_000,
            delay_frames: Some(83),
            reference_sequence: 1,
            underruns: 0,
            xruns: 0,
            recoveries: 0,
            write_failed: false,
        };
        {
            let _ring = state.chip_ref_writes.lock().unwrap();
            let _estimator = state.sro_estimator.lock().unwrap();
            state.mark_chip_ref_write(write);
        }
        let skips = status(&state)["rt_lock_skips"].clone();
        assert_eq!(skips["chip_ref_writes"], 1);
        assert_eq!(skips["sro_estimator"], 1);
        assert_eq!(
            state.sro_last_fed_chip_ref_frames.load(Ordering::Relaxed),
            0
        );

        state.mark_chip_ref_write(ChipRefWrite {
            frames_written: 1,
            ..write
        });
        assert_eq!(
            state.sro_last_fed_chip_ref_frames.load(Ordering::Relaxed),
            16_001
        );
    }

    #[test]
    fn state_server_wire_contract_returns_valid_json_for_status_trim_and_errors() {
        let cfg = Config {
            dac_content_ring: Some(crate::config::DEFAULT_DAC_CONTENT_RING_PATH.to_string()),
            dac_content_channel: crate::dac_content::ChannelPick::Left,
            ..test_config()
        };
        let state = Arc::new(OutputdState::new(&cfg));
        let server = test_state_server(Arc::clone(&state));

        let status = parse(&exchange_command(&server, b"STATUS\n"));
        assert_eq!(status["backend"].as_str(), Some("alsa"));

        let applied = parse(&exchange_command(
            &server,
            b"SET_DAC_CONTENT_TRIM_DB -3.54\n",
        ));
        assert_eq!(applied, json!({ "ok": true, "trim_db": -3.5 }));
        assert_eq!(state.dac_content_trim_db(), -3.5);

        let malformed = parse(&exchange_command(
            &server,
            b"SET_DAC_CONTENT_TRIM_DB nope\n",
        ));
        assert_eq!(malformed["received"], "nope");
        assert!(malformed["error"].is_string());

        let unknown = parse(&exchange_command(&server, b"NOT_A_COMMAND\n"));
        assert_eq!(unknown["error"], "unknown command");
        assert_eq!(unknown["received"], "NOT_A_COMMAND");
    }

    #[test]
    fn sched_policy_is_unknown_until_main_latches_the_kernels_answer() {
        let state = OutputdState::new(&test_config());
        assert_eq!(status(&state)["sched_policy"], "unknown");
        state.latch_sched_policy("SCHED_FIFO".to_string());
        state.latch_sched_policy("SCHED_OTHER".to_string());
        assert_eq!(status(&state)["sched_policy"], "SCHED_FIFO");
    }

    /// `dac.format` is a chip-AEC alignment identity input: the declaration until
    /// the sink opens, then the first negotiated format for the whole process.
    /// Neither it nor the content hop takes the other's width.
    #[test]
    fn dac_format_is_the_declaration_until_the_first_negotiation() {
        for (dac, content, dac_name, content_name) in [
            (SampleFormat::S32Le, SampleFormat::S16Le, "S32_LE", "S16_LE"),
            (
                SampleFormat::S24_3Le,
                SampleFormat::S24_3Le,
                "S24_3LE",
                "S24_3LE",
            ),
            (SampleFormat::S16Le, SampleFormat::S32Le, "S16_LE", "S32_LE"),
        ] {
            let state = OutputdState::new(&Config {
                declared_dac_format: dac,
                content_format: content,
                ..test_config()
            });
            assert_eq!(status(&state)["dac"]["format"], dac_name);
            for negotiated in [SampleFormat::S24_3Le, SampleFormat::S16Le] {
                state.set_dac_format(negotiated);
                assert_eq!(status(&state)["dac"]["format"], "S24_3LE");
                assert_eq!(status(&state)["content"]["format"], content_name);
            }
        }
    }

    /// A reader that has not attached reports no geometry; the configured one stands.
    #[test]
    fn an_unattached_ring_keeps_the_configured_geometry() {
        let state = OutputdState::new(&Config {
            shm_ring: Some("/dev/shm/jts-ring/content.ring".to_string()),
            ..test_config()
        });
        state.mark_shm_ring(RingMetrics {
            writer_heartbeat_age_ms: 12,
            ..RingMetrics::default()
        });
        let ring = &status(&state)["shm_ring"];
        assert_eq!(ring["slots"], 2);
        assert_eq!(ring["slot_frames"], 1024);
        assert_eq!(ring["writer_heartbeat_age_ms"], 12);
    }

    /// The ring wire is DATA, not two constants spelled into the emitter.
    ///
    /// The stereo case above cannot tell a published wire from a hardcoded one:
    /// `S16_LE` and `2` are also this crate's defaults everywhere else. A wide
    /// roleful shape shares neither value with the declaration it was built
    /// from, so it is what pins that both axes carry what the reader reports.
    #[test]
    fn snapshot_json_shm_ring_reports_a_wide_wire_as_the_reader_holds_it() {
        let cfg = Config {
            content_bridge_mode: ContentBridgeMode::ShmRing,
            content_channels: 6,
            content_format: SampleFormat::S32Le,
            shm_ring: Some("/dev/shm/jts-ring/content.ring".to_string()),
            ..test_config()
        };
        let state = OutputdState::new(&cfg);
        state.mark_shm_ring_wire(SampleFormat::S32Le, 6);
        state.mark_shm_ring(RingMetrics {
            attached: true,
            n_slots: 4,
            slot_frames: 1024,
            ..RingMetrics::default()
        });
        let ring = status(&state)["shm_ring"].clone();
        assert_eq!(ring["format"], "S32_LE");
        assert_eq!(ring["channels"], 6);
        assert_eq!(ring["slots"], 4);
        assert_eq!(ring["slot_frames"], 1024);

        // Marking a SECOND time is a programming error and is dropped — both
        // axes together, because they are one cell. A spurious re-mark must not
        // be able to replace the wire a live reader is running, and a pair in
        // two cells could land half of one.
        state.mark_shm_ring_wire(SampleFormat::S16Le, 2);
        let ring = status(&state)["shm_ring"].clone();
        assert_eq!(ring["format"], "S32_LE");
        assert_eq!(ring["channels"], 6);
    }

    #[test]
    fn dac_content_trim_can_update_live_without_restarting_outputd() {
        let cfg = Config {
            dac_content_ring: Some(crate::config::DEFAULT_DAC_CONTENT_RING_PATH.to_string()),
            dac_content_channel: crate::dac_content::ChannelPick::Right,
            dac_content_trim_db: 0.0,
            ..test_config()
        };
        let state = OutputdState::new(&cfg);

        assert_eq!(state.dac_content_trim_db(), 0.0);
        assert_eq!(state.dac_content_trim_gain(), 1.0);

        assert_eq!(state.set_dac_content_trim_db(-3.54).unwrap(), -3.5);

        let expected_gain = 10f32.powf(-3.5 / 20.0);
        assert_eq!(state.dac_content_trim_db(), -3.5);
        assert!((state.dac_content_trim_gain() - expected_gain).abs() < 0.000_001);
        assert_eq!(status(&state)["dac_content"]["trim_db"], -3.5);
    }

    #[test]
    fn dac_content_trim_live_update_rejects_disabled_or_boosting_lane() {
        let state = OutputdState::new(&test_config());
        assert!(state.set_dac_content_trim_db(-1.0).is_err());

        let cfg = Config {
            dac_content_ring: Some(crate::config::DEFAULT_DAC_CONTENT_RING_PATH.to_string()),
            dac_content_channel: crate::dac_content::ChannelPick::Left,
            ..test_config()
        };
        let state = OutputdState::new(&cfg);
        assert!(state.set_dac_content_trim_db(0.1).is_err());
        assert!(state.set_dac_content_trim_db(-24.1).is_err());
        assert!(state.set_dac_content_trim_db(f32::NAN).is_err());
        assert_eq!(state.dac_content_trim_db(), 0.0);
    }

    #[test]
    fn snapshot_json_accumulates_clipping() {
        let state = OutputdState::new(&test_config());
        state.mark_period(IoCounters::default(), 1, 2);
        state.mark_period(IoCounters::default(), 2, 5);

        let mix = &status(&state)["mix"];
        assert_eq!(mix["last_period_clipped_samples"], 5);
        assert_eq!(mix["clipped_samples"], 7);
    }

    #[test]
    fn the_chip_ref_queue_drains_and_the_lag_follows_the_mix() {
        let state = OutputdState::new(&test_config());
        state.mark_period(IoCounters::default(), 12, 0);
        state.mark_chip_ref_queue_admitted(320);
        state.mark_chip_ref_queue_admitted(320);
        state.mark_chip_ref_dequeued(320);
        state.mark_chip_ref_write(ChipRefWrite {
            frames_written: 320,
            reference_sequence: 10,
            ..ChipRefWrite::default()
        });
        state.mark_chip_ref_dropped_unavailable();
        let writer = &status(&state)["reference_outputs"]["chip_ref_writer"];
        assert_eq!(writer["queue_depth_periods"], 1);
        assert_eq!(writer["queued_frames"], 320);
        assert_eq!(writer["reference_sequence_lag"], 2);
        assert_eq!(writer["dropped_periods_while_unavailable"], 1);
    }

    /// `jasper-aec-init` resolves SYS_DELAY from a run of per-write delay
    /// readings, and one STATUS read has to carry the run.
    #[test]
    fn snapshot_json_reports_the_chip_ref_writers_recent_observations() {
        let cfg = Config {
            chip_ref_pcm: Some("plughw:CARD=Array,DEV=0".to_string()),
            ..test_config()
        };
        let state = OutputdState::new(&cfg);
        // The last write has no delay reading, so it is no observation.
        for (sequence, delay_frames) in [Some(400), Some(401), Some(402), None].iter().enumerate() {
            state.mark_chip_ref_write(ChipRefWrite {
                frames_written: 128,
                delay_frames: *delay_frames,
                reference_sequence: sequence as u64,
                ..ChipRefWrite::default()
            });
        }
        let status = status(&state);
        let writer = &status["reference_outputs"]["chip_ref_writer"];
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
        // The newest observation and the writer-level delay sample are the same
        // write, so their ages share one base.
        assert_eq!(writes[2]["age_ms"], writer["snd_pcm_delay_sample_age_ms"]);
    }

    #[test]
    fn the_chip_ref_write_ring_keeps_the_newest_entries_and_never_grows() {
        // Fixed allocation is the contract: outputd runs under mlockall, so the
        // ring evicts rather than growing. Eviction is also what keeps one
        // outlier from sitting in the reader's window forever.
        let mut ring = ChipRefWriteRing::new();
        for index in 0..(CHIP_REF_RECENT_WRITES as u64 * 2 + 7) {
            ring.push(ChipRefObservation {
                uptime_ms: index,
                delay_frames: index,
                frames_written: index,
                reference_sequence: index,
            });
        }
        let mut out = Vec::with_capacity(CHIP_REF_RECENT_WRITES);
        ring.copy_into(&mut out);

        assert_eq!(out.len(), CHIP_REF_RECENT_WRITES);
        let newest = CHIP_REF_RECENT_WRITES as u64 * 2 + 6;
        assert_eq!(out[CHIP_REF_RECENT_WRITES - 1].frames_written, newest);
        assert_eq!(
            out[0].frames_written,
            newest - CHIP_REF_RECENT_WRITES as u64 + 1
        );
        for pair in out.windows(2) {
            assert!(pair[0].frames_written < pair[1].frames_written);
        }
    }

    #[test]
    fn chip_ref_writer_status_tracks_recoverable_and_terminal_failures() {
        let cfg = Config {
            chip_ref_pcm: Some("plughw:CARD=Array,DEV=0".to_string()),
            ..test_config()
        };
        let state = OutputdState::new(&cfg);
        let writer_status =
            || status(&state)["reference_outputs"]["chip_ref_writer"]["status"].take();
        assert_eq!(writer_status(), "connecting");

        state.mark_chip_ref_write(ChipRefWrite {
            write_failed: true,
            ..ChipRefWrite::default()
        });
        assert_eq!(writer_status(), "degraded");

        state.mark_chip_ref_terminal_failure();
        assert_eq!(writer_status(), "failed");

        state.mark_chip_ref_writer_active(true);
        assert_eq!(writer_status(), "active");
    }

    #[test]
    fn snapshot_json_aec_clock_locks_and_classifies_drift() {
        let cfg = Config {
            chip_ref_pcm: Some("plughw:CARD=Array,DEV=0".to_string()),
            ..test_config()
        };
        let state = OutputdState::new(&cfg);
        // Drive enough paired DAC + chip-ref snapshots for the estimator to
        // lock. The DAC runs ~50 ppm fast relative to the 16 kHz chip ref.
        // Round the CUMULATIVE DAC target each step so the integer counter
        // tracks the true ppm (per-step rounding would bias the slope).
        for step in 1..=40u64 {
            let dac_written = (48_000.0 * step as f64 * (1.0 + 50.0 / 1.0e6)).round() as u64;
            // The DAC counters land via the playback-loop marks...
            state.mark_period(
                IoCounters {
                    dac_frames_written: dac_written,
                    ..IoCounters::default()
                },
                1,
                0,
            );
            state.mark_dac_delay(1024);
            // ...and the chip-ref write ticks the estimator with both pairs.
            state.mark_chip_ref_write(ChipRefWrite {
                frames_written: 16_000,
                delay_frames: Some(320),
                ..ChipRefWrite::default()
            });
        }
        let clock = &status(&state)["reference_outputs"]["aec_clock"];
        assert_eq!(clock["sro_estimator_status"], "locked");
        assert_eq!(clock["verdict"], "compensable");
        let sro_ppm = clock["chip_ref_sro_ppm"].as_f64().unwrap();
        assert!((sro_ppm - 50.0).abs() < 1.0, "{sro_ppm}");
    }

    #[test]
    fn aec_clock_decimates_sub_interval_chip_ref_writes() {
        // In production `mark_chip_ref_write` fires ~50 Hz, one ~320-frame
        // chip-ref period per call. The estimator must be fed only ~1 Hz, so
        // many sub-interval writes must NOT accumulate enough samples to lock:
        // without decimation 100 feeds would lock; with it ~2 feeds stay
        // observing. This pins the decimation gate.
        let cfg = Config {
            chip_ref_pcm: Some("plughw:CARD=Array,DEV=0".to_string()),
            ..test_config()
        };
        let state = OutputdState::new(&cfg);
        let mut dac: u64 = 0;
        for _ in 0..100u64 {
            dac += 960; // 48k/16k ratio, clock-coherent
            state.mark_period(
                IoCounters {
                    dac_frames_written: dac,
                    ..IoCounters::default()
                },
                1,
                0,
            );
            state.mark_dac_delay(1024);
            state.mark_chip_ref_write(ChipRefWrite {
                frames_written: 320,
                delay_frames: Some(320),
                ..ChipRefWrite::default()
            });
        }
        let clock = &status(&state)["reference_outputs"]["aec_clock"];
        assert_eq!(clock["sro_estimator_status"], "observing");
    }
}
