// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

//! Configuration loaded from `JASPER_FANIN_*` environment variables.
//!
//! `.env.example` documents defaults as prose, not seeded literals: install.sh copies
//! that file to `/etc/jasper/jasper.env` once and never re-syncs it, so a literal there
//! would pin the default on every existing Pi.
//!
//! Operator overrides go in `/etc/jasper/jasper.env`; `/var/lib/jasper/fanin.env` is
//! single-writer, owned by `jasper.route.coupling`.

use crate::lane_resampler::LatencyMode;
use anyhow::Result;
use jasper_env::{env_str, env_switch, env_u32};
use jasper_pcm::SAMPLE_RATE;

/// A mixer step publishes `PERIOD_FRAMES / RING_SLOT_FRAMES` whole slots.
pub use jasper_ring::RING_SLOT_FRAMES;

/// A value outside this range FAILS the parse, never a silent clamp; Python's
/// `fanin.coupling.resolve_ring_slots` raises on the same range.
pub use jasper_ring::{MAX_N_SLOTS as RING_SLOTS_MAX, MIN_N_SLOTS as RING_SLOTS_MIN};

/// Compile-time render period (256 frames = 5.3 ms at 48 kHz).
pub(crate) const PERIOD_FRAMES: u32 = 256;
// PANIC-AUDITED: compile-time; a mixer step publishes whole ring slots.
const _: () = assert!(PERIOD_FRAMES % RING_SLOT_FRAMES == 0);

pub(crate) const TTS_SOCKET_PATH: &str = "/run/jasper-fanin/tts.sock";
/// Last-achieved assistant loudness. Fan-in is its sole writer; not the canonical
/// speaker-volume record.
pub(crate) const ASSISTANT_REFERENCE_PATH: &str = "/var/lib/jasper/assistant_volume_reference.json";
/// Program-lane duck (dB, <= 0) for a standalone cue (wake/end chirps).
pub(crate) const TTS_CUE_DUCK_DB: f32 = -6.0;
/// Program-duck glide times (ms): a short attack so speech is not masked, a longer
/// release so the music swells back without a click or pump.
pub(crate) const TTS_DUCK_ATTACK_MS: u32 = 15;
pub(crate) const TTS_DUCK_RELEASE_MS: u32 = 150;

/// Render periods spanning `ms`, floored at 1 so a sub-period interval still ticks. The
/// ONE ms→periods conversion for the period-counted cadences. A zero `period_frames`
/// counts as 1, so a const caller cannot divide by zero.
pub(crate) const fn periods_for_ms(ms: u64, period_frames: u32, sample_rate: u32) -> u64 {
    let period_frames = if period_frames == 0 {
        1
    } else {
        period_frames as u64
    };
    let sample_rate = sample_rate as u64;
    let periods = ms.saturating_mul(sample_rate) / (1000 * period_frames);
    if periods == 0 {
        1
    } else {
        periods
    }
}

/// Label of the measurement / diagnostic injection lane. It is always mixed regardless
/// of selection, so diagnostics work while the household has pinned a source, and its
/// stimuli are never faded, because the measurement loop deconvolves against the signal
/// it believes it played (`mixer::lane_fade`).
pub const MEASUREMENT_LANE: &str = "correction";
pub const USB_DIRECT_LANE: &str = "usbsink";

/// STATUS order; USB has no aloop pair, and correction keeps pair 4 (ADR-0281).
pub const INPUT_LANES: [(&str, &str); 5] = [
    ("spotify", "hw:Loopback,1,0"),
    ("airplay", "hw:Loopback,1,1"),
    ("bluealsa", "hw:Loopback,1,2"),
    (USB_DIRECT_LANE, ""),
    (MEASUREMENT_LANE, "hw:Loopback,1,4"),
];

/// Frames the cushion decay floor keeps ABOVE the base resampler target and above the
/// minimum safe fill: 32 frames ≈ 0.67 ms at 48 kHz, enough for the rate controller to
/// hold the fill without underrunning.
pub const CUSHION_DECAY_FLOOR_MARGIN_FRAMES: u32 = 32;

/// Jitter headroom the STATIC held target (`target + warm-up cushion`) keeps above the
/// underfill-unlock threshold AFTER one period is rendered. With less, ordinary USB
/// delivery coalescing unlocks the lane on every burst. See `validate_static_cushion`.
pub const STATIC_CUSHION_JITTER_MARGIN_FRAMES: u32 = 32;

#[derive(Debug, Clone)]
pub struct Config {
    /// All inputs and the output use this rate; the per-renderer plug wrappers in
    /// `/etc/asound.conf` convert each renderer's native rate before the substream.
    pub sample_rate: u32,

