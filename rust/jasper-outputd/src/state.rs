// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

//! Local control socket for outputd observability and cheap runtime knobs, one command
//! per connection: `STATUS\n` returns a compact JSON snapshot,
//! `SET_DAC_CONTENT_TRIM_DB <db>\n` updates the pair-balance trim, and a malformed
//! command returns a JSON error.

#[path = "snapshot.rs"]
mod snapshot;

use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, AtomicI32, AtomicU32, AtomicU64, Ordering};
use std::sync::{Arc, Mutex, OnceLock, PoisonError};
use std::time::{Duration, Instant};

use anyhow::{Context, Result};

use crate::alsa_backend::{IoCounters, NegotiatedPcm};
use crate::chip_ref_stats::{ChipRefStats, ChipRefWrite};
use crate::config::{Config, ContentSource};
use crate::dac_content::DacContentMetrics;
use crate::tts::TtsMetrics;
use crate::types::SampleFormat;
use jasper_daemon::json::{round_to, NEVER_MS};
use jasper_daemon::uds::{CommandLimits, UdsCommandServer};
use jasper_daemon::Heartbeat;
use jasper_ring::RingMetrics;
use serde_json::json;

/// What one control exchange may cost outputd's single server thread. The longest
/// production command is a short trim update.
const COMMAND_LIMITS: CommandLimits = CommandLimits {
    max_command_bytes: 256,
    read_timeout: Duration::from_secs(2),
};
pub(crate) const OPTIONAL_U64_NONE: u64 = u64::MAX;
const DAC_CONTENT_TRIM_DB_MIN_TENTHS: i32 = -240;
const DAC_CONTENT_TRIM_DB_MAX_TENTHS: i32 = 0;

/// A gauge block the audio thread publishes once per period. It only ever
/// `try_lock`s: a publish that meets a STATUS read is dropped, and the next
/// period carries the same cumulative counters.
#[derive(Default)]
struct GaugeCell<T>(Mutex<T>);

impl<T: Copy> GaugeCell<T> {
    fn publish(&self, update: impl FnOnce(&mut T)) {
        if let Ok(mut held) = self.0.try_lock() {
            update(&mut held);
        }
    }

    fn read(&self) -> T {
        *self.0.lock().unwrap_or_else(PoisonError::into_inner)
    }
}

