# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import functools
import http
import json
from email.message import Message
from io import BytesIO

import pytest

from jasper.control import service_restart
from jasper.control.service_restart import RestartOutcome
from jasper.platform import http_json
from jasper.platform.env_file import read_env_file
from jasper.web import _common, chrome, speaker_setup, spotify_setup


class _FakeHandler:
    def __init__(self, cookies: str = "") -> None:
        self.headers = Message()
        if cookies:
            self.headers["Cookie"] = cookies
        self._status: int | None = None
        self._headers: list[tuple[str, str]] = []
        self.wfile = BytesIO()
        self._ended = False

    def send_response(self, status: int) -> None:
        assert self._status is None, "double send_response"
        self._status = status

    def send_header(self, name: str, value: str) -> None:
        assert self._status is not None, "header before status"
        assert not self._ended, "header after end_headers"
        self._headers.append((name, value))

    def end_headers(self) -> None:
        assert self._status is not None
        self._ended = True

    def header_values(self, name: str) -> list[str]:
        return [v for n, v in self._headers if n.lower() == name.lower()]

    def set_cookies(self) -> list[str]:
        return self.header_values("Set-Cookie")


def _json_request(
    body: bytes = b"",
    *,
    content_length: str | None = None,
) -> _FakeHandler:
    handler = _FakeHandler()
    if content_length is not None:
        handler.headers["Content-Length"] = content_length
    handler.rfile = BytesIO(body)
    return handler


@pytest.mark.parametrize(
    ("body", "content_length", "expected"),
    (
        (b"", None, {}),
        (b"", "0", {}),
        (b'{"enabled":false,"count":2}', "27", {"enabled": False, "count": 2}),
    ),
)
def test_read_json_object_accepts_empty_or_valid_object(
    body: bytes,
    content_length: str | None,
    expected: dict,
):
    assert http_json.read_json_object(
        _json_request(body, content_length=content_length),
        max_bytes=64,
    ) == expected


@pytest.mark.parametrize(
    ("body", "content_length", "code"),
    (
        (b"{}", "lots", "invalid_content_length"),
        (b"{}", "-1", "negative_content_length"),
        (b"{}", "65", "body_too_large"),
        (b"{}", "3", "incomplete_body"),
        (b"\xff", "1", "invalid_utf8"),
        (b"{", "1", "invalid_json"),
        (b"[]", "2", "non_object"),
        (b"null", "4", "non_object"),
        (b'"text"', "6", "non_object"),
        (b"1", "1", "non_object"),
        (b"true", "4", "non_object"),
    ),
)
def test_read_json_object_rejects_invalid_body_with_structured_error(
    body: bytes,
    content_length: str,
    code: str,
):
    with pytest.raises(http_json.JsonBodyError) as exc_info:
        http_json.read_json_object(
            _json_request(body, content_length=content_length),
            max_bytes=64,
        )
    assert exc_info.value.code == code


def test_read_json_object_rejects_oversize_before_reading():
    class Unreadable:
        def read(self, _length: int) -> bytes:
            raise AssertionError("oversized body must be rejected before read")

    handler = _json_request(content_length="65")
    handler.rfile = Unreadable()
    with pytest.raises(http_json.JsonBodyError) as exc_info:
        http_json.read_json_object(handler, max_bytes=64)
    assert exc_info.value.code == "body_too_large"


def test_read_json_object_leaves_stream_oserror_distinct():
    class BrokenReader:
        def read(self, _length: int) -> bytes:
            raise OSError("socket reset")

    handler = _json_request(content_length="1")
    handler.rfile = BrokenReader()
    with pytest.raises(OSError, match="socket reset"):
        http_json.read_json_object(handler, max_bytes=64)


@pytest.mark.parametrize("failure", [ValueError(), RecursionError()])
def test_read_json_object_maps_decoder_failure(monkeypatch, failure):
    def fail_decode(_text: str):
        raise failure

    monkeypatch.setattr(http_json.json, "loads", fail_decode)
    with pytest.raises(http_json.JsonBodyError) as exc_info:
        http_json.read_json_object(
            _json_request(b"{}", content_length="2"),
            max_bytes=64,
        )
    assert exc_info.value.code == "invalid_json"
    parsed, error = _common.read_json_body(
        _json_request(b"{}", content_length="2"), max_bytes=64,
    )
    assert parsed is None and error


