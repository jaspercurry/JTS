# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Smart Spotify-target resolver: decides which device_id to send
start_playback to, and what (if anything) needs to stop first.

- Spotify is being AirPlayed from a phone to the Pi (renderer aplactive=1 and
  the AirPlay and Spotify tracks match by title): target the active Spotify
  device (the phone), so the song change rides the existing AirPlay stream and
  the phone's hardware volume buttons keep working.
- AirPlaying NON-Spotify, or Bluetooth A2DP active: stop that source first,
  then start librespot on the Pi. A voice command is an exclusive override,
  never two streams at once.
- Nothing playing on the Pi: start librespot.

`_match_track` is deliberately conservative and title-only: Spotify and AirPlay
often disagree on artist strings (collaborations, remasters, "Various
Artists"). A Spotify session paused on a laptop cannot fool it as long as
Spotify reports `is_playing=False` for that session.
"""
from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, field

from jasper.bluetooth.avrcp import bluetooth_avrcp_call
from jasper.playback_state.music_sources import SOURCE_TO_ACTIVE_KEY, Source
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
    """Lowercase, strip leading 'the/a/an', collapse non-alphanumeric to single
    spaces, trim. Two strings normalise to the same value if they're 'the same
    thing' for human matching purposes."""
    if not s:
        return ""
    s = s.lower().strip()
    s = _LEADING_ARTICLE.sub("", s)
    s = _NON_ALNUM.sub(" ", s)
    return s.strip()


def _match_track(airplay_song: dict, spotify_playback: dict | None) -> bool:
    """True iff the AirPlay-reported title matches Spotify's currently-playing
    title. Title-only on purpose: artist strings get butchered across services
    (collaborations, "Various Artists", remaster suffixes), so requiring artist
    match produced too many false negatives. Two simultaneously-playing
    sessions of the same song title are vanishingly rare, and the
    `is_playing=True` guard already eliminates stale paused-session
    coincidences."""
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
    """Determine the Spotify device_id to target and what (if anything)
    needs to stop first. All four data fetches run in parallel —
    total latency ≈ slowest single call (~200ms)."""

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
    # Defensive: any of the four can fail; we treat exceptions as
    # "nothing known" rather than aborting the whole resolution.
    if isinstance(renderers, BaseException):
        logger.debug("active_renderers failed: %s", renderers)
        renderers = {}
    if isinstance(playback, BaseException):
        logger.debug("current_playback failed: %s", playback)
        playback = None
    if isinstance(devices, BaseException):
        logger.debug("devices failed: %s", devices)
        devices = {"devices": []}
    if isinstance(song, BaseException):
        logger.debug("get_currentsong failed: %s", song)
        song = {}

    librespot_id = _find_librespot_id(devices.get("devices", []), librespot_name_pattern)

    if renderers.get(SOURCE_TO_ACTIVE_KEY[Source.AIRPLAY]):
        if playback and _match_track(song, playback):
            return Resolution(
                device_id=playback["device"]["id"],
                stop_renderers=[],
                reason="airplay carrying spotify (metadata match)",
            )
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

    # librespot already active or nothing playing → just target librespot.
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
    """Stop the renderers named in `names`. Names match
    Resolution.stop_renderers values: airplay → mux's ``PREEMPT airplay``,
    the same DropSession-then-MPRIS-Stop escalation mux runs when a source
    loses the speaker; bluetooth → BlueZ AVRCP Pause when the source
    phone/player exposes a MediaPlayer1 object. After stopping AirPlay the
    service takes a beat to release the audio device — a small sleep avoids
    a race where librespot starts while shairport-sync is still draining."""
    for name in names:
        try:
            if name == "airplay":
                await mux_socket_command(
                    wire.mux_preempt(Source.AIRPLAY.value),
                    # mux awaits the drop inline: DropSession then the MPRIS
                    # Stop fallback, two 2 s busctl calls. The default 2 s
                    # would time out here and start librespot while
                    # shairport-sync is still draining.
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
