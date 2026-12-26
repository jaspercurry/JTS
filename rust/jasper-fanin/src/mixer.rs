// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

//! Reads N capture lanes (snd-aloop substreams and the USB gadget), sums them, and
//! publishes the sum to the program SHM ring, this daemon's only final-output transport
//! (ADR-0100).
//!
//! PACING: the blocking ring publish is the metronome, with [`PeriodPacer`] as the
//! floor under it when nothing downstream blocks; see [`write_ring_period`]. INPUTS are
//! opened NON-BLOCKING: `-EAGAIN` (an idle renderer) and a recovered overrun both
//! render silence for that period.
//!
//! Lanes are interleaved stereo S32_LE, the program wire's own scale. The sum
//! accumulates into an **i64** scratch, so simultaneous full-scale lanes keep real
//! headroom above full scale before the consumer clamps.

mod direct_capture;
mod dsp;
mod lane_fade;
mod pcm_open;
pub(crate) mod ring_output;

use std::sync::atomic::{AtomicBool, AtomicI32, AtomicU64, Ordering};
use std::sync::mpsc::Sender;
use std::sync::Arc;

use alsa::pcm::{Frames, State, IO, PCM};
use anyhow::{Context, Result};
use jasper_daemon::Heartbeat;
use jasper_pcm::hw::is_xrun_errno;
use jasper_pcm::{CHANNELS, SAMPLE_RATE};
use log::{info, warn};

use jasper_ring::{Geometry, RingWriter, PROGRAM_RING_SLOTS, SAMPLE_FORMAT_S32LE};

use jasper_resampler::RMS_DBFS_FLOOR;

use crate::config::{
    periods_for_ms, Config, INPUT_LANES, MEASUREMENT_LANE, PERIOD_FRAMES, RING_PATH,
    RING_SLOT_FRAMES, TTS_DUCK_ATTACK_MS, TTS_DUCK_RELEASE_MS, USB_DIRECT_LANE,
};
use crate::lane_clock::SteeredLane;
use crate::lane_resampler::LaneResampler;
use crate::tts::{TtsInput, TtsMixer};

use direct_capture::DirectLane;
pub use direct_capture::DirectObservability;
// The standalone name is a test seam: production reaches these counters through
// a lane's `DirectObservability`.
#[cfg(test)]
pub use direct_capture::DrainStats;
use dsp::{
    apply_gain_to_sum, duck_step_per_frame, fill_ring_payload, mix_into, ramp_program_duck,
    saturate_to_i16, BYTES_PER_SAMPLE,
};
use lane_fade::LaneFade;
use pcm_open::{open_aloop_capture, open_direct_capture, resolve_direct_buffer_frames};
use ring_output::{
    ring_open_error, write_ring_period, PeriodPacer, RingObservability, RingOutput,
    RingStallTracker,
};

/// Per-input catch-up target, in WHOLE periods: the fill of a lane's capture ring right
/// before the per-period read.
const CATCHUP_TARGET_PERIODS: i64 = 1;

/// Per-input catch-up high-water, in WHOLE periods of readable backlog. Above it a lane
/// is resynced down to TARGET, which loses audio: the last resort for a stall of this
/// loop and for a lane that [`crate::lane_clock`] cannot steer. Only aloop lanes take
/// this drain; the USB DIRECT lane is resampled to the DAC clock instead.
///
/// Two-sided. Lower bound: above the worst-case fill of a HEALTHY lane, ~12 periods: the
/// steered fill (~5.1 periods at 120 ppm) on top of a ~36.8 ms scheduling stall of OUR
/// drain (~6.9 periods, stressed stock Pi 5). Upper bound: below the input buffer (16
/// periods / 4096 frames), so the resync fires before overrun. 14 periods is ~75 ms.
pub(crate) const CATCHUP_HIGH_WATER_PERIODS: i64 = 14;

/// Hard cap on whole periods discarded in a single resync, so a pathological `avail`
/// (driver fault) cannot turn the read-and-drop into an unbounded syscall spin inside
/// the hot loop. A lane further behind finishes over the next few periods.
const CATCHUP_MAX_DRAIN_PERIODS: i64 = 64;

/// Log the 1st resync of a lane and then every Nth. Count-based, so the hot loop never
/// reads a clock.
const CATCHUP_LOG_EVERY: u64 = 64;

/// An xrun after this much quiet on its lane logs at once; inside a storm only every
/// [`CATCHUP_LOG_EVERY`]-th does.
const XRUN_LOG_QUIET_MS: u64 = 1_000;

/// `suppressed` counts the unlogged xruns since the last line.
fn xrun_log_due(prev_ms: u64, now_ms: u64, suppressed: u64) -> bool {
    prev_ms == jasper_daemon::json::NEVER_MS
        || now_ms.saturating_sub(prev_ms) >= XRUN_LOG_QUIET_MS
        || suppressed + 1 >= CATCHUP_LOG_EVERY
}

/// The compile-time DEFAULT open period of the USB DIRECT capture. Hardware-proven on
/// the UAC2 gadget: S32_LE 2ch 48k, period 256, buffer ~768 (near).
/// `Config::usb_direct_period_frames` resolves `JASPER_FANIN_USB_DIRECT_PERIOD_FRAMES`
/// against it.
///
/// It also caps one `readi` chunk and sizes the chunk scratch, whatever open period is
/// negotiated.
pub(crate) const DIRECT_PERIOD_FRAMES: u32 = 256;

/// Floor for the direct capture buffer: `≥ max(3×period, 768)` and period-aligned.
/// `resolve_direct_buffer_frames` is the single owner of this rule. It is a range
/// because the kernel rounds the request: on one Pi `u_audio` rounded 768 frames UP to
/// four 256-frame periods.
const DIRECT_BUFFER_MIN_PERIODS: u32 = 3;
const DIRECT_BUFFER_MIN_FRAMES: u32 = 768;

/// Buckets of the drain-entry avail histogram, at 64-frame steps:
/// `[0,64) [64,128) [128,192) [192,256) [256,320) [320,+)`. The standing gadget avail
/// measured ~186 frames, mid-histogram.
const DRAIN_AVAIL_BUCKETS: usize = 6;

/// Negative avail lands in bucket 0: the ALSA `Frames` type is `i64`.
fn drain_avail_bucket(avail: i64) -> usize {
    if avail < 64 {
        0
    } else if avail < 128 {
        1
    } else if avail < 192 {
        2
    } else if avail < 256 {
        3
    } else if avail < 320 {
        4
    } else {
        5
    }
}

/// The direct lane's recovery and liveness cadences. COUNTED in render periods, so the
/// hot loop never reads a wall clock.
const DIRECT_RECOVERY_MS: u64 = 2_000;
const DIRECT_LIVENESS_PROBE_MS: u64 = 1_000;

/// Reopen retry cadence while the gadget is Absent.
const DIRECT_REOPEN_RETRY_PERIODS: u64 =
    periods_for_ms(DIRECT_RECOVERY_MS, PERIOD_FRAMES, SAMPLE_RATE);

/// Consecutive zero-avail drains that mark a ZOMBIE capture handle. When the gadget
/// function is REBUILT underneath fan-in (a UDC rebind / usbsink stop-start), the open
/// PCM stays attached to a DESTROYED instance: `avail_update()` returns `Ok(0)`
/// forever, NOT an errno, so the DeviceLost path never triggers. A host that stopped
/// its stream also reads zero; a reopen is harmless there, because no audio was
/// flowing.
const DIRECT_ZOMBIE_ZERO_AVAIL_PERIODS: u64 =
    periods_for_ms(DIRECT_RECOVERY_MS, PERIOD_FRAMES, SAMPLE_RATE);

