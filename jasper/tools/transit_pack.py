# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The transit tool pack: each configured transit provider's client and voice tools.

See ADR-0459.
"""
from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from jasper.transit.registry import REGISTRY

from .bus import make_bus_tools
from .citibike import make_citibike_tools
from .subway import make_subway_tools

logger = logging.getLogger("jasper.transit")

# Transit provider id -> its voice-tool factory.
TRANSIT_TOOL_FACTORIES: Mapping[str, Callable[[Any], list]] = {
    "nyc_subway": make_subway_tools,
    "nyc_bus": make_bus_tools,
    "citibike": make_citibike_tools,
}


@dataclass(frozen=True)
class ActiveTransit:
    """The live transit surface — what `active_transit` hands the voice
    daemon.

    A *managed result*: it owns the built clients and closes them via
    `aclose()`, so the daemon treats transit as one subsystem with a
    lifecycle instead of reaching into individual clients. That keeps the
    cleanup contract here, in the transit tool pack — the daemon never learns
    which clients hold a pool.
    """

    tools: list  # flat list to register on the tool registry
    configured: bool  # True iff ≥1 transit tool actually registered
    clients: list  # built clients, owned for lifecycle — close via aclose()
    provider_ids: tuple[str, ...]  # providers whose client built

    async def aclose(self) -> None:
        """Close every built client that owns a resource (today only
        `BusClient`'s long-lived `httpx.AsyncClient` pool). Duck-typed on
        `aclose`, so per-call clients (subway, Citi Bike) are skipped and a
        future pooled provider is reclaimed for free — no daemon edit."""
        for client in self.clients:
            aclose = getattr(client, "aclose", None)
            if aclose is None:
                continue
            try:
                await aclose()
            except Exception:  # noqa: BLE001
                logger.exception(
                    "transit client %s aclose failed during shutdown",
                    type(client).__name__,
                )


def active_transit(env: Mapping[str, str]) -> ActiveTransit:
    """Build clients + collect voice tools for every configured provider —
    the voice daemon's single entry point.

    Takes only the env MAPPING (the daemon passes `os.environ`): each provider
    parses its OWN keys in `build_client(env)`, so this never needs the typed
    `Config` and adding a provider/city needs no `jasper/voice/config.py` edit.

    A provider produces a client (and tools) only when its own config is
    set (its `build_client` returns None otherwise). Returns an
    `ActiveTransit`:

      - `.tools`: flat list to register on the tool registry.
      - `.configured`: True iff at least one transit TOOL actually
        registered. A built client that yields no tools (e.g. a bus mode
        whose stops were cleared — the tool factory short-circuits to `[]`)
        is NOT "configured", matching the old per-tool gating that drives
        the system-prompt transit nudge.
      - `.aclose()`: closes any built client that owns a resource (e.g.
        `BusClient`'s `httpx.AsyncClient` pool) on shutdown.

    Adding a city adds its tool factory to `TRANSIT_TOOL_FACTORIES` and
    nothing else here; the client comes from the new provider's own
    `build_client`, so the daemon never grows a per-provider branch, cleanup
    included (a provider that owns a pool just grows an `aclose` method and
    is closed for free)."""
    tools: list = []
    clients: list = []
    provider_ids: list[str] = []
    for provider in REGISTRY:
        # Build each provider independently and behind a guard. The voice
        # daemon calls this at startup BEFORE its main try/except, so a
        # broken provider (a client constructor or tool factory that
        # raises) would otherwise propagate out of run()
        # and crash the WHOLE daemon, taking weather/timers/smart-home down
        # with it. Instead it degrades to "no tools for this provider",
        # mirroring the HA/Google tool factories returning [] on failure.
        pid = getattr(provider, "id", type(provider).__name__)
        try:
            client = provider.build_client(env)
        except Exception:  # noqa: BLE001
            logger.exception(
                "transit provider %s build_client failed; skipping it", pid,
            )
            continue
        if client is None:
            continue
        # Track the client for cleanup before its tool factory runs, so a
        # pooled client whose factory then raises is still closed on shutdown.
        clients.append(client)
        provider_ids.append(pid)
        try:
            tools.extend(TRANSIT_TOOL_FACTORIES[pid](client))
        except Exception:  # noqa: BLE001
            logger.exception(
                "transit provider %s tool factory failed; skipping its tools",
                pid,
            )
    return ActiveTransit(
        tools=tools, configured=bool(tools), clients=clients,
        provider_ids=tuple(provider_ids),
    )
