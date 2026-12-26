// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

//! The JTS assistant/TTS protocol and shared playout policy.
//!
//! Newline-framed text commands with binary AUDIO32 payloads, spoken by `jasper-voice`
//! (client) to whichever daemon owns assistant playout: `jasper-fanin` on a solo
//! speaker, `jasper-outputd` on the leader of a passive pair.
//!
//! The crate also owns the K-weighted loudness policy ([`loudness`]), the on-disk
//! learned assistant reference ([`assistant_reference`]), the [`flush`] transport and
//! the assistant [`mixer`] that both daemons run.

use std::fs;
use std::io::{self, BufRead, BufReader, Read};
use std::iter::Peekable;
use std::os::unix::net::{UnixListener, UnixStream};
use std::path::Path;
use std::str::Split;
use std::sync::atomic::{AtomicU64, AtomicUsize, Ordering};
use std::sync::mpsc::{SyncSender, TrySendError};
use std::sync::Arc;
use std::time::Duration;

use jasper_daemon::spawn_helper;
use jasper_pcm::CHANNELS;
use serde::Serialize;

use crate::flush::{queue_flush, QueuedFlush};
use crate::metrics::{add, TtsMetrics};

pub mod assistant_reference;
pub mod flush;
pub mod loudness;
pub mod metrics;
pub mod mixer;
mod playout;
mod program_duck;

/// Payload cap: ~5.5 s of stereo S32 at 48 kHz. A malformed length header cannot OOM
/// the daemon.
pub const MAX_AUDIO_BYTES: usize = 2 * 1024 * 1024;

/// Cap for one newline-delimited command header (production commands are well under 1
/// KiB), so a client cannot grow the parser buffer without bound.
pub const MAX_COMMAND_LINE_BYTES: usize = 8 * 1024;

/// Program-lane attenuation (dB) while assistant audio plays: the voice duck
/// depth, read by whichever daemon mixes the assistant.
pub fn program_duck_db_from_env() -> anyhow::Result<f32> {
    let duck_db = jasper_env::env_f32("JASPER_DUCK_DB", -25.0)?;
    if duck_db > 0.0 {
        anyhow::bail!(
            "JASPER_DUCK_DB={duck_db} must be <= 0 (a duck attenuates; positive gain on the \
             program is never allowed)"
        );
    }
    Ok(duck_db)
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum SegmentKind {
    Assistant,
    Cue,
    Chirp,
}

impl SegmentKind {
    pub fn as_str(self) -> &'static str {
        match self {
            SegmentKind::Assistant => "assistant",
            SegmentKind::Cue => "cue",
            SegmentKind::Chirp => "chirp",
        }
    }

    pub fn from_protocol(value: &str) -> Option<Self> {
        match value {
            "assistant" => Some(SegmentKind::Assistant),
            "cue" => Some(SegmentKind::Cue),
            "chirp" => Some(SegmentKind::Chirp),
            _ => None,
        }
    }
}

#[derive(Debug, Clone, PartialEq)]
pub struct AssistantProfile {
    pub provider: String,
    pub model: String,
    pub voice: String,
    pub source_lufs: Option<f32>,
    pub source_peak_dbfs: Option<f32>,
    pub confidence: f32,
}

/// Absolute speaker-volume facts supplied by the canonical volume owner.
///
/// ``canonical_db`` tracks user intent. ``downstream_db`` is the attenuation applied
/// after the TTS mixer (CamillaDSP). Both are absolute, so an update is idempotent and
/// the mixer can compensate across source handoffs.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct VolumeContext {
    pub canonical_db: f32,
    pub downstream_db: f32,
    /// Product loudness envelope for speech when no music reference exists.
    pub tts_envelope_lufs: f32,
    pub muted: bool,
    /// CLOCK_BOOTTIME nanoseconds from the publisher's current boot.
    pub stamp_boot_ns: u64,
}

pub const MIN_ASSISTANT_PROFILE_DB: f32 = -120.0;
pub const MAX_ASSISTANT_PROFILE_DB: f32 = 0.0;

pub fn assistant_profile_db_in_range(value: f32) -> bool {
    value.is_finite() && (MIN_ASSISTANT_PROFILE_DB..=MAX_ASSISTANT_PROFILE_DB).contains(&value)
}

pub fn assistant_profile_confidence_in_range(value: f32) -> bool {
    value.is_finite() && (0.0..=1.0).contains(&value)
}

#[derive(Debug, Clone, PartialEq)]
pub enum TtsCommand {
    PrepareAssistant {
        provider: String,
        model: String,
        voice: String,
        tts_envelope_lufs: f32,
        volume_context: Option<VolumeContext>,
    },
    VolumeContext(VolumeContext),
    ContentMeterPause,
    ContentMeterResume,
    ProgramDuckOn,
    ProgramDuckOff,
    SegmentStart {
        kind: SegmentKind,
        provider_item_id: Option<String>,
        profile: Option<AssistantProfile>,
    },
    /// `AUDIO32 <bytes>` — interleaved stereo S32LE, full scale ±2^31.
    AudioWide(Vec<i32>),
    SegmentEnd,
    FlushSync,
    Close,
}

