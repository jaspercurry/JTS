# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Citi Bike (NYC, Jersey City, Hoboken) GBFS client: two keyless CDN feeds.

Cache TTLs: station information 1 h, station status 30 s. On a fetch failure
any cached copy, even past its TTL, is served, and the caller discloses the
staleness: an outage degrades the answer rather than silencing it. Sync on
purpose; the voice tool wraps calls in ``asyncio.to_thread``.
"""
from __future__ import annotations

import logging
import threading
import time
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

# The transit wizard and doctor import `parse_saved_stations` without doing I/O,
# so they must not load httpx.
if TYPE_CHECKING:
    import httpx

from jasper.platform.log_event import log_event
from .base import TransitError

logger = logging.getLogger(__name__)


GBFS_BASE = "https://gbfs.citibikenyc.com/gbfs/en"
STATION_INFO_URL = f"{GBFS_BASE}/station_information.json"
STATION_STATUS_URL = f"{GBFS_BASE}/station_status.json"

HTTP_TIMEOUT = 3.0
USER_AGENT = "jts-jasper/1.0"

# The station list changes a handful of times per month. Live counts update
# server-side every ~60 s per the GBFS spec, so 30 s catches every other publish.
INFO_TTL_SECONDS = 3600.0
STATUS_TTL_SECONDS = 30.0

# Normal GBFS publishes every ~60 s and our cache adds ~30 s, so fresh data is
# often 60-180 s old. 10 min is the empirical point where the data is clearly the
# stale copy served after a fetch error.
STALE_AGE_SECONDS = 600.0

@dataclass(frozen=True)
class _CacheEntry:
    timestamp: float          # monotonic clock
    data: dict


_FEED_CACHE: dict[str, _CacheEntry] = {}
_FEED_LOCK = threading.Lock()


def _classify_error(exc: BaseException) -> str:
    import httpx  # lazy: wizard and doctor import this module without I/O

    if isinstance(exc, httpx.TimeoutException):
        return "timeout"
    if isinstance(exc, ValueError):
        return "parse_error"
    if isinstance(exc, httpx.HTTPError):
        return "network"
    return "network"


def _http_get_json(url: str, client: httpx.Client | None) -> dict:
    """Builds and closes a short-lived client when none is injected."""
    owns = client is None
    if client is None:
        import httpx  # lazy: wizard and doctor import this module without I/O
        client = httpx.Client(timeout=HTTP_TIMEOUT)
    try:
        r = client.get(url, headers={"User-Agent": USER_AGENT})
        r.raise_for_status()
        return r.json()
    finally:
        if owns:
            client.close()


def fetch_feed(
    url: str,
    ttl_seconds: float,
    *,
    client: httpx.Client | None = None,
) -> dict:
    """One GBFS feed, cached for `ttl_seconds`. When a fetch fails, serve the
    expired copy (WARN with its age); raise `TransitError` only when there is
    none. `client` is a test seam.
    """
    import httpx  # lazy: wizard and doctor import this module without I/O

    with _FEED_LOCK:
        entry = _FEED_CACHE.get(url)
        if entry is not None and (time.monotonic() - entry.timestamp) < ttl_seconds:
            return entry.data

    try:
        data = _http_get_json(url, client)
    except (httpx.HTTPError, ValueError) as exc:
        outcome = _classify_error(exc)
        # Another caller may have refreshed the cache while we were on the
        # network.
        with _FEED_LOCK:
            stale = _FEED_CACHE.get(url)
        if stale is not None:
            age = time.monotonic() - stale.timestamp
            log_event(
                logger,
                "transit.citibike.fetch.stale",
                url=url,
                outcome=outcome,
                age_seconds=f"{age:.0f}",
                err=exc,
                level=logging.WARNING,
            )
            return stale.data
        log_event(
            logger,
            "transit.citibike.fetch.error",
            url=url,
            outcome=outcome,
            err=exc,
            level=logging.WARNING,
        )
        raise TransitError(f"GBFS request failed: {exc}") from exc

    with _FEED_LOCK:
        _FEED_CACHE[url] = _CacheEntry(timestamp=time.monotonic(), data=data)
    log_event(logger, "transit.citibike.fetch.ok", url=url)
    return data


def parse_saved_stations(raw: str) -> list[tuple[str, str]]:
    """`JASPER_CITIBIKE_STATIONS` as (station_id, label) pairs.

    Comma-separated `id|label`; a bare id is its own label. GBFS station ids are
    UUIDs, which don't contain `|` or `,`, and the wizard sanitises labels on
    save. Entries without an id are skipped.
    """
    out: list[tuple[str, str]] = []
    for token in (raw or "").split(","):
        token = token.strip()
        if not token:
            continue
        if "|" in token:
            sid, _, label = token.partition("|")
            sid = sid.strip()
            label = label.strip() or sid
        else:
            sid = token
            label = token
        if not sid:
            continue
        out.append((sid, label))
    return out


# GBFS names carry abbreviations ("9 Av & 41 St", "4 Ave & E 12 St", "St James
# Pl", where "St" means "Saint"). The realtime LLM emits them verbatim and its TTS
# reads them literally ("41 Street", "W"), so expand them before they reach the
# LLM. Applied in as_dict() only: the stored label stays raw, so it matches the
# Citi Bike website and app.
_SUFFIX_MAP = [
    (re.compile(r"\bAv\b\.?"), "Avenue"),
    (re.compile(r"\bAve\b\.?"), "Avenue"),
    (re.compile(r"\bBlvd\b\.?"), "Boulevard"),
    (re.compile(r"\bBr\b\.?"), "Bridge"),
    (re.compile(r"\bCt\b\.?"), "Court"),
    (re.compile(r"\bDr\b\.?"), "Drive"),
    (re.compile(r"\bExt\b\.?"), "Extension"),
    (re.compile(r"\bHts\b\.?"), "Heights"),
    (re.compile(r"\bLn\b\.?"), "Lane"),
    (re.compile(r"\bPkwy\b\.?"), "Parkway"),
    (re.compile(r"\bPl\b\.?"), "Place"),
    (re.compile(r"\bPlz\b\.?"), "Plaza"),
    (re.compile(r"\bRd\b\.?"), "Road"),
    (re.compile(r"\bSq\b\.?"), "Square"),
    (re.compile(r"\bTer\b\.?"), "Terrace"),
    (re.compile(r"\bTpke\b\.?"), "Turnpike"),
]

# Any standalone W/E/N/S EXCEPT Brooklyn's lettered avenues ("Avenue W", "Ave W",
# "Av W"), which the lookbehinds exclude.
_DIR_MAP = {"W": "West", "E": "East", "N": "North", "S": "South"}
_DIR_PAT = re.compile(r"(?<!Avenue )(?<!Ave )(?<!Av )\b([WENS])\b\.?")

# "St" before a capitalized word is "Saint" (St James), otherwise "Street". The
# Saint substitution must run BEFORE the suffix expansion, or "St James Pl" turns
# into "Street James Place".
_SAINT_PAT = re.compile(r"\bSt\b\.?(?=\s+[A-Z])")
_STREET_PAT = re.compile(r"\bSt\b\.?")

_ORDINAL_PAT = re.compile(
    r"\b(\d+)( (?:Avenue|Street|Place|Boulevard|Parkway|Square|Court|"
    r"Heights|Drive|Plaza|Turnpike|Road|Lane|Terrace|Bridge|Extension))",
)


def _ordinal(n: int) -> str:
    """1 → '1st', 2 → '2nd', 11 → '11th', 21 → '21st'."""
    if 10 <= (n % 100) <= 20:
        suffix = "th"
    else:
        suffix = {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def normalize_station_name(name: str) -> str:
    """Expand GBFS station-name abbreviations for speech. The order of the steps
    matters.

        "9 Ave & 41 St"      → "9th Avenue and 41st Street"
        "Broadway & W 41 St" → "Broadway and West 41st Street"
        "St James Pl"        → "Saint James Place"
        "Avenue W & E 6 St"  → "Avenue W and East 6th Street"
    """
    s = _DIR_PAT.sub(lambda m: _DIR_MAP[m.group(1)], name)
    s = s.replace("&", "and")
    s = _SAINT_PAT.sub("Saint", s)
    for pat, repl in _SUFFIX_MAP:
        s = pat.sub(repl, s)
    s = _STREET_PAT.sub("Street", s)
    s = _ORDINAL_PAT.sub(
        lambda m: f"{_ordinal(int(m.group(1)))}{m.group(2)}", s,
    )
    return re.sub(r"\s+", " ", s).strip()


@dataclass(frozen=True)
class StationStatus:
    """One saved station's live status. GBFS defines `num_bikes_available` as the
    total including e-bikes.

    `status` is one of:
      * "ok": `is_renting` and `is_installed` both 1
      * "offline": in GBFS but not currently renting
      * "missing": Lyft retired the station; counts are zero
    """
    station_id: str
    label: str
    classic_bikes: int
    ebikes: int
    docks: int
    status: str
    last_reported_age_seconds: int

    @property
    def is_full(self) -> bool:
        """No open docks. An offline or missing station is never full: it is
        described as offline or missing."""
        return self.status == "ok" and self.docks == 0

    @property
    def is_stale(self) -> bool:
        """Drives the "as of a few minutes ago" preface in voice answers."""
        return self.last_reported_age_seconds > STALE_AGE_SECONDS

    def as_dict(self, *, include_classic: bool = True) -> dict:
        """The voice tool's LLM-visible response.

        `is_full` and `is_stale` are explicit booleans because LLMs follow named
        booleans more reliably than threshold arithmetic.

        `include_classic=False` (an `ebike_only` household) omits the classic
        count; a zero would be spoken as "zero classic bikes"."""
        d: dict[str, object] = {
            "label": normalize_station_name(self.label),
            "station_id": self.station_id,
            "ebikes": self.ebikes,
            "docks": self.docks,
            "status": self.status,
            "is_full": self.is_full,
            "is_stale": self.is_stale,
            "last_reported_age_seconds": self.last_reported_age_seconds,
        }
        if include_classic:
            d["classic_bikes"] = self.classic_bikes
        return d


def _station_status_from_feeds(
    station_id: str,
    label: str,
    info_by_id: dict[str, dict],
    status_by_id: dict[str, dict],
    *,
    now_epoch: float,
) -> StationStatus:
    if station_id not in info_by_id or station_id not in status_by_id:
        return StationStatus(
            station_id=station_id, label=label,
            classic_bikes=0, ebikes=0, docks=0,
            status="missing", last_reported_age_seconds=0,
        )
    st = status_by_id[station_id]
    bikes = int(st.get("num_bikes_available", 0) or 0)
    ebikes = int(st.get("num_ebikes_available", 0) or 0)
    docks = int(st.get("num_docks_available", 0) or 0)
    is_renting = bool(st.get("is_renting", 1))
    is_installed = bool(st.get("is_installed", 1))
    last_reported = int(st.get("last_reported", 0) or 0)
    age = max(0, int(now_epoch - last_reported)) if last_reported else 0
    return StationStatus(
        station_id=station_id, label=label,
        classic_bikes=max(0, bikes - ebikes),
        ebikes=ebikes,
        docks=docks,
        status="ok" if (is_renting and is_installed) else "offline",
        last_reported_age_seconds=age,
    )


class CitiBikeClient:
    """The saved stations plus the global e-bike-only flag. `http` is a test
    seam; `jasper.tools.citibike` calls `get_status` via `asyncio.to_thread`.
    """

    def __init__(
        self,
        saved_stations: list[tuple[str, str]] | None = None,
        *,
        ebike_only: bool = False,
        http: httpx.Client | None = None,
    ) -> None:
        self._saved: tuple[tuple[str, str], ...] = tuple(saved_stations or ())
        self._ebike_only = bool(ebike_only)
        self._http = http

    @property
    def enabled(self) -> bool:
        return len(self._saved) > 0

    @property
    def ebike_only(self) -> bool:
        return self._ebike_only

    def get_status(
        self, *, station_filter: str = "",
    ) -> list[StationStatus]:
        """Live status of the saved stations, in insertion order.

        `station_filter` is a case-insensitive substring, matched both raw and
        normalized on both sides, so "9th avenue" and "9 Ave" both find a saved
        "9 Ave & 41 St". No match returns an empty list.

        A `missing` station (retired from GBFS) is logged at WARN, so stale
        config shows.
        """
        info = fetch_feed(STATION_INFO_URL, INFO_TTL_SECONDS, client=self._http)
        status = fetch_feed(STATION_STATUS_URL, STATUS_TTL_SECONDS, client=self._http)
        info_by_id = {
            s["station_id"]: s
            for s in (info.get("data") or {}).get("stations", [])
            if isinstance(s, dict) and "station_id" in s
        }
        status_by_id = {
            s["station_id"]: s
            for s in (status.get("data") or {}).get("stations", [])
            if isinstance(s, dict) and "station_id" in s
        }
        now = time.time()
        needle_raw = station_filter.strip().casefold()
        needle_norm = normalize_station_name(station_filter).casefold()
        out: list[StationStatus] = []
        for station_id, label in self._saved:
            if needle_raw:
                candidate_raw = label.casefold()
                candidate_norm = normalize_station_name(label).casefold()
                if (
                    needle_raw not in candidate_raw
                    and needle_norm not in candidate_norm
                ):
                    continue
            ss = _station_status_from_feeds(
                station_id, label, info_by_id, status_by_id, now_epoch=now,
            )
            if ss.status == "missing":
                log_event(
                    logger,
                    "transit.citibike.station_missing",
                    station_id=station_id,
                    label=label,
                    level=logging.WARNING,
                )
            out.append(ss)
        log_event(
            logger,
            "transit.citibike.client.query",
            filter=repr(station_filter),
            requested=len(self._saved),
            returned=len(out),
        )
        return out
