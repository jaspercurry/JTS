# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""AEC bridge telemetry — the UDP leg emitters and the bridge stats file.

The reference endpoint the snapshot republishes belongs to the bridge, so it
arrives as a `StatsIdentity`, and each emitter carries the `BridgeStats` it
counts into rather than reaching for a module global.
"""
from __future__ import annotations

from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, field
import json
import logging
import math
import os
from pathlib import Path
import socket
import struct
import threading
import time
from typing import Any, Literal

from jasper.platform.atomic_io import atomic_write_text, read_json_mapping
from jasper.platform.log_event import log_event
from jasper.audio_routes.usb_mic import (
    USB_MIC_HEADER_STRUCT,
    USB_MIC_PACKET_MAGIC,
    USB_MIC_PACKET_VERSION,
)

# The bridge's own logger name: these lines reach journald beside the rest of
# jasper-aec-bridge's output, where log tooling already looks for them.
logger = logging.getLogger("jasper.aec_bridge")

# Voice consumes 1280-sample (80 ms) chunks. Aggregating four 320-sample
# capture frames into one UDP packet keeps the bridge↔voice contract symmetric
# with MicCapture's frame size and holds the packet rate at ~12.5 pps.
OUT_FRAME_SAMPLES = 1280
OUT_FRAME_BYTES = OUT_FRAME_SAMPLES * 2  # int16
BRIDGE_STATS_PATH = Path("/run/jasper/aec_bridge_stats.json")
BRIDGE_STATS_PATH_ENV = "JASPER_AEC_BRIDGE_STATS_PATH"
BRIDGE_STATS_SCHEMA_VERSION = 5
# Cadence of the bridge's RMS telemetry and the depth of the window history
# the snapshot republishes. Their product is the span jasper-doctor assesses
# for reference-path health, and the history must stay at or above doctor's
# silent-reference alarm count (5) for that verdict to be reachable.
RMS_LOG_INTERVAL_SEC = 15.0
RMS_WINDOW_HISTORY = 6
# Monotonic seconds. The writer thread rewrites the snapshot every 0.5 s, and
# keeps writing while the processing loop is wedged, so an older snapshot
# belongs to a stopped or frozen process.
BRIDGE_STATS_STALE_SEC = 5.0


def read_bridge_stats(path: Path | None = None) -> dict[str, Any] | None:
    """Read the snapshot `BridgeStats.write_snapshot` last wrote."""
    stats_path = path
    if stats_path is None:
        raw = os.environ.get(BRIDGE_STATS_PATH_ENV, "").strip()
        stats_path = Path(raw) if raw else BRIDGE_STATS_PATH
    stats = read_json_mapping(stats_path)
    if stats is None and stats_path.exists():
        log_event(logger, "aec_bridge.stats_unreadable", path=str(stats_path), level=logging.DEBUG)
    return stats


@dataclass(frozen=True)
class BridgeStatsFreshness:
    """A snapshot's ``reference_input.snapshot_monotonic_ms`` judged against now.

    ``unreadable``: no finite non-negative stamp, or one ahead of now. The
    monotonic stamp, not ``updated_epoch_sec``, because NTP steps the wall
    clock of a Pi that has no RTC.
    """

    state: Literal["fresh", "stale", "absent", "unreadable"]
    age_sec: float | None
    stale_sec: float = BRIDGE_STATS_STALE_SEC


def bridge_stats_freshness(
    stats: Mapping[str, Any] | None, now_monotonic_sec: float | None = None,
) -> BridgeStatsFreshness:
    if stats is None:
        return BridgeStatsFreshness("absent", None)
    reference_input = stats.get("reference_input")
    stamp_ms = (
        reference_input.get("snapshot_monotonic_ms")
        if isinstance(reference_input, Mapping) else None
    )
    if isinstance(stamp_ms, bool) or not isinstance(stamp_ms, (int, float)):
        return BridgeStatsFreshness("unreadable", None)
    try:
        stamp_sec = float(stamp_ms) / 1000.0
    except OverflowError:
        return BridgeStatsFreshness("unreadable", None)
    if not math.isfinite(stamp_sec) or stamp_sec < 0:
        return BridgeStatsFreshness("unreadable", None)
    now = time.monotonic() if now_monotonic_sec is None else now_monotonic_sec
    age_sec = now - stamp_sec
    if age_sec < 0:
        return BridgeStatsFreshness("unreadable", age_sec)
    return BridgeStatsFreshness(
        "stale" if age_sec > BRIDGE_STATS_STALE_SEC else "fresh", age_sec,
    )


@dataclass(frozen=True)
class StatsIdentity:
    """Static bridge values the snapshot republishes.

    `reset` overrides the reference pair once the bridge has resolved its
    live configuration.
    """

    reference_source: str
    reference_endpoint: str


class BridgeStats:
    """Low-cost monotonic counters for capture provenance.

    Counters are monotonic for the lifetime of one bridge process.
    """

    def __init__(self, identity: StatsIdentity) -> None:
        self._identity = identity
        self._lock = threading.Lock()
        self.reset()

    def reset(
        self,
        *,
        reference_source: str | None = None,
        reference_endpoint: str | None = None,
    ) -> None:
        with self._lock:
            self._started_monotonic = time.monotonic()
            self._active_capture_plan: dict[str, object] = {}
            self._reference_source = (
                self._identity.reference_source
                if reference_source is None
                else reference_source
            )
            self._reference_endpoint = (
                self._identity.reference_endpoint
                if reference_endpoint is None
                else reference_endpoint
            )
            self._rms_windows: deque[dict[str, object]] = deque(
                maxlen=RMS_WINDOW_HISTORY,
            )
            self._reference_frames_enqueued = 0
            self._reference_last_frame_monotonic: float | None = None
            self._counters: dict[str, int] = {
                "frames_processed": 0,
                "ref_starved_frames": 0,
            }
            self._grouped_counters: dict[str, dict[str, int]] = {
                "queue_drops": {
                    "mic": 0,
                    "chip": 0,
                    "raw0": 0,
                    "ref": 0,
                },
                "udp_send_drops_by_leg": {},
                "packets_sent_by_leg": {},
            }

    def record_reference_frames(self, count: int) -> None:
        """Record complete 20 ms reference frames accepted by ``ref_q``.

        Conversion alone is not receiver progress: a full bounded queue means
        the AEC loop cannot consume the new frame, so callers report only
        successful ``put_nowait`` operations here. The AEC loop's reuse of
        ``last_ref_bytes`` deliberately never reaches this method — a
        carried-forward frame must not refresh receiver health.
        """

        if count <= 0:
            return
        now = time.monotonic()
        with self._lock:
            self._reference_frames_enqueued += count
            self._reference_last_frame_monotonic = now

    def record_rms_window(
        self,
        *,
        ref: float,
        mic: float,
    ) -> None:
        """Publish one finished RMS window, the near-end evidence
        jasper-doctor's `check_aec_bridge_output_health` assesses.

        `mic` is the least-cancelled near-end level: the chip's raw mic-0
        channel when the window drained one, else the capture lane.
        """

        window: dict[str, object] = {
            "ref": round(ref),
            "mic": round(mic),
            "monotonic_ms": max(0, int(time.monotonic() * 1000)),
        }
        with self._lock:
            self._rms_windows.append(window)

    def set_active_capture_plan(
        self,
        *,
        usb_mic_source: dict[str, object] | None = None,
    ) -> None:
        with self._lock:
            self._active_capture_plan = {
                "usb_mic_source": dict(usb_mic_source or {}),
            }

    def set_usb_mic_effective_source(
        self,
        *,
        mode: str,
        leg: str,
        fallback_active: bool,
    ) -> None:
        """Publish the source actually exported, not just configured intent."""

        with self._lock:
            source = self._active_capture_plan["usb_mic_source"]
            assert isinstance(source, dict)  # set_active_capture_plan seeds it
            source["mode"] = mode
            source["leg"] = leg
            source["fallback_active"] = fallback_active

    def inc(self, key: str, amount: int = 1) -> None:
        with self._lock:
            self._counters[key] = self._counters.get(key, 0) + amount

    def inc_nested(self, group: str, key: str, amount: int = 1) -> None:
        with self._lock:
            values = self._grouped_counters[group]
            values[key] = values.get(key, 0) + amount

    def snapshot(self) -> dict[str, object]:
        with self._lock:
            counters: dict[str, object] = dict(self._counters)
            counters.update({
                group: dict(values)
                for group, values in self._grouped_counters.items()
            })
            active_capture_plan = json.loads(json.dumps(self._active_capture_plan))
            rms_windows = list(self._rms_windows)
            reference_source = self._reference_source
            reference_endpoint = self._reference_endpoint
            reference_frames_enqueued = self._reference_frames_enqueued
            reference_last_frame_monotonic = self._reference_last_frame_monotonic
            started_monotonic = self._started_monotonic
            now_monotonic = time.monotonic()
        last_frame_age_ms = (
            None
            if reference_last_frame_monotonic is None
            else max(
                0,
                int(
                    (now_monotonic - reference_last_frame_monotonic) * 1000
                ),
            )
        )
        return {
            "schema_version": BRIDGE_STATS_SCHEMA_VERSION,
            "updated_epoch_sec": time.time(),
            "counters": counters,
            "rms": {"windows": rms_windows},
            "reference_input": {
                "source": reference_source,
                "endpoint": reference_endpoint,
                "frames_enqueued": reference_frames_enqueued,
                "last_frame_age_ms": last_frame_age_ms,
                "snapshot_monotonic_ms": max(0, int(now_monotonic * 1000)),
                "process_age_ms": max(
                    0,
                    int((now_monotonic - started_monotonic) * 1000),
                ),
            },
            "active_capture_plan": active_capture_plan,
        }

    def write_snapshot(self, path: Path = BRIDGE_STATS_PATH) -> None:
        try:
            atomic_write_text(
                path, json.dumps(self.snapshot(), sort_keys=True)
            )
        except OSError as e:
            logger.debug("bridge stats snapshot write failed: %s", e)


@dataclass
class DropLogDebouncer:
    interval_sec: float = 1.0
    drops_in_window: int = 0
    last_log: float = 0.0

    def record(self, now: float) -> tuple[int, float] | None:
        return self.record_many(now, 1)

    def record_many(self, now: float, drops: int) -> tuple[int, float] | None:
        self.drops_in_window += max(0, drops)
        return self.flush(now)

    def flush(self, now: float) -> tuple[int, float] | None:
        if self.drops_in_window <= 0:
            return None
        if self.last_log and now - self.last_log < self.interval_sec:
            return None
        window_sec = now - self.last_log if self.last_log else self.interval_sec
        drops = self.drops_in_window
        self.drops_in_window = 0
        self.last_log = now
        return drops, window_sec


def _send_packet(
    *,
    stats: BridgeStats,
    sock: socket.socket,
    dest: tuple[str, int],
    packet: bytes,
    leg: str,
) -> None:
    """Send one non-blocking leg packet and preserve drop-newest stats."""

    try:
        sock.sendto(packet, dest)
        stats.inc_nested("packets_sent_by_leg", leg)
    except BlockingIOError:
        stats.inc_nested("udp_send_drops_by_leg", leg)
        logger.warning("udp %s sendto would block, dropping frame", leg)


def emit_packet(
    *,
    stats: BridgeStats,
    sock: socket.socket,
    dest: tuple[str, int],
    batch: bytearray,
    pcm: bytes,
    leg: str,
    frame_bytes: int = OUT_FRAME_BYTES,
) -> None:
    batch.extend(pcm)
    if len(batch) < frame_bytes:
        return
    _send_packet(
        stats=stats,
        sock=sock,
        dest=dest,
        packet=bytes(batch[:frame_bytes]),
        leg=leg,
    )
    del batch[:frame_bytes]


@dataclass
class LegEmitter:
    sock: socket.socket
    dest: tuple[str, int]
    batch: bytearray
    stats_key: str
    stats: BridgeStats
    frame_samples: int = OUT_FRAME_SAMPLES

    def emit(self, pcm: bytes) -> None:
        emit_packet(
            stats=self.stats,
            sock=self.sock,
            dest=self.dest,
            batch=self.batch,
            pcm=pcm,
            leg=self.stats_key,
            frame_bytes=self.frame_samples * 2,
        )

    def close(self) -> None:
        self.sock.close()


@dataclass
class TimestampedLegEmitter(LegEmitter):
    """Packetize the isolated USB-host mic leg with emit-time metadata.

    The wire header's ``t_capture_mono_ns`` is deliberately a bridge-emit
    timestamp: it measures bridge emit -> relay sink. PortAudio's input
    latency is observed separately, when the capture stream opens.
    """

    _seq: int = field(default=0, init=False, repr=False)

    def emit(self, pcm: bytes) -> None:
        frame_bytes = self.frame_samples * 2
        self.batch.extend(pcm)
        if len(self.batch) < frame_bytes:
            return
        seq = self._seq
        self._seq = (self._seq + 1) & 0xFFFFFFFF
        header = struct.pack(
            USB_MIC_HEADER_STRUCT,
            USB_MIC_PACKET_MAGIC,
            USB_MIC_PACKET_VERSION,
            0,
            seq,
            time.clock_gettime_ns(time.CLOCK_MONOTONIC),
        )
        _send_packet(
            stats=self.stats,
            sock=self.sock,
            dest=self.dest,
            packet=header + bytes(self.batch[:frame_bytes]),
            leg=self.stats_key,
        )
        del self.batch[:frame_bytes]


def add_loop_emitter(
    emitters: dict[str, LegEmitter],
    stats: BridgeStats,
    host: str,
    leg: str,
    port: int,
    *,
    frame_samples: int = OUT_FRAME_SAMPLES,
    emitter_cls: type[LegEmitter] = LegEmitter,
) -> LegEmitter:
    """Open one leg's UDP socket and register it under `leg` in `emitters`.

    Insertion order is the bridge's shutdown close order.
    """
    emitter = emitter_cls(
        sock=socket.socket(socket.AF_INET, socket.SOCK_DGRAM),
        dest=(host, port),
        batch=bytearray(),
        stats_key=leg,
        stats=stats,
        frame_samples=frame_samples,
    )
    emitter.sock.setblocking(False)
    emitters[leg] = emitter
    return emitter