impl TtsCommand {
    pub fn is_audio(&self) -> bool {
        matches!(self, TtsCommand::AudioWide(_))
    }

    /// Commands that return the mixer to its rest state, or replace a fact with a newer
    /// one. The mixer takes them after a flush also: a barge-in must never leave the
    /// program ducked or the content meter paused.
    pub fn restores_state(&self) -> bool {
        matches!(
            self,
            TtsCommand::ProgramDuckOff
                | TtsCommand::ContentMeterResume
                | TtsCommand::VolumeContext(_)
        )
    }

    pub fn audio_frames(&self) -> u64 {
        let samples = match self {
            TtsCommand::AudioWide(samples) => samples.len(),
            _ => return 0,
        };
        (samples / (CHANNELS as usize)) as u64
    }
}

pub fn command_name(command: &TtsCommand) -> &'static str {
    match command {
        TtsCommand::PrepareAssistant { .. } => "prepare_assistant",
        TtsCommand::VolumeContext(_) => "volume_context",
        TtsCommand::ContentMeterPause => "content_meter_pause",
        TtsCommand::ContentMeterResume => "content_meter_resume",
        TtsCommand::ProgramDuckOn => "program_duck_on",
        TtsCommand::ProgramDuckOff => "program_duck_off",
        TtsCommand::SegmentStart { .. } => "segment_start",
        TtsCommand::AudioWide(_) => "audio32",
        TtsCommand::SegmentEnd => "segment_end",
        TtsCommand::FlushSync => "flush_sync",
        TtsCommand::Close => "close",
    }
}

pub fn read_command<R: BufRead>(reader: &mut R) -> io::Result<Option<TtsCommand>> {
    let mut line = String::new();
    let n = {
        let mut bounded = reader.take((MAX_COMMAND_LINE_BYTES + 1) as u64);
        bounded.read_line(&mut line)?
    };
    if n == 0 {
        return Ok(None);
    }
    if n > MAX_COMMAND_LINE_BYTES {
        return Err(invalid("TTS command line exceeds maximum length"));
    }
    let line = line.trim_end_matches(['\r', '\n']);
    let (verb, arguments) = match line.split_once(' ') {
        Some((verb, arguments)) => (verb, Some(arguments)),
        None => (line, None),
    };
    let fields = &mut arguments.unwrap_or_default().split(' ').peekable();
    let command = match (verb, arguments) {
        ("FLUSH_SYNC", None) => TtsCommand::FlushSync,
        ("PROGRAM_DUCK_ON", None) => TtsCommand::ProgramDuckOn,
        ("PROGRAM_DUCK_OFF", None) => TtsCommand::ProgramDuckOff,
        ("SEGMENT_END", None) => TtsCommand::SegmentEnd,
        ("CLOSE", None) => TtsCommand::Close,
        ("CONTENT_METER_PAUSE", None) => TtsCommand::ContentMeterPause,
        ("CONTENT_METER_RESUME", None) => TtsCommand::ContentMeterResume,
        ("AUDIO32", Some(length)) => TtsCommand::AudioWide(read_audio_payload(reader, length)?),
        ("VOLUME_CONTEXT", Some(_)) => {
            TtsCommand::VolumeContext(parse_volume_context(fields, verb)?)
        }
        ("SEGMENT_START", Some(_)) => parse_segment_start(fields, verb)?,
        ("PREPARE_ASSISTANT", Some(_)) => parse_prepare_assistant(fields, verb)?,
        _ => return Err(invalid(format!("unknown TTS command: {line}"))),
    };
    Ok(Some(command))
}

/// How long a client may take to finish a command it has ALREADY started
/// writing — a stall bound, not a latency target. See ADR-0254.
pub const TTS_FRAME_DEADLINE: Duration = Duration::from_secs(30);

/// Concurrent client connections a TTS server retains; sixteen reader
/// threads reserve 8 MiB of stack. See ADR-0254.
pub const TTS_MAX_CLIENTS: usize = 16;

/// Read one command, bounding only the time spent MID-FRAME.
///
/// An IDLE connection must never be dropped: the voice daemon holds one connection for
/// its whole process lifetime and idles for hours between turns. So this blocks with no
/// timeout until the first byte of the next command, arms `deadline` over the rest of
/// that command, then disarms it.
///
/// A mid-frame stall surfaces as an error for which [`is_frame_timeout`] is true.
pub fn read_command_deadlined(
    reader: &mut BufReader<UnixStream>,
    deadline: Duration,
) -> io::Result<Option<TtsCommand>> {
    if reader.fill_buf()?.is_empty() {
        return Ok(None);
    }
    reader.get_ref().set_read_timeout(Some(deadline))?;
    let command = read_command(reader);
    // Disarm on every path: a still-armed deadline would read the idle wait as a stall.
    // Best-effort, because a failing disarm must not discard a whole command nor
    // replace the timeout error `is_frame_timeout` has to recognise.
    let _ = reader.get_ref().set_read_timeout(None);
    command
}

