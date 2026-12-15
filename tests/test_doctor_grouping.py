# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the jasper-doctor grouping domain."""
from __future__ import annotations

import subprocess
from types import SimpleNamespace

import pytest

from jasper.cli.doctor import _evidence, grouping
from jasper.multiroom.tts_route import VOICE_PARK_ENV
from jasper.service_state.tts_routing import (
    FANIN_TTS_SOCKET,
    OUTPUTD_TTS_SOCKET,
    VOICE_TTS_SOCKET_ENV,
)

from .doctor_test_support import (
    _grouping_cfg,
    _make_unit_states_fake,
    _registered_check_names,
)
from jasper.audio_routes.output_topology_store import save_output_topology

_LEADER = dict(enabled=True, role="leader", channel="left", bond_id="x")
_FOLLOWER = dict(
    enabled=True,
    role="follower",
    channel="right",
    bond_id="living-room",
    leader_addr="192.168.1.50",
)


def _patch_grouping(monkeypatch, cfg, *, unit_states=None):
    """Stub the grouping check's IO."""
    import jasper.multiroom.config as mr_config

    overrides = {u: {"active_state": s} for u, s in (unit_states or {}).items()}
    monkeypatch.setattr(mr_config, "load_config", lambda *a, **k: cfg)
    monkeypatch.setattr(
        _evidence, "read_unit_states",
        _make_unit_states_fake(overrides, default_active_state="inactive"),
    )
    # No producer-feed stubbing: check_grouping injects leader_tap_path=""
    # unconditionally (no music producer exists yet), so a bonded leader
    # honestly derives degraded.


# ------------------------------------------------------------ snapcast install


@pytest.mark.parametrize(
    "cfg_kwargs, installed, status, reason",
    [
        (_LEADER, True, "ok", ""),
        # The JTS5 root state (2026-06-23): grouping enabled, binaries still
        # absent because provisioning failed or was skipped. The FAIL carries
        # the install command so that cannot stay invisible.
        (_LEADER, False, "fail", grouping.REASON_SNAPCAST_BINARY_MISSING),
    ],
    ids=["present", "missing"],
)
def test_check_grouping_snapcast_installed_verdicts(
    monkeypatch, cfg_kwargs, installed, status, reason
):
    _patch_grouping(monkeypatch, _grouping_cfg(**cfg_kwargs))
    monkeypatch.setattr(
        "shutil.which", lambda name: f"/usr/bin/{name}" if installed else None
    )

    r = grouping.check_grouping_snapcast_installed()

    assert r.status == status
    assert r.reason == reason


# ------------------------------------------------------------ snapcast version
#
# A live probe (bounded), never a record. Drift warns for visibility rather
# than failing: no apt pin exists to enforce VALIDATED_SNAPCAST_VERSION.


def _probe(returncode=0, stdout="", stderr="", raises=None):
    def run(argv, **kw):
        if raises is not None:
            raise raises
        return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)

    return run


_LINKER_ERROR = (
    "snapclient: error while loading shared libraries: "
    "libboost_program_options.so.1.83.0: cannot open shared object file: "
    "No such file or directory"
)


