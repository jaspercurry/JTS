# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Canonical-design-system tests for the migrated /assistant/weather/ wizard."""
from __future__ import annotations

from jasper.control.service_restart import RestartResult

import re
import socket
import threading
import urllib.parse
import urllib.request
from http.cookiejar import CookieJar

import pytest

import jasper.service_state.location_state as ls
from jasper.platform import env_file
from jasper.transit import geocode as geocode_mod
from jasper.web import _common, weather_setup
from jasper.web._common import RESTART_CLAUSE, RestartOutcome

from ._web_test_helpers import (
    assert_canonical_page,
    make_csrf_session,
    make_real_handler,
    post_with_csrf,
    request_with_csrf,
)


# The page reads weather env vars as a *fallback* when its state file
# is empty (production behaviour). Clear them so render tests see a known empty
# state regardless of the ambient environment or test ordering (a host with a
# configured speaker, or a sibling test, must not leak a location in).
_FALLBACK_ENV_VARS = (
    ls.WEATHER_LAT_ENV, ls.WEATHER_LON_ENV, ls.WEATHER_DISPLAY_NAME_ENV,
    ls.WEATHER_DEFAULT_LOCATION_ENV, ls.WEATHER_UNITS_ENV,
)


@pytest.fixture(autouse=True)
def _clear_location_env(monkeypatch):
    for name in _FALLBACK_ENV_VARS:
        monkeypatch.delenv(name, raising=False)


# --- render (no server needed) ---------------------------------------------

def _render(weather_state=None, csrf_token="x" * 43,
            status_msg="", back_href="/") -> str:
    return weather_setup._index_html(
        weather_state or {},
        csrf_token,
        status_msg=status_msg,
        back_href=back_href,
    ).decode()


def test_render_links_page_css():
    out = _render()
    assert weather_setup.WEATHER_PAGE_CSS_HREF == "/assets/weather/weather.css"
    assert "/assets/weather/weather.css?v=" in out


def test_render_has_shared_app_header():
    out = _render()
    assert_canonical_page(out)
    assert '<h1 class="app-header__title">Weather</h1>' in out
    assert '<use href="#icon-back">' in out


def test_render_honors_safe_back_href():
    out = _render(back_href="/assistant/tools/pack/weather/")
    assert 'href="/assistant/tools/pack/weather/"' in out


def test_render_embeds_csrf_meta_and_keeps_form_fields():
    token = "z" * 43
    out = _render(csrf_token=token)
    assert 'meta name="jts-csrf"' in out
    assert f'content="{token}"' in out
    # Both the save form and the clear form keep a hidden CSRF field.
    assert out.count(f'name="{_common.CSRF_FORM_FIELD}"') == 2


def test_render_uses_canonical_field_vocabulary():
    out = _render()
    assert 'class="field"' in out
    assert 'class="form-actions"' in out
    assert 'class="form-hint"' in out
    assert 'class="btn btn--primary"' in out
    assert 'class="btn btn--danger"' in out


def test_render_form_actions_unchanged():
    out = _render()
    assert 'action="./save"' in out
    assert 'action="./clear"' in out
    assert 'method="post"' in out


def test_render_keeps_units_select_and_manual_details():
    out = _render()
    assert '<select id="units" name="units">' in out
    assert ">Celsius<" in out and ">Fahrenheit<" in out
    assert "<details" in out
    assert 'name="manual_lat"' in out and 'name="manual_lon"' in out


def test_render_keeps_geocode_privacy_disclosure():
    out = _render()
    # Load-bearing for the OSM/Nominatim usage policy.
    assert "nominatim.openstreetmap.org" in out
    assert "operations.osmfoundation.org" in out


def test_render_ships_es_module_not_inline_script_or_style():
    out = _render()
    assert '<script type="module" src="/assets/weather/js/main.js">' in out
    assert "<script>" not in out
    assert "<style>" not in out


def test_clear_form_carries_confirm_guard():
    out = _render()
    assert 'action="./clear"' in out
    assert "data-confirm=" in out
    assert 'data-confirm-danger="1"' in out


def test_render_saved_weather_location_card():
    state = {
        weather_setup.LAT_ENV: "40.700",
        weather_setup.LON_ENV: "-74.000",
        weather_setup.DISPLAY_NAME_ENV: "Brooklyn, NY",
    }
    out = _render(weather_state=state)
    assert "Brooklyn, NY" in out
    assert 'class="info-card info-card--accent"' in out
    assert 'class="badge badge--ok">Saved<' in out


def test_render_no_default_state():
    assert "No weather default is set yet." in _render()


def test_render_banner_mirrors_flash_severity():
    # canonical_banner classes by substring: "saved"/"cleared" prefix -> ok,
    # "error"/"fail" anywhere -> danger, otherwise info. These are the exact
    # flash strings the page emits on save/clear, plus a danger-trigger one.
    assert "banner banner--ok" in _render(status_msg="Saved. Voice daemon restarting.")
    assert "banner banner--ok" in _render(status_msg="Cleared weather default. Voice restarting.")
    assert "banner banner--danger" in _render(status_msg="Could not save: write failed")
    # A neutral flash (no save/clear prefix, no error/fail) is info-toned.
    assert "banner banner--info" in _render(status_msg="Enter a location first.")
    assert 'class="banner' not in _render(status_msg="")


