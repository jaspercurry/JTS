# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Effective speaker-volume facts published to the assistant mix owner.

``VolumeCoordinator`` owns the canonical ``listening_level`` and which
attenuator carries it. Fan-in needs one absolute snapshot to keep assistant
loudness stable across source handoffs:

* ``canonical_db`` — user intent on the calibrated dB curve;
* ``downstream_db`` — the CamillaDSP gain after fan-in;
* ``tts_envelope_lufs`` — the quiet-room speaker target at that intent;
* ``muted`` — the final silence assertion;
* ``stamp_boot_ns`` — boot-local ordering, bound to snapshot acquisition.

The message is absolute and idempotent. It names no source and carries no
measured content loudness: fan-in measures that itself.
"""
from __future__ import annotations

import asyncio
import logging
import socket
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Awaitable, Callable, Mapping

from jasper.platform.env_load import VOICE_GROUPING_ENV_FILE
from jasper.platform.log_event import log_event
from jasper.local_sources.music_sources import Source, VolumeMode, volume_mode
from jasper.platform import wire
from jasper.fanin.tts_routing import (
    FANIN_TTS_SOCKET,
    VOICE_TTS_SOCKET_ENV,
    resolve_tts_routing_snapshot,
    resolved_tts_socket_feeds_post_dsp_outputd,
    resolved_tts_socket_feeds_pre_dsp_fanin,
)
from jasper.volume.volume_curve import canonical_target_db, percent_to_db
from jasper.volume.volume_state import VolumeState

if TYPE_CHECKING:
    from jasper.volume.volume_persistence import VolumeRecord

logger = logging.getLogger("jasper.assistant_volume")


@dataclass(frozen=True)
class EffectiveVolumeContext:
    canonical_db: float
    downstream_db: float
    tts_envelope_lufs: float
    muted: bool
    # Taken with the snapshot, not at publication: a slow publication of an
    # older snapshot must stay older than a newer one.
    stamp_boot_ns: int


# Returns whether the context reached a consumer: a route whose mix stage is
# unknown is published to nothing, and the caller's telemetry must say so.
VolumeContextPublisher = Callable[[EffectiveVolumeContext], Awaitable[bool]]


def tts_envelope_lufs_for_level(level: int | float | None) -> float:
    """Map the listening level to a conservative quiet-room target: the final
    speaker loudness when fan-in has no current or recently held music
    reference. With music, fan-in targets the measured program loudness plus
    the assistant offset instead.
    """
    try:
        pct = 50.0 if level is None else float(level)
    except (TypeError, ValueError):
        pct = 50.0
    pct = max(0.0, min(100.0, pct))
    return -54.0 + (26.0 * pct / 100.0)


def volume_context_stamp_boot_ns() -> int:
    """Timestamp an update in the boot-local clock domain used by fan-in."""
    clock_id = getattr(time, "CLOCK_BOOTTIME", time.CLOCK_MONOTONIC)
    return time.clock_gettime_ns(clock_id)


def serialize_volume_context(context: EffectiveVolumeContext) -> bytes:
    return wire.encode(wire.tts_volume_context(context))


def _send_volume_context(
    socket_path: str,
    context: EffectiveVolumeContext,
    *,
    timeout: float = 0.5,
) -> None:
    payload = serialize_volume_context(context) + wire.encode(wire.TTS_CLOSE)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        sock.connect(socket_path)
        sock.sendall(payload)


def resolved_route_consumes_volume_context(
    resolved: Mapping[str, str],
) -> bool:
    """Whether the resolved TTS route interprets a published VolumeContext.

    Two do: the pre-DSP fan-in mix (solo/leader) and the confirmed post-DSP
    outputd mix (a passive member). Both get the same absolute message; the
    post-DSP consumer knows that its downstream attenuation is zero, so
    ``downstream_db`` is not mutated to 0 here. An unknown stage fails closed:
    pre-DSP compensation into the wrong stage can make a large level error.
    """
    return (
        resolved_tts_socket_feeds_pre_dsp_fanin(resolved)
        or resolved_tts_socket_feeds_post_dsp_outputd(resolved)
    )


def volume_context_publisher_for_runtime(
    env: Mapping[str, str],
    *,
    grouping_env_path: str | None = VOICE_GROUPING_ENV_FILE,
) -> VolumeContextPublisher:
    """Return a publisher that resolves the TTS route on every publish.

    The route is reconciler-owned env-file state that changes while these
    daemons run (a speaker joins or leaves a group).
    """
    process_env = dict(env)

    async def publish(context: EffectiveVolumeContext) -> bool:
        current = resolve_tts_routing_snapshot(
            process_env,
            grouping_env_path=grouping_env_path,
        )
        if not resolved_route_consumes_volume_context(current):
            return False
        await asyncio.to_thread(
            _send_volume_context,
            current.get(VOICE_TTS_SOCKET_ENV, FANIN_TTS_SOCKET),
            context,
        )
        return True

    return publish


class VolumeContextPublication:
    """The coordinator's fan-in context: the snapshot, the intent message
    published ahead of a slow actuator, and the publish-and-log around both.

    It caches no volume intent. ``lock`` is the coordinator's ``_lock``,
    without the file lease. ``cached`` is its in-memory
    ``(level, pre_mute_level)``, the fallback when there is no record.
    """

    def __init__(
        self,
        *,
        publisher: VolumeContextPublisher | None,
        lock: asyncio.Lock,
        load: Callable[[], VolumeRecord | None],
        cached: Callable[[], tuple[int, int | None]],
        read_carrier: Callable[[], Awaitable[tuple[float | None, bool | None]]],
        active_source: Callable[[], Awaitable[Source]],
    ) -> None:
        self._publisher = publisher
        self._lock = lock
        self._load = load
        self._cached = cached
        self._read_carrier = read_carrier
        self._active_source = active_source

    def _state(self, record: VolumeRecord | None) -> VolumeState:
        if record is None:
            return VolumeState(*self._cached())
        return VolumeState.from_record(record)

    async def snapshot(self) -> EffectiveVolumeContext:
        """Return the absolute volume facts consumed by fan-in, as one
        mutation-coherent snapshot. ``downstream_db`` falls back to
        ``canonical_target_db`` when Camilla's gain is unreadable.
        """
        for _attempt in range(3):
            # Slow Camilla/source probes stay outside the lock; the second read
            # detects a mutation and retries the whole snapshot.
            async with self._lock:
                # The snapshot's ordering point.
                stamp_boot_ns = volume_context_stamp_boot_ns()
                before = self._load()
                state = self._state(before)
            canonical_db = percent_to_db(state.listening_level)
            # A false hardware read may never lower an already-known mute.
            muted = state.muted
            current_db, current_mute = await self._read_carrier()
            if current_db is None:
                source = await self._active_source()
                downstream_db = canonical_target_db(
                    state.effective_percent,
                    volume_mode(source),
                    before.main_volume_db if before is not None else None,
                )
            else:
                downstream_db = current_db
            if current_mute is not None:
                muted = muted or current_mute

            async with self._lock:
                after = self._load()
            if _record_key(before) == _record_key(after):
                return EffectiveVolumeContext(
                    canonical_db=float(canonical_db),
                    downstream_db=float(downstream_db),
                    tts_envelope_lufs=tts_envelope_lufs_for_level(
                        state.listening_level,
                    ),
                    muted=bool(muted),
                    stamp_boot_ns=stamp_boot_ns,
                )
        async with self._lock:
            stamp_boot_ns = volume_context_stamp_boot_ns()
            latest = self._load()
            state = self._state(latest)
        downstream_db = (
            latest.main_volume_db
            if latest is not None
            else percent_to_db(state.effective_percent)
        )
        log_event(
            logger,
            "volume.context_snapshot_degraded",
            reason="intent_churn",
            attempts=3,
            level=logging.WARNING,
        )
        return EffectiveVolumeContext(
            canonical_db=float(percent_to_db(state.listening_level)),
            downstream_db=float(downstream_db),
            tts_envelope_lufs=tts_envelope_lufs_for_level(
                state.listening_level,
            ),
            muted=state.muted,
            stamp_boot_ns=stamp_boot_ns,
        )

    async def publish_intent(
        self,
        source: Source,
        level: int,
        *,
        muted: bool,
    ) -> None:
        """Publish known intent before a slow or safety-critical actuator.

        Caller holds ``lock``, so this cannot call :meth:`snapshot`, which
        takes it. Unmuted Camilla-master paths skip the message: the local
        write is fast, and publishing against the old downstream gain would
        make a two-ramp transient. A mute always publishes first, so a wedged
        Camilla cannot delay the immediate TTS stop.
        """
        publisher = self._publisher
        if (
            publisher is None
            or (not muted and volume_mode(source) != VolumeMode.PUSH)
        ):
            return
        try:
            stamp_boot_ns = volume_context_stamp_boot_ns()
            current_mute: bool | None = None
            current_db: float | None
            if muted:
                current_db = None
            else:
                current_db, current_mute = await self._read_carrier()
            if current_db is None:
                record = self._load()
                current_db = (
                    float(record.main_volume_db)
                    if record is not None and record.main_volume_db is not None
                    else 0.0
                )
            context = EffectiveVolumeContext(
                canonical_db=float(percent_to_db(level)),
                downstream_db=float(current_db),
                tts_envelope_lufs=tts_envelope_lufs_for_level(level),
                muted=bool(muted or current_mute is True),
                stamp_boot_ns=stamp_boot_ns,
            )
        except (OSError, RuntimeError, TypeError, ValueError) as e:
            _log_publish_failure(e, phase="intent")
            return
        await _publish_context(publisher, context, phase="intent")

    async def publish(self, *, phase: str) -> None:
        """Best-effort absolute context update; never breaks volume control."""
        publisher = self._publisher
        if publisher is None:
            return
        try:
            context = await self.snapshot()
        except (OSError, RuntimeError, TypeError, ValueError) as e:
            _log_publish_failure(e, phase=phase)
            return
        await _publish_context(publisher, context, phase=phase)


def _record_key(
    record: VolumeRecord | None,
) -> tuple[int | None, int | None, float | None]:
    """The record fields a context reads; a write that moves none of them
    leaves a snapshot valid."""
    if record is None:
        return None, None, None
    return record.listening_level, record.pre_mute_level, record.main_volume_db


async def _publish_context(
    publisher: VolumeContextPublisher,
    context: EffectiveVolumeContext,
    *,
    phase: str,
) -> None:
    try:
        if not await publisher(context):
            return
        log_event(
            logger,
            "volume.context_published",
            canonical_db=f"{context.canonical_db:.1f}",
            downstream_db=f"{context.downstream_db:.1f}",
            muted=str(context.muted).lower(),
            phase=phase,
        )
    except (OSError, RuntimeError, TypeError, ValueError) as e:
        _log_publish_failure(e, phase=phase)


def _log_publish_failure(exc: Exception, *, phase: str) -> None:
    log_event(
        logger,
        "volume.context_publish_failed",
        exc_type=type(exc).__name__,
        detail=str(exc),
        phase=phase,
        level=logging.WARNING,
    )
