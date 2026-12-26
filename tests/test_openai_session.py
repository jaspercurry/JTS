# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging

import numpy as np
import pytest
from openai.types.realtime import (
    RealtimeErrorEvent,
    ResponseAudioDeltaEvent,
    ResponseDoneEvent,
    ResponseOutputItemAddedEvent,
)

from jasper.aec.dsp_numpy import StreamResampler
from jasper.tools.registry import ToolRegistry, tool
from jasper.voice import openai_session
from jasper.voice._base import ToolCall, upsample_16k_to_24k
from jasper.voice._supervisor import (
    CANT_CONNECT_CUE_SLUG,
    NEEDS_ATTENTION_CUE_SLUG,
    is_transient,
    openai_error_is_terminal,
    request_planned_reopen,
    run_reconnect_with_backoff,
)
from jasper.voice.grok_session import GROK_WEBSOCKET_BASE_URL, GrokRealtimeConnection
from jasper.voice.openai_session import OpenAIRealtimeConnection, OpenAIRealtimeTurn
from jasper.voice.session import ConnectionState
from tests._async_wait import DEFAULT_SIGNAL_TIMEOUT_S, wait_signalled, wait_until
from tests._live_turn_fake import RecordingMeter
from tests._log_events import event_fields, event_records, leaked_lines
from tests._provider_fakes import (
    RealtimeConnect as _FakeConnectFactory,
    RealtimeContext as _FakeAsyncCM,
    RealtimeSocket as _FakeConn,
    no_wait,
    stop_after,
)

SECRET = "plainvalue123"
FRAME = b"\x00\x00" * 1280  # 80 ms of the microphone
both_providers = pytest.mark.parametrize("conn_cls", [OpenAIRealtimeConnection, GrokRealtimeConnection])


@contextlib.asynccontextmanager
async def _open(*tools, cls=OpenAIRealtimeConnection, instructions="", **kwargs):
    """A started connection and its first wire; always stopped. A later wire is
    in ``conn._connect_factory.conns``."""
    conn = cls(api_key="fake", connect_factory=_FakeConnectFactory(), **kwargs)
    conn._sleep = no_wait
    registry = ToolRegistry()
    for one in tools:
        registry.register(one)
    await conn.start(registry, instructions)
    try:
        yield conn, conn._connect_factory.conns[0]
    finally:
        await conn.stop()


async def _begin_response(conn, wire):
    turn = conn._active_turn
    await turn.end_input()
    await wait_until(lambda: turn._response_id is not None, timeout=2.0)
    wire.sent.clear()


async def _answering(conn, wire):
    """A turn whose response the server has begun."""
    turn = await conn.acquire_turn()
    await _begin_response(conn, wire)
    return turn


def _b64(pcm: bytes) -> str:
    return base64.b64encode(pcm).decode("ascii")


def _audio(pcm: bytes, **fields) -> dict:
    return {"type": "response.output_audio.delta", "delta": _b64(pcm), **fields}


def _done(*calls: tuple[str, str, str], **response) -> dict:
    """``response.done``, with one item for each ``(call_id, tool, arguments)``, or with the spoken answer."""
    return {"type": "response.done", "response": {**response, "output": [
        {"type": "function_call", "call_id": call_id, "name": name, "arguments": arguments}
        for call_id, name, arguments in calls] or [{"type": "message", "role": "assistant"}]}}


def _tool_outputs(wire) -> dict[str, object]:
    return {event["item"]["call_id"]: json.loads(event["item"]["output"]) for event in wire.sent
            if event.get("item", {}).get("type") == "function_call_output"}


def _types(events: list[dict]) -> list[str]:
    return [event["type"] for event in events]


# ---------------------------------------------------------------------------
# Pure helpers.
# ---------------------------------------------------------------------------


def test_mic_upsample_keeps_a_6_khz_tone_and_adds_no_image():
    """An image of the 6 kHz consonant band would land at 10 kHz."""
    n = 16_000
    tone = np.rint(8_000 * np.sin(2 * np.pi * 6_000 * np.arange(n) / 16_000)).astype(np.int16)
    resampler = StreamResampler(3, 2)
    out = b"".join(
        upsample_16k_to_24k(tone[start:start + 1280].tobytes(), resampler) for start in range(0, n, 1280))
    # One second of audio, so each FFT bin is 1 Hz.
    levels = np.abs(np.fft.rfft(np.frombuffer(out, dtype=np.int16) * np.hanning(24_000)))
    assert abs(20 * np.log10(levels[6_000] / (8_000 * 24_000 / 4))) < 0.5
    assert 20 * np.log10(levels[10_000] / levels[6_000]) < -40


@pytest.mark.parametrize("value", ["potato", "off"])
def test_invalid_noise_reduction_rejected_at_construction(value):
    with pytest.raises(RuntimeError):
        OpenAIRealtimeConnection(api_key="fake", noise_reduction=value)


@both_providers
def test_invalid_tool_arguments_report_redacted_provider(caplog, conn_cls):
    conn = conn_cls(api_key=SECRET)
    assert conn._extract_function_calls(_done(("call", SECRET, "{"))["response"]) == [
        ToolCall(id="call", name=SECRET, args={})]
    fields = event_fields(caplog, "provider.tool_arguments_invalid")
    assert fields["provider"] == conn.PROVIDER_NAME
    assert SECRET not in fields["tool"]
    assert event_records(caplog, "provider.tool_arguments_invalid")[0].levelno == logging.WARNING


# ---------------------------------------------------------------------------
# The key of the connection stays out of every record (ADR-0243).
# ---------------------------------------------------------------------------


def test_a_connection_hands_its_own_key_to_the_redaction():
    """No prefix pattern of ``redact_secrets`` knows this shape."""
    assert OpenAIRealtimeConnection(api_key=SECRET)._secret_literals() == (SECRET,)
    assert OpenAIRealtimeConnection(api_key="")._secret_literals() == ()


