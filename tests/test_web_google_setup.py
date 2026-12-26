# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from jasper.control.service_restart import RestartOutcome, RestartResult

import importlib
import http
import logging
import urllib.parse
from email.message import Message
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from threading import Thread
from types import SimpleNamespace
from unittest import mock

import pytest
from tests._log_events import leaked_lines
from jasper.web.oauth_pending import PendingFlows

web_common = importlib.import_module("jasper.web._common")
google_setup = importlib.import_module("jasper.web.google_setup")


CSRF = "x" * 43
GOOD_CLIENT_ID = "123456789012-abcdefg.apps.googleusercontent.com"
REDIRECT = "https://jaspercurry.github.io/google-oauth-callback/?host=jts.local"


@pytest.fixture(autouse=True)
def pending_flows(monkeypatch):
    monkeypatch.setattr(google_setup, "_PENDING_FLOWS", PendingFlows())


def _assert_canonical(page: bytes) -> str:
    text = page.decode()
    assert "/assets/app.css" in text, "app.css link missing"
    assert 'class="app-header"' in text, ".app-header top bar missing"
    assert 'name="jts-csrf"' in text, "CSRF meta tag missing"
    assert "/assets/google/google.css" in text, "page CSS link missing"
    assert '/assets/google/js/main.js' in text, "page ES module missing"
    assert "PAGE" "_STYLE" not in text
    assert "jtsConfirmSubmit" not in text, "legacy inline confirm shim leaked"
    assert "window.confirm" not in text
    # All JS lives in the ES module.
    assert "<script>" not in text, "inline <script> leaked into body"
    return text


def test_setup_wizard_html_is_canonical():
    page = google_setup._setup_wizard_html(REDIRECT, CSRF)
    text = _assert_canonical(page)
    assert 'action="setup-credentials"' in text
    assert 'name="csrf_token"' in text
    assert 'class="setup-steps"' in text
    assert "data-step=\"4\"" in text
    assert "Create one Google Cloud OAuth client" in text
    assert "Connect this speaker to Google Calendar + Gmail" not in text


def test_redirect_uri_page_html_is_canonical():
    page = google_setup._redirect_uri_page_html(REDIRECT, GOOD_CLIENT_ID, CSRF)
    text = _assert_canonical(page)
    assert 'action="start"' in text
    assert 'action="reset-credentials"' in text
    assert "data-confirm" in text, "destructive confirm hook missing"
    # confirm-forms.js reads dataset.confirmDanger === "1"; a bare attribute
    # silently loses the danger style.
    assert 'data-confirm-danger="1"' in text
    assert 'name="csrf_token"' in text


def test_management_html_is_canonical_and_escapes_accounts():
    accounts = [
        google_setup.GoogleAccount(
            name="jasper", token_path="/x", email="jasper@example.com",
        ),
        google_setup.GoogleAccount(
            name="britt", token_path="/y", email="britt@example.com",
        ),
    ]
    registry = SimpleNamespace(accounts=accounts, default_name="jasper")
    page = google_setup._management_html(registry, REDIRECT, GOOD_CLIENT_ID, CSRF)
    text = _assert_canonical(page)
    assert 'class="accounts"' in text
    assert "jasper@example.com" in text
    assert 'action="remove"' in text
    assert 'action="default"' in text
    # confirm-forms.js reads dataset.confirmDanger === "1"; a bare attribute
    # silently loses the danger style.
    assert 'data-confirm-danger="1"' in text
    assert "badge badge--ok" in text


def test_management_page_keeps_google_copy_short_on_default_path():
    account = google_setup.GoogleAccount(
        name="jasper", token_path="/x", email="jasper@example.com",
    )
    registry = SimpleNamespace(accounts=[account], default_name="jasper")
    text = google_setup._management_html(registry, REDIRECT, GOOD_CLIENT_ID, CSRF).decode()

    assert "Linked Google accounts let JTS answer Calendar and Gmail questions" in text
    assert "Add another household member below" in text
    assert "Google Cloud setup guide" in text
    assert "voice loop reads Calendar + Gmail data per-account" not in text
    assert "Each household member links their Google account once" not in text
    assert "Reference copy of the 4-step setup" not in text


