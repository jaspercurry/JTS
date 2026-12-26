// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

//! The assistant mixer: accepts 48 kHz stereo S32_LE speech and cue audio from the
//! assistant socket and, for each period of the program, meters it, ducks it, and adds
//! the assistant audio at its peak-capped gain.
//!
//! [`MixStage`] says where the daemon runs it: before CamillaDSP in `jasper-fanin`, or
//! after it in `jasper-outputd` on the leader of a bonded pair (ADR-0526).

use std::collections::VecDeque;
use std::os::unix::net::UnixStream;
use std::path::Path;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::mpsc::{Receiver, Sender, SyncSender};
use std::sync::Arc;
use std::thread::JoinHandle;
use std::time::{Duration, Instant};

use anyhow::Result;
use log::{info, warn};
use serde_json::{json, Value};

use crate::assistant_reference;
use crate::flush::{self, FlushSummary, QueuedFlush, MAX_PENDING_FRAMES};
use crate::loudness::{
    apply_gain, gain_db_to_linear, linear_to_db, render_assistant_loudness, sanitize_tts_gain_db,
    AssistantGainDecision, AssistantLoudness, AssistantLoudnessConfig, AssistantProfile, GainRamp,
    HeldLoudnessReference, LoudnessCell, MixStage, SegmentKind, DEFAULT_TTS_GAIN_DB,
    MIN_TTS_GAIN_DB,
};
use crate::playout::{frames_to_ms, PlayoutLedger};
use crate::program_duck::ProgramDuck;
use crate::{
    command_name, serve_client, QueuedTtsCommand, TtsCommand, TtsCommandSink, TtsServerCounters,
    VolumeContext, TTS_FRAME_DEADLINE,
};
use jasper_pcm::{narrow_i32_to_i16_round, saturate_i64_to_i32, CHANNELS};

// Must stay above voice's `JASPER_IDLE_TIMEOUT_SEC` (default 20 s): the mixer sees only
// the one-shot duck IPC, not the provider turn state, so a shorter TTL could un-duck
// program audio during a legitimate quiet turn.
const PROGRAM_DUCK_IDLE_RELEASE_TTL: Duration = Duration::from_secs(30);
/// Program duck (dB, <= 0) for a standalone cue (wake/end chirps).
const CUE_DUCK_DB: f32 = -6.0;
/// Shortest starved run that earns a log line, so a chronically underfed lane cannot
/// write one per 5 ms period. STATUS counts every dropout regardless.
const STARVED_LOG_MIN_MS: u64 = 10;
/// Separates short and long gaps; neither bucket identifies their cause. Hardware
/// observations put short gaps at 16–138 ms and longer gaps from 502 ms.
const STARVED_DROPOUT_MAX_MS: u64 = 250;

#[derive(Debug, Clone, Default)]
pub struct TtsMetrics {
    pending_frames: Arc<AtomicU64>,
    max_pending_frames: Arc<AtomicU64>,
    budget_frames: Arc<AtomicU64>,
    pub counters: TtsServerCounters,
    stale_commands_dropped: Arc<AtomicU64>,
    program_duck_active: Arc<AtomicBool>,
    flush_requests: Arc<AtomicU64>,
    flushed_frames: Arc<AtomicU64>,
    starved_runs: Arc<AtomicU64>,
    starved_frames: Arc<AtomicU64>,
    starved_max_run_frames: Arc<AtomicU64>,
    starved_long_runs: Arc<AtomicU64>,
    starved_long_frames: Arc<AtomicU64>,
    boundary_gap_runs: Arc<AtomicU64>,
    boundary_gap_frames: Arc<AtomicU64>,
    pub loudness: Arc<LoudnessCell>,
}

impl TtsMetrics {
    pub fn new(budget_frames: u64) -> Self {
        let metrics = Self::default();
        metrics
            .budget_frames
            .store(budget_frames, Ordering::Relaxed);
        metrics
    }

    /// The STATUS `tts` block.
    pub fn status(&self) -> Value {
        let counters = &self.counters;
        json!({
            "enabled": true,
            "pending_frames": self.pending_frames(),
            "max_pending_frames": self.max_pending_frames(),
            "budget_frames": self.budget_frames(),
            "protocol_errors": counters.protocol_errors(),
            "dropped_commands": counters.dropped_commands(),
            "connections_rejected": counters.connections_rejected(),
            "tts_clients": counters.tts_clients(),
            "frame_timeouts": counters.frame_timeouts(),
            "dropped_audio_frames": counters.dropped_audio_frames(),
            "last_drop_age_ms": counters.last_drop_age_ms(),
            "stale_commands_dropped": self.stale_commands_dropped(),
            "flush_requests": self.flush_requests(),
            "flushed_frames": self.flushed_frames(),
            "starved_runs": self.starved_runs(),
            "starved_frames": self.starved_frames(),
            "starved_max_run_frames": self.starved_max_run_frames(),
            "starved_long_runs": self.starved_long_runs(),
            "starved_long_frames": self.starved_long_frames(),
            "boundary_gap_runs": self.boundary_gap_runs(),
            "boundary_gap_frames": self.boundary_gap_frames(),
            "program_duck_active": self.program_duck_active(),
            "assistant_loudness": render_assistant_loudness(&self.loudness.read()),
        })
    }

    pub fn pending_frames(&self) -> u64 {
        self.pending_frames.load(Ordering::Relaxed)
    }

    pub fn max_pending_frames(&self) -> u64 {
        self.max_pending_frames.load(Ordering::Relaxed)
    }

    pub fn budget_frames(&self) -> u64 {
        self.budget_frames.load(Ordering::Relaxed)
    }

    pub fn protocol_errors(&self) -> u64 {
        self.counters.protocol_errors()
    }

    pub fn stale_commands_dropped(&self) -> u64 {
        self.stale_commands_dropped.load(Ordering::Relaxed)
    }

    pub fn program_duck_active(&self) -> bool {
        self.program_duck_active.load(Ordering::Relaxed)
    }

    pub fn flush_requests(&self) -> u64 {
        self.flush_requests.load(Ordering::Relaxed)
    }

    pub fn flushed_frames(&self) -> u64 {
        self.flushed_frames.load(Ordering::Relaxed)
    }

    /// Missing-PCM runs within one segment, sub-period tails included, of at most
    /// [`STARVED_DROPOUT_MAX_MS`].
    pub fn mark_starved_run(&self, frames: u64) {
        self.starved_runs.fetch_add(1, Ordering::Relaxed);
        self.starved_frames.fetch_add(frames, Ordering::Relaxed);
        self.starved_max_run_frames
            .fetch_max(frames, Ordering::Relaxed);
    }

    pub fn mark_starved_long_run(&self, frames: u64) {
        self.starved_long_runs.fetch_add(1, Ordering::Relaxed);
        self.starved_long_frames
            .fetch_add(frames, Ordering::Relaxed);
    }

    pub fn starved_runs(&self) -> u64 {
        self.starved_runs.load(Ordering::Relaxed)
    }

    pub fn starved_frames(&self) -> u64 {
        self.starved_frames.load(Ordering::Relaxed)
    }

    pub fn starved_max_run_frames(&self) -> u64 {
        self.starved_max_run_frames.load(Ordering::Relaxed)
    }

    pub fn starved_long_runs(&self) -> u64 {
        self.starved_long_runs.load(Ordering::Relaxed)
    }

    pub fn starved_long_frames(&self) -> u64 {
        self.starved_long_frames.load(Ordering::Relaxed)
    }

    /// Missing PCM between different segments, ordinary utterance waits included: the
    /// mixer cannot infer their cause.
    pub fn mark_boundary_gap(&self, frames: u64) {
        self.boundary_gap_runs.fetch_add(1, Ordering::Relaxed);
        self.boundary_gap_frames
            .fetch_add(frames, Ordering::Relaxed);
    }

    pub fn boundary_gap_runs(&self) -> u64 {
        self.boundary_gap_runs.load(Ordering::Relaxed)
    }

    pub fn boundary_gap_frames(&self) -> u64 {
        self.boundary_gap_frames.load(Ordering::Relaxed)
    }

    pub fn mark_pending(&self, frames: u64) {
        self.pending_frames.store(frames, Ordering::Relaxed);
        fetch_max(&self.max_pending_frames, frames);
    }

    pub fn mark_stale_command_dropped(&self) {
        self.stale_commands_dropped.fetch_add(1, Ordering::Relaxed);
    }

    pub fn mark_program_duck_active(&self, active: bool) {
        self.program_duck_active.store(active, Ordering::Relaxed);
    }

    pub fn mark_flush(&self, requests: usize, frames: u64) {
        self.flush_requests
            .fetch_add(requests as u64, Ordering::Relaxed);
        self.flushed_frames.fetch_add(frames, Ordering::Relaxed);
    }
}

/// What differs between the daemons that mix assistant audio.
pub struct TtsConfig<'a> {
    /// Starts the journal events and names the helper threads.
    pub daemon: &'static str,
    pub stage: MixStage,
    pub period_frames: u32,
    /// Depth of an explicit program duck, and of the duck under speech; <= 0.
    pub program_duck_db: f32,
    pub socket_path: &'a Path,
    /// Where the daemon keeps the assistant level that it learned. No other daemon
    /// writes this file.
    pub reference_path: &'a Path,
}

