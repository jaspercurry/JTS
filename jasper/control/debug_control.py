# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Control-side write path for the runtime debug-logging toggle.

``jasper-control`` owns the *write* side of the debug toggle (the read
+ pure helpers live in :mod:`jasper.audio_control.debug_mode`). It
persists a toggle to ``/var/lib/jasper/debug.env`` and applies it:
restart the target daemon so its ``apply_for`` runs again, or set the
level **in process** for ``control`` itself (a self-restart would drop
the request). Expiry needs no timer here: every reader resolves an
expired file as off, and each daemon self-quiets in process.
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Any

from jasper.platform.log_event import log_event

from jasper.audio_control import debug_mode
from jasper.platform.atomic_io import locked_update_env_file
from jasper.audio_control.debug_mode import SUBSYSTEMS
from jasper.platform.env_file import read_env_file
from . import restart_broker

logger = logging.getLogger(__name__)

_lock = threading.Lock()


def _read_env() -> dict[str, str]:
    try:
        return read_env_file(debug_mode.DEBUG_FILE)
    except OSError:
        return {}  # first-ever toggle: file not seeded yet


def _atomic_write(updates: dict[str, str]) -> None:
    locked_update_env_file(
        debug_mode.DEBUG_FILE, updates, mode=0o644,
        owner="JTS /system debug-logging control",
    )


def _restart_unit(unit: str) -> dict[str, Any]:
    """Restart via the privileged broker. Never raises (mirrors
    restart_broker.manage_units); the file write has already landed, so
    the change still applies on the daemon's next start even when the
    broker refuses."""
    return restart_broker.manage_units(
        unit, verb="restart", reason="debug", no_block=True, timeout=5.0,
    )


# ------------------------------------------------------------- public API


def set_debug(
    subsystem: str, enabled: bool, *, now: float | None = None,
) -> tuple[debug_mode.DebugState, dict[str, Any] | None]:
    """Toggle one subsystem's debug logging. Persists + applies.
    Returns the resulting state and the broker result of the restart
    this triggered (``None`` for the in-process apply). Raises
    ``ValueError`` on an unknown subsystem; the file write has already
    landed regardless of what the restart, if any, reports."""
    if subsystem not in SUBSYSTEMS:
        raise ValueError(f"unknown debug subsystem: {subsystem!r}")
    now = time.time() if now is None else now
    with _lock:
        updates = debug_mode.compute_env_update(
            _read_env(), subsystem, enabled, now=now,
        )
        _atomic_write(updates)
        state = debug_mode.read_debug_state(now=now)
    sub = SUBSYSTEMS[subsystem]
    restart_result: dict[str, Any] | None = None
    if sub.apply_policy == "in_process":
        # Pass `now` so the expiry check matches the just-written timestamp.
        debug_mode.apply_for("control", now=now)
    else:
        restart_result = _restart_unit(sub.unit)
    log_event(
        logger,
        "debug.toggle",
        subsystem=subsystem,
        enabled=enabled,
        remaining_sec=f"{state.remaining_sec:.0f}",
        client="control",
    )
    return state, restart_result


def snapshot(now: float | None = None) -> dict:
    """State for ``/state.debug`` and the ``GET /debug`` endpoint. The
    per-subsystem ``enabled`` reflects the *effective* (expiry-applied)
    state, so a configured-but-expired toggle reads as off."""
    st = debug_mode.read_debug_state(now=now)
    return {
        "subsystems": [
            {
                "id": s.id,
                "label": s.label,
                "enabled": s.id in st.active,
                "apply_policy": s.apply_policy,
            }
            for s in SUBSYSTEMS.values()
        ],
        "any_active": bool(st.active),
        "expires_at": st.expires_at if st.active else None,
        "remaining_sec": round(st.remaining_sec),
        "ttl_sec": debug_mode.DEFAULT_TTL_SEC,
    }

