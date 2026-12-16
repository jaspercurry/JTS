# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Play a configuration-fault cue without changing the daemon's exit code."""
from __future__ import annotations

import asyncio
import logging
import os
import time

from jasper.measurement_window.hold import read_measurement_hold
from jasper.platform.log_event import log_event
from jasper.platform.systemd import notify_extend_timeout, notify_watchdog
from jasper.voice.tts_playout import TtsPlayout
from jasper.fanin.tts_routing import FANIN_TTS_SOCKET, VOICE_TTS_SOCKET_ENV
from .factory import build_env_cue_manager

# Keep cue failures within systemd's startup deadline.
PARK_CUE_TIMEOUT_SEC = 12.0
# Seconds per hold read; within the startup deadline with the cap above.
HOLD_READ_TIMEOUT_SEC = 2.0
# Seconds between hold reads while a self-parked daemon waits out a hold.
HOLD_POLL_SEC = 5.0
PARK_CUE_DEFERRED = "deferred"


def _measurement_hold_live() -> bool:
    # Unreadable means jasper-control is down, and its hold dies with it, so
    # the cue plays (non-negotiable 6). A read also lapses a dead owner's hold.
    hold = read_measurement_hold(timeout=HOLD_READ_TIMEOUT_SEC)
    return bool(hold and hold.get("active"))


def play_park_cue(slug: str, *, logger: logging.Logger) -> str:
    """Play `slug` through the fan-in TTS socket. Never raises.

    Returns the result code the caller logs: ``ok``, ``deferred`` (a
    measurement hold is live, so nothing was opened; see ADR-0305),
    ``play_failed``, ``play_error``, ``timeout`` or ``interrupted``. The
    ``event=`` line stays with the caller so each park keeps its own
    package's event prefix.

    Owns its own event loop, so callers must not be inside a running one.
    Nothing escapes — not even a ``BaseException``: this is called from inside
    the caller's ``except`` handler or return path, where an escape would skip
    the park's exit code and the process would exit 1, which is neither a park
    nor a success code for systemd.
    """
    # The cap is held out here so the classifier below can ask which bound
    # fired: TtsPlayout's own 1.0 s connect timeout raises TimeoutError too,
    # and `asyncio.TimeoutError is TimeoutError` on 3.11+, so the exception
    # type alone cannot tell the two apart. `asyncio.timeout()` reads the
    # running loop's clock, so it can only be built inside the coroutine.
    cap: asyncio.Timeout | None = None

    async def _play() -> str:
        nonlocal cap
        socket_path = os.environ.get(VOICE_TTS_SOCKET_ENV, FANIN_TTS_SOCKET)
        async with (
            asyncio.timeout(PARK_CUE_TIMEOUT_SEC) as cap,
            TtsPlayout(socket_path=socket_path) as tts,
        ):
            manager = build_env_cue_manager(tts_playout=tts)
            return "ok" if await manager.play(slug) else "play_failed"

    try:
        if _measurement_hold_live():
            return PARK_CUE_DEFERRED
        return asyncio.run(_play())
    except TimeoutError:
        if cap is not None and cap.expired():
            return "timeout"
        logger.exception("park cue play failed")
        return "play_error"
    except Exception:  # noqa: BLE001
        logger.exception("park cue play failed")
        return "play_error"
    except BaseException:  # noqa: BLE001
        return "interrupted"


def announce_park(slug: str, *, event: str, logger: logging.Logger) -> str:
    """Play a self-parked daemon's cue once, after any live measurement hold.

    For a daemon that parks on its own exit (no `failed` state, so the
    recover sweep never sees it): the parked process owns its deferred cue and
    stays in start-up until the hold ends. Never raises; returns the result.
    """
    result = play_park_cue(slug, logger=logger)
    try:
        if result == PARK_CUE_DEFERRED:
            log_event(logger, event, slug=slug, result=result)
        while result == PARK_CUE_DEFERRED:
            notify_extend_timeout(3 * HOLD_POLL_SEC)
            notify_watchdog()
            time.sleep(HOLD_POLL_SEC)
            result = play_park_cue(slug, logger=logger)
    except BaseException:  # noqa: BLE001
        result = "interrupted"
    log_event(
        logger,
        event,
        slug=slug,
        result=result,
        level=logging.INFO if result == "ok" else logging.WARNING,
    )
    return result
