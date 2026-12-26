# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import time

import httpx
import pytest

import jasper.transit.citibike as citibike
from jasper.transit.base import TransitError, TransitProvider
from jasper.transit.citibike import (
    STATION_INFO_URL,
    STATION_STATUS_URL,
    STATUS_TTL_SECONDS,
    CitiBikeClient,
    StationStatus,
    fetch_feed,
    normalize_station_name,
    parse_saved_stations,
)
from jasper.transit.providers.citibike import CITIBIKE_BBOX, PROVIDER


class _Gbfs:
    """Citi Bike's two GBFS feeds behind the product's own HTTP call."""

    def __init__(self) -> None:
        self.http = httpx.Client(transport=httpx.MockTransport(self._answer))
        self.info: list[dict] = []
        self.status: list[dict] = []
        self.failure: httpx.Response | Exception | None = None
        self.asked: list[str] = []

    def station(self, sid: str, name: str = "9 Av", lat: float = 40.65, lon: float = -74.0, *, live: bool = True,
                bikes: int = 5, ebikes: int = 2, docks: int = 10, renting: int = 1, installed: int = 1) -> None:
        self.info.append({"station_id": sid, "name": name, "lat": lat, "lon": lon, "capacity": 30})
        if live:
            self.status.append({
                "station_id": sid, "num_bikes_available": bikes, "num_ebikes_available": ebikes,
                "num_docks_available": docks, "is_renting": renting, "is_returning": 1, "is_installed": installed,
                "last_reported": int(time.time()) - 20})

    def _answer(self, request: httpx.Request) -> httpx.Response:
        self.asked.append(str(request.url))
        if isinstance(self.failure, Exception):
            raise self.failure
        if self.failure is not None:
            return self.failure
        stations = {STATION_INFO_URL: self.info, STATION_STATUS_URL: self.status}[str(request.url)]
        return httpx.Response(200, json={"data": {"stations": stations}})

    def saved(self, *stations: tuple[str, str], **options) -> CitiBikeClient:
        return CitiBikeClient(saved_stations=list(stations), http=self.http, **options)


@pytest.fixture
def gbfs(monkeypatch) -> _Gbfs:
    monkeypatch.setattr(citibike, "_FEED_CACHE", {})
    return _Gbfs()


# --- saved stations and their names ----------------------------------------------------


@pytest.mark.parametrize(("raw", "expected"), [
    ("", []),
    ("   ", []),
    ("  abc | 9 Av  ,  def | Atlantic  ", [("abc", "9 Av"), ("def", "Atlantic")]),
    # A bare id, or an empty label, is its own label.
    ("abc-uuid,def|", [("abc-uuid", "abc-uuid"), ("def", "def")]),
    ("abc|9 Av,|orphan_label,def|D", [("abc", "9 Av"), ("def", "D")]),
])
def test_parse_saved_stations_shapes(raw, expected):
    assert parse_saved_stations(raw) == expected


@pytest.mark.parametrize("raw,expected", [
    # Basic suffix expansion + ordinalize.
    ("9 Ave & 41 St", "9th Avenue and 41st Street"),
    ("9 Av & 41 St", "9th Avenue and 41st Street"),
    ("Broadway & W 41 St", "Broadway and West 41st Street"),
    ("62 Dr & 110 St", "62nd Drive and 110th Street"),
    ("4 Ave & E 12 St", "4th Avenue and East 12th Street"),
    # Compass directions both sides.
    ("W 35 St & 8 Ave", "West 35th Street and 8th Avenue"),
    ("E 22 St & Broadway", "East 22nd Street and Broadway"),
    # "St" → "Saint" when followed by a capitalized proper name.
    ("St James Pl", "Saint James Place"),
    ("St Marks Ave", "Saint Marks Avenue"),
    ("St Nicholas Ave", "Saint Nicholas Avenue"),
    # Names already containing "Saint" stay sensible.
    ("Saint Nicholas Ave", "Saint Nicholas Avenue"),
    # A lettered avenue is no direction.
    ("Avenue A", "Avenue A"),
    ("Av X & E 5 St", "Avenue X and East 5th Street"),
    ("Av W & Brighton", "Avenue W and Brighton"),
    # Ordinal edge cases.
    ("1 Ave", "1st Avenue"),
    ("2 Ave", "2nd Avenue"),
    ("3 Ave", "3rd Avenue"),
    ("11 St", "11th Street"),
    ("12 St", "12th Street"),
    ("13 St", "13th Street"),
    ("21 St", "21st Street"),
    ("22 Ave", "22nd Avenue"),
    ("101 St", "101st Street"),
    ("111 St", "111th Street"),
    ("127 St", "127th Street"),
    # Other abbreviations.
    ("Eastern Pkwy & Franklin Ave", "Eastern Parkway and Franklin Avenue"),
    ("Atlantic Ave & Smith St", "Atlantic Avenue and Smith Street"),
    ("Union Sq W & 14 St", "Union Square West and 14th Street"),
    ("Linden St & Knickerbocker Ave", "Linden Street and Knickerbocker Avenue"),
    # Trailing periods (operator-typed) tolerated.
    ("9 Av. & 41 St.", "9th Avenue and 41st Street"),
    # No abbreviations → passthrough (modulo double-space cleanup).
    ("Broadway", "Broadway"),
    ("Empire Stores", "Empire Stores"),
    # Empty / whitespace.
    ("", ""),
    ("   ", ""),
])
def test_normalize_station_name(raw: str, expected: str):
    assert normalize_station_name(raw) == expected
    # What it wrote, it leaves alone.
    assert normalize_station_name(expected) == expected


