// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

//! jasper-outputd - final-output owner.
//!
//! The default backend is fake so `jasper-outputd --once` is safe in a developer shell;
//! the systemd unit sets `JASPER_OUTPUTD_BACKEND=alsa`.

use std::io;
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::thread;
use std::time::Duration;

use anyhow::{Context, Result};
use jasper_daemon::{ConfigClassError, NotifyState, EXIT_CONFIG};
use jasper_outputd::alsa_backend::{
    prime_periods, AlsaBackend, FinalSinkStartupConfigError, IoCounters,
};
use jasper_outputd::config::{
    BackendMode, Config, ASSISTANT_REFERENCE_PATH, CONTENT_FORMAT, DAC_CONTENT_RING_SLOTS,
};
use jasper_outputd::content_fill::{ContentFill, ContentFillEdge};
use jasper_outputd::core::OutputCore;
use jasper_outputd::dac_content::DacContentSource;
use jasper_outputd::reference::ReferenceSideOutputs;
use jasper_outputd::shm_ring_source::ShmRingSource;
use jasper_outputd::state::{OutputdState, StateServer};
use jasper_outputd::tts::{spawn_tts_server, tts_channels, TtsBridge};
use jasper_pcm::{ProgramSample, CHANNELS, SAMPLE_RATE};
use jasper_tts_protocol::assistant_reference;
use jasper_tts_protocol::flush::MAX_PENDING_FRAMES;
use jasper_tts_protocol::loudness::AssistantLoudnessConfig;
use signal_hook::consts::signal::{SIGINT, SIGTERM};
use signal_hook::flag;

enum ContentSource {
    /// The bond's program coming back out of the sync engine (round-trip lane).
    DacContent(DacContentSource),
    /// The central CamillaDSP -> outputd ring (ADR-0100).
    ShmRing(ShmRingSource),
}

/// Outputd's `event=` and helper-thread prefix for shared code.
const EVENT_PREFIX: &str = "outputd";

fn main() -> Result<()> {
    jasper_daemon::init_logging(log::LevelFilter::Info);
    let config = match Config::from_env() {
        Ok(config) => config,
        Err(e) => {
            log::error!("event=outputd.config_invalid detail={e:#}");
            log::error!(
                "Error: invalid JASPER_OUTPUTD_* configuration (exit {EXIT_CONFIG}; \
                 the unit does not restart on config errors — fix the env and \
                 `systemctl restart jasper-outputd`)"
            );
            std::process::exit(EXIT_CONFIG);
        }
    };
    let once = std::env::args().any(|arg| arg == "--once");
    let shutdown = Arc::new(AtomicBool::new(false));
    flag::register(SIGTERM, Arc::clone(&shutdown)).context("registering SIGTERM handler")?;
    flag::register(SIGINT, Arc::clone(&shutdown)).context("registering SIGINT handler")?;

    let state = Arc::new(OutputdState::new(&config));
    state.latch_sched_policy(jasper_daemon::sched_policy_name());

    if let Some(socket_path) = &config.control_socket_path {
        spawn_state_server(
            PathBuf::from(socket_path),
            Arc::clone(&state),
            Arc::clone(&shutdown),
        )?;
    }

    // Spawned before `lock_memory` (see there).
    state
        .heartbeat()
        .spawn()
        .context("spawning outputd-heartbeat thread")?;
    jasper_daemon::lock_memory(EVENT_PREFIX);

    let result = match config.backend {
        BackendMode::Fake => run_fake(&config, &state, once, &shutdown),
        BackendMode::Alsa => run_alsa(&config, &state, once, &shutdown),
    };

    notify_best_effort(NotifyState::Stopping, "outputd.sd_notify_stopping_failed");
    // A config-class fault exits EX_CONFIG so the unit parks
    // (RestartPreventExitStatus=78) rather than reboot-looping: a restart cannot repair
    // it.
    if let Err(e) = &result {
        if let Some(exit_code) = runtime_error_exit_code(e) {
            log::error!("event=outputd.config_invalid_runtime detail={e:#}");
            std::process::exit(exit_code);
        }
    }
    result
}