pub struct TtsMixer {
    daemon: &'static str,
    rx: Receiver<QueuedTtsCommand>,
    flush_rx: Receiver<QueuedFlush>,
    metrics: TtsMetrics,
    queue: VecDeque<QueuedAudioBlock>,
    pending_samples: u64,
    active_epoch: u64,
    program_duck: ProgramDuck,
    program_duck_gain: f32,
    program_duck_active: bool,
    program_duck_last_refresh: Option<Instant>,
    program_duck_idle_release_ttl: Duration,
    /// A measurement or commissioning run owns the speaker.
    content_meter_paused: bool,
    /// The period's program narrowed for the loudness meter, sized once.
    content_meter_buf: Vec<i16>,
    active_segment_gain_db: Option<f32>,
    active_segment_kind: Option<SegmentKind>,
    active_segment_decision: Option<Arc<AssistantGainDecision>>,
    active_segment_serial: u64,
    next_segment_serial: u64,
    assistant_segment_playback: Option<AssistantSegmentPlayback>,
    /// The last segment that had a muted frame: it never trains the reference. Serials
    /// are unique, so an old value cannot match a later segment.
    assistant_reference_disqualified_serial: Option<u64>,
    gain_ramp: GainRamp,
    assistant_reference_tx: Option<Sender<HeldLoudnessReference>>,
    assistant_reference_writer: Option<JoinHandle<()>>,
    loudness: AssistantLoudness,
    volume_context_rejected: u64,
    /// Behind the FLUSH_SYNC ack (see [`crate::playout`]).
    ledger: PlayoutLedger,
    /// Missing samples since PCM last played. Which segment resumes decides between
    /// starvation and a boundary gap.
    starved_run_samples: u64,
    /// Playback ownership: accepted segment commands can run ahead of PCM.
    starved_run_segment: u64,
    /// Silence before any PCM first plays is not a gap between PCM chunks.
    played_segment: Option<u64>,
}

impl TtsMixer {
    /// Load the learned assistant level, start the threads that save it and that serve
    /// the socket, and return the mixer for the daemon's audio thread.
    ///
    /// Best-effort for the learned level: without its writer nothing is learned, and
    /// the audio still plays.
    pub fn start(config: &TtsConfig) -> Result<(Self, TtsMetrics)> {
        let daemon = config.daemon;
        let path = config.reference_path;
        let held = assistant_reference::load(path, daemon);
        let writer = assistant_reference::spawn_writer(path.into(), held, daemon)
            .inspect_err(|error| {
                warn!(
                    "event={daemon}.assistant_reference.writer_unavailable path={} detail={error}",
                    path.display()
                );
            })
            .ok();
        let (tx, rx, flush_tx, flush_rx, epoch) = flush::channels();
        let metrics = TtsMetrics::new(MAX_PENDING_FRAMES);
        spawn_tts_server(
            daemon,
            config.socket_path,
            tx,
            flush_tx,
            epoch,
            metrics.clone(),
        )?;
        let mut mixer = Self::new(config, rx, flush_rx, metrics.clone(), held);
        if let Some((tx, handle)) = writer {
            mixer.assistant_reference_tx = Some(tx);
            mixer.assistant_reference_writer = Some(handle);
        }
        Ok((mixer, metrics))
    }

    fn new(
        config: &TtsConfig,
        rx: Receiver<QueuedTtsCommand>,
        flush_rx: Receiver<QueuedFlush>,
        metrics: TtsMetrics,
        held: Option<HeldLoudnessReference>,
    ) -> Self {
        let mut loudness = AssistantLoudness::new(AssistantLoudnessConfig {
            mix_stage: config.stage,
            ..Default::default()
        });
        loudness.set_held_assistant(held);
        Self {
            daemon: config.daemon,
            rx,
            flush_rx,
            metrics,
            queue: VecDeque::new(),
            pending_samples: 0,
            active_epoch: 0,
            program_duck: ProgramDuck::default(),
            program_duck_gain: gain_db_to_linear(config.program_duck_db),
            program_duck_active: false,
            program_duck_last_refresh: None,
            program_duck_idle_release_ttl: PROGRAM_DUCK_IDLE_RELEASE_TTL,
            content_meter_paused: false,
            content_meter_buf: vec![0; config.period_frames as usize * CHANNELS as usize],
            active_segment_gain_db: None,
            active_segment_kind: None,
            active_segment_decision: None,
            active_segment_serial: 0,
            next_segment_serial: 1,
            assistant_segment_playback: None,
            assistant_reference_disqualified_serial: None,
            gain_ramp: GainRamp::default(),
            assistant_reference_tx: None,
            assistant_reference_writer: None,
            loudness,
            volume_context_rejected: 0,
            ledger: PlayoutLedger::default(),
            starved_run_samples: 0,
            starved_run_segment: 0,
            played_segment: None,
        }
    }

    /// Turn one period of the program into what this daemon sends downstream: take the
    /// waiting commands, meter the program, duck it, and add the assistant audio, which
    /// the duck never touches. Never blocks. `sum` keeps its `i64` headroom; the caller
    /// saturates it.
    pub fn mix_period(&mut self, sum: &mut [i64]) {
        let active = self.prepare_period();
        self.meter_program(sum);
        let target = if active { self.duck_target() } else { 1.0 };
        self.program_duck.apply(sum, target);
        self.mix_speech(sum);
    }

    /// How many frames of the output the DAC has not played yet, read after the period
    /// was written. Only a [`MixStage::PostDsp`] daemon knows it.
    pub fn mark_dac_delay(&mut self, frames: u64) {
        self.ledger.advance_played(frames);
    }

    /// Whether the program must be ducked in this period.
    fn prepare_period(&mut self) -> bool {
        self.drain_flushes();
        self.drain_commands();
        self.release_expired_program_duck();
        self.program_duck_active || self.pending_frames() > 0
    }

    /// Before the duck, so the loudness reference tracks the program and not its
    /// temporary level under speech.
    fn meter_program(&mut self, sum: &[i64]) {
        if self.content_meter_paused {
            return;
        }
        // PANIC-AUDITED: both buffers have the daemon's one fixed period size
        debug_assert_eq!(sum.len(), self.content_meter_buf.len());
        for (out, &sample) in self.content_meter_buf.iter_mut().zip(sum) {
            *out = narrow_i32_to_i16_round(saturate_i64_to_i32(sample));
        }
        self.loudness
            .observe_content_period(&self.content_meter_buf);
    }

    fn duck_target(&self) -> f32 {
        // An explicit PROGRAM_DUCK_ON (a voice turn or a spoken cue) ducks hard,
        // because speech has to stay intelligible over the music for seconds at a time.
        // A standalone earcon or chirp is quick and self-loud, so it ducks lightly;
        // assistant audio without an explicit duck still ducks hard.
        if self.program_duck_active || self.active_segment_kind == Some(SegmentKind::Assistant) {
            self.program_duck_gain
        } else {
            gain_db_to_linear(CUE_DUCK_DB)
        }
    }

