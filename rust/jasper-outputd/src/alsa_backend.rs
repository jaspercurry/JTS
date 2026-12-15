// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

//! ALSA transport for the outputd topology.
//!
//! The DAC playback stream is blocking and owns timing. Camilla's post-DSP
//! program arrives over the SHM ring — outputd's one upstream (ADR-0100) — and
//! this module opens no content PCM at all; absent content becomes silence.
//! This keeps the final output loop alive even when renderers are idle.

use alsa::pcm::{Access, Format, HwParams, State, IO, PCM};
use alsa::Direction;
use anyhow::{Context, Result};
use jasper_pcm::hw::{is_xrun_errno, prepare_hw_params, BufferSize, HwRequest};

use crate::config::Config;
use crate::types::{narrow_period, narrow_period_i24_le, SampleFormat};
use jasper_pcm::{ProgramSample, CHANNELS};

pub mod composite;

const MAX_RECOVERIES_PER_PERIOD: u32 = 3;

/// What the write loop does after one recovery attempt.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum XrunAction {
    Continue,
    /// The budget is spent — bail, which takes the unit's ordinary exit-1
    /// restart ladder.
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

/// How many periods of silence to queue before an explicit `snd_pcm_start`.
///
/// `(buffer / period) - 1`, floored at one period: deliberately ONE PERIOD OF
/// BUFFER HEADROOM below a full buffer, because `manual_start` sets
/// `start_threshold = buffer_frames`. Filling the buffer would make ALSA START
/// the stream by itself — and on a linked composite that auto-start fires when
/// the FIRST child's buffer fills, before the second child has been primed at
/// all, baking a period of permanent A/B skew into the pair. Priming below the
/// threshold is what makes the following `snd_pcm_start` the only thing that
/// starts either child.
///
/// Used by BOTH the startup prime (`main.rs`) and the composite's post-recovery
/// re-prime, from here, so the depth that makes the startup path safe is the
/// same number the recovery path re-establishes alignment with.
pub fn prime_periods(buffer_frames: u32, period_frames: u32) -> u32 {
    if period_frames == 0 {
        return 1;
    }
    ((buffer_frames / period_frames).saturating_sub(1)).max(1)
}

/// The single mapping from outputd's format vocabulary into ALSA's own —
/// everything else in the crate speaks [`SampleFormat`].
///
/// `S24_3Le` maps to `Format::S243LE` — alsa-rs's spelling of
/// `SND_PCM_FORMAT_S24_3LE`, 24 bits in three packed bytes. **Not**
/// `Format::S24LE`, which is the same 24 bits inside a 4-byte word and is a
/// different wire; that pair is one typo apart, so the mapping is pinned by test.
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
    pub content_frames_read: u64,
    pub content_empty_period_count: u64,
    pub content_partial_period_count: u64,
    pub content_eagain_count: u64,
    pub dac_frames_written: u64,
    pub dac_xrun_count: u64,
}

pub struct AlsaBackend {
    dac: PCM,
    pub dac_pcm: String,
    /// The stand-in geometry `/state` reports for the content hop. No ALSA
    /// content lane is opened (ADR-0100 — the ring is the one upstream), so
    /// there is nothing to negotiate; see `synthetic_content_negotiated`.
    pub content_negotiated: NegotiatedPcm,
    pub dac_negotiated: NegotiatedPcm,
    counters: IoCounters,
    /// JASPER_OUTPUTD_ACTIVE_CHANNELS sets the lane width; reference/chip-ref stays stereo.
    content_channels: u16,
    /// The format OUTPUTD'S OWN CLIENT EDGE negotiated — requested from the
    /// registry declaration and checked against the installed `hw_params` by
    /// `configure_pcm`'s final-edge readback, so this is what outputd is
    /// running, not an intention. On a raw `hw:` device it is also the hardware
    /// edge; through a `plug` it is not (see that readback's comment). `/state`
    /// reports it as `dac.format`.
    dac_format: SampleFormat,
    /// Allocated at open, never resized on the audio path.
    dac_channel_buf: Vec<ProgramSample>,
    dac_narrow_buf: Vec<i16>,
    dac_pack_buf: Vec<u8>,
}

