# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import asyncio
import logging

from jasper.platform.busctl import run_busctl
from jasper.local_sources.source_state import (
    GNOME_DEST, GNOME_PATH, GNOME_REMOTE_IFACE, MPRIS_DEST, MPRIS_PATH, MPRIS_PLAYER_IFACE,
)
from ..identity.reader import resolve_hostname
from ..identity.speaker_name import runtime_name as speaker_runtime_name
from jasper.local_sources.music_sources import Source
from ..bluetooth.avrcp import bluetooth_avrcp_call as _bluetooth_call
from jasper.local_sources.renderer import airplay_now_playing, audible_source
from .registry import tool
from .spotify import ensure_clients, no_account_msg, spotify_error
from jasper.local_sources.spotify_router import airplay_client_name

logger = logging.getLogger(__name__)

_PLAYER_METHODS = {
    "next": "Next",
    "previous": "Previous",
    "pause": "Pause",
    "play": "Play",
    "toggle": "PlayPause",
}

# The Spotify Connect device types that can send AirPlay.
_AIRPLAY_SENDER_TYPES = {"Computer", "Smartphone", "Tablet"}

_NOTHING_PLAYING = {"error": "Nothing is playing.", "source": "none"}


async def _airplay_remote_available() -> bool:
    """Whether the AirPlay sender exposes a DACP endpoint."""
    result = await run_busctl(
        "get-property", GNOME_DEST, GNOME_PATH, GNOME_REMOTE_IFACE, "Available",
        timeout=2.0,
    )
    return result is not None and result.returncode == 0 and result.stdout.strip() == b"b true"


async def _mpris_call(method: str) -> None:
    result = await run_busctl(
        "call", MPRIS_DEST, MPRIS_PATH, MPRIS_PLAYER_IFACE, method, timeout=2.0,
    )
    if result is None:
        raise RuntimeError(f"mpris {method} unavailable or timed out")
    if result.returncode != 0:
        raise RuntimeError(
            f"mpris {method} failed: {result.stderr.decode(errors='replace').strip()}"
        )


async def _detect_source(renderer) -> str:
    """:func:`audible_source` in the tools' wire words: idle is "none"."""
    source = await audible_source(renderer)
    return "none" if source is Source.IDLE else source.value


async def _spotify_active_device(sp) -> dict:
    """The account's active Connect device, or {}."""
    try:
        devices = await asyncio.to_thread(sp.devices)
    except Exception as e:  # noqa: BLE001
        logger.warning("spotify devices fetch failed: %s", e)
        return {}
    return next((d for d in devices.get("devices", []) if d.get("is_active")), {})


async def _paused_spotify_session(router):
    """(account, device id) of the Spotify session that this speaker paused, or
    None. An account that has moved to another device is left alone."""
    name = speaker_runtime_name()
    session = fault = None
    for ac in router.clients.values():
        try:
            devices = (await asyncio.to_thread(ac.sp.devices)).get("devices", [])
        except Exception as e:  # noqa: BLE001
            logger.warning("spotify devices fetch failed for %s: %s", ac.account.name, e)
            fault = e
            continue
        own = next((d for d in devices if d.get("name") == name), None)
        if own is None:
            continue
        if own.get("is_active"):
            return ac, own["id"]
        # Spotify drops the active flag of a device some minutes after a pause.
        if session is None and not any(d.get("is_active") for d in devices):
            session = ac, own["id"]
    if session is None and fault is not None:
        raise fault
    return session


async def _resolve_airplay_account(router):
    """The account whose current_playback matches the MPRIS title, or None."""
    if router is None:
        return None
    client_name = await airplay_client_name()
    if not client_name:
        return None
    try:
        metadata = await airplay_now_playing()
    except (RuntimeError, asyncio.TimeoutError, FileNotFoundError):
        return None
    title = metadata.get("title", "")
    if not title:
        return None
    return await router.resolve_for_transport(client_name, title)