/// Mark a failed ring attach as config-class, or leave it for a restart; the event name
/// says which.
///
/// * `InvalidInput` / `InvalidData`: the declaration is unusable or disagrees with the
///   writer's ring. Marked [`ConfigClassError`] -> exit 78 parks the unit, because a
///   restart re-reads the SAME env against the SAME ring.
/// * anything else (`WouldBlock`, `PermissionDenied`, `NotFound`, `StorageFull`, a bare
///   OS error) can clear without an edit, so `Restart=on-failure` tries again. `EBUSY`,
///   the SPSC guard refusing a ring a live foreign reader owns, lands here: the
///   incumbent may exit.
///
/// `lane` names WHICH ring.
fn classify_ring_attach_error(lane: &str, path: &str, e: io::Error) -> anyhow::Error {
    if jasper_ring::ring_open_error_is_config_class(&e) {
        log::error!("event=outputd.{lane}.config_error path={path} detail={e}");
        anyhow::Error::new(e).context(ConfigClassError)
    } else {
        log::warn!(
            "event=outputd.{lane}.attach_error path={path} kind={:?} detail={e}",
            e.kind()
        );
        anyhow::Error::new(e).context("attaching to an SHM content ring")
    }
}

/// A failed send must not mask the daemon's real error (`result` in `main`).
fn notify_best_effort(state: NotifyState<'_>, event: &str) {
    if let Err(e) = jasper_daemon::notify(state) {
        log::warn!("event={event} detail={e}");
    }
}

fn runtime_error_exit_code(error: &anyhow::Error) -> Option<i32> {
    if error.downcast_ref::<ConfigClassError>().is_some()
        || error
            .downcast_ref::<FinalSinkStartupConfigError>()
            .is_some()
    {
        Some(EXIT_CONFIG)
    } else {
        None
    }
}

/// The parked runtime when `jasper-audio-hardware-reconcile` recognizes no output DAC:
/// STATUS and the watchdog still see one period of progress per period.
fn run_fake(
    config: &Config,
    state: &OutputdState,
    once: bool,
    shutdown: &Arc<AtomicBool>,
) -> Result<()> {
    let period = period_duration(config.period_frames);
    notify_ready(config, state)?;

    let mut counters = IoCounters::default();
    for sequence in 0.. {
        if shutdown.load(Ordering::Relaxed) {
            break;
        }
        counters.dac_frames_written += u64::from(config.period_frames);
        state.mark_period(counters, sequence, 0);
        if once {
            log_once(counters.dac_frames_written, sequence, 0);
            break;
        }
        thread::sleep(period);
    }
    Ok(())
}

/// Read the DAC's `snd_pcm_delay`, publish it to STATUS, and return the frames the TTS
/// ledger drains against. On an unavailable delay it warns ONCE per process and falls
/// back to the negotiated DAC buffer.
///
/// Call it AFTER the period write: the value includes that write.
fn observe_dac_delay(sink: &AlsaBackend, state: &OutputdState, warned: &mut bool) -> u64 {
    match sink.dac_delay_frames() {
        Ok(frames) => {
            state.mark_dac_delay(frames);
            frames
        }
        Err(e) => {
            if !*warned {
                log::warn!("event=outputd.dac_delay_unavailable detail={e:#}");
                *warned = true;
            }
            sink.dac_negotiated.buffer_frames as u64
        }
    }
}

