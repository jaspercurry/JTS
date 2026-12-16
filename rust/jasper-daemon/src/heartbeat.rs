// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

//! The progress-gated systemd watchdog both audio daemons run, the Rust twin
//! of `jasper/platform/watchdog.py:Heartbeat`.
//!
//! The audio loop records progress once per period (one relaxed atomic
//! store). A helper thread wakes every [`watchdog_interval`] and sends
//! `WATCHDOG=1` only while that progress is younger than [`STALE_THRESHOLD`];
//! otherwise it skips the ping, counts it, and logs `<prefix>.watchdog.stale`.
//! A wedged loop therefore stops the pings and systemd's `WatchdogSec` restarts
//! the unit, even when the loop is stuck in a call that ignores SIGTERM, while
//! the sd_notify syscall stays off the real-time thread.

use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Arc;
use std::thread::JoinHandle;
use std::time::{Duration, Instant};

use crate::{notify, spawn_helper, watchdog_interval, NotifyState};

/// Oldest progress that still earns a ping. With `WatchdogSec=30s` and a 10 s
/// interval, the last good ping falls within 5 s either side of the loop's
/// last period, so a wedge is restarted 25 to 35 s after that period, and a
/// stall that ends by itself is survived only up to about 15 to 25 s.
const STALE_THRESHOLD: Duration = Duration::from_secs(5);

pub struct Heartbeat {
    prefix: &'static str,
    epoch: Instant,
    /// Nanoseconds since `epoch` of the loop's last period. Relaxed is enough:
    /// staleness is the signal, no other memory is published through it.
    last_progress_ns: AtomicU64,
    pings_sent: AtomicU64,
    pings_skipped: AtomicU64,
}

impl Heartbeat {
    /// `prefix` names the `event=` lines and the `<prefix>-heartbeat` thread.
    pub fn new(prefix: &'static str) -> Self {
        Self::starting_at(prefix, Instant::now())
    }

    /// A heartbeat whose progress clock starts at `epoch`, so a daemon that
    /// already keeps an uptime clock can record progress in that clock's
    /// terms. Before the first record, progress is as old as the epoch.
    pub fn starting_at(prefix: &'static str, epoch: Instant) -> Self {
        Self {
            prefix,
            epoch,
            last_progress_ns: AtomicU64::new(0),
            pings_sent: AtomicU64::new(0),
            pings_skipped: AtomicU64::new(0),
        }
    }

    /// Call from the audio loop once per period.
    pub fn bump_progress(&self) {
        self.record_progress_at(self.epoch.elapsed());
    }

    /// Record progress at `since_epoch` (the caller already read the clock).
    pub fn record_progress_at(&self, since_epoch: Duration) {
        self.last_progress_ns
            .store(since_epoch.as_nanos() as u64, Ordering::Relaxed);
    }

    /// Milliseconds since the epoch of the last recorded progress.
    pub fn last_progress_ms(&self) -> u64 {
        self.last_progress_ns.load(Ordering::Relaxed) / 1_000_000
    }

    pub fn last_progress_age_ms(&self) -> u64 {
        let last = self.last_progress_ns.load(Ordering::Relaxed);
        let now_ns = self.epoch.elapsed().as_nanos() as u64;
        now_ns.saturating_sub(last) / 1_000_000
    }

    pub fn pings_sent(&self) -> u64 {
        self.pings_sent.load(Ordering::Relaxed)
    }

    pub fn pings_skipped(&self) -> u64 {
        self.pings_skipped.load(Ordering::Relaxed)
    }

    /// Start the ping thread. Spawn it before `lock_memory` (see there).
    pub fn spawn(self: &Arc<Self>) -> std::io::Result<JoinHandle<()>> {
        let me = Arc::clone(self);
        spawn_helper(format!("{}-heartbeat", self.prefix), move || me.run())
    }

    fn run(&self) {
        let interval = watchdog_interval();
        let prefix = self.prefix;
        loop {
            std::thread::sleep(interval);
            let age_ms = self.last_progress_age_ms();
            if age_ms < STALE_THRESHOLD.as_millis() as u64 {
                match notify(NotifyState::Watchdog) {
                    Ok(()) => {
                        self.pings_sent.fetch_add(1, Ordering::Relaxed);
                    }
                    Err(e) => log::warn!("event={prefix}.sd_notify_watchdog_failed detail={e}"),
                }
            } else {
                log::warn!("event={prefix}.watchdog.stale age_ms={age_ms}");
                self.pings_skipped.fetch_add(1, Ordering::Relaxed);
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn progress_resets_the_age_and_counters_start_at_zero() {
        let heartbeat = Heartbeat::new("test");
        std::thread::sleep(Duration::from_millis(50));
        // Before any progress, the age is the whole epoch: a daemon that wedges
        // before its first period is judged stale.
        assert!(heartbeat.last_progress_age_ms() >= 50);
        heartbeat.bump_progress();
        assert!(heartbeat.last_progress_age_ms() < 10);
        assert_eq!((heartbeat.pings_sent(), heartbeat.pings_skipped()), (0, 0));
    }

    #[test]
    fn recorded_progress_reads_back_in_epoch_milliseconds() {
        let heartbeat = Heartbeat::new("test");
        heartbeat.record_progress_at(Duration::from_millis(119_000));
        assert_eq!(heartbeat.last_progress_ms(), 119_000);
    }
}
