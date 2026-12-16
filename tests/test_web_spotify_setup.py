# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Tests for the /spotify/ wizard after its migration to the canonical look."""
from __future__ import annotations

from jasper.control.service_restart import RestartResult

import http
import logging
import shutil
import subprocess
import types
import urllib.parse
from email.message import Message
from html.parser import HTMLParser
from io import BytesIO
from unittest import mock

import pytest

from jasper.web import spotify_setup
from jasper.web.oauth_pending import PendingFlows
from jasper.control.service_restart import RestartOutcome
from jasper.web._common import RESTART_CLAUSE

from ._web_test_helpers import assert_canonical_page
from tests._log_events import leaked_lines


@pytest.fixture(autouse=True)
def pending_flows(monkeypatch):
    monkeypatch.setattr(spotify_setup, "_PENDING_FLOWS", PendingFlows())


# ---------------------------------------------------------------------------
# Render-layer tests (call the page builders directly).
# ---------------------------------------------------------------------------

CSRF = "tok-abcdefghijklmnopqrstuvwx"


def test_setup_wizard_is_canonical_document():
    out = spotify_setup._setup_wizard_html(CSRF).decode()
    assert_canonical_page(out)
    assert "/assets/spotify/spotify.css?v=" in out
    # Legacy 620px body wrapper is gone.
    assert "max-width: 620px" not in out


def test_setup_wizard_has_shared_app_header():
    out = spotify_setup._setup_wizard_html(CSRF).decode()
    assert_canonical_page(out)
    assert '<use href="#icon-back">' in out


def test_setup_wizard_embeds_csrf_meta_and_field():
    out = spotify_setup._setup_wizard_html(CSRF).decode()
    assert 'meta name="jts-csrf"' in out
    assert f'content="{CSRF}"' in out
    # The form still carries the hidden csrf_token field.
    assert 'name="csrf_token"' in out


def test_setup_wizard_uses_canonical_field_vocabulary():
    out = spotify_setup._setup_wizard_html(CSRF).decode()
    assert 'class="field"' in out
    assert 'class="form-actions"' in out
    assert 'class="btn btn--primary"' in out
    assert 'action="setup-credentials"' in out


def test_setup_wizard_loads_es_module_not_inline_script():
    out = spotify_setup._setup_wizard_html(CSRF).decode()
    assert '<script type="module" src="/assets/spotify/js/main.js">' in out
    # No inline <script> body and no inline event handlers survive.
    before_module = out.split('<script type="module"')[0]
    assert "addEventListener" not in before_module
    assert "copyRedirect" not in before_module
    assert "onclick=" not in out
    assert "onsubmit=" not in out


def test_setup_wizard_shows_disambiguation_note_as_info_card():
    out = spotify_setup._setup_wizard_html(CSRF).decode()
    assert "advanced-note" in out
    assert 'href="/sources/"' in out
    assert "Spotify Connect already works from the Spotify app" in out
    assert "Heads up" not in out
    assert "wizard is for the <em>advanced</em> case" not in out


def test_management_page_links_to_spotify_tool_pack():
    registry = spotify_setup.Registry(
        accounts=[spotify_setup.Account(name="jasper")],
        default_name="jasper",
    )
    out = spotify_setup._management_html(
        registry,
        "https://example.test/cb?host=jts.local",
        "0123456789abcdef0123456789abcdef",
        "bounce",
        CSRF,
    ).decode()
    assert 'href="/assistant/tools/pack/spotify/"' in out
    assert "Manage Spotify tool prompts" in out


def test_management_page_keeps_spotify_copy_short_on_default_path():
    registry = spotify_setup.Registry(
        accounts=[spotify_setup.Account(name="jasper")],
        default_name="jasper",
    )
    out = spotify_setup._management_html(
        registry,
        "https://example.test/cb?host=jts.local",
        "0123456789abcdef0123456789abcdef",
        "bounce",
        CSRF,
    ).decode()
    assert "Linked accounts let JTS route voice playback" in out
    assert "Open an account to change the default" in out
    assert "cross-referencing the" not in out
    assert "right-click &rarr; Share &rarr; Copy link" not in out


