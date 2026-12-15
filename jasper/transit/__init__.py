# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Modular transit-provider registry.

A "transit provider" is one source of stop + arrival data — NYC Subway,
NYC Bus, Citi Bike today; future Berlin BVG, London TfL, etc. Each
provider lives in its own module under `jasper.transit.providers.` and is
*self-contained*: it owns both its setup-wizard surface and its live voice
runtime, declaring everything `jasper.transit.base.TransitProvider`
requires:

  - discovery (wizard): `bbox`, `find_stops_near(lat, lon)`,
    `validate_credentials(credentials)`
  - runtime (voice daemon): `build_client(env)` → a client or None when
    its config is unset (the provider parses its OWN env keys, so a new
    provider needs no `jasper/voice/config.py` edit), and `make_tools(client)` →
    the LLM tools

Enablement has one owner (ADR-0459): a configured provider is enabled, and
the household turns transit off with its tool pack at `/tools/`
(`jasper.tools.packs`). The voice daemon calls `active_transit(env)` once:
it builds each configured provider's client and collects tools — the daemon
has ZERO per-provider knowledge. The wizard at `/assistant/transit/`
iterates `REGISTRY` to discover which providers cover a user's geocoded
coords.

**Adding transit — concretely.** A new mode or a new city is a provider
module plus its `REGISTRY` entry; a new city also gets its own tool pack.
The remaining edits are genuinely per-provider (bespoke UI + the live
tool/client surface), not daemon plumbing. Each numbered item is one
logical edit point:

  1. Provider module: drop `jasper/transit/providers/<slug>.py`
     exposing a `PROVIDER` instance that satisfies `TransitProvider` —
     discovery surface (id, label, kind, help_url, bbox, env_keys,
     credentials, `find_stops_near`, `validate_credentials`) AND runtime
     surface (`build_client`, `make_tools`, both lazy-importing their
     heavy deps so the socket-activated wizard process stays light).
     Mirror `nyc_subway.py` (keyless) or `nyc_bus.py` (credentialed).
  2. Registry: append the provider to `REGISTRY` below (provider ids
     must be unique; they key `by_id` and the wizard card dispatch).
  3. Wizard card dispatch: add an `elif p.id == "<slug>":` branch in
     `jasper.web.transit_page.index_html` (next to the existing
     `nyc_subway` / `nyc_bus` / `citibike` cases). The unknown-id
     fallback there renders a "no UI yet" placeholder so the page
     still works while a contributor wires the rest up.
  4. Bespoke card renderer: write the `_<slug>_card_html(p, state, coords)`
     function that item 3 dispatches to. There is no generic card —
     each provider's is hand-written (`_subway_card_html` has a
     direction radio, `_bus_card_html` has the locked-until-keyed
     flow, `_citibike_card_html` has the live dock/bike snapshot).
     This is the single biggest chunk of new code.
  5. Voice tool factory: add a `make_<slug>_tools(client)` factory
     under `jasper/tools/<slug>.py` (what `make_tools` lazy-imports).
     The tool's docstring is what the LLM reads — match the
     subway/bus docstring shape.
  6. Runtime client class: the `<Slug>Client` that item 5 wraps and
     `build_client` constructs (mirror `jasper/transit/subway.py`,
     `jasper/transit/bus.py`, `jasper/transit/citibike.py`). Owns the live
     arrival/status fetch. If it holds a connection pool, give it an
     `aclose()` — the daemon closes every built transit client on
     shutdown, duck-typed, so a pool is reclaimed with no daemon edit.
Items 1+2 are the pure-data part the `REGISTRY` abstraction
buys you (and items 1+2 are ALL the daemon needs — no `voice/wake_loop.py`
edit). Items 3-6 are bespoke (UI cards + the per-provider tool/client
surface): there's no clean way to fold them into deeper abstractions
without baking provider kind everywhere, so the explicit per-provider
cost beats the abstraction tax.
"""
from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass

from .base import (
    BoundingBox,
    CredentialSpec,
    ProviderKind,
    Stop,
    TransitError,
    TransitProvider,
    haversine_miles,
)
from .providers import citibike as citibike_provider, nyc_bus, nyc_subway

logger = logging.getLogger(__name__)


# Provider order is the wizard display order.
REGISTRY: tuple[TransitProvider, ...] = (
    nyc_subway.PROVIDER, nyc_bus.PROVIDER, citibike_provider.PROVIDER,
)


@dataclass(frozen=True)
class ActiveTransit:
    """The live transit surface — what `active_transit` hands the voice
    daemon.

    A *managed result*: it owns the built clients and closes them via
    `aclose()`, so the daemon treats transit as one subsystem with a
    lifecycle instead of reaching into individual clients. That keeps the
    cleanup contract here, in the transit layer — the daemon never learns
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

    Adding a city needs no edit here — it flows entirely from the new
    provider's own `build_client`/`make_tools`, so the daemon never grows a
    per-provider branch, cleanup included (a provider that owns a pool just
    grows an `aclose` method and is closed for free)."""
    tools: list = []
    clients: list = []
    provider_ids: list[str] = []
    for provider in REGISTRY:
        # Build each provider independently and behind a guard. The voice
        # daemon calls this at startup BEFORE its main try/except, and
        # make_tools() lazily imports each provider's tool factory — so a
        # broken provider (ImportError in a tool module, a client
        # constructor that raises) would otherwise propagate out of run()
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
        # Track the client for cleanup before make_tools, so a pooled
        # client whose make_tools then raises is still closed on shutdown.
        clients.append(client)
        provider_ids.append(pid)
        try:
            tools.extend(provider.make_tools(client))
        except Exception:  # noqa: BLE001
            logger.exception(
                "transit provider %s make_tools failed; skipping its tools",
                pid,
            )
    return ActiveTransit(
        tools=tools, configured=bool(tools), clients=clients,
        provider_ids=tuple(provider_ids),
    )


def by_id(provider_id: str) -> TransitProvider | None:
    """Lookup a registered provider by short id ("nyc_subway")."""
    for p in REGISTRY:
        if p.id == provider_id:
            return p
    return None


def covering(lat: float, lon: float) -> tuple[TransitProvider, ...]:
    """Providers whose bounding box includes (lat, lon).

    Cheap, IO-free first-pass filter. The wizard runs this immediately
    after geocoding to decide which provider cards to render; providers
    that DON'T cover get muted to a "no support for your area" notice.
    """
    return tuple(p for p in REGISTRY if p.bbox.includes(lat, lon))


def all_env_keys() -> tuple[str, ...]:
    """Every env variable owned by any registered provider, in stable
    order. The wizard consumes this directly to write
    /var/lib/jasper/transit.env; there is no separate installer copy."""
    seen: list[str] = []
    for p in REGISTRY:
        for k in p.env_keys:
            if k not in seen:
                seen.append(k)
    return tuple(seen)


__all__ = [
    "ActiveTransit",
    "BoundingBox",
    "CredentialSpec",
    "ProviderKind",
    "REGISTRY",
    "Stop",
    "TransitError",
    "TransitProvider",
    "active_transit",
    "all_env_keys",
    "by_id",
    "covering",
    "haversine_miles",
]
