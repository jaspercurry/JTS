// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

//! jasper-fanin: JTS renderer fan-in daemon.
//!
//! Reads the per-renderer snd-aloop capture lanes, plus the USB gadget capture when the
//! direct lane is armed, sums them, and publishes the result to CamillaDSP over Ring A,
//! the SPSC shared-memory ring that is this daemon's only transport toward the DSP
//! (ADR-0100). No ALSA playback PCM is opened; the ring publish paces the loop.

mod config;
mod lane_clock;
mod lane_resampler;
mod mixer;
mod output_clock;
mod playout;
mod source_notify;
mod state;
mod tts;
mod usb_clock;

use std::path::PathBuf;
use std::sync::atomic::AtomicBool;
use std::sync::Arc;

use anyhow::{Context, Result};
use jasper_daemon::{Heartbeat, NotifyState};
use jasper_tts_protocol::assistant_reference;
use jasper_tts_protocol::flush::MAX_PENDING_FRAMES;
use jasper_tts_protocol::loudness::AssistantLoudnessConfig;
use log::{error, info, warn};

use crate::config::{
    Config, ASSISTANT_REFERENCE_PATH, INPUT_LANES, TTS_CUE_DUCK_DB, TTS_SOCKET_PATH,
};
use crate::mixer::Mixer;
use crate::state::{StateServer, StateServerConfig};
use crate::tts::{spawn_tts_server, tts_channels, TtsInput};

pub(crate) use jasper_daemon::{ConfigClassError, EXIT_CONFIG};

pub(crate) const EVENT_PREFIX: &str = "fanin";

/// [`EXIT_CONFIG`] when `error` carries the [`ConfigClassError`] marker ANYWHERE in its
/// context chain.
fn config_class_exit_code(error: &anyhow::Error) -> Option<i32> {
    if error.downcast_ref::<ConfigClassError>().is_some() {
        Some(EXIT_CONFIG)
    } else {
        None
    }
}

/// Every other failure returns, and keeps the ordinary `Restart=on-failure` path.
fn park_on_config_class(error: &anyhow::Error) {
    if let Some(code) = config_class_exit_code(error) {
        // Both remediations are named: a stale ring file on tmpfs is not a config value
        // anyone can edit.
        error!(
            "event=fanin.config_park exit={} detail={:#} — the unit does not \
             restart on config errors (RestartPreventExitStatus=78). If the \
             detail names an env value, fix it and `systemctl \
             restart jasper-fanin`. If it names a ring header or geometry \
             MISMATCH, the ring file on disk was built against a different \
             geometry: `rm /dev/shm/jts-ring/program.ring` (or reboot — \
             /dev/shm is tmpfs), then restart",
            code, error,
        );
        std::process::exit(code);
    }
}

fn main() -> Result<()> {
    let result = run();
    // EX_CONFIG parks the unit instead of climbing the restart burst into
    // StartLimitAction=reboot.
    if let Err(e) = &result {
        park_on_config_class(e);
    }
    result
}

