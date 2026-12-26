# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import httpx
import pytest

import jasper.tools.weather_client as weather_module
from jasper.tools.weather import make_weather_tools
from jasper.tools.weather_client import (
    FORECAST_TTL_SECONDS,
    GEOCODE_CACHE_MAX,
    RAIN_PROBABILITY_THRESHOLD,
    RAINY_CODES,
    USER_FACING_WEATHER_UNAVAILABLE,
    WMO_DESCRIPTIONS,
    WeatherClient,
    _build_summary,
    _describe,
    _next_rain_window,
    _will_rain,
)
from tests._log_events import event_fields
from tests.fake_clock_fixtures import FakeClock

CLEAR, RAIN = (0, 0), (63, 70)


def _forecast(*, now: str | None = "2024-05-15T14:30", days: int = 14, today: list | None = None,
              first_days: tuple = (RAIN, (1, 10))) -> dict:
    """Open-Meteo's answer from 15 May on. A day is its (weather code, chance of
    rain); each hour has those of its day, unless ``today`` lists its own."""
    of_day = [*first_days, *[CLEAR] * days][:days]
    dates = [f"2024-05-{15 + day}" for day in range(days)]
    hours = [(f"{date}T{hour:02d}:00", 10.0 + hour * 0.1, *of_day[day])
             for day, date in enumerate(dates) for hour in range(24)]
    if today:
        hours[:24] = [(*slot[:2], *own) for slot, own in zip(hours, today, strict=False)]
    time, temperature, code, chance = map(list, zip(*hours, strict=True))
    return {
        "current": {"temperature_2m": 18.5, "weather_code": 2, "time": now},
        "daily": {
            "time": dates,
            "temperature_2m_max": [22.1, 24.0, *(20.0 + day for day in range(days))][:days],
            "temperature_2m_min": [14.3, 16.0, *(10.0 + day for day in range(days))][:days],
            "weather_code": [day[0] for day in of_day],
            "precipitation_probability_max": [day[1] for day in of_day],
        },
        "hourly": {"time": time, "temperature_2m": temperature, "weather_code": code,
                   "precipitation_probability": chance},
    }


# --- codes and chances --------------------------------------------------------------


def test_each_weather_code_has_words():
    assert {code: _describe(code) for code in (0, 2, 63, 95, 999, None)} == {
        0: "clear", 2: "partly cloudy", 63: "moderate rain", 95: "thunderstorm", 999: "unknown", None: "unknown"}
    assert set(WMO_DESCRIPTIONS) >= RAINY_CODES


@pytest.mark.parametrize(("code", "chance", "rain"), [
    # Either one is enough.
    (0, 80, True), (63, 0, True), (0, RAIN_PROBABILITY_THRESHOLD, True), (None, 80, True), (63, None, True),
    (0, 5, False), (2, 20, False), (None, None, False),
])
def test_will_rain(code, chance, rain):
    assert _will_rain(code, chance) is rain


# --- the summary the model reads ------------------------------------------------------


def test_the_summary_has_now_two_named_days_and_two_weeks():
    summary = _build_summary(_forecast(), "Toronto, Ontario", "celsius")
    hourly, daily = summary.pop("hourly_forecast"), summary.pop("daily_next_14d")
    no_sun = {"sunrise": None, "sunset": None}
    today = {"date": "2024-05-15", "temperature_high": 22.1, "temperature_low": 14.3, "condition": "moderate rain",
             "precipitation_probability": 70, "will_rain": True, **no_sun}
    tomorrow = {"date": "2024-05-16", "temperature_high": 24.0, "temperature_low": 16.0, "condition": "mainly clear",
                "precipitation_probability": 10, "will_rain": False, **no_sun}
    assert summary == {
        "location": "Toronto, Ontario",
        "units": "°C",
        "current_local_time": "2024-05-15T14:30",
        "now": {"temperature": 18.5, "condition": "partly cloudy"},
        "today": today,
        "tomorrow": tomorrow,
        # From this hour, to the first dry hour of tomorrow.
        "next_rain_window": {"start": "2024-05-15T14:00", "end": "2024-05-16T00:00", "peak_probability": 70,
                             "duration_hours": 10, "ends_after_forecast": False},
    }
    assert daily[:2] == [today, tomorrow]
    assert [day["date"] for day in daily] == [f"2024-05-{day}" for day in range(15, 29)]
    assert all(day.keys() == today.keys() for day in daily)
    assert hourly["2024-05-15"]["17"] == [11.7, "moderate rain", 70]
    assert _build_summary(_forecast(), "Austin, Texas", "fahrenheit")["units"] == "°F"