@pytest.mark.parametrize(
    "cfg_kwargs, installed, run, status, reason",
    [
        (
            _LEADER, False, None, "skipped",
            grouping.REASON_SNAPCAST_NOT_INSTALLED,
        ),
        # A probe that cannot even run (timeout, vanished binary) skips rather
        # than manufacturing a verdict.
        (
            _LEADER,
            True,
            _probe(raises=subprocess.TimeoutExpired(cmd="snapclient", timeout=5)),
            "skipped",
            grouping.REASON_SNAPCAST_VERSION_UNKNOWN,
        ),
        # DSF-1: a non-zero exit must never reach the regex parse even though
        # the linker error itself carries a version-shaped token (a linked
        # library's version, not snapclient's own) — pinned here as
        # "version_unknown", never "version_mismatch".
        (
            _LEADER,
            True,
            _probe(returncode=127, stderr=_LINKER_ERROR),
            "skipped",
            grouping.REASON_SNAPCAST_VERSION_UNKNOWN,
        ),
        (
            _LEADER, True, _probe(stdout="not a version\n"), "skipped",
            grouping.REASON_SNAPCAST_VERSION_UNKNOWN,
        ),
        (
            _LEADER, True, _probe(stdout="snapclient v0.31.0\n"), "ok",
            grouping.REASON_SNAPCAST_VERSION_MATCH,
        ),
        (_LEADER, True, _probe(stdout="snapclient v0.32.1\n"), "warn",
         grouping.REASON_SNAPCAST_VERSION_MISMATCH),
    ],
    ids=[
        "not-installed",
        "probe-raises",
        "nonzero-exit",
        "unparseable",
        "match",
        "drift",
    ],
)
def test_check_grouping_snapcast_version_verdicts(
    monkeypatch, cfg_kwargs, installed, run, status, reason
):
    _patch_grouping(monkeypatch, _grouping_cfg(**cfg_kwargs))
    monkeypatch.setattr(
        "shutil.which", lambda name: f"/usr/bin/{name}" if installed else None
    )
    if run is not None:
        monkeypatch.setattr(grouping, "run", run)

    r = grouping.check_grouping_snapcast_version()

    assert r.status == status
    assert r.reason == reason


def test_check_grouping_snapcast_version_stdout_wins_over_stderr(monkeypatch):
    """The concatenation order is load-bearing: snapclient's real version rides
    stdout, but ALSA-lib can print its OWN version-shaped token to stderr, so
    stdout must win the parse."""
    _patch_grouping(monkeypatch, _grouping_cfg(**_LEADER))
    monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(
        grouping,
        "run",
        _probe(
            stdout="snapclient v0.31.0\n",
            stderr="ALSA lib pcm.c:1234:(some_fn) something 9.9.9\n",
        ),
    )

    r = grouping.check_grouping_snapcast_version()

    assert r.status == "ok"
    assert r.reason == grouping.REASON_SNAPCAST_VERSION_MATCH


# --------------------------------------------------------- household credential


@pytest.mark.parametrize(
    "cfg_kwargs, secret_present, status, reason",
    [
        # Solo short-circuits before reading the secret file.
        ({"enabled": False}, False, "skipped", grouping.REASON_NOT_APPLICABLE),
        (_LEADER, True, "ok", ""),
        # RECOVERY drift: bonded but the secret was lost, so /grouping/set is
        # fail-safe-open and the doctor is the only place that loss is visible.
        (_FOLLOWER, False, "warn", grouping.REASON_HOUSEHOLD_CREDENTIAL_MISSING),
    ],
    ids=["solo", "bonded-paired", "bonded-unpaired"],
)
def test_check_grouping_household_credential_verdicts(
    monkeypatch, tmp_path, cfg_kwargs, secret_present, status, reason
):
    import jasper.control.household_credential as hc

    secret = tmp_path / "household_secret"
    if secret_present:
        secret.write_text("s\n")
    monkeypatch.setattr(hc, "SECRET_FILE", str(secret))
    _patch_grouping(monkeypatch, _grouping_cfg(**cfg_kwargs))

    r = grouping.check_grouping_household_credential()

    assert r.status == status
    assert r.reason == reason


# --------------- leader pipe (+ folded-in AirPlay-latency fit finding) ---------


def _wired_leader_config_text() -> str:
    """A real File->SNAPFIFO leader bake, satisfying ``playback_is_pipe`` the
    same way ``jasper.active_speaker``'s emitter does (see
    test_active_speaker_program_bake.py)."""
    from jasper.active_speaker.camilla_yaml.emit_program_bake import (
        emit_active_speaker_program_bake_config,
    )
    from jasper.sound.profile import SoundProfile

    return emit_active_speaker_program_bake_config(SoundProfile(enabled=False))


