# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The client for JTS's line-oriented control sockets.

voice_daemon, jasper-mux, jasper-fanin and jasper-outputd all speak one shape: one ASCII
command line in, one JSON-object line back, ``{"error": ...}`` for a refusal. A wire-level
failure raises ``RuntimeError``; a transport failure raises the underlying
``OSError``/``TimeoutError``.
"""
from __future__ import annotations

import asyncio
import json
import time
from typing import Any

from . import wire
from .status_socket import (
    FANIN_STATUS_SOCKET,
    MUX_CONTROL_SOCKET_PATH,
    STATUS_MAX_BYTES,
    read_status_socket_or_none,
)

# Seconds. voice_daemon creates its control socket last during startup (~2 s after process
# start), and a command in that window would surface as a hard "not running" 503. Well under
# the client's 2.0 s HTTP timeout (control_client.DEFAULT_TIMEOUT), so a caller sees one
# clean 503 rather than its own request timing out mid-retry. A STATUS read does not wait:
# "not there" is its answer.
_CONNECT_RETRY_INTERVAL_SEC = 0.25
_CONNECT_RETRY_BUDGET_SEC = 1.2

async def _connect(
    socket_path: str, retry_budget_sec: float,
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """Retry a not-yet-bound socket for up to ``retry_budget_sec``."""
    deadline = time.monotonic() + retry_budget_sec
    while True:
        try:
            return await asyncio.open_unix_connection(socket_path)  # unbounded: bounded by this loop's own retry_budget_sec wall-clock deadline
        except (FileNotFoundError, ConnectionRefusedError):
            if time.monotonic() >= deadline:
                raise
            await asyncio.sleep(_CONNECT_RETRY_INTERVAL_SEC)


async def daemon_command(
    socket_path: str,
    command: str,
    *,
    timeout: float,
    daemon: str,
    connect_retry_budget_sec: float = 0.0,
) -> dict[str, Any]:
    """Send one ASCII command line and return the daemon's JSON object.

    ``timeout`` is seconds, ONE deadline covering connect, send and response: per-stage
    timeouts multiply the advertised bound.
    """
    if not command or "\n" in command or "\r" in command:
        raise ValueError(f"{daemon} command must be one non-empty line")
    if timeout <= 0:
        raise ValueError(f"{daemon} command timeout must be positive")

    async def exchange() -> bytes:
        reader, writer = await _connect(socket_path, connect_retry_budget_sec)
        try:
            writer.write((command + "\n").encode("ascii"))
            await writer.drain()
            return await reader.readline()
        finally:
            # No ``wait_closed()``: a broken transport could suppress cancellation there and
            # outlive the caller's total deadline.
            try:
                writer.close()
            except (OSError, RuntimeError):
                pass

    async with asyncio.timeout(timeout):
        line = await exchange()
    if not line:
        raise RuntimeError(f"{daemon} returned no response")
    try:
        payload = json.loads(line.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"{daemon} returned invalid JSON") from exc
    if not isinstance(payload, dict):
        raise RuntimeError(f"{daemon} returned non-object JSON")
    if "error" in payload:
        raise RuntimeError(str(payload["error"]))
    return payload


async def voice_socket_command(
    socket_path: str, cmd: str, *, timeout: float = 5.0,
) -> dict[str, Any]:
    """One command to voice_daemon's control socket. ``timeout`` is seconds; the default
    covers session-state commands, and a cue needs more (~6 s for a 5 s cue plus
    duck/restore and drain)."""
    return await daemon_command(
        socket_path,
        cmd,
        timeout=timeout,
        daemon="voice_daemon",
        connect_retry_budget_sec=0.0 if cmd == wire.STATUS else _CONNECT_RETRY_BUDGET_SEC,
    )


async def mux_socket_command(
    cmd: str,
    *,
    socket_path: str = MUX_CONTROL_SOCKET_PATH,
    timeout: float = 2.0,
) -> dict[str, Any]:
    """One command to jasper-mux's control socket. The web frontend must not talk to fan-in
    directly: mux owns the manual-vs-auto source policy."""
    return await daemon_command(
        socket_path, cmd, timeout=timeout, daemon="jasper-mux",
    )


async def fanin_command(
    command: str,
    *,
    socket_path: str = FANIN_STATUS_SOCKET,
    timeout_sec: float = 2.0,
) -> dict[str, Any]:
    return await daemon_command(
        socket_path, command, timeout=timeout_sec, daemon="jasper-fanin",
    )


async def local_status_json(
    socket_path: str,
    *,
    timeout: float = 2.0,
    max_bytes: int = STATUS_MAX_BYTES,
) -> dict | None:
    """Read STATUS JSON to EOF within one deadline; None on failure."""
    return await asyncio.to_thread(
        read_status_socket_or_none, socket_path, timeout=timeout, max_bytes=max_bytes,
    )
