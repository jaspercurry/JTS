// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

//! Configuration for the outputd daemon.

use anyhow::{Context, Result};
use jasper_env::{env_f32, env_str, env_switch, env_u32_positive_or_bail};

use crate::dac_content::ChannelPick;
use crate::types::SampleFormat;
use jasper_pcm::SAMPLE_RATE;

pub const DEFAULT_DAC_BUFFER_FRAMES: u32 = 3072;
/// The fake (parked) backend's period: 21.3 ms at 48 kHz, so an idle parked box
/// wakes 47 times a second rather than 375.
pub const FAKE_PERIOD_FRAMES: u32 = 1024;
/// The XVF3800 chip-AEC reference geometry: one product profile, mirrored by
/// `jasper.mics.xvf3800.CHIP_AEC_REFERENCE_*`, which `jasper-aec-init` checks
/// against STATUS.
pub const CHIP_REF_SAMPLE_RATE: u32 = 16_000;
pub const CHIP_REF_PERIOD_FRAMES: u32 = 128;
pub const CHIP_REF_BUFFER_FRAMES: u32 = 256;
// PANIC-AUDITED: compile-time; exact decimation.
const _: () = assert!(SAMPLE_RATE % CHIP_REF_SAMPLE_RATE == 0);
// PANIC-AUDITED: compile-time; two-period ALSA jitter margin.
const _: () = assert!(CHIP_REF_BUFFER_FRAMES >= 2 * CHIP_REF_PERIOD_FRAMES);

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum BackendMode {
    Fake,
    Alsa,
}

impl BackendMode {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Fake => "fake",
            Self::Alsa => "alsa",
        }
    }
}

/// The physical DAC: the PCM that deploy/lib/jasper-asound-render.sh renders for the
/// detected card. tests/test_outputd_sole_dac_writer.py pins outputd as its one writer.
pub const DAC_PCM: &str = "outputd_dac";

/// The CENTRAL ring's file. No other geometry axis is an env: the slot is
/// `jasper_ring::RING_SLOT_FRAMES`, the depth is `jasper_ring::RING_SLOTS` and
/// the wire is [`CONTENT_FORMAT`].
pub const DEFAULT_SHM_RING_PATH: &str = "/dev/shm/jts-ring/content.ring";
/// The ACTIVE ring's file: a roleful (crossover) box's POST-crossover per-driver hop.
/// Only the allowlist in `Config::from_env` reads it; outputd never defaults to it.
/// tests/test_ring_active_endpoint.py pins it equal to the Python and conf.d literals.
pub const DEFAULT_ACTIVE_SHM_RING_PATH: &str = "/dev/shm/jts-ring/active-content.ring";

/// The DAC-content return ring, an armed bonded member's ingress. The path is never
/// operator input, so `JASPER_OUTPUTD_DAC_CONTENT_LANE` is a bare marker.
/// tests/test_dac_content_ring_platform.py pins it equal to the Python and conf.d
/// literals.
pub const DEFAULT_DAC_CONTENT_RING_PATH: &str = "/dev/shm/jts-ring/dac-content.ring";

/// Depth of that ring: the slot ceiling, 16 x 128 frames = 43 ms at 48 kHz.
pub const DAC_CONTENT_RING_SLOTS: u32 = 16;

/// Learned assistant loudness for the bonded-member mix. A separate file from fan-in's,
/// so a box that flips between solo and bonded never mixes the two engines' learned
/// offsets.
pub const ASSISTANT_REFERENCE_PATH: &str =
    "/var/lib/jasper/outputd_assistant_volume_reference.json";

/// The wire of the central content ring, which CamillaDSP writes and outputd
/// reads. The same `S32_LE` as `jasper.fanin.coupling.RING_WIRE_FORMAT_WIDE`; the
/// ring's attach refuses a writer at any other width. See ADR-0518.
pub const CONTENT_FORMAT: SampleFormat = SampleFormat::S32Le;

