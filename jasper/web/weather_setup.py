# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Home location and weather units wizard at /assistant/weather/.

This page is the only writer of the speaker's home location
(/var/lib/jasper/weather.env, read via ``location_state.parse_home_location``).
Bare weather questions, the transit page's nearby stops, and the travel-time
origin use it. Questions that name a city/place are resolved dynamically by
jasper.service_state.weather through Open-Meteo geocoding.

It stores rounded coordinates plus a display label; the raw address typed
into the form is never persisted.

The page renders through ``canonical_page`` with page-specific CSS in
``/assets/weather/weather.css``. It is a plain server-rendered
request/response form; its only client behaviour is the shared
data-confirm guard on the Clear form (assets/weather/js/main.js).
"""
from __future__ import annotations

import functools
import html
import logging
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from jasper.control.service_restart import restart_voice_daemon
from ..platform import systemd
from jasper.service_state import location_state
from jasper.platform.atomic_io import locked_transform_env_file
from ..transit import geocode as geocode_mod
from jasper.platform.log_event import log_event
from jasper.platform.env_file import read_env_file
from jasper.platform.env_load import WEATHER_ENV_PATH
from ._common import (
    RESTART_CLAUSE,
    begin_request,
    csrf_field_html,
    dispatch_get,
    dispatch_post,
    form_guarded,
    send_html_response,
    send_rejected_form,
    send_see_other,
    value_for_env as _value_for,
)
from .chrome import (
    canonical_banner,
    canonical_header,
    canonical_page,
    return_to_href,
    safe_back_href,
)

logger = logging.getLogger(__name__)


WEATHER_FILE_MODE = location_state.WEATHER_FILE_MODE
LAT_ENV = location_state.WEATHER_LAT_ENV
LON_ENV = location_state.WEATHER_LON_ENV
DISPLAY_NAME_ENV = location_state.WEATHER_DISPLAY_NAME_ENV
DEFAULT_LOCATION_ENV = location_state.WEATHER_DEFAULT_LOCATION_ENV
UNITS_ENV = location_state.WEATHER_UNITS_ENV

VALID_UNITS = {"celsius", "fahrenheit"}
DEFAULT_BACK_HREF = "/assistant/"


def _owned_env_keys() -> set[str]:
    return {
        LAT_ENV,
        LON_ENV,
        DISPLAY_NAME_ENV,
        DEFAULT_LOCATION_ENV,
        UNITS_ENV,
    }


def _load_state(path: str = WEATHER_ENV_PATH) -> dict[str, str]:
    return read_env_file(path)


def _units(state: dict[str, str]) -> str:
    value = _value_for(state, UNITS_ENV, "celsius").strip().lower()
    return value if value in VALID_UNITS else "celsius"


def _location_from_address(address: str) -> tuple[location_state.SavedLocation | None, str | None]:
    if not address:
        return None, None
    try:
        result = geocode_mod.geocode(address)
    except geocode_mod.GeocodeError as e:
        return None, f"Couldn't geocode that — {e}"
    return location_state.SavedLocation(
        lat=location_state.round_coord(result.lat),
        lon=location_state.round_coord(result.lon),
        display_name=result.display_name,
    ), None


def _apply_save(
    form: dict[str, str],
    current: dict[str, str],
) -> tuple[dict[str, str], str | None]:
    units = (form.get("units") or _units(current)).strip().lower()
    if units not in VALID_UNITS:
        return current, "Choose Celsius or Fahrenheit."

    try:
        loc = location_state.parse_manual_coordinates(
            form.get("manual_lat") or "", form.get("manual_lon") or "",
        )
    except location_state.CoordinateError as exc:
        return current, str(exc)
    if loc is None:
        loc, err = _location_from_address((form.get("location") or "").strip())
        if err is not None:
            return current, err
    if loc is None:
        loc = location_state.parse_home_location(current)

    new = dict(current)
    for key in _owned_env_keys():
        new.pop(key, None)
    if loc is not None:
        new.update(location_state.weather_env_for_location(loc, units=units))
    else:
        legacy = _value_for(current, DEFAULT_LOCATION_ENV).strip()
        if not legacy:
            return current, "Enter a location first."
        new[DEFAULT_LOCATION_ENV] = legacy
        new[UNITS_ENV] = units
    return new, None


WEATHER_PAGE_CSS_HREF = "/assets/weather/weather.css"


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

    legacy = _value_for(weather_state, DEFAULT_LOCATION_ENV).strip()
    if legacy:
        return f"""
