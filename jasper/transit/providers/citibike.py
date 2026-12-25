# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Citi Bike transit provider (keyless GBFS): the wizard's nearest-stations adapter.

One network covers NYC, Jersey City and Hoboken. Other GBFS systems from the
same operator each get their own provider module, not a parameter
(ADR-0167).
"""
from __future__ import annotations

import logging
from collections.abc import Mapping

from jasper.platform.env_load import parse_bool_value
from .. import citibike
from ..base import BoundingBox, ProviderKind, Stop, haversine_miles

logger = logging.getLogger(__name__)


# A generous rectangle, the Verrazzano bridge up to Inwood and west to Jersey
# City/Hoboken: over-coverage only shows a "no nearby stations" line.
CITIBIKE_BBOX = BoundingBox(
    lat_min=40.62, lat_max=40.83,
    lon_min=-74.10, lon_max=-73.85,
)


class _CitiBike:
    id = "citibike"
    label = "Citi Bike"
    kind: ProviderKind = "bike"
    help_url = "https://citibikenyc.com/system-data"
    bbox = CITIBIKE_BBOX
    env_keys = (
        # Same format as JASPER_BUS_STOPS.
        "JASPER_CITIBIKE_STATIONS",
        # "1" suppresses classic-bike counts in voice answers. Global, not
        # per-station, by the owner's choice.
        "JASPER_CITIBIKE_EBIKE_ONLY",
    )
    credentials = ()  # GBFS is public; no key needed.

    def find_stops_near(
        self,
        lat: float,
        lon: float,
        *,
        credentials: dict[str, str] | None = None,
        count: int = 10,
    ) -> list[Stop]:
        info = citibike.fetch_feed(citibike.STATION_INFO_URL, citibike.INFO_TTL_SECONDS)
        status = citibike.fetch_feed(citibike.STATION_STATUS_URL, citibike.STATUS_TTL_SECONDS)
        status_by_id = {
            s["station_id"]: s
            for s in (status.get("data") or {}).get("stations", [])
            if isinstance(s, dict) and "station_id" in s
        }
        ranked: list[tuple[float, Stop]] = []
        for s in (info.get("data") or {}).get("stations", []):
            if not isinstance(s, dict):
                continue
            try:
                sid = str(s["station_id"])
                slat = float(s["lat"])
                slon = float(s["lon"])
                name = str(s["name"])
            except (KeyError, TypeError, ValueError):
                continue
            st = status_by_id.get(sid)
            if st is None or not bool(st.get("is_installed", 1)):
                continue
            d = haversine_miles(lat, lon, slat, slon)
            bikes = int(st.get("num_bikes_available", 0) or 0)
            ebikes = int(st.get("num_ebikes_available", 0) or 0)
            docks = int(st.get("num_docks_available", 0) or 0)
            classic = max(0, bikes - ebikes)
            # Informational only: the live tool re-fetches at every query.
            snapshot = f"{classic} classic, {ebikes} e-bikes, {docks} docks"
            ranked.append((d, Stop(
                stop_id=sid,
                display_name=name,
                lat=slat, lon=slon,
                distance_mi=d,
                lines=(snapshot,),
                name=name,
            )))
        ranked.sort(key=lambda t: t[0])
        return [stop for _, stop in ranked[:count]]

    def validate_credentials(
        self, credentials: dict[str, str],
    ) -> dict[str, str] | None:
        # Reported as rejected rather than raised, as every keyless provider does.
        return {k: "citibike is keyless" for k in credentials} or None

    def build_client(self, env: Mapping[str, str]) -> object | None:
        stations = list(citibike.parse_saved_stations(env.get("JASPER_CITIBIKE_STATIONS", "")))
        if not stations:
            return None
        ebike_only = parse_bool_value(
            env.get("JASPER_CITIBIKE_EBIKE_ONLY"),
        ) is True
        return citibike.CitiBikeClient(saved_stations=stations, ebike_only=ebike_only)


PROVIDER = _CitiBike()
