# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The voice connection reconnect supervisor, shared by every provider."""
from __future__ import annotations

import asyncio
import errno
import logging
import re
import socket
import ssl
import time
from typing import TYPE_CHECKING, Callable

from jasper.platform.backoff import RECONNECT_INITIAL_BACKOFF_SEC, reconnect_delay, sleep_or_nudge
from jasper.platform.log_event import log_event
from jasper.platform.os_fault import exception_chain, root_os_error
from jasper.platform.secret_redaction import redact_secrets
from .session import ConnectionState, CuePlayer

if TYPE_CHECKING:
    from ._base import BaseLiveConnection

logger = logging.getLogger(__name__)

OUT_OF_CREDIT_CUE_SLUG = "provider_out_of_credit"
NEEDS_ATTENTION_CUE_SLUG = "provider_needs_attention"
CANT_CONNECT_CUE_SLUG = "cant_connect"
NETWORK_DOWN_CUE_SLUG = "network_down"

# On the default 1/2/4/8 s ±25 % schedule (jasper/platform/backoff.py) the fourth
# attempt lands ~15 s after the drop: past a Wi-Fi roam or a DHCP renew,
# still ahead of a rebooting router coming back.
NETWORK_DOWN_ATTEMPTS = 4

# The link itself is gone: name resolution failed, or no route to the
# provider. Everything else an unreachable host produces — refused,
# reset, timed out, TLS — is an ordinary blip and stays silent.
_NETWORK_DOWN_ERRNOS = frozenset({
    socket.EAI_AGAIN, socket.EAI_NONAME,
    errno.ENETUNREACH, errno.EHOSTUNREACH, errno.ENETDOWN,
})

# asyncio folds a dual-stack connect that failed on every address into one
# errno-less OSError("Multiple exceptions: [Errno 101] ..., [Errno 101] ...").
_FOLDED_ERRNO = re.compile(r"\[Errno (-?\d+)\]")

# Markers that a rejection body blames the account's balance rather than its
# configuration: the xAI 403 reads "used all available credits or reached its
# monthly spending limit"; OpenAI sends `insufficient_quota`.
_OUT_OF_CREDIT_MARKERS = (
    "credit", "quota", "billing", "spending limit", "payment",
)

# RFC 6455 close codes that mean the peer refused what we sent, not that
# the link failed: 1002 protocol error, 1003 unsupported data, 1007
# invalid frame payload. `is_transient` also runs on every mid-session
# reconnect failure, so anything added here rules those terminal too.
#
# 1008 (policy violation) is deliberately excluded: Gemini uses it for an
# expired session-resumption handle, which heals once the handle is dropped.
_PROVIDER_REJECTION_CLOSE_CODES = frozenset({1002, 1003, 1007})

# Fits a provider's JSON error body; an HTML error page cannot flood the
# journal or /state.
FAILURE_DETAIL_LIMIT = 300

# Nothing past this can reach the truncated output, so bounding the scan
# cannot hide a credential from redaction; it only stops a multi-megabyte
# error page from costing proportional memory on a 1 GB Pi.
_SCAN_LIMIT = FAILURE_DETAIL_LIMIT * 4


def _rejection_text(exc: BaseException, *, literals: tuple[str, ...] = ()) -> str:
    """The provider's own reason, redacted and collapsed, untruncated.

    Prefers the response body: websockets renders a refused handshake as a
    bare "server rejected WebSocket connection: HTTP 403".

    ``literals`` are secret values the caller holds that `redact_secrets`'s
    prefix patterns may not match (ADR-0243). Redaction precedes any
    truncation, so a clipped tail cannot leave half a credential behind.
    """
    response = getattr(exc, "response", None)
    body = getattr(response, "body", None)
    if isinstance(body, (bytes, bytearray)):
        body = bytes(body[:_SCAN_LIMIT]).decode("utf-8", "replace")
    if isinstance(body, str) and body.strip():
        status = getattr(response, "status_code", None)
        text = f"HTTP {status}: {body}" if status else body
    else:
        text = str(exc)
    redacted = redact_secrets(text[:_SCAN_LIMIT], literals=literals)
    return " ".join(redacted.split())


def failure_detail(exc: BaseException, *, literals: tuple[str, ...] = ()) -> str:
    """A one-line, secret-free cause for logs and ``/state``."""
    text = _rejection_text(exc, literals=literals)
    if len(text) > FAILURE_DETAIL_LIMIT:
        text = text[:FAILURE_DETAIL_LIMIT - 3] + "..."
    return text or type(exc).__name__


