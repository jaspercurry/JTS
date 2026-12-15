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

/// Stereo: the renderer lanes, the program, the rings and the TTS wire.
pub const CHANNELS: u16 = 2;

/// One sample of the INTERNAL program — the spine every stage between ingest
/// and the final edge carries.
///
/// `i32`, left-justified: an S16 sample widened by `<< 16`, so full scale is the
/// i32 rail and the LSB is 1/65536 of what an S16 LSB was. It is a type alias
/// rather than a newtype on purpose — the mixer, the folds, and the gain math
/// stay plain integer arithmetic, and the alias exists so a signature reads
/// "program sample" instead of "some i32".
///
/// Why i32 and not f32/f64: the daemons run `mlockall` on a 1 GB Pi and their
/// buffers are resident forever; i32 keeps the period buffers at 4 bytes/sample
/// with exact integer arithmetic, and the one place float is genuinely needed
/// (gain, ramps, biquads) uses **f64** — f32's 24-bit mantissa cannot represent
/// an i32 sample, so f32 gain math would silently truncate the bottom 7 bits of
/// every sample it touched.
///
/// An edge NARROWER than the spine converts exactly once, with the narrowing
/// below; an `S32Le` edge carries these samples through untouched.
pub type ProgramSample = i32;

/// The exact scale factor between the i16 sample scale and the i32 spine scale:
/// `2^16`, the same factor [`widen_i16_to_i32`] applies as a shift.
pub const SPINE_SCALE_F64: f64 = 65_536.0;

/// Narrow one S32_LE sample to S16 by keeping the high word — an arithmetic
/// right shift by 16, sign-preserving, no rounding, no dither.
///
/// This is the EXACT UAC2-gadget capture narrowing the JTS USB path uses. It
/// lives in this pure crate so jasper-fanin's DIRECT capture shares the same
/// tested conversion primitive as the resampler math, rather than embedding an
/// ALSA-local copy. The pinned sign-boundary vector is asserted here and in the
/// consuming fan-in crate.
///
/// Semantics (pinned): `(sample >> 16) as i16` — `>>` on `i32` is arithmetic,
/// so the sign extends and `i32::MIN` maps to `i16::MIN` (full-scale negative),
/// `-1` maps to `-1`, `0x7fff_ffff` maps to `0x7fff`. Truncation, not
/// rounding: `-65_537` (`0xFFFE_FFFF`) maps to `-2`.
#[inline]
pub fn s32_high_word_to_s16(sample: i32) -> i16 {
    (sample >> 16) as i16
}

/// Widen one S16 sample to S32 by left-justifying it — `i32::from(s) << 16`.
///
/// The OUTPUT side's widening primitive, and the exact conversion ALSA's own
/// S16→S32 `plug` performs, which is why retiring that plug is bit-transparent.
/// It preserves sign and full scale (`i16::MIN` → `i32::MIN`, `i16::MAX` →
/// `0x7FFF_0000`), adds no gain, no dither, and no rounding, and is inverted
/// exactly by [`narrow_i32_to_i16_round`].
///
/// `i32::from` FIRST is load-bearing: shifting the i16 and widening afterwards
/// would shift every significant bit out of a 16-bit value.
///
/// The ONE conversion at every S16 ingress into the wide spine — the content
/// lane, the SHM ring, the round-trip FIFO, and the TTS wire.
#[inline]
pub fn widen_i16_to_i32(sample: i16) -> i32 {
    i32::from(sample) << 16
}

/// Widen a slice of interleaved S16 samples into an equal-length S32 slice via
/// [`widen_i16_to_i32`].
///
/// `input` and `output` MUST be the same length. A mismatch is a programming
/// error and returns `false` **without touching `output` at all** — because the
/// alternative (widening the common prefix) would leave the tail STALE, which at
/// a speaker is a short or torn period that no counter can see. Both directions
/// are wrong: output shorter than input truncates the period, output longer
/// leaves a tail the period never produced.
///
/// Returns `true` on success. Allocation-free — the caller owns both slices.
/// `bool` rather than a `Result` because this crate has no error type; the
/// ALSA-side callers map `false` onto
/// their own `anyhow` idiom in ONE place per direction
/// (`jasper_outputd::types::widen_period`).
pub fn widen_i16_to_i32_slice(input: &[i16], output: &mut [i32]) -> bool {
    if input.len() != output.len() {
        return false;
    }
    for (src, dst) in input.iter().zip(output.iter_mut()) {
        *dst = widen_i16_to_i32(*src);
    }
    true
}

