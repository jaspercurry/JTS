// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

//! The chip reference has its own writer thread. A missing or failing device
//! degrades this leg (background retry, STATUS counters), never the DAC path.

use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::{self, Receiver, SyncSender};
use std::sync::Arc;
use std::thread;
use std::time::{Duration, Instant};

use alsa::pcm::PCM;
use anyhow::{Context, Result};
use jasper_pcm::hw::is_xrun_errno;

use crate::alsa_backend::{open_playback_pcm, xrun_policy, XrunAction};
use crate::config::Config;
use crate::state::{ChipRefWrite, OutputdState};
use jasper_pcm::CHANNELS;

const REF_OUTPUT_QUEUE_CAPACITY: usize = 32;
const CHIP_REF_RETRY_INITIAL: Duration = Duration::from_secs(1);
const CHIP_REF_RETRY_MAX: Duration = Duration::from_secs(30);
const CHIP_REF_WORKER_POLL: Duration = Duration::from_millis(200);
/// Minimum spacing between chip-ref degraded (`reason=write_failed`) log lines.
/// A sustained open-OK -> write-fail flap would otherwise emit one WARN per
/// failed period — issue #1245 observed 4382 lines in ~4 days, the single most
/// frequent event on the box. The first failure of an episode logs
/// immediately; subsequent failures within this window are suppressed and
/// counted, then folded (as `suppressed=N`) into the next line.
const CHIP_REF_DEGRADED_LOG_INTERVAL: Duration = Duration::from_secs(300);

#[derive(Clone, Copy)]
struct ChipRefWorkerTiming {
    retry_initial: Duration,
    retry_max: Duration,
    poll: Duration,
    degraded_log_interval: Duration,
}

const CHIP_REF_WORKER_TIMING: ChipRefWorkerTiming = ChipRefWorkerTiming {
    retry_initial: CHIP_REF_RETRY_INITIAL,
    retry_max: CHIP_REF_RETRY_MAX,
    poll: CHIP_REF_WORKER_POLL,
    degraded_log_interval: CHIP_REF_DEGRADED_LOG_INTERVAL,
};

#[derive(Debug)]
pub struct ChipRefPacket {
    pub samples: Vec<i16>,
    pub reference_sequence: u64,
}

impl ChipRefPacket {
    fn frames(&self) -> u64 {
        (self.samples.len() / (CHANNELS as usize)) as u64
    }
}

#[derive(Debug)]
pub struct ChipRefDownsampler {
    input_frames_per_output: u32,
    accum: i64,
    count: u32,
}

impl ChipRefDownsampler {
    pub fn new(input_sample_rate: u32, output_sample_rate: u32) -> Result<Self> {
        if input_sample_rate % output_sample_rate != 0 {
            anyhow::bail!(
                "chip-reference sample rate {} must divide outputd sample rate {}",
                output_sample_rate,
                input_sample_rate
            );
        }
        Ok(Self {
            input_frames_per_output: input_sample_rate / output_sample_rate,
            accum: 0,
            count: 0,
        })
    }

    /// The most samples one [`process`](Self::process) call over
    /// `input_frames` can emit, whatever phase the decimator is in.
    fn output_capacity(&self, input_frames: usize) -> usize {
        (input_frames / (self.input_frames_per_output as usize) + 1) * (CHANNELS as usize)
    }

    /// Replace `out` with the dual-mono decimation of `stereo_samples`. Never
    /// allocates while `out` holds [`output_capacity`](Self::output_capacity).
    pub fn process(&mut self, stereo_samples: &[i16], out: &mut Vec<i16>) {
        out.clear();
        for frame in stereo_samples.chunks_exact(CHANNELS as usize) {
            self.accum += frame[0] as i64 + frame[1] as i64;
            self.count += 1;
            if self.count == self.input_frames_per_output {
                let divisor = (self.input_frames_per_output as i64) * (CHANNELS as i64);
                let mixed = (self.accum / divisor) as i16;
                out.push(mixed);
                out.push(mixed);
                self.accum = 0;
                self.count = 0;
            }
        }
    }
}

