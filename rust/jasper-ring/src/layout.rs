// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

//! JTS Ring SHM header layout: the single owner of header offsets, constants, and
//! geometry math for every language that touches a JTS ring.
//!
//! [`layout_json`] renders the numbers as the committed `rust/jasper-ring/layout.json`.
//! The C header (`c/jts-ring-ioplug/jts_ring_shm.h`, checked by `test_ring_core`) and
//! the Python reader (`jasper.fanin.ring_header`, checked by
//! `tests/fanin/test_ring_header.py`) are compared against that file. After a change here,
//! regenerate it (command in `examples/layout_dump.rs`); both consumers then fail until
//! they follow.

use std::io;

use jasper_pcm::SAMPLE_RATE;

/// `"JRIN"` little-endian. Written LAST during init (Release); the attach
/// validity gate.
pub const MAGIC: u32 = 0x4A52_494E;

pub const VERSION: u32 = 1;

/// Slots begin at this offset. The mmap base is page-aligned, so every 8-byte-aligned
/// field is naturally aligned.
pub const HEADER_BYTES: usize = 128;

/// Interleaved signed 16-bit little-endian. The bonded dac-content return ring uses it
/// (ADR-0261); the program rings use [`SAMPLE_FORMAT_S32LE`].
pub const SAMPLE_FORMAT_S16LE: u32 = 1;

/// Interleaved signed 32-bit little-endian.
pub const SAMPLE_FORMAT_S32LE: u32 = 2;

pub const S16LE_BYTES_PER_SAMPLE: usize = 2;

/// Frames in one ring slot, for every JTS ring. No env override: fan-in, outputd, the C
/// ioplug's `JTS_RING_DEFAULT_PERIOD`, the shipped `deploy/alsa/conf.d` blocks and
/// `jasper.fanin.coupling.RING_SLOT_FRAMES` all carry this number, pinned by the Python
/// contract tests.
pub const RING_SLOT_FRAMES: u32 = 128;

/// Depth of the CENTRAL content ring Ring B (CamillaDSP -> outputd), at the 2-slot
/// ping-pong floor. No env override: outputd reads it here and `jasper.fanin.ring_conf`
/// renders it into the `conf.d` blocks outputd reads.
///
/// The other rings are deliberately deeper: Ring A has [`PROGRAM_RING_SLOTS`] and the
/// dac-content RETURN ring its own `DAC_CONTENT_RING_SLOTS`.
pub const RING_SLOTS: u32 = 2;

/// Depth of Ring A (fan-in -> CamillaDSP), 512 frames = 10.7 ms. At 2 slots CamillaDSP
/// had short reads (#4124).
pub const PROGRAM_RING_SLOTS: u32 = 4;

/// `n_slots` accept-set: 2 (ping-pong) through 16. The ceiling lets the ALSA playback
/// buffer (`n_slots * period_frames`) clear CamillaDSP's negotiated buffer size and its
/// `target_level`.
pub const MIN_N_SLOTS: u32 = 2;
pub const MAX_N_SLOTS: u32 = 16;

/// Mono is representable, but no JTS source or sink produces it.
pub const MIN_RING_CHANNELS: u32 = 2;
/// The widest registered DAC (HiFiBerry DAC8x) has eight channels.
pub const MAX_RING_CHANNELS: u32 = 8;

/// Ceiling on one slot's payload bytes.
///
/// It bounds the WRITER-CREATE path: [`Geometry::validate_self`] runs before the
/// creator's `ftruncate` sizes the file in `/dev/shm`, so an absurd tmpfs allocation is
/// refused before a page is charged. The ATTACH path allocates nothing.
///
/// `period_frames` is the one unbounded input to a slot's size. 64 KiB is deliberately
/// roomy (128 frames of 8 ch S32 is 4 KiB): it rejects a geometry no DAC period could
/// justify, not the shipped ones.
pub const MAX_SLOT_BYTES: usize = 65_536;