def test_account_name_is_html_escaped():
    # A crafted email must not break out of the attribute or inject markup.
    acct = google_setup.GoogleAccount(
        name="abc", token_path="/z", email="<script>alert(1)</script>",
    )
    registry = SimpleNamespace(accounts=[acct], default_name="abc")
    text = google_setup._management_html(registry, REDIRECT, GOOD_CLIENT_ID, CSRF).decode()
    assert "<script>alert(1)</script>" not in text
    assert "&lt;script&gt;" in text


def test_connection_details_client_id_not_in_inline_js():
    # The reveal value rides in data-full, not in an inline script literal.
    text = google_setup._connection_details_html(GOOD_CLIENT_ID)
    assert 'data-action="reveal-client-id"' in text
    assert "data-full=" in text
    assert "<script>" not in text


# The `_common` plumbing is patched, so no test touches the network, the
# filesystem, systemd or real CSRF cookies.


class _FakeHandler:
    """The request I/O that the wizard's dispatcher and route bodies touch."""

    def __init__(self, path: str, body: bytes = b"", cookie: str = ""):
        self.path = path
        self.headers = Message()
        self.headers["Host"] = "jts.local"
        if body:
            self.headers["Content-Type"] = "application/x-www-form-urlencoded"
            self.headers["Content-Length"] = str(len(body))
        if cookie:
            self.headers["Cookie"] = f"{web_common.CSRF_COOKIE_NAME}={cookie}"
        self.rfile = BytesIO(body)
        self.wfile = BytesIO()
        self.sent_html: list[bytes] = []
        self.redirects: list[str] = []
        self.errors: list[int] = []
        self.status: int | None = None
        # A redirect fills this only when a test leaves `send_see_other` unpatched.
        self.response_headers: list[tuple[str, str]] = []

    def address_string(self) -> str:  # used by log_message
        return "test"

    def send_error(self, code, *a, **k):
        self.status = int(code)
        self.errors.append(int(code))

    def send_response(self, status, *a, **k):
        self.status = int(status)

    def send_header(self, name, value):
        self.response_headers.append((name, value))

    def end_headers(self):
        pass


def _bind(HandlerClass, path, *, body: bytes = b"", cookie: str = ""):
    bound = type("_BoundFake", (_FakeHandler, HandlerClass), {})
    return bound(path, body=body, cookie=cookie)


def _make_bound_handler(cfg, path, *, body: bytes = b"", cookie: str = ""):
    return _bind(google_setup._make_handler(cfg), path, body=body, cookie=cookie)


def _form_body(form: dict[str, str] | None, *, token: str | None = CSRF) -> bytes:
    """A form as the rendered page posts it. `token=None` omits the hidden
    double-submit `csrf_token`, as an off-origin forgery does."""
    fields = dict(form or {})
    if token is not None:
        fields[web_common.CSRF_FORM_FIELD] = token
    return urllib.parse.urlencode(fields).encode()


def _post_handler(cfg, path, form=None, *, token: str | None = CSRF, cookie=CSRF):
    return _make_bound_handler(
        cfg, path, body=_form_body(form, token=token), cookie=cookie,
    )


def _write_creds(path, *, client_id=GOOD_CLIENT_ID, client_secret="secret"):
    path.write_text(
        f"GOOGLE_CLIENT_ID={client_id}\nGOOGLE_CLIENT_SECRET={client_secret}\n"
    )
    return str(path)


@pytest.fixture(autouse=True)
def _no_google_creds_env(monkeypatch):
    """A value from the developer's shell must not reach the file-freshness assertions."""
    monkeypatch.delenv("GOOGLE_CLIENT_ID", raising=False)
    monkeypatch.delenv("GOOGLE_CLIENT_SECRET", raising=False)


