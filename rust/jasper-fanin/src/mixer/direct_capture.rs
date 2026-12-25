// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

//! The USB direct lane's period-by-period behavior: state machine, drain and recovery.
//! The mixer owns lane construction and the shared ALSA primitives.

use super::*;

/// The USB DIRECT lane's gauges, for the STATUS `direct{}` block. The mixer
/// thread and the source notifier write them; STATUS and the host-clock thread
/// read the same atomics.
#[derive(Default)]
pub struct DirectObservability {
    /// The capture device the direct lane opens (`hw:UAC2Gadget` or override).
    pub device: String,
    /// The gadget open period this lane negotiated (frames).
    pub period_frames: u32,
    /// The gadget capture buffer this lane ACTUALLY negotiated (frames): the kernel may
    /// round the `set_buffer_size_near` request up. Re-stored on every reopen.
    pub buffer_frames: AtomicU64,
    /// Whether the gadget capture is open right now.
    pub present: AtomicBool,
    /// Edge-detected host-frame flow for mux's fast USB wake path. The source notifier
    /// samples it; the audio thread does no notification I/O.
    pub streaming: AtomicBool,
    /// Since-boot false→true / true→false streaming edges.
    pub stream_starts: AtomicU64,
    pub stream_stops: AtomicU64,
    /// Best-effort mux wake deliveries. A failure is safe: mux's fixed patrol observes
    /// `streaming`.
    pub notify_attempts: AtomicU64,
    pub notify_failures: AtomicU64,
    /// Cumulative successful opens of the gadget capture, reopens included.
    pub opens: AtomicU64,
    /// Cumulative open attempts QUEUED on the `fanin-direct-opener` thread while
    /// Absent, including the handover that retires a dead handle (#2533). Growing with
    /// `present=false` means the gadget cannot be attached.
    pub retries: AtomicU64,
    /// Whether an open is QUEUED on the `fanin-direct-opener` thread. Stuck `true`
    /// means the open itself hangs, which costs silence on this lane; no further
    /// attempt is queued, so `retries` stands still.
    pub reopen_pending: AtomicBool,
    /// Cumulative zombie-handle reopens (see [`DIRECT_ZOMBIE_ZERO_AVAIL_PERIODS`]). A
    /// growing value means the gadget function is being rebuilt underneath fan-in.
    pub reopens: AtomicU64,
    /// Consecutive drains that entered with avail exactly 0 while Present. The zombie
    /// reopen needs `frames_flowed_since_open` too.
    pub zero_avail_streak: AtomicU64,
    /// Set by the first drain with `avail > 0` on the current handle; cleared on every
    /// reopen and on going Absent. It keeps an attached-but-silent host, which can hold
    /// `avail≈0` indefinitely, from tripping the zombie detector.
    pub frames_flowed_since_open: AtomicBool,
    /// Drain count at the LAST handle-liveness probe. Mixer-thread only.
    pub liveness_last_checked_drain: AtomicU64,
    /// Cumulative reopens forced by the `snd_pcm_status` liveness probe. DISTINCT from
    /// `reopens`, so an operator can tell which signal caught the rebuild. Which one
    /// fires first is timing-dependent.
    pub card_gen_reopens: AtomicU64,
    /// SINCE-BOOT cumulative; no reset on read.
    pub drain_stats: DrainStats,
}

/// One sample per `drain_direct_capture` call: the `avail_update()` reading at drain
/// entry, which is the standing gadget-capture dwell. The fields are independent
/// atomics, so a read across them can be off by one sample.
#[derive(Default)]
pub struct DrainStats {
    /// The histogram/mean denominator.
    pub count: AtomicU64,
    pub sum: AtomicU64,
    pub max: AtomicU64,
    /// See [`drain_avail_bucket`].
    pub hist: [AtomicU64; DRAIN_AVAIL_BUCKETS],
}

