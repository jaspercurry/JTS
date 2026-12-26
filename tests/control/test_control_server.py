# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import errno
import json
import logging
import re
import signal
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import pytest

import jasper.peering.daemon as peering_daemon
from jasper.control import peering_supervisor
from jasper.control import server as control_server
from jasper.control.handlers import peering
from jasper.control.handlers import system as system_routes
from jasper.control.handlers.aec import AecRoutes
from jasper.control.handlers.grouping import GroupingRoutes
from jasper.control.handlers.measurement import MeasurementRoutes
from jasper.control.handlers.system import SystemRoutes
from jasper.control.handlers.voice import VoiceRoutes
from jasper.control.handlers.volume import VolumeRoutes
from jasper.control.server import (
    _GET_ROUTES,
    _POST_ROUTES,
    ControlHTTPServer,
    _control_route_allowed_for_install_profile,
    _make_handler,
)
from jasper.grouping import config as grouping_config
from jasper.grouping import effective_role
from jasper.grouping.config import GroupingConfig
from jasper.identity.install_profile import install_profile_has_capability
from jasper.measurement_window import hold as measurement_hold
from jasper.multiroom import household_credential
from jasper.platform.control_client import PEER_RESPONSE_MAX_BYTES, ControlError, ControlResponse
from tests._async_wait import wait_until_sync
from tests._log_events import event_fields, event_records
from tests.control_server_fixtures import (
    _explicit_passive_output_topology,
    _get,
    _grouping_test_setup,
    _isolate_household_secret,
    _post,
    _post_raw,
    _record_broker,
    server_with_coordinator,
    server_with_voice_socket,
)

_IMPORTED_FIXTURES = (
    _explicit_passive_output_topology, _isolate_household_secret, server_with_coordinator, server_with_voice_socket)

REPO_ROOT = Path(__file__).resolve().parents[2]
ROUTES = [(method, path, requires) for method, table in (("GET", _GET_ROUTES), ("POST", _POST_ROUTES))
          for path, (_handler_name, requires) in table.items()]

# --- who may ask: the one guard on every route (ADR-0451) --------------------------

HOSTILE = {
    "cross_origin": ({"Origin": "https://evil.example"}, "origin_not_allowed"),
    "dns_rebinding": ({"Host": "evil.example", "Origin": "http://evil.example"}, "host_not_allowed"),
    "cross_site_fetch": ({"Sec-Fetch-Site": "cross-site"}, "cross_site_request"),
}


@pytest.mark.parametrize("kind", sorted(HOSTILE))
@pytest.mark.parametrize("route", sorted(_POST_ROUTES))
def test_every_post_route_refuses_a_hostile_browser_request(server_with_coordinator, route, kind):
    base, fake = server_with_coordinator
    headers, reason = HOSTILE[kind]
    status, body = _post(f"{base}{route}", {"muted": True}, headers=headers)
    assert (status, body["error"], fake.calls) == (403, reason, [])


@pytest.mark.parametrize("route", sorted(_GET_ROUTES))
def test_every_get_route_refuses_a_rebinding_host(server_with_coordinator, route):
    base, _ = server_with_coordinator
    status, body = _get(f"{base}{route}", headers={"Host": "evil.example"})
    assert (status, body["error"]) == (403, "host_not_allowed")


def test_a_cross_site_read_may_only_ask_for_health(server_with_coordinator, monkeypatch):
    runs = []
    monkeypatch.setattr(system_routes.subprocess, "run", lambda *args, **_kwargs: runs.append(args))
    base, _ = server_with_coordinator
    headers = {"Sec-Fetch-Site": "cross-site"}
    assert _get(f"{base}/healthz", headers=headers) == (200, {"ok": True})
    status, body = _get(f"{base}/system/diagnostics", headers=headers)
    assert (status, body["error"], runs) == (403, "cross_site_request", [])


