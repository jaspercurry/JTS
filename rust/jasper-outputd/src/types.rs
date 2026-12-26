// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

//! Shared audio/reference types, and the program spine's width conversions.

use anyhow::Result;
use jasper_pcm::{ProgramSample, CHANNELS, SAMPLE_RATE};

pub use jasper_tts_protocol::{AssistantProfile, SegmentKind};

/// The crate's ONE sample-format vocabulary, for two independent hops; neither is the
/// internal program width ([`ProgramSample`]):
///
/// * the CONTENT HOP, an SHM ring: `config::CONTENT_FORMAT` for the central ring and
///   `S16Le` for the bonded return ring. `S24_3Le` has no ring wire.
/// * `config::Config::declared_dac_format`, the final hardware edge. An `S32Le` edge
///   takes the spine straight through; a narrower edge is where the one output-path
///   quantization happens.
///
/// `S24_3Le` is the edge of the single Apple USB-C dongle, which advertises only
/// `S16_LE` and `S24_3LE` at 48 kHz.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SampleFormat {
    S16Le,
    /// ALSA's `S24_3LE`: 24 signed bits in **three packed bytes**, no padding.
    /// Distinct from ALSA's `S24_LE`, which carries the same 24 bits inside a
    /// 4-byte word and is NOT in this vocabulary.
    S24_3Le,
    S32Le,
}

impl SampleFormat {
    /// The `/state` + log wire value, spelled exactly as ALSA spells it.
    pub fn as_str(self) -> &'static str {
        match self {
            Self::S16Le => "S16_LE",
            Self::S24_3Le => "S24_3LE",
            Self::S32Le => "S32_LE",
        }
    }
}

/// Widen one S16 period into the program spine. `Result` rather than `debug_assert!`: a
/// mismatch would emit a short or stale period, and a release build compiles debug
/// assertions out.
pub fn widen_period(samples: &[i16], out: &mut [ProgramSample]) -> Result<()> {
    if !jasper_pcm::widen_i16_to_i32_slice(samples, out) {
        anyhow::bail!(
            "outputd widening staging is {} samples but the period is {}; \
             writing that would emit a short or stale period",
            out.len(),
            samples.len()
        );
    }
    Ok(())
}

/// Narrow one program period to S16, rounding to nearest: the S16 DAC edge, the S16
/// reference taps and the loudness meter's scratch.
pub fn narrow_period(samples: &[ProgramSample], out: &mut [i16]) -> Result<()> {
    if !jasper_pcm::narrow_i32_to_i16_round_slice(samples, out) {
        anyhow::bail!(
            "outputd narrowing staging is {} samples but the period is {}; \
             writing that would emit a short or stale period",
            out.len(),
            samples.len()
        );
    }
    Ok(())
}

/// Narrow one program period to **packed little-endian 24-bit bytes** (ALSA's
/// `S24_3LE`), rounding to nearest. The output element is a BYTE: the staging length is
/// `samples.len() * 3`, and no `IO<'_, S>` sample type can carry it.
pub fn narrow_period_i24_le(samples: &[ProgramSample], out: &mut [u8]) -> Result<()> {
    if !jasper_pcm::narrow_i32_to_i24_le_slice(samples, out) {
        anyhow::bail!(
            "outputd packed-24 staging is {} bytes but the period is {} samples \
             ({} bytes at {} bytes per sample); writing that would emit a short \
             or stale period",
            out.len(),
            samples.len(),
            samples.len() * jasper_pcm::I24_LE_BYTES_PER_SAMPLE,
            jasper_pcm::I24_LE_BYTES_PER_SAMPLE
        );
    }
    Ok(())
}