pub const OFF_MAGIC: usize = 0;
pub const OFF_VERSION: usize = 4;
/// The 8-byte aligned qword covering `magic` (low) + `version` (high). The creator
/// publishes magic via a Release store of this qword.
pub const OFF_MAGIC_QWORD: usize = 0;
pub const OFF_RATE: usize = 8;
pub const OFF_CHANNELS: usize = 12;
pub const OFF_SAMPLE_FORMAT: usize = 16;
pub const OFF_PERIOD_FRAMES: usize = 20;
pub const OFF_N_SLOTS: usize = 24;
pub const OFF_PAD: usize = 28;
pub const OFF_WRITER_EPOCH: usize = 32;
pub const OFF_WRITE_SEQ: usize = 40;
pub const OFF_READ_SEQ: usize = 48;
pub const OFF_WRITER_PID: usize = 56;
pub const OFF_WRITER_HEARTBEAT_NS: usize = 64;
pub const OFF_READER_PID: usize = 72;
pub const OFF_READER_HEARTBEAT_NS: usize = 80;
/// Reserved, zero in v1.
pub const OFF_FUTEX_WORD: usize = 88;
/// Through 127, zero.
pub const OFF_RESERVED: usize = 92;

/// The ring's on-disk geometry. A given ring's instance values are resolved by
/// whichever daemon creates it.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Geometry {
    pub rate: u32,
    pub channels: u32,
    pub sample_format: u32,
    pub period_frames: u32,
    pub n_slots: u32,
}

impl Geometry {
    pub fn bytes_per_sample(&self) -> io::Result<usize> {
        match self.sample_format {
            SAMPLE_FORMAT_S16LE => Ok(S16LE_BYTES_PER_SAMPLE),
            SAMPLE_FORMAT_S32LE => Ok(4),
            other => Err(cfg_err(format!("unsupported ring sample format {other}"))),
        }
    }

    pub fn samples_per_slot(&self) -> usize {
        (self.period_frames as usize) * (self.channels as usize)
    }

    pub fn slot_bytes(&self) -> io::Result<usize> {
        self.samples_per_slot()
            .checked_mul(self.bytes_per_sample()?)
            .ok_or_else(|| cfg_err("ring slot byte size overflows usize".to_string()))
    }

    pub fn file_size(&self) -> io::Result<usize> {
        (self.n_slots as usize)
            .checked_mul(self.slot_bytes()?)
            .and_then(|slots| HEADER_BYTES.checked_add(slots))
            .ok_or_else(|| cfg_err("ring file size overflows usize".to_string()))
    }

    /// Validate the geometry the caller wants BEFORE touching the filesystem. A refusal
    /// is [`io::ErrorKind::InvalidInput`], a config-class fault.
    pub fn validate_self(&self) -> io::Result<()> {
        if self.sample_format != SAMPLE_FORMAT_S16LE && self.sample_format != SAMPLE_FORMAT_S32LE {
            return Err(cfg_err(format!(
                "ring sample_format {} unsupported (S16LE={SAMPLE_FORMAT_S16LE} or \
                 S32LE={SAMPLE_FORMAT_S32LE})",
                self.sample_format
            )));
        }
        if !(MIN_RING_CHANNELS..=MAX_RING_CHANNELS).contains(&self.channels) {
            return Err(cfg_err(format!(
                "ring channels {} out of range {MIN_RING_CHANNELS}..={MAX_RING_CHANNELS}",
                self.channels
            )));
        }
        if self.rate != SAMPLE_RATE {
            return Err(cfg_err(format!(
                "ring rate {} unsupported (only {SAMPLE_RATE})",
                self.rate
            )));
        }
        if self.period_frames == 0 {
            return Err(cfg_err("ring period_frames must be > 0".to_string()));
        }
        if !(MIN_N_SLOTS..=MAX_N_SLOTS).contains(&self.n_slots) {
            return Err(cfg_err(format!(
                "ring n_slots {} out of range {MIN_N_SLOTS}..={MAX_N_SLOTS}",
                self.n_slots
            )));
        }
        // Last: every input it multiplies has been bounded above, so a failure here is
        // a genuinely oversized slot rather than a knock-on from a bad field.
        let slot_bytes = self.slot_bytes()?;
        if slot_bytes > MAX_SLOT_BYTES {
            return Err(cfg_err(format!(
                "ring slot {slot_bytes} bytes exceeds the {MAX_SLOT_BYTES}-byte cap \
                 (period_frames={} channels={} sample_format={})",
                self.period_frames, self.channels, self.sample_format
            )));
        }
        Ok(())
    }
}