@pytest.mark.parametrize(("phase", "close", "level"), [
    ("transport", "_close_cm_with_timeout", logging.WARNING), ("session", "_close_with_timeout", logging.DEBUG)])
async def test_a_close_that_fails_is_reported_without_the_key(caplog, phase, close, level):
    class Broken:
        async def close(self, *_exc):
            raise RuntimeError(f"close rejected: OPENAI_API_KEY={SECRET}")

        __aexit__ = close

    caplog.set_level(logging.DEBUG)
    await getattr(OpenAIRealtimeConnection(api_key=SECRET), close)(Broken())
    (record,) = event_records(caplog, "provider.close_failed")
    fields = event_fields(caplog, "provider.close_failed")
    assert (record.name, record.levelno) == ("jasper.voice.openai_session", level)
    assert (fields["provider"], fields["phase"]) == ("openai", phase)
    assert fields["detail"]
    assert not leaked_lines(caplog, SECRET)


@both_providers
@pytest.mark.parametrize("operation,event,level", [
    ("audio", "provider.send_failed", logging.WARNING),
    ("text_context", "provider.send_failed", logging.WARNING),
    ("end_input", "provider.send_failed", logging.WARNING),
    ("decode", "provider.audio_decode_failed", logging.WARNING),
    ("tool", "provider.tool_result_send_failed", logging.WARNING),
    ("truncate", "barge.truncate_failed", logging.WARNING),
    ("cancel", "provider.cancel_ignored", logging.DEBUG),
    ("release", "provider.release_failed", logging.WARNING),
])
async def test_adapter_failures_report_redacted_provider_details(
    caplog, monkeypatch, conn_cls, operation, event, level,
):
    conn = conn_cls(api_key=SECRET)
    wire = _FakeConn()
    conn._session = wire
    conn._state = ConnectionState.CONNECTED
    conn._connected_event.set()
    turn = OpenAIRealtimeTurn(conn, started_at=asyncio.get_running_loop().time())
    conn._active_turn = turn

    def fail(*args, **kwargs):
        raise RuntimeError(f'rejected: {{"key":"{SECRET}"}}')

    async def send_failed(*args, **kwargs):
        fail()

    monkeypatch.setattr(wire, "send", send_failed)
    caplog.set_level(logging.DEBUG)
    if operation == "audio":
        await turn.send_audio(FRAME)
    elif operation == "text_context":
        await turn.send_text_context("context")
    elif operation == "end_input":
        await turn.end_input()
    elif operation == "decode":
        monkeypatch.setattr(base64, "b64decode", fail)
        await turn._on_audio_delta("invalid")
    elif operation == "tool":
        assert not await turn._send_tool_result(ToolCall(id="call", name=SECRET, args={}), {})
        assert SECRET not in event_fields(caplog, event)["tool"]
    elif operation == "truncate":
        turn._received_ms_by_item["item"] = 1000
        await turn.truncate_assistant_audio("item", 1000)
    elif operation == "cancel":
        await conn._cancel_response(turn)
    elif operation == "release":
        await turn.release()
    fields = event_fields(caplog, event)
    if operation in {"audio", "text_context", "end_input"}:
        assert fields["outcome"] == "turn_lost"
        assert fields["operation"] == operation
        assert turn.turn_lost()
        assert turn._audio_q.get_nowait() is None
        assert turn._audio_q.empty()
    if operation != "truncate":
        assert fields["provider"] == conn.PROVIDER_NAME
        assert fields["exc_type"] == "RuntimeError"
    assert fields["detail"]
    assert event_records(caplog, event)[0].levelno == level
    assert not leaked_lines(caplog, SECRET)
    assert all(record.exc_info is None for record in caplog.records)


# ---------------------------------------------------------------------------
# Setup.
# ---------------------------------------------------------------------------


def _session_payload(model="gpt-realtime-2", voice="marin", *, input_audio=None, **fields) -> dict:
    # The voice belongs inside ``audio.output``: at the top level the server
    # refuses the whole update, and the model then answers without any tool.
    pcm = {"type": "audio/pcm", "rate": 24000}
    return {
        "type": "realtime", "model": model, "output_modalities": ["audio"], "instructions": "system words",
        "audio": {
            # ``None`` is manual VAD: with the server's own, our silence detector does nothing.
            "input": {"format": pcm, "turn_detection": None,
                      "transcription": {"model": "gpt-4o-mini-transcribe", "language": "en"}, **(input_audio or {})},
            "output": {"voice": voice, "format": pcm}},
        "tool_choice": "auto",
        # The server prunes old items by itself and keeps the prompt cache.
        "truncation": "auto", **fields}


_REASONING = {"reasoning": {"effort": "low"}}


