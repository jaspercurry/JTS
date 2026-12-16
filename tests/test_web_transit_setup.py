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
from unittest.mock import Mock

import pytest

from jasper.platform import atomic_io
from jasper.tools.location_state import parse_home_location
from jasper.web import transit_page, transit_setup
from jasper.control.service_restart import RestartOutcome
from jasper.web._common import RESTART_CLAUSE

from ._web_test_helpers import assert_canonical_page, make_real_handler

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
    assert '<script type="module" src="/assets/transit/js/main.js">' in out
    # No inline <script> blocks remain anywhere on the page (the bus /
    # citibike sync handlers + the clear-confirm moved into the module).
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
    assert "Citi Bike" in out
    assert "Only mention e-bikes" in out
    # The household toggle uses the canonical .toggle markup contract, posted
    # with the save form. The literal class="switch" must NOT appear (gating).
    assert 'class="toggle"' in out
    assert 'name="citibike_ebike_only" form="save-form"' in out
    assert 'class="switch"' not in out
    # Hidden marker field always emitted (the "card was rendered" sentinel).
    assert 'name="citibike_stations"' in out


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


def test_advanced_stop_overrides_present_with_a_home_location(stub_gbfs):
    for state in (NYC_STATE, LONDON_STATE):
        out = _render(state)
        assert 'class="disclosure advanced-stops"' in out
        assert 'name="nyc_subway_stop"' in out


def test_flash_renders_canonical_banner():
    # canonical_banner() classes by message text: "saved"/"cleared" prefix
    # -> ok, a message containing "error"/"fail" -> danger, anything else
    # -> info. The flash strings the wizard writes hit those buckets.
    assert "banner--ok" in _render({}, flash="Saved. Voice daemon restarting.")
    assert "banner--ok" in _render({}, flash="Cleared transit settings. Voice restarting.")
    assert "banner--danger" in _render({}, flash="MTA BusTime rejected that key (probe failed).")
    # A neutral flash -> info banner.
    assert "banner--info" in _render({}, flash="Default travel mode must be transit, drive, walk, or bicycle.")
    # No flash → no banner element.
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
    assert flash == "Cleared transit settings." + RESTART_CLAUSE[outcome]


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
    )
    token = "z" * 64
    body = ("csrf_token=" + token).encode()
    h, _ = make_real_handler(_handler_cls(tmp_path), "/clear", body=body, headers={"Cookie": "jts_csrf=" + token})
    h.do_POST()

    assert h.status == int(http.HTTPStatus.SEE_OTHER)
    assert not (tmp_path / "google_routes.env").exists()


@pytest.mark.parametrize("route, fields", [
    ("/clear", {}),
    ("/save", {"travel_default_mode": "transit", "google_routes_clear_key": "1"}),
])
def test_a_routes_key_clear_whose_delete_fails_flashes_a_failure(
    tmp_path, monkeypatch, route, fields,
):
    restarts: list[None] = []
    monkeypatch.setattr(
        transit_setup, "restart_voice_daemon",
        lambda: RestartResult(restarts.append(None) or RestartOutcome.RAN),
    )
    flash_error = Mock(wraps=transit_setup.flash_error)
    monkeypatch.setattr(transit_setup, "flash_error", flash_error)
    secret = tmp_path / "google_routes.env"
    atomic_io.write_env_file(
        str(secret), {"GOOGLE_ROUTES_API_KEY": "AIzaSySynthetic-Kept_Key"},
        mode=transit_setup.SECRET_ENV_MODE,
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

    flash_error.assert_called_once()
    assert h.status == int(http.HTTPStatus.SEE_OTHER)
    assert h.header_values("Location") == ["./"]
    assert restarts == []
    assert secret.exists()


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
    html_out = transit_page._bus_card_html(provider, state, NYC_COORDS)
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
        transit_page._bus_card_html(provider, state, NYC_COORDS)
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
    html_out = transit_page._citibike_card_html(provider, {}, NYC_COORDS)
    assert _SECRET_KEY not in html_out
    assert html.escape(transit_page.redact_secrets(_LEAKY_URL)) in html_out
