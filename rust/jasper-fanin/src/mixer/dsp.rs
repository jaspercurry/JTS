// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

//! Nothing here touches ALSA or `Mixer` state, so every function is testable
//! from values alone.

/// Accumulate one lane's **spine-scale** period into the sum. Nothing is shifted and
/// nothing is narrowed, so the low word a hi-res host sends survives to the summed
/// write.
pub(super) fn mix_into(sum: &mut [i64], input: &[i32]) {
    // PANIC-AUDITED: both buffers are the mixer's one fixed-size period allocation
    debug_assert_eq!(sum.len(), input.len());
    for (s, &i) in sum.iter_mut().zip(input) {
        *s = s.saturating_add(i as i64);
    }
}

/// Bytes one sample occupies on the S32LE ring wire.
pub(super) const BYTES_PER_SAMPLE: usize = 4;

/// Fill an S32LE ring slot payload from the period's mix sum: the `i64`→`i32`
/// saturation, in explicit little-endian byte order.
pub(super) fn fill_ring_payload(sum: &[i64], out: &mut [u8]) {
    // PANIC-AUDITED: both buffers are allocated once in Mixer::new from the same period_samples
    debug_assert_eq!(out.len(), sum.len() * BYTES_PER_SAMPLE);
    for (chunk, &s) in out.chunks_exact_mut(BYTES_PER_SAMPLE).zip(sum) {
        chunk.copy_from_slice(&jasper_pcm::saturate_i64_to_i32(s).to_le_bytes());
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// One full-scale lane at spine scale.
    const FULL_SCALE: i64 = i32::MAX as i64;

    #[test]
    fn mix_into_sums_two_inputs() {
        let mut sum = vec![0i64; 4];
        mix_into(&mut sum, &[100, 200, 300, 400]);
        mix_into(&mut sum, &[50, 50, 50, 50]);
        assert_eq!(sum, vec![150, 250, 350, 450]);
    }

    #[test]
    fn mix_into_cancels_positive_and_negative() {
        let mut sum = vec![0i64; 2];
        mix_into(&mut sum, &[5000, -3000]);
        mix_into(&mut sum, &[-5000, 3000]);
        assert_eq!(sum, vec![0, 0]);
    }

    /// An `i32` accumulator would wrap the sign bit and turn the loudest possible
    /// program into fold-over.
    #[test]
    fn two_full_scale_lanes_do_not_wrap() {
        let mut sum = vec![0i64; 1];
        mix_into(&mut sum, &[i32::MAX]);
        mix_into(&mut sum, &[i32::MAX]);
        assert_eq!(sum[0], 2 * FULL_SCALE);
        assert!(sum[0] > 0, "a full-scale POSITIVE sum stays positive");
        assert!(
            sum[0] > i32::MAX as i64,
            "the probe must exceed the i32 rails, or this guards nothing",
        );

        let mut neg = vec![0i64; 1];
        mix_into(&mut neg, &[i32::MIN]);
        mix_into(&mut neg, &[i32::MIN]);
        assert_eq!(neg[0], 2 * (i32::MIN as i64));
        assert!(neg[0] < 0);
    }

    /// A known 24-bit sample in S24-in-S32 placement, and both 24-bit rails.
    const U2_HIRES_VECTORS: [i32; 3] = [0x1234_5600, 0x7fff_ff00, i32::MIN];

    /// A hi-res sample injected where the DIRECT capture hands its period to the mixer
    /// survives, low bits and all, into the bytes published on the wire. Driven through
    /// the REAL sum entry and payload fill.
    #[test]
    fn a_hi_res_direct_lane_keeps_its_low_bits_all_the_way_to_the_payload() {
        for pattern in U2_HIRES_VECTORS {
            let mut sum = vec![0i64; 4];
            mix_into(&mut sum, &[pattern; 4]);
            let mut payload = vec![0u8; sum.len() * BYTES_PER_SAMPLE];
            fill_ring_payload(&sum, &mut payload);
            for (i, chunk) in payload.chunks_exact(BYTES_PER_SAMPLE).enumerate() {
                let bytes: [u8; BYTES_PER_SAMPLE] = chunk.try_into().unwrap();
                assert_eq!(
                    i32::from_le_bytes(bytes),
                    pattern,
                    "published sample {i} must be {pattern:#010x} bit for bit",
                );
            }
        }

        // The one vector that HAS low bits, so this cannot pass on rails alone.
        let with_low_bits = U2_HIRES_VECTORS[0];
        assert_ne!(with_low_bits & 0xffff, 0, "the probe must carry low bits");
        let mut sum = vec![0i64; 1];
        mix_into(&mut sum, &[with_low_bits]);
        let mut payload = vec![0u8; BYTES_PER_SAMPLE];
        fill_ring_payload(&sum, &mut payload);
        let published = i32::from_le_bytes(payload[..].try_into().unwrap());
        assert_eq!(
            published & 0xffff,
            with_low_bits & 0xffff,
            "the low word must reach the wire, not just the high word"
        );
    }

    /// If the S16 source's promotion and the lane pass-through disagreed about the
    /// scale, one source would be 96 dB off.
    #[test]
    fn a_hi_res_lane_and_an_i16_grid_source_sum_at_the_same_scale() {
        let hires = 0x0012_3456i32; // small, so the sum cannot saturate
        let s16 = 1_000i16;
        let mut sum = vec![0i64; 2];
        mix_into(&mut sum, &[hires; 2]);
        mix_into(&mut sum, &[jasper_pcm::widen_i16_to_i32(s16); 2]);
        let expected = (hires as i64) + (jasper_pcm::widen_i16_to_i32(s16) as i64);
        assert_eq!(sum, vec![expected; 2]);
        assert_eq!(jasper_pcm::widen_i16_to_i32(s16) as i64, (s16 as i64) << 16);
        assert_ne!(sum[0] & 0xffff, 0);
    }
}