#[derive(Debug, Clone)]
pub struct Config {
    pub backend: BackendMode,
    pub content_channels: u16,
    /// The format of the final hardware edge, from the DAC registry
    /// (`DacProfile.final_edge_format`) through `JASPER_OUTPUTD_DAC_FORMAT`. The ALSA
    /// backend REQUESTS it and then checks the installed `hw_params`.
    pub declared_dac_format: SampleFormat,
    pub sample_rate: u32,
    pub period_frames: u32,
    pub dac_buffer_frames: u32,
    /// The central ring's path; `Some` iff [`Self::dac_content_ring`] is `None`.
    pub shm_ring: Option<String>,
    pub chip_ref_pcm: Option<String>,
    pub chip_ref_sample_rate: u32,
    pub chip_ref_period_frames: u32,
    pub chip_ref_buffer_frames: u32,
    pub reference_udp_target: Option<String>,
    pub control_socket_path: Option<String>,
    /// Bonded-member return ring, armed by `jasper-grouping-reconcile` through
    /// `JASPER_OUTPUTD_DAC_CONTENT_LANE` (ADR-0220). Armed, it is the only ring outputd
    /// attaches.
    pub dac_content_ring: Option<String>,
    /// Which channel of the shared stereo program this speaker plays. Only meaningful
    /// with an armed lane.
    pub dac_content_channel: ChannelPick,
    /// Level trim on the round-trip lane (dB, ALWAYS <= 0: pair balancing attenuates
    /// the LOUDER speaker, never boosts). From JASPER_GROUPING_TRIM_DB.
    pub dac_content_trim_db: f32,
    /// When set, outputd serves the jasper-voice TTS protocol and mixes assistant audio
    /// at the final output stage. `None` on solo, where fanin owns TTS.
    pub tts_socket_path: Option<String>,
    /// Program duck applied to CONTENT while voice requests it
    /// (PROGRAM_DUCK_ON). Negative dB; the same `JASPER_DUCK_DB` fan-in reads.
    pub tts_program_duck_db: f32,
    /// Set by the reconciler on an active-crossover sink. An active 2-way speaker
    /// (woofer/tweeter) is also 2-channel, so the channel count alone would arm the
    /// full-range features (the TTS mixer and the round-trip lane) on it, which sends
    /// full-range audio to the tweeter. Also half of the `ring_active_ok` pair that
    /// admits the ACTIVE ring.
    pub active_lane: bool,
    /// The post-DSP endpoint is the ACTIVE ring. Written with `active_lane` from one
    /// decision; `from_env` refuses an incoherent pair and a ring path that does not
    /// match.
    pub ring_active_endpoint: bool,
}

impl Config {
    pub fn from_env() -> Result<Self> {
        let backend = parse_backend()?;
        let sample_rate = SAMPLE_RATE;
        // Every content source is a ring and the ring's slot IS one DAC period,
        // so outputd never holds a partial slot (ADR-0490). The fake backend
        // attaches no ring and opens no DAC: its cadence only sets its wakeups.
        let period_frames = match backend {
            BackendMode::Alsa => jasper_ring::RING_SLOT_FRAMES,
            BackendMode::Fake => FAKE_PERIOD_FRAMES,
        };
        let dac_buffer_frames = env_u32_positive_or_bail(
            "JASPER_OUTPUTD_DAC_BUFFER_FRAMES",
            DEFAULT_DAC_BUFFER_FRAMES,
        )?;
        let dac_content_ring = env_switch("JASPER_OUTPUTD_DAC_CONTENT_LANE", false)?
            .then(|| DEFAULT_DAC_CONTENT_RING_PATH.to_string());
        validate_buffer(
            "JASPER_OUTPUTD_DAC_BUFFER_FRAMES",
            dac_buffer_frames,
            jasper_ring::RING_SLOT_FRAMES,
            "RING_SLOT_FRAMES",
        )?;

        let content_channels = parse_content_channels()?;
        let declared_dac_format = parse_dac_format()?;
        let (dac_content_trim_db, dac_content_channel) = parse_dac_content()?;
        let tts_socket_path = env_optional("JASPER_OUTPUTD_TTS_SOCKET");
        let tts_program_duck_db = jasper_tts_protocol::program_duck_db_from_env()?;
        let (active_lane, ring_active_endpoint, ring_active_ok) = parse_active_lane()?;
        validate_stereo_lanes(
            content_channels,
            active_lane,
            ring_active_ok,
            &tts_socket_path,
            &dac_content_ring,
        )?;
        let shm_ring = match dac_content_ring {
            None => Some(parse_shm_ring(
                ring_active_ok,
                ring_active_endpoint,
                active_lane,
            )?),
            Some(_) => None,
        };
        Ok(Self {
            backend,
            content_channels,
            declared_dac_format,
            sample_rate,
            period_frames,
            dac_buffer_frames,
            shm_ring,
            chip_ref_pcm: env_optional("JASPER_OUTPUTD_CHIP_REF_PCM"),
            chip_ref_sample_rate: CHIP_REF_SAMPLE_RATE,
            chip_ref_period_frames: CHIP_REF_PERIOD_FRAMES,
            chip_ref_buffer_frames: CHIP_REF_BUFFER_FRAMES,
            reference_udp_target: env_optional("JASPER_OUTPUTD_REFERENCE_UDP_TARGET"),
            control_socket_path: env_optional("JASPER_OUTPUTD_CONTROL_SOCKET"),
            dac_content_ring,
            dac_content_channel,
            dac_content_trim_db,
            tts_socket_path,
            tts_program_duck_db,
            active_lane,
            ring_active_endpoint,
        })
    }
}

