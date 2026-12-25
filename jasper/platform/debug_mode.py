# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Single source of truth for the runtime **debug-logging toggle**.

``jasper-control`` persists it to ``/var/lib/jasper/debug.env``. All keys are
optional (absence means normal INFO)::

    JASPER_DEBUG_VOICE=1            # one per subsystem id (see SUBSYSTEMS)
    JASPER_DEBUG_AEC=1
    JASPER_DEBUG_CONTROL=1
    JASPER_DEBUG_EXPIRES_AT=1717000000   # unix epoch; shared auto-expiry

It only raises verbosity (INFO to DEBUG); it never touches WARNING/ERROR or the
structured ``event=`` lines.

Once ``JASPER_DEBUG_EXPIRES_AT`` passes, :func:`resolve_debug_state` reports
everything inactive even if the flags are still ``1``. Each daemon owns its
in-process self-quiet timer; nothing rewrites the file at expiry.

Daemons read the file, not ``os.environ`` (frozen at process start). The level is
set at startup (:func:`apply_for`); a toggle applies in process or by restarting
the unit, per subsystem policy.
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from typing import Literal

from jasper.platform.env_load import parse_env_file
from jasper.platform.service_units import AEC_BRIDGE_SERVICE, JASPER_VOICE_SERVICE

DEBUG_FILE = "/var/lib/jasper/debug.env"

# Long enough to reproduce an issue, short enough that a forgotten toggle
# self-heals.
DEFAULT_TTL_SEC = 2 * 60 * 60

EXPIRES_KEY = "JASPER_DEBUG_EXPIRES_AT"


ApplyPolicy = Literal["in_process", "restart"]


@dataclass(frozen=True)
class Subsystem:
    """One togglable subsystem. ``unit`` is the systemd unit that
    ``jasper-control`` restarts when ``apply_policy`` is ``restart``. ``loggers``
    are raised to DEBUG inside that daemon's process."""

    id: str
    unit: str
    label: str
    loggers: tuple[str, ...]
    apply_policy: ApplyPolicy = "restart"


# To add one: a row here, and :func:`apply_for` in that daemon's startup.
SUBSYSTEMS: dict[str, Subsystem] = {
    "voice": Subsystem(
        "voice", JASPER_VOICE_SERVICE, "Voice", ("jasper",),
    ),
    "aec": Subsystem("aec", AEC_BRIDGE_SERVICE, "AEC bridge", ("jasper",)),
    "control": Subsystem(
        "control", "jasper-control.service", "Control", ("jasper",),
        apply_policy="in_process",
    ),
}


def env_key(subsystem_id: str) -> str:
    return f"JASPER_DEBUG_{subsystem_id.upper()}"


@dataclass(frozen=True)
class DebugState:
    """``configured`` is the raw set of subsystems flagged ``=1`` in the file;
    ``active`` applies the shared expiry."""

    configured: frozenset[str]
    expires_at: float | None
    now: float

    @property
    def expired(self) -> bool:
        return self.expires_at is not None and self.now >= self.expires_at

    @property
    def active(self) -> frozenset[str]:
        return frozenset() if self.expired else self.configured

    @property
    def remaining_sec(self) -> float:
        if self.expires_at is None:
            return 0.0
        return max(0.0, self.expires_at - self.now)


def resolve_debug_state(env: dict[str, str], now: float) -> DebugState:
    """The one rule for the file readers and ``jasper-control``'s endpoint.
    Unknown/malformed values fail toward *off* (normal INFO)."""
    configured = frozenset(
        sid for sid in SUBSYSTEMS if (env.get(env_key(sid)) or "").strip() == "1"
    )
    raw = (env.get(EXPIRES_KEY) or "").strip()
    try:
        expires_at: float | None = float(raw) if raw else None
    except ValueError:
        expires_at = None
    # An expiry with nothing configured is meaningless.
    if not configured:
        expires_at = None
    return DebugState(configured=configured, expires_at=expires_at, now=now)