fn run_alsa(
    config: &Config,
    state: &Arc<OutputdState>,
    once: bool,
    shutdown: &Arc<AtomicBool>,
) -> Result<()> {
    let mut sink = AlsaBackend::new(config)?;
    // A missing AEC consumer must degrade that consumer, never stop the speaker from
    // reaching READY.
    let mut ref_outputs = ReferenceSideOutputs::new(config, shutdown, Arc::clone(state));
    state.set_negotiated(sink.content_negotiated, sink.dac_negotiated);
    // Readback-verified: `dac.format` now reports what is running, not the declaration.
    state.set_dac_format(sink.dac_format());
    state.set_dac_channels(sink.dac_negotiated.channels);
    // The published reference is always stereo (a wide lane folds to L == R).
    let content_channels = sink.content_channels() as usize;
    let content_period_samples = (config.period_frames as usize) * content_channels;
    let mut content_buf = vec![0 as ProgramSample; content_period_samples];
    let mut reference_buf =
        vec![0 as ProgramSample; (config.period_frames as usize) * (CHANNELS as usize)];
    // `Some` only when the round-trip marker is not armed, so a box on the other source
    // stages nothing under `mlockall`. See `classify_ring_attach_error` for the failure
    // split.
    let shm_ring = match config.shm_ring.as_ref() {
        Some(path) => {
            log::info!(
                "event=outputd.shm_ring.enabled path={} slots={} slot_frames={} channels={} format={} sample_rate={}",
                path,
                jasper_ring::RING_SLOTS,
                config.period_frames,
                config.content_channels,
                CONTENT_FORMAT.as_str(),
                config.sample_rate,
            );
            let src = ShmRingSource::new(
                path,
                config.period_frames,
                config.content_channels,
                CONTENT_FORMAT,
                jasper_ring::RING_SLOTS,
            )
            .map_err(|e| classify_ring_attach_error("shm_ring", path, e))?;
            Some(src)
        }
        None => None,
    };
    if let Some(src) = shm_ring.as_ref() {
        state.mark_shm_ring(src.metrics());
        state.mark_shm_ring_wire(src.wire_format(), src.channels());
    }
    // An armed lane is the sole content source (ADR-0220).
    let dac_content = match config.dac_content_ring.as_deref() {
        Some(path) => {
            log::info!(
                "event=outputd.dac_content.enabled transport=ring path={} channel={}",
                path,
                config.dac_content_channel.as_str(),
            );
            Some(
                DacContentSource::ring(
                    path,
                    config.dac_content_channel,
                    config.period_frames,
                    DAC_CONTENT_RING_SLOTS,
                )
                .map_err(|e| classify_ring_attach_error("dac_content", path, e))?,
            )
        }
        None => None,
    };
    // `Config::from_env` resolves exactly one upstream.
    let mut content = match (dac_content, shm_ring) {
        (Some(src), _) => ContentSource::DacContent(src),
        (None, Some(src)) => ContentSource::ShmRing(src),
        // Not expressible: an unarmed marker always carries the central ring.
        // Park-class rather than a panic, which would restart-loop into
        // StartLimitAction=reboot.
        (None, None) => {
            return Err(
                anyhow::anyhow!("PARKED: no content upstream").context(FinalSinkStartupConfigError)
            )
        }
    };
    let on_dac_content = matches!(content, ContentSource::DacContent(_));

    // Bonded-member TTS: constructed ONLY when the reconciler set the socket env. Voice
    // mixes at the FINAL output stage: downstream of the round trip, upstream of the
    // reference publish. The assistant-reference writer stays alive for the run so its
    // channel sender (inside OutputCore) has a live receiver.
    let mut _assistant_reference_writer: Option<thread::JoinHandle<()>> = None;
    let mut tts: Option<(OutputCore, TtsBridge)> = if let Some(path) = &config.tts_socket_path {
        let (tx, rx, flush_tx, flush_rx, metrics, epoch) = tts_channels(MAX_PENDING_FRAMES);
        spawn_tts_server(PathBuf::from(path), tx, flush_tx, epoch, metrics.clone())?;
        state.set_tts(path.clone(), metrics.clone());
        log::info!(
            "event=outputd.tts.enabled socket={} budget_frames={} program_duck_db={}",
            path,
            MAX_PENDING_FRAMES,
            config.tts_program_duck_db,
        );
        let mut core = OutputCore::new(config.period_frames, AssistantLoudnessConfig::default());
        core.set_loudness_sink(Arc::clone(&metrics.loudness));
        // Best-effort: a writer failure means no learning and never blocks final
        // output.
        let reference =
            assistant_reference::load(std::path::Path::new(ASSISTANT_REFERENCE_PATH), EVENT_PREFIX);
        core.set_held_assistant_reference(reference);
        match assistant_reference::spawn_writer(
            PathBuf::from(ASSISTANT_REFERENCE_PATH),
            reference,
            EVENT_PREFIX,
        ) {
            Ok((reference_tx, handle)) => {
                core.set_assistant_reference_sink(reference_tx);
                _assistant_reference_writer = Some(handle);
            }
            Err(e) => log::warn!(
                "event=outputd.assistant_reference.writer_unavailable path={ASSISTANT_REFERENCE_PATH} detail={e}"
            ),
        }
        let bridge = TtsBridge::new(rx, flush_rx, metrics, config.tts_program_duck_db);
        Some((core, bridge))
    } else {
        None
    };
    // Pair-balance trim on the round-trip path, starved periods included so a
    // starvation transition has no level jump. <= 0 dB is enforced at config/control
    // parse.
    let zero_period = vec![0 as ProgramSample; content_period_samples];
    let dac_negotiated = sink.dac_negotiated;
    let mut content_fill = ContentFill::new(
        if on_dac_content {
            "dac_content"
        } else {
            "shm_ring"
        },
        dac_negotiated,
    );
    let prime_periods = prime_periods(dac_negotiated.buffer_frames, dac_negotiated.period_frames);
    for _ in 0..prime_periods {
        sink.write_dac_period(&zero_period)
            .context("priming outputd DAC with silence")?;
    }
    sink.start_dac()?;
    log::info!(
        "event=outputd.alsa.primed prime_periods={} buffer_frames={} period_frames={}",
        prime_periods,
        dac_negotiated.buffer_frames,
        dac_negotiated.period_frames,
    );
    notify_ready(config, state)?;

    let mut dac_delay_warning_logged = false;
    let mut reference_sequence = 0u64;

    while !shutdown.load(Ordering::Relaxed) {
        let period_clipped_samples: u32;
        // Both arms publish their counters BEFORE the fatal-fault `?`, so `/state`'s
        // last sample stays honest.
        let period_served = match &mut content {
            ContentSource::DacContent(src) => {
                let filled = src.fill_period(&mut content_buf);
                let metrics = src.metrics();
                state.mark_dac_content(metrics);
                filled?;
                metrics.serving_fifo
            }
            // Never blocks; a ring fault degrades to silence + counters. The `?` is the
            // staging-length contract.
            ContentSource::ShmRing(src) => {
                let read = src.read_period(&mut content_buf);
                state.mark_shm_ring(src.metrics());
                read? > 0
            }
        };
        match content_fill.observe(period_served) {
            Some(ContentFillEdge::Deaf) => log::warn!(
                "event=outputd.content.deaf source={} threshold_periods={} \
                 action=emit_silence",
                content_fill.source(),
                content_fill.deaf_threshold_periods(),
            ),
            Some(ContentFillEdge::Recovered { empty_periods }) => log::info!(
                "event=outputd.content.recovered source={} empty_periods={}",
                content_fill.source(),
                empty_periods,
            ),
            None => {}
        }
        state.mark_content_fill(
            content_fill.consecutive_empty_periods(),
            content_fill.deaf(),
        );
        let trim = if on_dac_content {
            state.dac_content_trim_gain()
        } else {
            1.0
        };
        if trim < 1.0 {
            // Before duck/mix/publish: the AEC reference must equal the final DAC
            // content.
            apply_linear_gain(&mut content_buf, f64::from(trim));
        }
        if let Some((core, bridge)) = tts.as_mut() {
            // Duck the CONTENT before the mix so the reference carries the ducked
            // program too.
            bridge.drain(core);
            for frame in content_buf.chunks_exact_mut(CHANNELS as usize) {
                let gain = bridge.next_duck_gain();
                if gain < 1.0 {
                    apply_linear_gain(frame, f64::from(gain));
                }
            }
            core.prepare_period_with_content(&content_buf);
            sink.write_dac_period(core.output_period())?;
            let dac_delay_frames = observe_dac_delay(&sink, state, &mut dac_delay_warning_logged);
            // The ledger drains against ACTUAL DAC progress.
            let report = core.commit_prepared_period_with_dac_delay(dac_delay_frames);
            reference_sequence = report.reference_sequence;
            // No fold: `config.rs` refuses a TTS socket on anything but a full-range
            // stereo sink, so this period is already two channels.
            ref_outputs.publish(core.output_period(), reference_sequence);
            period_clipped_samples = report.clipped_samples;
            state.mark_period(sink.counters(), reference_sequence, report.clipped_samples);
        } else {
            sink.write_dac_period(&content_buf)?;
            observe_dac_delay(&sink, state, &mut dac_delay_warning_logged);
            // The passthrough never clips, so a full-scale sample means CamillaDSP hit
            // the ceiling upstream.
            let clipped = count_full_scale_samples(&content_buf);
            let next_reference_sequence = reference_sequence.saturating_add(1);
            if content_channels == CHANNELS as usize {
                // Byte-identical stereo path: the content IS the reference.
                ref_outputs.publish(&content_buf, next_reference_sequence);
            } else {
                // Wide sink: fold the driven lanes to the stereo reference.
                fold_reference(&content_buf, content_channels, &mut reference_buf);
                ref_outputs.publish(&reference_buf, next_reference_sequence);
            }
            reference_sequence = next_reference_sequence;
            period_clipped_samples = clipped;
            state.mark_period(sink.counters(), reference_sequence, clipped);
        }
        if once {
            log_once(
                sink.counters().dac_frames_written,
                reference_sequence,
                period_clipped_samples,
            );
            return Ok(());
        }
    }
    Ok(())
}

