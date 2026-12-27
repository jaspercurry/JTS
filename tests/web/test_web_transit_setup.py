# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Tests for the /assistant/transit/ wizard after its migration to the canonical look."""
from __future__ import annotations

from jasper.control.service_restart import RestartResult

import html
import http
import os
import logging
import stat
import urllib.parse
from html.parser import HTMLParser

import pytest

from jasper.platform import atomic_io
from jasper.tools.location_state import parse_home_location
from jasper.transit import citibike
from jasper.transit.base import Stop, TransitError
from jasper.transit.bus import parse_bus_stops
from jasper.transit.providers import nyc_bus
from jasper.web import transit_page, transit_setup
from jasper.control.service_restart import RestartOutcome
from jasper.web._common import RESTART_CLAUSE

from tests._web_test_helpers import assert_canonical_page, make_real_handler

# A 43-char token, the shape secrets.token_urlsafe(32) produces.
TOKEN = "x" * 43


# ---- Coords fixtures ------------------------------------------------------
# Midtown Manhattan is inside the NYC bbox (subway + bus + Citi Bike cards render);
# London is outside every provider's bbox (no-coverage card). `_render` reads
# the home location from these weather keys, as the handler reads weather.env.
NYC_STATE = {
    "JASPER_WEATHER_LAT": "40.76",
    "JASPER_WEATHER_LON": "-73.99",
    "JASPER_WEATHER_DISPLAY_NAME": "Midtown, Manhattan",
}
NYC_COORDS = (40.76, -73.99)
LONDON_STATE = {
    "JASPER_WEATHER_LAT": "51.5",
    "JASPER_WEATHER_LON": "-0.1",
    "JASPER_WEATHER_DISPLAY_NAME": "London",
}


@pytest.fixture
def stub_gbfs(monkeypatch):
    """Stub the Citi Bike GBFS fetch so the with-coords render never makes a
    real HTTP call (the card SIRI/GBFS-probes during render)."""
    import jasper.transit.citibike as citibike_mod
    monkeypatch.setattr(
        citibike_mod, "fetch_feed",
        lambda url, ttl, **kw: {"data": {"stations": []}},
    )


def _render(
    state: dict[str, str],
    flash: str = "",
    *,
    routes_state: dict[str, str] | None = None,
    back_href: str = "/",
) -> str:
    return transit_setup.index_html(
        state,
        TOKEN,
        home=parse_home_location(state),
        routes_state=routes_state,
        status_msg=flash,
        back_href=back_href,
    ).decode()


# ---- Canonical document shell --------------------------------------------


def test_transit_page_is_canonical_document():
    out = _render({})
    assert_canonical_page(out)
    # The old hand-rolled body styling must be gone.
    assert "max-width: 620px" not in out
    assert "1db954" not in out  # no legacy Spotify-green hex


def test_transit_page_links_page_specific_stylesheet():
    out = _render({})
    assert "/assets/transit/transit.css?v=" in out


def test_transit_page_has_shared_app_header():
    out = _render({})
    assert_canonical_page(out)
    assert '<h1 class="app-header__title">Transit</h1>' in out
    assert '<use href="#icon-back">' in out


def test_transit_page_honors_safe_back_href():
    out = _render({}, back_href="/assistant/tools/pack/nyc-transit/")
    assert 'href="/assistant/tools/pack/nyc-transit/"' in out


def test_transit_page_loads_es_module_not_inline_script():
    out = _render(NYC_STATE)
    assert '<script type="module" src="/assets/shared/js/confirm-page.js">' in out
    assert "<script>" not in out
    assert "jtsConfirmSubmit" not in out  # legacy inline confirm gone


# ---- Forms keep CSRF + their POST actions ---------------------------------


def test_save_and_clear_forms_carry_csrf(stub_gbfs):
    out = _render(NYC_STATE)
    assert 'action="save" id="save-form"' in out
    assert 'action="clear" id="clear-form"' in out
    # Both POST forms include the hidden CSRF field.
    assert out.count('name="csrf_token"') >= 2
    assert 'value="' + TOKEN + '"' in out


def test_forms_use_canonical_field_and_button_vocabulary(stub_gbfs):
    out = _render(NYC_STATE)
    assert 'class="field"' in out
    assert 'class="btn btn--primary"' in out


# ---- Provider cards + conditional logic preserved ------------------------


