# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import json
import logging
import subprocess
import sys
import threading
import time
from unittest.mock import AsyncMock, MagicMock

import pytest
import requests

from jasper.local_sources import spotify_router
from jasper.local_sources.spotify_accounts import Account, Registry
from jasper.local_sources.spotify_router import (
    ACCOUNT_ERROR,
    ACCOUNT_NEEDS_OAUTH,
    ACCOUNT_OK,
    ACCOUNT_REVOKED,
    SPOTIFY_SCOPE,
    AccountClient,
    AccountStatus,
    BuildResult,
    Router,
    airplay_client_name,
    build_clients,
    build_router,
)
from jasper.platform.busctl import BusctlResult
from tests._log_events import event_records


def _playing(title: str = "Hey Jude", is_playing: bool = True) -> dict:
    return {"is_playing": is_playing, "item": {"name": title}}


def _router(default: str = "jasper", **playbacks) -> Router:
    """One client per account. A list is the answers in order; the rest repeat."""
    clients = {}
    for name, answers in playbacks.items():
        call = MagicMock(side_effect=answers) if isinstance(answers, list) else MagicMock(return_value=answers)
        clients[name] = AccountClient(account=Account(name=name), sp=MagicMock(current_playback=call))
    return Router(clients=clients, default_name=default)


def _asked(router: Router) -> int:
    return sum(client.sp.current_playback.call_count for client in router.clients.values())


# --- which account sends the AirPlay track ---------------------------------------------


@pytest.mark.parametrize(("playbacks", "default", "chosen", "asked"), [
    ({"jasper": _playing(), "brittany": _playing("Float On", False)}, "jasper", "jasper", 2),
    # The two services write a title with other case and punctuation.
    ({"jasper": _playing("HEY JUDE!")}, "jasper", "jasper", 1),
    # Paused mid-AirPlay, then "next".
    ({"jasper": _playing(is_playing=False)}, "jasper", "jasper", 1),
    # The one that plays is the sender; if both do, the default.
    ({"jasper": _playing(is_playing=False), "brittany": _playing()}, "jasper", "brittany", 2),
    ({"jasper": _playing(), "brittany": _playing()}, "brittany", "brittany", 2),
    ({"jasper": _playing(), "brittany": _playing()}, "guest", "jasper", 2),
    # An empty answer or an error is a hiccup of the API.
    ({"jasper": [None, _playing()]}, "jasper", "jasper", 2),
    ({"jasper": [RuntimeError("connection reset"), _playing()]}, "jasper", "jasper", 2),
    ({"jasper": None}, "jasper", None, 3),
    # Another track is a sender that is not Spotify: no retry, so DACP goes on.
    ({"jasper": _playing("Some Other Track")}, "jasper", None, 1),
    ({}, "", None, 0),
], ids=["title", "normalised", "paused", "who-plays", "default", "no-default", "empty-once", "error-once", "always-empty",
        "not-spotify", "no-accounts"])
async def test_the_account_with_the_airplay_title_is_the_sender(monkeypatch, playbacks, default, chosen, asked):
    monkeypatch.setattr(spotify_router, "_RETRY_BACKOFF_SEC", (0.0, 0.0))
    router = _router(default, **playbacks)
    found = await router.resolve_for_transport("Jasper's iPhone", "Hey Jude")
    assert found is router.clients.get(chosen)
    assert _asked(router) == asked


async def test_a_sender_is_asked_about_once_per_track():
    router = _router(jasper=_playing(), brittany=_playing("Float On"))
    for sender, title, asked in (
            ("Jasper's iPhone", "Hey Jude", 2), ("Jasper's iPhone", "Hey Jude", 2),
            ("Brittany's iPhone", "Hey Jude", 4), ("Brittany's iPhone", "Float On", 6),
            # Nothing to match on.
            ("", "Float On", 6), ("Brittany's iPhone", "", 6)):
        found = await router.resolve_for_transport(sender, title)
        assert _asked(router) == asked
        assert found is (router.clients[{"Hey Jude": "jasper", "Float On": "brittany"}[title]]
                         if sender and title else None)