def test_read_json_object_requires_positive_cap():
    with pytest.raises(ValueError, match="max_bytes must be positive"):
        http_json.read_json_object(_json_request(), max_bytes=0)


def test_read_request_cookies_handles_no_header():
    h = _FakeHandler()
    assert _common._read_request_cookies(h) == {}


def test_read_request_cookies_parses_one():
    h = _FakeHandler(cookies="jts_flash=hello")
    assert _common._read_request_cookies(h) == {"jts_flash": "hello"}


def test_read_request_cookies_parses_multiple_with_whitespace():
    h = _FakeHandler(cookies="jts_flash=hi; jts_csrf=abc")
    parsed = _common._read_request_cookies(h)
    assert parsed["jts_flash"] == "hi"
    assert parsed["jts_csrf"] == "abc"


def test_read_request_cookies_skips_malformed_entry():
    # Cookie editors leave empty entries behind.
    h = _FakeHandler(cookies="; jts_flash=x;;")
    assert _common._read_request_cookies(h) == {"jts_flash": "x"}


def test_read_flash_returns_empty_when_unset():
    h = _FakeHandler()
    assert _common.read_flash(h) == ""


def test_read_flash_urldecodes_value():
    encoded = "ok%3ASaved.%20Voice%20daemon%20restarting."
    h = _FakeHandler(cookies=f"jts_flash={encoded}")
    assert _common.read_flash(h) == "ok:Saved. Voice daemon restarting."


def test_read_flash_tolerates_malformed_encoding():
    # A cut %-escape.
    h = _FakeHandler(cookies="jts_flash=bad%E0")
    out = _common.read_flash(h)
    assert isinstance(out, str)


def test_send_see_other_sets_flash_cookie_with_correct_shape():
    h = _FakeHandler()
    _common.send_see_other(h, "./", flash="Saved.")
    assert h._status == http.HTTPStatus.SEE_OTHER
    locations = h.header_values("Location")
    assert locations == ["./"]
    cookies = h.set_cookies()
    assert len(cookies) == 1
    cookie = cookies[0]
    assert cookie.startswith("jts_flash=ok%3ASaved.")
    assert "Path=/" in cookie
    assert "Max-Age=15" in cookie
    assert "HttpOnly" in cookie
    assert "SameSite=Strict" in cookie


def test_send_see_other_omits_set_cookie_when_no_flash():
    h = _FakeHandler()
    _common.send_see_other(h, "./")
    assert h.set_cookies() == []


def test_send_see_other_emits_cache_control_no_store():
    # A cached 303 could show an old state on back-navigation.
    h = _FakeHandler()
    _common.send_see_other(h, "./", flash="ok")
    assert h.header_values("Cache-Control") == ["no-store"]


def test_send_see_other_urlencodes_special_characters_in_flash():
    h = _FakeHandler()
    _common.send_see_other(h, "./", flash="Saved 100%; ready.")
    cookie = h.set_cookies()[0]
    # `;` separates cookies.
    assert "Saved%20100%25%3B%20ready." in cookie


def test_send_rejected_form_rerenders_at_422_with_token_and_message():
    token = "t" * 43
    h = _FakeHandler(cookies=f"jts_csrf={token}")
    seen: dict[str, str] = {}

    def render(*, csrf_token: str, status_msg: str) -> bytes:
        seen.update(csrf_token=csrf_token, status_msg=status_msg)
        return b"<form>typed</form>"

    _common.send_rejected_form(h, render, flash="Enter a location first.")
    assert h._status == http.HTTPStatus.UNPROCESSABLE_ENTITY
    assert h.header_values("Location") == []
    assert h.wfile.getvalue() == b"<form>typed</form>"
    assert seen == {
        "csrf_token": token,
        "status_msg": "danger:Enter a location first.",
    }


def _raise(exc: Exception):
    raise exc


@pytest.mark.parametrize(("route", "status", "body"), [
    (lambda h: {"ok": True}, 200, {"ok": True}),
    (lambda h: ({"ok": False}, 502), 502, {"ok": False}),
    (lambda h: _raise(_common.Refused("no")), 400, {"error": "no"}),
    (lambda h: _raise(_common.Refused("busy", 409, "busy")), 409,
     {"error": "busy", "code": "busy"}),
])
def test_a_json_route_answers_with_what_it_returns(route, status, body):
    h = _FakeHandler()
    _common._answer(h, route)
    assert h._status == status
    assert json.loads(h.wfile.getvalue()) == body