fn parse_backend() -> Result<BackendMode> {
    let backend = match env_str("JASPER_OUTPUTD_BACKEND", "fake")
        .trim()
        .to_ascii_lowercase()
        .as_str()
    {
        "fake" => BackendMode::Fake,
        "alsa" => BackendMode::Alsa,
        other => {
            anyhow::bail!(
                "JASPER_OUTPUTD_BACKEND must be one of fake, alsa; got {:?}",
                other
            )
        }
    };
    Ok(backend)
}

fn parse_content_channels() -> Result<u16> {
    let active_channels = env_optional_u16(
        "JASPER_OUTPUTD_ACTIVE_CHANNELS",
        2,
        jasper_ring::MAX_RING_CHANNELS as u16,
    )?;
    Ok(active_channels.unwrap_or(2))
}

fn parse_dac_format() -> Result<SampleFormat> {
    let declared_dac_format = match env_str("JASPER_OUTPUTD_DAC_FORMAT", "").trim() {
        "" | "S16_LE" => SampleFormat::S16Le,
        "S24_3LE" => SampleFormat::S24_3Le,
        "S32_LE" => SampleFormat::S32Le,
        other => {
            anyhow::bail!(
                "JASPER_OUTPUTD_DAC_FORMAT must be one of S16_LE, S24_3LE, S32_LE \
                 (or empty for the S16_LE default); got {:?}",
                other
            )
        }
    };
    Ok(declared_dac_format)
}

fn parse_dac_content() -> Result<(f32, ChannelPick)> {
    let dac_content_trim_db = env_f32("JASPER_OUTPUTD_DAC_CONTENT_TRIM_DB", 0.0)?;
    if dac_content_trim_db > 0.0 {
        anyhow::bail!(
            "JASPER_OUTPUTD_DAC_CONTENT_TRIM_DB={} must be <= 0 (pair \
             balancing trims the louder speaker down; a boost would \
             cost headroom and risk hearing safety)",
            dac_content_trim_db
        );
    }
    if dac_content_trim_db < -24.0 {
        anyhow::bail!(
            "JASPER_OUTPUTD_DAC_CONTENT_TRIM_DB={} is below the -24 dB \
             floor — a trim that deep means the pair is misconfigured, \
             not unbalanced",
            dac_content_trim_db
        );
    }
    let dac_content_channel =
        ChannelPick::parse(&env_str("JASPER_OUTPUTD_DAC_CONTENT_CHANNEL", "stereo"))
            .map_err(anyhow::Error::msg)?;
    Ok((dac_content_trim_db, dac_content_channel))
}

fn parse_active_lane() -> Result<(bool, bool, bool)> {
    let active_lane = env_switch("JASPER_OUTPUTD_ACTIVE_LANE", false)?;

    let ring_active_endpoint = env_switch("JASPER_OUTPUTD_RING_ACTIVE_ENDPOINT", false)?;
    if ring_active_endpoint && !active_lane {
        anyhow::bail!(
            "JASPER_OUTPUTD_RING_ACTIVE_ENDPOINT is set without \
             JASPER_OUTPUTD_ACTIVE_LANE; jasper-audio-hardware-reconcile writes \
             both from one decision, so an incoherent pair is a writer fault, \
             never a state — refusing to start rather than guess which half is \
             right"
        );
    }
    let ring_active_ok = active_lane && ring_active_endpoint;
    Ok((active_lane, ring_active_endpoint, ring_active_ok))
}

