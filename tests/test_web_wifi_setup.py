# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Tests for the /wifi/ wizard after its migration to the canonical look."""
from __future__ import annotations

import http
import json
import logging
import shutil
import subprocess
from io import BytesIO
from pathlib import Path

import pytest

from jasper.net import wifi
from jasper.web import _common, wifi_setup
from tests._log_events import event_fields, event_records, leaked_lines
from tests._web_test_helpers import assert_canonical_page, make_real_handler


def _render(csrf_token: str = "tok-abcdefghijklmnopqrstuvwx") -> str:
    return wifi_setup._landing_html(csrf_token).decode()


# --------------------------------------------------------------------------
# Canonical render
# --------------------------------------------------------------------------


def test_wifi_page_is_canonical_document():
    out = _render()
    assert_canonical_page(out)
    # The old hand-rolled shell and inline page styling are gone.
    assert "max-width: 720px" not in out
    assert "TOGGLE" "_CSS" not in out
    assert "#1db954" not in out


def test_wifi_page_links_page_css():
    assert "/assets/wifi/wifi.css?v=" in _render()


def test_wifi_page_has_shared_app_header():
    out = _render()
    assert_canonical_page(out)
    assert '<h1 class="app-header__title">Wi-Fi</h1>' in out
    assert '<use href="#icon-back">' in out


def test_wifi_page_embeds_csrf_meta():
    out = _render()
    assert 'meta name="jts-csrf"' in out
    assert 'content="tok-abcdefghijklmnopqrstuvwx"' in out


def test_wifi_page_loads_es_module_not_inline_script():
    out = _render()
    assert '<script type="module" src="/assets/wifi/js/main.js">' in out
    before_module = out.split('<script type="module"')[0]
    # All behaviour (incl. the radio-kill confirm) lives in the module now.
    assert "jtsConfirm(" not in before_module
    assert "addEventListener" not in before_module
    assert "function rescan" not in before_module


def test_wifi_page_keeps_runtime_element_ids():
    # The ES module keys off these ids; the static shell must still ship them.
    out = _render()
    for el_id in (
        'id="current"', 'id="scan-btn"', 'id="scan-health"', 'id="avail-list"',
        'id="manual-ssid"', 'id="manual-password"', 'id="manual-hidden"',
        'id="manual-result"', 'id="manual-connect-btn"',
        'id="saved-list"', 'id="saved-count"',
    ):
        assert el_id in out, el_id


def test_wifi_page_uses_data_actions_not_inline_onclick():
    out = _render()
    assert "onclick=" not in out
    assert 'data-action="rescan"' in out
    assert 'data-action="submit-manual"' in out
    assert 'data-action="toggle-manual-pw"' in out


def test_wifi_page_has_no_server_form():
    # /wifi/ is a fetch/JSON page; there is no server-rendered <form> (every
    # mutation is an X-CSRF-Token POST from the module). So there's correctly
    # no hidden csrf_token field either.
    out = _render()
    assert "<form" not in out


# --------------------------------------------------------------------------
# Handler routes (no real server / nmcli)
# --------------------------------------------------------------------------


def _make_request(path: str, body: bytes = b"", cookies: str = "",
                  csrf_header: str = ""):
    """Build a real wifi Handler instance wired to a synthetic request."""
    headers = {}
    if cookies:
        headers["Cookie"] = cookies
    if csrf_header:
        headers["X-CSRF-Token"] = csrf_header
    return make_real_handler(
        wifi_setup._make_handler(),
        path,
        body=body,
        headers=headers,
        content_type="application/json",
    )


class _TrackingReader(BytesIO):
    def __init__(self, initial_bytes: bytes, *, fail: bool = False) -> None:
        super().__init__(initial_bytes)
        self.fail = fail
        self.read_calls: list[int] = []

    def read(self, size: int = -1) -> bytes:
        self.read_calls.append(size)
        if self.fail:
            raise OSError("request body read failed")
        return super().read(size)


class _FailingWriter:
    def __init__(self) -> None:
        self.write_calls: list[bytes] = []

    def write(self, body: bytes) -> None:
        self.write_calls.append(body)
        raise BrokenPipeError("client disconnected during response body")


def _valid_post(path: str, body: bytes):
    token = "v" * 64
    return _make_request(
        path,
        body=body,
        cookies="jts_csrf=" + token,
        csrf_header=token,
    )


def test_get_root_renders_canonical_page():
    h, cap = _make_request("/")
    h.do_GET()
    assert cap["status"] == 200
    out = h.wfile.getvalue().decode()
    assert_canonical_page(out)
    assert '<script type="module" src="/assets/wifi/js/main.js">' in out


