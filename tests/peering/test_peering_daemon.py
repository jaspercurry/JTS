# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import asyncio
import itertools
import uuid
from unittest.mock import MagicMock

import pytest
import pytest_asyncio

from jasper.peering import daemon as daemon_mod
from jasper.peering.config import PeeringConfig
from jasper.peering.rank import WakeReport
from jasper.peering.state import (
    TIMER_HEARTBEAT_SEND,
    PeerClaim,
    PeerEnd,
    PeerHeartbeat,
    PeerState,
    PeerWake,
)
from jasper.peering.transport import decode, encode_claim, encode_wake
from tests._async_wait import wait_signalled
from tests._socket_paths import short_unix_socket_path as _short_socket_path


def _cfg(primary=False) -> PeeringConfig:
    return PeeringConfig(
        peer_id="alice-uuid",
        primary=primary,
        arb_window_ms=80,        # short so tests run fast
        break_threshold=0.85,
    )


@pytest.fixture(autouse=True)
def _silence_avahi(monkeypatch):
    monkeypatch.setattr(daemon_mod.avahi, "render_and_install", lambda **kw: True)
    monkeypatch.setattr(daemon_mod.avahi, "uninstall", lambda **kw: None)


@pytest.fixture
def avahi_uninstalls(monkeypatch, _silence_avahi):
    calls: list[int] = []
    monkeypatch.setattr(
        daemon_mod.avahi, "uninstall", lambda **kw: calls.append(1),
    )
    return calls


@pytest.fixture(autouse=True)
def _fake_uds_path(monkeypatch):
    """``sun_path`` limits the length of a socket path."""
    monkeypatch.setattr(daemon_mod, "PEERING_UDS_PATH", _short_socket_path())


class _FakeTransport:
    def __init__(self, *, raise_on_start: BaseException | None = None, **kwargs):
        self.sent: list[bytes] = []
        self._on_message = None
        self.started = False
        self.stopped = False
        self._raise_on_start = raise_on_start

    async def start(self, on_message):
        if self._raise_on_start is not None:
            raise self._raise_on_start
        self.started = True
        self._on_message = on_message

    async def stop(self):
        self.stopped = True

    async def send(self, payload: bytes) -> None:
        self.sent.append(payload)

    async def inject(self, raw: bytes) -> None:
        self._on_message(decode(raw, asyncio.get_running_loop().time()))


async def _await_pending_epoch(d, timeout: float = 2.0) -> None:
    async def _poll() -> None:
        while d._pending_epoch is None:
            await asyncio.sleep(0)

    await asyncio.wait_for(_poll(), timeout)


@pytest_asyncio.fixture
async def daemon_setup(monkeypatch):
    transport = _FakeTransport()
    monkeypatch.setattr(daemon_mod, "MulticastTransport", lambda **kw: transport)

    d = daemon_mod.PeeringDaemon(_cfg())
    await d.start()
    try:
        yield d, transport
    finally:
        await d.stop()


@pytest.mark.parametrize(
    ("interrupt_at", "start_raises", "transport_torn_down"),
    (
        ("multicast_bind", True, False),
        # The transport is already bound here.
        ("uds_listen", True, True),
    ),
)
async def test_start_failure_unwinds_exactly_what_it_acquired(
    monkeypatch,
    avahi_uninstalls,
    interrupt_at,
    start_raises,
    transport_torn_down,
):
    bind_fails = interrupt_at == "multicast_bind"
    transport = _FakeTransport(
        raise_on_start=OSError("address in use") if bind_fails else None,
    )
    monkeypatch.setattr(daemon_mod, "MulticastTransport", lambda **kw: transport)

    async def _boom(**kw):
        raise OSError("socket path too long")

    if not bind_fails:
        monkeypatch.setattr(daemon_mod.uds, "serve", _boom)

    d = daemon_mod.PeeringDaemon(_cfg())
    if start_raises:
        with pytest.raises(OSError):
            await d.start()
    else:
        await d.start()

    await d.stop()
    assert transport.stopped is transport_torn_down
    assert avahi_uninstalls == [1]


