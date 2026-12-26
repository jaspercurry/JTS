# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import asyncio
import logging
from functools import partial

import pytest

try:
    from google.genai import types
except ImportError:
    pytest.skip("google-genai not installed in this environment", allow_module_level=True)

from jasper.tools.registry import ToolRegistry, tool
from jasper.voice._base import ToolCall, close_code_and_reason
from jasper.voice._supervisor import request_planned_reopen
from jasper.voice.gemini_session import GeminiLiveConnection, GeminiLiveTurn
from jasper.voice.session import ConnectionState
from tests._async_wait import DEFAULT_SIGNAL_TIMEOUT_S, wait_signalled, wait_until
from tests._gemini_fakes import GoAway, Response, ResumptionUpdate
from tests._log_events import event_fields, event_records, leaked_lines
from tests._provider_fakes import GeminiConnect
from tests._provider_fakes import complete_gemini_turn as _complete_turn
from tests._provider_fakes import never_elapses, no_wait

_until = partial(wait_until, timeout=DEFAULT_SIGNAL_TIMEOUT_S)
_within = partial(asyncio.wait_for, timeout=DEFAULT_SIGNAL_TIMEOUT_S)


@pytest.fixture
async def start():
    """Opens a connection over a GeminiConnect and stops it at the end.

    A reconnect runs without its backoff, and neither the idle reset nor the
    planned rotation is armed unless the test asks for it."""
    conns = []

    async def open_connection(registry: ToolRegistry | None = None, **options):
        connect = options.pop("connect", None)
        factory = GeminiConnect()
        conn = GeminiLiveConnection(
            api_key="fake", voice="Aoede", connect_factory=factory,
            **{"model": "fake-model", "context_reset_sec": 9999.0, "rotate_after_sec": 0.0, "sleep": no_wait,
               **options})
        if connect:
            conn._connect_factory = partial(connect, factory)
        conns.append(conn)
        await conn.start(registry or ToolRegistry(), "system")
        return conn, factory

    yield open_connection
    for conn in conns:
        await conn.stop()


async def _give_handle(conn, session, handle: str) -> None:
    """The server's resumption handle. It also marks that all before it was read."""
    session.feed(Response(session_resumption_update=ResumptionUpdate(new_handle=handle)))
    await _until(lambda: conn._resumption_handle == handle)


def _content(**fields) -> types.LiveServerMessage:
    return types.LiveServerMessage(server_content=types.LiveServerContent(**fields))


def _spoke(text: str, finished: bool | None = True) -> types.Transcription:
    return types.Transcription(text=text, finished=finished)


def _tool_call(*calls: str, **usage) -> types.LiveServerMessage:
    return types.LiveServerMessage(tool_call=types.LiveServerToolCall(function_calls=[
        types.FunctionCall(id=call, name="action", args={"location": "Home"}) for call in calls]), **usage)


def _kinds(session) -> list[str]:
    """What the client sent, by kind; one message carries one kind."""
    return [kind for message in session.sent_realtime for kind in message]


def _error(text: str = "", **attrs) -> Exception:
    exc = Exception(text)
    for name, value in attrs.items():
        setattr(exc, name, value)
    return exc


def _close(code: int, reason: str = "") -> Exception:
    """A socket close as websockets reports it: the code is on ``rcvd``."""
    return _error(f"{code} {reason}", rcvd=_error(code=code, reason=reason))


@pytest.mark.parametrize(("exc", "expected"), [
    (_close(1006, "abnormal closure"), (1006, "abnormal closure")),
    # genai's APIError took the frame; the code survives on `.code`.
    (_error("1008 None.", code=1008, message="The operation was aborted."), (1008, "The operation was aborted.")),
    # An HTTP status is not a WebSocket close code.
    (_error("503 None.", code=503, message="unavailable"), (None, None)),
    (RuntimeError("no code anywhere"), (None, None)),
])
def test_close_code_extraction(exc, expected):
    assert close_code_and_reason(exc) == expected