def test_get_state_returns_json(monkeypatch):
    monkeypatch.setattr(
        wifi, "gather_state",
        lambda: {"adapterPresent": True, "radioOn": False, "hasEthernet": False,
                 "lockoutRisk": "high", "current": None, "saved": []},
    )
    h, cap = _make_request("/state")
    h.do_GET()
    assert cap["status"] == 200
    assert json.loads(h.wfile.getvalue().decode())["lockoutRisk"] == "high"


def test_get_state_backend_failure_returns_one_502(monkeypatch):
    def fail_state():
        raise RuntimeError("state unavailable")

    monkeypatch.setattr(wifi, "gather_state", fail_state)
    h, captured = _make_request("/state")

    h.do_GET()

    assert captured["responses"] == [502]
    assert json.loads(h.wfile.getvalue()) == {"error": "state unavailable"}


@pytest.mark.parametrize(
    "failure_point",
    ["send_response", "header_flush", "body_write"],
)
def test_get_state_response_disconnect_does_not_attempt_secondary_502(
    monkeypatch,
    caplog,
    failure_point,
):
    calls = []
    monkeypatch.setattr(
        wifi,
        "gather_state",
        lambda: calls.append("state") or {"ok": True},
    )
    caplog.set_level(logging.ERROR, logger=wifi_setup.logger.name)
    h, captured = _make_request("/state")
    response_attempts = captured["responses"]
    if failure_point == "send_response":
        response_attempts = []

        def fail_response(status, *args, **kwargs):
            response_attempts.append(int(status))
            raise BrokenPipeError("client disconnected before response headers")

        h.send_response = fail_response
        h.send_response_only = fail_response
    elif failure_point == "header_flush":
        def fail_end_headers():
            raise BrokenPipeError("client disconnected during header flush")

        h.end_headers = fail_end_headers
    else:
        h.wfile = _FailingWriter()

    with pytest.raises(BrokenPipeError):
        h.do_GET()

    assert calls == ["state"]
    assert response_attempts == [200]
    assert not event_records(caplog, "wifi.state_failed")


def test_post_unknown_route_404s():
    h, cap = _make_request("/nope", body=b"{}")
    h.do_POST()
    assert cap["status"] == int(http.HTTPStatus.NOT_FOUND)


def test_post_scan_runs_with_valid_csrf(monkeypatch):
    token = "t" * 64
    monkeypatch.setattr(
        wifi, "scan_networks_report",
        lambda: {"networks": [], "scan": {"ok": True, "degraded": False}},
    )
    h, cap = _make_request("/scan", body=b"{}", cookies="jts_csrf=" + token,
                           csrf_header=token)
    h.do_POST()
    assert cap["status"] == 200
    assert json.loads(h.wfile.getvalue().decode())["scan"]["ok"] is True


def test_post_scan_preserves_body_agnostic_policy_for_invalid_json(monkeypatch):
    calls = []
    monkeypatch.setattr(
        wifi,
        "scan_networks_report",
        lambda: calls.append("scan") or {
            "networks": [],
            "scan": {"ok": True, "degraded": False},
        },
    )
    h, captured = _valid_post("/scan", b"{")

    h.do_POST()

    assert captured["status"] == 200
    assert calls == ["scan"]


@pytest.mark.parametrize(("mode", "ok"), [("new", True), ("new", False),
                                            ("saved", True), ("saved", False)])
def test_post_connect_emits_one_redacted_action_event(
    monkeypatch,
    caplog,
    mode,
    ok,
):
    psk = "connect-action-secret"
    backend_message = "backend response detail must not be logged"
    caplog.set_level(logging.INFO, logger=wifi_setup.logger.name)

    if mode == "new":
        ssid = "Home\nGuest"
        body = json.dumps(
            {"ssid": ssid, "password": psk, "hidden": True},
        ).encode()

        def fake_connect_new(got_ssid, got_password, *, hidden=False):
            assert (got_ssid, got_password, hidden) == (ssid, psk, True)
            return ok, backend_message

        monkeypatch.setattr(wifi, "connect_new", fake_connect_new)
    else:
        profile = "Saved Home"
        body = json.dumps({"name": profile}).encode()

        def fake_connect_saved(got_profile):
            assert got_profile == profile
            return ok, backend_message

        monkeypatch.setattr(wifi, "connect_saved", fake_connect_saved)

    h, captured = _valid_post("/connect", body)
    h.do_POST()

    assert captured["status"] == (200 if ok else 502)
    assert json.loads(h.wfile.getvalue())["message"] == backend_message
    records = event_records(caplog, "wifi.connect")
    assert len(records) == 1
    record = records[0]
    assert record.levelno == (logging.INFO if ok else logging.WARNING)
    fields = event_fields(caplog, "wifi.connect")
    if mode == "new":
        assert fields == {
            "mode": "new", "ssid": "Home\nGuest",
            "ok": str(ok).lower(), "client": "127.0.0.1",
        }
    else:
        assert fields == {
            "mode": "saved", "profile": "Saved Home",
            "ok": str(ok).lower(), "client": "127.0.0.1",
        }
    assert record.getMessage().splitlines() == [record.getMessage()]
    assert not leaked_lines(caplog, psk)
    assert not leaked_lines(caplog, backend_message)