async def test_retry_does_not_rerender_avahi_advert(monkeypatch):
    """A retry calls start() again (see jasper.control.peering_supervisor). Avahi
    picks the advert up through inotify, so it is written once per daemon."""
    render_calls: list[int] = []
    monkeypatch.setattr(
        daemon_mod.avahi, "render_and_install",
        lambda **kw: render_calls.append(1) or True,
    )
    monkeypatch.setattr(daemon_mod.avahi, "uninstall", lambda **kw: None)

    failing_transport = _FakeTransport(raise_on_start=OSError("address in use"))
    monkeypatch.setattr(daemon_mod, "MulticastTransport", lambda **kw: failing_transport)

    d = daemon_mod.PeeringDaemon(_cfg())
    with pytest.raises(OSError):
        await d.start()
    assert render_calls == [1]

    ok_transport = _FakeTransport()
    monkeypatch.setattr(daemon_mod, "MulticastTransport", lambda **kw: ok_transport)
    await d.start()  # the retry
    assert render_calls == [1]  # not re-rendered

    await d.stop()


async def test_cancel_during_uds_bind_still_lets_stop_close_the_socket(
    monkeypatch,
):
    """stop() must find the server that the bind returned, or its socket leaks."""
    monkeypatch.setattr(daemon_mod, "MulticastTransport", lambda **kw: _FakeTransport())

    bind_started = asyncio.Event()
    release_bind = asyncio.Event()
    closed = asyncio.Event()

    class _FakeServer:
        def close(self) -> None:
            pass

        async def wait_closed(self) -> None:
            closed.set()

    async def fake_serve(**kw):
        bind_started.set()
        await release_bind.wait()
        return _FakeServer()

    monkeypatch.setattr(daemon_mod.uds, "serve", fake_serve)

    d = daemon_mod.PeeringDaemon(_cfg())
    start_task = asyncio.create_task(d.start())
    await wait_signalled(bind_started, "bind_started", producer=start_task)
    start_task.cancel()
    release_bind.set()

    with pytest.raises(asyncio.CancelledError):
        await start_task

    assert d._uds_server is not None

    await d.stop()
    assert closed.is_set()


async def test_stop_cancels_retained_send_tasks(daemon_setup):
    daemon, transport = daemon_setup
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def blocked_send(_payload: bytes) -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    transport.send = blocked_send
    daemon._spawn_send(b"payload")
    await asyncio.wait_for(started.wait(), timeout=1.0)

    assert len(daemon._send_tasks) == 1
    await daemon.stop()

    assert cancelled.is_set()
    assert daemon._send_tasks == set()


async def test_stop_refuses_send_spawned_while_cancellation_yields(daemon_setup):
    daemon, transport = daemon_setup
    started: list[bytes] = []
    first_cancelled = asyncio.Event()

    async def blocked_send(payload: bytes) -> None:
        started.append(payload)
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            first_cancelled.set()
            # A state-machine action that races with stop's gather.
            daemon._spawn_send(b"late")
            await asyncio.sleep(0)
            raise

    transport.send = blocked_send
    daemon._spawn_send(b"first")
    while started != [b"first"]:
        await asyncio.sleep(0)

    await daemon.stop()

    assert first_cancelled.is_set()
    assert started == [b"first"]
    assert daemon._send_tasks == set()


async def test_solo_arbitrate_wins(daemon_setup):
    d, transport = daemon_setup
    result = await d._handle_arbitrate({
        "score": 0.8, "snr_db": 18.0, "rms_dbfs": -22.0, "can_serve": True,
    })
    assert result["result"] == "WIN"
    assert result["epoch"]  # non-empty


async def test_solo_arbitrate_broadcasts_wake_then_claim(daemon_setup):
    d, transport = daemon_setup
    await d._handle_arbitrate({
        "score": 0.8, "snr_db": 18.0, "rms_dbfs": -22.0, "can_serve": True,
    })
    parsed = [decode(p, 0.0) for p in transport.sent]
    assert any(isinstance(m, PeerWake) for m in parsed)
    assert any(isinstance(m, PeerClaim) for m in parsed)


async def test_peer_higher_confidence_makes_us_lose(daemon_setup):
    d, transport = daemon_setup

    task = asyncio.create_task(d._handle_arbitrate({
        "score": 0.6, "snr_db": 10.0, "rms_dbfs": -25.0, "can_serve": True,
    }))
    await _await_pending_epoch(d)
    epoch = d._pending_epoch
    assert epoch is not None

    bob_report = WakeReport(
        peer_id="bob-uuid", score=0.9, snr_db=22.0, rms_dbfs=-15.0,
        primary=False, can_serve=True,
    )
    await transport.inject(encode_wake(epoch=epoch, report=bob_report, ts_ns=0))

    result = await task
    assert result["result"] == "LOSE"


