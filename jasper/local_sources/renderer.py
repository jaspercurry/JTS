# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Renderer state poller.

Consults each renderer directly for its playback state:

  librespot       → /run/librespot/state.env (--onevent hook)
  shairport-sync  → org.mpris.MediaPlayer2.ShairportSync DBus
  bluez           → org.bluez.MediaTransport1 presence (system bus)
  USB input       → jasper-fanin DIRECT lane STATUS

For source-aware transport use `jasper.tools.transport.make_transport_dispatcher`.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
from typing import Any, Callable

from jasper.local_sources import librespot_state
from jasper.local_sources.markers import marker_path
from jasper.platform.busctl import system_busctl
from jasper.local_sources.music_sources import (
    MUSIC_SOURCE_VALUES, MUSIC_SOURCES, SOURCE_TO_ACTIVE_KEY, Source,
)
from jasper.platform import wire
from jasper.platform.uds import mux_socket_command
from jasper.local_sources.source_state import (
    MPRIS_DEST, MPRIS_PATH, MPRIS_PLAYER_IFACE,
    airplay_playing,
    bluetooth_playing,
    spotify_playing,
    usbsink_streaming,
)

logger = logging.getLogger("jasper.renderer")


async def airplay_now_playing() -> dict[str, str]:
    """Return Shairport's canonical MPRIS title/artist/album projection."""
    out = await _busctl_get_property(
        MPRIS_DEST, MPRIS_PATH, MPRIS_PLAYER_IFACE, "Metadata",
    )
    if not out:
        return {}
    meta = _parse_mpris_metadata(out)
    artists = meta.get("xesam:artist") or []
    return {
        "title": str(meta.get("xesam:title", "")),
        "album": str(meta.get("xesam:album", "")),
        "artist": ", ".join(artists) if isinstance(artists, list) else str(artists),
    }


class RendererClient:
    """Renderer state. Every query is read-only and fail-soft: a transport error is
    logged and returns a safe default. Stopping a source is mux's, over its control
    socket."""

    def __init__(
        self,
        *,
        librespot_state_path: str = librespot_state.DEFAULT_PATH,
        selected_source: Callable[[], str] | None = None,
    ) -> None:
        self._librespot_state_path = librespot_state_path
        # Mux passes its own answer: it is the process that decides it.
        self._selected_in_process = selected_source


    async def active_renderers(self) -> dict[str, bool]:
        """Return raw renderer activity by its public key.

        ``usbsinkactive`` is the arbitration predicate mux uses, so a caller
        falling back to these probes cannot pick a different winner than mux did.
        """
        spot, ap, bt, usb = await asyncio.gather(
            spotify_playing(self._librespot_state_path),
            airplay_playing(),
            bluetooth_playing(),
            usbsink_streaming(),
            return_exceptions=False,
        )
        return {
            SOURCE_TO_ACTIVE_KEY[Source.AIRPLAY]: ap,
            SOURCE_TO_ACTIVE_KEY[Source.BLUETOOTH]: bt,
            SOURCE_TO_ACTIVE_KEY[Source.SPOTIFY]: spot,
            SOURCE_TO_ACTIVE_KEY[Source.USBSINK]: usb,
        }

    async def _mux_status(self) -> dict[str, Any]:
        try:
            # Seconds, TOTAL deadline. Mux STATUS is a synchronous snapshot.
            return await mux_socket_command(wire.STATUS, timeout=1.0)
        except (OSError, RuntimeError, ValueError) as e:
            logger.debug("mux STATUS unavailable: %s", e)
            return {}

    async def selected_source(self) -> str | None:
        """Return mux's effective audible source, or None if unknown.

        mux's ``active_source`` already folds the test lease, the manual pin and a
        winner that is still playing into one name; `active_renderers()` is raw
        renderer activity. An unreachable mux, an unparseable reply or a STATUS
        without the field all return ``None``.
        """
        if self._selected_in_process is not None:
            return self._selected_in_process()
        effective = (await self._mux_status()).get("active_source")
        return effective if isinstance(effective, str) else None

    async def paused_source(self) -> Source | None:
        """The source that a resume starts again: the last one that mux saw start,
        while mux says that nothing plays.

        None when that source may not start (its household switch or the speaker's
        role, ADR-0221), and for Bluetooth: a linked phone counts as playing, so an
        idle Bluetooth has no phone.
        """
        status = await self._mux_status()
        if status.get("active_source") != Source.IDLE.value:
            return None
        started = {s: status["sources"][s.value]["started_seq"] for s in MUSIC_SOURCES}
        last = max(started, key=started.__getitem__)
        if not started[last] or last is Source.BLUETOOTH:
            return None
        return last if os.path.exists(marker_path(last.value)) else None

    async def get_currentsong(self) -> dict[str, Any]:
        """The :func:`audible_source`'s track: AirPlay's title/album/artist,
        or Spotify's URI with empty tags; ``{}`` for any other source, for
        none, or when the read fails."""
        source = await audible_source(self)
        if source is Source.SPOTIFY:
            return await self._spot_currentsong()
        if source is Source.AIRPLAY:
            return await self._ap_currentsong()
        # Bluetooth A2DP doesn't expose reliable AVRCP metadata via bluez-alsa.
        return {}

    async def _spot_currentsong(self) -> dict[str, Any]:
        # librespot's --onevent hook gives only TRACK_ID / URI; title, artist and
        # album need a Spotify Web API lookup, which voice tools do through
        # jasper.local_sources.spotify_router.
        uri = librespot_state.track_uri(self._librespot_state_path)
        if not uri:
            return {}
        return {
            "title": "",
            "album": "",
            "artist": "",
            "uri": uri,
        }

    async def _ap_currentsong(self) -> dict[str, Any]:
        return await airplay_now_playing()


