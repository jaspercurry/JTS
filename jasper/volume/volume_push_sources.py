# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The push-mode source writer: Spotify Web API. The coordinator owns the echo
stamp of a successful write.
"""
from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from jasper.local_sources.spotify_router import DEVICES_TIMEOUT_SEC
from jasper.volume.volume_scales import listening_level_to_spotify_percent

if TYPE_CHECKING:
    from jasper.local_sources.spotify_router import Router

logger = logging.getLogger("jasper.volume_push_sources")


async def push_spotify_volume(
    router: Router | None,
    device_name: str,
    level: int,
) -> bool:
    """Set Spotify's volume through the Web API: librespot 0.8.0 has no local
    control HTTP. The cloud propagates it to librespot via spirc and to every
    Spotify client's slider; typical latency is 200-800 ms.

    Tries every authorized account until one writes to the JTS device; returns
    False when none can."""
    pct = listening_level_to_spotify_percent(level)
    if router is None or not getattr(router, "clients", {}):
        logger.warning(
            "spotify volume set: no Web API router configured; "
            "voice/remote volume can't propagate to Spotify (set "
            "SPOTIFY_CLIENT_ID/SECRET and authorize at least one "
            "account via /spotify)",
        )
        return False
    matches = await router.devices_named(device_name)
    for ac, d in matches:
        try:
            await asyncio.wait_for(
                asyncio.to_thread(
                    ac.sp.volume, pct, device_id=d.get("id"),
                ),
                timeout=DEVICES_TIMEOUT_SEC,
            )
            logger.info(
                "spotify volume set: %d%% (account=%s)",
                pct, ac.account.name,
            )
            return True
        except Exception as e:  # noqa: BLE001
            logger.debug(
                "spotify volume() failed for %s: %s",
                ac.account.name, e,
            )
            continue
    logger.warning(
        "spotify volume set FAILED: %d%% — no account could write "
        "to device '%s' (is JTS still selected in Spotify?)",
        pct, device_name,
    )
    return False