async def test_foreign_claim_makes_us_lose(daemon_setup):
    d, transport = daemon_setup

    task = asyncio.create_task(d._handle_arbitrate({
        "score": 0.6, "snr_db": 10.0, "rms_dbfs": -25.0, "can_serve": True,
    }))
    await _await_pending_epoch(d)
    epoch = d._pending_epoch
    assert epoch is not None

    await transport.inject(encode_claim(epoch=epoch, peer_id="bob-uuid", ts_ns=0))

    result = await task
    assert result["result"] == "LOSE"


async def test_session_started_then_ended(daemon_setup):
    d, transport = daemon_setup

    result = await d._handle_arbitrate({
        "score": 0.8, "snr_db": 18.0, "rms_dbfs": -22.0, "can_serve": True,
    })
    assert result["result"] == "WIN"
    epoch = result["epoch"]
    transport.sent.clear()  # ignore the CLAIM from arbitration

    await d._handle_session_started(epoch)
    # The send is a fire-and-forget task.
    await asyncio.sleep(0)
    parsed = [decode(p, 0.0) for p in transport.sent]
    assert any(isinstance(m, PeerHeartbeat) for m in parsed)

    transport.sent.clear()
    await d._handle_session_ended(epoch, "user_silence")
    await asyncio.sleep(0)
    parsed = [decode(p, 0.0) for p in transport.sent]
    assert any(
        isinstance(m, PeerEnd) and m.reason == "user_silence"
        for m in parsed
    )


async def test_own_datagram_is_dropped_before_dispatch(daemon_setup):
    """IP_MULTICAST_LOOP=1 echoes every send back to us. A peer that ingests its
    own WAKE as a foreign report would CLAIM for itself."""
    d, transport = daemon_setup
    own = d._cfg.peer_id
    before = d._sm.state

    await transport.inject(encode_wake(
        epoch="ep-self",
        report=WakeReport(
            peer_id=own, score=0.99, snr_db=30.0,
            rms_dbfs=-10.0, primary=False, can_serve=True,
        ),
        ts_ns=0,
    ))
    await transport.inject(encode_claim(epoch="ep-self", peer_id=own, ts_ns=0))

    assert d._sm.state is before
    assert d._pending_epoch is None


async def _arm_suppressed(d, transport):
    """A peer CLAIMed first, so we are SUPPRESSED for its session."""
    await transport.inject(encode_claim(epoch="ep-bob", peer_id="bob-uuid", ts_ns=0))


async def _claim_for_our_epoch(d, transport):
    await _await_pending_epoch(d)
    await transport.inject(
        encode_claim(epoch=d._pending_epoch, peer_id="bob-uuid", ts_ns=0),
    )


@pytest.mark.parametrize(("arm", "during", "end_state", "broadcasts"), (
    (_arm_suppressed, None, PeerState.SUPPRESSED, False),
    (None, _claim_for_our_epoch, PeerState.SUPPRESSED, True),
))
async def test_terminal_wake_paths_resolve_arbitrate_as_lose(
    monkeypatch, daemon_setup, arm, during, end_state, broadcasts,
):
    d, transport = daemon_setup
    if arm is not None:
        await arm(d, transport)
    await asyncio.sleep(0)  # let the arm's own sends land before we clear
    transport.sent.clear()
    # Well under the 80 ms arb window, so a regression fails fast instead of
    # failing open.
    monkeypatch.setattr(daemon_mod, "ARBITRATE_RPC_TIMEOUT_SEC", 0.02)

    rpc = asyncio.ensure_future(d._handle_arbitrate({
        # Under break_threshold=0.85, which only the SUPPRESSED path reads.
        "score": 0.60, "snr_db": 18.0, "rms_dbfs": -22.0, "can_serve": True,
    }))
    if during is not None:
        await during(d, transport)

    # Above the fail-open timeout, so a regression shows as "WIN", not as a hang.
    result = await asyncio.wait_for(rpc, timeout=daemon_mod.ARBITRATE_RPC_TIMEOUT_SEC * 2)
    assert result["result"] == "LOSE"
    assert d._sm.state is end_state
    await asyncio.sleep(0)
    assert bool(transport.sent) is broadcasts