    pub period_frames: u32,

    /// ALSA input buffer in frames, for each renderer lane. Below the catch-up
    /// high-water of the mixer it cannot hold the steered fill and a stall of the audio
    /// thread. See ADR-0521.
    pub input_buffer_frames: u32,

    pub control_socket_path: String,

    /// Program-lane attenuation (dB) while TTS/cue audio is mixed. TTS itself stays
    /// unattenuated.
    pub tts_program_duck_db: f32,

    /// The SPSC SHM ring file toward CamillaDSP (Ring A). Python's
    /// `fanin.coupling.resolve_ring_path` uses the same default.
    pub ring_path: String,

    /// Ring A's slot count; the buffer depth is `ring_slots * RING_SLOT_FRAMES`.
    /// Default 4 (512 frames ≈ 10.7 ms): at 2 slots a speaker measured full_waits on
    /// nearly every period (#4124). It must match `n_slots` in the ioplug conf.d block;
    /// the ring header's attach-time validation is the runtime backstop.
    pub ring_slots: u32,

    /// Base fill (frames) at which the input resampler holds the USB lane's ring.
    /// Smaller = lower latency but less jitter headroom before an underfill → silence.
    /// Default 512 frames (~10.7 ms).
    pub input_resampler_target_frames: u32,

    /// Output ppm clamp on the input resampler's clock correction.
    pub input_resampler_max_adjust_ppm: u32,

    /// Extra frames held above that target; only the cushion decay lowers it. On
    /// hardware, draining it at startup (over-consumption) can lock/unlock-thrash on the
    /// bursty USB feed. Default 2048 frames ≈ 42.7 ms.
    pub input_resampler_warmup_cushion_frames: u32,

    /// Input-ring capacity (frames) of the input resampler: burst absorption ABOVE the
    /// target setpoint, so raising it adds no latency. `0` (the default) derives 2x
    /// `input_buffer_frames`, floored to the resampler's structural minimum.
    pub input_resampler_ring_frames: u32,

    /// Adaptive USB input buffer. Requires the host-clock servo.
    pub input_resampler_cushion_decay_enabled: bool,
    /// Held-target floor in frames.
    pub input_resampler_cushion_decay_floor_frames: u32,

    /// Fan-in captures the USB gadget itself.
    pub usb_direct_enabled: bool,

    /// The ALSA capture device of the USB DIRECT lane.
    pub usb_direct_device: String,

    /// The gadget capture OPEN period (frames), 32..=1024. A smaller one exposes ready
    /// frames sooner if the gadget's readable `avail` advances in period-sized steps.
    /// The capture BUFFER stays DEEP regardless
    /// (`mixer::resolve_direct_buffer_frames`).
    pub usb_direct_period_frames: u32,

    /// Host-slaved USB clock (default off). Without `usb_direct_enabled` it is inert:
    /// fan-in must own the gadget capture to own the pitch ctl.
    pub host_clock_enabled: bool,
}

impl Config {
    /// Whether the `fanin-host-clock` servo thread is CONFIGURED to run. At runtime it
    /// ALSO needs a live direct-lane resampler.
    pub fn host_clock_servo_armed(&self) -> bool {
        self.host_clock_enabled && self.usb_direct_enabled
    }

    /// Every failure here is config-class: a restart re-reads the same env and fails
    /// identically. The marker makes `main` exit 78, so the unit parks instead of
    /// reaching `StartLimitAction=reboot`.
    pub fn from_env() -> Result<Self> {
        Self::parse_env().map_err(|error| error.context(crate::ConfigClassError))
    }