async def _spotify_is_playing(sp) -> bool:
    try:
        playback = await asyncio.to_thread(sp.current_playback)
    except Exception as e:  # noqa: BLE001
        logger.warning("spotify current_playback failed: %s", e)
        return False
    return bool(playback and playback.get("is_playing"))



async def _spotify_call(sp, action: str, device_id: str | None) -> None:
    if action == "toggle":
        action = "pause" if await _spotify_is_playing(sp) else "play"
    fn = {
        "next": sp.next_track,
        "previous": sp.previous_track,
        "pause": sp.pause_playback,
        "play": sp.start_playback,
    }[action]
    await asyncio.to_thread(fn, device_id=device_id)



async def _dispatch_airplay(action: str, router, hostname: str, *, paused: bool) -> dict:
    # Prefer Spotify's API: DACP silently no-ops on iOS 17.4+ Spotify (shairport-sync #1822).
    matched = await _resolve_airplay_account(router)
    device = {} if matched is None else await _spotify_active_device(matched.sp)
    # After a pause the account can have moved from the sender to a second speaker.
    if matched is not None and (
        not paused or device.get("type") in _AIRPLAY_SENDER_TYPES
    ):
        try:
            await _spotify_call(matched.sp, action, device.get("id"))
        except Exception as e:  # noqa: BLE001
            return spotify_error(e)
        logger.info(
            "airplay+spotify: %s routed to account=%s device_id=%s",
            action, matched.account.name, device.get("id"),
        )
        return {
            "ok": True,
            "source": "airplay+spotify",
            "account": matched.account.name,
        }
    # DACP, for non-Spotify senders that expose it.
    if not await _airplay_remote_available():
        if paused:
            # The sender can have left: mux keeps AirPlay as the last source.
            return _NOTHING_PLAYING
        return {
            "error": "the airplay sender isn't playing a track "
            "from any configured spotify account, and the device "
            "doesn't accept remote control. tell the user to use "
            "the controls on the device they're casting from, or "
            f"to link their spotify account at {hostname}/spotify.",
            "source": "airplay",
        }
    await _mpris_call(_PLAYER_METHODS[action])
    return {"ok": True, "source": "airplay"}


async def _dispatch_spotify(action: str, router, hostname: str, *, paused: bool) -> dict:
    if not await ensure_clients(router):
        return {"error": no_account_msg(router, f"{hostname}/spotify")}
    if paused:
        session = await _paused_spotify_session(router)
        if session is None:
            return _NOTHING_PLAYING
        active, device_id = session
    else:
        active = await router.active(airplay_active=False)
        device_id = (await _spotify_active_device(active.sp)).get("id")
    await _spotify_call(active.sp, action, device_id)
    return {
        "ok": True,
        "source": "spotify",
        "account": active.account.name,
    }


def make_transport_dispatcher(renderer, router):
    """Shared transport routing for voice tools and jasper-control."""
    async def _dispatch(action: str) -> dict:
        source = await _detect_source(renderer)
        paused = False
        if source == "none" and action in ("play", "toggle"):
            last = await renderer.paused_source()
            if last is not None:
                source, action, paused = last.value, "play", True
        logger.info(
            "transport dispatch: action=%s source=%s paused=%s", action, source, paused,
        )
        hostname = resolve_hostname()
        try:
            if source == "airplay":
                return await _dispatch_airplay(action, router, hostname, paused=paused)
            if source == "spotify":
                return await _dispatch_spotify(action, router, hostname, paused=paused)
            if source == "bluetooth":
                await _bluetooth_call(_PLAYER_METHODS[action])
                return {"ok": True, "source": "bluetooth"}
            if source == "usbsink":
                return {
                    "error": (
                        "usb audio comes from the host computer; "
                        "control playback on the computer."
                    ),
                    "source": "usbsink",
                }
            return _NOTHING_PLAYING
        except Exception as e:  # noqa: BLE001
            if source == "spotify":
                return spotify_error(e)
            logger.warning("transport %s/%s failed: %s", source, action, e)
            return {
                "error": (
                    "The device that plays the music did not answer. "
                    "Use the controls on that device."
                ),
            }


    return _dispatch


