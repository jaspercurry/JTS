# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Reader for the librespot state file written by the --onevent hook.

librespot exposes no local control surface, so `deploy/bin/jasper-librespot-event`
merges each player event's env vars into a `KEY=value` file that this module reads.

A file rather than a socket: the hook is one process per event, several consumers
read independently, and a restart mid-session picks the last known state back up.
Readers tolerate missing keys.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

from jasper.platform.env_file import parse_env_lines

logger = logging.getLogger("jasper.librespot_state")

DEFAULT_PATH = "/run/librespot/state.env"

# librespot reports volume as raw 0-65535 (16-bit) regardless of `--volume-range`,
# which only controls the dB curve.
LIBRESPOT_VOLUME_MAX = 65535

# Keys the hook writes as 1/0 and callers compare with `is True`.
_BOOL_KEYS = frozenset({"playing", "paused", "stopped", "session_active"})


def configured_path() -> str:
    """JASPER_LIBRESPOT_STATE or the default; the hook reads the same variable."""
    return os.environ.get("JASPER_LIBRESPOT_STATE", DEFAULT_PATH)


def parse(text: str) -> dict[str, Any]:
    """Decode state-file text into the state dict (keys lowercased, `_BOOL_KEYS` as
    bools, every other value as the written string).

    An empty result means the text carried no assignments at all, which callers
    that distinguish "unknown" from "stopped" treat as unknown.
    """
    state: dict[str, Any] = {}
    for key, value in parse_env_lines(text):
        if value is None:
            continue
        name = key.lower()
        state[name] = value == "1" if name in _BOOL_KEYS else value
    return state


def read(path: str | None = None) -> dict[str, Any]:
    """Return the current state dict, or an empty dict on read error."""
    p = Path(path or DEFAULT_PATH)
    try:
        return parse(p.read_text())
    except FileNotFoundError:
        # Absent until Spotify first plays; volume_observers polls this at 1 Hz, so
        # logging here is spam on every speaker that hasn't used Spotify yet.
        return {}
    except OSError as e:
        logger.debug("librespot state read failed (%s): %s", p, e)
        return {}


def volume_percent(path: str | None = None) -> int | None:
    """Current Spotify volume as 0-100, or None if unknown."""
    state = read(path)
    raw = state.get("volume")
    if raw is None:
        return None
    try:
        return max(0, min(100, round(int(raw) * 100 / LIBRESPOT_VOLUME_MAX)))
    except (TypeError, ValueError):
        return None


def track_uri(path: str | None = None) -> str | None:
    """Current track URI (e.g. spotify:track:6IiSsjuKiOIbOCSv10SqPn), or None."""
    state = read(path)
    uri = state.get("uri") or state.get("track_id") or state.get("new_track_id")
    return uri or None
