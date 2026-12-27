# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The HTTP seam that the settings pages and jasper-control share: one strict JSON
body reader, one refusal, one JSON answer, one access-log rule, and a 500 for a route
that raises."""
from __future__ import annotations

import contextlib
import http
import json
import logging
import sys
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler
from typing import Any

from jasper.platform.log_event import log_event

logger = logging.getLogger(__name__)


# A JSON route's answer: the body, or the body and a status that is not 200.
JsonAnswer = dict[str, Any] | tuple[dict[str, Any], int]


class Refused(Exception):
    """A route stops here. `to` and `render` are for a form route: where the
    danger banner shows, or the page's own render function bound to the
    submitted values (`send_rejected_form`). `fields` join the JSON answer."""

    def __init__(
        self, message: str, status: int = http.HTTPStatus.BAD_REQUEST, code: str = "",
        *, to: str = "./", render: Callable[..., bytes] | None = None, **fields: Any,
    ) -> None:
        super().__init__(message)
        self.message, self.status, self.code = message, status, code
        self.to, self.render, self.fields = to, render, fields


class JsonBodyError(Refused, ValueError):
    """Validation failure from :func:`read_json_object`."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message, code=code)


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


def send_json_response(
    handler: BaseHTTPRequestHandler,
    payload: Any,
    *,
    status: int = 200,
) -> None:
    body = json.dumps(payload).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    handler.wfile.write(body)


def answer_json(handler: Any, route: Callable[[Any], Any]) -> None:
    """Run a route and write the `JsonAnswer` it returns, or its refusal. A route
    that wrote its own answer returns None."""
    try:
        answer = route(handler)
    except Refused as exc:
        answer = {**exc.fields, "error": exc.message}, exc.status
        if exc.code:
            answer[0]["code"] = exc.code
    if isinstance(answer, tuple):
        send_json_response(handler, answer[0], status=answer[1])
    elif answer is not None:
        send_json_response(handler, answer)


_REQUEST_FAILED = (
    b"HTTP/1.0 500 Internal Server Error\r\n"
    b"Content-Length: 0\r\n"
    b"Connection: close\r\n\r\n"
)


class QuietReads(BaseHTTPRequestHandler):
    def log_request(  # noqa: A003
        self, code: int | str = "-", size: int | str = "-",
    ) -> None:
        # Every open page polls GETs, some of them each 500 ms, so log only a
        # refused read and every POST.
        if code == 200 and self.command == "GET":
            return
        super().log_request(code, size)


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