def test_guards_accept_the_name_identity_env_records(server_with_coordinator, monkeypatch, tmp_path):
    """After an RFC 6762 name conflict the speaker answers only to the name that
    the reconciler wrote."""
    base, fake = server_with_coordinator
    identity = tmp_path / "identity.env"
    identity.write_text("JASPER_IDENTITY_AVAHI_HOSTNAME=kitchen-2.local\n")
    monkeypatch.setenv("JASPER_IDENTITY_FILE", str(identity))
    for host, expected in (("kitchen-2.local", 200), ("evil.example", 403)):
        assert _get(f"{base}/healthz", headers={"Host": host})[0] == expected
        assert _post(f"{base}/volume/adjust", {"delta_percent": 1}, headers={"Host": host})[0] == expected
    assert [call for call in fake.calls if call[0] == "adjust"] == [("adjust", 1)]


def test_a_page_of_the_speaker_itself_may_write(server_with_coordinator):
    base, fake = server_with_coordinator
    status, body = _post(f"{base}/volume/adjust", {"delta_percent": 1}, headers={"Origin": base})
    assert (status, body["percent"], fake.calls[0]) == (200, 61, ("adjust", 1))


def test_a_request_that_no_route_can_take(server_with_coordinator):
    base, fake = server_with_coordinator
    assert _get(f"{base}/nope")[0] == 404
    status, body = _post_raw(f"{base}/volume/adjust", b'{"x":"' + b"a" * control_server.CONTROL_MAX_POST_BYTES + b'"}')
    assert (status, body["error"], fake.calls) == (413, "request_body_too_large", [])
    fake.fail_next = True
    status, body = _post(f"{base}/volume/adjust", {"delta_percent": -10})
    assert status == 502 and body["error"]


# These take no field, so they never read a body.
BODYLESS = {
    "/transport/toggle", "/transport/next", "/transport/previous", "/session/end", "/aec/commission",
    "/aec/firmware/update", "/system/restart/voice", "/system/restart/audio", "/system/reboot", "/system/poweroff"}


def _post_part_of_a_body(base, route, sent, length):
    with socket.create_connection(("127.0.0.1", int(base.rsplit(":", 1)[1])), timeout=5) as client:
        client.sendall(f"POST {route} HTTP/1.0\r\nHost: 127.0.0.1\r\nContent-Length: {length}\r\n\r\n".encode() + sent)
        client.shutdown(socket.SHUT_WR)
        answer = client.makefile("rb").read()
    return int(answer.split()[1]), json.loads(answer.split(b"\r\n\r\n", 1)[1])


@pytest.mark.parametrize(("sent", "length", "code"), [
    (b'{"enabled": false}', 40, "incomplete_body"), (b'{"muted": tru', 13, "invalid_json"), (b"[]", 2, "non_object")])
@pytest.mark.parametrize("route", sorted(set(_POST_ROUTES) - BODYLESS))
def test_a_broken_body_changes_nothing(server_with_coordinator, monkeypatch, tmp_path, route, sent, length, code):
    """An empty body has a meaning on some routes: it toggles the mute."""
    base, fake = server_with_coordinator
    env, kicks = _grouping_test_setup(monkeypatch, tmp_path)
    broker = _record_broker(monkeypatch)
    status, body = _post_part_of_a_body(base, route, sent, length)
    assert (status, body["code"]) == (400, code)
    assert (fake.calls, broker, env.exists(), kicks) == ([], [], False, [])


@pytest.mark.parametrize(("request_", "status", "lines"), [
    # An open home page reads /volume each 500 ms.
    (lambda base: _get(f"{base}/volume"), 200, 0),
    (lambda base: _get(f"{base}/volume", headers={"Host": "evil.example"}), 403, 1),
    (lambda base: _post(f"{base}/volume/set", {"percent": 40}), 200, 1),
], ids=["read", "refused-read", "write"])
def test_the_access_log_skips_only_a_read_that_worked(server_with_coordinator, caplog, request_, status, lines):
    with caplog.at_level("INFO", logger="jasper.control.server"):
        assert request_(server_with_coordinator[0])[0] == status
    assert len([record for record in caplog.records if record.levelno == logging.INFO]) == lines


