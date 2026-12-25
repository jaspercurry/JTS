# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Routes Spotify commands to the right household account.

- **Transport commands** (next/prev/pause/resume) use `resolve_for_transport`:
  each account's `current_playback.item.name` is matched against shairport's
  MPRIS `xesam:title`, and the command goes to whoever is playing that song.
- **Cold-start commands** (`spotify_play "X"`) use `active()`: no track is in
  flight, so take the first account that is playing, then the default account.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import sys
import time
import types
from dataclasses import dataclass, field
from typing import Any, Callable

from jasper.local_sources.spotify_accounts import (
    Account, Registry, build_cache_handler, registry_path,
)
from jasper.platform.busctl import run_busctl
from jasper.platform.log_event import log_event
from jasper.local_sources.source_state import GNOME_DEST, GNOME_PATH, GNOME_REMOTE_IFACE
from jasper.local_sources.spotify_routing import normalise

logger = logging.getLogger("jasper.spotify_router")

SPOTIFY_SCOPE = (
    "user-modify-playback-state user-read-playback-state "
    "user-read-currently-playing user-read-private "
    "playlist-read-private playlist-read-collaborative"
)

# spotipy's default is no timeout, so a hung Spotify socket would block the
# calling thread forever.
_SPOTIPY_REQUESTS_TIMEOUT_SEC = 4.0

# Per account; read at call time, not baked into a default argument, so tests can
# monkeypatch it.
DEVICES_TIMEOUT_SEC = 5.0

# A cached session-to-account decision expires after this even if nothing changed.
_CACHE_TTL_SEC = 3600.0

# Spotify's `current_playback` is eventually consistent: an actively playing
# session can briefly return None, especially right after a track change or a
# device handoff. Retry only when no account returned data; a real row that does
# not match is a non-Spotify sender, and a retry only delays the DACP fallback.
_RETRY_BACKOFF_SEC = (0.20, 0.40)  # 2 retries, ~600ms total worst case

# Minimum gap between Router.refresh_if_empty attempts that ran and found no
# usable client. A revoked account recovers only by a re-link in the wizard, so
# retrying on every voice command would just hammer Spotify's /api/token.
_REFRESH_MIN_INTERVAL_SEC = 30.0

# build_clients is called from several long-lived daemons, and a revoked token is a
# persistent state: WARN once per account/state/detail window, repeats at DEBUG.
# A return to ACCOUNT_OK drops the account's entries, so a later failure logs at
# WARNING again. The cap is for an account that never recovers but keeps emitting
# ACCOUNT_ERROR with varying detail (ports, request ids), each a new key.
_ACCOUNT_FAILURE_LOG_INTERVAL_SEC = 600.0
_ACCOUNT_FAILURE_LOG_CACHE_MAX = 128
_ACCOUNT_FAILURE_LOG_CACHE: dict[tuple[str, str, str, str], float] = {}


def _evict_failure_log_cache(account_name: str) -> None:
    to_drop = [k for k in _ACCOUNT_FAILURE_LOG_CACHE if k[0] == account_name]
    for k in to_drop:
        del _ACCOUNT_FAILURE_LOG_CACHE[k]


def _cap_failure_log_cache() -> None:
    """Drop oldest entries (a dict keeps insertion order) down to the cap."""
    while len(_ACCOUNT_FAILURE_LOG_CACHE) > _ACCOUNT_FAILURE_LOG_CACHE_MAX:
        oldest = next(iter(_ACCOUNT_FAILURE_LOG_CACHE))
        del _ACCOUNT_FAILURE_LOG_CACHE[oldest]


def _now() -> float:
    """Wrapped so tests can mock the cooldown clock without moving asyncio's
    event-loop clock, which also calls `time.monotonic`."""
    return time.monotonic()


def _log_account_unavailable(
    account: Account,
    state: str,
    detail: str,
    *,
    cache_path: str = "",
) -> None:
    key = (account.name, state, detail, cache_path)
    now = _now()
    last = _ACCOUNT_FAILURE_LOG_CACHE.get(key)
    fields = {
        "account": account.name,
        "state": state,
        "reason": detail,
    }
    if cache_path:
        fields["cache_path"] = cache_path
    remaining = 0.0 if last is None else _ACCOUNT_FAILURE_LOG_INTERVAL_SEC - (
        now - last
    )
    if last is None or remaining <= 0:
        _ACCOUNT_FAILURE_LOG_CACHE[key] = now
        _cap_failure_log_cache()
        log_event(
            logger,
            "spotify.account_unavailable",
            level=logging.WARNING,
            fields={
                **fields,
                "repeat_suppression_sec": int(_ACCOUNT_FAILURE_LOG_INTERVAL_SEC),
            },
        )
        return
    log_event(
        logger,
        "spotify.account_unavailable_suppressed",
        level=logging.DEBUG,
        fields={**fields, "remaining_sec": round(max(0.0, remaining), 1)},
    )


