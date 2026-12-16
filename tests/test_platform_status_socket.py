# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import json
import socket
import threading
import time
from pathlib import Path
from unittest.mock import Mock

import pytest

from jasper.fanin.status import read_fanin_status
from jasper.platform import status_socket
from tests._socket_paths import short_socket_path_fixture as _short_sock_path_fixture
from tests.status_socket_fixtures import DribblingStatusSocket, FakeStatusSocket

_IMPORTED_FIXTURES = (_short_sock_path_fixture,)


def _serve_once(sock_path: str, reply: bytes, *, expect_request: bytes = b"STATUS\n") -> threading.Thread:
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(sock_path)
    server.listen(1)

    def _run() -> None:
        try:
            conn, _ = server.accept()
            with conn:
                conn.recv(len(expect_request) + 8)
                conn.sendall(reply)
        finally:
            server.close()

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    return t


def test_read_status_socket_returns_parsed_object(short_sock_path):
    payload = {"output": {"transport": "pipe"}, "counters": {"xruns": 0}}
    t = _serve_once(short_sock_path, json.dumps(payload).encode())

    result = status_socket.read_status_socket(short_sock_path, timeout=2.0)
    t.join(timeout=2.0)

    assert result == payload


def test_read_status_socket_raises_valueerror_on_non_object(short_sock_path):
    t = _serve_once(short_sock_path, b"[1, 2, 3]")

    with pytest.raises(ValueError):
        status_socket.read_status_socket(short_sock_path, timeout=2.0)
    t.join(timeout=2.0)


def test_read_status_socket_raises_on_bad_json(short_sock_path):
    t = _serve_once(short_sock_path, b"not json")

    with pytest.raises(json.JSONDecodeError):
        status_socket.read_status_socket(short_sock_path, timeout=2.0)
    t.join(timeout=2.0)


def test_read_status_socket_raises_oserror_when_socket_absent(tmp_path):
    with pytest.raises(OSError):
        status_socket.read_status_socket(str(tmp_path / "nope.sock"), timeout=1.0)


def test_read_status_socket_or_none_returns_object(short_sock_path):
    payload = {"ok": True}
    t = _serve_once(short_sock_path, json.dumps(payload).encode())

    result = status_socket.read_status_socket_or_none(short_sock_path, timeout=2.0)
    t.join(timeout=2.0)

    assert result == payload


@pytest.mark.parametrize(
    "case", ["good", "missing", "refused", "timeout", "empty", "bad_json", "not_object"],
)
def test_read_outputd_status_returns_the_reply_or_none(monkeypatch, short_sock_path, caplog, case):
    if case == "refused":
        unbound = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        unbound.bind(short_sock_path)
        unbound.close()
    elif case != "missing":
        fake = FakeStatusSocket(
            payload={"good": b'{"backend":"alsa"}', "bad_json": b"x", "not_object": b"[]"}.get(case, b""),
            recv_error=TimeoutError() if case == "timeout" else None,
        )
        monkeypatch.setattr(socket, "socket", lambda *a, **kw: fake)

    with caplog.at_level("DEBUG"):
        result = status_socket.read_outputd_status(short_sock_path)

    events = [getattr(rec, "jasper_event", None) for rec in caplog.records]
    if case == "good":
        assert result == {"backend": "alsa"}
        assert events == []
    else:
        assert result is None
        assert events == ["status_socket.unavailable"]


def test_canonical_socket_paths_match_daemon_conventions():
    # Pin the well-known control-socket paths so a daemon move updates one
    # place.
    assert status_socket.FANIN_STATUS_SOCKET == "/run/jasper-fanin/control.sock"
    assert status_socket.MUX_CONTROL_SOCKET_PATH == "/run/jasper-mux/control.sock"
    assert status_socket.OUTPUTD_STATUS_SOCKET == "/run/jasper-outputd/control.sock"
    assert status_socket.VOICE_CONTROL_SOCKET_PATH == "/run/jasper/voice.sock"


# ---- socket lifecycle: fragmentation, the byte cap, and the total deadline ---
#
# Driven through a fake socket rather than the in-process server above: a
# reply split across recv boundaries, one sized to the exact byte cap, and a
# stalled deadline are all states a cooperating server cannot stage reliably.


