// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

//! The daemon skeleton `jasper-fanin` and `jasper-outputd` share: the STATUS helpers
//! ([`json`]), the journal logger ([`init_logging`]), the progress-gated watchdog
//! ([`Heartbeat`]), the gauges the audio thread publishes ([`GaugeCell`]), the local
//! control socket they answer on ([`uds`]), the systemd notify seam, the config-class
//! park contract, and how a helper thread is spawned.
//! Audio-free and ALSA-free.

use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Mutex, PoisonError};
use std::thread::JoinHandle;
use std::time::Duration;

mod heartbeat;
mod journal;
pub mod json;
pub mod uds;

pub use heartbeat::Heartbeat;
pub use journal::init_logging;
pub use sd_notify::NotifyState;

/// Stack bytes for every helper thread in a JTS audio daemon.
/// `mlockall(MCL_CURRENT|MCL_FUTURE)` populates and pins a thread's WHOLE
/// stack, so Rust's 2 MiB default costs 2 MiB of unswappable RAM per thread;
/// each daemon's audio loop runs on `main`, not on a helper.
pub const HELPER_STACK_BYTES: usize = 512 * 1024;

/// Spawn a non-audio helper thread that runs its body at the normal
/// (`SCHED_OTHER`) policy. The units start each daemon `SCHED_FIFO` and a new
/// thread inherits its creator's policy, but only the audio threads need it.
/// Audio threads only `try_lock` a lock a helper shares, except the std `mpsc`
/// waker mutex (channel hand-offs), which can still wait briefly. A failed lower
/// logs once per process.
pub fn spawn_helper<F, T>(name: String, body: F) -> std::io::Result<JoinHandle<T>>
where
    F: FnOnce() -> T + Send + 'static,
    T: Send + 'static,
{
    std::thread::Builder::new()
        .name(name)
        .stack_size(HELPER_STACK_BYTES)
        .spawn(move || {
            if let Err(error) = lower_to_normal_policy() {
                if !LOWER_FAILURE_LOGGED.swap(true, Ordering::Relaxed) {
                    log::warn!(
                        "event=helper_thread.sched_other_failed thread={} errno={} detail={error}",
                        std::thread::current().name().unwrap_or("?"),
                        error.raw_os_error().unwrap_or(0),
                    );
                }
            }
            body()
        })
}

static LOWER_FAILURE_LOGGED: AtomicBool = AtomicBool::new(false);

#[cfg(target_os = "linux")]
fn lower_to_normal_policy() -> std::io::Result<()> {
    let param = libc::sched_param { sched_priority: 0 };
    // SAFETY: sets the calling thread's own policy; `param` outlives the call.
    let rc =
        unsafe { libc::pthread_setschedparam(libc::pthread_self(), libc::SCHED_OTHER, &param) };
    match rc {
        0 => Ok(()),
        errno => Err(std::io::Error::from_raw_os_error(errno)),
    }
}

/// The daemons run on Linux only; elsewhere (laptop `cargo test`) there is no
/// real-time policy to drop.
#[cfg(not(target_os = "linux"))]
fn lower_to_normal_policy() -> std::io::Result<()> {
    Ok(())
}

/// A gauge block the audio thread publishes once per period. It only ever
/// `try_lock`s: a publish that meets a STATUS read is dropped, and the next
/// period carries the same cumulative counters.
#[derive(Debug, Default)]
pub struct GaugeCell<T>(Mutex<T>);

impl<T: Copy> GaugeCell<T> {
    pub fn new(value: T) -> Self {
        Self(Mutex::new(value))
    }

    pub fn publish(&self, update: impl FnOnce(&mut T)) {
        if let Ok(mut held) = self.0.try_lock() {
            update(&mut held);
        }
    }

    pub fn read(&self) -> T {
        *self.0.lock().unwrap_or_else(PoisonError::into_inner)
    }
}

/// The scheduling policy the kernel gave this process, for STATUS
/// `sched_policy` and the startup line. The units ask for
/// `CPUSchedulingPolicy=fifo`; whether they got it is only knowable here.
#[cfg(target_os = "linux")]
pub fn sched_policy_name() -> String {
    // SAFETY: a pure read of the calling process's own policy (pid 0 = self).
    policy_name(unsafe { libc::sched_getscheduler(0) })
}

/// Off Linux (laptop `cargo test`) there is no policy to read.
#[cfg(not(target_os = "linux"))]
pub fn sched_policy_name() -> String {
    policy_name(-1)
}

/// The doctor's fan-in row reads `SCHED_FIFO`; a policy neither unit asks for
/// (BATCH/IDLE/DEADLINE) renders as the raw integer, and `unknown` is
/// `sched_getscheduler`'s -1 error return.
fn policy_name(policy: i32) -> String {
    match policy {
        libc::SCHED_FIFO => "SCHED_FIFO".to_string(),
        libc::SCHED_RR => "SCHED_RR".to_string(),
        libc::SCHED_OTHER => "SCHED_OTHER".to_string(),
        -1 => "unknown".to_string(),
        other => other.to_string(),
    }
}

