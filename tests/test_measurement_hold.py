# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""jasper-control's measurement hold — the measurement window's third lease."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from jasper.active_speaker import session_volume_plan as svp
from jasper.control import state_aggregate, volume_ops
from jasper.control.server import _make_handler
from jasper.measurement_window import hold as mh
from jasper.measurement_window import window as coordinator
from jasper.measurement_window.window import (
    MEASUREMENT_HOLD_COMMAND_TIMEOUT_SEC,
    MEASUREMENT_LEASE_REFRESH_SEC,
    MEASUREMENT_LEASE_RETRY_SEC,
    MeasurementWindowError,
    measurement_window,
)
from jasper.multiroom import household_credential
from jasper.output.topology_store import save_output_topology
from jasper.platform import control_client
from tests._async_wait import wait_signalled
from tests._log_events import event_fields, event_records
from tests.active_speaker_fixtures import _full_range_stereo
from tests.control_server_fixtures import FakeCoordinator

ME, OTHER = "seat-level", "correction-measurement"
IDLE = {"active": False, "owner": None, "expires_in_s": None, "held_for_s": None}


# --- the registrar: TTL, renewal, owner scoping --------------------------------------


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def hold(clock) -> mh.MeasurementHold:
    return mh.MeasurementHold(clock=clock)


def test_a_hold_lives_as_long_as_it_is_renewed(hold, clock):
    """A holder that died stops blocking the speaker; a long sweep does not
    un-gate itself. ``held_for_s`` is what shows a stuck hold."""
    assert hold.snapshot() == IDLE
    hold.acquire(ME)
    for _ in range(30):
        clock.t += MEASUREMENT_LEASE_REFRESH_SEC
        hold.acquire(ME)
        assert hold.held() is True
    assert hold.snapshot() == {
        "active": True, "owner": ME, "expires_in_s": mh.MEASUREMENT_HOLD_TTL_SEC,
        "held_for_s": 30 * MEASUREMENT_LEASE_REFRESH_SEC}

    clock.t += mh.MEASUREMENT_HOLD_TTL_SEC - 0.5
    assert hold.held() is True
    clock.t += 1.0
    assert (hold.held(), hold.snapshot()) == (False, IDLE)
    # A holder whose TTL lapsed still finishes its teardown.
    assert hold.release(ME) == IDLE
    assert hold.acquire(OTHER)["owner"] == OTHER
    # Nobody has to look at a lapsed hold before the next one.
    clock.t += mh.MEASUREMENT_HOLD_TTL_SEC + 1.0
    assert hold.acquire(ME)["owner"] == ME


@pytest.mark.parametrize("door", ["acquire", "release"])
def test_another_owner_is_refused_by_name_and_changes_nothing(hold, door):
    """One measurement's teardown never un-gates another's live capture."""
    hold.acquire(OTHER)
    with pytest.raises(mh.MeasurementHoldConflict) as refused:
        getattr(hold, door)(ME)
    assert refused.value.owner == OTHER
    assert OTHER in str(refused.value)
    assert hold.snapshot()["owner"] == OTHER
    assert hold.release(OTHER) == IDLE


def test_the_renewal_cadence_fits_inside_the_hold_ttl():
    assert 0 < MEASUREMENT_LEASE_REFRESH_SEC
    assert (MEASUREMENT_LEASE_REFRESH_SEC + 2 * MEASUREMENT_HOLD_COMMAND_TIMEOUT_SEC + MEASUREMENT_LEASE_RETRY_SEC
            < mh.MEASUREMENT_HOLD_TTL_SEC)


@pytest.mark.parametrize("ending", ["released", "expired"])
def test_both_ends_of_a_hold_report_what_it_refused(hold, clock, caplog, ending):
    with caplog.at_level(logging.DEBUG, logger="jasper"):
        hold.acquire(ME)
        assert [hold.record_refused_write()[:2] for _ in range(2)] == [(ME, True), (ME, False)]
        assert hold.record_declined_observation() == (ME, True)
        if ending == "released":
            hold.release(ME)
        else:
            clock.t += mh.MEASUREMENT_HOLD_TTL_SEC + 1.0
            hold.snapshot()
    fields = event_fields(caplog, f"measurement.hold_{ending}")
    assert (fields["owner"], fields["refused_writes"], fields["declined_observations"]) == (ME, "2", "1")
    assert (hold.record_refused_write(), hold.record_declined_observation()) == (None, None)


# --- the HTTP surface and the fader ------------------------------------------------------


@pytest.fixture(autouse=True)
def _fresh_process_hold(monkeypatch) -> None:
    monkeypatch.setattr(mh, "_hold", mh.MeasurementHold())