/// Unix reports a socket read timeout as `EAGAIN`, which maps to `WouldBlock`; other
/// platforms report `TimedOut`.
pub fn is_frame_timeout(err: &io::Error) -> bool {
    matches!(
        err.kind(),
        io::ErrorKind::WouldBlock | io::ErrorKind::TimedOut
    )
}

/// Bounded pool of per-connection server slots. An accept loop takes a slot BEFORE it
/// spawns the reader thread and moves it into that thread, so retained threads cannot
/// exceed the capacity.
#[derive(Clone, Debug)]
pub struct TtsClientSlots {
    in_use: Arc<AtomicUsize>,
    rejected: Arc<AtomicU64>,
    capacity: usize,
}

impl Default for TtsClientSlots {
    fn default() -> Self {
        Self::new(TTS_MAX_CLIENTS)
    }
}

impl TtsClientSlots {
    pub fn new(capacity: usize) -> Self {
        Self {
            in_use: Arc::new(AtomicUsize::new(0)),
            rejected: Arc::new(AtomicU64::new(0)),
            capacity,
        }
    }

    /// A slot, or `Err` carrying this pool's refusal count INCLUDING this one.
    pub fn try_acquire(&self) -> Result<TtsClientSlot, u64> {
        let capacity = self.capacity;
        match self
            .in_use
            .fetch_update(Ordering::Relaxed, Ordering::Relaxed, |in_use| {
                (in_use < capacity).then_some(in_use + 1)
            }) {
            Ok(_) => Ok(TtsClientSlot {
                in_use: Arc::clone(&self.in_use),
            }),
            Err(_) => Err(self.rejected.fetch_add(1, Ordering::Relaxed) + 1),
        }
    }

    pub fn in_use(&self) -> usize {
        self.in_use.load(Ordering::Relaxed)
    }

    pub fn rejected(&self) -> u64 {
        self.rejected.load(Ordering::Relaxed)
    }
}

#[derive(Debug)]
pub struct TtsClientSlot {
    in_use: Arc<AtomicUsize>,
}

impl Drop for TtsClientSlot {
    fn drop(&mut self) {
        self.in_use.fetch_sub(1, Ordering::Relaxed);
    }
}

/// Bind `path` and serve TTS clients on it, returning once it is listening. Each
/// admitted connection runs `handle` on its own thread, which holds that connection's
/// slot until it returns. `daemon` (`fanin` / `outputd`) names the owner in thread
/// names, error contexts and `event=` lines.
pub fn serve<H>(
    daemon: &'static str,
    path: &Path,
    slots: TtsClientSlots,
    handle: H,
) -> io::Result<()>
where
    H: Fn(UnixStream) + Clone + Send + 'static,
{
    let context = |e: &io::Error, what: String| io::Error::new(e.kind(), format!("{what}: {e}"));
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent).map_err(|e| {
            context(
                &e,
                format!("creating {daemon} TTS socket parent {}", parent.display()),
            )
        })?;
    }
    let _ = fs::remove_file(path);
    let listener = UnixListener::bind(path).map_err(|e| {
        context(
            &e,
            format!("binding {daemon} TTS socket {}", path.display()),
        )
    })?;
    spawn_helper(format!("{daemon}-tts-ipc"), move || {
        for stream in listener.incoming() {
            let stream = match stream {
                Ok(stream) => stream,
                Err(e) => {
                    log::warn!("event={daemon}.tts_socket.accept_failed detail={e}");
                    continue;
                }
            };
            // A socket that refuses the option is still worth serving. See ADR-0254.
            let _ = stream.set_write_timeout(Some(TTS_FRAME_DEADLINE));
            let slot = match slots.try_acquire() {
                Ok(slot) => slot,
                // Journal the first refusal and every 100th; STATUS counts them all.
                Err(count) if count == 1 || count % 100 == 0 => {
                    log::warn!(
                        "event={daemon}.tts_socket.connection_rejected \
                             max_clients={TTS_MAX_CLIENTS} count={count}"
                    );
                    continue;
                }
                Err(_) => continue,
            };
            let handle = handle.clone();
            let spawned = spawn_helper(format!("{daemon}-tts-client"), move || {
                let _slot = slot;
                handle(stream);
            });
            if let Err(e) = spawned {
                log::warn!("event={daemon}.tts_socket.spawn_failed detail={e}");
            }
        }
    })
    .map_err(|e| context(&e, format!("spawning {daemon} TTS IPC accept thread")))?;
    Ok(())
}