def http_status(exc: BaseException) -> int | None:
    """websockets puts it on ``.status_code``; httpx-style SDK errors on
    ``.response.status_code``."""
    status = getattr(exc, "status_code", None)
    if status is None:
        status = getattr(getattr(exc, "response", None), "status_code", None)
    return status


_ABSENT = object()


def provider_code(exc: BaseException) -> int | None:
    """The code a failure carries where ``http_status`` cannot see it.

    google-genai's ``APIError`` puts its code on ``.code``; a websockets
    ``ConnectionClosed`` puts the RFC 6455 close code on ``.rcvd.code``.
    Never read its own ``.code``: that property is deprecated (websockets
    13.1+) and synthesizes 1006 when no close frame was received."""
    rcvd = getattr(exc, "rcvd", _ABSENT)
    if rcvd is _ABSENT:
        candidate = getattr(exc, "code", None)
    else:
        candidate = getattr(rcvd, "code", None)
    if isinstance(candidate, int) and not isinstance(candidate, bool):
        return candidate
    return None


def peer_initiated_close(exc: BaseException) -> bool:
    """Whether the peer, not us, sent the close frame carrying the code.

    RFC 6455 makes the receiver echo a close code back, so a code our own
    client chose (1007 for a truncated text frame, say) arrives on ``.rcvd``
    indistinguishable from a rejection. websockets records who moved first in
    ``.rcvd_then_sent``: only ``False`` means we did.

    google-genai raises its ``APIError`` inside the ``except`` that caught
    the close, so there the flag is read off the first close in the error's
    chain which received the same code. See #3895."""
    code = provider_code(exc)
    for link in exception_chain(exc, context=True):
        flag = getattr(link, "rcvd_then_sent", _ABSENT)
        if flag is not _ABSENT and provider_code(link) == code:
            return flag is not False
    return True


# See ADR-0215
def openai_error_is_terminal(*, code: str | None, error_type: str | None) -> bool:
    return error_type == "invalid_request_error" and code != "rate_limit_exceeded"


def is_transient(exc: BaseException) -> bool:
    """Whether retrying this failure can plausibly fix it. If not, a human
    must act. A 409 is a race against a recently closed prior session. See
    ADR-0215."""
    # Ahead of ValueError, which a certificate error also is: the Pi has no
    # battery clock, so a good certificate fails until the time sync.
    if isinstance(exc, ssl.SSLError):
        return True
    # Local-validation errors.
    if isinstance(exc, (TypeError, ValueError, ImportError, AttributeError)):
        return False
    status = http_status(exc)
    if status is not None:
        if status in (401, 403, 404):
            return False
        if 400 <= status < 500 and status != 429 and status != 409:
            return False
        return True
    code = provider_code(exc)
    if code is not None:
        if code in _PROVIDER_REJECTION_CLOSE_CODES and peer_initiated_close(exc):
            return False
        if 400 <= code < 500 and code != 429 and code != 409:
            return False
    return True


def is_network_down(exc: BaseException) -> bool:
    """Whether this failure is the household's own link being down.

    Only the ``errno`` tells it from a provider blip. The remedy is the Wi-Fi
    rather than the account, so it earns its own cue even though retrying may
    still fix it. See ADR-0215."""
    fault = root_os_error(exc)
    if fault is None:
        return False
    if fault.errno is None:
        codes = {int(code) for code in _FOLDED_ERRNO.findall(str(fault))}
        return not codes.isdisjoint(_NETWORK_DOWN_ERRNOS)
    return fault.errno in _NETWORK_DOWN_ERRNOS


def outage_cue(exc: BaseException) -> str | None:
    """The pre-baked cue that names the remedy, or ``None`` while retrying can
    still fix it. A network-down failure keeps retrying and still names a
    remedy. See ADR-0215."""
    if is_network_down(exc):
        return NETWORK_DOWN_CUE_SLUG
    if is_transient(exc):
        return None
    lowered = _rejection_text(exc).lower()
    if any(marker in lowered for marker in _OUT_OF_CREDIT_MARKERS):
        return OUT_OF_CREDIT_CUE_SLUG
    return NEEDS_ATTENTION_CUE_SLUG


