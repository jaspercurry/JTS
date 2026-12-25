# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Weather lookup via Open-Meteo (free, no API key).

Geocoding and forecasts are cached in memory per `WeatherClient`: geocoding by
lowercased place name with FIFO eviction, forecasts by rounded lat/lon with a
short TTL.
"""
from __future__ import annotations

import logging
import math
import re
import time
import unicodedata
from dataclasses import dataclass

import httpx
from rapidfuzz import fuzz

from jasper.platform.log_event import log_event

logger = logging.getLogger("jasper.weather")

GEOCODE_URL = "https://geocoding-api.open-meteo.com/v1/search"
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
HTTP_ATTEMPTS = 2
USER_FACING_WEATHER_UNAVAILABLE = (
    "Sorry, I'm having trouble getting the weather right now. "
    "Please try again in a bit."
)

# A long-lived daemon that fields mis-heard names could otherwise accumulate
# entries forever.
GEOCODE_CACHE_MAX = 64

# Open-Meteo's data updates on the order of minutes, so 5 min still reflects
# current conditions and collapses a burst of same-location questions into one
# fetch.
FORECAST_TTL_SECONDS = 300.0

# A TTL bounds how stale an entry gets, not how many locations accumulate.
FORECAST_CACHE_MAX = 64

# WMO weather interpretation codes. Source:
# https://open-meteo.com/en/docs (Variables → Weather Code).
WMO_DESCRIPTIONS: dict[int, str] = {
    0: "clear",
    1: "mainly clear",
    2: "partly cloudy",
    3: "overcast",
    45: "fog",
    48: "freezing fog",
    51: "light drizzle",
    53: "moderate drizzle",
    55: "heavy drizzle",
    56: "light freezing drizzle",
    57: "heavy freezing drizzle",
    61: "light rain",
    63: "moderate rain",
    65: "heavy rain",
    66: "light freezing rain",
    67: "heavy freezing rain",
    71: "light snow",
    73: "moderate snow",
    75: "heavy snow",
    77: "snow grains",
    80: "light rain showers",
    81: "rain showers",
    82: "heavy rain showers",
    85: "snow showers",
    86: "heavy snow showers",
    95: "thunderstorm",
    96: "thunderstorm with hail",
    99: "thunderstorm with heavy hail",
}

RAINY_CODES = frozenset({51, 53, 55, 61, 63, 65, 80, 81, 82, 95, 96, 99})

# Percent (0-100): at or above this it "will rain", whatever the weather code.
RAIN_PROBABILITY_THRESHOLD = 30


@dataclass
class _Location:
    name: str
    lat: float
    lon: float


@dataclass(frozen=True)
class _CacheEntry:
    """`timestamp` is a `time.monotonic()` reading."""
    timestamp: float
    data: dict


class WeatherResponseError(RuntimeError):
    """Open-Meteo responded, but not with usable JSON."""


@dataclass(frozen=True)
class _ParsedPlace:
    raw: str
    base: str
    search_name: str
    admin1: str = ""
    country_code: str = ""
    soft_qualifier: str = ""


@dataclass(frozen=True)
class _Candidate:
    name: str
    lat: float
    lon: float
    admin1: str = ""
    country: str = ""
    country_code: str = ""
    population: int = 0


_US_STATE_ABBR: dict[str, str] = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas",
    "CA": "California", "CO": "Colorado", "CT": "Connecticut",
    "DE": "Delaware", "DC": "District of Columbia", "FL": "Florida",
    "GA": "Georgia", "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois",
    "IN": "Indiana", "IA": "Iowa", "KS": "Kansas", "KY": "Kentucky",
    "LA": "Louisiana", "ME": "Maine", "MD": "Maryland",
    "MA": "Massachusetts", "MI": "Michigan", "MN": "Minnesota",
    "MS": "Mississippi", "MO": "Missouri", "MT": "Montana",
    "NE": "Nebraska", "NV": "Nevada", "NH": "New Hampshire",
    "NJ": "New Jersey", "NM": "New Mexico", "NY": "New York",
    "NC": "North Carolina", "ND": "North Dakota", "OH": "Ohio",
    "OK": "Oklahoma", "OR": "Oregon", "PA": "Pennsylvania",
    "RI": "Rhode Island", "SC": "South Carolina", "SD": "South Dakota",
    "TN": "Tennessee", "TX": "Texas", "UT": "Utah", "VT": "Vermont",
    "VA": "Virginia", "WA": "Washington", "WV": "West Virginia",
    "WI": "Wisconsin", "WY": "Wyoming",
}
US_STATES: dict[str, str] = {
    **{abbr.lower(): name for abbr, name in _US_STATE_ABBR.items()},
    **{name.lower(): name for name in _US_STATE_ABBR.values()},
}

_CA_PROVINCE_ABBR: dict[str, str] = {
    "AB": "Alberta",
    "BC": "British Columbia",
    "MB": "Manitoba",
    "NB": "New Brunswick",
    "NL": "Newfoundland and Labrador",
    "NS": "Nova Scotia",
    "NT": "Northwest Territories",
    "NU": "Nunavut",
    "ON": "Ontario",
    "PE": "Prince Edward Island",
    "PEI": "Prince Edward Island",
    "QC": "Quebec",
    "SK": "Saskatchewan",
    "YT": "Yukon",
}
CA_PROVINCES: dict[str, str] = {
    **{abbr.lower(): name for abbr, name in _CA_PROVINCE_ABBR.items()},
    **{name.lower(): name for name in _CA_PROVINCE_ABBR.values()},
    "newfoundland": "Newfoundland and Labrador",
}

COUNTRIES: dict[str, tuple[str, str]] = {
    "us": ("US", "United States"),
    "usa": ("US", "United States"),
    "u s": ("US", "United States"),
    "u s a": ("US", "United States"),
    "united states": ("US", "United States"),
    "united states of america": ("US", "United States"),
    "america": ("US", "United States"),
    "canada": ("CA", "Canada"),
    "france": ("FR", "France"),
    "uk": ("GB", "United Kingdom"),
    "u k": ("GB", "United Kingdom"),
    "gb": ("GB", "United Kingdom"),
    "great britain": ("GB", "United Kingdom"),
    "united kingdom": ("GB", "United Kingdom"),
    "england": ("GB", "United Kingdom"),
    "ireland": ("IE", "Ireland"),
    "germany": ("DE", "Germany"),
    "deutschland": ("DE", "Germany"),
    "italy": ("IT", "Italy"),
    "spain": ("ES", "Spain"),
    "mexico": ("MX", "Mexico"),
    "australia": ("AU", "Australia"),
    "new zealand": ("NZ", "New Zealand"),
    "japan": ("JP", "Japan"),
}
COUNTRY_NAME_TO_CODE = {name: code for code, name in COUNTRIES.values()}


def _describe(code: int | None) -> str:
    if code is None:
        return "unknown"
    return WMO_DESCRIPTIONS.get(int(code), "unknown")


def _exception_summary(exc: BaseException) -> str:
    name = type(exc).__name__
    if isinstance(exc, httpx.HTTPStatusError):
        response = exc.response
        return f"{name}: {response.status_code} {response.reason_phrase}"
    detail = str(exc).strip()
    return f"{name}: {detail}" if detail else name


def _upstream_summary(exc: BaseException) -> str:
    if isinstance(exc, WeatherResponseError):
        return str(exc)
    return _exception_summary(exc)


def _is_retryable_http_error(exc: httpx.HTTPError) -> bool:
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        return status == 429 or status >= 500
    return isinstance(exc, httpx.RequestError)


def _upstream_failure_payload(error: str) -> dict:
    return {
        "error": error,
        "spoken_error": USER_FACING_WEATHER_UNAVAILABLE,
    }


def _norm(value: str) -> str:
    value = (
        unicodedata.normalize("NFKD", value)
        .encode("ascii", "ignore")
        .decode("ascii")
    )
    return re.sub(r"[^a-z0-9]+", " ", value.lower()).strip()


def _suffix_match[V](value: str, mapping: dict[str, V]) -> tuple[str, V] | None:
    norm = _norm(value)
    matches = [
        (alias, canonical)
        for alias, canonical in mapping.items()
        if norm == alias or norm.endswith(f" {alias}")
    ]
    if not matches:
        return None
    return max(matches, key=lambda item: len(item[0]))


def _parse_place(place: str) -> _ParsedPlace:
    raw = place.strip()
    if not raw:
        return _ParsedPlace(raw="", base="", search_name="")

    pieces = [p.strip(" .") for p in re.split(r",+", raw) if p.strip(" .")]
    base = pieces[0] if pieces else raw
    qualifiers = " ".join(pieces[1:]).strip()

    admin1 = ""
    country_code = ""
    soft_qualifier = ""

    if qualifiers:
        unknown: list[str] = []
        for piece in pieces[1:]:
            norm_piece = _norm(piece)
            country = COUNTRIES.get(norm_piece)
            state = US_STATES.get(norm_piece)
            province = CA_PROVINCES.get(norm_piece)
            if country:
                country_code = country[0]
            elif state:
                admin1 = state
                country_code = "US"
            elif province:
                admin1 = province
                country_code = "CA"
            else:
                unknown.append(piece)
        # Unknown comma qualifiers are soft hints, not hard admin filters:
        # "Buenos Aires, Argentina" must resolve without a bundled country list.
        soft_qualifier = " ".join(unknown).strip()
    else:
        country_match = _suffix_match(base, COUNTRIES)
        state_match = _suffix_match(base, US_STATES)
        province_match = _suffix_match(base, CA_PROVINCES)
        matches: list[tuple[int, str, str]] = []
        if country_match:
            matches.append((len(country_match[0]), "country", country_match[0]))
        if state_match:
            matches.append((len(state_match[0]), "state", state_match[0]))
        if province_match:
            matches.append((len(province_match[0]), "province", province_match[0]))
        if matches:
            _length, kind, alias = max(matches, key=lambda item: item[0])
            base = re.sub(
                rf"[\s,]+{re.escape(alias)}\.?$",
                "",
                _norm(base),
                flags=re.IGNORECASE,
            ).strip()
            if kind == "country":
                country_code = COUNTRIES[alias][0]
            elif kind == "state":
                admin1 = US_STATES[alias]
                country_code = "US"
            else:
                admin1 = CA_PROVINCES[alias]
                country_code = "CA"

    search_name = raw if soft_qualifier and not (admin1 or country_code) else base

    return _ParsedPlace(
        raw=raw,
        base=base.strip() or raw,
        search_name=search_name.strip() or raw,
        admin1=admin1,
        country_code=country_code,
        soft_qualifier=soft_qualifier,
    )


def _candidate_from_result(result: dict, fallback_name: str) -> _Candidate:
    country = str(result.get("country") or "")
    country_code = str(result.get("country_code") or "").upper()
    if not country_code and country:
        country_code = COUNTRY_NAME_TO_CODE.get(country, "")
    return _Candidate(
        name=str(result.get("name") or fallback_name),
        lat=float(result["latitude"]),
        lon=float(result["longitude"]),
        admin1=str(result.get("admin1") or ""),
        country=country,
        country_code=country_code,
        population=int(result.get("population") or 0),
    )


def _candidate_display_name(candidate: _Candidate) -> str:
    if candidate.admin1:
        return f"{candidate.name}, {candidate.admin1}"
    if candidate.country:
        return f"{candidate.name}, {candidate.country}"
    return candidate.name


def _candidate_score(parsed: _ParsedPlace, candidate: _Candidate) -> float | None:
    if parsed.country_code and candidate.country_code != parsed.country_code:
        return None
    if parsed.admin1 and _norm(candidate.admin1) != _norm(parsed.admin1):
        return None

    name_score = float(fuzz.WRatio(_norm(parsed.base), _norm(candidate.name)))
    score = name_score
    if _norm(parsed.base) == _norm(candidate.name):
        score += 25.0
    if parsed.admin1:
        score += 80.0
    if parsed.country_code:
        score += 30.0
    if candidate.population:
        score += min(15.0, math.log10(candidate.population) * 3.0)
    if parsed.soft_qualifier:
        soft = _norm(parsed.soft_qualifier)
        qualifier_score = max(
            (
                fuzz.WRatio(soft, _norm(value))
                for value in (
                    candidate.admin1,
                    candidate.country,
                    f"{candidate.admin1} {candidate.country}",
                )
                if value
            ),
            default=0,
        )
        if qualifier_score >= 90:
            score += 35.0
        elif qualifier_score >= 75:
            score += 15.0
    return score


def _will_rain(daily_code: int | None, precip_prob: int | None) -> bool:
    """OR, so light rain showers with low confidence still surface."""
    if daily_code is not None and int(daily_code) in RAINY_CODES:
        return True
    if precip_prob is not None and int(precip_prob) >= RAIN_PROBABILITY_THRESHOLD:
        return True
    return False


def _hourly_forecast(
    hourly: dict,
    current_time: str | None,
    hours: int = 168,
) -> dict[str, dict[str, list]]:
    """The next `hours` hours, the current local hour first, as
    `{"2024-05-15": {"14": [temperature, condition, precipitation_probability]}}`.

    A dict per hour more than doubles the answer, and the provider bills it
    again on each later turn. 168 hours = 7 days, enough to answer 'what
    time will it rain on Saturday' from any day of the week."""
    times = hourly.get("time") or []
    temps = hourly.get("temperature_2m") or []
    codes = hourly.get("weather_code") or []
    probs = hourly.get("precipitation_probability") or []

    start_idx = 0
    if current_time:
        # current_time looks like "2024-05-15T14:30"; hourly times are
        # "2024-05-15T14:00". Match on the "YYYY-MM-DDTHH" prefix.
        prefix = current_time[:13]
        for i, t in enumerate(times):
            if isinstance(t, str) and t.startswith(prefix):
                start_idx = i
                break

    end_idx = min(start_idx + hours, len(times))
    out: dict[str, dict[str, list]] = {}
    for i in range(start_idx, end_idx):
        out.setdefault(times[i][:10], {})[times[i][11:13]] = [
            temps[i] if i < len(temps) else None,
            _describe(codes[i] if i < len(codes) else None),
            probs[i] if i < len(probs) else None,
        ]
    return out