/// Fold an N-channel content period into the published stereo reference (L == R) as a
/// 1/N mono sum of all lanes. Both AEC consumers collapse the reference to mono, so a
/// mono fold loses nothing.
///
/// 1/N, NOT 1/sqrt(N): N correlated full-scale lanes sum to N x full-scale, and a
/// clipped reference is a nonlinearity the linear AEC cannot model. The accumulator is
/// **i64** because that sum overflows i32 for every N >= 2.
fn fold_reference(
    content_nch: &[ProgramSample],
    channels: usize,
    out_stereo: &mut [ProgramSample],
) {
    // PANIC-AUDITED: channels is the daemon's fixed content-channel config at the only call site
    debug_assert!(channels >= 1);
    // PANIC-AUDITED: the daemon's own content pipeline always emits whole frames
    debug_assert_eq!(content_nch.len() % channels, 0);
    // PANIC-AUDITED: out_stereo is allocated by the same caller from that same fixed geometry
    debug_assert_eq!(
        out_stereo.len(),
        (content_nch.len() / channels) * (CHANNELS as usize)
    );
    for (frame, out) in content_nch
        .chunks_exact(channels)
        .zip(out_stereo.chunks_exact_mut(CHANNELS as usize))
    {
        let sum: i64 = frame.iter().map(|&s| s as i64).sum();
        let mono = (sum / (channels as i64)) as ProgramSample;
        out[0] = mono;
        out[1] = mono;
    }
}