<div class="info-card info-card--accent">
  <div class="loc-head">
    <strong class="loc-name">{html.escape(legacy)}</strong>
    <span class="badge badge--warn">Legacy</span>
  </div>
  <p class="info-card__hint">Legacy place-name default. Save this page to
  store rounded coordinates for faster, more reliable bare weather
  questions.</p>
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
    body = f"""
{canonical_header("Weather", back_href=back_href)}
<main class="page">
  {canonical_banner(status_msg)}
  <p class="form-hint">Home location for weather questions that name no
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
  </form>
</main>
<script type="module" src="/assets/weather/js/main.js"></script>
"""
    return canonical_page(
        "Weather",
        body,
        csrf_token=csrf_token,
        page_css_href=WEATHER_PAGE_CSS_HREF,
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

    @form_guarded
    def _post_save(
        handler: BaseHTTPRequestHandler, form: dict[str, str],
    ) -> None:
        current = _load_state(cfg["state_path"])
        back = safe_back_href(form.get("return_to"), default=DEFAULT_BACK_HREF)
        page = functools.partial(
            _index_html, current, submitted=form, back_href=back,
        )
        new, err = _apply_save(form, current)
        if err is not None:
            send_rejected_form(handler, page, flash=err)
            return
        # Recompute the owned keys under the flock, preserving whatever
        # non-owned keys the in-lock file carries.
        owned = _owned_env_keys()
        owned_values = {k: v for k, v in new.items() if k in owned}

        def _save_transform(current_locked: dict[str, str]) -> dict[str, str]:
            result = {
                k: v for k, v in current_locked.items() if k not in owned
            }
            result.update(owned_values)
            return result

        try:
            locked_transform_env_file(
                cfg["state_path"], _save_transform, mode=WEATHER_FILE_MODE,
                owner=location_state.WEATHER_ENV_OWNER,
            )
        except OSError as e:
            logger.exception("could not write weather.env")
            send_rejected_form(handler, page, flash=f"Could not save: {e}")
            return
        clause = RESTART_CLAUSE[restart_voice_daemon().outcome]
        # No coords in the log — they're the household's home location.
        log_event(logger, "weather.save", client=handler.address_string())
        location = "./"
        if back != DEFAULT_BACK_HREF:
            location += "?" + urllib.parse.urlencode({"return_to": back})
        send_see_other(handler, location, flash=f"Saved.{clause}")

    @form_guarded
    def _post_clear(
        handler: BaseHTTPRequestHandler, _form: dict[str, str],
    ) -> None:
        owned = _owned_env_keys()

        def _clear_transform(
            current_locked: dict[str, str],
        ) -> dict[str, str] | None:
            remaining = {
                k: v for k, v in current_locked.items() if k not in owned
            }
            # None => delete the file when nothing non-owned remains.
            return remaining or None

        try:
            locked_transform_env_file(
                cfg["state_path"], _clear_transform, mode=WEATHER_FILE_MODE,
                owner=location_state.WEATHER_ENV_OWNER,
            )
        except OSError as e:
            logger.exception("could not clear weather.env")
            send_see_other(handler, "./", flash=f"Could not save: {e}")
            return
        clause = RESTART_CLAUSE[restart_voice_daemon().outcome]
        log_event(logger, "weather.clear", client=handler.address_string())
        send_see_other(
            handler, "./",
            flash=f"Cleared weather default.{clause}",
        )

    _GET_ROUTES = {"/": _get_index}
    _POST_ROUTES = {"/save": _post_save, "/clear": _post_clear}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):  # noqa: D401
            logger.info("%s - " + fmt, self.address_string(), *args)

        def do_GET(self) -> None:  # noqa: N802
            dispatch_get(self, _GET_ROUTES)

        def do_POST(self) -> None:  # noqa: N802
            dispatch_post(self, _POST_ROUTES, guard="per-body")

    return Handler


def make_server(
    target,
    *,
    state_path: str = WEATHER_ENV_PATH,
) -> ThreadingHTTPServer:
    cfg = {"state_path": state_path}
    return systemd.make_http_server(target, _make_handler(cfg))
