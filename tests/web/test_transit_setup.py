# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from jasper.control.service_restart import RestartResult

import os
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import pytest

from jasper.platform import atomic_io, env_file
from jasper.platform.systemd import make_http_server
from jasper.tools.location_state import SavedLocation
from jasper.web import transit_page, transit_setup
from jasper.control.service_restart import RestartOutcome

MIDTOWN = SavedLocation(40.758, -73.985, "Midtown")
_MIDTOWN_WEATHER_ENV = {"JASPER_WEATHER_LAT": "40.758", "JASPER_WEATHER_LON": "-73.985"}


def test_owned_env_keys_includes_provider_keys():
    keys = transit_setup._owned_env_keys()
    assert "JASPER_SUBWAY_STATION_ID" in keys
    assert "JASPER_MTA_BUSTIME_KEY" in keys
    assert "JASPER_BUS_STOPS" in keys
    assert "JASPER_CITIBIKE_STATIONS" in keys
    assert "JASPER_CITIBIKE_EBIKE_ONLY" in keys
    assert "JASPER_TRAVEL_DEFAULT_MODE" in keys


class _StubBus:
    """Captures the key probes and reports the validity that the test wants."""
    def __init__(self, accept: bool):
        self.accept = accept
        self.probed: list[str] = []

    def validate_credentials(self, credentials):
        value = credentials.get("JASPER_MTA_BUSTIME_KEY", "")
        self.probed.append(value)
        if self.accept:
            return None
        return {"JASPER_MTA_BUSTIME_KEY": "rejected by stub"}


def test_apply_save_subway_pick_persists():
    form = {"nyc_subway_stop": "B12", "nyc_subway_direction": "uptown"}
    new, err = transit_setup._apply_save(form, {}, bus_provider=_StubBus(True))
    assert err is None
    assert new["JASPER_SUBWAY_STATION_ID"] == "B12"
    assert new["JASPER_SUBWAY_DEFAULT_DIRECTION"] == "uptown"


def test_apply_save_travel_default_mode_persists():
    form = {"travel_default_mode": "drive"}
    new, err = transit_setup._apply_save(form, {}, bus_provider=_StubBus(True))
    assert err is None
    assert new["JASPER_TRAVEL_DEFAULT_MODE"] == "drive"


def test_apply_save_invalid_travel_default_mode_errors():
    new, err = transit_setup._apply_save(
        {"travel_default_mode": "hovercraft"},
        {"JASPER_TRAVEL_DEFAULT_MODE": "transit"},
        bus_provider=_StubBus(True),
    )
    assert err is not None
    assert "Default travel mode" in err
    assert new == {"JASPER_TRAVEL_DEFAULT_MODE": "transit"}


def test_apply_routes_save_accepts_google_key_chars():
    key = "AIzaSySynthetic-Test_Key"
    new, err = transit_setup._apply_routes_save({"google_routes_key": key}, {})
    assert err is None
    assert new == {"GOOGLE_ROUTES_API_KEY": key}


def test_apply_routes_save_rejects_whitespace_in_key():
    new, err = transit_setup._apply_routes_save(
        {"google_routes_key": "AIzaSySynthetic Test"},
        {},
    )
    assert err is not None
    assert "whitespace" in err
    assert new == {}


def test_apply_routes_save_blank_preserves_existing_key():
    current = {"GOOGLE_ROUTES_API_KEY": "AIzaSySynthetic-Keep_Key"}
    new, err = transit_setup._apply_routes_save({"google_routes_key": ""}, current)
    assert err is None
    assert new == current


def test_apply_routes_save_clear_removes_existing_key():
    current = {"GOOGLE_ROUTES_API_KEY": "AIzaSySynthetic-Clear_Key"}
    new, err = transit_setup._apply_routes_save(
        {"google_routes_clear_key": "1"},
        current,
    )
    assert err is None
    assert new == {}