    fn mix_speech(&mut self, sum: &mut [i64]) {
        let queued_samples_before = self.pending_samples;
        let resumed_segment = self.queue.front().map(|block| block.segment_serial);
        // `prepare_period` drained the volume context and nothing in this loop moves
        // it.
        let playout_context = self.loudness.current_volume_context();
        // After the DSP nothing else applies the volume, so speech without a volume
        // context stays silent.
        let muted =
            playout_context.map_or(self.loudness.mix_stage() == MixStage::PostDsp, |c| c.muted);
        // The ramp TARGET changes only when the queue head does;
        // `gain_ramp.next_frame()` stays per frame, because that is the glide.
        let mut head_target_gain_db: Option<f32> = None;
        let mut played_segment: Option<u64> = None;
        for frame_sum in sum.chunks_exact_mut(CHANNELS as usize) {
            let Some(front) = self.queue.front() else {
                break;
            };
            let target_gain_db = match head_target_gain_db {
                Some(value) => value,
                None => *head_target_gain_db.insert(self.target_gain_db(front)),
            };
            let segment_serial = front.segment_serial;
            played_segment = Some(segment_serial);
            let assistant_reference_eligible = front.assistant_reference_eligible;
            let starts_assistant_playback = assistant_reference_eligible
                && !muted
                && playout_context.is_some()
                && self.assistant_reference_disqualified_serial != Some(segment_serial)
                && self
                    .assistant_segment_playback
                    .as_ref()
                    .is_none_or(|playback| playback.segment_serial != segment_serial);
            // Once per segment, never once per audio frame.
            let playback_decision = starts_assistant_playback
                .then(|| front.decision.as_ref().map(Arc::clone))
                .flatten();
            let gain = if muted {
                self.gain_ramp.force_silent();
                0.0
            } else {
                self.gain_ramp.retarget(target_gain_db);
                // The ramp is continuous across segments, but a new segment can have a
                // lower peak ceiling. Attenuation for hearing/clip safety takes effect
                // immediately, even on its first frame.
                self.gain_ramp.next_frame().min(front.peak_cap_linear)
            };

            let block_finished;
            let completes_assistant_reference;
            {
                let Some(front) = self.queue.front_mut() else {
                    break;
                };
                for (channel, sample_sum) in frame_sum.iter_mut().enumerate() {
                    let contribution = front.gained_contribution(front.cursor + channel, gain);
                    *sample_sum = sample_sum.saturating_add(contribution);
                }
                front.cursor += CHANNELS as usize;
                self.pending_samples = self.pending_samples.saturating_sub(CHANNELS as u64);
                block_finished = front.cursor >= front.samples.len();
                completes_assistant_reference = front.completes_assistant_reference;
            }
            if assistant_reference_eligible && muted {
                self.assistant_reference_disqualified_serial = Some(segment_serial);
                if self
                    .assistant_segment_playback
                    .as_ref()
                    .is_some_and(|playback| playback.segment_serial == segment_serial)
                {
                    self.assistant_segment_playback = None;
                }
            } else if assistant_reference_eligible {
                if let (Some(decision), Some(context)) = (playback_decision, playout_context) {
                    self.assistant_segment_playback = Some(AssistantSegmentPlayback {
                        segment_serial,
                        decision,
                        last_gain_linear: gain,
                        context,
                    });
                } else if let (Some(playback), Some(context)) =
                    (self.assistant_segment_playback.as_mut(), playout_context)
                {
                    if playback.segment_serial == segment_serial {
                        playback.last_gain_linear = gain;
                        playback.context = context;
                    }
                }
            }
            if block_finished {
                self.queue.pop_front();
                head_target_gain_db = None;
            }
            if block_finished && completes_assistant_reference {
                if let Some(playback) = self.assistant_segment_playback.take() {
                    if playback.segment_serial == segment_serial {
                        self.complete_assistant_reference(
                            &playback.decision,
                            linear_to_db(playback.last_gain_linear),
                            playback.context,
                        );
                    } else {
                        self.assistant_segment_playback = Some(playback);
                    }
                }
            }
        }
        let popped_samples = queued_samples_before.saturating_sub(self.pending_samples);
        self.ledger.note_written(
            popped_samples / (CHANNELS as u64),
            sum.len() as u64 / (CHANNELS as u64),
        );
        if self.loudness.mix_stage() == MixStage::PreDsp {
            // Nothing reports what is still on its way to the DAC. See `playout.rs`.
            self.ledger.advance_played(0);
        }
        self.metrics.mark_pending(self.pending_frames());
        if played_segment.is_some() {
            self.played_segment = played_segment;
        }
        self.observe_starvation(
            sum.len() as u64,
            popped_samples,
            queued_samples_before,
            resumed_segment,
        );
        self.metrics.loudness.publish(
            self.loudness
                .loudness_snapshot(self.volume_context_rejected),
        );
    }

    /// A resumed PCM prefix ends a silence run even in a partly filled period. Its
    /// owner can differ from the current command segment: END/START may already be
    /// accepted while the older segment's PCM remains queued.
    fn observe_starvation(
        &mut self,
        requested_samples: u64,
        popped_samples: u64,
        queued_samples_before: u64,
        resumed_segment: Option<u64>,
    ) {
        let short_samples = requested_samples.saturating_sub(popped_samples);
        if self.starved_run_samples > 0 && popped_samples > 0 {
            let frames = self.starved_run_samples / (CHANNELS as u64);
            self.starved_run_samples = 0;
            if resumed_segment != Some(self.starved_run_segment) {
                self.metrics.mark_boundary_gap(frames);
            } else {
                let ms = frames_to_ms(frames);
                if ms > STARVED_DROPOUT_MAX_MS {
                    self.metrics.mark_starved_long_run(frames);
                } else {
                    self.metrics.mark_starved_run(frames);
                    if ms >= STARVED_LOG_MIN_MS {
                        warn!(
                            "event={}.tts_starved frames={} ms={} segment={} queued_frames_at_resume={}",
                            self.daemon,
                            frames,
                            ms,
                            self.starved_run_segment,
                            queued_samples_before / (CHANNELS as u64),
                        );
                    }
                }
            }
        }
        if let Some(serial) = self.played_segment.filter(|_| short_samples > 0) {
            self.starved_run_segment = serial;
            self.starved_run_samples = self.starved_run_samples.saturating_add(short_samples);
        }
    }

    /// Whether the context was accepted.
    fn apply_volume_context(&mut self, context: VolumeContext) -> bool {
        let accepted = self.loudness.update_volume_context(context);
        if accepted {
            info!(
                "event={}.volume_context canonical_db={:.1} downstream_db={:.1} tts_envelope_lufs={:.1} muted={} stamp_boot_ns={}",
                self.daemon,
                context.canonical_db,
                context.downstream_db,
                context.tts_envelope_lufs,
                context.muted,
                context.stamp_boot_ns,
            );
        } else {
            self.volume_context_rejected += 1;
            warn!(
                "event={}.volume_context_rejected reason=stale_or_invalid incoming_stamp_boot_ns={} accepted_stamp_boot_ns={}",
                self.daemon,
                context.stamp_boot_ns,
                self.loudness
                    .current_volume_context()
                    .map_or(0, |accepted| accepted.stamp_boot_ns),
            );
        }
        accepted
    }

    fn drain_commands(&mut self) {
        loop {
            let Ok(queued) = self.rx.try_recv() else {
                break;
            };
            let is_restore = matches!(
                &queued.command,
                TtsCommand::ProgramDuckOff
                    | TtsCommand::ContentMeterResume
                    | TtsCommand::VolumeContext(_)
            );
            if queued.epoch != self.active_epoch && !is_restore {
                self.metrics.mark_stale_command_dropped();
                if !queued.command.is_audio() {
                    warn!(
                        "event={}.tts_command_dropped reason=stale_epoch command={} epoch={} active_epoch={}",
                        self.daemon,
                        command_name(&queued.command),
                        queued.epoch,
                        self.active_epoch
                    );
                }
                continue;
            }
            let incoming_frames = queued.command.audio_frames();
            match queued.command {
                TtsCommand::AudioWide(samples) => {
                    if samples.is_empty() {
                        continue;
                    }
                    let budget_frames = self.metrics.budget_frames();
                    if self.pending_frames().saturating_add(incoming_frames) > budget_frames {
                        self.metrics.counters.mark_dropped_audio(incoming_frames);
                        warn!(
                            "event={}.tts_command_dropped reason=pending_budget_exceeded command=audio epoch={} frames={} pending_frames={} budget_frames={}",
                            self.daemon,
                            queued.epoch,
                            incoming_frames,
                            self.pending_frames(),
                            budget_frames
                        );
                        continue;
                    }
                    if self.active_segment_gain_db.is_none() {
                        self.begin_segment_gain(SegmentKind::Assistant, None);
                    }
                    let gain_db = self.active_segment_gain_db.unwrap_or(DEFAULT_TTS_GAIN_DB);
                    let decision = self.active_segment_decision.clone();
                    let peak_cap_gain_db = decision
                        .as_ref()
                        .map_or(gain_db, |value| value.peak_cap_gain_db);
                    self.pending_samples =
                        self.pending_samples.saturating_add(samples.len() as u64);
                    self.queue.push_back(QueuedAudioBlock {
                        samples,
                        cursor: 0,
                        base_gain_db: gain_db,
                        peak_cap_gain_db,
                        peak_cap_linear: gain_db_to_linear(peak_cap_gain_db),
                        decision,
                        segment_serial: self.active_segment_serial,
                        assistant_reference_eligible: self.active_segment_kind
                            == Some(SegmentKind::Assistant),
                        completes_assistant_reference: false,
                    });
                    // After the budget check, so the ledger tracks exactly what is on
                    // the queue.
                    self.ledger.note_queued(incoming_frames);
                    if self.program_duck_active {
                        self.refresh_program_duck();
                    }
                }
                TtsCommand::ProgramDuckOn => {
                    if !self.program_duck_active {
                        info!(
                            "event={}.program_duck on=true gain_db={:.1}",
                            self.daemon,
                            linear_to_db(self.program_duck_gain)
                        );
                    }
                    self.program_duck_active = true;
                    self.metrics.mark_program_duck_active(true);
                    self.refresh_program_duck();
                }
                TtsCommand::ProgramDuckOff => {
                    if self.program_duck_active {
                        info!("event={}.program_duck on=false", self.daemon);
                    }
                    self.program_duck_active = false;
                    self.program_duck_last_refresh = None;
                    self.metrics.mark_program_duck_active(false);
                }
                TtsCommand::PrepareAssistant {
                    provider,
                    model,
                    voice,
                    tts_envelope_lufs,
                    volume_context,
                } => {
                    let accepted =
                        volume_context.is_some_and(|context| self.apply_volume_context(context));
                    if !accepted && self.loudness.mix_stage() == MixStage::PostDsp {
                        // Fail closed: the volume may have changed since the last turn.
                        warn!(
                            "event={}.volume_context_cleared reason=prepare_without_fresh_context action=silent",
                            self.daemon
                        );
                        self.loudness.clear_volume_context();
                    }
                    self.loudness
                        .prepare_context(provider, model, voice, tts_envelope_lufs);
                }
                TtsCommand::VolumeContext(context) => {
                    self.apply_volume_context(context);
                }
                TtsCommand::ContentMeterPause => {
                    self.content_meter_paused = true;
                }
                TtsCommand::ContentMeterResume => {
                    self.content_meter_paused = false;
                    self.loudness.clear_context();
                }
                TtsCommand::SegmentStart {
                    kind,
                    provider_item_id,
                    profile,
                } => {
                    self.ledger.start_segment(provider_item_id, kind);
                    self.begin_segment_gain(kind, profile);
                }
                TtsCommand::SegmentEnd => {
                    let mut drained_completion = None;
                    if self.active_segment_kind == Some(SegmentKind::Assistant) {
                        if let Some(block) = self
                            .queue
                            .iter_mut()
                            .rev()
                            .find(|block| block.segment_serial == self.active_segment_serial)
                        {
                            block.completes_assistant_reference = true;
                        } else if let Some(playback) = self.assistant_segment_playback.take() {
                            if playback.segment_serial == self.active_segment_serial {
                                drained_completion = Some(playback);
                            }
                        }
                    }
                    self.active_segment_gain_db = None;
                    self.active_segment_kind = None;
                    self.active_segment_decision = None;
                    self.ledger.end_segment();
                    if let Some(playback) = drained_completion {
                        self.complete_assistant_reference(
                            &playback.decision,
                            linear_to_db(playback.last_gain_linear),
                            playback.context,
                        );
                    }
                }
                // The socket server handles these two; they never reach this queue.
                TtsCommand::FlushSync | TtsCommand::Close => {}
            }
        }
        self.metrics.mark_pending(self.pending_frames());
    }

