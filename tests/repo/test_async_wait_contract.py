# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import asyncio

import pytest

from tests._async_wait import DEFAULT_SIGNAL_TIMEOUT_S, wait_signalled


async def test_wait_signalled_returns_once_the_event_fires() -> None:
    event = asyncio.Event()
    event.set()
    await wait_signalled(event, "already signalled", timeout=1.0)


async def test_wait_signalled_fails_fast_instead_of_hanging() -> None:
    never = asyncio.Event()

    with pytest.raises(AssertionError, match="never signalled within 0.05s"):
        await wait_signalled(never, "a signal nobody sends", timeout=0.05)


async def test_wait_signalled_names_the_dead_producer_as_the_cause() -> None:
    """The reason the fix exists: report the swallowed producer error."""

    stranded = asyncio.Event()

    async def dies_before_signalling() -> None:
        raise TimeoutError("DSP writer lock was unavailable after 0.501s")

    producer = asyncio.create_task(dies_before_signalling())
    await asyncio.sleep(0)

    with pytest.raises(AssertionError) as raised:
        await wait_signalled(
            stranded,
            "owner acquired the lock",
            timeout=0.05,
            producer=producer,
        )

    assert "the task expected to signal it died first" in str(raised.value)
    assert "DSP writer lock was unavailable" in str(raised.value)
    assert isinstance(raised.value.__cause__, TimeoutError)


async def test_wait_signalled_reports_no_cause_for_a_cancelled_producer() -> None:
    """A cancelled producer is not a fault to blame the timeout on."""

    stranded = asyncio.Event()

    async def parked() -> None:
        await asyncio.Event().wait()

    producer = asyncio.create_task(parked())
    await asyncio.sleep(0)
    producer.cancel()
    with pytest.raises(asyncio.CancelledError):
        await producer

    with pytest.raises(AssertionError) as raised:
        await wait_signalled(stranded, "a signal", timeout=0.05, producer=producer)

    assert "died first" not in str(raised.value)
    assert raised.value.__cause__ is None


def test_default_signal_timeout_is_a_hang_breaker_not_a_timing_assertion() -> None:
    """Far above any budget the guarded tests actually assert (<= 1.0s)."""

    assert DEFAULT_SIGNAL_TIMEOUT_S >= 5.0