/// The ring ABI as one JSON object, the generator behind the committed
/// `rust/jasper-ring/layout.json`. Deliberately flat, every value an unsigned integer
/// or a short string: the C consumer has no JSON library. Keys are the Rust constant
/// names, lowercased.
pub fn layout_json() -> String {
    let numbers: &[(&str, u64)] = &[
        ("magic", MAGIC as u64),
        ("version", VERSION as u64),
        ("header_bytes", HEADER_BYTES as u64),
        ("off_magic", OFF_MAGIC as u64),
        ("off_magic_qword", OFF_MAGIC_QWORD as u64),
        ("off_version", OFF_VERSION as u64),
        ("off_rate", OFF_RATE as u64),
        ("off_channels", OFF_CHANNELS as u64),
        ("off_sample_format", OFF_SAMPLE_FORMAT as u64),
        ("off_period_frames", OFF_PERIOD_FRAMES as u64),
        ("off_n_slots", OFF_N_SLOTS as u64),
        ("off_pad", OFF_PAD as u64),
        ("off_writer_epoch", OFF_WRITER_EPOCH as u64),
        ("off_write_seq", OFF_WRITE_SEQ as u64),
        ("off_read_seq", OFF_READ_SEQ as u64),
        ("off_writer_pid", OFF_WRITER_PID as u64),
        ("off_writer_heartbeat_ns", OFF_WRITER_HEARTBEAT_NS as u64),
        ("off_reader_pid", OFF_READER_PID as u64),
        ("off_reader_heartbeat_ns", OFF_READER_HEARTBEAT_NS as u64),
        ("off_futex_word", OFF_FUTEX_WORD as u64),
        ("off_reserved", OFF_RESERVED as u64),
        ("sample_format_s16le", SAMPLE_FORMAT_S16LE as u64),
        ("sample_format_s32le", SAMPLE_FORMAT_S32LE as u64),
        ("min_n_slots", MIN_N_SLOTS as u64),
        ("max_n_slots", MAX_N_SLOTS as u64),
        ("min_ring_channels", MIN_RING_CHANNELS as u64),
        ("max_ring_channels", MAX_RING_CHANNELS as u64),
        ("max_slot_bytes", MAX_SLOT_BYTES as u64),
        ("rate_hz", SAMPLE_RATE as u64),
        ("ring_slot_frames", RING_SLOT_FRAMES as u64),
        ("ring_slots", RING_SLOTS as u64),
        ("program_ring_slots", PROGRAM_RING_SLOTS as u64),
        // `open_lock_mode` is the octal file mode as a decimal integer.
        (
            "writer_liveness_timeout_ns",
            crate::WRITER_LIVENESS_TIMEOUT_NS,
        ),
        ("magic_wait_timeout_ms", crate::MAGIC_WAIT_TIMEOUT_MS),
        ("magic_wait_step_us", crate::MAGIC_WAIT_STEP_US),
        ("open_lock_mode", crate::OPEN_LOCK_MODE as u64),
        (
            "open_lock_wait_timeout_ms",
            crate::OPEN_LOCK_WAIT_TIMEOUT_MS,
        ),
        ("open_lock_wait_step_us", crate::OPEN_LOCK_WAIT_STEP_US),
        ("open_max_attempts", crate::OPEN_MAX_ATTEMPTS as u64),
    ];
    let strings: &[(&str, &str)] = &[
        ("open_lock_suffix", crate::OPEN_LOCK_SUFFIX),
        ("writer_lock_suffix", crate::WRITER_LOCK_SUFFIX),
    ];

    let lines: Vec<String> = numbers
        .iter()
        .map(|(key, value)| format!("  \"{key}\": {value}"))
        .chain(
            strings
                .iter()
                .map(|(key, value)| format!("  \"{key}\": \"{value}\"")),
        )
        .collect();
    format!("{{\n{}\n}}\n", lines.join(",\n"))
}

fn cfg_err(msg: String) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidInput, msg)
}