class _Control:
    """A real jasper-control on a throwaway port, over a fake fader at 60 %."""

    def __init__(self, port: int) -> None:
        self.base = f"http://127.0.0.1:{port}"
        self.fader = FakeCoordinator(level=60)

    def ask(self, path: str, body: dict | None = None) -> tuple[int, dict]:
        request = urllib.request.Request(
            self.base + path, data=None if body is None else json.dumps(body).encode(),
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=2) as reply:
                return reply.status, json.loads(reply.read())
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read())

    def hold(self, owner: str = ME) -> None:
        assert self.ask("/measurement/hold", {"owner": owner})[0] == 200

    def release(self, owner: str = ME) -> None:
        assert self.ask("/measurement/release", {"owner": owner})[0] == 200

    def airplay_moves(self) -> dict:
        """A sender's slider: observed, so it gets 200 and a flag."""
        status, body = self.ask("/volume/set", {"percent": 91, "source": "airplay"})
        assert status == 200
        return body


@pytest.fixture
def control(monkeypatch, tmp_path):
    monkeypatch.setattr(household_credential, "SECRET_FILE", str(tmp_path / "household_secret"))
    topology_path = tmp_path / "output_topology.json"
    monkeypatch.setenv("JASPER_OUTPUT_TOPOLOGY_PATH", str(topology_path))
    save_output_topology(_full_range_stereo(), topology_path)
    handler = _make_handler("127.0.0.1", 9, "/nonexistent.sock", ha_status_cache=object())
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    control = _Control(server.server_port)

    async def with_coordinator(op, **_kwargs):
        return await op(control.fader)

    monkeypatch.setattr(volume_ops, "with_coordinator", with_coordinator)
    monkeypatch.setattr(volume_ops, "read_volume_state", control.fader.get_volume_state)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield control
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


@pytest.fixture
def unreadable_volume(control, monkeypatch) -> None:
    def explode():
        raise RuntimeError("persistence unreadable")

    monkeypatch.setattr(volume_ops, "read_volume_state", explode)


async def test_the_routes_take_renew_show_and_release_the_hold(control, tmp_path):
    ask = control.ask
    assert ask("/measurement") == (200, {"measurement": IDLE})
    for _ in range(2):
        status, body = ask("/measurement/hold", {"owner": ME})
        assert (status, body["measurement"]["active"], body["measurement"]["owner"]) == (200, True, ME)
    assert ask("/measurement")[1]["measurement"]["owner"] == ME
    state = await state_aggregate.get_state(
        camilla_host="127.0.0.1", camilla_port=1234, voice_socket_path=str(tmp_path / "voice.sock"))
    assert state["measurement"]["owner"] == ME

    for door in ("/measurement/hold", "/measurement/release"):
        assert ask(door, {})[0] == 400
        status, body = ask(door, {"owner": OTHER})
        assert (status, body["owner"], body["measurement"]["owner"]) == (409, ME, ME)
        assert ME in body["error"]
    status, body = ask("/measurement/release", {"owner": ME})
    assert (status, body["measurement"]) == (200, IDLE)


def test_a_held_measurement_declines_source_observed_volume(control):
    control.hold()
    body = control.airplay_moves()
    assert (body["observation_applied"], body["percent"]) == (False, 60)
    assert all(call[0] != "set" for call in control.fader.calls)

    control.release()
    assert control.airplay_moves()["observation_applied"] is True
    assert ("observe", 91) in control.fader.calls


def test_a_declined_state_read_failure_is_a_502(control, unreadable_volume):
    control.hold()
    status, body = control.ask("/volume/set", {"percent": 91, "source": "airplay"})
    assert (status, set(body)) == (502, {"error"})


# An unmute is a level write; a toggle has its direction in the latch.
@pytest.mark.parametrize(("muted", "route", "payload", "kind"), [
    (False, "/volume/set", {"percent": 91}, "set"),
    (False, "/volume/set", {"percent": 42}, "set"),
    (False, "/volume/adjust", {"delta_percent": 25}, "adjust"),
    (False, "/volume/adjust", {"delta_percent": -25}, "adjust"),
    (False, "/volume/mute", {"muted": False}, "unmute"),
    (True, "/volume/mute", {}, "unmute"),
])
def test_every_authoritative_level_write_is_a_409(control, caplog, muted, route, payload, kind):
    if muted:
        control.ask("/volume/mute", {"muted": True})
    control.hold()
    calls = [call for call in control.fader.calls if call[0] != "get"]
    with caplog.at_level(logging.DEBUG, logger="jasper"):
        status, body = control.ask(route, payload)
        control.release()
    assert (status, body["owner"], body["measurement"]["owner"]) == (409, ME, ME)
    assert (control.fader._level, control.fader.is_muted()) == (60, muted)
    assert [call for call in control.fader.calls if call[0] != "get"] == calls
    refusal = event_fields(caplog, "volume.write_refused_measurement_hold")
    assert (refusal["kind"], refusal["owner"]) == (kind, ME)
    released = event_fields(caplog, "measurement.hold_released")
    assert (released["refused_writes"], released["declined_observations"]) == ("1", "0")


@pytest.mark.parametrize("payload", [{}, {"muted": True}])
def test_mute_still_lands_while_held(control, payload):
    """The emergency door, explicit and as a toggle."""
    control.hold()
    status, body = control.ask("/volume/mute", payload)
    assert (status, body["percent"], control.fader.is_muted()) == (200, 0, True)


def test_a_toggle_mutes_when_the_latch_cannot_be_read(control, unreadable_volume):
    """The emergency door fails toward silence."""
    control.hold()
    assert control.ask("/volume/mute", {})[0] == 200
    assert control.fader.is_muted()