@pytest.mark.parametrize(("operation", "args", "event"), [
    ("send_audio", (b"pcm",), "provider.send_failed"),
    ("end_input", (), "provider.send_failed"),
    ("cancel_response", ("user",), "barge.cancel_failed"),
])
async def test_turn_failure_events_redact_key(caplog, monkeypatch, operation, args, event):
    caplog.set_level(logging.DEBUG, logger="jasper.voice.gemini_session")
    conn = GeminiLiveConnection(api_key="plain-secret-value", model="fake")
    turn = GeminiLiveTurn(conn, started_at=0)

    async def fail(*args, **kwargs):
        raise RuntimeError(f"rejected {conn._api_key}")

    monkeypatch.setattr(conn, "_send_realtime_input", fail)
    turn._activity_end_sent = operation == "cancel_response"
    await getattr(turn, operation)(*args)

    fields = event_fields(caplog, event)
    assert fields["provider"] == "gemini"
    assert fields["detail"]
    assert not leaked_lines(caplog, conn._api_key)
    (record,) = event_records(caplog, event)
    assert (record.levelno, record.exc_info) == (logging.WARNING, None)
    assert turn.turn_lost()


# --- the connection ---------------------------------------------------------------


async def test_one_connection_serves_turn_after_turn(caplog, start):
    caplog.set_level(logging.INFO, logger="jasper.voice.gemini_session")
    conn, factory = await start()
    session = factory.sessions[0]
    assert conn._state is ConnectionState.CONNECTED

    turn = await conn.acquire_turn()
    assert conn._state is ConnectionState.IN_TURN
    session.feed(Response(data=b"audio_chunk_1"))
    chunks = turn.audio_out_chunks()
    assert (await _within(anext(chunks))).pcm == b"audio_chunk_1"
    await turn.send_audio(b"\x00" * 320)
    await turn.send_audio(b"\x00" * 320)
    assert turn.bytes_sent() == 640
    await turn.end_input()
    # The input is closed now.
    await turn.send_audio(b"late")
    await turn.send_text_context("late")
    await turn.end_input()
    assert _kinds(session) == ["activity_start", "audio", "audio", "activity_end"]
    session.feed(Response(server_content=types.LiveServerContent(turn_complete=True)))
    await _until(turn.server_turn_complete)
    await turn.release()
    # The consumer wakes on the release.
    assert [chunk async for chunk in chunks] == []
    assert conn._state is ConnectionState.CONNECTED

    second = await conn.acquire_turn()
    assert conn._state is ConnectionState.IN_TURN
    await second.release()
    assert len(factory.sessions) == 1
    assert session.sent_client_content == []
    await conn.stop()
    assert conn._state is ConnectionState.CLOSED

    for event in ("provider.connected", "provider.teardown"):
        fields = event_fields(caplog, event)
        assert (fields["provider"], int(fields["ms"]) >= 0) == ("gemini", True)
        (record,) = event_records(caplog, event)
        assert record.levelno == logging.INFO
    assert event_fields(caplog, "provider.connected")["resumption"] == "false"


@pytest.mark.parametrize("model", ["gemini-3.1-flash-live-preview", "gemini-2.5-flash-native-audio-preview-12-2025"])
async def test_confirmation_context_uses_manual_realtime_input_after_a_completed_turn(start, model):
    conn, factory = await start(model=model)
    session = factory.sessions[0]
    previous = await conn.acquire_turn()
    await previous.end_input()
    session.feed(_content(turn_complete=True))
    await _until(previous.server_turn_complete)
    await previous.release()
    session.sent_realtime.clear()

    turn = await conn.acquire_turn()
    await turn.send_text_context("Answer yes or no about the pending question.")
    await turn.send_audio(b"\x00\x00")
    await turn.end_input()

    assert len(factory.sessions) == 1
    assert session.sent_client_content == []
    assert _kinds(session) == ["activity_start", "text", "audio", "activity_end"]
    assert session.sent_realtime[1] == {"text": "Answer yes or no about the pending question."}