pub struct OutputdState {
    started_at: Instant,
    backend: String,
    /// The scheduler policy the KERNEL gave this process, not the one the unit asks
    /// for.
    sched_policy: OnceLock<String>,
    /// The DECLARED content-hop channel count (`Config::content_channels`): what
    /// `shm_ring.channels` reports before the reader attaches.
    declared_content_channels: u64,
    dac_pcm: String,
    /// The registry-DECLARED format of the final hardware edge. `dac.format` reports it
    /// only UNTIL outputd opens an edge of its own; the fake backend never does.
    declared_dac_format: String,
    /// The format read back from the installed `hw_params`, written once, at open.
    /// `dac.format` reports it from then on: the chip-AEC alignment identity must
    /// certify the edge outputd is running, never a declaration.
    negotiated_dac_format: OnceLock<&'static str>,
    negotiated_dac_channels: OnceLock<u32>,
    chip_ref_pcm: Option<String>,
    reference_udp_target: Option<String>,
    reference_udp_active: AtomicBool,
    reference_udp_error_count: AtomicU64,
    // Datagrams the socket refused with `WouldBlock`: the tap must never stall the DAC,
    // so a full send buffer drops the period, and only this count shows the hole
    // (#3509).
    reference_udp_dropped_count: AtomicU64,
    dac_period_frames: AtomicU64,
    dac_buffer_frames: AtomicU64,
    content_source: ContentSource,
    shm_ring: GaugeCell<RingMetrics>,
    /// The attached ring's wire (format, channels), from the reader via
    /// [`Self::mark_shm_ring_wire`]. ONE cell, so a snapshot never mixes an attached
    /// axis with a declared one; a second mark is dropped, so it cannot REPLACE the
    /// wire a live reader is running.
    ///
    /// Until a reader exists, both axes report the DECLARATION: the control socket is
    /// served before `run_alsa` builds the reader, and the fake backend never builds
    /// one.
    shm_ring_wire: OnceLock<(&'static str, u64)>,
    dac_content_trim_db_tenths: AtomicI32,
    dac_content_trim_gain_bits: AtomicU32,
    dac_content: GaugeCell<DacContentMetrics>,
    dac_snd_pcm_delay_frames: AtomicU64,
    dac_snd_pcm_delay_sample_ms: AtomicU64,
    pub chip_ref: ChipRefStats,
    // The live source's CURRENT run of zero-filled periods and the `ContentFill`
    // verdict on it; the cumulative counters cannot say "right now" (#3458).
    content_consecutive_empty_periods: AtomicU64,
    content_deaf: AtomicBool,
    dac_frames_written: AtomicU64,
    dac_xrun_count: AtomicU64,
    last_dac_xrun_ms: AtomicU64,
    total_clipped_samples: AtomicU64,
    last_period_clipped_samples: AtomicU64,
    reference_sequence: AtomicU64,
    /// Shares `started_at` as its epoch, so progress is in uptime terms.
    heartbeat: Arc<Heartbeat>,
    // Set once at startup when the bonded member's socket env is configured; a STATUS
    // read before that reports enabled:false.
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
            dac_period_frames: AtomicU64::new(config.period_frames as u64),
            dac_buffer_frames: AtomicU64::new(config.dac_buffer_frames as u64),
            content_source: config.content_source.clone(),
            shm_ring: GaugeCell(Mutex::new(RingMetrics {
                n_slots: jasper_ring::RING_SLOTS,
                slot_frames: config.period_frames,
                ..Default::default()
            })),
            shm_ring_wire: OnceLock::new(),
            dac_content_trim_db_tenths: AtomicI32::new(trim_db_tenths(config.dac_content_trim_db)),
            dac_content_trim_gain_bits: AtomicU32::new(trim_gain_bits(trim_db_tenths(
                config.dac_content_trim_db,
            ))),
            dac_content: GaugeCell::default(),
            dac_snd_pcm_delay_frames: AtomicU64::new(OPTIONAL_U64_NONE),
            dac_snd_pcm_delay_sample_ms: AtomicU64::new(NEVER_MS),
            chip_ref: ChipRefStats::new(),
            content_consecutive_empty_periods: AtomicU64::new(0),
            content_deaf: AtomicBool::new(false),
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
        if !matches!(self.content_source, ContentSource::DacContent(_)) {
            anyhow::bail!("dac_content lane is not enabled");
        }
        let tenths = validate_trim_db_tenths(trim_db)?;
        self.dac_content_trim_db_tenths
            .store(tenths, Ordering::Relaxed);
        self.dac_content_trim_gain_bits
            .store(trim_gain_bits(tenths), Ordering::Relaxed);
        Ok(tenths as f32 / 10.0)
    }

    pub fn set_negotiated(&self, dac: NegotiatedPcm) {
        self.dac_period_frames
            .store(dac.period_frames as u64, Ordering::Relaxed);
        self.dac_buffer_frames
            .store(dac.buffer_frames as u64, Ordering::Relaxed);
    }

    /// Set-once: `dac.format` is an identity input, so a repeat call must not change it
    /// under a reader.
    pub fn set_dac_format(&self, format: SampleFormat) {
        let _ = self.negotiated_dac_format.set(format.as_str());
    }

    pub fn set_dac_channels(&self, channels: u32) {
        let _ = self.negotiated_dac_channels.set(channels);
    }

