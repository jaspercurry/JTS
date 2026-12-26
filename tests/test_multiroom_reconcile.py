# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for jasper.multiroom.reconcile."""

from __future__ import annotations

from jasper.output import topology_store as topology_mod
import dataclasses
import fcntl
import json
import os

import pytest

from jasper.route.ring_assets import (
    RING_ACTIVE_CONTENT_FILE,
    RING_WRITER_LOCK_SUFFIX,
    ring_writer_lock_path,
)
from jasper.grouping.config import local_sources_parked
from tests._bonded_member import bonded_grouping_env
from tests._log_events import event_field_maps, event_fields, event_records
from tests.multiroom_reconcile_fixtures import (
    _disabled,
    _follower,
    _invalid,
    _leader,
    _patch_active_leader,
    _patch_main_io,
)

from jasper.platform import systemd_probe
from jasper.platform.env_load import AIRPLAY_BONDED_EXTRA_DELAY_ENV
from jasper.fanin.coupling import dac_content_lane_marker_armed
from jasper.multiroom import grouping_env as grouping_env_mod
from jasper.multiroom import active_leader_config as alc_mod
from jasper.multiroom import follower_config as fc_mod
from jasper.multiroom import leader_config as leader_config_mod
from jasper.multiroom import provision as provision_mod
from jasper.multiroom import reconcile as reconcile_mod
from jasper.multiroom import snapcast_rpc as snapcast_rpc_mod
from jasper.route.dac_content_ring import DAC_CONTENT_RING_PCM
from jasper.fanin.coupling import DAC_CONTENT_LANE_ENV
from jasper.multiroom.grouping_env import airplay_grouping_env
from jasper.route.grouping_ring import GROUPING_RING_PCM
from jasper.multiroom.reconcile import (
    VOICE_PARK_ENV,
    _write_args_file,
    decide_role,
    main,
)
from jasper.multiroom.reconcile_plan import (
    SNAPCLIENT_UNIT,
    SNAPFIFO,
    SNAPSERVER_UNIT,
    ReconcilePlan,
    UnitIntent,
    assemble_args,
    desired_snapfifo_path,
    plan,
    snapclient_argv,
    snapserver_argv,
)
from jasper.output.topology import OutputTopologyError
from jasper.output.topology_store import save_output_topology


# ---------- one row per bond shape: everything the pure planners derive ----------

SERVER_KEY = "JASPER_SNAPSERVER_ARGS"
CLIENT_KEY = "JASPER_SNAPCLIENT_ARGS"
SOLO_ARGS = f"{SERVER_KEY}=\n{CLIENT_KEY}=\n"


def _server(codec="flac", buffer_ms=400) -> str:
    return (
        f"--stream.source pipe://{SNAPFIFO}?name=jts&mode=create"
        f"&sampleformat=48000:16:2&codec={codec} --stream.buffer {buffer_ms}"
    )


def _client(host, ring, latency=0) -> str:
    return f"--host {host} --latency {latency} --soundcard {ring} --player alsa"


@pytest.mark.parametrize(
    ("cfg", "units", "summary", "server", "host", "latency", "fifo", "airplay"),
    [
        pytest.param(
            _disabled(), ("stop", "stop"), ("solo",), "", None, 0, "", {}, id="solo"),
        pytest.param(
            _invalid(), ("stop", "stop"), ("INVALID", "BOND_ID"), "", None, 0, "", {},
            id="invalid"),
        pytest.param(
            _leader(), ("start", "start"), ("living-room", "left"), _server(),
            "127.0.0.1", 0, SNAPFIFO, {AIRPLAY_BONDED_EXTRA_DELAY_ENV: "0.400000"},
            id="leader"),
        pytest.param(
            _leader(codec="opus", buffer_ms=750), ("start", "start"), (),
            _server("opus", 750), "127.0.0.1", 0, SNAPFIFO,
            {AIRPLAY_BONDED_EXTRA_DELAY_ENV: "0.750000"}, id="leader-opus-750ms"),
        # A stable mDNS handle reaches --host verbatim: snapclient resolves it.
        pytest.param(
            dataclasses.replace(_follower(leader_addr="jts3.local"), client_latency_ms=17),
            ("stop", "start"), ("jts3.local",), "", "jts3.local", 17, "", {},
            id="follower"),
    ],
)
def test_each_bond_shape_derives_one_plan_and_one_argument_set(
    cfg, units, summary, server, host, latency, fifo, airplay,
):
    p = plan(cfg)
    assert [(i.unit, i.desired) for i in p.intents] == list(
        zip((SNAPSERVER_UNIT, SNAPCLIENT_UNIT), units, strict=True))
    assert all(word in p.summary for word in summary)
    for active, ring in ((False, DAC_CONTENT_RING_PCM), (True, GROUPING_RING_PCM)):
        assert assemble_args(cfg, active_endpoint=active) == {
            SERVER_KEY: server,
            CLIENT_KEY: _client(host, ring, latency) if host else "",
        }
    assert desired_snapfifo_path(cfg) == fifo
    assert airplay_grouping_env(cfg) == airplay


def test_a_client_with_no_player_device_names_no_player():
    assert snapclient_argv(_follower(leader_addr="a.local")) == [
        "snapclient", "--host", "a.local", "--latency", "0"]
    assert snapserver_argv(_leader())[0] == "snapserver"


