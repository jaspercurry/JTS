# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Source-state probes for the four music renderers.

Each `<source>_playing()` / `usbsink_streaming()` answers a fail-soft bool. The mux
uses the matching `_observed` probes, whose third ``None`` state means "the probe
failed, do not reinterpret that as the source stopping": a transient
D-Bus/CLI/status failure must not create a false stop/start edge.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

import asyncio
import logging
import re
from pathlib import Path

from jasper.local_sources import librespot_state
from jasper.bluetooth.avrcp import a2dp_sink_playing
from jasper.platform.busctl import name_is_absent, run_busctl
from jasper.fanin.status import (
    FANIN_INPUT_SOURCE_DIRECT,
    fanin_usbsink_input,
    read_fanin_status,
)

if TYPE_CHECKING:
    from jasper.platform.status_types import FaninStatus

logger = logging.getLogger("jasper.source_state")


MPRIS_DEST = "org.mpris.MediaPlayer2.ShairportSync"
MPRIS_PATH = "/org/mpris/MediaPlayer2"
MPRIS_PLAYER_IFACE = "org.mpris.MediaPlayer2.Player"
GNOME_DEST = "org.gnome.ShairportSync"
GNOME_PATH = "/org/gnome/ShairportSync"
GNOME_REMOTE_IFACE = "org.gnome.ShairportSync.RemoteControl"

_AIRPLAY_TITLE_RE = re.compile(rb'"xesam:title"\s+s\s+"([^"]+)"')


def _airplay_nonzero_observation(stderr: bytes) -> bool | None:
    """Classify a failed AirPlay property call without inventing a stop.

    A missing shairport MPRIS bus name is definite inactivity. Other nonzero exits
    (system-bus loss, denied access, malformed replies) are transport failures.
    """
    if name_is_absent(stderr):
        return False
    return None


async def spotify_playing(
    librespot_state_path: str = librespot_state.DEFAULT_PATH,
) -> bool:
    """librespot rewrites its state file on every player event via the --onevent
    hook, so every probe re-reads it."""
    return await spotify_playing_observed(librespot_state_path) is True


async def spotify_playing_observed(
    librespot_state_path: str = librespot_state.DEFAULT_PATH,
) -> bool | None:
    """Tri-state Spotify observation for source arbitration.

    A missing state file is definite inactivity: librespot has not emitted an event
    yet. A malformed or unreadable one is unknown, because reading a torn file as
    "stopped" can make the mux flutter away from a healthy session.
    """
    path = Path(librespot_state_path)
    try:
        text = path.read_text()
    except FileNotFoundError:
        return False
    except OSError as exc:
        logger.debug("librespot state observation failed (%s): %s", path, exc)
        return None
    state = librespot_state.parse(text)
    if not state:
        return None
    # The hook writes the playing/paused/stopped triple together, so the one flag
    # is authoritative.
    return state.get("playing") is True


async def _airplay_has_metadata_title_observed() -> bool | None:
    """True iff shairport-sync's MPRIS Metadata carries a non-empty xesam:title.

    Transport failures are unknown rather than inactive.
    """
    result = await run_busctl(
        "call", MPRIS_DEST, MPRIS_PATH,
        "org.freedesktop.DBus.Properties", "Get", "ss",
        MPRIS_PLAYER_IFACE, "Metadata",
    )
    if result is None:
        logger.debug("busctl Metadata probe failed")
        return None
    if result.returncode != 0:
        return _airplay_nonzero_observation(result.stderr)
    return _AIRPLAY_TITLE_RE.search(result.stdout) is not None


async def airplay_playbackstatus_observed() -> bool | None:
    """MPRIS ``PlaybackStatus == "Playing"``, uncorroborated.

    For a caller whose fail-safe direction is "assume a listener is there": a
    genuine sender that publishes no ``xesam:title`` (screen/system audio, untitled
    streams) still reports Playing here. Callers that must not act on a phantom
    SETUP want :func:`airplay_playing_observed`.
    """
    result = await run_busctl(
        "call", MPRIS_DEST, MPRIS_PATH,
        "org.freedesktop.DBus.Properties", "Get", "ss",
        MPRIS_PLAYER_IFACE, "PlaybackStatus",
    )
    if result is None:
        logger.debug("busctl PlaybackStatus probe failed")
        return None
    if result.returncode != 0:
        return _airplay_nonzero_observation(result.stderr)
    # busctl emits a single line like:  v s "Playing"
    return b'"Playing"' in result.stdout


async def airplay_playing_observed() -> bool | None:
    """True iff shairport-sync is currently emitting AirPlay audio: MPRIS
    `PlaybackStatus == "Playing"` AND `Metadata` with a non-empty `xesam:title`.

    The title separates a genuine session from a phantom SETUP: when an Apple
    device (notably macOS) has JTS selected as an AirPlay output but no app is
    streaming, it cycles SETUP/TEARDOWN every ~30 s as a keepalive, and
    shairport-sync reports Playing for each cycle although no audio arrives.
    PlaybackStatus alone would make the mux flap sources on every cycle.
    """
    playing = await airplay_playbackstatus_observed()
    if playing is not True:
        return playing
    return await _airplay_has_metadata_title_observed()


async def airplay_playing() -> bool:
    """Fail-soft bool over the tri-state probe."""
    return await airplay_playing_observed() is True


async def usbsink_streaming() -> bool:
    """Is the host feeding us frames right now — the ARBITRATION predicate.

    No audio-level component: a faint passage and a loud one both stream, so quiet
    content cannot drop the source. mux arbitrates on this answer, so every "which
    source owns the speaker" fallback must use it too. Missing/old snapshots fail
    soft.
    """

    status = await asyncio.to_thread(read_fanin_status)
    return usbsink_direct_streaming(status) is True


def usbsink_direct_streaming(
    fanin_status: FaninStatus | None,
) -> bool | None:
    """Fan-in's edge-detected USB streaming state (``direct.streaming``).

    ``None`` covers a missing or malformed STATUS response or a non-direct lane, so
    the arbiter retains its last known state rather than invent a stop.
    """
    lane = fanin_usbsink_input(fanin_status)
    if not (
        isinstance(lane, dict)
        and lane.get("source") == FANIN_INPUT_SOURCE_DIRECT
    ):
        return None
    direct = lane.get("direct")
    if not isinstance(direct, dict):
        return None
    value = direct.get("streaming")
    return value if isinstance(value, bool) else None


async def bluetooth_playing_observed() -> bool | None:
    """True while a phone has an A2DP transport to us, None when BlueZ is
    unreachable. See :func:`jasper.bluetooth.avrcp.a2dp_sink_playing`."""
    return await a2dp_sink_playing()


async def bluetooth_playing() -> bool:
    """Fail-soft bool over the tri-state probe."""
    return await bluetooth_playing_observed() is True