@pytest.mark.parametrize(
    'key,saved,form',
    [
        # A marker key with its cleared value is an explicit deselection.
        ('JASPER_SUBWAY_DEFAULT_DIRECTION', 'uptown', {'nyc_subway_direction': 'both'}),
        ('JASPER_CITIBIKE_EBIKE_ONLY', '1', {'citibike_card': '1', 'citibike_station:abc': '9 Av'}),
        ('JASPER_CITIBIKE_STATIONS', 'abc|9 Av,def|Atlantic', {'citibike_card': '1'}),
    ],
    ids=['direction-both', 'ebike-unchecked', 'stations-empty'],
)
def test_apply_save_clears_deselected_preference(key, saved, form):
    current = {key: saved}
    new, err = transit_setup._apply_save(form, current, bus_provider=_StubBus(True))
    assert err is None
    assert key not in new


def test_apply_save_empty_picks_preserve_existing():
    """The saved key unlocks the bus card; a locked card drops the bus stops."""
    current = {
        "JASPER_SUBWAY_STATION_ID": "B12",
        "JASPER_MTA_BUSTIME_KEY": "preexisting-key",
    }
    form = {"nyc_bus_stops_manual": "MTA_100001|7 Av/42 St eastbound"}
    new, err = transit_setup._apply_save(form, current, bus_provider=_StubBus(True))
    assert err is None
    assert new["JASPER_SUBWAY_STATION_ID"] == "B12"
    assert new["JASPER_BUS_STOPS"] == "MTA_100001|7 Av/42 St eastbound"


def test_apply_save_valid_bus_key_is_persisted_after_probe():
    bus = _StubBus(accept=True)
    form = {"nyc_bus_key": "fresh-key"}
    new, err = transit_setup._apply_save(form, {}, bus_provider=bus)
    assert err is None
    assert bus.probed == ["fresh-key"]
    assert new["JASPER_MTA_BUSTIME_KEY"] == "fresh-key"


def test_apply_save_rejected_bus_key_returns_error_and_preserves_state():
    bus = _StubBus(accept=False)
    current = {"JASPER_MTA_BUSTIME_KEY": "old-key"}
    form = {"nyc_bus_key": "bad-key"}
    new, err = transit_setup._apply_save(form, current, bus_provider=bus)
    assert err is not None
    assert "BusTime" in err
    assert new == current


def test_apply_save_blank_key_keeps_existing():
    bus = _StubBus(accept=True)
    current = {"JASPER_MTA_BUSTIME_KEY": "old-key"}
    new, err = transit_setup._apply_save(
        {"nyc_bus_key": "  "}, current, bus_provider=bus,
    )
    assert err is None
    assert new["JASPER_MTA_BUSTIME_KEY"] == "old-key"
    assert bus.probed == []  # no probe for blank


def test_apply_save_locked_card_ignores_bus_picks_without_key():
    """Only a crafted POST can submit stops while the card is locked."""
    new, err = transit_setup._apply_save(
        {"nyc_bus_stops_manual": "MTA_100001|7 Av/42 St eastbound"},
        {},  # no key in state, no key in form
        bus_provider=_StubBus(True),
    )
    assert err is None
    assert "JASPER_BUS_STOPS" not in new


def test_apply_save_locked_card_accepts_bus_picks_when_key_set_via_form():
    bus = _StubBus(accept=True)
    new, err = transit_setup._apply_save(
        {
            "nyc_bus_key": "fresh-key",
            "nyc_bus_stops_manual": "MTA_100001|7 Av/42 St eastbound",
        },
        {},
        bus_provider=bus,
    )
    assert err is None
    assert new["JASPER_MTA_BUSTIME_KEY"] == "fresh-key"
    assert new["JASPER_BUS_STOPS"] == "MTA_100001|7 Av/42 St eastbound"


def test_apply_save_subway_direction_default_when_unset_renders_both():
    """A page that preselects "uptown" would save it on the next untouched submit."""
    body = transit_setup.index_html({}, home=MIDTOWN).decode()
    assert 'value="both" selected' in body