def _daily_summary(daily: dict, idx: int, override: dict | None = None) -> dict:
    """One day's summary out of Open-Meteo's parallel arrays. `override`
    replaces `weather_code` and/or `precipitation_probability` (see
    `_today_override`)."""
    def _at(key):
        v = daily.get(key) or []
        return v[idx] if len(v) > idx else None

    code = _at("weather_code")
    prob = _at("precipitation_probability_max")
    if override:
        if override.get("weather_code") is not None:
            code = override["weather_code"]
        if override.get("precipitation_probability") is not None:
            prob = override["precipitation_probability"]
    return {
        "date": _at("time"),
        "temperature_high": _at("temperature_2m_max"),
        "temperature_low": _at("temperature_2m_min"),
        "condition": _describe(code),
        "precipitation_probability": prob,
        "will_rain": _will_rain(code, prob),
        # ISO 8601 local-time strings, verbatim.
        "sunrise": _at("sunrise"),
        "sunset": _at("sunset"),
    }


def _today_override(hourly: dict, current_time: str | None) -> dict:
    """Max precipitation_probability and worst weather code over the remaining
    hours of today, or {} when hourly data is missing.

    Open-Meteo's daily values cover the WHOLE day: after a rainy morning they
    keep saying 'today: 70% rain' all afternoon."""
    times = hourly.get("time") or []
    probs = hourly.get("precipitation_probability") or []
    codes = hourly.get("weather_code") or []
    if not current_time or not times:
        return {}
    today_date = current_time[:10]
    cur_hour = current_time[:13]
    max_prob: int | None = None
    worst_rainy: int | None = None
    fallback_code: int | None = None
    for i, t in enumerate(times):
        if not isinstance(t, str) or not t.startswith(today_date) or t < cur_hour:
            continue
        if i < len(probs) and probs[i] is not None:
            p = int(probs[i])
            if max_prob is None or p > max_prob:
                max_prob = p
        if i < len(codes) and codes[i] is not None:
            c = int(codes[i])
            if c in RAINY_CODES:
                if worst_rainy is None or c > worst_rainy:
                    worst_rainy = c
            elif fallback_code is None or c > fallback_code:
                fallback_code = c
    code = worst_rainy if worst_rainy is not None else fallback_code
    return {"precipitation_probability": max_prob, "weather_code": code}