def test_no_home_location_shows_only_weather_page_link():
    out = _render({})
    assert f'href="{transit_page.HOME_LOCATION_HREF}"' in out
    assert "provider-card" not in out
    assert "<form" not in out


def test_with_coords_renders_subway_card_and_locked_bus_card(stub_gbfs):
    out = _render(NYC_STATE)
    assert "Travel time" in out
    assert "NYC Subway" in out
    assert "provider-card" in out
    # Subway picker present (Port Authority is the nearest hit).
    assert "Port Authority" in out
    # Bus card locked: no key set, so only the register CTA + key input.
    assert "needs an API key" in out
    # The needs-a-key badge names its state, never a colour of its own.
    assert "badge badge--warn" in out


def test_travel_routes_card_masks_saved_key_and_selects_default_mode(stub_gbfs):
    state = {**NYC_STATE, "JASPER_TRAVEL_DEFAULT_MODE": "drive"}
    routes = {"GOOGLE_ROUTES_API_KEY": "AIzaSySynthetic-Test_Key"}
    out = _render(state, routes_state=routes)
    assert "Travel time" in out
    assert "configured" in out
    assert "AIza…_Key" in out
    assert "AIzaSySynthetic-Test_Key" not in out
    assert 'value="drive" selected' in out


def test_travel_routes_card_ignores_stale_process_env_key(stub_gbfs, monkeypatch):
    monkeypatch.setenv("GOOGLE_ROUTES_API_KEY", "AIzaSySynthetic-Stale_Key")
    out = _render(NYC_STATE, routes_state={})
    assert "Travel time" in out
    assert "not configured" in out
    assert "AIzaSySynthetic-Stale_Key" not in out
    assert "process environment" not in out


def test_with_coords_renders_citibike_ebike_toggle(stub_gbfs):
    out = _render(NYC_STATE)
    assert_canonical_page(out)
    assert "Citi Bike" in out
    assert "Only mention e-bikes" in out
    # The household toggle uses the canonical .toggle markup contract, posted
    # with the save form. The literal class="switch" must NOT appear (gating).
    assert 'class="toggle"' in out
    assert 'name="citibike_ebike_only" form="save-form"' in out
    assert 'class="switch"' not in out
    # Hidden marker field always emitted (the "card was rendered" sentinel).
    assert 'name="citibike_card"' in out


def test_ebike_only_checkbox_checked_when_set(monkeypatch):
    import jasper.transit.citibike as citibike_mod
    monkeypatch.setattr(
        citibike_mod, "fetch_feed",
        lambda url, ttl, **kw: {"data": {"stations": []}},
    )
    state = dict(NYC_STATE, JASPER_CITIBIKE_EBIKE_ONLY="enabled")
    out = _render(state)
    assert 'name="citibike_ebike_only" form="save-form" checked' in out


def test_subway_direction_defaults_to_both_when_unset(stub_gbfs):
    """Round-trip safety carried over from the legacy page: an unconfigured
    direction renders 'both' selected, not 'uptown'."""
    out = _render(NYC_STATE)
    assert 'value="both" selected' in out


def test_outside_coverage_shows_no_coverage_card():
    out = _render(LONDON_STATE)
    assert "Travel time" in out
    assert 'id="save-form"' in out
    assert "No transit support" in out
    assert "no-coverage" in out
    # No subway/bus card for an unsupported area.
    assert "NYC Subway" not in out


# ---- A save sends back what the page drew ---------------------------------


class _Form(HTMLParser):
    """The fields a browser posts when Save is pressed on the page as drawn."""

    def __init__(self, page: str) -> None:
        super().__init__()
        self.fields: dict[str, str] = {}
        self._select = ""
        self.feed(page.split('id="clear-form"')[0])

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "select":
            self._select = a["name"]
        elif tag == "option" and "selected" in a:
            self.fields[self._select] = a["value"]
        elif tag == "input" and "name" in a:
            ticks = a["type"] in ("radio", "checkbox")
            if not ticks or "checked" in a:
                assert a["name"] not in self.fields, "read_form keeps one value per name"
                self.fields[a["name"]] = a.get("value", "on" if ticks else "")