def test_a_refused_form_route_answers_a_banner_or_the_page_again():
    page = lambda **_kwargs: b"<form>typed</form>"
    for render, status in ((None, 303), (page, 422)):
        h = _FakeHandler()
        _common._answer(h, _common.flash_refusals(
            lambda _h: _raise(_common.Refused("no", to="/x", render=render))
        ))
        assert h._status == status
        assert h.header_values("Location") == (["/x"] if render is None else [])


def test_a_failed_save_never_quotes_a_secret(tmp_path):
    key = "sk-proj-" + "a" * 40
    with pytest.raises(_common.Refused) as refused:
        with _common.saving():
            raise OSError(f"cannot write {key} " + "x" * 9000)
    assert key not in refused.value.message
    assert len(refused.value.message) < 300


def test_an_env_edit_keeps_what_another_writer_added(tmp_path):
    path = tmp_path / "half.env"
    path.write_text("MINE=old\nGONE=1\nTHEIRS=2\n")
    before = {"MINE": "old", "GONE": "1", "OTHER_FILE": "3"}
    edit = functools.partial(_common.save_env_edit, str(path), before, mode=0o640, owner="t")

    edit({"MINE": "new", "OTHER_FILE": "3"})
    assert read_env_file(str(path)) == {"MINE": "new", "THEIRS": "2"}
    # One edited view covers two files, so each call takes only its own keys.
    edit({"MINE": "new", "OTHER_FILE": "3"}, belongs=lambda key: key == "OTHER_FILE")
    assert read_env_file(str(path)) == {"OTHER_FILE": "3"}
    edit({}, belongs=lambda key: key == "OTHER_FILE")
    assert not path.exists()


def test_an_env_edit_repairs_a_file_that_reads_as_empty(tmp_path):
    path = tmp_path / "damaged.env"
    path.write_bytes(b"THEIRS=a\xff\n")
    before = read_env_file(str(path))
    assert before == {}
    _common.save_env_edit(str(path), before, {"MINE": "new"}, mode=0o640, owner="t")
    assert read_env_file(str(path)) == {"THEIRS": "a\ufffd", "MINE": "new"}


def test_begin_request_mints_csrf_when_cookie_absent():
    h = _FakeHandler()
    ctx = _common.begin_request(h)
    assert _common._is_valid_token(ctx["csrf_token"])
    assert ctx["_csrf_mint"] is True


def test_begin_request_reuses_valid_existing_csrf_cookie():
    existing = "abc-DEF_123" + "x" * 24  # 35 characters, all valid
    h = _FakeHandler(cookies=f"jts_csrf={existing}")
    ctx = _common.begin_request(h)
    assert ctx["csrf_token"] == existing
    assert ctx["_csrf_mint"] is False


def test_begin_request_replaces_invalid_existing_csrf_cookie():
    h = _FakeHandler(cookies="jts_csrf=abc")
    ctx = _common.begin_request(h)
    assert ctx["csrf_token"] != "abc"
    assert ctx["_csrf_mint"] is True


def test_begin_request_loads_flash_into_context():
    h = _FakeHandler(cookies="jts_flash=Saved.")
    ctx = _common.begin_request(h)
    assert ctx["flash"] == "Saved."
    assert ctx["_flash_set"] is True


def test_guard_mutating_request_returns_true_for_matching_pair():
    token = "a" * 64
    h = _FakeHandler(cookies=f"jts_csrf={token}")
    assert _common.guard_mutating_request(h, {_common.CSRF_FORM_FIELD: token}) is True


def test_guard_mutating_request_returns_false_for_mismatch():
    token_a = "a" * 64
    token_b = "b" * 64
    h = _FakeHandler(cookies=f"jts_csrf={token_a}")
    assert _common.guard_mutating_request(h, {_common.CSRF_FORM_FIELD: token_b}) is False


def test_guard_mutating_request_returns_false_when_cookie_missing():
    h = _FakeHandler()
    assert _common.guard_mutating_request(h, {_common.CSRF_FORM_FIELD: "a" * 64}) is False


