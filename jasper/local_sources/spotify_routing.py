# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Smart Spotify-target resolver: decides which device_id to send start_playback
to, and what (if anything) needs to stop first.

- Spotify is being AirPlayed from a phone to the Pi (aplactive=1 and the AirPlay
  and Spotify titles match): target the phone, so the song change rides the
  existing AirPlay stream and the phone's volume buttons keep working.
- AirPlay with something other than Spotify, or Bluetooth A2DP: stop that source,
  then start librespot. A voice command is an exclusive override, never two streams
  at once.
- Nothing playing on the Pi: start librespot.
"""
from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, field

from jasper.bluetooth.avrcp import bluetooth_avrcp_call
from jasper.local_sources.music_sources import SOURCE_TO_ACTIVE_KEY, Source
from jasper.platform import wire
from jasper.platform.uds import mux_socket_command

logger = logging.getLogger("jasper.spotify_routing")


@dataclass
class Resolution:
    device_id: str | None
    stop_renderers: list[str] = field(default_factory=list)
    reason: str = ""


_LEADING_ARTICLE = re.compile(r"^(the|a|an)\s+", re.IGNORECASE)
_NON_ALNUM = re.compile(r"[^a-z0-9]+")


def normalise(s: str) -> str:
    """Fold two strings that name the same thing for a human to one value: lowercase,
    no leading 'the/a/an', non-alphanumeric runs as single spaces."""
    if not s:
        return ""
    s = s.lower().strip()
    s = _LEADING_ARTICLE.sub("", s)
    s = _NON_ALNUM.sub(" ", s)
    return s.strip()


def _match_track(airplay_song: dict, spotify_playback: dict | None) -> bool:
    """True iff the AirPlay title matches Spotify's currently-playing title.

    Title-only on purpose: artist strings differ across services (collaborations,
    "Various Artists", remaster suffixes). The `is_playing` guard drops a stale
    paused session on another device."""
    if not spotify_playback or not spotify_playback.get("is_playing"):
        return False
    item = spotify_playback.get("item") or {}
    sp_title = item.get("name", "")
    ap_title = airplay_song.get("title") or airplay_song.get("Title") or ""

    if not (sp_title and ap_title):
        return False
    return normalise(sp_title) == normalise(ap_title)


def _find_librespot_id(devices: list[dict], name_pattern: str) -> str | None:
    pattern = name_pattern.lower()
    for d in devices:
        if pattern in (d.get("name") or "").lower():
            return d.get("id")
    return None


async def resolve_target(
    sp,                                    # spotipy.Spotify
    renderer,                                 # RendererClient
    librespot_name_pattern: str,
) -> Resolution:
    """Determine the Spotify device_id to target and what needs to stop first. The
    four fetches run in parallel, so latency is the slowest single call (~200ms)."""

    async def _spotify_playback():
        return await asyncio.to_thread(sp.current_playback)

    async def _spotify_devices():
        return await asyncio.to_thread(sp.devices)

    renderers: dict[str, bool] | BaseException
    playback: dict | None | BaseException
    devices: dict | BaseException
    song: dict | BaseException
    renderers, playback, devices, song = await asyncio.gather(
        renderer.active_renderers(),
        _spotify_playback(),
        _spotify_devices(),
        renderer.get_currentsong(),
        return_exceptions=True,
    )
    # A failed read is "nothing known", except the devices: without them there is
    # no target, and an empty list would say that the speaker is not linked.
    if isinstance(renderers, BaseException):
        logger.debug("active_renderers failed: %s", renderers)
        renderers = {}
    if isinstance(playback, BaseException):
        logger.debug("current_playback failed: %s", playback)
        playback = None
    if isinstance(song, BaseException):
        logger.debug("get_currentsong failed: %s", song)
        song = {}

    airplay = renderers.get(SOURCE_TO_ACTIVE_KEY[Source.AIRPLAY])
    if airplay and playback and _match_track(song, playback):
        return Resolution(
            device_id=playback["device"]["id"],
            stop_renderers=[],
            reason="airplay carrying spotify (metadata match)",
        )
    if isinstance(devices, BaseException):
        raise devices
    librespot_id = _find_librespot_id(devices.get("devices", []), librespot_name_pattern)

    if airplay:
        return Resolution(
            device_id=librespot_id,
            stop_renderers=["airplay"],
            reason="airplay carrying non-spotify",
        )

    if renderers.get(SOURCE_TO_ACTIVE_KEY[Source.BLUETOOTH]):
        return Resolution(
            device_id=librespot_id,
            stop_renderers=["bluetooth"],
            reason="bluetooth active",
        )

    return Resolution(
        device_id=librespot_id,
        stop_renderers=[],
        reason=(
            "librespot active or idle"
            if renderers.get(SOURCE_TO_ACTIVE_KEY[Source.SPOTIFY])
            else "idle"
        ),
    )


async def stop_renderers(names: list[str]) -> None:
    """Stop the renderers named in `names`: airplay through mux's ``PREEMPT
    airplay``, bluetooth through BlueZ AVRCP Pause when the phone exposes a
    MediaPlayer1. The sleep after AirPlay avoids a race where librespot starts while
    shairport-sync is still draining."""
    for name in names:
        try:
            if name == "airplay":
                await mux_socket_command(
                    wire.mux_preempt(Source.AIRPLAY.value),
                    # mux awaits the drop inline: DropSession then the MPRIS Stop
                    # fallback, two 2 s busctl calls. The default 2 s would time
                    # out here and start librespot during the drain.
                    timeout=6.0,
                )
            elif name == "bluetooth":
                await bluetooth_avrcp_call("Pause")
            else:
                logger.warning("unknown renderer to stop: %s", name)
        except Exception as e:  # noqa: BLE001
            logger.warning("stop_renderers(%s) failed: %s", name, e)
    if "airplay" in names:
        await asyncio.sleep(0.25)
