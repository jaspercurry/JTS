# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Multicast UDP transport for peering: one JSON object per datagram (under
300 bytes).

TTL 1 (RFC 2365 admin-local scope; the packet dies at the first router), LOOP
on, REUSEPORT. Malformed packets are dropped silently, so a buggy neighbour
cannot take down the fleet.
"""
from __future__ import annotations

import asyncio
import json
import logging
import socket
import struct
from dataclasses import dataclass
from typing import Awaitable, Callable, Optional

from jasper.platform.json_fields import as_float
from jasper.platform.log_event import log_event

from .config import MULTICAST_GROUP, MULTICAST_PORT, MULTICAST_TTL
from .rank import WakeReport

logger = logging.getLogger(__name__)


# Bumped on a breaking wire change; receivers drop any other proto.
PROTO_VERSION = 1


# Real messages are <300 bytes; the cap keeps a deliberately large packet from
# eating memory.
MAX_DATAGRAM_BYTES = 4096



class IncomingMessage:
    """Marker base. The empty __slots__ lets the subclasses' `slots=True` take
    effect."""
    __slots__ = ()


@dataclass(frozen=True, slots=True)
class IncomingWake(IncomingMessage):
    epoch: str
    report: WakeReport
    ts_ns: int


@dataclass(frozen=True, slots=True)
class IncomingClaim(IncomingMessage):
    epoch: str
    peer_id: str
    ts_ns: int


@dataclass(frozen=True, slots=True)
class IncomingHeartbeat(IncomingMessage):
    epoch: str
    peer_id: str
    ts_ns: int


@dataclass(frozen=True, slots=True)
class IncomingEnd(IncomingMessage):
    epoch: str
    peer_id: str
    reason: str
    ts_ns: int


def _envelope(t: str, peer_id: str, ts_ns: int, **extra) -> bytes:
    """`ts` is monotonic ns, local to the sender, for tracing only."""
    return _encode({
        "t": t,
        "proto": PROTO_VERSION,
        "peer": peer_id,
        "ts": ts_ns,
        **extra,
    })


def encode_wake(epoch: str, report: WakeReport, ts_ns: int) -> bytes:
    return _envelope(
        "WAKE", report.peer_id, ts_ns,
        epoch=epoch,
        score=round(report.score, 4),
        snr_db=round(report.snr_db, 2) if report.snr_db is not None else None,
        rms_dbfs=round(report.rms_dbfs, 2) if report.rms_dbfs is not None else None,
        primary=int(bool(report.primary)),
        can_serve=int(bool(report.can_serve)),
    )


def encode_claim(epoch: str, peer_id: str, ts_ns: int) -> bytes:
    return _envelope("CLAIM", peer_id, ts_ns, epoch=epoch)


def encode_heartbeat(epoch: str, peer_id: str, ts_ns: int) -> bytes:
    return _envelope("HEART", peer_id, ts_ns, epoch=epoch)


def encode_end(epoch: str, peer_id: str, reason: str, ts_ns: int) -> bytes:
    return _envelope(
        "END", peer_id, ts_ns,
        epoch=epoch,
        reason=reason[:64],  # keeps the datagram small
    )


def _encode(obj: dict) -> bytes:
    """No whitespace, which keeps datagrams small."""
    return json.dumps(obj, separators=(",", ":")).encode("utf-8")


def decode(raw: bytes) -> Optional[IncomingMessage]:
    """None for any malformed input, logged at DEBUG so a misbehaving neighbour
    doesn't fill the journal."""
    try:
        msg = json.loads(raw.decode("utf-8", errors="strict"))
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        logger.debug("peering: dropped malformed datagram: %s", e)
        return None
    if not isinstance(msg, dict):
        logger.debug("peering: dropped non-object datagram")
        return None
    proto = msg.get("proto")
    if proto != PROTO_VERSION:
        logger.debug("peering: dropped proto=%r (expected %d)", proto, PROTO_VERSION)
        return None
    t = msg.get("t")
    try:
        if t == "WAKE":
            return IncomingWake(
                epoch=str(msg["epoch"]),
                ts_ns=int(msg.get("ts", 0)),
                report=WakeReport(
                    peer_id=str(msg["peer"]),
                    score=float(msg["score"]),
                    snr_db=as_float(msg.get("snr_db")),
                    rms_dbfs=as_float(msg.get("rms_dbfs")),
                    primary=bool(msg.get("primary", 0)),
                    can_serve=bool(msg.get("can_serve", 1)),
                ),
            )
        if t == "CLAIM":
            return IncomingClaim(
                epoch=str(msg["epoch"]),
                peer_id=str(msg["peer"]),
                ts_ns=int(msg.get("ts", 0)),
            )
        if t == "HEART":
            return IncomingHeartbeat(
                epoch=str(msg["epoch"]),
                peer_id=str(msg["peer"]),
                ts_ns=int(msg.get("ts", 0)),
            )
        if t == "END":
            return IncomingEnd(
                epoch=str(msg["epoch"]),
                peer_id=str(msg["peer"]),
                reason=str(msg.get("reason", ""))[:64],
                ts_ns=int(msg.get("ts", 0)),
            )
        logger.debug("peering: dropped unknown t=%r", t)
        return None
    except (KeyError, ValueError, TypeError, OverflowError) as e:
        logger.debug("peering: dropped bad %s payload: %s", t, e)
        return None