def test_apply_save_no_citibike_marker_preserves_existing():
    """Without `citibike_card` the card was not on the page (outside coverage)."""
    current = {
        "JASPER_CITIBIKE_STATIONS": "abc|9 Av",
        "JASPER_CITIBIKE_EBIKE_ONLY": "1",
    }
    new, err = transit_setup._apply_save({}, current, bus_provider=_StubBus(True))
    assert err is None
    assert new["JASPER_CITIBIKE_STATIONS"] == "abc|9 Av"
    assert new["JASPER_CITIBIKE_EBIKE_ONLY"] == "1"


def test_apply_save_citibike_stations_persisted():
    form = {
        "citibike_card": "1",
        "citibike_station:abc": "9 Av", "citibike_station:def": "Atlantic, 4 | Av",
    }
    new, err = transit_setup._apply_save(form, {}, bus_provider=_StubBus(True))
    assert err is None
    assert new["JASPER_CITIBIKE_STATIONS"] == "abc|9 Av,def|Atlantic 4 Av"
    assert "JASPER_CITIBIKE_EBIKE_ONLY" not in new


def test_apply_save_citibike_ebike_only_checkbox_persists():
    form = {
        "citibike_card": "1",
        "citibike_station:abc": "9 Av",
        "citibike_ebike_only": "on",  # HTML checkbox default value
    }
    new, err = transit_setup._apply_save(form, {}, bus_provider=_StubBus(True))
    assert err is None
    assert new["JASPER_CITIBIKE_EBIKE_ONLY"] == "1"


def test_apply_save_citibike_does_not_disturb_other_providers():
    current = {
        "JASPER_SUBWAY_STATION_ID": "B12",
        "JASPER_MTA_BUSTIME_KEY": "preexisting-key",
        "JASPER_BUS_STOPS": "MTA_100001|7 Av/42 St eastbound",
    }
    form = {
        "citibike_card": "1", "citibike_station:abc": "9 Av",
        "citibike_ebike_only": "on",
    }
    new, err = transit_setup._apply_save(form, current, bus_provider=_StubBus(True))
    assert err is None
    assert new["JASPER_SUBWAY_STATION_ID"] == "B12"
    assert new["JASPER_MTA_BUSTIME_KEY"] == "preexisting-key"
    assert new["JASPER_BUS_STOPS"] == "MTA_100001|7 Av/42 St eastbound"
    assert new["JASPER_CITIBIKE_STATIONS"] == "abc|9 Av"
    assert new["JASPER_CITIBIKE_EBIKE_ONLY"] == "1"


def test_apply_clear_drops_only_owned_keys():
    current = {
        "JASPER_SUBWAY_STATION_ID": "B12",
        "JASPER_BUS_STOPS": "MTA_X|x",
        "JASPER_CITIBIKE_STATIONS": "abc|9 Av",
        "JASPER_CITIBIKE_EBIKE_ONLY": "1",
        "JASPER_TRAVEL_DEFAULT_MODE": "drive",
        "FOREIGN_KEY": "kept",
    }
    new = transit_setup._apply_clear(current)
    assert "JASPER_SUBWAY_STATION_ID" not in new
    assert "JASPER_BUS_STOPS" not in new
    assert "JASPER_CITIBIKE_STATIONS" not in new
    assert "JASPER_CITIBIKE_EBIKE_ONLY" not in new
    assert "JASPER_TRAVEL_DEFAULT_MODE" not in new
    assert new["FOREIGN_KEY"] == "kept"


def test_index_html_with_coords_shows_subway_card(monkeypatch):
    html = transit_setup.index_html({}, home=MIDTOWN).decode()
    # The subway card is keyless.
    assert "NYC Subway" in html
    assert "Times Sq" in html  # nearest stop
    assert "needs an API key" in html
    assert "register" in html.lower() or "get a free" in html.lower()


