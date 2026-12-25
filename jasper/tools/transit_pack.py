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
    """Owns the built clients and closes them via `aclose()`, so the daemon never
    learns which clients hold a pool.
    """

    tools: list
    configured: bool  # True iff ≥1 transit tool actually registered
    clients: list
    provider_ids: tuple[str, ...]  # providers whose client built

    async def aclose(self) -> None:
        """Duck-typed on `aclose`: only `BusClient` owns an `httpx.AsyncClient`
        pool; per-call clients (subway, Citi Bike) are skipped."""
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
    """Build clients and voice tools for every configured provider.

    Each provider parses its OWN env keys, so a new provider/city needs no
    `jasper/voice/config.py` edit. A built client that yields no tools (a bus
    mode whose stops were cleared) does not count as `.configured`, which drives
    the system-prompt transit nudge."""
    tools: list = []
    clients: list = []
    provider_ids: list[str] = []
    for provider in REGISTRY:
        # The daemon calls this at startup BEFORE its main try/except, so an
        # unguarded provider would crash the WHOLE daemon. It degrades to "no
        # tools for this provider".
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
        # Track the client before its tool factory runs, so a pooled client
        # whose factory raises is still closed.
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