# --- routes via a live server (end-to-end) ----------------------------------

@pytest.fixture
def live_server(tmp_path, monkeypatch):
    """Run /assistant/weather/ on a random port against tmp state; suppress
    systemctl. Mirrors the other web fixture shapes."""
    monkeypatch.setattr(weather_setup, "restart_voice_daemon", lambda: RestartResult(RestartOutcome.RAN))
    state_path = str(tmp_path / "weather.env")

    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    server = weather_setup.make_server(("127.0.0.1", port), state_path=state_path)
    base_url = f"http://127.0.0.1:{port}"
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        yield {"url": base_url, "state_path": state_path}
    finally:
        server.shutdown()
        server.server_close()


def test_get_root_serves_canonical_page(live_server):
    import urllib.request
    body = urllib.request.urlopen(live_server["url"] + "/").read().decode()
    assert_canonical_page(body)


def test_get_root_with_tools_return_uses_tool_pack_back_link(live_server):
    import urllib.parse
    import urllib.request
    path = "/?return_to=" + urllib.parse.quote("/assistant/tools/pack/weather/", safe="")
    body = urllib.request.urlopen(live_server["url"] + path).read().decode()
    assert 'href="/assistant/tools/pack/weather/"' in body


def test_get_root_rejects_off_origin_return_link(live_server):
    import urllib.request
    body = urllib.request.urlopen(
        live_server["url"] + "/?return_to=%2F%2Fevil.test%2F",
    ).read().decode()
    assert 'href="/assistant/"' in body
    assert "evil.test" not in body


def test_post_save_manual_coords_writes_and_redirects(live_server):
    post_with_csrf(
        live_server["url"],
        "/save",
        {"manual_lat": "40.700", "manual_lon": "-74.000", "units": "celsius"},
        expect_status=303,
    )
    saved = env_file.read_env_file(live_server["state_path"])
    assert saved[weather_setup.LAT_ENV] == "40.700"
    assert saved[weather_setup.LON_ENV] == "-74.000"
    assert saved[weather_setup.UNITS_ENV] == "celsius"


@pytest.mark.parametrize(("return_to", "location"), [
    ("/assistant/transit/", "./?return_to=%2Fassistant%2Ftransit%2F"),
    ("//evil.example", "./"),
    ("https://evil.example", "./"),
    ("/\\evil.example", "./"),
    ("/assistant/\r\nX-Evil: 1", "./"),
])
def test_post_save_keeps_only_a_safe_return_to(tmp_path, monkeypatch, return_to, location):
    monkeypatch.setattr(weather_setup, "restart_voice_daemon", lambda: RestartResult(RestartOutcome.RAN))
    token = "z" * 64
    body = urllib.parse.urlencode({
        "csrf_token": token, "manual_lat": "40.700", "manual_lon": "-74.000",
        "units": "celsius", "return_to": return_to,
    }).encode()
    handler_cls = weather_setup._make_handler({"state_path": str(tmp_path / "weather.env")})
    h, _ = make_real_handler(handler_cls, "/save", body=body, headers={"Cookie": "jts_csrf=" + token})
    h.do_POST()
    assert h.status == 303
    assert h.header_values("Location") == [location]


def test_post_clear_redirects(live_server):
    post_with_csrf(live_server["url"], "/clear", {}, expect_status=303)


@pytest.mark.parametrize("outcome", list(RestartOutcome))
def test_post_clear_describes_the_restart_it_actually_got(
    live_server, monkeypatch, outcome,
):
    monkeypatch.setattr(weather_setup, "restart_voice_daemon", lambda: RestartResult(outcome))
    jar = post_with_csrf(live_server["url"], "/clear", {}, expect_status=303)
    flash = next(
        urllib.parse.unquote(c.value) for c in jar if c.name == "jts_flash"
    )
    assert flash == "Cleared weather default." + RESTART_CLAUSE[outcome]


def test_post_save_rejection_rerenders_with_submitted_values(live_server):
    # Half-filled manual coords are rejected; the page comes back with the
    # address and the latitude the user typed, not a redirect to a blank form.
    err = request_with_csrf(
        live_server["url"],
        "/save",
        urllib.parse.urlencode(
            {"location": "Tampa, FL", "manual_lat": "40.7", "units": "fahrenheit"},
        ).encode(),
        content_type="application/x-www-form-urlencoded",
        expect_status=422,
    )
    body = err.read().decode()
    assert err.headers.get("Location") is None
    assert re.search(r'id="location"[^>]*value="Tampa, FL"', body, re.S)
    assert re.search(r'id="manual_lat"[^>]*value="40\.7"', body, re.S)
    assert 'value="fahrenheit" selected' in body
    # The restored coordinate wins over the address field, so its disclosure
    # must come back open — otherwise the next submit fails for a hidden reason.
    assert '<details class="disclosure manual-coords" open>' in body


def test_post_save_rejects_unknown_units(live_server):
    post_with_csrf(
        live_server["url"], "/save", {"units": "kelvin"}, expect_status=422,
    )


def test_get_mints_csrf_cookie(live_server):
    # begin_request()/send_html_response() wiring still mints the cookie.
    session = make_csrf_session(live_server["url"], "/")
    assert session["token"]


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__, "-v"]))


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
