# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import asyncio
import json
import logging
import os
import stat
from pathlib import Path

import httpx
import pytest

from jasper.tools import google_creds as gc
from jasper.tools.calendar import make_calendar_tools
from jasper.tools.gmail import make_gmail_tools
from jasper.tools.google_creds import (
    GoogleAccount,
    GoogleClients,
    GoogleRegistry,
    default_token_path_for,
    load_credentials,
    save_token,
    valid_access_token,
)
from jasper.tools.registry import DEFAULT_TOOL_TIMEOUT_SEC
from tests._google_client_fakes import make_google_clients
from tests._log_events import event_fields, leaked_lines


# --- helpers ------------------------------------------------------


# --- registry round-trip ------------------------------------------


def test_registry_load_missing_returns_empty():
    r = GoogleRegistry.load("/nonexistent/google_accounts.json")
    assert r.accounts == []
    assert r.default_name == ""


def test_registry_round_trip(tmp_path):
    path = str(tmp_path / "accounts.json")
    r = GoogleRegistry(path=path)
    r.add_or_update(
        GoogleAccount(name="jasper", email="user@example.com",
                      display_name="Jasper Curry"),
        make_default=True,
    )
    r.add_or_update(GoogleAccount(name="brittany"))
    r.save()

    r2 = GoogleRegistry.load(path)
    assert len(r2.accounts) == 2
    assert r2.default_name == "jasper"
    assert r2.get("jasper").email == "user@example.com"
    assert r2.get("jasper").display_name == "Jasper Curry"
    # default_token_path_for fills in when the caller didn't specify
    assert r2.get("brittany").token_path.endswith("brittany.json")


def test_registry_save_cleans_tempfile_if_publish_fails(tmp_path, monkeypatch):
    path = str(tmp_path / "accounts.json")
    registry = GoogleRegistry(
        accounts=[GoogleAccount(name="jasper")],
        default_name="jasper",
        path=path,
    )

    def fail_replace(_source, _target):
        raise OSError("publish failed")

    monkeypatch.setattr(os, "replace", fail_replace)
    with pytest.raises(OSError, match="publish failed"):
        registry.save()

    assert list(tmp_path.iterdir()) == []


def test_registry_default_falls_back_to_first_account_when_unset():
    r = GoogleRegistry()
    r.add_or_update(GoogleAccount(name="jasper"))
    r.add_or_update(GoogleAccount(name="brittany"))
    # First add_or_update sets default; remove default and verify
    # default() falls through to the first remaining account.
    r.default_name = ""
    assert r.default() is not None
    assert r.default().name == "jasper"


def test_default_token_path_blocks_traversal():
    p = default_token_path_for("alice/../etc/passwd")
    assert "/etc/passwd" not in p
    # The token tree lives in the jasper-secrets compartment.
    assert p.startswith("/var/lib/jasper-secrets/google/tokens/")
    assert p.endswith(".json")


def test_add_or_update_preserves_existing_email_when_arg_blank():
    """Re-running OAuth (e.g. user revokes + re-links) shouldn't blow
    away a previously-fetched email/display_name."""
    r = GoogleRegistry()
    r.add_or_update(
        GoogleAccount(name="jasper", email="user@example.com",
                      display_name="Jasper Curry"),
        make_default=True,
    )
    r.add_or_update(GoogleAccount(name="jasper", token_path="/new/path.json"))
    a = r.get("jasper")
    assert a.token_path == "/new/path.json"
    assert a.email == "user@example.com"
    assert a.display_name == "Jasper Curry"


# --- token I/O ----------------------------------------------------


def test_save_token_refuses_empty_refresh_token(tmp_path):
    path = str(tmp_path / "tok.json")
    with pytest.raises(ValueError, match="refresh_token"):
        save_token(path, refresh_token="")