#[cfg(test)]
mod tests {
    use super::*;

    /// A constant changed without regenerating the file would leave both consumers
    /// pinned to the OLD bytes while the Rust reader moved.
    #[test]
    fn layout_json_is_committed() {
        assert_eq!(
            include_str!("../layout.json"),
            layout_json(),
            "rust/jasper-ring/layout.json is stale. Regenerate it:\n  \
             cd rust && cargo run -q -p jasper-ring --example layout_dump \
             > jasper-ring/layout.json"
        );
    }

    // Unaligned cross-process atomics are unsound.
    const _: () = assert!(OFF_WRITER_EPOCH % 8 == 0);
    const _: () = assert!(OFF_WRITE_SEQ % 8 == 0);
    const _: () = assert!(OFF_READ_SEQ % 8 == 0);
    const _: () = assert!(OFF_WRITER_PID % 8 == 0);
    const _: () = assert!(OFF_WRITER_HEARTBEAT_NS % 8 == 0);
    const _: () = assert!(OFF_READER_PID % 8 == 0);
    const _: () = assert!(OFF_READER_HEARTBEAT_NS % 8 == 0);
    const _: () = assert!(OFF_RESERVED < HEADER_BYTES);
    const _: () = assert!(OFF_FUTEX_WORD + 4 <= HEADER_BYTES);

    #[test]
    fn geometry_sizes_the_prototype_instance() {
        let g = Geometry {
            rate: SAMPLE_RATE,
            channels: 2,
            sample_format: SAMPLE_FORMAT_S16LE,
            period_frames: 128,
            n_slots: 2,
        };
        assert_eq!(g.bytes_per_sample().unwrap(), 2);
        assert_eq!(g.samples_per_slot(), 256); // 128 frames * 2 ch
        assert_eq!(g.slot_bytes().unwrap(), 512); // 256 samples * 2 bytes
        assert_eq!(g.file_size().unwrap(), 128 + 2 * 512); // header + 2 slots = 1152
        g.validate_self().unwrap();
    }

    /// Every expected value is computed BY HAND, never by calling the functions under
    /// test.
    ///
    /// S16/2ch and S32/4ch have `channels == bytes_per_sample`, so a bug that swaps
    /// those two factors gives the right answer on both. S16/6ch and the other S32 rows
    /// break that coincidence.
    #[test]
    fn golden_byte_math_table() {
        // (sample_format, channels, period_frames, n_slots)
        //   -> (bytes_per_sample, samples_per_slot, slot_bytes, file_size)
        let rows = [
            ((SAMPLE_FORMAT_S16LE, 2, 128, 2), (2, 256, 512, 1152)),
            ((SAMPLE_FORMAT_S16LE, 6, 128, 2), (2, 768, 1536, 3200)),
            ((SAMPLE_FORMAT_S32LE, 2, 128, 2), (4, 256, 1024, 2176)),
            ((SAMPLE_FORMAT_S32LE, 4, 128, 2), (4, 512, 2048, 4224)),
            ((SAMPLE_FORMAT_S32LE, 6, 128, 2), (4, 768, 3072, 6272)),
            ((SAMPLE_FORMAT_S32LE, 8, 128, 2), (4, 1024, 4096, 8320)),
        ];
        for ((sample_format, channels, period_frames, n_slots), (bps, samples, slot, file)) in rows
        {
            let g = Geometry {
                rate: SAMPLE_RATE,
                channels,
                sample_format,
                period_frames,
                n_slots,
            };
            let label =
                format!("fmt={sample_format} ch={channels} period={period_frames} slots={n_slots}");
            assert_eq!(
                g.bytes_per_sample().unwrap(),
                bps,
                "bytes_per_sample {label}"
            );
            assert_eq!(g.samples_per_slot(), samples, "samples_per_slot {label}");
            assert_eq!(g.slot_bytes().unwrap(), slot, "slot_bytes {label}");
            assert_eq!(g.file_size().unwrap(), file, "file_size {label}");
            g.validate_self()
                .unwrap_or_else(|e| panic!("{label} must be inside the accept-set: {e}"));
        }

        // `slot_bytes` is always a multiple of `channels * bytes_per_sample`, so no
        // accepted geometry is exactly one BYTE over the cap. Each pair lands ON the
        // cap and then takes its smallest possible step past it.
        for (label, sample_format, channels, period_frames, slot_bytes, accepted) in [
            (
                "S16 stereo on the cap",
                SAMPLE_FORMAT_S16LE,
                2u32,
                16_384u32,
                65_536usize,
                true,
            ),
            (
                "S16 stereo one 4-byte step over",
                SAMPLE_FORMAT_S16LE,
                2,
                16_385,
                65_540,
                false,
            ),
            (
                "S32 8ch on the cap",
                SAMPLE_FORMAT_S32LE,
                8,
                2_048,
                65_536,
                true,
            ),
            (
                "S32 8ch one 32-byte step over",
                SAMPLE_FORMAT_S32LE,
                8,
                2_049,
                65_568,
                false,
            ),
        ] {
            let g = Geometry {
                rate: SAMPLE_RATE,
                channels,
                sample_format,
                period_frames,
                n_slots: 2,
            };
            assert_eq!(g.slot_bytes().unwrap(), slot_bytes, "slot_bytes {label}");
            match (g.validate_self(), accepted) {
                (Ok(()), true) => {}
                (Err(error), false) => {
                    assert_eq!(error.kind(), io::ErrorKind::InvalidInput, "{label}");
                    assert!(
                        error.to_string().contains("exceeds the 65536-byte cap"),
                        "{label}: {error}"
                    );
                }
                (result, _) => panic!("{label}: expected accepted={accepted}, got {result:?}"),
            }
        }
    }