    fn refresh_program_duck(&mut self) {
        self.program_duck_last_refresh = Some(Instant::now());
    }

    fn release_expired_program_duck(&mut self) {
        if !self.program_duck_active || self.pending_frames() > 0 {
            return;
        }
        let Some(last_refresh) = self.program_duck_last_refresh else {
            return;
        };
        let idle = last_refresh.elapsed();
        if idle < self.program_duck_idle_release_ttl {
            return;
        }
        info!(
            "event={}.program_duck on=false reason=idle_ttl idle_ms={}",
            self.daemon,
            idle.as_millis()
        );
        self.program_duck_active = false;
        self.program_duck_last_refresh = None;
        self.metrics.mark_program_duck_active(false);
    }

    fn begin_segment_gain(&mut self, kind: SegmentKind, profile: Option<AssistantProfile>) -> f32 {
        self.assistant_segment_playback = None;
        let decision = Arc::new(self.loudness.decide_gain(profile));
        let gain_db = decision.final_gain_db;
        log_assistant_loudness_decision(self.daemon, kind, &decision);
        self.active_segment_gain_db = Some(gain_db);
        self.active_segment_kind = Some(kind);
        self.active_segment_decision = Some(decision);
        self.active_segment_serial = self.next_segment_serial;
        self.next_segment_serial = self.next_segment_serial.saturating_add(1);
        gain_db
    }

    fn target_gain_db(&self, block: &QueuedAudioBlock) -> f32 {
        let residual = block
            .decision
            .as_ref()
            .map_or(0.0, |decision| self.loudness.live_gain_delta_db(decision));
        sanitize_tts_gain_db((block.base_gain_db + residual).min(block.peak_cap_gain_db))
            .max(MIN_TTS_GAIN_DB)
    }

    fn complete_assistant_reference(
        &mut self,
        decision: &AssistantGainDecision,
        effective_gain_db: f32,
        playout_context: VolumeContext,
    ) {
        let Some(reference) = self.loudness.complete_assistant_segment_at(
            decision,
            effective_gain_db,
            playout_context,
        ) else {
            return;
        };
        info!(
            "event={}.assistant_reference.updated speaker_lufs={:.1} canonical_db={:.1} calibration_offset_lu={:.1}",
            self.daemon,
            reference.speaker_lufs,
            reference.canonical_db,
            reference.calibration_offset_lu,
        );
        if let Some(tx) = &self.assistant_reference_tx {
            let _ = tx.send(reference);
        }
    }

    fn drain_flushes(&mut self) {
        let mut requests = 0usize;
        let mut newest_epoch = self.active_epoch;
        let mut ack_txs = Vec::new();
        while let Ok(flush) = self.flush_rx.try_recv() {
            requests += 1;
            newest_epoch = newest_epoch.max(flush.epoch);
            if let Some(ack) = flush.ack {
                ack_txs.push(ack);
            }
        }
        if requests == 0 {
            return;
        }
        self.active_epoch = newest_epoch;
        // The events carry the per-segment played/flushed split and the provider item ids
        // that barge-in truncation needs.
        let events = self.ledger.flush();
        let flushed = self.clear_queue();
        // PANIC-AUDITED: both totals come from the one flush performed two lines above
        debug_assert_eq!(
            flushed,
            events.iter().map(|e| e.flushed_frames).sum::<u64>(),
            "ledger flushed-frame total must equal the cleared audio queue depth"
        );
        self.active_segment_gain_db = None;
        self.active_segment_kind = None;
        self.active_segment_decision = None;
        self.assistant_segment_playback = None;
        self.metrics.mark_flush(requests, flushed);
        self.metrics.mark_pending(0);
        let summary = FlushSummary::new(requests as u64, flushed, events);
        info!(
            "event={}.tts_flush requests={} pending_frames={} flushed_frames={} segments={} max_audio_played_ms={}",
            self.daemon,
            requests,
            summary.pending_frames,
            flushed,
            summary.segments,
            summary.max_audio_played_ms,
        );
        for ack in ack_txs {
            let _ = ack.send(summary.clone());
        }
    }

    fn pending_frames(&self) -> u64 {
        self.pending_samples / (CHANNELS as u64)
    }

    fn clear_queue(&mut self) -> u64 {
        let frames = self.pending_frames();
        self.queue.clear();
        self.pending_samples = 0;
        self.starved_run_samples = 0;
        self.played_segment = None;
        self.gain_ramp = GainRamp::default();
        frames
    }
}

impl Drop for TtsMixer {
    /// The writer ends when its sender is gone; wait for it, so that a level learned
    /// just before a shutdown is saved.
    fn drop(&mut self) {
        self.assistant_reference_tx = None;
        if let Some(writer) = self.assistant_reference_writer.take() {
            let _ = writer.join();
        }
    }
}

struct QueuedAudioBlock {
    samples: Vec<i32>,
    cursor: usize,
    base_gain_db: f32,
    peak_cap_gain_db: f32,
    peak_cap_linear: f32,
    decision: Option<Arc<AssistantGainDecision>>,
    segment_serial: u64,
    assistant_reference_eligible: bool,
    completes_assistant_reference: bool,
}

impl QueuedAudioBlock {
    #[inline]
    fn gained_contribution(&self, index: usize, gain: f32) -> i64 {
        apply_gain(self.samples[index], gain) as i64
    }
}

struct AssistantSegmentPlayback {
    segment_serial: u64,
    decision: Arc<AssistantGainDecision>,
    last_gain_linear: f32,
    context: VolumeContext,
}

fn spawn_tts_server(
    daemon: &'static str,
    path: &Path,
    tx: SyncSender<QueuedTtsCommand>,
    flush_tx: SyncSender<QueuedFlush>,
    epoch: Arc<AtomicU64>,
    metrics: TtsMetrics,
) -> Result<()> {
    let slots = metrics.counters.slots().clone();
    let sink = tts_sink(daemon, tx, epoch, &metrics);
    crate::serve(daemon, path, slots, move |stream| {
        handle_tts_client(stream, &sink, &flush_tx, TTS_FRAME_DEADLINE)
    })?;
    info!(
        "event={daemon}.tts_socket.listening path={}",
        path.display()
    );
    Ok(())
}

fn tts_sink(
    daemon: &'static str,
    tx: SyncSender<QueuedTtsCommand>,
    epoch: Arc<AtomicU64>,
    metrics: &TtsMetrics,
) -> TtsCommandSink {
    TtsCommandSink {
        daemon,
        tx,
        epoch,
        counters: metrics.counters.clone(),
    }
}

fn handle_tts_client(
    stream: UnixStream,
    sink: &TtsCommandSink,
    flush_tx: &SyncSender<QueuedFlush>,
    frame_deadline: Duration,
) {
    serve_client(
        sink,
        stream,
        frame_deadline,
        || {},
        |reader| flush::queue_flush(reader, flush_tx, &sink.epoch),
    );
}

fn fetch_max(cell: &AtomicU64, value: u64) {
    let mut current = cell.load(Ordering::Relaxed);
    while value > current {
        match cell.compare_exchange_weak(current, value, Ordering::Relaxed, Ordering::Relaxed) {
            Ok(_) => break,
            Err(next) => current = next,
        }
    }
}

/// Renders without allocating, for a line that an audio thread logs.
struct LufsOrDash(Option<f32>);

impl std::fmt::Display for LufsOrDash {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self.0 {
            Some(value) => write!(f, "{value:.1}"),
            None => f.write_str("-"),
        }
    }
}

fn log_assistant_loudness_decision(
    daemon: &str,
    kind: SegmentKind,
    decision: &AssistantGainDecision,
) {
    info!(
        "event={daemon}.assistant_loudness kind={} provider={} model={} voice={} reference={} calibrated={} confidence={:.2} baseline_lufs={:.1} target_lufs={:.1} target_speaker_lufs={} envelope_offset_lu={} source_lufs={:.1} source_peak_dbfs={:.1} requested_gain_db={:.1} peak_cap_gain_db={:.1} final_gain_db={:.1} reason={}",
        kind.as_str(),
        decision.provider.as_deref().unwrap_or("-"),
        decision.model.as_deref().unwrap_or("-"),
        decision.voice.as_deref().unwrap_or("-"),
        decision.reference_kind.as_str(),
        decision.calibrated,
        decision.profile_confidence,
        decision.baseline_lufs,
        decision.target_lufs,
        LufsOrDash(decision.target_speaker_lufs),
        LufsOrDash(decision.envelope_offset_lu),
        decision.source_lufs,
        decision.source_peak_dbfs,
        decision.requested_gain_db,
        decision.peak_cap_gain_db,
        decision.final_gain_db,
        decision.clamp_reason,
    );
}