/// One command a reader thread took off the wire, stamped with the flush epoch current
/// when it was read, so a consumer can discard what a later flush superseded.
#[derive(Debug)]
pub struct QueuedTtsCommand {
    pub epoch: u64,
    pub command: TtsCommand,
}

/// What a reader thread hands its commands to.
#[derive(Clone)]
pub struct TtsCommandSink {
    pub daemon: &'static str,
    pub tx: SyncSender<QueuedTtsCommand>,
    pub flush_tx: SyncSender<QueuedFlush>,
    pub epoch: Arc<AtomicU64>,
    pub metrics: Arc<TtsMetrics>,
}

/// Read one admitted client until it closes, stalls mid-frame, breaks the protocol, or
/// loses its consumer.
pub fn serve_client(sink: &TtsCommandSink, stream: UnixStream, frame_deadline: Duration) {
    let daemon = sink.daemon;
    let mut reader = BufReader::new(stream);
    loop {
        match read_command_deadlined(&mut reader, frame_deadline) {
            Ok(Some(TtsCommand::Close)) | Ok(None) => return,
            Ok(Some(TtsCommand::FlushSync)) => {
                if !queue_flush(&mut reader, &sink.flush_tx, &sink.epoch) {
                    return;
                }
            }
            Ok(Some(command)) => {
                let queued = QueuedTtsCommand {
                    epoch: sink.epoch.load(Ordering::SeqCst),
                    command,
                };
                if !try_enqueue_command(daemon, &sink.tx, queued, &sink.metrics) {
                    return;
                }
            }
            Err(e) if is_frame_timeout(&e) => {
                add(&sink.metrics.frame_timeouts, 1);
                log::warn!(
                    "event={daemon}.tts_socket.frame_timeout deadline_s={}",
                    frame_deadline.as_secs()
                );
                return;
            }
            Err(e) => {
                add(&sink.metrics.protocol_errors, 1);
                log::warn!("event={daemon}.tts_socket.protocol_error detail={e}");
                return;
            }
        }
    }
}

/// Hand one command to a daemon's playout queue. False only when the consumer is gone.
///
/// AUDIO32 that finds the queue full is DROPPED and counted: late speech is worse than
/// lost speech, and a reader thread parked on a send cannot read the `FLUSH_SYNC` that
/// ends the turn. Every other verb waits: losing a `SEGMENT_END` or a
/// `PROGRAM_DUCK_OFF` corrupts consumer state that no later command repairs. See
/// ADR-0254.
pub fn try_enqueue_command(
    daemon: &str,
    tx: &SyncSender<QueuedTtsCommand>,
    queued: QueuedTtsCommand,
    metrics: &TtsMetrics,
) -> bool {
    if !queued.command.is_audio() {
        return enqueue_reliable_command(daemon, tx, queued);
    }
    match tx.try_send(queued) {
        Ok(()) => true,
        Err(TrySendError::Full(queued)) => {
            let frames = queued.command.audio_frames();
            metrics.mark_dropped_audio(frames);
            log::warn!(
                "event={daemon}.tts_command_dropped reason=queue_full command=audio \
                 epoch={} frames={frames}",
                queued.epoch
            );
            true
        }
        Err(TrySendError::Disconnected(_)) => false,
    }
}

/// Wait for room, journaling the squeeze before the turn stalls on it.
fn enqueue_reliable_command(
    daemon: &str,
    tx: &SyncSender<QueuedTtsCommand>,
    queued: QueuedTtsCommand,
) -> bool {
    match tx.try_send(queued) {
        Ok(()) => true,
        Err(TrySendError::Full(queued)) => {
            log::warn!(
                "event={daemon}.tts_command_backpressure reason=queue_full command={} epoch={}",
                command_name(&queued.command),
                queued.epoch
            );
            tx.send(queued).is_ok()
        }
        Err(TrySendError::Disconnected(_)) => false,
    }
}

fn invalid(message: impl Into<String>) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, message.into())
}

fn read_audio_payload<R: BufRead>(reader: &mut R, raw_len: &str) -> io::Result<Vec<i32>> {
    const SAMPLE_BYTES: usize = size_of::<i32>();
    let byte_len = raw_len
        .parse::<usize>()
        .map_err(|_| invalid("invalid AUDIO32 length"))?;
    if byte_len > MAX_AUDIO_BYTES {
        return Err(invalid("AUDIO32 byte length exceeds max chunk size"));
    }
    if byte_len % (CHANNELS as usize * SAMPLE_BYTES) != 0 {
        return Err(invalid(
            "AUDIO32 byte length must contain whole stereo frames",
        ));
    }
    let mut bytes = vec![0u8; byte_len];
    reader.read_exact(&mut bytes)?;
    Ok(bytes
        .chunks_exact(SAMPLE_BYTES)
        .map(|chunk| i32::from_le_bytes([chunk[0], chunk[1], chunk[2], chunk[3]]))
        .collect())
}

