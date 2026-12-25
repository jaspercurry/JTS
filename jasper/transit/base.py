# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Shared types for the transit-provider registry.

Keep this file as small as the contract: provider-specific parsing belongs in
the provider module, wizard-specific code in ``jasper.web.transit_setup``.
"""
from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal, Protocol, runtime_checkable


# Declared by every provider but read by nothing yet: wizard card dispatch is by
# `p.id`. Open set.
ProviderKind = Literal["subway", "bus", "rail", "ferry", "bike", "metro"]


@dataclass(frozen=True)
class BoundingBox:
    """Lat/lon rectangle: a cheap first-pass coverage check before the network
    stop lookup. The wizard then drops a provider whose nearest stop is too far
    away."""

    lat_min: float
    lat_max: float
    lon_min: float
    lon_max: float

    def includes(self, lat: float, lon: float) -> bool:
        return (
            self.lat_min <= lat <= self.lat_max
            and self.lon_min <= lon <= self.lon_max
        )


@dataclass(frozen=True)
class CredentialSpec:
    """One credential for live queries; the wizard renders one input per spec.
    A provider with empty `credentials` is keyless."""

    env_key: str         # e.g. "JASPER_MTA_BUSTIME_KEY"
    label: str           # human-readable input label
    help_url: str        # where to obtain one
    placeholder: str = ""


@dataclass(frozen=True)
class Stop:
    """One stop returned by `find_stops_near`.

    `lines` is overloaded; a new provider follows the convention its card
    renderer expects:

      - nyc_subway, nyc_bus: one route id per element (`("D", "N", "R")`,
        `("B70", "B35")`). The bus card unions it with the SIRI-probed routes.
      - citibike: a SINGLE display string, e.g.
        `("3 classic, 2 e-bikes, 5 docks",)`.

    Empty means "not applicable" or "couldn't determine".

    `direction_hint` (e.g. "Northbound" on a bus stop) shows in the wizard only.
    """

    stop_id: str
    display_name: str
    lat: float
    lon: float
    distance_mi: float
    lines: tuple[str, ...] = field(default_factory=tuple)
    direction_hint: str = ""
    # Raw name as the source reports it ("7 AV/42 ST"). The wizard clusters
    # opposing-direction stops by it: MTA gives both sides the same name. Empty =
    # the provider exposes no name.
    name: str = ""


class TransitError(Exception):
    """Provider-side failure (credential rejected, upstream down, malformed
    response). The wizard shows the message to the user."""


@runtime_checkable
class TransitProvider(Protocol):
    """Structural type every provider satisfies.

    `id` is the short slug used in URLs and form fields ("nyc_subway").
    `env_keys` names every variable this provider owns; the wizard writes them
    to its env file.
    """

    id: str
    label: str
    help_url: str
    bbox: BoundingBox

    # Properties, so providers may declare narrower literals and tuples.
    @property
    def kind(self) -> ProviderKind: ...

    @property
    def env_keys(self) -> tuple[str, ...]: ...

    @property
    def credentials(self) -> tuple[CredentialSpec, ...]: ...

    def find_stops_near(
        self,
        lat: float,
        lon: float,
        *,
        credentials: dict[str, str] | None = None,
        count: int = 5,
    ) -> list[Stop]:
        """Up to `count` nearest stops, by distance ascending.

        `credentials` carries the user's pasted values keyed by env_key, so a
        freshly-typed key can be tested before it is written to disk.

        Raises `TransitError` for bad credentials or a dead upstream; an empty
        list means there are no stops nearby."""
        ...

    def validate_credentials(
        self, credentials: dict[str, str],
    ) -> dict[str, str] | None:
        """None on success, or `{env_key: error_message}` per rejected
        credential. A dict because some providers (London TfL) need two
        credentials that cannot be tested one by one.

        Pick a low-cost endpoint, and return error messages rather than raise:
        the wizard shows the error and lets the user retry. Unknown env_keys are
        a programming error and may raise `NotImplementedError`."""
        ...

    def build_client(self, env: Mapping[str, str]) -> object | None:
        """The provider's runtime client when its mode is configured, else None.

        Takes the raw env MAPPING (the daemon passes `os.environ`) and parses
        its OWN `env_keys`, so a new provider or city needs no edit to
        `jasper/voice/config.py`. Use the canonical parsers
        (`jasper.transit.bus.parse_bus_stops`,
        `jasper.transit.citibike.parse_saved_stations`).

        LAZY-import the client inside the method: the socket-activated
        /assistant/transit/ wizard imports the discovery layer and must not load
        the voice-runtime stack."""
        ...


_EARTH_RADIUS_MI = 3958.8  # WGS84 mean radius


def haversine_miles(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in miles. The spherical-earth error is well under
    0.5% within a metro area."""
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = phi2 - phi1
    dlambda = math.radians(lon2 - lon1)
    a = (
        math.sin(dphi / 2) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    )
    return 2 * _EARTH_RADIUS_MI * math.asin(math.sqrt(a))