#[cfg(test)]
mod tests {
    use super::*;

    use std::cell::RefCell;
    use std::io::{self, Cursor, Write};
    use std::sync::mpsc;
    use std::sync::Once;
    use std::thread;

    use crate::read_command;
    use jasper_pcm::{widen_i16_to_i32, SAMPLE_RATE};

    /// One i16 LSB at spine scale.
    const I16_STEP: i64 = 1 << 16;
    const PROGRAM_DUCK_DB: f32 = -25.0;
    const PERIOD_FRAMES: u32 = 128;

    static TEST_LOGGER: TestLogger = TestLogger;
    static LOG_INIT: Once = Once::new();

    // Per-thread: tests run in parallel, and one test's `capture_logs()` clear would
    // race another's assertion. A test that logs from a spawned thread captures
    // nothing.
    thread_local! {
        static TEST_LOGS: RefCell<Vec<String>> = const { RefCell::new(Vec::new()) };
    }

    struct TestLogger;

    impl log::Log for TestLogger {
        fn enabled(&self, metadata: &log::Metadata<'_>) -> bool {
            metadata.level() <= log::Level::Info
        }

        fn log(&self, record: &log::Record<'_>) {
            if self.enabled(record.metadata()) {
                let line = record.args().to_string();
                TEST_LOGS.with(|logs| logs.borrow_mut().push(line));
            }
        }

        fn flush(&self) {}
    }

    fn capture_logs() {
        LOG_INIT.call_once(|| {
            let _ = log::set_logger(&TEST_LOGGER);
            log::set_max_level(log::LevelFilter::Info);
        });
        TEST_LOGS.with(|logs| logs.borrow_mut().clear());
    }

    fn captured_logs() -> Vec<String> {
        TEST_LOGS.with(|logs| logs.borrow().clone())
    }

    /// A mixer and the client side of its channels.
    struct Harness {
        mixer: TtsMixer,
        metrics: TtsMetrics,
        tx: SyncSender<QueuedTtsCommand>,
        flush_tx: SyncSender<QueuedFlush>,
        epoch: Arc<AtomicU64>,
    }

    impl Harness {
        fn new() -> Self {
            Self::build(MixStage::PreDsp, 48_000, None, None)
        }

        /// The receiver gets each reference that the mixer learns.
        fn with_reference(
            held: Option<HeldLoudnessReference>,
        ) -> (Self, Receiver<HeldLoudnessReference>) {
            let (learned_tx, learned) = mpsc::channel();
            (
                Self::build(MixStage::PreDsp, 12_000, held, Some(learned_tx)),
                learned,
            )
        }

        fn build(
            stage: MixStage,
            budget_frames: u64,
            held: Option<HeldLoudnessReference>,
            learned_tx: Option<Sender<HeldLoudnessReference>>,
        ) -> Self {
            let config = TtsConfig {
                daemon: "fanin",
                stage,
                period_frames: PERIOD_FRAMES,
                program_duck_db: PROGRAM_DUCK_DB,
                socket_path: Path::new(""),
                reference_path: Path::new(""),
            };
            let (tx, rx, flush_tx, flush_rx, epoch) = flush::channels();
            let metrics = TtsMetrics::new(budget_frames);
            let mut mixer = TtsMixer::new(&config, rx, flush_rx, metrics.clone(), held);
            mixer.assistant_reference_tx = learned_tx;
            Self {
                mixer,
                metrics,
                tx,
                flush_tx,
                epoch,
            }
        }

        fn send(&self, command: TtsCommand) {
            let epoch = self.epoch.load(Ordering::SeqCst);
            self.tx.send(QueuedTtsCommand { epoch, command }).unwrap();
        }

        fn start(&self, kind: SegmentKind) {
            self.send(TtsCommand::SegmentStart {
                kind,
                provider_item_id: None,
                profile: None,
            });
        }

        fn audio(&self, frames: usize) {
            self.send(TtsCommand::AudioWide(vec![
                1_000 << 16;
                frames * CHANNELS as usize
            ]));
        }

        /// What a client's `FLUSH_SYNC` does: each command sent before it is now stale.
        fn flush(&self) -> Receiver<FlushSummary> {
            let epoch = self.epoch.fetch_add(1, Ordering::SeqCst) + 1;
            let (ack, answer) = mpsc::sync_channel(1);
            self.flush_tx
                .send(QueuedFlush {
                    epoch,
                    ack: Some(ack),
                })
                .unwrap();
            answer
        }

        fn mix(&mut self, frames: usize) -> Vec<i64> {
            let mut sum = vec![0i64; frames * CHANNELS as usize];
            self.mixer.mix_speech(&mut sum);
            sum
        }

        fn period(&mut self, frames: usize) -> Vec<i64> {
            self.mixer.prepare_period();
            self.mix(frames)
        }

        fn client(&self) -> (UnixStream, thread::JoinHandle<()>) {
            let (client, server) = UnixStream::pair().unwrap();
            let sink = tts_sink(
                "fanin",
                self.tx.clone(),
                Arc::clone(&self.epoch),
                &self.metrics,
            );
            let flush_tx = self.flush_tx.clone();
            let handle = thread::spawn(move || {
                handle_tts_client(server, &sink, &flush_tx, Duration::from_millis(20));
            });
            (client, handle)
        }

        /// One client that sends `payload`, which ends with CLOSE, and hangs up.
        fn run_client(&self, payload: &[u8]) {
            let (mut client, handle) = self.client();
            client.write_all(payload).unwrap();
            handle.join().unwrap();
        }
    }

    fn profile(source_lufs: f32, source_peak_dbfs: f32) -> AssistantProfile {
        AssistantProfile {
            provider: "openai".to_string(),
            model: "gpt-realtime-2".to_string(),
            voice: "marin".to_string(),
            source_lufs: Some(source_lufs),
            source_peak_dbfs: Some(source_peak_dbfs),
            confidence: 1.0,
        }
    }

    fn reply(item: &str, profile: AssistantProfile) -> TtsCommand {
        TtsCommand::SegmentStart {
            kind: SegmentKind::Assistant,
            provider_item_id: Some(item.to_string()),
            profile: Some(profile),
        }
    }

    fn prepare(tts_envelope_lufs: f32, volume_context: Option<VolumeContext>) -> TtsCommand {
        TtsCommand::PrepareAssistant {
            provider: "openai".to_string(),
            model: "gpt-realtime-2".to_string(),
            voice: "marin".to_string(),
            tts_envelope_lufs,
            volume_context,
        }
    }

    fn volume(
        canonical_db: f32,
        tts_envelope_lufs: f32,
        muted: bool,
        stamp_boot_ns: u64,
    ) -> VolumeContext {
        VolumeContext {
            canonical_db,
            downstream_db: 0.0,
            tts_envelope_lufs,
            muted,
            stamp_boot_ns,
        }
    }

    #[test]
    fn reads_outputd_compatible_loudness_metadata() {
        let mut reader = Cursor::new(
            b"PREPARE_ASSISTANT openai gpt-realtime-2 marin -38.5\nSEGMENT_START assistant item_1 openai gpt-realtime-2 marin -25.0 -7.5 1.0\nSEGMENT_END\n".to_vec(),
        );

        for expected in [
            prepare(-38.5, None),
            reply("item_1", profile(-25.0, -7.5)),
            TtsCommand::SegmentEnd,
        ] {
            assert_eq!(read_command(&mut reader).unwrap(), Some(expected));
        }
    }

    #[test]
    fn rejects_non_stereo_audio_chunks() {
        let mut reader = Cursor::new(b"AUDIO32 4\n\0\0\x01\0".to_vec());
        let err = read_command(&mut reader).unwrap_err();
        assert_eq!(err.kind(), io::ErrorKind::InvalidData);
    }

    /// The STATUS field reads the socket counter, not a second tally of the mixer's own.
    #[test]
    fn tts_metrics_publish_the_shared_protocol_error_counter() {
        let metrics = Harness::new().metrics;

        metrics.counters.mark_protocol_error();

        assert_eq!(metrics.protocol_errors(), 1);
    }

    #[test]
    fn tts_mixer_uses_loudness_for_implicit_segment_and_mixes_period() {
        let mut h = Harness::new();
        h.send(TtsCommand::AudioWide(vec![
            10_000 << 16,
            -10_000 << 16,
            10_000 << 16,
            -10_000 << 16,
        ]));

        assert!(h.mixer.prepare_period());
        let sum = h.mix(2);

        // Quiet-room speech: the music-relative assistant offset does not apply.
        let expected = apply_gain(widen_i16_to_i32(10_000), gain_db_to_linear(-17.0)) as i64;
        assert_eq!(sum, vec![expected, -expected, expected, -expected]);
        assert_eq!(h.metrics.pending_frames(), 0);
        assert!(h.metrics.loudness.read().decision_seen);
    }