def make_transport_tools(renderer, router):
    _dispatch = make_transport_dispatcher(renderer, router)

    @tool(labels=("music", "playback", "transport"))
    async def next_track() -> dict:
        """Skip to the next song.

        Voice answer style: 'Skipping.' One word. No preamble.
        On error speak the `error` field verbatim.
        """
        return await _dispatch("next")

    @tool(labels=("music", "playback", "transport"))
    async def previous_track() -> dict:
        """Go back to the previous song.

        Voice answer style: 'Going back.' Two words. No preamble.
        On error speak the `error` field verbatim.
        """
        return await _dispatch("previous")

    @tool(labels=("music", "playback", "transport"))
    async def pause() -> dict:
        """Pause / stop the currently playing music. Use for 'pause',
        'stop', or any 'make it stop' phrasing.

        Voice answer style: 'Paused.' One word. No preamble.
        On error speak the `error` field verbatim.
        """
        return await _dispatch("pause")

    @tool(labels=("music", "playback", "transport"))
    async def resume() -> dict:
        """Resume music that was paused. Only call on bare 'play' /
        'resume' / 'keep playing' — do NOT call to start a new song
        or artist; for that, call spotify_play.

        Voice answer style: 'Resuming.' One word. No preamble.
        On error speak the `error` field verbatim.
        """
        return await _dispatch("play")

    @tool(labels=("music", "playback", "transport"))
    async def get_now_playing() -> dict:
        """Return metadata about the currently playing track (title,
        artist, album, source).

        Use for "what's playing?", "who is this?", "what song is
        this?". DO NOT call as a chaser after spotify_play —
        Spotify's current_playback lags by several seconds and may
        report the previous track.

        Voice answer style: '<title> by <artist>.' or '<title> by
        <artist> from <album>' for richer queries. If `title` is
        empty, `source` decides the answer. 'none': "Nothing is
        playing right now." 'bluetooth': "I can't see the title over
        Bluetooth." 'usbsink': "I can't see the title over USB." Any
        other: "I can't see the title right now."
        """
        source = await _detect_source(renderer)
        try:
            if source == "airplay":
                matched = await _resolve_airplay_account(router)
                if matched is not None:
                    playback = await asyncio.to_thread(matched.sp.current_playback)
                    if playback and playback.get("item"):
                        item = playback["item"]
                        return {
                            "title": item.get("name", ""),
                            "artist": ", ".join(
                                a.get("name", "") for a in item.get("artists", [])
                            ),
                            "album": item.get("album", {}).get("name", ""),
                            "source": "airplay+spotify",
                            "account": matched.account.name,
                        }
                return {**await airplay_now_playing(), "source": "airplay"}
            if source == "spotify" and router is not None:
                active = await router.active(airplay_active=False)
                if active is not None:
                    playback = await asyncio.to_thread(active.sp.current_playback)
                    if playback and playback.get("item"):
                        item = playback["item"]
                        return {
                            "title": item.get("name", ""),
                            "artist": ", ".join(
                                a.get("name", "") for a in item.get("artists", [])
                            ),
                            "album": item.get("album", {}).get("name", ""),
                            "source": "spotify",
                            "account": active.account.name,
                        }
                return {"title": "", "artist": "", "album": "", "source": "spotify"}
            # Bluetooth A2DP has no reliable AVRCP metadata.
            return {"title": "", "artist": "", "album": "", "source": source}
        except Exception as e:  # noqa: BLE001
            logger.warning("get_now_playing(%s) failed: %s", source, e)
            return {
                "title": "", "artist": "", "album": "", "source": source,
                "error": "I can't see the title right now. Try again in a moment.",
            }

    return [next_track, previous_track, pause, resume, get_now_playing]