@pytest.mark.parametrize(("cls", "options", "tools", "payload"), [
    (OpenAIRealtimeConnection, {}, ["openai_only", "universal"], _session_payload(**_REASONING)),
    # A chip-AEC stream sends no field: it opts out of the denoising of OpenAI.
    (OpenAIRealtimeConnection, {"noise_reduction": "near"}, ["openai_only", "universal"],
     _session_payload(input_audio={"noise_reduction": {"type": "near_field"}}, **_REASONING)),
    (OpenAIRealtimeConnection, {"noise_reduction": "far"}, ["openai_only", "universal"],
     _session_payload(input_audio={"noise_reduction": {"type": "far_field"}}, **_REASONING)),
    (OpenAIRealtimeConnection, {"voice": "cedar", "reasoning_effort": "high"}, ["openai_only", "universal"],
     _session_payload(voice="cedar", reasoning={"effort": "high"})),
    # Only a reasoning model takes the field.
    *((OpenAIRealtimeConnection, {"model": model}, ["openai_only", "universal"], _session_payload(model, **reasoning))
      for model, reasoning in (("gpt-realtime-2-2026-05-07", _REASONING), ("gpt-realtime-2.1", _REASONING),
                               ("gpt-realtime-mini", {}), ("gpt-realtime-2025-08-28", {}))),
    # xAI has a shape of its own.
    (GrokRealtimeConnection, {}, ["grok_only", "universal"], {
        "instructions": "system words", "voice": "eve", "turn_detection": {"type": None},
        "audio": {"input": {"format": {"type": "audio/pcm", "rate": 24000}},
                  "output": {"format": {"type": "audio/pcm", "rate": 24000}}}}),
])
async def test_the_first_event_is_the_whole_session_config(cls, options, tools, payload):
    """With the tools that its provider may see, in the flat shape of the Realtime API."""
    @tool(providers={"gemini"})
    def gemini_only() -> dict:
        """Gemini."""

    @tool(providers={"grok"})
    def grok_only() -> dict:
        """Grok."""

    @tool(providers={"openai"})
    def openai_only() -> dict:
        """OpenAI."""

    @tool()
    def universal() -> dict:
        """All."""

    words = {"grok_only": "Grok.", "openai_only": "OpenAI.", "universal": "All."}
    async with _open(
        gemini_only, grok_only, openai_only, universal, cls=cls, instructions="system words", **options,
    ) as (conn, wire):
        [update] = wire.sent
        assert update.pop("type") == "session.update"
        assert sorted(update["session"].pop("tools"), key=lambda one: one["name"]) == [
            {"type": "function", "name": name, "description": words[name],
             "parameters": {"type": "object", "properties": {}}} for name in tools]
        assert update == {"session": payload}
        assert conn._connect_factory.models == [payload.get("model", "grok-voice-think-fast-1.0")]
    if cls is GrokRealtimeConnection:
        assert (conn.PROVIDER_NAME, conn._base_url) == ("grok", GROK_WEBSOCKET_BASE_URL)


async def test_a_setup_that_cannot_be_sent_reports_once_without_the_key(caplog):
    class Refusing(_FakeConn):
        async def send(self, event: dict) -> None:
            raise RuntimeError(f'rejected: {{"key":"{SECRET}"}}')

    conn = OpenAIRealtimeConnection(api_key=SECRET, connect_factory=lambda **_: _FakeAsyncCM(Refusing()))
    with pytest.raises(RuntimeError):
        await conn._open_session_attempt()
    assert len([record for record in caplog.records if record.levelno == logging.WARNING]) == 1
    assert event_fields(caplog, "provider.setup_failed")["provider"] == conn.PROVIDER_NAME
    assert not leaked_lines(caplog, SECRET)


@both_providers
@pytest.mark.parametrize("outcome", ["accepted", "rejected", "closed", "timeout"])
async def test_setup_acknowledgement_controls_readiness(conn_cls, outcome, monkeypatch, caplog):
    class DelayedSetup(_FakeConn):
        async def send(self, event):
            self.sent.append(event)

    wire = DelayedSetup()
    conn = conn_cls(api_key=SECRET, connect_factory=lambda **_: _FakeAsyncCM(wire))
    conn._registry = ToolRegistry()
    monkeypatch.setattr(openai_session, "SESSION_SETUP_TIMEOUT_SEC", 0.1)
    opening = asyncio.create_task(conn._open_session())
    await wait_until(lambda: bool(wire.sent), timeout=2.0)
    assert not conn._connected_event.is_set()
    assert conn.is_paused()
    wire.feed({"type": "session.created"})
    await asyncio.sleep(0)
    assert not opening.done()
    try:
        if outcome == "accepted":
            wire.feed({"type": "session.updated", "session": wire.sent[0]["session"]})
            await opening
            assert not conn.is_paused()
            await (await conn.acquire_turn()).release()
        else:
            if outcome == "rejected":
                wire.feed({"type": "error", "error": {
                    "type": "invalid_request_error", "code": "invalid_parameter",
                    "message": f"rejected {SECRET}",
                }})
            elif outcome == "closed":
                wire.feed_iter_stop()
            with pytest.raises((ValueError, ConnectionError, TimeoutError)):
                await opening
            assert conn.is_paused()
            assert conn.last_failure_detail()
            assert SECRET not in conn.last_failure_detail()
            assert not leaked_lines(caplog, SECRET)
            assert wire.closed
    finally:
        await conn.stop()


@pytest.mark.parametrize("error_type, code, transient, message", [
    ("invalid_request_error", "invalid_parameter", False, f"setup rejected {SECRET}"),
    ("server_error", "server_error", True, f"setup rejected {SECRET}"),
    ("rate_limit_error", "rate_limit_exceeded", True, f"setup rejected {SECRET}"),
    ("invalid_request_error", "rate_limit_exceeded", True, f"setup rejected {SECRET}"),
    ("invalid_request_error", "invalid_parameter", False, None),
])
@pytest.mark.parametrize("phase", ["setup", "steady"])
async def test_typed_setup_error_preserves_retry_and_cue(error_type, code, transient, message, phase, caplog):
    assert openai_error_is_terminal(code=code, error_type=error_type) is not transient
    error = {
        "type": "error", "event_id": "setup_error",
        "error": {"type": error_type, "code": code, "message": message},
    }
    if message is not None:
        error = RealtimeErrorEvent.model_validate(error)

    class RejectedSetup(_FakeConn):
        async def send(self, event):
            if phase == "setup":
                self._inbox.put_nowait(error)
            else:
                await super().send(event)

    conn = OpenAIRealtimeConnection(
        api_key=SECRET, connect_factory=lambda **_: _FakeAsyncCM(RejectedSetup()),
    )
    if phase == "steady":
        await conn._open_session()
        turn = await conn.acquire_turn()
        await conn._dispatch_event("error", error)
        assert not turn.turn_lost()
        assert conn._state is ConnectionState.IN_TURN
    else:
        with pytest.raises((ValueError, RuntimeError)) as failure:
            await conn._open_session()
    fields = event_fields(caplog, "provider.server_error")
    assert (fields["provider"], fields["code"], fields["error_type"]) == (conn.PROVIDER_NAME, code, error_type)
    assert SECRET not in fields["message"]
    assert event_records(caplog, "provider.server_error")[0].levelno == logging.WARNING
    if phase == "steady":
        assert conn.last_failure_detail() is None
        await turn.release()
        await conn.stop()
        return
    if message is None:
        assert code in conn.last_failure_detail()
        assert error_type in conn.last_failure_detail()
        assert fields["message"] == ""
    else:
        assert conn.last_failure_detail() == fields["message"]
    assert is_transient(failure.value) is transient
    assert conn.wake_cue() == (CANT_CONNECT_CUE_SLUG if transient else NEEDS_ATTENTION_CUE_SLUG)
    assert conn.is_paused()
    assert SECRET not in str(failure.value)
    stop_after(conn, 1)
    await run_reconnect_with_backoff(conn)
    assert len(event_records(caplog, "provider.reconnect_attempt_failed")) == 1
    assert not leaked_lines(caplog, SECRET)
    assert SECRET not in conn.last_failure_detail()
    await conn.stop()


