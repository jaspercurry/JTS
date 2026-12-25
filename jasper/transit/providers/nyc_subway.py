# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""NYC Subway transit provider (keyless, backed by the bundled stations CSV).

``find_stops_near`` is an O(N) haversine sort over about 500 stations, well
under a millisecond on a Pi 5, so a spatial index would be premature.
"""
from __future__ import annotations

import logging
from collections.abc import Mapping

from .._mta_stations import Station, load_stations
from ..base import ProviderKind, Stop, haversine_miles
from ._nyc import NYC_BBOX

logger = logging.getLogger(__name__)


_BOROUGH_DISPLAY = {
    "Bk": "Brooklyn",
    "Bx": "Bronx",
    "M": "Manhattan",
    "Q": "Queens",
    "SI": "Staten Island",
}


# Haversine ranking needs lat/lon, so rows without them are filtered out at module
# import.
_STATIONS: tuple[tuple[Station, float, float], ...] = tuple(
    (s, s.lat, s.lon)
    for s in load_stations()
    if s.lat is not None and s.lon is not None
)


def _format_display(s: Station) -> str:
    """Line and borough disambiguate co-named stations: ~20 pairs of stations
    share a name across boroughs."""
    lines_label = "/".join(s.lines) if s.lines else "—"
    borough_label = _BOROUGH_DISPLAY.get(s.borough, s.borough)
    return f"{s.name} ({lines_label} — {borough_label})"


class _NycSubway:
    id = "nyc_subway"
    label = "NYC Subway"
    kind: ProviderKind = "subway"
    help_url = (
        "https://data.ny.gov/Transportation/MTA-Subway-Stations/39hk-dx4f"
    )
    bbox = NYC_BBOX
    env_keys = (
        "JASPER_SUBWAY_STATION_ID",
        "JASPER_SUBWAY_DEFAULT_DIRECTION",
    )
    credentials = ()  # keyless

    def find_stops_near(
        self,
        lat: float,
        lon: float,
        *,
        credentials: dict[str, str] | None = None,
        count: int = 5,
    ) -> list[Stop]:
        distances = [
            (haversine_miles(lat, lon, s_lat, s_lon), s, s_lat, s_lon)
            for s, s_lat, s_lon in _STATIONS
        ]
        distances.sort(key=lambda t: t[0])
        results: list[Stop] = []
        for d, s, s_lat, s_lon in distances[:count]:
            results.append(Stop(
                stop_id=s.stop_id,
                display_name=_format_display(s),
                lat=s_lat, lon=s_lon,
                distance_mi=d,
                lines=s.lines,
            ))
        return results

    def validate_credentials(
        self, credentials: dict[str, str],
    ) -> dict[str, str] | None:
        # Reported as rejected rather than raised, as every keyless provider does.
        return {k: "nyc_subway is keyless" for k in credentials} or None

    def build_client(self, env: Mapping[str, str]) -> object | None:
        station_id = env.get("JASPER_SUBWAY_STATION_ID", "")
        if not station_id:
            return None
        from ..subway import SubwayClient  # lazy: keep the wizard light

        return SubwayClient(
            station_id, env.get("JASPER_SUBWAY_DEFAULT_DIRECTION", ""),
        )


PROVIDER = _NycSubway()