/// The playout thread's end of the chip-reference leg. The writer hands every
/// buffer back once written, so publishing a period never allocates.
pub struct ChipRefLink {
    downsampler: ChipRefDownsampler,
    spare: Vec<i16>,
    tx: SyncSender<ChipRefPacket>,
    free: Receiver<Vec<i16>>,
    state: Arc<OutputdState>,
}

impl ChipRefLink {
    /// Queue one period's reference for the writer. Returns `false` once the
    /// writer is gone, and the caller drops the link.
    pub fn publish(&mut self, stereo_samples: &[i16], reference_sequence: u64) -> bool {
        self.downsampler.process(stereo_samples, &mut self.spare);
        if self.spare.is_empty() {
            return true;
        }
        let frames = (self.spare.len() / (CHANNELS as usize)) as u64;
        self.state.mark_chip_ref_queue_admitted(frames);
        let samples = std::mem::take(&mut self.spare);
        let sent = match self.tx.try_send(ChipRefPacket {
            samples,
            reference_sequence,
        }) {
            Ok(()) => {
                // The pool is one buffer larger than the queue plus the one
                // being written, so a successful send always leaves one free.
                self.spare = self.free.try_recv().unwrap_or_default();
                Ok(())
            }
            Err(mpsc::TrySendError::Full(packet)) => {
                self.spare = packet.samples;
                Err(false)
            }
            Err(mpsc::TrySendError::Disconnected(packet)) => {
                self.spare = packet.samples;
                Err(true)
            }
        };
        match sent {
            Ok(()) => {
                self.state.mark_chip_ref_enqueued(reference_sequence);
                true
            }
            Err(false) => {
                self.state.mark_chip_ref_dequeued(frames);
                self.state.mark_chip_ref_dropped_full();
                true
            }
            Err(true) => {
                self.state.mark_chip_ref_dequeued(frames);
                self.state.mark_chip_ref_dropped_disconnected();
                self.state.mark_chip_ref_terminal_failure();
                log::warn!("event=outputd.chip_ref.disconnected action=disable_reference_sink");
                false
            }
        }
    }
}

/// The writer thread's end of the leg: packets in, their buffers back out to
/// the [`ChipRefLink`] that filled them.
struct WriterQueue {
    packets: Receiver<ChipRefPacket>,
    free: SyncSender<Vec<i16>>,
}

impl WriterQueue {
    fn recycle(&self, packet: ChipRefPacket) {
        let _ = self.free.try_send(packet.samples);
    }
}

#[derive(Debug)]
struct ChipRefWriterConfig<'a> {
    pcm_name: &'a str,
    sample_rate: u32,
    period_frames: u32,
    buffer_frames: u32,
}

pub fn spawn_chip_ref_writer(
    pcm_name: String,
    config: &Config,
    downsampler: ChipRefDownsampler,
    shutdown: Arc<AtomicBool>,
    state: Arc<OutputdState>,
) -> Result<ChipRefLink> {
    let sample_rate = config.chip_ref_sample_rate;
    let period_frames = config.chip_ref_period_frames;
    let buffer_frames = config.chip_ref_buffer_frames;
    let (tx, rx) = mpsc::sync_channel(REF_OUTPUT_QUEUE_CAPACITY);
    // Every buffer but the link's spare: the queue's plus the one being written.
    let pool = REF_OUTPUT_QUEUE_CAPACITY + 1;
    let (free_tx, free) = mpsc::sync_channel(pool);
    let capacity = downsampler.output_capacity(config.period_frames as usize);
    for _ in 0..pool {
        let _ = free_tx.try_send(Vec::with_capacity(capacity));
    }
    let writer_state = Arc::clone(&state);
    // Not `spawn_helper`: this thread feeds a hardware PCM, so it keeps the
    // playout loop's real-time policy.
    thread::Builder::new()
        .name("outputd-chip-ref".to_string())
        .stack_size(crate::HELPER_STACK_BYTES)
        .spawn(move || {
            run_chip_ref_writer(
                ChipRefWriterConfig {
                    pcm_name: &pcm_name,
                    sample_rate,
                    period_frames,
                    buffer_frames,
                },
                &WriterQueue {
                    packets: rx,
                    free: free_tx,
                },
                &shutdown,
                &writer_state,
            );
        })
        .context("spawning outputd chip-ref writer")?;
    Ok(ChipRefLink {
        downsampler,
        spare: Vec::with_capacity(capacity),
        tx,
        free,
        state,
    })
}

