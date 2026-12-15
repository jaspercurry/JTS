// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

//! The dual-DAC paired-composite sink: two clock-independent child DACs
//! driven as one 4-channel sink.

use super::*;

/// The steady-state pairwise-divergence arithmetic, out of
/// [`PairedCompositeSink::check_delay_delta`] so it can be tested without two
/// live USB DACs.
///
/// `error_frames` is the drift AWAY FROM the latched baseline, not the raw A/B
/// delay difference: a composite's two children sit at some fixed offset from
/// each other and that offset is the zero. `diverged` is `error > max`, so an
/// error EXACTLY at the tolerance is accepted — the same inclusive boundary the
/// post-recovery re-latch uses, because they are the same tolerance with one
/// meaning.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
struct DelayDeltaCheck {
    error_frames: i64,
    diverged: bool,
}

fn delay_delta_check(delta: i64, baseline: i64, max_error_frames: i64) -> DelayDeltaCheck {
    let error_frames = (delta - baseline).abs();
    DelayDeltaCheck {
        error_frames,
        diverged: error_frames > max_error_frames,
    }
}

/// Verdict on re-latching the pairwise delay baseline after a group recovery.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum BaselineRelatch {
    Accept,
    /// The re-primed pair is somewhere else. Refuse, and let the sink fail
    /// closed rather than laundering the fault the divergence guard exists to
    /// see.
    Refuse,
}

