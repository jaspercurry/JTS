// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

//! Open-time only: the per-period read and render paths, and the error
//! classifier they share, stay with the mixer's work loop.

use alsa::pcm::Format;
use alsa::Direction;
use jasper_pcm::hw::{prepare_hw_params, BufferSize, HwRequest};

use super::*;

/// PCM sample format of the snd-aloop capture lanes: the program wire's own width.
///
/// snd-aloop pins both halves of a cable to one format, so the renderer aliases' slaves
/// in `deploy/alsa/asoundrc.jasper` declare the same width;
/// `tests/test_fanin_wiring.py` and `check_fanin_asound_wiring` pin that side.
pub(super) const LANE_CAPTURE_FORMAT: Format = Format::S32LE;

/// The direct capture buffer for an open period: the deep-buffer safety floor (≥
/// `DIRECT_BUFFER_MIN_PERIODS` periods AND ≥ `DIRECT_BUFFER_MIN_FRAMES`), rounded UP to
/// a whole period multiple because a fractional buffer would shear.
pub(super) fn resolve_direct_buffer_frames(period: u32) -> u32 {
    let by_periods = period.saturating_mul(DIRECT_BUFFER_MIN_PERIODS);
    let floor = by_periods.max(DIRECT_BUFFER_MIN_FRAMES);
    let period = period.max(1);
    floor.div_ceil(period).saturating_mul(period)
}

pub(super) fn open_input(
    pcm_name: &str,
    label: &str,
    config: &Config,
    resampler: Option<LaneResampler>,
) -> Result<Input> {
    // Non-blocking, so a silent renderer's substream cannot stall the work loop.
    let pcm = PCM::new(pcm_name, Direction::Capture, true)
        .with_context(|| format!("opening capture PCM {}", pcm_name))?;
    configure_pcm(&pcm, config, config.input_buffer_frames)
        .with_context(|| format!("configuring capture PCM {}", pcm_name))?;
    // Reads would block forever in the PREPARED state.
    pcm.start()
        .with_context(|| format!("starting capture PCM {}", pcm_name))?;
    Ok(lane_input(
        Some(pcm),
        pcm_name,
        label,
        config.period_frames,
        config.sample_rate,
        resampler,
    ))
}

/// The USB lane with `JASPER_FANIN_USB_DIRECT` off: no capture device. It renders
/// silence and keeps its roster slot, because mux addresses lanes by label.
pub(super) fn disabled_input(
    label: &str,
    config: &Config,
    resampler: Option<LaneResampler>,
) -> Input {
    lane_input(
        None,
        "",
        label,
        config.period_frames,
        config.sample_rate,
        resampler,
    )
}

/// `pcm_name` is what STATUS reports as this lane's device; empty when the lane opens
/// none.
pub(super) fn lane_input(
    pcm: Option<PCM>,
    pcm_name: &str,
    label: &str,
    period_frames: u32,
    sample_rate: u32,
    resampler: Option<LaneResampler>,
) -> Input {
    let period_samples = (period_frames as usize) * (CHANNELS as usize);
    Input {
        pcm,
        direct: None,
        direct_opener: None,
        label: label.to_string(),
        pcm_name: pcm_name.to_string(),
        read_buf: vec![0i32; period_samples],
        direct_scratch: Vec::new(),
        obs: Arc::default(),
        resampler,
        direct_obs: None,
        lane_fade: LaneFade::for_lane(label, sample_rate),
        xrun_log_suppressed: AtomicU64::new(0),
    }
}

