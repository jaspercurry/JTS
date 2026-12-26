// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

//! The USB direct lane's period-by-period behavior: state machine, drain and recovery.
//! The mixer owns the shared ALSA primitives.

use std::sync::mpsc::{channel, Receiver, SendError, Sender, TryRecvError};

use alsa::pcm::{Frames, State};
use jasper_pcm::SAMPLE_RATE;

use super::pcm_open::{open_direct_capture, resolve_direct_buffer_frames};
use super::*;
use crate::config::{periods_for_ms, PERIOD_FRAMES};
use crate::lane_resampler::{DecayParams, LaneResampler};

/// The compile-time DEFAULT open period of the USB DIRECT capture. Hardware-proven on
/// the UAC2 gadget: S32_LE 2ch 48k, period 256, buffer ~768 (near).
/// `Config::usb_direct_period_frames` resolves `JASPER_FANIN_USB_DIRECT_PERIOD_FRAMES`
/// against it.
///
/// It also caps one `readi` chunk and sizes the chunk scratch, whatever open period is
/// negotiated.
pub(crate) const DIRECT_PERIOD_FRAMES: u32 = 256;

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

impl DirectObservability {
    /// The STATUS `direct.health` token, read by `jasper/fanin/status.py`.
    ///
    /// INSTANTANEOUS: the self-heal reopen resets the zombie streak, so `broken` is a
    /// brief live window. The cumulative `reopens` / `card_gen_reopens` counters carry
    /// the durable evidence.
    pub(crate) fn health(&self) -> &'static str {
        let flowed = self.frames_flowed_since_open.load(Ordering::Relaxed);
        if zombie_handle_suspected(flowed, self.zero_avail_streak.load(Ordering::Relaxed)) {
            "broken"
        } else if flowed && self.present.load(Ordering::Relaxed) {
            "capturing"
        } else {
            // No host, (re)opening, or attached and silent: all healthy.
            "idle"
        }
    }
}

/// One sample per [`DirectLane::drain`] call: the `avail_update()` reading at drain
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

/// The USB DIRECT lane. Its S32_LE audio goes unnarrowed into the resampler (#2223).
pub(crate) struct DirectLane {
    capture: DirectCapture,
    /// `None` if its thread could not be spawned: the lane then never reopens.
    opener: Option<DirectOpener>,
    /// One chunk of the drain: [`DIRECT_PERIOD_FRAMES`], whatever the render period is.
    /// Allocated here, because the render thread must not allocate.
    scratch: Vec<i32>,
    pub(crate) resampler: LaneResampler,
    pub(crate) obs: Arc<DirectObservability>,
}

/// Presence is dynamic: a UAC2 gadget comes and goes with the host cable. `Absent`
/// (never opened, unplugged, or a runtime loss) renders silence, and its reopen retry
/// is counted in render periods, never on a wall clock.
enum DirectCapture {
    Present(PCM),
    Absent { periods_until_retry: u64 },
}

/// `alsa::Error` does not cross the channel, only the two fields the caller reports.
enum DirectOpenOutcome {
    Opened { pcm: PCM, negotiated_buffer: u32 },
    Failed { errno: i32, detail: String },
}