# --- one station, as the model reads it ---------------------------------------------------


@pytest.mark.parametrize(("status", "docks", "age", "full", "stale"), [
    ("ok", 0, 20, True, False),
    ("ok", 11, 20, False, False),
    # A station that is down is not full.
    ("offline", 0, 20, False, False),
    ("missing", 0, 0, False, False),
    # Fresh data is up to three minutes old; past ten it is the copy kept from
    # before a failed fetch.
    ("ok", 10, 599, False, False),
    ("ok", 10, 601, False, True),
])
def test_a_station_says_when_it_is_full_or_stale(status, docks, age, full, stale):
    station = StationStatus(station_id="abc", label="9 Ave & 41 St", classic_bikes=5, ebikes=2, docks=docks,
                            status=status, last_reported_age_seconds=age)
    # The raw label matches the Citi Bike app; the spoken one goes to the model.
    spoken = {"station_id": "abc", "label": "9th Avenue and 41st Street", "ebikes": 2, "docks": docks,
              "status": status, "is_full": full, "is_stale": stale, "last_reported_age_seconds": age}
    assert station.as_dict() == {**spoken, "classic_bikes": 5}
    assert station.as_dict(include_classic=False) == spoken


# --- the feed cache -----------------------------------------------------------------------


@pytest.mark.parametrize(("ttl", "fetches"), [(STATUS_TTL_SECONDS, 1), (0.0, 2)])
def test_a_feed_is_cached_for_its_ttl(gbfs, ttl, fetches):
    gbfs.station("abc")
    for _ in range(2):
        assert fetch_feed(STATION_STATUS_URL, ttl, client=gbfs.http) == {"data": {"stations": gbfs.status}}
    assert gbfs.asked == [STATION_STATUS_URL] * fetches
    # Each feed has its own entry.
    assert fetch_feed(STATION_INFO_URL, ttl, client=gbfs.http) == {"data": {"stations": gbfs.info}}


@pytest.mark.parametrize("failure", [
    httpx.ConnectError("network down"), httpx.Response(200, text="this is not json {["), httpx.Response(503)],
    ids=["network", "not-json", "503"])
def test_a_failed_fetch_serves_the_old_copy_and_raises_without_one(gbfs, failure):
    gbfs.failure = failure
    with pytest.raises(TransitError):
        fetch_feed(STATION_STATUS_URL, 0.0, client=gbfs.http)
    gbfs.failure = None
    gbfs.station("abc")
    served = fetch_feed(STATION_STATUS_URL, 0.0, client=gbfs.http)
    gbfs.failure = failure
    assert fetch_feed(STATION_STATUS_URL, 0.0, client=gbfs.http) == served


# --- the client -----------------------------------------------------------------------------


def test_the_client_is_enabled_by_a_saved_station():
    assert CitiBikeClient(saved_stations=[]).enabled is False
    client = CitiBikeClient(saved_stations=[("abc", "9 Av")])
    assert (client.enabled, client.ebike_only) == (True, False)