/// Build the USB DIRECT lane. On a failed open the lane starts `Absent` and renders
/// silence with a bounded reopen retry, so a gadget-absent box never fails the daemon:
/// the "every input required" contract is exempted for this lane alone.
pub(super) fn open_direct_input(
    label: &str,
    config: &Config,
    resampler: Option<LaneResampler>,
) -> Input {
    let device = config.usb_direct_device.clone();
    let open_period = config.usb_direct_period_frames;
    let obs = Arc::new(DirectObservability {
        device: device.clone(),
        period_frames: open_period,
        ..Default::default()
    });
    // Seeded from the request and overwritten with the negotiated size on a successful
    // open; advisory while `present=false`.
    obs.buffer_frames.store(
        resolve_direct_buffer_frames(open_period) as u64,
        Ordering::Relaxed,
    );
    let direct = match open_direct_capture(&device, open_period) {
        Ok((pcm, negotiated_buffer)) => {
            obs.present.store(true, Ordering::Relaxed);
            obs.opens.fetch_add(1, Ordering::Relaxed);
            obs.buffer_frames
                .store(negotiated_buffer as u64, Ordering::Relaxed);
            info!(
                "event=fanin.usb_direct.present device={} period_frames={} buffer_frames={} (initial open) opens=1 retries=0",
                device, open_period, negotiated_buffer,
            );
            DirectCapture::Present(pcm)
        }
        Err(e) => {
            // The source is not advertised yet, the host is unplugged, or another
            // process holds hw:UAC2Gadget.
            warn!(
                "event=fanin.usb_direct.absent device={} errno={} detail={:#} (startup; will retry ~every {}s)",
                device,
                errno_of(&e),
                e,
                DIRECT_REOPEN_RETRY_PERIODS * (config.period_frames as u64) / (config.sample_rate.max(1) as u64),
            );
            DirectCapture::Absent {
                periods_until_retry: DIRECT_REOPEN_RETRY_PERIODS,
            }
        }
    };
    // Spawned before `main` calls `mlockall`. A spawn failure leaves the lane WITHOUT
    // self-heal rather than run a `snd_pcm_open` inside the render loop's 5.33 ms
    // period budget (#2533).
    let direct_opener = match direct_capture::DirectOpener::spawn(Arc::clone(&obs)) {
        Ok(opener) => Some(opener),
        Err(e) => {
            warn!(
                "event=fanin.usb_direct.opener_unavailable device={} detail={} — the gadget \
                 capture will NOT be reopened after a loss until fan-in restarts (audio \
                 unaffected; the lane renders silence)",
                device, e,
            );
            None
        }
    };
    let base = lane_input(
        None,
        &device,
        label,
        config.period_frames,
        config.sample_rate,
        resampler,
    );
    Input {
        direct: Some(direct),
        direct_opener,
        direct_obs: Some(obs),
        direct_scratch: vec![0i32; direct_narrow_scratch_samples()],
        ..base
    }
}

/// Open the USB DIRECT capture PCM with the hardware-validated gadget envelope,
/// deliberately NOT the aloop-tuned `configure_pcm`, which sets an exact buffer.
///
/// Returns the PCM and the buffer (frames) the kernel REALLY negotiated. On failure the
/// caller goes to the `Absent` state.
pub(super) fn open_direct_capture(
    device: &str,
    open_period: u32,
) -> std::result::Result<(PCM, u32), alsa::Error> {
    let want_buffer = resolve_direct_buffer_frames(open_period);
    let pcm = PCM::new(device, Direction::Capture, true)?;
    let negotiated_buffer;
    {
        let hwp = prepare_hw_params(
            &pcm,
            HwRequest {
                channels: u32::from(CHANNELS),
                sample_rate: SAMPLE_RATE,
                format: Format::S32LE,
                period_frames: open_period,
                buffer: BufferSize::Nearest(want_buffer),
            },
        )?;
        let rate = hwp.get_rate()?;
        let period = hwp.get_period_size()? as u32;
        let buffer = hwp.get_buffer_size()? as u32;
        pcm.hw_params(&hwp)?;
        // Rate/period MUST land exactly; the buffer may differ but must clear the
        // deep-buffer + alignment floor.
        if let Err(reason) = direct_open_params_ok(rate, period, buffer, open_period) {
            warn!(
                "event=fanin.usb_direct.open_rejected device={} rate={} period={} buffer={} reason={}",
                device, rate, period, buffer, reason,
            );
            // EINVAL = "negotiated an unusable geometry"; an errno keeps the caller's
            // Absent-path log shape consistent.
            return Err(alsa::Error::new("direct_open_params", libc::EINVAL));
        }
        if buffer != want_buffer {
            warn!(
                "event=fanin.usb_direct.buffer_near device={} requested_frames={} negotiated_frames={}",
                device, want_buffer, buffer,
            );
        }
        negotiated_buffer = buffer;
    }
    pcm.start()?;
    Ok((pcm, negotiated_buffer))
}