@pytest.mark.parametrize(("now", "first_hour", "last"), [
    ("2024-05-15T14:30", "14", ("2024-05-22", "13")), (None, "00", ("2024-05-21", "23"))])
def test_build_summary_hourly_covers_seven_days_from_the_current_hour(now, first_hour, last):
    summary = _build_summary(_forecast(now=now), "Toronto", "celsius")
    slots = [(date, hour) for date, hours in summary["hourly_forecast"].items() for hour in hours]
    assert (slots[0], slots[-1], len(slots)) == (("2024-05-15", first_hour), last, 168)


def test_a_short_or_empty_answer_leaves_what_it_lacks_out():
    assert len(_build_summary(_forecast(days=3), "Toronto", "celsius")["daily_next_14d"]) == 3
    empty = _build_summary({}, "Nowhere", "celsius")
    assert empty["now"] == {"temperature": None, "condition": "unknown"}
    assert (empty["today"]["will_rain"], empty["tomorrow"]["will_rain"]) == (False, False)
    assert (empty["hourly_forecast"], empty["daily_next_14d"]) == ({}, [])


# Open-Meteo's daily values cover the whole day, so rain that has passed would
# stay in `today` all afternoon.
@pytest.mark.parametrize(("today", "whole_day", "condition", "chance", "rain"), [
    ([CLEAR] * 4 + [RAIN] * 5 + [(0, 5)] + [CLEAR] * 14, RAIN, "clear", 0, False),
    # The worst hour that is left wins.
    ([CLEAR] * 17 + [(51, 40), (0, 5), (0, 5), (63, 80)] + [(0, 5)] * 3, CLEAR, "moderate rain", 80, True),
], ids=["rain-has-passed", "rain-to-come"])
def test_today_is_the_hours_that_are_left(today, whole_day, condition, chance, rain):
    summary = _build_summary(_forecast(today=today, first_days=(whole_day, (1, 10))), "Brooklyn", "fahrenheit")
    assert summary["today"].items() >= {
        "condition": condition, "precipitation_probability": chance, "will_rain": rain}.items()
    assert summary["daily_next_14d"][0] == summary["today"]
    assert summary["tomorrow"]["condition"] == "mainly clear"


def _chances(*chances: int) -> dict:
    return {"time": [f"2024-05-{15 + slot // 24}T{slot % 24:02d}:00" for slot in range(len(chances))],
            "precipitation_probability": list(chances)}


@pytest.mark.parametrize(("hourly", "now", "window"), [
    (_chances(*[10] * 17, 70, 80, 60, *[10] * 4), "2024-05-15T14:30",
     ("2024-05-15T17:00", "2024-05-15T20:00", 80, 3, False)),
    # It rains now.
    (_chances(*[10] * 14, 60, 70, 50, *[10] * 7), "2024-05-15T14:30",
     ("2024-05-15T14:00", "2024-05-15T17:00", 70, 3, False)),
    # No dry hour marks the end.
    (_chances(*[10] * 22, *[70] * 26), "2024-05-15T20:00", ("2024-05-15T22:00", None, 70, 26, True)),
    # Past rain is no window.
    (_chances(*[80] * 6, *[10] * 18), "2024-05-15T12:30", None),
    (_chances(*[5] * 24), "2024-05-15T08:00", None),
    ({}, "2024-05-15T12:00", None),
    ({"time": []}, "2024-05-15T12:00", None),
    (_chances(*[70] * 4), None, None),
], ids=["upcoming", "raining-now", "past-the-forecast", "passed", "dry", "empty", "no-hours", "no-clock"])
def test_next_rain_window(hourly, now, window):
    found = _next_rain_window(hourly, now)
    assert found == (window and dict(zip(
        ("start", "end", "peak_probability", "duration_hours", "ends_after_forecast"), window, strict=True)))