/// `frames_flowed` is the arming gate: an attached host that is silent drains avail≈0
/// forever, so it builds the streak but must never trip.
fn zombie_handle_suspected(frames_flowed: bool, zero_avail_streak: u64) -> bool {
    frames_flowed && zero_avail_streak >= DIRECT_ZOMBIE_ZERO_AVAIL_PERIODS
}

/// Cadence of the HANDLE-LIVENESS probe. `snd_pcm_status(2)` is a real syscall, unlike
/// the mmap-served `avail_update`, so it does not run on every period.
const DIRECT_LIVENESS_PROBE_EVERY_PERIODS: u64 =
    periods_for_ms(DIRECT_LIVENESS_PROBE_MS, PERIOD_FRAMES, SAMPLE_RATE);

/// Whether the open capture handle is dead, from the PCM `State` one `snd_pcm_status`
/// ioctl reported, or `None` when the ioctl ITSELF errored.
///
/// When the UAC2 gadget FUNCTION is rebuilt underneath the open handle, the kernel runs
/// `snd_card_disconnect`, which swaps the stale file's fops to the shutdown set.
/// `snd_pcm_status` is a real `SNDRV_PCM_IOCTL_STATUS` ioctl, so there it returns
/// `-ENODEV` or reports `State::Disconnected`; `avail_update` reads the frozen mmap
/// status page and keeps returning `Ok(0)`.
///
/// An ioctl error counts as dead: a reopen that lands on a healthy handle is cheap. An
/// attached-IDLE host cannot trip it, because its capture stream stays
/// `Prepared`/`Running` however long it is silent.
fn liveness_probe_dead(state: Option<State>) -> bool {
    match state {
        None => true,
        Some(State::Disconnected) => true,
        Some(_) => false,
    }
}

const CUSHION_DECAY_STABILITY_MS: u64 = 2000;

pub struct Mixer {
    inputs: Vec<Input>,
    output: RingOutput,
    /// Per-period sum: `period_frames * CHANNELS` samples at the i32 spine scale.
    /// `i64`, because two full-scale lanes would saturate an `i32` and the program duck
    /// has to pull such a sum back into range. `dsp::fill_ring_payload` saturates it.
    sum_buf: Vec<i64>,
    /// `sum_buf` saturated to i32, as bytes because the wire is explicitly
    /// LITTLE-endian.
    ring_payload: Vec<u8>,
    /// Pre-duck program for the assistant loudness meter.
    content_meter_buf: Vec<i16>,
    pub frames_written: Arc<AtomicU64>,
    /// -2 passes no renderer lane; non-negative passes only that source's lane. The
    /// correction/test lane is always mixed.
    selected_input_index: Arc<AtomicI32>,
    period_frames: u32,
    tts: TtsMixer,
    /// Smoothed program-lane duck gain (linear), persisted across periods; 1.0 = no
    /// duck. A ~25 dB duck applied as a hard per-period step clicks and pumps the music
    /// around every earcon/cue.
    program_duck_current: f32,
    program_duck_attack_step: f32,
    program_duck_release_step: f32,
    host_clock_ladder_l0: Arc<AtomicBool>,
    usb_connection_epoch: Arc<AtomicU64>,
    host_clock_timing_failed: Arc<AtomicBool>,
}

/// Where a lane's audio comes from.
pub(crate) enum LaneTransport {
    /// An snd-aloop capture substream.
    Aloop(PCM),
    /// The USB gadget capture, read directly (`hw:UAC2Gadget`).
    Direct(Box<DirectLane>),
    /// The USB lane with `JASPER_FANIN_USB_DIRECT` off: it opens nothing and renders
    /// silence, and keeps its roster label because mux still addresses it by
    /// SELECT. Distinct from an armed direct lane whose gadget is unplugged
    /// (`direct.present=false`).
    Disabled,
}

impl LaneTransport {
    /// Every aloop lane is required: a missing one would silently drop one renderer
    /// from the program. The USB lane has no aloop fallback (ADR-0281), and it starts
    /// without its gadget.
    pub(crate) fn open(label: &str, pcm_name: &str, config: &Config) -> Result<Self> {
        if !pcm_name.is_empty() {
            open_aloop_capture(pcm_name, config)
                .map(Self::Aloop)
                .with_context(|| format!("required fan-in input '{label}' failed to open"))
        } else if config.usb_direct_enabled {
            Ok(Self::Direct(Box::new(DirectLane::open(label, config)?)))
        } else {
            Ok(Self::Disabled)
        }
    }

    /// The STATUS `source` token, read by `jasper/fanin/status.py`.
    pub(crate) fn as_str(&self) -> &'static str {
        match self {
            Self::Aloop(_) => ALOOP_SOURCE,
            Self::Direct(_) => "direct",
            Self::Disabled => "disabled",
        }
    }
}

pub(crate) const ALOOP_SOURCE: &str = "lane";

/// A lane's gauges. The mixer thread writes them and STATUS reads the same
/// atomics.
pub struct LaneObservability {
    pub xrun_count: AtomicU64,
    /// `CLOCK_MONOTONIC` milliseconds of this lane's last xrun, or
    /// [`jasper_daemon::json::NEVER_MS`] until the first one.
    pub last_xrun_ms: AtomicU64,
    pub frames_read: AtomicU64,
    /// The most recent period's RMS in dBFS, ×100. Overwritten EVERY period from
    /// exactly the samples this lane read; silence renders the `RMS_DBFS_FLOOR` (-120
    /// dBFS). Telemetry only: mux decides on frame flow (ADR-0512).
    pub rms_dbfs_x100: AtomicI32,
    /// Cumulative frames DISCARDED by the catch-up resync (see `drain_input_excess`).
    pub catchup_resync_frames: AtomicU64,
    /// Cumulative catch-up resync EVENTS, one per high-water crossing.
    pub catchup_events: AtomicU64,
    /// Sum and count of the readable frames of an aloop lane before each period read;
    /// [`crate::lane_clock`] takes the mean.
    pub fill_frames_sum: AtomicU64,
    pub fill_samples: AtomicU64,
    /// The mean of the last steering interval.
    pub mean_fill_frames: AtomicU64,
    /// The rate control value in force; 0 while the lane is not steered.
    pub rate_shift: AtomicU64,
    /// Xruns not logged since this lane's last xrun line ([`xrun_log_due`]).
    pub xrun_log_suppressed: AtomicU64,
}

impl Default for LaneObservability {
    fn default() -> Self {
        Self {
            xrun_count: AtomicU64::new(0),
            last_xrun_ms: AtomicU64::new(jasper_daemon::json::NEVER_MS),
            frames_read: AtomicU64::new(0),
            rms_dbfs_x100: AtomicI32::new((RMS_DBFS_FLOOR * 100.0) as i32),
            catchup_resync_frames: AtomicU64::new(0),
            catchup_events: AtomicU64::new(0),
            fill_frames_sum: AtomicU64::new(0),
            fill_samples: AtomicU64::new(0),
            mean_fill_frames: AtomicU64::new(0),
            rate_shift: AtomicU64::new(0),
            xrun_log_suppressed: AtomicU64::new(0),
        }
    }
}

impl LaneObservability {
    /// Count, stamp and (unless [`xrun_log_due`] says no) log one xrun. The two gauges
    /// move together, so `last_xrun_age_ms` can never age out of step with
    /// `xrun_count`.
    fn note_xrun(&self, label: &str, op: &'static str) {
        let now = event_stamp_ms();
        let prev = self.last_xrun_ms.swap(now, Ordering::Relaxed);
        let count = self.xrun_count.fetch_add(1, Ordering::Relaxed) + 1;
        if !xrun_log_due(prev, now, self.xrun_log_suppressed.load(Ordering::Relaxed)) {
            self.xrun_log_suppressed.fetch_add(1, Ordering::Relaxed);
            return;
        }
        let suppressed = self.xrun_log_suppressed.swap(0, Ordering::Relaxed);
        warn!(
            "event=fanin.xrun source=input label={label} count={count} op={op} \
             suppressed={suppressed}"
        );
    }
}

