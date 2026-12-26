# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The HTTP seam that the settings pages and jasper-control share: one strict JSON
body reader, and a 500 for a route that raises."""
from __future__ import annotations

import contextlib
import json
import logging
import sys
from http.server import BaseHTTPRequestHandler
from typing import Any

from jasper.platform.log_event import log_event

logger = logging.getLogger(__name__)


class JsonBodyError(ValueError):
    """Validation failure from :func:`read_json_object`."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def read_json_object(
    handler: BaseHTTPRequestHandler,
    *,
    max_bytes: int,
) -> dict[str, Any]:
    """Read one bounded UTF-8 JSON object from a stdlib request handler.

    Missing and zero Content-Length represent an empty object. A stream
    ``OSError`` stays distinct from ``JsonBodyError``.
    """
    if max_bytes <= 0:
        raise ValueError("max_bytes must be positive")

    raw_length = handler.headers.get("Content-Length") or "0"
    try:
        length = int(raw_length)
    except (TypeError, ValueError) as exc:
        raise JsonBodyError(
            "invalid_content_length",
            "Content-Length must be an integer",
        ) from exc
    if length < 0:
        raise JsonBodyError(
            "negative_content_length",
            "Content-Length must not be negative",
        )
    if length > max_bytes:
        raise JsonBodyError(
            "body_too_large",
            f"JSON body exceeds {max_bytes} bytes",
        )
    if length == 0:
        return {}

    raw = handler.rfile.read(length)
    if len(raw) != length:
        raise JsonBodyError(
            "incomplete_body",
            f"incomplete JSON body: expected {length} bytes, received {len(raw)}",
        )
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise JsonBodyError("invalid_utf8", "JSON body must be valid UTF-8") from exc
    try:
        parsed = json.loads(text)
    except (ValueError, RecursionError) as exc:
        raise JsonBodyError("invalid_json", "invalid JSON body") from exc
    if not isinstance(parsed, dict):
        raise JsonBodyError("non_object", "JSON body must be an object")
    return parsed


_REQUEST_FAILED = (
    b"HTTP/1.0 500 Internal Server Error\r\n"
    b"Content-Length: 0\r\n"
    b"Connection: close\r\n\r\n"
)


class RequestFailureAnswer:
    """Mix into a server, ahead of its ``socketserver`` base."""

    def handle_error(self, request: Any, client_address: Any) -> None:
        """Answer 500 and log one event, where socketserver would print to stderr and drop
        the connection. A hung-up client is no event."""
        exc = sys.exc_info()[1]
        if not isinstance(exc, (BrokenPipeError, ConnectionResetError)):
            log_event(
                logger,
                "web.request_failed",
                level=logging.ERROR,
                exc_info=True,
                error=type(exc).__name__,
            )
        with contextlib.suppress(OSError):
            request.sendall(_REQUEST_FAILED)