def _wire_leader_pipe(monkeypatch, tmp_path, *, config_text: str | None = None):
    config_path = tmp_path / "camilla.yml"
    config_path.write_text(
        config_text if config_text is not None else _wired_leader_config_text()
    )
    _evidence.evidence.seed("camilla_config", (tmp_path / "statefile.yml", str(config_path)))


def test_check_grouping_leader_pipe_skips_when_not_an_active_leader(monkeypatch):
    _patch_grouping(monkeypatch, _grouping_cfg(enabled=False))

    r = grouping.check_grouping_leader_pipe()

    assert r.status == "skipped"
    assert r.reason == grouping.REASON_NOT_APPLICABLE


def test_check_grouping_leader_pipe_warns_when_not_wired(monkeypatch, tmp_path):
    _patch_grouping(monkeypatch, _grouping_cfg(**_LEADER))
    _wire_leader_pipe(monkeypatch, tmp_path, config_text="devices:\n  playback:\n    type: Alsa\n")

    r = grouping.check_grouping_leader_pipe()

    assert r.status == "warn"
    assert r.reason == grouping.REASON_LEADER_PIPE_NOT_WIRED


@pytest.mark.parametrize(
    "frames, reason",
    [
        # Absence => the default ~2.0 s budget (the free regime).
        (None, ""),
        # A short sender-notified budget makes the fold-in's own reason win
        # the row — the pipe being wired is not itself a finding.
        (5000, grouping.REASON_AIRPLAY_LATENCY_TIGHT),
    ],
    ids=["fits", "tight"],
)
def test_check_grouping_leader_pipe_folds_in_airplay_latency_fit(
    monkeypatch, tmp_path, frames, reason
):
    import jasper.multiroom.airplay_latency as al

    _patch_grouping(monkeypatch, _grouping_cfg(**_LEADER, buffer_ms=400))
    _wire_leader_pipe(monkeypatch, tmp_path)
    monkeypatch.setattr(al, "read_notified_frames", lambda *a, **k: frames)

    r = grouping.check_grouping_leader_pipe()

    assert r.status == "ok"
    assert r.reason == reason


# --- camilla#2 endpoint-crossover unit (Stage B B1, INERT) ----------------


def _active_leader_topology(monkeypatch, tmp_path):
    """An ACTIVE-LEADER context: a roleful/protected output topology plus a
    bonded-leader grouping config. Leaves `grouping.run` patchable."""
    import jasper.multiroom.config as mr_config
    from tests.active_speaker_fixtures import _active_topology

    topology_path = tmp_path / "output_topology.json"
    save_output_topology(_active_topology("mono", "active_2_way"), path=topology_path)
    monkeypatch.setenv("JASPER_OUTPUT_TOPOLOGY_PATH", str(topology_path))
    monkeypatch.setattr(
        mr_config, "load_config", lambda *a, **k: _grouping_cfg(**_LEADER)
    )


@pytest.mark.parametrize(
    "cfg_kwargs",
    [{"enabled": False}, _FOLLOWER],
    ids=["solo", "follower"],
)
def test_check_crossover_unit_skips_when_not_an_active_leader(
    monkeypatch, cfg_kwargs
):
    """Not an active member, or an active follower (not the leader half of the
    pair): both skip before touching topology or systemd."""
    _patch_grouping(monkeypatch, _grouping_cfg(**cfg_kwargs))

    r = grouping.check_crossover_unit_installed()

    assert r.status == "skipped"
    assert r.reason == grouping.REASON_NOT_APPLICABLE


def test_check_crossover_unit_skips_for_a_passive_leader(monkeypatch, tmp_path):
    """A bonded LEADER whose topology has NO roleful/protected outputs runs no
    per-driver crossover, so camilla#2 is n/a."""
    from tests.active_speaker_fixtures import _topology

    topology_path = tmp_path / "output_topology.json"
    save_output_topology(_topology([]), path=topology_path)
    monkeypatch.setenv("JASPER_OUTPUT_TOPOLOGY_PATH", str(topology_path))
    _patch_grouping(monkeypatch, _grouping_cfg(**_LEADER))

    r = grouping.check_crossover_unit_installed()

    assert r.status == "skipped"
    assert r.reason == grouping.REASON_NOT_APPLICABLE