def test_the_args_file_is_published_whole_or_not_at_all(tmp_path, monkeypatch):
    target = tmp_path / "jasper-grouping" / "snapcast-args.env"
    keys = {SERVER_KEY: "--stream.source pipe://x", CLIENT_KEY: ""}
    assert _write_args_file(keys, path=str(target)) is True
    assert target.read_text() == f"{SERVER_KEY}=--stream.source pipe://x\n{CLIENT_KEY}=\n"
    assert target.stat().st_mode & 0o777 == 0o644

    def full_disk(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(reconcile_mod.atomic_io.os, "replace", full_disk)
    assert _write_args_file({SERVER_KEY: "", CLIENT_KEY: ""}, path=str(target)) is False
    assert [p.name for p in target.parent.iterdir()] == ["snapcast-args.env"]
    assert target.read_text().startswith(f"{SERVER_KEY}=--stream.source")


# ---------- main(): one row per role and fault, whole pass compared ----------

SOURCES = "start-owner:jasper-source-intent-reconcile.service"
AEC_KICK = "restart:jasper-aec-reconcile.service:no_block"
VOICE_KICK = "try-restart:jasper-voice.service:no_block"
AIRPLAY_KICK = "try-restart:shairport-sync.service"
OUTPUTD_ENV, VOICE_ENV, AIRPLAY_ENV = (
    "grouping-outputd.env", "grouping-voice.env", "grouping-airplay.env")
PASSIVE, ACTIVE, UNREADABLE = (False, True), (True, False), (None, False)


def _raise(exc):
    def boom(*_a, **_k):
        raise exc
    return boom


def _note(order, entry, result=None):
    return lambda *_a, **_k: order.append(entry) or result


@dataclasses.dataclass
class _Box:
    """The seams one fault row may move, over one recorded pass."""

    mp: pytest.MonkeyPatch
    order: list[str]

    def set(self, owner, name, value):
        self.mp.setattr(owner, name, value)

    def units(self, *answers):
        states = iter(zip(("is-enabled", "is-active", "is-active"), answers, strict=False))

        def answer(query, unit):
            asked, state = next(states)
            assert (query, unit) == (asked, reconcile_mod.CROSSOVER_UNIT)
            return state

        self.set(reconcile_mod, "_systemctl_unit_state", answer)

    def released(self, state, reason):
        self.set(
            reconcile_mod, "_wait_for_active_content_pcm_release",
            _note(self.order, "probe", reconcile_mod._PcmHandleProbeResult(state, reason)))


def _pass(monkeypatch, tmp_path, cfg, box=PASSIVE, fault=None):
    """One main() pass: exit code, ordered effects, files, status record."""
    _target, order = _patch_main_io(monkeypatch, tmp_path, cfg)
    monkeypatch.setattr(reconcile_mod, "output_topology_state", lambda: box)
    monkeypatch.setattr(
        provision_mod, "ensure_snapcast_installed",
        _note(order, "provision", {"state": "installed", "detail": ""}))
    if box != PASSIVE:
        _patch_active_leader(monkeypatch, order)
        monkeypatch.setattr(
            fc_mod, "precheck_active_follower_sync", _note(order, "precheck", "f.yml"))
        monkeypatch.setattr(
            fc_mod, "apply_prebuilt_follower_config_sync", _note(order, "follower_swap", "f.yml"))
        monkeypatch.setattr(
            fc_mod, "restore_active_follower_solo_sync", _note(order, "follower_restore"))
        monkeypatch.setattr(
            alc_mod, "restore_active_leader_solo_sync", _note(order, "leader_restore", "l.yml"))
    if fault is not None:
        fault(_Box(monkeypatch, order))
    rc = main(["--reason", "test"])
    files = {p.name: p.read_text() for p in tmp_path.glob("*.env")}
    status = json.loads((tmp_path / "grouping-follower-status.json").read_text())
    return rc, order, files, status


def _refuse(owner, name, error):
    return lambda b: b.set(owner, name, _raise(error))


def _answer(name, value):
    return lambda b: b.set(reconcile_mod, name, lambda *_a, **_k: value)


def _both(*faults):
    return lambda b: [fault(b) for fault in faults]


LEADER_FIRST = [
    "provision", "write", "outputd_restart", AEC_KICK, "apply", AIRPLAY_KICK,
    "camilla_bonded", "stream_binding", SOURCES]
FOLLOWER_FIRST = [
    "provision", "write", "camilla_restore_check", "outputd_restart", AEC_KICK, "apply",
    SOURCES]
SOLO_FIRST = ["write", "camilla_restore_check", "apply", SOURCES]


@pytest.mark.parametrize(
    ("cfg", "fault", "rc", "order"),
    [
        pytest.param(_leader(), None, 0, LEADER_FIRST, id="leader"),
        pytest.param(_follower(), None, 0, FOLLOWER_FIRST, id="follower"),
        pytest.param(
            _leader(), _answer("voice_follows_accessory_mic", True),
            0, [VOICE_KICK if e == AEC_KICK else e for e in LEADER_FIRST], id="leader-streambox"),
        pytest.param(_disabled(), None, 0, SOLO_FIRST, id="solo"),
        pytest.param(_invalid(), None, 0, SOLO_FIRST, id="invalid"),
        pytest.param(
            _leader(), _both(
                _answer("_write_args_file", False),
                lambda b: b.set(reconcile_mod, "_apply", _note(b.order, "apply", 0))),
            0, [e for e in LEADER_FIRST if e != "write"], id="args-write-fails"),
        pytest.param(
            _leader(), lambda b: b.set(
                snapcast_rpc_mod, "ensure_groups_on_stream",
                lambda *a, **k: {"reachable": False, "groups": 0, "fixed": 0, "failed": 0}),
            1, [e for e in LEADER_FIRST if e != "stream_binding"], id="snapserver-unreachable"),
        pytest.param(
            _leader(), lambda b: b.set(
                leader_config_mod, "apply_bonded_leader_config_sync", _raise(RuntimeError("x"))),
            1, [e for e in LEADER_FIRST if e != "camilla_bonded"], id="camilla-unavailable"),
        pytest.param(
            _follower(), lambda b: b.set(
                provision_mod, "ensure_snapcast_installed",
                lambda **k: {"state": "failed", "detail": "no network"}),
            1, FOLLOWER_FIRST[1:], id="snapcast-install-fails"),
        pytest.param(
            _disabled(), lambda b: b.set(reconcile_mod, "read_current_boot_id", lambda: ""),
            1, [], id="no-boot-id"),
    ],
)
def test_a_passive_box_pass(tmp_path, monkeypatch, cfg, fault, rc, order):
    """The order is load-bearing: files, outputd, units, then CamillaDSP, whose
    File sink needs snapserver as its reader. `apply` itself asserts that the
    args file exists."""
    got = _pass(monkeypatch, tmp_path, cfg, fault=fault)
    assert got[:2] == (rc, order)
    if not order:
        assert got[2] == {}
        return
    files, status = got[2], got[3]
    bonded = cfg.enabled and cfg.error is None
    if "write" in order:
        assert files["snapcast-args.env"] == "".join(
            f"{k}={v}\n" for k, v in assemble_args(cfg).items())
    assert set(files) - {"snapcast-args.env"} == (
        {OUTPUTD_ENV, VOICE_ENV, AIRPLAY_ENV} if cfg.role == "leader" and bonded
        else {OUTPUTD_ENV, VOICE_ENV} if bonded else set())
    if bonded:
        assert f"{DAC_CONTENT_LANE_ENV}=1\n" in files[OUTPUTD_ENV]
        assert f"JASPER_OUTPUTD_DAC_CONTENT_CHANNEL={cfg.channel}" in files[OUTPUTD_ENV]
        assert (f"{VOICE_PARK_ENV}=1" in files[VOICE_ENV]) is (cfg.role == "follower")
    if AIRPLAY_ENV in files:
        assert f"{AIRPLAY_BONDED_EXTRA_DELAY_ENV}=0.400000" in files[AIRPLAY_ENV]
    assert status["active_leader"] is status["active_follower"] is False
    assert not status["blocked_reason"]
    assert status["local_sources_allowed"] is (cfg.role != "follower")


def test_a_leaders_next_passes_touch_only_what_changed(tmp_path, monkeypatch):
    _pass(monkeypatch, tmp_path, _leader())
    assert _pass(monkeypatch, tmp_path, _leader())[1] == [
        "provision", "write", "apply", "camilla_bonded", "stream_binding", SOURCES]
    rc, order, files, _status = _pass(monkeypatch, tmp_path, _disabled())
    assert (rc, order, files) == (
        0,
        ["write", "camilla_restore_check", "outputd_restart", AEC_KICK, "apply",
         AIRPLAY_KICK, SOURCES],
        {"snapcast-args.env": SOLO_ARGS})


def test_a_change_made_during_a_pass_is_applied_before_it_ends(tmp_path, monkeypatch):
    def unpair_mid_pass(box):
        def apply(_plan):
            box.order.append("apply")
            box.set(reconcile_mod.config, "load_config", _disabled)
            return 0

        box.set(reconcile_mod, "_apply", apply)

    rc, order, files, status = _pass(
        monkeypatch, tmp_path, _follower(), fault=unpair_mid_pass)
    assert (rc, files) == (0, {"snapcast-args.env": SOLO_ARGS})
    assert order == [
        *FOLLOWER_FIRST, "write", "camilla_restore_check", "outputd_restart", AEC_KICK,
        "apply", SOURCES]
    assert status["local_sources_allowed"] is True


ARM = [
    "provision", "precheck", "write", "apply", AIRPLAY_KICK, "disable_camilla2",
    "ensure:jasper-camilla.service:active-leader-bake", "bake", "seed",
    "audio_hardware:grouping-active-leader-bake", "probe", "arm_camilla2",
    "stream_binding", SOURCES]
SOLO_FALLBACK = ["provision", "write", "follower_restore", "apply", SOURCES]
LEADER_UNBOND = ["disable_camilla2", "write", "leader_restore", "apply", SOURCES]


def _arm(until, *then):
    """The arm sequence up to and including ``until``, then ``then``."""
    return [*ARM[: ARM.index(until) + 1], *then]


UNPROVABLE = _refuse(
    fc_mod, "precheck_active_follower_sync",
    fc_mod.ActiveFollowerError("graph_unprovable", "nope"))


# One row: id, config, topology state, fault, exit code, ordered effects,
# (active_leader, active_follower, blocked_reason, local_sources_allowed).
@pytest.mark.parametrize(("cfg", "box", "fault", "rc", "order", "status"), [
    pytest.param(*row[1:], id=row[0]) for row in (
        ("leader", _leader(), ACTIVE, None, 0, ARM, (True, False, "", True)),
        # An armed camilla#2 legitimately holds the ring's writer lock.
        ("leader-already-armed", _leader(), ACTIVE, _answer("_unit_is_active", True), 0,
         _arm("audio_hardware:grouping-active-leader-bake", "stream_binding", SOURCES),
         (True, False, "", True)),
        ("leader-unprovable", _leader(), ACTIVE, _refuse(
            alc_mod, "precheck_active_leader_sync",
            alc_mod.ActiveLeaderError("crossover_graph_unprovable", "nope")), 1,
         SOLO_FALLBACK, (False, False, "crossover_graph_unprovable", True)),
        # JTS5 incident: camilla#1 stays on the DAC, so camilla#2 never arms.
        ("bake-fails", _leader(), ACTIVE, _refuse(
            alc_mod, "apply_active_leader_bake_sync", RuntimeError("x")), 1,
         _arm("ensure:jasper-camilla.service:active-leader-bake", "stream_binding", SOURCES),
         (True, False, "", True)),
        ("hardware-reconcile-fails", _leader(), ACTIVE,
         _answer("_run_audio_hardware_reconcile", False), 1,
         _arm("seed", "stream_binding", SOURCES), (True, False, "", True)),
        ("camilla1-cannot-start", _leader(), ACTIVE, _answer("_ensure_unit_active", False), 1,
         _arm("disable_camilla2", "stream_binding", SOURCES), (True, False, "", True)),
        # JTS5 incident: no snapserver means the bake's File sink has no reader.
        ("snapserver-down", _leader(), ACTIVE, _answer("_unit_is_active", False), 1,
         _arm("disable_camilla2", "stream_binding", SOURCES), (True, False, "", True)),
        # jts3 EBUSY incident: a baked camilla#1 may still hold the ACTIVE ring.
        ("ring-held", _leader(), ACTIVE, lambda b: b.released("busy", "timeout"), 1,
         _arm("probe", "leader_restore", SOURCES), (False, False, "active_content_pcm_busy", True)),
        ("ring-unknown", _leader(), ACTIVE, lambda b: b.released("unknown", "x"), 1,
         _arm("probe", "leader_restore", SOURCES),
         (False, False, "active_content_pcm_unverified", True)),
        ("follower", _follower(), ACTIVE, None, 0,
         ["provision", "precheck", "write", AEC_KICK, "apply", "follower_swap", SOURCES],
         (False, True, "", False)),
        ("follower-unprovable", _follower(), ACTIVE, UNPROVABLE, 1, SOLO_FALLBACK,
         (False, False, "graph_unprovable", True)),
        ("follower-restore-fails", _follower(), ACTIVE, _both(UNPROVABLE, _refuse(
            fc_mod, "restore_active_follower_solo_sync", RuntimeError("x"))), 1,
         [e for e in SOLO_FALLBACK if e != "follower_restore"],
         (False, False, "graph_unprovable", False)),
        ("follower-crossover-unknown", _follower(), ACTIVE,
         _both(UNPROVABLE, _answer("_systemctl_unit_state", None)), 1, ["provision"],
         (False, False, "crossover_ownership_state_unknown", False)),
        ("solo-was-leader", _disabled(), ACTIVE, lambda b: b.units(True, True, False), 0,
         LEADER_UNBOND, (False, False, "", True)),
        ("solo-crossover-left-running", _disabled(), ACTIVE,
         lambda b: b.units(False, True, False), 0, LEADER_UNBOND, (False, False, "", True)),
        ("solo-never-leader", _disabled(), ACTIVE, None, 0, SOLO_FALLBACK[1:],
         (False, False, "", True)),
        ("solo-topology-unreadable", _disabled(), UNREADABLE, None, 1, [],
         (False, False, "active_speaker_topology_unknown", True)),
        ("solo-crossover-unknown", _disabled(), ACTIVE,
         _answer("_systemctl_unit_state", None), 1, [],
         (False, False, "crossover_ownership_state_unknown", True)),
        ("solo-teardown-fails", _disabled(), ACTIVE, _both(
            lambda b: b.units(True, True), _answer("_disable_crossover_unit", False)), 1, [],
         (False, False, "crossover_teardown_failed", True)),
        ("solo-still-active", _disabled(), ACTIVE, lambda b: b.units(True, True, True), 1,
         ["disable_camilla2"], (False, False, "crossover_inactive_state_unproven", True)),
    )
])
def test_an_active_box_pass(
    tmp_path, monkeypatch, caplog, cfg, box, fault, rc, order, status,
):
    """The gate runs before the units; the CamillaDSP swap runs after them; an
    unproven state leaves the running graph alone."""
    got = _pass(monkeypatch, tmp_path, cfg, box, fault)
    record = got[3]
    assert got[:2] == (rc, order)
    assert status == tuple(record[k] for k in (
        "active_leader", "active_follower", "blocked_reason", "local_sources_allowed"))
    bonded = status[0] or status[1] or "probe" in order
    if "write" in order:
        assert got[2]["snapcast-args.env"] == (
            "".join(f"{k}={v}\n" for k, v in assemble_args(cfg, active_endpoint=True).items())
            if bonded else SOLO_ARGS)
    else:
        assert got[2] == {}
        if status[2] != "crossover_teardown_failed":
            fields = event_fields(caplog, "multiroom.reconcile.active_restore_blocked")
            assert (fields["reason"], fields["action"]) == (status[2], "preserve_runtime_graph")


def test_a_grant_that_cannot_be_written_leaves_the_prior_deny(tmp_path, monkeypatch):
    real_write = reconcile_mod._write_follower_status

    def refuse_grant(**kwargs):
        return kwargs.get("local_sources_allowed") is not True and real_write(**kwargs)

    rc, _order, _files, status = _pass(
        monkeypatch, tmp_path, _follower(), ACTIVE,
        _both(UNPROVABLE, lambda b: b.set(reconcile_mod, "_write_follower_status", refuse_grant)))
    assert (rc, status["local_sources_allowed"]) == (1, False)


# ---------- decide_role: the pre-apply role/permission decision table ----------

ROLE_FLAGS = (
    "active", "active_leader", "passive_leader", "active_speaker_leader", "active_follower",
    "active_endpoint", "box_is_active", "transitioning_from_parked_role",
    "refused_follower_fallback", "local_sources_allowed")


@pytest.mark.parametrize(("cfg", "box", "prior", "true_flags"), [
    pytest.param(_disabled(), PASSIVE, {}, {"local_sources_allowed"}, id="solo"),
    pytest.param(_leader(), PASSIVE, {}, {
        "active", "active_leader", "passive_leader", "local_sources_allowed"}, id="passive-leader"),
    pytest.param(_leader(), ACTIVE, {}, {
        "active", "active_leader", "active_speaker_leader", "active_endpoint", "box_is_active",
        "local_sources_allowed"}, id="active-leader"),
    pytest.param(_follower(), PASSIVE, {}, {"active"}, id="dumb-follower"),
    pytest.param(_follower(), ACTIVE, {}, {
        "active", "active_follower", "active_endpoint", "box_is_active"}, id="active-follower"),
    pytest.param(_leader(), PASSIVE, {"local_sources_allowed": False}, {
        "active", "active_leader", "passive_leader", "transitioning_from_parked_role"},
        id="leaving-a-parked-role"),
])
def test_decide_role_decision_table(cfg, box, prior, true_flags):
    d = decide_role(cfg, active_box_state=box[0], flat_output_allowed=box[1], prior_status=prior)
    assert {flag: getattr(d, flag) for flag in ROLE_FLAGS} == {
        flag: flag in true_flags for flag in ROLE_FLAGS}
    assert (d.cfg, d.requested_cfg, d.flat_output_allowed, d.plan) == (cfg, cfg, box[1], plan(cfg))


def test_outputd_grouping_env_active_endpoint_clears_dac_content():
    """An ACTIVE follower disables outputd's dac_content ChannelPick — camilla
    owns the channel-pick + split, so outputd runs its normal active sink."""
    from jasper.fanin.tts_routing import OUTPUTD_TTS_SOCKET_ENV

    active = bonded_grouping_env(_follower(), active_endpoint=True)
    assert DAC_CONTENT_LANE_ENV not in active  # cleared (no dac_content)
    assert OUTPUTD_TTS_SOCKET_ENV not in active
    dumb = bonded_grouping_env(
        _follower(), active_endpoint=False, flat_output_allowed=True
    )
    assert dac_content_lane_marker_armed(dumb)  # dumb member arms the lane


def test_topology_changes_revoke_dac_bypass_without_deleting_bond_intent():
    """Reset and active-layout save both close a bonded passive DAC bypass."""
    from jasper.multiroom.grouping_env import outputd_grouping_env

    bonded = _follower()
    allowed = outputd_grouping_env(bonded, flat_output_allowed=True)
    after_reset = outputd_grouping_env(bonded, flat_output_allowed=False)
    after_active_save = outputd_grouping_env(
        bonded, active_endpoint=True, flat_output_allowed=False,
    )

    assert dac_content_lane_marker_armed(allowed)
    assert not dac_content_lane_marker_armed(after_reset)
    assert not dac_content_lane_marker_armed(after_active_save)
    assert assemble_args(bonded)[CLIENT_KEY]
    assert assemble_args(bonded, active_endpoint=True)[CLIENT_KEY]


def _passive_channel(role: str, index: int, **extra) -> dict:
    channel = {"role": role, "physical_output_index": index, "identity_verified": True}
    channel.update(extra)
    return channel


def _mains(*, protected: bool = False) -> list[dict]:
    left = _passive_channel(
        "full_range",
        0,
        **(
            {"protection_required": True,
             }
            if protected
            else {}
        ),
    )
    return [
        {"id": "left", "label": "Left", "kind": "left",
         "mode": "full_range_passive", "channels": [left]},
        {"id": "right", "label": "Right", "kind": "right",
         "mode": "full_range_passive", "channels": [_passive_channel("full_range", 1)]},
    ]


_MAIN_ROUTING = {"main_left_group_id": "left", "main_right_group_id": "right"}


def _topology_passive_stereo():
    from tests.active_speaker_fixtures import _topology

    return _topology(_mains(), _MAIN_ROUTING)


def _topology_subwoofer_with_passive_mains():
    from tests.active_speaker_fixtures import _topology

    groups = _mains() + [
        {"id": "sub", "label": "Sub", "kind": "subwoofer", "mode": "subwoofer",
         "channels": [_passive_channel("subwoofer", 2)]},
    ]
    return _topology(groups, {**_MAIN_ROUTING, "subwoofer_group_ids": ["sub"]})


def _topology_protected_full_range():
    from tests.active_speaker_fixtures import _topology

    return _topology(_mains(protected=True), _MAIN_ROUTING)


def _topology_active_2way():
    from tests.active_speaker_fixtures import _active_topology

    return _active_topology("stereo", "active_2_way")


@pytest.mark.parametrize(
    "build_topology, direct_dac_paths_allowed",
    [
        (_topology_passive_stereo, True),
        (_topology_subwoofer_with_passive_mains, False),
        (_topology_protected_full_range, False),
        (_topology_active_2way, False),
    ],
    ids=["passive_stereo", "subwoofer_present", "protected_output", "active_2way"],
)
def test_outputd_direct_dac_paths_follow_one_topology_predicate(
    monkeypatch, tmp_path, build_topology, direct_dac_paths_allowed,
):
    """outputd's OWN paths to the DAC — the post-graph TTS mixer and the
    dac-content ChannelPick lane — arm on ONE answer.
    See ADR-0112.
    """
    from jasper.multiroom.grouping_env import (
        output_topology_state,
        outputd_grouping_env,
        voice_grouping_env,
    )
    from jasper.fanin.tts_routing import OUTPUTD_TTS_SOCKET_ENV, VOICE_TTS_SOCKET_ENV

    topology_path = tmp_path / "output_topology.json"
    save_output_topology(build_topology(), path=topology_path)
    monkeypatch.setenv("JASPER_OUTPUT_TOPOLOGY_PATH", str(topology_path))

    active_box_state, flat_output_allowed = output_topology_state()
    facts = {
        "active_endpoint": active_box_state is True,
        "flat_output_allowed": flat_output_allowed,
    }
    cfg = _leader()
    outputd = outputd_grouping_env(cfg, **facts)
    voice = voice_grouping_env(cfg, **facts)

    assert (OUTPUTD_TTS_SOCKET_ENV in outputd) is direct_dac_paths_allowed
    assert (DAC_CONTENT_LANE_ENV in outputd) is direct_dac_paths_allowed
    assert (VOICE_TTS_SOCKET_ENV in voice) is direct_dac_paths_allowed


def test_with_fallback_resets_roles_and_keeps_the_requested_facts():
    """A fail-safe refusal clears every role flag, reads the park reason from
    the untouched REQUESTED cfg (the disabled cfg would always look unparked),
    and keeps the pre-mutation facts — on a second fallback too."""
    requested = _follower()
    d = decide_role(
        requested,
        active_box_state=True,
        flat_output_allowed=False,
        prior_status={},
    )
    fb = d.with_fallback()
    assert fb.requested_cfg is requested
    assert fb.cfg == dataclasses.replace(requested, enabled=False)
    assert not any((
        fb.active, fb.active_leader, fb.active_follower,
        fb.active_speaker_leader, fb.passive_leader, fb.active_endpoint,
    ))
    assert fb.refused_follower_fallback is local_sources_parked(requested) is True
    assert fb.transitioning_from_parked_role == d.transitioning_from_parked_role
    assert fb.box_is_active == d.box_is_active
    assert fb.flat_output_allowed == d.flat_output_allowed
    assert fb.plan == plan(fb.cfg)
    fb2 = fb.with_fallback()
    assert fb2.requested_cfg is requested
    assert fb2.refused_follower_fallback is True


def test_follower_aborts_if_fail_safe_source_deny_cannot_be_published(
    tmp_path,
    monkeypatch,
):

    from jasper.grouping.effective_role import grouping_request_fingerprint

    requested = _follower(leader_addr="192.168.1.50")
    _target, order = _patch_main_io(monkeypatch, tmp_path, requested)
    status_path = tmp_path / "grouping-follower-status.json"
    status_path.write_text(
        json.dumps(
            {
                "active_follower": False,
                "active_leader": False,
                "blocked_reason": "old_refusal",
                "requested_fingerprint": grouping_request_fingerprint(requested),
                "local_sources_allowed": True,
            }
        )
    )

    def fail_status_write(*_args, **_kwargs):
        raise OSError("read-only status")

    monkeypatch.setattr(
        reconcile_mod.atomic_io,
        "atomic_write_text",
        fail_status_write,
    )

    assert main([]) == 1
    assert "apply" not in order
    assert not any(item.startswith("start-owner:") for item in order)
    assert json.loads(status_path.read_text())["local_sources_allowed"] is True


@pytest.mark.parametrize("prior_active_follower", [True, False])
def test_follower_to_solo_keeps_sources_denied_until_role_lands(
    tmp_path,
    monkeypatch,
    prior_active_follower,
):

    from jasper.grouping.effective_role import grouping_request_fingerprint

    requested = _disabled()
    previous = _follower(leader_addr="192.168.1.50")
    target, order = _patch_main_io(monkeypatch, tmp_path, requested)
    status_path = tmp_path / "grouping-follower-status.json"
    boot_id = "11111111-1111-4111-8111-111111111111"
    monkeypatch.setattr(reconcile_mod, "read_current_boot_id", lambda: boot_id)
    status_path.write_text(
        json.dumps(
            {
                "active_follower": prior_active_follower,
                "active_leader": False,
                "blocked_reason": "",
                "requested_fingerprint": grouping_request_fingerprint(previous),
                "local_sources_allowed": False,
                "boot_id": boot_id,
            }
        )
    )

    def apply_after_deny(_decision):
        assert target.exists()
        in_progress = json.loads(status_path.read_text())
        assert in_progress["requested_fingerprint"] == (
            grouping_request_fingerprint(requested)
        )
        assert in_progress["blocked_reason"] == "role_transition_in_progress"
        assert in_progress["local_sources_allowed"] is False
        order.append("apply")
        return 0

    def converge_after_grant(**_kwargs):
        landed = json.loads(status_path.read_text())
        assert landed["local_sources_allowed"] is True
        assert landed["blocked_reason"] == ""
        order.append("source-after-grant")
        return True

    monkeypatch.setattr(reconcile_mod, "_apply", apply_after_deny)
    monkeypatch.setattr(
        reconcile_mod,
        "_converge_sources_after_role",
        converge_after_grant,
    )

    assert main([]) == 0
    final = json.loads(status_path.read_text())
    assert final["boot_id"] == boot_id
    assert final["local_sources_allowed"] is True
    assert order.index("apply") < order.index("source-after-grant")


@pytest.mark.parametrize("prior_active_follower", [True, False])
def test_failed_follower_to_solo_transition_stays_parked_across_retry(
    tmp_path,
    monkeypatch,
    prior_active_follower,
):

    from jasper.grouping.effective_role import grouping_request_fingerprint

    requested = _disabled()
    previous = _follower(leader_addr="192.168.1.50")
    _target, order = _patch_main_io(monkeypatch, tmp_path, requested)
    status_path = tmp_path / "grouping-follower-status.json"
    boot_id = "11111111-1111-4111-8111-111111111111"
    monkeypatch.setattr(reconcile_mod, "read_current_boot_id", lambda: boot_id)
    status_path.write_text(
        json.dumps(
            {
                "active_follower": prior_active_follower,
                "active_leader": False,
                "blocked_reason": "",
                "requested_fingerprint": grouping_request_fingerprint(previous),
                "local_sources_allowed": False,
                "boot_id": boot_id,
            }
        )
    )

    apply_attempt = 0

    def apply_while_denied(_decision):
        nonlocal apply_attempt
        apply_attempt += 1
        status = json.loads(status_path.read_text())
        assert status["local_sources_allowed"] is False
        assert status["blocked_reason"] == "role_transition_in_progress"
        return 1 if apply_attempt == 1 else 0

    monkeypatch.setattr(reconcile_mod, "_apply", apply_while_denied)

    def converge_after_role(**_kwargs):
        status = json.loads(status_path.read_text())
        if apply_attempt == 1:
            assert status["local_sources_allowed"] is False
            assert status["blocked_reason"] == "role_transition_in_progress"
            order.append("source-stays-parked")
        else:
            assert status["local_sources_allowed"] is True
            assert status["blocked_reason"] == ""
            order.append("source-after-retry-grant")
        return True

    monkeypatch.setattr(
        reconcile_mod,
        "_converge_sources_after_role",
        converge_after_role,
    )

    assert main([]) == 1
    after_failure = json.loads(status_path.read_text())
    assert after_failure["local_sources_allowed"] is False
    assert "source-stays-parked" in order

    # The first failed attempt already rewrote status with the *current*
    # request fingerprint. The retry must still recognize the explicit deny as
    # an unfinished transition, rather than publishing a grant before apply.
    assert main([]) == 0
    final = json.loads(status_path.read_text())
    assert final["local_sources_allowed"] is True
    assert apply_attempt == 2
    assert "source-after-retry-grant" in order


@pytest.mark.parametrize(
    ("consumer", "changed"), [("outputd", False), ("voice", True)]
)
def test_dropping_a_blank_key_is_a_change_only_where_blank_is_not_unset(
    tmp_path, consumer, changed,
):
    """outputd reads a blank grouping key as unset; voice reads a set-empty
    socket as a real path, so removing it must restart voice."""
    path = tmp_path / f"grouping-{consumer}.env"
    path.write_text("JASPER_SOME_TTS_SOCKET=\n", encoding="utf-8")

    result = reconcile_mod._write_derived_env({}, path=str(path), consumer=consumer)

    assert result == (changed, True)
    assert not path.exists()


# ---------- dumb-follower profile: park + restore + absent-unit no-ops ----


@pytest.mark.parametrize(
    ("returncode", "state", "expected"),
    [
        (0, "active", True),
        (3, "activating", True),
        (0, "reloading", True),
        (3, "deactivating", True),
        (3, "inactive", False),
        (3, "failed", False),
        (4, "unknown", None),
        (1, "", None),
    ],
)
def test_unit_active_barrier_reads_the_state_word_and_fails_soft(
    monkeypatch, returncode, state, expected,
):
    import subprocess as sp

    def fake_run(argv, **kwargs):
        assert argv == ["systemctl", "is-active", "u.service"]
        assert kwargs["timeout"] == reconcile_mod._SYSTEMCTL_CONTROL_TIMEOUT_SEC
        return sp.CompletedProcess(
            argv, returncode, stdout=f"{state}\n",
            stderr="" if state else "Failed to connect to bus\n",
        )

    monkeypatch.setattr(
        reconcile_mod.subprocess,
        "run",
        fake_run,
    )

    assert reconcile_mod._unit_active("u.service") is expected


@pytest.mark.parametrize(
    ("active_states", "expect_changed"),
    [
        pytest.param(
            {SNAPSERVER_UNIT: "inactive", SNAPCLIENT_UNIT: "inactive"},
            False,
            id="already_stopped_matches_stop_plan",
        ),
        pytest.param(
            {SNAPSERVER_UNIT: "active", SNAPCLIENT_UNIT: "inactive"},
            True,
            id="live_unit_still_running_is_a_change",
        ),
        pytest.param(
            {SNAPSERVER_UNIT: "unknown-state", SNAPCLIENT_UNIT: "inactive"},
            True,
            id="unproven_probe_counts_as_changed",
        ),
    ],
)
def test_plan_changes_units_reflects_live_state(
    monkeypatch,
    active_states,
    expect_changed,
):
    """A `stop` intent against an already-inactive unit is not a change; a
    live/unproven unit is. This gates whether main() can skip the post-role
    source barrier."""
    import subprocess as sp
    from jasper.multiroom.reconcile import _plan_changes_units

    def fake_run(argv, **kw):
        unit = argv[2]
        return sp.CompletedProcess(
            argv,
            0,
            stdout=f"{active_states[unit]}\n",
            stderr="",
        )

    monkeypatch.setattr(reconcile_mod.subprocess, "run", fake_run)
    solo_plan = plan(_disabled())
    assert _plan_changes_units(solo_plan.intents) is expect_changed


def _apply_with_fake_systemctl(monkeypatch, intents, *, enabled=(), absent=()):
    """Run _apply with subprocess.run faked. Returns (rc, calls) where
    calls is the list of argv lists systemctl saw."""
    import subprocess as sp
    from jasper.multiroom.reconcile import _apply

    calls: list[list[str]] = []

    def fake_run(argv, **kw):
        calls.append(list(argv))
        verb, unit = argv[1], argv[-1]
        if verb == "is-enabled":
            is_enabled = unit in enabled
            return sp.CompletedProcess(
                argv,
                0 if is_enabled else 1,
                stdout="enabled\n" if is_enabled else "disabled\n",
                stderr="",
            )
        if unit in absent:
            return sp.CompletedProcess(
                argv, 5, stderr=f"Failed to {verb} {unit}: Unit not loaded.",
            )
        return sp.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(reconcile_mod.subprocess, "run", fake_run)
    rc = _apply(ReconcilePlan(intents=tuple(intents), summary="test"))
    return rc, calls


def test_apply_absent_unit_is_a_clean_noop(monkeypatch):
    """A streambox box never installs some full-speaker units — stop
    intents against absent units must not flip the exit code (absent
    units are no-ops)."""

    rc, calls = _apply_with_fake_systemctl(
        monkeypatch,
        [
            UnitIntent("ghost.service", "stop", "t"),
            UnitIntent("real.service", "stop", "t"),
        ],
        absent={"ghost.service"},
    )
    assert rc == 0
    assert ["systemctl", "stop", "real.service"] in calls


def test_apply_real_failure_still_flips_rc(monkeypatch):
    """Absent-unit tolerance must not swallow REAL failures."""
    import subprocess as sp
    from jasper.multiroom.reconcile import _apply

    def fake_run(argv, **kw):
        return sp.CompletedProcess(argv, 1, stderr="Job failed. See logs.")

    monkeypatch.setattr(reconcile_mod.subprocess, "run", fake_run)
    rc = _apply(
        ReconcilePlan(intents=(UnitIntent("x.service", "stop", "t"),), summary="t")
    )
    assert rc == 1


def test_apply_timeout_is_bounded_and_does_not_skip_later_intents(monkeypatch):
    """A wedged local unit job fails this intent without hanging direct CLI."""
    import subprocess as sp
    from jasper.multiroom.reconcile import _apply

    calls: list[tuple[list[str], float]] = []

    def fake_run(argv, **kw):
        calls.append((list(argv), kw["timeout"]))
        if argv[-1] == "wedged.service":
            raise sp.TimeoutExpired(argv, kw["timeout"])
        return sp.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(reconcile_mod.subprocess, "run", fake_run)
    rc = _apply(
        ReconcilePlan(
            intents=(
                UnitIntent("wedged.service", "stop", "t"),
                UnitIntent("healthy.service", "stop", "t"),
            ),
            summary="t",
        )
    )
    assert rc == 1
    assert calls == [
        (
            ["systemctl", "stop", "wedged.service"],
            reconcile_mod._SYSTEMCTL_BLOCKING_TIMEOUT_SEC,
        ),
        (
            ["systemctl", "stop", "healthy.service"],
            reconcile_mod._SYSTEMCTL_BLOCKING_TIMEOUT_SEC,
        ),
    ]


# ---------- active-follower endpoint status writer ----------


def test_write_follower_status_round_trips(tmp_path):
    """The reconciler writes a fresh JSON status the /state reader consumes."""

    from jasper.multiroom.reconcile import _write_follower_status

    p = str(tmp_path / "grouping-follower-status.json")
    boot_id = "11111111-1111-4111-8111-111111111111"
    read_boot_id = lambda: boot_id
    _write_follower_status(
        active_follower=True,
        blocked_reason="",
        path=p,
        boot_id_reader=read_boot_id,
    )
    assert json.loads(open(p).read()) == {
        "active_follower": True,
        "active_leader": False,
        "blocked_reason": "",
        "boot_id": boot_id,
    }
    # An active LEADER runs camilla#2 as the bond leader.
    _write_follower_status(
        active_follower=False,
        active_leader=True,
        blocked_reason="",
        path=p,
        boot_id_reader=read_boot_id,
    )
    assert json.loads(open(p).read()) == {
        "active_follower": False,
        "active_leader": True,
        "blocked_reason": "",
        "boot_id": boot_id,
    }
    # Rewritten every reconcile — a later blocked state replaces the prior one.
    _write_follower_status(
        active_follower=False,
        blocked_reason="graph_unprovable",
        path=p,
        boot_id_reader=read_boot_id,
    )
    assert json.loads(open(p).read()) == {
        "active_follower": False,
        "active_leader": False,
        "blocked_reason": "graph_unprovable",
        "boot_id": boot_id,
    }


def test_write_follower_status_refuses_unbound_persistent_grant(tmp_path):

    p = str(tmp_path / "grouping-follower-status.json")
    assert (
        reconcile_mod._write_follower_status(
            active_follower=False,
            blocked_reason="role_transition_in_progress",
            local_sources_allowed=True,
            path=p,
            boot_id_reader=lambda: "malformed",
        )
        is False
    )
    status = json.loads(open(p).read())
    assert status["boot_id"] == ""
    assert status["local_sources_allowed"] is False


#: The real bounded wait, captured before any test monkeypatches the module
#: attribute, so the end-to-end caller test can restore it.
_REAL_WAIT_FOR_RELEASE = reconcile_mod._wait_for_active_content_pcm_release


def _lock_file(tmp_path):
    """A stand-in for `<ring>.writer.lock` next to a ring file."""
    lock = tmp_path / "active-content.ring.writer.lock"
    lock.write_bytes(b"")
    return lock


def test_active_content_release_probe_reports_released_when_lock_is_free(tmp_path):
    """No writer holds the ACTIVE ring's writer lock -> `released`, and
    camilla#2 may arm."""
    result = reconcile_mod._wait_for_active_content_pcm_release(
        lock_path=str(_lock_file(tmp_path)),
        timeout_sec=0,
    )

    assert result.released
    assert result.reason == "writer_lock_free"
    assert result.attempts == 1
    assert result.lock_path == str(tmp_path / "active-content.ring.writer.lock")


def test_active_content_release_probe_is_a_barrier_not_a_handoff(tmp_path):
    """The probe DROPS the lock before returning."""
    lock = _lock_file(tmp_path)

    first = reconcile_mod._wait_for_active_content_pcm_release(
        lock_path=str(lock), timeout_sec=0
    )
    second = reconcile_mod._wait_for_active_content_pcm_release(
        lock_path=str(lock), timeout_sec=0
    )

    assert first.released and second.released
    # And the lock is genuinely claimable afterwards by a would-be camilla#2.
    fd = os.open(str(lock), os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def test_active_content_release_probe_reports_busy_while_a_writer_holds(tmp_path):
    """A live writer holding flock(LOCK_EX) -> `busy`, and the bounded wait
    times out busy so the active-leader arm fails closed."""
    lock = _lock_file(tmp_path)
    holder = os.open(str(lock), os.O_RDWR)
    fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        once = reconcile_mod._probe_active_content_pcm_once(lock_path=str(lock))
        waited = reconcile_mod._wait_for_active_content_pcm_release(
            lock_path=str(lock), timeout_sec=0
        )
    finally:
        fcntl.flock(holder, fcntl.LOCK_UN)
        os.close(holder)

    assert once.busy and once.reason == "writer_lock_held"
    assert waited.busy
    assert waited.reason == "timeout"
    # The timeout detail names the last busy reason, so an operator reading only
    # the blocked log line still learns WHY it stayed busy.
    assert "writer_lock_held" in waited.detail


def test_active_content_release_probe_unknown_when_lock_file_absent(tmp_path):
    """An absent writer lock means no writer has ever attached this ring, so
    the probe cannot prove release: `unknown`, which fails closed."""
    result = reconcile_mod._wait_for_active_content_pcm_release(
        lock_path=str(tmp_path / "never-attached.ring.writer.lock"),
        timeout_sec=0,
    )

    assert result.unknown
    assert result.reason == "writer_lock_absent"


def test_active_content_release_probe_never_creates_the_lock_file(tmp_path):
    """RULED: the probe must NOT pass O_CREAT."""
    absent = tmp_path / "never-attached.ring.writer.lock"

    result = reconcile_mod._probe_active_content_pcm_once(lock_path=str(absent))

    assert result.unknown
    assert not absent.exists()
    assert sorted(p.name for p in tmp_path.iterdir()) == []


@pytest.mark.skipif(
    os.geteuid() == 0, reason="root bypasses the mode bits this asserts"
)
def test_active_content_release_probe_unknown_when_lock_is_unopenable(tmp_path):
    """EACCES is `unknown`, never `released`: 'we could not ask' must not be
    reported as 'nobody is holding it'."""
    lock = _lock_file(tmp_path)
    lock.chmod(0o000)
    try:
        result = reconcile_mod._wait_for_active_content_pcm_release(
            lock_path=str(lock), timeout_sec=0
        )
    finally:
        lock.chmod(0o600)

    assert result.unknown
    assert result.reason == "writer_lock_unopenable"


def test_active_content_writer_lock_path_is_derived_not_spelled():
    """The reconciler contends on exactly the path the C ioplug's writer holds
    — the ACTIVE ring file plus the shared suffix — with no second literal."""
    assert reconcile_mod.ACTIVE_CONTENT_WRITER_LOCK_PATH == ring_writer_lock_path(
        RING_ACTIVE_CONTENT_FILE
    )
    assert reconcile_mod.ACTIVE_CONTENT_WRITER_LOCK_PATH.endswith(
        RING_WRITER_LOCK_SUFFIX
    )


def test_main_active_leader_fails_closed_through_the_real_writer_lock_probe(
    tmp_path,
    monkeypatch,
):
    """End-to-end with the REAL probe, no probe mock: the caller must actually
    consult ACTIVE_CONTENT_WRITER_LOCK_PATH. A busy lock (a live writer still
    owns the ACTIVE ring) blocks the arm and restores solo-active."""

    lock = tmp_path / "active-content.ring.writer.lock"
    lock.write_bytes(b"")
    monkeypatch.setattr(
        reconcile_mod, "ACTIVE_CONTENT_WRITER_LOCK_PATH", str(lock)
    )
    monkeypatch.setattr(reconcile_mod, "ACTIVE_CONTENT_RELEASE_TIMEOUT_SEC", 0.0)

    target, order = _patch_main_io(monkeypatch, tmp_path, _leader())
    monkeypatch.setattr(reconcile_mod, "output_topology_state", lambda: (True, False))
    _patch_active_leader(monkeypatch, order)
    # Undo the helper's probe mock so the REAL flock probe runs.
    monkeypatch.setattr(
        reconcile_mod,
        "_wait_for_active_content_pcm_release",
        _REAL_WAIT_FOR_RELEASE,
    )
    monkeypatch.setattr(
        alc_mod,
        "restore_active_leader_solo_sync",
        lambda: order.append("leader_restore") or "active_speaker_baseline.yml",
    )

    holder = os.open(str(lock), os.O_RDWR)
    fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        rc = main(["--reason", "test"])
    finally:
        fcntl.flock(holder, fcntl.LOCK_UN)
        os.close(holder)

    assert rc == 1
    assert "arm_camilla2" not in order
    assert "leader_restore" in order
    status = (tmp_path / "grouping-follower-status.json").read_text()
    assert '"blocked_reason": "active_content_pcm_busy"' in status
    assert target.read_text()


def test_crossover_teardown_contains_spawn_oserror(monkeypatch, caplog):
    """A systemctl spawn failure becomes a blocked teardown, not an escape."""

    def fake_run(_argv, **kw):
        assert kw["timeout"] == reconcile_mod._SYSTEMCTL_BLOCKING_TIMEOUT_SEC
        raise OSError("cannot spawn systemctl")

    monkeypatch.setattr(reconcile_mod.subprocess, "run", fake_run)

    with caplog.at_level("ERROR", logger=reconcile_mod.logger.name):
        assert reconcile_mod._disable_crossover_unit() is False

    fields = event_fields(caplog, "multiroom.reconcile.crossover_unit_failed")
    assert fields["action"] == "disabled"
    assert fields["error"] == "cannot spawn systemctl"


def test_unit_state_queries_share_exact_systemctl_contract(monkeypatch):
    """`_systemctl_unit_state` is a thin wrapper: the spawn + classification
    it delegates to is jasper.platform.systemd_probe.unit_query (shared with
    jasper.local_sources.source_intent's `_query_unit_state`)."""
    import subprocess as sp

    calls: list[list[str]] = []
    results = iter(((0, "enabled\n"), (3, "inactive\n")))

    def fake_run(argv, **kw):
        calls.append(list(argv))
        assert kw["timeout"] == reconcile_mod._SYSTEMCTL_CONTROL_TIMEOUT_SEC
        returncode, stdout = next(results)
        return sp.CompletedProcess(
            argv,
            returncode,
            stdout=stdout,
            stderr="",
        )

    monkeypatch.setattr(systemd_probe.subprocess, "run", fake_run)

    assert (
        reconcile_mod._systemctl_unit_state(
            "is-enabled",
            "source.service",
        )
        is True
    )
    assert reconcile_mod._unit_is_active("audio.service") is False
    assert calls == [
        ["systemctl", "is-enabled", "source.service"],
        ["systemctl", "is-active", "audio.service"],
    ]


def test_active_speaker_topology_error_is_raw_unknown_but_legacy_false(
    monkeypatch,
    caplog,
):
    """Safety callers retain corrupt-topology uncertainty; old readers do not."""

    def fail_load():
        raise OutputTopologyError("corrupt topology")

    monkeypatch.setattr(topology_mod, "load_output_topology_strict", fail_load)

    with caplog.at_level("WARNING", logger=grouping_env_mod.logger.name):
        assert grouping_env_mod.output_topology_state()[0] is None
        assert grouping_env_mod.is_active_speaker_box() is False

    maps = event_field_maps(caplog, "multiroom.grouping_env.active_speaker_probe_failed")
    assert len(maps) == 2
    assert all(fields["error"] == "corrupt topology" for fields in maps)


def test_unit_state_vocabulary_has_explicit_jts_intent_semantics(monkeypatch):
    """Every documented systemctl state is deliberately true/false/unknown."""
    import subprocess as sp

    current = [""]

    def fake_run(argv, **_kw):
        state = current[0]
        return sp.CompletedProcess(
            argv,
            0 if state in {"enabled", "enabled-runtime", "active"} else 1,
            stdout=f"{state}\n",
            stderr="",
        )

    monkeypatch.setattr(reconcile_mod.subprocess, "run", fake_run)

    enabled_states = {
        "enabled": True,
        "enabled-runtime": True,
        "alias": False,
        "static": False,
        "indirect": False,
        "disabled": False,
        "generated": False,
        "transient": False,
        "linked": False,
        "linked-runtime": False,
        "masked": False,
        "masked-runtime": False,
        "not-found": False,
        "bad": None,
    }
    active_states = {
        "active": True,
        "inactive": False,
        "failed": False,
        "activating": None,
        "deactivating": None,
        "reloading": None,
        "refreshing": None,
        "maintenance": None,
        "unknown": None,
    }
    for state, expected in enabled_states.items():
        current[0] = state
        assert (
            reconcile_mod._systemctl_unit_state(
                "is-enabled",
                "test.service",
            )
            is expected
        ), state
    for state, expected in active_states.items():
        current[0] = state
        assert (
            reconcile_mod._systemctl_unit_state(
                "is-active",
                "test.service",
            )
            is expected
        ), state


def test_unit_state_completed_manager_error_is_unknown(monkeypatch, caplog):
    """A completed systemctl error cannot be interpreted as disabled."""
    import subprocess as sp

    monkeypatch.setattr(
        reconcile_mod.subprocess,
        "run",
        lambda argv, **_kw: sp.CompletedProcess(
            argv,
            1,
            stdout="",
            stderr="Failed to connect to bus: No medium found\n",
        ),
    )

    with caplog.at_level("WARNING", logger=reconcile_mod.logger.name):
        state = reconcile_mod._systemctl_unit_state(
            "is-enabled",
            reconcile_mod.CROSSOVER_UNIT,
        )

    assert state is None
    fields = event_fields(caplog, "multiroom.reconcile.unit_state_probe_failed")
    assert fields["rc"] == "1"
    assert fields["state"] == "(none)"


def test_unit_state_query_oserror_is_safe_false_and_observable(
    monkeypatch,
    caplog,
):
    """A spawn failure must not escape or masquerade as silent inactivity."""

    def fake_run(_argv, **_kw):
        raise OSError("cannot allocate process")

    monkeypatch.setattr(systemd_probe.subprocess, "run", fake_run)

    with caplog.at_level("WARNING", logger=reconcile_mod.logger.name):
        assert (
            reconcile_mod._systemctl_unit_state(
                "is-enabled",
                "raw.service",
            )
            is None
        )
        assert reconcile_mod._unit_is_active("audio.service") is False

    maps = event_field_maps(caplog, "multiroom.reconcile.unit_state_probe_failed")
    assert len(maps) == 2
    assert maps[0]["unit"] == "raw.service"
    assert maps[0]["query"] == "is-enabled"
    assert maps[1]["unit"] == "audio.service"
    assert maps[1]["query"] == "is-active"


def test_unit_state_query_timeout_is_unknown_and_observable(monkeypatch, caplog):
    """A stuck manager probe is finite and cannot masquerade as inactive."""
    import subprocess as sp

    def fake_run(argv, **kw):
        assert kw["timeout"] == reconcile_mod._SYSTEMCTL_CONTROL_TIMEOUT_SEC
        raise sp.TimeoutExpired(argv, kw["timeout"])

    monkeypatch.setattr(reconcile_mod.subprocess, "run", fake_run)

    with caplog.at_level("WARNING", logger=reconcile_mod.logger.name):
        assert (
            reconcile_mod._systemctl_unit_state(
                "is-active",
                "audio.service",
            )
            is None
        )

    assert event_field_maps(
        caplog, "multiroom.reconcile.unit_state_probe_failed", unit="audio.service"
    )


def test_unit_state_query_missing_systemctl_is_silent_false(
    monkeypatch,
    caplog,
):
    """The historical no-systemctl install-tier case remains a quiet miss."""

    def fake_run(_argv, **_kw):
        raise FileNotFoundError("systemctl")

    monkeypatch.setattr(reconcile_mod.subprocess, "run", fake_run)

    with caplog.at_level("WARNING", logger=reconcile_mod.logger.name):
        assert (
            reconcile_mod._systemctl_unit_state(
                "is-enabled",
                "raw.service",
            )
            is None
        )
        assert reconcile_mod._unit_is_active("audio.service") is False

    assert not event_records(caplog, "multiroom.reconcile.unit_state_probe_failed")


def test_ensure_unit_active_continues_after_probe_and_reset_oserrors(
    monkeypatch,
    caplog,
):
    """Probe/reset are fail-soft; the idempotent start is load-bearing."""
    import subprocess as sp

    calls: list[list[str]] = []

    def fake_run(argv, **_kw):
        calls.append(list(argv))
        if argv[1] in {"is-active", "reset-failed"}:
            raise OSError(f"spawn failed for {argv[1]}")
        return sp.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(reconcile_mod.subprocess, "run", fake_run)

    with caplog.at_level("WARNING", logger=reconcile_mod.logger.name):
        assert (
            reconcile_mod._ensure_unit_active(
                "jasper-camilla.service",
                reason="active-leader-bake",
            )
            is True
        )

    assert calls == [
        ["systemctl", "is-active", "jasper-camilla.service"],
        ["systemctl", "reset-failed", "jasper-camilla.service"],
        ["systemctl", "start", "jasper-camilla.service"],
    ]
    assert event_records(caplog, "multiroom.reconcile.unit_state_probe_failed")
    assert event_records(caplog, "multiroom.reconcile.reset_failed_error")


def test_ensure_unit_active_contains_start_oserror(monkeypatch, caplog):
    """A failed recovery start returns False with one actionable event."""
    import subprocess as sp

    def fake_run(argv, **_kw):
        if argv[1] == "is-active":
            return sp.CompletedProcess(argv, 3)
        if argv[1] == "start":
            raise OSError("cannot spawn systemctl")
        return sp.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(reconcile_mod.subprocess, "run", fake_run)

    with caplog.at_level("ERROR", logger=reconcile_mod.logger.name):
        assert (
            reconcile_mod._ensure_unit_active(
                "jasper-camilla.service",
                reason="active-leader-bake",
            )
            is False
        )

    fields = event_fields(caplog, "multiroom.reconcile.unit_start_failed")
    assert fields["unit"] == "jasper-camilla.service"
    assert fields["reason"] == "active-leader-bake"
    assert fields["error"] == "cannot spawn systemctl"


def test_ensure_unit_active_contains_bounded_start_timeout(monkeypatch, caplog):
    """Direct/install recovery cannot hang forever behind a systemd job."""
    import subprocess as sp

    def fake_run(argv, **kw):
        if argv[1] == "is-active":
            return sp.CompletedProcess(argv, 3, stdout="inactive\n", stderr="")
        if argv[1] == "start":
            assert kw["timeout"] == reconcile_mod._SYSTEMCTL_BLOCKING_TIMEOUT_SEC
            raise sp.TimeoutExpired(argv, kw["timeout"])
        return sp.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(reconcile_mod.subprocess, "run", fake_run)

    with caplog.at_level("ERROR", logger=reconcile_mod.logger.name):
        assert (
            reconcile_mod._ensure_unit_active(
                "jasper-camilla.service",
                reason="active-leader-bake",
            )
            is False
        )

    assert event_field_maps(
        caplog,
        "multiroom.reconcile.unit_start_failed",
        unit="jasper-camilla.service",
    )


def _refuse_follower_bond(monkeypatch):
    """Make main() take a LIVE fail-safe refusal on a follower."""

    monkeypatch.setattr(reconcile_mod, "output_topology_state", lambda: (True, False))

    def _boom(_cfg):
        raise fc_mod.ActiveFollowerError("graph_unprovable", "nope")

    monkeypatch.setattr(fc_mod, "precheck_active_follower_sync", _boom)
    monkeypatch.setattr(fc_mod, "restore_active_follower_solo_sync", lambda: None)


@pytest.mark.parametrize("armed", [True, False], ids=["armed", "unarmed"])
def test_the_merged_env_outputd_starts_with_carries_the_marker(
    tmp_path, monkeypatch, armed,
):
    """THE SHAPE OUTPUTD ACTUALLY BOOTS ON, through both env layers."""
    from jasper.platform.env_load import outputd_reconciled_env
    from jasper.fanin.coupling import dac_content_lane_marker_armed

    outputd_env = tmp_path / "outputd.env"
    outputd_env.write_text("JASPER_OUTPUTD_BACKEND=alsa\n", encoding="utf-8")
    grouping_env = tmp_path / "grouping-outputd.env"
    grouping_env.write_text(
        "".join(
            f"{k}={v}\n"
            for k, v in bonded_grouping_env(
                _follower(), flat_output_allowed=armed
            ).items()
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "jasper.platform.env_load.OUTPUTD_GROUPING_ENV_FILE", str(grouping_env)
    )

    merged = outputd_reconciled_env(str(outputd_env))

    assert dac_content_lane_marker_armed(merged) is armed


def test_refused_follower_stays_parked_until_solo_unit_plan_succeeds(
    tmp_path,
    monkeypatch,
):

    requested = _follower(leader_addr="192.168.1.50")
    _patch_main_io(monkeypatch, tmp_path, requested)
    _refuse_follower_bond(monkeypatch)
    status_path = tmp_path / "grouping-follower-status.json"

    def fail_plan(_decision):
        in_progress = json.loads(status_path.read_text())
        assert in_progress["local_sources_allowed"] is False
        return 1

    monkeypatch.setattr(reconcile_mod, "_apply", fail_plan)

    assert main([]) == 1
    final = json.loads(status_path.read_text())
    assert final["local_sources_allowed"] is False