/// Narrow one S32 sample to S16 by **rounding to nearest** and saturating —
/// full-scale S32 maps onto full-scale S16.
///
/// **This is the speaker-edge quantizer. [`s32_high_word_to_s16`] is not.** That
/// sibling truncates by design because it implements UAC2-gadget *capture*
/// semantics (keep the high word, drop the rest); truncation is a half-LSB DC
/// step toward −∞ on every sample, and at a speaker edge under 18–21 dB of
/// digital attenuation that error is the granular decay-tail crackle this
/// primitive exists to remove. Do NOT reach for `s32_high_word_to_s16` on any
/// output path; the only callers of it are the USB capture path, and the only
/// i32→i16 conversions on the output side are this function and its slice
/// sibling.
///
/// Semantics (pinned, and the vectors below are the contract):
///
/// * Round-half-**up** (toward +∞), computed in i64 as `(s + 32768) >> 16` — an
///   arithmetic shift, so it floors, and adding half the step first makes that
///   floor a round-to-nearest. i64 because `i32::MAX + 32768` overflows i32.
/// * Saturating: `i32::MAX` rounds up past `i16::MAX` and is clamped to it.
///   `i32::MIN` maps to `i16::MIN` with no clamp needed.
/// * Zeros round to zeros — the reason no idle hiss appears at the S16 edge.
/// * It inverts [`widen_i16_to_i32`] EXACTLY: a widened sample is a multiple of
///   65536, never a half-step, so the round is a no-op and the round trip is
///   bit-identical. That identity is what makes an i32 spine byte-transparent
///   for S16 content into an S16 edge.
/// * Halves go toward +∞, which differs from the resampler's `clamp_i16` `f64::round`
///   (half away from zero) at exactly `−0.5` steps: this returns `0` where
///   `clamp_i16` returns `−1`. Named rather than hidden — the integer form is
///   branchless and exact, the divergence is one LSB on inputs a widened S16
///   period cannot contain, and both behaviours are pinned by tests.
#[inline]
pub fn narrow_i32_to_i16_round(sample: i32) -> i16 {
    let rounded = ((sample as i64) + 32_768) >> 16;
    rounded.clamp(i16::MIN as i64, i16::MAX as i64) as i16
}

/// Narrow a slice of interleaved S32 samples into an equal-length S16 slice via
/// [`narrow_i32_to_i16_round`].
///
/// Same length contract, same all-or-nothing refusal, and the same `bool` return
/// as [`widen_i16_to_i32_slice`] — see that function for why.
pub fn narrow_i32_to_i16_round_slice(input: &[i32], output: &mut [i16]) -> bool {
    if input.len() != output.len() {
        return false;
    }
    for (src, dst) in input.iter().zip(output.iter_mut()) {
        *dst = narrow_i32_to_i16_round(*src);
    }
    true
}

/// The byte width of ONE S24_3LE sample on the wire: three packed bytes, no
/// padding byte.
///
/// The single source of truth for that stride. [`narrow_i32_to_i24_le_slice`]'s
/// length contract and its callers' staging sizing both read this instead of
/// restating a `3` — the number is the difference between S24_3LE (3 bytes) and
/// ALSA's other 24-bit spellings (`S24_LE`/`S24_BE`, which carry 24 bits inside
/// a 4-byte word), and a `3` open-coded in two places is a wrong period length
/// waiting to happen.
pub const I24_LE_BYTES_PER_SAMPLE: usize = 3;

/// The rails of a signed 24-bit sample: ±2^23. Rust has no `i24`, so unlike the
/// i16 narrowing's `i16::MIN`/`i16::MAX` these have to be named, and they are
/// named ONCE rather than spelled as literals at each use.
const I24_MIN: i64 = -8_388_608;
const I24_MAX: i64 = 8_388_607;