@pytest.mark.parametrize(
    "bad_password",
    [
        "line\nbreak", "carriage\rreturn", "both\r\ncombined", "nul\0byte",
        12345678, 0, 1.5, True, False, [], {}, ["password"], {"password": "secret"},
    ],
)
def test_post_connect_rejects_invalid_password_before_nmcli(
    monkeypatch, bad_password,
):
    calls = []
    monkeypatch.setattr(wifi, "_run_nmcli", lambda *a, **k: calls.append((a, k)))

    body = json.dumps({"ssid": "HomeNet", "password": bad_password}).encode()
    h, captured = _valid_post("/connect", body)
    h.do_POST()

    assert captured["status"] == 400
    assert json.loads(h.wfile.getvalue())["ok"] is False
    assert calls == []


@pytest.mark.parametrize("ok", [True, False])
def test_post_forget_emits_one_action_event(monkeypatch, caplog, ok):
    backend_message = "forget backend response detail"
    monkeypatch.setattr(
        wifi,
        "forget",
        lambda name: (ok, backend_message),
    )
    caplog.set_level(logging.INFO, logger=wifi_setup.logger.name)

    h, captured = _valid_post("/forget", b'{"name":"Guest profile"}')
    h.do_POST()

    assert captured["status"] == (200 if ok else 502)
    records = event_records(caplog, "wifi.forget")
    assert len(records) == 1
    assert event_fields(caplog, "wifi.forget") == {
        "profile": "Guest profile", "ok": str(ok).lower(), "client": "127.0.0.1",
    }
    assert records[0].levelno == (logging.INFO if ok else logging.WARNING)
    assert not leaked_lines(caplog, backend_message)


@pytest.mark.parametrize(("enabled", "ok"), [(True, True), (False, False)])
def test_post_radio_emits_one_action_event(
    monkeypatch,
    caplog,
    enabled,
    ok,
):
    backend_message = "radio backend response detail"
    calls = []

    def fake_set_radio(on):
        calls.append(on)
        return ok, backend_message

    monkeypatch.setattr(wifi, "set_radio", fake_set_radio)
    caplog.set_level(logging.INFO, logger=wifi_setup.logger.name)
    body = json.dumps({"on": enabled}).encode()

    h, captured = _valid_post("/radio", body)
    h.do_POST()

    assert captured["status"] == (200 if ok else 502)
    assert calls == [enabled]
    records = event_records(caplog, "wifi.radio")
    assert len(records) == 1
    assert event_fields(caplog, "wifi.radio") == {
        "enabled": str(enabled).lower(), "ok": str(ok).lower(), "client": "127.0.0.1",
    }
    assert records[0].levelno == (logging.INFO if ok else logging.WARNING)
    assert not leaked_lines(caplog, backend_message)


@pytest.mark.parametrize(
    "error",
    [
        RuntimeError("password psk-shaped-runtime-detail"),
        ConnectionResetError("password psk-shaped-reset-detail"),
    ],
)
def test_post_action_backend_exception_is_structured_and_generic(
    monkeypatch,
    caplog,
    error,
):
    private_message = str(error)

    def fail_connect(_name):
        raise error

    monkeypatch.setattr(wifi, "connect_saved", fail_connect)
    caplog.set_level(logging.ERROR, logger=wifi_setup.logger.name)

    h, captured = _valid_post("/connect", b'{"name":"Saved Home"}')
    h.do_POST()

    assert captured["status"] == 502
    assert json.loads(h.wfile.getvalue()) == {
        "ok": False,
        "message": "Wi-Fi action failed",
    }
    records = event_records(caplog, "wifi.post_dispatch_failed")
    assert len(records) == 1
    assert event_fields(caplog, "wifi.post_dispatch_failed") == {
        "action": "connect", "error": type(error).__name__,
        "ok": "false", "client": "127.0.0.1",
    }
    assert records[0].exc_info is None
    assert not event_records(caplog, "wifi.connect")
    assert captured["responses"] == [502]
    assert not leaked_lines(caplog, private_message)
    assert all(r.exc_info is None for r in caplog.records)
    assert private_message not in h.wfile.getvalue().decode()