@pytest.fixture
def patched_common():
    """The I/O surface of the handler. The CSRF guard is NOT patched."""
    send_see_other = mock.Mock()
    with mock.patch.object(google_setup, "begin_request",
                           return_value={"csrf_token": CSRF, "flash": ""}) as br, \
         mock.patch.object(google_setup, "send_html_response") as shr, \
         mock.patch.object(web_common, "send_see_other", send_see_other), \
         mock.patch.object(
             google_setup, "restart_voice_daemon",
             return_value=RestartResult(RestartOutcome.RAN),
         ) as rvd:
        yield SimpleNamespace(
            begin_request=br, send_html_response=shr,
            send_see_other=send_see_other, restart_voice_daemon=rvd,
        )


def _cfg(**over):
    base = {
        "creds_path": "/tmp/does-not-exist/google_credentials.env",
        "redirect_uri": REDIRECT,
        "registry_path": "/tmp/does-not-exist/accounts.json",
    }
    base.update(over)
    return base


def _flash(send_see_other_mock) -> str:
    """The message of the most recent send_see_other call."""
    call = send_see_other_mock.call_args
    if call.kwargs.get("flash"):
        return call.kwargs["flash"]
    # args[0] is the handler, args[1] the URL.
    return call.args[1] if len(call.args) > 1 else ""


def test_get_root_renders_state1_when_no_creds(patched_common):
    cfg = _cfg()
    fake = _make_bound_handler(cfg, "/")
    fake.do_GET()
    assert patched_common.send_html_response.called
    page = patched_common.send_html_response.call_args.args[1]
    assert b"setup-steps" in page  # state 1


def test_get_root_with_tools_return_uses_tool_pack_back_link(patched_common):
    cfg = _cfg()
    fake = _make_bound_handler(
        cfg, "/?return_to=%2Fassistant%2Ftools%2Fpack%2Fgoogle%2F",
    )
    fake.do_GET()
    assert patched_common.send_html_response.called
    page = patched_common.send_html_response.call_args.args[1].decode()
    assert 'href="/assistant/tools/pack/google/"' in page


def test_get_root_rejects_off_origin_return_link(patched_common):
    cfg = _cfg()
    fake = _make_bound_handler(cfg, "/?return_to=%2F%2Fevil.test%2F")
    fake.do_GET()
    assert patched_common.send_html_response.called
    page = patched_common.send_html_response.call_args.args[1].decode()
    assert 'href="/assistant/"' in page
    assert "evil.test" not in page


def test_get_root_renders_state2_when_creds_no_accounts(patched_common, tmp_path):
    cfg = _cfg(creds_path=_write_creds(tmp_path / "creds.env"))
    fake = _make_bound_handler(cfg, "/")
    with mock.patch.object(google_setup.GoogleRegistry, "load",
                           return_value=SimpleNamespace(accounts=[], default_name=None)):
        fake.do_GET()
    page = patched_common.send_html_response.call_args.args[1]
    assert b'action="start"' in page  # state 2: add-account form


def test_get_root_renders_state3_when_accounts(patched_common, tmp_path):
    cfg = _cfg(creds_path=_write_creds(tmp_path / "creds.env"))
    acct = google_setup.GoogleAccount(name="jasper", token_path="/x", email="j@x")
    fake = _make_bound_handler(cfg, "/")
    with mock.patch.object(google_setup.GoogleRegistry, "load",
                           return_value=SimpleNamespace(accounts=[acct], default_name="jasper")):
        fake.do_GET()
    page = patched_common.send_html_response.call_args.args[1]
    assert b'class="accounts"' in page  # state 3


def test_unknown_get_404s(patched_common):
    fake = _make_bound_handler(_cfg(), "/bogus")
    fake.do_GET()
    assert 404 in fake.errors


