# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Snapserver JSON-RPC client and the group-to-stream binding pin.

Snapcast persists group-to-stream bindings in ``server.json`` across restarts
and re-installs. A group bound to a missing stream plays silence while every
unit stays green, so the leader re-binds every persisted group, connected or
not, to the ``jts`` stream. Health reads who is connected, to which stream, at
what volume. Stdlib only; every I/O entry point is fail-soft.
"""
from __future__ import annotations

import json
import logging
import time
import urllib.request
from typing import Any, Callable

from jasper.platform.log_event import log_event

logger = logging.getLogger(__name__)

# snapserver's packaged default HTTP JSON-RPC endpoint; we ship no override.
SNAPSERVER_RPC_URL = "http://127.0.0.1:1780/jsonrpc"

# A healthy snapserver answers in ~1 ms on loopback; this bounds a hung accept.
_RPC_TIMEOUT_SEC = 1.0


def rpc_call(
    method: str, params: dict | None = None, *, url: str = SNAPSERVER_RPC_URL,
) -> dict | None:
    """Return a JSON-RPC result object, or None on failure or a bad payload."""
    body = {"id": 1, "jsonrpc": "2.0", "method": method}
    if params is not None:
        body["params"] = params
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=_RPC_TIMEOUT_SEC) as resp:
            payload = json.loads(resp.read().decode())
        result = payload.get("result")
        return result if isinstance(result, dict) else None
    except Exception as e:  # noqa: BLE001 — fail-soft by contract
        logger.debug("snapcast rpc %s failed: %s", method, e)
        return None


Transport = Callable[..., "dict | None"]


def _int_or(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def summarize_groups(status: dict) -> list[dict[str, Any]]:
    """Flatten Server.GetStatus into one row per client, carrying its group's stream
    binding. Missing keys default safe (snapcast minor-version drift). PURE."""
    rows: list[dict[str, Any]] = []
    for group in status.get("server", {}).get("groups", []):
        stream_id = group.get("stream_id", "")
        for client in group.get("clients", []):
            volume = client.get("config", {}).get("volume", {})
            rows.append({
                "group_id": group.get("id", ""),
                "stream_id": stream_id,
                "client_id": client.get("id", ""),
                "name": client.get("host", {}).get("name", ""),
                "connected": bool(client.get("connected", False)),
                "group_muted": bool(group.get("muted", False)),
                "muted": bool(volume.get("muted", False)),
                "volume_percent": _int_or(volume.get("percent", 100), 100),
            })
    return rows


def read_stream_clients(
    *, url: str = SNAPSERVER_RPC_URL, transport: Transport = rpc_call,
) -> list[dict[str, Any]] | None:
    """Current client binding rows, or None when snapserver is unreachable. One RPC."""
    status = transport("Server.GetStatus", url=url)
    if status is None:
        return None
    return summarize_groups(status)


class _ProbeCache:
    """Thread-safe TTL cache for the stream-clients probe.

    ``/rooms.json`` (~7 s) and ``/grouping`` (~10 s) are polled by open pages, and on a
    bonded leader each call probes snapserver: a HUNG-accepting one costs the full RPC
    timeout per call. At most one real probe per TTL; FAILURES are cached too.
    """

    def __init__(self, ttl_sec: float = 5.0) -> None:
        import threading

        self._ttl = ttl_sec
        self._lock = threading.Lock()
        self._at: float | None = None
        self._value: list[dict[str, Any]] | None = None

    def read(
        self,
        *,
        url: str = SNAPSERVER_RPC_URL,
        transport: Transport = rpc_call,
        now: Callable[[], float] = time.monotonic,
    ) -> list[dict[str, Any]] | None:
        with self._lock:
            t = now()
            if self._at is not None and (t - self._at) < self._ttl:
                return self._copy_locked()
        # Probe OUTSIDE the lock, so a hung snapserver cannot serialize concurrent
        # callers behind one RPC. A rare double probe on a cold window is harmless.
        fetched = read_stream_clients(url=url, transport=transport)
        at = now()
        with self._lock:
            self._value = fetched
            self._at = at
            return self._copy_locked()

    def _copy_locked(self) -> list[dict[str, Any]] | None:
        # A caller that mutates a row must not poison the cache for the others. The caller
        # holds the lock.
        if self._value is None:
            return None
        return [dict(row) for row in self._value]


_probe_cache = _ProbeCache()


def read_stream_clients_cached(
    *,
    url: str = SNAPSERVER_RPC_URL,
    transport: Transport = rpc_call,
    now: Callable[[], float] = time.monotonic,
) -> list[dict[str, Any]] | None:
    """:func:`read_stream_clients` behind the module TTL cache, for polled pages."""
    return _probe_cache.read(url=url, transport=transport, now=now)


def ensure_groups_on_stream(
    want_stream: str,
    *,
    allowed_streams: "set[str] | None" = None,
    url: str = SNAPSERVER_RPC_URL,
    transport: Transport = rpc_call,
    attempts: int = 6,
    delay_sec: float = 0.5,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Re-bind persisted snapcast groups to ``want_stream``: an OWNERSHIP rule, not an
    existence rule.

    A group is left alone iff its binding is in ``{want_stream} | allowed_streams``. That
    a foreign stream EXISTS does not protect a binding: snapserver also registers the
    packaged /etc/snapserver.conf "default" pipe source, which is idle, so a group bound to
    it plays silence.

    Runs on the leader after snapserver starts; the bounded retries cover the just-started
    window. Fixes DISCONNECTED clients' groups too, so a follower that reconnects later
    does not land in a stale binding.

    Returns ``{reachable, groups, fixed, failed}``. Never raises.
    """
    allowed = {want_stream} | (allowed_streams or set())
    status: dict | None = None
    for attempt in range(attempts):
        status = transport("Server.GetStatus", url=url)
        if status is not None:
            break
        if attempt < attempts - 1:
            sleep(delay_sec)
    if status is None:
        return {"reachable": False, "groups": 0, "fixed": 0, "failed": 0}

    fixed = 0
    failed = 0
    groups = status.get("server", {}).get("groups", [])
    for group in groups:
        group_id = group.get("id", "")
        stream_id = group.get("stream_id", "")
        if not group_id or stream_id in allowed:
            continue
        result = transport(
            "Group.SetStream",
            {"id": group_id, "stream_id": want_stream},
            url=url,
        )
        if result is not None and result.get("stream_id") == want_stream:
            fixed += 1
            log_event(
                logger,
                "multiroom.stream_binding.fixed",
                **{
                    "group": group_id[:8],
                    "from": stream_id or "(none)",
                    "to": want_stream,
                },
            )
        else:
            failed += 1
            log_event(
                logger,
                "multiroom.stream_binding.fix_failed",
                **{
                    "group": group_id[:8],
                    "from": stream_id or "(none)",
                    "to": want_stream,
                },
                level=logging.WARNING,
            )
    return {
        "reachable": True, "groups": len(groups), "fixed": fixed, "failed": failed,
    }
