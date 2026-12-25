# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Household history at /assistant/chat/; data contract: docs/privacy.md."""
from __future__ import annotations

import urllib.parse
from dataclasses import asdict
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from ..platform import systemd
from jasper.voice.conversation_history import ConversationStore, read_settings, write_settings
from ._common import (
    Refused,
    WizardHandler,
    begin_request,
    json_body,
    saving,
    send_html_response,
)
from .chrome import canonical_page

DEFAULT_LIMIT = 50
MAX_LIMIT = 200
MAX_JSON_BYTES = 4096


def _render_page(csrf_token: str = "") -> bytes:
    body = (
        '<div id="app" aria-busy="true">'
        '<p class="status-line status-line--boot">Loading conversation history...</p>'
        '</div>'
    )
    return canonical_page(
        "Chat history",
        body,
        csrf_token=csrf_token,
        page_css_href="/assets/chat/chat.css",
        module="/assets/chat/js/main.js",
    )


def _parse_limit(query: dict[str, list[str]]) -> int | None:
    raw = query.get("limit", [""])[0].strip()
    if not raw:
        return DEFAULT_LIMIT
    try:
        value = int(raw, 10)
    except ValueError:
        return None
    return max(0, min(value, MAX_LIMIT))


def _get_index(handler: _Handler) -> None:
    ctx = begin_request(handler)
    send_html_response(handler, _render_page(ctx["csrf_token"]))


def _get_data(handler: _Handler) -> dict[str, Any]:
    query = urllib.parse.parse_qs(
        urllib.parse.urlparse(handler.path).query, keep_blank_values=True,
    )
    limit = _parse_limit(query)
    if limit is None:
        raise Refused("limit must be an integer")
    since = (query.get("since", [""])[0].strip() or None)
    settings = read_settings()
    store = ConversationStore(
        settings.db_path,
        read_only=True,
        warn_unavailable=False,
    )
    try:
        stats = store.stats()
        available = store.available and stats is not None
        turns = store.recent(limit, since_ts=since) if stats is not None else []
        return {
            "schema_version": 1,
            "capture_enabled": settings.capture_enabled,
            "available": available,
            "limit": limit,
            "since": since,
            "stats": asdict(stats) if stats is not None else None,
            "retention": settings.retention,
            "turns": [asdict(turn) for turn in turns],
        }
    finally:
        store.close()


@json_body
def _post_capture(_handler: _Handler, body: dict[str, Any]) -> dict[str, Any]:
    enabled = body.get("enabled")
    if not isinstance(enabled, bool):
        raise Refused("enabled must be true or false")
    stats = None
    if enabled:
        candidate = read_settings()
        store = ConversationStore(candidate.db_path)
        try:
            stats = store.stats()
            if not store.available or stats is None:
                raise Refused(
                    "conversation-history store could not be initialized",
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                )
        finally:
            store.close()
    with saving("could not save settings"):
        settings = write_settings(capture_enabled=enabled)
    return {
        "ok": True,
        "capture_enabled": settings.capture_enabled,
        "stats": asdict(stats) if stats is not None else None,
        "retention": settings.retention,
    }


def _post_clear(_handler: _Handler) -> dict[str, Any]:
    settings = read_settings()
    store = ConversationStore(settings.db_path)
    try:
        if not store.available:
            raise Refused(
                "conversation-history store is unavailable",
                HTTPStatus.INTERNAL_SERVER_ERROR,
            )
        deleted = store.clear()
        stats = store.stats()
    finally:
        store.close()
    return {
        "ok": True,
        "deleted": deleted,
        "capture_enabled": settings.capture_enabled,
        "stats": asdict(stats) if stats is not None else None,
    }


# ORDERING IS LOAD-BEARING: each dispatcher looks the route up first, so an
# unknown path 404s before the read/CSRF guard runs.
_GET_ROUTES = {"/": _get_index, "/data.json": _get_data}
_POST_ROUTES = {"/capture": _post_capture, "/clear": _post_clear}


# nginx strips the /assistant/chat/ prefix so we see "/" and "/data.json".
class _Handler(WizardHandler):
    get_routes = _GET_ROUTES
    post_routes = _POST_ROUTES
    max_json_bytes = MAX_JSON_BYTES


def _make_handler() -> type[BaseHTTPRequestHandler]:
    return _Handler


def make_server(target) -> ThreadingHTTPServer:
    """Build the /chat server.

    ``target`` is a socket / ``(host, port)`` tuple / int port per
    ``systemd.make_http_server``'s contract.
    """

    return systemd.make_http_server(target, _make_handler())
