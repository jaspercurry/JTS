# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""jasper.multiroom.state: the grouping block of /state and GET /grouping."""
from __future__ import annotations

import json
import socket

import pytest

from jasper.grouping.config import DEFAULT_BUFFER_MS, DEFAULT_CODEC, SNAP_STREAM_ID, load_config
from jasper.grouping.snapfifo import SNAPFIFO
from jasper.multiroom import provision, snapcast_rpc
from jasper.multiroom import state as state_mod
from jasper.multiroom.state import (
    GROUPING_READINESS_KEY,
    GROUPING_RESPONSE_KEY,
    derive_grouping_runtime,
    grouping_response,
    parse_grouping_readiness,
    parse_grouping_response,
    read_grouping_state,
)
from jasper.platform import systemd_probe
from jasper.sound.camilla_yaml import emit_sound_config
from jasper.sound.profile import SoundProfile

SNAPSERVER = "jasper-snapserver.service"
SNAPCLIENT = "jasper-snapclient.service"
MYSELF = socket.gethostname().strip()

LEADER = {"": "on", "ROLE": "leader", "CHANNEL": "left", "BOND_ID": "living-room", "CODEC": "opus"}
FOLLOWER = {"": "on", "ROLE": "follower", "CHANNEL": "right", "BOND_ID": "living-room", "LEADER_ADDR": "192.168.1.50"}
UNFINISHED = {**LEADER, "BOND_ID": ""}


@pytest.fixture
def env(tmp_path):
    """Writes the grouping file; returns its path."""
    def write(keys: dict[str, str]) -> str:
        path = tmp_path / "grouping.env"
        path.write_text("".join(
            f"JASPER_GROUPING{'_' * bool(key)}{key}={value}\n" for key, value in keys.items()))
        return str(path)
    return write


def _client(**facts) -> dict:
    """A snapserver registry row; by default this speaker's own audible client."""
    return {"group_id": "g1", "stream_id": SNAP_STREAM_ID, "name": MYSELF, "connected": True, "muted": False,
            "volume_percent": 100, **facts}


def _read(path: str, *, units: dict | None = None, tap: str = SNAPFIFO, clients: object = (_client(),),
          endpoint: dict | None = None) -> dict:
    """The state of a bond that is healthy but for what the caller breaks."""
    return read_grouping_state(
        path,
        unit_state_reader=lambda names: {name: "active" for name in names} | (units or {}),
        tap_path_reader=lambda: tap,
        stream_clients_reader=lambda: clients,
        endpoint_status_reader=lambda: endpoint or {"active_follower": False, "blocked_reason": ""})


# --- the declared config ----------------------------------------------------------


def test_a_missing_file_is_the_disabled_state(tmp_path):
    assert read_grouping_state(str(tmp_path / "nope" / "grouping.env")) == {
        "enabled": False, "role": "", "channel": "stereo", "bond_id": "", "leader_addr": "",
        "buffer_ms": DEFAULT_BUFFER_MS, "codec": DEFAULT_CODEC, "trim_db": 0.0, "left_delay_ms": 0.0,
        "right_delay_ms": 0.0, "peer_addr": "", "peer_name": "", "roster": [], "error": None}


def test_an_enabled_file_is_read_fresh_and_whole(env):
    assert _read(env({"": "off"}))["enabled"] is False
    state = _read(env({**LEADER, "LEFT_DELAY_MS": "1.25", "RIGHT_DELAY_MS": "2.5",
                       "ROSTER": "192.168.1.7|Right|right,192.168.1.8|Den|mono"}))
    assert state.items() >= {
        "enabled": True, "role": "leader", "channel": "left", "bond_id": "living-room", "codec": "opus",
        "left_delay_ms": 1.25, "right_delay_ms": 2.5, "error": None,
        "roster": [{"addr": "192.168.1.7", "name": "Right", "channel": "right"},
                   {"addr": "192.168.1.8", "name": "Den", "channel": "mono"}]}.items()
    assert json.loads(json.dumps(state)) == state
    assert _read(env({key: value for key, value in LEADER.items() if key != "CODEC"}))["codec"] == DEFAULT_CODEC


@pytest.mark.parametrize(("keys", "names"), [(UNFINISHED, "BOND_ID"), ({**LEADER, "CODEC": "mp3"}, "CODEC")])
def test_an_invalid_bond_says_which_key_and_probes_nothing(env, keys, names):
    state = read_grouping_state(env(keys), unit_state_reader=pytest.fail, tap_path_reader=pytest.fail,
                                stream_clients_reader=pytest.fail, endpoint_status_reader=dict)
    assert state["enabled"] is True
    assert names in state["error"]
    assert state["runtime"] == {"health": "invalid", "detail": state["error"], "units": {}}