def test_guard_mutating_request_returns_false_when_form_field_missing():
    token = "a" * 64
    h = _FakeHandler(cookies=f"jts_csrf={token}")
    assert _common.guard_mutating_request(h, {}) is False


def test_guard_mutating_request_returns_false_when_both_invalid():
    # Equal strings, but too short to be a token.
    h = _FakeHandler(cookies="jts_csrf=abc")
    assert _common.guard_mutating_request(h, {_common.CSRF_FORM_FIELD: "abc"}) is False


def test_guard_mutating_request_accepts_token_via_x_csrf_token_header():
    """For a fetch POST with no form body."""
    token = "z" * 64
    h = _FakeHandler(cookies=f"jts_csrf={token}")
    h.headers["X-CSRF-Token"] = token
    assert _common.guard_mutating_request(h) is True
    assert _common.guard_mutating_request(h, {}) is True


def test_guard_mutating_request_rejects_mismatched_header_token():
    cookie_token = "a" * 64
    bad_header_token = "b" * 64
    h = _FakeHandler(cookies=f"jts_csrf={cookie_token}")
    h.headers["X-CSRF-Token"] = bad_header_token
    assert _common.guard_mutating_request(h) is False


def test_csrf_meta_html_escapes_token():
    out = _common.csrf_meta_html('"><script>x</script>')
    assert "<script>" not in out
    assert "&quot;" in out


def test_csrf_field_html_escapes_token_value():
    # secrets.token_urlsafe never makes such a value, but a poisoned cookie can.
    bad = 'x" onclick="alert(1)'
    out = _common.csrf_field_html(bad)
    assert "&quot;" in out
    assert "alert(1)" in out
    assert '" onclick="' not in out


def test_reject_csrf_sends_403():
    h = _FakeHandler()
    _common.reject_csrf(h)
    assert h._status == http.HTTPStatus.FORBIDDEN
    assert h.header_values("Cache-Control") == ["no-store"]


def test_send_html_response_emits_no_store():
    h = _FakeHandler()
    _common.begin_request(h)
    _common.send_html_response(h, b"<html></html>")
    assert h.header_values("Cache-Control") == ["no-store"]


def test_send_html_response_sets_csrf_cookie_on_first_render():
    h = _FakeHandler()
    _common.begin_request(h)
    _common.send_html_response(h, b"x")
    cookies = h.set_cookies()
    assert len(cookies) == 1
    assert cookies[0].startswith("jts_csrf=")
    assert "SameSite=Strict" in cookies[0]
    assert "Max-Age=2592000" in cookies[0]  # 30 days


def test_send_html_response_does_not_resend_csrf_on_subsequent_render():
    token = "a" * 64
    h = _FakeHandler(cookies=f"jts_csrf={token}")
    _common.begin_request(h)
    _common.send_html_response(h, b"x")
    assert h.set_cookies() == []


def test_send_html_response_clears_flash_cookie_when_one_was_read():
    h = _FakeHandler(cookies="jts_flash=Saved.")
    _common.begin_request(h)
    _common.send_html_response(h, b"x")
    cookies = h.set_cookies()
    clear_cookies = [c for c in cookies if c.startswith("jts_flash=")]
    assert len(clear_cookies) == 1
    assert "Max-Age=0" in clear_cookies[0]


def test_send_html_response_works_without_begin_request_context():
    h = _FakeHandler()
    _common.send_html_response(h, b"x", status=200)
    assert h._status == 200
    assert h.header_values("Cache-Control") == ["no-store"]
    assert h.set_cookies() == []


def test_send_json_response_preserves_default_serialization_and_headers():
    h = _FakeHandler()

    http_json.send_json_response(h, {"label": "café"}, status=http.HTTPStatus.CREATED)

    body = b'{"label": "caf\\u00e9"}'
    assert h._status == http.HTTPStatus.CREATED
    assert h.header_values("Content-Type") == ["application/json"]
    assert h.header_values("Content-Length") == [str(len(body))]
    assert h.header_values("Cache-Control") == ["no-store"]
    assert h.wfile.getvalue() == body


def test_send_json_response_serialization_failure_emits_nothing():
    h = _FakeHandler()

    with pytest.raises(TypeError):
        http_json.send_json_response(h, {"unsupported": object()})

    assert h._status is None
    assert h._headers == []
    assert h.wfile.getvalue() == b""