def _next_rain_window(hourly: dict, current_time: str | None) -> dict | None:
    """The next contiguous block of hours at or above
    ``RAIN_PROBABILITY_THRESHOLD``, or ``None``.

    ``start`` and ``end`` are ISO 8601 hours; ``end`` is the first dry hour
    AFTER the window. When the window runs to the edge of the forecast,
    ``ends_after_forecast`` is True and ``end`` is None, and the model should
    say "rain continues past <last hour>".

    Precomputed because a model that scanned ``hourly_forecast`` itself gave
    only the start time."""
    times = hourly.get("time") or []
    probs = hourly.get("precipitation_probability") or []
    if not current_time or not times:
        return None
    cur_hour = current_time[:13]
    start_idx: int | None = None
    end_idx: int | None = None
    peak: int = 0
    for i, t in enumerate(times):
        if not isinstance(t, str) or t < cur_hour:
            continue
        prob = probs[i] if i < len(probs) else None
        if prob is None:
            continue
        p = int(prob)
        if start_idx is None:
            if p >= RAIN_PROBABILITY_THRESHOLD:
                start_idx = i
                peak = p
        elif p >= RAIN_PROBABILITY_THRESHOLD:
            peak = max(peak, p)
        else:
            end_idx = i
            break
    if start_idx is None:
        return None
    ends_after_forecast = end_idx is None
    if end_idx is None:
        end_idx = len(times)
    return {
        "start": times[start_idx],
        "end": times[end_idx] if end_idx < len(times) else None,
        "peak_probability": peak,
        "duration_hours": end_idx - start_idx,
        "ends_after_forecast": ends_after_forecast,
    }