fn run_chip_ref_writer(
    config: ChipRefWriterConfig<'_>,
    queue: &WriterQueue,
    shutdown: &AtomicBool,
    state: &OutputdState,
) {
    run_chip_ref_writer_with(
        config,
        queue,
        shutdown,
        state,
        CHIP_REF_WORKER_TIMING,
        open_chip_ref_pcm,
        write_playback_period,
    );
}

/// Rate limiter for the chip-ref degraded (`reason=write_failed`) log line.
/// See [`CHIP_REF_DEGRADED_LOG_INTERVAL`]. Pure and clock-injected so the
/// suppression policy is unit-tested without a live worker or sleeping.
struct ChipRefDegradedLog {
    last_emit: Option<Instant>,
    suppressed: u64,
}

impl ChipRefDegradedLog {
    fn new() -> Self {
        Self {
            last_emit: None,
            suppressed: 0,
        }
    }

    /// Record a degraded occurrence at `now`. Returns `Some(n)` — where `n` is
    /// how many occurrences were suppressed since the last emit — when a line
    /// should be printed, or `None` when this one is folded into the running
    /// suppressed count (the previous emit is < `interval` old).
    fn note(&mut self, now: Instant, interval: Duration) -> Option<u64> {
        match self.last_emit {
            Some(last) if now.duration_since(last) < interval => {
                self.suppressed += 1;
                None
            }
            _ => {
                let suppressed = self.suppressed;
                self.suppressed = 0;
                self.last_emit = Some(now);
                Some(suppressed)
            }
        }
    }

    /// Return to the healthy baseline so the next failure logs immediately.
    fn reset(&mut self) {
        self.last_emit = None;
        self.suppressed = 0;
    }
}

/// What the chip-ref writer should log for one write result. Pure so the full
/// anti-spam policy — `recovery=1` once per real outage plus the rate-limited
/// failure line — is unit-tested as a whole, not just the limiter primitive
/// (#1245). The worker owns the log line, the PCM teardown, and STATUS;
/// this owns the degraded-state transition and the log decision.
#[derive(Debug, PartialEq, Eq)]
enum ChipRefWriteLog {
    /// Healthy write within a healthy episode — nothing to log.
    Silent,
    /// First good write after a degraded episode — emit `recovery=1`.
    Recovered,
    /// Write failed and this occurrence should log (`suppressed` folded in).
    Failed { suppressed: u64 },
    /// Write failed but the line is rate-limited away.
    FailedSuppressed,
}

/// Decide what to log for one write outcome (`failed`), advancing the degraded
/// flag and the rate-limiter in lockstep. This is the SINGLE owner of the
/// chip-ref write-path degraded-state transition. See [`ChipRefWriteLog`].
fn chip_ref_write_log(
    failed: bool,
    degraded: &mut bool,
    log: &mut ChipRefDegradedLog,
    now: Instant,
    interval: Duration,
) -> ChipRefWriteLog {
    if failed {
        *degraded = true;
        match log.note(now, interval) {
            Some(suppressed) => ChipRefWriteLog::Failed { suppressed },
            None => ChipRefWriteLog::FailedSuppressed,
        }
    } else if *degraded {
        // First good write after a degraded episode: a real recovery. Reset the
        // limiter so a later, unrelated outage logs immediately.
        *degraded = false;
        log.reset();
        ChipRefWriteLog::Recovered
    } else {
        ChipRefWriteLog::Silent
    }
}