/// Marker for a startup fault that a restart cannot repair, attached via
/// `anyhow::Context` and downcast by `main` into the EX_CONFIG 78 park.
///
/// Carried by a final sink that could not be opened or negotiate outputd's
/// geometry (a restart cannot change the PCM alias or its hardware
/// capabilities) and by a box that declared no ring (`main`'s run loop). Both
/// answer identically on every start, so the unit must park where an operator
/// can see it instead of restart-looping into `StartLimitAction=reboot`.
#[derive(Debug)]
pub struct FinalSinkStartupConfigError;

impl std::fmt::Display for FinalSinkStartupConfigError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "final sink startup configuration fault")
    }
}

impl std::error::Error for FinalSinkStartupConfigError {}

fn final_sink_startup<T>(result: Result<T>) -> Result<T> {
    result.context(FinalSinkStartupConfigError)
}

/// The `NegotiatedPcm` reported in place of a content lane that was never opened
/// — one stand-in for both sinks, so `/state` keeps one vocabulary whatever the
/// transport.
///
/// `buffer_frames = period_frames` is deliberate: there is no ALSA capture ring
/// here at all, so this is a period-sized stand-in, **NOT** a real jitter buffer.
/// The honest buffering depth of the non-ALSA source is reported separately in
/// /state so no consumer is misled: the SHM ring's TRUE capacity (n_slots x
/// period) rides `content.ring.capacity_frames` (see
/// `OutputdState::snapshot_json`). jasper-doctor validates that instead of
/// applying the ALSA ">= 2x period" floor to this synthetic.
fn synthetic_content_negotiated(config: &Config) -> NegotiatedPcm {
    NegotiatedPcm {
        sample_rate: config.sample_rate,
        channels: u32::from(config.content_channels),
        period_frames: config.period_frames,
        buffer_frames: config.period_frames,
    }
}