# --- which routes a speaker has ----------------------------------------------------------


@pytest.mark.parametrize("profile", ["full", "streambox"])
@pytest.mark.parametrize(
    ("method", "path", "requires"),
    # The last two are routes of the other method: the gate lets them pass, and
    # the dispatch answers 404.
    [*ROUTES, ("POST", "/mic", None), ("GET", "/session/start", None)])
def test_route_allowed_iff_the_profile_grants_its_capability(profile, method, path, requires):
    assert _control_route_allowed_for_install_profile(profile, method=method, path=path) is (
        requires is None or install_profile_has_capability(profile, requires))


def test_shipped_grants_refuse_a_streambox_exactly_the_mic_and_aec_routes():
    """The measurement pages and the assistant's routes work there (ADR-0363)."""
    routes = {(method, path) for method, path, _ in ROUTES}
    allowed = {(method, path) for method, path in routes
               if _control_route_allowed_for_install_profile("streambox", method=method, path=path)}
    assert routes - allowed == {(method, path) for method, path in routes if path.split("/")[1] in ("mic", "aec")}
    assert allowed >= {
        ("GET", "/measurement"), ("POST", "/measurement/hold"), ("POST", "/measurement/release"),
        ("POST", "/session/start"), ("POST", "/cue/play"), ("POST", "/system/restart/voice")}


def test_the_server_applies_the_grants_of_its_own_profile(monkeypatch, server_with_coordinator):
    monkeypatch.setattr(control_server, "read_install_profile", lambda: "streambox")
    base, _ = server_with_coordinator
    assert _get(f"{base}/healthz") == (200, {"ok": True})
    assert _get(f"{base}/mic")[0] == 404
    assert _get(f"{base}/grouping")[0] != 404


def test_control_route_bodies_stay_partitioned_by_concern() -> None:
    """Dispatch and the guard are central; each route body has one owner."""
    concerns = (VolumeRoutes, VoiceRoutes, AecRoutes, GroupingRoutes, MeasurementRoutes, SystemRoutes)
    for body in {body for table in (_GET_ROUTES, _POST_ROUTES) for body, _requires in table.values()}:
        assert len([cls for cls in concerns if body in cls.__dict__.values()]) == 1, body


# --- the server itself -----------------------------------------------------------------------


def test_control_http_server_sheds_when_worker_cap_is_full():
    entered, release = threading.Event(), threading.Event()

    class BlockingHandler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            return None

        def do_GET(self):
            entered.set()
            assert release.wait(timeout=2)
            body = b'{"ok":true}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ControlHTTPServer(("127.0.0.1", 0), BlockingHandler, max_workers=1, request_timeout_sec=1.0)
    http_thread = threading.Thread(target=server.serve_forever, daemon=True)
    http_thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    first: list[tuple[int, dict]] = []
    client = threading.Thread(target=lambda: first.append(_get(f"{base}/first")), daemon=True)
    try:
        client.start()
        assert entered.wait(timeout=1)
        status, body = _get(f"{base}/second")
        assert (status, body["error"], body["retry_after"]) == (429, "server_overloaded", 1)
        release.set()
        client.join(timeout=2)
        assert first == [(200, {"ok": True})]
    finally:
        release.set()
        server.shutdown()
        server.server_close()
        http_thread.join(timeout=2)


def test_a_route_that_raises_answers_500(monkeypatch, caplog):
    def fail():
        raise LookupError("boom")

    monkeypatch.setattr(measurement_hold, "snapshot", fail)
    server = ControlHTTPServer(("127.0.0.1", 0), _make_handler("/nonexistent.sock"))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        assert _get(f"http://127.0.0.1:{server.server_port}/measurement")[0] == 500
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
    assert event_fields(caplog, "web.request_failed")["error"] == "LookupError"