/// Reinterpret an S16 slice as its little-endian wire bytes.
///
/// **Deliberately monomorphic in `i16`:** a type-adaptive helper would accept a spine
/// slice and send 2x-length datagrams to `jasper-aec-bridge`, with every counter still
/// reporting success.
pub fn i16_bytes(samples: &[i16]) -> &[u8] {
    // SAFETY: `i16` has no padding and `u8` has alignment 1. The borrow is tied to
    // `samples`.
    unsafe {
        std::slice::from_raw_parts(
            samples.as_ptr() as *const u8,
            std::mem::size_of_val(samples),
        )
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct AudioFormat {
    pub sample_rate: u32,
    pub channels: u16,
}

impl Default for AudioFormat {
    fn default() -> Self {
        Self {
            sample_rate: SAMPLE_RATE,
            channels: CHANNELS,
        }
    }
}

impl AudioFormat {
    pub fn samples_for_frames(&self, frames: u32) -> usize {
        (frames as usize) * (self.channels as usize)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn widen_period_rejects_a_length_mismatch_and_names_both_sizes() {
        let mut short = [0i32; 2];
        let err = widen_period(&[1i16, 2, 3, 4], &mut short).unwrap_err();
        let text = err.to_string();
        assert!(text.contains("widening staging is 2 samples"), "{text}");
        assert!(text.contains("period is 4"), "{text}");
    }

    #[test]
    fn narrow_period_rejects_a_length_mismatch_and_names_both_sizes() {
        let mut short = [0i16; 2];
        let err = narrow_period(&[1i32, 2, 3, 4], &mut short).unwrap_err();
        let text = err.to_string();
        assert!(text.contains("narrowing staging is 2 samples"), "{text}");
        assert!(text.contains("period is 4"), "{text}");
    }

    /// The ONLY test in this crate that catches a `narrow_period` that truncates:
    /// truncation is exact on multiples of 65536, so the transparency proof passes
    /// under it.
    #[test]
    fn narrow_period_is_wired_to_the_rounding_primitive() {
        let off_grid = [-1i32, 32_768, -65_537, 98_304];
        let mut rounded = [0i16; 4];
        narrow_period(&off_grid, &mut rounded).unwrap();
        assert_eq!(
            rounded,
            [0, 1, -1, 2],
            "narrow_period must round to nearest"
        );

        let truncated: Vec<i16> = off_grid.iter().map(|&s| (s >> 16) as i16).collect();
        assert_ne!(
            rounded.to_vec(),
            truncated,
            "the vector must tell them apart"
        );
    }

    #[test]
    fn the_format_vocabulary_spells_every_variant_the_way_alsa_does() {
        // `as_str` is the STATUS wire value and the journal token, and the chip-AEC
        // alignment identity records it.
        assert_eq!(SampleFormat::S16Le.as_str(), "S16_LE");
        assert_eq!(SampleFormat::S24_3Le.as_str(), "S24_3LE");
        assert_eq!(SampleFormat::S32Le.as_str(), "S32_LE");
    }

    #[test]
    fn packed_24_narrowing_emits_three_little_endian_bytes_per_sample() {
        // `jasper_pcm` owns the byte-order and rounding proofs; this pins that outputd
        // reaches them.
        let period = [0x7FFF_FF00u32 as i32, i32::MIN, 0, 256];
        let mut packed = vec![0u8; period.len() * 3];
        narrow_period_i24_le(&period, &mut packed).unwrap();
        assert_eq!(
            packed,
            vec![
                0xFF, 0xFF, 0x7F, //
                0x00, 0x00, 0x80, //
                0x00, 0x00, 0x00, //
                0x01, 0x00, 0x00, //
            ]
        );
    }

    #[test]
    fn packed_24_narrowing_rounds_rather_than_truncating() {
        // Multiples of 256 cannot tell rounding from `>> 8`, so the vectors are
        // OFF-GRID.
        let off_grid = [-1i32, 128, -257, 383];
        let mut packed = vec![0u8; off_grid.len() * 3];
        narrow_period_i24_le(&off_grid, &mut packed).unwrap();

        let rounded: Vec<i32> = packed
            .chunks_exact(3)
            .map(|b| {
                i32::from_le_bytes([b[0], b[1], b[2], if b[2] & 0x80 != 0 { 0xFF } else { 0 }])
            })
            .collect();
        assert_eq!(rounded, vec![0, 1, -1, 1], "the packed edge must round");

        let truncated: Vec<i32> = off_grid.iter().map(|&s| s >> 8).collect();
        assert_eq!(truncated, vec![-1, 0, -2, 1]);
        assert_ne!(rounded, truncated);
    }

    #[test]
    fn packed_24_narrowing_rejects_a_staging_that_is_not_three_bytes_per_sample() {
        // A staging sized in samples, or at the 4-byte `S24_LE` stride, is the mistake
        // a 3-byte format invites.
        let mut sample_sized = vec![0u8; 4];
        let err = narrow_period_i24_le(&[1i32, 2, 3, 4], &mut sample_sized).unwrap_err();
        let text = err.to_string();
        assert!(text.contains("packed-24 staging is 4 bytes"), "{text}");
        assert!(text.contains("period is 4 samples"), "{text}");
        assert!(text.contains("12 bytes at 3 bytes per sample"), "{text}");

        let mut four_byte_stride = vec![0u8; 16];
        assert!(narrow_period_i24_le(&[1i32, 2, 3, 4], &mut four_byte_stride).is_err());
    }

    #[test]
    fn the_two_wrappers_are_an_exact_round_trip_at_period_shape() {
        // `jasper_pcm` owns the exhaustive proof; this pins that the wrappers use its
        // primitives.
        let period = [i16::MAX, i16::MIN, 0, 1, -1, 12_345, -12_345, 32_766];
        let mut wide = [0i32; 8];
        widen_period(&period, &mut wide).unwrap();
        assert_eq!(wide[0], 0x7FFF_0000);
        assert_eq!(wide[1], i32::MIN);
        let mut back = [0i16; 8];
        narrow_period(&wide, &mut back).unwrap();
        assert_eq!(back, period);
    }
}