/// What follows the verb on a command line, split at each space.
type Fields<'a> = Peekable<Split<'a, char>>;

fn parse_segment_start(fields: &mut Fields, verb: &str) -> io::Result<TtsCommand> {
    let kind = SegmentKind::from_protocol(next(fields, verb, "kind")?)
        .ok_or_else(|| invalid(format!("invalid {verb} kind")))?;
    let provider_item_id =
        Some(next_token(fields, verb, "provider item id")?).filter(|id| id != "-");
    let profile = if fields.peek().is_none() {
        None
    } else {
        Some(AssistantProfile {
            provider: next_token(fields, verb, "provider")?,
            model: next_token(fields, verb, "model")?,
            voice: next_token(fields, verb, "voice")?,
            source_lufs: next_profile_db(fields, verb, "source_lufs")?,
            source_peak_dbfs: next_profile_db(fields, verb, "source_peak_dbfs")?,
            confidence: next_confidence(fields, verb)?,
        })
    };
    expect_end(fields, verb)?;
    Ok(TtsCommand::SegmentStart {
        kind,
        provider_item_id,
        profile,
    })
}

fn parse_prepare_assistant(fields: &mut Fields, verb: &str) -> io::Result<TtsCommand> {
    Ok(TtsCommand::PrepareAssistant {
        provider: next_token(fields, verb, "provider")?,
        model: next_token(fields, verb, "model")?,
        voice: next_token(fields, verb, "voice")?,
        tts_envelope_lufs: next_f32(fields, verb, "silence target")?,
        volume_context: if fields.peek().is_none() {
            None
        } else {
            Some(parse_volume_context(fields, verb)?)
        },
    })
}

fn parse_volume_context(fields: &mut Fields, verb: &str) -> io::Result<VolumeContext> {
    let context = VolumeContext {
        canonical_db: next_f32(fields, verb, "canonical dB")?,
        downstream_db: next_f32(fields, verb, "downstream dB")?,
        tts_envelope_lufs: next_f32(fields, verb, "context silence target")?,
        muted: match next(fields, verb, "mute")? {
            "0" => false,
            "1" => true,
            _ => return Err(invalid(format!("invalid {verb} mute; expected 0 or 1"))),
        },
        stamp_boot_ns: next(fields, verb, "context stamp")?
            .parse()
            .map_err(|_| invalid(format!("invalid {verb} context stamp")))?,
    };
    expect_end(fields, verb)?;
    Ok(context)
}

/// The next of the command's fields. The parsers name each field for the error.
fn next<'a>(fields: &mut Fields<'a>, verb: &str, name: &str) -> io::Result<&'a str> {
    fields
        .next()
        .ok_or_else(|| invalid(format!("missing {verb} {name}")))
}

fn expect_end(fields: &mut Fields, verb: &str) -> io::Result<()> {
    match fields.next() {
        None => Ok(()),
        Some(_) => Err(invalid(format!("{verb} has too many arguments"))),
    }
}

fn next_token(fields: &mut Fields, verb: &str, name: &str) -> io::Result<String> {
    let value = next(fields, verb, name)?;
    if value.is_empty() || !value.bytes().all(|b| b.is_ascii_graphic()) {
        return Err(invalid(format!("invalid {verb} {name}")));
    }
    Ok(value.to_string())
}

fn next_f32(fields: &mut Fields, verb: &str, name: &str) -> io::Result<f32> {
    finite_f32(next(fields, verb, name)?, verb, name)
}

fn finite_f32(value: &str, verb: &str, name: &str) -> io::Result<f32> {
    match value.parse::<f32>() {
        Ok(value) if value.is_finite() => Ok(value),
        Ok(_) => Err(invalid(format!("non-finite {verb} {name}"))),
        Err(_) => Err(invalid(format!("invalid {verb} {name}"))),
    }
}

/// `-` says that the profile does not know the value.
fn next_profile_db(fields: &mut Fields, verb: &str, name: &str) -> io::Result<Option<f32>> {
    let value = next(fields, verb, name)?;
    if value == "-" {
        return Ok(None);
    }
    let db = finite_f32(value, verb, name)?;
    if !assistant_profile_db_in_range(db) {
        return Err(invalid(format!(
            "{verb} {name} must be between {MIN_ASSISTANT_PROFILE_DB:.0} and {MAX_ASSISTANT_PROFILE_DB:.0}"
        )));
    }
    Ok(Some(db))
}