pub struct Input {
    transport: LaneTransport,
    pub label: String,
    /// The device STATUS reports; empty when the lane opens none.
    pub pcm_name: String,
    /// Interleaved stereo at the i32 spine scale. Also the discard scratch of the
    /// catch-up drain.
    read_buf: Vec<i32>,
    pub obs: Arc<LaneObservability>,
    /// Wake fade-in and selection fade state (#3443). Silence is tracked before the
    /// selection gate and both windows are applied after it; inert on
    /// [`MEASUREMENT_LANE`].
    lane_fade: LaneFade,
}

impl Input {
    fn open(label: &str, pcm_name: &str, config: &Config) -> Result<Self> {
        let transport = LaneTransport::open(label, pcm_name, config)?;
        let device = match &transport {
            LaneTransport::Direct(direct) => &direct.obs.device,
            _ => pcm_name,
        };
        Ok(Self {
            label: label.to_string(),
            pcm_name: device.to_string(),
            read_buf: vec![0i32; (config.period_frames as usize) * (CHANNELS as usize)],
            obs: Arc::default(),
            lane_fade: LaneFade::for_lane(label, config.sample_rate),
            transport,
        })
    }

    pub(crate) fn source(&self) -> &'static str {
        self.transport.as_str()
    }

    pub(crate) fn direct(&self) -> Option<&DirectLane> {
        match &self.transport {
            LaneTransport::Direct(direct) => Some(direct),
            _ => None,
        }
    }
}

impl Mixer {
    pub fn new(config: &Config, tts: TtsInput) -> Result<Self> {
        let period_samples = (config.period_frames as usize) * (CHANNELS as usize);

        let mut inputs = Vec::with_capacity(INPUT_LANES.len());
        for (label, pcm_name) in INPUT_LANES {
            let input = Input::open(label, pcm_name, config)?;
            info!(
                "event=fanin.input.opened label={} pcm={} period_frames={} buffer_frames={} source={}",
                label,
                input.pcm_name,
                config.period_frames,
                config.input_buffer_frames,
                input.source(),
            );
            inputs.push(input);
        }

        // A geometry mismatch against an already-created ring is a config-class fault
        // (main() exits 78, which parks the unit); every other open error is TRANSIENT
        // and keeps the restart ladder. See
        // `jasper_ring::ring_open_error_is_config_class`.
        let geometry = Geometry {
            rate: config.sample_rate,
            channels: u32::from(CHANNELS),
            sample_format: SAMPLE_FORMAT_S32LE,
            period_frames: RING_SLOT_FRAMES,
            n_slots: PROGRAM_RING_SLOTS,
        };
        let writer = RingWriter::create_or_attach(RING_PATH, geometry)
            .map_err(|e| ring_open_error(RING_PATH, e))
            .with_context(|| format!("opening fan-in→camilla SHM ring {RING_PATH}"))?;
        let period_ns = (config.period_frames as u64) * 1_000_000_000 / (config.sample_rate as u64);
        // Read back from the header the writer attached against, so it is what the
        // reader on the other end sees.
        let attached = writer.geometry();
        info!(
            "event=fanin.ring.opened path={RING_PATH} slots={PROGRAM_RING_SLOTS} slot_frames={RING_SLOT_FRAMES} period_frames={} slots_per_step={} channels={}",
            config.period_frames,
            config.period_frames / RING_SLOT_FRAMES,
            attached.channels,
        );
        let obs = Arc::new(RingObservability {
            channels: attached.channels,
            ..Default::default()
        });
        let output = RingOutput {
            writer,
            obs,
            pace: PeriodPacer::new(period_ns),
            stall: RingStallTracker::new(),
        };

        if config.usb_direct_enabled {
            info!(
                "event=fanin.usb_direct.armed lane={} device={} (bridge hop + aloop cable removed on this lane)",
                USB_DIRECT_LANE, config.usb_direct_device,
            );
        }
        Ok(Self {
            inputs,
            output,
            sum_buf: vec![0i64; period_samples],
            ring_payload: vec![0u8; period_samples * BYTES_PER_SAMPLE],
            content_meter_buf: vec![0i16; period_samples],
            frames_written: Arc::new(AtomicU64::new(0)),
            selected_input_index: Arc::new(AtomicI32::new(-2)),
            period_frames: config.period_frames,
            tts: TtsMixer::new(tts),
            program_duck_current: 1.0,
            program_duck_attack_step: duck_step_per_frame(TTS_DUCK_ATTACK_MS, config.sample_rate),
            program_duck_release_step: duck_step_per_frame(TTS_DUCK_RELEASE_MS, config.sample_rate),
            host_clock_ladder_l0: Arc::new(AtomicBool::new(false)),
            usb_connection_epoch: Arc::new(AtomicU64::new(0)),
            host_clock_timing_failed: Arc::new(AtomicBool::new(false)),
        })
    }

    pub fn input_count(&self) -> usize {
        self.inputs.len()
    }

    pub fn inputs(&self) -> &[Input] {
        &self.inputs
    }

    /// The cross-thread signals of the `fanin-host-clock` thread. `Some` only with the
    /// USB DIRECT lane.
    pub fn host_clock_signals(&self) -> Option<crate::usb_clock::HostClockSignals> {
        let direct = self.inputs.iter().find_map(Input::direct)?;
        Some(crate::usb_clock::HostClockSignals {
            resampler: direct.resampler.observability(),
            direct: Arc::clone(&direct.obs),
            // The REVERSE signals: the servo thread only ever WRITES these.
            ladder_l0: Arc::clone(&self.host_clock_ladder_l0),
            connection_epoch: Arc::clone(&self.usb_connection_epoch),
            timing_failed: Arc::clone(&self.host_clock_timing_failed),
        })
    }

    /// Fan-in reports only whether frames are flowing; mux remains the sole routing
    /// authority.
    pub fn source_notify_signals(&self) -> Option<crate::source_notify::SourceNotifySignals> {
        self.inputs.iter().find_map(|input| {
            Some(crate::source_notify::SourceNotifySignals {
                lane: Arc::clone(&input.obs),
                direct: Arc::clone(&input.direct()?.obs),
            })
        })
    }

    /// The aloop lanes, for the steering thread.
    pub fn steered_lanes(&self) -> Vec<SteeredLane> {
        self.inputs
            .iter()
            .filter(|input| matches!(input.transport, LaneTransport::Aloop(_)))
            .map(|input| SteeredLane {
                label: input.label.clone(),
                pcm_name: input.pcm_name.clone(),
                obs: Arc::clone(&input.obs),
            })
            .collect()
    }

    pub fn ring_observability(&self) -> Arc<RingObservability> {
        Arc::clone(&self.output.obs)
    }

    pub fn selected_input_index(&self) -> Arc<AtomicI32> {
        Arc::clone(&self.selected_input_index)
    }

    /// Drive the work loop until `shutdown` is set. An error makes the daemon exit
    /// non-zero, so systemd's `Restart=on-failure` brings it back; xruns are handled
    /// inside `step()`.
    pub fn run(&mut self, shutdown: &AtomicBool, heartbeat: &Heartbeat) -> Result<()> {
        info!("event=fanin.mixer.running inputs={}", self.inputs.len());

        while !shutdown.load(Ordering::Relaxed) {
            self.step()?;
            heartbeat.bump_progress();
        }

        info!(
            "event=fanin.mixer.stopped frames_written={}",
            self.frames_written.load(Ordering::Relaxed),
        );

        Ok(())
    }

