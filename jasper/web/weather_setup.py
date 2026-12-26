# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Home location and weather units wizard at /assistant/weather/.

The only writer of the speaker's home location (/var/lib/jasper/weather.env,
read via ``location_state.parse_home_location``). Bare weather questions, the
transit page's nearby stops and the travel-time origin use it; questions that
name a place are resolved by jasper.tools.weather_client through Open-Meteo
geocoding.

It stores rounded coordinates plus a display label; the raw address typed into
the form is never persisted.
"""
from __future__ import annotations

import functools
import html
import logging
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from jasper.control.service_restart import restart_voice_daemon
from ..platform import systemd
from jasper.tools import location_state
from ..transit import geocode as geocode_mod
from jasper.platform.log_event import log_event
from jasper.platform.env_file import read_env_file
from jasper.platform.env_load import WEATHER_ENV_PATH
from ._common import (
    Flash,
    Refused,
    WizardHandler,
    begin_request,
    csrf_field_html,
    form_guarded,
    save_env_edit,
    send_html_response,
    value_for_env as _value_for,
)
from .chrome import canonical_page, return_to_href, safe_back_href

logger = logging.getLogger(__name__)


WEATHER_FILE_MODE = location_state.WEATHER_FILE_MODE
LAT_ENV = location_state.WEATHER_LAT_ENV
LON_ENV = location_state.WEATHER_LON_ENV
DISPLAY_NAME_ENV = location_state.WEATHER_DISPLAY_NAME_ENV
UNITS_ENV = location_state.WEATHER_UNITS_ENV

VALID_UNITS = {"celsius", "fahrenheit"}
DEFAULT_BACK_HREF = "/assistant/"


_OWNED_KEYS = frozenset({LAT_ENV, LON_ENV, DISPLAY_NAME_ENV, UNITS_ENV})


def _load_state(path: str = WEATHER_ENV_PATH) -> dict[str, str]:
    return read_env_file(path)


def _units(state: dict[str, str]) -> str:
    value = _value_for(state, UNITS_ENV, "celsius").strip().lower()
    return value if value in VALID_UNITS else "celsius"


def _location_from_address(address: str) -> location_state.SavedLocation | None:
    if not address:
        return None
    try:
        result = geocode_mod.geocode(address)
    except geocode_mod.GeocodeError as e:
        raise ValueError(f"Couldn't geocode that — {e}") from e
    return location_state.SavedLocation(
        lat=location_state.round_coord(result.lat),
        lon=location_state.round_coord(result.lon),
        display_name=result.display_name,
    )


def _apply_save(form: dict[str, str], current: dict[str, str]) -> dict[str, str]:
    """`current` with the submitted location and units. ValueError says what to fix."""
    units = (form.get("units") or _units(current)).strip().lower()
    if units not in VALID_UNITS:
        raise ValueError("Choose Celsius or Fahrenheit.")

    loc = (
        location_state.parse_manual_coordinates(
            form.get("manual_lat") or "", form.get("manual_lon") or "",
        )
        or _location_from_address((form.get("location") or "").strip())
        or location_state.parse_home_location(current)
    )
    if loc is None:
        raise ValueError("Enter a location first.")
    return {
        **_without_owned(current),
        **location_state.weather_env_for_location(loc, units=units),
    }


def _without_owned(state: dict[str, str]) -> dict[str, str]:
    return {k: v for k, v in state.items() if k not in _OWNED_KEYS}


def _current_location_html(weather_state: dict[str, str]) -> str:
    loc = location_state.parse_home_location(weather_state)
    if loc is not None:
        display = loc.display_name or "(saved location)"
        return f"""
<div class="info-card info-card--accent">
  <div class="loc-head">
    <strong class="loc-name">{html.escape(display)}</strong>
    <span class="badge badge--ok">Saved</span>
  </div>
  <p class="loc-coords">{loc.lat:.3f}, {loc.lon:.3f} (~110&nbsp;m precision)</p>