/// Narrow one S32 spine sample to **24 significant bits** by rounding to nearest
/// and saturating — full-scale S32 maps onto full-scale S24.
///
/// The 24-bit sibling of [`narrow_i32_to_i16_round`], and it is a QUANTIZER on
/// the same terms: it is the single conversion at an `S24_3LE` speaker edge, and
/// like its i16 sibling it must never be replaced by a truncating shift. At 24
/// bits the audible stakes are far lower than at 16 (the quantization floor sits
/// below any DAC's own analog noise), but truncation is a half-LSB DC step toward
/// −∞ on every sample whatever the width, and there is no reason to pay it.
/// [`s32_high_word_to_s16`] remains UAC2 *capture* semantics and belongs on no
/// output path at any width.
///
/// **The return is the 24-bit value SIGN-EXTENDED into an i32 — not a
/// left-justified one.** So the result always lies in `I24_MIN..=I24_MAX` and its
/// top 8 bits are pure sign, which is exactly what lets
/// [`narrow_i32_to_i24_le_slice`] drop the high byte losslessly. Do not feed this
/// output to anything expecting spine scale; it is 256× quieter.
///
/// Semantics (pinned, and the vectors in the tests are the contract):
///
/// * Round-half-**up** (toward +∞), computed in i64 as `(s + 128) >> 8` — an
///   arithmetic shift, so it floors, and adding half the step (2^7) first makes
///   that floor a round-to-nearest. i64 because `i32::MAX + 128` overflows i32.
///   Same shape as the i16 sibling with 8 bits dropped instead of 16.
/// * Saturating: `i32::MAX` rounds up past `I24_MAX` and is clamped to it.
///   `i32::MIN` maps to `I24_MIN` with no clamp needed.
/// * Zeros round to zeros — no idle hiss at this edge either.
/// * A spine sample that is an exact multiple of 256 (i.e. content that was
///   already 24-bit at spine scale) is carried through with no rounding at all,
///   which is the 24-bit analogue of the S16 round-trip identity.
#[inline]
pub fn narrow_i32_to_i24_round(sample: i32) -> i32 {
    let rounded = ((sample as i64) + 128) >> 8;
    rounded.clamp(I24_MIN, I24_MAX) as i32
}

