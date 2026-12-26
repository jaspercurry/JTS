# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""/wifi/ — HTTP and page rendering for NetworkManager Wi-Fi operations."""
from __future__ import annotations

import logging
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from jasper.net import wifi
from jasper.platform import systemd
from jasper.platform.log_event import log_event
from ._common import (
    JsonAnswer, JsonBodyError, Refused, RouteFn, WizardHandler, begin_request,
    json_body, read_json_object, send_html_response,
)
from .chrome import canonical_page

logger = logging.getLogger(__name__)

# Direct-socket request ceiling; nginx has its own body limit.
_JSON_BODY_LIMIT = 100_000


def _landing_html(csrf_token: str = "") -> bytes:
    """Render the /wifi/ page on the canonical design system.

    The page is live (fetch-driven): a 7 s ``./state`` poll, on-demand
    ``./scan``, and inline Connect / Forget panels that POST to
    ``./connect`` / ``./forget`` / ``./radio``. So this returns only the
    static shell — the current-network slot, the scan list, the join-by-name
    fields, and the saved-networks collapse — and the behaviour ships as the
    ES module ``/assets/wifi/js/main.js`` (which reads the CSRF token from the
    ``<meta name="jts-csrf">`` tag ``canonical_page()`` emits and attaches it
    to every mutating POST via the shared ``jsonHeaders()``).

    There is no server-rendered ``<form>`` here and no flash banner: status is
    surfaced inline by the module, not via the PRG flash cookie. Page-specific
    styling lives in ``/assets/wifi/wifi.css``; shared primitives come from
    ``app.css``."""
    body = """  <p class="form-hint">Switch the speaker's Wi-Fi network or manage saved
  networks. Changes take effect immediately.</p>

  <div id="current"></div>

  <div class="wifi-region">
    <h2 class="eyebrow">Available networks</h2>
    <button id="scan-btn" class="btn btn--ghost" data-action="rescan">Scan</button>
  </div>
  <div id="scan-health"></div>
  <div class="net-list" id="avail-list">
    <div class="empty">Tap Scan to look for nearby networks.</div>
  </div>

  <details class="disclosure join-by-name">
    <summary>Join by name</summary>
    <div class="disclosure__body manual-fields">
      <div class="field">
        <label for="manual-ssid">Network name</label>
        <input id="manual-ssid" type="text" autocomplete="off"
               autocapitalize="off" spellcheck="false">
      </div>
      <div class="field">
        <label for="manual-password">Password</label>
        <input id="manual-password" type="password" autocomplete="off"
               autocapitalize="off" spellcheck="false">
        <button type="button" class="show-pw" data-action="toggle-pw"
                aria-controls="manual-password" aria-pressed="false">Show password</button>
        <label class="manual-check" for="manual-hidden">
          <input id="manual-hidden" type="checkbox">
          Hidden network
        </label>
      </div>
      <div id="manual-result"></div>
      <div class="form-actions">
        <button id="manual-connect-btn" class="btn btn--primary"
                data-action="submit-manual">Connect</button>
      </div>
    </div>
  </details>

  <details class="disclosure saved-networks">
    <summary>Saved networks <span class="saved-count" id="saved-count"></span></summary>
    <div class="disclosure__body">
      <div class="net-list" id="saved-list">
        <div class="empty">Loading…</div>
      </div>
    </div>
  </details>"""
    return canonical_page(
        "Wi-Fi", body, csrf_token=csrf_token,
        page_css_href="/assets/wifi/wifi.css",
        back_href="/", module="/assets/wifi/js/main.js",
    )


def _get_index(handler: _Handler) -> None:
    ctx = begin_request(handler)
    send_html_response(handler, _landing_html(ctx["csrf_token"]))


def _get_state(_handler: _Handler) -> dict[str, Any]:
    try:
        return wifi.gather_state()
    except Exception as e:  # noqa: BLE001
        log_event(
            logger,
            "wifi.state_failed",
            error=type(e).__name__,
            level=logging.ERROR,
            exc_info=True,
        )
        raise Refused(str(e), 502) from e


def _post_scan(_handler: _Handler) -> dict[str, Any]:
    return wifi.scan_networks_report()


def _done(result: tuple[bool, str], handler: _Handler, event: str, **fields: Any) -> JsonAnswer:
    ok, message = result
    log_event(
        logger,
        event,
        fields=fields,
        ok=ok,
        client=handler.address_string(),
        level=logging.INFO if ok else logging.WARNING,
    )
    return {"ok": ok, "message": message}, 200 if ok else 502


def _bad_request(message: str) -> JsonAnswer:
    return {"ok": False, "message": message}, 400


@json_body
def _post_connect(handler: _Handler, body: dict[str, Any]) -> JsonAnswer:
    ssid = (body.get("ssid") or "").strip()
    name = (body.get("name") or "").strip()
    if ssid:
        try:
            result = wifi.connect_new(
                ssid, body.get("password"), hidden=bool(body.get("hidden")),
            )
        except wifi.InvalidPassword as exc:
            return _bad_request(str(exc))
        return _done(result, handler, "wifi.connect", mode="new", ssid=ssid)
    if name:
        result = wifi.connect_saved(name)
        return _done(result, handler, "wifi.connect", mode="saved", profile=name)
    return _bad_request("ssid or name required")


@json_body
def _post_forget(handler: _Handler, body: dict[str, Any]) -> JsonAnswer:
    name = (body.get("name") or "").strip()
    if not name:
        return _bad_request("name required")
    return _done(wifi.forget(name), handler, "wifi.forget", profile=name)


@json_body
def _post_radio(handler: _Handler, body: dict[str, Any]) -> JsonAnswer:
    on = body.get("on")
    if type(on) is not bool:
        return _bad_request("on must be a boolean")
    return _done(wifi.set_radio(on), handler, "wifi.radio", enabled=on)


def _run_action(handler: _Handler, route: RouteFn, path: str) -> JsonAnswer:
    try:
        return route(handler)
    except Exception as e:  # noqa: BLE001
        log_event(
            logger,
            "wifi.post_dispatch_failed",
            action=path.removeprefix("/"),
            error=type(e).__name__,
            ok=False,
            client=handler.address_string(),
            level=logging.ERROR,
        )
        return {"ok": False, "message": "Wi-Fi action failed"}, 502


# The tables are module-level, since no per-server state is captured here.
_GET_ROUTES = {"/": _get_index, "/state": _get_state}
_POST_ROUTES = {
    "/scan": _post_scan,
    "/connect": _post_connect,
    "/forget": _post_forget,
    "/radio": _post_radio,
}


class _Handler(WizardHandler):
    get_routes = _GET_ROUTES
    post_routes = _POST_ROUTES
    post_run = _run_action

    def _read_json(self) -> dict[str, Any]:
        try:
            return read_json_object(self, max_bytes=_JSON_BODY_LIMIT)
        except (JsonBodyError, OSError):
            return {}


def _make_handler() -> type[BaseHTTPRequestHandler]:
    return _Handler


def make_server(target) -> ThreadingHTTPServer:
    """Used by jasper.web.__main__ to colocate this server with the
    other settings wizards inside one process. `target` is a
    socket/tuple/int per systemd.make_http_server's contract."""
    return systemd.make_http_server(target, _make_handler())