@pytest.mark.parametrize(("playbacks", "default", "chosen"), [
    ({"jasper": None, "brittany": {"is_playing": True}}, "jasper", "brittany"),
    ({"jasper": None, "brittany": None}, "brittany", "brittany"),
    ({"jasper": None, "brittany": None}, "guest", "jasper"),
    ({}, "", None),
])
async def test_a_cold_start_uses_the_account_that_plays_or_the_default(playbacks, default, chosen):
    router = _router(default, **playbacks)
    assert await router.active(airplay_active=False) is router.clients.get(chosen)


async def test_devices_named_a_wedged_account_does_not_block_the_others():
    release = threading.Event()

    def hang():
        release.wait(timeout=10.0)
        return {"devices": []}

    speaker = {"name": "JTS", "id": "jts-1"}
    clients = {name: AccountClient(account=Account(name=name), sp=MagicMock(devices=devices)) for name, devices in (
        ("hung", hang), ("other", lambda: {"devices": [{"name": "Phone", "id": "p1"}]}),
        ("good", lambda: {"devices": [speaker]}))}
    started = time.monotonic()
    try:
        matches = await Router(clients=clients, default_name="good").devices_named("JTS", timeout=0.05)
    finally:
        release.set()
    assert time.monotonic() - started < 1.0
    assert matches == [(clients["good"], speaker)]


# --- a router without clients builds itself again -------------------------------------------


class _Rebuild:
    """A rebuild_fn; it returns or raises ``result``."""

    def __init__(self, result: BuildResult | Exception) -> None:
        self.result = result
        self.calls = 0

    def __call__(self) -> BuildResult:
        self.calls += 1
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


REVOKED = BuildResult(clients={}, statuses=[AccountStatus("jasper", ACCOUNT_REVOKED, "revoked")])


async def test_a_new_link_in_the_wizard_recovers_without_a_restart():
    linked = _router(brittany=_playing()).clients
    rebuild = _Rebuild(BuildResult(linked, [AccountStatus("brittany", ACCOUNT_OK)], default_name="brittany"))
    router = Router(clients={}, default_name="jasper", rebuild_fn=rebuild)
    for _ in range(2):
        assert await router.refresh_if_empty() is True
    assert (router.clients, router.default_name, router.statuses[0].state) == (linked, "brittany", ACCOUNT_OK)
    # A router with clients has nothing to refresh, with or without the cooldown.
    assert await Router(linked, default_name="brittany", rebuild_fn=rebuild).refresh_if_empty() is True
    assert rebuild.calls == 1


@pytest.mark.parametrize(("result", "later", "calls"), [
    # A revoked token stays revoked: one try per cooldown.
    (REVOKED, 5.0, 1),
    (REVOKED, spotify_router._REFRESH_MIN_INTERVAL_SEC + 1.0, 2),
    # A network error may be gone already.
    (RuntimeError("transient network failure"), 5.0, 2),
], ids=["cooldown", "after-the-cooldown", "transient"])
async def test_a_failed_rebuild_is_tried_again(monkeypatch, result, later, calls):
    now = [1000.0]
    monkeypatch.setattr(spotify_router, "_now", lambda: now[0])
    rebuild = _Rebuild(result)
    router = Router(clients={}, default_name="jasper", rebuild_fn=rebuild)
    assert await router.refresh_if_empty() is False
    now[0] += later
    assert await router.refresh_if_empty() is False
    assert rebuild.calls == calls
    assert router.clients == {}
    # The tool says why from the statuses.
    assert router.statuses == (REVOKED.statuses if result is REVOKED else [])
    assert router.default_name == "jasper"


async def test_a_router_without_a_rebuild_stays_empty():
    router = Router(clients={}, default_name="jasper")
    assert await router.refresh_if_empty() is False
    assert router._last_refresh_attempt is None


