# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Synchronous STATUS transport, plus the two verdicts every reader of the
fan-in and outputd STATUS replies shares: work-loop progress and the outputd
backend. Callers own their own transport limits and failure policy."""
from __future__ import annotations

import json
import logging
import socket
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal, NotRequired, TypedDict

from jasper.platform.log_event import log_event

from . import wire


logger = logging.getLogger("jasper.platform.status_socket")

# Seconds, TOTAL deadline for connect + send + every recv. 3.0 because the
# reader used to arm 1.0 s per operation, so a boot-time caller on the
# 415 MB Pi Zero 2 W keeps the same worst-case budget it had before the
# deadline was made total.
DEFAULT_STATUS_TIMEOUT_SECONDS = 3.0
_RECV_CHUNK_BYTES = 65536
# 1 MiB: the one ceiling every local STATUS read shares (sync here, async via
# jasper.platform.uds) — far above any real reply, so growing a diagnostic
# surface can never blind a reader. A caller reading a narrower surface passes
# its own smaller `max_bytes`.
STATUS_MAX_BYTES = 1024 * 1024

FANIN_STATUS_SOCKET = "/run/jasper-fanin/control.sock"
MUX_CONTROL_SOCKET_PATH = "/run/jasper-mux/control.sock"
OUTPUTD_STATUS_SOCKET = "/run/jasper-outputd/control.sock"
VOICE_CONTROL_SOCKET_PATH = "/run/jasper/voice.sock"

# Ceilings on each owner's STATUS `watchdog.last_progress_age_ms`, in
# milliseconds — above them the transport is stale. Fan-in's is deliberately
# the LOOSER of the two: a stalled fan-in starves CamillaDSP, which empties the
# ring, so outputd latches deaf at 2 s; tripping fan-in earlier than 5 s would
# report the symptom ahead of its own cause.
FANIN_STALE_MS = 5000
OUTPUTD_STALE_MS = 3000
_STALE_MS = {"fanin": FANIN_STALE_MS, "outputd": OUTPUTD_STALE_MS}


# The STATUS replies' shapes. The key lists are the daemons' committed
# ``rust/jasper-<daemon>/status-contract.json``; tests/test_wire_contracts.py
# pins these types to them. A block typed ``dict[str, Any]`` is one no reader
# indexes by name. ``NotRequired`` marks a block the daemon omits.


class Watchdog(TypedDict):
    last_progress_age_ms: float
    pings_sent: float
    pings_skipped: float


class FaninDirect(TypedDict):
    buffer_frames: float
    card_gen_reopens: float
    device: str
    drain_avail: dict[str, Any]
    health: str
    notify_attempts: float
    notify_failures: float
    opens: float
    period_frames: float
    present: bool
    reopen_pending: bool
    reopens: float
    retries: float
    stream_starts: float
    stream_stops: float
    streaming: bool


class FaninResampler(TypedDict):
    anti_windup_count: float
    armed: bool
    clamp_count: float
    decay: dict[str, Any]
    fill_frames: float
    held_target_frames: float
    input_frames: float
    lock_count: float
    locked: bool
    output_frames: float
    overrun_frames: float
    ratio_ppm: float
    silence_frames: float
    target_fill_frames: float
    unlock_count: float


class FaninInput(TypedDict):
    catchup_events: float
    catchup_resync_frames: float
    # Only on the USB DIRECT lane (state.rs `input.direct`).
    direct: NotRequired[FaninDirect]
    frames_read: float
    label: str
    last_xrun_age_ms: float | None
    muted: bool
    pcm: str
    # Only on a lane whose resampler is armed (state.rs `input.resampler`).
    resampler: NotRequired[FaninResampler]
    rms_dbfs: float
    source: str
    xrun_count: float


class FaninRing(TypedDict):
    channels: float
    clockless_paces: float
    drop_no_reader: float
    full_waits: float
    last_stall_ms: float
    nominal_clock: bool
    occupancy: float
    path: str
    published: float
    slots: float
    stall_active: bool
    stall_log_dropped: float
    stuck_reader_drops: float


class FaninOutput(TypedDict):
    frames_written: float
    period_frames: float
    ring: FaninRing
    sample_rate: float
    transport: str


class FaninStatus(TypedDict):
    host_clock: dict[str, Any]
    input_buffer_frames: float
    inputs: list[FaninInput]
    output: FaninOutput
    sched_policy: str
    selected_input: str | None
    selection_mode: str
    tts: dict[str, Any]
    uptime_seconds: float
    watchdog: Watchdog


class OutputdAecLatency(TypedDict):
    chip_ref_queue_ms: float
    dac_presentation_ms: float | None
    playback_queue_ms: float


class OutputdAecClock(TypedDict):
    chip_ref_sro_ppm: float | None
    latency: OutputdAecLatency
    sro_estimator_status: str
    verdict: str
    verdict_reason: str


class OutputdChipRefWrite(TypedDict):
    age_ms: float
    frames_written: float
    reference_sequence: float
    snd_pcm_delay_frames: float


class OutputdChipRefWriter(TypedDict):
    active: bool
    desired: bool
    dropped_periods_due_to_disconnected_writer: float
    dropped_periods_due_to_full_queue: float
    dropped_periods_while_unavailable: float
    enabled: bool
    frames_written: float
    last_enqueued_reference_sequence: float | None
    last_write_age_ms: float | None
    last_written_reference_sequence: float | None
    open_error_count: float
    queue_depth_periods: float
    queued_frames: float
    recent_writes: list[OutputdChipRefWrite]
    recent_writes_capacity: float
    reference_sequence_lag: float | None
    retry_count: float
    snd_pcm_delay_frames: float | None
    snd_pcm_delay_ms: float | None
    snd_pcm_delay_sample_age_ms: float | None
    status: str
    write_error_count: float
    write_recovery_count: float
    write_underrun_count: float
    write_xrun_count: float


class OutputdReferenceOutputs(TypedDict):
    aec_clock: OutputdAecClock
    chip_ref_buffer_frames: float
    chip_ref_pcm: str | None
    chip_ref_period_frames: float
    chip_ref_sample_rate: float
    chip_ref_transform: str
    chip_ref_writer: OutputdChipRefWriter
    speaker_reference_active: bool
    speaker_reference_channels: float
    speaker_reference_is_fallback: bool
    speaker_reference_sample_rate: float
    speaker_reference_source: str
    udp_active: bool
    udp_dropped_count: float
    udp_error_count: float
    udp_target: str | None


class OutputdDac(TypedDict):
    buffer_frames: float
    channels: float
    format: str
    frames_written: float
    last_xrun_age_ms: float | None
    pcm: str
    period_frames: float
    sample_rate: float
    snd_pcm_delay_frames: float | None
    snd_pcm_delay_ms: float | None
    snd_pcm_delay_sample_age_ms: float | None
    xrun_count: float
    xrun_rate_per_hour: float


class OutputdDacContent(TypedDict):
    # Only `enabled` when the lane is not configured (snapshot.rs `dac_content_json`).
    channel: NotRequired[str]
    enabled: bool
    fifo_periods: NotRequired[float]
    ring: NotRequired[str]
    serving_fifo: NotRequired[bool]
    transport: NotRequired[str]
    trim_db: NotRequired[float]


class OutputdStatus(TypedDict):
    backend: str
    content: dict[str, Any]
    content_bridge: dict[str, Any]
    dac: OutputdDac
    dac_content: OutputdDacContent
    # Only when `sink_mode` is `dual_apple` (snapshot.rs `dual_apple_json`).
    dual_apple: NotRequired[dict[str, Any]]
    mix: dict[str, Any]
    reference_outputs: OutputdReferenceOutputs
    rt_lock_skips: dict[str, Any]
    sched_policy: str
    shm_ring: dict[str, Any]
    sink_mode: str
    tts: dict[str, Any]
    uptime_seconds: float
    watchdog: Watchdog


@dataclass(frozen=True)
class WorkLoopProgress:
    """A daemon's ``watchdog.last_progress_age_ms`` judged against its ceiling.

    ``unreported``: the reply has no non-negative numeric age.
    """

    state: Literal["fresh", "stale", "unreported"]
    age_ms: int | float | None
    stale_ms: int


def work_loop_progress(
    status: Mapping[str, Any], daemon: Literal["fanin", "outputd"],
) -> WorkLoopProgress:
    """Judge an already-read STATUS reply's work-loop progress age."""
    stale_ms = _STALE_MS[daemon]
    watchdog = status.get("watchdog")
    age = watchdog.get("last_progress_age_ms") if isinstance(watchdog, Mapping) else None
    if isinstance(age, bool) or not isinstance(age, (int, float)) or age < 0:
        return WorkLoopProgress("unreported", None, stale_ms)
    return WorkLoopProgress("stale" if age > stale_ms else "fresh", age, stale_ms)