def test_control_http_server_coalesces_overload_logs(caplog):
    now = 100.0
    server = ControlHTTPServer(
        ("127.0.0.1", 0), BaseHTTPRequestHandler, overload_log_interval_sec=5.0, clock=lambda: now)
    try:
        with caplog.at_level("WARNING", logger="jasper.control.server"):
            for port in (1001, 1002, 1003):
                server._log_overloaded(("127.0.0.1", port))
            now = 105.1
            server._log_overloaded(("127.0.0.1", 1004))
    finally:
        server.server_close()
    messages = [record.getMessage() for record in event_records(caplog, "control.overloaded")]
    assert [re.search(r"suppressed=(\d+)", message)[1] for message in messages] == ["0", "2"]


class _Heartbeat:
    bumps = 0

    def bump(self):
        self.bumps += 1


def test_the_accept_loop_drives_the_watchdog_heartbeat():
    """A loop that hangs must stop the pats that WatchdogSec waits for."""
    server = ControlHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=0.01), daemon=True)
    try:
        server.service_actions()  # A run with no heartbeat has nothing to drive.
        server.heartbeat = _Heartbeat()
        server.service_actions()
        assert server.heartbeat.bumps == 1
        thread.start()
        wait_until_sync(lambda: server.heartbeat.bumps >= 4)
    finally:
        if thread.ident is not None:
            server.shutdown()
            thread.join(timeout=2.0)
        server.server_close()


def test_control_unit_declares_notify_watchdog():
    """The other half of the heartbeat: with only one of them the unit hangs at
    its start, or nobody reads the pats."""
    unit = (REPO_ROOT / "deploy" / "systemd" / "jasper-control.service").read_text()
    assert re.findall(r"^Type=(\w+)$", unit, re.M) == ["notify"]
    assert re.search(r"^WatchdogSec=\d+s?$", unit, re.M)


def test_sigterm_handler_requests_shutdown_from_helper_thread():
    seen, names = threading.Event(), []

    class Server:
        def shutdown(self):
            names.append(threading.current_thread().name)
            seen.set()

    restore = control_server._install_sigterm_shutdown(Server())
    try:
        signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
        assert seen.wait(timeout=2)
    finally:
        restore()
    assert names == ["control-sigterm-shutdown"]


# --- the peering daemon inside it --------------------------------------------------------------


@pytest.fixture
def peering_box(monkeypatch):
    """Peering is on; returns the journal of a daemon whose first starts fail as
    many times as ``failures`` says."""
    monkeypatch.setattr(peering_supervisor.peering_config, "read_state", lambda: {"JASPER_PEERING": "on"})
    monkeypatch.setattr(peering_supervisor.peering_config, "load_config", lambda: None)
    monkeypatch.setattr(peering_supervisor, "_peering_task", None)
    monkeypatch.setattr(peering_supervisor, "_PEERING_RETRY_INTERVAL_SEC", 0.01)
    monkeypatch.setattr(peering_supervisor, "_PEERING_RETRY_JITTER_SEC", 0.0)

    class Journal(list):
        failures = 0

    journal = Journal()

    class Daemon:
        def __init__(self, _cfg):
            pass

        async def start(self):
            journal.append("start")
            if journal.count("start") <= journal.failures:
                raise OSError(errno.ENODEV, "No such device")

        async def stop(self):
            journal.append("stop")

    monkeypatch.setattr(peering_daemon, "PeeringDaemon", Daemon)
    yield journal
    peering_supervisor.stop_peering_daemon(timeout=1)


def test_peering_off_starts_nothing(peering_box, monkeypatch):
    monkeypatch.setattr(peering_supervisor.peering_config, "read_state", lambda: {"JASPER_PEERING": "off"})
    peering_supervisor.start_peering_daemon_if_enabled()
    assert peering_supervisor._peering_task is None


@pytest.mark.parametrize("wait_for_start", [True, False])
def test_the_peering_daemon_has_stopped_when_the_stop_returns(peering_box, wait_for_start):
    """Also when the stop comes before the loop ran the start at all, and then
    it must not wait out its whole budget."""
    peering_supervisor.start_peering_daemon_if_enabled()
    if wait_for_start:
        wait_until_sync(lambda: "start" in peering_box)
    began = time.monotonic()
    peering_supervisor.stop_peering_daemon(timeout=5)
    assert time.monotonic() - began < 1.0
    assert peering_supervisor._peering_task is None
    if wait_for_start:
        assert peering_box == ["start", "stop"]