def test_index_html_with_coords_shows_citibike_card(monkeypatch):
    import jasper.transit.citibike as citibike_mod

    info = {"data": {"stations": [
        {"station_id": "abc", "name": "9 Av & 41 St",
         "lat": 40.65, "lon": -74.0, "capacity": 35},
    ]}}
    status = {"data": {"stations": [
        {"station_id": "abc",
         "num_bikes_available": 7, "num_ebikes_available": 3,
         "num_docks_available": 25,
         "is_renting": 1, "is_returning": 1, "is_installed": 1,
         "last_reported": 1700000000},
    ]}}
    monkeypatch.setattr(
        citibike_mod, "fetch_feed",
        lambda url, ttl, **kw: (
            info if url == citibike_mod.STATION_INFO_URL else status
        ),
    )

    html = transit_setup.index_html({}, home=MIDTOWN).decode()
    assert "Citi Bike" in html
    # 7 bikes - 3 e-bikes = 4 classic.
    assert "4 classic, 3 e-bikes, 25 docks" in html
    assert "Only mention e-bikes" in html
    assert 'name="citibike_card"' in html


def test_index_html_with_coords_renders_ebike_only_checked_when_set(monkeypatch):
    import jasper.transit.citibike as citibike_mod
    monkeypatch.setattr(
        citibike_mod, "fetch_feed",
        lambda url, ttl, **kw: {"data": {"stations": []}},
    )
    state = {"JASPER_CITIBIKE_EBIKE_ONLY": "1"}
    html = transit_setup.index_html(state, home=MIDTOWN).decode()
    assert 'name="citibike_ebike_only" form="save-form" checked' in html


def test_index_html_outside_nyc_shows_no_coverage():
    html = transit_setup.index_html(
        {}, home=SavedLocation(51.5, -0.1, "London"),
    ).decode()
    assert "No transit support" in html
    assert "NYC Subway" not in html


@pytest.fixture
def wizard_server(tmp_path: Path, monkeypatch):
    """Yields (base_url, state_path, restarts). The home location is read from
    ``tmp_path / "weather.env"``."""
    state_path = str(tmp_path / "transit.env")
    weather_path = str(tmp_path / "weather.env")
    restarts: list[None] = []
    # Patched where it is looked up: the handler imports it from _common.
    monkeypatch.setattr(
        transit_setup, "restart_voice_daemon",
        lambda: RestartResult(restarts.append(None) or RestartOutcome.RAN),
    )
    server = make_http_server(("127.0.0.1", 0), transit_setup._make_handler({
        "state_path": state_path, "weather_path": weather_path,
    }))
    th = threading.Thread(target=server.serve_forever, daemon=True)
    th.start()
    try:
        port = server.server_address[1]
        yield (f"http://127.0.0.1:{port}", state_path, restarts)
    finally:
        server.shutdown()
        server.server_close()


def _post(url: str, form: dict) -> urllib.request.addinfourl:
    import http.cookiejar
    from tests._web_test_helpers import CSRF_COOKIE_NAME, CSRF_FORM_FIELD

    parsed = urllib.parse.urlparse(url)
    base = f"{parsed.scheme}://{parsed.netloc}"
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(jar),
    )
    opener.open(base + "/").read()
    token = ""
    for cookie in jar:
        if cookie.name == CSRF_COOKIE_NAME:
            token = cookie.value
            break

    payload = dict(form)
    if token:
        payload[CSRF_FORM_FIELD] = token
    body = urllib.parse.urlencode(payload).encode()
    req = urllib.request.Request(url, data=body, method="POST")
    try:
        return opener.open(req)
    except urllib.error.HTTPError as e:
        return e


def test_handler_get_without_home_links_to_weather_page(wizard_server):
    base_url, _, _ = wizard_server
    with urllib.request.urlopen(f"{base_url}/") as r:
        body = r.read().decode()
    assert r.status == 200
    assert f'href="{transit_page.HOME_LOCATION_HREF}"' in body
    assert 'id="save-form"' not in body


def test_handler_post_save_restarts_voice(wizard_server):
    base_url, state_path, restarts = wizard_server
    r = _post(f"{base_url}/save", {
        "nyc_subway_stop": "B12",
        "nyc_subway_direction": "uptown",
    })
    assert r.status in (200, 303)
    assert len(restarts) == 1
    state = env_file.read_env_file(state_path)
    assert state["JASPER_SUBWAY_STATION_ID"] == "B12"