@dataclass(frozen=True)
class OutputdBackend:
    """outputd's ``backend`` field: ``alsa`` is the only backend that reaches a
    DAC; ``unreported`` means the reply carries no ``backend`` at all."""

    state: Literal["alsa", "other", "unreported"]
    backend: Any


def outputd_backend(status: Mapping[str, Any]) -> OutputdBackend:
    """Judge an already-read outputd STATUS reply's backend."""
    backend = status.get("backend")
    if backend is None:
        return OutputdBackend("unreported", None)
    return OutputdBackend("alsa" if backend == "alsa" else "other", backend)


def read_status_socket(
    path: str,
    *,
    timeout: float = DEFAULT_STATUS_TIMEOUT_SECONDS,
    max_bytes: int = STATUS_MAX_BYTES,
) -> dict[str, Any]:
    """Connect to a JTS ``STATUS\\n`` control socket and return its JSON reply.

    ``timeout`` is a TOTAL deadline across connect, send and every recv, not a
    per-operation one: a daemon dribbling a byte per timeout window must not be
    able to hold a caller open indefinitely. The reply is capped at
    ``max_bytes``, and decoded lossily so a stray byte in an
    otherwise well-formed reply does not cost a caller the counters it came for.

    Raises the underlying ``OSError`` / ``TimeoutError`` on a connect/read
    failure or an over-cap reply, ``json.JSONDecodeError`` on an unparseable
    reply, and ``ValueError`` when the reply's JSON root is not an object — so
    a caller that wants to classify or surface the specific failure can.
    Callers that prefer fail-soft ``None`` should use
    :func:`read_status_socket_or_none`.
    """

    deadline = time.monotonic() + timeout

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        def arm_remaining_timeout() -> None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise socket.timeout("STATUS response deadline exceeded")
            sock.settimeout(remaining)

        arm_remaining_timeout()
        sock.connect(path)
        arm_remaining_timeout()
        sock.sendall(wire.encode(wire.STATUS))
        chunks: list[bytes] = []
        received = 0
        while True:
            arm_remaining_timeout()
            chunk = sock.recv(_RECV_CHUNK_BYTES)
            if not chunk:
                break
            received += len(chunk)
            if received > max_bytes:
                raise OSError("STATUS response exceeds byte limit")
            chunks.append(chunk)
    parsed = json.loads(b"".join(chunks).decode("utf-8", errors="replace"))
    if not isinstance(parsed, dict):
        raise ValueError(
            f"STATUS response root is {type(parsed).__name__}, not an object"
        )
    return parsed


