// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

//! The JTS program format: its rate, its channel count, its sample type, and
//! the width conversions at every S16/S24 edge.
//!
//! No dependencies by default, so the ring and the TTS wire share the format
//! without linking ALSA. The `alsa` feature adds [`hw`], the hardware-parameter
//! preparation the two daemons share.

#![forbid(unsafe_code)]

#[cfg(feature = "alsa")]
pub mod hw;

/// The one sample rate of the program, the rings and the TTS wire, in Hz.
pub const SAMPLE_RATE: u32 = 48_000;

pub const CHANNELS: u16 = 2;

/// One sample of the INTERNAL program: `i32`, left-justified. An S16 sample is widened
/// by `<< 16`, so full scale is the i32 rail.
///
/// i32 keeps the period buffers (resident under `mlockall` on a 1 GB Pi) at 4
/// bytes/sample with exact integer arithmetic. Gain, ramps and biquads use **f64**:
/// f32's 24-bit mantissa cannot represent an i32 sample and would truncate the bottom 7
/// bits.
///
/// An edge NARROWER than the spine converts exactly once, with the narrowing below; an
/// `S32Le` edge carries these samples through untouched.
pub type ProgramSample = i32;

/// Widen one S16 sample to S32 by left-justifying it, the exact conversion ALSA's own
/// S16→S32 `plug` performs. No gain, no dither, no rounding;
/// [`narrow_i32_to_i16_round`] inverts it exactly.
///
/// `i32::from` comes FIRST: shifting the i16 and widening afterwards would shift every
/// significant bit out of a 16-bit value.
#[inline]
pub fn widen_i16_to_i32(sample: i16) -> i32 {
    i32::from(sample) << 16
}

/// Widen interleaved S16 samples into an equal-length S32 slice.
///
/// A length mismatch returns `false` **without touching `output`**: widening the common
/// prefix would leave a stale tail, a torn period at the speaker that no counter can
/// see.
pub fn widen_i16_to_i32_slice(input: &[i16], output: &mut [i32]) -> bool {
    if input.len() != output.len() {
        return false;
    }
    for (src, dst) in input.iter().zip(output.iter_mut()) {
        *dst = widen_i16_to_i32(*src);
    }
    true
}

/// Bring a mix sum back to the i32 spine. The sums are i64, because a clamp before the
/// last gain would spend headroom that the gain gives back.
#[inline]
pub fn saturate_i64_to_i32(sum: i64) -> i32 {
    sum.clamp(i64::from(i32::MIN), i64::from(i32::MAX)) as i32
}

/// Narrow one S32 sample to S16 by **rounding to nearest** and saturating.
///
/// This is the S16 speaker-edge quantizer. Never replace it with a truncating shift:
/// that is a half-LSB DC step toward −∞ on every sample, and at a speaker edge under
/// 18–21 dB of digital attenuation the error is an audible granular crackle in a decay
/// tail.
///
/// * Round-half-**up** (toward +∞): `−0.5` steps land on `0`, where `f64::round` gives
///   `−1`. The sum is i64 because `i32::MAX + 32768` overflows i32.
/// * `i32::MAX` rounds up past `i16::MAX` and is clamped to it.
/// * It inverts [`widen_i16_to_i32`] EXACTLY: a widened sample is a multiple of 65536,
///   never a half-step. That makes the i32 spine byte-transparent for S16 content into
///   an S16 edge.
#[inline]
pub fn narrow_i32_to_i16_round(sample: i32) -> i16 {
    let rounded = ((sample as i64) + 32_768) >> 16;
    rounded.clamp(i16::MIN as i64, i16::MAX as i64) as i16
}

/// Narrow interleaved S32 samples into an equal-length S16 slice. Same all-or-nothing
/// length contract as [`widen_i16_to_i32_slice`].
pub fn narrow_i32_to_i16_round_slice(input: &[i32], output: &mut [i16]) -> bool {
    if input.len() != output.len() {
        return false;
    }
    for (src, dst) in input.iter().zip(output.iter_mut()) {
        *dst = narrow_i32_to_i16_round(*src);
    }
    true
}

/// Bytes of one S24_3LE sample on the wire: three packed bytes. ALSA's
/// `S24_LE`/`S24_BE` carry 24 bits inside a 4-byte word instead.
pub const I24_LE_BYTES_PER_SAMPLE: usize = 3;

