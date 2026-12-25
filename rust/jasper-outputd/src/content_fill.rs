// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

//! Is the final output stage emitting silence it did not intend to?
//!
//! Every content source answers a period it cannot fill with ZERO-FILL, not an error,
//! so a deaf chain reads green everywhere else: the DAC keeps writing periods, the
//! watchdog keeps progressing, and the starvation counters are cumulative. Detection
//! only: no recovery, no fallback source (#3458).

/// Unbroken zero-fill that means "deaf"; one unfilled period is an ordinary producer
/// slip.
const DEAF_SECONDS: u64 = 2;

/// Which edge one period crossed, if any.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ContentFillEdge {
    /// The unbroken unfilled run reached the threshold. Fires ONCE per outage.
    Deaf,
    /// A deaf run of this many periods ended: content is flowing again.
    Recovered { empty_periods: u64 },
}

#[derive(Debug)]
pub struct ContentFill {
    source: &'static str,
    threshold_periods: u64,
    consecutive: u64,
    deaf: bool,
}

impl ContentFill {
    /// The threshold is `DEAF_SECONDS` in the DAC's NEGOTIATED periods, rounded UP so a
    /// longer period never waits less.
    pub fn new(source: &'static str, dac: crate::alsa_backend::NegotiatedPcm) -> Self {
        // `div_ceil` PANICS on a zero divisor.
        let periods_per_second =
            u64::from(dac.sample_rate).div_ceil(u64::from(dac.period_frames).max(1));
        Self {
            source,
            threshold_periods: periods_per_second * DEAF_SECONDS,
            consecutive: 0,
            deaf: false,
        }
    }

    pub fn source(&self) -> &'static str {
        self.source
    }

    pub fn deaf_threshold_periods(&self) -> u64 {
        self.threshold_periods
    }

    pub fn consecutive_empty_periods(&self) -> u64 {
        self.consecutive
    }

    pub fn deaf(&self) -> bool {
        self.deaf
    }

    /// Observe one period. `served` is false when the source zero-filled.
    pub fn observe(&mut self, served: bool) -> Option<ContentFillEdge> {
        if served {
            let empty_periods = std::mem::take(&mut self.consecutive);
            if self.deaf {
                self.deaf = false;
                return Some(ContentFillEdge::Recovered { empty_periods });
            }
            return None;
        }
        self.consecutive = self.consecutive.saturating_add(1);
        if !self.deaf && self.consecutive >= self.threshold_periods {
            self.deaf = true;
            return Some(ContentFillEdge::Deaf);
        }
        None
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::alsa_backend::NegotiatedPcm;

    fn tracker() -> ContentFill {
        // 48000 / 1024 -> 47 periods per second, 94 for the 2 s threshold.
        ContentFill::new(
            "shm_ring",
            NegotiatedPcm {
                sample_rate: 48_000,
                channels: 2,
                period_frames: 1024,
                buffer_frames: 4096,
            },
        )
    }

    #[test]
    fn the_threshold_is_two_seconds_of_dac_periods() {
        assert_eq!(tracker().deaf_threshold_periods(), 94);
        let long_period = ContentFill::new(
            "shm_ring",
            NegotiatedPcm {
                sample_rate: 48_000,
                channels: 2,
                period_frames: 48_000,
                buffer_frames: 96_000,
            },
        );
        assert_eq!(long_period.deaf_threshold_periods(), 2);
    }

    #[test]
    fn the_deaf_edge_fires_once_at_the_threshold_and_not_before() {
        let mut fill = tracker();
        let threshold = fill.deaf_threshold_periods();
        for _ in 1..threshold {
            assert_eq!(fill.observe(false), None);
            assert!(!fill.deaf());
        }
        assert_eq!(fill.observe(false), Some(ContentFillEdge::Deaf));
        assert!(fill.deaf());
        assert_eq!(fill.consecutive_empty_periods(), threshold);
        // A chronically dry producer cannot re-fire the edge.
        for _ in 0..threshold {
            assert_eq!(fill.observe(false), None);
        }
        assert!(fill.deaf());
        assert_eq!(fill.consecutive_empty_periods(), threshold * 2);
    }

    #[test]
    fn a_served_period_resets_the_run_and_only_a_deaf_run_recovers() {
        let mut fill = tracker();
        let threshold = fill.deaf_threshold_periods();
        fill.observe(false);
        fill.observe(false);
        // Below the threshold: an ordinary slip, so no edge in either direction.
        assert_eq!(fill.observe(true), None);
        assert_eq!(fill.consecutive_empty_periods(), 0);
        for _ in 0..threshold {
            fill.observe(false);
        }
        assert!(fill.deaf());
        assert_eq!(
            fill.observe(true),
            Some(ContentFillEdge::Recovered {
                empty_periods: threshold
            })
        );
        assert!(!fill.deaf());
        assert_eq!(fill.observe(true), None);
    }
}
