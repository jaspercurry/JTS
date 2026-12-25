# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Address to lat/lon via OpenStreetMap: Nominatim first, Photon on failure.

Both are keyless, so no user registers for a maps key. Nominatim policy: at
most 1 request per second, one thread, a descriptive User-Agent, no
autocomplete (https://operations.osmfoundation.org/policies/nominatim/); the
rate limit is process-wide. Addresses go to OSM or Komoot servers but are
never persisted; only the coordinates are stored.
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

from jasper.platform.log_event import log_event

# The socket-activated /assistant/transit/ and /assistant/weather/ wizards import
# this module and must stay light, so httpx is imported where it is used.
if TYPE_CHECKING:
    import httpx

logger = logging.getLogger(__name__)


# Nominatim policy requires a User-Agent that identifies the application; the
# repo URL lets OSMF reach the project.
USER_AGENT = (
    "JTS-Speaker/1.0 (https://github.com/jaspercurry/JTS) "
    "open-source smart-speaker setup"
)

NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
PHOTON_URL = "https://photon.komoot.io/api/"
HTTP_TIMEOUT = 6.0

# The documented Nominatim ceiling, enforced process-wide.
_RATE_LIMIT_SEC = 1.0


@dataclass(frozen=True)
class GeocodeResult:
    lat: float
    lon: float
    display_name: str
    source: str  # "nominatim" | "photon" | "cache"


class GeocodeError(Exception):
    """Both geocoders failed or returned no match. One failure mode by design:
    the fix is always "try again, or enter coords manually"."""


_rate_lock = threading.Lock()
_last_call_mono = 0.0
_cache: dict[str, GeocodeResult] = {}


def _throttle() -> None:
    """Keep successive Nominatim calls ≥ 1 s apart. `_rate_lock` is held across
    the sleep on purpose: the policy is "single thread", not "1 req/sec per
    thread"."""
    global _last_call_mono
    with _rate_lock:
        elapsed = time.monotonic() - _last_call_mono
        wait = _RATE_LIMIT_SEC - elapsed
        if wait > 0:
            time.sleep(wait)
        _last_call_mono = time.monotonic()


def _normalise(query: str) -> str:
    return " ".join(query.lower().split())


def geocode(query: str, *, http: httpx.Client | None = None) -> GeocodeResult:
    """Cache, then Nominatim, then Photon. Raises GeocodeError when both fail.
    The cache is process-wide, so a wizard's redirect-after-save doesn't burn
    rate budget."""
    query = query.strip()
    if not query:
        raise GeocodeError("address is empty")
    key = _normalise(query)
    cached = _cache.get(key)
    if cached is not None:
        return GeocodeResult(
            lat=cached.lat,
            lon=cached.lon,
            display_name=cached.display_name,
            source="cache",
        )

    import httpx  # lazy: see the note at the top

    owns_client = http is None
    client = http or httpx.Client(
        timeout=HTTP_TIMEOUT, headers={"User-Agent": USER_AGENT},
    )
    try:
        try:
            result = _nominatim(query, client)
        except GeocodeError as nominatim_err:
            log_event(
                logger,
                "transit.geocode.fallback",
                source="nominatim",
                reason=repr(str(nominatim_err)),
            )
            try:
                result = _photon(query, client)
            except GeocodeError as photon_err:
                # Chained to photon_err; nominatim_err is in the message text.
                log_event(
                    logger,
                    "transit.geocode.error",
                    nominatim=repr(str(nominatim_err)),
                    photon=repr(str(photon_err)),
                    level=logging.WARNING,
                )
                raise GeocodeError(
                    f"couldn't find that address. "
                    f"(nominatim: {nominatim_err}; photon: {photon_err})"
                ) from photon_err
    finally:
        if owns_client:
            client.close()

    log_event(
        logger,
        "transit.geocode.ok",
        source=result.source,
    )
    _cache[key] = result
    return result


def _nominatim(query: str, client: httpx.Client) -> GeocodeResult:
    import httpx  # lazy: see the note at the top

    _throttle()
    try:
        r = client.get(
            NOMINATIM_URL,
            params={
                "q": query,
                "format": "json",
                "limit": 1,
                "addressdetails": 0,
            },
        )
        r.raise_for_status()
        data = r.json()
    except (httpx.HTTPError, ValueError) as e:
        raise GeocodeError(f"nominatim request failed: {e}") from e
    if not data:
        raise GeocodeError("no match")
    hit = data[0]
    try:
        return GeocodeResult(
            lat=float(hit["lat"]),
            lon=float(hit["lon"]),
            display_name=str(hit.get("display_name") or query),
            source="nominatim",
        )
    except (KeyError, TypeError, ValueError) as e:
        raise GeocodeError(f"nominatim returned malformed result: {e}") from e


def _photon(query: str, client: httpx.Client) -> GeocodeResult:
    import httpx  # lazy: see the note at the top

    try:
        r = client.get(PHOTON_URL, params={"q": query, "limit": 1})
        r.raise_for_status()
        data = r.json()
    except (httpx.HTTPError, ValueError) as e:
        raise GeocodeError(f"photon request failed: {e}") from e
    features = data.get("features") or []
    if not features:
        raise GeocodeError("no match")
    feat = features[0]
    coords = feat.get("geometry", {}).get("coordinates") or []
    # Photon uses GeoJSON convention: [lon, lat].
    if len(coords) != 2:
        raise GeocodeError("photon returned malformed coordinates")
    try:
        lon = float(coords[0])
        lat = float(coords[1])
    except (TypeError, ValueError) as e:
        raise GeocodeError("photon returned non-numeric coordinates") from e
    props = feat.get("properties") or {}
    name_parts = [
        str(props.get(k))
        for k in ("name", "street", "city", "state", "country")
        if props.get(k)
    ]
    name = ", ".join(name_parts) or query
    return GeocodeResult(lat=lat, lon=lon, display_name=name, source="photon")


def _reset_cache_for_tests() -> None:
    _cache.clear()
    global _last_call_mono
    _last_call_mono = 0.0