/// Exit code for a CONFIG-validation failure (sysexits.h EX_CONFIG). Both daemons'
/// units pair it with `RestartPreventExitStatus=78`: a restart cannot fix bad config,
/// and a crash loop escalates to `StartLimitAction=reboot` after five starts in five
/// minutes. See ADR-0487.
pub const EXIT_CONFIG: i32 = 78;

/// Marker attached (as an `anyhow` context layer) to an error whose cause is
/// CONFIG-class, so `main` can downcast for it and exit [`EXIT_CONFIG`]. It survives
/// every `.context(...)` layer added above it.
///
/// Attach it NARROWLY, at the site that knows the class. A startup failure that clears
/// on a retry (a missing snd-aloop substream, a de-enumerated USB DAC, a held ring
/// open-lock, an unapplied tmpfs permission) must keep `Restart=on-failure`; marking
/// every error parks the speaker on a transient hardware blip.
#[derive(Debug)]
pub struct ConfigClassError;

impl std::fmt::Display for ConfigClassError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "config-class startup fault (park, do not restart-loop)")
    }
}

impl std::error::Error for ConfigClassError {}

/// [`EXIT_CONFIG`] when `error` carries the [`ConfigClassError`] marker anywhere in its
/// context chain.
pub fn config_class_exit_code(error: &anyhow::Error) -> Option<i32> {
    error
        .downcast_ref::<ConfigClassError>()
        .map(|_| EXIT_CONFIG)
}

/// Send one systemd notification; a no-op when `NOTIFY_SOCKET` is unset.
pub fn notify(state: NotifyState<'_>) -> std::io::Result<()> {
    sd_notify::notify(&[state])
}

pub fn watchdog_interval() -> Duration {
    let watchdog_usec = std::env::var("WATCHDOG_USEC")
        .ok()
        .and_then(|raw| raw.parse::<u64>().ok())
        .unwrap_or(30_000_000);
    let thirds = Duration::from_micros(watchdog_usec / 3);
    thirds
        .min(Duration::from_secs(10))
        .max(Duration::from_secs(1))
}

/// Pin the daemon's current and future pages in RAM.
///
/// `MCL_FUTURE` also locks the stack mmap of each later thread, which fails with EAGAIN
/// under a small RLIMIT_MEMLOCK: spawn the helper threads first. Failure is non-fatal:
/// the units grant `LimitMEMLOCK=infinity`, and a non-root `cargo test` hits the limit.
pub fn lock_memory(prefix: &str) {
    // SAFETY: mlockall is a single syscall with no aliasing concerns. It does
    // not dereference Rust pointers or create aliases.
    if unsafe { libc::mlockall(libc::MCL_CURRENT | libc::MCL_FUTURE) } == 0 {
        log::info!("event={prefix}.mlockall_ok");
    } else {
        let error = std::io::Error::last_os_error();
        log::error!(
            "event={prefix}.mlockall_failed errno={} detail={error}",
            error.raw_os_error().unwrap_or(0),
        );
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn policy_names_use_the_kernel_constant_spelling() {
        for (policy, name) in [
            (libc::SCHED_FIFO, "SCHED_FIFO"),
            (libc::SCHED_RR, "SCHED_RR"),
            (libc::SCHED_OTHER, "SCHED_OTHER"),
            (-1, "unknown"),
            (99, "99"),
        ] {
            assert_eq!(policy_name(policy), name);
        }
    }

    #[test]
    fn a_status_read_costs_the_audio_thread_a_dropped_publish_not_a_wait() {
        let cell = GaugeCell::new(1);
        {
            let _reader = cell.0.lock().unwrap();
            cell.publish(|held| *held = 2);
        }
        assert_eq!(cell.read(), 1);
        cell.publish(|held| *held = 3);
        assert_eq!(cell.read(), 3);
    }

    /// The daemons add context layers above the marker, so a downcast that read only the
    /// outermost error would restart-loop into a reboot instead of parking.
    #[test]
    fn the_config_class_marker_parks_from_any_depth_and_nothing_else_does() {
        let error = anyhow::anyhow!("ring geometry mismatch").context("reading the header");
        assert_eq!(config_class_exit_code(&error), None);
        let error = error
            .context(ConfigClassError)
            .context("opening the ring")
            .context("opening ALSA PCMs");
        assert_eq!(config_class_exit_code(&error), Some(EXIT_CONFIG));
    }

    /// The test process is never real-time, so this pins the call, not the drop from
    /// FIFO; `/proc` on a speaker shows that.
    #[cfg(target_os = "linux")]
    #[test]
    fn a_helper_runs_its_named_body_at_the_normal_policy() {
        let (name, policy) = spawn_helper("test-helper".into(), || {
            let name = std::thread::current().name().map(str::to_owned);
            // SAFETY: a pure read of the calling thread's own policy.
            (name, unsafe { libc::sched_getscheduler(0) })
        })
        .unwrap()
        .join()
        .unwrap();
        assert_eq!(name.as_deref(), Some("test-helper"));
        assert_eq!(policy, libc::SCHED_OTHER);
    }
}