def test_redirect_uri_page_renders_copy_row_without_inline_js():
    out = spotify_setup._redirect_uri_page_html(
        "https://example.test/cb?host=jts.local",
        "0123456789abcdef0123456789abcdef",
        "bounce",
        CSRF,
    ).decode()
    assert_canonical_page(out)
    # Copy button drives the clipboard via data-* + delegated handler.
    assert 'data-copy-target="redirect-uri"' in out
    assert "onclick=" not in out
    # The redirect URI itself is escaped into the readonly input.
    assert "https://example.test/cb?host=jts.local" in out


def test_redirect_uri_page_reset_form_uses_data_confirm():
    out = spotify_setup._redirect_uri_page_html(
        "https://example.test/cb",
        "0123456789abcdef0123456789abcdef",
        "bounce",
        CSRF,
    ).decode()
    assert 'action="reset-credentials"' in out
    assert 'data-confirm="' in out
    assert 'data-confirm-danger="1"' in out
    assert "jtsConfirmSubmit" not in out


def test_manual_prewarn_page_is_canonical():
    out = spotify_setup._manual_prewarn_page_html(
        "https://accounts.spotify.com/authorize?x=1",
        "brittany",
        CSRF,
    ).decode()
    assert_canonical_page(out)
    assert "prewarn" in out
    assert 'name="csrf_token"' in out
    assert "https://accounts.spotify.com/authorize?x=1" in out


def test_mode_picker_carries_no_inline_script():
    out = spotify_setup._mode_picker_html(selected="manual")
    assert "mode-picker" in out
    assert "<script" not in out
    assert 'value="manual"' in out


def test_blank_flash_renders_no_banner():
    out = spotify_setup._setup_wizard_html(CSRF, status_msg="").decode()
    assert 'class="banner' not in out


def test_error_flash_renders_danger_banner():
    out = spotify_setup._setup_wizard_html(
        CSRF, status_msg="Auth exchange failed: nope",
    ).decode()
    assert "banner--danger" in out


# ---------------------------------------------------------------------------
# Account-card render tests (token-health + escaping + confirm).
# ---------------------------------------------------------------------------

def _account(name="brittany", playlists=None):
    return types.SimpleNamespace(name=name, playlists=playlists or {})


def test_account_card_uses_canonical_classes_and_data_confirm():
    out = spotify_setup._account_card_html(
        _account(), is_default=True, is_open=True, status=None, csrf_token=CSRF,
    )
    assert "<details" in out and 'class="account"' in out
    assert 'class="btn btn--default"' in out
    assert 'class="btn btn--danger"' in out
    # Remove is guarded by the shared dialog via data-confirm, not inline JS.
    assert 'data-confirm="' in out
    assert "onsubmit=" not in out
    # The default account gets a tone-themed badge.
    assert "badge" in out


def test_account_card_escapes_untrusted_name_in_confirm():
    out = spotify_setup._account_card_html(
        _account(name="ab<c"), is_default=False, is_open=False,
        status=None, csrf_token=CSRF,
    )
    # The raw "<" must not appear unescaped inside the data-confirm attribute.
    assert "Remove ab<c?" not in out
    assert "ab&lt;c" in out


def test_playlist_section_add_form_has_no_inline_js():
    out = spotify_setup._account_playlists_section_html(
        _account(playlists={"spotify:playlist:1": "My Mix"}), csrf_token=CSRF,
    )
    assert 'class="pl-add"' in out
    assert 'class="btn btn--primary pl-submit"' in out
    assert "onsubmit=" not in out
    assert "onclick=" not in out
    # Remove-playlist form is dialog-guarded with the escaped name.
    assert 'data-confirm="' in out


# ---------------------------------------------------------------------------
# Handler / routing tests (drive do_GET/do_POST on a real handler instance).
# ---------------------------------------------------------------------------


class _Request:
    """A real Handler instance wired to a synthetic request."""

    def __init__(self, handler_cls, path: str, body: bytes = b"",
                 cookies: str = "") -> None:
        h = handler_cls.__new__(handler_cls)
        h.path = path
        h.headers = Message()
        h.headers["Content-Length"] = str(len(body))
        h.headers["Content-Type"] = "application/x-www-form-urlencoded"
        if cookies:
            h.headers["Cookie"] = cookies
        h.rfile = BytesIO(body)
        h.wfile = BytesIO()
        h.client_address = ("127.0.0.1", 0)

        self.status = None
        self.sent_headers = []
        self.wfile = h.wfile

        # Override the socket-touching surface of BaseHTTPRequestHandler so the
        # real helper methods run without a real connection.
        h.send_response = self._record_status
        h.send_response_only = self._record_status
        h.send_header = lambda name, value: self.sent_headers.append((name, value))
        h.end_headers = lambda: None
        h.send_error = self._record_status
        h.address_string = lambda: "127.0.0.1"
        h.log_message = lambda *a, **k: None
        self._handler = h

    def _record_status(self, status, *a, **k):
        self.status = int(status)

    def do_GET(self):
        self._handler.do_GET()

    def do_POST(self):
        self._handler.do_POST()

    def header_values(self, name):
        return [v for n, v in self.sent_headers if n.lower() == name.lower()]


