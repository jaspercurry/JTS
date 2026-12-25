# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import json
import logging
import os
import socket
import subprocess
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from socketserver import BaseServer
from types import SimpleNamespace

import pytest

from jasper.platform import source_intent_units as units
from jasper.platform import restart_broker
from jasper.local_sources.registry import (
    local_source_audio_refresh_units,
    local_source_lifecycles,
    local_source_park_units,
)
from jasper.multiroom import reconcile as reconcile_mod
from jasper.platform.source_intent_units import USB_COUPLING_UNIT, unit_action_timeout_sec

from tests._log_events import event_fields, parse_event

# The broker's peer-cred auth uses SO_PEERCRED (Linux-only — the broker runs on
# the Pi). On a macOS dev box the constant is absent, so the server round-trip
# tests are skipped there; CI on Linux is the source of truth. The pure-helper
# and client-fallback tests run everywhere.
requires_peercred = pytest.mark.skipif(
    not hasattr(socket, "SO_PEERCRED"),
    reason="SO_PEERCRED is Linux-only (the restart broker runs on the Pi)",
)

_REPO = Path(__file__).resolve().parent.parent
_CONTROL_UNIT = _REPO / "deploy" / "systemd" / "jasper-control.service"


def test_control_unit_declares_broker_runtime_dir():
    """The broker binds /run/jasper-control/restart.sock; systemd must create
    that dir (RuntimeDirectory) owned by the unit's user, or the broker can't
    bind after the user drop."""
    text = _CONTROL_UNIT.read_text()
    assert "RuntimeDirectory=jasper-control" in text
    # The default socket path lives under that runtime dir.
    assert restart_broker.DEFAULT_SOCKET_PATH.startswith("/run/jasper-control/")


# --------------------------------------------------------------------------
# Pure helpers: verb vocabulary, unit normalization, allowlist.
# --------------------------------------------------------------------------


def test_verb_vocabulary_is_closed_and_complete():
    # The exact set the clients use. A new verb must be added deliberately.
    assert restart_broker.ALLOWED_VERBS == frozenset({
        "restart", "try-restart", "start", "stop", "reset-failed",
        "reboot", "poweroff",
    })
    assert restart_broker.POWER_VERBS == frozenset({"reboot", "poweroff"})


@pytest.mark.parametrize("verb,no_block,expected", [
    ("restart", True, ["systemctl", "restart", "--no-block", "jasper-voice.service"]),
    ("restart", False, ["systemctl", "restart", "jasper-voice.service"]),
    ("try-restart", True, ["systemctl", "try-restart", "--no-block", "jasper-voice.service"]),
    ("start", True, ["systemctl", "start", "--no-block", "jasper-voice.service"]),
    ("stop", True, ["systemctl", "stop", "--no-block", "jasper-voice.service"]),
    # reset-failed never takes --no-block even when asked.
    ("reset-failed", True, ["systemctl", "reset-failed", "jasper-voice.service"]),
])
def test_build_argv(verb, no_block, expected):
    assert restart_broker._build_argv(
        verb, ["jasper-voice.service"], no_block=no_block,
    ) == expected


@pytest.mark.parametrize("raw,normalized", [
    ("jasper-voice", "jasper-voice.service"),
    ("jasper-voice.service", "jasper-voice.service"),
    ("shairport-sync", "shairport-sync.service"),
    ("jasper-web.socket", "jasper-web.socket"),
    (" librespot ", "librespot.service"),
])
def test_normalize_unit(raw, normalized):
    assert restart_broker._normalize_unit(raw) == normalized


def test_managed_units_excludes_tier_b_reconcilers():
    """Tier-B reconcilers stay root and must NOT be brokerable — a
    non-root daemon must never be able to ask the broker to restart the
    self-healing units that recover Wi-Fi / output hardware / the DAC /
    the dongle."""
    tier_b = {
        "jasper-wifi-guardian.service",
        "jasper-wifi-recover.service",
        "jasper-wifi-scan-repair.service",
        "jasper-audio-hardware-reconcile.service",
        "jasper-dac-init.service",
    }
    assert tier_b.isdisjoint(restart_broker.MANAGED_UNITS), (
        f"Tier-B units in MANAGED_UNITS: {tier_b & restart_broker.MANAGED_UNITS}"
    )


def test_start_only_units_are_not_general_managed_units():
    """Graph transitions may kick the fixed hardware reconcile helper, but only
    with `start`; it must not become generally restartable/stoppable through the
    broker."""
    assert restart_broker.START_ONLY_UNITS == frozenset({
        "jasper-audio-hardware-reconcile.service",
        "jasper-fanin-coupling-auto.service",
        "jasper-source-intent-reconcile.service",
        "jasper-wifi-scan-repair.service",
        "jasper-wiim-remote-ce.service",
        "jasper-xvf-firmware-update.service",
        "jasper-aec-commission.service",
    })
    assert restart_broker.START_ONLY_UNITS.isdisjoint(restart_broker.MANAGED_UNITS)


def test_managed_units_cover_every_routed_client_unit():
    # Units the wizard / mux / correction client sites send that
    # no inventory declares — they exist only at their call sites.
    must_contain = {
        "jasper-voice.service", "jasper-control.service", "jasper-web.service",
        "jasper-mux.service", "jasper-input.service",
        "jasper-usbmic-apply.service", "jasper-usbmic.service",
        "bluetooth.service",
        "jasper-aec-bridge.service", "jasper-aec-init.service",
        "jasper-aec-reconcile.service", "jasper-grouping-reconcile.service",
        "jasper-grouping-reconcile-trailing.service",
        "jasper-camilla.service", "jasper-outputd.service",
    }
    assert must_contain <= restart_broker.MANAGED_UNITS