@pytest.mark.parametrize(("clients", "states", "reason", "revoked"), [
    ({"jasper": None}, [ACCOUNT_OK], "", []),
    ({}, [], "no_accounts", []),
    ({}, [ACCOUNT_NEEDS_OAUTH], "needs_oauth", []),
    ({}, [ACCOUNT_OK, ACCOUNT_REVOKED, ACCOUNT_NEEDS_OAUTH, ACCOUNT_REVOKED], "revoked", ["1", "3"]),
])
def test_an_empty_router_says_why_and_names_who_must_link_again(clients, states, reason, revoked):
    router = _router(**clients)
    router.statuses = [AccountStatus(name=str(index), state=state) for index, state in enumerate(states)]
    assert router.empty_reason() == reason
    assert router.revoked_account_names() == revoked


# --- building the clients ---------------------------------------------------------------------


def _token(**fields) -> str:
    return json.dumps({"access_token": "token", "token_type": "Bearer", "expires_in": 3600,
                       "refresh_token": "refresh", "scope": SPOTIFY_SCOPE, "expires_at": 4_102_444_800, **fields})


@pytest.fixture
def registry(tmp_path) -> Registry:
    """One account whose cache file is not there yet."""
    return Registry(accounts=[Account(name="jasper", cache_path=str(tmp_path / "jasper.json"))], default_name="jasper")


def _build(registry: Registry) -> tuple[BuildResult, str]:
    result = build_clients(registry, client_id="a" * 32, redirect_uri="https://x/cb")
    (status,) = result.statuses
    assert (status.name, result.default_name) == ("jasper", "jasper")
    assert list(result.clients) == (["jasper"] if status.state == ACCOUNT_OK else [])
    return result, status.state


def test_each_account_gets_a_bounded_client_or_a_reason(registry, tmp_path):
    cache = tmp_path / "jasper.json"
    assert _build(registry)[1] == ACCOUNT_NEEDS_OAUTH
    cache.write_text("{}")
    assert _build(registry)[1] == ACCOUNT_NEEDS_OAUTH
    cache.write_text(_token())
    result, state = _build(registry)
    assert state == ACCOUNT_OK
    # spotipy has no timeout of its own, and a hung socket would block mux.
    assert result.clients["jasper"].sp.requests_timeout == spotify_router._SPOTIPY_REQUESTS_TIMEOUT_SEC


@pytest.mark.parametrize(("answer", "state"), [
    ({"error": "invalid_grant", "error_description": "Refresh token revoked"}, ACCOUNT_REVOKED),
    ({"error": "server_error", "error_description": "try later"}, ACCOUNT_ERROR),
])
def test_a_refused_refresh_of_an_expired_token_is_classified(registry, tmp_path, monkeypatch, answer, state):
    """Through the real spotipy: Spotify answers its refresh with HTTP 400."""
    (tmp_path / "jasper.json").write_text(_token(expires_at=0))

    def refuse(*_args, **_kwargs):
        response = requests.Response()
        response.status_code = 400
        response._content = json.dumps(answer).encode()
        return response

    monkeypatch.setattr("spotipy.oauth2.requests.Session.post", refuse)
    assert _build(registry)[1] == state


class _OauthError(Exception):
    """spotipy's shape: the cause is on ``error``, and str() may be empty."""

    error = "invalid_grant"


@pytest.mark.parametrize(("error", "state"), [
    (_OauthError(), ACCOUNT_REVOKED),
    (Exception("error: invalid_grant"), ACCOUNT_REVOKED),
    (Exception("Refresh token REVOKED"), ACCOUNT_REVOKED),
    (Exception("Connection timed out"), ACCOUNT_ERROR),
])
def test_classify_oauth_error(error, state):
    assert spotify_router.classify_oauth_error(error)[0] == state


def test_build_clients_builds_a_real_client_without_loading_redis(tmp_path):
    cache_path = tmp_path / "jasper.json"
    cache_path.write_text(_token())
    child = """
import json, sys
from jasper.local_sources.spotify_accounts import Account, Registry
from jasper.local_sources.spotify_router import build_clients
built = []
for accounts in ([], [Account(name="jasper", cache_path=sys.argv[1])]):
    result = build_clients(Registry(accounts=accounts), client_id="a" * 32, redirect_uri="https://x/cb")
    built.append([[s.state for s in result.statuses], "spotipy" in sys.modules, "redis.client" in sys.modules])
print(json.dumps(built))
"""
    out = subprocess.run(
        [sys.executable, "-c", child, str(cache_path)], check=True, capture_output=True, text=True).stdout
    assert json.loads(out) == [[[], False, False], [[ACCOUNT_OK], True, False]]