def _handler_cls(client_id="", mode="bounce", registry_path="/tmp/no.json"):
    return spotify_setup._make_handler({
        "client_id": client_id,
        "mode": mode,
        "bounce_redirect_uri": "https://example.test/cb?host=jts.local",
        "manual_redirect_uri": "http://127.0.0.1:8888/callback",
        "registry_path": registry_path,
    })


def test_the_callback_access_log_never_carries_the_authorization_code(caplog):
    """Spotify returns the single-use authorization code as `?code=…` on the
    callback request line, which the stdlib hands to `log_message` verbatim."""
    handler_cls = _handler_cls()
    h = handler_cls.__new__(handler_cls)
    h.address_string = lambda: "127.0.0.1"

    with caplog.at_level(logging.INFO, logger=spotify_setup.logger.name):
        h.log_message(
            '"%s" %s %s',
            "GET /callback?code=4-0AVMBsJgAbCdEf&state=xyz HTTP/1.1",
            "302",
            "-",
        )

    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert "4-0AVMBsJgAbCdEf" not in logged
    assert "code=" not in logged
    assert "/callback" in logged  # the path itself still reaches the journal


def test_post_reset_credentials_flashes_via_cookie_not_query_param(monkeypatch):
    """D.7: this route used to build its own `./?msg=...` redirect target;
    it must now answer 303 to a clean `./` with the status carried in the
    flash cookie instead."""
    token = "y" * 64
    monkeypatch.setattr(spotify_setup, "_delete_creds_file", lambda: None)
    monkeypatch.setattr(spotify_setup, "_invalidate_health_cache", lambda: None)
    monkeypatch.setattr(
        spotify_setup, "_restart_spotify_consumers", lambda: RestartOutcome.RAN,
    )

    body = ("csrf_token=" + token).encode()
    h = _Request(_handler_cls(), "/reset-credentials", body=body,
                 cookies="jts_csrf=" + token)
    h.do_POST()

    assert h.status == int(http.HTTPStatus.SEE_OTHER)
    location = h.header_values("Location")[0]
    assert location == "./"
    assert "msg=" not in location
    cookies = h.header_values("Set-Cookie")
    assert any("jts_flash=Credentials%20cleared." in c for c in cookies)


@pytest.mark.parametrize("outcome", list(RestartOutcome))
def test_reset_credentials_describes_the_restart_it_actually_got(
    monkeypatch, outcome,
):
    token = "y" * 64
    monkeypatch.setattr(spotify_setup, "_delete_creds_file", lambda: None)
    monkeypatch.setattr(spotify_setup, "_invalidate_health_cache", lambda: None)
    monkeypatch.setattr(
        spotify_setup, "_restart_spotify_consumers", lambda: outcome,
    )

    body = ("csrf_token=" + token).encode()
    h = _Request(_handler_cls(), "/reset-credentials", body=body,
                 cookies="jts_csrf=" + token)
    h.do_POST()

    flash = urllib.parse.unquote(
        next(c for c in h.header_values("Set-Cookie") if "jts_flash=" in c)
        .split("jts_flash=", 1)[1].split(";", 1)[0],
    )
    assert flash == "Credentials cleared." + RESTART_CLAUSE[outcome]