def test_handler_post_clear_wipes_owned_keys(wizard_server):
    base_url, state_path, restarts = wizard_server
    atomic_io.write_env_file(state_path, {
        "JASPER_SUBWAY_STATION_ID": "B12",
        "FOREIGN": "kept",
    }, mode=transit_setup.TRANSIT_FILE_MODE, owner="a test")
    r = _post(f"{base_url}/clear", {})
    assert r.status in (200, 303)
    assert len(restarts) == 1
    state = env_file.read_env_file(state_path)
    assert "JASPER_SUBWAY_STATION_ID" not in state
    assert state.get("FOREIGN") == "kept"


def test_handler_clear_relocks_bus_card_on_next_render(wizard_server, tmp_path):
    """The page finds stops near the home location in weather.env."""
    base_url, state_path, _restarts = wizard_server
    atomic_io.write_env_file(
        str(tmp_path / "weather.env"), _MIDTOWN_WEATHER_ENV, mode=0o640,
        owner="a test",
    )
    atomic_io.write_env_file(state_path, {
        "JASPER_MTA_BUSTIME_KEY": "configured-key",
        "JASPER_BUS_STOPS": "MTA_100001|7 Av/42 St eastbound",
    }, mode=transit_setup.TRANSIT_FILE_MODE, owner="a test")

    with urllib.request.urlopen(f"{base_url}/") as r:
        body_before = r.read().decode()
    assert "needs an API key" not in body_before

    _post(f"{base_url}/clear", {})

    with urllib.request.urlopen(f"{base_url}/") as r:
        body_after = r.read().decode()
    assert "needs an API key" in body_after
    assert "configured-key" not in body_after


def test_handler_save_uses_registry_bus_provider_by_default(wizard_server, monkeypatch):
    base_url, state_path, _restarts = wizard_server
    stub = _StubBus(accept=True)
    monkeypatch.setattr(
        transit_setup, "by_id",
        lambda pid: stub if pid == "nyc_bus" else None,
    )

    _post(f"{base_url}/save", {"nyc_bus_key": "test-key"})
    assert stub.probed == ["test-key"]
    state = env_file.read_env_file(state_path)
    assert state["JASPER_MTA_BUSTIME_KEY"] == "test-key"


def test_handler_unknown_route_returns_404(wizard_server):
    base_url, _, _ = wizard_server
    r = _post(f"{base_url}/nope", {})
    assert r.status == 404


def test_transit_env_file_mode_is_0640(tmp_path: Path):
    """The BusTime key: 0640, as ``SECRET_ENV_MODE``, not the wake file's 0644."""
    p = tmp_path / "transit.env"
    atomic_io.write_env_file(str(p), {"K": "v"}, mode=transit_setup.TRANSIT_FILE_MODE, owner="a test")
    assert os.stat(p).st_mode & 0o777 == 0o640


def test_system_instruction_includes_transit_nudge_when_unconfigured():
    from jasper.voice.prompt import build_system_instruction
    prompt = build_system_instruction(location="", transit_configured=False)
    assert "jts.local/assistant/transit/" in prompt
    # Conditional, not an absolute "never".
    assert "If the user asks" in prompt or "if the user asks" in prompt


def test_system_instruction_omits_transit_nudge_when_configured():
    from jasper.voice.prompt import build_system_instruction
    prompt = build_system_instruction(location="", transit_configured=True)
    assert "jts.local/assistant/transit/" not in prompt


def test_system_instruction_includes_travel_routes_nudge_when_unconfigured():
    from jasper.voice.prompt import build_system_instruction
    prompt = build_system_instruction(
        location="",
        travel_routes_configured=False,
        hostname="jts2.local",
    )
    assert "Travel time isn't set up yet" in prompt
    assert "jts2.local/assistant/transit/" in prompt
    assert "Google Routes API key" in prompt


def test_system_instruction_omits_travel_routes_nudge_when_configured():
    from jasper.voice.prompt import build_system_instruction
    prompt = build_system_instruction(location="", travel_routes_configured=True)
    assert "Travel time isn't set up yet" not in prompt


def test_system_instruction_transit_configured_defaults_to_true():
    from jasper.voice.prompt import build_system_instruction
    prompt = build_system_instruction(location="")
    assert "jts.local/assistant/transit/" not in prompt
