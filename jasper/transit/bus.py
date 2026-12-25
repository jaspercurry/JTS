# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""NYC MTA bus real-time arrivals via the BusTime SIRI API (no fallback source).

SIRI stop-monitoring takes one ``MonitoringRef`` per call and has no batch
endpoint, so each configured stop is fetched in parallel and cached on its
own. ``ExpectedArrivalTime`` is ISO 8601 wall-clock time.
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

# The transit wizard and doctor import `parse_bus_stops` without doing I/O, so
# they must not load httpx.
if TYPE_CHECKING:
    import httpx

from jasper.platform.log_event import log_event
from jasper.platform.secret_redaction import redact_secrets
from .base import TransitError

logger = logging.getLogger(__name__)


BUSTIME_URL = (
    "https://bustime-classic.mta.info/api/siri/stop-monitoring.json"
)
BUSTIME_AGENT = "jts-jasper/1.0"
BUSTIME_TIMEOUT = 3.0

# Voice queries cluster (user asks twice in 10s) and SIRI updates every ~30s.
CACHE_WINDOW_SEC = 20

# SIRI keeps showing a bus for a brief grace period after it passes, and "next
# bus" must never include one that already left. 30 s absorbs clock skew.
PAST_GRACE_SEC = 30

# Fits a one-sentence voice answer.
DEFAULT_LIMIT = 4


@dataclass
class BusArrival:
    route: str                  # "B35", "B70" — short name, voice-friendly
    destination: str            # raw DestinationName from MTA
    minutes_from_now: int       # rounded, never negative
    presentable_distance: str   # "approaching" / "0.7 miles away" / etc.
    stops_from_call: int | None  # numeric stops away if available
    stop_id: str                # bare numeric (no MTA_ prefix)
    stop_label: str             # e.g., "7 Av/42 St eastbound"

    def as_dict(self) -> dict:
        return {
            "route": self.route,
            "destination": self.destination,
            "minutes_from_now": self.minutes_from_now,
            "presentable_distance": self.presentable_distance,
            "stops_from_call": self.stops_from_call,
            "stop_id": self.stop_id,
            "stop_label": self.stop_label,
        }


def parse_bus_stops(raw: str) -> list[tuple[str, str]]:
    """JASPER_BUS_STOPS as (stop_id, label) pairs.

    Comma-separated `id|label`; the label is optional. MTA stop names don't
    contain `|` or `,`, and the wizard sanitises labels on save.
    """
    out: list[tuple[str, str]] = []
    for token in (raw or "").split(","):
        token = token.strip()
        if not token:
            continue
        if "|" in token:
            sid, _, label = token.partition("|")
            out.append((sid.strip(), label.strip()))
        else:
            out.append((token, ""))
    return out


