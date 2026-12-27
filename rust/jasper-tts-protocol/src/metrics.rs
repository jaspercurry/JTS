// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

//! The STATUS `tts` block of the daemon that mixes the assistant audio.

use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::time::Instant;

use jasper_daemon::json::{event_age_ms, NEVER_MS};
use jasper_daemon::GaugeCell;
use serde_json::{json, Value};

use crate::loudness::{render_assistant_loudness, TtsLoudnessSnapshot};
use crate::TtsClientSlots;

/// The audio thread and the socket's reader threads write, the state server reads.
/// See ADR-0254 for the socket side.
#[derive(Debug, Default)]
pub struct TtsMetrics {
    pub pending_frames: AtomicU64,
    pub max_pending_frames: AtomicU64,
    /// The most frames that the mixer queues; more are dropped.
    pub budget_frames: u64,
    pub clients: TtsClientSlots,
    pub frame_timeouts: AtomicU64,
    pub protocol_errors: AtomicU64,
    pub dropped_commands: AtomicU64,
    pub dropped_audio_frames: AtomicU64,
    last_drop: LastDrop,
    pub stale_commands_dropped: AtomicU64,
    pub flush_requests: AtomicU64,
    pub flushed_frames: AtomicU64,
    /// Missing-PCM runs within one segment, sub-period tails included, of at most
    /// `STARVED_DROPOUT_MAX_MS`.
    pub starved_runs: AtomicU64,
    pub starved_frames: AtomicU64,
    pub starved_max_run_frames: AtomicU64,
    pub starved_long_runs: AtomicU64,
    pub starved_long_frames: AtomicU64,
    /// Missing PCM between different segments, ordinary utterance waits included: the
    /// mixer cannot infer their cause.
    pub boundary_gap_runs: AtomicU64,
    pub boundary_gap_frames: AtomicU64,
    pub program_duck_active: AtomicBool,
    pub loudness: GaugeCell<TtsLoudnessSnapshot>,
}

impl TtsMetrics {
    pub fn new(budget_frames: u64) -> Self {
        Self {
            budget_frames,
            ..Self::default()
        }
    }

    /// One AUDIO32 command shed because the playout queue was full.
    pub(crate) fn mark_dropped_audio(&self, frames: u64) {
        add(&self.dropped_commands, 1);
        add(&self.dropped_audio_frames, frames);
        self.last_drop.mark();
    }

    pub fn status(&self) -> Value {
        json!({
            "enabled": true,
            "pending_frames": self.pending_frames,
            "max_pending_frames": self.max_pending_frames,
            "budget_frames": self.budget_frames,
            "protocol_errors": self.protocol_errors,
            "dropped_commands": self.dropped_commands,
            "connections_rejected": self.clients.rejected(),
            "tts_clients": self.clients.in_use(),
            "frame_timeouts": self.frame_timeouts,
            "dropped_audio_frames": self.dropped_audio_frames,
            // Null until the first drop. A count that stopped moving hours ago reads
            // differently from one that a live overload still bumps.
            "last_drop_age_ms": self.last_drop.age_ms(),
            "stale_commands_dropped": self.stale_commands_dropped,
            "flush_requests": self.flush_requests,
            "flushed_frames": self.flushed_frames,
            "starved_runs": self.starved_runs,
            "starved_frames": self.starved_frames,
            "starved_max_run_frames": self.starved_max_run_frames,
            "starved_long_runs": self.starved_long_runs,
            "starved_long_frames": self.starved_long_frames,
            "boundary_gap_runs": self.boundary_gap_runs,
            "boundary_gap_frames": self.boundary_gap_frames,
            "program_duck_active": self.program_duck_active,
            "assistant_loudness": render_assistant_loudness(&self.loudness.read()),
        })
    }
}

#[derive(Debug)]
struct LastDrop {
    started: Instant,
    /// Milliseconds after `started`, or [`NEVER_MS`].
    at_ms: AtomicU64,
}

impl Default for LastDrop {
    fn default() -> Self {
        Self {
            started: Instant::now(),
            at_ms: AtomicU64::new(NEVER_MS),
        }
    }
}

impl LastDrop {
    fn now_ms(&self) -> u64 {
        self.started.elapsed().as_millis() as u64
    }

    fn mark(&self) {
        self.at_ms.store(self.now_ms(), Ordering::Relaxed);
    }

    fn age_ms(&self) -> Option<u64> {
        event_age_ms(self.now_ms(), self.at_ms.load(Ordering::Relaxed))
    }
}

pub(crate) fn add(counter: &AtomicU64, amount: u64) {
    counter.fetch_add(amount, Ordering::Relaxed);
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::TTS_MAX_CLIENTS;

    #[test]
    fn status_renders_every_value() {
        let metrics = TtsMetrics::new(96_000);
        metrics.program_duck_active.store(true, Ordering::Relaxed);
        for (value, counter) in (1..).zip([
            &metrics.pending_frames,
            &metrics.max_pending_frames,
            &metrics.protocol_errors,
            &metrics.frame_timeouts,
            &metrics.stale_commands_dropped,
            &metrics.flush_requests,
            &metrics.flushed_frames,
            &metrics.starved_runs,
            &metrics.starved_frames,
            &metrics.starved_max_run_frames,
            &metrics.starved_long_runs,
            &metrics.starved_long_frames,
            &metrics.boundary_gap_runs,
            &metrics.boundary_gap_frames,
        ]) {
            add(counter, value);
        }
        assert_eq!(metrics.status()["last_drop_age_ms"], Value::Null);
        metrics.mark_dropped_audio(480);
        metrics.mark_dropped_audio(240);
        // One client over the ceiling is refused.
        let clients: Vec<_> = (0..=TTS_MAX_CLIENTS)
            .map(|_| metrics.clients.try_acquire())
            .collect();

        let mut status = metrics.status();
        drop(clients);
        assert!(status["last_drop_age_ms"].take().is_u64());
        assert!(status["assistant_loudness"].take().is_object());
        assert_eq!(
            status,
            json!({
                "enabled": true,
                "pending_frames": 1,
                "max_pending_frames": 2,
                "budget_frames": 96000,
                "protocol_errors": 3,
                "dropped_commands": 2,
                "connections_rejected": 1,
                "tts_clients": TTS_MAX_CLIENTS,
                "frame_timeouts": 4,
                "dropped_audio_frames": 720,
                "last_drop_age_ms": null,
                "stale_commands_dropped": 5,
                "flush_requests": 6,
                "flushed_frames": 7,
                "starved_runs": 8,
                "starved_frames": 9,
                "starved_max_run_frames": 10,
                "starved_long_runs": 11,
                "starved_long_frames": 12,
                "boundary_gap_runs": 13,
                "boundary_gap_frames": 14,
                "program_duck_active": true,
                "assistant_loudness": null,
            })
        );
        assert_eq!(metrics.status()["tts_clients"], 0);
    }
}
