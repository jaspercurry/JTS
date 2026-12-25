// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

//! UDS STATUS endpoint — surfaces daemon state for the
//! `/state` aggregator (`jasper-control`) and `jasper-doctor`.
//!
//! Listens on a Unix domain socket (default
//! `/run/jasper-fanin/control.sock`). Accepts one command per
//! connection:
//!
//!   `STATUS\n`  → responds with a JSON snapshot, closes connection.
//!   `SELECT <label>\n` → pass only one renderer lane to the sum.
//!   `NONE\n`    → pass no renderer lanes (correction/test still passes).
//!   `MUTE <label>\n` / `UNMUTE <label>\n` → drop / restore one lane's
//!     contribution to the sum WITHOUT gating its capture telemetry
//!     (`frames_read` / `rms_dbfs`). mux's latest-source-wins arbitration
//!     primitive for the USB lane — the only USB-silencing mechanism now that
//!     fan-in owns the sole USB audio path and its mix-mute.
//!
//! Other input is rejected with `{"error": "unknown command"}`.
//!
//! ## Design choices
//!
//! - **UDS, not HTTP.** Lower overhead, no port conflict, easier to
//!   permission-gate to the `jasper` group (the unit's `Group=jasper` +
//!   `UMask=0007` make the socket root:jasper 0770), idiomatic for local-only
//!   IPC. Matches `jasper-voice`'s control socket pattern.
//!
//! - **Shared transport.** Bind, the readiness-driven accept loop, the bounded
//!   single-command read and the reply write are `jasper_daemon::uds`; this
//!   module owns only the command vocabulary and the STATUS shape.
//!
//! - **Shared gauges.** Each part of the mixer has one `*Observability` struct of
//!   atomics behind an `Arc`. The work loop writes it and this server reads it,
//!   both `Relaxed` and without a lock; a few milliseconds of skew do not matter
//!   to a STATUS reader.

use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, AtomicI32, AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use anyhow::{Context, Result};
use log::{info, warn};

use jasper_daemon::json::{event_age_ms, round_to};
use jasper_daemon::uds::{CommandLimits, UdsCommandServer};
use jasper_daemon::Heartbeat;
use jasper_tts_protocol::loudness::render_assistant_loudness;
use serde_json::{json, Value};

use crate::lane_resampler::{DecayFrozenReason, LaneResamplerObservability, LatencyMode};
use crate::mixer::ring_output::RingObservability;
use crate::mixer::{
    direct_health_str_from_obs, event_stamp_ms, DirectObservability, LaneObservability, LaneSource,
    Mixer,
};
use crate::tts::TtsMetrics;

/// What one control exchange may cost fan-in's single server thread. The cap
/// leaves room to spare over the longest command (`SELECT`/`MUTE` + a lane
/// label); the timeout defends against a client that connects and then never
/// finishes a line.
const COMMAND_LIMITS: CommandLimits = CommandLimits {
    max_command_bytes: 1024,
    read_timeout: Duration::from_secs(2),
};

pub struct StateServer {
    /// Process start instant — for uptime in the snapshot.
    started_at: Instant,
    /// Path to the UDS socket file.
    socket_path: PathBuf,
    /// Per-input state (shared with the mixer).
    inputs: Vec<InputSnapshotSource>,
    /// Output state (shared with the mixer).
    output_frames_written: Arc<AtomicU64>,
    /// [`jasper_daemon::sched_policy_name`] as `main` sampled it before this
    /// server spawned.
    sched_policy: String,
    ring: Arc<RingObservability>,
    selected_input_index: Arc<AtomicI32>,
    /// Watchdog handle for the heartbeat metrics.
    heartbeat: Arc<Heartbeat>,
    /// Echo of config knobs in the snapshot.
    sample_rate: u32,
    period_frames: u32,
    input_buffer_frames: u32,
    tts_metrics: Option<TtsMetrics>,
    /// The `host_clock` STATUS block. `main` seeds the disabled one; the
    /// `fanin-host-clock` thread, the only writer after that, publishes a new
    /// one per tick.
    host_clock_fragment: Arc<Mutex<Value>>,
}