    fn step(&mut self) -> Result<()> {
        self.sum_buf.fill(0);

        // TTS is mixed after the program duck, so it stays unattenuated.
        let mut program_target = 1.0f32;
        if self.tts.prepare_period() {
            program_target = self.tts.program_duck_gain();
        }

        let period_frames = self.period_frames as usize;

        let decay_l0 = self.host_clock_ladder_l0.load(Ordering::Relaxed);
        let connection_epoch = self.usb_connection_epoch.load(Ordering::Relaxed);
        let timing_failed = self.host_clock_timing_failed.load(Ordering::Relaxed);
        let selected_input = self.selected_input_index.load(Ordering::Relaxed);
        for (idx, input) in self.inputs.iter_mut().enumerate() {
            let frames = match &mut input.transport {
                LaneTransport::Direct(direct) => {
                    direct
                        .resampler
                        .latency_context(connection_epoch, timing_failed);
                    direct.read_and_render(
                        &mut input.read_buf,
                        &input.label,
                        &input.obs,
                        period_frames,
                    )
                }
                LaneTransport::Aloop(pcm) => {
                    // BEFORE the period read, and INTENTIONALLY independent of the
                    // selection gate below: the kernel moves a de-selected or idle lane
                    // too.
                    drain_input_excess(
                        pcm,
                        &mut input.read_buf,
                        &input.label,
                        &input.obs,
                        period_frames,
                    );
                    read_input(
                        pcm,
                        &mut input.read_buf,
                        &input.label,
                        &input.obs,
                        period_frames,
                    )?
                }
                LaneTransport::Disabled => 0,
            };
            // Computed for EVERY lane BEFORE the selection gate, so a muxed-out lane
            // still reports its true level to STATUS.
            let active = frames * (CHANNELS as usize);
            let lane_rms_dbfs = jasper_resampler::rms_dbfs_i32(&input.read_buf[..active]);
            input
                .obs
                .rms_dbfs_x100
                .store((lane_rms_dbfs * 100.0).round() as i32, Ordering::Relaxed);
            // Wake fade-in, tracking half (#3443): for EVERY lane whatever the
            // selection, because silence is a property of what the lane CAPTURES. The
            // state machine's ARM_SILENCE_MS re-arm requirement bounds the INFO line.
            let woke = input
                .lane_fade
                .observe(&input.read_buf[..active], self.period_frames);
            if woke {
                info!("event=fanin.lane_wake_ramp label={}", input.label);
            }
            // AFTER the render, so the tick sees this period's fresh lock state, and
            // independent of the selection gate: the held target belongs to the lane's
            // clock reconciliation.
            if let LaneTransport::Direct(direct) = &mut input.transport {
                direct.resampler.tick_decay(decay_l0);
            }
            // Selection applies at the SUM only. The counters above are already
            // accounted, so mux still sees the frame flow of a host it silenced.
            let contributes = input_selected(selected_input, idx, &input.label);
            // Application half (#3443). The gate's verdict is an INPUT rather than a
            // `continue`: a lane mux has just dropped keeps reaching the sum until its
            // window closes, so a switch never cuts a full-amplitude waveform between
            // two samples. A lane that woke while deselected keeps its ramp owed until
            // `SELECT` lands.
            let reaches_sum = input.lane_fade.shape_period(
                &mut input.read_buf[..active],
                self.period_frames,
                contributes,
            );
            if !reaches_sum {
                continue;
            }
            mix_into(&mut self.sum_buf[..active], &input.read_buf[..active]);
        }
        // While the meter is paused, `observe_content_period` would only discard it.
        if !self.tts.content_meter_paused() {
            saturate_to_i16(&self.sum_buf, &mut self.content_meter_buf);
            self.tts.observe_content_period(&self.content_meter_buf);
        }
        if program_target == 1.0 && self.program_duck_current == 1.0 {
            // no duck — common path, nothing to do
        } else if program_target == self.program_duck_current {
            apply_gain_to_sum(&mut self.sum_buf, self.program_duck_current);
        } else {
            self.program_duck_current = ramp_program_duck(
                &mut self.sum_buf,
                CHANNELS as usize,
                self.program_duck_current,
                program_target,
                self.program_duck_attack_step,
                self.program_duck_release_step,
            );
        }
        self.tts.mix_period(&mut self.sum_buf);

        fill_ring_payload(&self.sum_buf, &mut self.ring_payload);
        // Only frames that actually ENTERED the ring: a fully-dropped period (reader
        // absent / stuck) adds nothing.
        let published_frames =
            write_ring_period(&mut self.output, &self.ring_payload, self.period_frames);
        for input in &mut self.inputs {
            if let LaneTransport::Direct(direct) = &mut input.transport {
                direct.resampler.output_published(published_frames);
            }
        }
        self.frames_written
            .fetch_add(published_frames as u64, Ordering::Relaxed);
        Ok(())
    }
}

/// Whether a lane is WANTED in the sum this period. Not the gate: `mixer::lane_fade`
/// carries the lane to or from that state across a 10 ms window.
fn input_selected(selected_input: i32, input_index: usize, label: &str) -> bool {
    selected_input == input_index as i32 || label == MEASUREMENT_LANE
}

/// How many WHOLE periods a lane with `avail` readable frames must discard to come back
/// to `CATCHUP_TARGET_PERIODS`; 0 at or below the high-water. Whole periods only,
/// because a fraction would shear the lane against its siblings in the sum. At least
/// the target stays readable, so the read that follows still gets a full period.
pub(crate) fn catchup_drain_periods(avail: i64, period_frames: i64) -> i64 {
    // PANIC-AUDITED: period_frames is the daemon's fixed period-size config, not external input
    debug_assert!(period_frames > 0);
    let high_water = period_frames * CATCHUP_HIGH_WATER_PERIODS;
    if avail <= high_water {
        return 0;
    }
    let target = period_frames * CATCHUP_TARGET_PERIODS;
    // avail > high_water >= target ⇒ (avail - target) > 0.
    let excess_periods = (avail - target) / period_frames; // floor
    excess_periods.min(CATCHUP_MAX_DRAIN_PERIODS)
}

/// Resolve the input resampler's burst-ring capacity (frames). A non-zero `requested`
/// pins it; `0` derives twice the lane's ALSA `input_buffer_frames`: on USB hardware a
/// 4096-frame ring stayed locked but still overran on snd-aloop burst arrivals, while
/// 8192 absorbed them without steady latency. Floored to the resampler's STRUCTURAL
/// minimum, so a tiny value can never make `LaneResampler::new` reject the ring.
fn resampler_ring_frames(
    requested_ring_frames: u32,
    input_buffer_frames: u32,
    target_frames: u32,
    warmup_cushion_frames: u32,
    period_frames: u32,
) -> usize {
    let radius = jasper_resampler::RADIUS_FRAMES as usize;
    let min_ring = target_frames as usize
        + warmup_cushion_frames as usize
        + period_frames as usize
        + radius
        + 1;
    let requested = if requested_ring_frames > 0 {
        requested_ring_frames as usize
    } else {
        (input_buffer_frames as usize).saturating_mul(2)
    };
    requested.max(min_ring)
}