@pytest.mark.parametrize("outcome", list(RestartOutcome))
def test_playlist_remove_uses_guarded_voice_restart(monkeypatch, outcome):
    token = "y" * 64
    effects = []
    registry = types.SimpleNamespace(
        remove_playlist=lambda account, uri: True,
        save=lambda: effects.append("save"),
    )
    monkeypatch.setattr(
        spotify_setup.Registry, "load", lambda path: registry,
    )
    monkeypatch.setattr(
        spotify_setup,
        "restart_voice_daemon",
        lambda: RestartResult(effects.append("restart") or outcome),
    )

    body = urllib.parse.urlencode({
        "csrf_token": token,
        "account": "brittany",
        "uri": "spotify:playlist:123",
    }).encode()
    h = _Request(
        _handler_cls(), "/playlist-remove", body=body,
        cookies="jts_csrf=" + token,
    )
    h.do_POST()

    flash = urllib.parse.unquote(
        next(c for c in h.header_values("Set-Cookie") if "jts_flash=" in c)
        .split("jts_flash=", 1)[1].split(";", 1)[0],
    )
    assert effects == ["save", "restart"]
    assert flash == "Removed playlist from brittany." + RESTART_CLAUSE[outcome]


def test_remove_deletes_the_account_and_its_token_cache(monkeypatch, tmp_path):
    token = "y" * 64
    monkeypatch.setattr(spotify_setup, "_invalidate_health_cache", lambda: None)
    monkeypatch.setattr(
        spotify_setup, "_restart_spotify_consumers", lambda: RestartOutcome.RAN,
    )
    registry = spotify_setup.Registry(path=str(tmp_path / "accounts.json"))
    for name in ("jasper", "britt"):
        cache = tmp_path / f"{name}.cache.json"
        cache.write_text("{}")
        registry.add_or_update(spotify_setup.Account(name=name, cache_path=str(cache)))
    registry.save()

    body = urllib.parse.urlencode({"csrf_token": token, "name": "jasper"}).encode()
    _Request(
        _handler_cls(registry_path=registry.path), "/remove", body=body,
        cookies="jts_csrf=" + token,
    ).do_POST()

    remaining = spotify_setup.Registry.load(registry.path).accounts
    assert [a.name for a in remaining] == ["britt"]
    assert [p.name for p in tmp_path.glob("*.cache.json")] == ["britt.cache.json"]


@pytest.mark.parametrize("route", ["/reset-credentials", "/remove"])
def test_a_clear_whose_delete_fails_flashes_a_failure(monkeypatch, tmp_path, route):
    token = "y" * 64
    restarts = []
    monkeypatch.setattr(spotify_setup, "_invalidate_health_cache", lambda: None)
    monkeypatch.setattr(
        spotify_setup, "_restart_spotify_consumers",
        lambda: restarts.append(None) or RestartOutcome.RAN,
    )
    flash_error = mock.Mock(wraps=spotify_setup.flash_error)
    monkeypatch.setattr(spotify_setup, "flash_error", flash_error)
    registry = spotify_setup.Registry(path=str(tmp_path / "accounts.json"))
    cache = tmp_path / "jasper.cache.json"
    cache.write_text("{}")
    registry.add_or_update(spotify_setup.Account(name="jasper", cache_path=str(cache)))
    registry.save()

    def unlink_fails(*_a, **_k):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(spotify_setup.os, "unlink", unlink_fails)
    body = urllib.parse.urlencode({"csrf_token": token, "name": "jasper"}).encode()
    h = _Request(
        _handler_cls(registry_path=registry.path), route, body=body,
        cookies="jts_csrf=" + token,
    )
    h.do_POST()

    flash_error.assert_called_once()
    assert h.status == int(http.HTTPStatus.SEE_OTHER)
    assert h.header_values("Location") == ["./"]
    assert restarts == []
    assert cache.exists()
    remaining = spotify_setup.Registry.load(registry.path).accounts
    assert [a.name for a in remaining] == ["jasper"]


def test_get_root_unconfigured_renders_setup_wizard():
    h = _Request(_handler_cls(client_id=""), "/")
    h.do_GET()
    assert h.status == 200
    out = h.wfile.getvalue().decode()
    assert_canonical_page(out)
    # Unconfigured state shows the create-app wizard.
    assert "Create a Spotify Developer App" in out


def test_get_root_with_tools_return_uses_tool_pack_back_link():
    h = _Request(
        _handler_cls(client_id=""),
        "/?return_to=%2Fassistant%2Ftools%2Fpack%2Fspotify%2F",
    )
    h.do_GET()
    assert h.status == 200
    out = h.wfile.getvalue().decode()
    assert 'href="/assistant/tools/pack/spotify/"' in out


def test_get_root_rejects_off_origin_return_link():
    h = _Request(
        _handler_cls(client_id=""),
        "/?return_to=%2F%2Fevil.test%2F",
    )
    h.do_GET()
    assert h.status == 200
    out = h.wfile.getvalue().decode()
    assert 'href="/"' in out
    assert "evil.test" not in out


