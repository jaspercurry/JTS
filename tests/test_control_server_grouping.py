# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""GET /grouping and POST /grouping/set, on a real control server and a real
grouping.env; the reconciler kick is recorded."""

from __future__ import annotations

import json
import logging

import pytest

from jasper.active_speaker import applied_tune
from jasper.control.handlers import grouping
from jasper.multiroom.runtime_balance import LiveTrimApplyResult
from jasper.multiroom.state import parse_grouping_response
from jasper.output.topology_store import save_output_topology
from jasper.platform.control_client import PEER_RESPONSE_MAX_BYTES
from jasper.platform.env_file import parse_env_mapping
from tests.active_speaker_fixtures import mono_output_topology
from tests.control_server_fixtures import (
    _explicit_passive_output_topology,
    _get,
    _grouping_test_setup,
    _isolate_household_secret,
    _post,
    server_with_coordinator,
)

_IMPORTED_FIXTURES = (_explicit_passive_output_topology, _isolate_household_secret, server_with_coordinator)

KICK = ["/usr/local/sbin/jasper-grouping-reconcile-kick"]
LEADER = {"enabled": True, "role": "leader", "channel": "left", "bond_id": "living-room", "leader_addr": ""}
FOLLOWER = {"enabled": True, "role": "follower", "channel": "right", "bond_id": "living-room", "leader_addr": "jts.local"}
NOT_READY = {"active": True, "configured": False, "grouping_allowed": False, "detail": "Finish the crossover first."}


@pytest.fixture
def box(monkeypatch, tmp_path, server_with_coordinator):
    """The control server of one speaker."""
    base, _coordinator = server_with_coordinator

    class Box:
        env, kicks = _grouping_test_setup(monkeypatch, tmp_path)

        def get(self):
            return _get(f"{base}/grouping")

        def set(self, body):
            return _post(f"{base}/grouping/set", body)

        def settings(self) -> dict[str, str]:
            text = self.env.read_text() if self.env.exists() else ""
            return {key.removeprefix("JASPER_GROUPING").lstrip("_"): value for key, value in parse_env_mapping(text).items()}

        def setup_is(self, status):
            def read(**_kwargs):
                if isinstance(status, Exception):
                    raise status
                return status
            monkeypatch.setattr(grouping, "read_active_speaker_setup_status", read)

        def state_is(self, state):
            def read():
                if isinstance(state, Exception):
                    raise state
                return state
            monkeypatch.setattr(grouping, "read_grouping_state", read)

    return Box()


@pytest.mark.parametrize("launch_fails", [False, True])
def test_grouping_kick_event_reports_only_successful_spawn(monkeypatch, caplog, launch_fails):
    def spawn(*_args, **_kwargs):
        if launch_fails:
            raise OSError("unavailable")

    monkeypatch.setattr(grouping.subprocess, "Popen", spawn)
    monkeypatch.setenv("JASPER_LOG_JSON", "1")
    with caplog.at_level(logging.INFO):
        if launch_fails:
            with pytest.raises(OSError):
                grouping._kick_grouping_reconciler()
        else:
            grouping._kick_grouping_reconciler()
    events = [json.loads(record.message) for record in caplog.records]
    assert events == ([] if launch_fails else [{"event": "grouping.reconciler_kick"}])


# --- POST /grouping/set -----------------------------------------------------------


@pytest.mark.parametrize(("body", "written"), [
    (LEADER, {"": "on", "ROLE": "leader", "CHANNEL": "left", "BOND_ID": "living-room", "LEADER_ADDR": ""}),
    (FOLLOWER, {"": "on", "ROLE": "follower", "CHANNEL": "right", "BOND_ID": "living-room", "LEADER_ADDR": "jts.local"}),
    ({"enabled": False}, {"": "off", "ROLE": "", "CHANNEL": "", "BOND_ID": "", "LEADER_ADDR": ""}),
], ids=["leader", "follower", "unpair"])
def test_a_role_is_written_and_the_reconciler_applies_it(box, body, written):
    status, answer = box.set(body)
    assert status == 200
    assert answer == {"ok": True, "enabled": False, "role": "", "channel": "", "bond_id": "", "leader_addr": "",
                      "reconciler_kicked": True, **body}
    assert box.settings() == written
    assert box.kicks == [KICK]


def test_an_unpair_right_after_a_pair_is_applied_at_once(box):
    box.set(LEADER)
    assert box.set({"enabled": False})[0] == 200
    assert box.settings()[""] == "off"
    assert box.kicks == [KICK, KICK]


def test_a_speaker_that_is_not_set_up_can_leave_a_bond_but_not_join_one(box):
    box.setup_is(NOT_READY)
    # The preflight of the other speaker and the write guard give one verdict.
    assert box.get()[1]["readiness"] == {"allowed": False, "detail": NOT_READY["detail"]}
    assert box.set(LEADER) == (409, {"error": NOT_READY["detail"], "active_speaker_setup": NOT_READY})
    assert (box.settings(), box.kicks) == ({}, [])
    assert box.set({"enabled": False})[0] == 200
    assert (box.settings()[""], box.kicks) == ("off", [KICK])


@pytest.mark.parametrize("body", [
    # Nothing may stand for "leave the bond" but a plain false.
    {}, {**LEADER, "enabled": "yes"},
    {**LEADER, "role": "boss"},
    {**FOLLOWER, "leader_addr": ""},
    {**LEADER, "left_delay_ms": -0.1},
    # A trim only takes away.
    {**FOLLOWER, "trim_db": 1.5},
    # An address outside the household network, also in a request to leave: the
    # roster on disk is the list of speakers that an unbond goes to.
    {**LEADER, "peer_addr": "8.8.8.8"},
    {**LEADER, "roster": [{"addr": "8.8.8.8", "name": "x", "channel": "right"}]},
    {"enabled": False, "roster": [{"addr": "8.8.8.8", "name": "x", "channel": "right"}]},
], ids=["no-enabled", "enabled-text", "role", "no-leader", "delay", "gain", "peer", "roster", "roster-on-leave"])
def test_a_request_that_the_config_rules_refuse_changes_nothing(box, body):
    status, answer = box.set(body)
    assert status == 400 and answer["error"]
    assert (box.settings(), box.kicks) == ({}, [])


@pytest.mark.parametrize(("field", "value", "message"), [
    ("trim_db", "loud", "trim_db must be a number"),
    ("client_latency_ms", "soon", "client_latency_ms must be an integer"),
    ("client_latency_ms", float("inf"), "client_latency_ms must be an integer"),
    ("left_delay_ms", {}, "left_delay_ms must be a number"),
    ("right_delay_ms", None, "right_delay_ms must be a number"),
    ("roster", "nope", "roster must be a list"),
])
def test_grouping_set_optional_field_invalid_type_returns_exact_400(box, field, value, message):
    assert box.set({"enabled": False, field: value}) == (400, {"error": message})
    assert (box.settings(), box.kicks) == ({}, [])


@pytest.mark.parametrize(("fields", "written"), [
    ({"trim_db": -2.5}, {"TRIM_DB": "-2.5"}),
    ({"client_latency_ms": 11, "left_delay_ms": 1.25, "right_delay_ms": 0.5},
     {"CLIENT_LATENCY_MS": "11", "LEFT_DELAY_MS": "1.250", "RIGHT_DELAY_MS": "0.500"}),
    # Python's own conversion is the rule for a number.
    ({"trim_db": False, "client_latency_ms": 2.9, "left_delay_ms": "1.25", "right_delay_ms": True},
     {"TRIM_DB": "0.0", "CLIENT_LATENCY_MS": "2", "LEFT_DELAY_MS": "1.250", "RIGHT_DELAY_MS": "1.000"}),
    ({"peer_addr": "192.168.1.9", "peer_name": "JTS3"}, {"PEER_ADDR": "192.168.1.9", "PEER_NAME": "JTS3"}),
    ({"roster": [{"addr": "192.168.1.7", "name": "Right", "channel": "right"},
                 {"addr": "10.0.0.8", "name": "Den", "channel": "mono"}]},
     {"ROSTER": "192.168.1.7|Right|right,10.0.0.8|Den|mono"}),
], ids=["trim", "timing", "coerced", "peer", "roster"])
def test_an_optional_field_stays_when_a_later_request_leaves_it_out(box, fields, written):
    """A role swap never sends the balance or the roster, and must keep them."""
    structure = {"", "ROLE", "CHANNEL", "BOND_ID", "LEADER_ADDR"}
    for body in ({**LEADER, **fields}, LEADER):
        assert box.set(body)[0] == 200
        assert {key: value for key, value in box.settings().items() if key not in structure} == written


def test_an_empty_roster_or_peer_clears_the_one_on_disk(box):
    """So that a role change leaves no old roster behind."""
    box.set({**LEADER, "peer_addr": "192.168.1.9", "peer_name": "JTS3",
             "roster": [{"addr": "192.168.1.7", "name": "Right", "channel": "right"}]})
    assert box.set({**LEADER, "peer_addr": "", "peer_name": "", "roster": []})[0] == 200
    assert {key: box.settings()[key] for key in ("PEER_ADDR", "PEER_NAME", "ROSTER")} == {
        "PEER_ADDR": "", "PEER_NAME": "", "ROSTER": ""}


@pytest.mark.parametrize("applied", [True, False])
def test_a_change_of_the_trim_alone_is_applied_live(monkeypatch, box, applied):
    """The reconciler restarts the stream, so it is only the way back."""
    box.set({**FOLLOWER, "trim_db": 0.0})
    box.kicks.clear()
    live = []

    async def apply(trim_db, *, cfg):
        live.append((trim_db, cfg.role, cfg.channel))
        return LiveTrimApplyResult(applied, "outputd", trim_db, "" if applied else "socket down")

    monkeypatch.setattr(grouping, "apply_live_grouping_trim", apply)
    status, answer = box.set({**FOLLOWER, "trim_db": -3.0})
    assert status == 200
    assert answer["live_apply"] == {"applied": applied, "mode": "outputd", "trim_db": -3.0,
                                    **({} if applied else {"detail": "socket down"})}
    assert (answer["reconciler_kicked"], box.kicks) == (not applied, [] if applied else [KICK])
    assert live == [(-3.0, "follower", "right")]
    assert box.settings()["TRIM_DB"] == "-3.0"


# --- GET /grouping -------------------------------------------------------------------


READY = {"active": False, "grouping_allowed": True}
STATE = {"enabled": True, "role": "leader", "channel": "left", "bond_id": "living-room", "leader_addr": "",
         "buffer_ms": 1000, "codec": "flac", "error": None}


@pytest.mark.parametrize(("state", "setup", "grouping_block", "readiness"), [
    (STATE, READY, STATE, {"allowed": True, "detail": "ready"}),
    # Each half that cannot be read is null, which is no answer about it.
    (RuntimeError("no state"), READY, None, {"allowed": True, "detail": "ready"}),
    (STATE, RuntimeError("no setup"), STATE, None),
    # Another speaker reads this answer into a small buffer.
    (STATE, {**NOT_READY, "diagnostics": "x" * PEER_RESPONSE_MAX_BYTES}, STATE,
     {"allowed": False, "detail": NOT_READY["detail"]}),
], ids=["ready", "no-state", "no-setup", "not-ready"])
def test_the_read_gives_the_bond_and_the_readiness_and_nothing_else(box, state, setup, grouping_block, readiness):
    box.state_is(state)
    box.setup_is(setup)
    status, body = box.get()
    assert (status, body) == (200, {"grouping": grouping_block, "readiness": readiness})
    assert len(json.dumps(body).encode()) < PEER_RESPONSE_MAX_BYTES // 8
    # What the speaker that sends an unbond makes of this answer.
    assert parse_grouping_response(body) == grouping_block


def test_grouping_get_does_not_compile_an_active_speakers_tune(monkeypatch, box):
    """The home page polls this route every 10 s."""
    compiled = []
    monkeypatch.setattr(applied_tune, "compile_commissioning_profile", lambda **_kwargs: compiled.append(1) or {})
    save_output_topology(mono_output_topology(topology_name="Bench mono"))
    status, body = box.get()
    assert (status, body["readiness"]["allowed"], compiled) == (200, False, [])