@pytest.mark.parametrize("verb", ["restart", "try-restart"])
def test_local_source_registry_units_are_broker_authorized(verb):
    """jasper.local_sources.registry is the inventory the /system audio-refresh
    and follower-park paths restart from, so the broker must authorize every
    unit it declares."""
    declared = set(local_source_park_units())
    declared.update(local_source_audio_refresh_units())
    for lifecycle in local_source_lifecycles():
        declared.update(lifecycle.runtime_units)
        declared.update(lifecycle.park_units)
        declared.update(lifecycle.audio_refresh_units)

    unauthorized = {
        unit for unit in declared
        if not restart_broker._unit_allowed_for_verb(unit, verb)
    }
    assert not unauthorized, (
        f"registry units not brokerable with {verb!r}: {sorted(unauthorized)}"
    )


# --------------------------------------------------------------------------
# Server: a real UDS broker on a tmp socket, with subprocess + uid patched.
# --------------------------------------------------------------------------


@dataclass
class _FakeProc:
    returncode: int = 0
    stderr: str = ""


class _InlineThread:
    """Runs the detached spawn's reaper inline, so its journal line has landed
    by the time `_spawn_detached` returns."""

    def __init__(self, *, target, args, daemon):
        self._target = target
        self._args = args

    def start(self) -> None:
        self._target(*self._args)


class _FinishedPopen:
    """Stands in for the detached child: already exited, nothing on stderr."""

    returncode = 0

    def communicate(self, timeout: float | None = None) -> tuple[str, str]:
        return "", ""


def _record_popen(monkeypatch) -> list[list[str]]:
    """Capture the argv of every detached spawn instead of running it."""
    spawned: list[list[str]] = []

    def fake_popen(argv, **kw):
        spawned.append(list(argv))
        return _FinishedPopen()

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    return spawned


@pytest.fixture
def broker(tmp_path, monkeypatch):
    """Start a real broker on a tmp socket. Yields (socket_path, calls)
    where `calls` records every systemctl argv the broker would run."""
    if not hasattr(socket, "SO_PEERCRED"):
        pytest.skip("SO_PEERCRED is Linux-only (the restart broker runs on the Pi)")
    calls: list[list[str]] = []
    rc_holder = {"rc": 0, "stderr": ""}

    def fake_run(argv, **kwargs):
        calls.append(list(argv))
        return _FakeProc(returncode=rc_holder["rc"], stderr=rc_holder["stderr"])

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(restart_broker, "_allowed_uids", lambda: {os.getuid(), 0})

    sock_path = str(tmp_path / "restart.sock")
    server = restart_broker.start_broker(sock_path)
    assert server is not None
    # serve_forever runs on a daemon thread started by start_broker.
    yield sock_path, calls, rc_holder
    server.shutdown()
    server.server_close()


@pytest.fixture(autouse=True)
def _serve_on_the_accept_thread(monkeypatch):
    """No thread per request: a loaded test run can fail to start one."""
    monkeypatch.setattr(
        restart_broker._BrokerServer, "process_request", BaseServer.process_request,
    )


def test_happy_path_restart(broker):
    sock_path, calls, _ = broker
    resp = restart_broker.request_restart(
        "jasper-voice", reason="test", socket_path=sock_path,
    )
    assert resp["ok"] is True
    assert resp["action"] == "restart"
    assert resp["units"] == ["jasper-voice.service"]
    assert calls == [["systemctl", "restart", "--no-block", "jasper-voice.service"]]


def test_self_restart_is_queued_after_other_units(broker, monkeypatch):
    """A wizard restart list may include jasper-control itself. The broker
    must queue voice/mux first so killing control cannot cancel them."""
    sock_path, calls, _ = broker
    popen_calls = _record_popen(monkeypatch)

    resp = restart_broker.request_restart(
        "jasper-voice",
        "jasper-control",
        "jasper-mux",
        verb="restart",
        reason="spotify setup",
        socket_path=sock_path,
    )

    assert resp["ok"] is True
    assert resp["self_deferred"] is True
    assert resp["confirmed"] is False
    assert resp["status"] == "queued_unconfirmed"
    assert resp["rc"] is None
    assert resp["units"] == [
        "jasper-voice.service",
        "jasper-control.service",
        "jasper-mux.service",
    ]
    assert calls == [[
        "systemctl",
        "restart",
        "--no-block",
        "jasper-voice.service",
        "jasper-mux.service",
    ]]
    assert popen_calls == [[
        "systemctl",
        "restart",
        "--no-block",
        "jasper-control.service",
    ]]


@pytest.mark.parametrize("verb", ["reboot", "poweroff"])
def test_power_verbs_run_unit_less_and_detached(broker, monkeypatch, verb):
    """reboot/poweroff take the box down, so the broker spawns them detached
    and answers `queued_unconfirmed` — it cannot outlive its own systemctl to
    report a verdict."""
    sock_path, calls, _ = broker
    spawned = _record_popen(monkeypatch)
    # The peer is this test process; grant it explicitly rather than relying
    # on the runner's own uid being root or jasper-control.
    monkeypatch.setattr(restart_broker, "_power_verb_uids", lambda: (os.getuid(),))

    resp = restart_broker.request_restart(
        verb=verb, reason="dashboard", socket_path=sock_path,
    )

    assert spawned == [["systemctl", verb]]
    assert calls == []  # never the blocking, waited-on path
    assert resp["ok"] is True
    assert resp["status"] == "queued_unconfirmed"
    assert resp["units"] == []


_WALL_WARNING = (
    "Failed to set wall message, ignoring: Interactive authentication required"
)


