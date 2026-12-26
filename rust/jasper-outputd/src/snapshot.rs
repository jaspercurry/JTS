// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

use super::{frames_to_ms, rate_per_hour, unpack_optional_u64, OutputdState};
use crate::config::{
    ContentSource, CHIP_REF_BUFFER_FRAMES, CHIP_REF_PERIOD_FRAMES, CHIP_REF_SAMPLE_RATE,
    CONTENT_FORMAT, DEFAULT_DAC_CONTENT_RING_PATH,
};
use jasper_daemon::json::{event_age_ms, round_to};
use jasper_pcm::SAMPLE_RATE;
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
        let (chip_ref_writes, sro_estimator) = self.chip_ref.lock_skips();
        json!({
            "chip_ref_writes": chip_ref_writes,
            "sro_estimator": sro_estimator,
            "tts_loudness": self.tts.get().map_or(0, |(_, m)| m.loudness.publish_skips()),
        })
    }

    fn content_source(&self) -> &'static str {
        match self.content_source {
            ContentSource::Ring(_) => "shm_ring",
            ContentSource::DacContent(_) => "dac_content_ring",
        }
    }

    fn content_json(&self) -> Value {
        let mut content = json!({
            "source": self.content_source(),
            "format": CONTENT_FORMAT.as_str(),
            "consecutive_empty_periods": self.content_consecutive_empty_periods,
            "deaf": self.content_deaf,
        });
        if matches!(self.content_source, ContentSource::Ring(_)) {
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
        let ContentSource::Ring(path) = &self.content_source else {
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
        let ContentSource::DacContent(channel) = &self.content_source else {
            return json!({ "enabled": false });
        };
        let metrics = self.dac_content.read();
        json!({
            "enabled": true,
            "transport": "ring",
            "ring": DEFAULT_DAC_CONTENT_RING_PATH,
            "channel": channel.as_str(),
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
        let delay_frames = self.dac_delay_frames();
        let xrun_count = self.dac_xrun_count.load(Ordering::Relaxed);
        json!({
            "pcm": self.dac_pcm,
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
            "sample_rate": SAMPLE_RATE,
            "period_frames": self.dac_period_frames,
            "buffer_frames": self.dac_buffer_frames,
            "frames_written": self.dac_frames_written,
            "snd_pcm_delay_frames": delay_frames,
            "snd_pcm_delay_ms": delay_frames.map(|frames| frames_to_ms(frames, SAMPLE_RATE)),
            "snd_pcm_delay_sample_age_ms":
                event_age_ms(uptime_ms, self.dac_snd_pcm_delay_sample_ms.load(Ordering::Relaxed)),
            "xrun_count": xrun_count,
            "last_xrun_age_ms":
                event_age_ms(uptime_ms, self.last_dac_xrun_ms.load(Ordering::Relaxed)),
            "xrun_rate_per_hour": round_to(rate_per_hour(xrun_count, uptime_ms), 3),
        })
    }

    fn reference_outputs_json(&self, uptime_ms: u64) -> Value {
        json!({
            "speaker_reference_source": "outputd_final_electrical",
            "chip_ref_transform": "stereo_mean_boxcar_decimate_dual_mono_v1",
            "speaker_reference_is_fallback": false,
            "speaker_reference_active": self.chip_ref.writer_active()
                || self.reference_udp_active.load(Ordering::Relaxed),
            "speaker_reference_sample_rate": SAMPLE_RATE,
            "speaker_reference_channels": jasper_pcm::CHANNELS,
            "chip_ref_pcm": self.chip_ref_pcm,
            "chip_ref_sample_rate": CHIP_REF_SAMPLE_RATE,
            "chip_ref_period_frames": CHIP_REF_PERIOD_FRAMES,
            "chip_ref_buffer_frames": CHIP_REF_BUFFER_FRAMES,
            "chip_ref_writer": self.chip_ref.writer_json(
                self.chip_ref_pcm.is_some(),
                self.reference_sequence.load(Ordering::Relaxed),
                uptime_ms,
            ),
            "udp_target": self.reference_udp_target,
            "udp_active": self.reference_udp_active,
            "udp_error_count": self.reference_udp_error_count,
            "udp_dropped_count": self.reference_udp_dropped_count,
            "aec_clock": self.chip_ref.aec_clock_json(
                self.dac_delay_frames(),
                self.dac_buffer_frames.load(Ordering::Relaxed),
            ),
        })
    }
}
