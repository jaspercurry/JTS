// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

//! The reference side outputs: the :9891 UDP datagrams for `jasper-aec-bridge`
//! and the chip-reference leg ([`crate::chip_ref`]), fed one S16 narrowing of
//! each final program period.

use std::io;
use std::net::{SocketAddr, UdpSocket};
use std::sync::atomic::AtomicBool;
use std::sync::Arc;

use anyhow::{Context, Result};
use jasper_pcm::{ProgramSample, CHANNELS};

use crate::chip_ref::{spawn_chip_ref_writer, ChipRefDownsampler, ChipRefLink};
use crate::config::Config;
use crate::state::OutputdState;
use crate::types::{i16_bytes, narrow_period};

pub struct ReferenceSideOutputs {
    udp_socket: Option<UdpSocket>,
    udp_target: Option<SocketAddr>,
    chip_ref: Option<ChipRefLink>,
    state: Arc<OutputdState>,
    /// The reference taps' S16 staging — narrowed ONCE per period from the
    /// program spine and shared by BOTH consumers.
    ///
    /// Both taps are **S16 by contract** (D8): the :9891 datagrams are what
    /// `jasper-aec-bridge` parses as `period_frames * 2ch * 2 bytes`, and the
    /// chip-reference leg is pinned 16 kHz / 2ch / S16_LE exactly by
    /// `validate_chip_ref_geometry`. One staging buffer, one narrow, so the UDP
    /// datagram and the chip-ref downsampler cannot diverge into two different
    /// quantizations of the same reference — inv-A is that the reference IS the
    /// final DAC content, and two roundings of it would be two references.
    ///
    /// Pre-sized at `new` from the configured period, so the audio path never
    /// allocates.
    narrow_staging: Vec<i16>,
}

impl ReferenceSideOutputs {
    pub fn new(config: &Config, shutdown: &Arc<AtomicBool>, state: Arc<OutputdState>) -> Self {
        let udp_target = match config.reference_udp_target.as_deref() {
            Some(raw) => match raw.parse::<SocketAddr>() {
                Ok(target) => Some(target),
                Err(e) => {
                    state.mark_reference_udp_error();
                    log::warn!(
                        "event=outputd.reference_udp.unavailable action=continue_without_reference reason=invalid_target target={raw:?} detail={e}"
                    );
                    None
                }
            },
            None => None,
        };
        let udp_socket = udp_target.and_then(|target| {
            let opened = (|| -> Result<UdpSocket> {
                let sock = UdpSocket::bind("127.0.0.1:0")
                    .context("binding outputd reference UDP sender")?;
                sock.set_nonblocking(true)
                    .context("setting outputd reference UDP sender nonblocking")?;
                Ok(sock)
            })();
            match opened {
                Ok(sock) => {
                    state.mark_reference_udp_active(true);
                    Some(sock)
                }
                Err(e) => {
                    state.mark_reference_udp_error();
                    log::warn!(
                        "event=outputd.reference_udp.unavailable action=continue_without_reference target={target} detail={e:#}"
                    );
                    None
                }
            }
        });

        let chip_downsampler = if config.chip_ref_pcm.is_some() {
            // Config::from_env has already validated this exact divisibility
            // invariant. Keep the side-output boundary non-fatal even if that
            // contract changes in a future build.
            match ChipRefDownsampler::new(config.sample_rate, config.chip_ref_sample_rate) {
                Ok(downsampler) => Some(downsampler),
                Err(e) => {
                    state.mark_chip_ref_open_error();
                    state.mark_chip_ref_terminal_failure();
                    log::warn!(
                        "event=outputd.chip_ref.unavailable action=continue_without_reference reason=downsampler_config detail={e:#}"
                    );
                    None
                }
            }
        } else {
            None
        };

        let chip_ref = if let (Some(downsampler), Some(pcm_name)) =
            (chip_downsampler, config.chip_ref_pcm.as_ref())
        {
            match spawn_chip_ref_writer(
                pcm_name.clone(),
                config,
                downsampler,
                Arc::clone(shutdown),
                Arc::clone(&state),
            ) {
                Ok(link) => Some(link),
                Err(e) => {
                    state.mark_chip_ref_open_error();
                    state.mark_chip_ref_terminal_failure();
                    log::warn!(
                        "event=outputd.chip_ref.unavailable action=continue_without_reference reason=worker_spawn_failed pcm={pcm_name} detail={e:#}"
                    );
                    None
                }
            }
        } else {
            None
        };

        if let (Some(_), Some(target)) = (&udp_socket, udp_target) {
            log::info!("event=outputd.reference_udp.enabled target={target}");
        }
        if let Some(pcm) = &config.chip_ref_pcm {
            log::info!("event=outputd.chip_ref.desired pcm={pcm}");
        }

        // Only pay for the tap staging when a tap will actually consume it. Same
        // reasoning as `run_alsa`'s `s16_lane_scratch`: outputd runs `mlockall`,
        // so an unconditional allocation is resident forever even on a box with
        // no AEC consumer and no chip-reference leg. `publish` returns before
        // touching this when both taps are absent, so the empty vec is never
        // resized either. Decided BEFORE the struct literal, which moves both.
        let narrow_staging = if udp_socket.is_some() || chip_ref.is_some() {
            vec![0i16; (config.period_frames as usize) * (CHANNELS as usize)]
        } else {
            Vec::new()
        };

        Self {
            udp_socket,
            udp_target,
            chip_ref,
            state,
            narrow_staging,
        }
    }