/// Narrow a slice of interleaved S32 spine samples into **packed little-endian
/// 24-bit bytes** — ALSA's `S24_3LE` wire — via [`narrow_i32_to_i24_round`].
///
/// `output` MUST be exactly `input.len() * I24_LE_BYTES_PER_SAMPLE` bytes. A
/// mismatch is a programming error and returns `false` **without touching
/// `output` at all**, for the same reason the i16 slice pair does: at a speaker,
/// a partially-written period is a short or torn period that no counter can see.
///
/// The pack drops the high byte of each rounded value. That is lossless, not a
/// truncation: [`narrow_i32_to_i24_round`] clamps into the 24-bit range, so byte
/// 3 of the little-endian representation is pure sign extension of bit 23 — which
/// is precisely the invariant `to_le_bytes()[..3]` relies on, and it is pinned by
/// a test at both rails.
///
/// Returns `true` on success. Allocation-free — the caller owns both slices, and
/// on the output path that staging is sized once at open. `bool` rather than a
/// `Result` for the same reason as its siblings: this crate has no error type,
/// and the ALSA-side caller maps `false` onto its own `anyhow`
/// idiom in ONE place (`jasper_outputd::types::narrow_period_i24_le`).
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

    /// The pinned S32→S16 sign-boundary vector. This is the SINGLE
    /// definition of the UAC2 narrowing math; jasper-fanin's direct capture
    /// consumes [`s32_high_word_to_s16`] and re-asserts this exact vector in its
    /// own suite.
    #[test]
    fn s32_high_word_truncation_preserves_sign_boundaries() {
        assert_eq!(s32_high_word_to_s16(0), 0);
        assert_eq!(s32_high_word_to_s16(0x7fff_ffff), 0x7fff);
        assert_eq!(s32_high_word_to_s16(i32::MIN), i16::MIN);
        assert_eq!(s32_high_word_to_s16(-1), -1);
        assert_eq!(s32_high_word_to_s16(-65_536), -1);
        assert_eq!(s32_high_word_to_s16(-65_537), -2);
    }

    // ---- The output spine's width conversions ----------------------------
    // The primitive-level half of the wide-path transparency argument; the
    // pipeline-level half lives in `jasper_outputd::core`.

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
        // `i16::MIN << 16` is the one input that could overflow if the shift
        // happened before the widen. Widened first it is exactly `i32::MIN` —
        // still full-scale negative, still monotonic against `i16::MIN + 1`.
        let mut out = [0i32; 2];
        assert!(widen_i16_to_i32_slice(&[i16::MIN, i16::MIN + 1], &mut out));

        assert_eq!(out[0], i32::MIN);
        assert_eq!(out[0], (i16::MIN as i32) * 65_536);
        assert!(out[0] < out[1], "widening must stay monotonic at the floor");
    }

    #[test]
    fn widening_is_exactly_a_scale_change_not_a_gain_change() {
        // A gain change here would be inaudible in a unit test and very audible
        // in a room.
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
        // `i32::MAX` is half an LSB ABOVE widened `i16::MAX`, so the round
        // pushes it past the rail and the clamp is what keeps it in range.
        // Without the clamp this wraps to `i16::MIN` — full-scale positive
        // becoming full-scale negative, the loudest possible defect.
        assert_eq!(narrow_i32_to_i16_round(i32::MAX), i16::MAX);
        assert_eq!(narrow_i32_to_i16_round(32_767), 0);
        assert_eq!(narrow_i32_to_i16_round(32_768), 1);
        assert_eq!(narrow_i32_to_i16_round(98_303), 1); // 1.49999 steps
        assert_eq!(narrow_i32_to_i16_round(98_304), 2); // exactly 1.5 steps

        // Halves go toward +inf, so `-0.5` steps land on 0, NOT on -1. This is
        // where the integer form diverges from the resampler's `clamp_i16`,
        // which rounds with f64::round.
        assert_eq!(narrow_i32_to_i16_round(-32_768), 0);
        assert_eq!((-0.5_f64).round(), -1.0);
        assert_eq!(narrow_i32_to_i16_round(-32_769), -1);
    }

    #[test]
    fn narrowing_is_not_the_truncating_uac2_capture_conversion() {
        // On a sample half an LSB below zero the capture conversion steps DOWN
        // and this one rounds to silence; that per-sample downward bias,
        // applied to a decay tail, is the audible defect the wide path removes.
        // If these two ever agree on this vector, one of them has been changed
        // into the other.
        assert_eq!(s32_high_word_to_s16(-65_537), -2);
        assert_eq!(narrow_i32_to_i16_round(-65_537), -1);
        assert_eq!(s32_high_word_to_s16(-1), -1);
        assert_eq!(narrow_i32_to_i16_round(-1), 0);
        assert_eq!(s32_high_word_to_s16(32_768), 0);
        assert_eq!(narrow_i32_to_i16_round(32_768), 1);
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

    /// **The transparency proof, primitive level.** S16 in → widen → narrow is
    /// bit-identical, sample for sample, over full scale both signs, ±1 LSB, a
    /// ramp, and silence.
    ///
    /// This is what makes an i32 program spine safe to ship on the S16-edge
    /// fleet: every live box today reads S16 content and writes an S16 edge, so
    /// at unity gain the whole wide path collapses to exactly this round trip.
    /// It holds because a widened sample is a multiple of 65536 and therefore
    /// never sits on a half-step for the round to move.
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
        // And the intermediate really was wide — a round trip through a
        // no-op pair of functions would also pass the assertion above.
        for (i, &sample) in fixture.iter().enumerate() {
            assert_eq!(wide[i], i32::from(sample) * 65_536, "sample {i}");
        }
    }

    /// Exhaustive companion to the fixture above: EVERY i16 value round-trips.
    /// Cheap (65536 iterations) and it removes "the fixture missed a case" as a
    /// possible reading of the transparency claim.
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

    // ---- 24-bit narrowing + LE24 packing (the S24_3LE speaker edge) -------

    #[test]
    fn narrowing_to_24_bits_rounds_to_nearest_and_saturates_at_the_rails() {
        // The step here is 256, not 65536.
        assert_eq!(narrow_i32_to_i24_round(0), 0, "zeros round to zeros");
        assert_eq!(narrow_i32_to_i24_round(0x7FFF_FF00), 8_388_607);
        assert_eq!(narrow_i32_to_i24_round(i32::MIN), -8_388_608);
        // `i32::MAX` is half an LSB ABOVE the largest representable 24-bit
        // value, so the round pushes it past the rail and the clamp is what
        // keeps it in range. Without the clamp `(i32::MAX + 128) >> 8` is
        // 8_388_608 — one past the rail, whose low three bytes are 00 00 80,
        // i.e. full-scale NEGATIVE on the wire. Loudest possible defect.
        assert_eq!(narrow_i32_to_i24_round(i32::MAX), 8_388_607);
        assert_eq!(narrow_i32_to_i24_round(127), 0);
        assert_eq!(narrow_i32_to_i24_round(128), 1);
        assert_eq!(narrow_i32_to_i24_round(383), 1); // 1.49609 steps
        assert_eq!(narrow_i32_to_i24_round(384), 2); // exactly 1.5 steps
                                                     //
                                                     // Halves go toward +inf, so `-0.5` steps land on 0, NOT on -1 — the
                                                     // same documented divergence from `clamp_i16`'s f64::round the i16
                                                     // sibling carries.
        assert_eq!(narrow_i32_to_i24_round(-128), 0);
        assert_eq!(narrow_i32_to_i24_round(-129), -1);
    }

    #[test]
    fn narrowing_to_24_bits_is_not_a_truncating_shift() {
        // Every vector here is a value where rounding and `>> 8` genuinely
        // DIVERGE, which is not every off-grid sample: `-129` rounds to `-1`
        // and `-129 >> 8` is also `-1`, so it proves nothing and is
        // deliberately absent. If these ever agree on these vectors, the
        // rounding term has been dropped.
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
        // The 24-bit analogue of the S16 round-trip identity: a multiple of 256
        // sits on no half-step, so the round is a no-op and the value is carried
        // through untouched. This is what makes a 24-bit edge lossless for
        // content that never had more than 24 bits.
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
        // The wire layout itself. ALSA's S24_3LE is three bytes, least
        // significant first, sign in bit 7 of the third — so a byte-order
        // mistake here is not a subtle quality change, it is garbage at the
        // speaker. Vectors cover both rails, ±1 LSB, and silence.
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
        // The load-bearing invariant behind `to_le_bytes()[..3]`: because the
        // narrowing CLAMPS into the 24-bit range, byte 3 is always pure sign
        // extension of bit 23, so dropping it loses nothing. Measured over both
        // rails and the i32 extremes that reach them.
        for sample in [i32::MIN, i32::MAX, 0x7FFF_FF00u32 as i32, 0, -1, 1] {
            let value = narrow_i32_to_i24_round(sample);
            let bytes = value.to_le_bytes();
            let expected_high = if value < 0 { 0xFF } else { 0x00 };
            assert_eq!(
                bytes[3], expected_high,
                "sample {sample} narrowed to {value}: byte 3 must be sign only"
            );
            // And the three kept bytes really do reconstruct the value.
            let round_trip = i32::from_le_bytes([bytes[0], bytes[1], bytes[2], expected_high]);
            assert_eq!(round_trip, value, "sample {sample}");
        }
    }

    #[test]
    fn the_le24_pack_rejects_a_staging_length_that_is_not_three_bytes_per_sample() {
        // Same all-or-nothing refusal as the i16 slice pair, and the mis-sizing
        // this catches is the specific one a 3-byte format invites: a staging
        // sized in SAMPLES (or at 4 bytes each, the S24_LE stride) rather than
        // at three bytes each.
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

        // The exact size is accepted, so the refusals above are not vacuous.
        let mut exact = [9u8; 12];
        assert!(narrow_i32_to_i24_le_slice(&input, &mut exact));
        assert_ne!(exact, [9u8; 12]);
    }

    #[test]
    fn the_le24_byte_stride_is_three_not_four() {
        // The constant every staging size in the tree derives from. S24_3LE is
        // the packed spelling; ALSA's S24_LE carries the same 24 bits in FOUR
        // bytes, and a staging built at that stride would hand ALSA 4/3 of a
        // period.
        assert_eq!(I24_LE_BYTES_PER_SAMPLE, 3);
    }
}
