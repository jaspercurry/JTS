# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The speaker's one saved home location.

The weather wizard is its only writer (``weather.env``). Weather questions
that name no place, the transit page's nearby stops, and the travel-time
origin all read it through ``parse_home_location``.
"""
from __future__ import annotations

from dataclasses import dataclass


WEATHER_FILE_MODE = 0o640
WEATHER_ENV_OWNER = "JTS /assistant/weather wizard"
WEATHER_LAT_ENV = "JASPER_WEATHER_LAT"
WEATHER_LON_ENV = "JASPER_WEATHER_LON"
WEATHER_DISPLAY_NAME_ENV = "JASPER_WEATHER_DISPLAY_NAME"
WEATHER_DEFAULT_LOCATION_ENV = "JASPER_DEFAULT_LOCATION"
WEATHER_UNITS_ENV = "JASPER_WEATHER_UNITS"


@dataclass(frozen=True)
class SavedLocation:
    lat: float
    lon: float
    display_name: str = ""


# Three decimals are ~110 m, so saved coordinates do not pinpoint a house.
COORD_PRECISION_DECIMALS = 3


def round_coord(value: float) -> float:
    return round(value, COORD_PRECISION_DECIMALS)


class CoordinateError(ValueError):
    """Invalid manual coordinates; the message is suitable for a wizard."""


def parse_manual_coordinates(lat_text: str, lon_text: str) -> SavedLocation | None:
    lat_text, lon_text = lat_text.strip(), lon_text.strip()
    if not (lat_text or lon_text):
        return None
    if not (lat_text and lon_text):
        raise CoordinateError("Enter both latitude and longitude, or use the location field.")
    try:
        lat, lon = round_coord(float(lat_text)), round_coord(float(lon_text))
    except ValueError as exc:
        raise CoordinateError("Latitude and longitude must be numbers.") from exc
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise CoordinateError("Latitude must be -90..90 and longitude -180..180.")
    return SavedLocation(lat, lon, f"Manual: {lat:.3f}, {lon:.3f}")


def parse_home_location(state: dict[str, str]) -> SavedLocation | None:
    """Return the saved home location, or None when coords are absent."""
    try:
        lat_raw = state.get(WEATHER_LAT_ENV, "").strip()
        lon_raw = state.get(WEATHER_LON_ENV, "").strip()
        if not lat_raw or not lon_raw:
            return None
        lat = float(lat_raw)
        lon = float(lon_raw)
    except ValueError:
        return None
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return None
    return SavedLocation(
        lat=lat,
        lon=lon,
        display_name=state.get(WEATHER_DISPLAY_NAME_ENV, "").strip(),
    )


def weather_env_for_location(
    loc: SavedLocation,
    *,
    units: str | None = None,
) -> dict[str, str]:
    """Weather env entries for a saved coordinate location."""
    display = loc.display_name or f"{loc.lat:.3f}, {loc.lon:.3f}"
    out = {
        WEATHER_LAT_ENV: f"{loc.lat:.3f}",
        WEATHER_LON_ENV: f"{loc.lon:.3f}",
        WEATHER_DISPLAY_NAME_ENV: display,
        WEATHER_DEFAULT_LOCATION_ENV: display,
    }
    if units:
        out[WEATHER_UNITS_ENV] = units
    return out