@dataclass
class AccountClient:
    account: Account
    sp: Any  # spotipy.Spotify, but kept loose for testability


# Per-account states; the wizard and the voice tool pick their message from these.
ACCOUNT_OK = "ok"                  # cache present, refresh succeeded
ACCOUNT_NEEDS_OAUTH = "needs_oauth"  # no cache file, or an empty one
ACCOUNT_REVOKED = "revoked"        # cache present, refresh got invalid_grant
ACCOUNT_ERROR = "error"            # other failure (network, etc.)


@dataclass
class AccountStatus:
    name: str
    state: str  # one of ACCOUNT_OK / _NEEDS_OAUTH / _REVOKED / _ERROR
    detail: str = ""


@dataclass
class BuildResult:
    clients: dict[str, AccountClient]
    statuses: list[AccountStatus]
    # Carried here so Router.refresh_if_empty follows a default the wizard changed.
    default_name: str = ""


def _classify_oauth_error(exc: BaseException) -> tuple[str, str]:
    """Map a spotipy/refresh exception to (state, detail).

    invalid_grant is Spotify's answer for a revoked, expired or superseded refresh
    token. Reads the structured `.error` of spotipy's SpotifyOauthError first, then
    the rendered text."""
    error_attr = getattr(exc, "error", None)
    if isinstance(error_attr, str) and error_attr.lower() == "invalid_grant":
        return ACCOUNT_REVOKED, "refresh token revoked — re-link required"
    msg = str(exc)
    low = msg.lower()
    if "invalid_grant" in low or "revoked" in low:
        return ACCOUNT_REVOKED, "refresh token revoked — re-link required"
    return ACCOUNT_ERROR, msg[:200]


def build_clients(
    registry: Registry,
    *,
    client_id: str,
    redirect_uri: str,
) -> BuildResult:
    """Build a spotipy.Spotify client per registered account.

    Uses PKCE (no client secret). Refresh tokens issued via the legacy Code+Secret
    flow will fail to refresh under PKCE: those accounts need a re-link in the
    wizard at http://jts.local/spotify/.
    """
    if not registry.accounts:
        return BuildResult(clients={}, statuses=[], default_name=registry.default_name)

    # spotipy imports redis only for this exception, in a cache handler JTS
    # does not use. The real package costs each daemon about 6 MB.
    redis_stub = types.ModuleType("redis")
    setattr(redis_stub, "RedisError", Exception)
    sys.modules.setdefault("redis", redis_stub)
    # Lazy so the module imports in test environments without the spotipy wheel.
    import spotipy
    from spotipy.oauth2 import SpotifyPKCE

    clients: dict[str, AccountClient] = {}
    statuses: list[AccountStatus] = []
    for account in registry.accounts:
        cache_path = account.cache_path
        if cache_path and not os.path.exists(cache_path):
            detail = "no cached token — not yet OAuthed"
            _log_account_unavailable(
                account, ACCOUNT_NEEDS_OAUTH, detail, cache_path=cache_path,
            )
            statuses.append(AccountStatus(
                name=account.name,
                state=ACCOUNT_NEEDS_OAUTH,
                detail=detail,
            ))
            continue
        try:
            auth = SpotifyPKCE(
                client_id=client_id,
                redirect_uri=redirect_uri,
                scope=SPOTIFY_SCOPE,
                # cache_handler, not cache_path: see build_cache_handler.
                cache_handler=build_cache_handler(cache_path),
                open_browser=False,
            )
            # Surfaces OAuth trouble now rather than on the first voice command:
            # get_cached_token refreshes an expired token, and a revoked
            # refresh_token raises SpotifyOauthError(invalid_grant) there.
            token = auth.get_cached_token()
            if not token:
                detail = "cache unreadable or empty"
                _log_account_unavailable(account, ACCOUNT_NEEDS_OAUTH, detail)
                statuses.append(AccountStatus(
                    name=account.name,
                    state=ACCOUNT_NEEDS_OAUTH,
                    detail=detail,
                ))
                continue
            sp = spotipy.Spotify(
                auth_manager=auth,
                requests_timeout=_SPOTIPY_REQUESTS_TIMEOUT_SEC,
            )
            clients[account.name] = AccountClient(account=account, sp=sp)
            statuses.append(AccountStatus(name=account.name, state=ACCOUNT_OK))
            _evict_failure_log_cache(account.name)
        except Exception as e:  # noqa: BLE001
            state, detail = _classify_oauth_error(e)
            _log_account_unavailable(account, state, detail)
            statuses.append(AccountStatus(
                name=account.name, state=state, detail=detail,
            ))
    return BuildResult(
        clients=clients, statuses=statuses,
        default_name=registry.default_name,
    )