fn validate_stereo_lanes(
    content_channels: u16,
    active_lane: bool,
    ring_active_ok: bool,
    tts_socket_path: &Option<String>,
    dac_content_ring: &Option<String>,
) -> Result<()> {
    let is_full_range_stereo_lr_sink = content_channels == 2 && !active_lane;

    if dac_content_ring.is_none() && !is_full_range_stereo_lr_sink && !ring_active_ok {
        anyhow::bail!(
            "the central stereo ring requires a full-range stereo L/R sink: \
             JASPER_OUTPUTD_ACTIVE_CHANNELS=2 and JASPER_OUTPUTD_ACTIVE_LANE unset \
             (on an active-crossover lane it would feed full-range audio to the \
             tweeter) — OR an armed ACTIVE-ring endpoint \
             (JASPER_OUTPUTD_RING_ACTIVE_ENDPOINT with JASPER_OUTPUTD_ACTIVE_LANE), \
             whose ring carries the POST-crossover per-driver program"
        );
    }
    if tts_socket_path.is_some() && !is_full_range_stereo_lr_sink {
        anyhow::bail!(
            "JASPER_OUTPUTD_TTS_SOCKET requires a full-range stereo L/R sink: \
             JASPER_OUTPUTD_ACTIVE_CHANNELS=2 and \
             JASPER_OUTPUTD_ACTIVE_LANE unset (the outputd TTS mixer is stereo-only and \
             sits post-crossover; on an active-crossover lane — a 2-way speaker is also \
             2-channel — it would send full-range speech to the tweeter. Active-mode \
             voice rides fanin, upstream of the crossover, instead)"
        );
    }
    if dac_content_ring.is_some() && (content_channels != 2 || active_lane) {
        anyhow::bail!(
            "JASPER_OUTPUTD_DAC_CONTENT_LANE requires JASPER_OUTPUTD_ACTIVE_CHANNELS=2 \
             and JASPER_OUTPUTD_ACTIVE_LANE unset (the round-trip lane is a stereo \
             grouping-member path; on an active-crossover lane its ChannelPick would \
             send a full-range channel to the tweeter)"
        );
    }
    Ok(())
}

fn parse_shm_ring(
    ring_active_ok: bool,
    ring_active_endpoint: bool,
    active_lane: bool,
) -> Result<String> {
    let shm_ring = env_str("JASPER_OUTPUTD_SHM_RING_PATH", DEFAULT_SHM_RING_PATH);
    let is_active_path = shm_ring == DEFAULT_ACTIVE_SHM_RING_PATH;
    if is_active_path != ring_active_ok {
        anyhow::bail!(
            "the active ring path ({}) may be read ONLY by an armed active \
             endpoint, and an armed active endpoint may read ONLY that path: \
             JASPER_OUTPUTD_SHM_RING_PATH={:?} (active_path={}), \
             JASPER_OUTPUTD_RING_ACTIVE_ENDPOINT={}, \
             JASPER_OUTPUTD_ACTIVE_LANE={}",
            DEFAULT_ACTIVE_SHM_RING_PATH,
            shm_ring,
            is_active_path,
            ring_active_endpoint,
            active_lane,
        );
    }
    Ok(shm_ring)
}

fn validate_buffer(
    name: &str,
    buffer_frames: u32,
    period_frames: u32,
    period_name: &str,
) -> Result<()> {
    let min_buffer_frames = period_frames.saturating_mul(2);
    if buffer_frames < min_buffer_frames {
        anyhow::bail!(
            "{}={} must be >= 2 x {}={} (minimum ALSA jitter margin)",
            name,
            buffer_frames,
            period_name,
            period_frames
        );
    }
    Ok(())
}

fn env_optional(name: &str) -> Option<String> {
    match std::env::var(name) {
        Ok(value) if !value.trim().is_empty() => Some(value),
        _ => None,
    }
}

