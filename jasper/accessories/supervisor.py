# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Per-task restart supervision for the accessory bridge process.

``jasper-input`` hosts every accessory bridge in one interpreter (ADR-0225).
Each bridge restarts independently so a mic fault cannot stop the HID bridge
that carries volume and push-to-talk.
"""
from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from jasper.platform.atomic_io import atomic_write_json
from jasper.platform.log_event import log_event

from .status import STATUS_PATH

logger = logging.getLogger(__name__)

# Long enough that a transient fault costs one gesture rather than a session.
RESTART_BACKOFF_SEC = 2.0
# The ceiling of the doubling wait, so a bridge that can never start (no BlueZ, no
# udev) doesn't spin the Pi Zero 2 W's single core and write a journal line every
# 2 s forever.
MAX_RESTART_BACKOFF_SEC = 60.0

_publish_failure_warned = False

Bridge = Callable[[], Awaitable[None]]
Publish = Callable[[], None]
# A bridge with live state of its own: called once with the publish hook, it
# returns a live mapping that every publish then carries in the bridge's entry.
Detail = Callable[[Publish], Mapping[str, Any]]


def _publish(health: Mapping[str, Any], status_path: str | os.PathLike) -> None:
    global _publish_failure_warned
    try:
        # 0640 + the parent's group: jasper-voice and jasper-control
        # (Group=jasper) read it.
        atomic_write_json(status_path, {"bridges": health}, mode=0o640)
    except OSError as exc:
        # Fail-soft for the bridges. jasper-voice then reads every accessory mic as
        # not ready and refuses its holds with the cue. One WARNING per process: a
        # missing RuntimeDirectory is a deploy bug, and this runs on every restart.
        log_event(
            logger,
            "accessory.status_publish_failed",
            level=logging.DEBUG if _publish_failure_warned else logging.WARNING,
            err=type(exc).__name__,
        )
        _publish_failure_warned = True


async def _run_forever(
    name: str,
    bridge: Bridge,
    backoff_sec: float,
    entry: dict[str, Any],
    publish: Publish,
) -> None:
    consecutive_failures = 0
    delay = min(backoff_sec, MAX_RESTART_BACKOFF_SEC)
    while True:
        if entry["last_error"] is not None:
            entry["last_error"] = None
            publish()
        try:
            await bridge()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — this breadth IS the contract
            consecutive_failures += 1
            entry["restarts"] += 1
            entry["last_error"] = type(exc).__name__
            publish()
            log_event(
                logger,
                "accessory.bridge_failed",
                level=logging.WARNING,
                bridge=name,
                attempt=consecutive_failures,
                err=f"{type(exc).__name__}: {exc}",
            )
        else:
            consecutive_failures = 0
            delay = min(backoff_sec, MAX_RESTART_BACKOFF_SEC)
            log_event(logger, "accessory.bridge_exited", bridge=name)
        await asyncio.sleep(delay)
        if consecutive_failures:
            delay = min(delay * 2, MAX_RESTART_BACKOFF_SEC)


async def supervise(
    bridges: Mapping[str, Bridge],
    *,
    backoff_sec: float = RESTART_BACKOFF_SEC,
    status_path: str | os.PathLike = STATUS_PATH,
    details: Mapping[str, Detail] | None = None,
) -> None:

    health: dict[str, dict[str, Any]] = {
        name: {"restarts": 0, "last_error": None} for name in bridges
    }

    def publish() -> None:
        _publish(health, status_path)

    for name, hook in (details or {}).items():
        health[name].update(hook(publish))
    publish()
    tasks = [
        asyncio.create_task(
            _run_forever(name, bridge, backoff_sec, health[name], publish),
            name=name,
        )
        for name, bridge in bridges.items()
    ]
    try:
        await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            task.cancel()
        # Awaited, not just cancelled: the bridges release real resources in their
        # own finally blocks (GATT StopNotify, D-Bus and UDP sockets, the udev
        # observer thread, evdev fds), and gather may propagate one bridge's failure
        # while its siblings still unwind.
        await asyncio.gather(*tasks, return_exceptions=True)