fn build_lane_resampler(label: &str, config: &Config) -> Result<LaneResampler> {
    let ring_frames = resampler_ring_frames(
        config.input_resampler_ring_frames,
        config.input_buffer_frames,
        config.input_resampler_target_frames,
        config.input_resampler_warmup_cushion_frames,
        config.period_frames,
    );
    let cushion = config.input_resampler_warmup_cushion_frames as usize;
    let target = config.input_resampler_target_frames as usize;
    let decay_params = crate::lane_resampler::DecayParams {
        enabled: config.input_resampler_cushion_decay_enabled,
        floor_frames: config.input_resampler_cushion_decay_floor_frames as u64,
        stability_ms: CUSHION_DECAY_STABILITY_MS,
    };
    let resampler = LaneResampler::new(
        CHANNELS as usize,
        config.period_frames,
        config.sample_rate,
        target,
        cushion,
        config.input_resampler_max_adjust_ppm as f64,
        ring_frames,
        decay_params,
    )
    .map_err(anyhow::Error::msg)
    .with_context(|| format!("building the resampler of input '{label}'"))?;
    // With decay armed, the held target is the acquisition CEILING it decays FROM.
    let decay_note = if config.input_resampler_cushion_decay_enabled {
        format!(
            "decay=on floor={}",
            config.input_resampler_cushion_decay_floor_frames
        )
    } else {
        "decay=off".to_string()
    };
    info!(
        "event=fanin.resampler.armed lane={label} target_frames={target} \
         held_target_frames={} warmup_cushion_frames={cushion} max_adjust_ppm={} \
         ring_frames={ring_frames} {decay_note} (DLL-steered to DAC clock)",
        target + cushion,
        config.input_resampler_max_adjust_ppm,
    );
    Ok(resampler)
}

/// Taxonomy for every non-blocking ALSA read/query in this mixer. The caller decides
/// what `Fatal` means: ordinary lanes propagate it, the USB direct lane goes Absent.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum PcmIoFate {
    /// `EAGAIN` — no data ready right now; stop draining this period.
    WouldBlock,
    /// `EPIPE`/`ESTRPIPE` — an overrun.
    Xrun,
    /// Any other errno (ENODEV on unplug, etc.).
    Fatal,
}

fn classify_pcm_errno(errno: i32) -> PcmIoFate {
    if errno == libc::EAGAIN {
        PcmIoFate::WouldBlock
    } else if is_xrun_errno(errno) {
        PcmIoFate::Xrun
    } else {
        PcmIoFate::Fatal
    }
}

/// Read and throw away up to `periods` whole periods, returning the frames discarded.
/// `Err(EAGAIN)`, once the ring holds less than one period, is the normal early stop.
fn discard_periods<S: Copy>(io: &IO<'_, S>, scratch: &mut [S], periods: i64) -> u64 {
    let mut discarded: u64 = 0;
    for _ in 0..periods {
        match io.readi(scratch) {
            Ok(0) => break,
            Ok(n) => discarded += n as u64,
            Err(_) => break,
        }
    }
    discarded
}

/// Once per lane per period, BEFORE `read_input`: samples the fill for
/// [`crate::lane_clock`], and drains the backlog to one period when it crosses the
/// high-water, which loses audio. A healthy lane costs a single non-blocking
/// `avail_update`. RT-safe: no allocation, no blocking, a capped number of discard
/// reads, and a count-gated log.
fn drain_input_excess(
    pcm: &PCM,
    read_buf: &mut [i32],
    label: &str,
    obs: &LaneObservability,
    period_frames: usize,
) {
    // Recovery belongs to `read_input`.
    let avail = match pcm.avail_update() {
        Ok(a) => a,
        Err(_) => return,
    };
    obs.fill_frames_sum
        .fetch_add(avail.max(0) as u64, Ordering::Relaxed);
    obs.fill_samples.fetch_add(1, Ordering::Relaxed);
    let to_drain = catchup_drain_periods(avail, period_frames as i64);
    if to_drain == 0 {
        return; // healthy lane — the overwhelmingly common path.
    }

    // `read_input` overwrites this scratch next.
    let discarded_frames = match pcm.io_i32() {
        Ok(io) => discard_periods(&io, read_buf, to_drain),
        Err(_) => return,
    };
    if discarded_frames == 0 {
        return;
    }

    obs.catchup_resync_frames
        .fetch_add(discarded_frames, Ordering::Relaxed);
    let events = obs.catchup_events.fetch_add(1, Ordering::Relaxed) + 1;
    if events == 1 || events % CATCHUP_LOG_EVERY == 0 {
        warn!(
            "event=fanin.input.catchup label={} discarded_frames={} avail_frames={} \
             target_frames={} events={} total_resync_frames={}",
            label,
            discarded_frames,
            avail,
            period_frames * (CATCHUP_TARGET_PERIODS as usize),
            events,
            obs.catchup_resync_frames.load(Ordering::Relaxed),
        );
    }
}

/// `CLOCK_MONOTONIC` milliseconds for a `NEVER_MS`-sentinel recency stamp,
/// on the same timeline `state` ages it against.
pub(crate) fn event_stamp_ms() -> u64 {
    jasper_ring::monotonic_ns() / 1_000_000
}

/// Read up to `requested_frames` into `read_buf`, returning the frames read. `EAGAIN`
/// and a recovered overrun return 0 with silence. Any other error propagates: it is
/// structural (PCM closed, driver fault).
fn read_input(
    pcm: &PCM,
    read_buf: &mut [i32],
    label: &str,
    obs: &LaneObservability,
    requested_frames: usize,
) -> Result<usize> {
    let read = pcm
        .io_i32()
        .context("getting i32 IO handle for input")?
        .readi(read_buf);
    match read {
        Ok(frames) => {
            obs.frames_read.fetch_add(frames as u64, Ordering::Relaxed);
            // Never leave stale samples behind a short read.
            if frames < requested_frames {
                read_buf[frames * (CHANNELS as usize)..].fill(0);
            }
            Ok(frames)
        }
        Err(e) => match classify_pcm_errno(e.errno()) {
            PcmIoFate::WouldBlock => {
                read_buf.fill(0);
                Ok(0)
            }
            PcmIoFate::Xrun => {
                obs.note_xrun(label, "readi");
                pcm.try_recover(e, true).context("recovering input xrun")?;
                read_buf.fill(0);
                Ok(0)
            }
            PcmIoFate::Fatal => Err(e).with_context(|| format!("reading from input {label}")),
        },
    }
}

/// Cap on period-equivalent reads in one DIRECT drain, so a pathological `avail`
/// (driver fault) cannot spin the hot loop. Frames beyond the cap stay in the kernel
/// ring until the next period.
const RESAMPLER_MAX_READ_PERIODS: i64 = 64;