async def test_first_connect_records_the_provider_reason():
    """websockets renders a refused handshake as a bare "HTTP 403"; what the
    household can act on is in the body."""
    class Rejected(Exception):
        response = type("Response", (), {
            "status_code": 403, "body": b'{"error":"Your team has used all available credits."}'})

    factory = _FakeConnectFactory()
    factory.next_exceptions = [Rejected("server rejected WebSocket connection: HTTP 403")]
    conn = OpenAIRealtimeConnection(api_key="fake", connect_factory=factory, sleep=no_wait)
    await conn.start(ToolRegistry(), "")
    # Before any await: the supervisor has not reconnected yet.
    detail = conn.last_failure_detail()
    await conn.stop()
    assert "used all available credits" in (detail or "")


# ---------------------------------------------------------------------------
# What a turn sends.
# ---------------------------------------------------------------------------


async def test_a_turn_sends_its_audio_then_its_context_then_one_end():
    """``response.create`` before the commit is a no-op on an empty buffer."""
    async with _open() as (conn, wire):
        turn = await conn.acquire_turn()
        wire.sent.clear()
        await turn.send_audio(FRAME)
        [append] = wire.sent
        assert append == {"type": "input_audio_buffer.append", "audio": append["audio"]}
        assert base64.b64decode(append["audio"]) == upsample_16k_to_24k(FRAME, StreamResampler(3, 2))
        # In bytes of the microphone, for the silent-failure check of the daemon.
        assert turn.bytes_sent() == len(FRAME)
        await turn.send_text_context("Answer yes or no.")
        await turn.end_input()
        # The buffer is closed.
        await turn.end_input()
        await turn.send_audio(FRAME)
        assert wire.sent[1:] == [
            {"type": "conversation.item.create", "item": {"type": "message", "role": "user", "content": [
                {"type": "input_text", "text": "Answer yes or no."}]}},
            {"type": "input_audio_buffer.commit"}, {"type": "response.create"}]


@pytest.mark.parametrize("ending", ["release", "cancel"])
@pytest.mark.parametrize(("input_ended", "server_complete", "cancels"), [
    (False, False, False), (True, False, True), (True, True, False)])
async def test_only_a_response_that_runs_is_cancelled(ending, input_ended, server_complete, cancels):
    """The server answers any other cancel with an error."""
    async with _open() as (conn, wire):
        turn = await conn.acquire_turn()
        await turn.send_audio(FRAME)
        if input_ended:
            await turn.end_input()
        if server_complete:
            wire.feed(_done())
            await wait_until(turn.server_turn_complete, timeout=2.0)
        await (turn.release() if ending == "release" else turn.cancel_response("barge_in"))
        assert ("response.cancel" in _types(wire.sent)) is cancels


@pytest.mark.parametrize("item, played, complete, expected", [
    ("owned", 4321, False, 4321),
    ("owned", 3200, True, 3200),
    ("owned", 0, False, 0),
    ("owned", 9000, False, 5000),
    ("foreign", 1000, False, None),
    (None, 1500, False, None),
    ("owned", -1, False, None),
    ("owned", "12", False, None),
])
async def test_truncate_requires_owned_item_and_explicit_boundary(item, played, complete, expected):
    async with _open() as (conn, wire):
        turn = await conn.acquire_turn()
        turn._received_ms_by_item["owned"] = 5000
        turn._server_turn_complete = complete
        wire.sent.clear()
        await turn.truncate_assistant_audio(item, played)
        assert wire.sent == ([] if expected is None else [{
            "type": "conversation.item.truncate", "item_id": "owned", "content_index": 0, "audio_end_ms": expected}])


# ---------------------------------------------------------------------------
# What a turn hears.
# ---------------------------------------------------------------------------


async def test_the_audio_of_an_answer_ends_with_the_answer():
    """``response.done`` puts an end behind the chunks, so a consumer plays every
    one of them and then stops. A timer could stop it in the middle."""
    async with _open() as (conn, wire):
        turn = await _answering(conn, wire)
        wire.feed({"type": "response.output_item.added", "item": {"type": "message", "id": "msg_abc123"}})
        for payload in (b"chunk_a", b"chunk_b", b"chunk_c"):
            wire.feed(_audio(payload))
        wire.feed(_done(usage={"input_tokens": 12, "output_tokens": 34}))
        await wait_until(turn.server_turn_complete, timeout=2.0)
        # The end is work too: the idle watchdog waits for it.
        assert turn.audio_chunks_pending() == 4
        assert [(chunk.pcm, chunk.provider_item_id) async for chunk in turn.audio_out_chunks()] == [
            (b"chunk_a", "msg_abc123"), (b"chunk_b", "msg_abc123"), (b"chunk_c", "msg_abc123")]
        assert turn.audio_chunks_pending() == 0
        assert (turn.usage().input_tokens, turn.usage().output_tokens) == (12, 34)