impl DirectOpenOutcome {
    /// Blocks on the device.
    fn of_open(obs: &DirectObservability) -> Self {
        match open_direct_capture(&obs.device, obs.period_frames) {
            Ok((pcm, negotiated_buffer)) => Self::Opened {
                pcm,
                negotiated_buffer,
            },
            Err(e) => Self::Failed {
                errno: e.errno(),
                detail: format!("{e:#}"),
            },
        }
    }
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
struct DirectOpener {
    /// Each request is one open, after the close of the dead handle it carries. `Drop`
    /// on a `PCM` is `snd_pcm_close`, a blocking device call.
    req_tx: Sender<Option<PCM>>,
    res_rx: Receiver<DirectOpenOutcome>,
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
    fn spawn(obs: Arc<DirectObservability>) -> std::io::Result<Self> {
        let (req_tx, req_rx) = channel::<Option<PCM>>();
        let (res_tx, res_rx) = channel::<DirectOpenOutcome>();
        let opened = Arc::clone(&obs);
        jasper_daemon::spawn_helper("fanin-direct-opener".into(), move || {
            while let Ok(retired) = req_rx.recv() {
                // First: some gadget rebuilds refuse a second open while the old fd is
                // still open.
                drop(retired);
                let outcome = DirectOpenOutcome::of_open(&opened);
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

    /// Queue one retire+open, unless a request is already outstanding or the thread is
    /// gone. Never blocks.
    ///
    /// **Never drops a `PCM`**: a handle it cannot hand over is parked (see
    /// [`parked`](Self::parked)) and offered again on the next call.
    fn request(&mut self, retire: Option<PCM>) {
        self.parked.extend(retire);
        if self.in_flight {
            return;
        }
        // Carry one parked handle per request; any second one waits for the next.
        match self.req_tx.send(self.parked.pop()) {
            Ok(()) => {
                self.in_flight = true;
                self.obs.retries.fetch_add(1, Ordering::Relaxed);
            }
            // `SendError` owns the request; letting it drop here would close the handle
            // on the render thread.
            Err(SendError(unsent)) => self.parked.extend(unsent),
        }
        self.publish_pending();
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
            Err(TryRecvError::Empty) => None,
            Err(TryRecvError::Disconnected) => {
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

impl DirectLane {
    /// Without its gadget the lane starts `Absent` and renders silence with a bounded
    /// reopen retry, so a box that has none never fails the daemon.
    pub(super) fn open(label: &str, config: &Config) -> Result<Self> {
        let period_frames = config.usb_direct_period_frames;
        let obs = Arc::new(DirectObservability {
            device: config.usb_direct_device.clone(),
            period_frames,
            // The request; a successful open stores what the kernel negotiated.
            buffer_frames: AtomicU64::new(resolve_direct_buffer_frames(period_frames).into()),
            ..Default::default()
        });
        let first = DirectOpenOutcome::of_open(&obs);
        if let DirectOpenOutcome::Failed { errno, detail } = &first {
            // The source is not advertised yet, the host is unplugged, or another
            // process holds hw:UAC2Gadget.
            warn!(
                "event=fanin.usb_direct.absent device={} errno={errno} detail={detail} \
                 (startup; will retry ~every {}s)",
                obs.device,
                DIRECT_RECOVERY_MS / 1_000,
            );
        }
        // Spawned before `main` calls `mlockall`. A spawn failure leaves the lane WITHOUT
        // self-heal rather than run a `snd_pcm_open` inside the render loop's 5.33 ms
        // period budget (#2533).
        let opener = DirectOpener::spawn(Arc::clone(&obs))
            .inspect_err(|e| {
                warn!(
                    "event=fanin.usb_direct.opener_unavailable device={} detail={e} — the \
                     gadget capture will NOT be reopened after a loss until fan-in restarts \
                     (audio unaffected; the lane renders silence)",
                    obs.device,
                );
            })
            .ok();
        let mut lane = Self {
            capture: DirectCapture::Absent {
                periods_until_retry: 0,
            },
            opener,
            scratch: vec![0i32; (DIRECT_PERIOD_FRAMES as usize) * (CHANNELS as usize)],
            resampler: build_lane_resampler(label, config)?,
            obs,
        };
        lane.capture = lane.adopt_open_outcome(first);
        Ok(lane)
    }

    /// Drain the gadget capture into the resampler, then render exactly one DAC-paced
    /// period into `read_buf`. Returns the real (non-silence) frames rendered:
    /// `period_frames` when the resampler is locked, `0` while priming/absent.
    ///
    /// Never an `Err`: a device loss takes the lane to `Absent`, so the daemon keeps
    /// running.
    pub(super) fn read_and_render(
        &mut self,
        read_buf: &mut [i32],
        label: &str,
        lane: &LaneObservability,
        period_frames: usize,
    ) -> usize {
        let capture = std::mem::replace(
            &mut self.capture,
            DirectCapture::Absent {
                periods_until_retry: 0,
            },
        );
        self.capture = match capture {
            DirectCapture::Present(pcm) => match self.drain(&pcm, label, lane, period_frames) {
                Ok(()) => DirectCapture::Present(pcm),
                Err(loss) => self.retire(pcm, loss),
            },
            DirectCapture::Absent {
                periods_until_retry,
            } => self.maybe_reopen(periods_until_retry),
        };
        self.resampler.render_period(read_buf)
    }

    /// Retire a dead handle: the lane goes `Absent`, and the opener thread closes the
    /// handle and at once attempts the replacement open (#2533).
    ///
    /// Only a device loss waits before the retry: the two reopens are live rebuilds, and
    /// the detection has already cost ~1-2 s.
    fn retire(&mut self, pcm: PCM, loss: DirectLoss) -> DirectCapture {
        let obs = &self.obs;
        obs.present.store(false, Ordering::Relaxed);
        obs.zero_avail_streak.store(0, Ordering::Relaxed);
        obs.frames_flowed_since_open.store(false, Ordering::Relaxed);
        match loss {
            DirectLoss::DeviceLost => {
                self.resampler.reset();
                warn!(
                    "event=fanin.usb_direct.absent device={} reason=runtime_loss \
                     (will retry ~every {} periods)",
                    obs.device, DIRECT_REOPEN_RETRY_PERIODS,
                );
            }
            DirectLoss::Zombie => {
                self.resampler.reopen();
                let reopens = obs.reopens.fetch_add(1, Ordering::Relaxed) + 1;
                warn!(
                    "event=fanin.usb_direct.reopen device={} reason=zombie_handle reopens={} \
                     (avail=0 for ~{} periods after frames flowed; gadget rebuilt underneath)",
                    obs.device, reopens, DIRECT_ZOMBIE_ZERO_AVAIL_PERIODS,
                );
            }
            DirectLoss::CardGeneration => {
                self.resampler.reopen();
                let card_gen_reopens = obs.card_gen_reopens.fetch_add(1, Ordering::Relaxed) + 1;
                warn!(
                    "event=fanin.usb_direct.reopen device={} reason=card_generation \
                     card_gen_reopens={} (the open handle is dead while avail_update still \
                     returns 0; gadget rebuilt with no frames flowed)",
                    obs.device, card_gen_reopens,
                );
            }
        }
        match &mut self.opener {
            Some(opener) => opener.request(Some(pcm)),
            // Closed here, on the render thread: the only alternative to leaking the
            // descriptor.
            None => drop(pcm),
        }
        DirectCapture::Absent {
            periods_until_retry: if loss == DirectLoss::DeviceLost {
                DIRECT_REOPEN_RETRY_PERIODS
            } else {
                0
            },
        }
    }

    /// Drain the currently-available frames into the lane resampler. Bounded by
    /// `RESAMPLER_MAX_READ_PERIODS`. EAGAIN stops the drain; EPIPE/ESTRPIPE recovers the
    /// PCM and resets the resampler; any other errno is a device loss.
    fn drain(
        &mut self,
        pcm: &PCM,
        label: &str,
        lane: &LaneObservability,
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
                        self.recover_xrun(pcm, label, lane, e, "avail_update");
                        break;
                    }
                    PcmIoFate::Fatal => return Err(DirectLoss::DeviceLost),
                },
            };
            if !drain_entry_recorded {
                drain_entry_recorded = true;
                let obs = &self.obs;
                obs.drain_stats.record(avail);
                if avail == 0 {
                    let streak = obs.zero_avail_streak.fetch_add(1, Ordering::Relaxed) + 1;
                    let flowed = obs.frames_flowed_since_open.load(Ordering::Relaxed);
                    if zombie_handle_suspected(flowed, streak) {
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
                    if liveness_probe_dead(pcm.status().ok().map(|s| s.get_state())) {
                        return Err(DirectLoss::CardGeneration);
                    }
                }
            }
            let want =
                resampler_read_budget_frames(avail, period_frames).min(read_budget_remaining);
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
                    io.readi(&mut self.scratch[..samples])
                };
                match read_result {
                    Ok(0) => {
                        stop = true;
                    }
                    Ok(n) => {
                        let got = n * channels;
                        lane.frames_read.fetch_add(n as u64, Ordering::Relaxed);
                        // No `>> 16` anywhere on this route (#2223), so a hi-res host's low
                        // bits reach the sum.
                        self.resampler.push_input(&self.scratch[..got]);
                        remaining = remaining.saturating_sub(n);
                        read_budget_remaining = read_budget_remaining.saturating_sub(n);
                        if n < to_read {
                            stop = true;
                        }
                    }
                    Err(e) => match classify_pcm_errno(e.errno()) {
                        PcmIoFate::WouldBlock => stop = true,
                        PcmIoFate::Xrun => {
                            self.recover_xrun(pcm, label, lane, e, "readi");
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
    fn recover_xrun(
        &mut self,
        pcm: &PCM,
        label: &str,
        lane: &LaneObservability,
        error: alsa::Error,
        op: &'static str,
    ) {
        lane.note_xrun(label, op);
        if pcm.try_recover(error, true).is_ok() && pcm.state() != State::Running {
            let _ = pcm.start();
        }
        self.resampler.reset();
    }

    /// While `Absent`: adopt a finished open, or count the retry latch down and QUEUE the
    /// next attempt when it reaches 0. Never blocks.
    fn maybe_reopen(&mut self, periods_until_retry: u64) -> DirectCapture {
        if let Some(outcome) = self.opener.as_mut().and_then(DirectOpener::poll) {
            return self.adopt_open_outcome(outcome);
        }
        if periods_until_retry > 0 {
            return DirectCapture::Absent {
                periods_until_retry: periods_until_retry - 1,
            };
        }
        // Without an opener the lane stays Absent: an open here would block the render loop.
        if let Some(opener) = &mut self.opener {
            opener.request(None);
        }
        DirectCapture::Absent {
            periods_until_retry: DIRECT_REOPEN_RETRY_PERIODS,
        }
    }

    fn adopt_open_outcome(&mut self, outcome: DirectOpenOutcome) -> DirectCapture {
        let obs = &self.obs;
        match outcome {
            DirectOpenOutcome::Opened {
                pcm,
                negotiated_buffer,
            } => {
                obs.present.store(true, Ordering::Relaxed);
                // A reopen can land back on a still-dead gadget. The fresh PCM must see
                // avail > 0 before another zombie verdict, which bounds reopens to one per
                // real rebuild.
                obs.frames_flowed_since_open.store(false, Ordering::Relaxed);
                // Re-based on the drain count, which never resets, so the first probe on the
                // fresh handle waits a full interval.
                obs.liveness_last_checked_drain.store(
                    obs.drain_stats.count.load(Ordering::Relaxed),
                    Ordering::Relaxed,
                );
                // A re-enumerated device could land a different (still valid) geometry.
                obs.buffer_frames
                    .store(negotiated_buffer as u64, Ordering::Relaxed);
                let opens = obs.opens.fetch_add(1, Ordering::Relaxed) + 1;
                info!(
                    "event=fanin.usb_direct.present device={} period_frames={} buffer_frames={} \
                 opens={} retries={}",
                    obs.device,
                    obs.period_frames,
                    negotiated_buffer,
                    opens,
                    obs.retries.load(Ordering::Relaxed),
                );
                DirectCapture::Present(pcm)
            }
            DirectOpenOutcome::Failed { errno, detail } => {
                // Debug only: an unplugged host must not write to the journal every ~2 s.
                log::debug!(
                    "event=fanin.usb_direct.reopen_failed device={} errno={} detail={} \
                 (still absent; retrying ~every {} periods)",
                    obs.device,
                    errno,
                    detail,
                    DIRECT_REOPEN_RETRY_PERIODS,
                );
                DirectCapture::Absent {
                    periods_until_retry: DIRECT_REOPEN_RETRY_PERIODS,
                }
            }
        }
    }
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
    let decay_params = DecayParams {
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

#[cfg(test)]
mod tests {
    //! `DirectCapture::Present` carries a live `alsa::PCM`, so the transitions INTO it
    //! happen only on hardware.

    use super::*;

    const TEST_PERIOD: i64 = PERIOD_FRAMES as i64;

    /// A device name no box has: the opener thread is REAL, and its `snd_pcm_open` can
    /// only ever fail.
    const TEST_DEVICE: &str = "hw:JtsAbsentGadget";

    /// A lane whose gadget is absent since startup.
    fn absent_lane() -> DirectLane {
        let obs = Arc::new(DirectObservability {
            device: TEST_DEVICE.to_string(),
            period_frames: DIRECT_PERIOD_FRAMES,
            ..Default::default()
        });
        DirectLane {
            capture: DirectCapture::Absent {
                periods_until_retry: 0,
            },
            opener: Some(DirectOpener::spawn(Arc::clone(&obs)).unwrap()),
            scratch: Vec::new(),
            resampler: LaneResampler::new(
                CHANNELS as usize,
                PERIOD_FRAMES,
                SAMPLE_RATE,
                512,
                PERIOD_FRAMES as usize,
                500.0,
                8_192,
                DecayParams::disabled(),
            )
            .unwrap(),
            obs,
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
    fn a_failed_open_waits_one_cadence() {
        let mut lane = absent_lane();
        lane.opener.as_mut().unwrap().request(None);
        let next = lane.adopt_open_outcome(DirectOpenOutcome::Failed {
            errno: libc::ENODEV,
            detail: "no such gadget".to_string(),
        });
        assert_eq!(latch(&next), DIRECT_REOPEN_RETRY_PERIODS);
        assert_eq!(lane.obs.retries.load(Ordering::Relaxed), 1);
        assert_eq!(lane.obs.opens.load(Ordering::Relaxed), 0);
        assert_eq!(lane.obs.health(), "idle");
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
            let mut lane = absent_lane();
            assert_eq!(
                latch(&lane.maybe_reopen(start)),
                expect_latch,
                "latch from {start}"
            );
            assert_eq!(
                lane.obs.retries.load(Ordering::Relaxed),
                expect_attempts,
                "attempts from {start}",
            );
        }
    }
}
