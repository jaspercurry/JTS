# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""A broken cloud connection is announced once, and only when a human must act.
See ADR-0215.
"""
from __future__ import annotations

import asyncio
import contextlib
import errno
import logging
import socket
import ssl
import warnings
from typing import AsyncIterator

import pytest
from websockets.exceptions import ConnectionClosedError
from websockets.frames import Close

from jasper.voice._supervisor import (
    NEEDS_ATTENTION_CUE_SLUG,
    NETWORK_DOWN_ATTEMPTS,
    NETWORK_DOWN_CUE_SLUG,
    OUT_OF_CREDIT_CUE_SLUG,
    OutageTracker,
    is_network_down,
    is_transient,
    outage_cue,
)
from tests._async_wait import wait_until
from tests._log_events import event_fields, event_records
from tests._provider_fakes import no_wait
from tests.failure_detail_fixtures import Rejected

try:
    import google.genai  # noqa: F401

    _HAVE_GENAI = True
except ImportError:
    _HAVE_GENAI = False

_needs_genai = pytest.mark.skipif(
    not _HAVE_GENAI, reason="google-genai not installed in this environment"
)


class _Terminal(Exception):
    status_code = 403


class _OtherTerminal(Exception):
    status_code = 401


class _Status:
    def __init__(self, status_code: int) -> None:
        self.status_code = status_code


class _Coded(Exception):
    """A google-genai ``APIError`` has the code on ``.code``, never on
    ``.status_code``."""

    def __init__(self, code: int) -> None:
        self.code = code


class _StatusAndCode(_Coded):
    def __init__(self, status_code: int, code: int) -> None:
        super().__init__(code)
        self.status_code = status_code


def _provider_closed(code: int) -> ConnectionClosedError:
    """The provider opened the close; we echoed it."""
    close = Close(code, "")
    return ConnectionClosedError(close, close, rcvd_then_sent=True)


def _we_closed(code: int) -> ConnectionClosedError:
    """OUR client opened the close, for example 1007 for a truncated text frame.
    The server echoed it, as RFC 6455 requires."""
    close = Close(code, "")
    return ConnectionClosedError(close, close, rcvd_then_sent=False)


def _closed_abnormally() -> ConnectionClosedError:
    """No close frame in either direction."""
    return ConnectionClosedError(None, None, rcvd_then_sent=None)


def _translated(code: int, close: ConnectionClosedError) -> _Coded:
    """google-genai keeps the close only as the ``__context__`` of its
    ``APIError``."""
    error = _Coded(code)
    error.__context__ = close
    return error


# Captured verbatim from the live xAI 403 of ADR-0215.
_CREDIT_BODY = (
    b'{"error":"Your team has either used all available credits or reached'
    b' its monthly spending limit."}'
)


def _dns() -> OSError:
    return OSError(socket.EAI_AGAIN, "Temporary failure in name resolution")


def _wrapped(inner: BaseException) -> Exception:
    outer = RuntimeError("sdk connect failed")
    outer.__cause__ = inner
    return outer


@pytest.mark.parametrize(
    ("exc", "transient"),
    [
        (_Status(401), False),
        (_Status(403), False),
        (_Status(404), False),
        (_Status(409), True),
        (_Status(429), True),
        (_Status(502), True),
        (Rejected(403, b""), False),
        (Rejected(500, b""), True),
        (OSError("network blip"), True),
        (ssl.SSLCertVerificationError(1, "not yet valid"), True),
        (ValueError("bad config"), False),
        (TypeError("wrong shape"), False),
        (_Coded(1002), False),
        (_Coded(1003), False),
        (_Coded(1007), False),
        (_Coded(1008), True),
        (_provider_closed(1007), False),
        (_we_closed(1007), True),
        (_we_closed(1002), True),
        (_translated(1007, _we_closed(1007)), True),
        (_translated(1007, _provider_closed(1007)), False),
        (_translated(1007, _we_closed(1002)), False),
        (_provider_closed(1011), True),
        (_closed_abnormally(), True),
        (_Coded(400), False),
        (_Coded(409), True),
        (_Coded(429), True),
        (_Coded(503), True),
        (_StatusAndCode(500, 1007), True),
    ],
)
def test_is_transient_classifies_by_who_must_act(
    exc: object, transient: bool,
) -> None:
    assert is_transient(exc) is transient  # type: ignore[arg-type]


def test_is_transient_never_reads_the_deprecated_close_code() -> None:
    """The code comes from ``.rcvd.code``: the ``ConnectionClosed.code`` property
    gives a ``DeprecationWarning`` on every access."""
    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        assert is_transient(_provider_closed(1007)) is False
        assert is_transient(_closed_abnormally()) is True


@_needs_genai
@pytest.mark.parametrize(
    ("close", "transient"),
    [(_we_closed(1007), True), (_provider_closed(1007), False)],
    ids=["our-close-echoed", "provider-refused"],
)
async def test_the_sdk_setup_error_still_says_who_closed(
    monkeypatch: pytest.MonkeyPatch, close: ConnectionClosedError, transient: bool,
) -> None:
    """google-genai re-raises a setup close as an ``APIError`` without
    ``rcvd_then_sent``."""
    from google import genai
    from google.genai import errors, live

    class _Socket:
        async def send(self, _message: object) -> None:
            return None

        async def recv(self, decode: bool = True) -> bytes:
            raise close

    @contextlib.asynccontextmanager
    async def _dial(*_args: object, **_kwargs: object) -> AsyncIterator[_Socket]:
        yield _Socket()

    monkeypatch.setattr(live, "ws_connect", _dial)
    client = genai.Client(api_key="fake")
    with pytest.raises(errors.APIError) as failure:
        async with client.aio.live.connect(model="fake-model"):
            pass
    assert is_transient(failure.value) is transient


@pytest.mark.parametrize(
    ("exc", "down"),
    [
        (_dns(), True),
        (OSError(socket.EAI_NONAME, "Name or service not known"), True),
        (OSError(errno.ENETUNREACH, "Network is unreachable"), True),
        (_wrapped(_dns()), True),
        (
            OSError(
                "Multiple exceptions: "
                f"[Errno {errno.ENETUNREACH}] Connect call failed ('1.2.3.4', 443), "
                f"[Errno {errno.ENETUNREACH}] Connect call failed ('::1', 443)"
            ),
            True,
        ),
        (ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused"), False),
        (OSError("no errno"), False),
        (TimeoutError(), False),
        (Rejected(500, b""), False),
    ],
    ids=[
        "dns-eai-again",
        "dns-eai-noname",
        "no-route",
        "wrapped-by-sdk",
        "dual-stack-folded-by-asyncio",
        "refused",
        "errno-less",
        "timeout",
        "server-error",
    ],
)
def test_is_network_down_only_for_a_missing_link(
    exc: BaseException, down: bool,
) -> None:
    """Only a DNS or routing errno puts the fault on the household's own link."""
    assert is_network_down(exc) is down