@pytest.mark.parametrize(("started", "ended", "end_reason"), (
    # jasper-voice restarted, before or in the middle of the turn.
    (False, None, "superseded"),
    (True, None, "superseded"),
    # Refused after the WIN.
    (False, "refused", "refused"),
))
async def test_a_wake_after_a_win_that_never_closed_is_answered(
    daemon_setup, started, ended, end_reason,
):
    """The peers that the old round had suppressed must be released."""
    d, transport = daemon_setup
    wake = {"score": 0.60, "snr_db": 18.0, "rms_dbfs": -22.0, "can_serve": True}
    old = (await d._handle_arbitrate(wake))["epoch"]
    if started:
        await d._handle_session_started(old)
    if ended is not None:
        await d._handle_session_ended(old, ended)
    await asyncio.sleep(0)

    reply = await d._handle_arbitrate(wake)
    await asyncio.sleep(0)

    assert reply["result"] == "WIN"
    assert reply["epoch"] not in ("", old)
    # The round closed by itself; the RPC did not fail open.
    assert d._sm.state is PeerState.WINNER
    sent = [decode(p, 0.0) for p in transport.sent]
    assert [
        (m.epoch, m.reason) for m in sent if isinstance(m, PeerEnd)
    ] == [(old, end_reason)]
    assert TIMER_HEARTBEAT_SEND not in d._timers


async def test_foreign_claim_for_another_epoch_leaves_us_arbitrating(daemon_setup):
    """DA-0021: a concession stands voice down with no cue, so a CLAIM for an
    unrelated wake would leave the local user without an answer."""
    d, transport = daemon_setup

    rpc = asyncio.ensure_future(d._handle_arbitrate({
        "score": 0.90, "snr_db": 18.0, "rms_dbfs": -22.0, "can_serve": True,
    }))
    await _await_pending_epoch(d)
    await transport.inject(
        encode_claim(epoch="ep-other", peer_id="bob-uuid", ts_ns=0),
    )

    result = await asyncio.wait_for(rpc, timeout=daemon_mod.ARBITRATE_RPC_TIMEOUT_SEC * 2)
    assert result["result"] == "WIN"
    # WINNER, not CANDIDATE: a real WIN, not the RPC failing open.
    assert d._sm.state is PeerState.WINNER


async def test_arbitrate_timeout_fails_open_as_win(monkeypatch, daemon_setup):
    """Voice falls back to solo behavior; it must not hang."""
    d, transport = daemon_setup
    monkeypatch.setattr(daemon_mod, "ARBITRATE_RPC_TIMEOUT_SEC", 0.02)

    # Neither StartSession nor StandDown ever fires.
    d._sm.handle = MagicMock(return_value=[])

    result = await d._handle_arbitrate({
        "score": 0.8, "snr_db": 18.0, "rms_dbfs": -22.0, "can_serve": True,
    })
    assert result["result"] == "WIN"


def test_arbitrate_rpc_timeout_strictly_above_max_arb_window():
    """DA-0020: above the widest arb window, not equal to it."""
    from jasper.peering.config import ARBITRATE_RPC_MARGIN_SEC, MAX_ARB_WINDOW_MS

    assert daemon_mod.ARBITRATE_RPC_TIMEOUT_SEC > MAX_ARB_WINDOW_MS / 1000.0
    assert ARBITRATE_RPC_MARGIN_SEC > 0.0
    assert daemon_mod.ARBITRATE_RPC_TIMEOUT_SEC == (
        MAX_ARB_WINDOW_MS / 1000.0 + ARBITRATE_RPC_MARGIN_SEC
    )


async def test_stop_resolves_pending_decision_as_win(monkeypatch, daemon_setup):
    """A restart in mid-arbitration must not leave voice hanging on the read."""
    d, transport = daemon_setup
    d._sm.handle = MagicMock(return_value=[])
    monkeypatch.setattr(daemon_mod, "ARBITRATE_RPC_TIMEOUT_SEC", 5.0)

    task = asyncio.create_task(d._handle_arbitrate({
        "score": 0.5, "snr_db": 10.0, "rms_dbfs": -25.0, "can_serve": True,
    }))
    await asyncio.sleep(0.01)
    await d.stop()
    result = await task
    assert result["result"] == "WIN"