_CLIENT_NAME_RE = re.compile(r'^s\s+"((?:[^"\\]|\\.)*)"$')


async def airplay_client_name() -> str:
    """Read the connected sender name; "" when AirPlay is inactive or the property
    cannot be read."""
    result = await run_busctl(
        "get-property", GNOME_DEST, GNOME_PATH, GNOME_REMOTE_IFACE, "ClientName",
        timeout=2.0,
    )
    if result is None or result.returncode != 0:
        return ""
    m = _CLIENT_NAME_RE.search(result.stdout.decode(errors="replace").strip())
    return m.group(1) if m else ""


@dataclass
class _CachedDecision:
    client_name: str
    mpris_title_norm: str
    account_name: str
    cached_at: float


@dataclass
class Router:
    """Picks the active AccountClient for the current voice command.

    With a `rebuild_fn`, `refresh_if_empty()` reruns the build, so a re-link via
    the wizard recovers without a daemon restart.
    """
    clients: dict[str, AccountClient]
    default_name: str
    statuses: list[AccountStatus] = field(default_factory=list)
    rebuild_fn: Callable[[], BuildResult] | None = field(default=None, repr=False)
    # None, not 0.0, for "never attempted": time.monotonic() near process start is
    # below the interval, so 0.0 would throttle the very first refresh.
    _last_refresh_attempt: float | None = field(
        default=None, init=False, repr=False,
    )
    _cache: _CachedDecision | None = field(default=None, init=False, repr=False)

    async def refresh_if_empty(self) -> bool:
        """Rerun the build when `clients` is empty; True iff it is non-empty after.

        Rate-limited to once per `_REFRESH_MIN_INTERVAL_SEC`, but a `rebuild_fn`
        that raises does NOT advance the timestamp: the cooldown throttles
        persistent failures (revoked tokens), and a transient network or 5xx error
        should be retried by the next voice command.
        """
        if self.clients:
            return True
        if self.rebuild_fn is None:
            return False
        now = _now()
        if (
            self._last_refresh_attempt is not None
            and now - self._last_refresh_attempt < _REFRESH_MIN_INTERVAL_SEC
        ):
            return bool(self.clients)
        try:
            result = await asyncio.to_thread(self.rebuild_fn)
        except Exception as e:  # noqa: BLE001
            logger.warning("router: rebuild_fn raised: %s", e)
            return False
        self._last_refresh_attempt = now
        # Also on an empty result, so the tool layer sees the latest per-account
        # reason.
        self.statuses = result.statuses
        if result.default_name:
            self.default_name = result.default_name
        if result.clients:
            self.clients = result.clients
            logger.info(
                "router: lazy rebuild succeeded with %d client(s): %s",
                len(result.clients), sorted(result.clients.keys()),
            )
            return True
        logger.info(
            "router: lazy rebuild produced no clients (statuses=%s)",
            [(s.name, s.state) for s in result.statuses],
        )
        return False

    def empty_reason(self) -> str:
        """Why `clients` is empty; "" when it is not. The voice tool picks its
        message from this.

          "revoked"     — at least one account has a revoked token
          "needs_oauth" — accounts registered, no usable token
          "no_accounts" — registry empty"""
        if self.clients:
            return ""
        if not self.statuses:
            return "no_accounts"
        if any(s.state == ACCOUNT_REVOKED for s in self.statuses):
            return "revoked"
        return "needs_oauth"

    def revoked_account_names(self) -> list[str]:
        """Accounts whose tokens were revoked at the last build, so the spoken
        error can name whose account to re-link."""
        return [s.name for s in self.statuses if s.state == ACCOUNT_REVOKED]

    async def resolve_for_transport(
        self, client_name: str, mpris_title: str
    ) -> AccountClient | None:
        """Return the account playing AirPlay's current title, or None: the caller
        should then fall back (DACP for non-Spotify senders, or surface an error).

        Cached by `(client_name, normalised title)` for `_CACHE_TTL_SEC`; retried
        as `_RETRY_BACKOFF_SEC` says.
        """
        if not self.clients:
            return None
        if not (client_name and mpris_title):
            return None

        title_norm = normalise(mpris_title)

        cached = self._cache
        if (
            cached is not None
            and cached.client_name == client_name
            and cached.mpris_title_norm == title_norm
            and (time.monotonic() - cached.cached_at) < _CACHE_TTL_SEC
            and cached.account_name in self.clients
        ):
            logger.debug(
                "router: cache hit — sender=%r title=%r → account=%s",
                client_name, mpris_title, cached.account_name,
            )
            return self.clients[cached.account_name]

        chosen: AccountClient | None = None
        for attempt in range(len(_RETRY_BACKOFF_SEC) + 1):
            chosen, retry_advised = await self._probe_and_match(
                client_name, mpris_title, title_norm,
            )
            if chosen is not None or not retry_advised:
                break
            if attempt < len(_RETRY_BACKOFF_SEC):
                backoff = _RETRY_BACKOFF_SEC[attempt]
                logger.info(
                    "router: title-match empty for sender=%r title=%r — "
                    "retrying in %dms (attempt %d/%d)",
                    client_name, mpris_title,
                    int(backoff * 1000), attempt + 1, len(_RETRY_BACKOFF_SEC),
                )
                await asyncio.sleep(backoff)

        if chosen is not None:
            self._cache = _CachedDecision(
                client_name=client_name,
                mpris_title_norm=title_norm,
                account_name=chosen.account.name,
                cached_at=time.monotonic(),
            )
        return chosen

    async def _probe_and_match(
        self, client_name: str, mpris_title: str, title_norm: str,
    ) -> tuple[AccountClient | None, bool]:
        """One round of `current_playback` polling + title comparison.

        Returns `(chosen, retry_advised)`; retry_advised only when no account
        returned data."""
        t0 = time.monotonic()
        # No return_exceptions=True: _current_playback already catches
        # Exception and returns None, so gather can never receive one.
        playbacks = await asyncio.gather(
            *(self._current_playback(ac) for ac in self.clients.values()),
        )
        elapsed_ms = int((time.monotonic() - t0) * 1000)

        title_matches: list[AccountClient] = []
        playing_matches: list[AccountClient] = []
        n_data = 0
        n_none = 0
        for ac, pb in zip(self.clients.values(), playbacks):
            if pb is None:
                n_none += 1
                logger.debug(
                    "router: account %s current_playback=None (no recent session)",
                    ac.account.name,
                )
                continue
            n_data += 1
            item = pb.get("item") or {}
            sp_title = item.get("name", "")
            is_playing = bool(pb.get("is_playing"))
            matches = bool(sp_title) and normalise(sp_title) == title_norm
            logger.debug(
                "router: account %s playback title=%r is_playing=%s match=%s",
                ac.account.name, sp_title, is_playing, matches,
            )
            if matches:
                title_matches.append(ac)
                if is_playing:
                    playing_matches.append(ac)

        chosen: AccountClient | None
        if not title_matches:
            chosen = None
        elif len(title_matches) == 1:
            chosen = title_matches[0]
        elif len(playing_matches) == 1:
            # Multiple accounts queued the same track; the one actively
            # playing is the AirPlay sender.
            chosen = playing_matches[0]
        elif self.default_name in {ac.account.name for ac in title_matches}:
            chosen = self.clients[self.default_name]
        else:
            chosen = title_matches[0]

        if chosen is not None:
            logger.info(
                "router: sender=%r title=%r → account=%s "
                "(probed %d accounts in %dms, %d title-match, %d playing)",
                client_name, mpris_title, chosen.account.name,
                len(self.clients), elapsed_ms,
                len(title_matches), len(playing_matches),
            )
        else:
            logger.info(
                "router: sender=%r title=%r → no match "
                "(probed %d accounts in %dms: %d data, %d none)",
                client_name, mpris_title,
                len(self.clients), elapsed_ms, n_data, n_none,
            )

        # A title that does not match real data is a non-Spotify sender.
        retry_advised = chosen is None and n_data == 0 and n_none > 0
        return chosen, retry_advised

    async def active(self, *, airplay_active: bool) -> AccountClient | None:
        """Resolve an account for a cold-start command, when there is no current
        track title to match: the first playing account, else the default. For
        transport on an AirPlay session use `resolve_for_transport()`.
        """
        if not self.clients:
            return None

        playing = await asyncio.gather(
            *(self._is_playing(ac) for ac in self.clients.values()),
            return_exceptions=True,
        )
        for ac, is_playing in zip(self.clients.values(), playing):
            if is_playing is True:
                logger.info(
                    "router: account %s reports is_playing=true",
                    ac.account.name,
                )
                return ac

        if self.default_name in self.clients:
            logger.info("router: falling back to default account %s", self.default_name)
            return self.clients[self.default_name]
        first = next(iter(self.clients.values()))
        logger.info(
            "router: no default configured; falling back to first account %s",
            first.account.name,
        )
        return first

    async def devices_named(
        self, name: str, *, timeout: float | None = None,
    ) -> list[tuple[AccountClient, dict]]:
        """Every Spotify Connect device named ``name`` across all authorized
        accounts, paired with the account that reported it, in account order.

        Accounts are probed concurrently so one wedged account costs ``timeout``
        once, not once per account. ``timeout`` defaults to DEVICES_TIMEOUT_SEC.
        """
        bound = DEVICES_TIMEOUT_SEC if timeout is None else timeout

        async def _devices_for(ac: AccountClient) -> list[dict]:
            try:
                devices = await asyncio.wait_for(
                    asyncio.to_thread(ac.sp.devices), timeout=bound,
                )
            except asyncio.TimeoutError:
                logger.debug(
                    "router: devices() timed out for %s", ac.account.name,
                )
                return []
            except Exception as e:  # noqa: BLE001
                logger.debug(
                    "router: devices() failed for %s: %s", ac.account.name, e,
                )
                return []
            return devices.get("devices") or []

        results = await asyncio.gather(
            *(_devices_for(ac) for ac in self.clients.values()),
            return_exceptions=True,
        )
        matches: list[tuple[AccountClient, dict]] = []
        for ac, devices in zip(self.clients.values(), results):
            if isinstance(devices, BaseException):
                continue
            for d in devices:
                if d.get("name") == name:
                    matches.append((ac, d))
        return matches

    @staticmethod
    async def _current_playback(ac: AccountClient) -> dict | None:
        try:
            return await asyncio.to_thread(ac.sp.current_playback)
        except Exception:  # noqa: BLE001
            return None

    @staticmethod
    async def _is_playing(ac: AccountClient) -> bool:
        playback = await Router._current_playback(ac)
        return bool(playback and playback.get("is_playing"))