/// **The magnitude bound on the re-latch — bounded by how far the pair moved,
/// never by how many times it moved.**
///
/// A count threshold cannot see this harm: at 48 kHz one 128-frame period is
/// 2.667 ms, and on an active 2-way that offset IS the woofer/tweeter time
/// alignment. A single bad re-latch bakes it in permanently, so the harm is
/// unbounded at count = 1.
///
/// `max_delta_frames` is `dual_max_delay_delta_frames` — the SAME constant the
/// steady-state divergence guard enforces, one meaning in both places. At the
/// default 48 frames (~1.0 ms) a full-period skew is ~2.7x the tolerance, i.e.
/// the steady-state guard would already catch it if the baseline were not
/// re-latched, and this bound is what stops the re-latch from hiding it.
///
/// `pre_fault_baseline == None` accepts: the fault arrived before the pair ever
/// latched a steady-state zero, so there is no prior alignment to violate and
/// nothing to launder. Refusing there would fail closed on a fact nobody knows.
fn baseline_relatch_decision(
    pre_fault_baseline: Option<i64>,
    post_reprime_delta: i64,
    max_delta_frames: i64,
) -> BaselineRelatch {
    match pre_fault_baseline {
        None => BaselineRelatch::Accept,
        Some(pre_fault) => {
            if (post_reprime_delta - pre_fault).abs() <= max_delta_frames {
                BaselineRelatch::Accept
            } else {
                BaselineRelatch::Refuse
            }
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CompositeStatus {
    pub dac_a_pcm: String,
    pub dac_b_pcm: String,
    pub linked: bool,
    pub delay_delta_frames: Option<i64>,
    pub delay_delta_baseline_frames: Option<i64>,
    pub delay_delta_error_frames: Option<i64>,
    pub max_delay_delta_frames: i64,
    /// Per-child xrun attribution and the group's recovery bookkeeping. Only
    /// ever rendered inside the already-conditional `dual_apple` block of
    /// `/state`.
    pub dac_a_xruns: u64,
    pub dac_b_xruns: u64,
    pub group_recoveries: u64,
    pub delay_baseline_relatches: u64,
    pub reprime_alignment_failures: u64,
}

/// Paired-composite transport: two clock-independent child DACs driven as one
/// 4-channel sink (the dual-Apple shape). Dispatch is on the composite SHAPE,
/// not the DAC's identity. Stays exactly two children — a pairwise drift guard
/// cannot be half-vectorized.
pub struct PairedCompositeSink {
    dac_a: PCM,
    dac_b: PCM,
    pub dac_a_pcm: String,
    pub dac_b_pcm: String,
    /// The stand-in geometry `/state` reports for the content hop — the
    /// coherent single sink's field, same contract. No ALSA content lane is
    /// opened (ADR-0100).
    pub content_negotiated: NegotiatedPcm,
    pub dac_negotiated: NegotiatedPcm,
    counters: IoCounters,
    linked: bool,
    /// Per-child cumulative xrun counts, beside the sink-level `dac_xrun_count`
    /// in `counters` (the doctor's consumer). These say WHICH dongle is burping,
    /// which on a two-dongle-on-one-bus box is the difference between "replace a
    /// cable" and "replace a hub".
    dac_a_xrun_count: u64,
    dac_b_xrun_count: u64,
    /// Cumulative GROUP recoveries. One per recovered xrun, not two: on a
    /// linked pair `snd_pcm_recover` prepares both children, so a per-child
    /// recovery counter would state a fact that is not true.
    group_recoveries: u64,
    /// How many times the pairwise baseline was re-latched after a recovery —
    /// an observable, never the bound. The bound is
    /// [`baseline_relatch_decision`]'s magnitude test.
    delay_baseline_relatches: u64,
    /// How many re-latches were REFUSED because the re-primed pair landed
    /// outside `max_delay_delta_frames` of its pre-fault baseline. Each one is
    /// also a fail-closed stop, so a nonzero value here is always paired with a
    /// restart.
    reprime_alignment_failures: u64,
    delay_delta_baseline: Option<i64>,
    last_delay_delta: Option<i64>,
    last_delay_delta_error: Option<i64>,
    /// The `(A, B)` child delays read by this period's
    /// [`Self::check_delay_delta`], so `dac_delay_frames` answers from that
    /// same pair instead of issuing two more `snd_pcm_delay` ioctls in the same
    /// period. Cleared at the top of every
    /// [`Self::write_dual_period`]: `None` means this period ran no check, and
    /// the pair is then read directly.
    last_child_delays: Option<(i64, i64)>,
    max_delay_delta_frames: i64,
    /// The two child period buffers, at the children's declared edge width —
    /// and the ONE place that width is represented at runtime. See
    /// [`ChildPeriods`] for why the width is the variant rather than a separate
    /// field beside two typed buffer pairs.
    periods: ChildPeriods,
}

/// One sample at a composite CHILD's edge width, and the conversion from the
/// program spine that produces it.
///
/// A CLOSED trait — exactly two implementations, both in this module — rather
/// than a conversion closure passed in by the caller. With a closure, a call
/// site could hand the split loop `jasper_pcm::s32_high_word_to_s16`
/// (UAC2 *capture* truncation) and put a half-LSB downward bias on every sample
/// at the speaker edge, and nothing about the split would look wrong. Here the
/// conversion is a property of the output type, so the wrong one is unreachable
/// rather than merely untested.
trait ChildEdgeSample: Copy {
    fn from_program(sample: ProgramSample) -> Self;
}

impl ChildEdgeSample for i16 {
    /// The composite's quantization: round-to-nearest, saturating — the SAME
    /// primitive the coherent sink's `S16Le` edge narrows through, so the two
    /// final edges cannot drift into rounding differently.
    fn from_program(sample: ProgramSample) -> Self {
        jasper_pcm::narrow_i32_to_i16_round(sample)
    }
}

impl ChildEdgeSample for ProgramSample {
    /// An `S32Le` child IS the spine's own width, so there is nothing to
    /// convert.
    fn from_program(sample: ProgramSample) -> Self {
        sample
    }
}

/// The composite's two child period buffers, at the children's declared edge
/// width.
///
/// An enum rather than two typed buffer pairs plus a `SampleFormat` field,
/// because the buffers' element type and the width the children negotiated are
/// ONE fact: a struct holding both could drift into an `S32Le` format field over
/// i16 buffers, and the write path would then hand `io_i32()` a slice of
/// half-samples — full-scale garbage at the speaker. Here the width IS the
/// variant, and [`Self::format`] reads it back off the same value the buffers
/// live in, so `/state` cannot report a width the buffers are not.
///
/// Both variants are allocated once, at open, and reused — never resized or
/// replaced on the audio path. Unlike the coherent sink's `dac_narrow_buf`, a
/// composite needs a scratch pair at EVERY width, because the 4-channel program
/// period has to be split into two stereo periods before either child can be
/// written.
enum ChildPeriods {
    S16 {
        a: Vec<i16>,
        b: Vec<i16>,
    },
    S32 {
        a: Vec<ProgramSample>,
        b: Vec<ProgramSample>,
    },
}

impl ChildPeriods {
    /// One stereo period per child, at `format`. `CHANNELS` (not the sink's
    /// 4-channel content width): each child is a stereo DAC.
    ///
    /// **Fallible, and only because of `S24_3Le`.** There is no packed-24
    /// variant, because this transport has no packed-24 child write path: the
    /// arms below hold an i16 pair or an i32 pair, and
    /// [`deinterleave_4ch_to_dual_stereo`] is generic over the sample TYPE —
    /// Rust has no 3-byte integer for it to be. So an `S24_3Le` declaration
    /// reaching a composite means the registry and this transport disagree, and
    /// the ONLY safe answer is to refuse. The registry holds every composite off
    /// this width, pinned by
    /// tests/test_dac_profiles.py::test_a_composite_never_declares_a_width_its_transport_refuses;
    /// jaspercurry/JTS#2257 tracks adding the packed child write path that would
    /// let a composite declare it.
    ///
    /// Refuse rather than fall back to `S16`, which is what a `_ =>` arm would
    /// do: `configure_pcm` reads the same declaration, so both children would
    /// have been asked for `S24_3LE` at open and passed their readbacks, and the
    /// write path would then put i16 half-samples on a 3-byte wire — full-scale
    /// garbage at two speakers, with `/state` reporting `S24_3LE` because
    /// [`Self::format`] reads the buffers.
    fn new(format: SampleFormat, period_frames: u32) -> Result<Self> {
        let samples = (period_frames as usize) * (CHANNELS as usize);
        Ok(match format {
            SampleFormat::S16Le => Self::S16 {
                a: vec![0i16; samples],
                b: vec![0i16; samples],
            },
            SampleFormat::S32Le => Self::S32 {
                a: vec![0 as ProgramSample; samples],
                b: vec![0 as ProgramSample; samples],
            },
            SampleFormat::S24_3Le => anyhow::bail!(
                "outputd composite sink cannot drive an {} child edge: the paired \
                 transport has no packed-24 child write path, so a composite must \
                 declare S16_LE or S32_LE (a child profile may still declare the \
                 packed edge for its own single-DAC case; see jaspercurry/JTS#2257)",
                format.as_str()
            ),
        })
    }

    /// The children's edge width, read off the buffers themselves — never a
    /// second copy that could disagree with what the write path writes.
    fn format(&self) -> SampleFormat {
        match self {
            Self::S16 { .. } => SampleFormat::S16Le,
            Self::S32 { .. } => SampleFormat::S32Le,
        }
    }

    /// Split one 4-channel program period into the two child buffers, at
    /// whichever width this pair negotiated.
    ///
    /// Re-run on every retry of a period rather than cached, because a recovery
    /// overwrites these buffers with silence for the re-prime.
    fn deinterleave(&mut self, samples_4ch: &[ProgramSample]) -> Result<()> {
        match self {
            Self::S16 { a, b } => deinterleave_4ch_to_dual_stereo(samples_4ch, a, b),
            Self::S32 { a, b } => deinterleave_4ch_to_dual_stereo(samples_4ch, a, b),
        }
    }

    /// How many frames one child period holds — the buffers' own length, not a
    /// negotiated value read from somewhere else.
    fn frames(&self) -> usize {
        let samples = match self {
            Self::S16 { a, .. } => a.len(),
            Self::S32 { a, .. } => a.len(),
        };
        samples / (CHANNELS as usize)
    }

    /// Overwrite both child buffers with silence, in place — the post-recovery
    /// re-prime's payload.
    ///
    /// In place rather than a fresh buffer because the re-prime runs on the
    /// SCHED_FIFO playout thread, where an allocation is a priority-inversion
    /// path — and because a re-prime that wrote anything but this pair's own
    /// buffers could write the wrong width.
    fn fill_silence(&mut self) {
        match self {
            Self::S16 { a, b } => {
                a.fill(0);
                b.fill(0);
            }
            Self::S32 { a, b } => {
                a.fill(0);
                b.fill(0);
            }
        }
    }
}

impl PairedCompositeSink {
    pub fn new(config: &Config) -> Result<Self> {
        let dac_a_pcm = config
            .dual_dac_a_pcm
            .as_ref()
            .context("dual Apple sink missing DAC A PCM")?
            .clone();
        let dac_b_pcm = config
            .dual_dac_b_pcm
            .as_ref()
            .context("dual Apple sink missing DAC B PCM")?
            .clone();

        // Built FIRST, before any PCM is opened: building them is also the check
        // that this transport can drive the declared child width at all (see
        // `ChildPeriods::new`), and a width it cannot drive must park at
        // EX_CONFIG 78 without first opening two USB DACs. It reads
        // `config.period_frames`, not a negotiated value, so nothing here
        // depends on the opens below.
        let periods = final_sink_startup(ChildPeriods::new(
            config.declared_dac_format,
            config.period_frames,
        ))?;

        // No ALSA content lane exists to negotiate — see `AlsaBackend::new`.
        let content_negotiated = synthetic_content_negotiated(config);

        let dac_a = final_sink_startup(
            PCM::new(&dac_a_pcm, Direction::Playback, false)
                .with_context(|| format!("opening outputd dual DAC A PCM {}", dac_a_pcm)),
        )?;
        let dac_a_negotiated = final_sink_startup(
            configure_pcm(PcmConfig {
                role: "dual_dac_a",
                pcm_name: &dac_a_pcm,
                pcm: &dac_a,
                sample_rate: config.sample_rate,
                period_frames: config.period_frames,
                channels: CHANNELS,
                negotiate_channels: false,
                // BOTH children request the registry-declared edge format, the
                // same declaration the coherent single DAC reads. Per-child
                // divergence is deliberately not modelled: the one registered
                // composite profile pairs two of the SAME dongle, so one
                // declaration describes both edges.
                //
                // A composite of unlike children would need a per-child
                // declaration in the registry first, and the thing that catches
                // its absence is the PER-CHILD READBACK — one child installing a
                // width other than the requested one parks at exit 78 naming
                // that child. NOT the `dac_a_negotiated != dac_b_negotiated`
                // check below: `NegotiatedPcm` compares geometry, not format.
                // The registry-side guards are
                // tests/test_dac_profiles.py::test_a_composite_never_declares_a_width_its_transport_refuses
                // and ::test_a_composite_may_diverge_from_its_child_only_at_that_capability_gap.
                format: config.declared_dac_format,
                buffer_frames: config.dac_buffer_frames,
                manual_start: true,
            })
            .with_context(|| format!("configuring outputd dual DAC A PCM {}", dac_a_pcm)),
        )?;

        let dac_b = final_sink_startup(
            PCM::new(&dac_b_pcm, Direction::Playback, false)
                .with_context(|| format!("opening outputd dual DAC B PCM {}", dac_b_pcm)),
        )?;
        let dac_b_negotiated = final_sink_startup(
            configure_pcm(PcmConfig {
                role: "dual_dac_b",
                pcm_name: &dac_b_pcm,
                pcm: &dac_b,
                sample_rate: config.sample_rate,
                period_frames: config.period_frames,
                channels: CHANNELS,
                negotiate_channels: false,
                // Same declaration as child A — see that call's comment.
                format: config.declared_dac_format,
                buffer_frames: config.dac_buffer_frames,
                manual_start: true,
            })
            .with_context(|| format!("configuring outputd dual DAC B PCM {}", dac_b_pcm)),
        )?;

        if dac_a_negotiated != dac_b_negotiated {
            return final_sink_startup(Err(anyhow::anyhow!(
                "dual Apple DACs negotiated different shapes: A={:?} B={:?}",
                dac_a_negotiated,
                dac_b_negotiated
            )));
        }

        let mut linked = false;
        match dac_a.link(&dac_b) {
            Ok(()) => {
                linked = true;
                log::info!("event=outputd.dual_apple.link status=ok");
            }
            Err(err) => {
                log::warn!("event=outputd.dual_apple.link status=failed detail={err}");
            }
        }

        // `link=ok` is a precondition for driving a composite at all: the
        // recovery model that makes the pair safe is built on `snd_pcm_link`
        // (group prepare, group re-prime, one atomic group start). Without it
        // the pair's post-recovery A/B skew is unbounded and unverifiable, and
        // on an active 2-way that skew IS the woofer/tweeter time alignment.
        // Under one audio transport (ADR-0100) there is no other transport to
        // fall back to, so the gate is unconditional.
        //
        // PARK-class (EX_CONFIG 78), like every other refusal in this
        // constructor: whether two devices will link is a property of the
        // devices and their drivers, so it answers identically on every restart.
        // Walking the restart ladder would only spend the box's start budget on
        // its way to `StartLimitAction=reboot`.
        if !linked {
            log::warn!("event=outputd.dual_apple.unlinked_pair_refused reason=link_required");
            return final_sink_startup(Err(anyhow::anyhow!(
                "outputd composite sink refuses to drive an unlinked child pair \
                 ({dac_a_pcm} + {dac_b_pcm}): snd_pcm_link is what makes the post-xrun group \
                 re-prime and atomic group start able to re-establish A/B alignment, so an \
                 unlinked pair has no safe recovery."
            )));
        }

        // `content_source=`, `content_format=` and `format=` spelled exactly as
        // the single sink's `event=outputd.alsa.opened` line spells them, so one
        // grep recipe reads both sinks. `format=` is the CHILDREN's edge — both
        // children, one declaration.
        log::info!(
            "event=outputd.dual_apple.opened content_source=shm_ring content_format={} dac_a_pcm={} dac_b_pcm={} sample_rate={} period_frames={} content_buffer_frames={} dac_buffer_frames={} linked={} max_delay_delta_frames={} format={}",
            config.content_format.as_str(),
            dac_a_pcm,
            dac_b_pcm,
            dac_a_negotiated.sample_rate,
            dac_a_negotiated.period_frames,
            content_negotiated.buffer_frames,
            dac_a_negotiated.buffer_frames,
            linked,
            config.dual_max_delay_delta_frames,
            config.declared_dac_format.as_str(),
        );

        Ok(Self {
            dac_a,
            dac_b,
            dac_a_pcm,
            dac_b_pcm,
            content_negotiated,
            dac_negotiated: dac_a_negotiated,
            counters: IoCounters::default(),
            linked,
            dac_a_xrun_count: 0,
            dac_b_xrun_count: 0,
            group_recoveries: 0,
            delay_baseline_relatches: 0,
            reprime_alignment_failures: 0,
            delay_delta_baseline: None,
            last_delay_delta: None,
            last_delay_delta_error: None,
            last_child_delays: None,
            max_delay_delta_frames: config.dual_max_delay_delta_frames,
            // `configure_pcm`'s final-edge readback checked the installed
            // client-side format on BOTH children against this requested one, so
            // buffers built at the request are buffers at what outputd is
            // running — neither child reached here otherwise.
            periods,
        })
    }

    pub fn counters(&self) -> IoCounters {
        self.counters
    }

    /// The format BOTH children's edges negotiated (readback-checked per child
    /// at open) and what `/state` reports as `dac.format` for this transport.
    ///
    /// One value for the pair: both children request one declaration and their
    /// buffers are one [`ChildPeriods`], so there is no second place this could
    /// disagree with what the write path actually writes.
    pub fn dac_format(&self) -> SampleFormat {
        self.periods.format()
    }

    pub fn dual_status(&self) -> CompositeStatus {
        CompositeStatus {
            dac_a_pcm: self.dac_a_pcm.clone(),
            dac_b_pcm: self.dac_b_pcm.clone(),
            linked: self.linked,
            delay_delta_frames: self.last_delay_delta,
            delay_delta_baseline_frames: self.delay_delta_baseline,
            delay_delta_error_frames: self.last_delay_delta_error,
            max_delay_delta_frames: self.max_delay_delta_frames,
            dac_a_xruns: self.dac_a_xrun_count,
            dac_b_xruns: self.dac_b_xrun_count,
            group_recoveries: self.group_recoveries,
            delay_baseline_relatches: self.delay_baseline_relatches,
            reprime_alignment_failures: self.reprime_alignment_failures,
        }
    }

    pub fn start_dacs(&self) -> Result<()> {
        if self.linked {
            if self.dac_a.state() != State::Running || self.dac_b.state() != State::Running {
                self.dac_a
                    .start()
                    .context("starting linked outputd dual Apple DACs")?;
            }
            let state_a = self.dac_a.state();
            let state_b = self.dac_b.state();
            if state_a != State::Running || state_b != State::Running {
                anyhow::bail!(
                    "linked outputd dual Apple DACs did not both enter Running state: dac_a={:?} dac_b={:?}",
                    state_a,
                    state_b
                );
            }
            return Ok(());
        }
        if self.dac_a.state() != State::Running {
            self.dac_a
                .start()
                .context("starting outputd dual Apple DAC A")?;
        }
        if self.dac_b.state() != State::Running {
            self.dac_b
                .start()
                .context("starting outputd dual Apple DAC B")?;
        }
        Ok(())
    }

    /// Split one 4-channel program period to the two children and write both —
    /// **the composite's single quantization, at the children's edge** — with a
    /// bounded linked-group recovery around the write.
    ///
    /// The split's width arm is chosen by [`ChildPeriods`], which is the
    /// children's negotiated width: an `S16Le` pair narrows once per sample
    /// during the split (round-to-nearest, the same primitive the coherent
    /// sink's `S16Le` edge uses), an `S32Le` pair carries the spine's own
    /// samples and converts nothing. Every buffer either arm touches was sized
    /// at open.
    ///
    /// **Every exit from this period is either the write completing or a bail**
    /// — there is no arm that returns `Ok` having silently given up, and no arm
    /// that retries without spending budget. An xrun is the one fault that gets
    /// a bounded second chance: the recovery ladder is recover → re-prime →
    /// group start → re-latch, and it bails at any rung it cannot complete
    /// (budget exhausted, an unlinked pair, an xrun on the just-prepared pair, a
    /// group start that does not reach Running, a re-latch outside the magnitude
    /// bound) as well as on the steady-state divergence guard. Every other error
    /// — a non-`EPIPE` `writei`, an IO handle, a `snd_pcm_delay` read —
    /// propagates.
    ///
    /// What it must NOT do is bail on the FIRST xrun: that is exit 1, and
    /// `Restart=on-failure` → `StartLimitBurst=5` → `StartLimitAction=reboot`
    /// turns a USB dongle burp into a reboot.
    ///
    /// **The loop is bounded by the budget, and the budget is declared here,
    /// outside it, on purpose.** Each recovery spends one unit, and the
    /// re-prime's own writes spend from the same unit — so a child that xruns
    /// forever bails after `MAX_RECOVERIES_PER_PERIOD` instead of spinning on
    /// outputd's SCHED_FIFO playout thread. Moving the declaration inside the
    /// loop re-zeroes it every pass and makes the recovery unbounded.
    pub fn write_dual_period(&mut self, samples_4ch: &[ProgramSample]) -> Result<()> {
        // The stashed pair belongs to the period whose check read it. Dropping it
        // HERE — not at the check — is what keeps a period that ends without one
        // (a child not Running, or a bail before the gate below) from serving the
        // previous period's depth to `dac_delay_frames`.
        self.last_child_delays = None;
        let mut recoveries = 0u32;
        loop {
            self.periods.deinterleave(samples_4ch)?;
            match self.write_children(&mut recoveries)? {
                ChildWriteOutcome::Complete => break,
                // The group was recovered, so BOTH children are prepared and
                // empty: re-establish alignment, then write this period again
                // from the top. Writing only "the rest" would be wrong — the
                // prepare dropped whatever either child had queued.
                ChildWriteOutcome::GroupRecovered => {
                    self.reprime_after_group_recovery(&mut recoveries)?
                }
            }
        }
        self.counters.dac_frames_written += (samples_4ch.len() / 4) as u64;
        if self.dac_a.state() == State::Running && self.dac_b.state() == State::Running {
            self.check_delay_delta()?;
        }
        Ok(())
    }

    /// Write the two child period buffers — whatever they hold at this point —
    /// to A, then B.
    ///
    /// Its own function because the re-prime needs the identical A-then-B
    /// interleave over a silent payload, and a second copy of this is exactly
    /// where "prime A fully, then prime B" would creep back in — the skew hazard
    /// the whole recovery model exists to avoid.
    ///
    /// The `.context(...)` strings are `&'static str` rather than `format!`-ed
    /// PCM names: this body is period-hot on the SCHED_FIFO playout thread and
    /// must not allocate. Both children are named literally so the message still
    /// says which one failed; the PCM aliases are on the open-time
    /// `event=outputd.dual_apple.opened` line, in STATUS, and on each child's
    /// `event=outputd.xrun` line.
    fn write_children(&mut self, recoveries: &mut u32) -> Result<ChildWriteOutcome> {
        let linked = self.linked;
        match &mut self.periods {
            ChildPeriods::S16 { a, b } => {
                let io_a = self
                    .dac_a
                    .io_i16()
                    .context("getting i16 IO handle for outputd dual Apple DAC A")?;
                if write_dac_fail_closed(
                    &io_a,
                    ChildWrite {
                        pcm: &self.dac_a,
                        pcm_name: &self.dac_a_pcm,
                        source: "dual_dac_a",
                        linked,
                    },
                    a,
                    ChildWriteLedger {
                        recoveries,
                        xrun_count: &mut self.counters.dac_xrun_count,
                        child_xrun_count: &mut self.dac_a_xrun_count,
                        group_recoveries: &mut self.group_recoveries,
                    },
                )? == ChildWriteOutcome::GroupRecovered
                {
                    return Ok(ChildWriteOutcome::GroupRecovered);
                }
                let io_b = self
                    .dac_b
                    .io_i16()
                    .context("getting i16 IO handle for outputd dual Apple DAC B")?;
                write_dac_fail_closed(
                    &io_b,
                    ChildWrite {
                        pcm: &self.dac_b,
                        pcm_name: &self.dac_b_pcm,
                        source: "dual_dac_b",
                        linked,
                    },
                    b,
                    ChildWriteLedger {
                        recoveries,
                        xrun_count: &mut self.counters.dac_xrun_count,
                        child_xrun_count: &mut self.dac_b_xrun_count,
                        group_recoveries: &mut self.group_recoveries,
                    },
                )
            }
            ChildPeriods::S32 { a, b } => {
                let io_a = self
                    .dac_a
                    .io_i32()
                    .context("getting i32 IO handle for outputd dual Apple DAC A")?;
                if write_dac_fail_closed(
                    &io_a,
                    ChildWrite {
                        pcm: &self.dac_a,
                        pcm_name: &self.dac_a_pcm,
                        source: "dual_dac_a",
                        linked,
                    },
                    a,
                    ChildWriteLedger {
                        recoveries,
                        xrun_count: &mut self.counters.dac_xrun_count,
                        child_xrun_count: &mut self.dac_a_xrun_count,
                        group_recoveries: &mut self.group_recoveries,
                    },
                )? == ChildWriteOutcome::GroupRecovered
                {
                    return Ok(ChildWriteOutcome::GroupRecovered);
                }
                let io_b = self
                    .dac_b
                    .io_i32()
                    .context("getting i32 IO handle for outputd dual Apple DAC B")?;
                write_dac_fail_closed(
                    &io_b,
                    ChildWrite {
                        pcm: &self.dac_b,
                        pcm_name: &self.dac_b_pcm,
                        source: "dual_dac_b",
                        linked,
                    },
                    b,
                    ChildWriteLedger {
                        recoveries,
                        xrun_count: &mut self.counters.dac_xrun_count,
                        child_xrun_count: &mut self.dac_b_xrun_count,
                        group_recoveries: &mut self.group_recoveries,
                    },
                )
            }
        }
    }

    /// Re-establish A/B alignment after a group recovery: re-prime BOTH children
    /// to the startup depth, interleaved, then start the group explicitly, then
    /// re-latch the pairwise baseline under a magnitude bound.
    ///
    /// **Why a re-prime and not "resume writing".** `snd_pcm_recover` prepared
    /// the group and dropped whatever either child had queued, so the pair is at
    /// a known-empty state — the only state from which alignment can be
    /// re-established rather than assumed. What must NOT happen is what a
    /// full-buffer refill would do: `manual_start` sets
    /// `start_threshold = buffer_frames`, so filling the buffer AUTO-STARTS the
    /// linked group the moment child A's buffer fills — before child B has been
    /// primed at all — baking in up to a full period of PERMANENT skew.
    ///
    /// Hence the startup path, reused rather than re-derived: prime to
    /// [`prime_periods`] depth (one period of buffer headroom, deliberately
    /// BELOW `start_threshold`, so nothing auto-starts), fill those periods
    /// through the same A-then-B [`Self::write_children`] the run loop uses (so
    /// the two children's fill states are equal at the moment of start), and
    /// only THEN call [`Self::start_dacs`], which on a linked pair starts both
    /// atomically and already asserts both reach Running.
    ///
    /// An xrun DURING the re-prime fails closed rather than recursing. A
    /// prepared, un-started stream has no playback position to underrun from, so
    /// an EPIPE here means the pair is not in the state the recovery just put it
    /// in. It is also what keeps this bounded: one recovery, one re-prime, no
    /// nesting.
    fn reprime_after_group_recovery(&mut self, recoveries: &mut u32) -> Result<()> {
        let pre_fault_baseline = self.delay_delta_baseline;
        let depth = prime_periods(
            self.dac_negotiated.buffer_frames,
            self.dac_negotiated.period_frames,
        );
        self.periods.fill_silence();
        let period_frames = self.periods.frames() as u64;
        for _ in 0..depth {
            if self.write_children(recoveries)? == ChildWriteOutcome::GroupRecovered {
                self.reprime_alignment_failures += 1;
                log::warn!("event=outputd.dual_apple.reprime status=xrun_during_reprime");
                anyhow::bail!(
                    "outputd dual Apple re-prime hit an xrun on a prepared child pair: \
                     refusing to layer a second recovery on a group state that has not \
                     been re-established"
                );
            }
            // These frames really were handed to the children, so they count:
            // `dac_frames_written` means "frames written to the DACs", not
            // "frames written except during recovery".
            self.counters.dac_frames_written += period_frames;
        }
        self.start_dacs()
            .context("starting outputd dual Apple DAC group after xrun recovery")?;
        self.relatch_delay_baseline(pre_fault_baseline)
    }

    /// Bless the re-primed pair's A/B offset as the new zero — but only if the
    /// pair came back to within `max_delay_delta_frames` of where it was.
    ///
    /// The re-latch is necessary: `snd_pcm_recover` resets the children's stream
    /// positions, a real and permanent step. Without it, the very next
    /// [`Self::check_delay_delta`] would measure the post-recovery offset
    /// against a pre-recovery baseline and bail — turning "bail on the first
    /// xrun" into "bail on the first period after the first xrun", with a
    /// scarier diagnosis (`delay_diverged` instead of `xrun`).
    ///
    /// The bound is what keeps the re-latch from laundering the fault: see
    /// [`baseline_relatch_decision`] for why the bound is a MAGNITUDE and not a
    /// count.
    fn relatch_delay_baseline(&mut self, pre_fault_baseline: Option<i64>) -> Result<()> {
        let delay_a = self
            .dac_a
            .delay()
            .context("reading outputd dual DAC A delay after re-prime")?;
        let delay_b = self
            .dac_b
            .delay()
            .context("reading outputd dual DAC B delay after re-prime")?;
        let delta = delay_a - delay_b;
        match baseline_relatch_decision(pre_fault_baseline, delta, self.max_delay_delta_frames) {
            BaselineRelatch::Accept => {
                self.delay_delta_baseline = Some(delta);
                self.last_delay_delta = Some(delta);
                self.last_delay_delta_error = Some(0);
                self.delay_baseline_relatches += 1;
                log::info!(
                    "event=outputd.dual_apple.reprime status=ok baseline_delta_frames={} \
                     prior_baseline_frames={} relatches={} max_delay_delta_frames={}",
                    delta,
                    pre_fault_baseline.unwrap_or(delta),
                    self.delay_baseline_relatches,
                    self.max_delay_delta_frames,
                );
                Ok(())
            }
            BaselineRelatch::Refuse => {
                self.reprime_alignment_failures += 1;
                let prior = pre_fault_baseline.unwrap_or(delta);
                log::warn!(
                    "event=outputd.dual_apple.reprime status=alignment_refused \
                     baseline_delta_frames={} prior_baseline_frames={} \
                     baseline_step_frames={} max_delay_delta_frames={}",
                    delta,
                    prior,
                    (delta - prior).abs(),
                    self.max_delay_delta_frames,
                );
                anyhow::bail!(
                    "outputd dual Apple re-prime did not restore alignment: baseline moved \
                     {} frames (from {} to {}), beyond the {}-frame tolerance",
                    (delta - prior).abs(),
                    prior,
                    delta,
                    self.max_delay_delta_frames
                );
            }
        }
    }

    /// Deepest queued child, in frames. Answers from the pair
    /// [`Self::check_delay_delta`] already read for THIS period; a period that
    /// ran no check (the pair was not Running, or the write bailed) reads the
    /// devices itself rather than serving the previous period's depth.
    pub fn dac_delay_frames(&self) -> Result<u64> {
        let (delay_a, delay_b) = match self.last_child_delays {
            Some(pair) => pair,
            None => (
                self.dac_a
                    .delay()
                    .context("reading outputd dual DAC A delay")?,
                self.dac_b
                    .delay()
                    .context("reading outputd dual DAC B delay")?,
            ),
        };
        Ok((delay_a.max(0) as u64).max(delay_b.max(0) as u64))
    }

    fn check_delay_delta(&mut self) -> Result<()> {
        let delay_a = self
            .dac_a
            .delay()
            .context("reading outputd dual DAC A delay")?;
        let delay_b = self
            .dac_b
            .delay()
            .context("reading outputd dual DAC B delay")?;
        self.last_child_delays = Some((delay_a, delay_b));
        let delta = delay_a - delay_b;
        let baseline = *self.delay_delta_baseline.get_or_insert(delta);
        let check = delay_delta_check(delta, baseline, self.max_delay_delta_frames);
        let error = check.error_frames;
        self.last_delay_delta = Some(delta);
        self.last_delay_delta_error = Some(error);
        if check.diverged {
            log::warn!(
                "event=outputd.dual_apple.delay_diverged current_delta_frames={} baseline_frames={} error_frames={} max_error_frames={}",
                delta,
                baseline,
                error,
                self.max_delay_delta_frames
            );
            anyhow::bail!(
                "outputd dual Apple delay divergence: current_delta={} baseline={} error={} max={}",
                delta,
                baseline,
                error,
                self.max_delay_delta_frames
            );
        }
        if self.dac_a.state() != State::Running || self.dac_b.state() != State::Running {
            anyhow::bail!(
                "outputd dual Apple bad PCM state: dac_a={:?} dac_b={:?}",
                self.dac_a.state(),
                self.dac_b.state()
            );
        }
        Ok(())
    }
}

/// Split one 4-channel program period into the composite's two stereo child
/// periods, at the children's declared edge width.
///
/// **The composite's ONLY conversion site.** The width is chosen by the output
/// slices' element type, through the closed [`ChildEdgeSample`] trait: `i16`
/// children quantize here, round-to-nearest and saturating, the same primitive
/// the coherent sink's `S16Le` edge narrows through; `i32` children are already
/// the spine's own width and are copied unconverted.
///
/// ONE loop over both widths, not one loop each: the frame arithmetic and the
/// two bounds checks are the fail-closed part (a short scratch would write a
/// partial period to a live DAC), and a second copy of them would be a twin that
/// drifts.
///
/// The channel map is width-independent: child A takes program channels 0/1,
/// child B takes 2/3.
fn deinterleave_4ch_to_dual_stereo<T: ChildEdgeSample>(
    samples_4ch: &[ProgramSample],
    out_a: &mut [T],
    out_b: &mut [T],
) -> Result<()> {
    if samples_4ch.len() % 4 != 0 {
        anyhow::bail!("active content period does not contain whole 4-channel frames");
    }
    let frames = samples_4ch.len() / 4;
    if out_a.len() < frames * 2 || out_b.len() < frames * 2 {
        anyhow::bail!("dual output scratch buffers are smaller than content period");
    }
    for frame in 0..frames {
        let src = frame * 4;
        let dst = frame * 2;
        out_a[dst] = T::from_program(samples_4ch[src]);
        out_a[dst + 1] = T::from_program(samples_4ch[src + 1]);
        out_b[dst] = T::from_program(samples_4ch[src + 2]);
        out_b[dst + 1] = T::from_program(samples_4ch[src + 3]);
    }
    Ok(())
}

/// What one composite child's period write did.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum ChildWriteOutcome {
    Complete,
    /// An xrun was recovered. On a linked pair `snd_pcm_recover` is a GROUP
    /// prepare, so BOTH children are now prepared and empty — the caller owes
    /// the group re-prime, the explicit group start and the bounded baseline
    /// re-latch before any further program audio is written.
    GroupRecovered,
}

/// Everything one composite child write needs to know about the child it is
/// writing.
struct ChildWrite<'a> {
    pcm: &'a PCM,
    pcm_name: &'a str,
    /// The `source=` token on this child's `event=outputd.xrun` line —
    /// `dual_dac_a` or `dual_dac_b`. Per-child attribution is the diagnostic
    /// that says WHICH dongle burped; the recovery it triggers is the group's.
    source: &'static str,
    linked: bool,
}

/// The counters one child write may move. All borrowed separately because they
/// live in different owners: the recovery budget is per-period and stack-local,
/// the xrun counts are the sink's, and the group-recovery count is the pair's.
struct ChildWriteLedger<'a> {
    /// Per-PERIOD recovery budget, shared with the `Ok(0)` arm exactly as the
    /// coherent single sink shares it. Reset by the caller once per period.
    recoveries: &'a mut u32,
    /// The sink-level cumulative xrun count — the doctor's consumer, and what
    /// `count=` on the event line reports (same meaning as the single path's
    /// `count=`).
    xrun_count: &'a mut u64,
    /// This child's own cumulative xrun count, reported in `/state` only.
    child_xrun_count: &'a mut u64,
    /// Cumulative group recoveries ATTEMPTED. Incremented with the xrun
    /// counters, before `try_recover`, so the event line can report it — a
    /// `try_recover` that fails propagates and stops the sink, so the count can
    /// over-report by at most the one terminal period.
    group_recoveries: &'a mut u64,
}