async def test_turn_release_reports_transcript_sizes_and_never_the_text(caplog):
    """The flight recorder dumps old records into the journal around a failure,
    and what the household said must not land there."""
    caplog.set_level(logging.INFO, logger="jasper.voice.openai_session")
    async with _open() as (conn, wire):
        turn = await _answering(conn, wire)
        wire.feed({"type": "conversation.item.input_audio_transcription.completed",
                   "transcript": "turn on the kitchen lights"})
        for delta in ("Transport ", "error."):
            wire.feed({"type": "response.output_audio_transcript.delta", "delta": delta})
        wire.feed(_done(usage={"input_tokens": 1, "output_tokens": 2}))
        await wait_until(turn.server_turn_complete, timeout=2.0)
        assert (turn.user_transcript(), turn.assistant_transcript()) == ("turn on the kitchen lights", "Transport error.")
        await turn.release()
        fields = event_fields(caplog, "provider.turn_ended")
        assert (fields["provider"], fields["user_chars"], fields["assistant_chars"]) == ("openai", "26", "16")
        assert (fields["input_tokens"], fields["output_tokens"]) == ("1", "2")
        assert not leaked_lines(caplog, "turn on the kitchen lights")
        assert not leaked_lines(caplog, "Transport error.")


@pytest.mark.parametrize(("completions", "expected"), [
    (["Where's the next?", "Where's the next bus?", "Where's the next bus?"], "Where's the next bus?"),
    (["turn on the lights", "set them to fifty percent"], "turn on the lights set them to fifty percent"),
])
async def test_user_transcript_joins_distinct_completions_only(completions, expected):
    async with _open() as (conn, wire):
        turn = await _answering(conn, wire)
        for transcript in completions:
            wire.feed({"type": "conversation.item.input_audio_transcription.completed", "transcript": transcript})
        wire.feed(_done())
        await wait_until(turn.server_turn_complete, timeout=2.0)
        assert turn.user_transcript() == expected


# ---------------------------------------------------------------------------
# Tools.
# ---------------------------------------------------------------------------


@tool()
def get_weather(location: str = "Brooklyn") -> dict:
    """."""
    return {"location": location, "temperature": 62}


@tool()
def broken_tool() -> dict:
    """Its result is no JSON."""
    return {"bad": object()}


@pytest.mark.parametrize(("calls", "answers"), [
    ([("call_a", "get_weather", '{"location": "Queens"}')], {"call_a": {"location": "Queens", "temperature": 62}}),
    ([("call_a", "get_weather", "{}"), ("call_b", "get_weather", '{"location": "Queens"}')],
     {"call_a": {"location": "Brooklyn", "temperature": 62}, "call_b": {"location": "Queens", "temperature": 62}}),
    # A name that the model invented, or a result that cannot be sent, still gets
    # an answer: without one the model waits for ever.
    ([("call_a", "no_such_tool", "{}")], {"call_a": "error"}),
    ([("call_a", "broken_tool", "{}")], {"call_a": "error"}),
])
async def test_a_tool_round_answers_every_call_and_then_asks_once(caplog, calls, answers):
    """Not at ``function_call_arguments.done``: the first response still runs
    then, and OpenAI refuses a second one. The round does not end the turn: its
    answer is a response of its own, and both are charged."""
    async with _open(get_weather, broken_tool) as (conn, wire):
        turn = await _answering(conn, wire)
        wire.feed(_done(*calls, usage={
            "input_tokens": 100, "output_tokens": 8,
            "input_token_details": {"audio_tokens": 60, "text_tokens": 40, "cached_tokens": 10},
            "output_token_details": {"audio_tokens": 6, "text_tokens": 2}}))
        await wait_until(lambda: "response.create" in _types(wire.sent), timeout=2.0)
        assert _types(wire.sent) == ["conversation.item.create"] * len(calls) + ["response.create"]
        sent = _tool_outputs(wire)
        assert {call: "error" if "error" in sent[call] else sent[call] for call in sent} == answers
        assert turn.server_turn_complete() is False

        wire.feed(_audio(b"answer"))
        wire.feed(_done(usage={
            "input_tokens": 50, "output_tokens": 200,
            "input_token_details": {"audio_tokens": 30, "text_tokens": 20, "cached_tokens": 5},
            "output_token_details": {"audio_tokens": 190, "text_tokens": 10}}))
        await wait_until(turn.server_turn_complete, timeout=2.0)
        assert [chunk.pcm async for chunk in turn.audio_out_chunks()] == [b"answer"]
        assert turn.usage().breakdown == {
            "input_tokens": 150, "output_tokens": 208,
            "input_token_details": {"audio_tokens": 90, "text_tokens": 60, "cached_tokens": 15},
            "output_token_details": {"audio_tokens": 196, "text_tokens": 12}}
        assert (turn.usage().input_tokens, turn.usage().output_tokens) == (150, 208)
        assert conn._connect_factory.conns == [wire] and not wire.closed
    if calls[0][1] == "broken_tool":
        fields = event_fields(caplog, "provider.tool_result_unserializable")
        assert (fields["provider"], fields["tool"], fields["exc_type"]) == ("openai", "broken_tool", "TypeError")
        (record,) = event_records(caplog, "provider.tool_result_unserializable")
        assert (record.name, record.levelno) == ("jasper.voice.openai_session", logging.WARNING)