class OutageTracker:
    """The current outage of one connection.

    The announcement is edge-triggered: the cue fires on the first terminal
    failure after the connection last worked, never on a timer, and again
    when the remedy changes mid-outage. The network-down cue alone waits for
    ``NETWORK_DOWN_ATTEMPTS`` consecutive failures, so a dropped link that
    comes back never speaks; ``cue`` is current from the first one, because
    the wake path reads it. See ADR-0215."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.detail: str | None = None
        self.cue: str | None = None
        self._announced: str | None = None
        self._network_streak = 0
        self._cb: CuePlayer | None = None
        # Strong references: asyncio holds only weak ones.
        self._tasks: set[asyncio.Task] = set()
        self._clock = clock
        # Monotonic time of the outage's first failure; None while healthy.
        self._outage_started_at: float | None = None

    @property
    def wake_cue(self) -> str:
        return self.cue or CANT_CONNECT_CUE_SLUG

    def set_callback(self, cb: CuePlayer | None) -> None:
        """None keeps the edge and its log line but plays nothing."""
        self._cb = cb

    def _announce(self, cue: str) -> None:
        if self._cb is None:
            return
        # Cue playback must not stall the reconnect cadence.
        task = asyncio.create_task(
            self._cb(cue),
            name="jasper-supervisor-escalation-cue",
        )
        self._tasks.add(task)
        task.add_done_callback(lambda done: self._on_cue_task_done(done, cue))

    def _on_cue_task_done(self, task: asyncio.Task, cue: str) -> None:
        self._tasks.discard(task)
        try:
            exc = task.exception()
        except asyncio.CancelledError:
            return
        if exc is not None:
            log_event(
                logger,
                "voice.supervisor.cue_failed",
                cue=cue,
                exc_type=type(exc).__name__,
                level=logging.WARNING,
            )

    def on_failure(
        self, exc: BaseException, *, literals: tuple[str, ...] = (),
    ) -> None:
        """Record a failed session open, announcing a terminal one once."""
        self.detail = failure_detail(exc, literals=literals)
        if self._outage_started_at is None:
            self._outage_started_at = self._clock()
        # Latest failure wins, so a transient failure after a terminal
        # one reads as transient again.
        cue = outage_cue(exc)
        self.cue = cue
        if cue == NETWORK_DOWN_CUE_SLUG:
            self._network_streak += 1
        else:
            self._network_streak = 0
        if cue is None or cue == self._announced:
            return
        if self._network_streak and self._network_streak < NETWORK_DOWN_ATTEMPTS:
            return
        self._announced = cue
        log_event(
            logger,
            "voice.connection.outage",
            cue=cue,
            exc=type(exc).__name__,
            level=logging.WARNING,
        )
        self._announce(cue)

    def on_recovery(self) -> None:
        """Clear the outage and re-arm; silent unless one was in progress."""
        started = self._outage_started_at
        if started is not None:
            duration = self._clock() - started
            self._outage_started_at = None
            log_event(
                logger,
                "voice.connection.restored",
                duration_s=round(duration, 3),
                announced=self._announced is not None,
            )
        self.detail = None
        self.cue = None
        self._announced = None
        self._network_streak = 0


class Deferred:
    """One reconnect held back until the turn in flight is released, so it
    does not cut the user off mid-reply.

    The flag is cleared BEFORE ``fire`` runs, so a re-entrant release cannot
    double-fire."""

    def __init__(self) -> None:
        self._pending = False

    @property
    def pending(self) -> bool:
        return self._pending

    def request(self) -> None:
        self._pending = True

    def clear(self) -> None:
        self._pending = False

    def fire_if_pending(self, fire: Callable[[], object]) -> bool:
        """Returns whether it fired."""
        if not self._pending:
            return False
        self._pending = False
        fire()
        return True


AWAIT_CONNECTED_TIMEOUT_SEC = RECONNECT_INITIAL_BACKOFF_SEC * (1 + 2 + 4 + 8)


async def await_connected(conn: BaseLiveConnection) -> None:
    """Wait for an open session so a turn never opens against a half-open WS.

    Raising on the bound puts a connection that never comes back on the
    caller's failure path, which plays a cue, instead of hanging the wake."""
    if conn._connected_event.is_set():
        return
    try:
        await asyncio.wait_for(
            conn._connected_event.wait(), timeout=AWAIT_CONNECTED_TIMEOUT_SEC,
        )
    except asyncio.TimeoutError:
        raise RuntimeError(f"{conn._log_tag} not connected after backoff window")


