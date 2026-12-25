# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Echo detection for VolumeCoordinator's outbound writes."""
from __future__ import annotations

import time
from datetime import datetime, timezone

from jasper.local_sources.music_sources import Source
from jasper.volume.volume_persistence import VolumePersistence
from jasper.volume.volume_state import OutboundStamp

# A source-side change observed within this window is the echo of our own
# write: long enough for the DBus round-trip on a busy Pi 5, short enough not to
# swallow a real slider move that lands just after our write.
ECHO_WINDOW_SEC = 0.5
PERSISTENCE_ECHO_WINDOW_SEC = 2.0


def stamp_outbound(last_outbound: dict[Source, OutboundStamp], source: Source) -> None:
    last_outbound[source] = OutboundStamp(at_mono=time.monotonic())


def is_own_echo(
    last_outbound: dict[Source, OutboundStamp],
    source: Source,
    observed_level: int,
) -> bool:
    """Whether an inbound observation of ``source`` is this coordinator's own echo."""
    stamp = last_outbound.get(source)
    if stamp is None:
        return False
    if time.monotonic() - stamp.at_mono > ECHO_WINDOW_SEC:
        return False
    # Ignore even a different value: a poll can race the source's own state
    # update after our write. A real slider move is still there at the next
    # 1 Hz poll, outside this window.
    return True


def is_recent_cross_process_write(
    persistence: VolumePersistence,
    current_level: int,
    observed_level: int,
) -> bool:
    """Suppress stale polls after another process changed the volume.

    jasper-control builds its own coordinator for LAN and hardware-knob
    requests, so jasper-mux's observer does not see that coordinator's
    in-memory outbound stamp. `last_used_at` is the durable stamp: if disk
    moved ahead of this coordinator very recently and the source reports a
    different level, prefer the persisted one for a short window.
    """
    record = persistence.load()
    if (
        record is None
        or record.last_used_at is None
        or record.listening_level is None
    ):
        return False
    if int(record.listening_level) == int(observed_level):
        return False
    if int(record.listening_level) == int(current_level):
        return False
    age = (datetime.now(timezone.utc) - record.last_used_at).total_seconds()
    # Timestamps have second precision, so this window is wider than the
    # in-memory one.
    return 0.0 <= age <= PERSISTENCE_ECHO_WINDOW_SEC