@pytest.mark.parametrize("script,expected_events", [
    # A polkit/logind denial: nonzero exit, the reason only on stderr.
    (
        "import sys; sys.stderr.write('Interactive authentication required\\n');"
        " sys.exit(1)",
        1,
    ),
    ("raise SystemExit(0)", 0),
    # A HEALTHY `systemctl reboot` under jasper-control's polkit grant: the
    # grant has no login1.set-wall-message, so systemctl warns on stderr and
    # still exits 0. Journaling that as a denial would cry wolf on every
    # successful reboot the household asks for.
    (
        f"import sys; sys.stderr.write({_WALL_WARNING!r} + '\\n'); sys.exit(0)",
        0,
    ),
])
def test_the_reaper_journals_only_a_nonzero_detached_spawn(
    monkeypatch, caplog, script, expected_events,
):
    """A detached spawn's rc can never reach the client — reboot/poweroff and
    the control self-restart answer `queued_unconfirmed` by contract.
    """
    monkeypatch.setattr(
        restart_broker, "threading", SimpleNamespace(Thread=_InlineThread),
    )
    with caplog.at_level(logging.WARNING, logger=restart_broker.logger.name):
        restart_broker._spawn_detached(
            [sys.executable, "-c", script], verb="reboot", units_label="-",
        )

    denials = [
        r for r in caplog.records
        if getattr(r, "jasper_event", "") == "restart_broker.deferred_failed"
    ]
    assert len(denials) == expected_events
    if expected_events:
        # The child's own stderr rode along, i.e. it was piped, not DEVNULL'd.
        _, fields = parse_event(denials[0].getMessage())
        assert fields["rc"] == "1"
        assert "Interactive authentication required" in fields["detail"]


def test_the_reaper_kills_and_journals_a_wedged_detached_child(monkeypatch, caplog):
    """A detached child that never exits must not hang the reaper thread
    forever: proc.communicate() carries the broker's own exec ceiling, and a
    TimeoutExpired kills the child and journals the fact instead of leaking
    the thread silently."""
    killed = []

    class _WedgedPopen:
        returncode = None

        def communicate(self, timeout: float | None = None):
            if not killed:
                raise subprocess.TimeoutExpired(cmd="systemctl", timeout=timeout)
            return "", ""

        def kill(self) -> None:
            killed.append(True)

    monkeypatch.setattr(
        restart_broker, "threading", SimpleNamespace(Thread=_InlineThread),
    )
    with caplog.at_level(logging.WARNING, logger=restart_broker.logger.name):
        restart_broker._journal_detached_result(
            _WedgedPopen(), "reboot", "-",
        )

    assert killed == [True]
    timeouts = [
        r for r in caplog.records
        if getattr(r, "jasper_event", "") == "restart_broker.deferred_reap_timeout"
    ]
    assert len(timeouts) == 1


def test_a_detached_spawn_does_not_wait_for_its_child(monkeypatch):
    """The whole point of the detached path is that the broker answers before
    the transition lands. Reaping stderr must stay off-thread, or a systemctl
    that hangs holds the reply the broker was spawned detached to protect."""
    release = threading.Event()
    reaped = threading.Event()

    class _SlowPopen:
        returncode = 0

        def communicate(self, timeout: float | None = None) -> tuple[str, str]:
            release.wait(10)
            reaped.set()
            return "", ""

    monkeypatch.setattr(subprocess, "Popen", lambda argv, **kw: _SlowPopen())

    restart_broker._spawn_detached(
        ["systemctl", "reboot"], verb="reboot", units_label="-",
    )

    assert not reaped.is_set()  # returned while the child is still running
    release.set()
    assert reaped.wait(10)      # and the reaper did run, just not inline


def test_a_detached_spawn_is_session_detached_with_piped_stderr(monkeypatch):
    """The child may be restarting (or powering off) the broker that spawned
    it, so it must leave the broker's session or die with it; and its stderr
    is the reaper's only input, since the rc can never reach the client."""
    seen: dict[str, object] = {}

    def fake_popen(argv, **kw):
        seen.update(kw)
        return _FinishedPopen()

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    monkeypatch.setattr(
        restart_broker, "threading", SimpleNamespace(Thread=_InlineThread),
    )

    restart_broker._spawn_detached(
        ["systemctl", "reboot"], verb="reboot", units_label="-",
    )

    assert seen["start_new_session"] is True
    assert seen["close_fds"] is True
    assert seen["stdin"] is subprocess.DEVNULL
    assert seen["stdout"] is subprocess.DEVNULL
    assert seen["stderr"] is subprocess.PIPE


def test_power_verb_is_refused_from_a_non_control_peer(broker, monkeypatch):
    """Every broker client uid may ask for a unit action; only root and
    jasper-control may ask for a power verb. polkit grants login1
    reboot/power-off to jasper-control alone, so jasper-web/mux/voice/input
    must not reach it through the socket."""
    sock_path, calls, _ = broker
    spawned = _record_popen(monkeypatch)
    # Any uid but the caller's: the peer is neither root nor jasper-control.
    monkeypatch.setattr(
        restart_broker, "_power_verb_uids", lambda: (os.getuid() + 1,),
    )

    resp = restart_broker.request_restart(
        verb="reboot", reason="dashboard", socket_path=sock_path,
    )

    assert resp["ok"] is False
    assert spawned == []
    assert calls == []


@pytest.mark.parametrize(
    ("unit", "verb", "expected_error_substring"),
    [
        pytest.param(
            "jasper-voice.service", "exec", "unknown verb", id="unknown_verb"
        ),
        pytest.param("jasper-voice.service", "enable", "unknown verb", id="enable_is_gone"),
        pytest.param(
            "jasper-voice.service", "enable-now", "unknown verb", id="enable_now_is_gone"
        ),
        pytest.param(
            "jasper-voice.service", "disable-now", "unknown verb", id="disable_now_is_gone"
        ),
        pytest.param("sshd.service", "stop", "allowlist", id="unit_not_in_allowlist"),
        pytest.param(
            "jasper-audio-hardware-reconcile.service",
            "restart",
            "allowlist",
            id="start_only_unit_rejects_restart",
        ),
    ],
)
def test_request_rejected_without_running_anything(
    broker, unit, verb, expected_error_substring
):
    sock_path, calls, _ = broker
    resp = restart_broker.request_restart(
        unit, verb=verb, socket_path=sock_path,
    )
    assert resp["ok"] is False
    assert expected_error_substring in resp["error"]
    assert calls == []


