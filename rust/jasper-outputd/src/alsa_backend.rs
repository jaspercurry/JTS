// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

//! ALSA transport for outputd: the DAC playback stream, which blocks and owns timing.
//! It opens no content PCM; content comes over the SHM ring (ADR-0100).

use alsa::pcm::{Access, Format, HwParams, State, IO, PCM};
use alsa::Direction;
use anyhow::{Context, Result};
use jasper_pcm::hw::{is_xrun_errno, prepare_hw_params, BufferSize, HwRequest};

use crate::config::{
    Config, CHIP_REF_BUFFER_FRAMES, CHIP_REF_PERIOD_FRAMES, CHIP_REF_SAMPLE_RATE, CONTENT_FORMAT,
};
use crate::types::{narrow_period, narrow_period_i24_le, SampleFormat};
use jasper_pcm::{ProgramSample, CHANNELS, SAMPLE_RATE};

const MAX_RECOVERIES_PER_PERIOD: u32 = 3;

/// What the write loop does after one recovery attempt.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum XrunAction {
    Continue,
    /// The budget is spent: bail into the unit's exit-1 restart ladder.
    GiveUp,
}

/// Call after recovery and increment: the fourth attempt gives up before
/// another write. Zero-frame writes consume the same per-period budget.
pub(crate) fn xrun_policy(recoveries_so_far_including_this_one: u32) -> XrunAction {
    if recoveries_so_far_including_this_one > MAX_RECOVERIES_PER_PERIOD {
        XrunAction::GiveUp
    } else {
        XrunAction::Continue
    }
}

/// Periods of silence to queue before `snd_pcm_start`: one period BELOW a full buffer
/// (floor 1). `manual_start` sets `start_threshold = buffer_frames`, so a full buffer
/// would make ALSA start the stream by itself.
pub fn prime_periods(buffer_frames: u32, period_frames: u32) -> u32 {
    if period_frames == 0 {
        return 1;
    }
    ((buffer_frames / period_frames).saturating_sub(1)).max(1)
}

/// The single mapping into ALSA's own formats. alsa-rs spells `SND_PCM_FORMAT_S24_3LE`
/// (three packed bytes) `Format::S243LE`; `Format::S24LE` is the same 24 bits inside a
/// 4-byte word, a different wire.
fn alsa_format(format: SampleFormat) -> Format {
    match format {
        SampleFormat::S16Le => Format::S16LE,
        SampleFormat::S24_3Le => Format::S243LE,
        SampleFormat::S32Le => Format::S32LE,
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct NegotiatedPcm {
    pub sample_rate: u32,
    pub channels: u32,
    pub period_frames: u32,
    pub buffer_frames: u32,
}

#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct IoCounters {
    pub dac_frames_written: u64,
    pub dac_xrun_count: u64,
}

pub struct AlsaBackend {
    dac: PCM,
    pub dac_pcm: String,
    pub dac_negotiated: NegotiatedPcm,
    counters: IoCounters,
    /// JASPER_OUTPUTD_ACTIVE_CHANNELS sets the lane width; reference/chip-ref stays stereo.
    content_channels: u16,
    /// The format outputd's own client edge installed (see `configure_pcm`'s readback);
    /// `/state` reports it as `dac.format`.
    dac_format: SampleFormat,
    /// Allocated at open, never resized on the audio path.
    dac_channel_buf: Vec<ProgramSample>,
    dac_narrow_buf: Vec<i16>,
    dac_pack_buf: Vec<u8>,
}

/// Marker for a startup fault that a restart cannot repair (a final sink that refuses the
/// declared format, or a box that declared no ring); `main` downcasts it into the
/// EX_CONFIG 78 park instead of restart-looping into `StartLimitAction=reboot`.
#[derive(Debug)]
pub struct FinalSinkStartupConfigError;

impl std::fmt::Display for FinalSinkStartupConfigError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "final sink startup configuration fault")
    }
}

impl std::error::Error for FinalSinkStartupConfigError {}

fn alsa_errno(error: &anyhow::Error) -> Option<i32> {
    error.downcast_ref::<alsa::Error>().map(alsa::Error::errno)
}

/// Marks a refusal: a readback mismatch, or ALSA's `EINVAL` (this device does not take
/// what outputd asked for) or `ENOENT` (no such PCM). Every other errno is a driver fault,
/// which a restart or a reboot can clear. See ADR-0487.
fn final_sink_startup<T>(result: Result<T>) -> Result<T> {
    result.map_err(|error| match alsa_errno(&error) {
        None | Some(libc::EINVAL | libc::ENOENT) => error.context(FinalSinkStartupConfigError),
        Some(_) => error,
    })
}

