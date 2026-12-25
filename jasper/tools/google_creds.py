# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Google OAuth credential storage + lookup for the per-household-
member Calendar + Gmail voice tools.

Mirrors `jasper.local_sources.spotify_accounts` (Spotify multi-user registry) and
`jasper.local_sources.spotify_router.build_clients` (lazy per-account API client
construction). One file because Google's surface is smaller than
Spotify's and a separate router buys nothing.

State layout on disk (outside the shared /var/lib/jasper StateDirectory, in the
group-`jasper-secrets` dir so only jasper-voice + jasper-web can read the refresh tokens):

    /var/lib/jasper-secrets/google/
        accounts.json              — registry index
        tokens/<name>.json         — per-account refresh token

`accounts.json` shape:

    {
      "version": 1,
      "default": "jasper",
      "accounts": [
        {
          "name": "jasper",
          "token_path": "/var/lib/jasper-secrets/google/tokens/jasper.json",
          "email": "user@example.com",
          "display_name": "Jasper Curry"
        },
        ...
      ]
    }

`tokens/<name>.json` shape — a subset of google-auth's
``Credentials.to_authorized_user_info()``. The CLIENT_ID/SECRET fields
that the official format expects are stripped before saving (they
live in `/var/lib/jasper-secrets/google_credentials.env` and embedding
them in every per-user file would duplicate secrets across N copies):

    {
      "refresh_token": "1//0g...",
      "token_uri": "https://oauth2.googleapis.com/token",
      "scopes": ["https://www.googleapis.com/auth/calendar.readonly", ...]
    }

Access tokens (short-lived, ~1 h) are NOT persisted: each voice command
refreshes one. Same shape as spotipy's cache, just shorter because we don't
keep the access token between voice commands.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ClassVar

from jasper.platform.account_registry import RecordRegistry, account_file_stem
from jasper.platform.atomic_io import atomic_write_json
from jasper.platform.log_event import log_event

if TYPE_CHECKING:
    import httpx

logger = logging.getLogger("jasper.google_creds")


# The Google token tree lives in the group-`jasper-secrets` dir (readable only by
# jasper-voice + jasper-web), NOT under the shared /var/lib/jasper StateDirectory.
# reassert_secrets_compartment_perms re-narrows ownership/modes here on every
# deploy.
DEFAULT_REGISTRY_PATH = "/var/lib/jasper-secrets/google/accounts.json"
DEFAULT_TOKEN_DIR = "/var/lib/jasper-secrets/google/tokens"


def registry_path() -> str:
    """JASPER_GOOGLE_ACCOUNTS_PATH override, or DEFAULT_REGISTRY_PATH."""
    return os.environ.get("JASPER_GOOGLE_ACCOUNTS_PATH", DEFAULT_REGISTRY_PATH)


# Read-only v1 scopes. The OIDC triplet (openid/email/profile) is used
# during the OAuth dance to fetch the user's email + display name so
# the wizard can show "Jane Doe (user@example.com)" rather than a
# bare label. Costs nothing extra at Google's end. Calendar/Gmail are
# the two read scopes the v1 tool surface needs.
GOOGLE_SCOPES = [
    "openid",
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/userinfo.profile",
    "https://www.googleapis.com/auth/calendar.readonly",
    "https://www.googleapis.com/auth/gmail.readonly",
]

GOOGLE_TOKEN_URI = "https://oauth2.googleapis.com/token"

# Seconds, for a whole tool call. Below registry.DEFAULT_TOOL_TIMEOUT_SEC: a
# call that outlives that keeps the only tool slot until it ends.
_TIMEOUT_SEC = 10.0

# RFC 6749 section 5.2. Any other value in an error reply is not logged.
_OAUTH_ERROR_CODES = frozenset({
    "invalid_request", "invalid_client", "invalid_grant",
    "unauthorized_client", "unsupported_grant_type", "invalid_scope",
})