def read_debug_state(path: str | None = None, now: float | None = None) -> DebugState:
    """A missing or unreadable file resolves to "nothing in debug"."""
    return resolve_debug_state(
        parse_env_file(path or DEBUG_FILE),
        time.time() if now is None else now,
    )


def compute_env_update(
    current: dict[str, str],
    subsystem_id: str,
    enabled: bool,
    *,
    now: float,
    ttl: float = DEFAULT_TTL_SEC,
) -> dict[str, str]:
    """The env-file updates for toggling one subsystem. Builds on the *active* set
    and rewrites every flag, so a flag left on disk past its expiry is not revived
    by the new expiry. Re-arms the shared expiry while anything is enabled."""
    if subsystem_id not in SUBSYSTEMS:
        raise ValueError(f"unknown debug subsystem: {subsystem_id!r}")
    after = set(resolve_debug_state(current, now).active)
    after.add(subsystem_id) if enabled else after.discard(subsystem_id)
    return {
        **{env_key(sid): "1" if sid in after else "0" for sid in SUBSYSTEMS},
        EXPIRES_KEY: str(int(now + ttl)) if after else "",
    }


def _console_handler() -> "logging.Handler | None":
    """The live journal ``StreamHandler``. The flight recorder holds the logger at
    DEBUG, so this handler's level decides whether DEBUG reaches the journal.

    Prefer the handler whose stream is stderr/stdout, so an unrelated
    StreamHandler is not mistaken for the console. The fallback matches the exact
    type only, so pytest's ``LogCaptureHandler`` is not either."""
    import sys
    consoles = (sys.stderr, sys.stdout)
    fallback = None
    for h in logging.getLogger().handlers:
        if getattr(h, "stream", None) in consoles:
            return h
        if fallback is None and type(h) is logging.StreamHandler:
            fallback = h
    return fallback


def set_console_debug(on: bool) -> None:
    """No-op before ``configure_logging`` installs a console handler."""
    h = _console_handler()
    if h is not None:
        h.setLevel(logging.DEBUG if on else logging.INFO)


# When the shared TTL elapses, the daemon drops its OWN journal handler back to
# INFO in process, with no restart. One timer per process.
_self_quiet_timer = None
_self_quiet_lock = threading.Lock()


def _make_timer(delay: float, fn):
    t = threading.Timer(delay, fn)
    t.daemon = True
    return t


def _arm_self_quiet(remaining: float) -> None:
    global _self_quiet_timer
    with _self_quiet_lock:
        if _self_quiet_timer is not None:
            _self_quiet_timer.cancel()
        _self_quiet_timer = _make_timer(remaining, lambda: set_console_debug(False))
        _self_quiet_timer.start()


def _cancel_self_quiet() -> None:
    global _self_quiet_timer
    with _self_quiet_lock:
        if _self_quiet_timer is not None:
            _self_quiet_timer.cancel()
            _self_quiet_timer = None


def apply_for(
    subsystem_id: str,
    *,
    now: float | None = None,
    path: str | None = None,
) -> bool:
    """Apply the persisted toggle for a subsystem at daemon startup: its loggers
    AND the journal handler go to DEBUG when it is on, and the journal handler to
    INFO when off. Returns whether it is on. Never raises, so a malformed
    ``debug.env`` cannot break startup."""
    sub = SUBSYSTEMS.get(subsystem_id)
    if sub is None:
        return False
    try:
        state = read_debug_state(path=path, now=now)
        active = subsystem_id in state.active
        if active:
            for name in sub.loggers:
                logging.getLogger(name).setLevel(logging.DEBUG)
        set_console_debug(active)
        if active and state.remaining_sec > 0:
            _arm_self_quiet(state.remaining_sec)
        else:
            _cancel_self_quiet()
    except Exception:  # noqa: BLE001  # pragma: no cover - defensive; startup must survive
        return False
    if active:
        logging.getLogger("jasper.debug_mode").info(
            "debug mode ON for %s — journal raised to DEBUG "
            "(auto-expires in ~%.0f min)",
            subsystem_id, state.remaining_sec / 60.0,
        )
    return active