    fn parse_env() -> Result<Self> {
        let (sample_rate, period_frames, input_buffer_frames) = parse_capture_geometry()?;
        let (ring_path, ring_slots) = parse_ring()?;
        let input_resampler_target_frames =
            env_u32("JASPER_FANIN_INPUT_RESAMPLER_TARGET_FRAMES", 512)?;
        let input_resampler_max_adjust_ppm =
            env_u32("JASPER_FANIN_INPUT_RESAMPLER_MAX_ADJUST_PPM", 500)?;
        let input_resampler_warmup_cushion_frames =
            env_u32("JASPER_FANIN_INPUT_RESAMPLER_WARMUP_CUSHION_FRAMES", 2048)?;
        let input_resampler_ring_frames = env_u32("JASPER_FANIN_INPUT_RESAMPLER_RING_FRAMES", 0)?;

        let (usb_direct_enabled, usb_direct_device, usb_direct_period_frames) = parse_usb_direct()?;
        let mode = LatencyMode::parse(&env_str("JASPER_USB_LATENCY_MODE", ""))
            .map_err(anyhow::Error::msg)?;
        let input_resampler_cushion_decay_enabled =
            usb_direct_enabled && mode.is_some_and(|mode| mode != LatencyMode::High);
        let (input_resampler_cushion_decay_floor_frames, cushion_decay_min_safe_fill) =
            parse_cushion_decay(
                period_frames,
                input_resampler_target_frames,
                input_resampler_max_adjust_ppm,
                input_resampler_warmup_cushion_frames,
                mode,
                input_resampler_cushion_decay_enabled,
            )?;
        validate_static_cushion(
            usb_direct_enabled,
            cushion_decay_min_safe_fill,
            input_resampler_target_frames,
            input_resampler_warmup_cushion_frames,
            period_frames,
        )?;
        let host_clock_enabled = feature_switch("JASPER_FANIN_HOST_CLOCK");
        Ok(Self {
            sample_rate,
            period_frames,
            input_buffer_frames,
            control_socket_path: "/run/jasper-fanin/control.sock".to_string(),
            tts_program_duck_db: jasper_tts_protocol::program_duck_db_from_env()?,
            ring_path,
            ring_slots,
            input_resampler_target_frames,
            input_resampler_max_adjust_ppm,
            input_resampler_warmup_cushion_frames,
            input_resampler_ring_frames,
            input_resampler_cushion_decay_enabled,
            input_resampler_cushion_decay_floor_frames,
            usb_direct_enabled,
            usb_direct_device,
            usb_direct_period_frames,
            host_clock_enabled,
        })
    }
}

fn parse_capture_geometry() -> Result<(u32, u32, u32)> {
    let sample_rate = SAMPLE_RATE;
    let period_frames = PERIOD_FRAMES;
    let input_buffer_frames = env_u32("JASPER_FANIN_INPUT_BUFFER_FRAMES", 4096)?;

    let min_buffer_frames = period_frames * crate::mixer::CATCHUP_HIGH_WATER_PERIODS as u32;
    if input_buffer_frames < min_buffer_frames {
        log::warn!(
            "event=fanin.config.input_buffer_raised configured={input_buffer_frames} \
             used={min_buffer_frames}",
        );
    }
    Ok((
        sample_rate,
        period_frames,
        input_buffer_frames.max(min_buffer_frames),
    ))
}

fn parse_ring() -> Result<(String, u32)> {
    let ring_path = env_str("JASPER_FANIN_RING_PATH", "/dev/shm/jts-ring/program.ring");
    let ring_slots = env_u32("JASPER_FANIN_RING_SLOTS", 4)?;
    if !(RING_SLOTS_MIN..=RING_SLOTS_MAX).contains(&ring_slots) {
        return Err(anyhow::anyhow!(
            "JASPER_FANIN_RING_SLOTS={} out of range {}..={} — the SHM ring \
             header validates this at attach; a shear-prone geometry must \
             fail loud at config, not at runtime",
            ring_slots,
            RING_SLOTS_MIN,
            RING_SLOTS_MAX,
        ));
    }
    Ok((ring_path, ring_slots))
}

fn parse_cushion_decay(
    period_frames: u32,
    input_resampler_target_frames: u32,
    input_resampler_max_adjust_ppm: u32,
    input_resampler_warmup_cushion_frames: u32,
    mode: Option<LatencyMode>,
    input_resampler_cushion_decay_enabled: bool,
) -> Result<(u32, u32)> {
    let cushion_decay_min_safe_fill = jasper_resampler::minimum_safe_fill_frames(
        period_frames,
        input_resampler_max_adjust_ppm as f64 + crate::lane_resampler::BUFFER_ADJUST_PPM,
    ) as u32;
    let cushion_decay_floor_min = (input_resampler_target_frames
        + CUSHION_DECAY_FLOOR_MARGIN_FRAMES)
        .max(cushion_decay_min_safe_fill + CUSHION_DECAY_FLOOR_MARGIN_FRAMES);
    let cushion_decay_ceiling =
        input_resampler_target_frames + input_resampler_warmup_cushion_frames;
    let input_resampler_cushion_decay_floor_frames = match mode {
        Some(mode) => mode.floor_frames(),
        None if cushion_decay_floor_min <= cushion_decay_ceiling => LatencyMode::Low
            .floor_frames()
            .clamp(cushion_decay_floor_min, cushion_decay_ceiling),
        // A missing mode stays off even when the geometry has an inverted range.
        None => cushion_decay_ceiling,
    };
    if input_resampler_cushion_decay_enabled
        && !(cushion_decay_floor_min..=cushion_decay_ceiling)
            .contains(&input_resampler_cushion_decay_floor_frames)
    {
        anyhow::bail!(
            "USB latency mode floor {} out of range {}..={} \
             (>= max(target {} , minimum_safe_fill {}) + {}-frame DLL margin — a floor \
             at/below minimum_safe_fill would underfill-unlock every period; \
             <= the acquisition ceiling target+cushion {})",
            input_resampler_cushion_decay_floor_frames,
            cushion_decay_floor_min,
            cushion_decay_ceiling,
            input_resampler_target_frames,
            cushion_decay_min_safe_fill,
            CUSHION_DECAY_FLOOR_MARGIN_FRAMES,
            cushion_decay_ceiling,
        );
    }
    Ok((
        input_resampler_cushion_decay_floor_frames,
        cushion_decay_min_safe_fill,
    ))
}

