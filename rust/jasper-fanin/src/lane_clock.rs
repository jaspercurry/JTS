// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

//! Steers the clock of each snd-aloop lane to the DAC rate. The kernel moves a lane on
//! its own tick, never on reads, so a lane that nobody steers fills or runs dry. Runs
//! on the `fanin-output-clock` thread; the audio thread only adds up the fill. See
//! ADR-0521.

use std::sync::atomic::Ordering;
use std::sync::Arc;
use std::time::{Duration, Instant};

use crate::mixer::LaneObservability;
use crate::usb_clock::servo::{ctl_card_from_capture, AlsaPitchCtl, PitchCtl};

/// The element of the CAPTURE end (device 1) sets the rate of both ends of its cable.
const RATE_SHIFT_CONTROL: &str = "PCM Rate Shift 100000";

/// One step is 10 ppm, and a HIGHER value is a SLOWER lane.
const RATE_SHIFT_NEUTRAL: i64 = 100_000;

/// The fill to hold, in frames before the period read (22.9 ms). Room above it, to the
/// catch-up high-water: a 36.8 ms stall of our drain. Room below it: the period itself
/// and a 512-frame refill of Ring A. `deploy/bin/jasper-apply-airplay-mode` counts the
/// same number in the AirPlay offset.
const TARGET_FILL_FRAMES: f64 = 1_100.0;

/// Proportional only: the fill is already the integral of the rate error. The time
/// constant is 33 s, and a lane that is 120 ppm off settles 192 frames from the target.
const FRAMES_PER_STEP: f64 = 16.0;

/// Long enough to average out the 4 ms kernel tick, short against the 33 s constant.
const STEER_INTERVAL: Duration = Duration::from_secs(10);

fn rate_shift(mean_fill_frames: f64) -> i64 {
    RATE_SHIFT_NEUTRAL + ((mean_fill_frames - TARGET_FILL_FRAMES) / FRAMES_PER_STEP).round() as i64
}

/// One aloop lane, as the mixer hands it over.
pub struct SteeredLane {
    pub label: String,
    pub pcm_name: String,
    pub obs: Arc<LaneObservability>,
}

struct LaneClock<C> {
    lane: SteeredLane,
    ctl: Option<C>,
    /// The `(fill_frames_sum, fill_samples)` at the last steer.
    seen: (u64, u64),
    failure_logged: bool,
}

impl<C: PitchCtl> LaneClock<C> {
    fn new(lane: SteeredLane) -> Self {
        Self {
            lane,
            ctl: None,
            seen: (0, 0),
            failure_logged: false,
        }
    }

    fn steer(&mut self, open: impl FnOnce(&str) -> Result<C, String>) {
        let obs = &self.lane.obs;
        let sum = obs.fill_frames_sum.load(Ordering::Relaxed);
        let samples = obs.fill_samples.load(Ordering::Relaxed);
        if samples == self.seen.1 {
            return; // The mixer did not step.
        }
        let mean = (sum - self.seen.0) as f64 / (samples - self.seen.1) as f64;
        self.seen = (sum, samples);
        let value = rate_shift(mean);
        let in_force = if self.write(value, open) { value } else { 0 };
        let obs = &self.lane.obs;
        obs.mean_fill_frames
            .store(mean.round() as u64, Ordering::Relaxed);
        obs.rate_shift.store(in_force as u64, Ordering::Relaxed);
    }

    /// `false` leaves the lane to the catch-up drain. The next steer opens the control
    /// again.
    fn write(&mut self, value: i64, open: impl FnOnce(&str) -> Result<C, String>) -> bool {
        let result = match self.ctl.take() {
            Some(ctl) => Ok(ctl),
            None => open(&self.lane.pcm_name),
        }
        .and_then(|mut ctl| ctl.write(value).map(|()| ctl));
        match result {
            Ok(ctl) => self.ctl = Some(ctl),
            Err(detail) if !self.failure_logged => {
                self.failure_logged = true;
                log::warn!(
                    "event=fanin.lane_clock.unavailable label={} detail={detail}",
                    self.lane.label
                );
            }
            Err(_) => {}
        }
        self.ctl.is_some()
    }
}

fn open_rate_shift(pcm_name: &str) -> Result<AlsaPitchCtl, String> {
    let mut address = pcm_name.split(',').skip(1).map(str::parse::<u32>);
    let (Some(Ok(device)), Some(Ok(subdevice))) = (address.next(), address.next()) else {
        return Err(format!("no device and subdevice in {pcm_name}"));
    };
    AlsaPitchCtl::open(
        &ctl_card_from_capture(pcm_name),
        RATE_SHIFT_CONTROL,
        device,
        subdevice,
    )
}