def test_get_root_configured_no_accounts_renders_redirect_page(monkeypatch):
    # No accounts -> redirect-URI page. Registry.load is mocked to empty.
    monkeypatch.setattr(
        spotify_setup.Registry, "load",
        classmethod(lambda cls, path: types.SimpleNamespace(
            accounts=[], default_name="",
        )),
    )
    h = _Request(_handler_cls(client_id="0123456789abcdef0123456789abcdef"), "/")
    h.do_GET()
    assert h.status == 200
    out = h.wfile.getvalue().decode()
    assert "Add this redirect URL to your Spotify app" in out
    assert_canonical_page(out)


def test_get_unknown_path_404s():
    h = _Request(_handler_cls(), "/nope")
    h.do_GET()
    assert h.status == int(http.HTTPStatus.NOT_FOUND)


def test_post_unknown_route_404s():
    h = _Request(_handler_cls(), "/nope", body=b"")
    h.do_POST()
    assert h.status == int(http.HTTPStatus.NOT_FOUND)


@pytest.mark.parametrize("pasted, expected", [
    ("http://127.0.0.1:8888/callback?code=c&state=s", ("c", "s")),
    ("http://127.0.0.1:8888/callback?code=c&state=s#top", ("c", "s")),
    ("?code=c&state=s", ("c", "s")),
    ("code=c&state=s", ("c", "s")),
    ("http://[::1/callback?code=c&state=s", ("c", "s")),
    ("http://127.0.0.1:8888/callback?code=c", None),
])
def test_parse_callback_url_reads_code_and_state_or_none(pasted, expected):
    assert spotify_setup._parse_callback_url(pasted) == expected


def test_manual_start_paste_form_preserves_session_csrf(monkeypatch, tmp_path):
    monkeypatch.setattr(
        spotify_setup, "default_cache_path_for", lambda name: str(tmp_path / name),
    )
    handler_cls = _handler_cls(
        client_id="0123456789abcdef0123456789abcdef", mode="manual",
        registry_path=str(tmp_path / "accounts.json"),
    )
    index = _Request(handler_cls, "/")
    index.do_GET()
    cookie = next(c.split(";", 1)[0] for c in index.header_values("Set-Cookie")
                  if c.startswith("jts_csrf="))
    token = cookie.split("=", 1)[1]
    start = _Request(handler_cls, "/start", cookies=cookie, body=urllib.parse.urlencode({
        "csrf_token": token, "name": "jasper",
    }).encode())
    start.do_POST()
    assert start.status == 200

    class PasteForm(HTMLParser):
        active = False
        fields = {}

        def handle_starttag(self, tag, attributes):
            attrs = dict(attributes)
            if tag == "form":
                self.active = attrs.get("action") == "paste-callback"
            if self.active and tag == "input" and attrs.get("type") == "hidden":
                self.fields[attrs["name"]] = attrs.get("value", "")

        def handle_endtag(self, tag):
            if tag == "form":
                self.active = False

    form = PasteForm()
    form.feed(start.wfile.getvalue().decode())
    form.fields["pasted"] = "http://127.0.0.1:8888/callback?code=test&state=expired"
    paste = _Request(handler_cls, "/paste-callback", cookies=cookie,
                     body=urllib.parse.urlencode(form.fields).encode())
    paste.do_POST()
    assert (form.fields.get("csrf_token"), paste.status) == (token, 303)


def test_post_setup_credentials_saves_and_restarts(monkeypatch):
    token = "y" * 64
    calls = {"write": [], "restart": []}
    monkeypatch.setattr(
        spotify_setup, "_write_creds_file",
        lambda cid, mode: calls["write"].append((cid, mode)),
    )
    monkeypatch.setattr(
        spotify_setup, "_restart_spotify_consumers",
        lambda: calls["restart"].append(True) or RestartOutcome.RAN,
    )
    monkeypatch.setattr(spotify_setup, "_invalidate_health_cache", lambda: None)

    cid = "0123456789abcdef0123456789abcdef"
    body = ("csrf_token=" + token + "&client_id=" + cid + "&mode=bounce").encode()
    h = _Request(_handler_cls(), "/setup-credentials", body=body,
                 cookies="jts_csrf=" + token)
    h.do_POST()

    # 303 redirect home with a flash; creds written + consumers restarted.
    assert h.status == int(http.HTTPStatus.SEE_OTHER)
    assert calls["write"] == [(cid, "bounce")]
    assert calls["restart"] == [True]