impl AlsaBackend {
    pub fn new(config: &Config) -> Result<Self> {
        let dac = final_sink_startup(
            PCM::new(&config.dac_pcm, Direction::Playback, false)
                .with_context(|| format!("opening outputd DAC PCM {}", config.dac_pcm)),
        )?;
        let dac_negotiated = final_sink_startup(
            configure_pcm(PcmConfig {
                role: "dac",
                pcm_name: &config.dac_pcm,
                pcm: &dac,
                sample_rate: SAMPLE_RATE,
                period_frames: config.period_frames,
                channels: config.content_channels,
                negotiate_channels: true,
                format: config.declared_dac_format,
                buffer_frames: config.dac_buffer_frames,
                manual_start: true,
            })
            .with_context(|| format!("configuring outputd DAC PCM {}", config.dac_pcm)),
        )?;

        // `format=` is the DAC edge, `content_format=` the ring's wire. Operators and
        // journal-grep recipes read these keys; keep them stable.
        log::info!(
            "event=outputd.alsa.opened content_source=shm_ring content_format={} dac_pcm={} channels={} dac_channels={} sample_rate={} dac_period_frames={} dac_buffer_frames={} format={}",
            CONTENT_FORMAT.as_str(),
            config.dac_pcm,
            config.content_channels,
            dac_negotiated.channels,
            dac_negotiated.sample_rate,
            dac_negotiated.period_frames,
            dac_negotiated.buffer_frames,
            config.declared_dac_format.as_str()
        );

        Ok(Self {
            dac,
            dac_pcm: config.dac_pcm.clone(),
            dac_negotiated,
            counters: IoCounters::default(),
            content_channels: config.content_channels,
            // Checked by `configure_pcm`'s readback.
            dac_format: config.declared_dac_format,
            dac_channel_buf: channel_pad_staging(
                config.period_frames,
                config.content_channels,
                dac_negotiated.channels,
            ),
            dac_narrow_buf: s16_staging(
                config.declared_dac_format,
                config.period_frames,
                dac_negotiated.channels,
            ),
            dac_pack_buf: i24_packed_staging(
                config.declared_dac_format,
                config.period_frames,
                dac_negotiated.channels,
            ),
        })
    }

    pub fn content_channels(&self) -> u16 {
        self.content_channels
    }

    /// The format outputd's own client edge installed (readback-checked at open).
    pub fn dac_format(&self) -> SampleFormat {
        self.dac_format
    }

    pub fn counters(&self) -> IoCounters {
        self.counters
    }

    pub fn start_dac(&self) -> Result<()> {
        if self.dac.state() != State::Running {
            self.dac.start().context("starting outputd DAC PCM")?;
        }
        Ok(())
    }

    pub fn write_dac_period(&mut self, samples: &[ProgramSample]) -> Result<()> {
        let channels = self.dac_negotiated.channels as usize;
        let samples = pad_dac_channels(
            samples,
            self.content_channels as usize,
            channels,
            &mut self.dac_channel_buf,
        )?;
        let frames_total = samples.len() / channels;
        match self.dac_format {
            SampleFormat::S16Le => {
                narrow_period(samples, &mut self.dac_narrow_buf)?;
                let io = self
                    .dac
                    .io_i16()
                    .context("getting i16 IO handle for outputd DAC")?;
                write_dac_frames(
                    &io,
                    &self.dac,
                    &self.dac_pcm,
                    &self.dac_narrow_buf,
                    channels,
                    &mut self.counters.dac_xrun_count,
                )?;
            }
            // The packed edge hands ALSA BYTES; `IO::writei` counts frames with
            // `snd_pcm_bytes_to_frames` on the byte length. `io_bytes()` does NOT
            // verify the installed format as `io_i16`/`io_i32` do, so this path relies
            // on the open-time `verify_dac_format`. One element is a byte, so the
            // stride is `channels * 3`; `channels` would advance at a third of the rate
            // and re-send most of every period.
            SampleFormat::S24_3Le => {
                narrow_period_i24_le(samples, &mut self.dac_pack_buf)?;
                let io = self.dac.io_bytes();
                write_dac_frames(
                    &io,
                    &self.dac,
                    &self.dac_pcm,
                    &self.dac_pack_buf,
                    channels * jasper_pcm::I24_LE_BYTES_PER_SAMPLE,
                    &mut self.counters.dac_xrun_count,
                )?;
            }
            SampleFormat::S32Le => {
                let io = self
                    .dac
                    .io_i32()
                    .context("getting i32 IO handle for outputd DAC")?;
                write_dac_frames(
                    &io,
                    &self.dac,
                    &self.dac_pcm,
                    samples,
                    channels,
                    &mut self.counters.dac_xrun_count,
                )?;
            }
        }
        self.counters.dac_frames_written += frames_total as u64;
        Ok(())
    }