/// One S16 LSB at the program spine's scale.
const SPINE_S16_LSB: ProgramSample = 1 << 16;

/// Count samples at digital full-scale in a written period; ~0 on a healthy config.
///
/// "Full scale" is a band one S16 LSB wide at each rail, NOT equality with the i32
/// rails: a widened S16 full-scale sample (the bonded return ring) is `0x7FFF_0000`,
/// one S16 LSB BELOW `i32::MAX`.
fn count_full_scale_samples(samples: &[ProgramSample]) -> u32 {
    samples
        .iter()
        .filter(|&&s| {
            s >= ProgramSample::MAX - (SPINE_S16_LSB - 1)
                || s <= ProgramSample::MIN + (SPINE_S16_LSB - 1)
        })
        .count() as u32
}

/// In-place linear attenuation for the program duck and the pair-balance trim (gain <=
/// 1.0).
///
/// **f64, not f32:** an f32 mantissa is 24 bits, so `sample as f32` drops the bottom
/// bits of an i32 sample before the multiply.
fn apply_linear_gain(samples: &mut [ProgramSample], gain: f64) {
    for s in samples.iter_mut() {
        *s = ((*s as f64) * gain)
            .round()
            .clamp(ProgramSample::MIN as f64, ProgramSample::MAX as f64)
            as ProgramSample;
    }
}

fn notify_ready(config: &Config, state: &OutputdState) -> Result<()> {
    jasper_daemon::notify(NotifyState::Ready).context("notifying systemd READY=1")?;
    log::info!(
        "event=outputd.ready backend={} period_frames={} sched_policy={}",
        config.backend.as_str(),
        config.period_frames,
        state.sched_policy(),
    );
    Ok(())
}

fn log_once(frames_written: u64, reference_sequence: u64, clipped_samples: u32) {
    log::info!(
        "event=outputd.once frames_written={frames_written} \
         reference_sequence={reference_sequence} clipped_samples={clipped_samples}"
    );
}

fn spawn_state_server(
    path: PathBuf,
    state: Arc<OutputdState>,
    shutdown: Arc<AtomicBool>,
) -> Result<()> {
    let server = StateServer::bind(path, state)?;
    jasper_daemon::spawn_helper("outputd-state".into(), move || {
        if let Err(e) = server.run(&shutdown) {
            log::error!("event=outputd.state_server.failed detail={e:#}");
        }
    })
    .context("spawning outputd state thread")?;
    Ok(())
}