@pytest.mark.parametrize("accepted", [False, True])
async def test_sdk_setup_acknowledgement_is_required(accepted):
    factory = GeminiConnect()

    def connect(**kwargs):
        cm = factory(**kwargs)
        cm._session.setup_complete = types.LiveServerSetupComplete() if accepted else None
        return cm

    conn = GeminiLiveConnection(api_key="fake", model="fake-model", connect_factory=connect, sleep=no_wait)
    if accepted:
        await conn._open_session()
        assert not conn.is_paused()
    else:
        with pytest.raises(RuntimeError):
            await conn._open_session()
        assert conn.is_paused()
        assert not conn._connected_event.is_set()
        assert conn.last_failure_detail()
        assert factory.sessions[0].closed
    await conn.stop()


# --- reconnects -------------------------------------------------------------------


# A handle lives across a dropped socket only: the first refusal drops it.
@pytest.mark.parametrize(("handle", "refusal", "resumed_with"), [
    ("hndl", None, "hndl"),
    ("hndl", _error("server rejected WebSocket connection: HTTP 409", status_code=409), None),
    (None, _error("server rejected WebSocket connection: HTTP 409", status_code=409), None),
    ("hndl", _close(1008, "BidiGenerateContent session expired"), None),
    ("hndl", RuntimeError("unknown server-side error"), None),
], ids=["drop", "409", "409-no-handle", "1008-expired", "unknown"])
async def test_a_reconnect_resumes_only_when_the_server_takes_it_at_once(
        caplog, start, handle, refusal, resumed_with):
    conn, factory = await start()
    # The first connect asks for resumption, or the server never sends a handle.
    assert factory.configs[0].session_resumption is not None
    assert factory.configs[0].session_resumption.handle is None
    if handle:
        await _give_handle(conn, factory.sessions[0], handle)

    factory.next_exceptions = [refusal] if refusal else []
    factory.sessions[0].feed_error(_close(1006, "abnormal closure"))

    await _until(lambda: len(factory.sessions) >= 2 and conn._state is ConnectionState.CONNECTED)
    assert factory.next_exceptions == []
    assert factory.configs[1].session_resumption.handle == resumed_with
    assert conn._resumption_handle == resumed_with
    if getattr(refusal, "status_code", None):
        assert event_fields(caplog, "provider.reconnect_conflict")["status"] == "409"


async def test_go_away_triggers_reconnect_and_marks_active_turn_lost(start):
    conn, factory = await start()
    session = factory.sessions[0]
    await _give_handle(conn, session, "hndl-go")
    turn = await conn.acquire_turn()
    session.feed(Response(go_away=GoAway(time_left=5.0)))
    session.feed_error(_close(1011, "server going away"))
    await _until(lambda: len(factory.sessions) >= 2 and turn.turn_lost())
    assert factory.configs[1].session_resumption.handle is None


async def test_idle_context_reset_drops_resumption_handle_and_reopens(start):
    """The handle goes at teardown, not when the reset is asked for: the old
    receive loop runs until the supervisor cancels it, and a handle that lands
    in between would resume the very context the reset discards."""
    conn, factory = await start(context_reset_sec=0.01)
    session = factory.sessions[0]
    teardown = conn._teardown_session
    late_updates = []

    async def teardown_after_a_late_handle() -> None:
        if conn._session is not None and not late_updates:
            late_updates.append(True)
            await _give_handle(conn, conn._session, "hndl-late")
        await teardown()

    conn._teardown_session = teardown_after_a_late_handle
    await _give_handle(conn, session, "hndl-stale")
    turn = await conn.acquire_turn()
    await _complete_turn(turn, session)
    await turn.release()
    await asyncio.sleep(0.05)

    await _within(conn.acquire_turn())

    assert late_updates == [True]
    assert len(factory.sessions) == 2
    assert factory.configs[1].session_resumption.handle is None
    assert conn._resumption_handle is None