def test_post_setup_credentials_rejects_malformed_client_id(monkeypatch):
    token = "y" * 64
    wrote = []
    monkeypatch.setattr(
        spotify_setup, "_write_creds_file",
        lambda cid, mode: wrote.append((cid, mode)),
    )
    # Too short / not 32 hex -> redirect with error flash, no write.
    body = ("csrf_token=" + token + "&client_id=nothex&mode=bounce").encode()
    h = _Request(_handler_cls(), "/setup-credentials", body=body,
                 cookies="jts_csrf=" + token)
    h.do_POST()
    assert h.status == int(http.HTTPStatus.SEE_OTHER)
    assert wrote == []


def test_oauth_callback_exchange_failure_redirects_error(monkeypatch):
    """A token persistence failure must not look like a successful re-link."""
    state = "state-abc"
    handler_cls = _handler_cls(client_id="0123456789abcdef0123456789abcdef")
    spotify_setup._PENDING_FLOWS.add(state, ("jasper", "verifier", "challenge"))
    calls = {"invalidate": 0, "restart": 0}

    def boom(cfg, account_name, code, verifier, challenge):
        raise OSError("disk denied")

    monkeypatch.setattr(spotify_setup, "_exchange_code", boom)
    monkeypatch.setattr(
        spotify_setup,
        "_invalidate_health_cache",
        lambda: calls.__setitem__("invalidate", calls["invalidate"] + 1),
    )
    monkeypatch.setattr(
        spotify_setup,
        "_restart_spotify_consumers",
        lambda: calls.__setitem__("restart", calls["restart"] + 1),
    )

    h = _Request(handler_cls, f"/oauth-callback?code=abc&state={state}")
    h.do_GET()

    assert h.status == int(http.HTTPStatus.SEE_OTHER)
    location = h.header_values("Location")[0]
    assert location == "./"
    cookies = h.header_values("Set-Cookie")
    assert any(
        "jts_flash=Auth%20exchange%20failed%3A%20disk%20denied" in cookie
        for cookie in cookies
    )
    assert all("Linked" not in cookie for cookie in cookies)
    assert calls == {"invalidate": 0, "restart": 0}
    assert spotify_setup._PENDING_FLOWS.consume(state) is None


def test_oauth_callback_exchange_failure_flash_is_redacted(monkeypatch, caplog):
    """The provider's rejection text reaches the user scrubbed and bounded;
    the flash-cookie shim already kept it out of the URL. The journal line
    beside the flash gets the same scrubbing."""
    state = "state-red"
    handler_cls = _handler_cls(client_id="0123456789abcdef0123456789abcdef")
    spotify_setup._PENDING_FLOWS.add(state, ("jasper", "verifier", "challenge"))
    leaked = "GOCSPX-fakefake1234"

    def boom(cfg, account_name, code, verifier, challenge):
        raise RuntimeError(f"400 invalid_client: client_secret={leaked}")

    monkeypatch.setattr(spotify_setup, "_exchange_code", boom)

    h = _Request(handler_cls, f"/oauth-callback?code=abc&state={state}")
    with caplog.at_level(logging.WARNING, logger="jasper.web.spotify_setup"):
        h.do_GET()

    assert h.status == int(http.HTTPStatus.SEE_OTHER)
    assert h.header_values("Location") == ["./"]
    flashes = [
        urllib.parse.unquote(c.split("jts_flash=", 1)[1].split(";", 1)[0])
        for c in h.header_values("Set-Cookie") if "jts_flash=" in c
    ]
    assert len(flashes) == 1
    assert leaked not in flashes[0]
    assert not leaked_lines(caplog, leaked)


def test_oauth_callback_with_error_redirects_without_exchange(monkeypatch):
    """A provider `error=` redirects home with a flash and never reaches
    the token exchange."""
    handler_cls = _handler_cls(client_id="0123456789abcdef0123456789abcdef")
    exchanged = []
    monkeypatch.setattr(
        spotify_setup, "_exchange_code",
        lambda *a, **k: exchanged.append(True),
    )
    h = _Request(handler_cls, "/oauth-callback?error=access_denied")
    h.do_GET()

    assert h.status == int(http.HTTPStatus.SEE_OTHER)
    assert h.header_values("Location") == ["./"]
    assert exchanged == []
    cookies = h.header_values("Set-Cookie")
    assert any(
        "jts_flash=Spotify%20returned%20error%3A%20access_denied" in c
        for c in cookies
    )