fn period_duration(period_frames: u32) -> Duration {
    Duration::from_nanos((period_frames as u64) * 1_000_000_000u64 / (SAMPLE_RATE as u64))
}

#[cfg(test)]
mod tests {
    use super::*;
    use jasper_outputd::types::SampleFormat;
    use std::time::{SystemTime, UNIX_EPOCH};

    #[test]
    fn final_sink_startup_fault_uses_configuration_exit() {
        let error =
            anyhow::anyhow!("synthetic sink open failure").context(FinalSinkStartupConfigError);

        assert_eq!(runtime_error_exit_code(&error), Some(EXIT_CONFIG));
        assert_eq!(
            runtime_error_exit_code(&anyhow::anyhow!("transient runtime fault")),
            None
        );
    }

    /// A writer and this reader can disagree on format or channels, which no
    /// slot/period check would notice. Exit 78 is what `RestartPreventExitStatus=78`
    /// turns into a park.
    #[test]
    fn a_ring_wire_mismatch_classifies_as_a_config_fault_not_a_restart() {
        use jasper_ring::{Geometry, TestRingWriter, SAMPLE_FORMAT_S16LE};

        let nonce = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let dir = std::env::temp_dir().join(format!(
            "jasper-outputd-ring-wire-{}-{nonce}",
            std::process::id()
        ));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("content.ring").to_string_lossy().into_owned();

        let _writer = TestRingWriter::create_or_attach(
            &path,
            Geometry {
                rate: jasper_pcm::SAMPLE_RATE,
                channels: 2,
                sample_format: SAMPLE_FORMAT_S16LE,
                period_frames: 128,
                n_slots: 2,
            },
        )
        .unwrap();
        let io_error = match ShmRingSource::new(&path, 128, 2, SampleFormat::S32Le, 2) {
            Ok(_) => panic!("an S32 declaration must not attach to an S16 ring"),
            Err(e) => e,
        };
        assert_eq!(io_error.kind(), io::ErrorKind::InvalidData);
        let error = classify_ring_attach_error("shm_ring", &path, io_error);

        assert_eq!(runtime_error_exit_code(&error), Some(EXIT_CONFIG));

        let _ = std::fs::remove_file(&path);
        let _ = std::fs::remove_dir(&dir);
    }

    /// `WouldBlock` is a ring the peer has not finished creating and `PermissionDenied`
    /// a `/dev/shm` mode that a tmpfiles pass repairs: a restart re-attaches. They must
    /// also not log `config_error`, which reads as a park.
    #[test]
    fn a_recoverable_attach_failure_restarts_rather_than_parking() {
        for kind in [
            io::ErrorKind::WouldBlock,
            io::ErrorKind::PermissionDenied,
            io::ErrorKind::StorageFull,
        ] {
            let error = classify_ring_attach_error(
                "shm_ring",
                "/dev/shm/jts-ring/content.ring",
                io::Error::new(kind, "synthetic attach failure"),
            );
            assert_eq!(
                runtime_error_exit_code(&error),
                None,
                "{kind:?} must not park the unit"
            );
        }

        // A bare errno with NO mapped `ErrorKind` (EIO).
        let raw = classify_ring_attach_error(
            "shm_ring",
            "/dev/shm/jts-ring/content.ring",
            io::Error::from_raw_os_error(5),
        );
        assert_eq!(runtime_error_exit_code(&raw), None);

        // The config-class kinds still do.
        for kind in [io::ErrorKind::InvalidInput, io::ErrorKind::InvalidData] {
            let error = classify_ring_attach_error(
                "shm_ring",
                "/dev/shm/jts-ring/content.ring",
                io::Error::new(kind, "synthetic declaration fault"),
            );
            assert_eq!(
                runtime_error_exit_code(&error),
                Some(EXIT_CONFIG),
                "{kind:?} must park the unit"
            );
        }
    }

    /// One S16 sample at the program spine's scale.
    fn w(sample: i16) -> ProgramSample {
        jasper_pcm::widen_i16_to_i32(sample)
    }

    fn wv(samples: &[i16]) -> Vec<ProgramSample> {
        samples.iter().copied().map(w).collect()
    }

