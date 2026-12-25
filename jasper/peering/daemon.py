# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Asyncio orchestrator for peering: the only place with real time, sockets
and OS calls; the state machine stays pure.

With mode off, ``start()`` is a fast no-op: no socket, no Avahi file. A mode
change takes effect when jasper-control restarts.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Optional

from jasper.platform.json_fields import as_float
from jasper.platform.log_event import log_event

from .config import (
    ARBITRATE_RPC_TIMEOUT_SEC,
    DEFAULT_HEARTBEAT_INTERVAL_SEC,
    DEFAULT_HEARTBEAT_TIMEOUT_SEC,
    PEERING_UDS_PATH,
    PeeringConfig,
)
from . import avahi, uds
from .state import (
    Action,
    BroadcastClaim,
    BroadcastEnd,
    BroadcastHeartbeat,
    BroadcastWake,
    CancelTimer,
    Event,
    LocalWake,
    PeerClaim,
    PeerEnd,
    PeerHeartbeat,
    PeerWake,
    PeeringStateMachine,
    ScheduleTimer,
    StandDown,
    StartSession,
    StateMachineParams,
    TimerFired,
    VoiceSessionEnded,
    VoiceSessionStarted,
)
from .transport import (
    IncomingClaim,
    IncomingEnd,
    IncomingHeartbeat,
    IncomingMessage,
    IncomingWake,
    MulticastTransport,
    encode_claim,
    encode_end,
    encode_heartbeat,
    encode_wake,
)

logger = logging.getLogger(__name__)