@pytest.mark.parametrize(
    ("exc", "cue"),
    [
        (Rejected(403, b""), NEEDS_ATTENTION_CUE_SLUG),
        (Rejected(403, _CREDIT_BODY), OUT_OF_CREDIT_CUE_SLUG),
        (Rejected(401, b""), NEEDS_ATTENTION_CUE_SLUG),
        (Rejected(429, b""), None),
        (OSError("network blip"), None),
        (_dns(), NETWORK_DOWN_CUE_SLUG),
        (ValueError("bad config"), NEEDS_ATTENTION_CUE_SLUG),
        (_provider_closed(1007), NEEDS_ATTENTION_CUE_SLUG),
        (_we_closed(1007), None),
    ],
    ids=[
        "rejected-no-body",
        "rejected-out-of-credit",
        "bad-key",
        "rate-limited",
        "network-blip",
        "network-down",
        "local-config",
        "provider-refused-our-setup",
        "our-own-close-echoed-back",
    ],
)
def test_outage_cue_names_the_remedy(
    exc: BaseException, cue: str | None,
) -> None:
    assert outage_cue(exc) == cue


def test_outage_cue_scans_past_the_display_limit() -> None:
    """The marker is beyond FAILURE_DETAIL_LIMIT, which clips what `/state` shows."""
    body = b"x" * 400 + b' "used all available credits"'
    assert outage_cue(Rejected(403, body)) == OUT_OF_CREDIT_CUE_SLUG