def test_build_router_reads_the_accounts_file_or_the_registry_it_is_given(tmp_path, monkeypatch):
    options = {"client_id": "cid", "redirect_uri": "http://127.0.0.1/callback"}
    for name in ("alice", "bob"):
        path = tmp_path / f"{name}.json"
        path.write_text(json.dumps({
            "accounts": [{"name": name, "cache_path": str(tmp_path / "none.json")}], "default": name}))
        assert build_router(accounts_path=str(path), **options).default_name == name

    monkeypatch.setattr(Registry, "load", pytest.fail)
    assert build_router(registry=Registry(accounts=[], default_name="jasper"), **options).default_name == "jasper"


# --- one warning per failure ----------------------------------------------------------------------


@pytest.fixture
def failure_log(monkeypatch, caplog) -> dict:
    caplog.set_level(logging.DEBUG, logger="jasper.local_sources.spotify_router")
    cache: dict = {}
    monkeypatch.setattr(spotify_router, "_ACCOUNT_FAILURE_LOG_CACHE", cache)
    return cache


def test_a_lasting_failure_warns_once_until_the_account_recovers(registry, tmp_path, caplog, monkeypatch, failure_log):
    """The dashboard builds the clients again at each poll."""
    now = [1000.0]
    monkeypatch.setattr(spotify_router, "_now", lambda: now[0])
    cache = tmp_path / "jasper.json"
    failure_log[("jasper2", "revoked", "", "")] = 1000.0
    warned = []
    for token, later in ((None, 5.0), (None, 5.0), (_token(), 5.0), (None, 5.0), (None, 601.0), (None, 0.0)):
        if token is None:
            cache.unlink(missing_ok=True)
        else:
            cache.write_text(token)
        caplog.clear()
        now[0] += later
        _build(registry)
        warned.append([record.levelno for name in ("spotify.account_unavailable", "spotify.account_unavailable_suppressed")
                       for record in event_records(caplog, name)])
    assert warned == [[logging.WARNING], [logging.DEBUG], [], [logging.WARNING], [logging.WARNING], [logging.DEBUG]]
    # The recovery of one account clears its own entries only.
    assert {key[0] for key in failure_log} == {"jasper", "jasper2"}


def test_an_account_that_never_recovers_cannot_fill_the_memory(failure_log):
    cap = spotify_router._ACCOUNT_FAILURE_LOG_CACHE_MAX
    details = [f"connection reset from 10.0.0.{index}:443" for index in range(cap * 3)]
    for detail in details:
        spotify_router._log_account_unavailable(Account(name="jasper"), ACCOUNT_ERROR, detail)
    assert [key[2] for key in failure_log] == details[-cap:]


# --- the AirPlay sender -------------------------------------------------------------------------------


@pytest.mark.parametrize(("result", "expected"), [
    (BusctlResult(0, b's "Jasper\'s iPhone"\n', b""), "Jasper's iPhone"),
    (BusctlResult(0, b's ""\n', b""), ""),
    (BusctlResult(0, rb's "A \"quoted\" name"', b""), r'A \"quoted\" name'),
    (BusctlResult(0, b"malformed", b""), ""),
    (BusctlResult(1, b's "denied"', b"denied"), ""),
    (None, ""),
])
async def test_airplay_client_name_from_busctl(monkeypatch, result, expected):
    busctl = AsyncMock(return_value=result)
    monkeypatch.setattr(spotify_router, "run_busctl", busctl)
    assert await airplay_client_name() == expected
    busctl.assert_awaited_once_with(
        "get-property", "org.gnome.ShairportSync", "/org/gnome/ShairportSync",
        "org.gnome.ShairportSync.RemoteControl", "ClientName", timeout=2.0)