SAVED_STOPS = {
    "JASPER_MTA_BUSTIME_KEY": "saved-key",
    "JASPER_SUBWAY_STATION_ID": "B12",
    "JASPER_BUS_STOPS": "200002|Far away stop,MTA_100001",
    "JASPER_CITIBIKE_STATIONS": "far|Far dock",
}
NEAR_BUS_STOP = Stop(
    "MTA_100001", "7 AV/42 ST (E)", 40.76, -73.99, 0.1, ("B70",), "E", "7 AV/42 ST",
)


@pytest.fixture(params=["feeds_down", "feeds_up"])
def feeds(request, monkeypatch, stub_gbfs):
    """Bus and Citi Bike feeds that fail, or that list only the near stop."""
    def bus_stops(*_a, **_k):
        if request.param == "feeds_down":
            raise TransitError("feed is down")
        return [NEAR_BUS_STOP]

    def gbfs(*_a, **_k):
        raise RuntimeError("feed is down")

    monkeypatch.setattr(nyc_bus.PROVIDER, "find_stops_near", bus_stops)
    monkeypatch.setattr(nyc_bus.PROVIDER, "enumerate_live_routes", lambda *_a, **_k: ())
    if request.param == "feeds_down":
        monkeypatch.setattr(citibike, "fetch_feed", gbfs)


@pytest.mark.parametrize("home", [NYC_STATE, LONDON_STATE], ids=["nyc", "no_coverage"])
def test_an_untouched_save_keeps_every_saved_pick(feeds, home):
    form = _Form(_render({**home, **SAVED_STOPS})).fields
    new, err = transit_setup._apply_save(form, dict(SAVED_STOPS))
    assert err is None
    for key in ("JASPER_SUBWAY_STATION_ID", "JASPER_CITIBIKE_STATIONS"):
        assert new[key] == SAVED_STOPS[key]
    stops = dict(parse_bus_stops(new["JASPER_BUS_STOPS"]))
    assert set(stops) == {"200002", "MTA_100001"}
    assert stops["200002"] == "Far away stop"


@pytest.mark.parametrize("home", [NYC_STATE, LONDON_STATE], ids=["nyc", "no_coverage"])
def test_manual_stop_ids_are_saved(feeds, home):
    form = _Form(_render({**home, **SAVED_STOPS})).fields
    typed = ",".join(filter(None, [form["nyc_bus_stops_manual"], "300003|Mine"]))
    form |= {"nyc_subway_stop_manual": "R20", "nyc_bus_stops_manual": typed}
    new, err = transit_setup._apply_save(form, dict(SAVED_STOPS))
    assert err is None
    assert new["JASPER_SUBWAY_STATION_ID"] == "R20"
    assert [stop for stop, _ in parse_bus_stops(new["JASPER_BUS_STOPS"])][-1] == "300003"
    assert len(parse_bus_stops(new["JASPER_BUS_STOPS"])) == 3
    # The typed stops come back as checked rows, so the fields start blank.
    again = _Form(_render({**NYC_STATE, **new})).fields
    assert again["nyc_subway_stop"] == "R20"
    assert again["nyc_bus_stop:300003"] == "Mine"
    assert again["nyc_subway_stop_manual"] == again["nyc_bus_stops_manual"] == ""


def test_unchecking_every_row_clears_the_saved_picks(feeds):
    form = {
        k: v for k, v in _Form(_render({**NYC_STATE, **SAVED_STOPS})).fields.items()
        if not k.startswith((transit_page.BUS_PICK, transit_page.CITIBIKE_PICK))
    }
    new, _err = transit_setup._apply_save(form, dict(SAVED_STOPS))
    assert "JASPER_BUS_STOPS" not in new
    assert "JASPER_CITIBIKE_STATIONS" not in new
    assert new["JASPER_SUBWAY_STATION_ID"] == "B12"


def test_bus_picks_save_when_the_key_is_the_operators(monkeypatch):
    monkeypatch.setenv("JASPER_MTA_BUSTIME_KEY", "operator-key")
    form = {"nyc_bus_stop:MTA_100001": "7 Av E", "nyc_bus_stops_manual": ""}
    new, err = transit_setup._apply_save(form, {})
    assert err is None
    assert new == {"JASPER_BUS_STOPS": "MTA_100001|7 Av E"}


def test_flash_renders_canonical_banner():
    assert "banner--danger" in _render({}, flash="danger:MTA BusTime rejected that key.")
    assert 'class="banner' not in _render({})