@pytest.mark.parametrize(
    "unit",
    [
        pytest.param("jasper-audio-hardware-reconcile.service", id="start_only_unit"),
        pytest.param("jasper-wifi-scan-repair.service", id="wifi_scan_repair_helper"),
    ],
)
def test_start_only_unit_allows_start(broker, unit):
    sock_path, calls, _ = broker
    resp = restart_broker.request_restart(
        unit,
        verb="start",
        no_block=False,
        socket_path=sock_path,
    )
    assert resp["ok"] is True
    assert calls == [["systemctl", "start", unit]]


def test_one_bad_unit_blocks_the_whole_request(broker):
    sock_path, calls, _ = broker
    resp = restart_broker.request_restart(
        "jasper-voice.service", "sshd.service", verb="restart",
        socket_path=sock_path,
    )
    assert resp["ok"] is False
    assert calls == []


def test_nonzero_systemctl_surfaces_rc_and_stderr(broker):
    sock_path, calls, rc_holder = broker
    rc_holder["rc"] = 5
    rc_holder["stderr"] = "Unit not loaded"
    resp = restart_broker.request_restart(
        "jasper-voice.service", verb="restart", socket_path=sock_path,
    )
    assert resp["ok"] is False
    assert resp["rc"] == 5
    assert "Unit not loaded" in resp["stderr"]
    assert calls  # it DID attempt the restart


def test_a_peer_that_closes_without_an_answer_is_unavailable(
    tmp_path, monkeypatch,
):
    """The peer accepts and reads the request, then closes without writing."""
    # Bound relative to a chdir'd tmp_path: an absolute pytest tmp_path blows
    # AF_UNIX's ~104-char sun_path limit on macOS, where this test also runs.
    monkeypatch.chdir(tmp_path)
    sock_path = "silent.sock"
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(sock_path)
    listener.listen(1)
    # Bounded so a failure before the client connects can't strand the thread.
    listener.settimeout(5)

    def accept_read_then_close():
        try:
            conn, _ = listener.accept()
        except OSError:
            return
        with conn:
            conn.recv(4096)  # drain it, so the client's sendall wins the race

    peer = threading.Thread(target=accept_read_then_close, daemon=True)
    peer.start()
    try:
        with pytest.raises(restart_broker.BrokerUnavailable) as excinfo:
            restart_broker.request_restart("jasper-voice", socket_path=sock_path)
        assert excinfo.value.__cause__ is None
    finally:
        peer.join(timeout=5)
        assert not peer.is_alive()
        listener.close()


def _send_late(monkeypatch, answered):
    """Make request_restart's sendall land AFTER the peer has answered."""
    class LateSendingSocket(socket.socket):
        def sendall(self, data, *args, **kwargs):
            assert answered.wait(5), "peer never answered; ordering not forced"
            return super().sendall(data, *args, **kwargs)

    class _SocketModuleWithLateSend:
        """Everything the real socket module has, except a slow-sending
        socket class.
        """

        socket = LateSendingSocket

        def __getattr__(self, name):
            return getattr(socket, name)

    monkeypatch.setattr(restart_broker, "socket", _SocketModuleWithLateSend())


def test_a_reply_already_delivered_survives_a_failed_send(tmp_path, monkeypatch):
    """A failed sendall must not discard an answer the peer already wrote."""
    monkeypatch.chdir(tmp_path)  # AF_UNIX sun_path is ~104 chars on macOS
    sock_path = "denied.sock"
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(sock_path)
    listener.listen(1)
    listener.settimeout(5)

    answered = threading.Event()

    def reply_without_reading():
        try:
            conn, _ = listener.accept()
        except OSError:
            return
        try:
            with conn:  # answer and hang up; never read the request
                conn.sendall(b'{"ok": false, "error": "unauthorized peer"}\n')
        finally:
            answered.set()  # the close above is what fails the client's send

    peer = threading.Thread(target=reply_without_reading, daemon=True)
    peer.start()
    _send_late(monkeypatch, answered)
    try:
        resp = restart_broker.request_restart("jasper-voice", socket_path=sock_path)
        assert resp["ok"] is False
        assert "unauthorized" in resp["error"]
    finally:
        peer.join(timeout=5)
        assert not peer.is_alive()
        listener.close()


def test_a_failed_send_with_no_answer_still_raises(tmp_path, monkeypatch):
    """The recovery above must not swallow a genuine send failure: with
    nothing to read, the original error still surfaces as BrokerUnavailable
    rather than degrading into a causeless "empty broker response"."""
    monkeypatch.chdir(tmp_path)
    sock_path = "silent.sock"
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(sock_path)
    listener.listen(1)
    listener.settimeout(5)

    answered = threading.Event()

    def close_without_answering():
        try:
            conn, _ = listener.accept()
        except OSError:
            return
        try:
            conn.close()
        finally:
            answered.set()

    peer = threading.Thread(target=close_without_answering, daemon=True)
    peer.start()
    _send_late(monkeypatch, answered)
    try:
        with pytest.raises(restart_broker.BrokerUnavailable) as excinfo:
            restart_broker.request_restart("jasper-voice", socket_path=sock_path)
        assert isinstance(
            excinfo.value.__cause__, (BrokenPipeError, ConnectionResetError),
        )
    finally:
        peer.join(timeout=5)
        assert not peer.is_alive()
        listener.close()


