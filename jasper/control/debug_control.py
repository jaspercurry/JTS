# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Control-side write path for the runtime debug-logging toggle in
``/var/lib/jasper/debug.env``.

A target daemon is restarted to apply it; ``control`` sets its own level in
process, because a self-restart would drop the request. Expiry needs no timer:
every reader resolves an expired file as off.
"""
from __future__ import annotations

import threading
import time

from jasper.control.service_restart import (
    RestartOutcome,
    restart_systemd_units,
    restart_voice_daemon,
)
from jasper.platform import debug_mode
from jasper.platform.atomic_io import locked_update_env_file
from jasper.platform.debug_mode import SUBSYSTEMS
from jasper.platform.env_file import read_env_file
from jasper.platform.service_units import JASPER_VOICE_SERVICE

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


def set_debug(
    subsystem: str, enabled: bool, *, now: float | None = None,
) -> tuple[debug_mode.DebugState, RestartOutcome | None]:
    """Toggle one subsystem's debug logging. Returns the resulting state and what
    the restart did (``None`` for the in-process apply). A daemon that did not
    restart reads the file at its next start. Raises ``ValueError`` on an unknown
    subsystem."""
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
    if sub.apply_policy == "in_process":
        debug_mode.apply_for("control", now=now)
        return state, None
    if sub.unit == JASPER_VOICE_SERVICE:
        return state, restart_voice_daemon().outcome
    return state, restart_systemd_units(sub.unit)


def snapshot(now: float | None = None) -> dict:
    """State for ``/state.debug`` and ``GET /debug``. ``enabled`` is the
    effective state: a configured-but-expired toggle reads as off."""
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