async def test_each_step_of_a_tool_round_moves_the_idle_anchor():
    """No audio comes while the tools run, so without this the idle watchdog
    ends the turn before its answer. Called directly: the receive loop moves the
    anchor for each event by itself."""
    second_may_return = asyncio.Event()

    @tool()
    async def get_volume() -> dict:
        """."""
        await second_may_return.wait()
        return {"percent": 50}

    async with _open(get_weather, get_volume) as (conn, wire):
        turn = await _answering(conn, wire)
        anchors = [turn.last_activity_at()]
        await asyncio.sleep(0.05)
        try:
            await conn._handle_response_done(
                _done(("call_1", "get_weather", "{}"), ("call_2", "get_volume", "{}"),
                      id="resp_1", status="completed")["response"], turn)
            anchors.append(turn.last_activity_at())
            await wait_until(lambda: "call_1" in _tool_outputs(wire), timeout=2.0)
            # The slow second call must not starve the watchdog.
            anchors.append(turn.last_activity_at())
        finally:
            second_may_return.set()
        await wait_until(lambda: "response.create" in _types(wire.sent), timeout=2.0)
        assert anchors[0] < anchors[1] < anchors[2]


# ---------------------------------------------------------------------------
# Reconnects that nobody asked for.
# ---------------------------------------------------------------------------


async def test_clean_iteration_exit_triggers_reconnect(caplog):
    """At its 60-minute cap OpenAI closes with 1001, and ``websockets`` then ends
    the loop without raising. Each later wake would fail in silence."""
    async with _open() as (conn, wire):
        wire.feed_iter_stop()
        await wait_until(lambda: len(conn._connect_factory.conns) == 2, timeout=3.0)
        assert event_fields(caplog, "provider.session_closed") == {"provider": "openai", "reason": "clean_close"}
        assert event_records(caplog, "provider.session_closed")[0].levelno == logging.WARNING
        await wait_until(lambda: conn._state is ConnectionState.CONNECTED, timeout=3.0)
        await (await conn.acquire_turn()).release()


async def test_proactive_watchdog_fires_before_cap_when_idle():
    """An hour less five minutes on a speaker, and 50 ms here."""
    async with _open(session_max_sec=0.10, proactive_buffer_sec=0.05) as (conn, _wire):
        await wait_until(lambda: len(conn._connect_factory.conns) >= 2, timeout=2.0)


@pytest.mark.parametrize(("session_max_sec", "proactive_buffer_sec"), [
    (3600.0, 0.0),
    # A buffer past the cap would fire at once on every reconnect.
    (300.0, 500.0),
])
async def test_proactive_watchdog_disabled(session_max_sec, proactive_buffer_sec):
    async with _open(session_max_sec=session_max_sec, proactive_buffer_sec=proactive_buffer_sec) as (conn, _wire):
        assert conn._proactive_watchdog_task is None


async def test_grok_text_events_are_the_text_of_the_answer():
    """xAI documents its own names for them."""
    async with _open(cls=GrokRealtimeConnection) as (conn, wire):
        turn = await _answering(conn, wire)
        for delta in ("Hel", "lo"):
            wire.feed({"type": "response.text.delta", "delta": delta})
        await wait_until(lambda: turn.assistant_transcript() == "Hello", timeout=2.0)
        wire.feed({"type": "response.text.done", "text": "Hello."})
        await wait_until(lambda: turn.assistant_transcript() == "Hello.", timeout=2.0)


# ---------------------------------------------------------------------------
# Turn boundaries.
# ---------------------------------------------------------------------------


@both_providers
async def test_stale_response_and_input_events_cannot_reach_a_new_turn(conn_cls):
    calls = []

    @tool()
    def action() -> dict:
        """Run an action."""
        calls.append(True)
        return {}

    async with _open(action, cls=conn_cls) as (conn, wire):
        old = await _answering(conn, wire)
        done = _done(id="resp_1", status="completed")
        await conn._dispatch_event(done["type"], done)
        await old.release()
        # Between two turns an event has no owner.
        await conn._dispatch_event("response.output_audio.delta", _audio(b"late", response_id="resp_1", item_id="msg_1"))
        fresh = await _answering(conn, wire)
        for event in (
            _audio(b"old", response_id="resp_1", item_id="msg_1"),
            _audio(b"wrong item", response_id="resp_2", item_id="msg_1"),
            {"type": "conversation.item.input_audio_transcription.completed", "item_id": "user_1", "transcript": "old"},
            done,
            _done(("old_call", "action", "{}"), id="resp_1", status="completed"),
        ):
            await conn._dispatch_event(event["type"], event)
        assert fresh.chunks_received() == 0
        assert not fresh.server_turn_complete()
        assert not fresh.turn_lost()
        assert fresh.capture() is None
        assert calls == []
        assert wire.sent == []
        await old.cancel_response("late")
        await old.truncate_assistant_audio("msg_1", 20)
        assert wire.sent == []
        await conn._dispatch_event("response.output_audio.delta", _audio(b"fresh", response_id="resp_2", item_id="msg_2"))
        assert (await anext(fresh.audio_out_chunks())).pcm == b"fresh"


@both_providers
@pytest.mark.parametrize("status", ["completed", "failed", "cancelled", "incomplete", "in_progress"])
@pytest.mark.parametrize("with_tools", [False, True])
async def test_response_status_controls_completion_and_tool_execution(conn_cls, status, with_tools):
    calls = []

    @tool()
    def action() -> dict:
        """Run an action."""
        calls.append(True)
        return {}

    async with _open(action, cls=conn_cls) as (conn, wire):
        turn = await _answering(conn, wire)
        event = _done(*[("call_1", "action", "{}")] * with_tools, id="resp_1", status=status,
                      usage={"input_tokens": 2, "output_tokens": 3})
        await conn._dispatch_event("response.done", event)
        await conn._dispatch_event("response.done", event)
        if status == "completed" and with_tools:
            await wait_until(lambda: "response.create" in _types(wire.sent), timeout=2.0)
        assert calls == ([True] if status == "completed" and with_tools else [])
        assert turn.server_turn_complete() is (status == "completed" and not with_tools)
        assert turn.turn_lost() is (status in ("failed", "cancelled", "incomplete"))
        assert turn.usage().input_tokens == (0 if status == "in_progress" else 2)
        assert _types(wire.sent).count("response.create") == len(calls)