fn parse_usb_direct() -> Result<(bool, String, u32)> {
    let usb_direct_enabled = feature_switch("JASPER_FANIN_USB_DIRECT");
    let usb_direct_device = env_str("JASPER_FANIN_USB_DIRECT_DEVICE", "hw:UAC2Gadget");
    // Below 32 frames IRQ load rises; above 1024 the period exceeds buffer headroom.
    let usb_direct_period_frames = env_u32(
        "JASPER_FANIN_USB_DIRECT_PERIOD_FRAMES",
        crate::mixer::DIRECT_PERIOD_FRAMES,
    )?;
    if !(32..=1024).contains(&usb_direct_period_frames) {
        anyhow::bail!(
            "JASPER_FANIN_USB_DIRECT_PERIOD_FRAMES={} out of range 32..=1024 (the gadget \
             open period; 256 is the bridge-proven default, 64 is the lever-2 H1 test knob)",
            usb_direct_period_frames,
        );
    }
    Ok((
        usb_direct_enabled,
        usb_direct_device,
        usb_direct_period_frames,
    ))
}

fn validate_static_cushion(
    usb_direct_enabled: bool,
    cushion_decay_min_safe_fill: u32,
    input_resampler_target_frames: u32,
    input_resampler_warmup_cushion_frames: u32,
    period_frames: u32,
) -> Result<()> {
    if usb_direct_enabled {
        let min_safe = cushion_decay_min_safe_fill;
        let held_target = input_resampler_target_frames + input_resampler_warmup_cushion_frames;
        let required_held = min_safe + period_frames + STATIC_CUSHION_JITTER_MARGIN_FRAMES;
        if held_target < required_held {
            let post_render_headroom = held_target as i64 - period_frames as i64 - min_safe as i64;
            anyhow::bail!(
                "resampler held target (target {} + warm-up cushion {} \
                 = {}) is too shallow for the armed clock-crossing lane: it must be >= \
                 minimum_safe_fill {} + one render period {} + {}-frame jitter margin = {}. \
                 The steady post-render cursor fill would sit only {} frames above the \
                 underfill-unlock threshold (negative = already at/below it), so ordinary \
                 USB delivery coalescing thrashes lock->silence->relock \
                 (churn-by-construction). Raise \
                 JASPER_FANIN_INPUT_RESAMPLER_WARMUP_CUSHION_FRAMES (or _TARGET_FRAMES) so \
                 target+cushion >= {}, or lower JASPER_FANIN_INPUT_RESAMPLER_MAX_ADJUST_PPM.",
                input_resampler_target_frames,
                input_resampler_warmup_cushion_frames,
                held_target,
                min_safe,
                period_frames,
                STATIC_CUSHION_JITTER_MARGIN_FRAMES,
                required_held,
                post_render_headroom,
                required_held,
            );
        }
    }
    Ok(())
}

