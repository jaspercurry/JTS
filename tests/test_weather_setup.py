# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Tests for the /assistant/weather/ setup wizard."""
from __future__ import annotations

from jasper.control.service_restart import RestartResult

import threading
import urllib.parse
import urllib.request
from http.cookiejar import CookieJar

import pytest

from jasper.platform import env_file
from jasper.transit import geocode as geocode_mod
from jasper.web import _common, weather_setup
from jasper.web._common import RestartOutcome


def test_apply_save_geocodes_and_writes_weather_location(monkeypatch):
    monkeypatch.setattr(geocode_mod, "geocode", lambda q, **kw: geocode_mod.GeocodeResult(
        lat=27.9506,
        lon=-82.4572,
        display_name="Tampa, Hillsborough County, Florida, United States",
        source="nominatim",
    ))
    new, err = weather_setup._apply_save(
        {"location": "Tampa, FL", "units": "fahrenheit"},
        {},
    )
    assert err is None
    assert new[weather_setup.LAT_ENV] == "27.951"
    assert new[weather_setup.LON_ENV] == "-82.457"
    assert "Tampa" in new[weather_setup.DISPLAY_NAME_ENV]
    assert new[weather_setup.DEFAULT_LOCATION_ENV] == new[weather_setup.DISPLAY_NAME_ENV]
    assert new[weather_setup.UNITS_ENV] == "fahrenheit"


@pytest.mark.parametrize("lat,lon", [("40.758292", "-73.985324"), ("40", ""), ("bad", "0"), ("91", "0")])
def test_manual_coordinates_bypass_geocoding(monkeypatch, lat, lon):
    def fail(*a, **kw):
        pytest.fail("manual coords should not call geocode")

    monkeypatch.setattr(geocode_mod, "geocode", fail)
    current = {"foo": "preserved"}
    new, err = weather_setup._apply_save(
        {"manual_lat": lat, "manual_lon": lon, "location": "unused"}, current,
    )
    if lat == "40.758292":
        assert err is None
        assert new[weather_setup.LAT_ENV] == "40.758"
        assert new[weather_setup.LON_ENV] == "-73.985"
        assert new[weather_setup.DISPLAY_NAME_ENV] == "Manual: 40.758, -73.985"
        assert new["foo"] == "preserved"
    else:
        assert err is not None
        assert new is current


def test_weather_handler_save_writes_env_and_restarts(monkeypatch, tmp_path):
    monkeypatch.setattr(geocode_mod, "geocode", lambda q, **kw: geocode_mod.GeocodeResult(
        lat=48.8566,
        lon=2.3522,
        display_name="Paris, France",
        source="nominatim",
    ))
    restart_calls = []
    monkeypatch.setattr(
        weather_setup, "restart_voice_daemon",
        lambda: RestartResult(restart_calls.append(1) or RestartOutcome.RAN),
    )

    state_path = tmp_path / "weather.env"
    srv = weather_setup.make_server(("127.0.0.1", 0), state_path=str(state_path))
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        jar = CookieJar()
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
        opener.open(base + "/").read()
        csrf = ""
        for cookie in jar:
            if cookie.name == _common.CSRF_COOKIE_NAME:
                csrf = cookie.value
        data = urllib.parse.urlencode({
            "csrf_token": csrf,
            "location": "Paris, France",
            "units": "celsius",
        }).encode()
        opener.open(
            urllib.request.Request(base + "/save", data=data, method="POST"),
        )
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2)

    fields = env_file.read_env_file(str(state_path))
    assert fields[weather_setup.DISPLAY_NAME_ENV] == "Paris, France"
    assert fields[weather_setup.UNITS_ENV] == "celsius"
    assert restart_calls == [1]