async def test_requested_cancellation_is_terminal_without_a_failure():
    async with _open() as (conn, wire):
        turn = await _answering(conn, wire)
        await turn.cancel_response("barge_in")
        await turn.cancel_response("again")
        await conn._dispatch_event("response.done", {"response": {"id": "resp_1", "status": "cancelled"}})
        assert turn.server_turn_complete()
        assert not turn.turn_lost()
        assert _types(wire.sent) == ["response.cancel"]


@both_providers
@pytest.mark.parametrize("boundary", ["release", "disconnect", "close", "cancel"])
async def test_pending_tool_cannot_block_or_cross_a_turn_boundary(conn_cls, boundary):
    factory = _FakeConnectFactory()
    conn = conn_cls(api_key="fake", connect_factory=factory)
    conn._sleep = no_wait
    registry = ToolRegistry()
    entered, resume = asyncio.Event(), asyncio.Event()
    calls = []

    @tool()
    async def action() -> dict:
        """Run an action."""
        calls.append(True)
        entered.set()
        try:
            await resume.wait()
        except asyncio.CancelledError:
            await resume.wait()
        return {"ok": True}

    registry.register(action)
    await conn.start(registry, "")

    async def tools_end():
        resume.set()
        await wait_until(lambda: not conn._tool_tasks and registry._execution_task is None, timeout=DEFAULT_SIGNAL_TIMEOUT_S)

    try:
        wire = factory.conns[0]
        old = await _answering(conn, wire)
        done = _done(("call_0", "action", "{}"), ("call_1", "action", "{}"), id="resp_1", status="completed")
        wire._inbox.put_nowait(ResponseDoneEvent.model_validate({**done, "event_id": "done_1"}))
        await wait_signalled(entered, "tool executor entered")
        if boundary == "disconnect":
            wire.feed_error(ConnectionError("disconnected"))
            await wait_until(lambda: old.turn_lost(), timeout=DEFAULT_SIGNAL_TIMEOUT_S)
        elif boundary == "close":
            await asyncio.wait_for(conn.stop(), DEFAULT_SIGNAL_TIMEOUT_S)
            assert old.turn_lost()
            await tools_end()
            assert calls == [True]
            assert not _tool_outputs(wire)
            return
        elif boundary == "cancel":
            await asyncio.wait_for(old.cancel_response("barge_in"), DEFAULT_SIGNAL_TIMEOUT_S)
            await old.cancel_response("again")
            assert old.server_turn_complete()
        await asyncio.wait_for(old.release(), DEFAULT_SIGNAL_TIMEOUT_S)
        fresh = await conn.acquire_turn()
        fresh_wire = factory.conns[-1]
        assert fresh_wire is not wire
        baseline = list(fresh_wire.sent)
        await tools_end()
        assert calls == [True]
        assert fresh_wire.sent == baseline
        assert not _tool_outputs(wire)
        assert "response.create" not in _types(wire.sent)
        assert not fresh.server_turn_complete()
    finally:
        resume.set()
        await conn.stop()
        await tools_end()


@pytest.mark.parametrize("blocked_event", ["input_audio_buffer.append", "input_audio_buffer.commit"])
async def test_release_fences_a_send_already_waiting_or_writing(blocked_event):
    async with _open() as (conn, wire):
        old = await conn.acquire_turn()
        entered, resume = asyncio.Event(), asyncio.Event()
        original_send = wire.send

        async def send(event):
            if event["type"] == blocked_event:
                entered.set()
                await resume.wait()
            await original_send(event)

        wire.send = send
        sending = asyncio.create_task(old.send_audio(b"\x01\x00" * 1280) if blocked_event.endswith("append") else old.end_input())
        await asyncio.wait_for(entered.wait(), 1)
        release = asyncio.create_task(old.release())
        await asyncio.sleep(0)
        resume.set()
        await asyncio.gather(sending, release)
        assert "response.create" not in _types(wire.sent)
        assert wire.sent[-1]["type"] == "input_audio_buffer.clear"
        fresh = await conn.acquire_turn()
        fresh_wire = conn._connect_factory.conns[-1]
        baseline = len(fresh_wire.sent)
        await conn._send_lock.acquire()
        late = asyncio.create_task(old.send_text_context("old"))
        await asyncio.sleep(0)
        conn._send_lock.release()
        await late
        await fresh.send_audio(b"\x02\x00" * 1280)
        assert _types(fresh_wire.sent[baseline:]) == ["input_audio_buffer.append"]


async def test_sdk_events_keep_audio_item_identity():
    async with _open() as (conn, wire):
        turn = await _answering(conn, wire)
        for item_id in ("first", "second"):
            event = ResponseOutputItemAddedEvent.model_validate({
                "type": "response.output_item.added", "event_id": item_id,
                "response_id": "resp_1", "output_index": 0,
                "item": {"id": item_id, "type": "message", "role": "assistant", "content": []},
            })
            await conn._dispatch_event(event.type, event)
        audio = ResponseAudioDeltaEvent.model_validate({
            "type": "response.output_audio.delta", "event_id": "audio",
            "response_id": "resp_1", "item_id": "first", "output_index": 0,
            "content_index": 0, "delta": _b64(b"\0" * 4800),
        })
        await conn._dispatch_event(audio.type, audio)
        chunk = await anext(turn.audio_out_chunks())
        assert chunk.provider_item_id == "first"
        assert chunk.pcm == b"\0" * 4800
        await turn.truncate_assistant_audio(chunk.provider_item_id, 50)
        assert wire.sent[-1] == {
            "type": "conversation.item.truncate", "item_id": "first", "content_index": 0, "audio_end_ms": 50,
        }


