# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Pure state machine for multi-device wake arbitration.

No I/O and no clock reads: the caller passes monotonic ``now`` seconds on
every event and turns the returned Actions into sends and timers. Every peer
runs it on the same multicast stream and must reach the same outcome; there
is no leader election. See ADR-0127.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from enum import Enum
from typing import Optional

from jasper.platform.log_event import log_event
from .rank import WakeReport, rank

logger = logging.getLogger(__name__)


class PeerState(str, Enum):
    IDLE = "idle"
    CANDIDATE = "candidate"
    WINNER = "winner"
    ACTIVE = "active"
    SUPPRESSED = "suppressed"


@dataclass(frozen=True, slots=True)
class BroadcastWake:
    """Multicast a WAKE message with these fields."""
    epoch: str
    report: WakeReport


@dataclass(frozen=True, slots=True)
class BroadcastClaim:
    """Multicast a CLAIM (winner announcement)."""
    epoch: str


@dataclass(frozen=True, slots=True)
class BroadcastHeartbeat:
    """Multicast a HEART (winner is alive)."""
    epoch: str


@dataclass(frozen=True, slots=True)
class BroadcastEnd:
    """Multicast an END (session over)."""
    epoch: str
    reason: str


@dataclass(frozen=True, slots=True)
class StartSession:
    """Answer voice's pending ARBITRATE with WIN; voice then begins its turn."""
    epoch: str


@dataclass(frozen=True, slots=True)
class StandDown:
    """Answer voice's pending ARBITRATE with LOSE."""


@dataclass(frozen=True, slots=True)
class ScheduleTimer:
    """Fire `TimerFired(timer_id)` at `at_monotonic`."""
    timer_id: str
    at_monotonic: float


@dataclass(frozen=True, slots=True)
class CancelTimer:
    timer_id: str


Action = (
    BroadcastWake | BroadcastClaim | BroadcastHeartbeat | BroadcastEnd
    | StartSession | StandDown
    | ScheduleTimer | CancelTimer
)


@dataclass(frozen=True, slots=True)
class LocalWake:
    """jasper-voice fired wake locally; asking us to arbitrate."""
    score: float
    snr_db: float | None
    rms_dbfs: float | None
    can_serve: bool
    now: float  # monotonic seconds, as in every event


@dataclass(frozen=True, slots=True)
class PeerWake:
    epoch: str
    report: WakeReport
    now: float

    @property
    def peer_id(self) -> str:
        return self.report.peer_id


@dataclass(frozen=True, slots=True)
class PeerClaim:
    epoch: str
    peer_id: str
    now: float


@dataclass(frozen=True, slots=True)
class PeerHeartbeat:
    epoch: str
    peer_id: str
    now: float


@dataclass(frozen=True, slots=True)
class PeerEnd:
    epoch: str
    peer_id: str
    reason: str
    now: float


@dataclass(frozen=True, slots=True)
class TimerFired:
    timer_id: str
    now: float


@dataclass(frozen=True, slots=True)
class VoiceSessionStarted:
    """jasper-voice opened the turn it won."""
    epoch: str
    now: float


@dataclass(frozen=True, slots=True)
class VoiceSessionEnded:
    """jasper-voice closed its turn."""
    epoch: str
    reason: str
    now: float


PeerMessage = PeerWake | PeerClaim | PeerHeartbeat | PeerEnd

Event = (
    LocalWake | PeerMessage
    | TimerFired | VoiceSessionStarted | VoiceSessionEnded
)


@dataclass(frozen=True, slots=True)
class StateMachineParams:
    peer_id: str
    primary: bool
    arb_window_sec: float
    break_threshold: float
    heartbeat_interval_sec: float = 1.0
    heartbeat_timeout_sec: float = 2.0


TIMER_ARB_WINDOW = "arb_window"
TIMER_HEARTBEAT_SEND = "heart_send"
TIMER_HEARTBEAT_TIMEOUT = "heart_timeout"


@dataclass
class _Epoch:
    epoch: str
    reports: dict[str, WakeReport] = field(default_factory=dict)
    started_at: float = 0.0


