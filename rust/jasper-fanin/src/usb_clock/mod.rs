// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

pub mod servo;
mod usb_connection;
use usb_connection::UsbConnection;

use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use serde_json::Value;

use crate::lane_resampler::LaneResamplerObservability;
use crate::mixer::DirectObservability;

use servo::{
    ppm_to_ctl_value, Action, AlsaPitchCtl, ControlStatus, HostClock, HostClockConfig, Ladder, Obs,
    PitchCtl, TICK_INTERVAL_MS,
};

/// The cross-thread signals the `fanin-host-clock` thread reads, taken once in `main`
/// before the mixer starts. That thread holds ONLY these; it never touches a
/// `LaneResampler`, a `PCM`, or the mixer.
#[derive(Clone)]
pub struct HostClockSignals {
    pub resampler: Arc<LaneResamplerObservability>,
    pub direct: Arc<DirectObservability>,
    pub ladder_l0: Arc<AtomicBool>,
    pub connection_epoch: Arc<AtomicU64>,
    pub timing_failed: Arc<AtomicBool>,
}

/// The compliance probe's commanded pitch step (ppm). It clears the ~163 ppm Windows
/// usbaudio2.sys reaction deadband (a probe at or below it would falsely fail every
/// session) and stays inside the ±1000 ppm validity window.
pub const PROBE_PPM: u32 = 300;

/// `enabled` is the ALREADY-RESOLVED flag: `main` passes `false` when USB direct is
/// off.
pub fn build_config(enabled: bool) -> HostClockConfig {
    HostClockConfig {
        enabled,
        probe_ppm: PROBE_PPM as f64,
    }
}

pub fn build_obs(signals: &HostClockSignals) -> Obs {
    Obs {
        // The lane's mix mute applies downstream of the capture, so the ladder keeps
        // steering a muted lane and it stays converged for the next un-mute.
        preempted: false,
        host_connected: signals.direct.present.load(Ordering::Relaxed),
        playing: signals.resampler.locked.load(Ordering::Relaxed),
        // Not mid cushion-refill either: that ramp re-enters mid-session, which the raw
        // lock bool cannot show. See ADR-0214.
        steady: signals.resampler.locked.load(Ordering::Relaxed)
            && !signals.resampler.decay_refilling.load(Ordering::Relaxed),
        // DESCENT-COMPENSATED into ceiling terms: during a cushion descent the raw fill
        // follows the commanded held target down, which would read as fill motion
        // (#3466). So `host_clock.fill_frames` legitimately diverges from the lane's
        // own `resampler.fill_frames` during a descent. The raise is carried by
        // `steady`.
        fill_frames: signals.resampler.fill_frames.load(Ordering::Relaxed) as f64
            + signals.resampler.target_fill_frames as f64
            - signals.resampler.held_target_frames.load(Ordering::Relaxed) as f64,
        // Clock correction only: the cushion decay's buffer motion is applied after it.
        correction_ppm: (signals.resampler.ratio_milli_ppm.load(Ordering::Relaxed) as i64) as f64
            / 1000.0,
    }
}

/// At most one ctl-error log per 10 s, so a flapping card cannot spam the journal.
fn should_log_ctl_error(last: Option<u64>, now_ms: u64) -> bool {
    last.is_none_or(|last| now_ms.saturating_sub(last) >= 10_000)
}

/// Retry cadence for a missing/failed control handle.
pub const CONTROL_REOPEN_INTERVAL_MS: u64 = 1_000;

/// The fan-in pitch-ctl actuator. Without a ctl it no-ops, and the ladder still runs
/// and publishes telemetry.
///
/// `alsa::ctl::ElemValue` is `!Send`, so the handle can never cross a thread boundary:
/// the actuator is constructed INSIDE the `fanin-host-clock` thread, from the card
/// string `main` moves in. The type parameters let tests inject a fake handle and
/// factory.
struct HostClockActuator<C, F>
where
    C: PitchCtl,
    F: FnMut(&str) -> Result<C, String>,
{
    ctl: Option<C>,
    open_ctl: F,
    card: String,
    last_error_ms: Option<u64>,
    last_refresh_attempt_ms: Option<u64>,
    observed_capture_generation: Option<u64>,
    control_generation: Option<u64>,
    refreshes: u64,
    open_failures: u64,
    write_failures: u64,
}