def test_peering_start_failure_retries_without_restart(peering_box):
    peering_box.failures = 2
    peering_supervisor.start_peering_daemon_if_enabled()
    wait_until_sync(lambda: len(peering_box) >= 3)
    time.sleep(0.05)
    assert peering_box == ["start"] * 3
    assert peering_supervisor._peering_task is not None


# --- a bonded follower acts on the pair ----------------------------------------------------------

LEADER = "jts.local"
BOOT_ID = "11111111-1111-4111-8111-111111111111"


def _bond(**overrides) -> GroupingConfig:
    return GroupingConfig(**{
        "enabled": True, "role": "follower", "channel": "right", "bond_id": "bond-1", "leader_addr": LEADER,
        "buffer_ms": 400, "codec": "flac", "error": None, **overrides})


@pytest.mark.parametrize(("bond", "landed_solo", "expected"), [
    (_bond(), False, LEADER),
    (_bond(role="leader", leader_addr=""), False, None),
    (_bond(enabled=False), False, None),
    (_bond(error="broken"), False, None),
    (_bond(leader_addr=""), False, None),
    # The reconciler refused the bond, so this speaker plays alone.
    (_bond(), True, None),
], ids=["follower", "leader", "off", "broken", "no-leader", "refused"])
def test_only_an_active_follower_has_a_leader_to_ask(monkeypatch, bond, landed_solo, expected):
    monkeypatch.setattr(grouping_config, "load_config", lambda *_args, **_kwargs: bond)
    monkeypatch.setattr(effective_role, "read_current_boot_id", lambda: BOOT_ID)
    monkeypatch.setattr(effective_role, "read_effective_role_status", lambda: {
        "requested_fingerprint": effective_role.grouping_request_fingerprint(bond),
        "local_sources_allowed": True, "boot_id": BOOT_ID} if landed_solo else {})
    assert peering.pair_follower_leader_addr() == expected


@pytest.fixture
def follower(monkeypatch, server_with_coordinator):
    """This speaker is a follower; the leader answers ``follower.answer``."""
    class Follower:
        base, local = server_with_coordinator
        asked: list
        answer: ControlResponse | Exception = ControlResponse(200, b'{"db": -15.0, "percent": 70, "muted": false}')

    def request(method, path, **kwargs):
        Follower.asked.append((method, path, kwargs))
        if isinstance(Follower.answer, Exception):
            raise Follower.answer
        return Follower.answer

    Follower.asked = []
    monkeypatch.setattr(peering, "pair_follower_leader_addr", lambda: LEADER)
    monkeypatch.setattr(peering, "_pair_request", request)
    return Follower


@pytest.mark.parametrize(("path", "body"), [
    ("/volume", None), ("/volume/set", {"percent": 35}), ("/transport/toggle", {}), ("/source/select", {"source": "airplay"})])
def test_a_follower_sends_an_action_on_the_pair_to_its_leader(follower, path, body):
    """Its own volume does nothing, and its source services are stopped."""
    status, answer = _get(follower.base + path) if body is None else _post(follower.base + path, body)
    assert (status, answer) == (200, {"db": -15.0, "percent": 70, "muted": False, "pair_leader": LEADER})
    assert follower.local.calls == []
    [(method, asked, sent)] = follower.asked
    assert (method, asked) == ("GET" if body is None else "POST", path)
    assert (sent["data"] and json.loads(sent["data"])) == body
    port = follower.base.rsplit(":", 1)[1]
    # A leader that sends without end must not be read whole.
    assert {key: value for key, value in sent.items() if key != "data"} == {
        "base_url": f"http://{LEADER}:{port}", "headers": {"X-JTS-Pair-Forwarded": "1"}, "timeout": 2.5,
        "max_bytes": PEER_RESPONSE_MAX_BYTES}