pub struct InputSnapshotSource {
    pub label: String,
    pub pcm_name: String,
    /// Which transport this lane's audio arrives over — published verbatim as
    /// STATUS `source`. The mixer derives it from the lane-source `Option`
    /// itself (`Input::lane_source`), so it cannot disagree with the read path.
    pub source: LaneSource,
    /// `Some` only on the USB DIRECT lane.
    pub direct: Option<Arc<DirectObservability>>,
    pub obs: Arc<LaneObservability>,
    /// USB capture crosses the host/DAC clock boundary; aloop lanes do not.
    pub resampler: Option<Arc<LaneResamplerObservability>>,
}

pub struct StateServerConfig {
    pub socket_path: PathBuf,
    pub sample_rate: u32,
    pub period_frames: u32,
    pub input_buffer_frames: u32,
    pub tts_metrics: Option<TtsMetrics>,
    /// See [`StateServer::host_clock_fragment`].
    pub host_clock_fragment: Arc<Mutex<Value>>,
    /// [`jasper_daemon::sched_policy_name`], sampled by `main` at startup.
    pub sched_policy: String,
}

impl StateServer {
    pub fn new(mixer: &Mixer, heartbeat: Arc<Heartbeat>, config: StateServerConfig) -> Self {
        let StateServerConfig {
            socket_path,
            sample_rate,
            period_frames,
            input_buffer_frames,
            tts_metrics,
            host_clock_fragment,
            sched_policy,
        } = config;
        let inputs = mixer
            .inputs()
            .iter()
            .map(|inp| InputSnapshotSource {
                label: inp.label.clone(),
                pcm_name: inp.pcm_name.clone(),
                source: inp.lane_source(),
                direct: inp.direct_observability(),
                obs: Arc::clone(&inp.obs),
                resampler: inp.resampler_observability(),
            })
            .collect();
        Self {
            started_at: Instant::now(),
            socket_path,
            inputs,
            output_frames_written: Arc::clone(&mixer.frames_written),
            sched_policy,
            ring: mixer.ring_observability(),
            selected_input_index: mixer.selected_input_index(),
            heartbeat,
            sample_rate,
            period_frames,
            input_buffer_frames,
            tts_metrics,
            host_clock_fragment,
        }
    }

    /// Run the accept loop. Blocks until `shutdown` is set; intended
    /// to be run on a dedicated thread.
    pub fn run(&self, shutdown: &AtomicBool) -> Result<()> {
        // Ensure parent dir exists. systemd's RuntimeDirectory= handles this in
        // production; for local dev / tests we create. A failure here is not
        // fatal on its own — the bind below reports what actually went wrong.
        if let Some(parent) = self.socket_path.parent() {
            if let Err(e) = std::fs::create_dir_all(parent) {
                warn!(
                    "event=fanin.state_server.parent_dir_create_failed path={} detail={}",
                    parent.display(),
                    e
                );
            }
        }

        let server = UdsCommandServer::bind(
            self.socket_path.clone(),
            crate::EVENT_PREFIX,
            COMMAND_LIMITS,
        )
        .with_context(|| format!("binding UDS socket at {}", self.socket_path.display()))?;
        server.serve(shutdown, |command| self.response_for_command(command));
        Ok(())
    }

    fn response_for_command(&self, command: &str) -> String {
        match command {
            "STATUS" => self.snapshot_json(),
            "NONE" => {
                let previous = self.selected_input_index.swap(-2, Ordering::Relaxed);
                if previous != -2 {
                    info!("event=fanin.source_select selected=none");
                }
                self.snapshot_json()
            }
            cmd if cmd.starts_with("SELECT ") => {
                let label = cmd.trim_start_matches("SELECT ").trim();
                self.select_input_json(label)
            }
            cmd if cmd.starts_with("MUTE ") => {
                let label = cmd.trim_start_matches("MUTE ").trim();
                self.mute_input_json(label, true)
            }
            cmd if cmd.starts_with("UNMUTE ") => {
                let label = cmd.trim_start_matches("UNMUTE ").trim();
                self.mute_input_json(label, false)
            }
            other => json!({ "error": "unknown command", "received": other }).to_string(),
        }
    }