impl DrainStats {
    /// Safe on the hot path: lock-free, allocation-free, syscall-free.
    pub(crate) fn record(&self, avail: i64) {
        let a = avail.max(0) as u64;
        self.count.fetch_add(1, Ordering::Relaxed);
        self.sum.fetch_add(a, Ordering::Relaxed);
        self.max.fetch_max(a, Ordering::Relaxed);
        self.hist[drain_avail_bucket(avail)].fetch_add(1, Ordering::Relaxed);
    }
}

/// One direct USB capture lane's state. Its S32_LE audio goes unnarrowed into the
/// lane's `LaneResampler` (#2223).
///
/// Presence is dynamic: a UAC2 gadget comes and goes with the host cable. `Absent`
/// (never opened, unplugged, or a runtime loss) renders silence, and its reopen retry
/// is counted in render periods, never on a wall clock.
pub(super) enum DirectCapture {
    Present(PCM),
    Absent { periods_until_retry: u64 },
}

/// One open (and, when a handle is being retired, one close) for the
/// `fanin-direct-opener` thread to perform OFF the render thread.
struct DirectOpenRequest {
    /// The dead handle to close. `Drop` on a `PCM` is `snd_pcm_close`, a blocking
    /// device call, so it must not run inside `step()`.
    retire: Option<PCM>,
    device: String,
    open_period: u32,
}

/// `alsa::Error` does not cross the channel, only the two fields the caller reports.
enum DirectOpenOutcome {
    Opened { pcm: PCM, negotiated_buffer: u32 },
    Failed { errno: i32, detail: String },
}

/// The DIRECT lane's deferred device-open channel (#2533): every open and close of the
/// UAC2 gadget runs on this thread, never INLINE in the render loop, and the lane
/// renders silence until a handle comes back.
///
/// The render loop's budget is one period (5.33 ms at 256 frames) and the downstream
/// pipeline holds four 128-frame slots of cushion, so a device open longer than ~2.7 ms
/// costs a whole slot: CamillaDSP reads an empty Ring A (a 128-frame silence INSERTION)
/// or fan-in drops a slot (a 128-frame DELETION). The `Absent` retry fires every ~2 s
/// for as long as the gadget is unattachable, so this is not a rare path.
pub(super) struct DirectOpener {
    req_tx: Sender<DirectOpenRequest>,
    res_rx: std::sync::mpsc::Receiver<DirectOpenOutcome>,
    /// A request is queued and its result not yet collected. At most one, so a hung
    /// open cannot build a backlog.
    in_flight: bool,
    /// Carries the STATUS mirror of `in_flight` (`reopen_pending`).
    obs: Arc<DirectObservability>,
    /// Retired handles not handed over yet. Dropping a `PCM` here would run
    /// `snd_pcm_close` on the render thread, so it is PARKED until a request carries it
    /// away.
    ///
    /// A `Vec`, so parking can never displace, and therefore never silently close, a
    /// handle already parked. If the opener thread is gone these live until the daemon
    /// exits.
    parked: Vec<PCM>,
}

impl DirectOpener {
    /// Called from `Mixer::new`, which `main` runs before `mlockall`.
    pub(super) fn spawn(obs: Arc<DirectObservability>) -> std::io::Result<Self> {
        let (req_tx, req_rx) = std::sync::mpsc::channel::<DirectOpenRequest>();
        let (res_tx, res_rx) = std::sync::mpsc::channel::<DirectOpenOutcome>();
        jasper_daemon::spawn_helper("fanin-direct-opener".into(), move || {
            while let Ok(req) = req_rx.recv() {
                // First: some gadget rebuilds refuse a second open while the old fd is
                // still open.
                drop(req.retire);
                let outcome = match open_direct_capture(&req.device, req.open_period) {
                    Ok((pcm, negotiated_buffer)) => DirectOpenOutcome::Opened {
                        pcm,
                        negotiated_buffer,
                    },
                    Err(e) => DirectOpenOutcome::Failed {
                        errno: errno_of(&e),
                        detail: format!("{e:#}"),
                    },
                };
                if res_tx.send(outcome).is_err() {
                    break;
                }
            }
        })?;
        Ok(Self {
            req_tx,
            res_rx,
            in_flight: false,
            obs,
            parked: Vec::new(),
        })
    }