@pytest.mark.parametrize(
    ("body", "content_length", "read_fails", "expected_reads"),
    [
        (b"", 0, False, []),
        (b"{", 1, False, [1]),
        (b"\xff", 1, False, [1]),
        (b"{}", 2, False, [2]),
        (b"{}", 3, False, [3]),
        (b"[]", 2, False, [2]),
        (b"null", 4, False, [4]),
        (b'{"on":"false"}', 14, False, [14]),
        (b'{"on":true}', -1, False, []),
        (b'{"on":true}', 100_001, False, []),
        (b'{"on":true}', "not-a-number", False, []),
        (b'{"on":true}', 11, True, [11]),
    ],
)
def test_post_radio_rejects_invalid_bodies_without_mutation(
    monkeypatch,
    body,
    content_length,
    read_fails,
    expected_reads,
):
    calls = []
    monkeypatch.setattr(wifi, "set_radio", lambda on: calls.append(on))
    h, captured = _valid_post("/radio", body)
    h.headers.replace_header("Content-Length", str(content_length))
    reader = _TrackingReader(body, fail=read_fails)
    h.rfile = reader

    h.do_POST()

    assert captured["status"] == 400
    assert json.loads(h.wfile.getvalue()) == {
        "ok": False,
        "message": "on must be a boolean",
    }
    assert calls == []
    assert reader.read_calls == expected_reads


@pytest.mark.parametrize(
    ("path", "body", "event"),
    [
        ("/connect", b'{"name":"Saved Home"}', "wifi.connect"),
        ("/forget", b'{"name":"Guest profile"}', "wifi.forget"),
        ("/radio", b'{"on":true}', "wifi.radio"),
    ],
)
@pytest.mark.parametrize(
    "failure_point",
    ["send_response", "header_flush", "body_write"],
)
def test_post_response_disconnect_keeps_single_primary_action_event(
    monkeypatch,
    caplog,
    path,
    body,
    event,
    failure_point,
):
    backend_calls = []
    monkeypatch.setattr(
        wifi,
        "connect_saved",
        lambda name: (backend_calls.append(("connect", name)) or (True, "ok")),
    )
    monkeypatch.setattr(
        wifi,
        "forget",
        lambda name: (backend_calls.append(("forget", name)) or (True, "ok")),
    )
    monkeypatch.setattr(
        wifi,
        "set_radio",
        lambda enabled: (
            backend_calls.append(("radio", enabled)) or (True, "ok")
        ),
    )
    caplog.set_level(logging.INFO, logger=wifi_setup.logger.name)
    h, captured = _valid_post(path, body)
    response_attempts = captured["responses"]
    if failure_point == "send_response":
        response_attempts = []

        def fail_response(status, *args, **kwargs):
            response_attempts.append(int(status))
            raise BrokenPipeError("client disconnected before response headers")

        h.send_response = fail_response
        h.send_response_only = fail_response
    elif failure_point == "header_flush":
        def fail_end_headers():
            raise BrokenPipeError("client disconnected during header flush")

        h.end_headers = fail_end_headers
    else:
        h.wfile = _FailingWriter()

    with pytest.raises(BrokenPipeError):
        h.do_POST()

    assert len(backend_calls) == 1
    assert response_attempts == [200]
    assert len(event_records(caplog, event)) == 1
    assert not event_records(caplog, "wifi.post_dispatch_failed")


def test_post_route_that_already_answered_cannot_write_a_second_body(monkeypatch):
    """The write-once commit guard: a route body that answers twice is
    refused, and the dispatcher's 502 fallback does not append to a response
    that is already on the wire."""
    def answer_twice(handler):
        handler._send_json({"ok": True, "message": "first"})
        handler._send_json({"ok": False, "message": "second"}, status=502)

    monkeypatch.setitem(wifi_setup._POST_ROUTES, "/scan", answer_twice)
    h, captured = _valid_post("/scan", b"{}")

    with pytest.raises(RuntimeError, match="already committed"):
        h.do_POST()

    assert captured["responses"] == [200]
    assert json.loads(h.wfile.getvalue())["message"] == "first"