    #[test]
    fn segment_driven_auto_duck_is_light_for_cues_but_full_for_speech() {
        for (explicit, kind, expected_db) in [
            // Standalone mute/unmute sparkle.
            (false, SegmentKind::Cue, CUE_DUCK_DB),
            // Standalone wake/end chirp.
            (false, SegmentKind::Chirp, CUE_DUCK_DB),
            // Assistant audio, even absent an explicit duck.
            (false, SegmentKind::Assistant, PROGRAM_DUCK_DB),
            // Explicit PROGRAM_DUCK_ON, whatever is queued.
            (true, SegmentKind::Cue, PROGRAM_DUCK_DB),
        ] {
            let mut h = Harness::new();
            if explicit {
                h.send(TtsCommand::ProgramDuckOn);
            }
            h.start(kind);
            h.audio(1);
            assert!(h.mixer.prepare_period());
            let expected = gain_db_to_linear(expected_db);
            assert!((h.mixer.duck_target() - expected).abs() < 1e-6);
        }
    }

    #[test]
    fn the_duck_attenuates_the_program_and_never_the_speech() {
        let program = 8_000i64 << 16;
        let render = |program: i64| {
            let mut h = Harness::new();
            h.send(TtsCommand::ProgramDuckOn);
            h.start(SegmentKind::Assistant);
            h.audio(16 * PERIOD_FRAMES as usize);
            let mut sum = vec![];
            for _ in 0..16 {
                sum = vec![program; PERIOD_FRAMES as usize * CHANNELS as usize];
                h.mixer.mix_period(&mut sum);
            }
            sum
        };

        let speech = render(0);
        assert!(speech.iter().all(|sample| *sample > 0));
        let duck = f64::from(gain_db_to_linear(PROGRAM_DUCK_DB));
        let ducked = (program as f64 * duck).round() as i64;
        let expected: Vec<i64> = speech.iter().map(|sample| sample + ducked).collect();
        assert_eq!(render(program), expected);
    }

    /// The loudness reference must not follow the duck down.
    #[test]
    fn the_meter_hears_the_program_before_the_duck() {
        let measure = |ducked: bool| {
            let mut h = Harness::new();
            if ducked {
                h.send(TtsCommand::ProgramDuckOn);
            }
            for _ in 0..200 {
                let mut program: Vec<i64> = (0..PERIOD_FRAMES as i64)
                    .flat_map(|frame| [(frame % 48 - 24) * (400 << 16); 2])
                    .collect();
                h.mixer.mix_period(&mut program);
            }
            h.metrics.loudness.read().content_short_lufs
        };
        assert!(measure(false).is_some());
        assert_eq!(measure(true), measure(false));
    }

    /// Hearing: after the DSP nothing else turns the speech down, so it stays silent
    /// until the turn brings a volume that is newer than the last one.
    #[test]
    fn post_dsp_speech_is_silent_without_a_fresh_volume_context() {
        let accepted = volume(-30.0, -41.0, false, 5);
        let stale = volume(-30.0, -41.0, false, 4);
        for (context, audible) in [(Some(accepted), true), (None, false), (Some(stale), false)] {
            let mut h = Harness::build(MixStage::PostDsp, 48_000, None, None);
            h.audio(2);
            assert!(h.period(2).iter().all(|sample| *sample == 0));

            h.send(TtsCommand::SegmentEnd);
            h.send(prepare(-41.0, Some(accepted)));
            h.send(prepare(-41.0, context));
            h.audio(2);
            assert!(
                h.period(2).iter().all(|sample| (*sample != 0) == audible),
                "{context:?}"
            );
        }
    }

    /// The barge-in answer after the DSP counts what the DAC has played (ADR-0115).
    #[test]
    fn post_dsp_flush_ack_leaves_out_what_the_dac_still_holds() {
        let mut h = Harness::build(MixStage::PostDsp, 48_000, None, None);
        h.audio(14_400);
        h.period(9_600);
        h.mixer.mark_dac_delay(4_800);
        let answer = h.flush();
        h.mixer.prepare_period();

        let ack = answer.try_recv().unwrap();
        assert_eq!(ack.max_audio_played_ms, 100);
        assert_eq!(ack.flushed_frames, 4_800);
    }

    #[test]
    fn tts_mixer_uses_profiled_segment_gain() {
        let mut h = Harness::new();
        h.send(prepare(-38.0, None));
        h.send(reply("item_1", profile(-25.0, -8.0)));
        h.send(TtsCommand::AudioWide(vec![10_000 << 16, -10_000 << 16]));

        assert!(h.mixer.prepare_period());
        let sum = h.mix(1);

        let expected = apply_gain(widen_i16_to_i32(10_000), gain_db_to_linear(-13.0)) as i64;
        assert_eq!(sum, vec![expected, -expected]);
        let loudness = h.metrics.loudness.read();
        assert!(loudness.decision_seen);
        assert!(loudness.calibrated);
        assert!(loudness
            .final_gain_db
            .is_some_and(|gain| (gain + 13.0).abs() < 1e-3));
    }

    #[test]
    fn new_segment_peak_cap_applies_to_every_frame_during_gain_ramp() {
        let mut h = Harness::new();
        h.send(prepare(-30.0, None));
        h.send(reply("loud_prior", profile(-30.0, -20.0)));
        h.send(TtsCommand::AudioWide(vec![30_000 << 16; 2]));
        h.send(TtsCommand::SegmentEnd);
        assert!(h.mixer.prepare_period());
        assert_eq!(h.mix(1), [widen_i16_to_i32(30_000) as i64; 2]);

        h.send(prepare(-30.0, None));
        h.send(reply("capped_next", profile(-50.0, 0.0)));
        h.send(TtsCommand::AudioWide(vec![
            30_000 << 16;
            128 * (CHANNELS as usize)
        ]));
        h.send(TtsCommand::SegmentEnd);
        assert!(h.mixer.prepare_period());
        let capped = h.mix(128);

        let cap = apply_gain(widen_i16_to_i32(30_000), gain_db_to_linear(-3.0)).abs() as i64;
        assert!(
            capped.iter().all(|sample| sample.abs() <= cap),
            "every rendered frame must respect the new segment's -3 dB cap"
        );
    }

    #[test]
    fn live_volume_update_ramps_queued_speech_and_commits_the_achieved_reference() {
        let (mut h, learned) = Harness::with_reference(Some(HeldLoudnessReference {
            speaker_lufs: -41.0,
            canonical_db: -30.0,
            calibration_offset_lu: 0.0,
        }));
        h.send(prepare(-41.0, Some(volume(-30.0, -41.0, false, 1))));
        h.send(reply("item_1", profile(-41.0, -20.0)));
        h.send(TtsCommand::AudioWide(vec![
            10_000 << 16;
            9_600 * (CHANNELS as usize)
        ]));
        h.send(TtsCommand::SegmentEnd);

        assert!(h.mixer.prepare_period());
        let unity = widen_i16_to_i32(10_000) as i64;
        assert!(h.mix(4_800).iter().all(|sample| *sample == unity));

        h.send(TtsCommand::VolumeContext(volume(-24.0, -39.44, false, 2)));
        assert!(h.mixer.prepare_period());
        let second = h.mix(4_800);

        assert!(
            (second[0] - unity).abs() <= I16_STEP,
            "ramp starts without a step discontinuity"
        );
        assert!(second[200] > unity, "ramp makes audible progress");
        let expected_last = apply_gain(widen_i16_to_i32(10_000), gain_db_to_linear(1.56)) as i64;
        assert!((second[second.len() - 1] - expected_last).abs() <= 2 * I16_STEP);
        let reference = learned.try_recv().expect("completed assistant reference");
        assert!((reference.speaker_lufs - -39.44).abs() < 0.02);
        assert_eq!(reference.canonical_db, -24.0);
    }

    #[test]
    fn drained_audio_then_segment_end_commits_playout_time_reference() {
        let (mut h, learned) = Harness::with_reference(None);
        h.send(TtsCommand::VolumeContext(volume(-30.0, -41.0, false, 1)));
        h.send(prepare(-41.0, None));
        h.send(reply("late_end", profile(-30.0, -20.0)));
        h.send(TtsCommand::AudioWide(vec![10_000 << 16; 2]));

        assert!(h.mixer.prepare_period());
        h.mix(1);
        assert!(learned.try_recv().is_err());

        // A remote update after playout but before SEGMENT_END must not be combined
        // with the old effective gain.
        h.send(TtsCommand::VolumeContext(volume(-20.0, -36.0, false, 2)));
        h.send(TtsCommand::SegmentEnd);
        h.mixer.prepare_period();

        let reference = learned.try_recv().expect("late END commits");
        assert!((reference.speaker_lufs - -41.0).abs() < 0.02);
        assert_eq!(reference.canonical_db, -30.0);
        assert!((reference.calibration_offset_lu - 0.0).abs() < 0.02);
    }