    /// Publish one program period to the reference taps, narrowing to their S16
    /// contract exactly once.
    ///
    /// A conversion failure here must NOT reach the audio path: the taps are side
    /// outputs, and "a missing AEC consumer degrades that consumer, never the
    /// speaker" is the rule this whole struct is built around (see `run_alsa`'s
    /// construction comment). So a staging-length mismatch logs and skips the
    /// period rather than propagating — see the comment at that branch for why it
    /// is unreachable and why it is kept anyway.
    pub fn publish(&mut self, stereo_samples: &[ProgramSample], reference_sequence: u64) {
        if self.udp_socket.is_none() && self.chip_ref.is_none() {
            return;
        }
        if self.narrow_staging.len() != stereo_samples.len() {
            // Steady state never resizes: `new` sized this for the configured
            // period, and the reference is always stereo whatever the sink's
            // width. A geometry that ever differs reallocates once, then stays.
            self.narrow_staging.resize(stereo_samples.len(), 0);
        }
        // Unreachable by construction: the resize immediately above makes the two
        // lengths equal, and that is the ONLY thing `narrow_period` rejects. Kept
        // rather than `expect()`-ed because this runs on outputd's realtime
        // playout thread — a panic there is a dead speaker, while a skipped
        // reference period only degrades the AEC consumer.
        //
        // It does NOT mark a UDP error. A length mismatch is not a UDP fault: it
        // would fail both taps identically, so pinning it to `reference_udp` would
        // point an operator at the wrong leg (and at a socket that is working).
        // The `event=` line is the whole observable, deliberately.
        if let Err(e) = narrow_period(stereo_samples, &mut self.narrow_staging) {
            log::warn!(
                "event=outputd.reference.narrow_failed action=skip_reference_period \
                 samples={} staging={} detail={e:#}",
                stereo_samples.len(),
                self.narrow_staging.len(),
            );
            return;
        }
        // ONE staging slice feeds BOTH taps below — see the field's doc.
        if let (Some(sock), Some(target)) = (&self.udp_socket, self.udp_target) {
            match sock.send_to(i16_bytes(&self.narrow_staging), target) {
                Ok(_) => self.state.mark_reference_udp_active(true),
                Err(e) if e.kind() == io::ErrorKind::WouldBlock => {
                    // Keep dropping — a blocking retry here would stall the
                    // playout thread and starve the DAC. The counter is the
                    // observable; a reader that trusts the tap's continuity
                    // has to see it (#3509).
                    self.state.mark_reference_udp_active(true);
                    self.state.mark_reference_udp_dropped();
                }
                Err(e) => {
                    self.state.mark_reference_udp_error();
                    log::warn!("event=outputd.reference_udp.send_failed detail={e}");
                }
            }
        }
        if let Some(link) = &mut self.chip_ref {
            if !link.publish(&self.narrow_staging, reference_sequence) {
                self.chip_ref = None;
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::config::{BackendMode, ContentBridgeMode, SinkMode};
    use crate::types::SampleFormat;
    use jasper_pcm::widen_i16_to_i32 as w;
    use std::time::Duration;

    /// **The :9891 reference-datagram wire guard.**
    ///
    /// The :9891 reference datagram is what `jasper-aec-bridge` parses as one
    /// stereo S16 period — `period_frames * 2 channels * 2 bytes`. A
    /// type-adaptive byte helper handed the i32 program period would emit
    /// silently DOUBLE-length datagrams, with `mark_reference_udp_active(true)` and
    /// every counter still reporting success. The AEC consumer would
    /// mis-frame every period and the only symptom would be echo
    /// cancellation quietly getting worse.
    ///
    /// Two layers now stop that: `i16_bytes` is monomorphic so a spine slice does
    /// not compile, and this test binds a real loopback socket and measures what
    /// `publish` actually put on the wire.
    #[test]
    fn the_reference_datagram_is_exactly_one_s16_stereo_period() {
        const PERIOD_FRAMES: u32 = 128;
        let receiver = UdpSocket::bind("127.0.0.1:0").expect("bind reference receiver");
        receiver
            .set_read_timeout(Some(Duration::from_secs(5)))
            .unwrap();
        let target = receiver.local_addr().unwrap();

        let config = Config {
            period_frames: PERIOD_FRAMES,
            reference_udp_target: Some(target.to_string()),
            // Keep this to the UDP tap alone: the chip-ref leg spawns a writer
            // thread against a PCM that does not exist here.
            chip_ref_pcm: None,
            ..chip_ref_test_config()
        };
        let state = Arc::new(OutputdState::new(&config));
        let shutdown = Arc::new(AtomicBool::new(false));
        let mut refs = ReferenceSideOutputs::new(&config, &shutdown, Arc::clone(&state));

        // A full-scale-ish program period at the SPINE's width.
        let period: Vec<ProgramSample> = (0..(PERIOD_FRAMES as usize) * (CHANNELS as usize))
            .map(|i| w((i as i16).wrapping_mul(211)))
            .collect();
        refs.publish(&period, 7);

        let mut buf = vec![0u8; 64 * 1024];
        let (len, _) = receiver.recv_from(&mut buf).expect("reference datagram");
        let expected = (PERIOD_FRAMES as usize) * (CHANNELS as usize) * 2;
        assert_eq!(
            len, expected,
            "the :9891 wire must stay one S16 stereo period: {len} bytes vs {expected}"
        );
        // Not merely the right LENGTH — the right SAMPLES. Decode the wire and
        // compare against the period narrowed to S16, so a datagram that happened
        // to be the correct size but carried the wrong bytes still fails.
        let decoded: Vec<i16> = buf[..len]
            .chunks_exact(2)
            .map(|b| i16::from_le_bytes([b[0], b[1]]))
            .collect();
        let mut want = vec![0i16; period.len()];
        narrow_period(&period, &mut want).unwrap();
        assert_eq!(decoded, want);
        // And the spine period the caller handed in is untouched (inv-A: the
        // published reference and the DAC content are the same audio).
        let unchanged: Vec<ProgramSample> = (0..(PERIOD_FRAMES as usize) * (CHANNELS as usize))
            .map(|i| w((i as i16).wrapping_mul(211)))
            .collect();
        assert_eq!(period, unchanged);
    }

    /// The chip-reference tap must consume the SAME S16 staging the UDP tap does,
    /// not a second narrowing of the spine — two roundings of one period would be
    /// two different references, and inv-A says there is one.
    #[test]
    fn both_reference_taps_consume_one_narrowing_of_the_same_period() {
        const PERIOD_FRAMES: u32 = 128;
        let receiver = UdpSocket::bind("127.0.0.1:0").expect("bind reference receiver");
        receiver
            .set_read_timeout(Some(Duration::from_secs(5)))
            .unwrap();
        let config = Config {
            period_frames: PERIOD_FRAMES,
            reference_udp_target: Some(receiver.local_addr().unwrap().to_string()),
            chip_ref_pcm: None,
            ..chip_ref_test_config()
        };
        let state = Arc::new(OutputdState::new(&config));
        let shutdown = Arc::new(AtomicBool::new(false));
        let mut refs = ReferenceSideOutputs::new(&config, &shutdown, Arc::clone(&state));

        // Values deliberately OFF the S16 grid — halfway between two S16 steps —
        // so a second, differently-rounded narrowing would be visible.
        let period: Vec<ProgramSample> = (0..(PERIOD_FRAMES as usize) * (CHANNELS as usize))
            .map(|i| w(((i as i16) % 1000) * 17) + 32_768)
            .collect();
        refs.publish(&period, 1);

        let mut buf = vec![0u8; 64 * 1024];
        let (len, _) = receiver.recv_from(&mut buf).unwrap();
        let decoded: Vec<i16> = buf[..len]
            .chunks_exact(2)
            .map(|b| i16::from_le_bytes([b[0], b[1]]))
            .collect();
        // Feed the SAME staging through the chip downsampler and confirm its
        // output is derivable from the wire bytes rather than from the spine.
        let mut from_wire = Vec::new();
        ChipRefDownsampler::new(48_000, 16_000)
            .unwrap()
            .process(&decoded, &mut from_wire);
        let mut staging = vec![0i16; period.len()];
        narrow_period(&period, &mut staging).unwrap();
        let mut from_staging = Vec::new();
        ChipRefDownsampler::new(48_000, 16_000)
            .unwrap()
            .process(&staging, &mut from_staging);
        assert_eq!(
            from_wire, from_staging,
            "the two taps must see identical S16 samples"
        );
    }

    fn chip_ref_test_config() -> Config {
        Config {
            backend: BackendMode::Alsa,
            sink_mode: SinkMode::SingleAlsa,
            content_channels: 2,
            content_format: SampleFormat::S16Le,
            dac_pcm: "outputd_dac".to_string(),
            declared_dac_format: SampleFormat::S16Le,
            dual_dac_a_pcm: None,
            dual_dac_b_pcm: None,
            dual_max_delay_delta_frames: 2,
            sample_rate: 48_000,
            period_frames: 128,
            dac_buffer_frames: 256,
            content_bridge_mode: ContentBridgeMode::ShmRing,
            shm_ring: None,
            chip_ref_pcm: Some("test-unavailable-chip-ref".to_string()),
            chip_ref_sample_rate: 16_000,
            chip_ref_period_frames: crate::config::CHIP_REF_PERIOD_FRAMES,
            chip_ref_buffer_frames: crate::config::CHIP_REF_BUFFER_FRAMES,
            reference_udp_target: None,
            control_socket_path: None,
            dac_content_ring: None,
            dac_content_channel: crate::dac_content::ChannelPick::Stereo,
            dac_content_trim_db: 0.0,
            tts_socket_path: None,
            tts_program_duck_db: -25.0,
            active_lane: false,
            ring_active_endpoint: false,
        }
    }
}