@pytest.mark.parametrize(("event", "write"), [
    ("volume.observation_declined", lambda control: control.airplay_moves()),
    ("volume.write_refused_measurement_hold", lambda control: control.ask("/volume/adjust", {"delta_percent": -5})),
])
def test_a_hold_announces_its_first_refusal_once(control, caplog, event, write):
    """A dragged slider repeats; a renewal is the same hold, the next owner a new one."""
    with caplog.at_level(logging.DEBUG, logger="jasper"):
        for owner in (ME, OTHER):
            for _ in range(2):
                control.hold(owner)
                for _ in range(2):
                    write(control)
            control.release(owner)
    assert [record.levelno for record in event_records(caplog, event)] == (
        [logging.INFO] + [logging.DEBUG] * 3) * 2


# --- the window holds it as its third lease --------------------------------------------


HELD = (200, {"measurement": {"active": True, "owner": ME}})
TAKEN = (409, {"error": f"a measurement is already in progress (owner={OTHER})"})


# The replies to the acquires, in order; the last repeats. A window gives back
# only what it may have taken: a release after a 409 would un-gate the other owner.
@pytest.mark.parametrize(("replies", "acquires", "released"), [
    ([HELD], 3, True),
    # jasper-control is away, or its request guard says no: the window opens.
    ([OSError("connection refused")], 1, False),
    ([(403, {"error": "host_not_allowed"})], 1, False),
    # It came back.
    ([OSError("connection refused"), HELD], 2, True),
    # A lost renewal may have landed.
    ([HELD, OSError("connection reset")], 3, True),
    ([HELD, TAKEN], 2, False),
], ids=["renewed", "away", "403", "taken-on-retry", "renewals-lost", "stolen"])
async def test_the_window_renews_the_hold_and_gives_it_back(monkeypatch, replies, acquires, released):
    monkeypatch.setattr(coordinator, "MEASUREMENT_LEASE_REFRESH_SEC", 0.01)
    monkeypatch.setattr(coordinator, "MEASUREMENT_LEASE_RETRY_SEC", 0.01)
    paths: list[str] = []
    reached = asyncio.Event()

    async def command(path: str, body: dict) -> tuple[int, dict]:
        assert body == {"owner": ME}
        paths.append(path)
        if path == "/measurement/release":
            return HELD
        if len(paths) >= acquires:
            reached.set()
        reply = replies[min(len(paths), len(replies)) - 1]
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(coordinator, "_measurement_hold_command", command)
    async with measurement_window(skip_voice_pause=True, skip_music_isolation=True, gate_owner=ME):
        await wait_signalled(reached, "the acquires")
        await asyncio.sleep(0)
    assert paths.count("/measurement/release") == released
    assert (paths[-1] == "/measurement/release") is released


async def test_a_409_refuses_the_window(monkeypatch):
    paths: list[str] = []

    async def command(path: str, _body: dict) -> tuple[int, dict]:
        paths.append(path)
        return TAKEN

    monkeypatch.setattr(coordinator, "_measurement_hold_command", command)
    with pytest.raises(MeasurementWindowError) as refused:
        async with measurement_window(skip_voice_pause=True, skip_music_isolation=True, gate_owner=ME):
            pytest.fail("the window must not open under a conflicting hold")
    assert OTHER in str(refused.value)
    assert paths == ["/measurement/hold"]


# --- the operator door reads one answer --------------------------------------------------


# jasper-control is the authority; the statefile speaks only when it is away,
# and for a volume that was never restored.
@pytest.mark.parametrize(("hold_now", "saved", "refusal"), [
    ({"active": True, "owner": OTHER}, None, "already running"),
    ({"active": False}, "active", None),
    (None, "active", "already running"),
    ({"active": False}, "unresolved", "unresolved"),
])
def test_the_door_refuses_a_live_measurement(tmp_path, monkeypatch, hold_now, saved, refusal):
    state = tmp_path / "session_volume.json"
    if saved:
        state.write_text(json.dumps({
            "kind": svp.STATE_KIND, "schema_version": svp.SCHEMA_VERSION, "status": saved,
            "reason": None if saved == "active" else "restore_unconfirmed", "opened_at": time.time(),
            "wall_clock_ceiling_s": svp.DEFAULT_WALL_CLOCK_CEILING_S, "measurement_volume_db": -20.0,
            "original_main_volume_db": -6.0}), encoding="utf-8")
    monkeypatch.setattr(svp, "read_measurement_hold", lambda: hold_now)
    busy = svp.live_measurement_session(state_path=state, action="leveling")
    assert (busy is None) if refusal is None else (refusal in busy)


def test_read_measurement_hold_distinguishes_unreachable_from_idle(monkeypatch):
    def refused(**_kwargs):
        raise control_client.ControlError("refused")

    monkeypatch.setattr(control_client, "get_measurement", refused)
    assert mh.read_measurement_hold() is None
    monkeypatch.setattr(control_client, "get_measurement", lambda **_kwargs: {"active": False})
    assert mh.read_measurement_hold() == {"active": False}