class BusClient:
    """SIRI arrivals across one or more configured bus stops. Tests inject
    `http` and `clock`."""

    def __init__(
        self,
        stop_ids: list[str],
        api_key: str,
        stop_labels: dict[str, str] | None = None,
        http: httpx.AsyncClient | None = None,
        clock=None,
    ) -> None:
        # SIRI's MonitoringRef doesn't accept the OBA "MTA_" prefix, but OBA
        # responses and physical bus-stop signs show it, so config accepts both.
        normalised: list[str] = []
        for sid in stop_ids or []:
            s = (sid or "").strip().removeprefix("MTA_")
            if s:
                normalised.append(s)
        self._stop_ids: tuple[str, ...] = tuple(normalised)
        self._stop_labels: dict[str, str] = {
            (k or "").strip().removeprefix("MTA_"): (v or "").strip()
            for k, v in (stop_labels or {}).items()
        }
        self._api_key = api_key
        self._owns_http = http is None
        if http is None:
            import httpx  # lazy: wizard and doctor import this module without I/O
            http = httpx.AsyncClient(timeout=BUSTIME_TIMEOUT)
        self._http = http
        self._clock = clock or (lambda: datetime.now().astimezone())
        # Normalised stop_id -> (mono_ts, arrivals).
        self._cache: dict[str, tuple[float, list[BusArrival]]] = {}

    async def aclose(self) -> None:
        if self._owns_http:
            await self._http.aclose()

    @property
    def stop_ids(self) -> tuple[str, ...]:
        """Normalised stop ids, in configured order."""
        return self._stop_ids

    @property
    def enabled(self) -> bool:
        return bool(self._stop_ids and self._api_key)

    def label_for(self, stop_id: str) -> str:
        """Label for a bare or MTA_-prefixed id; the bare id when it has none."""
        bare = (stop_id or "").strip().removeprefix("MTA_")
        return self._stop_labels.get(bare) or bare

    async def get_arrivals(
        self, route: str = "", limit: int = DEFAULT_LIMIT,
    ) -> list[BusArrival]:
        """Upcoming arrivals across all configured stops, by ETA ascending,
        capped at `limit`. `route` filters to one short name like 'B35'.

        Raises `TransitError` when EVERY configured stop failed and none had a
        cache to serve. An empty list means at least one stop answered ("no
        buses coming")."""
        if not self.enabled:
            return []

        tasks = [
            self._fetch_for_stop_cached(sid) for sid in self._stop_ids
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        arrivals: list[BusArrival] = []
        served = 0
        for r in results:
            if isinstance(r, BaseException):
                # _fetch_for_stop already logged the cause.
                continue
            served += 1
            arrivals.extend(r)

        # Total outage: must not be narrated as "no buses".
        if served == 0:
            log_event(
                logger,
                "transit.bus.arrivals.error",
                stops=len(self._stop_ids),
                reason="all-stops-failed",
                level=logging.WARNING,
            )
            raise TransitError("the MTA bus feed is unreachable")

        if route:
            target = route.strip().upper()
            arrivals = [a for a in arrivals if a.route.upper() == target]

        arrivals.sort(key=lambda a: a.minutes_from_now)
        return arrivals[:limit]

    async def _fetch_for_stop_cached(self, stop_id: str) -> list[BusArrival]:
        """Fresh cache, else a fetch. When the upstream fails, serve the stale
        cache, or raise `TransitError` when there is none.

        A failed fetch (None) never writes the cache, so the next call retries
        instead of serving a confident empty list for the whole window."""
        now_mono = time.monotonic()
        cached = self._cache.get(stop_id)
        if cached is not None and now_mono - cached[0] < CACHE_WINDOW_SEC:
            return cached[1]
        arrivals = await self._fetch_for_stop(stop_id)
        if arrivals is None:
            if cached is not None:
                return cached[1]
            raise TransitError(f"BusTime fetch failed for stop {stop_id}")
        self._cache[stop_id] = (now_mono, arrivals)
        return arrivals

    async def _fetch_for_stop(self, stop_id: str) -> list[BusArrival] | None:
        import httpx  # lazy: wizard and doctor import this module without I/O

        params = {
            "key": self._api_key,
            "MonitoringRef": stop_id,
            "OperatorRef": "MTA",
        }
        headers = {"User-Agent": BUSTIME_AGENT}
        try:
            r = await self._http.get(BUSTIME_URL, params=params, headers=headers)
            r.raise_for_status()
            data = r.json()
        except httpx.HTTPError as e:
            # httpx.HTTPError repr includes the full URL with ?key=…, which must
            # never land in journalctl.
            log_event(
                logger,
                "transit.bus.fetch.error",
                stop=stop_id,
                err=redact_secrets(repr(e)),
                level=logging.WARNING,
            )
            return None
        except Exception as e:  # noqa: BLE001
            log_event(
                logger,
                "transit.bus.parse.error",
                stop=stop_id,
                err=redact_secrets(repr(e)),
                level=logging.WARNING,
            )
            return None

        return self._parse_siri(data, stop_id)

    def _parse_siri(self, data: dict, stop_id: str) -> list[BusArrival]:
        sd = (
            (data or {}).get("Siri", {})
            .get("ServiceDelivery", {})
            .get("StopMonitoringDelivery") or [{}]
        )[0]
        visits = sd.get("MonitoredStopVisit") or []
        now = self._clock()
        label = self.label_for(stop_id)
        out: list[BusArrival] = []
        for v in visits:
            journey = v.get("MonitoredVehicleJourney") or {}
            call = journey.get("MonitoredCall") or {}
            eta_str = call.get("ExpectedArrivalTime")
            if not eta_str:
                continue
            try:
                eta_dt = datetime.fromisoformat(eta_str).astimezone()
            except (TypeError, ValueError):
                continue
            delta_sec = (eta_dt - now).total_seconds()
            if delta_sec < -PAST_GRACE_SEC:
                continue
            mins = max(0, round(delta_sec / 60))
            ext = (call.get("Extensions") or {}).get("Distances") or {}
            out.append(BusArrival(
                route=str(journey.get("PublishedLineName") or "?"),
                destination=str(journey.get("DestinationName") or "").strip(),
                minutes_from_now=mins,
                presentable_distance=str(ext.get("PresentableDistance") or ""),
                stops_from_call=ext.get("StopsFromCall"),
                stop_id=stop_id,
                stop_label=label,
            ))
        out.sort(key=lambda a: a.minutes_from_now)
        log_event(
            logger,
            "transit.bus.fetch.ok",
            stop=stop_id,
            arrivals=len(out),
        )
        return out
