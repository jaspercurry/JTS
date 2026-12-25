// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

//! Final mix math: accumulate one step wider than the samples, then clamp back. The
//! accumulator is **i64** because two i32 samples can sum past the i32 rail, and a wrap
//! there is a full-scale sign flip.

pub use jasper_tts_protocol::loudness::{
    apply_gain, gain_db_to_linear, sanitize_tts_gain_db, DEFAULT_TTS_GAIN_DB, MIN_TTS_GAIN_DB,
};

use jasper_pcm::ProgramSample;

#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct MixStats {
    pub clipped_samples: u32,
}

/// Sum the content and assistant periods into `out`, counting every sample the clamp
/// had to move.
pub fn mix_saturating(
    content: &[ProgramSample],
    assistant: &[ProgramSample],
    out: &mut [ProgramSample],
) -> MixStats {
    // PANIC-AUDITED: both buffers are period-sized scratch the daemon allocates once
    debug_assert_eq!(content.len(), assistant.len());
    // PANIC-AUDITED: out is that same fixed-size period allocation
    debug_assert_eq!(content.len(), out.len());

    let mut clipped_samples = 0u32;
    for ((&c, &a), o) in content.iter().zip(assistant).zip(out) {
        let mixed = (c as i64).saturating_add(a as i64);
        let clamped = mixed.clamp(ProgramSample::MIN as i64, ProgramSample::MAX as i64);
        if clamped != mixed {
            clipped_samples += 1;
        }
        *o = clamped as ProgramSample;
    }

    MixStats { clipped_samples }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// One S16 sample at the program spine's scale.
    fn w(sample: i16) -> ProgramSample {
        jasper_pcm::widen_i16_to_i32(sample)
    }

    #[test]
    fn sums_content_and_assistant_without_clipping() {
        let content = [w(1000), w(-1000), w(500), w(-500)];
        let assistant = [w(2000), w(500), w(-500), w(500)];
        let mut out = [0; 4];

        let stats = mix_saturating(&content, &assistant, &mut out);

        assert_eq!(out, [w(3000), w(-500), 0, 0]);
        assert_eq!(stats.clipped_samples, 0);
    }

    #[test]
    fn clamps_positive_and_negative_overflow() {
        // Widening buys resolution BELOW the rail, not headroom above it: anything that
        // clips at S16 clips here, at the same level.
        let content = [w(i16::MAX), w(i16::MIN), w(20_000), w(-20_000)];
        let assistant = [w(1), w(-1), w(20_000), w(-20_000)];
        let mut out = [0; 4];

        let stats = mix_saturating(&content, &assistant, &mut out);

        assert_eq!(
            out,
            [
                ProgramSample::MAX,
                ProgramSample::MIN,
                ProgramSample::MAX,
                ProgramSample::MIN
            ]
        );
        assert_eq!(stats.clipped_samples, 4);
    }

    #[test]
    fn clamps_at_the_spine_rails_and_counts_only_moved_samples() {
        // Exactly at the rails is NOT clipping; one step beyond is.
        let content = [i32::MAX, i32::MIN, i32::MAX, i32::MIN];
        let assistant = [0, 0, 1, -1];
        let mut out = [0; 4];

        let stats = mix_saturating(&content, &assistant, &mut out);

        assert_eq!(out, [i32::MAX, i32::MIN, i32::MAX, i32::MIN]);
        assert_eq!(stats.clipped_samples, 2);
    }

    #[test]
    fn a_silent_assistant_leaves_the_content_period_bit_identical() {
        // With no assistant audio the mix must be the identity, including at the rails.
        let content = [
            i32::MAX,
            i32::MIN,
            0,
            1,
            -1,
            w(i16::MAX),
            w(i16::MIN),
            12_345,
        ];
        let assistant = [0; 8];
        let mut out = [7i32; 8];

        let stats = mix_saturating(&content, &assistant, &mut out);

        assert_eq!(out, content);
        assert_eq!(stats.clipped_samples, 0);
    }

    #[test]
    fn tts_gain_sanitize_allows_positive_and_rejects_nonfinite_values() {
        assert_eq!(sanitize_tts_gain_db(0.0), DEFAULT_TTS_GAIN_DB);
        assert_eq!(sanitize_tts_gain_db(12.0), 12.0);
        assert_eq!(sanitize_tts_gain_db(f32::NAN), MIN_TTS_GAIN_DB);
        assert_eq!(sanitize_tts_gain_db(f32::INFINITY), MIN_TTS_GAIN_DB);
    }

    #[test]
    fn tts_gain_sanitize_preserves_safe_range_and_floor() {
        assert_eq!(sanitize_tts_gain_db(-12.5), -12.5);
        assert_eq!(sanitize_tts_gain_db(-100.0), MIN_TTS_GAIN_DB);
    }
}