def test_a_solo_speaker_probes_nothing_and_has_no_extra_block(env, monkeypatch):
    monkeypatch.setattr(provision, "read_provision_status", lambda: {"state": "installing", "detail": "x"})
    state = read_grouping_state(env({"": "off"}), unit_state_reader=pytest.fail, tap_path_reader=pytest.fail,
                                stream_clients_reader=pytest.fail, endpoint_status_reader=pytest.fail)
    assert not {"runtime", "provision", "endpoint", "ring"} & state.keys()
    assert derive_grouping_runtime(load_config(env({"": "off"})), {}) == {
        "health": "off", "detail": "grouping off (solo)", "units": {}}


# --- the health of a bond ----------------------------------------------------------


@pytest.mark.parametrize(("keys", "faults", "health", "names"), [
    (LEADER, {}, "ok", ["leader", "living-room"]),
    # A down unit is the first cause, whatever else is wrong.
    (LEADER, {"units": {SNAPSERVER: "failed"}, "tap": ""}, "degraded", [f"{SNAPSERVER}=failed"]),
    # Nothing feeds the pipe: the units are up and the followers hear silence.
    (LEADER, {"tap": ""}, "degraded", ["jasper-grouping-reconcile"]),
    # Snapcast keeps a group's old stream: connected, green and silent.
    (LEADER, {"clients": [_client(stream_id="default")]}, "degraded", ["default", SNAP_STREAM_ID, MYSELF]),
    (LEADER, {"clients": [_client(muted=True)]}, "degraded", [MYSELF]),
    (LEADER, {"clients": [_client(group_muted=True)]}, "degraded", [MYSELF]),
    (LEADER, {"clients": [_client(volume_percent=0)]}, "degraded", [MYSELF]),
    # The leader must hear itself.
    (LEADER, {"clients": [_client(name="someone-else")]}, "degraded", [MYSELF]),
    (LEADER, {"clients": [_client(connected=False)]}, "degraded", [MYSELF]),
    # What cannot be checked is not healthy.
    (LEADER, {"clients": None}, "degraded", ["snapserver"]),
    # The reconciler binds a disconnected client again; it is no fault now.
    (LEADER, {"clients": [_client(), _client(stream_id="default", name="jts3", connected=False)]}, "ok", []),
    (FOLLOWER, {}, "ok", ["192.168.1.50", "living-room"]),
    (FOLLOWER, {"units": {SNAPCLIENT: "failed"}}, "degraded", ["failed", "192.168.1.50"]),
], ids=["leader", "server-down", "no-producer", "wrong-stream", "muted", "group-muted", "volume-0", "own-client-gone",
        "own-client-off", "rpc-down", "other-off", "follower", "client-down"])
def test_the_health_of_a_bond_and_what_its_detail_names(env, keys, faults, health, names):
    runtime = _read(env(keys), **faults)["runtime"]
    assert runtime["health"] == health
    assert all(name in runtime["detail"] for name in names)
    # A follower runs no server.
    assert {unit: facts["expected"] for unit, facts in runtime["units"].items()
            if unit in (SNAPSERVER, SNAPCLIENT)} == {
        SNAPSERVER: "start" if keys is LEADER else "stop", SNAPCLIENT: "start"}
    assert runtime["units"][SNAPSERVER]["actual"] == faults.get("units", {}).get(SNAPSERVER, "active")


def test_what_was_not_read_is_not_healthy(env):
    unread = derive_grouping_runtime(load_config(env(FOLLOWER)), {})
    assert (unread["health"], unread["units"][SNAPCLIENT]["actual"]) == ("degraded", "unknown")
    units = {SNAPSERVER: "active", SNAPCLIENT: "active"}
    assert derive_grouping_runtime(load_config(env(LEADER)), units)["health"] == "degraded"
    # A caller may leave the registry out.
    assert derive_grouping_runtime(load_config(env(LEADER)), units, leader_tap_path=SNAPFIFO)["health"] == "ok"


def test_a_follower_has_no_pipe_and_no_registry_to_read(env):
    state = read_grouping_state(env(FOLLOWER), unit_state_reader=lambda names: dict.fromkeys(names, "active"),
                                tap_path_reader=pytest.fail, stream_clients_reader=pytest.fail)
    assert state["runtime"]["health"] == "ok"


@pytest.mark.parametrize(("pipe", "health"), [(True, "ok"), (False, "degraded")])
def test_the_pipe_is_read_from_the_config_that_camilla_runs(env, tmp_path, monkeypatch, pipe, health):
    """A real emitted config, so the emitter and the scanner cannot drift."""
    statefile = tmp_path / "statefile.yml"
    monkeypatch.setenv("JASPER_CAMILLA_STATEFILE", str(statefile))
    if pipe:
        config = tmp_path / "grouping_leader.yml"
        config.write_text(emit_sound_config(
            SoundProfile(enabled=False), enable_rate_adjust=False, playback_pipe_path=SNAPFIFO))
        statefile.write_text(f"config_path: {config}\n")
    monkeypatch.setattr(snapcast_rpc, "read_stream_clients_cached", lambda: [_client()])
    state = read_grouping_state(env(LEADER), unit_state_reader=lambda names: dict.fromkeys(names, "active"))
    assert state["runtime"]["health"] == health


