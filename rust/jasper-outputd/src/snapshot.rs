// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

use super::{
    frames_to_ms_opt, rate_per_hour, unpack_optional_u64, OutputdState, CHIP_REF_RECENT_WRITES,
};
use crate::aec_clock::{verdict_reason_for, AecClockVerdict, SroStatus};
use crate::config::{CONTENT_FORMAT, DAC_PCM};
use jasper_daemon::json::{event_age_ms, round_to};
use jasper_tts_protocol::loudness::render_assistant_loudness;
use serde_json::{json, Value};
use std::sync::atomic::Ordering;

impl OutputdState {
    pub(super) fn snapshot(&self, uptime_ms: u64) -> Value {
        json!({
            "uptime_seconds": round_to(uptime_ms as f64 / 1000.0, 2),
            "backend": self.backend,
            // One sink shape; the key stays because Python readers key on it.
            "sink_mode": "single_alsa",
            "sched_policy": self.sched_policy(),
            "rt_lock_skips": self.rt_lock_skips_json(),
            "content": self.content_json(),
            "content_bridge": { "mode": self.content_source() },
            "shm_ring": self.shm_ring_json(),
            "dac_content": self.dac_content_json(),
            "tts": self.tts_json(),
            "dac": self.dac_json(uptime_ms),
            "mix": {
                "reference_sequence": self.reference_sequence,
                "last_period_clipped_samples": self.last_period_clipped_samples,
                "clipped_samples": self.total_clipped_samples,
            },
            "reference_outputs": self.reference_outputs_json(uptime_ms),
            "watchdog": {
                "pings_sent": self.heartbeat.pings_sent(),
                "pings_skipped": self.heartbeat.pings_skipped(),
                "last_progress_age_ms":
                    uptime_ms.saturating_sub(self.heartbeat.last_progress_ms()),
            },
        })
    }

    /// How many updates each real-time thread skipped because the state thread
    /// held the lock it `try_lock`s. Each skip costs one STATUS observation,
    /// never audio. Skips of the `shm_ring` and `dac_content` cells are not
    /// counted.
    fn rt_lock_skips_json(&self) -> Value {
        json!({
            "chip_ref_writes": self.chip_ref_writes_lock_skips,
            "sro_estimator": self.sro_estimator_lock_skips,
            "tts_loudness": self.tts.get().map_or(0, |(_, m)| m.loudness.publish_skips()),
        })
    }