# ---- Public surface + routes (presentation-only migration) ----------------


def _handler_cls(tmp_path):
    return transit_setup._make_handler({
        "state_path": str(tmp_path / "transit.env"),
        "routes_secret_path": str(tmp_path / "google_routes.env"),
        "weather_path": str(tmp_path / "weather.env"),
    })


def test_get_root_renders_canonical_page(tmp_path):
    h, _ = make_real_handler(_handler_cls(tmp_path), "/")
    h.do_GET()
    assert h.status == 200
    out = h.wfile.getvalue().decode()
    assert_canonical_page(out)


def test_get_root_with_tools_return_uses_tool_pack_back_link(tmp_path):
    h, _ = make_real_handler(_handler_cls(tmp_path), "/?return_to=%2Fassistant%2Ftools%2Fpack%2Fnyc-transit%2F")
    h.do_GET()
    assert h.status == 200
    out = h.wfile.getvalue().decode()
    assert 'href="/assistant/tools/pack/nyc-transit/"' in out


def test_get_root_rejects_off_origin_return_link(tmp_path):
    h, _ = make_real_handler(_handler_cls(tmp_path), "/?return_to=%2F%2Fevil.test%2F")
    h.do_GET()
    assert h.status == 200
    out = h.wfile.getvalue().decode()
    assert 'href="/assistant/"' in out
    assert "evil.test" not in out


def test_post_unknown_route_404s(tmp_path):
    h, _ = make_real_handler(_handler_cls(tmp_path), "/nope", body=b"")
    h.do_POST()
    assert h.status == int(http.HTTPStatus.NOT_FOUND)


def test_post_clear_with_csrf_redirects_and_restarts(tmp_path, monkeypatch):
    """The clear route still verifies CSRF, restarts voice, and 303s — the
    confirm moved client-side but the server contract is unchanged."""
    restarts: list[None] = []
    monkeypatch.setattr(
        transit_setup, "restart_voice_daemon", lambda: RestartResult(restarts.append(None) or RestartOutcome.RAN),
    )
    token = "z" * 64
    # csrf_token = form field (_common.CSRF_FORM_FIELD); jts_csrf = cookie.
    body = ("csrf_token=" + token).encode()
    h, _ = make_real_handler(_handler_cls(tmp_path), "/clear", body=body, headers={"Cookie": "jts_csrf=" + token})
    h.do_POST()
    assert h.status == int(http.HTTPStatus.SEE_OTHER)
    assert h.header_values("Location") == ["./"]
    assert restarts == [None]


@pytest.mark.parametrize("outcome", list(RestartOutcome))
def test_post_clear_describes_the_restart_it_actually_got(
    tmp_path, monkeypatch, outcome,
):
    monkeypatch.setattr(transit_setup, "restart_voice_daemon", lambda: RestartResult(outcome))
    token = "z" * 64
    body = ("csrf_token=" + token).encode()
    h, _ = make_real_handler(
        _handler_cls(tmp_path), "/clear", body=body,
        headers={"Cookie": "jts_csrf=" + token},
    )
    h.do_POST()
    assert h.status == int(http.HTTPStatus.SEE_OTHER)
    cookie = next(
        c for c in h.header_values("Set-Cookie") if c.startswith("jts_flash=")
    )
    flash = urllib.parse.unquote(cookie.split("jts_flash=", 1)[1].split(";", 1)[0])
    assert flash.partition(":")[2] == "Cleared transit settings." + RESTART_CLAUSE[outcome]


def test_post_save_writes_routes_key_to_secret_file_and_default_to_transit_env(
    tmp_path,
    monkeypatch,
):
    restarts: list[None] = []
    monkeypatch.setattr(
        transit_setup, "restart_voice_daemon", lambda: RestartResult(restarts.append(None) or RestartOutcome.RAN),
    )
    token = "z" * 64
    key = "AIzaSySynthetic-Test_Key"
    body = urllib.parse.urlencode({
        "csrf_token": token,
        "travel_default_mode": "drive",
        "google_routes_key": key,
    }).encode()
    h, _ = make_real_handler(_handler_cls(tmp_path), "/save", body=body, headers={"Cookie": "jts_csrf=" + token})
    h.do_POST()

    assert h.status == int(http.HTTPStatus.SEE_OTHER)
    assert restarts == [None]
    transit_state = transit_setup._load_state(str(tmp_path / "transit.env"))
    routes_state = transit_setup.read_env_file(str(tmp_path / "google_routes.env"))
    assert transit_state["JASPER_TRAVEL_DEFAULT_MODE"] == "drive"
    assert "GOOGLE_ROUTES_API_KEY" not in transit_state
    assert routes_state == {"GOOGLE_ROUTES_API_KEY": key}
    mode = stat.S_IMODE((tmp_path / "google_routes.env").stat().st_mode)
    assert mode == transit_setup.SECRET_ENV_MODE