def test_get_status_returns_per_saved_station_in_order(gbfs):
    gbfs.station("def", "Atlantic & Smith", bikes=2, ebikes=5, docks=12)
    gbfs.station("abc", "9 Av & 41 St", bikes=7, ebikes=3, docks=25)
    gbfs.station("not-renting", renting=0)
    gbfs.station("not-installed", installed=0)
    gbfs.station("info-only", live=False)
    saved = [("abc", "9 Av"), ("def", "Atlantic"), ("not-renting", "A"), ("not-installed", "B"), ("info-only", "C"),
             ("ghost", "Gone Station")]
    stations = gbfs.saved(*saved).get_status()
    assert [(station.station_id, station.label) for station in stations] == saved
    assert [(station.status, station.classic_bikes, station.ebikes, station.docks) for station in stations] == [
        ("ok", 4, 3, 25),
        # More e-bikes than bikes is a glitch of the feed.
        ("ok", 0, 5, 12),
        ("offline", 3, 2, 10), ("offline", 3, 2, 10), ("missing", 0, 0, 0), ("missing", 0, 0, 0)]
    assert 15 <= stations[0].last_reported_age_seconds < 60


@pytest.mark.parametrize(("spoken", "found"), [
    # As the label is saved, and as it is spoken.
    ("9 AVE", ["abc"]), ("41st Street", ["abc"]), ("41st", ["abc"]), ("atl", ["def"]), ("", ["abc", "def"]),
    ("nonexistent", []),
])
def test_get_status_filters_by_a_part_of_the_name(gbfs, spoken, found):
    gbfs.station("abc")
    gbfs.station("def")
    client = gbfs.saved(("abc", "9 Ave & 41 St"), ("def", "Atlantic"))
    assert [station.station_id for station in client.get_status(station_filter=spoken)] == found


# --- the provider, for the wizard --------------------------------------------------------------


def test_provider_metadata():
    assert isinstance(PROVIDER, TransitProvider)
    assert (PROVIDER.id, PROVIDER.label, PROVIDER.kind, PROVIDER.credentials) == ("citibike", "Citi Bike", "bike", ())
    assert {"JASPER_CITIBIKE_STATIONS", "JASPER_CITIBIKE_EBIKE_ONLY"} <= set(PROVIDER.env_keys)
    assert PROVIDER.validate_credentials({}) is None
    assert PROVIDER.validate_credentials({"WHATEVER": "foo"}).keys() == {"WHATEVER"}
    client = PROVIDER.build_client(
        {"JASPER_CITIBIKE_STATIONS": "abc|9 Av", "JASPER_CITIBIKE_EBIKE_ONLY": "enabled"})
    assert (type(client), client.enabled, client.ebike_only) == (CitiBikeClient, True, True)


@pytest.mark.parametrize(("lat", "lon", "served"), [
    (40.7589, -73.9851, True),  # Times Square
    (40.6712, -73.9806, True),  # Park Slope
    (40.7178, -74.0431, True),  # Jersey City
    (40.7440, -74.0324, True),  # Hoboken
    (39.9526, -75.1652, False),  # Philadelphia
    (40.5000, -73.5000, False),  # the ocean
    (41.0000, -74.0000, False),  # Bergen County
])
def test_provider_bbox_covers_nyc_jc_hoboken(lat, lon, served):
    assert CITIBIKE_BBOX.includes(lat, lon) is served


def test_the_wizard_lists_the_installed_stations_nearest_first(monkeypatch, gbfs):
    gbfs.station("far", "Far Station", 40.80, -73.90)
    gbfs.station("near", "Near Station", 40.65, -74.00, bikes=7, ebikes=3, docks=25)
    gbfs.station("med", "Medium Station", 40.70, -73.95)
    gbfs.station("removed", lat=40.66, installed=0)
    gbfs.station("info-only", lat=40.66, live=False)
    monkeypatch.setattr(citibike, "_http_get_json", lambda url, _client: gbfs.http.get(url).json())
    stops = PROVIDER.find_stops_near(40.66, -74.00, count=5)
    assert [stop.stop_id for stop in stops] == ["near", "med", "far"]
    assert stops[0].lines == ("4 classic, 3 e-bikes, 25 docks",)
    assert [stop.stop_id for stop in PROVIDER.find_stops_near(40.66, -74.00, count=2)] == ["near", "med"]
