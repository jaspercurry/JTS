# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Transit-provider registry: each provider module owns its wizard and voice surfaces.

A new provider is a `jasper.transit.providers.<slug>` module plus its
`REGISTRY` entry, a card in `jasper.web.transit_page`, and a tool factory in
`jasper.tools.transit_pack`; a new city also gets its own tool pack. Providers
lazy-import heavy deps so the socket-activated wizard stays light. See
ADR-0167 and ADR-0459.
"""
from __future__ import annotations

from .base import TransitProvider
from .providers import citibike as citibike_provider, nyc_bus, nyc_subway

# Provider order is the wizard display order.
REGISTRY: tuple[TransitProvider, ...] = (
    nyc_subway.PROVIDER, nyc_bus.PROVIDER, citibike_provider.PROVIDER,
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