    fn select_input_json(&self, label: &str) -> String {
        if let Some((idx, input)) = self
            .inputs
            .iter()
            .enumerate()
            .find(|(_, input)| input.label == label)
        {
            let previous = self
                .selected_input_index
                .swap(idx as i32, Ordering::Relaxed);
            if previous != idx as i32 {
                info!("event=fanin.source_select selected={}", input.label);
            }
            self.snapshot_json()
        } else {
            json!({ "error": "unknown input label", "label": label }).to_string()
        }
    }

    /// Handle a `MUTE <label>` (`muted=true`) / `UNMUTE <label>` (`muted=false`)
    /// control command. Sets the target lane's shared `muted` flag; the mixer
    /// work loop reads it at the SUM stage (`lane_mix_contributes`) and fades the
    /// lane's contribution out over `mixer::lane_fade`'s 10 ms window — a mute
    /// lands within a period or two, not within a sample — WITHOUT touching the
    /// lane's `frames_read` / `rms_dbfs_x100` telemetry, so mux still sees a
    /// muted-but-streaming host as active (the combo-arbitration invariant).
    ///
    /// Idempotent: re-issuing the same state is a no-op store; the transition is
    /// logged ONCE (only when the flag actually flips), so mux's per-tick
    /// reassertion of the mute produces no steady-state journal spam. Mirrors the
    /// SELECT/NONE idiom (a control write to a shared atomic; the work loop
    /// owns the audio effect). Unknown label → an error object; the mute state is
    /// unchanged. Returns the STATUS snapshot on success.
    fn mute_input_json(&self, label: &str, muted: bool) -> String {
        if let Some(input) = self.inputs.iter().find(|input| input.label == label) {
            let previous = input.obs.muted.swap(muted, Ordering::Relaxed);
            if previous != muted {
                info!(
                    "event=fanin.lane_mute label={} muted={}",
                    input.label, muted
                );
            }
            self.snapshot_json()
        } else {
            json!({ "error": "unknown input label", "label": label }).to_string()
        }
    }

    pub fn snapshot_json(&self) -> String {
        self.snapshot().to_string()
    }

    fn snapshot(&self) -> Value {
        let selected = self.selected_input_index.load(Ordering::Relaxed);
        // One clock read for the whole array, so two lanes stamped in the same
        // period cannot age apart by the render cost.
        let now_ms = event_stamp_ms();
        let inputs: Vec<Value> = self
            .inputs
            .iter()
            .map(|input| input_json(input, now_ms))
            .collect();
        let host_clock = self
            .host_clock_fragment
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
            .clone();
        json!({
            "uptime_seconds": round_to(self.started_at.elapsed().as_millis() as f64 / 1000.0, 2),
            "input_buffer_frames": self.input_buffer_frames,
            "selection_mode": if selected >= 0 { "select" } else { "none" },
            // Null under NONE.
            "selected_input": usize::try_from(selected)
                .ok()
                .and_then(|index| self.inputs.get(index))
                .map(|input| &input.label),
            "inputs": inputs,
            "sched_policy": self.sched_policy,
            "output": self.output_json(),
            "tts": self.tts_json(),
            "host_clock": host_clock,
            "watchdog": {
                "pings_sent": self.heartbeat.pings_sent(),
                "pings_skipped": self.heartbeat.pings_skipped(),
                "last_progress_age_ms": self.heartbeat.last_progress_age_ms(),
            },
        })
    }

    fn output_json(&self) -> Value {
        let ring = &self.ring;
        json!({
            "sample_rate": self.sample_rate,
            "period_frames": self.period_frames,
            "frames_written": *self.output_frames_written,
            // The only fan-in → CamillaDSP transport (ADR-0100); the doctor
            // reads the key.
            "transport": "shm_ring",
            "ring": {
                "nominal_clock": ring.nominal_clock,
                "path": ring.path,
                "slots": ring.slots,
                "channels": ring.channels,
                "occupancy": ring.occupancy,
                "published": ring.published,
                "full_waits": ring.full_waits,
                "stuck_reader_drops": ring.stuck_reader_drops,
                "drop_no_reader": ring.drop_no_reader,
                "stall_active": ring.stall_active,
                "last_stall_ms": ring.last_stall_ms,
                "clockless_paces": ring.clockless_paces,
                "stall_log_dropped": ring.stall_log_dropped,
            },
        })
    }