async def _drive(tracker: OutageTracker, events: list[object]) -> None:
    for event in events:
        if event is None:
            tracker.on_recovery()
        else:
            tracker.on_failure(event)  # type: ignore[arg-type]
        # The cue is fire-and-forget: let the spawned task run.
        await asyncio.sleep(0)


@pytest.mark.parametrize(
    ("events", "expected"),
    [
        ([_Terminal()], [NEEDS_ATTENTION_CUE_SLUG]),
        ([OSError("blip"), OSError("blip again")], []),
        ([_Terminal(), _Terminal()], [NEEDS_ATTENTION_CUE_SLUG]),
        ([_Terminal(), _OtherTerminal()], [NEEDS_ATTENTION_CUE_SLUG]),
        (
            [_Terminal(), Rejected(403, _CREDIT_BODY)],
            [NEEDS_ATTENTION_CUE_SLUG, OUT_OF_CREDIT_CUE_SLUG],
        ),
        (
            [Rejected(403, _CREDIT_BODY), Rejected(403, _CREDIT_BODY)],
            [OUT_OF_CREDIT_CUE_SLUG],
        ),
        ([_Terminal(), None, _Terminal()], [NEEDS_ATTENTION_CUE_SLUG] * 2),
        ([_Terminal(), OSError("blip"), _Terminal()], [NEEDS_ATTENTION_CUE_SLUG]),
        ([_dns()] * (NETWORK_DOWN_ATTEMPTS - 1), []),
        ([_dns()] * NETWORK_DOWN_ATTEMPTS, [NETWORK_DOWN_CUE_SLUG]),
        (
            [*[_dns()] * NETWORK_DOWN_ATTEMPTS, None,
             *[_dns()] * NETWORK_DOWN_ATTEMPTS],
            [NETWORK_DOWN_CUE_SLUG] * 2,
        ),
        (
            [*[_dns()] * NETWORK_DOWN_ATTEMPTS, _Terminal()],
            [NETWORK_DOWN_CUE_SLUG, NEEDS_ATTENTION_CUE_SLUG],
        ),
        ([_dns(), _dns(), _Terminal()], [NEEDS_ATTENTION_CUE_SLUG]),
    ],
    ids=[
        "terminal-speaks",
        "transient-silent",
        "same-outage-speaks-once",
        "same-remedy-different-status-speaks-once",
        "changed-remedy-mid-outage-re-announces",
        "same-remedy-twice-speaks-once",
        "recovery-rearms",
        "transient-mid-outage-does-not-rearm",
        "dropped-link-retries-in-silence",
        "network-down-speaks-on-the-threshold",
        "recovery-rearms-the-network-cue",
        "wifi-back-into-a-blocked-account-speaks-both",
        "network-below-threshold-never-spoke",
    ],
)
async def test_escalation_speaks_once_per_remedy_per_outage(
    events: list[object], expected: list[str],
) -> None:
    calls: list[str] = []

    async def cb(slug: str) -> None:
        calls.append(slug)

    tracker = OutageTracker()
    tracker.set_callback(cb)
    await _drive(tracker, events)
    assert calls == expected