def _daily_array(
    daily: dict,
    max_days: int = 14,
    today_override: dict | None = None,
) -> list[dict]:
    """Daily summaries for the next N days. `today_override` is applied to
    entry 0 only."""
    times = daily.get("time") or []
    n = min(len(times), max_days)
    return [
        _daily_summary(daily, i, today_override if i == 0 else None)
        for i in range(n)
    ]


def _build_summary(forecast: dict, location_name: str, units: str) -> dict:
    """Nested by time horizon, so the model picks the sub-object that fits the
    question. A malformed/empty forecast must not crash it."""
    cur = forecast.get("current") or {}
    daily = forecast.get("daily") or {}
    hourly = forecast.get("hourly") or {}

    cur_code = cur.get("weather_code")
    cur_time = cur.get("time")
    today_over = _today_override(hourly, cur_time)

    return {
        "location": location_name,
        "current_local_time": cur_time,
        "units": "°F" if units == "fahrenheit" else "°C",
        "now": {
            "temperature": cur.get("temperature_2m"),
            "condition": _describe(cur_code),
        },
        "today": _daily_summary(daily, 0, today_over),
        "tomorrow": _daily_summary(daily, 1),
        "hourly_forecast": _hourly_forecast(hourly, cur_time),
        # Indexed 0..13 starting today.
        "daily_next_14d": _daily_array(daily, 14, today_over),
        "next_rain_window": _next_rain_window(hourly, cur_time),
    }