def load_registry(accounts_path: str | None = None) -> Registry:
    return Registry.load(accounts_path if accounts_path is not None else registry_path())


def build_router(
    *,
    client_id: str,
    redirect_uri: str,
    accounts_path: str | None = None,
    registry: Registry | None = None,
    with_rebuild: bool = False,
) -> Router:
    """load_registry -> build_clients -> Router.

    An already-loaded `registry` skips the load. `with_rebuild=True` wires the same
    chain as the Router's `rebuild_fn`, on the same accounts file."""

    def _do_build() -> BuildResult:
        resolved_accounts_path = (
            accounts_path
            if accounts_path is not None
            else registry.path if registry is not None else None
        )
        reg = load_registry(resolved_accounts_path)
        return build_clients(reg, client_id=client_id, redirect_uri=redirect_uri)

    result = (
        build_clients(registry, client_id=client_id, redirect_uri=redirect_uri)
        if registry is not None
        else _do_build()
    )
    return Router(
        clients=result.clients,
        default_name=result.default_name,
        statuses=result.statuses,
        rebuild_fn=_do_build if with_rebuild else None,
    )


def build_router_or_none(
    *,
    client_id: str,
    redirect_uri: str,
    accounts_path: str | None = None,
) -> Router | None:
    """The long-lived daemons' router: None only without a client id.

    An empty router is returned as is; callers run `refresh_if_empty()`
    before a dispatch so an account linked after start is picked up."""
    if not client_id:
        return None
    return build_router(
        client_id=client_id,
        redirect_uri=redirect_uri,
        accounts_path=accounts_path,
        with_rebuild=True,
    )