fn next_confidence(fields: &mut Fields, verb: &str) -> io::Result<f32> {
    let confidence = next_f32(fields, verb, "confidence")?;
    if !assistant_profile_confidence_in_range(confidence) {
        return Err(invalid(format!(
            "{verb} confidence must be between 0 and 1"
        )));
    }
    Ok(confidence)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::Value;
    use std::io::{Cursor, Write};
    use std::thread;

    fn parse_all(bytes: &[u8]) -> Vec<TtsCommand> {
        let mut reader = Cursor::new(bytes.to_vec());
        let mut out = Vec::new();
        while let Ok(Some(cmd)) = read_command(&mut reader) {
            out.push(cmd);
        }
        out
    }

    #[test]
    fn parser_round_trips_the_fanin_corpus() {
        let cmds = parse_all(
            b"AUDIO32 16\n\0\0\x01\0\0\0\x02\0\0\0\x03\0\0\0\x04\0PROGRAM_DUCK_ON\nFLUSH_SYNC\nPROGRAM_DUCK_OFF\n",
        );
        assert_eq!(
            cmds,
            vec![
                TtsCommand::AudioWide(vec![1 << 16, 2 << 16, 3 << 16, 4 << 16]),
                TtsCommand::ProgramDuckOn,
                TtsCommand::FlushSync,
                TtsCommand::ProgramDuckOff,
            ]
        );
    }

    #[test]
    fn parser_segment_start_with_and_without_profile() {
        let cmds = parse_all(
            b"SEGMENT_START assistant item-1\nSEGMENT_START cue - gemini m1 v1 -16.5 - 0.8\nSEGMENT_END\n",
        );
        assert_eq!(
            cmds,
            vec![
                TtsCommand::SegmentStart {
                    kind: SegmentKind::Assistant,
                    provider_item_id: Some("item-1".to_string()),
                    profile: None,
                },
                TtsCommand::SegmentStart {
                    kind: SegmentKind::Cue,
                    provider_item_id: None,
                    profile: Some(AssistantProfile {
                        provider: "gemini".to_string(),
                        model: "m1".to_string(),
                        voice: "v1".to_string(),
                        source_lufs: Some(-16.5),
                        source_peak_dbfs: None,
                        confidence: 0.8,
                    }),
                },
                TtsCommand::SegmentEnd,
            ]
        );
    }

    #[test]
    fn parser_accepts_stamped_volume_context_and_legacy_prepare() {
        let cmds = parse_all(
            b"VOLUME_CONTEXT -36.4 -36.4 -45.2 0 123456\nPREPARE_ASSISTANT openai m v -45.2\n",
        );
        assert_eq!(
            cmds[0],
            TtsCommand::VolumeContext(VolumeContext {
                canonical_db: -36.4,
                downstream_db: -36.4,
                tts_envelope_lufs: -45.2,
                muted: false,
                stamp_boot_ns: 123456,
            })
        );
        match &cmds[1] {
            TtsCommand::PrepareAssistant {
                tts_envelope_lufs,
                volume_context,
                ..
            } => {
                assert_eq!(*tts_envelope_lufs, -45.2);
                assert_eq!(*volume_context, None);
            }
            other => panic!("unexpected {other:?}"),
        }
    }

    #[test]
    fn parser_accepts_atomic_prepare_volume_context() {
        let mut reader = Cursor::new(
            b"PREPARE_ASSISTANT openai m v -45.2 -36.4 -36.4 -45.2 1 123456\n".to_vec(),
        );

        assert_eq!(
            read_command(&mut reader).unwrap(),
            Some(TtsCommand::PrepareAssistant {
                provider: "openai".to_string(),
                model: "m".to_string(),
                voice: "v".to_string(),
                tts_envelope_lufs: -45.2,
                volume_context: Some(VolumeContext {
                    canonical_db: -36.4,
                    downstream_db: -36.4,
                    tts_envelope_lufs: -45.2,
                    muted: true,
                    stamp_boot_ns: 123456,
                }),
            })
        );
    }

    #[test]
    fn parser_rejects_out_of_range_profile_metadata() {
        for line in [
            "SEGMENT_START assistant - gemini m1 v1 -120.1 -6.0 1.0\n",
            "SEGMENT_START assistant - gemini m1 v1 0.1 -6.0 1.0\n",
            "SEGMENT_START assistant - gemini m1 v1 -24.0 -120.1 1.0\n",
            "SEGMENT_START assistant - gemini m1 v1 -24.0 0.1 1.0\n",
            "SEGMENT_START assistant - gemini m1 v1 -24.0 -6.0 -0.1\n",
            "SEGMENT_START assistant - gemini m1 v1 -24.0 -6.0 1.1\n",
        ] {
            let mut reader = Cursor::new(line.as_bytes().to_vec());
            assert!(read_command(&mut reader).is_err(), "{line}");
        }
    }

    #[test]
    fn parser_rejects_oversized_command_lines_before_unbounded_growth() {
        let line = format!("VOLUME_CONTEXT {}\n", "1".repeat(MAX_COMMAND_LINE_BYTES));
        let mut reader = Cursor::new(line.into_bytes());
        let error = read_command(&mut reader).unwrap_err();
        assert_eq!(error.kind(), io::ErrorKind::InvalidData);
        assert!(error.to_string().contains("maximum length"), "{error}");
    }

    #[test]
    fn parser_rejects_non_finite_loudness_target() {
        for value in ["NaN", "inf", "-inf"] {
            let mut reader =
                Cursor::new(format!("PREPARE_ASSISTANT gemini m1 v1 {value}\n").into_bytes());
            let error = read_command(&mut reader).unwrap_err();
            assert_eq!(error.kind(), io::ErrorKind::InvalidData);
            assert!(error.to_string().contains("non-finite"), "{error}");
        }
    }

    #[test]
    fn parser_eof_is_clean_close() {
        let mut reader = Cursor::new(Vec::new());
        assert!(matches!(read_command(&mut reader), Ok(None)));
    }

    #[test]
    fn the_wide_audio_verb_parses_s32_samples_at_spine_scale() {
        let mut reader = Cursor::new(
            b"AUDIO32 16\n\x00\x00\x01\x00\x00\x00\x02\x00\x34\x12\x00\x00\x00\x00\x00\x80"
                .to_vec(),
        );
        let command = read_command(&mut reader).unwrap().unwrap();
        assert_eq!(
            command,
            TtsCommand::AudioWide(vec![0x0001_0000, 0x0002_0000, 0x0000_1234, i32::MIN]),
        );
        assert_eq!(command.audio_frames(), 2);
        assert_eq!(command_name(&command), "audio32");
    }

    #[test]
    fn only_audio_commands_report_frames() {
        for command in [
            TtsCommand::ProgramDuckOn,
            TtsCommand::SegmentEnd,
            TtsCommand::FlushSync,
        ] {
            assert!(!command.is_audio(), "{command:?} must not read as audio");
            assert_eq!(command.audio_frames(), 0);
        }
        assert!(TtsCommand::AudioWide(vec![1, 2]).is_audio());
    }

    #[test]
    fn the_wide_verb_rejects_oversized_partial_sample_and_partial_frame() {
        let mut reader = Cursor::new(format!("AUDIO32 {}\n", MAX_AUDIO_BYTES + 4).into_bytes());
        assert!(
            read_command(&mut reader).is_err(),
            "cap must apply to AUDIO32"
        );
        let mut reader = Cursor::new(b"AUDIO32 6\n".to_vec());
        assert!(read_command(&mut reader).is_err(), "6 bytes is 1.5 samples");
        let mut reader = Cursor::new(b"AUDIO32 4\n\x01\0\0\0".to_vec());
        assert!(
            read_command(&mut reader).is_err(),
            "one sample is half a frame"
        );
    }

    const TEST_DEADLINE: Duration = Duration::from_millis(20);

    #[test]
    fn a_mid_frame_stall_hits_the_deadline() {
        let (client, server) = UnixStream::pair().unwrap();
        let mut reader = BufReader::new(server);
        (&client).write_all(b"AUDIO32 1000\n").unwrap();

        let err = read_command_deadlined(&mut reader, TEST_DEADLINE).unwrap_err();

        assert!(is_frame_timeout(&err), "unexpected error kind: {err:?}");
        drop(client);
    }

    #[test]
    fn an_idle_connection_outlives_the_deadline() {
        let (client, server) = UnixStream::pair().unwrap();
        let mut reader = BufReader::new(server);
        let writer = thread::spawn(move || {
            thread::sleep(TEST_DEADLINE * 3);
            (&client).write_all(b"FLUSH_SYNC\n").unwrap();
            client
        });

        let command = read_command_deadlined(&mut reader, TEST_DEADLINE).unwrap();

        assert_eq!(command, Some(TtsCommand::FlushSync));
        drop(writer.join().unwrap());
    }

    #[test]
    fn the_client_ceiling_counts_refusals_and_readmits_a_released_slot() {
        let slots = TtsClientSlots::new(2);
        let first = slots.try_acquire().expect("within the ceiling");
        let second = slots.try_acquire().expect("within the ceiling");

        assert_eq!(slots.try_acquire().err(), Some(1), "third slot admitted");
        assert_eq!(slots.try_acquire().err(), Some(2), "refusals not counted");
        assert_eq!(slots.in_use(), 2, "a refusal must not consume a slot");
        assert_eq!(slots.rejected(), 2);

        drop(second);
        assert_eq!(slots.in_use(), 1);
        let third = slots.try_acquire().expect("released slot not readmitted");
        assert_eq!(slots.rejected(), 2, "an admission must not count a refusal");

        drop((first, third));
        assert_eq!(slots.in_use(), 0);
    }

    /// Drive one client through [`serve_client`]: write `payload`, go quiet, and wait
    /// for the reader thread to end.
    fn serve_client_payload(payload: &[u8]) -> Value {
        let metrics = Arc::new(TtsMetrics::new(0));
        let (tx, _rx, flush_tx, _flush_rx, epoch) = flush::channels();
        let sink = TtsCommandSink {
            daemon: "test",
            tx,
            flush_tx,
            epoch,
            metrics: Arc::clone(&metrics),
        };
        let (mut client, server) = UnixStream::pair().unwrap();
        let handle = thread::spawn(move || {
            serve_client(&sink, server, Duration::from_millis(20));
        });

        client.write_all(payload).unwrap();
        client.flush().unwrap();
        handle.join().unwrap();
        drop(client);
        metrics.status()
    }

    #[test]
    fn serve_client_counts_a_protocol_error_and_drops_the_client() {
        let status = serve_client_payload(b"NOT_A_COMMAND\n");

        assert_eq!(status["protocol_errors"], 1);
        assert_eq!(status["frame_timeouts"], 0);
    }

    #[test]
    fn serve_client_counts_a_frame_timeout_and_drops_the_client() {
        let status = serve_client_payload(b"AUDIO32 1000\n");

        assert_eq!(status["frame_timeouts"], 1);
        assert_eq!(status["protocol_errors"], 0);
    }

    #[test]
    fn serve_admits_up_to_the_ceiling_and_readmits_a_released_slot() {
        let dir = std::env::temp_dir().join(format!("jts-tts-serve-{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        let path = dir.join("tts.sock");
        let slots = TtsClientSlots::new(1);
        let (seen_tx, seen_rx) = std::sync::mpsc::channel();

        serve("test", &path, slots.clone(), move |stream| {
            // Runs until the client hangs up, so the slot stays held.
            seen_tx.send(()).unwrap();
            let mut reader = BufReader::new(stream);
            while matches!(read_command(&mut reader), Ok(Some(_))) {}
        })
        .expect("serve failed to bind");

        let first = UnixStream::connect(&path).expect("first client refused");
        seen_rx.recv_timeout(Duration::from_secs(5)).unwrap();

        let second = UnixStream::connect(&path).expect("connect past the ceiling");
        let connected = std::time::Instant::now();
        while slots.rejected() != 1 {
            assert!(
                connected.elapsed() < Duration::from_secs(5),
                "never refused"
            );
            std::hint::spin_loop();
        }
        drop(second);

        // The handler returns on EOF, and its slot returns with the thread.
        drop(first);
        let freed = std::time::Instant::now();
        while slots.in_use() != 0 {
            assert!(freed.elapsed() < Duration::from_secs(5), "slot never freed");
            std::hint::spin_loop();
        }
        let third = UnixStream::connect(&path).expect("readmission refused");
        seen_rx.recv_timeout(Duration::from_secs(5)).unwrap();

        assert_eq!(slots.rejected(), 1, "readmission counted as a refusal");
        drop(third);
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn a_full_queue_sheds_audio_and_counts_it() {
        let (tx, rx) = std::sync::mpsc::sync_channel(1);
        let metrics = TtsMetrics::new(0);

        let queue = |epoch, command| {
            try_enqueue_command("test", &tx, QueuedTtsCommand { epoch, command }, &metrics)
        };
        assert!(queue(1, TtsCommand::AudioWide(vec![0; 8])), "the only slot");
        assert!(
            queue(2, TtsCommand::AudioWide(vec![0; 12])),
            "a shed frame must not close the connection"
        );

        let status = metrics.status();
        assert_eq!(status["dropped_commands"], 1);
        assert_eq!(status["dropped_audio_frames"], 6, "12 samples / 2 channels");

        assert_eq!(rx.try_recv().unwrap().epoch, 1);
        assert!(rx.try_recv().is_err(), "the shed command was queued anyway");
    }

    #[test]
    fn a_control_verb_waits_for_room_instead_of_dropping() {
        let (tx, rx) = std::sync::mpsc::sync_channel(1);
        let metrics = Arc::new(TtsMetrics::new(0));
        tx.send(QueuedTtsCommand {
            epoch: 0,
            command: TtsCommand::AudioWide(vec![0; 8]),
        })
        .unwrap();

        let sender = {
            let metrics = Arc::clone(&metrics);
            thread::spawn(move || {
                try_enqueue_command(
                    "test",
                    &tx,
                    QueuedTtsCommand {
                        epoch: 0,
                        command: TtsCommand::ProgramDuckOff,
                    },
                    &metrics,
                )
            })
        };

        // Freeing the slot is the ONLY way the verb can arrive.
        assert!(rx
            .recv_timeout(Duration::from_secs(5))
            .unwrap()
            .command
            .is_audio());
        assert_eq!(
            rx.recv_timeout(Duration::from_secs(5)).unwrap().command,
            TtsCommand::ProgramDuckOff
        );
        assert!(sender.join().unwrap(), "a landed command reported failure");
        assert_eq!(
            metrics.status()["dropped_commands"],
            0,
            "control counted as a drop"
        );
    }
}