def test_unknown_post_404s_before_csrf(patched_common):
    fake = _post_handler(_cfg(), "/bogus", {"client_id": "x"})
    fake.do_POST()
    assert 404 in fake.errors
    # The body is unread: an unknown path can neither consume the request nor
    # reveal the CSRF state.
    assert fake.rfile.tell() == 0


def test_post_bad_csrf_rejected(patched_common):
    fake = _post_handler(
        _cfg(), "/setup-credentials",
        {"client_id": GOOD_CLIENT_ID, "client_secret": "GOCSPX-abc"},
        token=None,
    )
    with mock.patch.object(google_setup, "_write_creds_file") as wcf:
        fake.do_POST()
    assert fake.status == int(http.HTTPStatus.FORBIDDEN)
    assert b"Session expired" in fake.wfile.getvalue()
    assert not wcf.called


@pytest.mark.parametrize("client_id, shown", [
    ("123456789012-abc.apps.google.com", "123456789012-abc.apps.google.com"),
    # The two fields swapped: a new and an old form of Client Secret.
    ("GOCSPX-in_the_wrong_field", ""),
    ("in_the_wrong_field_aB3", ""),
    # Both pasted in one field.
    ("123456789012-abc.apps.googleusercontent.com GOCSPX-in_the_wrong_field", ""),
    ("123456789012-abc.apps.googleusercontent.comin_the_wrong_field_aB3", ""),
])
def test_setup_credentials_rejects_bad_client_id(patched_common, client_id, shown):
    fake = _post_handler(_cfg(), "/setup-credentials", {
        "client_id": client_id, "client_secret": "GOCSPX-typed_secret",
    })
    with mock.patch.object(google_setup, "_write_creds_file") as wcf:
        fake.do_POST()
    assert not wcf.called
    assert fake.status == 422
    page = fake.wfile.getvalue().decode()
    assert f'value="{shown}"\n                     placeholder="123456789012' in page
    assert '<li class="setup-step" data-step="4">\n    <details open>' in page
    assert "typed_secret" not in page
    assert "in_the_wrong_field" not in page


def test_setup_credentials_persists_and_restarts(patched_common, tmp_path):
    cfg = _cfg(creds_path=str(tmp_path / "creds.env"))
    fake = _post_handler(cfg, "/setup-credentials", {
        "client_id": GOOD_CLIENT_ID, "client_secret": "GOCSPX-abc",
    })
    with mock.patch.object(google_setup, "_write_creds_file") as wcf:
        fake.do_POST()
    assert wcf.call_args.args == (GOOD_CLIENT_ID, "GOCSPX-abc")
    assert wcf.call_args.kwargs["path"] == cfg["creds_path"]
    assert patched_common.restart_voice_daemon.called


def test_reset_credentials_deletes_creds_file(patched_common, tmp_path):
    cfg = _cfg(creds_path=_write_creds(tmp_path / "creds.env"))
    fake = _post_handler(cfg, "/reset-credentials")
    with mock.patch.object(google_setup, "delete_env_file") as dcf:
        fake.do_POST()
    assert dcf.call_args.args == (cfg["creds_path"],)
    assert patched_common.restart_voice_daemon.called
    location = patched_common.send_see_other.call_args.args[1]
    assert location == "./"
    assert "msg=" not in location
    assert patched_common.send_see_other.call_args.kwargs["flash"] == (
        "Credentials cleared." + web_common.RESTART_CLAUSE[RestartOutcome.RAN]
    )


@pytest.mark.parametrize("outcome", list(RestartOutcome))
def test_reset_credentials_describes_the_restart_it_actually_got(
    patched_common, tmp_path, outcome,
):
    patched_common.restart_voice_daemon.return_value = RestartResult(outcome)
    cfg = _cfg(creds_path=_write_creds(tmp_path / "creds.env"))
    fake = _post_handler(cfg, "/reset-credentials")
    with mock.patch.object(google_setup, "delete_env_file"):
        fake.do_POST()
    flash = patched_common.send_see_other.call_args.kwargs["flash"]
    assert flash == "Credentials cleared." + web_common.RESTART_CLAUSE[outcome]