    fn tts_json(&self) -> Value {
        let Some(metrics) = &self.tts_metrics else {
            return json!({ "enabled": false });
        };
        let counters = &metrics.counters;
        json!({
            "enabled": true,
            "pending_frames": metrics.pending_frames(),
            "max_pending_frames": metrics.max_pending_frames(),
            "budget_frames": metrics.budget_frames(),
            "protocol_errors": metrics.protocol_errors(),
            "dropped_commands": counters.dropped_commands(),
            "connections_rejected": counters.connections_rejected(),
            "tts_clients": counters.tts_clients(),
            "frame_timeouts": counters.frame_timeouts(),
            "dropped_audio_frames": counters.dropped_audio_frames(),
            "last_drop_age_ms": counters.last_drop_age_ms(),
            "stale_commands_dropped": metrics.stale_commands_dropped(),
            "flush_requests": metrics.flush_requests(),
            "flushed_frames": metrics.flushed_frames(),
            "starved_runs": metrics.starved_runs(),
            "starved_frames": metrics.starved_frames(),
            "starved_max_run_frames": metrics.starved_max_run_frames(),
            "starved_long_runs": metrics.starved_long_runs(),
            "starved_long_frames": metrics.starved_long_frames(),
            "boundary_gap_runs": metrics.boundary_gap_runs(),
            "boundary_gap_frames": metrics.boundary_gap_frames(),
            "log_dropped": metrics.log_dropped(),
            "program_duck_active": metrics.program_duck_active(),
            "assistant_loudness": render_assistant_loudness(&metrics.loudness.read()),
        })
    }
}

/// One lane. `resampler` and `direct` are absent, not null, on a lane without one.
fn input_json(input: &InputSnapshotSource, now_ms: u64) -> Value {
    let obs = &input.obs;
    let mut lane = json!({
        "label": input.label,
        "pcm": input.pcm_name,
        "source": input.source.as_str(),
        "muted": obs.muted,
        "frames_read": obs.frames_read,
        "rms_dbfs":
            round_to(f64::from(obs.rms_dbfs_x100.load(Ordering::Relaxed)) / 100.0, 2),
        "xrun_count": obs.xrun_count,
        "last_xrun_age_ms": event_age_ms(now_ms, obs.last_xrun_ms.load(Ordering::Relaxed)),
        "catchup_resync_frames": obs.catchup_resync_frames,
        "catchup_events": obs.catchup_events,
    });
    if let Some(resampler) = &input.resampler {
        lane["resampler"] = resampler_json(resampler);
    }
    if let Some(direct) = &input.direct {
        lane["direct"] = direct_json(direct);
    }
    lane
}

fn resampler_json(r: &LaneResamplerObservability) -> Value {
    let locked = r.locked.load(Ordering::Relaxed);
    let held = r.held_target_frames.load(Ordering::Relaxed);
    let (mode, effective_mode) =
        LatencyMode::observed(r.decay_enabled, r.decay_floor_frames, held, locked);
    let ratio_milli_ppm = r.ratio_milli_ppm.load(Ordering::Relaxed) as i64;
    let demand_milli_ppm = r.decay_demand_milli_ppm.load(Ordering::Relaxed);
    json!({
        // Always true: a lane without a resampler has no block. Readers key on it.
        "armed": true,
        "locked": locked,
        "input_frames": r.input_frames,
        "output_frames": r.output_frames,
        "silence_frames": r.silence_frames,
        "overrun_frames": r.overrun_frames,
        "ratio_ppm": round_to(ratio_milli_ppm as f64 / 1000.0, 2),
        "clamp_count": r.clamp_count,
        "anti_windup_count": r.anti_windup_count,
        "fill_frames": r.fill_frames,
        "target_fill_frames": r.target_fill_frames,
        "held_target_frames": held,
        "decay": {
            "mode": mode.map(LatencyMode::as_str),
            "effective_mode": effective_mode.map(LatencyMode::as_str),
            "enabled": r.decay_enabled,
            "active": r.decay_active,
            "refilling": r.decay_refilling,
            "demand_ppm": round_to(demand_milli_ppm as f64 / 1000.0, 2),
            "floor_frames": r.decay_floor_frames,
            "learned_floor_frames": r.learned_floor_frames,
            "warm_resumes": r.warm_resumes,
            "backoffs": r.latency_backoffs,
            "frozen_reason":
                DecayFrozenReason::code_str(r.decay_frozen_reason.load(Ordering::Relaxed)),
        },
        "lock_count": r.lock_count,
        "unlock_count": r.unlock_count,
    })
}

