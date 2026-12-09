# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Status dashboard at /system/ (System) and /system/audio/ (Audio).

Read-only(ish) view of what the speaker is doing — RAM/CPU/temp/disk
with 60-min sparklines, software version, network + renderer state,
and a few action buttons (restart voice / audio / reboot, run
diagnostics). Voice spend status and cap settings live on /assistant/voice/.

Data and mutations are proxied to jasper-control.

Wake detection lives on /assistant/wake/ — the model picker, the AEC + per-leg
toggles, and the sensitivity slider all share that page now since they
share a restart cycle. /system/ carries no AEC controls; its Software card
shows the build, the uptime and the voice provider.

This wizard's job is to render the page shell and proxy the JSON. The UI
itself is the canonical design system: `canonical_page()` emits the shared
/assets/app.css link + CSRF meta + icon sprite, and the page's behaviour
lives in static ES modules under /assets/system-status/js/ (served +
revalidated by nginx). Polling is client-side (fetch /data.json every 5 s);
the server keeps a thin proxy connection to jasper-control on
127.0.0.1:8780.

Hosted by jasper-web (`jasper/web/__main__.py`), whose idle window is set
by this dashboard.
"""
from __future__ import annotations

import logging
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from ..platform import systemd
from ._common import (
    DEFAULT_CONTROL_BASE,
    begin_request,
    dispatch_get,
    dispatch_post,
    proxy_get,
    proxy_post,
    route_path,
    send_html_response,
    send_proxy_json,
)
from .chrome import canonical_page

logger = logging.getLogger(__name__)


def _render_page(csrf_token: str = "", *, view: str = "system") -> bytes:
    view = "audio" if view == "audio" else "system"
    # The page renders entirely client-side from /system/snapshot, so the
    # body is just a mount point plus the ES module entry. canonical_page
    # emits the shared app.css link, the CSRF meta tag (read by main.js for
    # mutating POSTs), and the icon sprite. The module graph is served
    # static + revalidated from /assets/system-status/js/.
    body = (
        # A visible placeholder inside the mount point: main.js replaces
        # it on first render, so if the ES module graph ever fails to load
        # the page shows "Loading…" rather than a silent blank.
        f'<div id="app" data-view="{view}" aria-busy="true">'
        '<p class="status-line status-line--boot">Loading the dashboard…</p>'
        '</div>\n'
        '<script type="module" src="/assets/system-status/js/main.js"></script>'
    )
    return canonical_page(
        "Status", body, csrf_token=csrf_token,
        page_css_href="/assets/system-status/system.css",
    )


def _make_handler(
    control_base: str = DEFAULT_CONTROL_BASE,
) -> type[BaseHTTPRequestHandler]:
    def _get_index(handler: BaseHTTPRequestHandler) -> None:
        ctx = begin_request(handler)
        send_html_response(
            handler,
            _render_page(
                ctx["csrf_token"],
                view="audio" if route_path(handler.path) == "/audio" else "system",
            ),
        )

    def _get_data(handler: BaseHTTPRequestHandler) -> None:
        status, body = proxy_get("/system/snapshot", control_base=control_base)
        send_proxy_json(handler, body, status=status)

    def _get_diagnostics(handler: BaseHTTPRequestHandler) -> None:
        status, body = proxy_get(
            "/system/diagnostics", control_base=control_base, timeout=30.0,
        )
        send_proxy_json(handler, body, status=status)

    def _post_proxy(handler: BaseHTTPRequestHandler) -> None:
        path = route_path(handler.path)
        body = None
        if path in ("/audio-quality", "/usb-latency"):
            try:
                length = int(handler.headers.get("Content-Length") or "0")
            except ValueError:
                handler.send_error(HTTPStatus.BAD_REQUEST)
                return
            if length < 0 or length > 4096:
                handler.send_error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
                return
            body = handler.rfile.read(length) if length else b"{}"
        control_path = "/system" + path
        status, body = proxy_post(
            control_path, control_base=control_base, body=body,
            timeout=120.0 if path == "/usb-latency" else 5.0,
        )
        send_proxy_json(handler, body, status=status)

    _GET_ROUTES = {
        "/": _get_index,
        "/audio": _get_index,
        "/data.json": _get_data,
        "/diagnostics.json": _get_diagnostics,
    }
    _POST_ROUTES = {
        "/restart/voice": _post_proxy,
        "/restart/audio": _post_proxy,
        "/reboot": _post_proxy,
        "/poweroff": _post_proxy,
        "/audio-quality": _post_proxy,
        "/usb-latency": _post_proxy,
    }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
            logger.info("%s - %s", self.address_string(), fmt % args)

        def do_GET(self) -> None:  # noqa: N802
            # nginx strips the /system/ prefix so we see paths like
            # "/" and "/data.json".
            dispatch_get(self, _GET_ROUTES)

        def do_POST(self) -> None:  # noqa: N802
            dispatch_post(self, _POST_ROUTES, guard="header")

    return Handler


def make_server(target, *, control_base: str = DEFAULT_CONTROL_BASE) -> ThreadingHTTPServer:
    """Build the dashboard server. `target` is a socket / (host, port)
    tuple / int port per systemd.make_http_server's contract."""
    return systemd.make_http_server(target, _make_handler(control_base))