class PeeringStateMachine:
    """`handle(event)` returns the Actions the caller must execute."""

    def __init__(self, params: StateMachineParams) -> None:
        self._p = params
        self._state = PeerState.IDLE
        # The epoch under arbitration (CANDIDATE) or held (WINNER/ACTIVE).
        self._epoch: Optional[_Epoch] = None
        # Set while SUPPRESSED, so we know which heartbeats are relevant.
        self._foreign_epoch: Optional[str] = None
        self._foreign_peer: Optional[str] = None
        self._foreign_last_heartbeat: float = 0.0

    @property
    def state(self) -> PeerState:
        return self._state

    @property
    def current_epoch(self) -> Optional[str]:
        if self._epoch is not None:
            return self._epoch.epoch
        return self._foreign_epoch

    def handle(self, event: Event) -> list[Action]:
        match event:
            case LocalWake():           return self._on_local_wake(event)
            case PeerWake():            return self._on_peer_wake(event)
            case PeerClaim():           return self._on_peer_claim(event)
            case PeerHeartbeat():       return self._on_peer_heartbeat(event)
            case PeerEnd():             return self._on_peer_end(event)
            case TimerFired():          return self._on_timer(event)
            case VoiceSessionStarted(): return self._on_voice_started(event)
            case VoiceSessionEnded():   return self._on_voice_ended(event)
            case _:                     return []

    def _on_local_wake(self, ev: LocalWake) -> list[Action]:
        # Below the break threshold, stand voice down so its pending ARBITRATE
        # resolves.
        if self._state is PeerState.SUPPRESSED:
            if ev.score < self._p.break_threshold:
                logger.debug(
                    "local wake (score=%.2f) declined: suppressed by peer %s",
                    ev.score, self._foreign_peer,
                )
                return [StandDown()]
            log_event(
                logger,
                "peering.suppression.broken",
                score=f"{ev.score:.2f}",
                threshold=f"{self._p.break_threshold:.2f}",
            )
            self._clear_foreign_session()

        # An arbitration is already in flight for this utterance, most often one
        # adopted from a peer's WAKE that our own detector then confirms. Stand
        # voice down rather than leave its ARBITRATE hanging.
        if self._state is PeerState.CANDIDATE:
            return [StandDown()]

        # Voice asks only while it listens for a wake, so in WINNER or
        # ACTIVE the session we won is over and its end never reached us
        # (voice restarted, or its notice failed). Standing down here
        # would leave the speaker deaf with no cue.
        ended: list[Action] = []
        if self._state in (PeerState.WINNER, PeerState.ACTIVE):
            log_event(
                logger,
                "peering.session.end_missed",
                state=self._state.value,
                epoch=self.current_epoch,
            )
            ended = self._end_own_session("superseded")
        return ended + self._begin_candidate(ev)

    def _on_peer_wake(self, ev: PeerWake) -> list[Action]:
        if self._state is PeerState.IDLE:
            # Adopt the foreign epoch without a bid of our own, so our detector
            # can join when it fires. The window starts when we saw THIS WAKE: an
            # approximation of when the foreign peer started.
            self._state = PeerState.CANDIDATE
            self._epoch = _Epoch(epoch=ev.epoch, started_at=ev.now)
            self._epoch.reports[ev.report.peer_id] = ev.report
            return [ScheduleTimer(
                timer_id=TIMER_ARB_WINDOW,
                at_monotonic=ev.now + self._p.arb_window_sec,
            )]

        if self._state is PeerState.CANDIDATE and self._epoch is not None:
            if ev.epoch == self._epoch.epoch:
                self._epoch.reports[ev.report.peer_id] = ev.report
            # Two epochs created near-simultaneously for one utterance: every
            # peer sides with the smaller epoch, so they converge.
            elif ev.epoch < self._epoch.epoch:
                logger.debug(
                    "epoch race: replacing %s with smaller %s",
                    self._epoch.epoch, ev.epoch,
                )
                old_reports = self._epoch.reports
                self._epoch = _Epoch(epoch=ev.epoch, started_at=ev.now)
                self._epoch.reports[ev.report.peer_id] = ev.report
                # The abandoned epoch's reports are for the same utterance.
                for r in old_reports.values():
                    self._epoch.reports.setdefault(r.peer_id, r)
            return []

        return []

    def _on_peer_claim(self, ev: PeerClaim) -> list[Action]:
        if ev.peer_id == self._p.peer_id:
            return []  # our own multicast loopback — already in WINNER

        # A live local session owns the conversation until it ends. The multicast
        # group is shared by the whole house, so a foreign CLAIM belongs to a
        # different wake elsewhere, or is a same-epoch straggler; neither may tear
        # this session down.
        if self._state is PeerState.ACTIVE:
            logger.debug(
                "foreign claim (peer=%s epoch=%s) ignored: local session active",
                ev.peer_id, ev.epoch,
            )
            return []

        actions: list[Action] = []

        # We lost a race: the other peer also concluded it won this epoch.
        if self._state is PeerState.WINNER and self._epoch and self._epoch.epoch == ev.epoch:
            log_event(
                logger,
                "peering.winner.conceding",
                to=ev.peer_id,
                epoch=ev.epoch,
            )
            actions.append(StandDown())
            actions.append(CancelTimer(timer_id=TIMER_HEARTBEAT_SEND))
            self._reset_epoch()

        # Without the StandDown, the pending ARBITRATE would hang until its hard
        # timeout.
        if self._state is PeerState.CANDIDATE:
            if not (self._epoch and self._epoch.epoch == ev.epoch):
                # An unrelated wake elsewhere in the house. If we conceded here,
                # nobody would answer the local user.
                return []
            actions.append(StandDown())
            actions.append(CancelTimer(timer_id=TIMER_ARB_WINDOW))
            self._reset_epoch()

        self._state = PeerState.SUPPRESSED
        self._foreign_epoch = ev.epoch
        self._foreign_peer = ev.peer_id
        self._foreign_last_heartbeat = ev.now
        actions.append(ScheduleTimer(
            timer_id=TIMER_HEARTBEAT_TIMEOUT,
            at_monotonic=ev.now + self._p.heartbeat_timeout_sec,
        ))
        return actions

    def _on_peer_heartbeat(self, ev: PeerHeartbeat) -> list[Action]:
        if (
            self._state is PeerState.SUPPRESSED
            and ev.epoch == self._foreign_epoch
            and ev.peer_id == self._foreign_peer
        ):
            self._foreign_last_heartbeat = ev.now
            return [ScheduleTimer(
                timer_id=TIMER_HEARTBEAT_TIMEOUT,
                at_monotonic=ev.now + self._p.heartbeat_timeout_sec,
            )]
        return []

    def _on_peer_end(self, ev: PeerEnd) -> list[Action]:
        if (
            self._state is PeerState.SUPPRESSED
            and ev.epoch == self._foreign_epoch
        ):
            log_event(
                logger,
                "peering.foreign.ended",
                peer=ev.peer_id,
                reason=ev.reason,
            )
            self._clear_foreign_session()
            self._state = PeerState.IDLE
            return [CancelTimer(timer_id=TIMER_HEARTBEAT_TIMEOUT)]
        return []

    def _on_timer(self, ev: TimerFired) -> list[Action]:
        if ev.timer_id == TIMER_ARB_WINDOW:
            return self._close_arbitration(ev.now)
        if ev.timer_id == TIMER_HEARTBEAT_SEND:
            return self._send_heartbeat_and_reschedule(ev.now)
        if ev.timer_id == TIMER_HEARTBEAT_TIMEOUT:
            return self._on_heartbeat_timeout(ev.now)
        return []

    def _on_voice_started(self, ev: VoiceSessionStarted) -> list[Action]:
        if self._state is PeerState.WINNER and self._epoch and self._epoch.epoch == ev.epoch:
            self._state = PeerState.ACTIVE
            return self._send_heartbeat_and_reschedule(ev.now)
        return []

    def _on_voice_ended(self, ev: VoiceSessionEnded) -> list[Action]:
        # WINNER too: a wake that opens no turn ends without a start.
        if (
            self._state in (PeerState.WINNER, PeerState.ACTIVE)
            and self._epoch is not None
            and self._epoch.epoch == ev.epoch
        ):
            return self._end_own_session(ev.reason)
        return []

    def _end_own_session(self, reason: str) -> list[Action]:
        """Release the peers our CLAIM suppressed and return to IDLE."""
        assert self._epoch is not None
        epoch = self._epoch.epoch
        self._reset_epoch()
        self._state = PeerState.IDLE
        return [
            BroadcastEnd(epoch=epoch, reason=reason),
            CancelTimer(timer_id=TIMER_HEARTBEAT_SEND),
        ]

    def _begin_candidate(self, ev: LocalWake) -> list[Action]:
        import uuid as _uuid
        epoch = str(_uuid.uuid4())
        own_report = WakeReport(
            peer_id=self._p.peer_id,
            score=ev.score,
            snr_db=ev.snr_db,
            rms_dbfs=ev.rms_dbfs,
            primary=self._p.primary,
            can_serve=ev.can_serve,
        )
        self._epoch = _Epoch(epoch=epoch, started_at=ev.now)
        self._epoch.reports[self._p.peer_id] = own_report
        self._state = PeerState.CANDIDATE
        return [
            BroadcastWake(epoch=epoch, report=own_report),
            ScheduleTimer(
                timer_id=TIMER_ARB_WINDOW,
                at_monotonic=ev.now + self._p.arb_window_sec,
            ),
        ]

    def _close_arbitration(self, now: float) -> list[Action]:
        if self._state is not PeerState.CANDIDATE or self._epoch is None:
            return []
        reports = list(self._epoch.reports.values())
        if not reports:
            # We tracked a foreign epoch but its WAKE never arrived.
            self._reset_epoch()
            self._state = PeerState.IDLE
            return []
        winner_id = rank(reports)
        epoch = self._epoch.epoch
        if winner_id == self._p.peer_id:
            self._state = PeerState.WINNER
            log_event(
                logger,
                "peering.wake.won",
                epoch=epoch,
                reports=len(reports),
            )
            return [
                BroadcastClaim(epoch=epoch),
                StartSession(epoch=epoch),
            ]
        else:
            winner = next(r for r in reports if r.peer_id == winner_id)
            my_score = self._epoch.reports.get(
                self._p.peer_id, None,
            )
            log_event(
                logger,
                "peering.wake.lost",
                epoch=epoch,
                winner=winner_id,
                winner_score=f"{winner.score:.2f}",
                my_score=f"{my_score.score:.2f}" if my_score else "n/a",
            )
            actions: list[Action] = [StandDown()]
            self._reset_epoch()
            self._state = PeerState.SUPPRESSED
            self._foreign_epoch = epoch
            self._foreign_peer = winner_id
            self._foreign_last_heartbeat = now
            actions.append(ScheduleTimer(
                timer_id=TIMER_HEARTBEAT_TIMEOUT,
                at_monotonic=now + self._p.heartbeat_timeout_sec,
            ))
            return actions

    def _send_heartbeat_and_reschedule(self, now: float) -> list[Action]:
        if self._state is not PeerState.ACTIVE or self._epoch is None:
            return []
        return [
            BroadcastHeartbeat(epoch=self._epoch.epoch),
            ScheduleTimer(
                timer_id=TIMER_HEARTBEAT_SEND,
                at_monotonic=now + self._p.heartbeat_interval_sec,
            ),
        ]

    def _on_heartbeat_timeout(self, now: float) -> list[Action]:
        if self._state is not PeerState.SUPPRESSED:
            return []
        gap = now - self._foreign_last_heartbeat
        if gap >= self._p.heartbeat_timeout_sec:
            log_event(
                logger,
                "peering.session.heartbeat_missed",
                peer=self._foreign_peer,
                after_ms=int(gap * 1000),
            )
            self._clear_foreign_session()
            self._state = PeerState.IDLE
        # Otherwise a heartbeat arrived between scheduling and firing, and its
        # handler already rescheduled.
        return []

    def _reset_epoch(self) -> None:
        self._epoch = None

    def _clear_foreign_session(self) -> None:
        self._foreign_epoch = None
        self._foreign_peer = None
        self._foreign_last_heartbeat = 0.0