fn run() -> Result<()> {
    // `debug` surfaces the direct lane's per-retry open failures; anything unparsable
    // keeps the default `info`.
    jasper_daemon::init_logging(
        std::env::var("JASPER_FANIN_LOG_LEVEL")
            .ok()
            .and_then(|raw| raw.trim().parse().ok())
            .unwrap_or(log::LevelFilter::Info),
    );

    info!("event=fanin.boot version={}", env!("CARGO_PKG_VERSION"));

    let config = Config::from_env()?;
    info!(
        "event=fanin.config_loaded inputs={} sample_rate={} period_frames={} input_buffer_frames={}",
        INPUT_LANES.len(),
        config.sample_rate,
        config.period_frames,
        config.input_buffer_frames,
    );

    // Helper threads are spawned BEFORE mlockall: thread creation mmaps a stack,
    // and with MCL_FUTURE active that locked mmap fails with EAGAIN when RLIMIT_MEMLOCK
    // is below the stack size. The unit sets LimitMEMLOCK=infinity; a local run has the
    // default ulimit.
    let heartbeat = Arc::new(Heartbeat::new(EVENT_PREFIX));
    heartbeat
        .spawn()
        .context("spawning fanin-heartbeat thread")?;

    let shutdown = Arc::new(AtomicBool::new(false));
    install_signal_handlers(&shutdown)?;

    let assistant_reference =
        assistant_reference::load(std::path::Path::new(ASSISTANT_REFERENCE_PATH), EVENT_PREFIX);
    let (assistant_reference_tx, assistant_reference_writer) =
        match assistant_reference::spawn_writer(
            PathBuf::from(ASSISTANT_REFERENCE_PATH),
            assistant_reference,
            EVENT_PREFIX,
        ) {
            Ok((tx, handle)) => (Some(tx), Some(handle)),
            Err(error) => {
                warn!(
                    "event=fanin.assistant_reference.writer_unavailable path={} detail={}",
                    ASSISTANT_REFERENCE_PATH, error
                );
                (None, None)
            }
        };
    let (tts_tx, tts_rx, tts_flush_tx, tts_flush_rx, tts_metrics, epoch) =
        tts_channels(MAX_PENDING_FRAMES);
    spawn_tts_server(
        PathBuf::from(TTS_SOCKET_PATH),
        tts_tx,
        tts_flush_tx,
        epoch,
        tts_metrics.clone(),
    )?;
    let tts_input = TtsInput {
        rx: tts_rx,
        flush_rx: tts_flush_rx,
        metrics: tts_metrics.clone(),
        max_pending_frames: MAX_PENDING_FRAMES,
        program_duck_db: config.tts_program_duck_db,
        cue_duck_db: TTS_CUE_DUCK_DB,
        assistant_loudness: AssistantLoudnessConfig::default(),
        assistant_reference,
        assistant_reference_tx,
    };

    let mut mixer = Mixer::new(&config, tts_input).context("opening ALSA PCMs")?;
    info!(
        "event=fanin.mixer.ready inputs_opened={} (of {} configured)",
        mixer.input_count(),
        INPUT_LANES.len(),
    );
    let source_notify_signals = mixer.source_notify_signals();

    // Sends edge-only hints; mux owns policy and patrol recovery.
    let source_notify_thread = source_notify_signals
        .map(|signals| {
            let mux_socket = PathBuf::from("/run/jasper-mux/control.sock");
            let notify_shutdown = Arc::clone(&shutdown);
            jasper_daemon::spawn_helper("fanin-source-notify".into(), move || {
                crate::source_notify::run(signals, &mux_socket, notify_shutdown);
            })
            .context("spawning fanin-source-notify thread")
        })
        .transpose()?;

    // The process that owns the direct gadget capture also owns its pitch control, so
    // `enabled` + direct-off is inert and never opens the ctl.
    let host_clock_enabled_effective = config.host_clock_servo_armed();
    if config.host_clock_enabled && !host_clock_enabled_effective {
        warn!("event=fanin.host_clock.noop reason=usb_direct_off");
    }
    let host_clock_signals = mixer.host_clock_signals();
    // The `armed` line below reports the held target at arm time, before any cushion
    // decay.
    let host_clock_setpoint = host_clock_signals
        .as_ref()
        .map(|s| {
            s.resampler
                .held_target_frames
                .load(std::sync::atomic::Ordering::Relaxed)
        })
        .unwrap_or_else(|| {
            u64::from(config.input_resampler_target_frames)
                + u64::from(config.input_resampler_warmup_cushion_frames)
        });
    let host_clock_config = crate::usb_clock::build_config(host_clock_enabled_effective);
    let host_clock_fragment = Arc::new(std::sync::Mutex::new(crate::usb_clock::initial_fragment(
        host_clock_config,
    )));
    // `enabled` without signals means the resampler construction failed: no thread.
    let host_clock_thread = match (host_clock_enabled_effective, host_clock_signals) {
        (true, Some(signals)) => {
            // The `AlsaPitchCtl` handle is `!Send`, so it must be opened inside the
            // thread.
            let ctl_card =
                crate::usb_clock::servo::ctl_card_from_capture(&config.usb_direct_device);
            let hc_fragment = Arc::clone(&host_clock_fragment);
            let hc_shutdown = Arc::clone(&shutdown);
            info!(
                "event=fanin.host_clock.armed probe_ppm={} correction_probe_secs={} setpoint_frames={}",
                crate::usb_clock::PROBE_PPM,
                crate::usb_clock::servo::CORRECTION_PROBE_STEP_SECS,
                host_clock_setpoint,
            );
            Some(
                jasper_daemon::spawn_helper("fanin-host-clock".into(), move || {
                    crate::usb_clock::run_host_clock_thread(
                        host_clock_config,
                        signals,
                        ctl_card,
                        hc_fragment,
                        hc_shutdown,
                    );
                })
                .context("spawning fanin-host-clock thread")?,
            )
        }
        (true, None) => {
            warn!("event=fanin.host_clock.noop reason=no_direct_resampler");
            // The fragment was seeded from the enabled config and no thread will update
            // it, so `/state.fanin.host_clock.enabled` would read `true` forever.
            let disabled = crate::usb_clock::build_config(false);
            *host_clock_fragment
                .lock()
                .unwrap_or_else(|p| p.into_inner()) = crate::usb_clock::initial_fragment(disabled);
            None
        }
        (false, _) => None,
    };

    // The unit asks for SCHED_FIFO process-wide; a box that lost RT scheduling says so
    // in STATUS instead of only in its xrun rate.
    let sched_policy = jasper_daemon::sched_policy_name();
    info!("event=fanin.sched_policy policy={sched_policy}");
    let state_server = StateServer::new(
        &mixer,
        Arc::clone(&heartbeat),
        StateServerConfig {
            socket_path: PathBuf::from(&config.control_socket_path),
            sample_rate: config.sample_rate,
            period_frames: config.period_frames,
            input_buffer_frames: config.input_buffer_frames,
            tts_metrics: Some(tts_metrics),
            host_clock_fragment: Arc::clone(&host_clock_fragment),
            sched_policy,
        },
    );
    let output_clock_thread = output_clock::spawn(
        mixer.ring_observability(),
        mixer.steered_lanes(),
        Arc::clone(&shutdown),
    )
    .context("spawning output clock watcher")?;
    let state_server_shutdown = Arc::clone(&shutdown);
    let state_thread = jasper_daemon::spawn_helper("fanin-state-server".into(), move || {
        if let Err(e) = state_server.run(&state_server_shutdown) {
            error!("event=fanin.state_server.failed detail={:#}", e);
        }
    })
    .context("spawning state-server thread")?;

    // READY=1 only once the ring and the STATUS endpoint are up: earlier lets dependent
    // units race a daemon that cannot yet mix.
    match jasper_daemon::notify(NotifyState::Ready) {
        Ok(()) => info!("event=fanin.sd_notify_ready_sent"),
        Err(e) => warn!("event=fanin.sd_notify_ready_failed detail={}", e),
    }

    jasper_daemon::lock_memory(EVENT_PREFIX);

    let result = mixer.run(&shutdown, &heartbeat);
    // A structural failure returns without the signal handler having set the flag, and
    // every helper loops on it: without this the joins wait out the systemd watchdog.
    shutdown.store(true, std::sync::atomic::Ordering::Relaxed);

    // Dropping the mixer ends the assistant-reference writer's loop. A helper that hangs
    // here meets the unit's TimeoutStopSec=5s.
    drop(mixer);
    if let Some(handle) = assistant_reference_writer {
        let _ = handle.join();
    }
    let _ = state_thread.join();
    let _ = output_clock_thread.join();
    if let Some(handle) = source_notify_thread {
        let _ = handle.join();
    }
    // Last: its loop forces a neutral pitch write on the way out, so the host is
    // un-slaved by the time we return.
    if let Some(handle) = host_clock_thread {
        let _ = handle.join();
    }

    match &result {
        Ok(_) => {
            info!("event=fanin.shutdown reason=signal graceful=true");
        }
        Err(e) => {
            error!("event=fanin.shutdown reason=error detail={:#}", e);
        }
    }
    if let Err(e) = jasper_daemon::notify(NotifyState::Stopping) {
        warn!("event=fanin.sd_notify_stopping_failed detail={}", e);
    }
    result
}