    fn publish_pending(&self) {
        self.obs
            .reopen_pending
            .store(self.in_flight, Ordering::Relaxed);
    }

    /// Queue one retire+open. `false` when a request is already outstanding or the
    /// thread is gone. Never blocks.
    ///
    /// **Never drops a `PCM`**: a handle it cannot hand over is parked (see
    /// [`parked`](Self::parked)) and offered again on the next call.
    fn request(&mut self, retire: Option<PCM>, device: &str, open_period: u32) -> bool {
        if let Some(pcm) = retire {
            self.parked.push(pcm);
        }
        if self.in_flight {
            return false;
        }
        // Carry one parked handle per request; any second one waits for the next.
        let carried = self.parked.pop();
        match self.req_tx.send(DirectOpenRequest {
            retire: carried,
            device: device.to_string(),
            open_period,
        }) {
            Ok(()) => {
                self.in_flight = true;
                self.publish_pending();
                true
            }
            Err(std::sync::mpsc::SendError(request)) => {
                // `SendError` owns the request; letting it drop here would close the
                // handle on the render thread.
                if let Some(pcm) = request.retire {
                    self.parked.push(pcm);
                }
                self.publish_pending();
                false
            }
        }
    }

    /// Collect a finished open, if one is ready. Never blocks.
    fn poll(&mut self) -> Option<DirectOpenOutcome> {
        if !self.in_flight {
            return None;
        }
        let collected = match self.res_rx.try_recv() {
            Ok(outcome) => {
                self.in_flight = false;
                Some(outcome)
            }
            Err(std::sync::mpsc::TryRecvError::Empty) => None,
            Err(std::sync::mpsc::TryRecvError::Disconnected) => {
                // Stop expecting a result, so the lane can re-request (which fails
                // fast) rather than wait forever.
                self.in_flight = false;
                None
            }
        };
        self.publish_pending();
        collected
    }
}

/// Drain the gadget capture into the lane resampler, then render exactly one DAC-paced
/// period into `read_buf`. Returns the real (non-silence) frames rendered:
/// `period_frames` when the resampler is locked, `0` while priming/absent.
///
/// Never an `Err`: a device loss takes the lane to `Absent`, so the daemon keeps
/// running.
pub(super) fn read_direct_and_render(input: &mut Input, period_frames: usize) -> usize {
    let direct = input
        .direct
        .take()
        // PANIC-AUDITED: step() calls this only when input.direct.is_some()
        .expect("read_direct_and_render only called on a direct lane");
    let next = match direct {
        DirectCapture::Present(pcm) => match drain_direct_capture(&pcm, input, period_frames) {
            Ok(()) => DirectCapture::Present(pcm),
            Err(loss) => retire_direct_capture(pcm, loss, input),
        },
        absent => maybe_reopen_direct(absent, input),
    };
    input.direct = Some(next);

    match input.resampler.as_mut() {
        Some(r) => r.render_period(&mut input.read_buf),
        None => {
            input.read_buf.fill(0);
            0
        }
    }
}

