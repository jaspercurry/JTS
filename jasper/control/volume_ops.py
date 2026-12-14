# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Volume coordinator and transport-dispatch helpers for jasper-control."""
from __future__ import annotations

import logging
import os
import threading
from typing import TYPE_CHECKING, Any, Awaitable, Callable

from jasper.playback_state import librespot_state
from jasper.audio_control.camilla import CamillaController
from jasper.audio_control.renderer import RendererClient
from jasper.service_state.spotify_oauth import resolved_spotify_redirect_uri
from jasper.audio_resources.volume_owner import volume_owner
from jasper.service_state.volume_persistence import (
    VolumePersistence,
    configured_path as volume_state_path,
)
from jasper.audio_control.volume_state import VolumeState

if TYPE_CHECKING:
    from jasper.service_state.spotify_router import Router

# Every `# lazy: import cost` below defers for one reason: jasper-control is
# resident, so the coordinator/actuator graph (~16 modules, ~1.5 MB) must stay
# off the resident set of a box that never reaches those endpoints.

logger = logging.getLogger(__name__)

# jasper-control's one router: the shared `build_router_or_none`, built on first
# use. Its `refresh_if_empty` rate-limits retries while no account works.
_spotify_router: "Router | None" = None
_spotify_router_lock = threading.Lock()


def read_volume_state() -> "VolumeState":
    """Read the canonical volume projection without constructing actuators.

    GET /volume is polled by the visible landing page. Its read path therefore
    stays persistence-only: no Camilla socket, renderer probe, Spotify account
    registry, or OAuth client construction.
    """
    persistence = VolumePersistence(volume_state_path())
    return VolumeState.from_record(persistence.load())


async def spotify_router_or_none() -> "Router | None":
    """The router when an account is authorized, else None, which
    volume_push_sources.push_spotify_volume treats as "skip Spotify"."""
    global _spotify_router
    try:
        from jasper.service_state.spotify_router import build_router_or_none  # lazy: import cost, see module header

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


async def with_coordinator(
    op: Callable[[Any], Any],
    *,
    camilla_host: str,
    camilla_port: int,
) -> Any:
    """Build a VolumeCoordinator for one operation, run `op(coord)`, dispose.

    Per-request like `dispatch_transport`, so this stdlib HTTP server never
    holds a long-lived asyncio loop. `op` is an async callable taking the live
    coordinator and returning the request's result."""
    from jasper.audio_control.volume_coordinator import build_volume_coordinator  # lazy: import cost, see module header

    coord = build_volume_coordinator(
        camilla=CamillaController(host=camilla_host, port=camilla_port),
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


async def dispatch_transport(
    action: str,
    *,
    spotify_router_factory: Callable[[], Awaitable[Any]] = spotify_router_or_none,
) -> dict:
    """Dispatch one transport action against clients built in this loop.
    `action` is "toggle", "next" or "previous"."""
    from jasper.audio_control.renderer import RendererClient  # lazy: test patch boundary (tests/test_control_server_volume.py)
    from ..tools.transport import make_transport_dispatcher  # lazy: import cost (rapidfuzz), see module header; test patch boundary (tests/test_control_server_volume.py)

    renderer = RendererClient(
        librespot_state_path=librespot_state.configured_path(),
    )

    dispatch = make_transport_dispatcher(renderer, await spotify_router_factory())
    return await dispatch(action)