def test_reader_reassembles_a_fragmented_reply_and_closes(monkeypatch):
    fake = FakeStatusSocket(chunks=[b'{"ok":', b"true}", b""])
    monkeypatch.setattr(socket, "socket", lambda *a, **kw: fake)

    result = status_socket.read_status_socket("/run/test.sock", timeout=1.25)

    assert result == {"ok": True}
    assert 0 < fake.timeout <= 1.25
    assert fake.connected_path == "/run/test.sock"
    assert fake.sent == [b"STATUS\n"]
    assert fake.recv_sizes == [65536, 65536, 65536]
    assert fake.closed is True


def test_reader_accepts_a_reply_of_exactly_the_byte_cap(monkeypatch):
    cap = status_socket.STATUS_MAX_BYTES
    pad = b"x" * (cap - len(b'{"pad":""}'))
    body = b'{"pad":"' + pad + b'"}'
    assert len(body) == cap
    chunks = [body[i:i + 65536] for i in range(0, cap, 65536)]
    fake = FakeStatusSocket(chunks=chunks + [b""])
    monkeypatch.setattr(socket, "socket", lambda *a, **kw: fake)

    result = status_socket.read_status_socket("/run/test.sock", timeout=2.0)

    assert len(result["pad"]) == len(pad)
    assert fake.recv_sizes == [65536] * (len(chunks) + 1)
    assert fake.closed is True


def test_reader_rejects_a_reply_over_the_byte_cap(monkeypatch):
    whole_chunks = status_socket.STATUS_MAX_BYTES // 65536
    fake = FakeStatusSocket(chunks=[b"x" * 65536] * whole_chunks + [b"y"])
    monkeypatch.setattr(socket, "socket", lambda *a, **kw: fake)

    with pytest.raises(OSError):
        status_socket.read_status_socket("/run/test.sock", timeout=2.0)

    assert fake.recv_sizes == [65536] * (whole_chunks + 1)
    assert fake.closed is True


@pytest.mark.parametrize("connect_sec, send_sec, read_sec", [(0.8, 0.4, 0), (0.3, 0.3, 0.5)])
def test_reader_shares_one_deadline_across_connect_send_and_read(
    monkeypatch, connect_sec, send_sec, read_sec,
):
    class TimedSocket(FakeStatusSocket):
        now = 0.0

        def spend(self, seconds):
            self.now += min(seconds, self.timeout)
            if seconds > self.timeout:
                raise TimeoutError

        def connect(self, path):
            self.spend(connect_sec)
            super().connect(path)

        def sendall(self, data):
            self.spend(send_sec)
            super().sendall(data)

        def recv(self, size):
            self.spend(read_sec)
            return super().recv(size)

    fake = TimedSocket(payload=b"{}")
    monkeypatch.setattr(socket, "socket", lambda *a, **kw: fake)
    monkeypatch.setattr(status_socket.time, "monotonic", lambda: fake.now)

    with pytest.raises(TimeoutError):
        status_socket.read_status_socket("/run/test.sock", timeout=1.0)

    assert fake.now == pytest.approx(1.0)
    assert fake.closed is True


@pytest.mark.parametrize("failure_stage", ["connect", "sendall", "recv"])
def test_reader_closes_the_socket_on_failure(monkeypatch, failure_stage):
    fake = FakeStatusSocket()
    monkeypatch.setattr(fake, failure_stage, Mock(side_effect=OSError))
    monkeypatch.setattr(socket, "socket", lambda *a, **kw: fake)

    with pytest.raises(OSError):
        status_socket.read_status_socket("/run/test.sock", timeout=2.0)

    assert fake.closed is True


def test_reader_decodes_lossily_rather_than_raising_on_a_stray_byte(monkeypatch):
    fake = FakeStatusSocket(payload=b'{"note":"\xff","ok":true}')
    monkeypatch.setattr(socket, "socket", lambda *a, **kw: fake)

    assert status_socket.read_status_socket("/run/test.sock")["ok"] is True


_DRIBBLE_TIMEOUT_SEC = 0.3
_DRIBBLE_WALL_SLACK_SEC = 2.0