/// Retire a dead handle: the lane goes `Absent`, and the opener thread closes the
/// handle and opens the replacement.
///
/// Only a device loss waits before the retry: the two reopens are live rebuilds, and
/// the detection has already cost ~1-2 s.
fn retire_direct_capture(pcm: PCM, loss: DirectLoss, input: &mut Input) -> DirectCapture {
    let device_lost = loss == DirectLoss::DeviceLost;
    if let Some(r) = input.resampler.as_mut() {
        if device_lost {
            r.reset();
        } else {
            r.reopen();
        }
    }
    if let Some(obs) = &input.direct_obs {
        obs.present.store(false, Ordering::Relaxed);
        obs.zero_avail_streak.store(0, Ordering::Relaxed);
        obs.frames_flowed_since_open.store(false, Ordering::Relaxed);
        match loss {
            DirectLoss::DeviceLost => warn!(
                "event=fanin.usb_direct.absent device={} reason=runtime_loss \
                 (will retry ~every {} periods)",
                obs.device, DIRECT_REOPEN_RETRY_PERIODS,
            ),
            DirectLoss::Zombie => {
                let reopens = obs.reopens.fetch_add(1, Ordering::Relaxed) + 1;
                warn!(
                    "event=fanin.usb_direct.reopen device={} reason=zombie_handle reopens={} \
                     (avail=0 for ~{} periods after frames flowed; gadget rebuilt underneath)",
                    obs.device, reopens, DIRECT_ZOMBIE_ZERO_AVAIL_PERIODS,
                );
            }
            DirectLoss::CardGeneration => {
                let card_gen_reopens = obs.card_gen_reopens.fetch_add(1, Ordering::Relaxed) + 1;
                warn!(
                    "event=fanin.usb_direct.reopen device={} reason=card_generation \
                     card_gen_reopens={} (the open handle is dead while avail_update still \
                     returns 0; gadget rebuilt with no frames flowed)",
                    obs.device, card_gen_reopens,
                );
            }
        }
    }
    hand_retired_handle_to_opener(input, Some(pcm));
    DirectCapture::Absent {
        periods_until_retry: if device_lost {
            DIRECT_REOPEN_RETRY_PERIODS
        } else {
            0
        },
    }
}

/// Why a drain found the open handle dead:
///   - `DeviceLost`: an ALSA errno (ENODEV on a clean unplug, etc.).
///   - `Zombie`: avail exactly 0 for `DIRECT_ZOMBIE_ZERO_AVAIL_PERIODS` consecutive
///     drains AFTER frames had flowed.
///   - `CardGeneration`: the ~1 s liveness probe found the handle dead, which also
///     catches a rebuild before any frame flowed (STATUS counter `card_gen_reopens`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum DirectLoss {
    DeviceLost,
    Zombie,
    CardGeneration,
}