# ----------------------------------------------------------------------
# Registry — one entry per household member.
# ----------------------------------------------------------------------


@dataclass
class GoogleAccount:
    name: str
    token_path: str = ""
    email: str = ""
    display_name: str = ""


class GoogleRegistry(RecordRegistry[GoogleAccount]):
    """Per-household-member Google OAuth token index."""

    default_path: ClassVar[str] = DEFAULT_REGISTRY_PATH

    @classmethod
    def _record_from_dict(cls, a: dict) -> GoogleAccount:
        return GoogleAccount(
            name=a["name"],
            token_path=a.get("token_path", ""),
            email=a.get("email", ""),
            display_name=a.get("display_name", ""),
        )

    def save(self) -> None:
        # accounts.json's directory may not exist yet before the first OAuth link.
        os.makedirs(os.path.dirname(self.path), mode=0o750, exist_ok=True)
        super().save()

    def add_or_update(self, account: GoogleAccount, *, make_default: bool = False) -> None:
        existing = self.get(account.name)
        if existing is None:
            account.token_path = account.token_path or default_token_path_for(account.name)
            self.accounts.append(account)
        else:
            # The wizard re-links with a bare GoogleAccount; blanks must not
            # wipe metadata an earlier OAuth fetched.
            if account.token_path:
                existing.token_path = account.token_path
            if account.email:
                existing.email = account.email
            if account.display_name:
                existing.display_name = account.display_name
        if make_default or not self.default_name:
            self.default_name = account.name


def default_token_path_for(name: str) -> str:
    return os.path.join(DEFAULT_TOKEN_DIR, f"{account_file_stem(name)}.json")


# ----------------------------------------------------------------------
# Token I/O — strip-and-restore the client_id/secret around persistence.
# ----------------------------------------------------------------------


def save_token(token_path: str, *, refresh_token: str, scopes: list[str] | None = None,
               token_uri: str = GOOGLE_TOKEN_URI) -> None:
    """Persist a token JSON at mode 0640 (group-readable). Refuses to write
    a payload without a refresh_token — that's the only field that's
    actually durable, and a file without it is useless to load_credentials."""
    if not refresh_token:
        raise ValueError("refusing to save token without a refresh_token")
    payload = {
        "refresh_token": refresh_token,
        "token_uri": token_uri or GOOGLE_TOKEN_URI,
        "scopes": list(scopes) if scopes else list(GOOGLE_SCOPES),
    }
    os.makedirs(os.path.dirname(token_path), mode=0o750, exist_ok=True)
    # 0o640 group read — the token dir is setgid `jasper-secrets`, and
    # group_from_parent (the default) republishes that group on the file
    # even when makedirs above just created a non-setgid dir; group read
    # lets jasper-voice load a token jasper-web's OAuth wrote, with no
    # access for any other daemon. No world read.
    atomic_write_json(token_path, payload, mode=0o640)


async def load_credentials(
    account: GoogleAccount,
    *,
    client_id: str,
    client_secret: str,
    http: httpx.AsyncClient,
) -> str | None:
    """Trade the stored refresh token for a fresh access token.

    None when the account itself is at fault (no token file, a refused
    refresh), so the caller can tell the user to link it again. Raises when
    Google cannot be reached or fails. The request and the reply body are
    never logged: they carry the client secret and the tokens."""
    if not account.token_path:
        return None
    try:
        with open(account.token_path) as f:
            raw = json.load(f)
    except (FileNotFoundError, OSError, json.JSONDecodeError) as e:
        logger.info(
            "google account %s token unreadable at %s: %s",
            account.name, account.token_path, e,
        )
        return None
    refresh_token = (raw or {}).get("refresh_token", "")
    if not refresh_token:
        logger.warning(
            "google account %s token file %s lacks refresh_token",
            account.name, account.token_path,
        )
        return None
    response = await http.post(
        raw.get("token_uri") or GOOGLE_TOKEN_URI,
        data={
            "grant_type": "refresh_token",
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
            "scope": " ".join(raw.get("scopes") or GOOGLE_SCOPES),
        },
    )
    if response.is_server_error:
        response.raise_for_status()
    reply = response.json()
    if response.is_success and reply.get("access_token"):
        return reply["access_token"]
    code = reply.get("error")
    log_event(
        logger, "google_creds.refresh_failed",
        account=account.name, status=response.status_code,
        error=code if isinstance(code, str) and code in _OAUTH_ERROR_CODES else "other",
        level=logging.WARNING,
    )
    return None