fn install_signal_handlers(shutdown: &Arc<AtomicBool>) -> Result<()> {
    use signal_hook::consts::{SIGINT, SIGTERM};
    use signal_hook::flag;
    flag::register(SIGTERM, Arc::clone(shutdown))?;
    flag::register(SIGINT, Arc::clone(shutdown))?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    use crate::mixer::ring_output::ring_open_error;

    /// `Mixer::new`'s ring error is wrapped twice on the way out, so a downcast that
    /// only inspected the outermost error would restart-loop into a reboot instead of
    /// parking.
    #[test]
    fn config_class_marker_survives_the_real_context_depth() {
        let error = anyhow::Error::new(std::io::Error::new(
            std::io::ErrorKind::InvalidData,
            "ring geometry mismatch: sample_format 2 != 1",
        ))
        .context(ConfigClassError)
        .context("opening fan-in→camilla SHM ring /dev/shm/jts-ring/program.ring")
        .context("opening ALSA PCMs");
        assert_eq!(config_class_exit_code(&error), Some(EXIT_CONFIG));
    }

    /// The transient hardware faults `Restart=on-failure` exists to ride out must NOT
    /// park the unit.
    #[test]
    fn ordinary_startup_errors_keep_the_restart_path() {
        let error = anyhow::Error::new(std::io::Error::new(
            std::io::ErrorKind::NotFound,
            "No such file or directory (os error 2)",
        ))
        .context("opening ALSA PCMs");
        assert_eq!(config_class_exit_code(&error), None);
    }

    /// Drive the REAL ring-open classifier over the `io::ErrorKind`s
    /// `RingWriter::create_or_attach` can return. Parking on a fault that clears itself
    /// (a `.open.lock` still held by the outgoing daemon, a tmpfs directory whose mode
    /// systemd-tmpfiles has not applied yet) is a silent outage that a restart would
    /// have recovered in 5 s.
    #[test]
    fn only_config_class_ring_open_errors_park_the_unit() {
        // PARK: no restart can repair either of these.
        for (kind, detail) in [
            // A ring file created against a different geometry.
            (
                std::io::ErrorKind::InvalidData,
                "ring header sample_format mismatch: file has 2, expected 1",
            ),
            // The geometry fan-in built from its own env is invalid.
            (
                std::io::ErrorKind::InvalidInput,
                "ring n_slots 1 out of range 2..=64",
            ),
        ] {
            let error = ring_open_error(
                "/dev/shm/jts-ring/program.ring",
                std::io::Error::new(kind, detail),
            );
            assert_eq!(
                config_class_exit_code(&error),
                Some(EXIT_CONFIG),
                "{kind:?} is config-class and must park the unit at exit 78"
            );
        }

        // RESTART: transient.
        for (kind, detail) in [
            (
                std::io::ErrorKind::WouldBlock,
                "another process holds the ring open lock",
            ),
            (
                std::io::ErrorKind::PermissionDenied,
                "Permission denied (os error 13)",
            ),
            (std::io::ErrorKind::StorageFull, "No space left on device"),
            (std::io::ErrorKind::OutOfMemory, "Cannot allocate memory"),
            (std::io::ErrorKind::AlreadyExists, "File exists"),
        ] {
            let error = ring_open_error(
                "/dev/shm/jts-ring/program.ring",
                std::io::Error::new(kind, detail),
            );
            assert_eq!(
                config_class_exit_code(&error),
                None,
                "{kind:?} is transient and must keep Restart=on-failure, not park"
            );
        }
    }
}