/// Drain the currently-available frames into the lane resampler. Bounded by
/// `RESAMPLER_MAX_READ_PERIODS`. EAGAIN stops the drain; EPIPE/ESTRPIPE recovers the
/// PCM and resets the resampler; any other errno is a device loss.
fn drain_direct_capture(
    pcm: &PCM,
    input: &mut Input,
    period_frames: usize,
) -> Result<(), DirectLoss> {
    let channels = CHANNELS as usize;
    let mut read_budget_remaining =
        period_frames.saturating_mul(RESAMPLER_MAX_READ_PERIODS as usize);
    // Only the drain-ENTRY reading is the standing dwell; later `avail_update`s reflect
    // drain progress.
    let mut drain_entry_recorded = false;

    while read_budget_remaining > 0 {
        let avail = match pcm.avail_update() {
            Ok(a) => a,
            Err(e) => match classify_pcm_errno(e.errno()) {
                PcmIoFate::WouldBlock => break,
                PcmIoFate::Xrun => {
                    recover_direct_xrun(pcm, input, e, "avail_update");
                    break;
                }
                PcmIoFate::Fatal => return Err(DirectLoss::DeviceLost),
            },
        };
        if !drain_entry_recorded {
            drain_entry_recorded = true;
            if let Some(obs) = &input.direct_obs {
                obs.drain_stats.record(avail);
                if avail == 0 {
                    let streak = obs.zero_avail_streak.fetch_add(1, Ordering::Relaxed) + 1;
                    let flowed = obs.frames_flowed_since_open.load(Ordering::Relaxed);
                    if zombie_handle_suspected(flowed, streak, DIRECT_ZOMBIE_ZERO_AVAIL_PERIODS) {
                        return Err(DirectLoss::Zombie);
                    }
                } else {
                    obs.zero_avail_streak.store(0, Ordering::Relaxed);
                    obs.frames_flowed_since_open.store(true, Ordering::Relaxed);
                }
                // Orthogonal to the zero-avail latch: this also catches a rebuild on a
                // handle that never carried a frame, and an attached-idle host cannot
                // trip it. A clean unplug never gets here, because `avail_update`
                // errors first.
                let drains = obs.drain_stats.count.load(Ordering::Relaxed);
                let last = obs.liveness_last_checked_drain.load(Ordering::Relaxed);
                if drains.saturating_sub(last) >= DIRECT_LIVENESS_PROBE_EVERY_PERIODS {
                    obs.liveness_last_checked_drain
                        .store(drains, Ordering::Relaxed);
                    if liveness_probe_dead(probe_direct_liveness(pcm)) {
                        return Err(DirectLoss::CardGeneration);
                    }
                }
            }
        }
        let want = resampler_read_budget_frames(avail, period_frames).min(read_budget_remaining);
        if want == 0 {
            break;
        }
        let mut remaining = want;
        let mut stop = false;
        while remaining > 0 && !stop {
            let to_read = remaining.min(DIRECT_PERIOD_FRAMES as usize);
            let samples = to_read * channels;
            let read_result = {
                let io = match pcm.io_i32() {
                    Ok(io) => io,
                    Err(_) => return Err(DirectLoss::DeviceLost),
                };
                io.readi(&mut input.direct_scratch[..samples])
            };
            match read_result {
                Ok(0) => {
                    stop = true;
                }
                Ok(n) => {
                    let got = n * channels;
                    input.obs.frames_read.fetch_add(n as u64, Ordering::Relaxed);
                    if let Some(r) = input.resampler.as_mut() {
                        // No `>> 16` anywhere on this route (#2223), so a hi-res host's
                        // low bits reach the sum.
                        r.push_input(&input.direct_scratch[..got]);
                    }
                    remaining = remaining.saturating_sub(n);
                    read_budget_remaining = read_budget_remaining.saturating_sub(n);
                    if n < to_read {
                        stop = true;
                    }
                }
                Err(e) => match classify_pcm_errno(e.errno()) {
                    PcmIoFate::WouldBlock => stop = true,
                    PcmIoFate::Xrun => {
                        recover_direct_xrun(pcm, input, e, "readi");
                        stop = true;
                    }
                    PcmIoFate::Fatal => return Err(DirectLoss::DeviceLost),
                },
            }
        }
        if stop {
            break;
        }
    }
    Ok(())
}

/// Best-effort: after a failed recover the next period's `avail_update` classifies the
/// handle. The resampler resets because an xrun is a discontinuity.
fn recover_direct_xrun(pcm: &PCM, input: &mut Input, error: alsa::Error, op: &'static str) {
    input.note_xrun(Some(op));
    if pcm.try_recover(error, true).is_ok() && pcm.state() != State::Running {
        let _ = pcm.start();
    }
    if let Some(r) = input.resampler.as_mut() {
        r.reset();
    }
}

/// Hand a retired gadget handle to the opener thread, which closes it and immediately
/// attempts the replacement open (#2533).
///
/// With no opener (its spawn failed at construction) the handle is closed here, on the
/// render thread: the only alternative to leaking the descriptor.
fn hand_retired_handle_to_opener(input: &mut Input, retire: Option<PCM>) {
    let device = direct_device(input);
    let open_period = direct_open_period(input);
    let queued = match input.direct_opener.as_mut() {
        Some(opener) => opener.request(retire, &device, open_period),
        None => {
            drop(retire);
            false
        }
    };
    if queued {
        if let Some(obs) = &input.direct_obs {
            obs.retries.fetch_add(1, Ordering::Relaxed);
        }
    }
}