def test_restart_systemd_units_routes_through_broker_no_block(monkeypatch):
    calls = []

    def fake_manage(*units, **kwargs):
        calls.append((units, kwargs))
        return {"ok": True}

    monkeypatch.setattr(service_restart, "manage_units", fake_manage)

    service_restart.restart_systemd_units(
        "jasper-voice", "jasper-control", "jasper-mux",
    )

    assert len(calls) == 1
    units, kwargs = calls[0]
    assert units == ("jasper-voice", "jasper-control", "jasper-mux")
    assert kwargs["verb"] == "restart"
    assert kwargs["no_block"] is True



@pytest.mark.parametrize("broker_ok,expected", [
    (True, RestartOutcome.RAN),
    (False, RestartOutcome.REFUSED),
])
def test_restart_systemd_units_reports_a_refused_restart(
    monkeypatch, broker_ok, expected,
):
    """A refusal must reach the page, or it says "Saved, restarting" about a restart
    that never happened."""
    monkeypatch.setattr(
        service_restart, "manage_units", lambda *units, **kwargs: {"ok": broker_ok},
    )
    monkeypatch.setattr(service_restart, "read_active_provider", lambda: "openai")
    monkeypatch.setattr(service_restart, "bonded_follower_active", lambda: False)

    assert service_restart.restart_systemd_units("jasper-voice") is expected
    assert service_restart.restart_voice_daemon() == service_restart.RestartResult(expected)



@pytest.mark.parametrize(("provider", "parked", "reason"), [
    ("", False, "provider_unset"), ("", True, "provider_unset"),
    ("openai", True, "bonded_follower"), ("openai", False, None),
])
def test_voice_restart_reports_its_decision(monkeypatch, provider, parked, reason):
    calls = []
    monkeypatch.setattr(service_restart, "read_active_provider", lambda: provider)
    monkeypatch.setattr(service_restart, "bonded_follower_active", lambda: parked)
    monkeypatch.setattr(
        service_restart, "manage_units",
        lambda *units, **kwargs: calls.append((units, kwargs)) or {"ok": True},
    )
    assert service_restart.voice_restart_skip_reason() == reason
    result = service_restart.restart_voice_daemon()
    assert result.reason == reason
    assert result.outcome is (
        RestartOutcome.SKIPPED if reason else RestartOutcome.RAN
    )
    if reason:
        assert calls == []
    else:
        assert len(calls) == 1
        units, options = calls[0]
        assert units == ("jasper-voice.service",)
        assert options["verb"] == "restart" and options["no_block"] is True


@pytest.mark.parametrize("refused", [False, True])
@pytest.mark.parametrize(("provider", "parked", "voice"), [
    ("openai", False, True), ("", False, False), ("openai", True, False),
])
@pytest.mark.parametrize("page", ["spotify", "speaker"])
def test_a_save_restarts_voice_only_where_voice_may_run(
    monkeypatch, page, provider, parked, voice, refused,
):
    sent: list[str] = []

    def manage(*units, **_kwargs):
        sent.extend(units)
        return {"ok": not (refused and "jasper-mux" in units[-1])}

    async def set_alias(_name):
        return None

    monkeypatch.setattr(service_restart, "read_active_provider", lambda: provider)
    monkeypatch.setattr(service_restart, "bonded_follower_active", lambda: parked)
    monkeypatch.setattr(service_restart, "manage_units", manage)
    monkeypatch.setattr(speaker_setup, "manage_units", manage)
    monkeypatch.setattr(speaker_setup, "_write_bluez_main_conf_name", lambda _name: None)
    monkeypatch.setattr(speaker_setup, "_refresh_advert", lambda _name: None)
    monkeypatch.setattr(speaker_setup, "_unit_active", lambda _unit: False)
    monkeypatch.setattr(speaker_setup.bluetooth_adapter, "set_alias", set_alias)
    monkeypatch.setattr(speaker_setup, "kick_source_reconcile", lambda **_kwargs: {"ok": True})

    if page == "spotify":
        landed = spotify_setup._restart_spotify_consumers() is not RestartOutcome.REFUSED
    else:
        landed = speaker_setup._apply_name("Kitchen")

    names = [unit.removesuffix(".service") for unit in sent]
    assert ("jasper-voice" in names) is voice
    assert names[-2:] == ["jasper-control", "jasper-mux"]
    assert landed is not refused


