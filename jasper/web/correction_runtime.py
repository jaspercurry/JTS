# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""What the measurement daemon's modules share: the shape of a request body, the
controller of the running DSP and whether a needed graph restore failed."""
from __future__ import annotations

import logging
from http.server import BaseHTTPRequestHandler
from typing import Any

from jasper.camilla.client import primary_controller
from jasper.platform.http_json import JsonBodyError, read_json_object


#: Shared with correction_setup and correction_capture, so their event= lines keep the
#: journal name operators already grep.
logger = logging.getLogger(__name__)

# nginx's default client_max_body_size (1 MB) stays above this, so the app,
# not a raw 413, refuses an oversized body.
MAX_JSON_BODY_BYTES = 64 * 1024


class BadRequest(ValueError):
    """Client supplied an invalid request body."""


#: Set while a needed startup temporary-graph restore has not succeeded (owner: correction_setup).
graph_restore_failed = False


def read_json_body(
    handler: BaseHTTPRequestHandler,
    *,
    max_bytes: int = MAX_JSON_BODY_BYTES,
) -> dict[str, Any]:
    """Parse JSON body. Empty body → {}."""
    try:
        return read_json_object(handler, max_bytes=max_bytes)
    except JsonBodyError as exc:
        if exc.code == "invalid_content_length":
            raise BadRequest("invalid Content-Length") from exc
        raise BadRequest(str(exc)) from exc


def camilla_controller() -> "Any":
    """A CamillaController against the configured host/port. Never memoized:
    concurrent requests each own their own controller."""
    return primary_controller()