async def test_context_reset_disabled_when_threshold_is_zero(start):
    conn, factory = await start(context_reset_sec=0.0)
    session = factory.sessions[0]
    await _give_handle(conn, session, "hndl-stable")
    turn = await conn.acquire_turn()
    await _complete_turn(turn, session)
    await turn.release()
    await asyncio.sleep(0.1)
    await conn.acquire_turn()
    assert len(factory.sessions) == 1
    assert conn._resumption_handle == "hndl-stable"


async def test_context_reset_that_cannot_reconnect_raises_for_the_cue(monkeypatch, start):
    """The wake path answers the raise with a failure cue, so a press during a
    dead connection is never silent (non-negotiable 6)."""
    monkeypatch.setattr("jasper.voice._supervisor.AWAIT_CONNECTED_TIMEOUT_SEC", 0.05)
    conn, _factory = await start(context_reset_sec=0.01)
    await (await conn.acquire_turn()).release()
    await asyncio.sleep(0.05)
    conn._sleep = never_elapses
    with pytest.raises(RuntimeError):
        await asyncio.wait_for(conn.acquire_turn(), timeout=3.0)
    assert conn.is_paused()
    assert conn.wake_cue()


async def test_planned_rotation_rolls_the_session_without_backoff(start):
    delays: list[float] = []

    async def sleep(seconds: float) -> None:
        delays.append(seconds)

    conn, factory = await start(rotate_after_sec=0.05, sleep=sleep)
    await _until(lambda: len(factory.sessions) >= 2 and conn._state is ConnectionState.CONNECTED)
    assert delays[0] == 0.0
    assert conn._planned_rotate is False


async def test_closing_gemini_receive_cannot_request_another_reconnect(start):
    entered = asyncio.Event()

    async def receive():
        entered.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            raise ConnectionError("socket closed during teardown") from None

    def connect(factory, **kwargs):
        cm = factory(**kwargs)
        if len(factory.sessions) == 1:
            cm._session._receive = receive
        return cm

    conn, factory = await start(connect=connect)
    await wait_signalled(entered, "receive entered")
    request_planned_reopen(conn)
    await _until(conn._connected_event.is_set)
    assert len(factory.sessions) == 2
    assert not conn._reconnect_event.is_set()


async def test_gemini_acquire_cannot_return_a_disconnected_turn(start):
    conn, factory = await start()
    old_session = factory.sessions[0]
    entered, resume = asyncio.Event(), asyncio.Event()
    send = old_session.send_realtime_input

    async def blocked_send(**kwargs):
        entered.set()
        await resume.wait()
        await send(**kwargs)

    old_session.send_realtime_input = blocked_send
    acquiring = asyncio.create_task(conn.acquire_turn())
    try:
        await wait_signalled(entered, "activity_start entered", producer=acquiring)
        old_session.feed_error(ConnectionError("disconnected"))
        await _until(lambda: old_session.closed)
        resume.set()
        with pytest.raises(RuntimeError):
            await acquiring
        assert not (await conn.acquire_turn()).turn_lost()
        assert len(factory.sessions) == 2
    finally:
        resume.set()
        await asyncio.gather(acquiring, return_exceptions=True)


async def test_gemini_acquire_that_meets_a_reconnect_waits_it_out(start):
    conn, factory = await start()
    old_session = factory.sessions[0]
    closing, finish_close = asyncio.Event(), asyncio.Event()

    async def parked_close():
        closing.set()
        await finish_close.wait()

    old_session.close = parked_close
    await conn._turn_lock.acquire()
    acquiring = asyncio.create_task(conn.acquire_turn())
    try:
        await asyncio.sleep(0)
        old_session.feed_error(ConnectionError("disconnected"))
        await wait_signalled(closing, "close entered")
        conn._turn_lock.release()
        await _until(conn._turn_lock.locked)
        assert not conn._connected_event.is_set()
        finish_close.set()
        assert not (await _within(acquiring)).turn_lost()
        assert old_session.sent_realtime == []
        assert _kinds(factory.sessions[1]) == ["activity_start"]
    finally:
        finish_close.set()
        acquiring.cancel()
        await asyncio.gather(acquiring, return_exceptions=True)


# --- tools ------------------------------------------------------------------------