    #[test]
    fn muted_frame_disqualifies_late_end_assistant_reference() {
        let (mut h, learned) = Harness::with_reference(None);
        h.send(TtsCommand::VolumeContext(volume(-30.0, -41.0, false, 1)));
        h.send(prepare(-41.0, None));
        h.send(reply("muted_late_end", profile(-41.0, -20.0)));
        h.send(TtsCommand::AudioWide(vec![
            10_000 << 16;
            4 * (CHANNELS as usize)
        ]));

        assert!(h.mixer.prepare_period());
        assert!(h.mix(1).iter().all(|sample| *sample != 0));

        h.send(TtsCommand::VolumeContext(volume(-30.0, -41.0, true, 2)));
        assert!(h.mixer.prepare_period());
        assert!(h.mix(3).iter().all(|sample| *sample == 0));

        h.send(TtsCommand::SegmentEnd);
        h.mixer.prepare_period();

        assert!(learned.try_recv().is_err());
    }

    /// END normally arrives while the reply's audio is still queued.
    #[test]
    fn a_reply_muted_at_its_start_never_trains_when_its_end_is_already_queued() {
        let (mut h, learned) = Harness::with_reference(None);
        h.send(prepare(-41.0, Some(volume(-30.0, -41.0, true, 1))));
        h.send(reply("muted_start", profile(-41.0, -20.0)));
        h.audio(4);
        assert!(h.period(1).iter().all(|sample| *sample == 0));

        h.send(TtsCommand::SegmentEnd);
        h.send(TtsCommand::VolumeContext(volume(-30.0, -41.0, false, 2)));
        assert!(h.period(3).iter().all(|sample| *sample != 0));

        assert!(learned.try_recv().is_err());
    }

    #[test]
    fn loudness_metrics_expose_accepted_context_rejections_and_held_reference() {
        let held = HeldLoudnessReference {
            speaker_lufs: -41.0,
            canonical_db: -30.0,
            calibration_offset_lu: 0.5,
        };
        let (mut h, _learned) = Harness::with_reference(Some(held));
        let accepted = VolumeContext {
            downstream_db: -20.0,
            ..volume(-20.0, -38.0, false, 20)
        };
        h.send(TtsCommand::VolumeContext(accepted));
        h.send(TtsCommand::VolumeContext(VolumeContext {
            stamp_boot_ns: 10,
            ..accepted
        }));
        h.period(1);

        let snapshot = h.metrics.loudness.read();
        assert_eq!(snapshot.volume_context, Some(accepted));
        assert_eq!(snapshot.volume_context_rejected, 1);
        assert_eq!(snapshot.held_assistant, Some(held));
    }

    #[test]
    fn flush_clears_drained_assistant_completion_candidate() {
        let (mut h, learned) = Harness::with_reference(None);
        h.send(TtsCommand::VolumeContext(volume(-30.0, -41.0, false, 1)));
        h.send(prepare(-41.0, None));
        h.send(reply("flushed", profile(-30.0, -20.0)));
        h.send(TtsCommand::AudioWide(vec![10_000 << 16; 2]));
        assert!(h.mixer.prepare_period());
        h.mix(1);

        h.flush();
        h.send(TtsCommand::SegmentEnd);
        h.mixer.prepare_period();
        assert!(learned.try_recv().is_err());
    }

    #[test]
    fn flush_sync_ack_reports_pending_frames() {
        let mut h = Harness::new();
        h.audio(2);
        h.mixer.drain_commands();
        let answer = h.flush();

        assert!(!h.mixer.prepare_period());
        h.mix(2);

        let ack = answer.try_recv().unwrap();
        assert_eq!(ack.pending_frames, 2);
        assert_eq!(ack.flushed_frames, 2);
    }

    #[test]
    fn flush_sync_ack_reports_audio_played_ms_for_mid_segment_barge_in() {
        // 100 ms at 48 kHz.
        const PERIOD_FRAMES: usize = 4800;
        let mut h = Harness::new();
        h.send(TtsCommand::SegmentStart {
            kind: SegmentKind::Assistant,
            provider_item_id: Some("item-7".to_string()),
            profile: None,
        });
        h.audio(48_000);
        for _ in 0..3 {
            assert!(h.mixer.prepare_period());
            h.mix(PERIOD_FRAMES);
        }

        let answer = h.flush();
        h.mixer.prepare_period();

        let ack = answer.try_recv().expect("flush ack");
        assert_eq!(ack.max_audio_played_ms, 300);
        assert_eq!(ack.segments, 1);
        // 48000 queued - 14400 heard = 33600 frames dropped unheard.
        assert_eq!(ack.flushed_frames, 33_600);

        let line = ack.to_json_line();
        assert!(line.contains("\"provider_item_id\":\"item-7\""), "{line}");
        assert!(line.contains("\"max_audio_played_ms\":300"), "{line}");
        assert!(!line.contains("\"events\":[]"), "{line}");
    }

    #[test]
    fn program_duck_command_marks_period_active_until_restore() {
        let mut h = Harness::new();
        h.send(TtsCommand::ProgramDuckOn);
        assert!(h.mixer.prepare_period());
        assert!(h.metrics.program_duck_active());

        h.send(TtsCommand::ProgramDuckOff);
        assert!(!h.mixer.prepare_period());
        assert!(!h.metrics.program_duck_active());
    }

    #[test]
    fn one_shot_duck_client_close_does_not_release_before_restore() {
        let mut h = Harness::new();
        h.run_client(b"PROGRAM_DUCK_ON\nCLOSE\n");
        assert!(h.mixer.prepare_period());
        assert!(h.metrics.program_duck_active());

        h.run_client(b"AUDIO32 16\n\0\0\x01\0\0\0\x02\0\0\0\x03\0\0\0\x04\0CLOSE\n");
        assert!(h.mixer.prepare_period());
        h.mix(2);
        assert!(h.metrics.program_duck_active());

        h.run_client(b"PROGRAM_DUCK_OFF\nCLOSE\n");
        assert!(!h.mixer.prepare_period());
        assert!(!h.metrics.program_duck_active());
    }

    #[test]
    fn flush_sync_dead_client_exit_does_not_own_duck_release() {
        let mut h = Harness::new();
        let (mut client, handle) = h.client();

        client.write_all(b"PROGRAM_DUCK_ON\n").unwrap();
        let mut ducked = false;
        for _ in 0..50 {
            if h.mixer.prepare_period() {
                ducked = true;
                break;
            }
            thread::sleep(Duration::from_millis(10));
        }
        assert!(ducked, "PROGRAM_DUCK_ON did not reach mixer");
        assert!(h.metrics.program_duck_active());

        client.write_all(b"FLUSH_SYNC\n").unwrap();
        drop(client);
        for _ in 0..50 {
            h.mixer.prepare_period();
            if handle.is_finished() {
                break;
            }
            thread::sleep(Duration::from_millis(10));
        }
        assert!(
            handle.is_finished(),
            "FLUSH_SYNC client handler did not exit"
        );
        handle.join().unwrap();
        assert!(h.metrics.program_duck_active());

        h.mixer.program_duck_idle_release_ttl = Duration::from_millis(1);
        h.mixer.program_duck_last_refresh = Instant::now().checked_sub(Duration::from_secs(1));
        assert!(!h.mixer.prepare_period());
        assert!(!h.metrics.program_duck_active());
    }

    #[test]
    fn program_duck_audio_refresh_keeps_idle_ttl_alive() {
        let mut h = Harness::new();
        h.mixer.program_duck_idle_release_ttl = Duration::from_secs(60);
        h.send(TtsCommand::ProgramDuckOn);
        assert!(h.mixer.prepare_period());
        h.mixer.program_duck_last_refresh = Instant::now().checked_sub(Duration::from_secs(120));
        h.audio(2);

        assert!(h.mixer.prepare_period());
        h.mix(2);
        assert!(h.mixer.prepare_period());
        assert!(h.metrics.program_duck_active());
    }

    #[test]
    fn program_duck_idle_ttl_waits_for_zero_pending_frames() {
        let mut h = Harness::new();
        h.mixer.program_duck_idle_release_ttl = Duration::from_millis(1);
        h.send(TtsCommand::ProgramDuckOn);
        assert!(h.mixer.prepare_period());
        h.audio(2);
        assert!(h.mixer.prepare_period());
        assert_eq!(h.mixer.pending_frames(), 2);
        h.mixer.program_duck_last_refresh = Instant::now().checked_sub(Duration::from_secs(1));

        assert!(h.mixer.prepare_period());
        assert!(h.metrics.program_duck_active());
        h.mix(2);
        assert_eq!(h.mixer.pending_frames(), 0);
        assert!(!h.mixer.prepare_period());
        assert!(!h.metrics.program_duck_active());
    }

    #[test]
    fn program_duck_auto_releases_after_idle_ttl_without_audio() {
        let mut h = Harness::new();
        h.mixer.program_duck_idle_release_ttl = Duration::from_millis(1);
        h.send(TtsCommand::ProgramDuckOn);

        assert!(h.mixer.prepare_period());
        h.mixer.program_duck_last_refresh = Instant::now().checked_sub(Duration::from_secs(1));
        assert!(!h.mixer.prepare_period());
        assert!(!h.metrics.program_duck_active());
    }

    #[test]
    fn program_duck_restore_survives_audio_epoch_flush() {
        let mut h = Harness::new();
        h.send(TtsCommand::ProgramDuckOn);
        assert!(h.mixer.prepare_period());
        h.send(TtsCommand::ProgramDuckOff);
        h.flush();

        assert!(!h.mixer.prepare_period());
    }