def request_planned_reopen(conn: BaseLiveConnection) -> None:
    """Ask the supervisor for a fresh session on a healthy connection.

    One reopener per connection slot: the caller never opens a session of its
    own beside the supervisor's."""
    conn._connected_event.clear()
    conn._planned_rotate = True
    conn._reconnect_event.set()


def request_unplanned_reopen(conn: BaseLiveConnection) -> None:
    """Ask the supervisor to reopen after a failure, which never inherits a
    queued rotation's zero-backoff first attempt."""
    conn._planned_rotate = False
    conn._reconnect_event.set()


def hand_off_first_connect(
    conn: BaseLiveConnection, exc: Exception, *, literals: tuple[str, ...] = (),
) -> None:
    """Give up a failed first connect to the reconnect supervisor.

    It is not classified and does not exit: the daemon stays up, with wake
    word, cues and local tools alive, until the provider answers. See
    ADR-0238."""
    log_event(
        logger,
        "voice.initial_connect.failed",
        provider=conn.PROVIDER_NAME,
        exc=type(exc).__name__,
        reason=failure_detail(exc, literals=literals),
        level=logging.WARNING,
    )
    request_unplanned_reopen(conn)


async def run_connection_supervisor(conn: BaseLiveConnection) -> None:
    """Reconnect for the connection's lifetime."""
    while not conn._stopping.is_set():
        await conn._reconnect_event.wait()
        if conn._stopping.is_set():
            return
        # Cleared before the work so a signal during reopen survives. See #3915.
        conn._reconnect_event.clear()
        log_event(
            logger,
            "voice.supervisor.wake",
            provider=conn.PROVIDER_NAME,
            state=conn._state.value,
            # Read before the run below spends it.
            planned=conn._planned_rotate,
        )
        await run_reconnect_with_backoff(conn)
        log_event(
            logger,
            "voice.supervisor.wait",
            provider=conn.PROVIDER_NAME,
            state=conn._state.value,
        )


async def run_reconnect_with_backoff(conn: BaseLiveConnection) -> None:
    """Tear the session down, then reopen until it takes.

    A planned rotation is not a failure, so its first attempt does not
    wait."""
    planned_rotate = conn._planned_rotate
    conn._planned_rotate = False
    async with conn._state_lock:
        conn._set_state(ConnectionState.RECONNECTING)
    if conn._active_turn is not None:
        conn._active_turn._on_connection_lost()
    # Before a new one opens, or a half-open WS leaks through the SDK.
    await conn._teardown_session()
    # This reconnect subsumes any deferred one.
    conn._deferred_reconnect.clear()
    # Free the slot before reconnect so a wake need not wait for the daemon's release.
    if conn._active_turn is not None:
        async with conn._turn_lock:
            conn._active_turn = None

    # Seeds the first delay; the previous failure's classification picks
    # every one after that.
    last_transient = True
    conn._nudge_event.clear()
    attempt = 0
    while not conn._stopping.is_set():
        attempt += 1
        if attempt == 1 and planned_rotate:
            delay = 0.0
        else:
            delay = reconnect_delay(attempt, transient=last_transient)
        async with conn._state_lock:
            conn._set_state(ConnectionState.PAUSED_FOR_BACKOFF)
        logger.info(
            "%s reconnect attempt %d after %.1fs backoff",
            conn._log_tag, attempt, delay,
        )
        # Interruptible, or the 15-minute terminal poll would ignore
        # `request_reconnect_now`.
        await sleep_or_nudge(delay, conn._nudge_event, sleep=conn._sleep)
        if conn._stopping.is_set():
            return
        # This attempt answers every nudge so far. Cleared here, not inside the
        # wait, or one raised during the previous attempt would be discarded.
        conn._nudge_event.clear()
        try:
            await conn._open_session()
        except Exception as e:  # noqa: BLE001
            transient = is_transient(e)
            conn._on_reconnect_attempt_failed(e, attempt, transient)
            if transient and not last_transient:
                # The provider stopped rejecting us and now only fails
                # normally, so restart the ramp at 1 s.
                attempt = 0
            last_transient = transient
            continue
        if attempt > 1:
            log_event(
                logger,
                "voice.supervisor.reconnected",
                provider=conn.PROVIDER_NAME,
                attempt=attempt,
            )
        return