def test_post_save_blank_routes_key_preserves_existing_secret(tmp_path, monkeypatch):
    monkeypatch.setattr(transit_setup, "restart_voice_daemon", lambda: RestartResult(RestartOutcome.RAN))
    atomic_io.write_env_file(
        str(tmp_path / "google_routes.env"),
        {"GOOGLE_ROUTES_API_KEY": "AIzaSySynthetic-Keep_Key"},
        mode=transit_setup.SECRET_ENV_MODE,
        owner="a test",
    )
    token = "z" * 64
    body = urllib.parse.urlencode({
        "csrf_token": token,
        "travel_default_mode": "transit",
        "google_routes_key": "",
    }).encode()
    h, _ = make_real_handler(_handler_cls(tmp_path), "/save", body=body, headers={"Cookie": "jts_csrf=" + token})
    h.do_POST()

    assert h.status == int(http.HTTPStatus.SEE_OTHER)
    routes_state = transit_setup.read_env_file(str(tmp_path / "google_routes.env"))
    assert routes_state["GOOGLE_ROUTES_API_KEY"] == "AIzaSySynthetic-Keep_Key"


def test_post_clear_removes_routes_secret_file(tmp_path, monkeypatch):
    monkeypatch.setattr(transit_setup, "restart_voice_daemon", lambda: RestartResult(RestartOutcome.RAN))
    atomic_io.write_env_file(
        str(tmp_path / "google_routes.env"),
        {"GOOGLE_ROUTES_API_KEY": "AIzaSySynthetic-Clear_Key"},
        mode=transit_setup.SECRET_ENV_MODE,
        owner="a test",
    )
    token = "z" * 64
    body = ("csrf_token=" + token).encode()
    h, _ = make_real_handler(_handler_cls(tmp_path), "/clear", body=body, headers={"Cookie": "jts_csrf=" + token})
    h.do_POST()

    assert h.status == int(http.HTTPStatus.SEE_OTHER)
    assert not (tmp_path / "google_routes.env").exists()


def test_a_refused_save_shows_the_form_as_posted_but_no_key(
    tmp_path, monkeypatch, stub_gbfs,
):
    monkeypatch.setattr(
        nyc_bus.PROVIDER, "validate_credentials", lambda _creds: {"KEY": "rejected"},
    )
    monkeypatch.setattr(nyc_bus.PROVIDER, "find_stops_near", lambda *_a, **_k: [NEAR_BUS_STOP])
    monkeypatch.setattr(nyc_bus.PROVIDER, "enumerate_live_routes", lambda *_a, **_k: ())
    atomic_io.write_env_file(str(tmp_path / "weather.env"), NYC_STATE, mode=0o640, owner="a test")
    atomic_io.write_env_file(str(tmp_path / "transit.env"), SAVED_STOPS, mode=0o640, owner="a test")
    atomic_io.write_env_file(
        str(tmp_path / "google_routes.env"),
        {"GOOGLE_ROUTES_API_KEY": "AIzaSySynthetic-Kept_Key"}, mode=0o640,
        owner="a test",
    )

    def page(method, path, body=b""):
        h, _ = make_real_handler(
            _handler_cls(tmp_path), path, body=body,
            headers={"Cookie": "jts_csrf=" + TOKEN},
        )
        getattr(h, method)()
        return h.status, h.wfile.getvalue().decode()

    form = _Form(page("do_GET", "/")[1]).fields
    del form[transit_page.BUS_PICK + "MTA_100001"]
    form |= {
        "travel_default_mode": "drive",
        "nyc_subway_direction": "downtown",
        "nyc_subway_stop_manual": "R20",
        "nyc_bus_stops_manual": "300003|Mine",
        "citibike_ebike_only": "on",
        "google_routes_clear_key": "1",
        "nyc_bus_key": "typed-bus-key",
        "google_routes_key": "AIzaSySynthetic-Typed_Key",
    }
    status, answer = page("do_POST", "/save", urllib.parse.urlencode(form).encode())

    assert status == 422
    assert _Form(answer).fields == form | {"nyc_bus_key": "", "google_routes_key": ""}
    assert "typed-bus-key" not in answer
    assert "Typed_Key" not in answer
    assert transit_setup._load_state(str(tmp_path / "transit.env")) == SAVED_STOPS