def test_setup_credentials_failure_shows_the_form_again(patched_common, tmp_path):
    # `write_env_file` refuses a newline, which would split the file into a bogus
    # second line, so the save can fail with ValueError, not only OSError.
    creds = tmp_path / "creds.env"
    cfg = _cfg(creds_path=str(creds))
    fake = _post_handler(cfg, "/setup-credentials", {
        "client_id": GOOD_CLIENT_ID, "client_secret": "abc\ndef",
    })
    fake.do_POST()

    assert fake.status == 422
    page = fake.wfile.getvalue().decode()
    assert f'value="{GOOD_CLIENT_ID}"' in page
    assert "abc\ndef" not in page
    assert not creds.exists()
    assert not patched_common.restart_voice_daemon.called


def test_reset_credentials_failure_does_not_report_a_cleared_secret(
    patched_common, tmp_path,
):
    failure = OSError(13, "Permission denied")
    cfg = _cfg(creds_path=_write_creds(tmp_path / "creds.env"),
               registry_path=str(tmp_path / "accounts.json"))
    with mock.patch("os.unlink", side_effect=failure):
        _post_handler(cfg, "/reset-credentials").do_POST()

    assert _flash(patched_common.send_see_other)
    assert not patched_common.restart_voice_daemon.called

    _make_bound_handler(cfg, "/").do_GET()
    page = patched_common.send_html_response.call_args.args[1]
    assert b'action="start"' in page  # state 2: credentials still present


def test_reset_beats_the_systemd_env_snapshot(patched_common, tmp_path, monkeypatch):
    # An inherited `GOOGLE_CLIENT_*` is a copy that outlives the delete.
    monkeypatch.setenv("GOOGLE_CLIENT_ID", GOOD_CLIENT_ID)
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "secret")
    creds = tmp_path / "creds.env"
    cfg = _cfg(creds_path=_write_creds(creds),
               registry_path=str(tmp_path / "accounts.json"))

    _post_handler(cfg, "/reset-credentials").do_POST()
    assert not creds.exists()

    _make_bound_handler(cfg, "/").do_GET()
    page = patched_common.send_html_response.call_args.args[1]
    assert b"setup-steps" in page  # state 1: paste credentials
    assert GOOD_CLIENT_ID.encode() not in page

    with mock.patch.object(google_setup, "_build_flow") as bf:
        _post_handler(cfg, "/start", {"name": "jasper"}).do_POST()
    assert not bf.called


def test_start_redirects_to_google_authorize(patched_common, tmp_path):
    cfg = _cfg(creds_path=_write_creds(tmp_path / "creds.env"))
    fake = _post_handler(cfg, "/start", {"name": "jasper"})
    fake_flow = SimpleNamespace(
        authorization_url=lambda **k: ("https://accounts.google.com/o/oauth2/auth?x=1", "jasper"),
        code_verifier="verifier123",
    )
    with mock.patch.object(google_setup, "_build_flow", return_value=fake_flow) as bf:
        fake.do_POST()
    # The PKCE verifier and account name are stashed under an unguessable nonce.
    loc = patched_common.send_see_other.call_args.args[1]
    assert loc.startswith("https://accounts.google.com/o/oauth2/auth")
    nonce = bf.call_args.kwargs["state"]
    name, verifier = google_setup._PENDING_FLOWS.consume(nonce)
    assert nonce != "jasper"
    assert len(nonce) >= 16  # token_urlsafe(16)
    assert (name, verifier) == ("jasper", "verifier123")