impl<C, F> HostClockActuator<C, F>
where
    C: PitchCtl,
    F: FnMut(&str) -> Result<C, String>,
{
    fn new(card: String, open_ctl: F) -> Self {
        Self {
            ctl: None,
            open_ctl,
            card,
            last_error_ms: None,
            last_refresh_attempt_ms: None,
            observed_capture_generation: None,
            control_generation: None,
            refreshes: 0,
            open_failures: 0,
            write_failures: 0,
        }
    }

    fn status(&self, capture_generation: u64) -> ControlStatus {
        ControlStatus {
            capture_generation,
            control_generation: self.control_generation,
            refreshes: self.refreshes,
            open_failures: self.open_failures,
            write_failures: self.write_failures,
        }
    }

    fn invalidate(&mut self, now_ms: u64) {
        self.ctl = None;
        self.control_generation = None;
        self.last_refresh_attempt_ms = Some(now_ms);
    }

    fn write_current(&mut self, value: i64) -> Result<(), String> {
        let ctl = self
            .ctl
            .as_mut()
            .ok_or_else(|| "pitch control unavailable".to_string())?;
        ctl.write(value)
    }

    /// A generation edge always neutralizes and drops the old handle, even if that
    /// handle's writes would still succeed. The new generation is published only after
    /// open + forced-neutral both succeed.
    fn ensure_ready(&mut self, capture_generation: u64, now_ms: u64) -> bool {
        if capture_generation == 0 {
            if self.ctl.is_some() {
                let _ = self.write_current(ppm_to_ctl_value(0.0));
                self.invalidate(now_ms);
            }
            self.observed_capture_generation = Some(0);
            return false;
        }

        let generation_changed = self.observed_capture_generation != Some(capture_generation);
        if generation_changed {
            let previous = self.observed_capture_generation;
            self.observed_capture_generation = Some(capture_generation);
            self.last_refresh_attempt_ms = None;
            log::info!(
                "event=fanin.host_clock_control_refresh_requested previous_capture_generation={} capture_generation={} control_generation={}",
                previous.map_or_else(|| "none".to_string(), |v| v.to_string()),
                capture_generation,
                self.control_generation.map_or_else(|| "none".to_string(), |v| v.to_string()),
            );
        }

        if self.control_generation == Some(capture_generation) && self.ctl.is_some() {
            return true;
        }

        // Best-effort: the stale handle is dropped whatever the write result.
        if self.ctl.is_some() {
            log::warn!(
                "event=fanin.host_clock_generation_mismatch capture_generation={} control_generation={} action=neutralize_and_replace",
                capture_generation,
                self.control_generation.map_or_else(|| "none".to_string(), |v| v.to_string()),
            );
            if let Err(e) = self.write_current(ppm_to_ctl_value(0.0)) {
                self.write_failures = self.write_failures.saturating_add(1);
                if should_log_ctl_error(self.last_error_ms, now_ms) {
                    self.last_error_ms = Some(now_ms);
                    log::warn!(
                        "event=fanin.host_clock_control_neutral_failure reason=generation_replacement capture_generation={} detail={}",
                        capture_generation,
                        e,
                    );
                }
            }
            self.ctl = None;
            self.control_generation = None;
        }

        if self
            .last_refresh_attempt_ms
            .is_some_and(|last| now_ms.saturating_sub(last) < CONTROL_REOPEN_INTERVAL_MS)
        {
            return false;
        }
        self.last_refresh_attempt_ms = Some(now_ms);

        let ctl = match (self.open_ctl)(&self.card) {
            Ok(ctl) => ctl,
            Err(e) => {
                self.open_failures = self.open_failures.saturating_add(1);
                if should_log_ctl_error(self.last_error_ms, now_ms) {
                    self.last_error_ms = Some(now_ms);
                    log::warn!(
                        "event=fanin.host_clock_control_open_failure card={} capture_generation={} open_failures={} detail={}",
                        self.card,
                        capture_generation,
                        self.open_failures,
                        e,
                    );
                }
                return false;
            }
        };
        self.ctl = Some(ctl);
        if let Err(e) = self.write_current(ppm_to_ctl_value(0.0)) {
            self.write_failures = self.write_failures.saturating_add(1);
            if should_log_ctl_error(self.last_error_ms, now_ms) {
                self.last_error_ms = Some(now_ms);
                log::warn!(
                    "event=fanin.host_clock_control_neutral_failure reason=refresh capture_generation={} write_failures={} detail={}",
                    capture_generation,
                    self.write_failures,
                    e,
                );
            }
            self.invalidate(now_ms);
            return false;
        }

        self.control_generation = Some(capture_generation);
        self.refreshes = self.refreshes.saturating_add(1);
        log::info!(
            "event=fanin.host_clock_control_refresh_succeeded card={} capture_generation={} control_generation={} refreshes={}",
            self.card,
            capture_generation,
            capture_generation,
            self.refreshes,
        );
        true
    }

    /// Apply one ladder action; `false` when nothing was written. A write failure drops
    /// the handle, and the next `ensure_ready` tick reopens and neutralizes without
    /// waiting for a session edge.
    fn apply(&mut self, action: Action, now_ms: u64) -> bool {
        let Action::WritePitch { ppm, .. } = action;
        let value = ppm_to_ctl_value(ppm);
        if self.ctl.is_none() {
            return false;
        }
        if let Err(e) = self.write_current(value) {
            self.write_failures = self.write_failures.saturating_add(1);
            if should_log_ctl_error(self.last_error_ms, now_ms) {
                self.last_error_ms = Some(now_ms);
                log::warn!(
                    "event=fanin.host_clock_pitch_write_failure capture_generation={} control_generation={} write_failures={} detail={} action=invalidate_and_retry",
                    self.observed_capture_generation.unwrap_or(0),
                    self.control_generation.map_or_else(|| "none".to_string(), |v| v.to_string()),
                    self.write_failures,
                    e,
                );
            }
            self.invalidate(now_ms);
            return false;
        }
        true
    }
}