PROBE_ORDER = (Source.AIRPLAY, Source.SPOTIFY, Source.BLUETOOTH, Source.USBSINK)


async def audible_source(renderer: RendererClient) -> Source:
    """The source the speaker plays: mux's committed answer, else the first raw
    probe playing in :data:`PROBE_ORDER`.

    Mux decides the winner (ADR-0150), so its answer stands even when the probes
    disagree. They answer only when mux is unreachable, or when a measurement lease
    reports a fan-in lane label, which is not a source. During a handoff mux keeps
    its last committed source, so its "idle" is true idle.
    """
    try:
        selected = await renderer.selected_source()
        if selected in MUSIC_SOURCE_VALUES:
            return Source(selected)
        if selected == Source.IDLE.value:
            return Source.IDLE
    except Exception as e:  # noqa: BLE001
        logger.debug("selected_source() failed (%s); using probes", e)
    try:
        active = await renderer.active_renderers()
    except Exception as e:  # noqa: BLE001
        logger.debug("active_renderers() failed (%s); treating as idle", e)
        return Source.IDLE
    for source in PROBE_ORDER:
        if active.get(SOURCE_TO_ACTIVE_KEY[source]):
            return source
    return Source.IDLE


async def _busctl_get_property(
    bus_name: str, object_path: str, interface: str, prop: str,
) -> str | None:
    stdout = await system_busctl(
        "call",
        bus_name, object_path,
        "org.freedesktop.DBus.Properties", "Get", "ss", interface, prop,
    )
    if stdout is None:
        logger.debug("busctl Get %s.%s failed", interface, prop)
        return None
    # busctl returns a single line like:  v s "Playing"
    line = stdout.decode("utf-8", "replace").strip()
    m = re.match(r'^v\s+s\s+"(.*)"$', line)
    if m:
        return m.group(1)
    return line


def _parse_mpris_metadata(busctl_out: str) -> dict[str, Any]:
    """Best-effort parser for busctl's MPRIS Metadata output.

    Format example (single line, soft-wrapped here):
        v a{sv} 5 "mpris:trackid" o "/org/.../A" \
            "xesam:title" s "PROSTITUTE" \
            "xesam:album" s "PROSTITUTE" \
            "xesam:artist" as 1 "Labrinth" \
            "mpris:length" x 164610000
    """
    result: dict[str, Any] = {}
    for key in ("xesam:title", "xesam:album"):
        m = re.search(rf'"{re.escape(key)}"\s+s\s+"([^"]*)"', busctl_out)
        if m:
            result[key] = m.group(1)
    # xesam:artist  as N "v1" "v2" ... — N is an exact count; a greedy quoted-string
    # match would sweep in the next key, which is also a quoted string.
    m = re.search(r'"xesam:artist"\s+as\s+(\d+)\s+', busctl_out)
    if m:
        count = int(m.group(1))
        rest = busctl_out[m.end():]
        items: list[str] = []
        pos = 0
        for _ in range(count):
            sub = re.search(r'"([^"]*)"', rest[pos:])
            if not sub:
                break
            items.append(sub.group(1))
            pos += sub.end()
        result["xesam:artist"] = items
    return result