def _registry_of(function) -> ToolRegistry:
    registry = ToolRegistry()
    registry.register(tool()(function))
    return registry


async def test_a_tool_round_names_its_tool_and_moves_the_idle_anchor(start):
    """The idle watchdog drops a turn whose anchor stands still, and no audio
    comes while a tool runs. The round runs directly for the anchor: the receive
    loop moves it on any progress event."""
    def action(location: str = "") -> dict:
        """."""
        return {"location": location or "Brooklyn", "temperature": 62}

    conn, factory = await start(_registry_of(action))
    session = factory.sessions[0]
    turn = await conn.acquire_turn()
    before = turn.last_activity_at()
    await asyncio.sleep(0.05)
    await turn._run_tool_calls([ToolCall(id="fc-1", name="action", args={})])
    assert len(session.sent_tool_responses) == 1
    assert turn.last_activity_at() > before

    session.feed(_tool_call("fc-2"))
    await _until(lambda: len(session.sent_tool_responses) == 2)
    capture = turn.capture()
    assert (capture.user_text, capture.assistant_text) == (None, None)
    # Names only: neither the arguments nor the payload.
    assert capture.data == {"kind": "voice_turn", "transcripts_available": False, "tools": ["action", "action"]}
    assert "Home" not in repr(capture)
    assert "temperature" not in repr(capture)


@pytest.mark.parametrize("boundary", ["release", "reconnect", "interrupt", "complete", "close", "cancel", "overlap"])
async def test_tool_await_cannot_cross_a_gemini_turn_boundary(start, boundary):
    entered, resume = asyncio.Event(), asyncio.Event()
    calls = []

    async def action(location: str = "") -> dict:
        """Run an action."""
        calls.append(True)
        entered.set()
        try:
            await resume.wait()
        except asyncio.CancelledError:
            await resume.wait()
        return {"ok": True}

    registry = _registry_of(action)
    conn, factory = await start(registry)

    async def tools_end() -> None:
        resume.set()
        await _until(lambda: not conn._tool_tasks and registry._execution_task is None)

    try:
        old = await conn.acquire_turn()
        await old.end_input()
        old_session = factory.sessions[0]
        await _give_handle(conn, old_session, "old-context")
        old_session.feed(_tool_call(
            "call_0", "call_1", usage_metadata=types.UsageMetadata(prompt_token_count=100, response_token_count=50)))
        await wait_signalled(entered, "tool executor entered")
        if boundary == "reconnect":
            old_session.feed_error(ConnectionError("disconnected"))
            await _until(old.turn_lost)
        elif boundary == "overlap":
            old_session.feed(_tool_call("overlap"))
            await _until(old.turn_lost)
        elif boundary == "close":
            await _within(conn.stop())
            assert old.turn_lost()
            await tools_end()
            assert calls == [True]
            assert old_session.sent_tool_responses == []
            return
        elif boundary == "interrupt":
            old_session.feed(_content(interrupted=True))
            await _within(old.wait_for_interrupt())
        elif boundary == "complete":
            old_session.feed(_content(turn_complete=True))
            await _until(old.server_turn_complete)
        elif boundary == "cancel":
            await _within(old.cancel_response("barge_in"))
            await old.cancel_response("again")
        await _within(old.release())
        fresh = await conn.acquire_turn()
        assert factory.configs[-1].session_resumption.handle is None
        before = (fresh.capture(), fresh.usage())
        await tools_end()
        assert calls == [True]
        assert all(not session.sent_tool_responses for session in factory.sessions)
        assert (fresh.capture(), fresh.usage()) == before
        assert not fresh.server_turn_complete()
    finally:
        resume.set()
        await conn.stop()
        await tools_end()


# --- what belongs to which turn -----------------------------------------------------


