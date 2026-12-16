# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Synchronous STATUS transport, plus the two verdicts every reader of the
fan-in and outputd STATUS replies shares: work-loop progress and the outputd
backend. Callers own their own transport limits and failure policy."""
from __future__ import annotations

import json
import logging
import socket
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, cast

from jasper.platform.log_event import log_event

from . import wire

if TYPE_CHECKING:
    from .status_types import OutputdStatus


logger = logging.getLogger("jasper.platform.status_socket")

# Seconds, TOTAL deadline for connect + send + every recv. 3.0 keeps the
# 1.0 s-per-operation worst-case budget for a boot-time caller on the
# 415 MB Pi Zero 2 W.
DEFAULT_STATUS_TIMEOUT_SECONDS = 3.0
_RECV_CHUNK_BYTES = 65536
# 1 MiB: the one ceiling every local STATUS read shares (sync here, async via
# jasper.platform.uds) — far above any real reply, so growing a diagnostic
# surface can never blind a reader. A caller reading a narrower surface passes
# its own smaller `max_bytes`.
STATUS_MAX_BYTES = 1024 * 1024

FANIN_STATUS_SOCKET = "/run/jasper-fanin/control.sock"
MUX_CONTROL_SOCKET_PATH = "/run/jasper-mux/control.sock"
OUTPUTD_STATUS_SOCKET = "/run/jasper-outputd/control.sock"
VOICE_CONTROL_SOCKET_PATH = "/run/jasper/voice.sock"

# Ceilings on each owner's STATUS `watchdog.last_progress_age_ms`, in
# milliseconds — above them the transport is stale. Fan-in's is deliberately
# the LOOSER of the two: a stalled fan-in starves CamillaDSP, which empties the
# ring, so outputd latches deaf at 2 s; tripping fan-in earlier than 5 s would
# report the symptom ahead of its own cause.
FANIN_STALE_MS = 5000
OUTPUTD_STALE_MS = 3000
_STALE_MS = {"fanin": FANIN_STALE_MS, "outputd": OUTPUTD_STALE_MS}


@dataclass(frozen=True)
class WorkLoopProgress:
    """A daemon's ``watchdog.last_progress_age_ms`` judged against its ceiling.

    ``unreported``: the reply has no non-negative numeric age.
    """

    state: Literal["fresh", "stale", "unreported"]
    age_ms: int | float | None
    stale_ms: int


def work_loop_progress(
    status: Mapping[str, Any], daemon: Literal["fanin", "outputd"],
) -> WorkLoopProgress:
    """Judge an already-read STATUS reply's work-loop progress age."""
    stale_ms = _STALE_MS[daemon]
    watchdog = status.get("watchdog")
    age = watchdog.get("last_progress_age_ms") if isinstance(watchdog, Mapping) else None
    if isinstance(age, bool) or not isinstance(age, (int, float)) or age < 0:
        return WorkLoopProgress("unreported", None, stale_ms)
    return WorkLoopProgress("stale" if age > stale_ms else "fresh", age, stale_ms)


@dataclass(frozen=True)
class OutputdBackend:
    """outputd's ``backend`` field: ``alsa`` is the only backend that reaches a
    DAC; ``unreported`` means the reply carries no ``backend`` at all."""

    state: Literal["alsa", "other", "unreported"]
    backend: Any


def outputd_backend(status: Mapping[str, Any]) -> OutputdBackend:
    """Judge an already-read outputd STATUS reply's backend."""
    backend = status.get("backend")
    if backend is None:
        return OutputdBackend("unreported", None)
    return OutputdBackend("alsa" if backend == "alsa" else "other", backend)


def read_status_socket(
    path: str,
    *,
    timeout: float = DEFAULT_STATUS_TIMEOUT_SECONDS,
    max_bytes: int = STATUS_MAX_BYTES,
) -> dict[str, Any]:
    """Connect to a JTS ``STATUS\\n`` control socket and return its JSON reply.

    ``timeout`` is a TOTAL deadline across connect, send and every recv, not a
    per-operation one: a daemon dribbling a byte per timeout window must not be
    able to hold a caller open indefinitely. The reply is capped at
    ``max_bytes``, and decoded lossily so a stray byte in an
    otherwise well-formed reply does not cost a caller the counters it came for.

    Raises the underlying ``OSError`` / ``TimeoutError`` on a connect/read
    failure or an over-cap reply, ``json.JSONDecodeError`` on an unparseable
    reply, and ``ValueError`` when the reply's JSON root is not an object — so
    a caller that wants to classify or surface the specific failure can.
    Callers that prefer fail-soft ``None`` should use
    :func:`read_status_socket_or_none`.
    """

    deadline = time.monotonic() + timeout

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        def arm_remaining_timeout() -> None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise socket.timeout("STATUS response deadline exceeded")
            sock.settimeout(remaining)

        arm_remaining_timeout()
        sock.connect(path)
        arm_remaining_timeout()
        sock.sendall(wire.encode(wire.STATUS))
        chunks: list[bytes] = []
        received = 0
        while True:
            arm_remaining_timeout()
            chunk = sock.recv(_RECV_CHUNK_BYTES)
            if not chunk:
                break
            received += len(chunk)
            if received > max_bytes:
                raise OSError("STATUS response exceeds byte limit")
            chunks.append(chunk)
    parsed = json.loads(b"".join(chunks).decode("utf-8", errors="replace"))
    if not isinstance(parsed, dict):
        raise ValueError(
            f"STATUS response root is {type(parsed).__name__}, not an object"
        )
    return parsed


def read_status_socket_or_none(
    path: str,
    *,
    timeout: float = DEFAULT_STATUS_TIMEOUT_SECONDS,
    max_bytes: int = STATUS_MAX_BYTES,
) -> dict[str, Any] | None:
    """Fail-soft wrapper around :func:`read_status_socket`.

    Returns ``None`` (logging ``status_socket.unavailable`` at DEBUG) instead of raising
    when the socket is unreachable or its reply is malformed — an unreachable
    daemon is an expected state when snapshotting route health, not an error
    that should abort the caller.
    """

    try:
        return read_status_socket(path, timeout=timeout, max_bytes=max_bytes)
    except (OSError, ValueError) as e:
        log_event(
            logger,
            "status_socket.unavailable",
            source=path,
            error=str(e),
            level=logging.DEBUG,
        )
        return None


def read_outputd_status(
    path: str = OUTPUTD_STATUS_SOCKET, *, timeout: float = 1.0,
) -> OutputdStatus | None:
    """jasper-outputd's STATUS reply, or ``None`` when it cannot be read."""
    return cast("OutputdStatus | None", read_status_socket_or_none(path, timeout=timeout))


__all__ = [
    "DEFAULT_STATUS_TIMEOUT_SECONDS",
    "FANIN_STALE_MS",
    "FANIN_STATUS_SOCKET",
    "OUTPUTD_STALE_MS",
    "OutputdBackend",
    "WorkLoopProgress",
    "STATUS_MAX_BYTES",
    "MUX_CONTROL_SOCKET_PATH",
    "OUTPUTD_STATUS_SOCKET",
    "VOICE_CONTROL_SOCKET_PATH",
    "outputd_backend",
    "read_outputd_status",
    "read_status_socket",
    "read_status_socket_or_none",
    "work_loop_progress",
]