/// The `fanin-host-clock` thread body, spawned only when the feature is armed. It owns
/// the [`HostClock`] ladder and the pitch-ctl actuator, and forces a neutral pitch on
/// startup, at every session end and on exit.
pub fn run_host_clock_thread(
    config: HostClockConfig,
    signals: HostClockSignals,
    ctl_card: String,
    fragment: Arc<Mutex<Value>>,
    shutdown: Arc<AtomicBool>,
) {
    let mut connection = UsbConnection::default();
    let mut actuator = HostClockActuator::new(ctl_card, AlsaPitchCtl::open);
    let mut hc = HostClock::new(config);
    let start = Instant::now();
    let now_ms = |start: &Instant| start.elapsed().as_millis() as u64;

    // Heal a pitch left by a crashed predecessor.
    let capture_generation = signals.direct.opens.load(Ordering::Relaxed);
    actuator.ensure_ready(capture_generation, now_ms(&start));
    if let Some(action) = hc.startup_neutralize() {
        if actuator.status(capture_generation).ready() {
            actuator.apply(action, now_ms(&start));
        }
        hc.set_control_status(actuator.status(capture_generation));
        log::info!("event=fanin.host_clock_pitch_reset reason=startup");
    }
    publish_fragment(&fragment, hc.status_fragment());

    let mut last_connection = 0;
    let mut last_tick = Instant::now();
    while !shutdown.load(Ordering::Relaxed) {
        let epoch = connection.poll();
        if epoch != last_connection {
            let stopped = Obs {
                playing: false,
                steady: false,
                ..build_obs(&signals)
            };
            let generation = signals.direct.opens.load(Ordering::Relaxed);
            for action in hc.tick_with_control(stopped, now_ms(&start), actuator.status(generation))
            {
                actuator.apply(action, now_ms(&start));
            }
            signals.ladder_l0.store(false, Ordering::Relaxed);
            signals.connection_epoch.store(epoch, Ordering::Relaxed);
            last_connection = epoch;
            log::info!("event=fanin.usb_connection epoch={epoch}");
        }
        if last_tick.elapsed() >= Duration::from_millis(TICK_INTERVAL_MS) {
            let obs = build_obs(&signals);
            let capture_generation = signals.direct.opens.load(Ordering::Relaxed);
            let tick_ms = now_ms(&start);
            actuator.ensure_ready(capture_generation, tick_ms);
            let control = actuator.status(capture_generation);

            let mut write_failed = false;
            for action in hc.tick_with_control(obs, tick_ms, control) {
                if control.ready() && !actuator.apply(action, tick_ms) {
                    write_failed = true;
                }
            }
            let post_write_status = actuator.status(capture_generation);
            if write_failed {
                hc.invalidate_control(post_write_status);
            } else {
                hc.set_control_status(post_write_status);
            }
            signals
                .ladder_l0
                .store(hc.ladder() == Ladder::L0Locked, Ordering::Relaxed);
            signals.timing_failed.store(
                !matches!(hc.ladder(), Ladder::L0Locked | Ladder::Probing),
                Ordering::Relaxed,
            );
            publish_fragment(&fragment, hc.status_fragment());
            last_tick = Instant::now();
        }
        std::thread::sleep(Duration::from_millis(100));
    }

    // A stopped thread must NEVER leave the host slaved. A panic never gets here
    // (workspace `panic = "abort"`): the unit's ExecStopPost neutralizes the pitch
    // then.
    actuator.apply(hc.neutralize_for_exit("shutdown"), now_ms(&start));
    hc.set_control_status(actuator.status(signals.direct.opens.load(Ordering::Relaxed)));
    log::info!("event=fanin.host_clock_pitch_reset reason=shutdown");
    publish_fragment(&fragment, hc.status_fragment());

    signals.ladder_l0.store(false, Ordering::Relaxed);
    signals.timing_failed.store(true, Ordering::Relaxed);
    signals.connection_epoch.store(0, Ordering::Relaxed);
}