@pytest.mark.parametrize("send", ["audio", "text", "end_input", "cancel"])
@pytest.mark.parametrize("boundary", ["release", "reconnect"])
async def test_queued_input_cannot_cross_a_gemini_turn_boundary(start, send, boundary):
    conn, factory = await start()
    old = await conn.acquire_turn()
    old_session = factory.sessions[0]
    if send == "cancel":
        await old.end_input()
    sent_before = _kinds(old_session)
    await conn._send_lock.acquire()
    tasks = [asyncio.create_task({
        "audio": lambda: old.send_audio(b"pcm"),
        "text": lambda: old.send_text_context("old instruction"),
        "end_input": old.end_input,
        "cancel": lambda: old.cancel_response("barge_in"),
    }[send]())]
    try:
        await asyncio.sleep(0)
        if boundary == "release":
            tasks.append(asyncio.create_task(old.release()))
            await _until(lambda: old._released)
        else:
            old_session.feed_error(ConnectionError("disconnected"))
            await _until(lambda: len(factory.sessions) == 2 and conn._connected_event.is_set())
        conn._send_lock.release()
        await asyncio.gather(*tasks)
        fresh = await conn.acquire_turn()
        assert old_session.sent_client_content == []
        assert _kinds(old_session) == sent_before
        assert _kinds(factory.sessions[-1]) == ["activity_start"]
        assert not fresh.server_turn_complete()
    finally:
        if conn._send_lock.locked():
            conn._send_lock.release()
        await asyncio.gather(*tasks)


async def test_late_old_session_content_cannot_complete_or_capture_a_new_turn():
    conn = GeminiLiveConnection(api_key="fake", model="fake")
    entered, resume = asyncio.Event(), asyncio.Event()

    class OldSession:
        async def _receive(self):
            entered.set()
            await resume.wait()
            return _content(
                model_turn=types.Content(role="model", parts=[
                    types.Part(inline_data=types.Blob(data=b"\x01\x00", mime_type="audio/pcm;rate=24000"))]),
                input_transcription=_spoke("old user"), output_transcription=_spoke("old assistant"),
                turn_complete=True)

    conn._session = OldSession()
    receiving = asyncio.create_task(conn._receive_loop())
    try:
        await wait_signalled(entered, "receive entered", producer=receiving)
        conn._session = object()
        conn._connected_event.set()
        fresh = conn._active_turn = GeminiLiveTurn(conn, started_at=0)
        resume.set()
        await _within(receiving)
        assert (fresh.audio_chunks_pending(), fresh.server_turn_complete()) == (0, False)
        assert (fresh.capture().user_text, fresh.capture().assistant_text) == (None, None)
    finally:
        resume.set()
        receiving.cancel()
        await asyncio.gather(receiving, return_exceptions=True)


@pytest.mark.parametrize("tail_at", ["before_release", "idle", "acquired", "new_audio"])
@pytest.mark.parametrize("finished", [True, None])
async def test_input_transcript_owner_outlives_response_turn(start, tail_at, finished):
    conn, factory = await start()
    session = factory.sessions[0]
    old = await conn.acquire_turn()
    await old.send_audio(b"\x01\x00")
    await old.end_input()
    session.feed(_content(input_transcription=_spoke("old ", False if finished else None),
                          output_transcription=_spoke("old answer"), turn_complete=True))
    await _until(old.server_turn_complete)

    async def tail():
        session.feed(_content(input_transcription=_spoke("tail", finished)))
        await _give_handle(conn, session, "tail-read")

    if tail_at == "before_release":
        await tail()
    await old.release()
    old_capture = old.capture()
    if tail_at == "idle":
        await tail()
    fresh = await conn.acquire_turn()
    if tail_at == "new_audio":
        await fresh.send_audio(b"\x02\x00")
    if tail_at in {"acquired", "new_audio"}:
        await tail()
    assert (fresh.capture().user_text, fresh.capture().data["transcripts_available"]) == (None, False)
    assert old.capture() == old_capture
    assert old_capture.user_text == ("old tail" if tail_at == "before_release" else "old")
    assert old_capture.assistant_text == "old answer"

    await fresh.send_audio(b"\x03\x00")
    session.feed(_content(input_transcription=_spoke("new ")))
    await _give_handle(conn, session, "segment-read")
    await fresh.send_audio(b"\x04\x00")
    await fresh.end_input()
    session.feed(_content(input_transcription=_spoke("speech"), output_transcription=_spoke("new answer"),
                          turn_complete=True))
    await _until(fresh.server_turn_complete)
    ambiguous = tail_at == "new_audio" or finished is None
    assert fresh.capture().user_text == (None if ambiguous else "new speech")
    assert fresh.capture().assistant_text == "new answer"
    assert len(factory.sessions) == 1

    await fresh.release()
    request_planned_reopen(conn)
    await _until(lambda: conn._connected_event.is_set() and len(factory.sessions) == 2)
    recovered = await conn.acquire_turn()
    await recovered.send_audio(b"\x05\x00")
    factory.sessions[-1].feed(_content(input_transcription=_spoke("after reset"), turn_complete=True))
    await _until(recovered.server_turn_complete)
    assert recovered.capture().user_text == "after reset"