async def test_cue_tracks_the_latest_failure() -> None:
    """`cue` is what the wake path would play now: nothing once a retry can still
    fix the fault."""
    calls: list[str] = []

    async def cb(slug: str) -> None:
        calls.append(slug)

    tracker = OutageTracker()
    tracker.set_callback(cb)
    await _drive(tracker, [_Terminal()])
    assert tracker.cue == NEEDS_ATTENTION_CUE_SLUG

    await _drive(tracker, [OSError("blip")])
    assert tracker.cue is None

    await _drive(tracker, [_dns()])
    assert tracker.wake_cue == NETWORK_DOWN_CUE_SLUG
    assert calls == [NEEDS_ATTENTION_CUE_SLUG]

    await _drive(tracker, [Rejected(403, _CREDIT_BODY), None])
    assert tracker.cue is None
    assert tracker.detail is None


async def test_a_transient_failure_restarts_the_network_streak() -> None:
    """Only *consecutive* network failures count toward the threshold."""
    calls: list[str] = []

    async def cb(slug: str) -> None:
        calls.append(slug)

    tracker = OutageTracker()
    tracker.set_callback(cb)
    await _drive(tracker, [_dns(), RuntimeError("reset"), *[_dns()] * 3])
    assert calls == []

    await _drive(tracker, [_dns()])
    assert calls == [NETWORK_DOWN_CUE_SLUG]


async def test_on_recovery_logs_duration_and_announced(caplog) -> None:
    """A first successful connect logs no event."""
    clock = iter([100.0, 137.5, 200.0, 209.0])
    tracker = OutageTracker(clock=lambda: next(clock))

    with caplog.at_level(logging.INFO, logger="jasper.voice._supervisor"):
        tracker.on_recovery()
    assert event_records(caplog, "voice.connection.restored") == []

    tracker.on_failure(_Terminal())
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="jasper.voice._supervisor"):
        tracker.on_recovery()
    fields = event_fields(caplog, "voice.connection.restored")
    assert fields["duration_s"] == "37.5"
    assert fields["announced"] == "true"

    tracker.on_failure(OSError("blip"))
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="jasper.voice._supervisor"):
        tracker.on_recovery()
    fields = event_fields(caplog, "voice.connection.restored")
    assert fields["duration_s"] == "9.0"
    assert fields["announced"] == "false"


async def test_announce_task_failure_is_logged_not_swallowed(caplog) -> None:
    """A fire-and-forget task would otherwise fail in silence."""

    async def boom(_slug: str) -> None:
        raise RuntimeError("cue backend wedged")

    tracker = OutageTracker()
    tracker.set_callback(boom)
    with caplog.at_level(logging.WARNING, logger="jasper.voice._supervisor"):
        tracker.on_failure(_Terminal())
        # The task and its done callback are each one `call_soon` tick.
        for _ in range(3):
            await asyncio.sleep(0)

    assert tracker._tasks == set()
    fields = event_fields(caplog, "voice.supervisor.cue_failed")
    assert fields["cue"] == NEEDS_ATTENTION_CUE_SLUG
    assert fields["exc_type"] == "RuntimeError"


@_needs_genai
async def test_supervisor_speaks_once_then_recovers_silently() -> None:
    """The next good open also clears the /state failure detail."""
    from jasper.tools.registry import ToolRegistry
    from jasper.voice.gemini_session import GeminiLiveConnection
    from tests._provider_fakes import GeminiConnect

    factory = GeminiConnect()
    conn = GeminiLiveConnection(
        api_key="fake",
        model="fake-model",
        voice="Aoede",
        rotate_after_sec=0.0,
        connect_factory=factory,
        sleep=no_wait,
    )

    cue_calls: list[str] = []

    async def cb(slug: str) -> None:
        cue_calls.append(slug)

    conn.set_failure_escalation_cb(cb)
    await conn.start(ToolRegistry(), "system")
    try:
        factory.next_exceptions = [Rejected(403, b"")]

        class _Drop(Exception):
            class _Rcvd:
                code = 1006
                reason = "abnormal"

            rcvd = _Rcvd()

        factory.sessions[0].feed_error(_Drop())

        await wait_until(lambda: len(factory.sessions) >= 2, timeout=3.0)
        await asyncio.sleep(0.05)
        assert cue_calls == [NEEDS_ATTENTION_CUE_SLUG]
        assert conn.last_failure_detail() is None
    finally:
        await conn.stop()