def test_save_token_writes_mode_0640(tmp_path):
    path = str(tmp_path / "tok.json")
    save_token(
        path,
        refresh_token="1//0gFAKE",
        scopes=["https://www.googleapis.com/auth/gmail.readonly"],
    )
    st = os.stat(path)
    # 0o640: group-`jasper-secrets` read so jasper-voice + jasper-web can read this
    # OAuth refresh token — the setgid jasper-secrets dir outside StateDirectory,
    # not a StateDirectory chown. NO world read (the token is still a secret).
    assert stat.S_IMODE(st.st_mode) == 0o640
    payload = json.loads(Path(path).read_text())
    # The CLIENT_ID/SECRET fields are intentionally NOT persisted —
    # they live in the env file and are recombined at load time.
    assert "client_id" not in payload
    assert "client_secret" not in payload
    assert payload["refresh_token"] == "1//0gFAKE"
    assert payload["token_uri"].endswith("/token")
    assert payload["scopes"] == ["https://www.googleapis.com/auth/gmail.readonly"]


_STATE_AND_SECRETS_SH = (
    Path(__file__).resolve().parents[1]
    / "deploy/lib/install/state-and-secrets.sh"
)


def test_install_creates_google_dir_setgid():
    """The Google tree's group access (so non-root voice + web can read/write OAuth tokens) is
    set authoritatively by install as root, setgid so tokens the /assistant/google/ wizard writes
    inherit the group directly."""
    sh = _STATE_AND_SECRETS_SH.read_text()
    assert "install -d -m 2770 -g jasper-secrets" in sh and "google" in sh, (
        "state-and-secrets.sh must create the jasper-secrets Google tree setgid + "
        "group jasper-secrets (install -d -m 2770 -g jasper-secrets ...)"
    )


def test_save_token_atomic_replace_on_existing_file(tmp_path):
    path = str(tmp_path / "tok.json")
    save_token(path, refresh_token="first")
    save_token(path, refresh_token="second")
    payload = json.loads(Path(path).read_text())
    assert payload["refresh_token"] == "second"
    # No leftover tempfile of any name — atomic_write_json's mkstemp uses a
    # random suffix, so the directory holds only the published token file.
    assert [p.name for p in tmp_path.iterdir()] == ["tok.json"]


# --- credential loading -------------------------------------------


async def _refresh(account, reply) -> str | None:
    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as http:
        return await load_credentials(
            account, client_id="cid", client_secret="CLIENT-SECRET", http=http,
        )


def _linked_account(tmp_path) -> GoogleAccount:
    path = tmp_path / "tok.json"
    save_token(str(path), refresh_token="REFRESH-TOKEN")
    return GoogleAccount(name="jasper", token_path=str(path))


@pytest.mark.parametrize("content", [
    None,
    "{not valid json",
    json.dumps({"token_uri": gc.GOOGLE_TOKEN_URI, "scopes": []}),
])
async def test_load_credentials_without_a_usable_token_file_asks_google_nothing(
    tmp_path, content,
):
    path = tmp_path / "tok.json"
    if content is not None:
        path.write_text(content)
    account = GoogleAccount(name="jasper", token_path=str(path))
    assert await _refresh(account, lambda request: pytest.fail("no request expected")) is None


async def test_load_credentials_trades_the_refresh_token_for_an_access_token(tmp_path):
    requests = []

    def reply(request):
        requests.append(request)
        return httpx.Response(200, json={"access_token": "ACCESS-TOKEN", "expires_in": 3599})

    assert await _refresh(_linked_account(tmp_path), reply) == "ACCESS-TOKEN"
    [request] = requests
    assert (request.method, str(request.url)) == ("POST", gc.GOOGLE_TOKEN_URI)
    assert dict(httpx.QueryParams(request.content.decode())) == {
        "grant_type": "refresh_token",
        "client_id": "cid",
        "client_secret": "CLIENT-SECRET",
        "refresh_token": "REFRESH-TOKEN",
        "scope": " ".join(gc.GOOGLE_SCOPES),
    }


@pytest.mark.parametrize("status, error, logged", [
    (400, "invalid_grant", "invalid_grant"),
    (401, "REFRESH-TOKEN", "other"),
    (403, {"code": 403, "message": "REFRESH-TOKEN"}, "other"),
])
async def test_a_refused_refresh_logs_the_code_and_no_secret(
    tmp_path, caplog, status, error, logged,
):
    def reply(request):
        return httpx.Response(status, json={
            "error": error, "error_description": request.content.decode(),
        })

    with caplog.at_level(logging.DEBUG):
        assert await _refresh(_linked_account(tmp_path), reply) is None

    fields = event_fields(caplog, "google_creds.refresh_failed")
    assert (fields["status"], fields["error"]) == (str(status), logged)
    for secret in ("CLIENT-SECRET", "REFRESH-TOKEN"):
        assert not leaked_lines(caplog, secret)


