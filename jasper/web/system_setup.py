# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Status dashboard at /system/ (System) and /system/audio/ (Audio).

This module renders the page shell. The ES modules under
/assets/system-status/js/ read and post under /system/, and nginx sends those
requests straight to jasper-control (127.0.0.1:8780).

Wake detection and AEC controls live on /assistant/wake/; voice spend status
and cap settings on /assistant/voice/. /system/ carries no AEC controls.

Hosted by jasper-web (`jasper/web/__main__.py`); its idle exit and cold
start apply.
"""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from ..platform import systemd
from ._common import (
    WizardHandler,
    route_path,
    send_html_response,
)
from .chrome import canonical_page


def _render_page(*, view: str = "system") -> bytes:
    view = "audio" if view == "audio" else "system"
    # The page renders entirely client-side from the snapshot, so the
    # body is just a mount point plus the ES module entry.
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
        "Status", body, page_css_href="/assets/system-status/system.css",
    )


def _get_index(handler: BaseHTTPRequestHandler) -> None:
    view = "audio" if route_path(handler.path) == "/audio" else "system"
    send_html_response(handler, _render_page(view=view))


_GET_ROUTES = {"/": _get_index, "/audio": _get_index}


def _make_handler() -> type[BaseHTTPRequestHandler]:
    class Handler(WizardHandler):
        get_routes = _GET_ROUTES

    return Handler


def make_server(target) -> ThreadingHTTPServer:
    """Build the dashboard server. `target` is a socket / (host, port)
    tuple / int port per systemd.make_http_server's contract."""
    return systemd.make_http_server(target, _make_handler())