@requires_peercred
def test_a_denied_peer_receives_its_rejection_not_a_broken_pipe(
    tmp_path, monkeypatch,
):
    """The two pre-auth rejections answer from peer credentials alone, so the
    handler can reply and close before the client's send completes.
    """
    monkeypatch.setattr(restart_broker, "_allowed_uids", lambda: {999999})
    sock_path = str(tmp_path / "restart.sock")
    server = restart_broker.start_broker(sock_path)
    assert server is not None

    # Signal from the instance, not the class: socketserver closes the
    # connection in shutdown_request, after the handler has replied, so this
    # is the moment the client's send can start failing.
    closed = threading.Event()
    real_shutdown_request = server.shutdown_request

    def shutdown_request_then_signal(request):
        try:
            return real_shutdown_request(request)
        finally:
            closed.set()

    server.shutdown_request = shutdown_request_then_signal
    _send_late(monkeypatch, closed)
    try:
        resp = restart_broker.request_restart(
            "jasper-voice", socket_path=sock_path,
        )
        assert resp["ok"] is False
        assert "unauthorized" in resp["error"]
    finally:
        server.shutdown()
        server.server_close()


@requires_peercred
def test_unauthorized_peer_uid_rejected(tmp_path, monkeypatch):
    """A peer whose uid is not in the allowlist is refused before any
    systemctl runs."""
    calls: list[list[str]] = []
    monkeypatch.setattr(
        subprocess, "run",
        lambda argv, **kw: calls.append(list(argv)) or _FakeProc(),
    )
    # Allow nobody the test runner is (use an impossible uid set).
    monkeypatch.setattr(restart_broker, "_allowed_uids", lambda: {999999})
    sock_path = str(tmp_path / "restart.sock")
    server = restart_broker.start_broker(sock_path)
    try:
        resp = restart_broker.request_restart(
            "jasper-voice.service", verb="restart", socket_path=sock_path,
        )
        assert resp["ok"] is False
        assert "unauthorized" in resp["error"]
        assert calls == []
    finally:
        server.shutdown()
        server.server_close()


def test_invalid_json_request_rejected(broker):
    sock_path, calls, _ = broker

    # request_restart cannot send a malformed body.
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(5.0)
        sock.connect(sock_path)
        sock.sendall(b"this is not json\n")
        data = sock.recv(4096)
    resp = json.loads(data.decode().splitlines()[0])
    assert resp["ok"] is False
    assert calls == []


# --------------------------------------------------------------------------
# Client: BrokerUnavailable + the root fallback.
# --------------------------------------------------------------------------


def test_request_restart_raises_when_socket_absent(tmp_path):
    with pytest.raises(restart_broker.BrokerUnavailable):
        restart_broker.request_restart(
            "jasper-voice.service", socket_path=str(tmp_path / "nope.sock"),
            timeout=0.5,
        )