@pytest.mark.parametrize("saved, picks, configured", [
    (SAVED_STOPS, {}, 3),
    ({"JASPER_MTA_BUSTIME_KEY": "saved-key"}, {
        "nyc_subway_stop": "R20",
        transit_page.BUS_PICK + "MTA_300003": "Picked",
        transit_page.CITIBIKE_PICK + "picked": "Picked",
    }, 0),
], ids=["unticked", "picked"])
def test_a_refused_save_calls_only_saved_stops_configured(
    tmp_path, monkeypatch, feeds, saved, picks, configured,
):
    monkeypatch.setattr(
        nyc_bus.PROVIDER, "validate_credentials", lambda _creds: {"KEY": "rejected"},
    )
    atomic_io.write_env_file(str(tmp_path / "weather.env"), NYC_STATE, mode=0o640, owner="a test")
    atomic_io.write_env_file(str(tmp_path / "transit.env"), saved, mode=0o640, owner="a test")
    form = {
        "csrf_token": TOKEN, "nyc_bus_key": "typed-bus-key",
        "nyc_bus_stops_manual": "", "citibike_card": "1", **picks,
    }
    h, _ = make_real_handler(
        _handler_cls(tmp_path), "/save", body=urllib.parse.urlencode(form).encode(),
        headers={"Cookie": "jts_csrf=" + TOKEN},
    )
    h.do_POST()

    page = h.wfile.getvalue().decode()
    assert h.status == 422
    assert picks.items() <= _Form(page).fields.items()
    assert page.count("badge badge--ok") == configured
    assert page.count('<span class="meta">saved</span>') == bool(configured)


@pytest.mark.parametrize("route, fields", [
    ("/clear", {}),
    ("/save", {"travel_default_mode": "transit", "google_routes_clear_key": "1"}),
])
def test_a_routes_key_clear_whose_delete_fails_reports_a_failure(
    tmp_path, monkeypatch, route, fields,
):
    restarts: list[None] = []
    monkeypatch.setattr(
        transit_setup, "restart_voice_daemon",
        lambda: RestartResult(restarts.append(None) or RestartOutcome.RAN),
    )
    secret = tmp_path / "google_routes.env"
    atomic_io.write_env_file(
        str(secret), {"GOOGLE_ROUTES_API_KEY": "AIzaSySynthetic-Kept_Key"},
        mode=transit_setup.SECRET_ENV_MODE,
        owner="a test",
    )

    real_unlink = os.unlink

    def unlink_fails(path, *a, **k):
        if os.fspath(path) == str(secret):
            raise PermissionError(13, "Permission denied")
        return real_unlink(path, *a, **k)

    monkeypatch.setattr(os, "unlink", unlink_fails)
    token = "z" * 64
    body = urllib.parse.urlencode({"csrf_token": token, **fields}).encode()
    h, _ = make_real_handler(
        _handler_cls(tmp_path), route, body=body,
        headers={"Cookie": "jts_csrf=" + token},
    )
    h.do_POST()

    if route == "/save":
        assert h.status == 422
    else:
        assert h.header_values("Set-Cookie")[0].startswith("jts_flash=danger")
    assert restarts == []
    assert secret.exists()