/// From the lane's observability, seeded at construction, so a reopen uses the same
/// device as the initial open.
fn direct_device(input: &Input) -> String {
    input
        .direct_obs
        .as_ref()
        .map(|o| o.device.clone())
        .unwrap_or_default()
}

fn direct_open_period(input: &Input) -> u32 {
    input
        .direct_obs
        .as_ref()
        .map(|o| o.period_frames)
        .unwrap_or(DIRECT_PERIOD_FRAMES)
}

/// While `Absent`: adopt a finished open, or count the retry latch down and QUEUE the
/// next attempt when it reaches 0. Never blocks.
fn maybe_reopen_direct(direct: DirectCapture, input: &mut Input) -> DirectCapture {
    let DirectCapture::Absent {
        periods_until_retry,
    } = direct
    else {
        return direct;
    };
    if let Some(outcome) = input.direct_opener.as_mut().and_then(|o| o.poll()) {
        return adopt_open_outcome(outcome, input);
    }
    if periods_until_retry > 0 {
        return DirectCapture::Absent {
            periods_until_retry: periods_until_retry - 1,
        };
    }
    let device = direct_device(input);
    let open_period = direct_open_period(input);
    // A `None` opener stays Absent: an open here would block the render loop. `request`
    // is a no-op while one is already in flight.
    let queued = match input.direct_opener.as_mut() {
        Some(opener) => opener.request(None, &device, open_period),
        None => false,
    };
    if queued {
        if let Some(obs) = &input.direct_obs {
            obs.retries.fetch_add(1, Ordering::Relaxed);
        }
    }
    DirectCapture::Absent {
        periods_until_retry: DIRECT_REOPEN_RETRY_PERIODS,
    }
}

fn adopt_open_outcome(outcome: DirectOpenOutcome, input: &mut Input) -> DirectCapture {
    match outcome {
        DirectOpenOutcome::Opened {
            pcm,
            negotiated_buffer,
        } => {
            if let Some(obs) = &input.direct_obs {
                obs.present.store(true, Ordering::Relaxed);
                // A reopen can land back on a still-dead gadget. The fresh PCM must see
                // avail > 0 before another zombie verdict, which bounds reopens to one
                // per real rebuild.
                obs.frames_flowed_since_open.store(false, Ordering::Relaxed);
                // Re-based on the drain count, which never resets, so the first probe
                // on the fresh handle waits a full interval.
                obs.liveness_last_checked_drain.store(
                    obs.drain_stats.count.load(Ordering::Relaxed),
                    Ordering::Relaxed,
                );
                // A re-enumerated device could land a different (still valid) geometry.
                obs.buffer_frames
                    .store(negotiated_buffer as u64, Ordering::Relaxed);
                let opens = obs.opens.fetch_add(1, Ordering::Relaxed) + 1;
                info!(
                    "event=fanin.usb_direct.present device={} buffer_frames={} opens={} \
                     retries={} (reopened)",
                    obs.device,
                    negotiated_buffer,
                    opens,
                    obs.retries.load(Ordering::Relaxed),
                );
            }
            DirectCapture::Present(pcm)
        }
        DirectOpenOutcome::Failed { errno, detail } => {
            // Debug only: an unplugged host must not write to the journal every ~2 s.
            if let Some(obs) = &input.direct_obs {
                log::debug!(
                    "event=fanin.usb_direct.reopen_failed device={} errno={} detail={} \
                     (still absent; retrying ~every {} periods)",
                    obs.device,
                    errno,
                    detail,
                    DIRECT_REOPEN_RETRY_PERIODS,
                );
            }
            DirectCapture::Absent {
                periods_until_retry: DIRECT_REOPEN_RETRY_PERIODS,
            }
        }
    }
}

#[cfg(test)]
mod tests {
    //! The ABSENT-arm state machine. `DirectCapture::Present` carries a live
    //! `alsa::PCM`, so the transitions INTO it happen only on hardware.

    use super::*;

    use crate::mixer::pcm_open::lane_input;