    pub fn mark_period(&self, counters: IoCounters, reference_sequence: u64, clipped_samples: u32) {
        let uptime_ms = self.uptime_ms();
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

    /// Separate from `mark_period` because the sink's `IoCounters` cannot see the
    /// content source.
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

    pub fn mark_reference_udp_active(&self, active: bool) {
        self.reference_udp_active.store(active, Ordering::Relaxed);
    }

    /// The tap stays ACTIVE: it is still publishing, just with a hole, and "inactive"
    /// would point an operator at a socket that is working.
    pub fn mark_reference_udp_dropped(&self) {
        self.reference_udp_dropped_count
            .fetch_add(1, Ordering::Relaxed);
    }

    pub fn mark_reference_udp_error(&self) {
        self.reference_udp_active.store(false, Ordering::Relaxed);
        self.reference_udp_error_count
            .fetch_add(1, Ordering::Relaxed);
    }

    /// Called once per completed chip-reference write, on its writer thread.
    pub fn mark_chip_ref_write(&self, write: ChipRefWrite) {
        self.chip_ref.mark_write(
            write,
            self.uptime_ms(),
            self.dac_frames_written.load(Ordering::Relaxed),
            self.dac_delay_frames(),
        );
    }

    fn dac_delay_frames(&self) -> Option<u64> {
        unpack_optional_u64(self.dac_snd_pcm_delay_frames.load(Ordering::Relaxed))
    }

    pub fn mark_dac_content(&self, metrics: DacContentMetrics) {
        self.dac_content.publish(|held| *held = metrics);
    }

    /// A zero geometry never replaces the configured one.
    pub fn mark_shm_ring(&self, metrics: RingMetrics) {
        let or_held = |new: u32, held: u32| if new == 0 { held } else { new };
        self.shm_ring.publish(|held| {
            *held = RingMetrics {
                n_slots: or_held(metrics.n_slots, held.n_slots),
                slot_frames: or_held(metrics.slot_frames, held.slot_frames),
                ..metrics
            }
        });
    }

    /// Called ONCE, beside the reader's construction. See [`Self::shm_ring_wire`].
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

pub(crate) fn unpack_optional_u64(value: u64) -> Option<u64> {
    if value == OPTIONAL_U64_NONE {
        None
    } else {
        Some(value)
    }
}

/// Milliseconds at three decimals.
pub(crate) fn frames_to_ms(frames: u64, sample_rate: u32) -> f64 {
    round_to(frames as f64 * 1000.0 / f64::from(sample_rate), 3)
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
    use crate::config::{BackendMode, DEFAULT_ACTIVE_SHM_RING_PATH, DEFAULT_SHM_RING_PATH};
    use crate::dac_content::ChannelPick;
    use serde_json::Value;

    pub(crate) fn test_config() -> Config {
        Config {
            backend: BackendMode::Alsa,
            content_channels: 2,
            dac_pcm: "outputd_dac".to_string(),
            declared_dac_format: SampleFormat::S16Le,
            period_frames: 1024,
            dac_buffer_frames: 3072,
            content_source: ContentSource::Ring(DEFAULT_SHM_RING_PATH.to_string()),
            chip_ref_pcm: None,
            reference_udp_target: None,
            control_socket_path: None,
            dac_content_trim_db: 0.0,
            tts_socket_path: None,
            tts_program_duck_db: -25.0,
        }
    }

    fn test_state_server(state: Arc<OutputdState>) -> StateServer {
        static NEXT_SOCKET_ID: AtomicU64 = AtomicU64::new(0);

        let id = NEXT_SOCKET_ID.fetch_add(1, Ordering::Relaxed);
        // Keep the AF_UNIX path short on macOS (sun_path is only 104 bytes).
        let path = PathBuf::from(format!("/tmp/jts-outputd-{}-{id}.sock", std::process::id()));
        let server = StateServer::bind(path.clone(), state).expect("bind test state server");
        // The bound listener stays valid without its path; unlink now so a test panic
        // leaves no residue.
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
                content_source: ContentSource::DacContent(ChannelPick::Right),
                dac_content_trim_db: -3.5,
                ..test_config()
            },
            Config {
                content_source: ContentSource::Ring(DEFAULT_ACTIVE_SHM_RING_PATH.to_string()),
                chip_ref_pcm: Some("hw:CARD=Array,DEV=0".to_string()),
                reference_udp_target: Some("127.0.0.1:18200".to_string()),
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
                    dac_frames_written: 12288,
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
            state.chip_ref.mark_queue_admitted(320);
            state.chip_ref.mark_enqueued(41);
            state.chip_ref.mark_dropped_full();
            state.chip_ref.mark_dropped_disconnected();
            let write = ChipRefWrite {
                frames_written: 640,
                delay_frames: Some(83),
                reference_sequence: 37,
                underruns: 3,
                xruns: 5,
                recoveries: 7,
                write_failed: false,
            };
            state.chip_ref.mark_write(write, 119_000, 12288, Some(257));
            for timestamp in [&state.last_dac_xrun_ms, &state.dac_snd_pcm_delay_sample_ms] {
                timestamp.store(119_000, Ordering::Relaxed);
            }
            state
                .heartbeat()
                .record_progress_at(Duration::from_millis(119_000));
            capture(&state);
            state.chip_ref.mark_open_error();
            state.chip_ref.mark_retry();
            capture(&state);
            state.chip_ref.mark_terminal_failure();
            capture(&state);
            state.chip_ref.mark_writer_active(true);
            {
                let mut estimator = state.chip_ref.sro_estimator.lock().unwrap();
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

    #[test]
    fn a_status_read_costs_the_audio_thread_a_dropped_publish_not_a_wait() {
        let cell = GaugeCell(Mutex::new(1));
        {
            let _reader = cell.0.lock().unwrap();
            cell.publish(|held| *held = 2);
        }
        assert_eq!(cell.read(), 1);
        cell.publish(|held| *held = 3);
        assert_eq!(cell.read(), 3);
    }

    #[test]
    fn state_server_wire_contract_returns_valid_json_for_status_trim_and_errors() {
        let cfg = Config {
            content_source: ContentSource::DacContent(ChannelPick::Left),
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
    #[test]
    fn dac_format_is_the_declaration_until_the_first_negotiation() {
        let state = OutputdState::new(&Config {
            declared_dac_format: SampleFormat::S16Le,
            ..test_config()
        });
        assert_eq!(status(&state)["dac"]["format"], "S16_LE");
        for negotiated in [SampleFormat::S24_3Le, SampleFormat::S16Le] {
            state.set_dac_format(negotiated);
            assert_eq!(status(&state)["dac"]["format"], "S24_3LE");
            assert_eq!(status(&state)["content"]["format"], "S32_LE");
        }
    }

    /// A reader that has not attached reports no geometry; the configured one stands.
    #[test]
    fn an_unattached_ring_keeps_the_configured_geometry() {
        let state = OutputdState::new(&test_config());
        state.mark_shm_ring(RingMetrics {
            writer_heartbeat_age_ms: 12,
            ..RingMetrics::default()
        });
        let ring = &status(&state)["shm_ring"];
        assert_eq!(ring["slots"], 2);
        assert_eq!(ring["slot_frames"], 1024);
        assert_eq!(ring["writer_heartbeat_age_ms"], 12);
    }

    /// The ring wire is what the reader reported, not what was declared.
    #[test]
    fn snapshot_json_shm_ring_reports_a_wide_wire_as_the_reader_holds_it() {
        let state = OutputdState::new(&test_config());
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

        // A second mark is dropped, both axes together.
        state.mark_shm_ring_wire(SampleFormat::S16Le, 2);
        let ring = status(&state)["shm_ring"].clone();
        assert_eq!(ring["format"], "S32_LE");
        assert_eq!(ring["channels"], 6);
    }

    #[test]
    fn dac_content_trim_can_update_live_without_restarting_outputd() {
        let cfg = Config {
            content_source: ContentSource::DacContent(ChannelPick::Right),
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
            content_source: ContentSource::DacContent(ChannelPick::Left),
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
    fn snapshot_json_aec_clock_locks_and_classifies_drift() {
        let cfg = Config {
            chip_ref_pcm: Some("plughw:CARD=Array,DEV=0".to_string()),
            ..test_config()
        };
        let state = OutputdState::new(&cfg);
        // The DAC runs ~50 ppm fast relative to the 16 kHz chip ref. Round the
        // CUMULATIVE target: per-step rounding would bias the slope.
        for step in 1..=40u64 {
            let dac_written = (48_000.0 * step as f64 * (1.0 + 50.0 / 1.0e6)).round() as u64;
            state.mark_period(
                IoCounters {
                    dac_frames_written: dac_written,
                    ..IoCounters::default()
                },
                1,
                0,
            );
            state.mark_dac_delay(1024);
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
}