class WeatherClient:
    def __init__(
        self,
        units: str = "celsius",
        default_lat: float | None = None,
        default_lon: float | None = None,
        default_name: str = "",
        http: httpx.AsyncClient | None = None,
        setup_url: str = "",
    ) -> None:
        self._setup_url = setup_url
        self._units = units if units in {"celsius", "fahrenheit"} else "celsius"
        self._http = http or httpx.AsyncClient(timeout=5.0)
        self._owns_http = http is None
        self._geocode_cache: dict[str, _Location] = {}
        self._forecast_cache: dict[tuple[float, float], _CacheEntry] = {}
        self._home: _Location | None = None
        if default_lat is not None and default_lon is not None:
            self._home = _Location(
                name=default_name.strip() or "default location",
                lat=float(default_lat),
                lon=float(default_lon),
            )

    async def aclose(self) -> None:
        if self._owns_http:
            await self._http.aclose()

    async def _get_json(self, label: str, url: str, params: dict) -> dict:
        last_exc: httpx.HTTPError | None = None
        for attempt in range(1, HTTP_ATTEMPTS + 1):
            try:
                r = await self._http.get(url, params=params, timeout=5.0)
                r.raise_for_status()
                try:
                    return r.json()
                except ValueError as e:
                    log_event(
                        logger,
                        "weather.response_error",
                        endpoint=label,
                        error=_exception_summary(e),
                        level=logging.WARNING,
                    )
                    raise WeatherResponseError(_exception_summary(e)) from e
            except httpx.HTTPError as e:
                last_exc = e
                retrying = (
                    attempt < HTTP_ATTEMPTS
                    and _is_retryable_http_error(e)
                )
                log_event(
                    logger,
                    "weather.http_error",
                    endpoint=label,
                    attempt=f"{attempt}/{HTTP_ATTEMPTS}",
                    retrying=retrying,
                    error=_exception_summary(e),
                    level=logging.WARNING,
                )
                if retrying:
                    continue
                raise
        assert last_exc is not None
        raise last_exc

    async def _geocode(self, place: str) -> _Location | None:
        key = place.strip().lower()
        if key in self._geocode_cache:
            return self._geocode_cache[key]
        parsed = _parse_place(place)
        if not parsed.base:
            return None
        params = {"name": parsed.search_name, "count": 20, "language": "en"}
        if parsed.country_code:
            params["countryCode"] = parsed.country_code
        data = await self._get_json("geocode", GEOCODE_URL, params)
        raw_results = data.get("results") or []
        candidates = [
            _candidate_from_result(res, parsed.base)
            for res in raw_results
            if res.get("latitude") is not None and res.get("longitude") is not None
        ]
        scored = [
            (score, candidate)
            for candidate in candidates
            if (score := _candidate_score(parsed, candidate)) is not None
        ]
        if not scored:
            log_event(
                logger,
                "weather.geocode",
                query=repr(parsed.raw),
                base=repr(parsed.base),
                admin1=repr(parsed.admin1),
                country=repr(parsed.country_code),
                soft=repr(parsed.soft_qualifier),
                candidates=len(candidates),
                outcome="no_match",
            )
            return None
        scored.sort(key=lambda item: item[0], reverse=True)
        res = scored[0][1]
        full_name = _candidate_display_name(res)
        loc = _Location(
            name=full_name,
            lat=res.lat,
            lon=res.lon,
        )
        while len(self._geocode_cache) >= GEOCODE_CACHE_MAX:
            self._geocode_cache.pop(next(iter(self._geocode_cache)))
        self._geocode_cache[key] = loc
        log_event(
            logger,
            "weather.geocode",
            query=repr(parsed.raw),
            base=repr(parsed.base),
            admin1=repr(parsed.admin1),
            country=repr(parsed.country_code),
            soft=repr(parsed.soft_qualifier),
            candidates=len(candidates),
            selected=repr(loc.name),
            outcome="ok",
        )
        return loc

    async def _forecast(self, loc: _Location) -> dict:
        # 4 decimals (~11 m) collapse geocoded and default-coordinate lookups
        # for the same spot onto one key. `self._units` is fixed per client.
        key = (round(loc.lat, 4), round(loc.lon, 4))
        entry = self._forecast_cache.get(key)
        if entry is not None and (
            time.monotonic() - entry.timestamp
        ) < FORECAST_TTL_SECONDS:
            return entry.data
        data = await self._get_json(
            "forecast",
            FORECAST_URL,
            {
                "latitude": loc.lat,
                "longitude": loc.lon,
                "current": "temperature_2m,weather_code",
                "hourly": (
                    "temperature_2m,weather_code,precipitation_probability"
                ),
                "daily": (
                    "temperature_2m_max,temperature_2m_min,"
                    "precipitation_probability_max,weather_code,"
                    "sunrise,sunset"
                ),
                "temperature_unit": self._units,
                "timezone": "auto",
                "forecast_days": 14,
            },
        )
        while len(self._forecast_cache) >= FORECAST_CACHE_MAX:
            self._forecast_cache.pop(next(iter(self._forecast_cache)))
        self._forecast_cache[key] = _CacheEntry(
            timestamp=time.monotonic(), data=data,
        )
        return data

    async def get_weather(self, location: str = "") -> dict:
        explicit_place = (location or "").strip()
        loc = self._home if not explicit_place else None
        if loc is None:
            place = explicit_place
            if not place:
                setup_hint = self._setup_url or "/assistant/weather/"
                return {
                    "error": "no location specified and no weather default "
                    f"configured (visit {setup_hint} to set one)",
                }
            try:
                loc = await self._geocode(place)
            except (httpx.HTTPError, WeatherResponseError) as e:
                return _upstream_failure_payload(
                    f"geocoding failed: {_upstream_summary(e)}"
                )
            if loc is None:
                return {"error": f"couldn't find location: {place}"}
        try:
            forecast = await self._forecast(loc)
        except (httpx.HTTPError, WeatherResponseError) as e:
            return _upstream_failure_payload(
                f"weather lookup failed: {_upstream_summary(e)}"
            )
        return _build_summary(forecast, loc.name, self._units)
