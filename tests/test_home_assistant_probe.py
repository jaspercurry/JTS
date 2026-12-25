# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""`probe_status` against a real HTTP server: it carries a bearer token."""
from __future__ import annotations

import contextlib
import json
import logging
import ssl
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from jasper.tools.home_assistant_client import probe_status

_RUNNING = (200, {"message": "API running."})
_CONFIG = (200, {"location_name": "Home", "version": "2026.5.1"})


@contextlib.contextmanager
def _ha(answers, *, certfile=None):
    """Serve ``{path: (status, json) | callable(handler)}``; yields the base
    URL and the (path, Authorization) pairs received."""
    seen: list[tuple[str, str | None]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            seen.append((self.path, self.headers.get("Authorization")))
            answer = answers.get(self.path, (404, {}))
            if callable(answer):
                answer(self)
                return
            status, payload = answer
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    if certfile is not None:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(certfile)
        server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    scheme = "http" if certfile is None else "https"
    try:
        yield f"{scheme}://127.0.0.1:{server.server_port}", seen
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.mark.parametrize("url, token", [
    ("", "any-token"),
    ("http://homeassistant.local:8123", ""),
])
def test_missing_credentials_are_unconfigured(url, token):
    assert probe_status(url, token) == {
        "configured": False, "connected": False, "url": url,
        "instance_name": None, "version": None, "error": None,
    }


@pytest.mark.parametrize("pasted", ["", "/", "/api", "/api/"])
def test_connected_reads_the_instance_metadata(pasted):
    with _ha({"/api/": _RUNNING, "/api/config": _CONFIG}) as (url, seen):
        result = probe_status(url + pasted, "test")

    assert result == {
        "configured": True, "connected": True, "url": url,
        "instance_name": "Home", "version": "2026.5.1", "error": None,
    }
    assert seen == [("/api/", "Bearer test"), ("/api/config", "Bearer test")]


def test_connected_survives_a_failing_config_endpoint():
    with _ha({"/api/": _RUNNING, "/api/config": (500, {})}) as (url, _seen):
        result = probe_status(url, "test")

    assert result["connected"] is True
    assert result["instance_name"] == "Home Assistant"
    assert result["version"] is None


def _assert_unreachable(result, url):
    assert result["error"]
    assert {**result, "error": None} == {
        "configured": True, "connected": False, "url": url,
        "instance_name": None, "version": None, "error": None,
    }


@pytest.mark.parametrize("answer", [
    (401, {"message": "Unauthorized"}),
    (200, {"message": "Something else"}),
    (200, ["not", "a", "dict"]),
    lambda handler: handler.wfile.write(b"not http\r\n\r\n"),
])
def test_an_answer_that_is_not_home_assistant_is_not_connected(answer):
    with _ha({"/api/": answer}) as (url, seen):
        _assert_unreachable(probe_status(url, "bad"), url)
        assert [path for path, _auth in seen] == ["/api/"]


@pytest.mark.parametrize("url", [
    "http://127.0.0.1:1", "http://127.0.0.1:notaport", "ftp://127.0.0.1", "http://[::1",
])
def test_an_address_that_cannot_be_reached_is_not_connected(url):
    _assert_unreachable(probe_status(url, "test"), url)


def test_a_redirect_never_carries_the_token_to_another_host():
    with _ha({"/api/": _RUNNING, "/api/config": _CONFIG}) as (other, other_seen):
        def redirect(handler):
            handler.send_response(302)
            handler.send_header("Location", f"{other}/api/")
            handler.send_header("Content-Length", "0")
            handler.end_headers()

        with _ha({"/api/": redirect}) as (url, _seen):
            _assert_unreachable(probe_status(url, "test"), url)

    assert other_seen == []


def test_a_server_that_drips_bytes_meets_one_deadline():
    def drip(handler):
        handler.send_response(200)
        handler.send_header("Content-Length", "1000")
        handler.end_headers()
        with contextlib.suppress(OSError):
            for _ in range(200):
                handler.wfile.write(b" ")
                time.sleep(0.05)

    with _ha({"/api/": drip}) as (url, _seen):
        started = time.monotonic()
        result = probe_status(url, "test", timeout_sec=0.5)
        elapsed = time.monotonic() - started
        _assert_unreachable(result, url)

    assert elapsed < 5.0


def test_a_token_that_cannot_be_sent_is_not_logged(caplog):
    caplog.set_level(logging.DEBUG)
    with _ha({"/api/": _RUNNING}) as (url, seen):
        _assert_unreachable(probe_status(url, "secret-one\nsecret-two"), url)

    assert seen == []
    assert "secret" not in caplog.text


def test_a_self_signed_instance_needs_verify_ssl_off(tmp_path):
    certfile = tmp_path / "ha.pem"
    made = subprocess.run(
        [
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
            "-days", "1", "-subj", "/CN=localhost",
            "-keyout", str(certfile), "-out", str(tmp_path / "cert.pem"),
        ],
        capture_output=True, timeout=30, check=False,
    )
    assert made.returncode == 0, made.stderr
    with certfile.open("ab") as f:
        f.write((tmp_path / "cert.pem").read_bytes())

    with _ha(
        {"/api/": _RUNNING, "/api/config": _CONFIG}, certfile=certfile,
    ) as (url, seen):
        _assert_unreachable(probe_status(url, "test", verify_ssl=True), url)
        assert seen == []
        assert probe_status(url, "test", verify_ssl=False)["connected"] is True