    #[test]
    fn fold_reference_sums_lanes_to_mono_clip_proof() {
        // 8-channel content -> stereo reference: mono = sum/8, L == R.
        let mut out = vec![0 as ProgramSample; 2 * 2]; // 2 frames, stereo
        fold_reference(
            &wv(&[
                800, 1600, 2400, 3200, 4000, 4800, 5600, 6400, // sum 28800 / 8 = 3600
                -800, -1600, -2400, -3200, -4000, -4800, -5600, -6400, // -3600
            ]),
            8,
            &mut out,
        );
        assert_eq!(out, wv(&[3600, 3600, -3600, -3600]));
    }

    #[test]
    fn fold_reference_one_over_n_cannot_clip_at_full_scale() {
        // N full-scale lanes sum to N x, which an i32 accumulator would wrap.
        for channels in [2usize, 4, 8] {
            let mut content = vec![ProgramSample::MAX; channels];
            let mut out = vec![0 as ProgramSample; 2];
            fold_reference(&content, channels, &mut out);
            assert_eq!(
                out,
                vec![ProgramSample::MAX, ProgramSample::MAX],
                "max width {channels}"
            );

            content.fill(ProgramSample::MIN);
            fold_reference(&content, channels, &mut out);
            assert_eq!(
                out,
                vec![ProgramSample::MIN, ProgramSample::MIN],
                "min width {channels}"
            );
        }
    }

    #[test]
    fn count_full_scale_samples_counts_saturation_only() {
        assert_eq!(
            count_full_scale_samples(&wv(&[0, 100, -100, 32766, -32767])),
            0
        );
        assert_eq!(
            count_full_scale_samples(&wv(&[i16::MAX, 5, i16::MIN, i16::MAX, -3])),
            3
        );
        assert_eq!(count_full_scale_samples(&[]), 0);
    }

    #[test]
    fn count_full_scale_samples_sees_both_the_widened_s16_and_native_s32_rails() {
        // A widened S16 full-scale sample is one S16 LSB BELOW `i32::MAX`.
        assert_ne!(w(i16::MAX), ProgramSample::MAX, "the trap must be real");
        assert_eq!(count_full_scale_samples(&[w(i16::MAX)]), 1);
        assert_eq!(count_full_scale_samples(&[w(i16::MIN)]), 1);
        // A native S32 lane's own rails count too.
        assert_eq!(count_full_scale_samples(&[ProgramSample::MAX]), 1);
        assert_eq!(count_full_scale_samples(&[ProgramSample::MIN]), 1);

        // The band is TIGHT: the nearest non-clipping S16 value, widened, must not be
        // counted.
        assert_eq!(count_full_scale_samples(&[w(i16::MAX - 1)]), 0);
        assert_eq!(count_full_scale_samples(&[w(i16::MIN + 1)]), 0);
        // The band edges themselves, exactly: symmetric, one S16 LSB wide.
        assert_eq!(count_full_scale_samples(&[ProgramSample::MAX - 65_535]), 1);
        assert_eq!(count_full_scale_samples(&[ProgramSample::MAX - 65_536]), 0);
        assert_eq!(count_full_scale_samples(&[ProgramSample::MIN + 65_535]), 1);
        assert_eq!(count_full_scale_samples(&[ProgramSample::MIN + 65_536]), 0);
    }

    #[test]
    fn the_program_duck_gain_carries_the_low_bits_f32_would_have_dropped() {
        // At unity it must be the exact identity even near full scale, which an f32
        // product cannot be.
        let mut samples = [ProgramSample::MAX - 3, ProgramSample::MIN + 3, 12_345, 0];
        let before = samples;
        apply_linear_gain(&mut samples, 1.0);
        assert_eq!(samples, before, "unity duck must be the identity");
        // Show f32 would have failed it, so the guard is not vacuous.
        let via_f32 = ((before[0] as f32) * 1.0f32).round() as i64;
        assert_ne!(via_f32, i64::from(before[0]));

        // A real duck attenuates and stays in range.
        let mut samples = [ProgramSample::MAX, ProgramSample::MIN];
        apply_linear_gain(&mut samples, 0.5);
        assert_eq!(samples[0], (ProgramSample::MAX as f64 * 0.5).round() as i32);
        assert_eq!(samples[1], (ProgramSample::MIN as f64 * 0.5).round() as i32);
    }
}