def test_canonical_page_links_shared_stylesheet_with_cache_bust():
    out = chrome.canonical_page("Sound", "<main></main>").decode()
    assert out.startswith("<!doctype html>")
    assert 'rel="stylesheet"' in out
    assert "/assets/app.css?v=" in out
    assert "max-width: 620px" not in out


def test_canonical_page_includes_shared_icon_sprite():
    out = chrome.canonical_page("Sound", "<main></main>").decode()
    assert 'id="icon-sound"' in out
    assert 'id="icon-chevron"' in out


def test_canonical_page_embeds_csrf_meta_only_when_token_given():
    with_token = chrome.canonical_page(
        "S", "<main></main>", csrf_token="abc",
    ).decode()
    assert 'meta name="jts-csrf"' in with_token
    assert 'content="abc"' in with_token

    without = chrome.canonical_page("S", "<main></main>").decode()
    assert "jts-csrf" not in without


def test_canonical_page_escapes_title():
    out = chrome.canonical_page("<script>x</script>", "<main></main>").decode()
    assert "<title><script>" not in out
    assert "&lt;script&gt;" in out


def test_canonical_page_links_page_stylesheet_with_cache_bust():
    out = chrome.canonical_page(
        "S", "<main></main>", page_css_href="/assets/system-status/system.css",
    ).decode()
    assert 'rel="stylesheet" href="/assets/system-status/system.css?v=' in out


def test_canonical_header_renders_app_header_with_back_and_title():
    out = chrome.canonical_header("Speaker name")
    assert 'class="app-header"' in out
    assert '<h1 class="app-header__title">Speaker name</h1>' in out
    assert 'class="icon-button"' in out
    assert 'href="/"' in out
    assert 'aria-label="Home"' in out
    assert '<use href="#icon-back">' in out
    # The empty slot keeps the 3-column grid balanced.
    assert out.count("<span></span>") == 1


def test_canonical_header_escapes_title_and_back_attrs():
    out = chrome.canonical_header(
        "<script>x</script>", back_href='"/evil', back_label='<b>L</b>',
    )
    assert "<script>" not in out
    assert "&lt;script&gt;x&lt;/script&gt;" in out
    assert '"/evil' not in out
    assert "&quot;/evil" in out
    assert "&lt;b&gt;L&lt;/b&gt;" in out


def test_canonical_header_honours_custom_back_target():
    out = chrome.canonical_header("Sound", back_href="/sound/", back_label="Back")
    assert 'href="/sound/"' in out
    assert 'aria-label="Back"' in out


def test_canonical_header_places_right_html_in_right_slot():
    out = chrome.canonical_header(
        "T", right_html='<button class="btn">Edit</button>',
    )
    assert '<button class="btn">Edit</button>' in out
    assert "<span></span>" not in out


def test_safe_back_href_accepts_local_paths_with_query():
    assert chrome.safe_back_href("/assistant/tools/pack/spotify/?q=1") == (
        "/assistant/tools/pack/spotify/?q=1"
    )


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "tools/pack/spotify/",
        "//evil.test/path",
        "https://evil.test/path",
        "/\\evil.test/path",
        "/assistant/tools/\npack",
    ],
)
def test_safe_back_href_rejects_non_local_or_obfuscated_values(raw):
    assert chrome.safe_back_href(raw, default="/fallback/") == "/fallback/"


def test_canonical_banner_blank_renders_nothing():
    assert chrome.canonical_banner("") == ""
    assert chrome.canonical_banner("ok:   ") == ""


@pytest.mark.parametrize(("answer", "tone"), [
    (_common.Flash("No errors, nothing failed."), "ok"),
    (_common.Flash("Saved already.", "info"), "info"),
    (_common.Flash("Linked.", restart=RestartOutcome.RAN), "ok"),
    (_common.Flash("Linked.", restart=RestartOutcome.SKIPPED), "ok"),
    (_common.Flash("Saved.", restart=RestartOutcome.REFUSED), "danger"),
])
def test_banner_shows_the_tone_its_flash_was_sent_with(answer, tone):
    sent = _FakeHandler()
    _common._answer(sent, lambda _handler: answer)
    cookie = sent.set_cookies()[0].split(";", 1)[0]
    flash = _common.begin_request(_FakeHandler(cookies=cookie))["flash"]
    out = chrome.canonical_banner(flash)
    assert f'class="banner banner--{tone}" role="status"' in out
    assert f"{tone}:" not in out