/// `None` (unset) lets the caller use the per-shape default.
fn env_optional_u16(name: &str, lo: u16, hi: u16) -> Result<Option<u16>> {
    match std::env::var(name) {
        Ok(s) if !s.trim().is_empty() => {
            let parsed = s
                .trim()
                .parse::<u16>()
                .with_context(|| format!("{} must be an integer; got {:?}", name, s))?;
            if parsed < lo || parsed > hi {
                anyhow::bail!("{} must be between {} and {}; got {}", name, lo, hi, parsed);
            }
            Ok(Some(parsed))
        }
        _ => Ok(None),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    use std::sync::Mutex;

    static ENV_LOCK: Mutex<()> = Mutex::new(());

    /// Run `f` with the outputd env scrubbed to exactly `vars`, serialized
    /// against every other env test and restored afterwards.
    fn with_env<F: FnOnce()>(vars: &[(&str, Option<&str>)], f: F) {
        let _guard = ENV_LOCK
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        // JASPER_DUCK_DB is the one non-prefixed var from_env reads.
        let snapshot: Vec<(String, String)> = std::env::vars()
            .filter(|(k, _)| {
                k.starts_with("JASPER_OUTPUTD_")
                    || k.starts_with("JASPER_FANIN_")
                    || k == "JASPER_DUCK_DB"
            })
            .collect();
        for (k, _) in &snapshot {
            std::env::remove_var(k);
        }
        for (k, v) in vars {
            match v {
                Some(val) => std::env::set_var(k, val),
                None => std::env::remove_var(k),
            }
        }

        f();

        for (k, _) in vars {
            std::env::remove_var(k);
        }
        for (k, v) in snapshot {
            std::env::set_var(&k, v);
        }
    }

    #[test]
    fn defaults_are_safe_for_developer_once_runs() {
        with_env(&[], || {
            let cfg = Config::from_env().unwrap();
            assert_eq!(cfg.backend, BackendMode::Fake);
            assert_eq!(cfg.content_channels, 2);
            assert_eq!(cfg.sample_rate, SAMPLE_RATE);
            assert_eq!(cfg.period_frames, FAKE_PERIOD_FRAMES);
            assert_eq!(cfg.dac_buffer_frames, DEFAULT_DAC_BUFFER_FRAMES);
            assert_eq!(cfg.shm_ring.as_deref(), Some(DEFAULT_SHM_RING_PATH));
            assert_eq!(cfg.chip_ref_sample_rate, CHIP_REF_SAMPLE_RATE);
            assert_eq!(cfg.chip_ref_period_frames, CHIP_REF_PERIOD_FRAMES);
            assert_eq!(cfg.chip_ref_buffer_frames, CHIP_REF_BUFFER_FRAMES);
            assert!(cfg.chip_ref_pcm.is_none());
            assert!(cfg.reference_udp_target.is_none());
            assert!(cfg.control_socket_path.is_none());
            assert!(cfg.dac_content_ring.is_none());
            assert_eq!(cfg.dac_content_channel, ChannelPick::Stereo);
            assert!(!cfg.active_lane);
        });
    }

    /// The marker alone selects the return ring at its ONE path.
    #[test]
    fn the_dac_content_marker_selects_the_return_ring_as_the_sole_source() {
        with_env(
            &[
                ("JASPER_OUTPUTD_DAC_CONTENT_LANE", Some("1")),
                ("JASPER_OUTPUTD_DAC_CONTENT_CHANNEL", Some("left")),
            ],
            || {
                let cfg = Config::from_env().unwrap();
                assert_eq!(
                    cfg.dac_content_ring.as_deref(),
                    Some(DEFAULT_DAC_CONTENT_RING_PATH)
                );
                assert_eq!(cfg.dac_content_channel, ChannelPick::Left);
                assert!(cfg.shm_ring.is_none());
            },
        );
    }

    /// The channel pick would send a full-range channel to the tweeter.
    #[test]
    fn the_return_ring_is_refused_on_an_active_crossover_lane() {
        with_env(
            &[
                ("JASPER_OUTPUTD_DAC_CONTENT_LANE", Some("1")),
                ("JASPER_OUTPUTD_ACTIVE_LANE", Some("1")),
            ],
            || assert!(Config::from_env().is_err()),
        );
    }

    #[test]
    fn rejects_unknown_dac_content_channel() {
        with_env(
            &[("JASPER_OUTPUTD_DAC_CONTENT_CHANNEL", Some("both"))],
            || {
                let err = Config::from_env().unwrap_err();
                assert!(err
                    .to_string()
                    .contains("JASPER_OUTPUTD_DAC_CONTENT_CHANNEL"));
            },
        );
    }

    #[test]
    fn active_sink_is_a_legit_bonded_member_without_dac_content() {
        // An active bonded member re-enters through CamillaDSP, which owns the channel
        // pick, so the reconciler clears the dac_content env.
        with_env(
            &[
                ("JASPER_OUTPUTD_ACTIVE_CHANNELS", Some("4")),
                ("JASPER_OUTPUTD_ACTIVE_LANE", Some("1")),
                ("JASPER_OUTPUTD_RING_ACTIVE_ENDPOINT", Some("1")),
                (
                    "JASPER_OUTPUTD_SHM_RING_PATH",
                    Some(DEFAULT_ACTIVE_SHM_RING_PATH),
                ),
            ],
            || {
                let cfg = Config::from_env().unwrap();
                assert_eq!(cfg.content_channels, 4);
                assert!(cfg.dac_content_ring.is_none());
            },
        );
    }

    /// The full-range program would be split to the tweeter. The width cannot
    /// tell the two shapes apart: an active 2-way speaker is also 2-channel.
    #[test]
    fn an_active_lane_or_a_wide_sink_refuses_the_central_stereo_ring() {
        for shape in [
            ("JASPER_OUTPUTD_ACTIVE_LANE", Some("1")),
            ("JASPER_OUTPUTD_ACTIVE_CHANNELS", Some("8")),
        ] {
            with_env(&[shape], || {
                assert!(Config::from_env().is_err(), "{shape:?}");
            });
        }
    }

    #[test]
    fn passive_stereo_sink_still_arms_the_outputd_tts_mixer() {
        with_env(
            &[
                ("JASPER_OUTPUTD_ACTIVE_CHANNELS", Some("2")),
                (
                    "JASPER_OUTPUTD_TTS_SOCKET",
                    Some("/run/jasper-outputd/tts.sock"),
                ),
            ],
            || {
                let cfg = Config::from_env().unwrap();
                assert!(!cfg.active_lane);
                assert_eq!(cfg.content_channels, 2);
                assert_eq!(
                    cfg.tts_socket_path.as_deref(),
                    Some("/run/jasper-outputd/tts.sock")
                );
            },
        );
    }

    /// Env for an ARMED active-ring endpoint, the shape the reconciler writes.
    fn armed_active_ring_env() -> Vec<(&'static str, Option<&'static str>)> {
        vec![
            ("JASPER_OUTPUTD_ACTIVE_CHANNELS", Some("2")),
            ("JASPER_OUTPUTD_ACTIVE_LANE", Some("1")),
            ("JASPER_OUTPUTD_RING_ACTIVE_ENDPOINT", Some("1")),
            (
                "JASPER_OUTPUTD_SHM_RING_PATH",
                Some(DEFAULT_ACTIVE_SHM_RING_PATH),
            ),
        ]
    }

    #[test]
    fn an_armed_active_ring_endpoint_is_accepted_at_two_channels() {
        // An active lane can itself be 2 channels, so the MARKER admits it, never the
        // width.
        with_env(&armed_active_ring_env(), || {
            let cfg = Config::from_env().unwrap();
            assert!(cfg.active_lane);
            assert!(cfg.ring_active_endpoint);
            assert_eq!(cfg.shm_ring.as_deref(), Some(DEFAULT_ACTIVE_SHM_RING_PATH));
        });
    }

    #[test]
    fn the_active_ring_path_is_refused_without_the_endpoint_marker() {
        // A failed output_topology.json read clears both markers and content_channels
        // falls back to 2, so the sink looks full-range stereo. Without the allowlist
        // outputd would attach the ACTIVE ring and open its post-crossover TTS mixer
        // onto a compression driver.
        with_env(
            &[
                ("JASPER_OUTPUTD_ACTIVE_CHANNELS", Some("2")),
                (
                    "JASPER_OUTPUTD_SHM_RING_PATH",
                    Some(DEFAULT_ACTIVE_SHM_RING_PATH),
                ),
            ],
            || {
                let err = Config::from_env().unwrap_err().to_string();
                assert!(err.contains("active ring path"), "{err}");
                assert!(err.contains("armed active endpoint"), "{err}");
            },
        );
    }

    #[test]
    fn an_armed_active_endpoint_is_refused_on_the_stereo_ring_path() {
        // The allowlist's OTHER direction.
        let mut env = armed_active_ring_env();
        env.retain(|(k, _)| *k != "JASPER_OUTPUTD_SHM_RING_PATH");
        env.push(("JASPER_OUTPUTD_SHM_RING_PATH", Some(DEFAULT_SHM_RING_PATH)));
        with_env(&env, || {
            let err = Config::from_env().unwrap_err().to_string();
            assert!(err.contains("may read ONLY that path"), "{err}");
        });
    }

    #[test]
    fn the_endpoint_marker_without_the_active_lane_is_a_writer_fault() {
        // An incoherent pair means the reconciler is broken.
        with_env(
            &[
                ("JASPER_OUTPUTD_ACTIVE_CHANNELS", Some("2")),
                ("JASPER_OUTPUTD_RING_ACTIVE_ENDPOINT", Some("1")),
            ],
            || {
                let err = Config::from_env().unwrap_err().to_string();
                assert!(err.contains("incoherent pair"), "{err}");
            },
        );
    }

    #[test]
    fn an_armed_active_ring_still_refuses_the_post_crossover_tts_mixer() {
        // Active-mode voice rides fan-in upstream of the crossover; speech mixed in
        // post-crossover would send full-range audio to the tweeter.
        let mut env = armed_active_ring_env();
        env.push(("JASPER_OUTPUTD_TTS_SOCKET", Some("/run/x.sock")));
        with_env(&env, || {
            let err = Config::from_env().unwrap_err().to_string();
            assert!(err.contains("JASPER_OUTPUTD_TTS_SOCKET"), "{err}");
            assert!(err.contains("full-range stereo L/R sink"), "{err}");
        });
    }

    #[test]
    fn systemd_alsa_backend_env_parses() {
        with_env(
            &[
                ("JASPER_OUTPUTD_BACKEND", Some("alsa")),
                (
                    "JASPER_OUTPUTD_CONTROL_SOCKET",
                    Some("/run/jasper-outputd/control.sock"),
                ),
                (
                    "JASPER_OUTPUTD_CHIP_REF_PCM",
                    Some("plughw:CARD=Array,DEV=0"),
                ),
                (
                    "JASPER_OUTPUTD_REFERENCE_UDP_TARGET",
                    Some("127.0.0.1:9891"),
                ),
            ],
            || {
                let cfg = Config::from_env().unwrap();
                assert_eq!(cfg.backend, BackendMode::Alsa);
                assert_eq!(cfg.period_frames, jasper_ring::RING_SLOT_FRAMES);
                assert_eq!(
                    cfg.control_socket_path.as_deref(),
                    Some("/run/jasper-outputd/control.sock")
                );
                assert_eq!(cfg.chip_ref_pcm.as_deref(), Some("plughw:CARD=Array,DEV=0"));
                assert_eq!(cfg.reference_udp_target.as_deref(), Some("127.0.0.1:9891"));
            },
        );
    }

    #[test]
    fn rejects_buffers_smaller_than_two_periods() {
        with_env(&[("JASPER_OUTPUTD_DAC_BUFFER_FRAMES", Some("128"))], || {
            let err = Config::from_env().unwrap_err();
            assert!(err.to_string().contains("JASPER_OUTPUTD_DAC_BUFFER_FRAMES"));
        });
    }

    #[test]
    fn rejects_unknown_backend() {
        with_env(&[("JASPER_OUTPUTD_BACKEND", Some("pipewire"))], || {
            let err = Config::from_env().unwrap_err();
            assert!(err.to_string().contains("JASPER_OUTPUTD_BACKEND"));
        });
    }

    #[test]
    fn an_unknown_lane_marker_word_parks_the_unit() {
        // An unknown word must not read as "off" and run the other lane.
        for key in [
            "JASPER_OUTPUTD_DAC_CONTENT_LANE",
            "JASPER_OUTPUTD_ACTIVE_LANE",
            "JASPER_OUTPUTD_RING_ACTIVE_ENDPOINT",
        ] {
            for bad in ["maybe", "2"] {
                with_env(&[(key, Some(bad))], || {
                    let err = Config::from_env().unwrap_err().to_string();
                    assert!(err.contains(key) && err.contains(bad), "{err}");
                });
            }
        }
    }

    #[test]
    fn declared_dac_format_defaults_to_s16_when_unset_or_blank() {
        // Explicit-empty is the reconciler's value for an UNRECOGNIZED DAC.
        for value in [None, Some(""), Some("   ")] {
            with_env(&[("JASPER_OUTPUTD_DAC_FORMAT", value)], || {
                let cfg = Config::from_env().unwrap();
                assert_eq!(cfg.declared_dac_format, SampleFormat::S16Le);
                assert_eq!(cfg.declared_dac_format.as_str(), "S16_LE");
            });
        }
    }

    #[test]
    fn declared_dac_format_parses_every_registry_value() {
        // `as_str` is the STATUS wire value other components parse.
        for (raw, want) in [
            ("S16_LE", SampleFormat::S16Le),
            ("S24_3LE", SampleFormat::S24_3Le),
            ("S32_LE", SampleFormat::S32Le),
        ] {
            with_env(&[("JASPER_OUTPUTD_DAC_FORMAT", Some(raw))], || {
                let cfg = Config::from_env().unwrap();
                assert_eq!(cfg.declared_dac_format, want);
                assert_eq!(cfg.declared_dac_format.as_str(), raw);
            });
        }
    }

    #[test]
    fn declared_dac_format_rejects_anything_else_loudly() {
        // A value outside the registry vocabulary is drift. `S24_LE` is the 4-byte-word
        // format, one character from the accepted packed `S24_3LE`.
        for bad in [
            "S24_LE", "S24_3BE", "s24_3le", "s32_le", "S32_BE", "float32",
        ] {
            with_env(&[("JASPER_OUTPUTD_DAC_FORMAT", Some(bad))], || {
                let err = Config::from_env().unwrap_err().to_string();
                assert!(err.contains("JASPER_OUTPUTD_DAC_FORMAT"), "{err}");
                assert!(err.contains(bad), "{err}");
                // The message must list what IS accepted: it is all an operator of a
                // parked unit sees.
                assert!(err.contains("S16_LE, S24_3LE, S32_LE"), "{err}");
            });
        }
    }

    #[test]
    fn single_sink_defaults_to_stereo_width_byte_identical() {
        with_env(&[], || {
            let cfg = Config::from_env().unwrap();
            assert_eq!(cfg.content_channels, 2);
        });
    }

    #[test]
    fn single_sink_takes_active_channels_width() {
        // A wide coherent sink (DAC8x) is a ROLEFUL box, so it carries the active
        // markers.
        with_env(
            &[
                ("JASPER_OUTPUTD_ACTIVE_CHANNELS", Some("8")),
                ("JASPER_OUTPUTD_ACTIVE_LANE", Some("1")),
                ("JASPER_OUTPUTD_RING_ACTIVE_ENDPOINT", Some("1")),
                (
                    "JASPER_OUTPUTD_SHM_RING_PATH",
                    Some(DEFAULT_ACTIVE_SHM_RING_PATH),
                ),
            ],
            || {
                let cfg = Config::from_env().unwrap();
                assert_eq!(cfg.content_channels, 8);
            },
        );
    }

    #[test]
    fn rejects_active_channels_out_of_range() {
        for bad in ["1", "9", "0"] {
            with_env(&[("JASPER_OUTPUTD_ACTIVE_CHANNELS", Some(bad))], || {
                let err = Config::from_env().unwrap_err().to_string();
                assert!(err.contains("JASPER_OUTPUTD_ACTIVE_CHANNELS"), "{err}");
            });
        }
    }

    #[test]
    fn parses_tts_lane_and_defaults_off() {
        with_env(&[], || {
            let cfg = Config::from_env().unwrap();
            assert!(cfg.tts_socket_path.is_none()); // solo: fanin owns TTS
            assert_eq!(cfg.tts_program_duck_db, -25.0);
        });
        with_env(
            &[
                (
                    "JASPER_OUTPUTD_TTS_SOCKET",
                    Some("/run/jasper-outputd/tts.sock"),
                ),
                ("JASPER_DUCK_DB", Some("-18.5")),
            ],
            || {
                let cfg = Config::from_env().unwrap();
                assert_eq!(
                    cfg.tts_socket_path.as_deref(),
                    Some("/run/jasper-outputd/tts.sock")
                );
                assert_eq!(cfg.tts_program_duck_db, -18.5);
            },
        );
    }

    #[test]
    fn pair_trim_accepts_attenuation_rejects_boost_and_floor() {
        // Hearing safety: the trim can only attenuate.
        with_env(
            &[("JASPER_OUTPUTD_DAC_CONTENT_TRIM_DB", Some("-3.5"))],
            || {
                let cfg = Config::from_env().unwrap();
                assert_eq!(cfg.dac_content_trim_db, -3.5);
            },
        );
        with_env(&[], || {
            assert_eq!(Config::from_env().unwrap().dac_content_trim_db, 0.0);
        });
        with_env(
            &[("JASPER_OUTPUTD_DAC_CONTENT_TRIM_DB", Some("2.0"))],
            || {
                let err = Config::from_env().unwrap_err().to_string();
                assert!(err.contains("must be <= 0"), "{err}");
            },
        );
        with_env(
            &[("JASPER_OUTPUTD_DAC_CONTENT_TRIM_DB", Some("-30"))],
            || {
                let err = Config::from_env().unwrap_err().to_string();
                assert!(err.contains("-24 dB"), "{err}");
            },
        );
    }

    #[test]
    fn rejects_positive_program_duck() {
        // Hearing safety: a duck can only attenuate.
        with_env(&[("JASPER_DUCK_DB", Some("3.0"))], || {
            let err = Config::from_env().unwrap_err();
            assert!(err.to_string().contains("must be <= 0"));
        });
    }
}