def _run_on_daemon_thread(call, sock_path: Path, *, join_timeout: float):
    box: list[object] = []
    thread = threading.Thread(target=lambda: box.append(call(sock_path)), daemon=True)
    thread.start()
    thread.join(timeout=join_timeout)
    if thread.is_alive():
        return False, None
    return True, box[0]


@pytest.mark.parametrize(
    "label, call",
    [
        ("status_socket.read_outputd_status", lambda path: status_socket.read_outputd_status(
            str(path), timeout=_DRIBBLE_TIMEOUT_SEC,
        )),
        ("fanin.read_fanin_status", lambda path: read_fanin_status(
            str(path), timeout_sec=_DRIBBLE_TIMEOUT_SEC,
        )),
    ],
)
def test_converged_caller_bounds_a_dribbling_status_server(label, call):
    with DribblingStatusSocket(interval_seconds=0.1) as sock_path:
        started = time.monotonic()
        finished, result = _run_on_daemon_thread(
            call, sock_path, join_timeout=_DRIBBLE_TIMEOUT_SEC + _DRIBBLE_WALL_SLACK_SEC
        )
        elapsed = time.monotonic() - started

    assert finished, (
        f"{label} did not return within the total deadline "
        f"(still blocked after {elapsed:.2f}s)"
    )
    assert result is None, f"{label} should fall through to None, not a partial reply"


@pytest.mark.parametrize("body, expected", [(b"{}", {}), (b"{} ", None), (b"[]", None), (b"x", None)])
def test_fanin_reader_keeps_limits_and_failure_policy(monkeypatch, body, expected):
    fake = FakeStatusSocket(chunks=[body[:1], body[1:], b""])
    monkeypatch.setattr(socket, "socket", lambda *a, **kw: fake)

    assert read_fanin_status("/run/test.sock", max_bytes=2) == expected
    assert fake.closed is True


@pytest.mark.parametrize("consumer, cap", [
    (read_fanin_status, 64 * 1024),
    (status_socket.read_outputd_status, 1024 * 1024),
    (status_socket.read_status_socket, 1024 * 1024),
])
@pytest.mark.parametrize("extra_bytes", [0, 1])
def test_status_consumers_keep_default_caps(monkeypatch, consumer, cap, extra_bytes):
    body = b"{}" + b" " * (cap - 2 + extra_bytes)
    fake = FakeStatusSocket(chunks=[body[i:i + 8192] for i in range(0, len(body), 8192)] + [b""])
    monkeypatch.setattr(socket, "socket", lambda *a, **kw: fake)

    if consumer is status_socket.read_status_socket and extra_bytes:
        with pytest.raises(OSError):
            consumer("/run/test.sock")
    else:
        assert consumer("/run/test.sock") == (None if extra_bytes else {})
    assert fake.closed is True


@pytest.mark.parametrize(
    "status,daemon,state,age_ms",
    [
        ({"watchdog": {"last_progress_age_ms": 5000}}, "fanin", "fresh", 5000),
        ({"watchdog": {"last_progress_age_ms": 5001}}, "fanin", "stale", 5001),
        ({"watchdog": {"last_progress_age_ms": 3000}}, "outputd", "fresh", 3000),
        ({"watchdog": {"last_progress_age_ms": 3001}}, "outputd", "stale", 3001),
        ({"watchdog": {"last_progress_age_ms": -1}}, "outputd", "unreported", None),
        ({"watchdog": {"last_progress_age_ms": True}}, "fanin", "unreported", None),
        ({"watchdog": {}}, "fanin", "unreported", None),
        ({"watchdog": "x"}, "outputd", "unreported", None),
        ({}, "outputd", "unreported", None),
    ],
)
def test_work_loop_progress_judges_age_against_the_daemon_ceiling(
    status, daemon, state, age_ms,
) -> None:
    progress = status_socket.work_loop_progress(status, daemon)
    assert (progress.state, progress.age_ms) == (state, age_ms)


@pytest.mark.parametrize(
    "status,state",
    [
        ({"backend": "alsa"}, "alsa"),
        ({"backend": "fake"}, "other"),
        ({"backend": ""}, "other"),
        ({}, "unreported"),
    ],
)
def test_outputd_backend_only_alsa_reaches_a_dac(status, state) -> None:
    assert status_socket.outputd_backend(status).state == state
