# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The shapes of the fan-in and outputd STATUS replies.

The key lists are the daemons' committed ``rust/jasper-<daemon>/status-contract.json``;
tests/platform/test_wire_contracts.py compares these types with them. A block typed
``dict[str, Any]`` is one no reader indexes by name. ``NotRequired`` marks a key the daemon
omits.

Import this only under ``TYPE_CHECKING``, so the small processes do not pay for building the
classes. No ``from __future__ import annotations`` here: it would empty
``__optional_keys__`` at runtime.
"""
from typing import Any, NotRequired, TypedDict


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


class FaninLaneClock(TypedDict):
    fill_frames: float
    # The snd-aloop control value; null while the lane is not steered.
    rate_shift: float | None


class FaninInput(TypedDict):
    catchup_events: float
    catchup_resync_frames: float
    # Only on the USB DIRECT lane (state.rs `input.direct`).
    direct: NotRequired[FaninDirect]
    frames_read: float
    label: str
    # Only on an snd-aloop lane (state.rs `input.source`).
    lane_clock: NotRequired[FaninLaneClock]
    last_xrun_age_ms: float | None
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
    # null when the sample rate is 0.
    chip_ref_queue_ms: float | None
    dac_presentation_ms: float | None
    playback_queue_ms: float | None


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
    mix: dict[str, Any]
    reference_outputs: OutputdReferenceOutputs
    rt_lock_skips: dict[str, Any]
    sched_policy: str
    shm_ring: dict[str, Any]
    sink_mode: str
    tts: dict[str, Any]
    uptime_seconds: float
    watchdog: Watchdog