fn direct_json(d: &DirectObservability) -> Value {
    let drains = &d.drain_stats;
    let count = drains.count.load(Ordering::Relaxed);
    let sum = drains.sum.load(Ordering::Relaxed);
    json!({
        "device": d.device,
        "present": d.present,
        "streaming": d.streaming,
        "stream_starts": d.stream_starts,
        "stream_stops": d.stream_stops,
        "notify_attempts": d.notify_attempts,
        "notify_failures": d.notify_failures,
        "health": direct_health_str_from_obs(d),
        "opens": d.opens,
        "retries": d.retries,
        "reopen_pending": d.reopen_pending,
        "reopens": d.reopens,
        "card_gen_reopens": d.card_gen_reopens,
        "period_frames": d.period_frames,
        "buffer_frames": d.buffer_frames,
        "drain_avail": {
            "count": count,
            "mean": round_to(sum as f64 / count.max(1) as f64, 1),
            "max": drains.max,
            "hist": drains.hist,
        },
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::mixer::DrainStats;
    use jasper_tts_protocol::TTS_MAX_CLIENTS;
    use std::sync::atomic::AtomicI64;

    /// How long ago the fixture's one stamped lane xrun'd. Any value renders the
    /// same code path; seconds keep the assertion clear of clock noise.
    const FIXTURE_XRUN_AGE_MS: u64 = 5_000;

    /// Drive one command through the SAME transport production uses, so these
    /// pin the reply a client actually reads off the socket.
    fn exchange(server: &StateServer, command: &[u8]) -> Value {
        use std::io::{Read, Write};
        use std::net::Shutdown;
        use std::os::unix::net::UnixStream;

        let (mut client, server_stream) = UnixStream::pair().unwrap();
        client.write_all(command).unwrap();
        client.shutdown(Shutdown::Write).unwrap();
        COMMAND_LIMITS
            .handle_connection(server_stream, |cmd| server.response_for_command(cmd))
            .unwrap();

        let mut response = String::new();
        client.read_to_string(&mut response).unwrap();
        serde_json::from_str(&response).unwrap()
    }

    fn make_test_server() -> StateServer {
        let drain_stats = DrainStats::default();
        drain_stats.record(128);
        drain_stats.record(192);
        StateServer {
            started_at: Instant::now(),
            socket_path: PathBuf::from("/tmp/fanin-test.sock"),
            inputs: vec![
                InputSnapshotSource {
                    label: "spotify".to_string(),
                    pcm_name: "hw:Loopback,1,0".to_string(),
                    source: LaneSource::Lane,
                    direct: None,
                    obs: Arc::new(LaneObservability {
                        frames_read: AtomicU64::new(12345),
                        ..Default::default()
                    }),
                    resampler: None,
                },
                // A resampler whose decay is off.
                InputSnapshotSource {
                    label: "airplay".to_string(),
                    pcm_name: "hw:Loopback,1,1".to_string(),
                    source: LaneSource::Lane,
                    direct: None,
                    obs: Arc::new(LaneObservability {
                        xrun_count: AtomicU64::new(2),
                        last_xrun_ms: AtomicU64::new(
                            event_stamp_ms().saturating_sub(FIXTURE_XRUN_AGE_MS),
                        ),
                        rms_dbfs_x100: AtomicI32::new(-1234),
                        catchup_resync_frames: AtomicU64::new(1536),
                        catchup_events: AtomicU64::new(2),
                        ..Default::default()
                    }),
                    resampler: Some(Arc::new(LaneResamplerObservability {
                        locked: AtomicBool::new(true),
                        input_frames: AtomicU64::new(48000),
                        output_frames: AtomicU64::new(47988),
                        silence_frames: AtomicU64::new(256),
                        ratio_milli_ppm: AtomicU64::new(120_000),
                        clamp_count: AtomicU64::new(7),
                        anti_windup_count: AtomicU64::new(2),
                        lock_count: AtomicU64::new(1),
                        fill_frames: AtomicU64::new(520),
                        target_fill_frames: 512,
                        held_target_frames: AtomicU64::new(512),
                        ..Default::default()
                    })),
                },
                // A resampler in mid-descent from its ceiling to its floor.
                InputSnapshotSource {
                    label: "usbsink".to_string(),
                    pcm_name: "hw:UAC2Gadget".to_string(),
                    source: LaneSource::Direct,
                    direct: Some(Arc::new(DirectObservability {
                        device: "hw:UAC2Gadget".to_string(),
                        period_frames: 256,
                        buffer_frames: AtomicU64::new(768),
                        present: AtomicBool::new(true),
                        streaming: AtomicBool::new(true),
                        stream_starts: AtomicU64::new(2),
                        stream_stops: AtomicU64::new(1),
                        notify_attempts: AtomicU64::new(3),
                        opens: AtomicU64::new(1),
                        frames_flowed_since_open: AtomicBool::new(true),
                        drain_stats,
                        ..Default::default()
                    })),
                    obs: Arc::new(LaneObservability {
                        frames_read: AtomicU64::new(96000),
                        rms_dbfs_x100: AtomicI32::new(-650),
                        ..Default::default()
                    }),
                    resampler: Some(Arc::new(LaneResamplerObservability {
                        locked: AtomicBool::new(true),
                        target_fill_frames: 2560,
                        held_target_frames: AtomicU64::new(1024),
                        decay_enabled: true,
                        decay_active: AtomicBool::new(true),
                        decay_floor_frames: 544,
                        learned_floor_frames: AtomicU64::new(544),
                        decay_demand_milli_ppm: AtomicI64::new(125_330),
                        ..Default::default()
                    })),
                },
            ],
            output_frames_written: Arc::new(AtomicU64::new(98765)),
            sched_policy: "SCHED_FIFO".to_string(),
            ring: Arc::new(RingObservability {
                path: "/dev/shm/jts-ring/program.ring".to_string(),
                slots: 8,
                channels: 2,
                occupancy: AtomicU64::new(6),
                published: AtomicU64::new(12345),
                full_waits: AtomicU64::new(9),
                stuck_reader_drops: AtomicU64::new(4),
                drop_no_reader: AtomicU64::new(3),
                stall_active: AtomicBool::new(true),
                last_stall_ms: AtomicU64::new(1500),
                clockless_paces: AtomicU64::new(7),
                stall_log_dropped: AtomicU64::new(2),
                ..Default::default()
            }),
            selected_input_index: Arc::new(AtomicI32::new(-2)),
            heartbeat: Arc::new(Heartbeat::new("test")),
            sample_rate: 48000,
            period_frames: 256,
            input_buffer_frames: 4096,
            tts_metrics: Some(TtsMetrics::new(96_000)),
            host_clock_fragment: Arc::new(Mutex::new(crate::usb_clock::initial_fragment(
                crate::usb_clock::build_config(false),
            ))),
        }
    }

    /// The fixture's every lane shape, unselected and selected, is what the
    /// committed contract the Python STATUS readers check against is derived from.
    #[test]
    fn status_contract_is_committed() {
        let server = make_test_server();
        let unselected = server.snapshot_json();
        let selected = server.select_input_json("airplay");
        let derived =
            jasper_daemon::json::status_contract([unselected.as_str(), selected.as_str()]).unwrap();
        assert_eq!(derived, include_str!("../status-contract.json"));
    }

    #[test]
    fn status_carries_the_published_host_clock_fragment() {
        let server = make_test_server();
        let armed = crate::usb_clock::initial_fragment(crate::usb_clock::build_config(true));
        assert_ne!(server.snapshot()["host_clock"], armed);
        *server.host_clock_fragment.lock().unwrap() = armed.clone();
        assert_eq!(server.snapshot()["host_clock"], armed);
    }

    #[test]
    fn status_renders_every_lane_value() {
        let mut inputs = make_test_server().snapshot()["inputs"].take();
        let age = inputs[1]["last_xrun_age_ms"].take().as_u64();
        assert!(age >= Some(FIXTURE_XRUN_AGE_MS), "{age:?}");
        assert_eq!(
            inputs[0],
            json!({
                "label": "spotify",
                "pcm": "hw:Loopback,1,0",
                "source": "lane",
                "muted": false,
                "frames_read": 12345,
                "rms_dbfs": -120.0,
                "xrun_count": 0,
                "last_xrun_age_ms": null,
                "catchup_resync_frames": 0,
                "catchup_events": 0,
            })
        );
        assert_eq!(
            inputs[1],
            json!({
                "label": "airplay",
                "pcm": "hw:Loopback,1,1",
                "source": "lane",
                "muted": false,
                "frames_read": 0,
                "rms_dbfs": -12.34,
                "xrun_count": 2,
                "last_xrun_age_ms": null,
                "catchup_resync_frames": 1536,
                "catchup_events": 2,
                "resampler": {
                    "armed": true,
                    "locked": true,
                    "input_frames": 48000,
                    "output_frames": 47988,
                    "silence_frames": 256,
                    "overrun_frames": 0,
                    "ratio_ppm": 120.0,
                    "clamp_count": 7,
                    "anti_windup_count": 2,
                    "fill_frames": 520,
                    "target_fill_frames": 512,
                    "held_target_frames": 512,
                    "decay": {
                        "mode": "high",
                        "effective_mode": "high",
                        "enabled": false,
                        "active": false,
                        "refilling": false,
                        "demand_ppm": 0.0,
                        "floor_frames": 0,
                        "learned_floor_frames": 0,
                        "warm_resumes": 0,
                        "backoffs": 0,
                        "frozen_reason": "",
                    },
                    "lock_count": 1,
                    "unlock_count": 0,
                },
            })
        );
        let usb = &inputs[2];
        assert_eq!(usb["source"], "direct");
        assert_eq!(usb["rms_dbfs"], -6.5);
        assert_eq!(usb["resampler"]["target_fill_frames"], 2560);
        assert_eq!(usb["resampler"]["held_target_frames"], 1024);
        assert_eq!(
            usb["resampler"]["decay"],
            json!({
                "mode": null,
                "effective_mode": "medium",
                "enabled": true,
                "active": true,
                "refilling": false,
                "demand_ppm": 125.33,
                "floor_frames": 544,
                "learned_floor_frames": 544,
                "warm_resumes": 0,
                "backoffs": 0,
                "frozen_reason": "",
            })
        );
        assert_eq!(
            usb["direct"],
            json!({
                "device": "hw:UAC2Gadget",
                "present": true,
                "streaming": true,
                "stream_starts": 2,
                "stream_stops": 1,
                "notify_attempts": 3,
                "notify_failures": 0,
                "health": "capturing",
                "opens": 1,
                "retries": 0,
                "reopen_pending": false,
                "reopens": 0,
                "card_gen_reopens": 0,
                "period_frames": 256,
                "buffer_frames": 768,
                "drain_avail": {
                    "count": 2,
                    "mean": 160.0,
                    "max": 192,
                    "hist": [0, 0, 1, 1, 0, 0],
                },
            })
        );
    }

    #[test]
    fn status_renders_every_output_value() {
        let status = make_test_server().snapshot();
        assert_eq!(status["sched_policy"], "SCHED_FIFO");
        assert_eq!(
            status["output"],
            json!({
                "sample_rate": 48000,
                "period_frames": 256,
                "frames_written": 98765,
                "transport": "shm_ring",
                "ring": {
                    "nominal_clock": false,
                    "path": "/dev/shm/jts-ring/program.ring",
                    "slots": 8,
                    "channels": 2,
                    "occupancy": 6,
                    "published": 12345,
                    "full_waits": 9,
                    "stuck_reader_drops": 4,
                    "drop_no_reader": 3,
                    "stall_active": true,
                    "last_stall_ms": 1500,
                    "clockless_paces": 7,
                    "stall_log_dropped": 2,
                },
            })
        );
    }

    /// Each value is unlike the others, so two swapped fields fail.
    #[test]
    fn status_renders_every_tts_value() {
        let server = make_test_server();
        let metrics = server.tts_metrics.as_ref().unwrap();
        let counters = &metrics.counters;
        let repeat = |times: u64, mark: &dyn Fn()| (0..times).for_each(|_| mark());
        metrics.mark_pending(700);
        metrics.mark_pending(300);
        metrics.mark_program_duck_active(true);
        metrics.mark_flush(5, 640);
        repeat(2, &|| counters.mark_protocol_error());
        repeat(3, &|| counters.mark_frame_timeout());
        repeat(4, &|| counters.mark_dropped_audio(100));
        repeat(6, &|| metrics.mark_stale_command_dropped());
        repeat(7, &|| metrics.mark_starved_run(20));
        repeat(8, &|| metrics.mark_starved_long_run(1000));
        repeat(9, &|| metrics.mark_boundary_gap(50));
        repeat(10, &|| metrics.mark_log_dropped());
        // One client over the ceiling is refused.
        let clients: Vec<_> = (0..=TTS_MAX_CLIENTS)
            .map(|_| counters.slots().try_acquire())
            .collect();

        let mut tts = server.snapshot()["tts"].take();
        drop(clients);
        assert!(tts["last_drop_age_ms"].take().is_u64());
        assert!(tts["assistant_loudness"].take().is_object());
        assert_eq!(
            tts,
            json!({
                "enabled": true,
                "pending_frames": 300,
                "max_pending_frames": 700,
                "budget_frames": 96000,
                "protocol_errors": 2,
                "dropped_commands": 4,
                "connections_rejected": 1,
                "tts_clients": TTS_MAX_CLIENTS,
                "frame_timeouts": 3,
                "dropped_audio_frames": 400,
                "last_drop_age_ms": null,
                "stale_commands_dropped": 6,
                "flush_requests": 5,
                "flushed_frames": 640,
                "starved_runs": 7,
                "starved_frames": 140,
                "starved_max_run_frames": 20,
                "starved_long_runs": 8,
                "starved_long_frames": 8000,
                "boundary_gap_runs": 9,
                "boundary_gap_frames": 450,
                "log_dropped": 10,
                "program_duck_active": true,
                "assistant_loudness": null,
            })
        );
    }

    /// Every command answers over the socket, with STATUS or an error object.
    #[test]
    fn select_and_none_answer_with_the_new_selection() {
        let server = make_test_server();
        let selected = exchange(&server, b"SELECT spotify\n");
        assert_eq!(selected["selection_mode"], "select");
        assert_eq!(selected["selected_input"], "spotify");
        assert_eq!(server.selected_input_index.load(Ordering::Relaxed), 0);

        let none = exchange(&server, b"NONE\n");
        assert_eq!(none["selection_mode"], "none");
        assert_eq!(none["selected_input"], Value::Null);
        assert_eq!(server.selected_input_index.load(Ordering::Relaxed), -2);
    }

    /// A muted lane keeps its captured `frames_read` and `rms_dbfs`: mux reads
    /// them, and a mute that zeroed them would look like the host had stopped.
    #[test]
    fn mute_flips_only_its_lane_and_leaves_the_telemetry_alone() {
        let server = make_test_server();
        let before = exchange(&server, b"STATUS\n");
        // Twice: mux reasserts the mute on every tick.
        for _ in 0..2 {
            let muted = exchange(&server, b"MUTE usbsink\n");
            let lane = &muted["inputs"][2];
            assert_eq!(lane["muted"], true);
            assert_eq!(lane["frames_read"], before["inputs"][2]["frames_read"]);
            assert_eq!(lane["rms_dbfs"], before["inputs"][2]["rms_dbfs"]);
            for other in [0, 1] {
                assert_eq!(muted["inputs"][other]["muted"], false);
            }
        }
        let unmuted = exchange(&server, b"UNMUTE usbsink\n");
        assert_eq!(unmuted["inputs"][2]["muted"], false);
    }

    #[test]
    fn a_refused_command_names_what_it_refused_and_changes_nothing() {
        let server = make_test_server();
        for command in ["SELECT", "MUTE", "UNMUTE"] {
            let reply = exchange(&server, format!("{command} bluetooth\n").as_bytes());
            assert_eq!(reply["error"], "unknown input label");
            assert_eq!(reply["label"], "bluetooth");
        }
        assert_eq!(server.selected_input_index.load(Ordering::Relaxed), -2);
        assert!(server
            .inputs
            .iter()
            .all(|input| !input.obs.muted.load(Ordering::Relaxed)));

        let reply = exchange(&server, b"TAP_DISARM\n");
        assert_eq!(reply["error"], "unknown command");
        assert_eq!(reply["received"], "TAP_DISARM");
    }
}