</div>"""
    return '<div class="info-card"><p class="info-card__note">No weather default is set yet.</p></div>'


def _units_options_html(active: str) -> str:
    labels = {"celsius": "Celsius", "fahrenheit": "Fahrenheit"}
    return "".join(
        f'<option value="{value}"'
        + (" selected" if value == active else "")
        + f'>{label}</option>'
        for value, label in labels.items()
    )


def _index_html(
    weather_state: dict[str, str],
    csrf_token: str,
    *,
    status_msg: str = "",
    back_href: str = DEFAULT_BACK_HREF,
    submitted: dict[str, str] | None = None,
) -> bytes:
    csrf = csrf_field_html(csrf_token)
    return_to_field = (
        f'<input type="hidden" name="return_to" value="{html.escape(back_href, quote=True)}">'
        if back_href != DEFAULT_BACK_HREF else ""
    )
    current_html = _current_location_html(weather_state)
    sub = submitted or {}
    # A restored manual coordinate takes precedence over the address field,
    # so it must be visible and clearable rather than collapsed out of sight.
    manual_open = " open" if (sub.get("manual_lat") or sub.get("manual_lon")) else ""
    sub_units = (sub.get("units") or "").strip().lower()
    units_options = _units_options_html(
        sub_units if sub_units in VALID_UNITS else _units(weather_state),
    )
    body = f"""  <p class="form-hint">Home location for weather questions that name no
  place, travel time, and nearby transit stops.</p>

  <section class="section">
    <div class="section__head"><h2 class="section__title">Current default</h2></div>
    {current_html}
  </section>

  <section class="section">
    <div class="section__head">
      <h2 class="section__title">Set home location</h2>
    </div>

    <form method="post" action="./save">
      {csrf}
      {return_to_field}
      <div class="field">
        <label for="location">Location</label>
        <input id="location" name="location" type="text"
               value="{html.escape(sub.get('location', ''), quote=True)}"
               placeholder="Tampa, FL or 123 Main St, Brooklyn NY"
               autocomplete="street-address">
        <p class="form-hint">
          Sent to <a href="https://nominatim.openstreetmap.org/" target="_blank" rel="noopener">OpenStreetMap (Nominatim)</a>
          to look up coordinates. Only rounded coordinates and the display
          label are saved on this speaker.
          <a href="https://operations.osmfoundation.org/policies/nominatim/" target="_blank" rel="noopener">Policy &#8599;</a>
        </p>
      </div>

      <div class="field">
        <label for="units">Temperature units</label>
        <select id="units" name="units">
          {units_options}
        </select>
      </div>

      <details class="disclosure manual-coords"{manual_open}>
        <summary>Manual coordinates</summary>
        <div class="disclosure__body">
          <div class="field">
            <label for="manual_lat">Latitude</label>
            <input id="manual_lat" name="manual_lat" type="text"
                   value="{html.escape(sub.get('manual_lat', ''), quote=True)}"
                   inputmode="decimal" placeholder="40.653">
          </div>
          <div class="field">
            <label for="manual_lon">Longitude</label>
            <input id="manual_lon" name="manual_lon" type="text"
                   value="{html.escape(sub.get('manual_lon', ''), quote=True)}"
                   inputmode="decimal" placeholder="-74.007">
          </div>
          <p class="form-hint">Manual coordinates bypass geocoding.</p>
        </div>
      </details>

      <div class="form-actions">
        <button type="submit" class="btn btn--primary">Save</button>
      </div>
    </form>
  </section>

  <form method="post" action="./clear" class="clear-form"
        data-confirm="Clear the saved home location and units? Weather, travel time and transit stops will need a location again."
        data-confirm-danger="1">
    {csrf}
    <div class="form-actions">
      <button type="submit" class="btn btn--danger">Clear weather default</button>
    </div>
  </form>"""
    return canonical_page(
        "Weather", body, csrf_token=csrf_token,
        page_css_href="/assets/weather/weather.css",
        back_href=back_href, status_msg=status_msg,
        module="/assets/weather/js/main.js",
    )


def _make_handler(cfg: dict[str, str]) -> type[BaseHTTPRequestHandler]:
    # The route tables live in this closure so the bodies can read `cfg`.
    def _get_index(handler: BaseHTTPRequestHandler) -> None:
        ctx = begin_request(handler)
        send_html_response(handler, _index_html(
            _load_state(cfg["state_path"]),
            ctx["csrf_token"],
            status_msg=ctx["flash"],
            back_href=return_to_href(handler.path, default=DEFAULT_BACK_HREF),
        ))

    write = functools.partial(
        save_env_edit, cfg["state_path"],
        mode=WEATHER_FILE_MODE, owner=location_state.WEATHER_ENV_OWNER,
    )

    @form_guarded
    def _post_save(handler: BaseHTTPRequestHandler, form: dict[str, str]) -> Flash:
        current = _load_state(cfg["state_path"])
        back = safe_back_href(form.get("return_to"), default=DEFAULT_BACK_HREF)
        page = functools.partial(
            _index_html, current, submitted=form, back_href=back,
        )
        try:
            new = _apply_save(form, current)
        except ValueError as exc:
            raise Refused(str(exc), render=page) from exc
        write(current, new, render=page)
        outcome = restart_voice_daemon().outcome
        # No coords in the log — they're the household's home location.
        log_event(logger, "weather.save", client=handler.address_string())
        to = "./"
        if back != DEFAULT_BACK_HREF:
            to += "?" + urllib.parse.urlencode({"return_to": back})
        return Flash("Saved.", to=to, restart=outcome)

    @form_guarded
    def _post_clear(handler: BaseHTTPRequestHandler, _form: dict[str, str]) -> Flash:
        current = _load_state(cfg["state_path"])
        write(current, _without_owned(current))
        outcome = restart_voice_daemon().outcome
        log_event(logger, "weather.clear", client=handler.address_string())
        return Flash("Cleared weather default.", restart=outcome)

    _GET_ROUTES = {"/": _get_index}
    _POST_ROUTES = {"/save": _post_save, "/clear": _post_clear}

    class Handler(WizardHandler):
        get_routes = _GET_ROUTES
        post_routes = _POST_ROUTES
        post_guard = "per-body"

    return Handler


def make_server(
    target,
    *,
    state_path: str = WEATHER_ENV_PATH,
) -> ThreadingHTTPServer:
    cfg = {"state_path": state_path}
    return systemd.make_http_server(target, _make_handler(cfg))
