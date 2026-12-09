# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Bounded `asyncio.Event` waits for race and cancellation tests.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from typing import Any

#: Generous by design — every coordination point these tests use settles
#: in milliseconds when it settles at all, so anything near this bound
#: means "stranded", not "slow". Large enough that a loaded box does not
#: turn a passing test red.
DEFAULT_SIGNAL_TIMEOUT_S = 10.0


def _producer_failure(producer: asyncio.Task | None) -> BaseException | None:
    """Return the exception a stranded wait's producer died with, if any."""

    if producer is None or not producer.done() or producer.cancelled():
        return None
    return producer.exception()


async def wait_signalled(
    event: asyncio.Event,
    what: str,
    *,
    timeout: float = DEFAULT_SIGNAL_TIMEOUT_S,
    producer: asyncio.Task | None = None,
) -> None:
    """Await `event`, failing fast instead of hanging if it never fires.
    """

    try:
        await asyncio.wait_for(event.wait(), timeout)
    except TimeoutError:
        cause = _producer_failure(producer)
        detail = f"{what} was never signalled within {timeout}s"
        if cause is not None:
            detail += f"; the task expected to signal it died first: {cause!r}"
        raise AssertionError(detail) from cause


async def wait_until(
    predicate: Callable[[], bool],
    *,
    timeout: float = 1.0,
    interval: float = 0.01,
) -> None:
    """Poll an in-memory condition without duplicating async timeout loops."""

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(interval)
    raise AssertionError("condition not met before timeout")


async def settle(turns: int) -> None:
    """Yield `turns` event-loop turns without advancing wall time, so ready
    callbacks run and a would-be poller or immediate retry shows itself."""

    for _ in range(turns):
        await asyncio.sleep(0)


def wait_until_sync(
    predicate: Callable[[], bool],
    *,
    timeout: float = DEFAULT_SIGNAL_TIMEOUT_S,
    interval: float = 0.01,
) -> None:
    """Synchronous twin of `wait_until`, for tests polling from a plain
    thread rather than an event loop (e.g. a background-thread runner's
    completion).
    """

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(interval)
    raise AssertionError(f"condition not met within {timeout}s")


async def wait_writer_lock_waiting(
    caplog: Any,
    source: str,
    *,
    timeout: float = DEFAULT_SIGNAL_TIMEOUT_S,
) -> None:
    """Wait until `source` announces it is blocked on the DSP writer lock.
    """

    def announced() -> bool:
        return any(
            "event=dsp.writer_lock" in record.message
            and "result=waiting" in record.message
            and f"source={source}" in record.message
            for record in caplog.records
        )

    try:
        await wait_until(announced, timeout=timeout)
    except AssertionError:
        raise AssertionError(
            f"{source} never announced a wait on the DSP writer lock"
        ) from None
