// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

//! FLUSH_SYNC transport; ledger accounting stays with each playout owner.

use std::io::{BufReader, Write};
use std::os::unix::net::UnixStream;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::mpsc::{self, Receiver, SyncSender};
use std::sync::Arc;
use std::time::Duration;

use serde::Serialize;

use crate::playout::frames_to_ms;
use crate::{QueuedTtsCommand, SegmentKind};
use jasper_pcm::SAMPLE_RATE;

const TTS_COMMAND_QUEUE_CAPACITY: usize = 128;
/// Two seconds of queued-but-unplayed audio, in stereo wire frames.
pub const MAX_PENDING_FRAMES: u64 = SAMPLE_RATE as u64 * 2;
const FLUSH_ACK_TIMEOUT: Duration = Duration::from_secs(2);

#[derive(Debug)]
pub struct QueuedFlush {
    pub epoch: u64,
    pub ack: Option<SyncSender<FlushSummary>>,
}

/// One flushed assistant/cue segment in the ack's `events` array.
#[derive(Debug, Clone, Serialize)]
pub struct FlushEvent {
    pub segment: u64,
    pub kind: SegmentKind,
    pub provider_item_id: Option<String>,
    pub queued_frames: u64,
    /// Frames that the mixer took off the queue, and how many of those have played.
    pub written_frames: u64,
    pub drained_frames: u64,
    /// Queued frames dropped by the flush, never heard.
    pub flushed_frames: u64,
}

/// The FLUSH_SYNC answer. The socket thread writes it as JSON, never the audio thread.
#[derive(Debug, Clone, Serialize)]
pub struct FlushSummary {
    ok: bool,
    pub requests: u64,
    pub pending_frames: u64,
    pub segments: usize,
    pub flushed_frames: u64,
    pub max_audio_played_ms: u64,
    events: Vec<FlushEvent>,
}

impl FlushSummary {
    /// `flushed_frames` is what the flush found on the audio queue and dropped.
    pub fn new(requests: u64, flushed_frames: u64, events: Vec<FlushEvent>) -> Self {
        let played = events.iter().map(|event| event.drained_frames).max();
        Self {
            ok: true,
            requests,
            pending_frames: flushed_frames,
            segments: events.len(),
            flushed_frames,
            max_audio_played_ms: frames_to_ms(played.unwrap_or(0)),
            events,
        }
    }
}

pub type TtsChannels = (
    SyncSender<QueuedTtsCommand>,
    Receiver<QueuedTtsCommand>,
    SyncSender<QueuedFlush>,
    Receiver<QueuedFlush>,
    Arc<AtomicU64>,
);

pub fn channels() -> TtsChannels {
    let (tx, rx) = mpsc::sync_channel(TTS_COMMAND_QUEUE_CAPACITY);
    let (flush_tx, flush_rx) = mpsc::sync_channel(TTS_COMMAND_QUEUE_CAPACITY);
    (tx, rx, flush_tx, flush_rx, Arc::new(AtomicU64::new(0)))
}

pub fn queue_flush(
    reader: &mut BufReader<UnixStream>,
    flush_tx: &SyncSender<QueuedFlush>,
    epoch: &AtomicU64,
) -> bool {
    let next_epoch = epoch.fetch_add(1, Ordering::SeqCst) + 1;
    let (ack_tx, ack_rx) = mpsc::sync_channel(1);
    if flush_tx
        .send(QueuedFlush {
            epoch: next_epoch,
            ack: Some(ack_tx),
        })
        .is_err()
    {
        return false;
    }
    let answer = match ack_rx.recv_timeout(FLUSH_ACK_TIMEOUT) {
        Ok(summary) => serde_json::to_string(&summary),
        Err(_) => Ok(r#"{"ok":false,"error":"flush_ack_timeout"}"#.to_string()),
    };
    answer.is_ok_and(|line| reader.get_mut().write_all((line + "\n").as_bytes()).is_ok())
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::{json, Value};
    use std::io::BufRead;
    use std::thread;

    #[test]
    fn flush_ack_preserves_keys_values_and_escaped_ids() {
        for id in [None, Some("cut-\"short\\\n雪")] {
            let summary = FlushSummary {
                ok: true,
                requests: 7,
                pending_frames: 12,
                segments: 1,
                flushed_frames: 9,
                max_audio_played_ms: 23,
                events: vec![FlushEvent {
                    segment: 4,
                    kind: SegmentKind::Assistant,
                    provider_item_id: id.map(str::to_owned),
                    queued_frames: 12,
                    written_frames: 5,
                    drained_frames: 3,
                    flushed_frames: 9,
                }],
            };
            assert_eq!(
                serde_json::to_value(&summary).unwrap(),
                json!({
                    "ok": true, "requests": 7, "pending_frames": 12, "segments": 1,
                    "flushed_frames": 9, "max_audio_played_ms": 23,
                    "events": [{"segment": 4, "kind": "assistant", "provider_item_id": id,
                        "queued_frames": 12, "written_frames": 5, "drained_frames": 3,
                        "flushed_frames": 9}],
                })
            );
        }
        assert_eq!(
            serde_json::to_value(FlushSummary::new(1, 0, vec![])).unwrap(),
            json!({
                "ok": true, "requests": 1, "pending_frames": 0, "segments": 0,
                "flushed_frames": 0, "max_audio_played_ms": 0, "events": [],
            })
        );
    }

    #[test]
    fn flush_request_bumps_epoch_before_acknowledging_on_the_socket() {
        let (_, _, flush_tx, flush_rx, epoch) = channels();
        let (server, client) = UnixStream::pair().unwrap();
        let server_epoch = Arc::clone(&epoch);
        let server = thread::spawn(move || {
            queue_flush(&mut BufReader::new(server), &flush_tx, &server_epoch)
        });
        let request = flush_rx.recv_timeout(Duration::from_secs(1)).unwrap();
        assert_eq!(request.epoch, 1);
        assert_eq!(epoch.load(Ordering::SeqCst), 1);
        request
            .ack
            .unwrap()
            .send(FlushSummary::new(1, 8, vec![]))
            .unwrap();
        let mut line = String::new();
        BufReader::new(client).read_line(&mut line).unwrap();
        assert!(server.join().unwrap());
        assert_eq!(
            serde_json::from_str::<Value>(&line).unwrap()["pending_frames"],
            8
        );
    }

    #[test]
    fn missing_ack_returns_the_same_wire_error_on_disconnect_or_timeout() {
        for disconnect in [true, false] {
            let (_, _, flush_tx, flush_rx, epoch) = channels();
            let (server, client) = UnixStream::pair().unwrap();
            let server =
                thread::spawn(move || queue_flush(&mut BufReader::new(server), &flush_tx, &epoch));
            let request = flush_rx.recv_timeout(Duration::from_secs(1)).unwrap();
            let ack = request.ack;
            let _held_ack = if disconnect {
                drop(ack);
                None
            } else {
                ack
            };
            let mut line = String::new();
            BufReader::new(client).read_line(&mut line).unwrap();
            assert!(server.join().unwrap());
            assert_eq!(line, "{\"ok\":false,\"error\":\"flush_ack_timeout\"}\n");
        }
    }
}
