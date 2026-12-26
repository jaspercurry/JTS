# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Attempt a graph restore, and wait for one to FINISH before a caller's cancellation propagates.

:func:`attempt_graph_restore` runs the restore and never raises. :func:`resilient_restore` /
:func:`await_restore_task_resilient` run it as a TASK, so a cancel aimed at the awaiter lands on the shield rather
than on the restore, and keep waiting through a repeat cancel. A bare ``await asyncio.shield(coro)`` is weaker: it
detaches the restore and lets the cancellation past it, which can strand the fader at measurement level (ADR-0179).
"""

from __future__ import annotations

import asyncio
from typing import Any, Awaitable, Callable, Coroutine, TypeVar

from jasper.camilla.client import CamillaUnavailable

__all__ = [
    "attempt_graph_restore",
    "await_restore_task_resilient",
    "resilient_restore",
]

_Restored = TypeVar("_Restored")


async def await_restore_task_resilient(
    restore_task: "asyncio.Task[_Restored]",
) -> _Restored:
    cancellation: asyncio.CancelledError | None = None
    while True:
        try:
            result = await asyncio.shield(restore_task)
            break
        except asyncio.CancelledError as exc:
            if restore_task.cancelled():
                raise
            cancellation = exc
    if cancellation is not None:
        raise cancellation
    return result


async def resilient_restore(
    operation: "Coroutine[Any, Any, _Restored]",
) -> _Restored:
    """Run one restore coroutine to completion before propagating cancellation."""
    return await await_restore_task_resilient(asyncio.create_task(operation))


_COMMISSION_OPERATION_ERRORS = (
    CamillaUnavailable,
    OSError,
    RuntimeError,
    ValueError,
    TypeError,
)


async def attempt_graph_restore(
    restore: Callable[[], Awaitable[Any]],
) -> tuple[bool, str | None]:
    """Run one graph restore and never raise: ``(took_effect, raise_message)``. It TOOK, it RAISED (message present),
    or CamillaDSP REJECTED it (``False``, no message): two different failures, so both are returned (#2198).
    Callers own the consequence.
    """
    try:
        restored = await restore()
    except _COMMISSION_OPERATION_ERRORS as exc:
        return False, str(exc)
    return restored is True, None