@pytest.mark.parametrize(
    "returncode, systemd_analyze, status, reason",
    [
        # `systemctl cat` nonzero: the unit is not installed, so the reconciler
        # would have nothing to arm.
        (1, "/usr/bin/systemd-analyze", "warn",
         grouping.REASON_CROSSOVER_UNIT_MISSING),
        (0, "/usr/bin/systemd-analyze", "ok", ""),
        # No systemd-analyze on a dev box: skipped with an explicit note,
        # never a false warn.
        (0, None, "skipped", grouping.REASON_CROSSOVER_UNIT_UNVERIFIED),
    ],
    ids=["not-installed", "installed", "no-systemd-analyze"],
)
def test_check_crossover_unit_active_leader_verdicts(
    monkeypatch, tmp_path, returncode, systemd_analyze, status, reason
):
    _active_leader_topology(monkeypatch, tmp_path)
    monkeypatch.setattr(
        _evidence,
        "read_unit_states",
        _make_unit_states_fake(
            {
                "jasper-camilla-crossover.service": {
                    "load_state": "loaded" if returncode == 0 else "not-found",
                },
            },
            default_active_state="inactive",
        ),
    )
    monkeypatch.setattr(
        grouping,
        "run",
        lambda argv, *a, **kw: SimpleNamespace(
            returncode=returncode, stdout="", stderr=""
        ),
    )
    monkeypatch.setattr(grouping.shutil, "which", lambda _n: systemd_analyze)

    r = grouping.check_crossover_unit_installed()

    assert r.status == status
    assert r.reason == reason


# ------------------------------------------------------------- check_grouping


def test_check_grouping_invalid_config_warns(monkeypatch):
    cfg = _grouping_cfg(
        enabled=True,
        role="leader",
        channel="left",
        error="JASPER_GROUPING_BOND_ID is empty (grouping is on)",
    )
    _patch_grouping(monkeypatch, cfg)

    r = grouping.check_grouping()

    assert r.status == "warn"
    assert r.reason == grouping.REASON_CONFIG_INVALID


def test_check_grouping_healthy_row_reason_is_a_string(monkeypatch):
    # The report schema types `reason` as a string on every row.
    _patch_grouping(monkeypatch, _grouping_cfg(**_FOLLOWER))
    monkeypatch.setattr(
        grouping, "_grouping_runtime",
        lambda _cfg: {"health": "ok", "detail": "up", "pair_lock": {"status": "off"}},
    )

    r = grouping.check_grouping()

    assert (r.status, r.reason) == ("ok", "")


def test_check_grouping_leader_reads_degraded_when_config_not_piped(
    monkeypatch, tmp_path
):
    """Increment 5 honest state: with both snap units active but the leader's
    ACTIVE CamillaDSP config not writing the snapserver pipe (the bond apply
    did not land), the bond is silent."""
    # Pin the statefile to a missing path so a dev machine with real CamillaDSP
    # state cannot flip the result.
    monkeypatch.setenv("JASPER_CAMILLA_STATEFILE", str(tmp_path / "absent.yml"))
    _patch_grouping(
        monkeypatch,
        _grouping_cfg(
            enabled=True, role="leader", channel="left", bond_id="living-room"
        ),
        unit_states={
            "jasper-snapserver.service": "active",
            "jasper-snapclient.service": "active",
        },
    )

    r = grouping.check_grouping()

    assert r.status == "warn"
    assert r.reason == grouping.REASON_RUNTIME_DEGRADED