def _unreachable(request):
    raise httpx.ConnectTimeout("slow")


def _broken(request):
    return httpx.Response(503, json={
        "error": "internal_failure", "error_description": "REFRESH-TOKEN",
    })


@pytest.mark.parametrize("reply", [_unreachable, _broken])
async def test_an_unreachable_google_is_not_a_reason_to_link_again(
    tmp_path, caplog, reply,
):
    clients = GoogleClients(
        registry=GoogleRegistry(), client_id="cid", client_secret="CLIENT-SECRET",
        transport=httpx.MockTransport(reply),
    )
    clients.registry.add_or_update(_linked_account(tmp_path), make_default=True)

    with caplog.at_level(logging.DEBUG):
        out = await make_calendar_tools(clients, "http://jts.local/assistant/google/")[0]()

    assert out["ok"] is False
    assert "setup_url" not in out
    for secret in ("CLIENT-SECRET", "REFRESH-TOKEN"):
        assert not leaked_lines(caplog, secret)


def test_valid_access_token_is_none_when_google_cannot_be_reached(tmp_path, monkeypatch):
    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client(
        transport=httpx.MockTransport(_unreachable), **kwargs,
    ))
    assert valid_access_token(
        _linked_account(tmp_path), client_id="cid", client_secret="CLIENT-SECRET",
    ) is None


# --- GoogleClients accessor ---------------------------------------


def test_resolve_account_default_when_arg_empty():
    r = GoogleRegistry()
    r.add_or_update(GoogleAccount(name="jasper"), make_default=True)
    r.add_or_update(GoogleAccount(name="brittany"))
    clients = GoogleClients(registry=r, client_id="x", client_secret="y")
    assert clients.resolve_account("") == "jasper"


def test_resolve_account_unknown_returns_none():
    r = GoogleRegistry()
    r.add_or_update(GoogleAccount(name="jasper"), make_default=True)
    clients = GoogleClients(registry=r, client_id="x", client_secret="y")
    assert clients.resolve_account("frank") is None


def test_resolve_account_named_match():
    r = GoogleRegistry()
    r.add_or_update(GoogleAccount(name="jasper"), make_default=True)
    r.add_or_update(GoogleAccount(name="brittany"))
    clients = GoogleClients(registry=r, client_id="x", client_secret="y")
    assert clients.resolve_account("brittany") == "brittany"


def test_list_account_names_in_insertion_order():
    r = GoogleRegistry()
    r.add_or_update(GoogleAccount(name="jasper"), make_default=True)
    r.add_or_update(GoogleAccount(name="brittany"))
    clients = GoogleClients(registry=r, client_id="x", client_secret="y")
    assert clients.list_account_names() == ["jasper", "brittany"]


def test_default_account_name_empty_registry_returns_none():
    clients = GoogleClients(
        registry=GoogleRegistry(), client_id="x", client_secret="y",
    )
    assert clients.default_account_name() is None


@pytest.mark.parametrize("make_tools, index, args", [
    (make_gmail_tools, 0, ()),
    (make_gmail_tools, 1, ("thread-1",)),
    (make_calendar_tools, 0, ()),
    (make_calendar_tools, 1, ()),
])
async def test_a_stalled_google_ends_the_tool_call_in_bounded_time(
    monkeypatch, make_tools, index, args,
):
    async def stalled(request):
        await asyncio.Event().wait()

    monkeypatch.setattr(gc, "_TIMEOUT_SEC", 0.02)
    clients = make_google_clients(monkeypatch, google=stalled)

    async with asyncio.timeout(2):
        out = await make_tools(clients)[index](*args)

    assert out["ok"] is False


def test_the_call_bound_ends_before_the_tool_slot_is_lost():
    assert gc._TIMEOUT_SEC < DEFAULT_TOOL_TIMEOUT_SEC