/// The first STATUS block, before the thread ticks, so `/state` carries a definite
/// `host_clock` from boot.
pub fn initial_fragment(config: HostClockConfig) -> Value {
    HostClock::new(config).status_fragment()
}

fn publish_fragment(fragment: &Mutex<Value>, rendered: Value) {
    let mut guard = fragment
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner());
    *guard = rendered;
}

#[cfg(test)]
mod tests {
    use super::*;

    fn signals() -> HostClockSignals {
        HostClockSignals {
            resampler: Arc::new(LaneResamplerObservability {
                target_fill_frames: 2048,
                held_target_frames: AtomicU64::new(2048),
                ..Default::default()
            }),
            direct: Arc::default(),
            ladder_l0: Arc::new(AtomicBool::new(false)),
            connection_epoch: Arc::new(AtomicU64::new(0)),
            timing_failed: Arc::new(AtomicBool::new(false)),
        }
    }

    #[test]
    fn build_config_threads_the_probe_ppm() {
        let cfg = build_config(true);
        assert_eq!(cfg.probe_ppm, 300.0);
        assert!(cfg.enabled);
    }

    #[test]
    fn build_config_threads_the_resolved_enabled_flag() {
        let cfg = build_config(false);
        assert!(!cfg.enabled);
    }

    #[test]
    fn obs_maps_present_and_locked() {
        let s = signals();
        let obs = build_obs(&s);
        assert!(!obs.host_connected);
        assert!(!obs.playing);
        assert!(!obs.steady, "resampler unlocked ⇒ Obs.steady false");
        assert!(!obs.preempted, "fan-in never sees a preempt on this lane");

        s.direct.present.store(true, Ordering::Relaxed);
        s.resampler.locked.store(true, Ordering::Relaxed);
        let obs = build_obs(&s);
        assert!(obs.host_connected, "present ⇒ host_connected");
        assert!(obs.playing, "locked ⇒ playing");
        assert!(obs.steady, "locked with no ramp in flight ⇒ Obs.steady");
    }