@pytest.mark.parametrize(
    "snapclient_state, dac_content, status, reason",
    [
        # Health degraded (leader unreachable) wins outright — reported once,
        # never doubled up with the pair-lock verdict it also drives.
        ("failed", None, "warn", grouping.REASON_RUNTIME_DEGRADED),
        # Health ok, no local outputd STATUS to read: the pair lock's own
        # terminal branch — clock lock is unobservable from Snapcast RPC,
        # which is `ok` with a reason, not a permanent warn (ADR-0233 r.3).
        ("active", None, "ok", grouping.REASON_PAIR_LOCK_UNKNOWN),
        # Health ok, local FIFO serving bytes: same terminal branch — bytes
        # flowing is not proof of clock lock, still `ok` with a reason.
        (
            "active", {"enabled": True, "serving_fifo": True}, "ok",
            grouping.REASON_PAIR_LOCK_UNKNOWN,
        ),
        # Health ok, local FIFO NOT serving bytes: the pair lock's own
        # degraded branch.
        (
            "active", {"enabled": True, "serving_fifo": False}, "warn",
            grouping.REASON_PAIR_LOCK_DEGRADED,
        ),
    ],
    ids=[
        "unreachable-leader",
        "pair-lock-unknown-no-status",
        "pair-lock-unknown-clock-unobservable",
        "pair-lock-degraded-fifo-not-serving",
    ],
)
def test_check_grouping_follower_verdicts(
    monkeypatch, snapclient_state, dac_content, status, reason
):
    _patch_grouping(
        monkeypatch,
        _grouping_cfg(**_FOLLOWER),
        unit_states={"jasper-snapclient.service": snapclient_state},
    )
    if dac_content is not None:
        monkeypatch.setattr(
            _evidence,
            "read_status_socket",
            lambda _path, *, timeout=2.0: {"dac_content": dac_content},
        )

    r = grouping.check_grouping()

    assert r.status == status
    assert r.reason == reason


def _solo_tts_lane(monkeypatch, voice_env_path):
    """Run the TTS-lane check on a solo box, with the systemctl surface
    limited to the unit's inline `Environment=` directive — all it can ever
    report, since it never reads `EnvironmentFile=` layers."""
    import jasper.multiroom.config as mr_config

    # Imported BEFORE the patch below: it copies env_load's constant at import
    # time, so importing it inside the patched window would bake in the tmp path.
    import jasper.multiroom.reconcile  # noqa: F401

    monkeypatch.setattr(mr_config, "load_config", lambda *a, **k: _grouping_cfg())
    monkeypatch.setattr("jasper.platform.env_load.VOICE_GROUPING_ENV_FILE", str(voice_env_path))
    _evidence.evidence.seed(
        "prop:Environment:jasper-voice",
        [f"{VOICE_TTS_SOCKET_ENV}={FANIN_TTS_SOCKET}"],
    )
    return grouping.check_grouping_tts_lane()


@pytest.mark.parametrize(
    "file_text, enabled, active, state",
    [
        (None, False, "inactive", "off"),
        ("JASPER_GROUPING=off\n", False, "inactive", "off"),
        ("JASPER_GROUPING=on\n", True, "inactive", "on"),
        ("JASPER_GROUPING=off\n", False, "active", "on"),
        ("DIR", False, "inactive", "unknown"),
    ],
    ids=["missing", "off", "on", "off-but-unit-active", "unreadable"],
)
def test_grouping_gate_says_off_only_on_positive_evidence(
    monkeypatch, tmp_path, file_text, enabled, active, state,
):
    env = tmp_path / "grouping.env"
    if file_text == "DIR":
        env.mkdir()
    elif file_text is not None:
        env.write_text(file_text)
    monkeypatch.setattr(grouping, "GROUPING_ENV_FILE", str(env))
    _patch_grouping(
        monkeypatch, _grouping_cfg(**_LEADER) if enabled else _grouping_cfg(),
        unit_states={"jasper-snapclient.service": active},
    )
    verdict = grouping.grouping_gate()
    assert verdict.state == state
    if state != "on":
        assert verdict.evidence["gate"] == "grouping"
        assert verdict.evidence["file_status"] == (
            "unreadable" if state == "unknown" else "missing" if file_text is None else "loaded"
        )


