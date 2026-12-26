// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

//! The program duck: how the music gets quieter under assistant audio.

use jasper_pcm::{CHANNELS, SAMPLE_RATE};

/// Glide times of a full 0.0 to 1.0 traversal: a short attack so speech is not masked,
/// a longer release so the music swells back. A ~25 dB duck that switches level in one
/// sample puts a click and a "pump" into the music.
const ATTACK_MS: u32 = 15;
const RELEASE_MS: u32 = 150;

/// Holds the linear gain across periods; 1.0 is no duck.
pub struct ProgramDuck {
    gain: f32,
}

impl Default for ProgramDuck {
    fn default() -> Self {
        Self { gain: 1.0 }
    }
}

impl ProgramDuck {
    /// Glide toward `target`, one linear step per frame, and apply it to the program.
    ///
    /// **The rails.** No `i32` clamp: a spine-scale sum LEGITIMATELY exceeds `i32::MAX`,
    /// and the duck's whole job is to pull such a sum back into range. Clamping first
    /// would spend that headroom. Saturation is the consumer's job.
    ///
    /// **The mantissa.** `f64`, because an `f32` mantissa is 24 bits, so `sum as f32` at
    /// spine scale discards the bottom bits before the multiply.
    pub fn apply(&mut self, program: &mut [i64], target: f32) {
        if self.gain == 1.0 && target == 1.0 {
            return;
        }
        let (attack, release) = (step_per_frame(ATTACK_MS), step_per_frame(RELEASE_MS));
        for frame in program.chunks_exact_mut(CHANNELS as usize) {
            if self.gain > target {
                self.gain = (self.gain - attack).max(target);
            } else if self.gain < target {
                self.gain = (self.gain + release).min(target);
            }
            if self.gain != 1.0 {
                for sample in frame {
                    *sample = ((*sample as f64) * f64::from(self.gain)).round() as i64;
                }
            }
        }
    }
}

fn step_per_frame(ms: u32) -> f32 {
    1.0 / ((ms as f32) * (SAMPLE_RATE as f32) / 1000.0)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn settled(gain: f32, program: &[i64]) -> Vec<i64> {
        let mut program = program.to_vec();
        ProgramDuck { gain }.apply(&mut program, gain);
        program
    }

    #[test]
    fn the_duck_glides_down_in_15_ms_and_back_in_150() {
        let mut duck = ProgramDuck::default();
        for (target, frames) in [(0.0f32, 720), (1.0, 7_200)] {
            let start = duck.gain;
            for frame in 1..=frames {
                let mut program = [1_000_000i64; 2];
                duck.apply(&mut program, target);
                let gain = start + (target - start) * (frame as f32) / (frames as f32);
                let expected = (gain * 1e6) as i64;
                assert!((program[0] - expected).abs() < 1_000, "frame {frame}");
                assert_eq!(program[0], program[1]);
            }
            // One more frame absorbs the rounding of the steps.
            duck.apply(&mut [0; 2], target);
            assert_eq!(duck.gain, target);
        }
        // Back at unity the program passes through unchanged.
        assert_eq!(
            settled(1.0, &[i64::from(i32::MAX); 2]),
            vec![i64::from(i32::MAX); 2]
        );
    }

    /// Three lanes at full scale in a handover are three times over the `i32` rail.
    #[test]
    fn the_duck_keeps_the_headroom_above_the_i32_rails() {
        let lane = i64::from(jasper_pcm::widen_i16_to_i32(i16::MAX));
        let ducked = settled(0.5, &[3 * lane, -3 * lane]);
        assert_eq!(ducked, vec![3_221_127_168, -3_221_127_168]);
        assert!(ducked[0] > i64::from(i32::MAX));
    }

    /// Just below `2^31` the `f32` grid is 128 wide; `f64` holds every reachable sum
    /// exactly.
    #[test]
    fn the_duck_multiplies_in_f64_because_f32_cannot_hold_a_spine_sum() {
        let probe = 2_147_483_000i64;
        assert_eq!(settled(0.5, &[probe, 0]), vec![1_073_741_500, 0]);
        let via_f32 = ((probe as f32) * 0.5).round() as i64;
        assert_eq!(via_f32, 1_073_741_504);
    }
}