def test_canonical_banner_escapes_message():
    out = chrome.canonical_banner("<script>alert(1)</script>")
    assert "<script>" not in out
    assert "&lt;script&gt;" in out


@pytest.mark.parametrize("value, expected", [
    ("", False),
    ("short", False),
    ("a" * 31, False),
    ("a" * 32, True),  # minimum
    ("a" * 128, True),  # maximum
    ("a" * 129, False),
    ("abc.def", False),  # `.` is not in the alphabet
    ("abc def", False),
    ("a" * 32 + "-_", True),
    ("a" * 32 + "%!", False),
    ("-_" * 16, True),
    ("é" * 32, False),  # isalnum() accepts it, but compare_digest raises
])
def test_is_valid_token_shape(value, expected):
    assert _common._is_valid_token(value) is expected


def test_pair_banner_html_renders_only_when_bonded(monkeypatch):
    import jasper.web._common as common

    monkeypatch.setattr(common, "bonded_follower_active", lambda: False)
    assert common.pair_banner_html() == ""
    monkeypatch.setattr(common, "bonded_follower_active", lambda: True)
    html = common.pair_banner_html()
    assert "stereo pair" in html and "/sound/pair/" in html


def test_local_web_host_prefers_mdns_and_rejects_raw_ips():
    import jasper.web._common as common

    assert common.local_web_host("jts3") == "jts3.local"
    assert common.local_web_host("jts3.local.") == "jts3.local"
    assert common.local_web_host("192.168.1.23") == ""
    assert common.local_web_host("bad/host") == ""


def test_pair_banner_renders_on_each_wizard_page(monkeypatch):
    """These pages are f-strings, so a brace mistake would show in the page text."""
    import jasper.web._common as common

    def render_all():
        out = {}
        import jasper.web.voice_setup as vs
        out["voice"] = vs.index_html({}, "tok")
        import jasper.web.wake_setup as ws
        out["wake"] = ws._index_html({}, "tok")
        return out

    monkeypatch.setattr(common, "bonded_follower_active", lambda: True)
    for name, page in render_all().items():
        body = page.decode() if isinstance(page, bytes) else page
        assert "stereo pair" in body, name
        assert "{pair_banner_html" not in body, name

    monkeypatch.setattr(common, "bonded_follower_active", lambda: False)
    for name, page in render_all().items():
        body = page.decode() if isinstance(page, bytes) else page
        assert "stereo pair" not in body, name


class _FormHandler:
    def __init__(self, body: bytes, content_length: str | None) -> None:
        self.headers = Message()
        if content_length is not None:
            self.headers["Content-Length"] = content_length
        self.rfile = BytesIO(body)


def test_read_form_parses_urlencoded_body():
    body = b"name=jasper&token="
    h = _FormHandler(body, str(len(body)))
    assert _common.read_form(h) == {"name": "jasper", "token": ""}


def test_read_form_returns_empty_on_missing_content_length():
    h = _FormHandler(b"name=x", None)
    assert _common.read_form(h) == {}


def test_read_form_returns_empty_on_non_numeric_content_length():
    h = _FormHandler(b"name=x", "garbage")
    assert _common.read_form(h) == {}


def test_read_form_rejects_oversized_body_without_reading():
    over = str(_common.MAX_FORM_BODY_BYTES + 1)
    h = _FormHandler(b"name=x", over)
    assert _common.read_form(h) == {}
    # The body must stay unread, whatever length it claims.
    assert h.rfile.tell() == 0


def test_read_form_accepts_body_at_the_bound():
    payload = b"k=" + b"v" * (_common.MAX_FORM_BODY_BYTES - 2)
    h = _FormHandler(payload, str(len(payload)))
    parsed = _common.read_form(h)
    assert parsed["k"] == "v" * (_common.MAX_FORM_BODY_BYTES - 2)


def test_close_awaitable_releases_an_unsubmitted_coroutine():
    closed: list[bool] = []

    class _Coro:
        def close(self) -> None:
            closed.append(True)

    _common.close_awaitable(_Coro())
    _common.close_awaitable(object())

    assert closed == [True]