    fn content_source(&self) -> &'static str {
        if self.dac_content_lane.is_some() {
            "dac_content_ring"
        } else {
            "shm_ring"
        }
    }

    fn content_json(&self) -> Value {
        let mut content = json!({
            "source": self.content_source(),
            "format": CONTENT_FORMAT.as_str(),
            "period_frames": self.content_period_frames,
            // Period-sized: outputd opens no content PCM. The ring's true
            // capacity is `content.ring`.
            "buffer_frames": self.content_buffer_frames,
            "frames_read": self.content_frames_read,
            "empty_periods": self.content_empty_period_count,
            "consecutive_empty_periods": self.content_consecutive_empty_periods,
            "deaf": self.content_deaf,
            "partial_periods": self.content_partial_period_count,
            "eagain_count": self.content_eagain_count,
        });
        if self.shm_ring_path.is_some() {
            let ring = self.shm_ring.read();
            content["ring"] = json!({
                "slots": ring.n_slots,
                "slot_frames": ring.slot_frames,
                "capacity_frames": u64::from(ring.n_slots) * u64::from(ring.slot_frames),
            });
        }
        content
    }

    fn shm_ring_json(&self) -> Value {
        let Some(path) = &self.shm_ring_path else {
            return json!({ "enabled": false });
        };
        let ring = self.shm_ring.read();
        // One cell, so format and channels always come from the same source.
        let (format, channels) = self
            .shm_ring_wire
            .get()
            .copied()
            .unwrap_or((CONTENT_FORMAT.as_str(), self.declared_content_channels));
        json!({
            "enabled": true,
            "path": path,
            "attached": ring.attached,
            "slots": ring.n_slots,
            "slot_frames": ring.slot_frames,
            "format": format,
            "channels": channels,
            "occupancy": ring.occupancy,
            "frames_read": ring.frames_read,
            "startup_empty_reads": ring.startup_empty_reads,
            "empty_reads": ring.empty_reads,
            "epoch_resets": ring.epoch_resets,
            "reader_resyncs": ring.reader_resyncs,
            "writer_alive": ring.writer_alive,
            "writer_pid": ring.writer_pid,
            // `u64::MAX`, "never heartbeated", is past JavaScript's safe integers.
            "writer_heartbeat_age_ms": unpack_optional_u64(ring.writer_heartbeat_age_ms),
        })
    }

    fn dac_content_json(&self) -> Value {
        let Some(ring) = &self.dac_content_lane else {
            return json!({ "enabled": false });
        };
        let metrics = self.dac_content.read();
        json!({
            "enabled": true,
            "transport": "ring",
            "ring": ring,
            "channel": self.dac_content_channel,
            "trim_db": round_to(self.dac_content_trim_db().into(), 1),
            "serving_fifo": metrics.serving_fifo,
            "fifo_periods": metrics.fifo_periods,
        })
    }

    fn tts_json(&self) -> Value {
        let Some((socket, metrics)) = self.tts.get() else {
            return json!({ "enabled": false });
        };
        let counters = &metrics.counters;
        json!({
            "enabled": true,
            "socket": socket,
            "pending_frames": *metrics.pending_frames,
            "budget_frames": metrics.max_pending_frames,
            "requests": *metrics.requests,
            "dropped_audio_frames": counters.dropped_audio_frames(),
            "dropped_commands": counters.dropped_commands(),
            "connections_rejected": counters.connections_rejected(),
            "tts_clients": counters.tts_clients(),
            "frame_timeouts": counters.frame_timeouts(),
            "protocol_errors": counters.protocol_errors(),
            "flush_requests": *metrics.flush_requests,
            "flushed_frames": *metrics.flushed_frames,
            "assistant_loudness": render_assistant_loudness(&metrics.loudness.read()),
        })
    }

    fn dac_json(&self, uptime_ms: u64) -> Value {
        let sample_rate = self.sample_rate.load(Ordering::Relaxed);
        let delay_frames =
            unpack_optional_u64(self.dac_snd_pcm_delay_frames.load(Ordering::Relaxed));
        let xrun_count = self.dac_xrun_count.load(Ordering::Relaxed);
        json!({
            "pcm": DAC_PCM,
            // The declaration, until outputd opens an edge of its own: this
            // socket binds before the sink opens.
            "format": self
                .negotiated_dac_format
                .get()
                .copied()
                .unwrap_or(&self.declared_dac_format),
            "channels": self
                .negotiated_dac_channels
                .get()
                .map_or(self.declared_content_channels, |channels| u64::from(*channels)),
            "sample_rate": sample_rate,
            "period_frames": self.dac_period_frames,
            "buffer_frames": self.dac_buffer_frames,
            "frames_written": self.dac_frames_written,
            "snd_pcm_delay_frames": delay_frames,
            "snd_pcm_delay_ms": frames_to_ms_opt(delay_frames, sample_rate),
            "snd_pcm_delay_sample_age_ms":
                event_age_ms(uptime_ms, self.dac_snd_pcm_delay_sample_ms.load(Ordering::Relaxed)),
            "xrun_count": xrun_count,
            "last_xrun_age_ms":
                event_age_ms(uptime_ms, self.last_dac_xrun_ms.load(Ordering::Relaxed)),
            "xrun_rate_per_hour": round_to(rate_per_hour(xrun_count, uptime_ms), 3),
        })
    }

    fn chip_ref_writer_json(&self, uptime_ms: u64) -> Value {
        let sample_rate = self.chip_ref_sample_rate.load(Ordering::Relaxed);
        let delay_frames =
            unpack_optional_u64(self.chip_ref_snd_pcm_delay_frames.load(Ordering::Relaxed));
        let last_written = unpack_optional_u64(
            self.chip_ref_last_written_reference_sequence
                .load(Ordering::Relaxed),
        );
        let reference_sequence = self.reference_sequence.load(Ordering::Relaxed);
        let desired = self.chip_ref_pcm.is_some();
        let active = self.chip_ref_writer_active.load(Ordering::Relaxed);
        let open_errors = self.chip_ref_open_error_count.load(Ordering::Relaxed);
        let write_errors = self.chip_ref_write_error_count.load(Ordering::Relaxed);
        let status = if !desired {
            "disabled"
        } else if active {
            "active"
        } else if self.chip_ref_terminal_failure.load(Ordering::Relaxed) {
            "failed"
        } else if open_errors > 0 || write_errors > 0 {
            "degraded"
        } else {
            "connecting"
        };
        // Reserve before the lock: the writer skips an observation for as long
        // as it is held.
        let mut recent_writes = Vec::new();
        if desired {
            recent_writes.reserve(CHIP_REF_RECENT_WRITES);
            if let Ok(ring) = self.chip_ref_writes.lock() {
                ring.copy_into(&mut recent_writes);
            }
        }
        // Oldest first. Ages are relative to THIS snapshot, so the reader can
        // place every observation on its own clock from one read.
        let recent_writes: Vec<Value> = recent_writes
            .iter()
            .map(|write| {
                json!({
                    "frames_written": write.frames_written,
                    "snd_pcm_delay_frames": write.delay_frames,
                    "reference_sequence": unpack_optional_u64(write.reference_sequence),
                    "age_ms": uptime_ms.saturating_sub(write.uptime_ms),
                })
            })
            .collect();
        json!({
            "desired": desired,
            // AEC policy readers take `enabled` as the live writer verdict, not
            // as "a PCM name was configured".
            "enabled": active,
            "active": active,
            "status": status,
            "open_error_count": open_errors,
            "retry_count": self.chip_ref_retry_count,
            "queue_depth_periods": self.chip_ref_queue_depth_periods,
            "queued_frames": self.chip_ref_queued_frames,
            "frames_written": self.chip_ref_frames_written,
            "snd_pcm_delay_frames": delay_frames,
            "snd_pcm_delay_ms": frames_to_ms_opt(delay_frames, sample_rate),
            "snd_pcm_delay_sample_age_ms": event_age_ms(
                uptime_ms,
                self.chip_ref_snd_pcm_delay_sample_ms.load(Ordering::Relaxed),
            ),
            "write_underrun_count": self.chip_ref_write_underrun_count,
            "write_xrun_count": self.chip_ref_write_xrun_count,
            "write_recovery_count": self.chip_ref_write_recovery_count,
            "write_error_count": write_errors,
            "dropped_periods_due_to_full_queue": self.chip_ref_dropped_full_periods,
            "dropped_periods_due_to_disconnected_writer":
                self.chip_ref_dropped_disconnected_periods,
            "dropped_periods_while_unavailable": self.chip_ref_dropped_unavailable_periods,
            "last_write_age_ms":
                event_age_ms(uptime_ms, self.chip_ref_last_write_ms.load(Ordering::Relaxed)),
            "last_enqueued_reference_sequence": unpack_optional_u64(
                self.chip_ref_last_enqueued_reference_sequence.load(Ordering::Relaxed),
            ),
            "last_written_reference_sequence": last_written,
            "reference_sequence_lag":
                last_written.map(|written| reference_sequence.saturating_sub(written)),
            "recent_writes_capacity": CHIP_REF_RECENT_WRITES,
            "recent_writes": recent_writes,
        })
    }

    fn reference_outputs_json(&self, uptime_ms: u64) -> Value {
        json!({
            "speaker_reference_source": "outputd_final_electrical",
            "chip_ref_transform": "stereo_mean_boxcar_decimate_dual_mono_v1",
            "speaker_reference_is_fallback": false,
            "speaker_reference_active": self.chip_ref_writer_active.load(Ordering::Relaxed)
                || self.reference_udp_active.load(Ordering::Relaxed),
            "speaker_reference_sample_rate": self.sample_rate,
            "speaker_reference_channels": jasper_pcm::CHANNELS,
            "chip_ref_pcm": self.chip_ref_pcm,
            "chip_ref_sample_rate": self.chip_ref_sample_rate,
            "chip_ref_period_frames": self.chip_ref_period_frames,
            "chip_ref_buffer_frames": self.chip_ref_buffer_frames,
            "chip_ref_writer": self.chip_ref_writer_json(uptime_ms),
            "udp_target": self.reference_udp_target,
            "udp_active": self.reference_udp_active,
            "udp_error_count": self.reference_udp_error_count,
            "udp_dropped_count": self.reference_udp_dropped_count,
            "aec_clock": self.aec_clock_json(),
        })
    }

    /// Passive chip-AEC clock drift: observe-only, no audio path reads it.
    fn aec_clock_json(&self) -> Value {
        // Copy out under the lock and build the text after it: the chip-ref
        // writer skips a sample for as long as it is held.
        let (sro_ppm, status, verdict, poisoned) = match self.sro_estimator.lock() {
            Ok(est) => (est.sro_ppm(), est.status(), est.verdict(), false),
            Err(_) => (None, SroStatus::Untrusted, AecClockVerdict::Fallback, true),
        };
        let verdict_reason = if poisoned {
            "sro estimator lock poisoned".to_string()
        } else {
            verdict_reason_for(status, sro_ppm)
        };
        let sample_rate = self.sample_rate.load(Ordering::Relaxed);
        let dac_delay_frames =
            unpack_optional_u64(self.dac_snd_pcm_delay_frames.load(Ordering::Relaxed));
        json!({
            "chip_ref_sro_ppm": sro_ppm.map(|ppm| round_to(ppm, 3)),
            "sro_estimator_status": status.as_str(),
            "verdict": verdict.as_str(),
            "verdict_reason": verdict_reason,
            "latency": {
                "dac_presentation_ms": frames_to_ms_opt(dac_delay_frames, sample_rate),
                "playback_queue_ms": frames_to_ms_opt(
                    Some(self.dac_buffer_frames.load(Ordering::Relaxed)),
                    sample_rate,
                ),
                "chip_ref_queue_ms": frames_to_ms_opt(
                    Some(self.chip_ref_queued_frames.load(Ordering::Relaxed)),
                    self.chip_ref_sample_rate.load(Ordering::Relaxed),
                ),
            },
        })
    }
}