def test_start_uses_creds_rewritten_under_a_running_server(patched_common, tmp_path):
    # Another writer (install migration, restore, hand edit) must be visible
    # without restarting jasper-web.
    creds = tmp_path / "creds.env"
    _write_creds(creds)
    handler_cls = google_setup._make_handler({
        "registry_path": str(tmp_path / "accounts.json"),
        "redirect_uri": REDIRECT,
        "creds_path": str(creds),
    })
    rotated = "999999999999-rotated.apps.googleusercontent.com"
    _write_creds(creds, client_id=rotated)
    fake = _bind(
        handler_cls, "/start",
        body=_form_body({"name": "jasper"}), cookie=CSRF,
    )
    fake.do_POST()

    loc = patched_common.send_see_other.call_args.args[1]
    query = urllib.parse.parse_qs(urllib.parse.urlparse(loc).query)
    assert query["client_id"] == [rotated]


def test_start_rejects_bad_name(patched_common, tmp_path):
    cfg = _cfg(creds_path=_write_creds(tmp_path / "creds.env"))
    fake = _post_handler(cfg, "/start", {"name": "has spaces!"})
    fake.do_POST()
    assert fake.status == 422
    assert 'value="has spaces!"' in fake.wfile.getvalue().decode()


def _linked_registry(tmp_path, *names: str) -> str:
    registry = google_setup.GoogleRegistry(path=str(tmp_path / "accounts.json"))
    for name in names:
        token = tmp_path / f"{name}.token.json"
        token.write_text("{}")
        registry.add_or_update(
            google_setup.GoogleAccount(name=name, token_path=str(token)),
        )
    registry.save()
    return registry.path


def test_default_sets_default_when_account_exists(patched_common, tmp_path):
    path = _linked_registry(tmp_path, "jasper", "britt")
    _post_handler(_cfg(registry_path=path), "/default", {"name": "britt"}).do_POST()
    assert google_setup.GoogleRegistry.load(path).default_name == "britt"
    # jasper-voice reads the registry only at start.
    assert patched_common.restart_voice_daemon.called


@pytest.mark.parametrize("name, kept", [
    ("jasper", ["britt"]),
    ("ghost", ["jasper", "britt"]),
])
def test_remove_deletes_the_account_and_only_its_token(
    patched_common, tmp_path, name, kept,
):
    path = _linked_registry(tmp_path, "jasper", "britt")
    _post_handler(_cfg(registry_path=path), "/remove", {"name": name}).do_POST()
    assert [a.name for a in google_setup.GoogleRegistry.load(path).accounts] == kept
    tokens = sorted(p.name for p in tmp_path.glob("*.token.json"))
    assert tokens == sorted(f"{n}.token.json" for n in kept)
    assert patched_common.restart_voice_daemon.called is (name == "jasper")


def test_remove_whose_token_delete_fails_keeps_the_account(
    patched_common, tmp_path, caplog,
):
    path = _linked_registry(tmp_path, "housemate")
    token = tmp_path / "housemate.token.json"
    failure = PermissionError(13, "Permission denied", str(token))
    with mock.patch("os.unlink", side_effect=failure):
        _post_handler(_cfg(registry_path=path), "/remove", {"name": "housemate"}).do_POST()

    assert patched_common.send_see_other.call_count == 1
    assert patched_common.send_see_other.call_args.args[1] == "./"
    assert patched_common.send_see_other.call_args.kwargs["tone"] == "danger"
    assert token.exists()
    assert [a.name for a in google_setup.GoogleRegistry.load(path).accounts] == ["housemate"]
    assert not patched_common.restart_voice_daemon.called
    assert not leaked_lines(caplog, "housemate")