    pub fn dac_delay_frames(&self) -> Result<u64> {
        let delay = self
            .dac
            .delay()
            .context("reading outputd DAC playback delay")?;
        Ok(delay.max(0) as u64)
    }
}

pub fn open_playback_pcm(
    role: &str,
    pcm_name: &str,
    sample_rate: u32,
    period_frames: u32,
    buffer_frames: u32,
) -> Result<(PCM, NegotiatedPcm)> {
    let pcm = PCM::new(pcm_name, Direction::Playback, false)
        .with_context(|| format!("opening outputd {role} playback PCM {pcm_name}"))?;
    let negotiated = configure_pcm(PcmConfig {
        role,
        pcm_name,
        pcm: &pcm,
        sample_rate,
        period_frames,
        channels: CHANNELS,
        negotiate_channels: false,
        // The chip reference's native contract is 16 kHz/2ch/S16_LE
        // (`validate_chip_ref_geometry`).
        format: SampleFormat::S16Le,
        buffer_frames,
        manual_start: false,
    })
    .with_context(|| format!("configuring outputd {role} playback PCM {pcm_name}"))?;
    Ok((pcm, negotiated))
}

struct PcmConfig<'a> {
    role: &'a str,
    pcm_name: &'a str,
    pcm: &'a PCM,
    sample_rate: u32,
    period_frames: u32,
    channels: u16,
    negotiate_channels: bool,
    format: SampleFormat,
    buffer_frames: u32,
    /// See [`start_threshold_frames`].
    manual_start: bool,
}