/// Fail-safe feature gate: an unknown word warns and reads OFF instead of
/// failing the parse, so a typo leaves a breadcrumb rather than parking fan-in.
fn feature_switch(name: &str) -> bool {
    env_switch(name, false).unwrap_or_else(|_| {
        let value = std::env::var(name).unwrap_or_default();
        log::warn!(
            "event=fanin.switch_ignored key={name} value={value:?} reason=not_a_switch_word"
        );
        false
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::mixer::{planned_lane_source, LaneSource};

    use std::sync::Mutex;

    /// Serializes the tests that touch `std::env`, which is process-global. A poisoned
    /// lock is taken anyway: the next test's setup clears every var.
    static ENV_LOCK: Mutex<()> = Mutex::new(());

    /// Whether an error carries the config-class marker, the one observable difference
    /// between exit 78 (parked) and the restart ladder.
    fn parks_the_unit(err: &anyhow::Error) -> bool {
        err.downcast_ref::<crate::ConfigClassError>().is_some()
    }

    fn with_env<F: FnOnce()>(vars: &[(&str, Option<&str>)], f: F) {
        let _guard = ENV_LOCK
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());

        let snapshot: Vec<(String, String)> = std::env::vars()
            .filter(|(k, _)| {
                k.starts_with("JASPER_FANIN_")
                    || k == "JASPER_DUCK_DB"
                    || k == "JASPER_USB_LATENCY_MODE"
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
    fn periods_for_ms_converts_at_the_shipped_geometry() {
        assert_eq!(periods_for_ms(1000, 256, 48_000), 187);
        assert_eq!(periods_for_ms(10_000, 256, 48_000), 1875);
        assert_eq!(periods_for_ms(1, 256, 48_000), 1);
    }

    #[test]
    fn from_env_uses_documented_defaults() {
        with_env(
            &[
                ("JASPER_FANIN_INPUT_BUFFER_FRAMES", None),
                ("JASPER_DUCK_DB", None),
            ],
            || {
                let cfg = Config::from_env().expect("defaults must parse");
                assert_eq!(
                    INPUT_LANES,
                    [
                        ("spotify", "hw:Loopback,1,0"),
                        ("airplay", "hw:Loopback,1,1"),
                        ("bluealsa", "hw:Loopback,1,2"),
                        ("usbsink", ""),
                        ("correction", "hw:Loopback,1,4"),
                    ]
                );
                assert_eq!(cfg.sample_rate, 48_000);
                assert_eq!(cfg.period_frames, 256);
                assert_eq!(cfg.input_buffer_frames, 4096);
                assert_eq!(cfg.tts_program_duck_db, -25.0);
                assert!(!cfg.host_clock_enabled, "host-clock defaults OFF");
                assert_eq!(cfg.input_resampler_target_frames, 512);
                assert_eq!(cfg.input_resampler_max_adjust_ppm, 500);
                assert_eq!(cfg.input_resampler_warmup_cushion_frames, 2048);
                assert_eq!(cfg.input_resampler_ring_frames, 0);
                assert!(
                    !cfg.input_resampler_cushion_decay_enabled,
                    "cushion decay must default OFF"
                );
                assert_eq!(
                    cfg.input_resampler_cushion_decay_floor_frames,
                    LatencyMode::Low.floor_frames()
                );
                assert!(!cfg.usb_direct_enabled, "usb-direct must default OFF");
                assert_eq!(cfg.usb_direct_device, "hw:UAC2Gadget");
            },
        );
    }

    #[test]
    fn an_unknown_switch_word_reads_off_without_failing_the_parse() {
        with_env(
            &[
                ("JASPER_FANIN_USB_DIRECT", Some("maybe")),
                ("JASPER_FANIN_HOST_CLOCK", Some("maybe")),
            ],
            || {
                let cfg = Config::from_env().expect("an ignored switch value must parse");
                assert!(!cfg.usb_direct_enabled);
                assert!(!cfg.host_clock_enabled);
                assert!(!cfg.input_resampler_cushion_decay_enabled);
            },
        );
    }

    #[test]
    fn usb_direct_device_default_and_override() {
        with_env(&[("JASPER_FANIN_USB_DIRECT_DEVICE", None)], || {
            assert_eq!(
                Config::from_env().unwrap().usb_direct_device,
                "hw:UAC2Gadget"
            );
        });
        with_env(
            &[("JASPER_FANIN_USB_DIRECT_DEVICE", Some("hw:UAC2Gadget,0,0"))],
            || {
                assert_eq!(
                    Config::from_env().unwrap().usb_direct_device,
                    "hw:UAC2Gadget,0,0"
                );
            },
        );
    }

    #[test]
    fn usb_direct_default_off_is_inert() {
        with_env(&[("JASPER_FANIN_USB_DIRECT", None)], || {
            let cfg = Config::from_env().unwrap();
            assert!(!cfg.usb_direct_enabled);
            assert!(
                planned_lane_source(&cfg, "") != LaneSource::Direct,
                "no resampler on any lane with direct off"
            );
        });
    }

    #[test]
    fn usb_direct_implies_resampler_on_the_usbsink_lane() {
        // Only the direct lane owns a resampler.
        with_env(&[("JASPER_FANIN_USB_DIRECT", Some("enabled"))], || {
            let cfg = Config::from_env().unwrap();
            assert!(cfg.usb_direct_enabled);
            assert!(
                planned_lane_source(&cfg, "") == LaneSource::Direct,
                "direct mode must imply a resampler on the usbsink lane"
            );
            assert!(
                planned_lane_source(&cfg, "hw:Loopback,1,1") != LaneSource::Direct,
                "only direct capture needs a resampler"
            );
        });
    }

    #[test]
    fn planned_lane_source_follows_pcm_and_direct_enablement() {
        for (direct, pcm, expected) in [
            (None, "", LaneSource::Disabled),
            (Some("enabled"), "", LaneSource::Direct),
            (None, "hw:Loopback,1,1", LaneSource::Lane),
            (Some("enabled"), "hw:Loopback,1,1", LaneSource::Lane),
        ] {
            with_env(&[("JASPER_FANIN_USB_DIRECT", direct)], || {
                let cfg = Config::from_env().unwrap();
                assert_eq!(planned_lane_source(&cfg, pcm), expected);
            });
        }
    }

    #[test]
    fn input_resampler_knobs_parse_overrides() {
        with_env(
            &[
                ("JASPER_FANIN_INPUT_RESAMPLER_TARGET_FRAMES", Some("768")),
                ("JASPER_FANIN_INPUT_RESAMPLER_MAX_ADJUST_PPM", Some("300")),
                (
                    "JASPER_FANIN_INPUT_RESAMPLER_WARMUP_CUSHION_FRAMES",
                    Some("384"),
                ),
                ("JASPER_FANIN_INPUT_RESAMPLER_RING_FRAMES", Some("8192")),
            ],
            || {
                let cfg = Config::from_env().expect("parses");
                assert_eq!(cfg.input_resampler_target_frames, 768);
                assert_eq!(cfg.input_resampler_max_adjust_ppm, 300);
                assert_eq!(cfg.input_resampler_warmup_cushion_frames, 384);
                assert_eq!(cfg.input_resampler_ring_frames, 8192);
            },
        );
    }

    #[test]
    fn host_clock_servo_armed_requires_both_host_clock_and_direct() {
        let cases = [
            (None, None, false),
            (Some("enabled"), None, false), // inert (no ctl owner)
            (None, Some("enabled"), false),
            (Some("enabled"), Some("enabled"), true),
        ];
        for (host_clock, direct, want) in cases {
            with_env(
                &[
                    ("JASPER_FANIN_HOST_CLOCK", host_clock),
                    ("JASPER_FANIN_USB_DIRECT", direct),
                ],
                || {
                    let cfg = Config::from_env().expect("parses");
                    assert_eq!(
                        cfg.host_clock_servo_armed(),
                        want,
                        "host_clock={host_clock:?} usb_direct={direct:?} \
                         → servo_armed should be {want}"
                    );
                    assert_eq!(
                        cfg.host_clock_servo_armed(),
                        cfg.host_clock_enabled && cfg.usb_direct_enabled,
                    );
                },
            );
        }
    }

    #[test]
    fn host_clock_enabled_without_direct_still_parses_the_intent() {
        // Config records the raw intent; `main` resolves the direct-off gate.
        with_env(
            &[
                ("JASPER_FANIN_HOST_CLOCK", Some("enabled")),
                ("JASPER_FANIN_USB_DIRECT", None),
            ],
            || {
                let cfg = Config::from_env().expect("parses");
                assert!(cfg.host_clock_enabled);
                assert!(!cfg.usb_direct_enabled);
            },
        );
    }

    #[test]
    fn tts_program_duck_is_the_voice_duck_db() {
        with_env(&[("JASPER_DUCK_DB", Some("-18.5"))], || {
            let cfg = Config::from_env().expect("duck must parse");
            assert_eq!(cfg.tts_program_duck_db, -18.5);
        });
    }

    #[test]
    fn rejects_positive_program_duck() {
        with_env(&[("JASPER_DUCK_DB", Some("3.0"))], || {
            Config::from_env().expect_err("positive duck gain must be rejected");
        });
    }

    #[test]
    fn usb_direct_period_defaults_to_the_proven_open_envelope() {
        with_env(&[("JASPER_FANIN_USB_DIRECT_PERIOD_FRAMES", None)], || {
            let cfg = Config::from_env().expect("defaults must parse");
            assert_eq!(
                cfg.usb_direct_period_frames,
                crate::mixer::DIRECT_PERIOD_FRAMES
            );
        });
    }

    #[test]
    fn usb_direct_period_accepts_h1_knob() {
        with_env(
            &[("JASPER_FANIN_USB_DIRECT_PERIOD_FRAMES", Some("64"))],
            || {
                let cfg = Config::from_env().expect("H1 period must parse");
                assert_eq!(cfg.usb_direct_period_frames, 64);
            },
        );
    }

    #[test]
    fn usb_direct_period_fails_loud_out_of_range() {
        for bad in ["31", "1025", "0"] {
            with_env(
                &[("JASPER_FANIN_USB_DIRECT_PERIOD_FRAMES", Some(bad))],
                || {
                    Config::from_env().expect_err("out-of-range direct period must error");
                },
            );
        }
    }

    #[test]
    fn usb_latency_mode_preserves_defaults_and_geometry_bounds() {
        // (mode, direct, target, cushion, expected enabled/floor).
        for (mode, direct, target, cushion, expected) in [
            (None, false, 512, 2048, Some((false, 576))),
            (None, true, 512, 1536, Some((false, 576))),
            (Some("  "), true, 512, 2048, Some((false, 576))),
            (Some("low"), true, 512, 2048, Some((true, 576))),
            (Some("low"), true, 512, 1536, Some((true, 576))),
            (Some(" MeDiUm "), true, 512, 1536, Some((true, 1024))),
            (Some("high"), true, 512, 1536, Some((false, 2560))),
            (Some("low"), false, 512, 0, Some((false, 576))),
            (Some("medium"), false, 512, 0, Some((false, 1024))),
            (Some("high"), false, 512, 0, Some((false, 2560))),
            (None, false, 512, 40, Some((false, 552))),
            (None, false, 512, 0, Some((false, 512))),
            (Some("low"), true, 544, 2048, Some((true, 576))),
            (Some("low"), true, 545, 2048, None),
            (Some("medium"), true, 512, 512, Some((true, 1024))),
            (Some("medium"), true, 512, 511, None),
            (Some("low"), true, 512, 0, None),
            (Some("high"), true, 512, 0, None),
            (Some("disabled"), false, 512, 2048, None),
        ] {
            with_env(
                &[
                    ("JASPER_USB_LATENCY_MODE", mode),
                    (
                        "JASPER_FANIN_USB_DIRECT",
                        Some(if direct { "enabled" } else { "disabled" }),
                    ),
                    (
                        "JASPER_FANIN_INPUT_RESAMPLER_TARGET_FRAMES",
                        Some(&target.to_string()),
                    ),
                    (
                        "JASPER_FANIN_INPUT_RESAMPLER_WARMUP_CUSHION_FRAMES",
                        Some(&cushion.to_string()),
                    ),
                ],
                || match expected {
                    Some(expected) => {
                        let cfg = Config::from_env().unwrap();
                        assert_eq!(
                            (
                                cfg.input_resampler_cushion_decay_enabled,
                                cfg.input_resampler_cushion_decay_floor_frames
                            ),
                            expected
                        );
                    }
                    None => assert!(parks_the_unit(&Config::from_env().unwrap_err())),
                },
            );
        }
    }

    #[test]
    fn static_cushion_fails_loud_on_churny_lab_geometry_when_resampler_armed() {
        // The lab geometry that produced the observed unlock churn: 256 + 256 = 512
        // held, but min_safe 274 + period 256 + margin 32 requires 562.
        with_env(
            &[
                ("JASPER_FANIN_USB_DIRECT", Some("enabled")),
                ("JASPER_FANIN_INPUT_RESAMPLER_TARGET_FRAMES", Some("256")),
                (
                    "JASPER_FANIN_INPUT_RESAMPLER_WARMUP_CUSHION_FRAMES",
                    Some("256"),
                ),
                ("JASPER_FANIN_INPUT_RESAMPLER_MAX_ADJUST_PPM", Some("500")),
            ],
            || {
                let err = Config::from_env()
                    .expect_err("a held target below min_safe+period+margin must error");
                let msg = format!("{:#}", err);
                assert!(
                    msg.contains("held target") && msg.contains("churn-by-construction"),
                    "expected static-cushion churn error, got: {msg}"
                );
            },
        );
    }

    #[test]
    fn static_cushion_production_default_passes_the_churn_guard() {
        with_env(
            &[
                ("JASPER_FANIN_USB_DIRECT", Some("enabled")),
                ("JASPER_FANIN_INPUT_RESAMPLER_TARGET_FRAMES", None),
                ("JASPER_FANIN_INPUT_RESAMPLER_WARMUP_CUSHION_FRAMES", None),
                ("JASPER_FANIN_INPUT_RESAMPLER_MAX_ADJUST_PPM", None),
            ],
            || {
                let cfg = Config::from_env().expect("production defaults must pass the guard");
                assert_eq!(
                    cfg.input_resampler_target_frames + cfg.input_resampler_warmup_cushion_frames,
                    2560,
                );
            },
        );
    }

    #[test]
    fn static_cushion_boundary_is_exact() {
        // Required held is 562 again: target 306 + cushion 256 passes, and one under
        // (cushion 255) fails.
        with_env(
            &[
                ("JASPER_FANIN_USB_DIRECT", Some("enabled")),
                ("JASPER_FANIN_INPUT_RESAMPLER_MAX_ADJUST_PPM", Some("500")),
                ("JASPER_FANIN_INPUT_RESAMPLER_TARGET_FRAMES", Some("306")),
                (
                    "JASPER_FANIN_INPUT_RESAMPLER_WARMUP_CUSHION_FRAMES",
                    Some("256"),
                ),
            ],
            || {
                let cfg = Config::from_env().expect("held == required must pass (>= boundary)");
                assert_eq!(
                    cfg.input_resampler_target_frames + cfg.input_resampler_warmup_cushion_frames,
                    562,
                );
            },
        );
        with_env(
            &[
                ("JASPER_FANIN_USB_DIRECT", Some("enabled")),
                ("JASPER_FANIN_INPUT_RESAMPLER_MAX_ADJUST_PPM", Some("500")),
                ("JASPER_FANIN_INPUT_RESAMPLER_TARGET_FRAMES", Some("306")),
                (
                    "JASPER_FANIN_INPUT_RESAMPLER_WARMUP_CUSHION_FRAMES",
                    Some("255"),
                ),
            ],
            || {
                let err = Config::from_env().expect_err("held one under required must error");
                let msg = format!("{:#}", err);
                assert!(
                    msg.contains("held target"),
                    "expected churn error, got: {msg}"
                );
            },
        );
    }

    #[test]
    fn static_cushion_churn_guard_ignored_when_resampler_off() {
        // With direct off no resampler is built, so a churny cushion must not block
        // boot.
        with_env(
            &[
                ("JASPER_FANIN_USB_DIRECT", None),
                ("JASPER_FANIN_INPUT_RESAMPLER_TARGET_FRAMES", Some("256")),
                (
                    "JASPER_FANIN_INPUT_RESAMPLER_WARMUP_CUSHION_FRAMES",
                    Some("256"),
                ),
            ],
            || {
                let cfg =
                    Config::from_env().expect("resampler-off box must ignore a churny cushion");
                assert!(!cfg.usb_direct_enabled);
            },
        );
    }

    #[test]
    fn ring_defaults_parse() {
        with_env(
            &[
                ("JASPER_FANIN_RING_PATH", None),
                ("JASPER_FANIN_RING_SLOTS", None),
            ],
            || {
                let cfg = Config::from_env().expect("ring defaults must parse");
                assert_eq!(cfg.ring_path, "/dev/shm/jts-ring/program.ring");
                assert_eq!(cfg.ring_slots, 4);
                assert_eq!(cfg.period_frames, 256);
            },
        );
    }

    #[test]
    fn shm_ring_ring_path_and_slots_override() {
        with_env(
            &[
                ("JASPER_FANIN_RING_PATH", Some("/dev/shm/jts-ring/lab.ring")),
                ("JASPER_FANIN_RING_SLOTS", Some("16")),
            ],
            || {
                let cfg = Config::from_env().expect("shm_ring overrides must parse");
                assert_eq!(cfg.ring_path, "/dev/shm/jts-ring/lab.ring");
                assert_eq!(cfg.ring_slots, 16);
            },
        );
    }

    #[test]
    fn shm_ring_slots_out_of_range_fails_loud() {
        // The non-numeric one rejects the same key, so it must carry the config-class
        // marker too.
        for bad in ["1", "17", "0", "100", "abc"] {
            with_env(&[("JASPER_FANIN_RING_SLOTS", Some(bad))], || {
                let err = Config::from_env().expect_err("out-of-range ring slots must error");
                assert!(
                    parks_the_unit(&err),
                    "a bad ring geometry must park at 78, not restart-loop \
                         into StartLimitAction=reboot: {err:#}",
                );
            });
        }
    }

    #[test]
    fn an_input_buffer_too_small_for_a_stall_is_raised() {
        for (configured, used) in [("512", 3584), ("3584", 3584), ("8192", 8192)] {
            with_env(
                &[("JASPER_FANIN_INPUT_BUFFER_FRAMES", Some(configured))],
                || assert_eq!(Config::from_env().unwrap().input_buffer_frames, used),
            );
        }
    }

    #[test]
    fn every_config_rejection_parks_the_unit() {
        for vars in [
            vec![("JASPER_FANIN_INPUT_BUFFER_FRAMES", Some("not-a-number"))],
            vec![("JASPER_FANIN_USB_DIRECT_PERIOD_FRAMES", Some("1025"))],
            vec![("JASPER_DUCK_DB", Some("3.0"))],
            vec![("JASPER_FANIN_RING_SLOTS", Some("1"))],
        ] {
            with_env(&vars, || {
                let err = Config::from_env()
                    .err()
                    .unwrap_or_else(|| panic!("{vars:?} must be rejected"));
                assert!(
                    parks_the_unit(&err),
                    "{vars:?} must park at exit 78 instead of entering the reboot ladder: {err:#}",
                );
            });
        }
    }
}