@pytest.mark.parametrize("route, fields, left", [
    ("/clear", {}, None),
    ("/save", {"google_routes_clear_key": "1"}, None),
    ("/save", {"google_routes_key": "AIzaSySynthetic-New_Key"}, "AIzaSySynthetic-New_Key"),
    ("/save", {"travel_default_mode": "transit"}, "damaged"),
])
def test_a_damaged_routes_key_file_goes_only_when_the_person_acts_on_the_key(
    tmp_path, monkeypatch, route, fields, left,
):
    monkeypatch.setattr(
        transit_setup, "restart_voice_daemon", lambda: RestartResult(RestartOutcome.RAN),
    )
    secret = tmp_path / "google_routes.env"
    damaged = b"GOOGLE_ROUTES_API_KEY=\xff\n"
    secret.write_bytes(damaged)
    token = "z" * 64
    h, _ = make_real_handler(
        _handler_cls(tmp_path), route,
        body=urllib.parse.urlencode({"csrf_token": token, **fields}).encode(),
        headers={"Cookie": "jts_csrf=" + token},
    )
    h.do_POST()

    assert h.header_values("Set-Cookie")[0].startswith("jts_flash=ok")
    if left == "damaged":
        assert secret.read_bytes() == damaged
    else:
        assert secret.exists() is (left is not None)
        assert transit_setup.read_env_file(str(secret)).get("GOOGLE_ROUTES_API_KEY") == left


# ---- Secret scrubbing on broad-except paths (DA-0035) ---------------------
# An unanticipated (non-TransitError) exception whose repr embeds the live
# BusTime key in a ?key=... URL must be scrubbed before it reaches either the
# journal OR the html.escape()-d error banner served on the household LAN.

from types import SimpleNamespace

_SECRET_KEY = "SUPERSECRETBUSKEY123"
_LEAKY_URL = f"https://bustime.mta.info/api/siri?key={_SECRET_KEY}&stop=1"


def _fake_bus_provider(exc: Exception) -> SimpleNamespace:
    def _raise(*a, **k):
        raise exc

    return SimpleNamespace(
        label="MTA Bus",
        credentials=[SimpleNamespace(label="BusTime key", placeholder="key", help_url="http://x")],
        find_stops_near=_raise,
        validate_credentials=_raise,
    )


def test_bus_card_scrubs_key_from_error_banner():
    provider = _fake_bus_provider(RuntimeError(f"boom {_LEAKY_URL}"))
    state = {"JASPER_MTA_BUSTIME_KEY": _SECRET_KEY}
    html_out = transit_page._bus_card_html(provider, state, NYC_COORDS, state)
    assert _SECRET_KEY not in html_out
    assert html.escape(transit_page.redact_secrets(_LEAKY_URL)) in html_out


def _assert_one_scrubbed_warning(caplog, logger_name: str) -> None:
    # Positive pin: the warning IS emitted, carrying the masked URL, so a
    # silently dropped log line cannot pass this as "nothing leaked".
    records = [
        r
        for r in caplog.records
        if r.name == logger_name and r.levelno == logging.WARNING
    ]
    (record,) = records
    message = record.getMessage()
    assert transit_page.redact_secrets(_LEAKY_URL) in message
    assert _SECRET_KEY not in message


def test_bus_card_scrubs_key_from_log(caplog):
    provider = _fake_bus_provider(RuntimeError(f"boom {_LEAKY_URL}"))
    state = {"JASPER_MTA_BUSTIME_KEY": _SECRET_KEY}
    with caplog.at_level("WARNING"):
        transit_page._bus_card_html(provider, state, NYC_COORDS, state)
    _assert_one_scrubbed_warning(caplog, transit_page.logger.name)


def test_apply_save_scrubs_key_from_probe_log(caplog):
    provider = _fake_bus_provider(RuntimeError(f"boom {_LEAKY_URL}"))
    form = {"nyc_bus_key": _SECRET_KEY}
    with caplog.at_level("WARNING"):
        _current, error = transit_setup._apply_save(form, {}, bus_provider=provider)
    _assert_one_scrubbed_warning(caplog, transit_setup.logger.name)
    # The user-facing error is a generic "probe failed", never the raw key.
    assert error and _SECRET_KEY not in error


def test_citibike_card_scrubs_url_from_error_banner(monkeypatch):
    # Keyless, but mirrors the bus scrub discipline: any URL in an error
    # repr is masked in the banner.
    def _raise(*a, **k):
        raise RuntimeError(f"boom {_LEAKY_URL}")

    provider = SimpleNamespace(
        label="Citi Bike",
        credentials=[],
        find_stops_near=_raise,
    )
    html_out = transit_page._citibike_card_html(provider, {}, NYC_COORDS, {})
    assert _SECRET_KEY not in html_out
    assert html.escape(transit_page.redact_secrets(_LEAKY_URL)) in html_out