/// Where ALSA starts a stream by itself. A manual-start role (every DAC role)
/// primes below a full buffer and calls `snd_pcm_start`. The chip reference
/// starts once one period is queued: every frame queued ahead of it is lead the
/// reference gives up against the speaker (#5729).
fn start_threshold_frames(manual_start: bool, negotiated: NegotiatedPcm) -> u32 {
    if manual_start {
        negotiated.buffer_frames
    } else {
        negotiated.period_frames
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
struct PcmGeometry {
    sample_rate: u32,
    channels: u32,
    format: Format,
    access: Access,
    period_frames: u32,
    buffer_frames: u32,
}

/// Tries the next width only after `EINVAL`, a refusal of the width. A driver fault would
/// fail at each width, and the last refusal would hide its errno.
fn first_accepted_dac_channels<T>(
    lane_channels: u32,
    max_channels: u32,
    mut accepts: impl FnMut(u32) -> Result<T>,
) -> Result<T> {
    // DACs that only open wider than the ring maximum are out of scope and fail closed.
    let max_channels = max_channels.min(jasper_ring::MAX_RING_CHANNELS);
    let mut result = Err(anyhow::anyhow!("no DAC channel count attempted"));
    for width in lane_channels..=max_channels {
        result = accepts(width);
        if !matches!(&result, Err(error) if alsa_errno(error) == Some(libc::EINVAL)) {
            return result;
        }
    }
    result.with_context(|| {
        format!("no DAC channel count installed in {lane_channels}..={max_channels}")
    })
}

fn configure_pcm(config: PcmConfig<'_>) -> Result<NegotiatedPcm> {
    let PcmConfig {
        role,
        pcm_name,
        pcm,
        sample_rate,
        period_frames,
        channels,
        negotiate_channels,
        format,
        buffer_frames,
        manual_start,
    } = config;
    let requested_format = alsa_format(format);
    let negotiated;
    {
        let install = |channels| -> Result<HwParams<'_>> {
            let request = HwRequest {
                channels,
                sample_rate,
                format: requested_format,
                period_frames,
                buffer: BufferSize::Exact(buffer_frames),
            };
            let hwp = prepare_hw_params(pcm, request)
                .with_context(|| format!("preparing {role} HwParams {request:?}"))?;
            pcm.hw_params(&hwp).context("installing HwParams")?;
            Ok(hwp)
        };
        let hwp = if negotiate_channels {
            // ASoC hw_params callbacks, not constraint intervals, define the accept-set; failed installs leave OPEN, so retries are safe.
            first_accepted_dac_channels(
                u32::from(channels),
                jasper_ring::MAX_RING_CHANNELS,
                install,
            )?
        } else {
            install(u32::from(channels))?
        };
        negotiated = NegotiatedPcm {
            sample_rate: hwp.get_rate().context("get_rate")?,
            channels: hwp.get_channels().context("get_channels")?,
            period_frames: hwp.get_period_size().context("get_period_size")? as u32,
            buffer_frames: hwp.get_buffer_size().context("get_buffer_size")? as u32,
        };
    }
    if is_final_edge_role(role) {
        // `hw_params_current` returns the CLIENT-side params. On a raw `hw:` device
        // that IS the hardware edge; through a `plug` it would agree BY CONSTRUCTION.
        // tests/test_outputd_wiring.py::test_every_single_dac_profile_renders_raw_hw_with_no_plug
        // keeps a plug out.

        let current = pcm
            .hw_params_current()
            .context("reading installed outputd DAC HwParams")?;
        let installed = current
            .get_format()
            .context("get installed outputd DAC format")?;
        verify_dac_format(role, pcm_name, format, installed)?;
    }
    if role == "chip_ref" {
        let current = pcm
            .hw_params_current()
            .context("reading installed outputd chip_ref HwParams")?;
        validate_chip_ref_geometry(
            pcm_name,
            PcmGeometry {
                sample_rate: current.get_rate().context("get installed chip_ref rate")?,
                channels: current
                    .get_channels()
                    .context("get installed chip_ref channels")?,
                format: current
                    .get_format()
                    .context("get installed chip_ref format")?,
                access: current
                    .get_access()
                    .context("get installed chip_ref access")?,
                period_frames: current
                    .get_period_size()
                    .context("get installed chip_ref period size")?
                    as u32,
                buffer_frames: current
                    .get_buffer_size()
                    .context("get installed chip_ref buffer size")?
                    as u32,
            },
        )?;
    }
    let swp = pcm
        .sw_params_current()
        .with_context(|| format!("reading outputd {role} SwParams"))?;
    swp.set_start_threshold(start_threshold_frames(manual_start, negotiated) as i64)
        .with_context(|| format!("setting outputd {role} start_threshold"))?;
    pcm.sw_params(&swp)
        .with_context(|| format!("installing outputd {role} SwParams"))?;
    validate_negotiated(role, pcm_name, negotiated, sample_rate, period_frames)?;
    Ok(negotiated)
}

/// The roles whose PCM is a FINAL HARDWARE EDGE. Deliberately an ALLOWLIST: a new edge
/// role must be added here on purpose.
fn is_final_edge_role(role: &str) -> bool {
    role == "dac"
}

/// Fail closed unless ALSA installed exactly the requested format on outputd's client
/// edge. A mismatch parks the unit (`final_sink_startup`). Not redundant with
/// `io_i16`/`io_i32`: those check per period and would give a restart loop.
fn verify_dac_format(
    role: &str,
    pcm_name: &str,
    requested: SampleFormat,
    installed: Format,
) -> Result<()> {
    verify_installed_format(role, pcm_name, requested, installed)
}

/// Names BOTH formats: the operator has to know which end moved.
fn verify_installed_format(
    role: &str,
    pcm_name: &str,
    requested: SampleFormat,
    installed: Format,
) -> Result<()> {
    let want = alsa_format(requested);
    if installed != want {
        anyhow::bail!(
            "outputd {role} PCM {pcm_name} installed format {:?} but outputd requested {} ({:?})",
            installed,
            requested.as_str(),
            want
        );
    }
    Ok(())
}

fn pad_dac_channels<'a>(
    samples: &'a [ProgramSample],
    lane_channels: usize,
    dac_channels: usize,
    staging: &'a mut [ProgramSample],
) -> Result<&'a [ProgramSample]> {
    if lane_channels == dac_channels {
        return Ok(samples);
    }
    anyhow::ensure!(
        samples.len() % lane_channels == 0
            && samples.len() / lane_channels * dac_channels == staging.len(),
        "DAC channel staging does not match the lane period"
    );
    // Private staging starts zeroed at allocation; only each frame's lane prefix is written.
    for (lane, dac) in samples
        .chunks_exact(lane_channels)
        .zip(staging.chunks_exact_mut(dac_channels))
    {
        dac[..lane_channels].copy_from_slice(lane);
    }
    Ok(staging)
}

fn channel_pad_staging(
    period_frames: u32,
    lane_channels: u16,
    dac_channels: u32,
) -> Vec<ProgramSample> {
    if dac_channels == u32::from(lane_channels) {
        Vec::new()
    } else {
        vec![0; period_frames as usize * dac_channels as usize]
    }
}

/// The i16 staging one period needs at an `S16Le` DAC edge; EMPTY at every other width.
/// Called at open, never on the audio path.
fn s16_staging(format: SampleFormat, period_frames: u32, channels: u32) -> Vec<i16> {
    match format {
        SampleFormat::S16Le => vec![0i16; (period_frames as usize) * (channels as usize)],
        SampleFormat::S24_3Le | SampleFormat::S32Le => Vec::new(),
    }
}

/// The packed-byte staging one period needs at an `S24_3Le` edge; EMPTY at every other
/// width. Called at open, never on the audio path.
fn i24_packed_staging(format: SampleFormat, period_frames: u32, channels: u32) -> Vec<u8> {
    match format {
        SampleFormat::S24_3Le => {
            vec![
                0u8;
                (period_frames as usize) * (channels as usize) * jasper_pcm::I24_LE_BYTES_PER_SAMPLE
            ]
        }
        SampleFormat::S16Le | SampleFormat::S32Le => Vec::new(),
    }
}