fn run_chip_ref_writer_with<P, Open, WritePeriod>(
    config: ChipRefWriterConfig<'_>,
    queue: &WriterQueue,
    shutdown: &AtomicBool,
    state: &OutputdState,
    timing: ChipRefWorkerTiming,
    mut open_pcm: Open,
    mut write_period: WritePeriod,
) where
    Open: FnMut(&ChipRefWriterConfig<'_>) -> Result<P>,
    WritePeriod: FnMut(&P, &str, &[i16], &mut PlaybackWriteReport) -> Result<()>,
{
    let mut pcm: Option<P> = None;
    let mut retry_delay = timing.retry_initial;
    let mut retry_at = Instant::now();
    let mut degraded_logged = false;
    let mut degraded_log = ChipRefDegradedLog::new();

    while !shutdown.load(Ordering::Relaxed) {
        if pcm.is_none() && Instant::now() >= retry_at {
            if degraded_logged {
                state.mark_chip_ref_retry();
            }
            match open_pcm(&config) {
                Ok(opened) => {
                    drop_stale_packets(queue, state);
                    state.mark_chip_ref_writer_active(true);
                    if !degraded_logged {
                        // First open of a healthy episode (startup, or a clean
                        // reopen not preceded by a write failure): confirm the
                        // writer came up. A reopen DURING a degraded
                        // open-OK -> write-fail flap stays silent here — the
                        // `recovery=1` line is emitted on the first successful
                        // WRITE below, so a persistent flap cannot spam a false
                        // "recovered" once per cycle (#1245).
                        log::info!(
                            "event=outputd.chip_ref.active pcm={} recovery=0",
                            config.pcm_name,
                        );
                    }
                    pcm = Some(opened);
                    retry_delay = timing.retry_initial;
                }
                Err(e) => {
                    state.mark_chip_ref_open_error();
                    if !degraded_logged {
                        log::warn!(
                            "event=outputd.chip_ref.unavailable action=retry_background pcm={} retry_ms={} detail={e:#}",
                            config.pcm_name,
                            retry_delay.as_millis(),
                        );
                        degraded_logged = true;
                    }
                    retry_at = Instant::now() + retry_delay;
                    retry_delay = next_chip_ref_retry_delay(retry_delay, timing.retry_max);
                }
            }
        }

        match queue.packets.recv_timeout(timing.poll) {
            Ok(packet) => {
                state.mark_chip_ref_dequeued(packet.frames());
                if let Some(opened) = pcm.as_ref() {
                    let mut report = PlaybackWriteReport::default();
                    let result =
                        write_period(opened, config.pcm_name, &packet.samples, &mut report);
                    let failed = result.is_err();
                    state.mark_chip_ref_write(ChipRefWrite {
                        frames_written: report.frames_written,
                        delay_frames: report.delay_frames,
                        reference_sequence: packet.reference_sequence,
                        underruns: report.underruns,
                        xruns: report.xruns,
                        recoveries: report.recoveries,
                        write_failed: failed,
                    });
                    // Anti-spam decision + degraded-state transition live in one
                    // pure place (unit-tested); the worker owns only the PCM
                    // teardown, STATUS, and the log IO.
                    let log_action = chip_ref_write_log(
                        failed,
                        &mut degraded_logged,
                        &mut degraded_log,
                        Instant::now(),
                        timing.degraded_log_interval,
                    );
                    if failed {
                        state.mark_chip_ref_writer_active(false);
                        pcm = None;
                        retry_delay = timing.retry_initial;
                        retry_at = Instant::now() + retry_delay;
                    }
                    match log_action {
                        ChipRefWriteLog::Recovered => {
                            // A genuine recovery: the sink reopened AND a period
                            // actually landed — emitted once per real outage,
                            // never once per open-OK -> write-fail flap cycle.
                            log::info!(
                                "event=outputd.chip_ref.active pcm={} recovery=1",
                                config.pcm_name,
                            );
                        }
                        ChipRefWriteLog::Failed { suppressed } => {
                            if let Err(e) = &result {
                                log::warn!(
                                    "event=outputd.chip_ref.unavailable action=retry_background reason=write_failed pcm={} suppressed={suppressed} detail={e:#}",
                                    config.pcm_name,
                                );
                            }
                        }
                        ChipRefWriteLog::Silent | ChipRefWriteLog::FailedSuppressed => {}
                    }
                } else {
                    state.mark_chip_ref_dropped_unavailable();
                }
                queue.recycle(packet);
            }
            Err(mpsc::RecvTimeoutError::Timeout) => {}
            Err(mpsc::RecvTimeoutError::Disconnected) => break,
        }
    }
    state.mark_chip_ref_writer_active(false);
}

/// Drop what queued while the PCM was opening. The stream starts itself once
/// one period is queued, so a backlog written first would stay queued ahead of
/// every later packet and sit the reference that far behind the speaker (#5729).
fn drop_stale_packets(queue: &WriterQueue, state: &OutputdState) {
    while let Ok(packet) = queue.packets.try_recv() {
        state.mark_chip_ref_dequeued(packet.frames());
        state.mark_chip_ref_dropped_unavailable();
        queue.recycle(packet);
    }
}

fn open_chip_ref_pcm(config: &ChipRefWriterConfig<'_>) -> Result<PCM> {
    let (pcm, negotiated) = open_playback_pcm(
        "chip_ref",
        config.pcm_name,
        config.sample_rate,
        config.period_frames,
        config.buffer_frames,
    )?;
    log::info!(
        "event=outputd.chip_ref.opened pcm={} access=RWInterleaved channels={} format=S16_LE sample_rate={} period_frames={} buffer_frames={}",
        config.pcm_name,
        CHANNELS,
        negotiated.sample_rate,
        negotiated.period_frames,
        negotiated.buffer_frames
    );
    Ok(pcm)
}

fn next_chip_ref_retry_delay(current: Duration, maximum: Duration) -> Duration {
    current.saturating_mul(2).min(maximum)
}

#[derive(Debug, Default)]
struct PlaybackWriteReport {
    frames_written: u64,
    delay_frames: Option<u64>,
    underruns: u64,
    xruns: u64,
    recoveries: u64,
}

fn write_playback_period(
    pcm: &PCM,
    pcm_name: &str,
    samples: &[i16],
    report: &mut PlaybackWriteReport,
) -> Result<()> {
    let frames_total = samples.len() / (CHANNELS as usize);
    let io = pcm
        .io_i16()
        .context("getting i16 IO handle for outputd chip-ref")?;
    let mut frames_done = 0usize;
    let mut recoveries = 0u32;
    while frames_done < frames_total {
        let offset = frames_done * (CHANNELS as usize);
        match io.writei(&samples[offset..]) {
            Ok(n) => {
                frames_done += n;
                report.frames_written += n as u64;
                if n == 0 {
                    recoveries += 1;
                    if xrun_policy(recoveries) == XrunAction::GiveUp {
                        anyhow::bail!("outputd chip-ref writei returned 0 frames repeatedly");
                    }
                }
            }
            Err(e) => {
                let errno = e.errno();
                if is_xrun_errno(errno) {
                    report.xruns += 1;
                    if errno == libc::EPIPE {
                        report.underruns += 1;
                    }
                    report.recoveries += 1;
                    pcm.try_recover(e, true)
                        .context("recovering outputd chip-ref xrun")?;
                    recoveries += 1;
                    if xrun_policy(recoveries) == XrunAction::GiveUp {
                        anyhow::bail!("outputd chip-ref xrun recovery exceeded retries");
                    }
                } else {
                    return Err(e).context(format!("writing outputd chip-ref PCM {pcm_name}"));
                }
            }
        }
    }
    if let Ok(delay) = pcm.delay() {
        report.delay_frames = Some(delay.max(0) as u64);
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::state::tests::test_config;
    use std::sync::atomic::AtomicUsize;
    use std::sync::Mutex;

    #[test]
    fn chip_ref_downsampler_downmixes_and_decimates_exact_ratio() {
        let mut downsampler = ChipRefDownsampler::new(48_000, 16_000).unwrap();
        let mut out = Vec::new();

        downsampler.process(
            &[
                3, 9, // mono average: 6
                6, 12, // mono average: 9
                9, 15, // mono average: 12
                12, 18, // carried into the next output
            ],
            &mut out,
        );

        assert_eq!(out, vec![9, 9]);

        downsampler.process(
            &[
                15, 21, // mono average: 18
                18, 24, // mono average: 21
            ],
            &mut out,
        );

        assert_eq!(out, vec![18, 18]);
    }

    #[test]
    fn chip_ref_downsampler_rejects_fractional_ratios() {
        let err = ChipRefDownsampler::new(48_000, 22_050).unwrap_err();

        assert!(err.to_string().contains("must divide"));
    }

    #[test]
    fn chip_ref_degraded_log_rate_limits_a_write_fail_flap() {
        // #1245: an open-OK -> write-fail flap must not emit one line per
        // failed period. The first failure of an episode logs; the rest are
        // suppressed and counted until the interval elapses, then summarised.
        let mut log = ChipRefDegradedLog::new();
        let t0 = Instant::now();
        let interval = Duration::from_secs(300);

        // First failure logs immediately, nothing suppressed yet.
        assert_eq!(log.note(t0, interval), Some(0));
        // A rapid flap within the window is suppressed and counted, not logged.
        assert_eq!(log.note(t0 + Duration::from_secs(1), interval), None);
        assert_eq!(log.note(t0 + Duration::from_secs(2), interval), None);
        assert_eq!(log.note(t0 + Duration::from_secs(60), interval), None);
        // Once the window elapses, one summary line carries the suppressed count
        // and the counter resets.
        assert_eq!(log.note(t0 + Duration::from_secs(300), interval), Some(3));
        assert_eq!(log.note(t0 + Duration::from_secs(301), interval), None);

        // A genuine recovery resets the limiter: the next failure logs at once.
        log.reset();
        assert_eq!(log.note(t0 + Duration::from_secs(600), interval), Some(0));
    }

    #[test]
    fn chip_ref_write_log_recovers_once_and_rate_limits_failures() {
        // #1245: pin the full write-result wiring, not just the limiter —
        // `recovery=1` fires once per real outage and the failure line is
        // rate-limited across a sustained open-OK -> write-fail flap.
        let mut degraded = false;
        let mut log = ChipRefDegradedLog::new();
        let t0 = Instant::now();
        let interval = Duration::from_secs(300);
        let s = |n| Duration::from_secs(n);

        // Healthy writes log nothing and keep us out of a degraded episode.
        assert_eq!(
            chip_ref_write_log(false, &mut degraded, &mut log, t0, interval),
            ChipRefWriteLog::Silent
        );
        assert!(!degraded);

        // First failure opens the episode and logs immediately.
        assert_eq!(
            chip_ref_write_log(true, &mut degraded, &mut log, t0 + s(1), interval),
            ChipRefWriteLog::Failed { suppressed: 0 }
        );
        assert!(degraded);

        // A flap (reopen succeeds, next write fails) within the window is
        // suppressed and counted — no per-cycle spam.
        assert_eq!(
            chip_ref_write_log(true, &mut degraded, &mut log, t0 + s(2), interval),
            ChipRefWriteLog::FailedSuppressed
        );
        assert_eq!(
            chip_ref_write_log(true, &mut degraded, &mut log, t0 + s(60), interval),
            ChipRefWriteLog::FailedSuppressed
        );

        // Once the interval elapses, one summary line carries the count.
        assert_eq!(
            chip_ref_write_log(true, &mut degraded, &mut log, t0 + s(301), interval),
            ChipRefWriteLog::Failed { suppressed: 2 }
        );

        // A good write is a genuine recovery: logged once, and it resets the
        // limiter so the NEXT outage logs immediately rather than suppressed.
        assert_eq!(
            chip_ref_write_log(false, &mut degraded, &mut log, t0 + s(302), interval),
            ChipRefWriteLog::Recovered
        );
        assert!(!degraded);
        assert_eq!(
            chip_ref_write_log(false, &mut degraded, &mut log, t0 + s(303), interval),
            ChipRefWriteLog::Silent
        );
        assert_eq!(
            chip_ref_write_log(true, &mut degraded, &mut log, t0 + s(304), interval),
            ChipRefWriteLog::Failed { suppressed: 0 }
        );
    }

    #[test]
    fn chip_ref_retry_backoff_is_bounded() {
        assert_eq!(
            next_chip_ref_retry_delay(Duration::from_secs(1), CHIP_REF_RETRY_MAX),
            Duration::from_secs(2)
        );
        assert_eq!(
            next_chip_ref_retry_delay(Duration::from_secs(16), CHIP_REF_RETRY_MAX),
            CHIP_REF_RETRY_MAX
        );
        assert_eq!(
            next_chip_ref_retry_delay(CHIP_REF_RETRY_MAX, CHIP_REF_RETRY_MAX),
            CHIP_REF_RETRY_MAX
        );
    }

    const TEST_WRITER: ChipRefWriterConfig<'static> = ChipRefWriterConfig {
        pcm_name: "test-chip-ref",
        sample_rate: 16_000,
        period_frames: 320,
        buffer_frames: 1280,
    };

    const TEST_TIMING: ChipRefWorkerTiming = ChipRefWorkerTiming {
        retry_initial: Duration::from_millis(5),
        retry_max: Duration::from_millis(10),
        poll: Duration::from_millis(1),
        degraded_log_interval: Duration::from_millis(50),
    };

    /// Dual mono whose every sample is `sequence`, so a write shows its packet.
    fn packet(sequence: u64) -> ChipRefPacket {
        ChipRefPacket {
            samples: vec![sequence as i16; 640],
            reference_sequence: sequence,
        }
    }

    fn wait_for(done: impl Fn() -> bool) -> bool {
        let deadline = Instant::now() + Duration::from_millis(250);
        while !done() && Instant::now() < deadline {
            thread::sleep(Duration::from_millis(1));
        }
        done()
    }

    fn writer_active(state: &OutputdState) -> bool {
        state.snapshot_json().contains(r#""status":"active""#)
    }

    fn chip_ref_state() -> Arc<OutputdState> {
        Arc::new(OutputdState::new(&Config {
            chip_ref_pcm: Some(TEST_WRITER.pcm_name.to_string()),
            ..test_config()
        }))
    }

    /// Publishing reuses the pool's buffers, and a full queue drops the period
    /// without losing one.
    #[test]
    fn chip_ref_link_recycles_its_buffers_and_drops_on_a_full_queue() {
        let state = chip_ref_state();
        let (tx, packets) = mpsc::sync_channel(1);
        let (free, free_rx) = mpsc::sync_channel(2);
        let queue = WriterQueue { packets, free };
        queue.free.send(Vec::with_capacity(4)).unwrap();
        let mut link = ChipRefLink {
            downsampler: ChipRefDownsampler::new(48_000, 16_000).unwrap(),
            spare: Vec::with_capacity(4),
            tx,
            free: free_rx,
            state: Arc::clone(&state),
        };
        let period = [1i16; 6];

        assert!(link.publish(&period, 1));
        assert!(link.publish(&period, 2));
        assert!(state
            .snapshot_json()
            .contains(r#""dropped_periods_due_to_full_queue":1"#));

        let first = queue.packets.try_recv().unwrap();
        let pool = [first.samples.as_ptr(), link.spare.as_ptr()];
        queue.recycle(first);
        assert!(link.publish(&period, 3));
        let third = queue.packets.try_recv().unwrap();
        assert_eq!(third.samples, vec![1, 1]);
        assert!(pool.contains(&third.samples.as_ptr()));
        assert!(pool.contains(&link.spare.as_ptr()));
    }

    #[test]
    fn chip_ref_worker_degrades_then_recovers_without_exiting() {
        let state = chip_ref_state();
        let shutdown = Arc::new(AtomicBool::new(false));
        let attempts = Arc::new(AtomicUsize::new(0));
        let writes = Arc::new(AtomicUsize::new(0));
        let (tx, packets) = mpsc::sync_channel(4);
        let (free, _free) = mpsc::sync_channel(4);
        let queue = WriterQueue { packets, free };

        let worker_state = Arc::clone(&state);
        let worker_shutdown = Arc::clone(&shutdown);
        let worker_attempts = Arc::clone(&attempts);
        let worker_writes = Arc::clone(&writes);
        let handle = thread::spawn(move || {
            run_chip_ref_writer_with(
                TEST_WRITER,
                &queue,
                &worker_shutdown,
                &worker_state,
                TEST_TIMING,
                move |_| {
                    if worker_attempts.fetch_add(1, Ordering::Relaxed) == 0 {
                        anyhow::bail!("synthetic missing chip-reference device");
                    }
                    Ok(())
                },
                move |_, _, samples, report| {
                    report.frames_written = (samples.len() / CHANNELS as usize) as u64;
                    worker_writes.fetch_add(1, Ordering::Relaxed);
                    Ok(())
                },
            );
        });

        tx.send(packet(1)).unwrap();
        // Active is marked after the reopen drops its backlog, so the next
        // packet is written rather than dropped.
        assert!(wait_for(|| writer_active(&state)));
        assert!(attempts.load(Ordering::Relaxed) >= 2);

        tx.send(packet(2)).unwrap();
        assert!(wait_for(|| writes.load(Ordering::Relaxed) >= 1));

        let snapshot = state.snapshot_json();
        assert!(snapshot.contains(r#""status":"active""#), "{snapshot}");
        assert!(snapshot.contains(r#""retry_count":1"#), "{snapshot}");
        assert!(
            snapshot.contains(r#""dropped_periods_while_unavailable":1"#),
            "{snapshot}"
        );

        shutdown.store(true, Ordering::Relaxed);
        drop(tx);
        handle.join().unwrap();
    }

    #[test]
    fn chip_ref_open_drops_what_queued_while_it_opened() {
        // #5729: a packet written ahead of the stream start stays queued ahead
        // of every later one, so the first write after an open is the freshest.
        let state = chip_ref_state();
        let shutdown = Arc::new(AtomicBool::new(false));
        let written = Arc::new(Mutex::new(Vec::new()));
        let (tx, packets) = mpsc::sync_channel(4);
        let (free, _free) = mpsc::sync_channel(4);
        let queue = WriterQueue { packets, free };
        let (finish_open, open_finished) = mpsc::channel::<()>();

        let worker_state = Arc::clone(&state);
        let worker_shutdown = Arc::clone(&shutdown);
        let worker_written = Arc::clone(&written);
        let handle = thread::spawn(move || {
            run_chip_ref_writer_with(
                TEST_WRITER,
                &queue,
                &worker_shutdown,
                &worker_state,
                TEST_TIMING,
                move |_| open_finished.recv().context("open never finished"),
                move |_, _, samples, _| {
                    worker_written.lock().unwrap().push(samples[0]);
                    Ok(())
                },
            );
        });

        for sequence in 1..=3 {
            tx.send(packet(sequence)).unwrap();
        }
        finish_open.send(()).unwrap();
        assert!(wait_for(|| writer_active(&state)));
        tx.send(packet(4)).unwrap();
        assert!(wait_for(|| !written.lock().unwrap().is_empty()));

        assert_eq!(*written.lock().unwrap(), vec![4]);
        let snapshot = state.snapshot_json();
        assert!(
            snapshot.contains(r#""dropped_periods_while_unavailable":3"#),
            "{snapshot}"
        );

        shutdown.store(true, Ordering::Relaxed);
        drop(tx);
        handle.join().unwrap();
    }
}
