# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The last run's session id and how it failed, kept for the page until Start over. See ADR-0533."""

from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path
from typing import Any, Mapping, Sequence

from jasper.platform.atomic_io import atomic_write_text
from jasper.platform.log_event import log_event

logger = logging.getLogger(__name__)

STATE_PATH = Path("/var/lib/jasper/active_speaker_crossover_v2_state.json")
STATE_SCHEMA_VERSION = 1
STATE_KIND = "jts_crossover_v2_flow_state"

#: Held by a write that depends on what the file holds, and by the reset it must not undo.
_lock = threading.Lock()


def load() -> dict[str, Any] | None:
    """The stored state; a missing or malformed file reads as ``None``."""
    try:
        raw = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        log_event(logger, "correction.crossover_v2_state_unreadable", level=logging.WARNING)
        return None
    if (
        not isinstance(raw, Mapping)
        or raw.get("kind") != STATE_KIND
        or raw.get("schema_version") != STATE_SCHEMA_VERSION
    ):
        return None
    return dict(raw)


def save(state: Mapping[str, Any]) -> None:
    payload = {**state, "schema_version": STATE_SCHEMA_VERSION, "kind": STATE_KIND, "updated_at": time.time()}
    # allow_nan=False: fail at the writer that produced the non-finite value, not at a later reader.
    atomic_write_text(
        STATE_PATH, json.dumps(payload, allow_nan=False, indent=2, sort_keys=True) + "\n", mode=0o640, durable=False,
    )


def reset() -> None:
    """Start Over forgets the run. The applied tune is the applied profile's, not this file's."""
    with _lock:
        try:
            STATE_PATH.unlink(missing_ok=True)
        except OSError:
            log_event(logger, "correction.crossover_v2_state_clear_failed", level=logging.WARNING)


def begin(session_id: str) -> None:
    save({"session_id": session_id, "failure": None})


def end(session_id: str, code: str | None, *, detail: str = "", failed_roles: Sequence[str] = ()) -> None:
    """Record how the run failed, if it did, unless Start over or a later run took its place."""
    with _lock:
        if (load() or {}).get("session_id") != session_id:
            return
        save({"session_id": session_id, "failure": {
            "code": code,
            **({"detail": detail} if detail else {}),
            "at": time.time(),
            **({"failed_roles": [str(role) for role in failed_roles]} if failed_roles else {}),
        } if code else None})