class PeeringDaemon:
    """Owned by jasper-control."""

    def __init__(self, cfg: PeeringConfig) -> None:
        self._cfg = cfg
        self._sm: Optional[PeeringStateMachine] = None
        self._transport: Optional[MulticastTransport] = None
        self._uds_server: Optional[asyncio.AbstractServer] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._timers: dict[str, asyncio.TimerHandle] = {}
        # "WIN" or "LOSE"; one per ARBITRATE RPC.
        self._pending_decision: Optional[asyncio.Future[str]] = None
        # Echoed to voice in the ARBITRATE reply, so its SESSION_STARTED/ENDED
        # name the same session. Only one arbitration is ever in flight.
        self._pending_epoch: Optional[str] = None
        self._send_tasks: set[asyncio.Task[None]] = set()
        self._running = False
        self._start_attempted = False
        # A failed multicast bind makes the caller retry start(), but the advert
        # is independent of the bind and renders once per daemon lifetime.
        self._advert_installed = False

    async def start(self) -> None:
        if not self._cfg.enabled:
            log_event(
                logger,
                "peering.daemon.disabled",
                mode=self._cfg.mode.value,
                note="daemon not started",
            )
            return
        if self._running:
            logger.warning("peering daemon already running")
            return

        self._start_attempted = True
        self._loop = asyncio.get_running_loop()
        self._sm = PeeringStateMachine(StateMachineParams(
            peer_id=self._cfg.peer_id,
            primary=self._cfg.primary,
            arb_window_sec=self._cfg.arb_window_ms / 1000.0,
            break_threshold=self._cfg.break_threshold,
            heartbeat_interval_sec=DEFAULT_HEARTBEAT_INTERVAL_SEC,
            heartbeat_timeout_sec=DEFAULT_HEARTBEAT_TIMEOUT_SEC,
        ))

        # Best-effort: without the template we still arbitrate. Off the loop,
        # which jasper-control's supervisors share, because it does file I/O.
        if not self._advert_installed:
            await asyncio.to_thread(
                avahi.render_and_install,
                peer_id=self._cfg.peer_id,
                room=self._cfg.room,
                primary=self._cfg.primary,
            )
            self._advert_installed = True

        self._transport = MulticastTransport()
        try:
            await self._transport.start(on_message=self._on_multicast_message)
        except OSError as e:
            log_event(
                logger,
                "peering.daemon.start_failed",
                step="multicast_bind",
                error=str(e),
                level=logging.ERROR,
            )
            self._transport = None
            raise

        # Shielded to completion even if THIS coroutine is cancelled mid-bind:
        # a cancellation that lands as start_unix_server finishes would discard
        # its result, and stop() could never close the socket it just bound.
        uds_task = asyncio.ensure_future(uds.serve(
            path=PEERING_UDS_PATH,
            arbitrate=self._handle_arbitrate,
            notify_session_started=self._handle_session_started,
            notify_session_ended=self._handle_session_ended,
        ))
        cancellation: asyncio.CancelledError | None = None
        while True:
            try:
                self._uds_server = await asyncio.shield(uds_task)
                break
            except asyncio.CancelledError as exc:
                if uds_task.cancelled():
                    raise
                cancellation = exc
        if cancellation is not None:
            raise cancellation

        self._running = True
        log_event(
            logger,
            "peering.daemon.started",
            peer_id=self._cfg.peer_id,
            room=self._cfg.room,
            primary=int(self._cfg.primary),
            arb_window_ms=self._cfg.arb_window_ms,
        )

    async def stop(self) -> None:
        # A start that failed partway still owns an advert and possibly a bound
        # socket, so the gate is start_attempted rather than _running; every step
        # below is null-guarded.
        if not self._start_attempted:
            return
        self._start_attempted = False
        self._running = False
        log_event(logger, "peering.daemon.stopping")

        for handle in self._timers.values():
            handle.cancel()
        self._timers.clear()

        if self._send_tasks:
            pending_sends = tuple(self._send_tasks)
            for task in pending_sends:
                task.cancel()
            await asyncio.gather(*pending_sends, return_exceptions=True)

        if self._uds_server is not None:
            self._uds_server.close()
            try:
                await self._uds_server.wait_closed()
            except Exception:  # noqa: BLE001
                pass
            self._uds_server = None

        if self._transport is not None:
            try:
                await self._transport.stop()
            except Exception:  # noqa: BLE001
                logger.exception("peering: transport stop failed")
            self._transport = None

        # Off the loop: file I/O must not eat jasper-control's shutdown budget.
        await asyncio.to_thread(avahi.uninstall)
        self._advert_installed = False

        # WIN: voice falls back to solo mode rather than hanging.
        if self._pending_decision is not None and not self._pending_decision.done():
            self._pending_decision.set_result("WIN")
        self._pending_decision = None
        self._pending_epoch = None

        log_event(logger, "peering.daemon.stopped")

    async def _on_multicast_message(self, msg: IncomingMessage) -> None:
        # IP_MULTICAST_LOOP=1 makes the kernel echo every send back to us.
        if _sender_peer_id(msg) == self._cfg.peer_id:
            return
        now = self._loop.time()  # type: ignore[union-attr]

        if isinstance(msg, IncomingWake):
            self._dispatch(PeerWake(epoch=msg.epoch, report=msg.report, now=now))
        elif isinstance(msg, IncomingClaim):
            self._dispatch(PeerClaim(
                epoch=msg.epoch, peer_id=msg.peer_id, now=now,
            ))
        elif isinstance(msg, IncomingHeartbeat):
            self._dispatch(PeerHeartbeat(
                epoch=msg.epoch, peer_id=msg.peer_id, now=now,
            ))
        elif isinstance(msg, IncomingEnd):
            self._dispatch(PeerEnd(
                epoch=msg.epoch, peer_id=msg.peer_id,
                reason=msg.reason, now=now,
            ))

    async def _handle_arbitrate(self, req: dict) -> dict:
        if not self._running:
            return {"result": "WIN", "epoch": ""}  # daemon not active

        # Voice asks one arbitration at a time, so this is only defensive.
        if self._pending_decision is not None and not self._pending_decision.done():
            logger.warning("peering: stale pending decision; resolving as WIN")
            self._pending_decision.set_result("WIN")

        score = float(req.get("score", 0.0))
        snr_db = req.get("snr_db")
        rms_dbfs = req.get("rms_dbfs")
        can_serve = bool(req.get("can_serve", True))

        future: asyncio.Future[str] = self._loop.create_future()  # type: ignore[union-attr]
        self._pending_decision = future

        # _execute resolves the future when the machine emits StartSession or
        # StandDown.
        self._dispatch(LocalWake(
            score=score,
            snr_db=as_float(snr_db),
            rms_dbfs=as_float(rms_dbfs),
            can_serve=can_serve,
            now=self._loop.time(),  # type: ignore[union-attr]
        ))

        self._pending_epoch = self._sm.current_epoch if self._sm else None

        try:
            decision = await asyncio.wait_for(future, timeout=ARBITRATE_RPC_TIMEOUT_SEC)
        except asyncio.TimeoutError:
            logger.warning(
                "peering: arbitrate timeout (>%.2fs) — failing open as WIN",
                ARBITRATE_RPC_TIMEOUT_SEC,
            )
            decision = "WIN"

        epoch = self._pending_epoch or ""
        return {"result": decision, "epoch": epoch}

    async def _handle_session_started(self, epoch: str) -> None:
        if not self._running:
            return
        self._dispatch(VoiceSessionStarted(
            epoch=epoch, now=self._loop.time(),  # type: ignore[union-attr]
        ))

    async def _handle_session_ended(self, epoch: str, reason: str) -> None:
        if not self._running:
            return
        self._dispatch(VoiceSessionEnded(
            epoch=epoch, reason=reason or "ended",
            now=self._loop.time(),  # type: ignore[union-attr]
        ))

    def _dispatch(self, event: Event) -> None:
        if self._sm is None:
            return
        actions = self._sm.handle(event)
        for a in actions:
            self._execute(a)

    def _execute(self, action: Action) -> None:
        ts = time.monotonic_ns()
        peer = self._cfg.peer_id
        match action:
            case BroadcastWake(epoch=epoch, report=report):
                self._spawn_send(encode_wake(epoch=epoch, report=report, ts_ns=ts))
            case BroadcastClaim(epoch=epoch):
                self._spawn_send(encode_claim(epoch=epoch, peer_id=peer, ts_ns=ts))
            case BroadcastHeartbeat(epoch=epoch):
                self._spawn_send(encode_heartbeat(epoch=epoch, peer_id=peer, ts_ns=ts))
            case BroadcastEnd(epoch=epoch, reason=reason):
                self._spawn_send(encode_end(
                    epoch=epoch, peer_id=peer, reason=reason, ts_ns=ts,
                ))
            case StartSession():
                self._resolve_pending("WIN")
            case StandDown():
                self._resolve_pending("LOSE")
            case ScheduleTimer(timer_id=tid, at_monotonic=at):
                self._schedule_timer(tid, at)
            case CancelTimer(timer_id=tid):
                self._cancel_timer(tid)

    def _resolve_pending(self, decision: str) -> None:
        if self._pending_decision is None:
            return
        if self._pending_decision.done():
            # The RPC already failed open: voice acted on that WIN.
            log_event(
                logger,
                "peering.arbitrate.late_resolution",
                decision=decision,
                epoch=self._pending_epoch or "",
            )
            return
        self._pending_decision.set_result(decision)

    def _spawn_send(self, payload: bytes) -> None:
        # stop() clears _running before it yields. A send that races in after
        # that would escape its drain.
        if not self._running or self._transport is None or self._loop is None:
            return
        # Fire-and-forget, so the state machine's action loop isn't blocked.
        task = self._loop.create_task(
            self._transport.send(payload),
            name="peering-send",
        )
        self._send_tasks.add(task)
        task.add_done_callback(self._send_tasks.discard)

    def _schedule_timer(self, timer_id: str, at_monotonic: float) -> None:
        if self._loop is None:
            return
        self._cancel_timer(timer_id)
        delay = max(0.0, at_monotonic - self._loop.time())
        handle = self._loop.call_later(
            delay, self._on_timer_fired, timer_id,
        )
        self._timers[timer_id] = handle

    def _cancel_timer(self, timer_id: str) -> None:
        handle = self._timers.pop(timer_id, None)
        if handle is not None:
            handle.cancel()

    def _on_timer_fired(self, timer_id: str) -> None:
        # Remove the fired handle before dispatching, so the handler can schedule
        # a fresh timer under the same id.
        self._timers.pop(timer_id, None)
        if self._loop is None:
            return
        self._dispatch(TimerFired(timer_id=timer_id, now=self._loop.time()))


def _sender_peer_id(msg: IncomingMessage) -> str:
    """WAKE nests the sender in `.report.peer_id`; the rest carry it flat."""
    if isinstance(msg, IncomingWake):
        return msg.report.peer_id
    if isinstance(msg, (IncomingClaim, IncomingHeartbeat, IncomingEnd)):
        return msg.peer_id
    raise TypeError(f"unknown peering message: {type(msg).__name__}")