/// The ONLY writer of the lanes' rate controls. `AlsaPitchCtl` is `!Send`, so the
/// steering thread itself builds it.
pub struct LaneClocks {
    lanes: Vec<LaneClock<AlsaPitchCtl>>,
    next_steer: Instant,
}

impl LaneClocks {
    pub fn new(lanes: Vec<SteeredLane>) -> Self {
        Self {
            lanes: lanes.into_iter().map(LaneClock::new).collect(),
            next_steer: Instant::now() + STEER_INTERVAL,
        }
    }

    pub fn poll(&mut self) {
        let now = Instant::now();
        if now < self.next_steer {
            return;
        }
        self.next_steer = now + STEER_INTERVAL;
        for lane in &mut self.lanes {
            lane.steer(open_rate_shift);
        }
    }

    /// The kernel keeps the last value for as long as the module is loaded.
    pub fn release(&mut self) {
        for ctl in self.lanes.iter_mut().filter_map(|lane| lane.ctl.as_mut()) {
            let _ = ctl.write(RATE_SHIFT_NEUTRAL);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::config::PERIOD_FRAMES;
    use crate::mixer::catchup_drain_periods;

    struct FakeCtl;

    impl PitchCtl for FakeCtl {
        fn write(&mut self, _value: i64) -> Result<(), String> {
            Ok(())
        }
    }

    /// The rule against the kernel's 250 Hz tick for two hours at each DAC offset: no
    /// drop, no short read, and a control that stands still.
    #[test]
    fn the_rule_holds_the_fill_for_two_hours_at_any_crystal_offset() {
        const HZ: f64 = 250.0;
        const SETTLE_SECS: f64 = 120.0;
        let period = i64::from(PERIOD_FRAMES);
        for dac_ppm in [-120.0, -58.0, -7.0, 0.0, 7.0, 58.0, 120.0] {
            let period_secs = period as f64 / (48_000.0 * (1.0 + dac_ppm * 1e-6));
            let mut shift = RATE_SHIFT_NEUTRAL;
            let (mut ticks, mut lane, mut read) = (0i64, 0.0f64, 0i64);
            let (mut sum, mut samples) = (0i64, 0i64);
            let mut next_steer = STEER_INTERVAL.as_secs_f64();
            let (mut low, mut high) = (i64::MAX, i64::MIN);
            for step in 0..(7_200.0 / period_secs) as i64 {
                let now = step as f64 * period_secs;
                let elapsed = (now * HZ) as i64 - ticks;
                ticks += elapsed;
                lane += elapsed as f64 * 48_000.0 / HZ * RATE_SHIFT_NEUTRAL as f64 / shift as f64;
                let avail = lane as i64 - read;
                let settled = now > SETTLE_SECS;
                if settled {
                    assert_eq!(catchup_drain_periods(avail, period), 0, "{dac_ppm} ppm");
                    assert!(avail >= period, "{dac_ppm} ppm: short read at {now} s");
                }
                read += avail.min(period);
                sum += avail;
                samples += 1;
                if now >= next_steer {
                    next_steer += STEER_INTERVAL.as_secs_f64();
                    shift = rate_shift(sum as f64 / samples as f64);
                    (sum, samples) = (0, 0);
                    if settled {
                        low = low.min(shift);
                        high = high.max(shift);
                    }
                }
            }
            assert!(high - low <= 8, "{dac_ppm} ppm: shift {low}..{high}");
        }
    }

    #[test]
    fn a_lane_without_its_control_reports_no_shift_and_recovers() {
        let obs = Arc::new(LaneObservability::default());
        let mut clock = LaneClock::<FakeCtl>::new(SteeredLane {
            label: "airplay".into(),
            pcm_name: "hw:Loopback,1,1".into(),
            obs: Arc::clone(&obs),
        });
        for (open, expected) in [(false, 0), (true, 100_006)] {
            obs.fill_frames_sum.fetch_add(1_200 * 10, Ordering::Relaxed);
            obs.fill_samples.fetch_add(10, Ordering::Relaxed);
            clock.steer(|_| {
                if open {
                    Ok(FakeCtl)
                } else {
                    Err("no control".into())
                }
            });
            assert_eq!(obs.mean_fill_frames.load(Ordering::Relaxed), 1_200);
            assert_eq!(obs.rate_shift.load(Ordering::Relaxed), expected);
        }
    }
}