@pytest.mark.parametrize(("answer", "status", "error"), [
    (ControlError("no route to host"), 502, None),
    (ControlResponse(200, b"not json"), 502, None),
    # A leader that answers is not unreachable: its verdict is passed on.
    (ControlResponse(400, b'{"error": "refused"}'), 400, "refused"),
    (ControlResponse(500, b"not json"), 500, None),
], ids=["unreachable", "bad-answer", "refused", "refused-without-json"])
def test_a_forward_that_fails_names_the_leader(follower, answer, status, error):
    follower.answer = answer
    for got, body in (_get(f"{follower.base}/volume"), _post(f"{follower.base}/volume/set", {"percent": 35})):
        assert (got, body["pair_leader"], set(body)) == (status, LEADER, {"error", "pair_leader"})
        assert body["error"] if error is None else body["error"] == error
    assert follower.local.calls == []


def test_a_follower_does_not_forward_a_body_that_is_cut_short(follower):
    """The leader would read no body as a toggle of the mute."""
    status, body = _post_part_of_a_body(follower.base, "/volume/mute", b"", 2)
    assert (status, body["code"], follower.asked, follower.local.calls) == (400, "incomplete_body", [], [])


@pytest.mark.parametrize("ask", [
    lambda url, headers: _get(f"{url}/volume", headers=headers),
    lambda url, headers: _post(f"{url}/volume/set", {"percent": 1}, headers=headers)], ids=["get", "post"])
def test_two_followers_do_not_send_a_request_round_and_round(follower, ask):
    status, body = ask(follower.base, {"X-JTS-Pair-Forwarded": "1"})
    assert (status, body["pair_leader"], set(body), follower.asked) == (502, LEADER, {"error", "pair_leader"}, [])


def test_the_microphone_of_a_follower_is_parked_and_not_offline(follower):
    parked = {"status": "parked", "reason": "bonded_follower", "available": False, "pair_leader": LEADER}
    status, body = _get(f"{follower.base}/mic")
    assert (status, body["muted"], bool(body["message"])) == (200, True, True)
    assert body.items() >= parked.items()
    status, body = _post(f"{follower.base}/mic/mute", {"muted": True})
    assert status == 409 and body["error"]
    assert body.items() >= parked.items()


# --- the household secret on /grouping/set ---------------------------------------------------------


@pytest.mark.parametrize(("stored", "presented", "status", "stored_after"), [
    ("ours", "ours", 200, "ours"),
    ("ours", None, 403, "ours"),
    ("ours", "wrong", 403, "ours"),
    # The secret comes over the route that it guards, so a speaker with none
    # takes the first one. This also mends a speaker whose file was lost.
    (None, "first", 200, "first"),
    (None, None, 200, ""),
], ids=["member", "stranger", "wrong", "first-bond", "never-bonded"])
def test_a_bond_needs_the_household_secret_once_there_is_one(
        monkeypatch, tmp_path, server_with_coordinator, stored, presented, status, stored_after):
    secret = tmp_path / "household_secret"
    if stored:
        secret.write_text(f"{stored}\n")
    monkeypatch.setattr(household_credential, "SECRET_FILE", str(secret))
    env, kicks = _grouping_test_setup(monkeypatch, tmp_path)
    url = f"{server_with_coordinator[0]}/grouping/set"
    headers = {"X-JTS-Household": presented} if presented else {}

    got, body = _post(url, {"enabled": True, "role": "leader", "channel": "left", "bond_id": "x"}, headers=headers)

    assert (got, household_credential.current()) == (status, stored_after)
    if status == 403:
        assert body["error"] == "household_credential_required"
        assert (env.exists(), kicks) == (False, [])
        return
    # From here on the gate asks for it, and the member who leaves clears it.
    if stored_after:
        assert _post(url, {"enabled": False})[0] == 403
    assert _post(url, {"enabled": False}, headers=headers)[0] == 200
    assert household_credential.is_paired() is False