    /// A still-locked snap-back leaves audio flowing while the inner loop rails back to
    /// the raised target, a ramp the ladder must not measure (ADR-0214).
    #[test]
    fn a_declared_refill_window_leaves_playing_but_clears_steady() {
        let s = signals();
        s.direct.present.store(true, Ordering::Relaxed);
        s.resampler.locked.store(true, Ordering::Relaxed);
        s.resampler.decay_refilling.store(true, Ordering::Relaxed);
        let obs = build_obs(&s);
        assert!(obs.playing, "audio still flows through a refill");
        assert!(
            !obs.steady,
            "a commanded refill ramp is not the steady regime"
        );

        s.resampler.decay_refilling.store(false, Ordering::Relaxed);
        assert!(build_obs(&s).steady, "arrival restores the steady regime");
    }

    #[test]
    fn obs_fill_frames_is_frame_granular_from_the_gauge() {
        // held == ceiling: the decay is idle.
        let s = signals();
        s.resampler.fill_frames.store(2050, Ordering::Relaxed);
        assert_eq!(build_obs(&s).fill_frames, 2050.0);
    }

    #[test]
    fn obs_fill_is_descent_compensated_into_ceiling_terms() {
        // A TRACKED descent stays flat at ~ceiling (#3466).
        let s = signals();
        s.resampler.fill_frames.store(1024, Ordering::Relaxed);
        s.resampler
            .held_target_frames
            .store(1024, Ordering::Relaxed);
        assert_eq!(
            build_obs(&s).fill_frames,
            2048.0,
            "a tracked descent must feed a flat, ceiling-equivalent fill"
        );
    }

    #[test]
    fn obs_correction_ppm_decodes_the_signed_milli_ppm_gauge() {
        // i64 bits in a u64: a NEGATIVE correction must not read back as a giant
        // positive value.
        let s = signals();
        s.resampler
            .ratio_milli_ppm
            .store(120_500, Ordering::Relaxed);
        assert_eq!(build_obs(&s).correction_ppm, 120.5);
        s.resampler
            .ratio_milli_ppm
            .store((-250_000i64) as u64, Ordering::Relaxed);
        assert_eq!(
            build_obs(&s).correction_ppm,
            -250.0,
            "a negative correction must decode with the right sign"
        );
    }

    #[test]
    fn ctl_error_log_is_rate_limited_to_ten_seconds() {
        assert!(should_log_ctl_error(None, 0));
        assert!(!should_log_ctl_error(Some(0), 5_000));
        assert!(!should_log_ctl_error(Some(0), 9_999));
        assert!(should_log_ctl_error(Some(0), 10_000));
        assert!(should_log_ctl_error(Some(0), 25_000));
    }

    #[derive(Clone)]
    struct FakeCtl {
        writes: std::rc::Rc<std::cell::RefCell<Vec<i64>>>,
        fail_next_write: std::rc::Rc<std::cell::Cell<bool>>,
    }

    impl PitchCtl for FakeCtl {
        fn write(&mut self, value: i64) -> Result<(), String> {
            if self.fail_next_write.replace(false) {
                return Err("injected write failure".to_string());
            }
            self.writes.borrow_mut().push(value);
            Ok(())
        }
    }

    #[test]
    fn generation_change_reopens_even_when_old_handle_writes_succeed() {
        let writes = std::rc::Rc::new(std::cell::RefCell::new(Vec::new()));
        let opens = std::rc::Rc::new(std::cell::Cell::new(0u64));
        let fail = std::rc::Rc::new(std::cell::Cell::new(false));
        let factory = {
            let writes = std::rc::Rc::clone(&writes);
            let opens = std::rc::Rc::clone(&opens);
            let fail = std::rc::Rc::clone(&fail);
            move |_card: &str| {
                opens.set(opens.get() + 1);
                Ok(FakeCtl {
                    writes: std::rc::Rc::clone(&writes),
                    fail_next_write: std::rc::Rc::clone(&fail),
                })
            }
        };
        let mut a = HostClockActuator::new("hw:test".to_string(), factory);
        assert!(a.ensure_ready(1, 0));
        assert_eq!(a.status(1).control_generation, Some(1));
        let writes_after_first_refresh = writes.borrow().len();

        assert!(a.ensure_ready(1, 1_000));
        assert_eq!(opens.get(), 1);
        assert_eq!(writes.borrow().len(), writes_after_first_refresh);

        // The old handle would still write successfully, but the generation is the
        // authority: neutralize old, reopen, neutralize new.
        assert!(a.ensure_ready(2, 2_000));
        assert_eq!(opens.get(), 2);
        assert_eq!(a.status(2).control_generation, Some(2));
        assert_eq!(a.status(2).refreshes, 2);
        assert_eq!(writes.borrow().len(), writes_after_first_refresh + 2);
    }