@pytest.mark.parametrize("usage_on_completion", [False, True])
@pytest.mark.parametrize("incomplete", ["interrupted", "disconnect"])
async def test_gemini_usage_keeps_whole_response_snapshots(start, usage_on_completion, incomplete):
    def metadata(prompt: int, response: int) -> types.UsageMetadata:
        return types.UsageMetadata(prompt_token_count=prompt, response_token_count=response)

    def tokens(turn) -> tuple[int, int]:
        assert turn.usage().breakdown is None
        return turn.usage().input_tokens, turn.usage().output_tokens

    conn, factory = await start()
    session = factory.sessions[0]
    for index, counts in enumerate([(1000, 500), (2500, 1300), (3000, 1500), (200, 100), None]):
        turn = await conn.acquire_turn()
        await turn.send_audio(b"\x01\x00")
        await turn.end_input()
        final_usage = metadata(*counts) if counts else None
        if counts:
            partial_counts = (counts[0], counts[1] // 2)
            for _ in range(2):
                session.feed(types.LiveServerMessage(usage_metadata=metadata(*partial_counts)))
            await _give_handle(conn, session, f"partial-{index}")
            assert tokens(turn) == partial_counts
        if not usage_on_completion:
            session.feed(types.LiveServerMessage(usage_metadata=final_usage))
        session.feed(types.LiveServerMessage(
            usage_metadata=final_usage if usage_on_completion else None,
            server_content=types.LiveServerContent(turn_complete=True)))
        await _until(turn.server_turn_complete)
        session.feed(types.LiveServerMessage(usage_metadata=metadata(99999, 99999)))
        await _give_handle(conn, session, f"closed-{index}")
        assert tokens(turn) == (counts or (0, 0))
        await turn.release()

    turn = await conn.acquire_turn()
    session.feed(types.LiveServerMessage(
        usage_metadata=metadata(600, 70), server_content=types.LiveServerContent(interrupted=True)))
    await _within(turn.wait_for_interrupt())
    if incomplete == "disconnect":
        session.feed_error(ConnectionError("offline test"))
        await _until(turn.turn_lost)
    assert not turn.server_turn_complete()
    assert tokens(turn) == (600, 70)


@pytest.mark.parametrize(("response", "advances"), [
    # Progress: a slow generation that sends these must not be reaped.
    (_content(input_transcription=_spoke("what is the weather")), True),
    (_content(output_transcription=_spoke("it is")), True),
    (_content(generation_complete=True), True),
    # Liveness only: the socket is open, the turn does not move.
    (Response(session_resumption_update=ResumptionUpdate(new_handle="h1")), False),
    (Response(), False),
])
async def test_only_progress_messages_advance_the_idle_anchor(start, response, advances):
    conn, factory = await start()
    session = factory.sessions[0]
    turn = await conn.acquire_turn()
    stale = turn._last_activity_at = asyncio.get_event_loop().time() - 100.0
    session.feed(response)
    await _until(lambda: session.received >= 1)
    await asyncio.sleep(0.05)
    assert (turn.last_activity_at() > stale) is advances
    assert (turn.chunks_received(), turn.server_turn_complete()) == (0, False)