def test_real_reader_bounds_its_probe_and_stays_failsoft(monkeypatch):
    # /state must survive a wedged systemd.
    seen: list[float] = []

    def boom(argv, **kwargs):
        seen.append(kwargs["timeout"])
        raise FileNotFoundError("systemctl")

    monkeypatch.setattr(systemd_probe.subprocess, "run", boom)
    units = state_mod.read_unit_active_states([SNAPSERVER, SNAPCLIENT])
    assert units == {SNAPSERVER: "unknown", SNAPCLIENT: "unknown"}
    assert seen == [state_mod._PROBE_TIMEOUT_SEC]


# --- the active endpoint and the install -----------------------------------------------


@pytest.mark.parametrize(("keys", "endpoint", "block"), [
    (FOLLOWER, {"active_follower": True, "blocked_reason": ""}, ("active_crossover", "follower")),
    (LEADER, {"active_follower": False, "active_leader": True, "blocked_reason": ""}, ("active_crossover", "leader")),
    (FOLLOWER, {"active_follower": False, "blocked_reason": ""}, None),
])
def test_an_active_endpoint_says_which_crossover_it_runs(env, keys, endpoint, block):
    state = _read(env(keys), endpoint=endpoint)
    assert state.get("endpoint") == (block and {"mode": block[0], "role": block[1], "blocked_reason": ""})


@pytest.mark.parametrize("reason", [
    "active_content_pcm_busy", "active_content_pcm_unverified",
    "active_endpoint_precheck_error", "active_speaker_topology_unknown",
    "bake_graph_unprovable", "baseline_not_ready", "channel_not_single_box_pick",
    "crossover_graph_unprovable", "crossover_inactive_state_unproven",
    "crossover_not_ready", "crossover_ownership_state_unknown", "crossover_teardown_failed",
    "driver_domain_emit_refused", "graph_unprovable", "snapcast_unavailable",
    "topology_unreadable",
])
def test_refused_endpoint_says_why_in_words(env, reason):
    """The token stays in ``endpoint``; the page shows the words in the detail."""
    joined = _read(env(FOLLOWER))["runtime"]
    state = _read(env(FOLLOWER), endpoint={"active_follower": False, "blocked_reason": reason})
    assert state["endpoint"] == {"mode": "blocked", "role": "", "blocked_reason": reason}
    assert state["runtime"]["detail"] not in ("", joined["detail"])
    assert reason not in state["runtime"]["detail"]
    assert state["runtime"]["health"] == joined["health"]


def test_unfinished_role_change_keeps_the_runtime_fault(env):
    """The in-progress token outlives a failed role change."""
    fault, during = (
        _read(env(LEADER), units={SNAPSERVER: "failed"}, endpoint={"blocked_reason": reason})["runtime"]
        for reason in ("", "role_transition_in_progress"))
    assert fault["health"] == "degraded"
    assert during == fault


def test_provision_block_surfaced_when_installing(env, monkeypatch):
    status = {"state": "installing", "detail": "~1-2 min"}
    monkeypatch.setattr(provision, "read_provision_status", lambda: status)
    assert _read(env(LEADER))["provision"] == status


# --- GET /grouping: one contract for its producer and its consumer -------------------------


def test_grouping_response_parse_roundtrip():
    snapshot = {"enabled": True, "role": "follower", "bond_id": "bond-1", "leader_addr": "jts.local"}
    readiness = {"allowed": True, "detail": "ready"}
    body = grouping_response(snapshot, readiness=readiness)
    assert body == {GROUPING_RESPONSE_KEY: snapshot, GROUPING_READINESS_KEY: readiness}
    assert parse_grouping_response(body) == snapshot
    assert parse_grouping_readiness(body) == readiness


# Unknown, so a failed read never matches a bond id.
@pytest.mark.parametrize("body", [
    grouping_response(None, readiness=None), {}, {GROUPING_RESPONSE_KEY: "x", GROUPING_READINESS_KEY: "x"},
    {GROUPING_READINESS_KEY: {"allowed": "yes", "detail": "ready"}}, {GROUPING_READINESS_KEY: {"allowed": True}},
    "not a dict", None,
])
def test_a_body_that_does_not_say_is_unknown(body):
    assert parse_grouping_response(body) is None
    assert parse_grouping_readiness(body) is None
