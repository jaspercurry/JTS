# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Volume coordinator and transport-dispatch helpers for jasper-control."""
from __future__ import annotations

import logging
import os
import threading
from typing import TYPE_CHECKING, Any, Awaitable, Callable

from jasper.local_sources import librespot_state
from jasper.camilla.client import primary_controller
from jasper.local_sources.renderer import RendererClient
from jasper.local_sources.spotify_oauth import resolved_spotify_redirect_uri
from jasper.camilla.volume_owner import volume_owner
from jasper.local_sources.music_sources import Source
from jasper.volume.volume_persistence import (
    VolumePersistence,
    configured_path as volume_state_path,
)
from jasper.volume.volume_state import VolumeState

if TYPE_CHECKING:
    from jasper.local_sources.spotify_router import Router

# Every `# lazy: import cost` below has one reason: jasper-control is resident, so
# the coordinator/actuator graph (~16 modules, ~1.5 MB) must stay out of a
# process that never reaches those endpoints.

logger = logging.getLogger(__name__)

# jasper-control's one router: the shared `build_router_or_none`, built on first
# use. Its `refresh_if_empty` rate-limits retries while no account works.
_spotify_router: "Router | None" = None
_spotify_router_lock = threading.Lock()


def read_volume_state() -> "VolumeState":
    """The canonical volume projection, from persistence only: the visible
    landing page polls GET /volume, so this must open no Camilla socket, renderer
    probe or OAuth client.
    """
    persistence = VolumePersistence(volume_state_path())
    return VolumeState.from_record(persistence.load())


async def spotify_router_or_none() -> "Router | None":
    """The router when an account is authorized, else None, which
    volume_push_sources.push_spotify_volume treats as "skip Spotify"."""
    global _spotify_router
    try:
        from jasper.local_sources.spotify_router import build_router_or_none  # lazy: import cost, see module header

        with _spotify_router_lock:
            if _spotify_router is None:
                _spotify_router = build_router_or_none(
                    client_id=os.environ.get("SPOTIFY_CLIENT_ID", ""),
                    redirect_uri=resolved_spotify_redirect_uri(),
                )
            router = _spotify_router
        if router is None or not await router.refresh_if_empty():
            return None
        return router
    except Exception as e:  # noqa: BLE001
        logger.debug("control daemon spotify router build failed: %s", e)
        return None


async def with_coordinator(op: Callable[[Any], Any]) -> Any:
    """Build a VolumeCoordinator for one operation, run `op(coord)`, dispose.
    Per request, so this stdlib HTTP server holds no long-lived asyncio loop."""
    from jasper.volume.volume_coordinator import build_volume_coordinator  # lazy: import cost, see module header

    coord = build_volume_coordinator(
        camilla=primary_controller(),
        backend=RendererClient(
            librespot_state_path=librespot_state.configured_path(),
        ),
        # Web API because librespot 0.8.0 has no local HTTP control; None
        # (no client id / no authorized account) makes Spotify a no-op.
        spotify_router=await spotify_router_or_none(),
        volume_owner=volume_owner(),
    )
    # Nothing here is closable: RendererClient is a stateless probe wrapper
    # and CamillaController's websocket reconnects on next use.
    return await op(coord)


async def set_level(percent: int) -> VolumeState:
    async def _op(coord):
        await coord.set_listening_level(percent)
        return coord.get_volume_state()
    return await with_coordinator(_op)


async def observe(
    source_name: str, percent: int, *, initial: bool = False,
) -> tuple[VolumeState, bool]:
    """Route a source-observed volume change (AirPlay's volume hook,
    ADR-0206) through the coordinator's echo-prevented observe path. An
    unknown source name falls back to the authoritative set path.

    Returns the level plus whether the observation was accepted: HTTP 200
    alone does not say so.
    """
    try:
        source = Source(source_name)
    except ValueError:
        return await set_level(percent), True

    async def _op(coord):
        applied = await coord.observe_source_volume(source, percent, initial=initial)
        return coord.get_volume_state(), bool(applied)
    return await with_coordinator(_op)


async def adjust(delta_percent: int) -> VolumeState:
    async def _op(coord):
        await coord.adjust_listening_level(delta_percent)
        return coord.get_volume_state()
    return await with_coordinator(_op)


async def set_muted(want_muted: bool) -> VolumeState:
    return await with_coordinator(lambda coord: coord.set_muted(want_muted))


async def toggle_mute() -> VolumeState:
    return await with_coordinator(lambda coord: coord.toggle_mute())


async def dispatch_transport(
    action: str,
    *,
    spotify_router_factory: Callable[[], Awaitable[Any]] = spotify_router_or_none,
) -> dict:
    """Dispatch one transport action against clients built in this loop.
    `action` is "toggle", "next" or "previous"."""
    from jasper.local_sources.renderer import RendererClient  # lazy: test patch boundary (tests/test_control_server_volume.py)
    from ..tools.transport import make_transport_dispatcher  # lazy: import cost (rapidfuzz), see module header; test patch boundary (tests/test_control_server_volume.py)

    renderer = RendererClient(
        librespot_state_path=librespot_state.configured_path(),
    )

    dispatch = make_transport_dispatcher(renderer, await spotify_router_factory())
    return await dispatch(action)