    #[test]
    fn stale_program_duck_on_does_not_relatch_after_flush() {
        capture_logs();
        let mut h = Harness::new();
        h.send(TtsCommand::ProgramDuckOn);
        h.flush();

        assert!(!h.mixer.prepare_period());
        assert_eq!(h.metrics.stale_commands_dropped(), 1);
        assert!(captured_logs().iter().any(|line| {
            line.contains("event=fanin.tts_command_dropped reason=stale_epoch")
                && line.contains("command=program_duck_on")
        }));
    }

    #[test]
    fn stale_audio_drop_is_counted_without_per_command_warn() {
        capture_logs();
        let mut h = Harness::new();
        h.audio(2);
        h.flush();

        assert!(!h.mixer.prepare_period());
        assert_eq!(h.metrics.stale_commands_dropped(), 1);
        assert!(!captured_logs().iter().any(|line| {
            line.contains("event=fanin.tts_command_dropped reason=stale_epoch")
                && line.contains("command=audio")
        }));
    }

    #[test]
    fn stale_content_meter_resume_survives_flush() {
        let mut h = Harness::new();
        h.send(TtsCommand::ContentMeterPause);
        h.mixer.prepare_period();
        assert!(h.mixer.content_meter_paused);

        h.send(TtsCommand::ContentMeterResume);
        h.flush();

        h.mixer.prepare_period();
        assert!(!h.mixer.content_meter_paused);
    }

    #[test]
    fn the_assistant_lane_is_byte_identical_to_its_committed_golden() {
        const GOLDEN: i64 = 92_572_051;
        let mut h = Harness::new();
        h.send(TtsCommand::AudioWide(vec![
            10_000 << 16,
            -10_000 << 16,
            10_000 << 16,
            -10_000 << 16,
        ]));
        assert!(h.mixer.prepare_period());
        let sum = h.mix(2);
        assert_eq!(sum, vec![GOLDEN, -GOLDEN, GOLDEN, -GOLDEN]);
        // Shows where the literal comes from; the assertion above does not depend on
        // this primitive.
        assert_eq!(
            sum[0],
            apply_gain(widen_i16_to_i32(10_000), gain_db_to_linear(-17.0)) as i64,
        );
    }

    #[test]
    fn a_sub_16_bit_assistant_sample_reaches_the_sum() {
        const QUARTER_LSB: i32 = 0x0000_4000;
        let mut h = Harness::new();
        h.send(TtsCommand::AudioWide(vec![QUARTER_LSB, -QUARTER_LSB]));
        assert!(h.mixer.prepare_period());
        let sum = h.mix(1);

        let gain = gain_db_to_linear(-17.0);
        assert_eq!(sum[0], apply_gain(QUARTER_LSB, gain) as i64);
        assert!(
            sum[0] > 0,
            "the sub-LSB signal must survive, got {}",
            sum[0]
        );
        assert_eq!(sum[1], -sum[0]);
        assert_eq!(
            jasper_pcm::narrow_i32_to_i16_round(QUARTER_LSB),
            0,
            "a quarter step is not on the S16 grid",
        );
    }

    #[test]
    fn a_wide_payload_is_accounted_as_audio_by_the_pending_budget() {
        // Two frames of budget; a four-frame payload must be dropped.
        let mut h = Harness::build(MixStage::PreDsp, 2, None, None);
        h.audio(4);
        h.mixer.prepare_period();
        assert_eq!(
            h.metrics.counters.dropped_audio_frames(),
            4,
            "an over-budget wide payload must be dropped and counted, not queued",
        );
    }

    #[test]
    fn starved_run_is_recorded_when_audio_resumes_inside_the_segment() {
        for close_mode in [0, 1, 2] {
            let mut h = Harness::new();
            h.start(SegmentKind::Assistant);
            h.audio(2);
            h.period(2);
            h.period(2);
            h.period(2);
            assert_eq!(h.metrics.starved_runs(), 0);

            h.audio(2);
            if close_mode > 0 {
                h.send(TtsCommand::SegmentEnd);
            }
            if close_mode == 2 {
                h.start(SegmentKind::Assistant);
                h.audio(2);
            }
            h.period(if close_mode == 2 { 4 } else { 2 });
            assert_eq!(h.metrics.starved_runs(), 1, "close_mode={close_mode}");
            assert_eq!(h.metrics.starved_frames(), 4);
            assert_eq!(h.metrics.starved_max_run_frames(), 4);
        }
    }

    #[test]
    fn partial_period_gaps_count_once() {
        let mut h = Harness::new();
        h.start(SegmentKind::Assistant);
        h.audio(120);
        h.period(240);
        h.period(240);
        h.period(240);
        assert_eq!(h.metrics.starved_runs(), 0);

        h.audio(120);
        h.period(240);
        assert_eq!(h.metrics.starved_runs(), 1);
        assert_eq!(h.metrics.starved_frames(), 600);

        h.period(240);
        assert_eq!(h.metrics.starved_runs(), 1);
        h.audio(240);
        h.period(240);
        assert_eq!(h.metrics.starved_runs(), 2);
        assert_eq!(h.metrics.starved_frames(), 960);
        assert_eq!(h.metrics.starved_max_run_frames(), 600);
    }

    #[test]
    fn micro_gaps_and_a_long_dropout_keep_distinct_counts_and_durations() {
        for (gap_frames, runs) in [(1, 200), (4_800, 1)] {
            let mut h = Harness::new();
            h.start(SegmentKind::Assistant);
            for _ in 0..runs {
                h.audio(239);
                h.period(239 + gap_frames);
            }
            h.audio(240);
            h.period(240);
            assert_eq!(h.metrics.starved_runs(), runs);
            assert_eq!(h.metrics.starved_frames(), gap_frames as u64 * runs);
            assert_eq!(h.metrics.starved_max_run_frames(), gap_frames as u64);
            assert_eq!(h.metrics.starved_long_runs(), 0);
            assert_eq!(h.metrics.boundary_gap_runs(), 0);
        }
    }

    #[test]
    fn run_ended_by_segment_end_is_the_tail_not_a_dropout() {
        let mut h = Harness::new();
        h.start(SegmentKind::Assistant);
        h.audio(2);
        h.period(2);

        h.period(2);
        h.send(TtsCommand::SegmentEnd);
        h.period(2);

        assert_eq!(h.metrics.starved_runs(), 0);
        assert_eq!(h.metrics.starved_frames(), 0);
        assert_eq!(h.metrics.boundary_gap_runs(), 0);
    }

    #[test]
    fn long_starvation_is_counted_separately() {
        let mut h = Harness::new();
        h.start(SegmentKind::Assistant);
        h.audio(2);
        h.period(2);

        let dropout_max_frames = (STARVED_DROPOUT_MAX_MS * SAMPLE_RATE as u64) / 1_000;
        let mut starved_frames = 0;
        while starved_frames <= dropout_max_frames {
            h.period(480);
            starved_frames += 480;
        }

        h.audio(480);
        h.period(480);
        assert_eq!(h.metrics.starved_runs(), 0);
        assert_eq!(h.metrics.starved_frames(), 0);
        assert_eq!(h.metrics.starved_long_runs(), 1, "but still counted");
        assert!(
            h.metrics.starved_long_frames() > 0,
            "with its duration kept"
        );
    }

    #[test]
    fn waiting_for_a_segments_opening_chunk_is_not_a_dropout() {
        let mut h = Harness::new();
        // SEGMENT_START opens the segment before any audio exists, so this silence is
        // the wait for the utterance to begin.
        h.start(SegmentKind::Assistant);
        h.period(2);
        h.period(2);

        h.audio(2);
        h.period(2);
        assert_eq!(h.metrics.starved_runs(), 0);
        assert_eq!(h.metrics.starved_frames(), 0);
        assert_eq!(h.metrics.starved_long_runs(), 0);
    }

    #[test]
    fn boundary_gaps_preserve_duration_without_becoming_same_segment_dropouts() {
        for boundary_period in [0, 4, 8] {
            let mut h = Harness::new();
            h.start(SegmentKind::Assistant);
            h.audio(480);
            h.period(480);
            for period in 0..=8 {
                if period == boundary_period {
                    h.send(TtsCommand::SegmentEnd);
                    h.start(SegmentKind::Assistant);
                }
                assert_eq!(h.metrics.boundary_gap_runs(), 0);
                if period == 8 {
                    h.audio(480);
                }
                h.period(480);
            }
            assert_eq!(h.metrics.starved_runs(), 0);
            assert_eq!(h.metrics.starved_frames(), 0);
            assert_eq!(h.metrics.starved_long_runs(), 0);
            assert_eq!(h.metrics.boundary_gap_runs(), 1);
            assert_eq!(h.metrics.boundary_gap_frames(), 3_840);
        }
    }

    #[test]
    fn a_flush_discards_the_open_run_rather_than_charging_it() {
        let mut h = Harness::new();
        h.start(SegmentKind::Assistant);
        h.audio(2);
        h.period(2);
        h.period(2);

        h.flush();
        h.period(2);

        h.start(SegmentKind::Assistant);
        h.audio(2);
        h.period(2);
        assert_eq!(h.metrics.starved_runs(), 0);
        assert_eq!(h.metrics.starved_frames(), 0);
        assert_eq!(h.metrics.boundary_gap_runs(), 0);
    }
}