def test_callback_exchanges_code_and_restarts(patched_common, tmp_path):
    cfg = _cfg(creds_path=_write_creds(tmp_path / "creds.env"))
    google_setup._PENDING_FLOWS.add("nonce123", ("jasper", "verifier123"))
    fake = _make_bound_handler(cfg, "/callback?code=abc&state=nonce123")
    flow = SimpleNamespace(
        code_verifier=None,
        fetch_token=mock.Mock(),
        credentials=SimpleNamespace(
            refresh_token="refresh", scopes=None, token_uri=None, token="",
        ),
    )
    reg = mock.Mock()
    reg.get.return_value = SimpleNamespace(token_path=str(tmp_path / "tok.json"))
    with mock.patch.object(google_setup.GoogleRegistry, "load", return_value=reg), \
         mock.patch.object(google_setup, "_build_flow", return_value=flow) as bf, \
         mock.patch.object(google_setup, "save_token") as st, \
         mock.patch.object(google_setup, "_fetch_userinfo", return_value={}):
        fake.do_GET()
    # The creds file is read once per request.
    assert bf.call_args.args[1] == (GOOD_CLIENT_ID, "secret")
    assert bf.call_args.kwargs["state"] == "jasper"
    assert flow.code_verifier == "verifier123"
    assert flow.fetch_token.call_args.kwargs == {"code": "abc"}
    assert st.call_args.args == (str(tmp_path / "tok.json"),)
    assert google_setup._PENDING_FLOWS.consume("nonce123") is None
    assert patched_common.restart_voice_daemon.called
    assert "Linked" in _flash(patched_common.send_see_other)


def test_a_sign_in_that_does_not_finish_changes_no_account(
    patched_common, monkeypatch, tmp_path,
):
    path = tmp_path / "accounts.json"
    token = tmp_path / "tokens" / "britt.json"
    monkeypatch.setattr(google_setup, "default_token_path_for", lambda name: str(token))
    monkeypatch.setattr(
        google_setup, "_fetch_userinfo", lambda access: {"email": "britt@example.com"},
    )
    cfg = _cfg(
        creds_path=_write_creds(tmp_path / "creds.env"), registry_path=str(path),
    )

    def files():
        return [p.read_bytes() if p.exists() else None for p in (path, token)]

    def sign_in(refresh_token, **fetch):
        before = files()
        flow = SimpleNamespace(
            authorization_url=lambda **k: ("https://accounts.google.com/", ""),
            code_verifier="v", fetch_token=mock.Mock(**fetch),
            credentials=SimpleNamespace(
                refresh_token=refresh_token, scopes=None, token_uri=None, token="",
            ),
        )
        with mock.patch.object(google_setup, "_build_flow", return_value=flow) as bf:
            _post_handler(cfg, "/start", {"name": "britt"}).do_POST()
            assert files() == before
            nonce = bf.call_args.kwargs["state"]
            _make_bound_handler(cfg, f"/callback?code=abc&state={nonce}").do_GET()

    def failed_sign_ins_change_nothing():
        before = files()
        sign_in("refused", side_effect=OSError("offline"))
        assert files() == before
        with mock.patch.object(
            google_setup.GoogleRegistry, "save", side_effect=OSError("disk"),
        ) as save:
            sign_in("refused")
        assert save.called and files() == before

    failed_sign_ins_change_nothing()
    assert files() == [None, None]

    sign_in("granted")
    registry = google_setup.GoogleRegistry.load(str(path))
    assert registry.default_name == "britt"
    assert registry.get("britt").email == "britt@example.com"
    assert b"granted" in token.read_bytes()

    failed_sign_ins_change_nothing()


def test_callback_exchange_failure_flash_is_redacted(patched_common, tmp_path, caplog):
    # Secrets: the token endpoint's rejection text may hold the client secret.
    cfg = _cfg(creds_path=_write_creds(tmp_path / "creds.env"))
    google_setup._PENDING_FLOWS.add("nonce123", ("jasper", "verifier123"))
    fake = _make_bound_handler(cfg, "/callback?code=abc&state=nonce123")
    leaked = "GOCSPX-fakefake1234"
    with mock.patch.object(google_setup.GoogleRegistry, "load",
                           return_value=mock.Mock()), \
        mock.patch.object(
            google_setup, "_build_flow",
            side_effect=RuntimeError(f"400 invalid_client: client_secret={leaked}"),
    ), caplog.at_level(
        logging.WARNING, logger="jasper.web.google_setup"
    ):
        fake.do_GET()

    assert patched_common.send_see_other.call_args.args[1] == "./"
    assert leaked not in _flash(patched_common.send_see_other)
    assert not leaked_lines(caplog, leaked)
    assert not patched_common.restart_voice_daemon.called