def test_manage_units_falls_back_to_direct_systemctl_when_root(tmp_path, monkeypatch):
    """Broker unreachable + euid 0 -> direct systemctl (the PR1 transition
    safety net), logged loudly."""
    monkeypatch.setattr(
        restart_broker, "DEFAULT_SOCKET_PATH", str(tmp_path / "absent.sock"),
    )
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    direct_calls: list[list[str]] = []

    def fake_run(argv, **kwargs):
        direct_calls.append(list(argv))
        return _FakeProc(returncode=0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    resp = restart_broker.manage_units(
        "jasper-voice", verb="restart", reason="fallback test", timeout=0.5,
    )
    assert resp["ok"] is True
    assert direct_calls == [
        ["systemctl", "restart", "--no-block", "jasper-voice.service"],
    ]


def test_root_fallback_uses_same_narrow_timeout_exception(tmp_path, monkeypatch):
    """The transition-only direct path cannot bypass the broker's ceiling."""
    monkeypatch.setattr(
        restart_broker, "DEFAULT_SOCKET_PATH", str(tmp_path / "absent.sock"),
    )
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    seen: list[float] = []

    def fake_run(_argv, **kwargs):
        seen.append(kwargs["timeout"])
        return _FakeProc(returncode=0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    restart_broker.manage_units(
        "jasper-grouping-reconcile.service",
        verb="restart",
        no_block=False,
        timeout=9999,
    )
    restart_broker.manage_units(
        "jasper-source-intent-reconcile.service",
        verb="start",
        no_block=False,
        timeout=9999,
    )
    restart_broker.manage_units(
        "jasper-source-intent-reconcile.service",
        verb="start",
        no_block=True,
        timeout=9999,
    )
    assert seen == [
        restart_broker._EXEC_TIMEOUT_CEILING_SEC,
        restart_broker._SOURCE_INTENT_EXEC_TIMEOUT_CEILING_SEC,
        restart_broker._EXEC_TIMEOUT_CEILING_SEC,
    ]


def test_camilla_start_exemption_mirrors_its_callers_derived_bound():
    """The broker must not silently truncate the bound its caller derived."""
    assert (
        restart_broker._EXTENDED_EXEC_TIMEOUT_CEILING_SEC[
            (restart_broker._CAMILLA_UNIT, "start")
        ] == units._CAMILLA_START_TIMEOUT_SEC
    )
    assert units._CAMILLA_START_TIMEOUT_SEC > restart_broker._EXEC_TIMEOUT_CEILING_SEC


def test_extended_exec_ceilings_are_per_unit_and_per_verb():
    """Each exemption is exactly one (unit, verb); nothing else is widened."""
    assert set(restart_broker._EXTENDED_EXEC_TIMEOUT_CEILING_SEC) == {
        (restart_broker._SOURCE_INTENT_RECONCILE_UNIT, "start"),
        (restart_broker._CAMILLA_UNIT, "start"),
        (USB_COUPLING_UNIT, "start"),
    }

    def clamp(unit, verb, *, no_block=False, units=None):
        return restart_broker._clamp_exec_timeout(
            9999, verb=verb, units=units or [unit], no_block=no_block
        )

    # The /system USB-latency apply waits out the coupling pass it starts.
    assert clamp(USB_COUPLING_UNIT, "start") == unit_action_timeout_sec(
        USB_COUPLING_UNIT, "start"
    )
    ordinary = restart_broker._EXEC_TIMEOUT_CEILING_SEC
    camilla = restart_broker._CAMILLA_UNIT
    # The exempt shape passes through; every neighbouring shape does not.
    assert clamp(camilla, "start") == (
        units._CAMILLA_START_TIMEOUT_SEC
    )
    assert clamp(camilla, "restart") == ordinary
    assert clamp(camilla, "stop") == ordinary
    assert clamp(camilla, "start", no_block=True) == ordinary
    assert clamp(camilla, "start", units=[camilla, "jasper-fanin.service"]) == ordinary
    assert clamp("jasper-fanin.service", "start") == ordinary


def test_manage_units_no_fallback_when_non_root(tmp_path, monkeypatch):
    """Broker unreachable + non-root -> error dict, never a direct systemctl.
    This is the post-user-drop behaviour: the broker is the only path."""
    monkeypatch.setattr(
        restart_broker, "DEFAULT_SOCKET_PATH", str(tmp_path / "absent.sock"),
    )
    monkeypatch.setattr(os, "geteuid", lambda: 1234)
    ran: list[list[str]] = []
    monkeypatch.setattr(
        subprocess, "run", lambda argv, **kw: ran.append(list(argv)),
    )
    resp = restart_broker.manage_units(
        "jasper-voice", verb="restart", timeout=0.5,
    )
    assert resp["ok"] is False
    assert "unavailable" in resp["error"]
    assert ran == []  # NO direct systemctl when non-root


@pytest.mark.parametrize("verb", ["reboot", "poweroff"])
def test_manage_units_power_verb_fallback_gated_like_the_broker(
    tmp_path, monkeypatch, verb,
):
    """Broker unreachable + a caller that is neither root nor jasper-control
    -> refused, never a direct `systemctl reboot`/`poweroff`."""
    monkeypatch.setattr(
        restart_broker, "DEFAULT_SOCKET_PATH", str(tmp_path / "absent.sock"),
    )
    monkeypatch.setattr(os, "geteuid", lambda: 1234)
    monkeypatch.setattr(restart_broker, "_power_verb_uids", lambda: (0, 5678))
    spawned = _record_popen(monkeypatch)

    resp = restart_broker.manage_units(verb=verb, timeout=0.5)

    assert resp["ok"] is False
    assert spawned == []


@pytest.mark.parametrize("verb", ["reboot", "poweroff"])
def test_manage_units_power_verb_fallback_armed_for_jasper_control(
    tmp_path, monkeypatch, verb,
):
    """The one non-root caller polkit actually grants login1
    reboot/power-off to keeps its dead-broker fallback."""
    monkeypatch.setattr(
        restart_broker, "DEFAULT_SOCKET_PATH", str(tmp_path / "absent.sock"),
    )
    monkeypatch.setattr(os, "geteuid", lambda: 4242)
    monkeypatch.setattr(restart_broker, "_power_verb_uids", lambda: (0, 4242))
    spawned = _record_popen(monkeypatch)

    resp = restart_broker.manage_units(verb=verb, timeout=0.5)

    assert resp["ok"] is True
    assert spawned == [["systemctl", verb]]


@pytest.mark.parametrize("call", ["request_restart", "manage_units"])
def test_default_socket_path_is_resolved_at_call_time(call, tmp_path, monkeypatch):
    """Both client entry points must read DEFAULT_SOCKET_PATH when called, not
    when defined.
    """
    monkeypatch.chdir(tmp_path)
    rebound = "rebound.sock"
    monkeypatch.setattr(restart_broker, "DEFAULT_SOCKET_PATH", rebound)
    monkeypatch.setattr(os, "geteuid", lambda: 1234)  # root fallback disarmed

    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(rebound)
    listener.listen(1)
    listener.settimeout(5)  # so a failure can never wedge the thread forever
    received: list[bytes] = []

    def answer_once():
        try:
            conn, _ = listener.accept()
        except OSError:
            return
        with conn:
            received.append(conn.recv(4096))
            conn.sendall(b'{"ok": true, "via": "rebound listener"}\n')

    peer = threading.Thread(target=answer_once, daemon=True)
    peer.start()
    try:
        resp = getattr(restart_broker, call)("jasper-voice", timeout=2.0)
        assert resp == {"ok": True, "via": "rebound listener"}, (
            f"{call} did not reach the listener at the rebound default"
        )
        assert received and b"jasper-voice.service" in received[0]
    finally:
        peer.join(timeout=5)
        assert not peer.is_alive()
        listener.close()


@pytest.mark.parametrize("verb,unit", [
    ("exec", "jasper-voice"),    # outside the closed vocabulary
    ("reboot", "jasper-voice"),  # in it, but a power verb never takes a unit
    ("restart", "ssh"),          # allowlisted verb, unit outside MANAGED_UNITS
])
def test_root_fallback_refuses_what_the_broker_would_refuse(
    tmp_path, monkeypatch, caplog, verb, unit,
):
    """The broker's request validation must hold on the fallback path too."""
    monkeypatch.setattr(
        restart_broker, "DEFAULT_SOCKET_PATH", str(tmp_path / "absent.sock"),
    )
    monkeypatch.setattr(os, "geteuid", lambda: 0)  # root: fallback is armed
    ran = _record_popen(monkeypatch)
    monkeypatch.setattr(subprocess, "run", lambda argv, **kw: ran.append(list(argv)))

    with caplog.at_level(logging.WARNING, logger=restart_broker.logger.name):
        resp = restart_broker.manage_units(unit, verb=verb, timeout=0.5)

    assert resp["ok"] is False
    assert ran == []  # never reached systemctl
    # …and says so in the journal, exactly as the broker path does — a refusal
    # nobody can see is how the fallback drifted out of the allowlist before.
    assert [
        r for r in caplog.records
        if getattr(r, "jasper_event", "") == "restart_broker.denied"
    ]


def test_manage_units_empty_units_is_noop():
    resp = restart_broker.manage_units(verb="restart")
    assert resp["ok"] is True
    assert resp["units"] == []


@pytest.mark.parametrize(
    "timeout,reset_failed,live_bound,dead_bound",
    [
        pytest.param(15.0, False, 20.0, 35.0, id="fanin-hardware-kick"),
        pytest.param(60.0, False, 65.0, 125.0, id="fanin-content-converge"),
        pytest.param(8.0, True, 23.0, 36.0, id="fanin-outputd-and-fanin-restarts"),
        pytest.param(8.0, False, 13.0, 21.0, id="fanin-camilla-stop"),
        pytest.param(236.0, True, 251.0, 492.0, id="fanin-camilla-start"),
        pytest.param(5.0, False, 10.0, 15.0, id="fanin-grouping-kick"),
        pytest.param(60.0, True, 75.0, None, id="multiroom-blocking-action"),
        pytest.param(5.0, True, 5.0 + 5.0 + 5.0 + 5.0, None, id="multiroom-aec-kick"),
        pytest.param(10.0, False, 15.0, 25.0, id="without-reset"),
        pytest.param(10.0, True, 25.0, 40.0, id="with-reset"),
    ],
)
def test_operation_ceiling_preserves_reconciler_budgets(
    timeout, reset_failed, live_bound, dead_bound,
):
    assert units.operation_ceiling_sec(
        timeout, reset_failed=reset_failed,
    ) == live_bound
    if dead_bound is not None:
        assert units.operation_ceiling_sec(
            timeout, reset_failed=reset_failed, broker_dead=True,
        ) == dead_bound


@pytest.mark.parametrize("reset_ok", [True, False])
def test_reset_then_manage_runs_the_action_whatever_the_reset_did(
    monkeypatch, reset_ok,
):
    """The single owner of "clear the budget, then act anyway"."""
    calls: list[tuple[str, str, bool, float]] = []

    def fake_manage(*units, verb="restart", reason="", no_block=True, timeout=5.0):
        calls.append((units[0], verb, no_block, timeout))
        if verb == "reset-failed":
            return {"ok": reset_ok, "error": "" if reset_ok else "denied"}
        return {"ok": True, "action": verb, "units": list(units)}

    monkeypatch.setattr(restart_broker, "manage_units", fake_manage)

    resp = restart_broker.reset_then_manage(
        "jasper-fanin.service", verb="restart", reason="t", timeout=8.0,
    )

    assert resp == {
        "ok": True, "action": "restart", "units": ["jasper-fanin.service"],
    }
    assert calls == [
        ("jasper-fanin.service", "reset-failed", False,
         units._RESET_TIMEOUT_SEC),
        ("jasper-fanin.service", "restart", True, 8.0),
    ]


def test_manage_units_prefers_broker_over_fallback(broker, monkeypatch):
    """When the broker IS reachable, manage_units uses it and never touches
    the direct path — even as root."""
    sock_path, calls, _ = broker
    monkeypatch.setattr(restart_broker, "DEFAULT_SOCKET_PATH", sock_path)
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    # The root fallback runs the same argv, so a failed broker call must not
    # reach it unseen.
    monkeypatch.setattr(
        restart_broker, "_direct_systemctl",
        lambda *a, **k: pytest.fail("reached the direct systemctl fallback"),
    )
    resp = restart_broker.manage_units("jasper-mux", verb="restart")
    assert resp["ok"] is True
    # Positive proof of provenance: only the broker's reply carries `status`
    # (_direct_systemctl returns ok/action/units/rc/stderr and nothing else).
    assert resp["status"] == "confirmed"
    # Exactly one call, made by the broker (not a fallback duplicate).
    assert calls == [["systemctl", "restart", "--no-block", "jasper-mux.service"]]


# --------------------------------------------------------------------------
# exec-timeout bound: the client's timeout becomes the broker's systemctl
# exec bound (clamped), and the client waits a margin past it — so a blocking
# restart can't outlive the client's wait, and no client can pin a broker
# thread past the hard ceiling.
# --------------------------------------------------------------------------


@pytest.mark.parametrize("raw,expected", [
    (None, restart_broker._DEFAULT_EXEC_TIMEOUT_SEC),    # missing -> default
    ("not-a-number", restart_broker._DEFAULT_EXEC_TIMEOUT_SEC),  # junk -> default
    (0.1, 1.0),                                           # clamped up to the floor
    (12.0, 12.0),                                         # in-range passthrough
    (370.0, restart_broker._EXEC_TIMEOUT_CEILING_SEC),
    (9999, restart_broker._EXEC_TIMEOUT_CEILING_SEC),
])
def test_clamp_exec_timeout_keeps_normal_actions_under_global_ceiling(raw, expected):
    assert restart_broker._clamp_exec_timeout(
        raw,
        verb="restart",
        units=["jasper-grouping-reconcile.service"],
        no_block=False,
    ) == expected


@pytest.mark.parametrize(
    ("verb", "units", "no_block", "expected"),
    [
        (
            "start",
            ["jasper-source-intent-reconcile.service"],
            False,
            restart_broker._SOURCE_INTENT_EXEC_TIMEOUT_CEILING_SEC,
        ),
        (
            "start",
            ["jasper-source-intent-reconcile.service"],
            True,
            restart_broker._EXEC_TIMEOUT_CEILING_SEC,
        ),
        (
            "restart",
            ["jasper-source-intent-reconcile.service"],
            False,
            restart_broker._EXEC_TIMEOUT_CEILING_SEC,
        ),
        (
            "start",
            [
                "jasper-source-intent-reconcile.service",
                "jasper-grouping-reconcile.service",
            ],
            False,
            restart_broker._EXEC_TIMEOUT_CEILING_SEC,
        ),
    ],
)
def test_extended_timeout_requires_exact_blocking_source_intent_start(
    verb,
    units,
    no_block,
    expected,
):
    assert restart_broker._clamp_exec_timeout(
        9999,
        verb=verb,
        units=units,
        no_block=no_block,
    ) == expected


@requires_peercred
def test_broker_bounds_systemctl_to_client_exec_timeout(tmp_path, monkeypatch):
    """request_restart(timeout=T) makes the broker run systemctl with that
    bound (clamped to the ceiling), so its verdict always lands before the
    client's socket — which waits T + margin — gives up."""
    seen: dict[str, float | None] = {}

    def fake_run(argv, **kwargs):
        seen["timeout"] = kwargs.get("timeout")
        return _FakeProc(returncode=0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(restart_broker, "_allowed_uids", lambda: {os.getuid(), 0})
    sock_path = str(tmp_path / "restart.sock")
    server = restart_broker.start_broker(sock_path)
    try:
        resp = restart_broker.request_restart(
            "jasper-voice.service", verb="restart", no_block=False,
            timeout=7.0, socket_path=sock_path,
        )
        assert resp["ok"] is True
        assert seen["timeout"] == 7.0  # client's timeout became the exec bound

        # A normal over-ceiling request is clamped to the 120-second global
        # bound, not the source-intent exception.
        restart_broker.request_restart(
            "jasper-voice.service", verb="restart", no_block=False,
            timeout=9999, socket_path=sock_path,
        )
        assert seen["timeout"] == restart_broker._EXEC_TIMEOUT_CEILING_SEC

        # The parsed broker request grants the extended bound only to the exact
        # blocking
        # source-intent start shape.
        restart_broker.request_restart(
            "jasper-source-intent-reconcile.service",
            verb="start",
            no_block=False,
            timeout=9999,
            socket_path=sock_path,
        )
        assert seen["timeout"] == (
            restart_broker._SOURCE_INTENT_EXEC_TIMEOUT_CEILING_SEC
        )

        restart_broker.request_restart(
            "jasper-source-intent-reconcile.service",
            verb="start",
            no_block=True,
            timeout=9999,
            socket_path=sock_path,
        )
        assert seen["timeout"] == restart_broker._EXEC_TIMEOUT_CEILING_SEC
    finally:
        server.shutdown()
        server.server_close()


# ---------- _restart_unit: routes through the restart broker ----------
# Regression for the 2026-06-24 jts.local follower reboot: six /grouping/set
# POSTs from the leader in 44 s each restarted jasper-outputd; with no
# reset-failed the 6th tripped outputd's StartLimitBurst and systemd escalated
# to StartLimitAction=reboot, rebooting the Pi from deliberate config churn.
# restart_broker.reset_then_manage now owns that reset-before-restart
# sequencing and the unit/verb allowlist (#4816); these pins cover only that
# reconcile.py wires each call site into it with the right unit/verb/no_block.


@pytest.mark.parametrize(
    ("unit", "no_block", "active_only", "expected_verb"),
    [
        pytest.param(
            "jasper-outputd.service", False, False, "restart",
            id="blocking_restart",
        ),
        pytest.param(
            reconcile_mod.AEC_RECONCILE_UNIT, True, False, "restart",
            id="cross_owner_kick_no_block",
        ),
        pytest.param(
            reconcile_mod.SHAIRPORT_UNIT, False, True, "try-restart",
            id="active_only_try_restart",
        ),
    ],
)
def test_restart_unit_routes_through_broker(
    monkeypatch, unit, no_block, active_only, expected_verb,
):
    """Each call site asks the broker to reset-failed the target FIRST, then
    run the verb/no_block/timeout combination it selected — reconcile.py no
    longer builds a systemctl argv of its own."""
    from jasper.platform import restart_broker as rb

    calls: list[tuple[str, str, bool, float]] = []

    def fake_manage_units(*units, verb="restart", no_block=True, timeout=5.0, **_kw):
        calls.append((units[0], verb, no_block, timeout))
        return {"ok": True}

    monkeypatch.setattr(rb, "manage_units", fake_manage_units)
    assert (
        reconcile_mod._restart_unit(
            unit, no_block=no_block, active_only=active_only,
        )
        is True
    )
    expected_timeout = (
        reconcile_mod._SYSTEMCTL_CONTROL_TIMEOUT_SEC
        if no_block
        else reconcile_mod._SYSTEMCTL_BLOCKING_TIMEOUT_SEC
    )
    assert calls == [
        (unit, "reset-failed", False, units._RESET_TIMEOUT_SEC),
        (unit, expected_verb, no_block, expected_timeout),
    ]


def test_restart_unit_surfaces_broker_refusal(monkeypatch, caplog):
    """A broker-side refusal (crash budget, allowlist, unreachable broker)
    reaches the caller as the same False a direct-systemctl failure used to,
    still observable in the journal."""
    from jasper.platform import restart_broker as rb

    def fake_manage_units(*units, verb="restart", **_kw):
        if verb == "reset-failed":
            return {"ok": True}
        return {"ok": False, "rc": 1, "error": "unit(s) not in allowlist: x"}

    monkeypatch.setattr(rb, "manage_units", fake_manage_units)
    with caplog.at_level("ERROR", logger=reconcile_mod.logger.name):
        assert reconcile_mod._restart_unit("jasper-outputd.service") is False

    fields = event_fields(caplog, "multiroom.reconcile.unit_restart_failed")
    assert fields["unit"] == "jasper-outputd.service"
