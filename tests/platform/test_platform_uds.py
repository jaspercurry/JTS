# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import asyncio
import contextlib
import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from jasper import mux
from jasper.control import grouping_supervisor
from jasper.platform import uds
from tests._socket_paths import short_socket_path_fixture as _short_sock_path_fixture
from tests.fake_clock_fixtures import FakeClock

_IMPORTED_FIXTURES = (_short_sock_path_fixture,)


def _connection(reply: bytes):
    reader = AsyncMock()
    reader.readline.return_value = reply
    writer = MagicMock()
    writer.drain = AsyncMock()
    writer.wait_closed = AsyncMock()
    return reader, writer


async def test_voice_socket_command_retries_connect_until_socket_appears(
    monkeypatch,
):
    """voice_daemon creates its control socket last during startup."""
    clock = FakeClock()
    monkeypatch.setattr(uds.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(uds.asyncio, "sleep", clock.sleep)

    reader, writer = _connection(b'{"result":"OK"}\n')
    attempts = 0

    async def flaky_connect(_path):
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise FileNotFoundError(_path)
        return reader, writer

    monkeypatch.setattr(uds.asyncio, "open_unix_connection", flaky_connect)

    result = await uds.voice_socket_command("/run/jasper/voice.sock", "START")

    assert result == {"result": "OK"}
    assert attempts == 3
    assert clock.now == pytest.approx(2 * uds._CONNECT_RETRY_INTERVAL_SEC)


async def test_voice_socket_command_gives_up_after_retry_budget(monkeypatch):
    """A socket that never appears (daemon genuinely down, not merely
    restarting) still fails -- but only after the bounded budget, not on
    the first connect."""
    clock = FakeClock()
    monkeypatch.setattr(uds.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(uds.asyncio, "sleep", clock.sleep)

    attempts = 0

    async def always_missing(_path):
        nonlocal attempts
        attempts += 1
        raise FileNotFoundError(_path)

    monkeypatch.setattr(uds.asyncio, "open_unix_connection", always_missing)

    with pytest.raises(FileNotFoundError):
        await uds.voice_socket_command("/run/jasper/voice.sock", "START")

    assert attempts > 1, "gave up on the first attempt instead of retrying"
    assert clock.now >= uds._CONNECT_RETRY_BUDGET_SEC
    # Bounded: doesn't retry forever past the budget.
    assert clock.now < uds._CONNECT_RETRY_BUDGET_SEC + uds._CONNECT_RETRY_INTERVAL_SEC


async def test_a_status_read_of_a_missing_voice_socket_does_not_wait(monkeypatch):
    connect = AsyncMock(side_effect=FileNotFoundError)
    monkeypatch.setattr(uds.asyncio, "open_unix_connection", connect)
    with pytest.raises(FileNotFoundError):
        await uds.voice_socket_command("/run/jasper/voice.sock", "STATUS")
    assert connect.await_count == 1


async def test_voice_socket_command_retries_connection_refused_too(monkeypatch):
    """A stale socket file mid-teardown/startup race refuses the connect
    (ECONNREFUSED) rather than ENOENT -- same transient condition, same
    retry."""
    clock = FakeClock()
    monkeypatch.setattr(uds.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(uds.asyncio, "sleep", clock.sleep)

    reader, writer = _connection(b'{"result":"OK"}\n')
    attempts = 0

    async def flaky_connect(_path):
        nonlocal attempts
        attempts += 1
        if attempts < 2:
            raise ConnectionRefusedError(_path)
        return reader, writer

    monkeypatch.setattr(uds.asyncio, "open_unix_connection", flaky_connect)

    result = await uds.voice_socket_command("/run/jasper/voice.sock", "START")

    assert result == {"result": "OK"}
    assert attempts == 2


# Every daemon client is the same exchange; only the default socket path and
# timeout differ. Parametrized over the wrappers so a divergence in any one of
# them is caught here.
_CLIENTS = {
    "mux": (uds.mux_socket_command, "timeout"),
    "fanin": (uds.fanin_command, "timeout_sec"),
    "voice": (
        lambda cmd, **kw: uds.voice_socket_command("/tmp/voice.sock", cmd, **kw),
        "timeout",
    ),
}


@pytest.mark.parametrize("client", sorted(_CLIENTS))
async def test_daemon_command_is_one_bounded_json_exchange(monkeypatch, client):
    call, timeout_kw = _CLIENTS[client]
    reader, writer = _connection(b'{"active_source":"idle"}\n')
    opener = AsyncMock(return_value=(reader, writer))
    monkeypatch.setattr(uds.asyncio, "open_unix_connection", opener)

    result = await call("STATUS", **{timeout_kw: 0.25})

    assert result == {"active_source": "idle"}
    writer.write.assert_called_once_with(b"STATUS\n")
    writer.drain.assert_awaited_once()
    writer.close.assert_called_once()
    writer.wait_closed.assert_not_awaited()


@pytest.mark.parametrize("client", sorted(_CLIENTS))
async def test_daemon_command_deadline_includes_connect(monkeypatch, client):
    call, timeout_kw = _CLIENTS[client]
    connect_started = asyncio.Event()

    async def stalled_connect(_path):
        connect_started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(uds.asyncio, "open_unix_connection", stalled_connect)

    with pytest.raises(asyncio.TimeoutError):
        await call("STATUS", **{timeout_kw: 0.01})
    assert connect_started.is_set()


@pytest.mark.parametrize("client", sorted(_CLIENTS))
async def test_daemon_command_wedged_close_cannot_extend_deadline(
    monkeypatch, client,
):
    call, timeout_kw = _CLIENTS[client]
    reader, writer = _connection(b'{"active_source":"idle"}\n')
    writer.wait_closed.side_effect = lambda: asyncio.Event().wait()
    monkeypatch.setattr(
        uds.asyncio,
        "open_unix_connection",
        AsyncMock(return_value=(reader, writer)),
    )

    result = await call("STATUS", **{timeout_kw: 0.01})

    assert result == {"active_source": "idle"}
    writer.close.assert_called_once()
    writer.wait_closed.assert_not_awaited()


@pytest.mark.parametrize("client", sorted(_CLIENTS))
@pytest.mark.parametrize("reply, match", [
    (b'{"error":"bad owner"}\n', "bad owner"),
    (b"[]\n", "non-object"),
    (b"not-json\n", "invalid JSON"),
    (b"", "no response"),
])
async def test_daemon_command_rejects_error_and_malformed_replies(
    monkeypatch, client, reply, match,
):
    call, _timeout_kw = _CLIENTS[client]
    reader, writer = _connection(reply)
    monkeypatch.setattr(
        uds.asyncio,
        "open_unix_connection",
        AsyncMock(return_value=(reader, writer)),
    )
    with pytest.raises(RuntimeError, match=match):
        await call("STATUS")


@pytest.mark.parametrize("client", sorted(_CLIENTS))
async def test_daemon_command_validates_the_request(client):
    call, timeout_kw = _CLIENTS[client]
    with pytest.raises(ValueError, match="one non-empty line"):
        await call("STATUS\nAUTO")
    with pytest.raises(ValueError, match="positive"):
        await call("STATUS", **{timeout_kw: 0})


async def test_mux_command_defaults_to_the_shared_socket_path(monkeypatch):
    reader, writer = _connection(b'{"active_source":"idle"}\n')
    opener = AsyncMock(return_value=(reader, writer))
    monkeypatch.setattr(uds.asyncio, "open_unix_connection", opener)

    await uds.mux_socket_command("STATUS")

    opener.assert_awaited_once_with(uds.MUX_CONTROL_SOCKET_PATH)


_RING_ENTRIES = 256


def _outputd_status_payload() -> bytes:
    ring = [
        {
            "frames_written": 1_073_741_824 + index * 341,
            "snd_pcm_delay_frames": 362 + index % 87,
            "reference_sequence": 4_193_847 + index,
            "age_ms": (_RING_ENTRIES - index) * 21,
        }
        for index in range(_RING_ENTRIES)
    ]
    return json.dumps(
        {
            "backend": "alsa",
            "dac_content": {"serving_fifo": True},
            "reference_outputs": {
                "chip_ref_writer": {
                    "active": True,
                    "recent_writes_capacity": _RING_ENTRIES,
                    "recent_writes": ring,
                }
            },
        },
        separators=(",", ":"),
    ).encode()


async def _serve_once(path: str, payload: bytes):
    async def handle(reader, writer):
        # A client that refuses an over-cap reply hangs up mid-send, so every
        # write here has to tolerate the peer going away — otherwise the
        # handler parks on drain() and Server.wait_closed() never returns.
        try:
            await reader.readline()
            chunk_size = min(4096, max(1, len(payload) // 2))
            for start in range(0, len(payload), chunk_size):
                writer.write(payload[start : start + chunk_size])
                await writer.drain()
                await asyncio.sleep(0.001)
            writer.write(b"\n")
            await writer.drain()
            writer.write_eof()
            await writer.drain()
        except (ConnectionResetError, BrokenPipeError, OSError):
            pass
        finally:
            with contextlib.suppress(OSError):
                writer.close()

    return await asyncio.start_unix_server(handle, path=path)


@pytest.mark.parametrize(
    "payload_kind", ["small", "outputd", "exact-cap", "over-cap", "array", "garbage"],
)
@pytest.mark.parametrize("consumer", ["state", "grouping", "mux"])
async def test_status_consumers_reassemble_fragmented_json(
    short_sock_path, tmp_path, monkeypatch, consumer, payload_kind,
):
    monkeypatch.setattr(grouping_supervisor, "OUTPUTD_STATUS_SOCKET", short_sock_path)
    monkeypatch.setattr(mux, "FANIN_STATUS_SOCKET", short_sock_path)
    calls = {
        "state": lambda: uds.local_status_json(short_sock_path),
        "grouping": grouping_supervisor.GroupingSupervisor().outputd_status,
        "mux": mux.Mux(mode_state_path=str(tmp_path / "mode"))._fanin_status_best_effort,
    }
    cap = 65_536 if consumer == "mux" else 1024 * 1024
    payload = {
        "small": b'{"inputs":[]}',
        "outputd": _outputd_status_payload(),
        "exact-cap": b"{}" + b" " * (cap - 3),
        "over-cap": b"{}" + b" " * (cap - 2),
        "array": b"[]",
        "garbage": b"?",
    }[payload_kind]
    server = await _serve_once(short_sock_path, payload)
    try:
        result = await calls[consumer]()
    finally:
        server.close()
        await server.wait_closed()
    valid = payload_kind in {"small", "outputd", "exact-cap"}
    assert result == (json.loads(payload) if valid else None)


async def test_status_read_returns_none_when_the_daemon_never_replies(short_sock_path):
    async def stall(reader, _writer):
        await reader.read()

    server = await asyncio.start_unix_server(stall, path=short_sock_path)
    try:
        async with asyncio.timeout(2.0):
            assert await uds.local_status_json(short_sock_path, timeout=0.1) is None
    finally:
        server.close()
        await server.wait_closed()