fn resampler_read_budget_frames(avail: Frames, period_frames: usize) -> usize {
    if avail <= 0 {
        return 0;
    }
    let max_frames = period_frames.saturating_mul(RESAMPLER_MAX_READ_PERIODS as usize);
    (avail as usize).min(max_frames)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn drain_avail_bucket_boundaries() {
        assert_eq!(drain_avail_bucket(-5), 0); // negative clamps into bucket 0
        assert_eq!(drain_avail_bucket(0), 0);
        assert_eq!(drain_avail_bucket(63), 0);
        assert_eq!(drain_avail_bucket(64), 1);
        assert_eq!(drain_avail_bucket(127), 1);
        assert_eq!(drain_avail_bucket(128), 2);
        assert_eq!(drain_avail_bucket(191), 2);
        assert_eq!(drain_avail_bucket(192), 3);
        assert_eq!(drain_avail_bucket(255), 3);
        assert_eq!(drain_avail_bucket(256), 4);
        assert_eq!(drain_avail_bucket(319), 4);
        assert_eq!(drain_avail_bucket(320), 5);
        assert_eq!(drain_avail_bucket(100_000), 5); // saturates in top bucket
                                                    // The measured ~186-frame standing dwell lands in bucket 2 ([128,192)).
        assert_eq!(drain_avail_bucket(186), 2);
    }

    #[test]
    fn drain_stats_record_accumulates() {
        let stats = DrainStats::default();
        stats.record(64); // bucket 1
        stats.record(186); // bucket 2
        stats.record(320); // bucket 5
        assert_eq!(stats.count.load(Ordering::Relaxed), 3);
        assert_eq!(stats.sum.load(Ordering::Relaxed), 64 + 186 + 320);
        assert_eq!(stats.max.load(Ordering::Relaxed), 320);
        assert_eq!(stats.hist[1].load(Ordering::Relaxed), 1);
        assert_eq!(stats.hist[2].load(Ordering::Relaxed), 1);
        assert_eq!(stats.hist[5].load(Ordering::Relaxed), 1);
        assert_eq!(stats.hist[0].load(Ordering::Relaxed), 0);
        // A negative avail records as 0 into bucket 0 and does not raise max.
        stats.record(-1);
        assert_eq!(stats.hist[0].load(Ordering::Relaxed), 1);
        assert_eq!(stats.max.load(Ordering::Relaxed), 320);
        assert_eq!(stats.sum.load(Ordering::Relaxed), 64 + 186 + 320);
    }

    #[test]
    fn classify_pcm_errno_maps_c1_fates() {
        assert_eq!(classify_pcm_errno(libc::EAGAIN), PcmIoFate::WouldBlock);
        assert_eq!(classify_pcm_errno(libc::EPIPE), PcmIoFate::Xrun);
        assert_eq!(classify_pcm_errno(libc::ESTRPIPE), PcmIoFate::Xrun);
        // Caller-specific: the direct lane goes Absent, ordinary lanes propagate it.
        assert_eq!(classify_pcm_errno(libc::ENODEV), PcmIoFate::Fatal);
        assert_eq!(classify_pcm_errno(libc::EIO), PcmIoFate::Fatal);
    }

    #[test]
    fn direct_cadences_keep_their_shipped_period_counts() {
        // A change to `periods_for_ms` or to the render geometry must not silently
        // retime the gadget recovery paths.
        assert_eq!(DIRECT_REOPEN_RETRY_PERIODS, 375);
        assert_eq!(DIRECT_ZOMBIE_ZERO_AVAIL_PERIODS, 375);
        assert_eq!(DIRECT_LIVENESS_PROBE_EVERY_PERIODS, 187);
    }

    #[test]
    fn direct_health_is_broken_only_after_frames_flowed_and_stopped() {
        const LIMIT: u64 = DIRECT_ZOMBIE_ZERO_AVAIL_PERIODS;
        for (present, flowed, zero_avail_streak, expected) in [
            (true, true, 0, "capturing"),
            (true, true, LIMIT - 1, "capturing"),
            (true, true, LIMIT, "broken"),
            // An attached host that never streamed reads zero for as long as it is
            // silent. A verdict here would reopen the handle every ~2 s.
            (true, false, 0, "idle"),
            (true, false, u64::MAX, "idle"),
            // Going Absent clears the flowed latch.
            (false, false, 0, "idle"),
            (false, false, u64::MAX, "idle"),
        ] {
            let obs = DirectObservability {
                present: AtomicBool::new(present),
                frames_flowed_since_open: AtomicBool::new(flowed),
                zero_avail_streak: AtomicU64::new(zero_avail_streak),
                ..Default::default()
            };
            assert_eq!(
                obs.health(),
                expected,
                "{present} {flowed} {zero_avail_streak}"
            );
        }
    }

    #[test]
    fn liveness_probe_dead_when_ioctl_errored() {
        // The routine post-deploy shape: a fresh handle that never flowed a frame,
        // rebuilt underneath us.
        assert!(liveness_probe_dead(None));
    }

    #[test]
    fn liveness_probe_dead_when_state_disconnected() {
        assert!(liveness_probe_dead(Some(State::Disconnected)));
    }

    #[test]
    fn liveness_probe_alive_on_every_live_state() {
        // An idle-but-attached host keeps its capture stream in a live state however
        // long it sits silent, so the probe must stay quiet.
        //
        // That the ioctl really reports the disconnect across a gadget rebuild is
        // kernel behavior no unit test can pin: on a speaker,
        // `.fanin.inputs[].direct.card_gen_reopens` must tick across a
        // `systemctl restart jasper-usbsink`.
        for state in [
            State::Open,
            State::Setup,
            State::Prepared,
            State::Running,
            State::XRun,
            State::Draining,
            State::Paused,
            State::Suspended,
        ] {
            assert!(
                !liveness_probe_dead(Some(state)),
                "live state {state:?} must not trip the liveness probe"
            );
        }
    }

    #[test]
    fn resampler_ring_frames_derives_floors_and_overrides() {
        let radius = jasper_resampler::RADIUS_FRAMES as usize;
        let min_ring = |target: u32, cushion: u32, period: u32| {
            target as usize + cushion as usize + period as usize + radius + 1
        };

        assert_eq!(
            resampler_ring_frames(0, 4096, 512, 256, 256),
            8192,
            "0 derives a 2x burst ring from input_buffer_frames"
        );

        assert_eq!(
            resampler_ring_frames(8192, 4096, 512, 256, 256),
            8192,
            "explicit ring_frames overrides the derived value"
        );

        let floor = min_ring(512, 256, 256);
        assert_eq!(
            resampler_ring_frames(0, 64, 512, 256, 256),
            floor,
            "a tiny input buffer floors to the structural minimum"
        );
        assert_eq!(
            resampler_ring_frames(100, 64, 512, 256, 256),
            floor,
            "a tiny explicit override also floors to the structural minimum"
        );

        assert!(
            resampler_ring_frames(0, 0, 512, 512, 256) > resampler_ring_frames(0, 0, 512, 256, 256),
            "a larger cushion raises the ring floor"
        );
    }

    #[test]
    fn resampler_read_budget_drains_partials_and_caps_pathological_backlog() {
        // The final partial period too: a residue left behind fills the lane even
        // though the resampler's own ring has room.
        assert_eq!(
            resampler_read_budget_frames(TEST_PERIOD + 17, TEST_PERIOD as usize),
            (TEST_PERIOD + 17) as usize,
        );
        assert_eq!(
            resampler_read_budget_frames(TEST_PERIOD - 1, TEST_PERIOD as usize),
            (TEST_PERIOD - 1) as usize,
        );
        assert_eq!(resampler_read_budget_frames(0, TEST_PERIOD as usize), 0);
        assert_eq!(resampler_read_budget_frames(-1, TEST_PERIOD as usize), 0);

        let cap = (TEST_PERIOD as usize) * (RESAMPLER_MAX_READ_PERIODS as usize);
        assert_eq!(
            resampler_read_budget_frames(10_000 * TEST_PERIOD, TEST_PERIOD as usize),
            cap,
            "read budget must stay bounded on bogus/pathological avail"
        );
    }

    #[test]
    fn selected_input_passes_selected_and_correction() {
        assert!(input_selected(1, 1, "airplay"));
        assert!(!input_selected(1, 0, "spotify"));
        assert!(input_selected(1, 4, "correction"));
        assert!(!input_selected(-2, 0, "spotify"));
        assert!(input_selected(-2, 4, "correction"));
    }

    const TEST_PERIOD: i64 = 256;

    #[test]
    fn xrun_logs_first_after_quiet_then_every_nth_in_a_storm() {
        let never = jasper_daemon::json::NEVER_MS;
        assert!(xrun_log_due(never, 5, 0), "the first xrun ever logs");
        assert!(
            xrun_log_due(1_000, 1_000 + XRUN_LOG_QUIET_MS, 0),
            "after quiet"
        );
        assert!(!xrun_log_due(1_000, 1_005, 0), "inside a storm");
        assert!(!xrun_log_due(1_000, 1_005, CATCHUP_LOG_EVERY - 2));
        assert!(
            xrun_log_due(1_000, 1_005, CATCHUP_LOG_EVERY - 1),
            "every Nth"
        );
    }

    #[test]
    fn catchup_no_drain_at_or_below_high_water() {
        for periods in 0..=CATCHUP_HIGH_WATER_PERIODS {
            assert_eq!(
                catchup_drain_periods(periods * TEST_PERIOD, TEST_PERIOD),
                0,
                "avail={} periods must not drain",
                periods,
            );
        }
    }

    #[test]
    fn catchup_drains_excess_down_to_one_period() {
        // One over the high-water.
        assert_eq!(catchup_drain_periods(15 * TEST_PERIOD, TEST_PERIOD), 14);
        // The full 4096-frame input buffer.
        assert_eq!(catchup_drain_periods(16 * TEST_PERIOD, TEST_PERIOD), 15);
    }

    #[test]
    fn catchup_leaves_at_least_target_and_makes_progress() {
        // Never an induced underrun, and always progress.
        let target = CATCHUP_TARGET_PERIODS * TEST_PERIOD;
        for periods in (CATCHUP_HIGH_WATER_PERIODS + 1)..200 {
            let avail = periods * TEST_PERIOD;
            let drained = catchup_drain_periods(avail, TEST_PERIOD);
            assert!(drained > 0, "avail={} must drain", avail);
            let remaining = avail - drained * TEST_PERIOD;
            assert!(
                remaining >= target,
                "avail={} drained={} remaining={} < target={}",
                avail,
                drained,
                remaining,
                target,
            );
        }
    }

    #[test]
    fn catchup_fractional_excess_is_floored() {
        // The excess floors, so a period that is not fully there is never discarded.
        let target = CATCHUP_TARGET_PERIODS * TEST_PERIOD;
        let avail = CATCHUP_HIGH_WATER_PERIODS * TEST_PERIOD + (TEST_PERIOD - 1);
        let drained = catchup_drain_periods(avail, TEST_PERIOD);
        let remaining = avail - drained * TEST_PERIOD;
        assert!(
            remaining >= target,
            "remaining={} < target={}",
            remaining,
            target
        );
    }

    #[test]
    fn catchup_is_bounded_by_max() {
        assert_eq!(
            catchup_drain_periods(10_000 * TEST_PERIOD, TEST_PERIOD),
            CATCHUP_MAX_DRAIN_PERIODS,
        );
    }

    #[test]
    fn catchup_zero_or_negative_avail_never_drains() {
        // `avail_update` can momentarily report 0, and a negative (odd driver state)
        // must not underflow.
        assert_eq!(catchup_drain_periods(0, TEST_PERIOD), 0);
        assert_eq!(catchup_drain_periods(-1, TEST_PERIOD), 0);
        assert_eq!(catchup_drain_periods(-10_000, TEST_PERIOD), 0);
    }

    #[test]
    // The asserts compare named const tuning parameters: that IS the regression guard.
    #[allow(clippy::assertions_on_constants)]
    fn catchup_high_water_brackets_stall_occupancy_and_buffer() {
        // The bounds [`CATCHUP_HIGH_WATER_PERIODS`] documents.
        const STEERED_FILL_PERIODS: i64 = 6; // ~5.1, ceil
        const SCHED_STALL_PERIODS: i64 = 7; // ~6.9, ceil (36.8 ms stressed Pi 5)
        const HEALTHY_PEAK_OCCUPANCY_PERIODS: i64 = STEERED_FILL_PERIODS + SCHED_STALL_PERIODS; // 13
        assert!(
            CATCHUP_HIGH_WATER_PERIODS > HEALTHY_PEAK_OCCUPANCY_PERIODS,
            "high_water={} must clear the healthy fill+stall peak occupancy ({} periods)",
            CATCHUP_HIGH_WATER_PERIODS,
            HEALTHY_PEAK_OCCUPANCY_PERIODS,
        );
        assert_eq!(
            catchup_drain_periods(HEALTHY_PEAK_OCCUPANCY_PERIODS * TEST_PERIOD, TEST_PERIOD),
            0,
            "a healthy fill+stall occupancy peak must never be drop-resynced",
        );

        const DEFAULT_INPUT_BUFFER_PERIODS: i64 = 16; // 4096 / 256
        assert!(
            CATCHUP_HIGH_WATER_PERIODS < DEFAULT_INPUT_BUFFER_PERIODS,
            "high_water={} must stay under the input buffer ({} periods)",
            CATCHUP_HIGH_WATER_PERIODS,
            DEFAULT_INPUT_BUFFER_PERIODS,
        );
    }

    use jasper_ring::{RingReader, SlotRead};
    use jasper_tts_protocol::loudness::{gain_db_to_linear, AssistantLoudnessConfig};
    use jasper_tts_protocol::{flush::QueuedFlush, QueuedTtsCommand, TtsCommand};
    use std::sync::atomic::AtomicU64 as TestAtomicU64;
    use std::sync::mpsc::SyncSender;

    use crate::tts::tts_channels;

    static RING_MIXER_TEST_SEQ: TestAtomicU64 = TestAtomicU64::new(0);

    pub(super) fn ring_geometry(n_slots: u32) -> Geometry {
        Geometry {
            rate: 48_000,
            channels: u32::from(CHANNELS),
            sample_format: SAMPLE_FORMAT_S32LE,
            period_frames: RING_SLOT_FRAMES,
            n_slots,
        }
    }

    pub(super) fn tmp_ring_output(n_slots: u32, tag: &str) -> (RingOutput, String) {
        let dir = std::env::temp_dir().join(format!(
            "jts-fanin-ring-{}-{}-{}",
            tag,
            std::process::id(),
            RING_MIXER_TEST_SEQ.fetch_add(1, Ordering::Relaxed)
        ));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("program.ring").to_string_lossy().into_owned();
        let writer = RingWriter::create_or_attach(&path, ring_geometry(n_slots)).unwrap();
        let obs = Arc::new(RingObservability::default());
        let ring = RingOutput {
            writer,
            obs,
            // One 256-frame period at 48k, in ns.
            pace: PeriodPacer::new(256 * 1_000_000_000 / 48_000),
            stall: RingStallTracker::new(),
        };
        (ring, path)
    }

    /// One period's mix sum rendered into the bytes `step()` publishes.
    pub(super) fn payload_of(sum: &[i64]) -> Vec<u8> {
        let mut payload = vec![0u8; sum.len() * BYTES_PER_SAMPLE];
        fill_ring_payload(sum, &mut payload);
        payload
    }

    /// The i32 samples a reader takes off one slot of published bytes.
    pub(super) fn samples_of(slot: &[u8]) -> Vec<i32> {
        slot.chunks_exact(BYTES_PER_SAMPLE)
            .map(|c| i32::from_le_bytes(c.try_into().unwrap()))
            .collect()
    }

    pub(super) fn cleanup_ring(path: &str) {
        let _ = std::fs::remove_file(path);
        if let Some(parent) = std::path::Path::new(path).parent() {
            let _ = std::fs::remove_dir(parent);
        }
    }

    /// Keep the returned senders alive for the mixer's whole life.
    fn ducking_tts_mixer(
        payload: &[i32],
        program_duck_db: f32,
    ) -> (
        TtsMixer,
        SyncSender<QueuedTtsCommand>,
        SyncSender<QueuedFlush>,
    ) {
        let (tx, rx, flush_tx, flush_rx, metrics, _epoch) = tts_channels(48_000);
        let mixer = TtsMixer::new(TtsInput {
            rx,
            flush_rx,
            metrics,
            max_pending_frames: 48_000,
            program_duck_db,
            cue_duck_db: -6.0,
            assistant_loudness: AssistantLoudnessConfig::default(),
            assistant_reference: None,
            assistant_reference_tx: None,
        });
        for command in [
            TtsCommand::ProgramDuckOn,
            TtsCommand::AudioWide(payload.to_vec()),
        ] {
            tx.send(QueuedTtsCommand { epoch: 0, command }).unwrap();
        }
        (mixer, tx, flush_tx)
    }

    /// `step()` ducks the summed renderer lanes and mixes TTS on top, so a voice turn
    /// is never attenuated by its own duck.
    ///
    /// The mixer runs with NO program lane, which still separates the two orders: a
    /// duck applied AFTER the TTS mix scales the published TTS period. The
    /// ducked-program half is pinned by
    /// `ring_output_carries_post_duck_post_tts_period`.
    #[test]
    fn step_mixes_the_tts_period_after_the_program_duck() {
        const PROGRAM_DUCK_DB: f32 = -25.0;
        // 96 of the period's 128 frames, so the tail carries no TTS at all.
        const TTS_FRAMES: usize = 96;

        let period_frames = RING_SLOT_FRAMES;
        let period_samples = (period_frames as usize) * (CHANNELS as usize);

        let (output, out_path) = tmp_ring_output(8, "duck_order");
        let mut reader = RingReader::create_or_attach(&out_path, ring_geometry(8)).unwrap();
        let mut slot = vec![0u8; period_samples * BYTES_PER_SAMPLE];
        // Prime the reader heartbeat so the writer takes the publish path.
        assert_eq!(reader.try_consume_slot_bytes(&mut slot), SlotRead::Empty);

        let payload = vec![30_000 << 16; TTS_FRAMES * (CHANNELS as usize)];
        let (tts, _tx, _flush_tx) = ducking_tts_mixer(&payload, PROGRAM_DUCK_DB);
        let duck_gain = gain_db_to_linear(PROGRAM_DUCK_DB);

        let mut mixer = Mixer {
            inputs: Vec::new(),
            output,
            sum_buf: vec![0i64; period_samples],
            ring_payload: vec![0u8; period_samples * BYTES_PER_SAMPLE],
            content_meter_buf: vec![0i16; period_samples],
            frames_written: Arc::new(AtomicU64::new(0)),
            selected_input_index: Arc::new(AtomicI32::new(-2)),
            period_frames,
            tts,
            // A SETTLED duck: target and persisted gain already agree.
            program_duck_current: duck_gain,
            program_duck_attack_step: duck_step_per_frame(20, 48_000),
            program_duck_release_step: duck_step_per_frame(200, 48_000),
            host_clock_ladder_l0: Arc::new(AtomicBool::new(false)),
            usb_connection_epoch: Arc::new(AtomicU64::new(0)),
            host_clock_timing_failed: Arc::new(AtomicBool::new(false)),
        };

        // The UNATTENUATED TTS period: what `tts.mix_period` adds to a ZERO sum.
        let (mut reference, _ref_tx, _ref_flush_tx) = ducking_tts_mixer(&payload, PROGRAM_DUCK_DB);
        let mut tts_only = vec![0i64; period_samples];
        assert!(reference.prepare_period());
        reference.observe_content_period(&vec![0i16; period_samples]);
        reference.mix_period(&mut tts_only);
        assert!(
            tts_only
                .iter()
                .any(|&t| t > ((jasper_pcm::widen_i16_to_i32(i16::MAX) as f32) * duck_gain) as i64),
            "fixture: the TTS period must ride above a ducked full-scale sample, or a \
             duck applied after the TTS mix would be indistinguishable from one applied \
             before it"
        );

        mixer.step().unwrap();

        assert_eq!(reader.try_consume_slot_bytes(&mut slot), SlotRead::Filled);
        assert_eq!(
            slot,
            payload_of(&tts_only),
            "the ring must carry the UNATTENUATED TTS period"
        );
        assert!(
            samples_of(&slot)[TTS_FRAMES * (CHANNELS as usize)..]
                .iter()
                .all(|&s| s == 0),
            "past the TTS period nothing but the (silent) ducked sum is published"
        );
        // What a duck applied AFTER the TTS mix would have published instead.
        let ducked_tts: Vec<i64> = tts_only
            .iter()
            .map(|&t| ((t as f32) * duck_gain).round() as i64)
            .collect();
        assert_ne!(
            slot,
            payload_of(&ducked_tts),
            "the TTS period must not carry the program duck"
        );

        cleanup_ring(&out_path);
    }

    /// The gadget-shaped input stream the byte-identity golden runs on.
    ///
    /// NOT constant: a constant survives any normalised interpolation kernel unchanged,
    /// so a DC golden would not pin the resampling. The low bits are populated, so any
    /// narrowing shows, and the two tones are phase-continuous across the whole buffer.
    fn golden_gadget_stream(frames: usize) -> Vec<i32> {
        let mut out = Vec::with_capacity(frames * (CHANNELS as usize));
        for n in 0..frames {
            let t = n as f64;
            // Well inside full scale, so nothing clips.
            let l = (0.31 * (t * 0.013).sin() + 0.11 * (t * 0.211).sin()) * 2_000_000_000.0;
            let r = (0.27 * (t * 0.019).cos() + 0.09 * (t * 0.077).sin()) * 2_000_000_000.0;
            out.push(jasper_resampler::clamp_i32(l));
            out.push(jasper_resampler::clamp_i32(r));
        }
        out
    }

    /// THE BYTE-IDENTITY GOLDEN for the program wire: the stream above through the
    /// DIRECT lane's whole route (resampler push, render, sum, payload fill).
    ///
    /// What moves it: any narrowing or shift on the route; the scale of the resampler
    /// ring or of the sum; the i64→i32 saturation; the payload's byte order.
    #[test]
    fn the_direct_route_is_byte_identical_to_its_committed_golden() {
        let output = direct_route_golden_output();
        let expected: [i32; 24] = [
            453583763, 143264454, 503897903, 136160263, 554607748, 130001019, 603660574, 124776517,
            649073279, 120470397, 689020309, 117060255, 721914606, 114517801, 746477971, 112809037,
            761797728, 111894479, 767367178, 111729406, 763108045, 112264149, 749373919, 113444399,
        ];
        assert_eq!(
            &output[..expected.len()],
            &expected,
            "the DIRECT route's published period drifted from its committed golden"
        );
        // A second window, past the ramp-adjacent leading samples.
        let tail: [i32; 8] = [
            676817580, -533234671, 648401174, -522469089, 612021137, -511484259, 569057559,
            -500361258,
        ];
        assert_eq!(&output[200..208], &tail, "golden tail window drifted");
    }

    /// What a steady-state period publishes, from the SAME primitives the daemon uses
    /// in the same order.
    fn direct_route_golden_output() -> Vec<i32> {
        const PERIOD: u32 = 256;
        const CH: usize = CHANNELS as usize;
        let mut lane = LaneResampler::new(
            CH,
            PERIOD,
            48_000,
            512,
            PERIOD as usize,
            500.0,
            8_192,
            crate::lane_resampler::DecayParams::disabled(),
        )
        .expect("lane resampler builds");
        let mut rendered = vec![0i32; PERIOD as usize * CH];
        let mut phase = 0usize;
        // Feed a period per render, as the gadget does; prime deep enough to lock.
        let feed = |lane: &mut LaneResampler, phase: &mut usize, frames: usize| {
            let gadget = golden_gadget_stream(*phase + frames);
            lane.push_input(&gadget[*phase * CH..]);
            *phase += frames;
        };
        feed(
            &mut lane,
            &mut phase,
            512 + PERIOD as usize + 17 + PERIOD as usize,
        );
        for _ in 0..3 {
            feed(&mut lane, &mut phase, PERIOD as usize);
            assert_eq!(lane.render_period(&mut rendered), PERIOD as usize);
        }
        let mut sum = vec![0i64; rendered.len()];
        mix_into(&mut sum, &rendered);
        let payload = payload_of(&sum);
        samples_of(&payload)
    }

    /// Printer to RE-capture the golden:
    /// `cargo test print_direct_golden -- --ignored --nocapture`.
    #[test]
    #[ignore]
    fn print_direct_golden() {
        let out = direct_route_golden_output();
        println!("HEAD24 {:?}", &out[..24]);
        println!("TAIL8 {:?}", &out[200..208]);
    }
}