class _ExactLoop(asyncio.SelectorEventLoop):
    """The clock jumps to the next timer, so a busy host cannot reorder them."""

    def __init__(self) -> None:
        super().__init__()
        self._now = 0.0
        real_select = self._selector.select

        def select(timeout):
            if not timeout:
                return real_select(timeout)
            self._now += timeout
            return real_select(0)

        self._selector.select = select

    def time(self) -> float:
        return self._now


class _Speaker(_FakeTransport):
    """A real daemon and its voice; what it sends reaches `peer` after `delay` s."""

    def __init__(self, name: str, delay: float, *, score: float, rms_dbfs: float) -> None:
        super().__init__()
        self.delay = delay
        self.peer: _Speaker | None = None
        self.wake = {"score": score, "rms_dbfs": rms_dbfs, "can_serve": True}
        self.daemon = daemon_mod.PeeringDaemon(PeeringConfig(
            peer_id=name, primary=False, arb_window_ms=150, break_threshold=0.85,
        ))

    async def send(self, payload: bytes) -> None:
        loop = asyncio.get_running_loop()
        loop.call_later(
            self.delay, lambda: self.peer._on_message(decode(payload, loop.time())),
        )

    async def hear(self, after: float, turn: float) -> str:
        """The answer to a wake; a WIN opens a turn of `turn` seconds."""
        await asyncio.sleep(after)
        reply = await self.daemon._handle_arbitrate(self.wake)
        if reply["result"] == "WIN":
            await asyncio.sleep(0.2)  # voice opens the turn
            await self.daemon._handle_session_started(reply["epoch"])
            await asyncio.sleep(turn)
            await self.daemon._handle_session_ended(reply["epoch"], "done")
        return reply["result"]


def _run_two_speakers(monkeypatch, delays, epochs, scenario) -> None:
    async def inline(fn, **kw):
        return fn(**kw)

    async def run() -> None:
        far = _Speaker("a", delays[0], score=0.55, rms_dbfs=-45.0)
        near = _Speaker("b", delays[1], score=0.80, rms_dbfs=-20.0)
        far.peer, near.peer = near, far
        for speaker in (far, near):
            monkeypatch.setattr(daemon_mod, "MulticastTransport", lambda s=speaker: s)
            await speaker.daemon.start()
        minted = iter(epochs)
        monkeypatch.setattr(uuid, "uuid4", lambda: next(minted))
        try:
            await scenario(far, near)
        finally:
            for speaker in (far, near):
                await speaker.daemon.stop()

    # _ExactLoop does not wait for a thread.
    monkeypatch.setattr(asyncio, "to_thread", inline)
    asyncio.run(run(), loop_factory=_ExactLoop)


# Each speaker mints an epoch when the second wake comes before the first WAKE.
@pytest.mark.parametrize("epochs", ("12", "21"))
@pytest.mark.parametrize("skew", (0.0, 0.005, 0.060, 0.120))
def test_the_nearer_speaker_answers_when_the_far_one_hears_first(
    monkeypatch, skew, epochs,
):
    """ADR-0531: also the second report enters the ranking."""
    async def scenario(far: _Speaker, near: _Speaker) -> None:
        answers = asyncio.gather(far.hear(0.0, 5.0), near.hear(skew, 5.0))
        # Past the heartbeat timeout: the winner holds its turn.
        await asyncio.sleep(4.0)
        assert (far.daemon._sm.state, near.daemon._sm.state) == (
            PeerState.SUPPRESSED, PeerState.ACTIVE,
        )
        assert await answers == ["LOSE", "WIN"]
        await asyncio.sleep(0.1)
        assert far.daemon._sm.state is near.daemon._sm.state is PeerState.IDLE

    _run_two_speakers(monkeypatch, (0.010, 0.010), epochs, scenario)


@pytest.mark.parametrize("skew", (0.0, 0.060, 0.149))
@pytest.mark.parametrize("delays", list(itertools.product((0.001, 0.100, 0.400), repeat=2)))
def test_no_network_delay_leaves_a_wake_without_an_answer(monkeypatch, skew, delays):
    """ADR-0128: two answers are allowed, silence is not. A delay above the window
    is the same as a lost report."""
    async def scenario(far: _Speaker, near: _Speaker) -> None:
        for _ in range(2):
            assert "WIN" in await asyncio.gather(
                far.hear(0.0, 1.0), near.hear(skew, 1.0),
            )
            await asyncio.sleep(0.5)

    _run_two_speakers(monkeypatch, delays, "2143", scenario)