/// The rails of a signed 24-bit sample: ±2^23.
const I24_MIN: i64 = -8_388_608;
const I24_MAX: i64 = 8_388_607;

/// Narrow one S32 spine sample to **24 significant bits** by rounding to nearest and
/// saturating: the single conversion at an `S24_3LE` speaker edge. Never replace it
/// with a truncating shift, which is a half-LSB DC step toward −∞ on every sample.
///
/// **The return is the 24-bit value SIGN-EXTENDED into an i32, not a left-justified
/// one**: 256× quieter than spine scale. Its top 8 bits are pure sign, which lets
/// [`narrow_i32_to_i24_le_slice`] drop the high byte losslessly.
///
/// * Round-half-**up** (toward +∞). The sum is i64 because `i32::MAX + 128` overflows
///   i32.
/// * `i32::MAX` rounds up past `I24_MAX` and is clamped to it.
/// * A multiple of 256 (content that was already 24-bit) passes with no rounding.
#[inline]
pub fn narrow_i32_to_i24_round(sample: i32) -> i32 {
    let rounded = ((sample as i64) + 128) >> 8;
    rounded.clamp(I24_MIN, I24_MAX) as i32
}

/// Narrow interleaved S32 spine samples into **packed little-endian 24-bit bytes**,
/// ALSA's `S24_3LE` wire.
///
/// `output` MUST be exactly `input.len() * I24_LE_BYTES_PER_SAMPLE` bytes, with the
/// same all-or-nothing length contract as [`widen_i16_to_i32_slice`].
pub fn narrow_i32_to_i24_le_slice(input: &[i32], output: &mut [u8]) -> bool {
    if output.len() != input.len() * I24_LE_BYTES_PER_SAMPLE {
        return false;
    }
    for (src, dst) in input
        .iter()
        .zip(output.chunks_exact_mut(I24_LE_BYTES_PER_SAMPLE))
    {
        dst.copy_from_slice(
            &narrow_i32_to_i24_round(*src).to_le_bytes()[..I24_LE_BYTES_PER_SAMPLE],
        );
    }
    true
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn widening_preserves_sign_full_scale_and_silence() {
        let samples = [i16::MAX, i16::MIN, 0, 1, -1, 256, -256];
        let mut out = vec![0i32; samples.len()];

        assert!(widen_i16_to_i32_slice(&samples, &mut out));

        assert_eq!(
            out,
            vec![
                0x7FFF_0000,
                i32::MIN,
                0,
                0x0001_0000,
                -0x0001_0000,
                0x0100_0000,
                -0x0100_0000,
            ]
        );
    }

    #[test]
    fn widening_the_i16_min_edge_neither_wraps_nor_saturates() {
        // `i16::MIN << 16` is the one input that would overflow if the shift happened
        // before the widen.
        let mut out = [0i32; 2];
        assert!(widen_i16_to_i32_slice(&[i16::MIN, i16::MIN + 1], &mut out));

        assert_eq!(out[0], i32::MIN);
        assert_eq!(out[0], (i16::MIN as i32) * 65_536);
        assert!(out[0] < out[1], "widening must stay monotonic at the floor");
    }

    #[test]
    fn widening_is_exactly_a_scale_change_not_a_gain_change() {
        let samples: Vec<i16> = (-32_768..=32_767).step_by(97).map(|v| v as i16).collect();
        let mut out = vec![0i32; samples.len()];

        assert!(widen_i16_to_i32_slice(&samples, &mut out));

        for (i, &sample) in samples.iter().enumerate() {
            assert_eq!(out[i], i32::from(sample) * 65_536, "sample {sample}");
        }
    }

    #[test]
    fn widening_rejects_a_staging_length_that_does_not_match_the_period() {
        let mut short = [9i32; 2];
        assert!(!widen_i16_to_i32_slice(&[1, 2, 3, 4], &mut short));
        assert_eq!(short, [9, 9], "a refused widen must not write anything");

        let mut long = [9i32; 8];
        assert!(!widen_i16_to_i32_slice(&[1, 2], &mut long));
        assert_eq!(long, [9i32; 8], "a refused widen must not write anything");
    }

    #[test]
    fn narrowing_rounds_to_nearest_and_saturates_at_the_rails() {
        assert_eq!(narrow_i32_to_i16_round(0), 0, "zeros round to zeros");
        assert_eq!(narrow_i32_to_i16_round(0x7FFF_0000), i16::MAX);
        assert_eq!(narrow_i32_to_i16_round(i32::MIN), i16::MIN);
        // `i32::MAX` is half an LSB ABOVE widened `i16::MAX`. Without the clamp this
        // wraps to `i16::MIN`: full-scale positive becomes full-scale negative, the
        // loudest possible defect.
        assert_eq!(narrow_i32_to_i16_round(i32::MAX), i16::MAX);
        assert_eq!(narrow_i32_to_i16_round(32_767), 0);
        assert_eq!(narrow_i32_to_i16_round(32_768), 1);
        assert_eq!(narrow_i32_to_i16_round(98_303), 1); // 1.49999 steps
        assert_eq!(narrow_i32_to_i16_round(98_304), 2); // exactly 1.5 steps

        // Halves go toward +inf, so `-0.5` steps land on 0, NOT on -1.
        assert_eq!(narrow_i32_to_i16_round(-32_768), 0);
        assert_eq!(narrow_i32_to_i16_round(-32_769), -1);
    }

    #[test]
    fn narrowing_rejects_a_staging_length_that_does_not_match_the_period() {
        let mut short = [9i16; 2];
        assert!(!narrow_i32_to_i16_round_slice(&[1, 2, 3, 4], &mut short));
        assert_eq!(short, [9, 9], "a refused narrow must not write anything");

        let mut long = [9i16; 8];
        assert!(!narrow_i32_to_i16_round_slice(&[1, 2], &mut long));
        assert_eq!(long, [9i16; 8], "a refused narrow must not write anything");
    }

    /// At unity gain, S16 content into an S16 edge collapses to exactly this round
    /// trip.
    #[test]
    fn s16_widened_then_narrowed_is_bit_identical() {
        let mut fixture: Vec<i16> = vec![
            i16::MAX,
            i16::MIN,
            i16::MAX - 1,
            i16::MIN + 1,
            0,
            1,
            -1,
            32_766,
            -32_767,
        ];
        fixture.extend((-32_768..=32_767).step_by(37).map(|v| v as i16));
        fixture.extend(std::iter::repeat_n(0i16, 64));

        let mut wide = vec![0i32; fixture.len()];
        assert!(widen_i16_to_i32_slice(&fixture, &mut wide));
        let mut back = vec![0i16; fixture.len()];
        assert!(narrow_i32_to_i16_round_slice(&wide, &mut back));

        assert_eq!(back, fixture, "the S16 round trip must be bit-identical");
        // A round trip through two no-op functions would also pass the assertion above.
        for (i, &sample) in fixture.iter().enumerate() {
            assert_eq!(wide[i], i32::from(sample) * 65_536, "sample {i}");
        }
    }

    #[test]
    fn every_i16_value_survives_the_widen_narrow_round_trip() {
        for value in i16::MIN..=i16::MAX {
            let wide = widen_i16_to_i32(value);
            assert_eq!(
                narrow_i32_to_i16_round(wide),
                value,
                "round trip failed at {value}"
            );
        }
    }

    #[test]
    fn narrowing_to_24_bits_rounds_to_nearest_and_saturates_at_the_rails() {
        assert_eq!(narrow_i32_to_i24_round(0), 0, "zeros round to zeros");
        assert_eq!(narrow_i32_to_i24_round(0x7FFF_FF00), 8_388_607);
        assert_eq!(narrow_i32_to_i24_round(i32::MIN), -8_388_608);
        // Without the clamp `(i32::MAX + 128) >> 8` is 8_388_608, whose low three bytes
        // are 00 00 80: full-scale NEGATIVE on the wire, the loudest possible defect.
        assert_eq!(narrow_i32_to_i24_round(i32::MAX), 8_388_607);
        assert_eq!(narrow_i32_to_i24_round(127), 0);
        assert_eq!(narrow_i32_to_i24_round(128), 1);
        assert_eq!(narrow_i32_to_i24_round(383), 1); // 1.49609 steps
        assert_eq!(narrow_i32_to_i24_round(384), 2); // exactly 1.5 steps

        // Halves go toward +inf, so `-0.5` steps land on 0, NOT on -1.
        assert_eq!(narrow_i32_to_i24_round(-128), 0);
        assert_eq!(narrow_i32_to_i24_round(-129), -1);
    }

    #[test]
    fn narrowing_to_24_bits_is_not_a_truncating_shift() {
        // Every vector is a value where rounding and `>> 8` DIVERGE. `-129` is
        // deliberately absent: both give `-1`, so it proves nothing.
        for sample in [-1i32, -257, -384, 128, 255] {
            let truncated = sample >> 8;
            let rounded = narrow_i32_to_i24_round(sample);
            assert_ne!(
                rounded, truncated,
                "sample {sample}: rounding must differ from `>> 8`"
            );
        }
        assert_eq!(narrow_i32_to_i24_round(-1), 0);
        assert_eq!(-1i32 >> 8, -1);
        assert_eq!(narrow_i32_to_i24_round(-257), -1);
        assert_eq!(-257i32 >> 8, -2);
        assert_eq!(narrow_i32_to_i24_round(255), 1);
        assert_eq!(255i32 >> 8, 0);
    }

    #[test]
    fn a_spine_sample_already_at_24_bit_scale_survives_the_narrowing_exactly() {
        for value in [0i32, 256, -256, 65_536, -65_536, 0x7FFF_FF00u32 as i32] {
            assert_eq!(
                narrow_i32_to_i24_round(value),
                value >> 8,
                "multiple of 256 must not be rounded: {value}"
            );
        }
    }

    #[test]
    fn the_le24_pack_writes_three_little_endian_bytes_per_sample() {
        // S24_3LE is three bytes, least significant first, sign in bit 7 of the third.
        let input = [
            0x7FFF_FF00u32 as i32, // -> +8_388_607 : FF FF 7F
            i32::MIN,              // -> -8_388_608 : 00 00 80
            0,                     // ->          0 : 00 00 00
            256,                   // ->         +1 : 01 00 00
            -256,                  // ->         -1 : FF FF FF
            0x0012_3400,           // ->    0x001234 : 34 12 00
        ];
        let mut packed = vec![0u8; input.len() * I24_LE_BYTES_PER_SAMPLE];
        assert!(narrow_i32_to_i24_le_slice(&input, &mut packed));
        assert_eq!(
            packed,
            vec![
                0xFF, 0xFF, 0x7F, //
                0x00, 0x00, 0x80, //
                0x00, 0x00, 0x00, //
                0x01, 0x00, 0x00, //
                0xFF, 0xFF, 0xFF, //
                0x34, 0x12, 0x00, //
            ]
        );
    }

    #[test]
    fn the_le24_pack_drops_only_sign_extension_at_both_rails() {
        // Byte 3 must always be pure sign extension of bit 23, so that dropping it
        // loses nothing.
        for sample in [i32::MIN, i32::MAX, 0x7FFF_FF00u32 as i32, 0, -1, 1] {
            let value = narrow_i32_to_i24_round(sample);
            let bytes = value.to_le_bytes();
            let expected_high = if value < 0 { 0xFF } else { 0x00 };
            assert_eq!(
                bytes[3], expected_high,
                "sample {sample} narrowed to {value}: byte 3 must be sign only"
            );
            let round_trip = i32::from_le_bytes([bytes[0], bytes[1], bytes[2], expected_high]);
            assert_eq!(round_trip, value, "sample {sample}");
        }
    }

    #[test]
    fn the_le24_pack_rejects_a_staging_length_that_is_not_three_bytes_per_sample() {
        // The mis-sizing a 3-byte format invites: a staging sized in SAMPLES, or at 4
        // bytes each (the S24_LE stride).
        let input = [1i32, 2, 3, 4];

        let mut sample_sized = [9u8; 4];
        assert!(!narrow_i32_to_i24_le_slice(&input, &mut sample_sized));
        assert_eq!(sample_sized, [9u8; 4], "a refused pack writes nothing");

        let mut four_byte_stride = [9u8; 16];
        assert!(!narrow_i32_to_i24_le_slice(&input, &mut four_byte_stride));
        assert_eq!(four_byte_stride, [9u8; 16], "a refused pack writes nothing");

        let mut off_by_one = [9u8; 11];
        assert!(!narrow_i32_to_i24_le_slice(&input, &mut off_by_one));
        assert_eq!(off_by_one, [9u8; 11], "a refused pack writes nothing");

        let mut exact = [9u8; 12];
        assert!(narrow_i32_to_i24_le_slice(&input, &mut exact));
        assert_ne!(exact, [9u8; 12]);
    }

    #[test]
    fn the_le24_byte_stride_is_three_not_four() {
        assert_eq!(I24_LE_BYTES_PER_SAMPLE, 3);
    }
}