def open_multicast_socket(
    *,
    group: str = MULTICAST_GROUP,
    port: int = MULTICAST_PORT,
    ttl: int = MULTICAST_TTL,
) -> socket.socket:
    """A non-blocking UDP socket joined to the peering group, for asyncio's sock_*
    calls. The caller closes it."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    sock.setblocking(False)

    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    # Linux needs SO_REUSEPORT for shared multicast ports; not every platform
    # exposes it.
    if hasattr(socket, "SO_REUSEPORT"):
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        except OSError:
            pass

    try:
        sock.bind(("0.0.0.0", port))

        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, ttl)

        # We receive our own multicast (LOOP=1); the daemon ignores its own
        # messages by sender peer id.
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, 1)

        # struct mreq: 4 bytes group + 4 bytes interface; INADDR_ANY lets the
        # kernel pick the default outbound interface.
        mreq = struct.pack(
            "4sl", socket.inet_aton(group), socket.INADDR_ANY,
        )
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
    except OSError:
        sock.close()
        raise

    return sock


class MulticastTransport:
    """`start()` spawns the receive task; `stop()` ends it."""

    def __init__(
        self,
        *,
        group: str = MULTICAST_GROUP,
        port: int = MULTICAST_PORT,
        ttl: int = MULTICAST_TTL,
    ) -> None:
        self._group = group
        self._port = port
        self._ttl = ttl
        self._sock: Optional[socket.socket] = None
        self._recv_task: Optional[asyncio.Task] = None
        self._on_message: Optional[Callable[[IncomingMessage], Awaitable[None] | None]] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._stopped = asyncio.Event()

    async def start(
        self,
        on_message: Callable[[IncomingMessage], Awaitable[None] | None],
    ) -> None:
        if self._sock is not None:
            raise RuntimeError("MulticastTransport.start() called twice")
        self._sock = open_multicast_socket(
            group=self._group, port=self._port, ttl=self._ttl,
        )
        self._on_message = on_message
        self._loop = asyncio.get_running_loop()
        self._stopped.clear()
        self._recv_task = self._loop.create_task(
            self._recv_loop(), name="peering-mcast-recv",
        )
        log_event(
            logger,
            "peering.transport.started",
            group=self._group,
            port=self._port,
            ttl=self._ttl,
        )

    async def stop(self) -> None:
        self._stopped.set()
        if self._recv_task is not None:
            self._recv_task.cancel()
            try:
                await self._recv_task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._recv_task = None
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        log_event(logger, "peering.transport.stopped")

    async def send(self, payload: bytes) -> None:
        """Best-effort: OS-level errors are logged and swallowed, so a transient
        send failure can't crash arbitration."""
        if self._sock is None:
            logger.debug("peering: send before start; dropped")
            return
        try:
            await self._loop.sock_sendto(  # type: ignore[union-attr]
                self._sock, payload, (self._group, self._port),
            )
        except OSError as e:
            logger.warning("peering: send failed: %s", e)

    async def _recv_loop(self) -> None:
        assert self._sock is not None and self._loop is not None
        assert self._on_message is not None
        while not self._stopped.is_set():
            try:
                data = await self._loop.sock_recv(
                    self._sock, MAX_DATAGRAM_BYTES,
                )
            except asyncio.CancelledError:
                raise
            except OSError as e:
                # Transient (kernel buffer full, etc.): keep going.
                logger.warning("peering: recv failed: %s", e)
                await asyncio.sleep(0.1)
                continue
            try:
                msg = decode(data)
            except Exception as e:  # noqa: BLE001 — neighbour-controlled input: no traceback flood
                log_event(logger, "peering.transport.datagram_failed",
                          level=logging.WARNING, error=repr(e))
                continue
            if msg is None:
                continue
            try:
                result = self._on_message(msg)
                if asyncio.iscoroutine(result):
                    await result
            except Exception:  # noqa: BLE001
                logger.exception("peering: on_message callback raised")
