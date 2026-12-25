# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""NYC MTA bus transit provider; needs a BusTime API key.

Routes per stop come from SIRI stop-monitoring, not the OBA ``routes`` field,
which is GTFS-static and lags real dispatch. The provider is stateless: the
wizard passes the key per call, so an unsaved key can be tested without disk
IO.
"""
from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import TYPE_CHECKING

# Every process that builds `jasper.transit.registry` imports this module,
# including the socket-activated wizards, which must stay light, so httpx is
# imported where it is used.
if TYPE_CHECKING:
    import httpx

from jasper.platform.log_event import log_event
from jasper.platform.secret_redaction import redact_secrets
from ..base import CredentialSpec, ProviderKind, Stop, TransitError, haversine_miles
from ._nyc import NYC_BBOX

logger = logging.getLogger(__name__)


BUSTIME_BASE = "https://bustime-classic.mta.info/api/where"
BUSTIME_SIRI_URL = (
    "https://bustime-classic.mta.info/api/siri/stop-monitoring.json"
)
HTTP_TIMEOUT = 4.0

# A 0.01° span is ~1 km at NYC latitudes: plenty of candidates in Manhattan, and
# a response under ~30 KB.
DEFAULT_LAT_SPAN = 0.01
DEFAULT_LON_SPAN = 0.01

CREDENTIAL = CredentialSpec(
    env_key="JASPER_MTA_BUSTIME_KEY",
    label="MTA BusTime API key",
    help_url="https://register.developer.obanyc.com/",
    placeholder="paste your key after approval (~30 min)",
)


class _NycBus:
    id = "nyc_bus"
    label = "NYC Bus"
    kind: ProviderKind = "bus"
    help_url = "https://bustime.mta.info/wiki/Developers/Index"
    bbox = NYC_BBOX
    env_keys = (
        "JASPER_MTA_BUSTIME_KEY",
        # "id|label,id|label". Opposing-direction stops at one intersection have
        # distinct MTA stop IDs, so they are two entries.
        "JASPER_BUS_STOPS",
    )
    credentials = (CREDENTIAL,)

    def __init__(self, http: httpx.Client | None = None) -> None:
        # A TEST-ONLY seam. None builds a short-lived client per call, so nothing
        # leaks across the 10-min wizard idle window.
        self._http = http

    def _client(self) -> tuple[httpx.Client, bool]:
        """(client, owns); owns=True means the caller must close it."""
        if self._http is not None:
            return self._http, False
        import httpx  # lazy: see the note at the top
        return httpx.Client(timeout=HTTP_TIMEOUT), True

    def find_stops_near(
        self,
        lat: float,
        lon: float,
        *,
        credentials: dict[str, str] | None = None,
        count: int = 5,
    ) -> list[Stop]:
        key = (credentials or {}).get(CREDENTIAL.env_key, "").strip()
        if not key:
            raise TransitError("MTA BusTime API key required")
        import httpx  # lazy: see the note at the top
        params: dict[str, str | float] = {
            "key": key,
            "lat": f"{lat:.6f}",
            "lon": f"{lon:.6f}",
            "latSpan": DEFAULT_LAT_SPAN,
            "lonSpan": DEFAULT_LON_SPAN,
        }
        c, owns = self._client()
        try:
            r = c.get(
                f"{BUSTIME_BASE}/stops-for-location.json", params=params,
            )
            r.raise_for_status()
            data = r.json()
        except httpx.HTTPError as e:
            # `e` may stringify with the full URL including ?key=…, and this
            # message reaches the wizard's error banner, which any LAN viewer can
            # see.
            raise TransitError(f"BusTime request failed: {redact_secrets(str(e))}")
        except ValueError as e:
            raise TransitError(f"BusTime returned non-JSON: {redact_secrets(str(e))}")
        finally:
            if owns:
                c.close()

        # OBA envelope: {code, data: {stops, references: {routes}}}.
        body = (data or {}).get("data") or {}
        if isinstance(body, list):
            # Older OBA deployments returned a bare list.
            body = {"stops": body, "references": {}}
        raw_stops = body.get("stops") or []
        route_map = {
            r.get("id"): r.get("shortName") or r.get("longName") or r.get("id")
            for r in (body.get("references", {}).get("routes") or [])
        }

        # (distance, stop_id, name, lat, lon, route_short_names, direction)
        ranked: list[tuple[float, str, str, float, float, list[str], str]] = []
        for s in raw_stops:
            sid = str(s.get("id") or "").strip()
            if not sid:
                # An empty stop_id would make the daemon look up routes by empty
                # string forever.
                continue
            try:
                slat = float(s["lat"])
                slon = float(s["lon"])
            except (KeyError, TypeError, ValueError):
                continue
            d = haversine_miles(lat, lon, slat, slon)
            # OBA shapes vary: `routeIds` is a list of ids for route_map;
            # `routes`, which MTA's BusTime actually returns, is a list of dicts
            # with their own shortName.
            route_entries = s.get("routeIds") or s.get("routes") or []
            short_names: list[str] = []
            for r in route_entries:
                if isinstance(r, str):
                    short_names.append(str(route_map.get(r) or r).strip())
                elif isinstance(r, dict):
                    short_names.append(str(
                        r.get("shortName") or r.get("longName") or r.get("id") or ""
                    ).strip())
            short_names = [n for n in short_names if n]
            name = str(s.get("name") or sid)
            direction_hint = str(s.get("direction") or "").strip()
            ranked.append((d, sid, name, slat, slon, short_names, direction_hint))
        ranked.sort(key=lambda t: t[0])

        results: list[Stop] = []
        for d, sid, name, slat, slon, short_names, direction_hint in ranked[:count]:
            display = name
            if direction_hint:
                display += f" ({direction_hint})"
            if short_names:
                display += f" — {'/'.join(short_names)}"
            results.append(Stop(
                stop_id=sid,
                display_name=display,
                lat=slat, lon=slon,
                distance_mi=d,
                lines=tuple(short_names),
                direction_hint=direction_hint,
                name=name,
            ))
        return results

    def enumerate_live_routes(
        self,
        stop_id: str,
        *,
        credentials: dict[str, str] | None = None,
    ) -> tuple[str, ...]:
        """Distinct `PublishedLineName` values SIRI shows at a stop now, or ()
        on any failure, when the wizard falls back to the OBA `routes` field.

        OBA `stops-for-location` returns only GTFS-static routes, which lag
        real dispatch: a stop that serves B35 and B70 may show as B35 only."""
        key = (credentials or {}).get(CREDENTIAL.env_key, "").strip()
        if not key or not stop_id:
            return ()
        import httpx  # lazy: see the note at the top
        bare = stop_id.removeprefix("MTA_").strip()
        params = {
            "key": key,
            "MonitoringRef": bare,
            "OperatorRef": "MTA",
        }
        c, owns = self._client()
        try:
            r = c.get(BUSTIME_SIRI_URL, params=params)
            r.raise_for_status()
            data = r.json()
        except (httpx.HTTPError, ValueError) as e:
            log_event(
                logger,
                "transit.bus.siri_probe.error",
                stop=bare,
                err=redact_secrets(str(e)),
            )
            return ()
        finally:
            if owns:
                c.close()

        sd = (
            (data or {}).get("Siri", {})
            .get("ServiceDelivery", {})
            .get("StopMonitoringDelivery") or [{}]
        )[0]
        visits = sd.get("MonitoredStopVisit") or []
        seen: list[str] = []  # preserve first-seen order for determinism
        for v in visits:
            journey = v.get("MonitoredVehicleJourney") or {}
            name = str(journey.get("PublishedLineName") or "").strip()
            if name and name not in seen:
                seen.append(name)
        return tuple(seen)

    def validate_credentials(
        self, credentials: dict[str, str],
    ) -> dict[str, str] | None:
        value = (credentials.get(CREDENTIAL.env_key) or "").strip()
        unknown_keys = set(credentials) - {CREDENTIAL.env_key}
        if unknown_keys:
            raise NotImplementedError(
                f"nyc_bus only owns {CREDENTIAL.env_key!r}; "
                f"got unknown {sorted(unknown_keys)}"
            )
        if not value:
            return {CREDENTIAL.env_key: "key is empty"}

        import httpx  # lazy: see the note at the top
        c, owns = self._client()
        try:
            r = c.get(
                f"{BUSTIME_BASE}/agencies-with-coverage.json",
                params={"key": value},
            )
        except httpx.HTTPError as e:
            scrubbed = redact_secrets(str(e))
            log_event(
                logger,
                "transit.bus.validate.error",
                err=scrubbed,
                level=logging.WARNING,
            )
            return {CREDENTIAL.env_key: f"BusTime unreachable: {scrubbed}"}
        finally:
            if owns:
                c.close()
        # A transient infra issue or an auth reject: the user can only retry.
        if r.status_code != 200:
            log_event(
                logger,
                "transit.bus.validate.rejected",
                status=r.status_code,
            )
            return {CREDENTIAL.env_key: f"BusTime returned HTTP {r.status_code}"}
        try:
            data = r.json()
        except ValueError:
            return {CREDENTIAL.env_key: "BusTime returned non-JSON response"}
        # OBA wraps responses with a numeric code; 200 = ok.
        if data.get("code") != 200:
            return {CREDENTIAL.env_key: "BusTime rejected the key"}
        return None

    def build_client(self, env: Mapping[str, str]) -> object | None:
        from ..bus import BusClient, parse_bus_stops  # lazy: keep wizard light

        stops = tuple(parse_bus_stops(env.get("JASPER_BUS_STOPS", "")))
        api_key = env.get("JASPER_MTA_BUSTIME_KEY", "")
        if not (stops and api_key):
            return None
        return BusClient(
            stop_ids=[sid for sid, _ in stops],
            api_key=api_key,
            stop_labels={sid: label for sid, label in stops if label},
        )


PROVIDER = _NycBus()
