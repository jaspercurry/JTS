# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from jasper.peering.rank import WakeReport
from jasper.peering.state import (
    TIMER_ARB_WINDOW,
    TIMER_HEARTBEAT_SEND,
    TIMER_HEARTBEAT_TIMEOUT,
    BroadcastClaim,
    BroadcastEnd,
    BroadcastHeartbeat,
    BroadcastWake,
    CancelTimer,
    LocalWake,
    PeerClaim,
    PeerEnd,
    PeerHeartbeat,
    PeerState,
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


def test_local_wake_when_alone_wins_immediately():
    m = _make("alice")
    actions = m.handle(LocalWake(score=0.8, snr_db=20.0, rms_dbfs=-20.0, can_serve=True, now=1.0))
    assert any(isinstance(a, BroadcastWake) for a in actions)
    sched = [a for a in actions if isinstance(a, ScheduleTimer)]
    assert sched and sched[0].timer_id == TIMER_ARB_WINDOW
    assert sched[0].at_monotonic == 1.15  # 1.0 + 150ms
    assert m.state is PeerState.CANDIDATE

    win_actions = m.handle(TimerFired(timer_id=TIMER_ARB_WINDOW, now=1.15))
    assert any(isinstance(a, BroadcastClaim) for a in win_actions)
    assert any(isinstance(a, StartSession) for a in win_actions)
    assert m.state is PeerState.WINNER


def test_local_wake_loses_to_higher_confidence_peer():
    m = _make("alice")
    m.handle(LocalWake(score=0.6, snr_db=10.0, rms_dbfs=-25.0, can_serve=True, now=1.0))
    bob_report = WakeReport(
        peer_id="bob", score=0.9, snr_db=20.0, rms_dbfs=-15.0,
        primary=False, can_serve=True,
    )
    # Bob reports in our epoch; another epoch would take the gossip-merge path.
    our_epoch = m.current_epoch
    assert our_epoch is not None
    m.handle(PeerWake(epoch=our_epoch, report=bob_report, now=1.05))

    actions = m.handle(TimerFired(timer_id=TIMER_ARB_WINDOW, now=1.15))
    assert any(isinstance(a, StandDown) for a in actions)
    assert m.state is PeerState.SUPPRESSED


def test_foreign_claim_puts_us_in_suppressed():
    m = _make("alice")
    actions = m.handle(PeerClaim(epoch="ep1", peer_id="bob", now=10.0))
    assert m.state is PeerState.SUPPRESSED
    timers = [a for a in actions if isinstance(a, ScheduleTimer)]
    assert any(t.timer_id == TIMER_HEARTBEAT_TIMEOUT for t in timers)


def test_heartbeat_resets_timeout():
    m = _make("alice")
    m.handle(PeerClaim(epoch="ep1", peer_id="bob", now=10.0))
    actions = m.handle(PeerHeartbeat(epoch="ep1", peer_id="bob", now=10.8))
    sched = [a for a in actions if isinstance(a, ScheduleTimer)]
    assert sched and sched[0].timer_id == TIMER_HEARTBEAT_TIMEOUT
    # 10.8 + the 2.0 s timeout.
    assert sched[0].at_monotonic == 12.8


def test_session_end_clears_suppression():
    m = _make("alice")
    m.handle(PeerClaim(epoch="ep1", peer_id="bob", now=10.0))
    actions = m.handle(PeerEnd(epoch="ep1", peer_id="bob", reason="silence", now=15.0))
    assert m.state is PeerState.IDLE
    assert any(isinstance(a, CancelTimer) for a in actions)


def test_heartbeat_timeout_clears_suppression():
    """A winner that crashes in mid-session stops its heartbeats."""
    m = _make("alice")
    m.handle(PeerClaim(epoch="ep1", peer_id="bob", now=10.0))
    m.handle(TimerFired(timer_id=TIMER_HEARTBEAT_TIMEOUT, now=12.1))
    assert m.state is PeerState.IDLE


def test_strong_local_wake_breaks_suppression():
    """The user can grab a non-primary speaker by speaking to it directly."""
    m = _make("alice", break_threshold=0.85)
    m.handle(PeerClaim(epoch="ep1", peer_id="bob", now=10.0))
    actions = m.handle(LocalWake(
        score=0.92, snr_db=22.0, rms_dbfs=-12.0, can_serve=True, now=12.0,
    ))
    assert m.state is PeerState.CANDIDATE
    assert any(isinstance(a, BroadcastWake) for a in actions)


def test_winner_transitions_to_active_on_voice_started():
    m = _make("alice")
    m.handle(LocalWake(score=0.8, snr_db=20.0, rms_dbfs=-20.0, can_serve=True, now=1.0))
    m.handle(TimerFired(timer_id=TIMER_ARB_WINDOW, now=1.15))
    assert m.state is PeerState.WINNER
    epoch = m.current_epoch
    assert epoch is not None

    actions = m.handle(VoiceSessionStarted(epoch=epoch, now=1.2))
    assert m.state is PeerState.ACTIVE
    assert any(isinstance(a, BroadcastHeartbeat) for a in actions)
    assert any(
        isinstance(a, ScheduleTimer) and a.timer_id == TIMER_HEARTBEAT_SEND
        for a in actions
    )


def test_active_sends_heartbeats_on_timer():
    m = _make("alice")
    m.handle(LocalWake(score=0.8, snr_db=20.0, rms_dbfs=-20.0, can_serve=True, now=1.0))
    m.handle(TimerFired(timer_id=TIMER_ARB_WINDOW, now=1.15))
    m.handle(VoiceSessionStarted(epoch=m.current_epoch, now=1.2))

    actions = m.handle(TimerFired(timer_id=TIMER_HEARTBEAT_SEND, now=2.2))
    assert any(isinstance(a, BroadcastHeartbeat) for a in actions)
    sched = [a for a in actions if isinstance(a, ScheduleTimer)]
    assert any(t.timer_id == TIMER_HEARTBEAT_SEND for t in sched)


def test_session_ended_broadcasts_end():
    m = _make("alice")
    m.handle(LocalWake(score=0.8, snr_db=20.0, rms_dbfs=-20.0, can_serve=True, now=1.0))
    m.handle(TimerFired(timer_id=TIMER_ARB_WINDOW, now=1.15))
    epoch = m.current_epoch
    m.handle(VoiceSessionStarted(epoch=epoch, now=1.2))
    actions = m.handle(VoiceSessionEnded(epoch=epoch, reason="silence", now=10.0))
    assert any(
        isinstance(a, BroadcastEnd) and a.epoch == epoch and a.reason == "silence"
        for a in actions
    )
    assert m.state is PeerState.IDLE


def test_smaller_foreign_epoch_replaces_local():
    """Two near-simultaneous wakes each pick an epoch. The smaller UUID wins, so
    the peers converge."""
    m = _make("alice")
    m.handle(LocalWake(score=0.8, snr_db=20.0, rms_dbfs=-20.0, can_serve=True, now=1.0))
    our_epoch = m.current_epoch
    assert our_epoch is not None
    # UUIDs sort lexicographically, so this one is smaller than any random one.
    smaller_epoch = "00000000-0000-0000-0000-000000000000"
    bob_report = WakeReport(
        peer_id="bob", score=0.7, snr_db=15.0, rms_dbfs=-22.0,
        primary=False, can_serve=True,
    )
    m.handle(PeerWake(epoch=smaller_epoch, report=bob_report, now=1.05))
    assert m.current_epoch == smaller_epoch


def test_active_session_not_clobbered_by_unrelated_foreign_claim():
    """DA-0021: the multicast group is household-wide, so a CLAIM can belong to a
    wake in another room."""
    m = _make("alice")
    m.handle(LocalWake(score=0.8, snr_db=20.0, rms_dbfs=-20.0, can_serve=True, now=1.0))
    m.handle(TimerFired(timer_id=TIMER_ARB_WINDOW, now=1.15))
    epoch = m.current_epoch
    m.handle(VoiceSessionStarted(epoch=epoch, now=1.2))
    assert m.state is PeerState.ACTIVE

    actions = m.handle(PeerClaim(epoch="ep-other-room", peer_id="bob", now=2.0))
    assert actions == []                       # no stand-down, no timers
    assert m.state is PeerState.ACTIVE         # our session is untouched
    assert m.current_epoch == epoch            # still tracking our own

    # Our own END must still be broadcast.
    end_actions = m.handle(VoiceSessionEnded(epoch=epoch, reason="silence", now=10.0))
    assert any(
        isinstance(a, BroadcastEnd) and a.epoch == epoch for a in end_actions
    )
    assert m.state is PeerState.IDLE


def test_active_session_keeps_heartbeating_through_unrelated_claim():
    m = _make("alice")
    m.handle(LocalWake(score=0.8, snr_db=20.0, rms_dbfs=-20.0, can_serve=True, now=1.0))
    m.handle(TimerFired(timer_id=TIMER_ARB_WINDOW, now=1.15))
    epoch = m.current_epoch
    m.handle(VoiceSessionStarted(epoch=epoch, now=1.2))

    m.handle(PeerClaim(epoch="ep-other-room", peer_id="bob", now=2.0))

    hb = m.handle(TimerFired(timer_id=TIMER_HEARTBEAT_SEND, now=2.2))
    assert any(isinstance(a, BroadcastHeartbeat) for a in hb)
    assert any(
        isinstance(a, ScheduleTimer) and a.timer_id == TIMER_HEARTBEAT_SEND
        for a in hb
    )


def test_wake_propagation_picks_exactly_one_winner_and_suppresses_rest():
    """ADR-0127: one speaker hears the wake, so exactly one wins and the rest concede."""
    peers = {pid: _make(pid) for pid in ("alice", "bob", "carol", "dave")}
    t = 1.0

    acts = peers["alice"].handle(
        LocalWake(score=0.82, snr_db=20.0, rms_dbfs=-20.0, can_serve=True, now=t)
    )
    wake = next(a for a in acts if isinstance(a, BroadcastWake))

    # An IDLE speaker adopts the foreign epoch; it has no local report.
    for pid in ("bob", "carol", "dave"):
        peers[pid].handle(PeerWake(epoch=wake.epoch, report=wake.report, now=t + 0.01))

    claims: list[tuple[str, str]] = []
    for pid, m in peers.items():
        for a in m.handle(TimerFired(timer_id=TIMER_ARB_WINDOW, now=t + 0.15)):
            if isinstance(a, BroadcastClaim):
                claims.append((pid, a.epoch))

    assert claims == [("alice", wake.epoch)]

    for pid, m in peers.items():
        if pid != "alice":
            m.handle(PeerClaim(epoch=wake.epoch, peer_id="alice", now=t + 0.16))

    winners = [
        pid for pid, m in peers.items()
        if m.state in (PeerState.WINNER, PeerState.ACTIVE)
    ]
    suppressed = [pid for pid, m in peers.items() if m.state is PeerState.SUPPRESSED]
    assert winners == ["alice"]
    assert sorted(suppressed) == ["bob", "carol", "dave"]


def _make(
    peer_id: str,
    *,
    primary: bool = False,
    arb_window_sec: float = 0.15,
    break_threshold: float = 0.85,
) -> PeeringStateMachine:
    return PeeringStateMachine(StateMachineParams(
        peer_id=peer_id,
        primary=primary,
        arb_window_sec=arb_window_sec,
        break_threshold=break_threshold,
    ))