    /// A device name no box has: the opener thread is REAL, and its `snd_pcm_open` can
    /// only ever fail.
    const TEST_DEVICE: &str = "hw:JtsAbsentGadget";

    /// The events an Absent lane sees other than the plain render period, which
    /// [`reopen_latch_spends_one_attempt_per_cadence`] owns.
    #[derive(Debug)]
    enum Step {
        /// The opener handed back a failed open.
        OpenFailed,
        /// A dead handle handed over for close + replacement open.
        Retire,
    }

    /// Shaped like `open_direct_input`'s gadget-absent-at-startup result.
    fn absent_lane(periods_until_retry: u64) -> Input {
        let obs = Arc::new(DirectObservability {
            device: TEST_DEVICE.to_string(),
            period_frames: DIRECT_PERIOD_FRAMES,
            ..Default::default()
        });
        let direct_opener = DirectOpener::spawn(Arc::clone(&obs)).unwrap();
        Input {
            direct: Some(DirectCapture::Absent {
                periods_until_retry,
            }),
            direct_opener: Some(direct_opener),
            direct_obs: Some(obs),
            ..lane_input(
                None,
                TEST_DEVICE,
                "usbsink",
                PERIOD_FRAMES,
                SAMPLE_RATE,
                None,
            )
        }
    }

    fn latch(state: &DirectCapture) -> u64 {
        match state {
            DirectCapture::Absent {
                periods_until_retry,
            } => *periods_until_retry,
            DirectCapture::Present(_) => panic!("no test step can reach Present without a device"),
        }
    }

    fn obs_of(input: &Input) -> &DirectObservability {
        input.direct_obs.as_ref().expect("direct lane")
    }

    #[test]
    fn absent_lane_transitions() {
        // (step, resulting latch, open attempts spent)
        for (step, expect_latch, expect_attempts) in [
            // The attempt was counted when it was queued.
            (Step::OpenFailed, DIRECT_REOPEN_RETRY_PERIODS, 1),
            // Close + replacement open travel as ONE request; the latch is the retiring
            // caller's to choose.
            (Step::Retire, 0, 1),
        ] {
            let mut input = absent_lane(0);
            // Production reaches either event only with one attempt queued.
            hand_retired_handle_to_opener(&mut input, None);
            let direct = input.direct.take().expect("direct lane");
            let next = match &step {
                Step::OpenFailed => adopt_open_outcome(
                    DirectOpenOutcome::Failed {
                        errno: libc::ENODEV,
                        detail: "no such gadget".to_string(),
                    },
                    &mut input,
                ),
                Step::Retire => direct,
            };
            assert_eq!(latch(&next), expect_latch, "{step:?}");
            let obs = obs_of(&input);
            assert_eq!(
                obs.retries.load(Ordering::Relaxed),
                expect_attempts,
                "{step:?}",
            );
            assert!(!obs.present.load(Ordering::Relaxed), "{step:?}");
            assert_eq!(obs.opens.load(Ordering::Relaxed), 0, "{step:?}");
        }
    }

    #[test]
    fn reopen_latch_spends_one_attempt_per_cadence() {
        // One render period each: only a latch at 0 queues an open.
        for (start, expect_latch, expect_attempts) in [
            (
                DIRECT_REOPEN_RETRY_PERIODS,
                DIRECT_REOPEN_RETRY_PERIODS - 1,
                0,
            ),
            (2, 1, 0),
            (1, 0, 0),
            (0, DIRECT_REOPEN_RETRY_PERIODS, 1),
        ] {
            let mut input = absent_lane(start);
            let direct = input.direct.take().expect("direct lane");
            let next = maybe_reopen_direct(direct, &mut input);
            assert_eq!(latch(&next), expect_latch, "latch from {start}");
            assert_eq!(
                obs_of(&input).retries.load(Ordering::Relaxed),
                expect_attempts,
                "attempts from {start}",
            );
        }
    }
}