def read_status_socket_or_none(
    path: str,
    *,
    timeout: float = DEFAULT_STATUS_TIMEOUT_SECONDS,
    max_bytes: int = STATUS_MAX_BYTES,
    event: str = "status_socket.unavailable",
) -> dict[str, Any] | None:
    """Fail-soft wrapper around :func:`read_status_socket`.

    Returns ``None`` (logging at DEBUG under ``event=``) instead of raising
    when the socket is unreachable or its reply is malformed — an unreachable
    daemon is an expected state when snapshotting route health, not an error
    that should abort the caller.
    """

    try:
        return read_status_socket(path, timeout=timeout, max_bytes=max_bytes)
    except (OSError, ValueError) as e:
        log_event(
            logger,
            event,
            source=path,
            error=str(e),
            level=logging.DEBUG,
        )
        return None


__all__ = [
    "DEFAULT_STATUS_TIMEOUT_SECONDS",
    "FANIN_STALE_MS",
    "FANIN_STATUS_SOCKET",
    "OUTPUTD_STALE_MS",
    "OutputdBackend",
    "WorkLoopProgress",
    "STATUS_MAX_BYTES",
    "MUX_CONTROL_SOCKET_PATH",
    "OUTPUTD_STATUS_SOCKET",
    "VOICE_CONTROL_SOCKET_PATH",
    "outputd_backend",
    "read_status_socket",
    "read_status_socket_or_none",
    "work_loop_progress",
]