async def test_aborted_input_is_cleared_before_the_fresh_command():
    async with _open() as (conn, wire):
        buffered = bytearray()
        committed = []
        original_send = wire.send

        async def send(event):
            if event["type"] == "input_audio_buffer.append":
                buffered.extend(base64.b64decode(event["audio"]))
            elif event["type"] == "input_audio_buffer.clear":
                buffered.clear()
            elif event["type"] == "input_audio_buffer.commit":
                committed.append(bytes(buffered))
                buffered.clear()
            await original_send(event)

        wire.send = send
        old = await conn.acquire_turn()
        await old.send_audio(b"\x01\x00" * 1280)
        assert buffered
        await old.release()
        fresh = await conn.acquire_turn()
        command = b"\x02\x00" * 1280
        await fresh.send_audio(command)
        await fresh.end_input()
        assert conn._connect_factory.conns == [wire]
        assert committed == [upsample_16k_to_24k(command, StreamResampler(3, 2))]


@pytest.mark.parametrize("pending_ack", [False, True])
async def test_reconnect_discards_ownership_and_late_release(pending_ack):
    async with _open() as (conn, old_wire):
        wires, meter = conn._connect_factory.conns, RecordingMeter()
        conn.set_billable_activity_meter(meter)
        old = await conn.acquire_turn()
        if pending_ack:
            async def send_without_ack(event):
                old_wire.sent.append(event)
            old_wire.send = send_without_ack
            await old.end_input()
            await old.release()
        else:
            await _begin_response(conn, old_wire)
            old_wire.feed_error(ConnectionError("lost"))
            await wait_until(lambda: len(wires) == 2 and conn._connected_event.is_set(), timeout=2.0)
        fresh = await conn.acquire_turn()
        assert wires[-1] is not old_wire
        assert meter.marks == ["started", ("ended", None), "started"]
        conn._deferred_reconnect.request()
        await old.release()
        assert conn._state is ConnectionState.IN_TURN
        assert conn._deferred_reconnect.pending
        assert meter.marks == ["started", ("ended", None), "started"]
        assert conn._pending_commit is None
        assert conn._pending_response is None
        for event in (
            {"type": "response.created", "response": {"id": "old_pending"}},
            _audio(b"old", response_id="old_pending", item_id="old"),
            _done(id="old_pending", status="completed"),
        ):
            old_wire.feed(event)
        await asyncio.sleep(0)
        assert not fresh.server_turn_complete()
        assert fresh.chunks_received() == 0
        assert fresh.capture() is None
        assert len(wires) == 2


async def test_release_cleanup_keeps_its_original_socket_during_reconnect():
    async with _open() as (conn, old_wire):
        wires = conn._connect_factory.conns
        old = await _answering(conn, old_wire)
        entered, resume = asyncio.Event(), asyncio.Event()
        original_send = old_wire.send

        async def send(event):
            if event["type"] == "response.cancel":
                entered.set()
                await resume.wait()
            await original_send(event)

        old_wire.send = send
        release = asyncio.create_task(old.release())
        await asyncio.wait_for(entered.wait(), 1)
        await conn._teardown_session()
        opening = asyncio.create_task(conn._open_session())
        await wait_until(lambda: len(wires) == 2, timeout=2.0)
        resume.set()
        await asyncio.gather(release, opening)
        assert _types(wires[-1].sent) == ["session.update"]
        assert not conn.is_paused()
        assert not conn._reconnect_event.is_set()


@both_providers
@pytest.mark.parametrize("ending", ["error", "closed"])
async def test_closing_receive_cannot_request_another_reconnect(conn_cls, ending):
    entered = asyncio.Event()
    wires = []

    class ClosingConnection(_FakeConn):
        async def __anext__(self):
            if self._inbox.empty():
                entered.set()
            try:
                return await super().__anext__()
            except asyncio.CancelledError:
                if ending == "error":
                    raise ConnectionError("socket closed during teardown") from None
                raise StopAsyncIteration from None

    def connect(**kwargs):
        wire = ClosingConnection() if not wires else _FakeConn()
        wires.append(wire)
        return _FakeAsyncCM(wire)

    conn = conn_cls(api_key="fake", connect_factory=connect)
    await conn.start(ToolRegistry(), "")
    try:
        await asyncio.wait_for(entered.wait(), 1)
        request_planned_reopen(conn)
        await wait_until(lambda: conn._connected_event.is_set(), timeout=2.0)
        assert len(wires) == 2
        assert not conn._reconnect_event.is_set()
    finally:
        await conn.stop()


@pytest.mark.parametrize("event, advances", [
    # Progress: the model is working, whatever this dispatcher then does
    # with the event. A slow generation emitting these must not be reaped.
    ({"type": "response.created", "response": {"id": "resp_9"}}, True),
    ({"type": "response.output_item.added", "response_id": "resp_1",
      "item": {"id": "msg_9"}}, True),
    ({"type": "response.content_part.added", "response_id": "resp_1",
      "item_id": "msg_1"}, True),
    ({"type": "conversation.item.input_audio_transcription.completed",
      "item_id": "other", "transcript": "hi"}, True),
    ({"type": "input_audio_buffer.committed", "item_id": "item_9"}, True),
    # Liveness only: the socket is open, the turn is not moving. Counting
    # these would unbound the pre-response phase.
    ({"type": "session.updated", "session": {}}, False),
    ({"type": "rate_limits.updated", "rate_limits": []}, False),
    ({"type": "error", "error": {"message": "transient"}}, False),
    # Client-echoed acks of events we sent (e.g. the barge-in truncate),
    # not evidence the model itself is progressing.
    ({"type": "conversation.item.truncated", "item_id": "item_9"}, False),
])
@both_providers
async def test_only_progress_events_advance_the_idle_anchor(conn_cls, event, advances):
    """#4532: the idle timer before an answer means "this turn does not move",
    and neither "no audio yet" nor "the socket went quiet"."""
    async with _open(cls=conn_cls) as (conn, wire):
        turn = await _answering(conn, wire)
        stale = asyncio.get_event_loop().time() - 100.0
        turn._last_activity_at = stale

        await conn._dispatch_event(event["type"], event)

        assert (turn.last_activity_at() > stale) is advances
        assert turn.chunks_received() == 0
        assert turn.server_turn_complete() is False