def test_post_response_commit_guard_resets_for_keepalive(monkeypatch, caplog):
    backend_calls = []

    def fake_set_radio(enabled):
        backend_calls.append(enabled)
        return True, "ok"

    monkeypatch.setattr(wifi, "set_radio", fake_set_radio)
    caplog.set_level(logging.INFO, logger=wifi_setup.logger.name)
    h, captured = _valid_post("/radio", b'{"on":true}')

    h.do_POST()
    second_body = b'{"on":false}'
    h.headers.replace_header("Content-Length", str(len(second_body)))
    h.rfile = BytesIO(second_body)
    h.wfile = BytesIO()
    h.do_POST()

    assert backend_calls == [True, False]
    assert captured["responses"] == [200, 200]
    assert len(event_records(caplog, "wifi.radio")) == 2
    assert not event_records(caplog, "wifi.post_dispatch_failed")


def test_post_unknown_route_precedes_csrf_and_body_read(monkeypatch):
    def fail_guard(_handler):
        raise AssertionError("unknown routes must not reach CSRF")

    monkeypatch.setattr(_common, "guard_mutating_request", fail_guard)
    h, captured = _make_request("/unknown", body=b'{"on":true}')
    reader = _TrackingReader(b'{"on":true}', fail=True)
    h.rfile = reader

    h.do_POST()

    assert captured["status"] == int(http.HTTPStatus.NOT_FOUND)
    assert reader.read_calls == []


def test_post_csrf_rejection_precedes_body_read():
    h, captured = _make_request("/radio", body=b'{"on":true}')
    reader = _TrackingReader(b'{"on":true}', fail=True)
    h.rfile = reader

    h.do_POST()

    assert captured["status"] == int(http.HTTPStatus.FORBIDDEN)
    assert reader.read_calls == []


def test_post_connect_event_preserves_json_field_semantics(
    monkeypatch,
    caplog,
):
    monkeypatch.setenv("JASPER_LOG_JSON", "1")
    monkeypatch.setattr(
        wifi,
        "connect_saved",
        lambda name: (True, "connected"),
    )
    caplog.set_level(logging.INFO, logger=wifi_setup.logger.name)

    h, captured = _valid_post("/connect", b'{"name":"Saved Home"}')
    h.do_POST()

    assert captured["status"] == 200
    # JASPER_LOG_JSON output is a JSON object, not logfmt -- the shared
    # tests/_log_events parser only reads logfmt, so this one test (pinning
    # the JSON sink itself) parses its own record rather than reusing it.
    records = [
        r for r in caplog.records
        if r.getMessage().startswith('{"event": "wifi.connect"')
    ]
    assert len(records) == 1
    payload = json.loads(records[0].getMessage())
    assert payload == {
        "event": "wifi.connect",
        "mode": "saved",
        "profile": "Saved Home",
        "ok": True,
        "client": "127.0.0.1",
    }


_NODE = shutil.which("node")
_WIFI_MAIN_JS = (
    Path(__file__).resolve().parent.parent
    / "deploy" / "assets" / "wifi" / "js" / "main.js"
)
_HARNESS = Path("tests/js/wifi_render_harness.mjs")


def test_landing_html_uses_csrf_meta_and_drops_legacy_switch_markup():
    html = wifi_setup._landing_html("csrf-token").decode("utf-8")

    # CSRF token still rides in the page meta tag (the module reads it).
    assert 'meta name="jts-csrf" content="csrf-token"' in html
    # The legacy clickable-div switch and inline-onclick/jsArg anti-patterns
    # must stay out of the server-rendered shell.
    for anti in (
        'class="switch"', "function jsArg", 'onclick="toggleRadio',
        "openConnect('", "submitForget('",
    ):
        assert anti not in html


def test_landing_html_delegates_to_the_real_wifi_module():
    html = wifi_setup._landing_html().decode("utf-8")
    assert '<script type="module" src="/assets/wifi/js/main.js">' in html
    assert _WIFI_MAIN_JS.is_file(), f"missing {_WIFI_MAIN_JS}"


@pytest.mark.skipif(_NODE is None, reason="node not on PATH")
def test_wifi_module_renders_its_states_with_the_expected_dom_structure():
    proc = subprocess.run(
        [_NODE, str(_HARNESS), str(_WIFI_MAIN_JS)],
        capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 0, f"wifi render harness errored:\n{proc.stderr}"
    assert json.loads(proc.stdout.strip().splitlines()[-1]) == {"ok": True}