def test_grouping_off_still_reports_a_leftover_park_flag_in_the_built_report(
    monkeypatch, tmp_path,
):
    """The TTS-lane check sits in the gate's ``runs_when_off``: a solo box with a
    stale VOICE_PARK=1 is a deaf speaker, not a calm "grouping off"."""
    from jasper.cli.doctor import _harness

    voice_env = tmp_path / "grouping-voice.env"
    voice_env.write_text(f"{VOICE_PARK_ENV}=1\n")
    monkeypatch.setattr(grouping, "GROUPING_ENV_FILE", str(tmp_path / "absent.env"))
    _patch_grouping(monkeypatch, _grouping_cfg())
    import jasper.multiroom.reconcile  # noqa: F401
    monkeypatch.setattr("jasper.platform.env_load.VOICE_GROUPING_ENV_FILE", str(voice_env))
    _evidence.evidence.seed(
        "prop:Environment:jasper-voice",
        [f"{VOICE_TTS_SOCKET_ENV}={FANIN_TTS_SOCKET}"],
    )
    built = {
        c.id: c for c in _harness._build_doctor_checks(SimpleNamespace(), "full")
        if c.module == "grouping"
    }
    assert set(built) == {
        "check_grouping_module", "check_grouping_ring_device", "check_grouping_tts_lane",
    }
    gate_row = built["check_grouping_module"].check()
    assert (gate_row.status, gate_row.reason) == ("skipped", grouping.REASON_GROUPING_OFF)
    lane = built["check_grouping_tts_lane"].check()
    assert (lane.status, lane.reason) == ("warn", grouping.REASON_TTS_PARK_FLAG_DRIFT)


@pytest.mark.parametrize(
    "grouping_env_text, reason",
    [
        (
            f"{VOICE_TTS_SOCKET_ENV}={OUTPUTD_TTS_SOCKET}\n",
            grouping.REASON_TTS_SOCKET_DRIFT,
        ),
        (f"{VOICE_PARK_ENV}=1\n", grouping.REASON_TTS_PARK_FLAG_DRIFT),
        # Present-but-empty resolves to an empty socket path, which breaks
        # playout exactly like a wrong one — key ABSENCE is the only no-drift.
        (f"{VOICE_TTS_SOCKET_ENV}=\n", grouping.REASON_TTS_SOCKET_DRIFT),
    ],
    ids=["stale-socket-override", "stale-park-flag", "present-but-empty-socket"],
)
def test_check_grouping_tts_lane_reads_the_environmentfile_authority(
    monkeypatch, tmp_path, grouping_env_text, reason
):
    """`systemctl show -p Environment` reports inline `Environment=` directives
    only, so a solo box whose reconciler-owned grouping-voice.env still carries
    a bonded override read green through both solo guards (#2387)."""
    env_file = tmp_path / "grouping-voice.env"
    env_file.write_text(grouping_env_text)

    r = _solo_tts_lane(monkeypatch, env_file)

    assert r.status == "warn"
    assert r.reason == reason


def test_check_grouping_tts_lane_warns_when_the_authority_is_unreadable(
    monkeypatch, tmp_path
):
    """An unreadable grouping-voice.env must not fail soft into the inline env:
    that reprints the #2387 false green."""
    unreadable = tmp_path / "grouping-voice.env"
    unreadable.mkdir()

    r = _solo_tts_lane(monkeypatch, unreadable)

    assert r.status == "warn"
    assert r.reason == grouping.REASON_TTS_VOICE_ENV_UNRESOLVED


@pytest.mark.parametrize(
    "check_name",
    [
        "check_grouping_snapcast_version",
        "check_crossover_unit_installed",
        "check_grouping",
    ],
)
def test_grouping_checks_are_registered(check_name):
    assert check_name in _registered_check_names()