    #[test]
    fn readiness_requires_successful_forced_neutral() {
        let writes = std::rc::Rc::new(std::cell::RefCell::new(Vec::new()));
        let fail = std::rc::Rc::new(std::cell::Cell::new(true));
        let factory = {
            let writes = std::rc::Rc::clone(&writes);
            let fail = std::rc::Rc::clone(&fail);
            move |_card: &str| {
                Ok(FakeCtl {
                    writes: std::rc::Rc::clone(&writes),
                    fail_next_write: std::rc::Rc::clone(&fail),
                })
            }
        };
        let mut a = HostClockActuator::new("hw:test".to_string(), factory);
        assert!(!a.ensure_ready(1, 0));
        assert!(!a.status(1).ready());
        assert_eq!(a.status(1).write_failures, 1);
        assert!(a.ensure_ready(1, CONTROL_REOPEN_INTERVAL_MS));
        assert!(a.status(1).ready());
    }

    #[test]
    fn open_failure_is_unavailable_and_retries_at_bounded_cadence() {
        let opens = std::rc::Rc::new(std::cell::Cell::new(0u64));
        let factory = {
            let opens = std::rc::Rc::clone(&opens);
            move |_card: &str| -> Result<FakeCtl, String> {
                opens.set(opens.get() + 1);
                Err("injected open failure".to_string())
            }
        };
        let mut a = HostClockActuator::new("hw:test".to_string(), factory);
        assert!(!a.ensure_ready(1, 0));
        assert_eq!(a.status(1).open_failures, 1);
        assert!(!a.ensure_ready(1, CONTROL_REOPEN_INTERVAL_MS - 1));
        assert_eq!(opens.get(), 1, "no retry before the fixed cadence");
        assert!(!a.ensure_ready(1, CONTROL_REOPEN_INTERVAL_MS));
        assert_eq!(opens.get(), 2);
    }

    #[test]
    fn any_pitch_write_failure_invalidates_and_schedules_reopen() {
        let writes = std::rc::Rc::new(std::cell::RefCell::new(Vec::new()));
        let fail = std::rc::Rc::new(std::cell::Cell::new(false));
        let opens = std::rc::Rc::new(std::cell::Cell::new(0u64));
        let factory = {
            let writes = std::rc::Rc::clone(&writes);
            let fail = std::rc::Rc::clone(&fail);
            let opens = std::rc::Rc::clone(&opens);
            move |_card: &str| {
                opens.set(opens.get() + 1);
                Ok(FakeCtl {
                    writes: std::rc::Rc::clone(&writes),
                    fail_next_write: std::rc::Rc::clone(&fail),
                })
            }
        };
        let mut a = HostClockActuator::new("hw:test".to_string(), factory);
        assert!(a.ensure_ready(1, 0));
        fail.set(true);
        assert!(!a.apply(
            Action::WritePitch {
                ppm: 300.0,
                reset: true,
            },
            1_000,
        ));
        assert!(!a.status(1).ready());
        assert_eq!(a.status(1).write_failures, 1);
        assert!(!a.ensure_ready(1, 1_999));
        assert_eq!(opens.get(), 1);
        assert!(a.ensure_ready(1, 2_000));
        assert_eq!(opens.get(), 2);
        assert!(a.status(1).ready());
    }
}