fn validate_chip_ref_geometry(pcm_name: &str, actual: PcmGeometry) -> Result<()> {
    let required = PcmGeometry {
        sample_rate: CHIP_REF_SAMPLE_RATE,
        channels: 2,
        format: Format::S16LE,
        access: Access::RWInterleaved,
        period_frames: CHIP_REF_PERIOD_FRAMES,
        buffer_frames: CHIP_REF_BUFFER_FRAMES,
    };
    if actual != required {
        anyhow::bail!(
            "outputd chip_ref PCM {pcm_name} installed geometry {:?} but requires exact {:?}",
            actual,
            required
        );
    }
    Ok(())
}

fn validate_negotiated(
    role: &str,
    pcm_name: &str,
    negotiated: NegotiatedPcm,
    sample_rate: u32,
    period_frames: u32,
) -> Result<()> {
    if negotiated.sample_rate != sample_rate {
        anyhow::bail!(
            "outputd {role} PCM {pcm_name} negotiated sample_rate={} but outputd requires {}",
            negotiated.sample_rate,
            sample_rate
        );
    }
    if negotiated.period_frames != period_frames {
        anyhow::bail!(
            "outputd {role} PCM {pcm_name} negotiated period_frames={} but outputd requires {}",
            negotiated.period_frames,
            period_frames
        );
    }
    if negotiated.buffer_frames < period_frames.saturating_mul(2) {
        anyhow::bail!(
            "outputd {role} PCM {pcm_name} negotiated buffer_frames={} but requires at least 2 x period_frames={}",
            negotiated.buffer_frames,
            period_frames
        );
    }
    Ok(())
}

/// The DAC's period write loop. One loop for every edge width, so the xrun accounting,
/// the recovery budget and `event=outputd.xrun` cannot drift between them.
///
/// `elements_per_frame` is the stride of ONE FRAME in units of `S`: the channel count
/// at a typed edge, `channels * 3` at the packed `S24_3LE` edge (`IO<u8>`).
fn write_dac_frames<S: Copy>(
    io: &IO<'_, S>,
    pcm: &PCM,
    pcm_name: &str,
    samples: &[S],
    elements_per_frame: usize,
    xrun_count: &mut u64,
) -> Result<()> {
    let frames_total = samples.len() / elements_per_frame;
    let mut frames_done = 0usize;
    let mut recoveries = 0u32;

    while frames_done < frames_total {
        let offset = frames_done * elements_per_frame;
        match io.writei(&samples[offset..]) {
            Ok(n) => {
                frames_done += n;
                if n == 0 {
                    recoveries += 1;
                    if xrun_policy(recoveries) == XrunAction::GiveUp {
                        anyhow::bail!("outputd DAC writei returned 0 frames repeatedly");
                    }
                }
            }
            Err(e) => {
                let errno = e.errno();
                if is_xrun_errno(errno) {
                    *xrun_count += 1;
                    let pending = frames_total - frames_done;
                    log::warn!(
                        "event=outputd.xrun source=dac pcm={} count={} frames_pending={}",
                        pcm_name,
                        *xrun_count,
                        pending
                    );
                    pcm.try_recover(e, true)
                        .context("recovering outputd DAC xrun")?;
                    recoveries += 1;
                    if xrun_policy(recoveries) == XrunAction::GiveUp {
                        anyhow::bail!(
                            "outputd DAC xrun recovery exceeded {} attempts in one period",
                            MAX_RECOVERIES_PER_PERIOD
                        );
                    }
                } else {
                    log_dac_write_failed("dac", pcm_name, errno, frames_total - frames_done);
                    return Err(e).context(format!("writing outputd DAC PCM {}", pcm_name));
                }
            }
        }
    }
    Ok(())
}