def valid_access_token(
    account: GoogleAccount,
    *,
    client_id: str,
    client_secret: str,
) -> str | None:
    """`load_credentials` for a caller with no event loop (jasper-doctor);
    None as well when Google cannot be reached."""
    import httpx  # lazy — wizards import this module and never call Google here

    async def refresh() -> str | None:
        async with httpx.AsyncClient(timeout=_TIMEOUT_SEC) as http:
            return await load_credentials(
                account, client_id=client_id, client_secret=client_secret, http=http,
            )

    try:
        return asyncio.run(refresh())
    except (httpx.HTTPError, ValueError) as e:
        logger.warning(
            "google account %s: token refresh failed (%s)", account.name, type(e).__name__,
        )
        return None


# ----------------------------------------------------------------------
# Tool-side accessor.
# ----------------------------------------------------------------------


GoogleGet = Callable[..., Awaitable[dict[str, Any]]]


@dataclass
class GoogleClients:
    """Account lookup + authorised reads for the per-account tools.

    Tools call `resolve_account(name)` to convert the model's `account`
    arg ("brittany" or "" for default) into a canonical name, then read
    inside `session(name)`. Tests inject `transport` to stand in for Google."""
    registry: GoogleRegistry
    client_id: str
    client_secret: str
    transport: httpx.AsyncBaseTransport | None = None

    def list_account_names(self) -> list[str]:
        return [a.name for a in self.registry.accounts]

    def default_account_name(self) -> str | None:
        d = self.registry.default()
        return d.name if d is not None else None

    def resolve_account(self, name: str) -> str | None:
        """Convert the model's `account` arg to a canonical name. Empty
        string → use the default account. Unknown name → None (the
        caller surfaces "no account named X — try Y or Z")."""
        if not name:
            return self.default_account_name()
        match = self.registry.get(name)
        return match.name if match is not None else None

    @asynccontextmanager
    async def session(self, name: str) -> AsyncIterator[GoogleGet | None]:
        """One HTTP client and one fresh token for one tool call.

        Yields `get(url, **params)`, which returns the decoded reply and
        raises on any HTTP error; None when the account cannot be refreshed.
        Raises TimeoutError when the call outlives its bound."""
        import httpx  # lazy — see valid_access_token

        account = self.registry.get(name)
        if account is None:
            yield None
            return
        async with (
            asyncio.timeout(_TIMEOUT_SEC),
            httpx.AsyncClient(timeout=_TIMEOUT_SEC, transport=self.transport) as http,
        ):
            token = await load_credentials(
                account, client_id=self.client_id, client_secret=self.client_secret,
                http=http,
            )

            async def get(url: str, **params: Any) -> dict[str, Any]:
                response = await http.get(
                    url, params=params, headers={"Authorization": f"Bearer {token}"},
                )
                response.raise_for_status()
                return response.json()

            yield get if token else None


def build_google_clients(cfg) -> GoogleClients | None:
    """Build a `GoogleClients` from a `Config`, or return None if
    Google is not configured at the env level (no CLIENT_ID/SECRET)."""
    if not cfg.google_enabled:
        return None
    return GoogleClients(
        registry=GoogleRegistry.load(cfg.google_accounts_path),
        client_id=cfg.google_client_id,
        client_secret=cfg.google_client_secret,
    )