    #[test]
    fn unknown_sample_format_is_a_controlled_error() {
        let g = Geometry {
            rate: SAMPLE_RATE,
            channels: 2,
            sample_format: u32::MAX,
            period_frames: 128,
            n_slots: 2,
        };
        let error = g.bytes_per_sample().unwrap_err();
        assert_eq!(error.kind(), io::ErrorKind::InvalidInput);
        assert!(error.to_string().contains("unsupported ring sample format"));
    }

    #[test]
    fn geometry_accept_set_boundary() {
        let base = Geometry {
            rate: SAMPLE_RATE,
            channels: 2,
            sample_format: SAMPLE_FORMAT_S16LE,
            period_frames: 128,
            n_slots: 2,
        };

        assert!(Geometry {
            sample_format: SAMPLE_FORMAT_S32LE,
            ..base
        }
        .validate_self()
        .is_ok());
        assert!(Geometry {
            channels: 4,
            ..base
        }
        .validate_self()
        .is_ok());
        assert!(Geometry {
            channels: MAX_RING_CHANNELS,
            ..base
        }
        .validate_self()
        .is_ok());
        assert!(Geometry { n_slots: 4, ..base }.validate_self().is_ok());
        assert!(Geometry {
            n_slots: MAX_N_SLOTS,
            ..base
        }
        .validate_self()
        .is_ok());

        for channels in [0, 1, MAX_RING_CHANNELS + 1] {
            let error = match (Geometry { channels, ..base }).validate_self() {
                Ok(()) => panic!("channels {channels} must be rejected"),
                Err(error) => error,
            };
            assert_eq!(
                error.kind(),
                io::ErrorKind::InvalidInput,
                "channels {channels}"
            );
            assert!(
                error.to_string().contains("channels"),
                "channels {channels}: {error}"
            );
        }
        let error = match (Geometry {
            sample_format: 3,
            ..base
        })
        .validate_self()
        {
            Ok(()) => panic!("sample_format 3 must be rejected"),
            Err(error) => error,
        };
        assert_eq!(error.kind(), io::ErrorKind::InvalidInput);
        assert!(error.to_string().contains("sample_format"), "{error}");
        assert!(Geometry {
            rate: 44_100,
            ..base
        }
        .validate_self()
        .is_err());
        assert!(Geometry {
            period_frames: 0,
            ..base
        }
        .validate_self()
        .is_err());
        assert!(Geometry { n_slots: 1, ..base }.validate_self().is_err());
        assert!(Geometry {
            n_slots: 17,
            ..base
        }
        .validate_self()
        .is_err());
    }
}