def test_oauth_callback_rejects_unknown_state_without_exchange(monkeypatch):
    # CSRF guard: a forged or expired callback state must not run the
    # token exchange.
    handler_cls = _handler_cls(client_id="0123456789abcdef0123456789abcdef")
    exchanged = []
    monkeypatch.setattr(
        spotify_setup, "_exchange_code",
        lambda *a, **k: exchanged.append(True),
    )
    h = _Request(handler_cls, "/oauth-callback?code=abc&state=forged")
    h.do_GET()

    assert h.status == int(http.HTTPStatus.SEE_OTHER)
    assert h.header_values("Location") == ["./"]
    assert exchanged == []
    cookies = h.header_values("Set-Cookie")
    assert any("expired" in urllib.parse.unquote(c) for c in cookies)


def test_playlist_preview_is_json_and_needs_no_csrf(monkeypatch):
    # Read-only AJAX endpoint: returns JSON, no CSRF required.
    monkeypatch.setattr(spotify_setup, "parse_playlist_uri", lambda raw: "")
    h = _Request(_handler_cls(client_id="0123456789abcdef0123456789abcdef"),
                 "/playlist-preview?account=x&url=notaurl")
    h.do_GET()
    assert h.status == 200
    ctype = h.header_values("Content-Type")
    assert ctype == ["application/json"]
    body = h.wfile.getvalue().decode()
    assert "error" in body


@pytest.mark.parametrize("next_value", ["", "https://open.spotify.com/playlist/new"])
def test_playlist_preview_ignores_response_after_edit(next_value):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    script = r"""
import assert from 'node:assert/strict';
import { buildFunction, repoPath } from './tests/js/_loader.mjs';
import { element } from './tests/js/_dom.mjs';
const input = element(), preview = element(), submit = element();
let edit;
input.addEventListener = (event, fn) => { assert.equal(event, 'input'); edit = fn; };
const form = {
  closest: () => ({ dataset: { account: 'dummy account' } }),
  querySelector: (selector) => ({ '.pl-input': input, '.pl-preview': preview, '.pl-submit': submit })[selector],
};
const timers = new Map();
let nextTimer = 0;
const requests = [];
const run = buildFunction(repoPath('deploy/assets/spotify/js/main.js'), {
  stripImports: true, guardNoImports: true,
  params: ['document', 'window', 'wireConfirmForms', 'wireCopyButtons', 'setTimeout', 'clearTimeout', 'fetch'],
});
run({ querySelectorAll: (selector) => selector === 'form.pl-add' ? [form] : [] },
  { location: { href: 'http://jts.local/spotify/' } }, () => {}, () => {},
  (fn, ms) => { assert.equal(ms, 350); timers.set(++nextTimer, fn); return nextTimer; },
  (id) => timers.delete(id),
  (url, opts) => new Promise((resolve) => requests.push({ url, opts, resolve })));
input.value = 'https://open.spotify.com/playlist/old';
edit();
const old = timers.get(nextTimer)();
assert.equal(requests.length, 1);
assert.equal(requests[0].url.pathname, '/spotify/playlist-preview');
assert.equal(requests[0].url.searchParams.get('account'), 'dummy account');
assert.equal(requests[0].url.searchParams.get('url'), input.value);
assert.equal(requests[0].opts.cache, 'no-store');
input.value = process.argv[1];
edit();
assert.equal(preview.textContent, '');
assert.equal(submit.disabled, true);
requests[0].resolve({ json: async () => ({ name: 'Old playlist' }) });
await old;
assert.equal(preview.textContent, '');
assert.equal(submit.disabled, true);
if (input.value) {
  const fresh = timers.get(nextTimer)();
  assert.equal(requests[1].url.searchParams.get('url'), input.value);
  requests[1].resolve({ json: async () => ({ name: '<b>Fresh playlist</b>' }) });
  await fresh;
  assert.equal(preview.textContent, '✓ <b>Fresh playlist</b>');
  assert.equal(submit.disabled, false);
} else {
  assert.equal(timers.size, 0);
}
"""
    result = subprocess.run(
        [node, "--input-type=module", "-e", script, next_value],
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