# --- the client -----------------------------------------------------------------------


def _place(name: str, admin1: str, country: str, code: str, lat: float = 1.0, population: int = 0) -> dict:
    return {"name": name, "admin1": admin1, "country": country, "country_code": code, "latitude": lat,
            "longitude": 2.0, "population": population}


CORTEZ = [_place("Cortez", "Colorado", "United States", "US", 37.35, 8700),
          _place("Cortez", "Florida", "United States", "US", 27.47, 4400)]
HOME = {"default_lat": 40.76, "default_lon": -73.99, "default_name": "Midtown, Manhattan"}


class _OpenMeteo:
    """Both Open-Meteo doors. The last forecast reply repeats."""

    def __init__(self) -> None:
        self.http = httpx.AsyncClient(transport=httpx.MockTransport(self._answer))
        self.places: list[dict] | None = None
        self.forecasts: list = [httpx.Response(200, json=_forecast())]
        self.geocoded: list[dict] = []
        self.forecast_for: list[dict] = []

    def _answer(self, request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        if "geocoding-api" in request.url.host:
            self.geocoded.append(params)
            found = [_place(params["name"], "", "", "", lat=float(len(self.geocoded)))]
            return httpx.Response(200, json={"results": found if self.places is None else self.places})
        assert request.url.host == "api.open-meteo.com"
        self.forecast_for.append(params)
        reply = self.forecasts.pop(0) if len(self.forecasts) > 1 else self.forecasts[0]
        if isinstance(reply, Exception):
            raise reply
        return httpx.Response(reply.status_code, content=reply.content)

    def client(self, **options) -> WeatherClient:
        return WeatherClient(http=self.http, **options)


@pytest.fixture
async def open_meteo():
    door = _OpenMeteo()
    yield door
    await door.http.aclose()


async def test_the_saved_home_is_used_without_geocoding(open_meteo):
    weather = open_meteo.client(units="fahrenheit", **HOME)
    result = await weather.get_weather()
    assert "error" not in result
    assert (result["location"], result["units"]) == ("Midtown, Manhattan", "°F")
    assert open_meteo.geocoded == []
    assert open_meteo.forecast_for[0].items() >= {"latitude": "40.76", "longitude": "-73.99"}.items()

    # The least that the service sends for a place.
    open_meteo.places = [{"name": "Paris", "country": "France", "latitude": 48.85, "longitude": 2.35}]
    assert (await weather.get_weather(location="Paris"))["location"] == "Paris, France"


# A state, province or country the parser knows narrows the search; the service
# gets anything else as it was said.
@pytest.mark.parametrize(("query", "places", "name", "country", "found"), [
    ("Tampa, FL", [_place("Tampa", "Florida", "United States", "US")], "Tampa", "US", "Tampa, Florida"),
    ("Cortez, Florida", CORTEZ, "Cortez", "US", "Cortez, Florida"),
    ("Cortez, Florida, USA", CORTEZ, "Cortez", "US", "Cortez, Florida"),
    ("Denver CO", [_place("Denver", "Colorado", "United States", "US")], "denver", "US", "Denver, Colorado"),
    ("Paris France", [_place("Paris", "", "France", "FR")], "paris", "FR", "Paris, France"),
    ("London Ontario", [_place("London", "England", "United Kingdom", "GB", population=8_900_000),
                        _place("London", "Ontario", "Canada", "CA", population=420_000)],
     "london", "CA", "London, Ontario"),
    ("Buenos Aires, Argentina", [_place("Buenos Aires", "", "Argentina", "AR", population=2_890_000),
                                 _place("Buenos Aires", "", "Costa Rica", "CR", population=27_000)],
     "Buenos Aires, Argentina", None, "Buenos Aires, Argentina"),
])
async def test_get_weather_parses_spoken_location_qualifiers(open_meteo, query, places, name, country, found):
    open_meteo.places = places
    result = await open_meteo.client().get_weather(location=query)
    assert "error" not in result
    assert result["location"] == found
    (asked,) = open_meteo.geocoded
    assert (asked["name"], asked.get("countryCode")) == (name, country)


async def test_the_geocode_cache_is_bounded_and_drops_the_oldest(open_meteo):
    weather = open_meteo.client()
    names = [f"Place{index}" for index in range(GEOCODE_CACHE_MAX + 3)]
    for name in names:
        for _ in range(2):
            assert "error" not in await weather.get_weather(location=name)
    assert [asked["name"] for asked in open_meteo.geocoded] == names
    assert list(weather._geocode_cache) == [name.lower() for name in names[3:]]
    await weather.get_weather(location=names[0])
    assert len(open_meteo.geocoded) == len(names) + 1


async def test_a_question_without_a_place_names_the_setup_page(open_meteo):
    for options, page in (({}, "/assistant/weather/"),
                          ({"setup_url": "jts4.local/assistant/weather/"}, "jts4.local/assistant/weather/")):
        assert page in (await open_meteo.client(**options).get_weather())["error"]
    open_meteo.places = []
    assert "Atlantis" in (await open_meteo.client().get_weather(location="Atlantis"))["error"]
    assert open_meteo.forecast_for == []


async def test_get_weather_retries_transient_forecast_timeout_once(open_meteo):
    open_meteo.forecasts.insert(0, httpx.ReadTimeout(""))
    result = await open_meteo.client(**HOME).get_weather()
    assert "error" not in result
    assert result["location"] == "Midtown, Manhattan"
    assert len(open_meteo.forecast_for) == 2


@pytest.mark.parametrize(("reply", "cause", "asked"), [
    (httpx.ReadTimeout(""), "ReadTimeout", 2), (httpx.Response(200, content=b"not json"), "JSONDecodeError", 1)])
async def test_an_upstream_failure_names_its_cause_and_has_words_to_say(open_meteo, caplog, reply, cause, asked):
    caplog.set_level("WARNING", logger="jasper.tools.weather_client")
    open_meteo.forecasts = [reply]
    result = await open_meteo.client(**HOME).get_weather()
    assert cause in result["error"]
    assert result["spoken_error"] == USER_FACING_WEATHER_UNAVAILABLE
    assert len(open_meteo.forecast_for) == asked
    if cause == "JSONDecodeError":
        assert event_fields(caplog, "weather.response_error")["endpoint"] == "forecast"


async def test_a_forecast_is_reused_until_its_ttl(monkeypatch, open_meteo):
    clock = FakeClock(start=1000.0)
    monkeypatch.setattr(weather_module, "time", clock)
    weather = open_meteo.client(**HOME)
    first = await weather.get_weather()
    assert "error" not in first
    clock.now += FORECAST_TTL_SECONDS - 1.0
    assert await weather.get_weather() == first
    assert len(open_meteo.forecast_for) == 1
    clock.now += 2.0
    await weather.get_weather()
    assert len(open_meteo.forecast_for) == 2


def test_the_weather_tool_tells_the_model_which_fields_answer_rain_and_failure():
    (get_weather,) = (tool for tool in make_weather_tools(weather=object()) if tool.name == "get_weather")
    description = " ".join(get_weather.model_facing_description().split())
    for name in ("next_rain_window", "ends_after_forecast", "spoken_error", "Tampa, Florida"):
        assert name in description