/// Validate the negotiated direct capture geometry; `Err` is the rejection reason. The
/// buffer must be a whole multiple of the period, since a fractional buffer would
/// shear.
pub(super) fn direct_open_params_ok(
    rate: u32,
    period: u32,
    buffer: u32,
    want_period: u32,
) -> std::result::Result<(), String> {
    if rate != SAMPLE_RATE {
        return Err(format!("rate {rate} != 48000"));
    }
    if period != want_period {
        return Err(format!("period {period} != {want_period}"));
    }
    let min_buffer = period
        .saturating_mul(DIRECT_BUFFER_MIN_PERIODS)
        .max(DIRECT_BUFFER_MIN_FRAMES);
    if buffer < min_buffer {
        return Err(format!(
            "buffer {buffer} < deep-buffer floor ({min_buffer}: max({}×period, {}))",
            DIRECT_BUFFER_MIN_PERIODS, DIRECT_BUFFER_MIN_FRAMES,
        ));
    }
    if period == 0 || buffer % period != 0 {
        return Err(format!("buffer {buffer} not period-aligned to {period}"));
    }
    Ok(())
}

pub(super) fn errno_of(e: &alsa::Error) -> i32 {
    e.errno()
}

fn configure_pcm(pcm: &PCM, config: &Config, buffer_frames: u32) -> Result<()> {
    let request = HwRequest {
        channels: u32::from(CHANNELS),
        sample_rate: config.sample_rate,
        format: LANE_CAPTURE_FORMAT,
        period_frames: config.period_frames,
        buffer: BufferSize::Exact(buffer_frames),
    };
    let hwp = prepare_hw_params(pcm, request)
        .with_context(|| format!("preparing capture HwParams {request:?}"))?;
    pcm.hw_params(&hwp).context("installing HwParams")?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn direct_open_params_accepts_bridge_envelope() {
        // Default geometry: the deep-buffer floor.
        assert!(direct_open_params_ok(48_000, 256, 768, 256).is_ok());
        // Open period 64 with a DEEP buffer (12 periods).
        assert!(direct_open_params_ok(48_000, 64, 768, 64).is_ok());
        // Larger than the floor, period-aligned.
        assert!(direct_open_params_ok(48_000, 256, 1024, 256).is_ok());
    }

    #[test]
    fn direct_open_params_rejects_off_envelope() {
        assert!(direct_open_params_ok(48_000, 256, 768, 256).is_ok());
        // Wrong rate.
        assert!(direct_open_params_ok(44_100, 256, 768, 256).is_err());
        // Negotiated period drifted from the requested one.
        assert!(direct_open_params_ok(48_000, 128, 768, 256).is_err());
        // Buffer below the 768-frame deep floor.
        assert!(direct_open_params_ok(48_000, 256, 512, 256).is_err());
        // Buffer not period-aligned.
        assert!(direct_open_params_ok(48_000, 256, 700, 256).is_err());
        // A shallow 2-period buffer at period 64 (128 frames) clears 2×period
        // but not the deep floor.
        assert!(direct_open_params_ok(48_000, 64, 128, 64).is_err());
    }

    #[test]
    fn resolve_direct_buffer_frames_holds_deep_floor() {
        // Default period lands exactly on the 768-frame floor.
        assert_eq!(resolve_direct_buffer_frames(256), 768);
        // Floored by the 768 frames (12 periods).
        assert_eq!(resolve_direct_buffer_frames(64), 768);
        // Driven by the 3-period floor.
        assert_eq!(resolve_direct_buffer_frames(512), 1536);
        assert_eq!(resolve_direct_buffer_frames(320), 960);
        // 768 is not a whole multiple of 200, so it rounds UP.
        assert_eq!(resolve_direct_buffer_frames(200), 800);
        for p in [32u32, 64, 128, 200, 256, 320, 512, 1024] {
            let b = resolve_direct_buffer_frames(p);
            assert!(
                direct_open_params_ok(48_000, p, b, p).is_ok(),
                "resolved buffer {b} must validate at period {p}",
            );
        }
    }
}