/// One composite CHILD's period write, over whatever sample type its negotiated
/// edge takes.
///
/// Generic for the same reason `write_dac_frames` is: whatever this function's
/// xrun policy is, it must not be able to DIFFER between an S16 and an S32
/// child. The caller fetches the IO handle (`io_i16`/`io_i32` per its
/// `ChildPeriods` arm) rather than this function taking the `PCM` and choosing,
/// which makes the width the caller's single decision — and lets the caller use
/// `&'static str` contexts on the period-hot path.
///
/// **The recovery is the GROUP's, and this function does exactly its own half of
/// it.** It attributes the xrun to the reporting child, calls `try_recover`
/// ONCE (on a linked pair that call IS the group prepare — calling it again for
/// the sibling would double-prepare), spends one unit of the SHARED
/// [`xrun_policy`] budget, and hands the re-prime/re-start/re-latch back to
/// [`PairedCompositeSink::write_dual_period`]. It cannot do that half itself:
/// re-priming means writing to BOTH children interleaved, and this function
/// holds one.
///
/// **An UNLINKED pair bails instead.** With `linked=false` there is no atomic
/// group restart to re-establish alignment with, so a recovered pair's A/B skew
/// is unbounded and unverifiable. That is also why `link=ok` is a precondition
/// this sink refuses to start without ([`PairedCompositeSink::new`]).
///
/// `Ok(0)` rides the same budget the coherent single sink gives it rather than
/// bailing on the first occurrence: a spurious zero-frame return is not an xrun,
/// moves no stream position, and needs no group action, so a hard bail there
/// would only put the box back on the restart ladder.
fn write_dac_fail_closed<S: Copy>(
    io: &IO<'_, S>,
    child: ChildWrite<'_>,
    samples: &[S],
    ledger: ChildWriteLedger<'_>,
) -> Result<ChildWriteOutcome> {
    let frames_total = samples.len() / (CHANNELS as usize);
    let mut frames_done = 0usize;
    while frames_done < frames_total {
        let offset = frames_done * (CHANNELS as usize);
        match io.writei(&samples[offset..]) {
            Ok(0) => {
                *ledger.recoveries += 1;
                if xrun_policy(*ledger.recoveries) == XrunAction::GiveUp {
                    anyhow::bail!(
                        "outputd dual Apple DAC {} writei returned 0 frames repeatedly",
                        child.pcm_name
                    );
                }
            }
            Ok(n) => frames_done += n,
            Err(e) => {
                let errno = e.errno();
                if is_xrun_errno(errno) {
                    *ledger.xrun_count += 1;
                    *ledger.child_xrun_count += 1;
                    let pending = frames_total - frames_done;
                    if child.linked {
                        *ledger.group_recoveries += 1;
                    }
                    // ONE event line for both outcomes. `linked=` is what says
                    // which one this is, so a journal recipe reads the recovered
                    // and the refused case with the same grep — and the two
                    // cannot drift into reporting different fields.
                    log::warn!(
                        "event=outputd.xrun source={} pcm={} count={} frames_pending={} group_recoveries={} linked={}",
                        child.source,
                        child.pcm_name,
                        *ledger.xrun_count,
                        pending,
                        *ledger.group_recoveries,
                        child.linked
                    );
                    if !child.linked {
                        anyhow::bail!(
                            "outputd dual Apple DAC {} aborted on xrun/suspend errno={errno}: \
                             the pair is not snd_pcm_link'ed, so no atomic group restart can \
                             re-establish A/B alignment after a recovery",
                            child.pcm_name
                        );
                    }
                    child
                        .pcm
                        .try_recover(e, true)
                        .context("recovering outputd dual Apple DAC group xrun")?;
                    *ledger.recoveries += 1;
                    if xrun_policy(*ledger.recoveries) == XrunAction::GiveUp {
                        anyhow::bail!(
                            "outputd dual Apple DAC group xrun recovery exceeded {} attempts in one period",
                            MAX_RECOVERIES_PER_PERIOD
                        );
                    }
                    return Ok(ChildWriteOutcome::GroupRecovered);
                }
                log_dac_write_failed(
                    child.source,
                    child.pcm_name,
                    errno,
                    frames_total - frames_done,
                );
                return Err(e)
                    .context(format!("writing outputd dual Apple DAC {}", child.pcm_name));
            }
        }
    }
    Ok(ChildWriteOutcome::Complete)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::config::DEFAULT_DUAL_MAX_DELAY_DELTA_FRAMES;
    use jasper_pcm::widen_i16_to_i32 as w;

    /// The 4-channel program period every split fixture below feeds, so the two
    /// widths are compared on the SAME audio rather than on two hand-written
    /// vectors that could quietly differ.
    ///
    /// The INPUT is a program period (i32 spine), so it has to be written at that
    /// scale — bare `10` here is 10/65536 of an S16 LSB and narrows to silence,
    /// and type inference accepts the unwidened literal without complaint.
    fn split_fixture() -> [ProgramSample; 8] {
        [w(10), w(11), w(20), w(21), w(12), w(13), w(22), w(23)]
    }

    #[test]
    fn deinterleaves_active_4ch_to_one_stereo_period_per_s16_child() {
        // THE TRANSPARENCY PROOF for every live composite box: `S16Le` children
        // are what the registry declares today, so this is the arm every shipped
        // composite runs.
        let mut a = vec![0i16; 4];
        let mut b = vec![0i16; 4];

        deinterleave_4ch_to_dual_stereo(&split_fixture(), &mut a, &mut b).unwrap();

        // Child A takes program channels 0/1, child B takes 2/3.
        assert_eq!(a, vec![10, 11, 12, 13]);
        assert_eq!(b, vec![20, 21, 22, 23]);
    }

    #[test]
    fn deinterleaves_active_4ch_to_one_stereo_period_per_s32_child() {
        // The dormant arm: nothing in the tree declares an S32 composite yet.
        // The channel map is the SAME assertion as the S16 arm, at the spine's
        // own scale. If the map ever diverged between arms, one child would play
        // the other's audio on a wide box and no S16 test would notice.
        let mut a = vec![0 as ProgramSample; 4];
        let mut b = vec![0 as ProgramSample; 4];

        deinterleave_4ch_to_dual_stereo(&split_fixture(), &mut a, &mut b).unwrap();

        assert_eq!(a, vec![w(10), w(11), w(12), w(13)]);
        assert_eq!(b, vec![w(20), w(21), w(22), w(23)]);
    }

    #[test]
    fn the_s16_child_edge_quantizes_by_rounding_and_saturates_at_the_rails() {
        // The composite's own single quantization must be the SAME
        // round-to-nearest the coherent sink's S16 edge uses, not a truncation.
        // A widened fixture cannot tell those apart, so this off-grid vector is
        // what pins it.
        let mut a = vec![0i16; 2];
        let mut b = vec![0i16; 2];

        deinterleave_4ch_to_dual_stereo(
            // ch0: half an S16 LSB up  -> rounds to 1
            // ch1: half an S16 LSB down -> rounds to 0 (halves go toward +inf)
            // ch2/ch3: both i32 rails   -> saturate, never wrap
            &[32_768, -32_768, ProgramSample::MAX, ProgramSample::MIN],
            &mut a,
            &mut b,
        )
        .unwrap();

        assert_eq!(a, vec![1, 0], "the child edge must round, not truncate");
        assert_eq!(
            b,
            vec![i16::MAX, i16::MIN],
            "and must saturate at the rails"
        );
    }

    /// **LOAD-BEARING — do not weaken.** This is the ONLY test in the tree that
    /// catches an `S32Le` child converting when it must copy — a 65536×
    /// resolution loss on the wide composite arm.
    ///
    /// Its on-grid sibling `deinterleaves_active_4ch_to_one_stereo_period_per_s32_child`
    /// CANNOT catch that class, and this is measured, not assumed: wiring
    /// `ChildEdgeSample for ProgramSample` to
    /// `widen_i16_to_i32(narrow_i32_to_i16_round(s))` leaves that test GREEN,
    /// because its fixture is built from widened S16 values and a widened S16
    /// value round-trips through narrow-then-widen exactly. Only an OFF-GRID
    /// vector — samples that are not multiples of 65536 — can tell a copy from a
    /// round trip.
    ///
    /// So the tempting cleanup is the dangerous one: consolidating the two S32
    /// tests and keeping the channel-map one would disarm the guard while
    /// leaving the suite green. If they are ever merged, the surviving test must
    /// carry THIS off-grid vector.
    #[test]
    fn an_s32_child_edge_converts_nothing_at_all() {
        // Fed the exact vector the S16 arm above rounds and saturates, every
        // sample has to survive bit-for-bit: a stray narrow-then-widen here
        // would cost 16 bits per sample and read as "quieter, grainier" with
        // nothing in any counter to show for it.
        let off_grid = [32_768, -32_768, ProgramSample::MAX, ProgramSample::MIN];
        let mut a = vec![0 as ProgramSample; 2];
        let mut b = vec![0 as ProgramSample; 2];

        deinterleave_4ch_to_dual_stereo(&off_grid, &mut a, &mut b).unwrap();

        assert_eq!(a, vec![32_768, -32_768], "an S32 child must not round");
        assert_eq!(
            b,
            vec![ProgramSample::MAX, ProgramSample::MIN],
            "an S32 child must not clamp to the S16 rails"
        );
    }

    #[test]
    fn the_composite_edge_rejects_scratch_buffers_smaller_than_the_period() {
        // Asserted at BOTH child widths: a short scratch would otherwise write a
        // partial period to a live DAC, and the bounds check lives in the shared
        // generic body — so if one width ever skipped it, that would be a
        // width-specific hole in a fail-closed guard.
        let mut a16 = vec![0i16; 2];
        let mut b16 = vec![0i16; 2];
        let mut a32 = vec![0 as ProgramSample; 2];
        let mut b32 = vec![0 as ProgramSample; 2];

        for err in [
            deinterleave_4ch_to_dual_stereo(&[w(1); 8], &mut a16, &mut b16).unwrap_err(),
            deinterleave_4ch_to_dual_stereo(&[w(1); 8], &mut a32, &mut b32).unwrap_err(),
        ] {
            assert!(
                err.to_string().contains("smaller than content period"),
                "{err}"
            );
        }

        for err in [
            deinterleave_4ch_to_dual_stereo(&[w(1); 7], &mut a16, &mut b16).unwrap_err(),
            deinterleave_4ch_to_dual_stereo(&[w(1); 7], &mut a32, &mut b32).unwrap_err(),
        ] {
            assert!(err.to_string().contains("whole 4-channel frames"), "{err}");
        }
    }

    #[test]
    fn child_periods_allocate_one_stereo_pair_at_the_declared_width() {
        // Sized once, at open, per child: `CHANNELS` (2) x period frames, NOT the
        // sink's 4-channel content width. A pair sized at 4 channels would be
        // twice the mlocked bytes it needs; a pair sized at 1 would let the split
        // hit its own bounds check every period.
        let narrow = ChildPeriods::new(SampleFormat::S16Le, 1024).unwrap();
        match &narrow {
            ChildPeriods::S16 { a, b } => {
                assert_eq!(a.len(), 2048);
                assert_eq!(b.len(), 2048);
                assert!(a.iter().chain(b.iter()).all(|&s| s == 0));
            }
            ChildPeriods::S32 { .. } => panic!("S16Le children must hold i16 buffers"),
        }

        let wide = ChildPeriods::new(SampleFormat::S32Le, 1024).unwrap();
        match &wide {
            ChildPeriods::S32 { a, b } => {
                assert_eq!(a.len(), 2048);
                assert_eq!(b.len(), 2048);
                assert!(a.iter().chain(b.iter()).all(|&s| s == 0));
            }
            ChildPeriods::S16 { .. } => panic!("S32Le children must hold i32 buffers"),
        }
    }

    #[test]
    fn child_periods_report_the_width_their_buffers_actually_are() {
        // `PairedCompositeSink::dac_format` — and through it `/state.dac.format`
        // and the chip-AEC alignment identity — reads this. It has to be derived
        // from the buffers rather than stored beside them: a second copy of the
        // width could disagree with what the write path writes.
        for format in [SampleFormat::S16Le, SampleFormat::S32Le] {
            assert_eq!(ChildPeriods::new(format, 64).unwrap().format(), format);
        }
    }

    #[test]
    fn a_composite_child_edge_of_packed_24_is_refused_not_silently_narrowed() {
        // The composite has no packed-24 child write path, so this declaration
        // means the registry and this transport disagree. A CHILD PROFILE may
        // legitimately declare the packed edge for its own single-DAC case — the
        // Apple dongle does — because the emitted format is resolved from the
        // ARMED profile's id; what must never reach here is a COMPOSITE
        // declaring it. jaspercurry/JTS#2257 is the unlock.
        //
        // What a `_ => Self::S16 {..}` fallback would do instead is the whole
        // reason this is fallible: `configure_pcm` reads the SAME declaration,
        // so both children would be asked for `S24_3LE` and pass their
        // readbacks, and the write path would then put i16 half-samples on a
        // 3-byte wire — full-scale garbage at two speakers, while `/state`
        // reported `S24_3LE` because `format()` reads the buffers.
        //
        // `match` rather than `unwrap_err()`: `ChildPeriods` deliberately has no
        // `Debug` — it holds two whole period buffers.
        let err = match ChildPeriods::new(SampleFormat::S24_3Le, 1024) {
            Ok(_) => panic!("a packed-24 child edge must be refused, not built"),
            Err(err) => err,
        };
        let text = err.to_string();
        assert!(text.contains("S24_3LE"), "{text}");
        assert!(text.contains("no packed-24 child write path"), "{text}");
        // The other two widths still build, so the refusal is not a blanket one.
        assert!(ChildPeriods::new(SampleFormat::S16Le, 1024).is_ok());
        assert!(ChildPeriods::new(SampleFormat::S32Le, 1024).is_ok());
    }

    #[test]
    fn a_packed_24_composite_declaration_parks_the_unit_instead_of_restart_looping() {
        // `PairedCompositeSink::new` wraps the construction in
        // `final_sink_startup`, so the refusal above has to carry the marker
        // `main()` turns into EX_CONFIG 78. A restart cannot change a registry
        // declaration, and this unit's restart loop escalates to
        // `StartLimitAction=reboot`.
        let error = match final_sink_startup(ChildPeriods::new(SampleFormat::S24_3Le, 1024)) {
            Ok(_) => panic!("a packed-24 child edge must be refused, not built"),
            Err(error) => error,
        };
        assert!(error
            .downcast_ref::<FinalSinkStartupConfigError>()
            .is_some());
    }

    #[test]
    fn the_divergence_check_measures_drift_from_the_baseline_not_the_raw_offset() {
        // A pair sitting at a large but STABLE offset is aligned, not diverged —
        // the baseline is the zero.
        let check = delay_delta_check(500, 500, 48);
        assert_eq!(check.error_frames, 0);
        assert!(!check.diverged);

        // Sign-independent: the guard is a magnitude.
        assert_eq!(delay_delta_check(470, 500, 48).error_frames, 30);
        assert_eq!(delay_delta_check(530, 500, 48).error_frames, 30);
        assert!(!delay_delta_check(470, 500, 48).diverged);
        assert!(!delay_delta_check(530, 500, 48).diverged);

        // Negative baselines (child B ahead of child A) behave the same.
        assert_eq!(delay_delta_check(-500, -530, 48).error_frames, 30);
        assert!(!delay_delta_check(-500, -530, 48).diverged);
    }

    #[test]
    fn the_divergence_boundary_is_inclusive_at_the_tolerance() {
        // `error > max` bails, so error == max is accepted. Asserted because
        // the re-latch bound below uses the SAME constant and must agree with
        // it at the boundary — one tolerance, one meaning.
        assert!(!delay_delta_check(548, 500, 48).diverged);
        assert!(delay_delta_check(549, 500, 48).diverged);
        assert!(!delay_delta_check(452, 500, 48).diverged);
        assert!(delay_delta_check(451, 500, 48).diverged);
    }

    #[test]
    fn a_within_tolerance_reprime_relatches_the_baseline() {
        // The recovery reset both children's stream positions, so the offset
        // legitimately steps. Within tolerance the new offset becomes the zero;
        // without this the very next steady-state check would bail with
        // `delay_diverged` on the period after the xrun.
        assert_eq!(
            baseline_relatch_decision(Some(500), 500, 48),
            BaselineRelatch::Accept
        );
        assert_eq!(
            baseline_relatch_decision(Some(500), 540, 48),
            BaselineRelatch::Accept
        );
        assert_eq!(
            baseline_relatch_decision(Some(500), 460, 48),
            BaselineRelatch::Accept
        );
        // Inclusive at the tolerance, exactly as the steady-state guard is.
        assert_eq!(
            baseline_relatch_decision(Some(500), 548, 48),
            BaselineRelatch::Accept
        );
        assert_eq!(
            baseline_relatch_decision(Some(500), 452, 48),
            BaselineRelatch::Accept
        );
    }

    #[test]
    fn a_full_period_of_baked_in_skew_is_refused_not_relatched() {
        // THE case the magnitude bound exists for. At 48 kHz one 128-frame
        // period is 2.667 ms; on an active 2-way that offset IS the
        // woofer/tweeter time alignment, and a re-latch would bless it
        // permanently. 128 frames is ~2.7x the 48-frame default tolerance, so
        // the steady-state guard WOULD have caught it — the bound is what stops
        // the re-latch from laundering it first.
        assert_eq!(
            baseline_relatch_decision(Some(500), 500 + 128, DEFAULT_DUAL_MAX_DELAY_DELTA_FRAMES),
            BaselineRelatch::Refuse
        );
        assert_eq!(
            baseline_relatch_decision(Some(500), 500 - 128, DEFAULT_DUAL_MAX_DELAY_DELTA_FRAMES),
            BaselineRelatch::Refuse
        );
        // And the first frame past the tolerance, in both directions.
        assert_eq!(
            baseline_relatch_decision(Some(500), 549, 48),
            BaselineRelatch::Refuse
        );
        assert_eq!(
            baseline_relatch_decision(Some(500), 451, 48),
            BaselineRelatch::Refuse
        );
    }

    #[test]
    fn a_fault_before_the_first_latch_has_no_alignment_to_violate() {
        // No steady-state zero was ever latched, so there is nothing to launder
        // and nothing to compare against. Refusing here would fail closed on a
        // fact nobody knows. Accepts at any magnitude, deliberately.
        assert_eq!(
            baseline_relatch_decision(None, 0, 48),
            BaselineRelatch::Accept
        );
        assert_eq!(
            baseline_relatch_decision(None, 100_000, 48),
            BaselineRelatch::Accept
        );
    }

    #[test]
    fn the_reprime_writes_silence_at_whichever_width_the_children_negotiated() {
        // The re-prime's payload comes from the children's OWN buffers, so it
        // cannot be the wrong width — and it is written in place, because the
        // re-prime runs on the SCHED_FIFO playout thread where an allocation is
        // a priority-inversion path.
        let mut s16 = ChildPeriods::new(SampleFormat::S16Le, 2).expect("s16 pair");
        s16.deinterleave(&[w(1), w(2), w(3), w(4), w(5), w(6), w(7), w(8)])
            .expect("split");
        match &s16 {
            ChildPeriods::S16 { a, b } => {
                assert_eq!(a.as_slice(), &[1, 2, 5, 6]);
                assert_eq!(b.as_slice(), &[3, 4, 7, 8]);
            }
            ChildPeriods::S32 { .. } => panic!("built S16, got S32"),
        }
        s16.fill_silence();
        match &s16 {
            ChildPeriods::S16 { a, b } => {
                assert!(a.iter().all(|s| *s == 0), "child A not silent: {a:?}");
                assert!(b.iter().all(|s| *s == 0), "child B not silent: {b:?}");
                // Silence FILLS the period; a shortened buffer would prime a
                // different depth than `prime_periods` computed.
                assert_eq!(a.len(), 4);
                assert_eq!(b.len(), 4);
            }
            ChildPeriods::S32 { .. } => panic!("built S16, got S32"),
        }

        let mut s32 = ChildPeriods::new(SampleFormat::S32Le, 2).expect("s32 pair");
        s32.deinterleave(&[w(1), w(2), w(3), w(4), w(5), w(6), w(7), w(8)])
            .expect("split");
        s32.fill_silence();
        match &s32 {
            ChildPeriods::S32 { a, b } => {
                assert!(a.iter().all(|s| *s == 0), "child A not silent: {a:?}");
                assert!(b.iter().all(|s| *s == 0), "child B not silent: {b:?}");
                assert_eq!(a.len(), 4);
                assert_eq!(b.len(), 4);
            }
            ChildPeriods::S16 { .. } => panic!("built S32, got S16"),
        }
    }
}