impl AlsaBackend {
    pub fn new(config: &Config) -> Result<Self> {
        // No ALSA content lane exists to negotiate: the ring is the one upstream
        // (ADR-0100), so `/state`'s content geometry is the stand-in below.
        let content_negotiated = synthetic_content_negotiated(config);
        let dac = final_sink_startup(
            PCM::new(&config.dac_pcm, Direction::Playback, false)
                .with_context(|| format!("opening outputd DAC PCM {}", config.dac_pcm)),
        )?;
        let dac_negotiated = final_sink_startup(
            configure_pcm(PcmConfig {
                role: "dac",
                pcm_name: &config.dac_pcm,
                pcm: &dac,
                sample_rate: config.sample_rate,
                period_frames: config.period_frames,
                channels: config.content_channels,
                negotiate_channels: true,
                // The one role that asks for the DECLARED edge rather than a
                // constant. `configure_pcm`'s dac readback checks the installed
                // client-side format against it before this returns.
                format: config.declared_dac_format,
                buffer_frames: config.dac_buffer_frames,
                manual_start: true,
            })
            .with_context(|| format!("configuring outputd DAC PCM {}", config.dac_pcm)),
        )?;

        // `format=` is the DAC edge, `content_format=` the ring's wire, so one
        // line names both hops. Operators and journal-grep recipes read these
        // keys; keep them stable.
        log::info!(
            "event=outputd.alsa.opened content_source=shm_ring content_format={} dac_pcm={} channels={} dac_channels={} sample_rate={} content_period_frames={} content_buffer_frames={} dac_period_frames={} dac_buffer_frames={} format={}",
            config.content_format.as_str(),
            config.dac_pcm,
            config.content_channels,
            dac_negotiated.channels,
            dac_negotiated.sample_rate,
            content_negotiated.period_frames,
            content_negotiated.buffer_frames,
            dac_negotiated.period_frames,
            dac_negotiated.buffer_frames,
            config.declared_dac_format.as_str()
        );

        Ok(Self {
            dac,
            dac_pcm: config.dac_pcm.clone(),
            content_negotiated,
            dac_negotiated,
            counters: IoCounters::default(),
            content_channels: config.content_channels,
            // `configure_pcm`'s final-edge readback checked the installed
            // client-side format against this requested one, so storing the
            // request stores what outputd is running — it never reached here
            // otherwise.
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

    /// The format outputd's own client edge negotiated (readback-checked at
    /// open; equals the hardware edge on a raw `hw:` device, not through a
    /// `plug`).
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
            // The one place on the output path where resolution is deliberately
            // given up, and it is given up ONCE: round-to-nearest, not the
            // truncating capture conversion. For content that arrived as S16 at
            // unity gain this is bit-identical to the wide spine (see
            // `jasper_pcm::s16_widened_then_narrowed_is_bit_identical`).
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
            // THE PACKED EDGE: quantize to 24 significant bits, pack three
            // little-endian bytes per sample, hand ALSA the BYTES.
            //
            // `io_bytes()` is alsa-rs's documented mechanism for exactly this
            // case: "Call this if you have an unusual format, not supported by the
            // regular access methods (io_i16 etc)" (alsa 0.12.1 `src/pcm.rs`). It
            // returns `IO<'_, u8>`, and `IO::writei` computes its frame count via
            // `snd_pcm_bytes_to_frames` on the slice's BYTE length — so on a PCM
            // whose installed format is `S24_3LE` the frame arithmetic is
            // alsa-lib's own.
            //
            // Two differences from the typed handles, both deliberate:
            //
            // * `io_bytes()` does NOT verify the installed format (the typed
            //   `io_i16`/`io_i32` do, via `io_checked`). The OPEN-time
            //   `verify_dac_format` readback is what this path relies on instead:
            //   it compares the installed `hw_params` format against the request,
            //   names both, and parks at EX_CONFIG 78. An `S24_3LE` box cannot
            //   reach this arm without having passed it.
            // * The writer advances by ELEMENTS, and one element here is a byte,
            //   not a sample — so it is handed `channels * 3`, not `channels`.
            //   Passing `channels` would advance the slice at a third of the right
            //   rate and re-send most of every period.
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
        // The chip-AEC reference leg's only caller; its native contract is
        // 16 kHz/2ch/S16_LE and `validate_chip_ref_geometry` enforces it.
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
    /// The format to REQUEST from ALSA for this PCM. Every role that varies it
    /// reads one of TWO independent declarations: the final-edge roles
    /// ([`is_final_edge_role`] — `dac` and both composite children) take the
    /// registry-declared edge (`Config::declared_dac_format`), and the `content`
    /// / `active_content` lanes take `Config::content_format`. Both default to
    /// `S16Le`. The one remaining role, `chip_ref`, passes `S16Le` explicitly by
    /// contract (16 kHz/2ch/S16, `validate_chip_ref_geometry` exact).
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
        if result.is_ok() {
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
        // Prove what OUTPUTD'S OWN CLIENT EDGE ended up at, and fail closed if
        // it is not what was requested. The scope of that claim depends on what
        // sits between outputd and the card:
        //
        // `hw_params_current` returns the CLIENT-side params of the PCM outputd
        // opened. On a raw `hw:` device the client edge IS the hardware edge, so
        // this readback IS a hardware-edge proof. Through a `plug` it would NOT
        // be: a plug installs the client's own request client-side and converts
        // on the slave side, so the readback would agree BY CONSTRUCTION and
        // could never see what the DAC is really doing.
        //
        // Every registered single DAC profile opens its `outputd_dac` PCM as a
        // raw `hw:` device, so there is no conversion layer in front of this
        // role's PCM. What keeps a plug from returning is a Python-side
        // structural test, not this Rust check:
        // tests/test_outputd_wiring.py::test_every_single_dac_profile_renders_raw_hw_with_no_plug
        // drives the render script for every registered single DAC profile and
        // asserts a raw `type hw` block with no `plug` in the output.
        //
        // The COMPOSITE CHILDREN reach here on the same terms and with the same
        // scope: `jasper.audio_routes.output_hardware` hands the reconciler each child as a
        // raw `hw:CARD=<card>,DEV=<n>` alias, so a child's client edge is its
        // hardware edge too.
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

/// The roles whose PCM is a FINAL HARDWARE EDGE: the coherent single DAC, and
/// each child of a paired composite.
///
/// A named predicate rather than an inline `matches!` inside `configure_pcm`,
/// which cannot be called without a live PCM and so cannot be unit-tested at
/// all. Deliberately an ALLOWLIST: a future role that is an edge has to be added
/// here on purpose, and one that is not (the content lanes, `chip_ref`) cannot
/// fall in by resembling a name.
fn is_final_edge_role(role: &str) -> bool {
    matches!(role, "dac" | "dual_dac_a" | "dual_dac_b")
}

/// Fail closed unless the format ALSA installed on OUTPUTD'S OWN CLIENT EDGE
/// is exactly the one requested.
///
/// Scope: the client edge equals the hardware edge only on a raw `hw:` device —
/// true for every registered single DAC, and for both composite children, which
/// the reconciler passes as raw `hw:CARD=…` aliases. See `configure_pcm`'s
/// final-edge readback comment for why a `plug` would defeat this check, and for
/// the regression test that keeps one from coming back.
///
/// Separate from `validate_negotiated` because the failure is a different kind:
/// a rate or period mismatch means the device could not serve outputd's
/// geometry, while this means it served a DIFFERENT sample format than the one
/// the alignment identity would be certified against. Called only from
/// `configure_pcm`'s final-edge roles ([`is_final_edge_role`]), every one of
/// whose callers wraps it in `final_sink_startup` — so a mismatch parks the unit
/// at EX_CONFIG 78 rather than restart-looping against hardware that cannot
/// change. With three edges in play, `role` is a parameter because "which edge
/// moved" is only answerable if the message says which one it was.
///
/// It is NOT redundant with `alsa`'s own `io_i16`/`io_i32` format check. That
/// one runs per period, deep on the audio path, and reports an opaque
/// `unsupported io_xx`; this runs once, at startup, names both formats, and
/// reaches the operator as a park rather than as a restart loop.
fn verify_dac_format(
    role: &str,
    pcm_name: &str,
    requested: SampleFormat,
    installed: Format,
) -> Result<()> {
    verify_installed_format(role, pcm_name, requested, installed)
}

/// The one request-vs-installed comparison. Names BOTH formats: the operator
/// has to know which end moved.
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

/// The i16 staging one period needs at `format` — for BOTH directions.
///
/// The program spine is i32, so only an `S16Le` hop needs an i16 staging buffer:
/// an `S16Le` DAC edge narrows into one before writing, and an `S16Le` content
/// lane reads into one before widening. An `S32Le` hop moves the spine's own
/// samples and holds an EMPTY vec — zero bytes. So does an `S24_3Le` hop, whose
/// staging is BYTES, not i16 — [`i24_packed_staging`] owns that one.
///
/// Called once per hop, at open, never on the audio path.
fn s16_staging(format: SampleFormat, period_frames: u32, channels: u32) -> Vec<i16> {
    match format {
        SampleFormat::S16Le => vec![0i16; (period_frames as usize) * (channels as usize)],
        SampleFormat::S24_3Le | SampleFormat::S32Le => Vec::new(),
    }
}

/// The PACKED-BYTE staging one period needs at `format`: `period × channels × 3`
/// bytes at an `S24_3Le` edge, an EMPTY vec at every other width.
///
/// The byte-shaped sibling of [`s16_staging`]: called once, at open, never on
/// the audio path, and it reserves nothing at a width that does not use it.
///
/// The 3 comes from `jasper_pcm::I24_LE_BYTES_PER_SAMPLE`, the same
/// constant the packing primitive's length contract reads, so the staging and the
/// conversion cannot disagree about the stride.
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
        sample_rate: 16_000,
        channels: 2,
        format: Format::S16LE,
        access: Access::RWInterleaved,
        period_frames: 128,
        buffer_frames: 256,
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

/// The coherent single DAC's period write loop, over whatever element type the
/// negotiated edge takes.
///
/// One loop, not one per format: the xrun accounting, the bounded recovery
/// budget, and the `event=outputd.xrun` line are the audio path's fail-closed
/// behaviour and must not be able to drift between an S16, an S24_3LE and an S32
/// edge.
///
/// `elements_per_frame` is the stride of ONE FRAME in units of `S`, and it is
/// deliberately not called `channels`:
///
/// * At a TYPED edge (`IO<i16>`, `IO<i32>`) one element is one sample, so the
///   stride IS the channel count.
/// * At the PACKED `S24_3LE` edge the handle is `IO<u8>` and one element is one
///   BYTE, so the stride is `channels * 3`. Passing `channels` there would slice
///   forward at a third of the right rate and re-send most of every period as the
///   loop chased `frames_total`.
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
                anyhow::ensure!(accepted.contains(&width), "unsupported channel count");
                Ok(width)
            });
            assert_eq!(result.ok(), expected);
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

    /// One S16 sample at the program spine's scale.
    ///
    /// Fixtures that feed a spine-width parameter MUST go through this. A bare
    /// integer literal type-infers happily into `[ProgramSample]` and then means
    /// something ~65536x quieter than the author intended, which compiles green
    /// while asserting the wrong audio.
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
        // If the S16 arm ever stops being S16LE, every S16 box silently changes
        // its electrical edge — so pin the literal.
        assert_eq!(alsa_format(SampleFormat::S16Le), Format::S16LE);
        assert_eq!(alsa_format(SampleFormat::S32Le), Format::S32LE);
        // `S243LE` is 24 bits in THREE PACKED BYTES. `S24LE` — one character
        // apart in alsa-rs's spelling — is the same 24 bits inside a 4-byte word,
        // a different wire and NOT in this vocabulary. Requesting the wrong one
        // would make ALSA's own frame arithmetic disagree with the packed staging
        // by 4/3, so the literal is pinned and the wrong neighbour is named.
        assert_eq!(alsa_format(SampleFormat::S24_3Le), Format::S243LE);
        assert_ne!(alsa_format(SampleFormat::S24_3Le), Format::S24LE);
    }

    #[test]
    fn only_the_s16_hop_stages_i16_and_it_stages_one_whole_period() {
        // An `S32Le` hop moves the spine's own samples, so it stages nothing at
        // all, while an `S16Le` hop is the one that converts and therefore the
        // one that pays. Sized once at open so the audio path never allocates.
        // Applies to both directions — an S16 DAC edge narrows into this shape,
        // an S16 content lane reads into it.
        let wide = s16_staging(SampleFormat::S32Le, 1024, 2);
        assert!(wide.is_empty(), "a wide hop needs no conversion buffer");
        assert_eq!(wide.capacity(), 0, "and must not reserve bytes for one");

        let narrow = s16_staging(SampleFormat::S16Le, 1024, 2);
        assert_eq!(narrow.len(), 2048);
        assert!(narrow.iter().all(|&s| s == 0));

        // Width is carried as data: a wide sink's period is channels x frames.
        assert_eq!(s16_staging(SampleFormat::S16Le, 1024, 8).len(), 8192);

        // An `S24_3Le` hop converts too, but into BYTES — so it takes no i16
        // staging either. If this ever returns a non-empty vec, an S24_3LE box
        // holds two full period buffers where one is used.
        let packed = s16_staging(SampleFormat::S24_3Le, 1024, 2);
        assert!(packed.is_empty(), "a packed hop stages bytes, not i16");
        assert_eq!(packed.capacity(), 0, "and must not reserve bytes for one");
    }

    #[test]
    fn only_the_packed_24_edge_stages_bytes_and_it_stages_three_per_sample() {
        // The size is the point: the packed period is `frames x channels x 3`.
        // At the 4-byte `S24_LE` stride
        // it would be 4/3 too long and ALSA would be handed a third of a period
        // more than the frame count claims; at a 2-byte stride it would be a
        // partial period every time.
        let packed = i24_packed_staging(SampleFormat::S24_3Le, 1024, 2);
        assert_eq!(packed.len(), 1024 * 2 * 3);
        assert!(packed.iter().all(|&b| b == 0));

        // Width is carried as data here too, exactly as it is for the i16 hop.
        assert_eq!(
            i24_packed_staging(SampleFormat::S24_3Le, 1024, 8).len(),
            1024 * 8 * 3
        );

        // And EVERY other edge width reserves nothing — a box that does not
        // declare S24_3LE must not pay mlocked bytes for this field.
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
        // The two edge stagings are mutually exclusive by construction, and that
        // is what makes a second buffer cheap rather than a doubling: at most one
        // of them is ever non-empty on a given box. Enumerated over the whole
        // vocabulary so a future width cannot quietly allocate both, or neither
        // while still converting.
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
        // A device that installed something other than the request AND reported
        // it honestly. This is NOT the plug shape: a plug installs the client's
        // own request client-side, so a plug can never produce this
        // disagreement (see `configure_pcm`'s final-edge readback comment). Both
        // formats must be named — the operator needs to know which end moved.
        let err = verify_dac_format("dac", "outputd_dac", SampleFormat::S32Le, Format::S16LE)
            .unwrap_err();
        let text = err.to_string();
        assert!(text.contains("outputd_dac"), "{text}");
        assert!(text.contains("S16LE"), "{text}");
        assert!(text.contains("S32_LE"), "{text}");
    }

    #[test]
    fn dac_format_readback_rejects_an_edge_outside_the_vocabulary() {
        // The sentinel is `FloatLE`, not `S24LE`. `S24_3LE` is IN the
        // vocabulary now, and a reader meeting `S24LE` beside it would
        // reasonably wonder whether the test was asserting the accepted 24-bit
        // width is rejected. `FloatLE` is unambiguously outside — outputd's
        // vocabulary is integer-only — so the assertion says what it means.
        let err = verify_dac_format("dac", "outputd_dac", SampleFormat::S16Le, Format::FloatLE)
            .unwrap_err();
        assert!(err.to_string().contains("FloatLE"), "{err}");

        // The 4-byte 24-bit spelling is also still outside it, and THAT is now the
        // interesting case: it is one character from the accepted `S243LE`, so a
        // device installing it against an `S24_3LE` request has to be caught.
        let err = verify_dac_format("dac", "outputd_dac", SampleFormat::S24_3Le, Format::S24LE)
            .unwrap_err();
        let text = err.to_string();
        assert!(text.contains("S24LE"), "{text}");
        assert!(text.contains("S24_3LE"), "{text}");
    }

    #[test]
    fn dac_format_readback_accepts_a_packed_24_edge_that_installed_what_it_asked_for() {
        // This is the only format proof the packed write path has —
        // `io_bytes()` does no per-period verification, unlike the typed
        // `io_i16`/`io_i32` handles — so it has to hold for the single DAC and
        // for both composite children.
        for role in ["dac", "dual_dac_a", "dual_dac_b"] {
            verify_dac_format(
                role,
                "hw:CARD=A,DEV=0",
                SampleFormat::S24_3Le,
                Format::S243LE,
            )
            .unwrap();
        }
    }

    #[test]
    fn dac_format_mismatch_parks_the_unit_instead_of_restart_looping() {
        // `configure_pcm`'s dac call is wrapped in `final_sink_startup`, so a
        // readback mismatch must carry the configuration marker `main` turns
        // into EX_CONFIG 78. A restart cannot change what the device installs.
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
    fn the_final_edge_readback_covers_the_single_dac_and_both_composite_children() {
        // The role set `configure_pcm`'s edge readback branches on. Every role
        // that requests a declared HARDWARE width has to be in here — a bare
        // `role == "dac"` would let both composite children open with no format
        // proof at all — and nothing else may be.
        for role in ["dac", "dual_dac_a", "dual_dac_b"] {
            assert!(is_final_edge_role(role), "{role} is a final hardware edge");
        }
        // The content roles have no lane to read back at all, `chip_ref` has an
        // exact whole-geometry check, and the fake backend opens nothing. None
        // of them may fall into the edge branch — nor may a name that merely
        // resembles a child role.
        for role in [
            "content",
            "active_content",
            "chip_ref",
            "dual_dac",
            "dual_dac_c",
            "",
        ] {
            assert!(!is_final_edge_role(role), "{role} is not a hardware edge");
        }
    }

    #[test]
    fn child_dac_format_readback_accepts_and_rejects_per_child_naming_the_role() {
        // Each child proves its own edge, and its message says WHICH child: a
        // composite whose A came up S16 and whose B came up S32 is a real
        // failure mode (two independently-negotiating USB devices), and an
        // operator cannot act on "a DAC installed the wrong format".
        //
        // The role assertion matches the SENTENCE POSITION, not the bare
        // substring: the child PCM alias could itself contain the role token,
        // and `text.contains(role)` would then be satisfied by the PCM name
        // alone and stay green with the role hardcoded to the wrong child.
        for (role, pcm) in [
            ("dual_dac_a", "hw:CARD=A,DEV=0"),
            ("dual_dac_b", "hw:CARD=B,DEV=0"),
        ] {
            verify_dac_format(role, pcm, SampleFormat::S16Le, Format::S16LE).unwrap();
            verify_dac_format(role, pcm, SampleFormat::S32Le, Format::S32LE).unwrap();

            let err = verify_dac_format(role, pcm, SampleFormat::S32Le, Format::S16LE).unwrap_err();
            let text = err.to_string();
            assert!(text.contains(&format!("outputd {role} PCM")), "{text}");
            assert!(text.contains(pcm), "{text}");
            assert!(text.contains("S16LE"), "{text}");
            assert!(text.contains("S32_LE"), "{text}");
        }
    }

    #[test]
    fn a_child_format_mismatch_parks_the_unit_instead_of_restart_looping() {
        // Both children's `configure_pcm` calls are wrapped in
        // `final_sink_startup`, so the readback inherits the park class: a
        // dongle that installs a width other than the one requested will install
        // it again on the next start, and this unit's restart loop escalates to
        // StartLimitAction=reboot.
        for role in ["dual_dac_a", "dual_dac_b"] {
            let error = final_sink_startup(verify_dac_format(
                role,
                "hw:CARD=A,DEV=0",
                SampleFormat::S32Le,
                Format::S16LE,
            ))
            .unwrap_err();

            assert!(
                error
                    .downcast_ref::<FinalSinkStartupConfigError>()
                    .is_some(),
                "{role} mismatch must park, not restart-loop"
            );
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

    // ---- The composite's bounded, linked-group xrun recovery ----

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
        // The property the recovery model rests on, asserted as a property
        // rather than as three example rows: `manual_start` sets
        // `start_threshold = buffer_frames`, so a prime that reaches the buffer
        // AUTO-STARTS the linked group when the FIRST child fills — before the
        // second is primed. Every geometry with room for two periods must leave
        // headroom.
        for buffer in [256u32, 512, 1024, 2048, 3072, 4096, 8192] {
            for period in [64u32, 128, 256, 512, 1024] {
                if buffer < 2 * period {
                    // Degenerate geometry: one period is already the buffer, so
                    // there is no headroom to leave and the floor of 1 applies.
                    // outputd rejects these upstream; nothing to assert here.
                    continue;
                }
                let primed = prime_periods(buffer, period) * period;
                assert!(
                    primed < buffer,
                    "prime of {primed} frames reaches start_threshold {buffer} \
                     (buffer={buffer} period={period}) — the group would auto-start \
                     before both children are primed"
                );
            }
        }
    }

    #[test]
    fn only_the_chip_reference_starts_before_its_buffer_fills() {
        // #5729: the DAC roles' prime depends on the full-buffer threshold; the
        // chip reference starts at one period so its queue stays one period.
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
        // `xrun_policy`'s check-after-increment convention: `1` means "one
        // recovery has already happened", so a `GiveUp` at 4 is three recoveries
        // followed by no fourth write.
        assert_eq!(xrun_policy(0), XrunAction::Continue);
        assert_eq!(xrun_policy(1), XrunAction::Continue);
        assert_eq!(xrun_policy(2), XrunAction::Continue);
        assert_eq!(xrun_policy(3), XrunAction::Continue);
        assert_eq!(xrun_policy(4), XrunAction::GiveUp);
        assert_eq!(xrun_policy(5), XrunAction::GiveUp);
        assert_eq!(xrun_policy(u32::MAX), XrunAction::GiveUp);
        // And the boundary is the shared constant, not a literal that could
        // drift away from it.
        assert_eq!(xrun_policy(MAX_RECOVERIES_PER_PERIOD), XrunAction::Continue);
        assert_eq!(
            xrun_policy(MAX_RECOVERIES_PER_PERIOD + 1),
            XrunAction::GiveUp
        );
    }
}