/// A DAC write that is not an xrun (ENODEV when the device vanishes) has no
/// recovery; this is the one line the journal gets before the daemon exits.
fn log_dac_write_failed(source: &str, pcm_name: &str, errno: i32, frames_pending: usize) {
    log::warn!(
        "event=outputd.dac.write_failed source={source} pcm={pcm_name} errno={errno} frames_pending={frames_pending}"
    );
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn dac_channels_choose_the_first_accepted_width_without_rounding_down() {
        for (lane, max, accepted, expected) in [
            (3, 8, vec![2, 4, 6, 8], Some(4)),
            (2, 8, vec![2, 4, 6, 8], Some(2)),
            (5, 8, vec![2, 4, 6, 8], Some(6)),
            (3, 3, vec![2, 4], None),
            (5, 4, vec![2, 4], None),
            (3, 8, vec![], None),
            (8, 16, vec![16], None),
        ] {
            let result = first_accepted_dac_channels(lane, max, |width| {
                if accepted.contains(&width) {
                    Ok(width)
                } else {
                    Err(alsa_error(libc::EINVAL))
                }
            });
            assert_eq!(result.ok(), expected);
        }
    }

    fn alsa_error(errno: i32) -> anyhow::Error {
        anyhow::Error::new(alsa::Error::new("snd_pcm_hw_params", errno))
    }

    /// One pass over the widths, then the class of what it returns: a refusal parks the
    /// unit, a driver fault at the right width reaches the restart ladder.
    #[test]
    fn only_a_refusal_tries_a_wider_dac_and_parks_the_unit() {
        for (errno, widths_tried, parks) in [
            (libc::EINVAL, 3, true),
            (libc::ENOENT, 1, true),
            (libc::EIO, 1, false),
            (libc::ENODEV, 1, false),
            (libc::EBUSY, 1, false),
            (libc::ETIMEDOUT, 1, false),
        ] {
            let mut tried = 0;
            let result = first_accepted_dac_channels(2, 4, |_| -> Result<()> {
                tried += 1;
                Err(alsa_error(if tried == 1 { errno } else { libc::EINVAL }))
                    .context("installing HwParams")
            });
            let error = final_sink_startup(result).unwrap_err();
            assert_eq!(tried, widths_tried, "errno={errno}");
            assert_eq!(alsa_errno(&error), Some(errno));
            assert_eq!(
                error
                    .downcast_ref::<FinalSinkStartupConfigError>()
                    .is_some(),
                parks,
                "errno={errno}"
            );
        }
    }

    #[test]
    fn dac_channel_padding_preserves_frames_and_borrows_equal_width() {
        let samples = [w(1), w(-2), w(3), w(4), w(-5), w(6)];
        let expected = [w(1), w(-2), w(3), 0, w(4), w(-5), w(6), 0];
        let mut staging = channel_pad_staging(2, 3, 4);
        let padded = pad_dac_channels(&samples, 3, 4, &mut staging).unwrap();
        assert_eq!(padded, expected);
        let mut s16 = s16_staging(SampleFormat::S16Le, 2, 4);
        narrow_period(padded, &mut s16).unwrap();
        assert_eq!(s16, [1, -2, 3, 0, 4, -5, 6, 0]);
        let mut staging = channel_pad_staging(2, 3, 3);
        let padded = pad_dac_channels(&samples, 3, 3, &mut staging).unwrap();
        assert!(std::ptr::eq(padded, samples.as_slice()));
    }

    /// Use this for every fixture: a bare integer literal also compiles as
    /// `ProgramSample` and means ~65536x quieter.
    fn w(sample: i16) -> ProgramSample {
        jasper_pcm::widen_i16_to_i32(sample)
    }

    #[test]
    fn final_sink_startup_attaches_configuration_marker() {
        let error = final_sink_startup::<()>(Err(anyhow::anyhow!(
            "synthetic final sink negotiation failure"
        )))
        .unwrap_err();

        assert!(error
            .downcast_ref::<FinalSinkStartupConfigError>()
            .is_some());
    }

    #[test]
    fn negotiated_pcm_accepts_exact_contract() {
        let negotiated = NegotiatedPcm {
            sample_rate: 48_000,
            channels: 2,
            period_frames: 1024,
            buffer_frames: 3072,
        };

        validate_negotiated("dac", "outputd_dac", negotiated, 48_000, 1024).unwrap();
    }

    #[test]
    fn negotiated_pcm_rejects_sample_rate_drift() {
        let negotiated = NegotiatedPcm {
            sample_rate: 44_100,
            channels: 2,
            period_frames: 1024,
            buffer_frames: 3072,
        };

        let err = validate_negotiated("dac", "outputd_dac", negotiated, 48_000, 1024).unwrap_err();
        assert!(err.to_string().contains("sample_rate=44100"));
    }

    #[test]
    fn negotiated_pcm_rejects_period_drift() {
        let negotiated = NegotiatedPcm {
            sample_rate: 48_000,
            channels: 2,
            period_frames: 960,
            buffer_frames: 3072,
        };

        let err = validate_negotiated("dac", "outputd_dac", negotiated, 48_000, 1024).unwrap_err();
        assert!(err.to_string().contains("period_frames=960"));
    }

    #[test]
    fn negotiated_pcm_rejects_tiny_buffer() {
        let negotiated = NegotiatedPcm {
            sample_rate: 48_000,
            channels: 2,
            period_frames: 1024,
            buffer_frames: 1024,
        };

        let err = validate_negotiated("dac", "outputd_dac", negotiated, 48_000, 1024).unwrap_err();
        assert!(err.to_string().contains("buffer_frames=1024"));
    }

    #[test]
    fn alsa_format_maps_s16_to_the_constant_the_default_path_always_used() {
        assert_eq!(alsa_format(SampleFormat::S16Le), Format::S16LE);
        assert_eq!(alsa_format(SampleFormat::S32Le), Format::S32LE);
        assert_eq!(alsa_format(SampleFormat::S24_3Le), Format::S243LE);
        assert_ne!(alsa_format(SampleFormat::S24_3Le), Format::S24LE);
    }

    #[test]
    fn only_the_s16_hop_stages_i16_and_it_stages_one_whole_period() {
        // Sized once at open so the audio path never allocates.
        let wide = s16_staging(SampleFormat::S32Le, 1024, 2);
        assert!(wide.is_empty(), "a wide hop needs no conversion buffer");
        assert_eq!(wide.capacity(), 0, "and must not reserve bytes for one");

        let narrow = s16_staging(SampleFormat::S16Le, 1024, 2);
        assert_eq!(narrow.len(), 2048);
        assert!(narrow.iter().all(|&s| s == 0));

        assert_eq!(s16_staging(SampleFormat::S16Le, 1024, 8).len(), 8192);

        let packed = s16_staging(SampleFormat::S24_3Le, 1024, 2);
        assert!(packed.is_empty(), "a packed hop stages bytes, not i16");
        assert_eq!(packed.capacity(), 0, "and must not reserve bytes for one");
    }

    #[test]
    fn only_the_packed_24_edge_stages_bytes_and_it_stages_three_per_sample() {
        // At the 4-byte `S24_LE` stride ALSA would be handed a third of a period too
        // much.
        let packed = i24_packed_staging(SampleFormat::S24_3Le, 1024, 2);
        assert_eq!(packed.len(), 1024 * 2 * 3);
        assert!(packed.iter().all(|&b| b == 0));

        assert_eq!(
            i24_packed_staging(SampleFormat::S24_3Le, 1024, 8).len(),
            1024 * 8 * 3
        );

        // Every other edge must not pay mlocked bytes for this field.
        for format in [SampleFormat::S16Le, SampleFormat::S32Le] {
            let unused = i24_packed_staging(format, 1024, 8);
            assert!(
                unused.is_empty(),
                "{} needs no byte staging",
                format.as_str()
            );
            assert_eq!(unused.capacity(), 0, "{}", format.as_str());
        }
    }

    #[test]
    fn exactly_one_edge_staging_is_allocated_at_any_declared_width() {
        // Enumerated over the whole vocabulary so a new width cannot allocate both
        // stagings, or none.
        for (format, wants_staging) in [
            (SampleFormat::S16Le, true),
            (SampleFormat::S24_3Le, true),
            (SampleFormat::S32Le, false),
        ] {
            let i16_bytes = s16_staging(format, 1024, 2).len() * 2;
            let byte_bytes = i24_packed_staging(format, 1024, 2).len();
            assert!(
                i16_bytes == 0 || byte_bytes == 0,
                "{} allocates BOTH edge stagings",
                format.as_str()
            );
            assert_eq!(
                (i16_bytes + byte_bytes) > 0,
                wants_staging,
                "{} staging presence",
                format.as_str()
            );
        }
    }

    #[test]
    fn dac_format_readback_accepts_the_installed_format_it_requested() {
        verify_dac_format("dac", "outputd_dac", SampleFormat::S16Le, Format::S16LE).unwrap();
        verify_dac_format("dac", "outputd_dac", SampleFormat::S32Le, Format::S32LE).unwrap();
    }

    #[test]
    fn dac_format_readback_rejects_an_honestly_reported_mismatch() {
        // A device that installed something else and reported it honestly; a plug
        // cannot produce this (see `configure_pcm`).
        let err = verify_dac_format("dac", "outputd_dac", SampleFormat::S32Le, Format::S16LE)
            .unwrap_err();
        let text = err.to_string();
        assert!(text.contains("outputd_dac"), "{text}");
        assert!(text.contains("S16LE"), "{text}");
        assert!(text.contains("S32_LE"), "{text}");
    }

    #[test]
    fn dac_format_readback_rejects_an_edge_outside_the_vocabulary() {
        // `FloatLE` is outside the integer-only vocabulary.
        let err = verify_dac_format("dac", "outputd_dac", SampleFormat::S16Le, Format::FloatLE)
            .unwrap_err();
        assert!(err.to_string().contains("FloatLE"), "{err}");

        // One character from the accepted `S243LE`.
        let err = verify_dac_format("dac", "outputd_dac", SampleFormat::S24_3Le, Format::S24LE)
            .unwrap_err();
        let text = err.to_string();
        assert!(text.contains("S24LE"), "{text}");
        assert!(text.contains("S24_3LE"), "{text}");
    }

    #[test]
    fn dac_format_readback_accepts_a_packed_24_edge_that_installed_what_it_asked_for() {
        // The only format proof the packed write path has.
        verify_dac_format(
            "dac",
            "hw:CARD=A,DEV=0",
            SampleFormat::S24_3Le,
            Format::S243LE,
        )
        .unwrap();
    }

    #[test]
    fn dac_format_mismatch_parks_the_unit_instead_of_restart_looping() {
        // A restart cannot change what the device installs.
        let error = final_sink_startup(verify_dac_format(
            "dac",
            "outputd_dac",
            SampleFormat::S32Le,
            Format::S16LE,
        ))
        .unwrap_err();

        assert!(error
            .downcast_ref::<FinalSinkStartupConfigError>()
            .is_some());
    }

    #[test]
    fn the_final_edge_readback_covers_only_the_dac() {
        assert!(is_final_edge_role("dac"));
        for role in ["content", "active_content", "chip_ref", ""] {
            assert!(!is_final_edge_role(role), "{role} is not a hardware edge");
        }
    }

    #[test]
    fn chip_ref_geometry_accepts_exact_native_contract() {
        let actual = PcmGeometry {
            sample_rate: 16_000,
            channels: 2,
            format: Format::S16LE,
            access: Access::RWInterleaved,
            period_frames: 128,
            buffer_frames: 256,
        };

        validate_chip_ref_geometry("hw:CARD=Array,DEV=0", actual).unwrap();
    }

    #[test]
    fn chip_ref_geometry_rejects_installed_buffer_mismatch() {
        let actual = PcmGeometry {
            sample_rate: 16_000,
            channels: 2,
            format: Format::S16LE,
            access: Access::RWInterleaved,
            period_frames: 128,
            buffer_frames: 512,
        };

        let err = validate_chip_ref_geometry("hw:CARD=Array,DEV=0", actual).unwrap_err();
        assert!(err.to_string().contains("buffer_frames: 512"));
        assert!(err.to_string().contains("buffer_frames: 256"));
    }

    #[test]
    fn prime_periods_leave_one_period_of_buffer_headroom() {
        assert_eq!(prime_periods(3072, 1024), 2);
        assert_eq!(prime_periods(4096, 1024), 3);
        assert_eq!(prime_periods(1024, 1024), 1);
        assert_eq!(prime_periods(0, 1024), 1);
        assert_eq!(prime_periods(3072, 0), 1);
    }

    #[test]
    fn the_prime_depth_always_stays_below_the_auto_start_threshold() {
        // A prime that reaches the buffer AUTO-STARTS the DAC.
        for buffer in [256u32, 512, 1024, 2048, 3072, 4096, 8192] {
            for period in [64u32, 128, 256, 512, 1024] {
                if buffer < 2 * period {
                    // One period is already the buffer, so there is no headroom to
                    // leave; outputd rejects these upstream.
                    continue;
                }
                let primed = prime_periods(buffer, period) * period;
                assert!(
                    primed < buffer,
                    "prime of {primed} frames reaches start_threshold {buffer} \
                     (buffer={buffer} period={period}) — the DAC would auto-start"
                );
            }
        }
    }

    #[test]
    fn only_the_chip_reference_starts_before_its_buffer_fills() {
        // #5729: the chip reference starts at one period so its queue stays one period.
        let negotiated = NegotiatedPcm {
            sample_rate: 16_000,
            channels: 2,
            period_frames: 128,
            buffer_frames: 256,
        };
        assert_eq!(start_threshold_frames(true, negotiated), 256);
        assert_eq!(start_threshold_frames(false, negotiated), 128);
    }

    #[test]
    fn the_recovery_budget_is_increment_then_check_and_allows_exactly_three() {
        // Check after increment: `GiveUp` at 4 is three recoveries and no fourth write.
        assert_eq!(xrun_policy(0), XrunAction::Continue);
        assert_eq!(xrun_policy(1), XrunAction::Continue);
        assert_eq!(xrun_policy(2), XrunAction::Continue);
        assert_eq!(xrun_policy(3), XrunAction::Continue);
        assert_eq!(xrun_policy(4), XrunAction::GiveUp);
        assert_eq!(xrun_policy(5), XrunAction::GiveUp);
        assert_eq!(xrun_policy(u32::MAX), XrunAction::GiveUp);
        assert_eq!(xrun_policy(MAX_RECOVERIES_PER_PERIOD), XrunAction::Continue);
        assert_eq!(
            xrun_policy(MAX_RECOVERIES_PER_PERIOD + 1),
            XrunAction::GiveUp
        );
    }
}
