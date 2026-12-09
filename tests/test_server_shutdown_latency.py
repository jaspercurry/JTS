# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Pins the conftest `socketserver` shutdown-latency shim.
"""

from __future__ import annotations

import socketserver
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from . import conftest
from .conftest import SERVER_POLL_INTERVAL_SEC


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 - stdlib callback name
        body = b"ok"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args: object) -> None:
        """Silence the per-request stderr line."""


def _cycle(poll_interval: float | None = None) -> float:
    """Start a server, serve one request, and time the teardown."""

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(
        target=server.serve_forever,
        daemon=True,
        args=() if poll_interval is None else (poll_interval,),
    )
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/"
        with urllib.request.urlopen(url, timeout=5) as response:
            assert response.read() == b"ok"
        started = time.perf_counter()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    assert not thread.is_alive()
    return time.perf_counter() - started


def test_default_poll_interval_is_the_fast_shim() -> None:
    """The conftest shim must be installed, not the stdlib 0.5 s default."""

    assert SERVER_POLL_INTERVAL_SEC <= 0.05
    assert socketserver.BaseServer.serve_forever.__defaults__ == (
        SERVER_POLL_INTERVAL_SEC,
    )


def test_teardown_does_not_wait_a_stdlib_poll_interval() -> None:
    """Behavioural guard: teardown must not cost ~0.5 s per server.
    """

    assert min(_cycle() for _ in range(3)) < 0.2


def test_an_explicit_poll_interval_still_wins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The shim rebinds only the DEFAULT; an explicit argument overrides it.
    """

    forwarded: list[float] = []

    def _spy(_server: object, poll_interval: float) -> None:
        forwarded.append(poll_interval)

    monkeypatch.setattr(conftest, "_stdlib_serve_forever", _spy)

    socketserver.BaseServer.serve_forever(object(), 0.5)
    socketserver.BaseServer.serve_forever(object())

    assert forwarded == [0.5, SERVER_POLL_INTERVAL_SEC]
