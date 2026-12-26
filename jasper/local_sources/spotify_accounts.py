# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Multi-user Spotify account registry.

Spotify's auth model is per account, with no shared family token, so there is one
OAuth refresh token per household member; `jasper.local_sources.spotify_router`
picks the account for a command.

State on disk, under /var/lib/jasper-intsecrets/spotify/:

    accounts.json              registry index (this module)
    caches/<name>.json         spotipy OAuth cache, one per account

`accounts.json` shape:

    {
      "version": 1,
      "default": "alice",
      "accounts": [
        {
          "name": "alice",
          "cache_path": "/var/lib/jasper-intsecrets/spotify/caches/alice.json",
          "playlists": {"spotify:playlist:<id>": "Discover Weekly"}
        }
      ]
    }

`playlists` is filled in from the web UI: Spotify's Web API hides algorithmic
playlists (Discover Weekly, Release Radar, Daily Mix N) from both
`current_user_playlists` and the catalog search. Voice matches against the names;
the URIs go straight into `start_playback`.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import ClassVar

from jasper.platform.account_registry import RecordRegistry, account_file_stem
from jasper.platform.atomic_io import atomic_write_text

DEFAULT_REGISTRY_PATH = "/var/lib/jasper-intsecrets/spotify/accounts.json"
DEFAULT_CACHE_DIR = "/var/lib/jasper-intsecrets/spotify/caches"


def registry_path() -> str:
    return os.environ.get("JASPER_SPOTIFY_ACCOUNTS_PATH", DEFAULT_REGISTRY_PATH)


# jasper-voice, jasper-control, jasper-mux and jasper-web share the
# `jasper-intsecrets` group and all read the token cache; spotipy's own default is
# 0600, owner-only.
SPOTIFY_CACHE_FILE_MODE = 0o640

_CACHE_HANDLER_CLS = None


def build_cache_handler(cache_path: str):
    """Return a spotipy ``CacheFileHandler`` that publishes token caches atomically
    at 0640. Pass it as ``SpotifyPKCE(cache_handler=...)``.

    Not spotipy's in-place writer: the cache may belong to another service user, so
    another group member can read but not truncate it. A fresh tempfile published
    into the group-writable setgid cache directory lets every daemon refresh tokens.

    spotipy is imported lazily (absent in some test envs), and the subclass is built
    once."""
    global _CACHE_HANDLER_CLS
    if _CACHE_HANDLER_CLS is None:
        from spotipy.cache_handler import CacheFileHandler

        class _GroupReadableCacheFileHandler(CacheFileHandler):
            def save_token_to_cache(self, token_info):  # noqa: ANN001
                atomic_write_text(
                    self.cache_path,
                    json.dumps(token_info),
                    mode=SPOTIFY_CACHE_FILE_MODE,
                )

        _CACHE_HANDLER_CLS = _GroupReadableCacheFileHandler
    return _CACHE_HANDLER_CLS(cache_path=cache_path)


@dataclass
class Account:
    name: str
    cache_path: str = ""
    # uri → display name
    playlists: dict[str, str] = field(default_factory=dict)


class Registry(RecordRegistry[Account]):
    """The Spotify account registry: one OAuth token cache per member."""

    default_path: ClassVar[str] = DEFAULT_REGISTRY_PATH

    @classmethod
    def _record_from_dict(cls, a: dict) -> Account:
        raw_playlists = a.get("playlists") or {}
        # Tolerant of hand-edited JSON.
        playlists = {
            str(uri): str(name)
            for uri, name in raw_playlists.items()
            if isinstance(uri, str) and isinstance(name, str)
        }
        return Account(
            name=a["name"],
            cache_path=a.get("cache_path", ""),
            playlists=playlists,
        )

    def add_or_update(self, account: Account, *, make_default: bool = False) -> None:
        existing = self.get(account.name)
        if existing is None:
            account.cache_path = account.cache_path or default_cache_path_for(account.name)
            self.accounts.append(account)
        else:
            if account.cache_path:
                existing.cache_path = account.cache_path
            # A re-OAuth hands us a fresh Account with an empty map; only real data
            # replaces it.
            if account.playlists:
                existing.playlists = account.playlists
        if make_default or not self.default_name:
            self.default_name = account.name

    def add_playlist(self, account_name: str, uri: str, display_name: str) -> bool:
        """Attach (or rename) a playlist. False if the account doesn't exist. The
        caller normalises the URI via `parse_playlist_uri`."""
        a = self.get(account_name)
        if a is None:
            return False
        a.playlists[uri] = display_name
        return True

    def remove_playlist(self, account_name: str, uri: str) -> bool:
        a = self.get(account_name)
        if a is None:
            return False
        return a.playlists.pop(uri, None) is not None


def default_cache_path_for(name: str) -> str:
    return os.path.join(DEFAULT_CACHE_DIR, f"{account_file_stem(name)}.json")