def test_callback_rejects_unknown_state_without_exchange(patched_common, tmp_path):
    # CSRF guard: this state was never issued.
    cfg = _cfg(creds_path=_write_creds(tmp_path / "creds.env"))
    fake = _make_bound_handler(cfg, "/callback?code=abc&state=forged")
    with mock.patch.object(google_setup, "_build_flow") as bf:
        fake.do_GET()
        assert not bf.called
    assert not patched_common.restart_voice_daemon.called
    assert "expired" in _flash(patched_common.send_see_other)


def test_callback_with_error_redirects_without_exchange(patched_common):
    fake = _make_bound_handler(_cfg(), "/callback?error=access_denied")
    with mock.patch.object(google_setup, "_build_flow") as bf:
        fake.do_GET()
        assert not bf.called
    assert patched_common.send_see_other.called


def test_callback_with_long_error_caps_the_flash_cookie():
    # An unauthenticated GET can carry any ?error= value, which must not inflate
    # the Set-Cookie header. `send_see_other` is unpatched, so the real cookie
    # code runs.
    fake = _make_bound_handler(_cfg(), "/callback?error=" + "x" * 2000)
    with mock.patch.object(google_setup, "_build_flow") as bf:
        fake.do_GET()
        assert not bf.called
    cookie = next(v for n, v in fake.response_headers if n == "Set-Cookie")
    flash = urllib.parse.unquote(cookie.split(";", 1)[0].split("=", 1)[1])
    assert len(flash) <= len("danger:Google returned error: ") + web_common._FLASH_DETAIL_CAP


@pytest.fixture()
def userinfo_servers():
    """A server that 302s to a second server, and the second server's request log:
    an empty log proves the bearer never rode the second hop. `/<n>` serves n
    bytes of JSON padding."""
    hits: list[dict] = []

    def _serve(handler_cls):
        srv = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
        Thread(target=srv.serve_forever, daemon=True).start()
        return srv

    class _Sink(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):  # noqa: N802
            hits.append({k.lower(): v for k, v in self.headers.items()})
            body = b'{"email": "a@b.c", "pad": "%s"}' % (
                b"x" * max(0, int(self.path.lstrip("/") or 0))
            )
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    sink = _serve(_Sink)
    sink_url = f"http://127.0.0.1:{sink.server_address[1]}/0"

    class _Redirector(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):  # noqa: N802
            self.send_response(302)
            self.send_header("Location", sink_url)
            self.send_header("Content-Length", "0")
            self.end_headers()

    redirector = _serve(_Redirector)
    yield f"http://127.0.0.1:{redirector.server_address[1]}/", sink_url, hits
    for each in (redirector, sink):
        each.shutdown()
        each.server_close()


def test_the_userinfo_bearer_never_rides_a_redirect(
    monkeypatch, userinfo_servers,
):
    """urllib replays every request header onto a redirect, so following one
    would hand the access token to the host the reply named."""
    redirect_url, _, hits = userinfo_servers
    monkeypatch.setattr(google_setup, "_USERINFO_URI", redirect_url)

    assert google_setup._fetch_userinfo("ya29.secret-access-token") == {}
    assert hits == []


def test_an_oversized_userinfo_reply_is_not_decoded(
    monkeypatch, userinfo_servers,
):
    """A body past the cap must not be read whole onto a 415 MB box."""
    _, sink_url, _ = userinfo_servers
    base = sink_url.rsplit("/", 1)[0]
    cap = google_setup._USERINFO_MAX_BYTES

    monkeypatch.setattr(google_setup, "_USERINFO_URI", f"{base}/0")
    assert google_setup._fetch_userinfo("ya29.token")["email"] == "a@b.c"

    monkeypatch.setattr(google_setup, "_USERINFO_URI", f"{base}/{cap}")
    assert google_setup._fetch_userinfo("ya29.token") == {}
