# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

import dataclasses
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from jasper.cli.doctor import _evidence, _shared, renderers
from jasper.cli.doctor.renderers import _classify_mux_mode
from jasper.local_sources.music_sources import MUSIC_SOURCES

from tests.doctor_test_support import _fresh_cfg, _grouping_cfg


def _seed_unit_states(**by_unit):
    """``evidence.unit_state(unit)`` then answers without a ``systemctl`` call."""
    fields = ("unit", "load_state", "active_state", "sub_state",
              "unit_file_state", "result", "n_restarts", "main_pid")
    states = {
        unit: {f: overrides.get(f) for f in fields} | {"unit": unit}
        for unit, overrides in by_unit.items()
    }
    _evidence.evidence.seed("units", states)


def _seed_unit_environment(monkeypatch, **by_unit):
    monkeypatch.setattr(
        _evidence,
        "read_unit_property",
        lambda prop, units, *, timeout: [by_unit.get(u, "") for u in units],
    )


@pytest.mark.parametrize(
    "fact,status,reason",
    [
        (None, "skipped", "airplay_cleanup_unavailable"),
        ({"status": "unobserved", "reason": "not_attempted"}, "skipped", "not_attempted"),
        ({"status": "unobserved", "reason": "cleanup_pending"}, "skipped", "cleanup_pending"),
        ({"status": "ok", "reason": "drop_acknowledged"}, "ok", "drop_acknowledged"),
        ({"status": "ok", "reason": "receiver_absent"}, "ok", "receiver_absent"),
        ({"status": "degraded", "reason": "stop_unconfirmed"}, "warn", "stop_unconfirmed"),
        ({"status": "degraded", "reason": "cleanup_failed"}, "warn", "cleanup_failed"),
    ],
)
def test_airplay_cleanup_projects_mux_outcome(fact, status, reason):
    _evidence.evidence.seed("control_state", _evidence.StatusRead({
        "source_selection": {"airplay_session_cleanup": fact},
    }))
    result = renderers.check_airplay_session_cleanup()
    assert (result.status, result.reason) == (status, reason)


def _seed_bt_agent_running():
    _seed_unit_states(
        **{"bt-agent.service": {"load_state": "loaded", "active_state": "active",
                                 "sub_state": "running"}},
    )


_JTS_BT_AGENT_EXEC = "/opt/jasper/.venv/bin/jasper-bluetooth-agent"


def _bt_show(discoverable: str, pairable: str) -> SimpleNamespace:
    return SimpleNamespace(
        returncode=0,
        stdout=f"\tPowered: yes\n\tDiscoverable: {discoverable}\n\tPairable: {pairable}\n",
        stderr="",
    )


def _run_bt_pairing_probe(monkeypatch, *, exec_path: str, bt_result):
    """``bluetoothctl show`` is the only subprocess; the wrong-agent case returns
    before it."""
    _evidence.evidence.seed(
        "prop:ExecStart:bt-agent.service", [f"{{ path={exec_path} ; }}"],
    )

    def fake_run(cmd, *args, **kwargs):
        if cmd == ["bluetoothctl", "show"]:
            if isinstance(bt_result, Exception):
                raise bt_result
            return bt_result
        raise AssertionError(cmd)

    monkeypatch.setattr(renderers, "run", fake_run)


@pytest.mark.parametrize(
    "exec_path, bt_result, status, reason",
    [
        (_JTS_BT_AGENT_EXEC, _bt_show("no", "no"), "ok", ""),
        ("/usr/bin/bt-agent", _bt_show("no", "no"), "fail", "REASON_BT_PAIRING_WRONG_AGENT"),
        (
            # The wrong-agent fail wins when bluetoothctl is missing too, so a skip
            # can never mask it.
            "/usr/bin/bt-agent", FileNotFoundError("bluetoothctl"), "fail",
            "REASON_BT_PAIRING_WRONG_AGENT",
        ),
        (
            _JTS_BT_AGENT_EXEC, _bt_show("no", "yes"), "warn",
            "REASON_BT_PAIRING_PAIRABLE_WITHOUT_DISCOVERABLE",
        ),
        (_JTS_BT_AGENT_EXEC, _bt_show("yes", "yes"), "warn", "REASON_BT_PAIRING_WINDOW_OPEN"),
        (
            _JTS_BT_AGENT_EXEC, FileNotFoundError("bluetoothctl"), "skipped",
            "REASON_BT_PAIRING_BLUETOOTHCTL_UNAVAILABLE",
        ),
        (
            _JTS_BT_AGENT_EXEC,
            SimpleNamespace(returncode=1, stdout="", stderr="no default controller"),
            "warn", "REASON_BT_PAIRING_ADAPTER_STATE_UNKNOWN",
        ),
        (
            _JTS_BT_AGENT_EXEC,
            SimpleNamespace(returncode=0, stdout="\tPowered: yes\n", stderr=""),
            "warn", "REASON_BT_PAIRING_ADAPTER_STATE_UNKNOWN",
        ),
    ],
    ids=[
        "ok", "wrong-agent", "wrong-agent-bluetoothctl-also-missing",
        "pairable-without-discoverable", "window-open",
        "bluetoothctl-missing", "show-failed", "state-not-reported",
    ],
)
def test_check_bluetooth_pairing_policy_verdicts(
    monkeypatch, exec_path, bt_result, status, reason,
):
    """Without `bluetoothctl` the gate was never observed, so the row is skipped.
    Every other arm is an answer, so it is a finding."""
    _seed_bt_agent_running()
    _run_bt_pairing_probe(monkeypatch, exec_path=exec_path, bt_result=bt_result)

    r = renderers.check_bluetooth_pairing_policy()

    assert r.status == status
    assert r.reason == (getattr(renderers, reason) if reason else "")


_AIRPLAY_RESOLVED_ROW = (
    '=;wlan0;IPv4;JTS3;AirPlay Remote Video;local;jts3.local;'
    '192.168.1.50;7000;"fv=1"\n'
)
_AIRPLAY_BROWSE_ROW_ONLY = "+;wlan0;IPv4;JTS3;AirPlay Remote Video;local\n"
_AIRPLAY_OTHER_HOST_ROW = (
    '=;wlan0;IPv4;Other;AirPlay Remote Video;local;other.local;'
    '192.168.1.50;7000;"fv=1"\n'
)


def _seed_airplay_avahi(monkeypatch, stdout: str) -> None:
    monkeypatch.setattr(
        renderers.shutil, "which",
        lambda name: "/usr/bin/avahi-browse" if name == "avahi-browse" else None,
    )

    def fake_run(cmd, timeout=5.0):
        if cmd[0] == "hostname":
            return SimpleNamespace(returncode=0, stdout="jts3\n", stderr="")
        return SimpleNamespace(returncode=0, stdout=stdout, stderr="")

    monkeypatch.setattr(renderers, "run", fake_run)


def _seed_airplay_intentionally_off(monkeypatch) -> None:
    monkeypatch.setattr(renderers, "parked_follower_result", lambda _label: None)
    monkeypatch.setattr(renderers, "source_intent_enabled", lambda source: False)
    _seed_unit_states(**{
        "shairport-sync.service": {"active_state": "inactive"},
        "nqptp.service": {"active_state": "inactive"},
    })


def _seed_airplay_empty_hostname(monkeypatch) -> None:
    monkeypatch.setattr(
        renderers.shutil, "which",
        lambda name: "/usr/bin/avahi-browse" if name == "avahi-browse" else None,
    )
    monkeypatch.setattr(
        renderers, "run",
        lambda cmd, timeout=5.0: SimpleNamespace(returncode=0, stdout="", stderr=""),
    )


@pytest.mark.parametrize(
    "setup,expected_status,expected_reason",
    [
        pytest.param(
            lambda m: _seed_airplay_avahi(m, _AIRPLAY_RESOLVED_ROW),
            "ok", "", id="resolved_row_for_our_host",
        ),
        pytest.param(
            lambda m: _seed_airplay_avahi(m, _AIRPLAY_BROWSE_ROW_ONLY),
            "fail", "airplay_advert_not_resolved", id="only_browse_row_for_us",
        ),
        pytest.param(
            lambda m: _seed_airplay_avahi(m, _AIRPLAY_OTHER_HOST_ROW),
            "fail", "airplay_advert_not_resolved",
            id="resolved_row_for_other_host",
        ),
        pytest.param(
            _seed_airplay_intentionally_off,
            "ok", "source_off", id="unit_inactive_is_skipped",
        ),
        pytest.param(
            _seed_airplay_empty_hostname,
            "skipped", "hostname_unreadable", id="empty_hostname_is_skipped",
        ),
    ],
)
def test_check_airplay_advert_resolves_verdicts(
    monkeypatch, setup, expected_status, expected_reason,
):
    """A stranded SRV/TXT record still shows a `+` row, or another host's `=` row.
    Only a resolved `=` row that names this speaker counts."""
    setup(monkeypatch)

    r = renderers.check_airplay_advert_resolves()

    assert r.status == expected_status
    assert r.reason == expected_reason


def _spotify_cfg(monkeypatch, tmp_path, tokens):
    """One registered account per ``tokens`` entry; a true value has a cache."""
    accounts = []
    for name, has_token in tokens.items():
        cache = tmp_path / f"{name}.json"
        if has_token:
            cache.write_text("{}")
        accounts.append({"name": name, "cache_path": str(cache)})
    path = tmp_path / "accounts.json"
    path.write_text(json.dumps({"accounts": accounts}))
    return _fresh_cfg(
        monkeypatch,
        GEMINI_API_KEY="AIzaSyTest",
        SPOTIFY_CLIENT_ID="test-client-id",
        JASPER_SPOTIFY_ACCOUNTS_PATH=str(path),
    )


@pytest.mark.parametrize(
    ("tokens", "status", "reason"),
    [
        pytest.param({}, "skipped", renderers.REASON_SPOTIFY_NOT_CONFIGURED, id="none"),
        pytest.param({"a": True}, "ok", "", id="linked"),
        pytest.param({"a": False}, "warn", renderers.REASON_SPOTIFY_NO_TOKENS, id="no-token"),
        pytest.param(
            {"a": True, "b": False}, "warn", renderers.REASON_SPOTIFY_NO_TOKENS,
            id="one-of-two",
        ),
    ],
)
def test_an_account_with_no_token_is_one_warning(
    monkeypatch, tmp_path, tokens, status, reason,
):
    result = renderers.check_spotify_cache(_spotify_cfg(monkeypatch, tmp_path, tokens))

    assert (result.status, result.reason) == (status, reason)


@pytest.mark.parametrize(
    ("states", "status", "reason"),
    [
        # "Spotify auth" already warns on this account.
        pytest.param(
            {"a": "needs_oauth"}, "skipped", renderers.REASON_SPOTIFY_NOT_CONFIGURED,
            id="no-token",
        ),
        pytest.param(
            {"a": "revoked"}, "warn", renderers.REASON_SPOTIFY_RELINK_NEEDED, id="revoked",
        ),
        pytest.param(
            {"a": "ok", "b": "revoked"}, "warn", renderers.REASON_SPOTIFY_RELINK_NEEDED,
            id="one-of-two-revoked",
        ),
        pytest.param(
            {"a": "error"}, "warn", renderers.REASON_SPOTIFY_LOGIN_UNCHECKED, id="no-network",
        ),
    ],
)
def test_the_connect_row_asks_for_a_new_link_only_when_a_login_is_dead(
    monkeypatch, tmp_path, states, status, reason,
):
    from jasper.local_sources import spotify_router

    cfg = _spotify_cfg(monkeypatch, tmp_path, {n: s != "needs_oauth" for n, s in states.items()})
    devices = {"devices": [{"name": cfg.spotify_device_name}]}
    built = spotify_router.BuildResult(
        clients={
            n: SimpleNamespace(sp=SimpleNamespace(devices=lambda: devices))
            for n, s in states.items() if s == "ok"
        },
        statuses=[spotify_router.AccountStatus(n, s) for n, s in states.items()],
    )
    monkeypatch.setattr(spotify_router, "build_clients", lambda *_a, **_k: built)

    result = renderers.check_spotify_connect_device(cfg)

    assert (result.status, result.reason) == (status, reason)


def test_renderer_resolvable_all_ok(monkeypatch):
    monkeypatch.setattr(
        renderers, "_renderer_device_shairport", lambda: "shairport_substream"
    )
    monkeypatch.setattr(
        renderers, "_renderer_device_librespot", lambda: "librespot_substream"
    )
    monkeypatch.setattr(
        renderers, "_renderer_device_bluealsa", lambda: "bluealsa_substream"
    )
    monkeypatch.setattr(
        renderers,
        "_systemd_unit_user",
        lambda unit: ({
            "shairport-sync.service": "shairport-sync",
            "librespot.service": "librespot",
            "bluealsa-aplay.service": None,  # root
        }[unit], "loaded"),
    )
    monkeypatch.setattr(
        renderers,
        "_probe_open_as_user",
        lambda dev, user: (renderers.ProbeOutcome.OPENED, ""),
    )
    r = renderers.check_renderer_device_resolvable()
    assert r.status == "ok"
    assert r.reason == ""
    assert [
        (p.name, p.user, p.device, p.outcome)
        for p in renderers.renderer_probes()
    ] == [
        ("shairport-sync", "shairport-sync", "shairport_substream",
         renderers.PROBE_RESOLVED),
        ("librespot", "librespot", "librespot_substream", renderers.PROBE_RESOLVED),
        ("bluealsa-aplay", "root", "bluealsa_substream",
         renderers.PROBE_RESOLVED),
    ]


# Same box, same command, a PCM name that resolves nowhere.
_UNKNOWN_PCM_STDERR = (
    "ALSA lib pcm.c:2722:(snd_pcm_open_noupdate) Unknown PCM jts_no_such_pcm\n"
    "aplay: main:850: audio open error: No such file or directory\n"
)

# Renderer units declare `Slice=jts-audio.slice`, so an owner's cgroup is not
# under /system.slice/.
_OWNED_CGROUP = "0::/jts.slice/jts-audio.slice/librespot.service\n"
_STRAY_CGROUP = "0::/user.slice/user-1000.slice/session-1461.scope\n"
# A same-named unit run by a per-user manager must not satisfy the gate.
_USER_MANAGER_CGROUP = (
    "0::/user.slice/user-1000.slice/user@1000.service/app.slice/"
    "librespot.service\n"
)


# aplay's refusal for an snd-aloop substream that has a writer. Aloop lanes
# refuse at `snd_pcm_open`, so this is their only marker: no ioplug line, no
# `rc=-16`.
_BUSY_ALOOP_STDERR = "aplay: main:850: audio open error: Device or resource busy\n"

# Pushes the busy marker off both ends of the stderr, so no fixed slice can
# classify.
_ALSA_CONFIG_WARNING = "ALSA lib conf.c:5205:(parse_args) Unknown parameter CARD\n"

_ALOOP_OWNER_PID = 4242


class _FakeProcPath:
    """The cgroup file of the lane's owner pid, as the ownership gate reads it."""

    def __init__(self, text):
        self._text = text

    def read_text(self):
        if isinstance(self._text, BaseException):
            raise self._text
        return self._text


_OUTCOME = renderers.ProbeOutcome
#: librespot's ALSA device — its private snd-aloop fan-in lane.
_ALOOP = "librespot_substream"

# Name, device, probe result (exit code and stderr, or an exception), cgroup of
# the lane's owner pid, verdict, check status.
_PROBE_ROWS = [
    # The probe reached the single-writer refusal, so the PCM resolved.
    ("busy-owned", _ALOOP, (1, _BUSY_ALOOP_STDERR),
     _OWNED_CGROUP, _OUTCOME.BUSY, "ok"),
    # Fail closed: an unreadable cgroup proves nothing.
    (
        "cgroup-unreadable", _ALOOP, (1, _BUSY_ALOOP_STDERR),
        PermissionError(13, "Permission denied"), _OUTCOME.BUSY, "fail",
    ),
    # A same-named unit under a per-user manager is not the system unit.
    (
        "user-manager-impostor", _ALOOP, (1, _BUSY_ALOOP_STDERR),
        _USER_MANAGER_CGROUP, _OUTCOME.BUSY, "fail",
    ),
    ("unknown-pcm", _ALOOP, (1, _UNKNOWN_PCM_STDERR),
     _OWNED_CGROUP, _OUTCOME.FAILED, "fail"),
    # A stray process holds the lane, not the renderer.
    ("busy-stray", _ALOOP, (1, _BUSY_ALOOP_STDERR),
     _STRAY_CGROUP, _OUTCOME.BUSY, "fail"),
    # In no lane map, so nothing can prove who holds it.
    ("busy-unknown-device", "some_other_pcm", (1, _BUSY_ALOOP_STDERR),
     _OWNED_CGROUP, _OUTCOME.BUSY, "fail"),
    # The probe never ran. A live writer proves that the renderer opened the
    # lane, not that the probe resolved it as the unit's User=.
    (
        "sudo-refused", _ALOOP, (1, "sudo: a password is required\n"),
        _OWNED_CGROUP, _OUTCOME.FAILED, "fail",
    ),
    # Nothing may key on a fixed slice of stderr.
    (
        "unknown-pcm-plus-a-line", _ALOOP,
        (1, _UNKNOWN_PCM_STDERR + _ALSA_CONFIG_WARNING),
        _OWNED_CGROUP, _OUTCOME.FAILED, "fail",
    ),
    (
        "busy-between-two-warnings", _ALOOP,
        (1, _ALSA_CONFIG_WARNING + _BUSY_ALOOP_STDERR + _ALSA_CONFIG_WARNING),
        _OWNED_CGROUP, _OUTCOME.BUSY, "ok",
    ),
    # A slave open deeper in the chain reports its own busy text, so the marker
    # may not match on a bare substring.
    (
        "slave-busy-then-unknown-pcm", _ALOOP,
        (
            1,
            "ALSA lib pcm_hw.c:1829:(snd_pcm_hw_open) open '/dev/snd/pcmC0D0p'"
            " failed (-16): Device or resource busy\n" + _UNKNOWN_PCM_STDERR,
        ),
        _OWNED_CGROUP, _OUTCOME.FAILED, "fail",
    ),
    # The only success shape.
    (
        "idle-burst-completed", _ALOOP, (0, ""),
        _OWNED_CGROUP, _OUTCOME.OPENED, "ok",
    ),
    # A kill before the burst ends proves nothing.
    (
        "timeout-kill-no-marker", _ALOOP, (124, ""),
        _OWNED_CGROUP, _OUTCOME.FAILED, "fail",
    ),
    # The open is refused at once and the outer `timeout` can land in the
    # hw_params dump after it, so a contended probe can carry both. The marker
    # outranks the exit code.
    (
        "busy-and-timeout-killed", _ALOOP, (124, _BUSY_ALOOP_STDERR),
        _STRAY_CGROUP, _OUTCOME.BUSY, "fail",
    ),
    # `timeout`/sudo could not exec what it was given.
    (
        "exit-126", _ALOOP, (126, "sudo: unable to execute /usr/bin/aplay\n"),
        _OWNED_CGROUP, _OUTCOME.FAILED, "fail",
    ),
    ("exit-127", _ALOOP, (127, "aplay: command not found\n"),
     _OWNED_CGROUP, _OUTCOME.FAILED, "fail"),
    # Nothing ran, so nothing is proven, however healthy the lane looks.
    (
        "exec-missing", _ALOOP, FileNotFoundError("timeout"),
        _OWNED_CGROUP, _OUTCOME.FAILED, "fail",
    ),
    (
        "outer-guard-fired", _ALOOP,
        subprocess.TimeoutExpired(cmd=["timeout", "aplay"], timeout=4.0),
        _OWNED_CGROUP, _OUTCOME.FAILED, "fail",
    ),
    # A fork that cannot allocate on a 1 GB Pi fails this renderer, not the whole
    # check.
    (
        "fork-enomem", _ALOOP, OSError(12, "Cannot allocate memory"),
        _OWNED_CGROUP, _OUTCOME.FAILED, "fail",
    ),
]


@pytest.mark.parametrize(
    ("device", "probe", "cgroup", "expect_outcome", "expect_status"),
    [row[1:] for row in _PROBE_ROWS],
    ids=[row[0] for row in _PROBE_ROWS],
)
def test_probe_verdict_and_check_status(
    monkeypatch, device, probe, cgroup, expect_outcome, expect_status
):
    monkeypatch.setattr(renderers, "_renderer_device_shairport", lambda: None)
    monkeypatch.setattr(renderers, "_renderer_device_bluealsa", lambda: None)
    monkeypatch.setattr(
        renderers, "_renderer_device_librespot", lambda: device
    )
    monkeypatch.setattr(
        renderers, "_systemd_unit_user",
        lambda unit: (
            ("librespot", "loaded") if unit == "librespot.service" else (None, "not-found")
        ),
    )
    monkeypatch.setattr(
        renderers, "_resolve_systemd_env_vars", lambda dev, unit: dev
    )

    argv: list[list[str]] = []

    def fake_run(cmd, timeout=None):
        argv.append(cmd)
        if isinstance(probe, BaseException):
            raise probe
        returncode, stderr = probe
        return SimpleNamespace(returncode=returncode, stdout="", stderr=stderr)

    monkeypatch.setattr(renderers, "run", fake_run)
    # Aloop ownership reads the evidence cache, not `Path`.
    _evidence.evidence.seed(
        "loopback_substreams",
        {i: f"owner_pid : {_ALOOP_OWNER_PID}\n" for i in range(3)},
    )
    real_path = renderers.Path

    def fake_path(arg):
        if str(arg).startswith("/proc/"):
            return _FakeProcPath(cgroup)
        return real_path(arg)

    monkeypatch.setattr(renderers, "Path", fake_path)

    outcome, _ = renderers._probe_open_as_user(device, "pi")
    assert outcome is expect_outcome
    # Non-negotiable #5's command, pinned as a list rather than as source text.
    assert argv[0] == [
        "sudo", "-n", "-u", "pi",
        "env", "LC_ALL=C",
        "timeout", renderers._PROBE_TIMEOUT_SEC,
        "aplay", "-q",
        "-s", renderers.PROBE_FRAMES,
        "-D", device,
        "-c", "2", "-r", "48000", "-f", "S16_LE",
        "/dev/zero",
    ]
    assert renderers.check_renderer_device_resolvable().status == expect_status


def test_ownership_gate_refuses_an_empty_unit(monkeypatch):
    """`"/" in cgroup` matches everything, so an empty unit must fail closed."""
    monkeypatch.setattr(
        renderers, "Path", lambda arg: _FakeProcPath(_OWNED_CGROUP)
    )
    owned, _ = renderers._cgroup_owner_is_unit(1, "")
    assert owned is False


@pytest.mark.parametrize(
    ("load_state", "expect_status"),
    [("not-found", "fail"), ("masked", "fail"), ("loaded", "ok")],
)
def test_absent_unit_is_not_a_root_probe(monkeypatch, load_state, expect_status):
    """An unloaded unit must fail, not silently degrade to a root probe."""
    monkeypatch.setattr(renderers, "_renderer_device_shairport", lambda: None)
    monkeypatch.setattr(renderers, "_renderer_device_bluealsa", lambda: None)
    monkeypatch.setattr(
        renderers, "_renderer_device_librespot", lambda: "librespot_substream"
    )
    monkeypatch.setattr(
        renderers, "_resolve_systemd_env_vars", lambda dev, unit: dev
    )
    monkeypatch.setattr(
        renderers, "_systemd_unit_user",
        lambda unit: (None, load_state if unit == "librespot.service" else "not-found"),
    )
    probed: list[list[str]] = []

    def fake_run(cmd, timeout=None):
        probed.append(cmd)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(renderers, "run", fake_run)
    assert renderers.check_renderer_device_resolvable().status == expect_status
    assert bool(probed) is (load_state == "loaded")


def test_one_unparseable_block_does_not_widen_into_a_roster_wide_none(monkeypatch):
    _seed_unit_states(**{
        unit: {"load_state": "loaded"} for unit in renderers._RENDERER_UNITS
    })
    per_unit = {
        "shairport-sync.service": "shairport-sync",
        "librespot.service": "librespot",
        "bluealsa-aplay.service": "",  # genuinely root
    }
    batched: list[tuple[str, ...]] = []

    def fake_read(prop, units, *, timeout):
        batched.append(tuple(units))
        if len(units) > 1:
            return None  # wrong block count: one unit's reply did not parse
        return [per_unit[units[0]]]

    monkeypatch.setattr(_evidence, "read_unit_property", fake_read)
    assert [
        renderers._systemd_unit_user(unit) for unit in renderers._RENDERER_UNITS
    ] == [
        ("shairport-sync", "loaded"),
        ("librespot", "loaded"),
        (None, "loaded"),
    ]
    # One batched attempt; only its failure costs one call per unit.
    assert batched.count(renderers._RENDERER_UNITS) == 1


def test_renderer_resolvable_catches_pr214_regression(monkeypatch):
    """Non-negotiable 5: the config looks right and the service is active, but the
    unit's own user cannot open the device."""
    monkeypatch.setattr(
        renderers, "_renderer_device_shairport", lambda: "shairport_substream"
    )
    monkeypatch.setattr(
        renderers, "_renderer_device_librespot", lambda: "librespot_substream"
    )
    monkeypatch.setattr(
        renderers, "_renderer_device_bluealsa", lambda: "bluealsa_substream"
    )
    monkeypatch.setattr(
        renderers,
        "_systemd_unit_user",
        lambda unit: ({
            "shairport-sync.service": "shairport-sync",
            "librespot.service": "librespot",
            "bluealsa-aplay.service": None,
        }[unit], "loaded"),
    )

    def fake_probe(dev, user):
        if user == "shairport-sync":
            return (
                renderers.ProbeOutcome.FAILED,
                "ALSA lib pcm.c:2722: Unknown PCM shairport_substream",
            )
        return (renderers.ProbeOutcome.OPENED, "")

    monkeypatch.setattr(renderers, "_probe_open_as_user", fake_probe)

    r = renderers.check_renderer_device_resolvable()
    assert r.status == "fail"
    assert r.reason == renderers.REASON_RENDERER_DEVICE_UNRESOLVABLE
    assert {p.name: p.outcome for p in renderers.renderer_probes()} == {
        "shairport-sync": renderers.PROBE_UNRESOLVABLE,
        "librespot": renderers.PROBE_RESOLVED,
        "bluealsa-aplay": renderers.PROBE_RESOLVED,
    }


def test_renderer_resolvable_failure_names_the_probing_user(monkeypatch):
    """The key fact for any "works as root, fails as non-root" bug."""
    monkeypatch.setattr(
        renderers, "_renderer_device_shairport", lambda: "weird-device"
    )
    monkeypatch.setattr(renderers, "_renderer_device_librespot", lambda: None)
    monkeypatch.setattr(renderers, "_renderer_device_bluealsa", lambda: None)
    monkeypatch.setattr(
        renderers,
        "_systemd_unit_user",
        lambda unit: ("shairport-sync", "loaded"),
    )
    monkeypatch.setattr(
        renderers,
        "_probe_open_as_user",
        lambda d, u: (renderers.ProbeOutcome.FAILED, "open failed"),
    )
    r = renderers.check_renderer_device_resolvable()
    assert r.status == "fail"
    assert r.reason == renderers.REASON_RENDERER_DEVICE_UNRESOLVABLE
    failed = [
        p
        for p in renderers.renderer_probes()
        if p.outcome == renderers.PROBE_UNRESOLVABLE
    ]
    assert [(p.name, p.user) for p in failed] == [
        ("shairport-sync", "shairport-sync")
    ]


def test_renderer_resolvable_skips_missing_renderers(monkeypatch):
    monkeypatch.setattr(
        renderers, "_renderer_device_shairport", lambda: "shairport_substream"
    )
    monkeypatch.setattr(renderers, "_renderer_device_librespot", lambda: None)
    monkeypatch.setattr(renderers, "_renderer_device_bluealsa", lambda: None)
    monkeypatch.setattr(
        renderers,
        "_systemd_unit_user",
        lambda unit: (
            "shairport-sync",
            "loaded" if unit == "shairport-sync.service" else "not-found",
        ),
    )
    monkeypatch.setattr(
        renderers,
        "_probe_open_as_user",
        lambda d, u: (renderers.ProbeOutcome.OPENED, ""),
    )
    r = renderers.check_renderer_device_resolvable()
    assert r.status == "ok"
    assert r.reason == ""
    assert {p.name: p.outcome for p in renderers.renderer_probes()} == {
        "shairport-sync": renderers.PROBE_RESOLVED,
        "librespot": renderers.PROBE_NOT_CONFIGURED,
        "bluealsa-aplay": renderers.PROBE_NOT_CONFIGURED,
    }


@pytest.mark.parametrize("device", ["plughw:Loopback,0,0", None])
def test_a_renderer_off_its_own_lane_is_a_warning(monkeypatch, device):
    """The device opens, but fan-in reads nothing from it, so the source is
    silent. No device at all means the renderer plays to the ALSA default."""
    monkeypatch.setattr(renderers, "_renderer_device_shairport", lambda: device)
    monkeypatch.setattr(
        renderers, "_renderer_device_librespot", lambda: "librespot_substream"
    )
    monkeypatch.setattr(
        renderers, "_renderer_device_bluealsa", lambda: "bluealsa_substream"
    )
    monkeypatch.setattr(renderers, "_systemd_unit_user", lambda unit: (None, "loaded"))
    monkeypatch.setattr(
        renderers,
        "_probe_open_as_user",
        lambda d, u: (renderers.ProbeOutcome.OPENED, ""),
    )

    r = renderers.check_renderer_device_resolvable()

    assert (r.status, r.reason) == ("warn", renderers.REASON_RENDERER_DEVICE_OFF_LANE)
    assert [p.outcome for p in renderers.renderer_probes()] == [
        renderers.PROBE_OFF_LANE, renderers.PROBE_RESOLVED, renderers.PROBE_RESOLVED,
    ]


def test_renderer_resolvable_no_renderers_at_all_is_warn(monkeypatch):
    """Not a fail: it can be a doctor-only image."""
    monkeypatch.setattr(renderers, "_renderer_device_shairport", lambda: None)
    monkeypatch.setattr(renderers, "_renderer_device_librespot", lambda: None)
    monkeypatch.setattr(renderers, "_renderer_device_bluealsa", lambda: None)
    r = renderers.check_renderer_device_resolvable()
    assert r.status == "warn"
    assert r.reason == renderers.REASON_RENDERER_NONE_CONFIGURED


def test_renderer_resolvable_expands_systemd_env_vars(monkeypatch):
    monkeypatch.setattr(
        renderers, "_renderer_device_shairport", lambda: "shairport_substream"
    )  # already literal
    monkeypatch.setattr(
        renderers,
        "_renderer_device_librespot",
        lambda: "${JASPER_LIBRESPOT_DEVICE}",
    )
    monkeypatch.setattr(
        renderers,
        "_renderer_device_bluealsa",
        lambda: "${JASPER_BLUEALSA_DEVICE}",
    )
    monkeypatch.setattr(
        renderers,
        "_systemd_unit_user",
        lambda unit: ({
            "shairport-sync.service": "shairport-sync",
            "librespot.service": "librespot",
            "bluealsa-aplay.service": None,
        }[unit], "loaded"),
    )

    def fake_resolve(device, unit):
        env = {
            "librespot.service": {
                "JASPER_LIBRESPOT_DEVICE": "librespot_substream",
            },
            "bluealsa-aplay.service": {
                "JASPER_BLUEALSA_DEVICE": "bluealsa_substream",
            },
        }.get(unit, {})
        import re

        return re.sub(
            r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}",
            lambda m: env.get(m.group(1), m.group(0)),
            device,
        )

    monkeypatch.setattr(renderers, "_resolve_systemd_env_vars", fake_resolve)

    received: list[str] = []

    def fake_probe(device, user):
        received.append(device)
        return (renderers.ProbeOutcome.OPENED, "")

    monkeypatch.setattr(renderers, "_probe_open_as_user", fake_probe)

    r = renderers.check_renderer_device_resolvable()
    assert r.status == "ok"
    assert r.reason == ""
    assert "librespot_substream" in received
    assert "bluealsa_substream" in received
    assert "${JASPER_LIBRESPOT_DEVICE}" not in received
    assert "${JASPER_BLUEALSA_DEVICE}" not in received
    assert {
        p.name: (p.declared_device, p.device)
        for p in renderers.renderer_probes()
    } == {
        "shairport-sync": ("shairport_substream", "shairport_substream"),
        "librespot": ("${JASPER_LIBRESPOT_DEVICE}", "librespot_substream"),
        "bluealsa-aplay": ("${JASPER_BLUEALSA_DEVICE}", "bluealsa_substream"),
    }


def test_resolve_systemd_env_vars_no_op_when_no_placeholder():
    assert (
        renderers._resolve_systemd_env_vars("librespot_substream", "librespot.service")
        == "librespot_substream"
    )
    assert (
        renderers._resolve_systemd_env_vars("hw:Loopback,0,0", "any.service")
        == "hw:Loopback,0,0"
    )


def test_resolve_systemd_env_vars_returns_original_on_failure(monkeypatch):
    import subprocess as sp

    def fake_run(*args, **kwargs):
        raise FileNotFoundError("systemctl missing")

    monkeypatch.setattr(sp, "run", fake_run)
    assert (
        renderers._resolve_systemd_env_vars(
            "${JASPER_LIBRESPOT_DEVICE}", "librespot.service"
        )
        == "${JASPER_LIBRESPOT_DEVICE}"
    )


def test_parse_shairport_device_from_conf(tmp_path, monkeypatch):
    """libconfig syntax: double quotes, leading whitespace, // comments."""
    conf = tmp_path / "shairport-sync.conf"
    conf.write_text(
        "alsa = {\n"
        "    // Pre-2026-05-23 this was plughw:Loopback,0,0\n"
        '    output_device = "shairport_substream";\n'
        "};\n"
    )
    real_path_cls = Path

    def fake_path(arg):
        if arg == "/etc/shairport-sync.conf":
            return conf
        return real_path_cls(arg)

    monkeypatch.setattr(renderers, "Path", fake_path)
    assert renderers._renderer_device_shairport() == "shairport_substream"


def test_parse_librespot_device_from_systemd_unit(tmp_path, monkeypatch):
    unit = tmp_path / "librespot.service"
    unit.write_text(
        "[Service]\n"
        "ExecStart=/usr/bin/librespot \\\n"
        "    --name JTS \\\n"
        "    --backend alsa \\\n"
        "    --device librespot_substream \\\n"
        "    --format S24_3\n"
    )
    real_path_cls = Path

    def fake_path(arg):
        if arg == "/etc/systemd/system/librespot.service":
            return unit
        return real_path_cls(arg)

    monkeypatch.setattr(renderers, "Path", fake_path)
    assert renderers._renderer_device_librespot() == "librespot_substream"


def test_parse_bluealsa_device_from_dropin(tmp_path, monkeypatch):
    dropin_dir = tmp_path / "bluealsa-aplay.service.d"
    dropin_dir.mkdir()
    dropin = dropin_dir / "jts-output.conf"
    dropin.write_text(
        "[Service]\n"
        "ExecStart=\n"
        "ExecStart=/usr/bin/bluealsa-aplay -S --pcm=bluealsa_substream\n"
    )
    real_path_cls = Path

    def fake_path(arg):
        if arg == "/etc/systemd/system/bluealsa-aplay.service.d/jts-output.conf":
            return dropin
        if arg == "/etc/systemd/system/bluealsa-aplay.service.d/override.conf":
            return tmp_path / "does-not-exist"
        return real_path_cls(arg)

    monkeypatch.setattr(renderers, "Path", fake_path)
    assert renderers._renderer_device_bluealsa() == "bluealsa_substream"


def test_renderer_checks_read_parked_on_bonded_follower(monkeypatch):
    """The follower profile stops the renderer stack on purpose."""
    import jasper.grouping.config as mr_config
    monkeypatch.setattr(
        mr_config,
        "load_config",
        lambda *a, **k: _grouping_cfg(
            enabled=True,
            role="follower",
            channel="right",
            bond_id="b",
            leader_addr="jts.local",
        ),
    )
    checks = [
        renderers.check_librespot_binary,
        renderers.check_shairport_sync_ap2,
        renderers.check_bluetooth_radio,
    ]
    for check in checks:
        r = check()
        assert r.status == "ok", r
        assert r.reason == _shared.REASON_PARKED_BONDED_FOLLOWER


def test_renderer_checks_probe_normally_when_solo(monkeypatch):
    """A dead librespot is a real failure on a solo speaker."""
    import jasper.grouping.config as mr_config
    monkeypatch.setattr(
        mr_config,
        "load_config",
        lambda *a, **k: _grouping_cfg(enabled=False),
    )
    monkeypatch.setattr(renderers.os.path, "isfile", lambda p: False)
    r = renderers.check_librespot_binary()
    assert r.status == "fail"  # binary missing probes through, no skip


def test_renderer_checks_treat_household_source_off_as_healthy(monkeypatch):
    from jasper.bluetooth.rfkill import BluetoothRfkillState

    monkeypatch.setattr(renderers, "parked_follower_result", lambda _label: None)
    monkeypatch.setattr(renderers, "source_intent_enabled", lambda source: False)
    _seed_unit_states(**{
        "librespot.service": {"active_state": "inactive"},
        "shairport-sync.service": {"active_state": "inactive"},
        "nqptp.service": {"active_state": "inactive"},
        "bluealsa.service": {"active_state": "inactive"},
        "bluealsa-aplay.service": {"active_state": "inactive"},
        "bt-agent.service": {"active_state": "inactive"},
    })
    monkeypatch.setattr(
        renderers,
        "run",
        lambda cmd: SimpleNamespace(returncode=3, stdout="Powered: no\n", stderr=""),
    )
    monkeypatch.setattr(
        renderers,
        "read_bluetooth_rfkill_state",
        lambda: BluetoothRfkillState(True, True, False),
    )

    checks = (
        renderers.check_librespot_binary,
        renderers.check_shairport_sync_ap2,
        renderers.check_bluetooth_radio,
        renderers.check_bluetooth_pairing_policy,
    )
    for check in checks:
        result = check()
        assert result.status == "ok", result
        assert result.reason == _shared.REASON_SOURCE_OFF


def test_renderer_check_fails_when_household_off_runtime_is_active(monkeypatch):
    monkeypatch.setattr(renderers, "parked_follower_result", lambda _label: None)
    monkeypatch.setattr(renderers, "source_intent_enabled", lambda source: False)
    _seed_unit_states(**{"librespot.service": {"active_state": "active"}})
    result = renderers.check_librespot_binary()

    assert result.status == "fail"
    assert result.reason == renderers.REASON_SOURCE_OFF_DRIFT


def test_renderer_check_fails_loud_on_invalid_source_intent(monkeypatch):
    monkeypatch.setattr(renderers, "parked_follower_result", lambda _label: None)

    def invalid(_source):
        raise RuntimeError("bad source intent")

    monkeypatch.setattr(renderers, "source_intent_enabled", invalid)
    result = renderers.check_bluetooth_radio()

    assert result.status == "fail"
    assert result.reason == renderers.REASON_SOURCE_INTENT_INVALID


def test_bluealsa_desired_on_fails_when_radio_is_blocked_or_powered_off(
    monkeypatch,
):
    from jasper.bluetooth.rfkill import BluetoothRfkillState

    monkeypatch.setattr(renderers, "parked_follower_result", lambda _label: None)
    monkeypatch.setattr(renderers, "source_intent_enabled", lambda _source: True)
    monkeypatch.setattr(
        renderers,
        "read_bluetooth_rfkill_state",
        lambda: BluetoothRfkillState(True, True, False),
    )
    monkeypatch.setattr(
        renderers,
        "run",
        lambda cmd: SimpleNamespace(
            returncode=0,
            stdout="Powered: no\n",
            stderr="",
        ),
    )

    result = renderers.check_bluetooth_radio()

    assert result.status == "fail"
    assert result.reason == renderers.REASON_BLUETOOTH_RADIO_NOT_READY


def test_bluetooth_desired_on_proves_the_radio(monkeypatch):
    from jasper.bluetooth.rfkill import BluetoothRfkillState

    monkeypatch.setattr(renderers, "parked_follower_result", lambda _label: None)
    monkeypatch.setattr(renderers, "source_intent_enabled", lambda _source: True)
    monkeypatch.setattr(
        renderers,
        "read_bluetooth_rfkill_state",
        lambda: BluetoothRfkillState(True, False, False),
    )
    monkeypatch.setattr(
        renderers, "run",
        lambda cmd: SimpleNamespace(returncode=0, stdout="Powered: yes\n", stderr=""),
    )

    result = renderers.check_bluetooth_radio()

    assert result.status == "ok"
    assert result.reason == ""


def test_bluealsa_desired_on_fails_when_rfkill_is_unreadable(monkeypatch):
    monkeypatch.setattr(renderers, "parked_follower_result", lambda _label: None)
    monkeypatch.setattr(renderers, "source_intent_enabled", lambda _source: True)

    def unreadable_rfkill():
        raise RuntimeError("rfkill unavailable")

    monkeypatch.setattr(renderers, "read_bluetooth_rfkill_state", unreadable_rfkill)

    result = renderers.check_bluetooth_radio()

    assert result.status == "fail"
    assert result.reason == renderers.REASON_BLUETOOTH_RADIO_UNVERIFIABLE


def test_voice_aec_checks_read_parked_on_bonded_follower(monkeypatch):
    """Voice and the AEC stack park on a bonded follower on purpose."""
    import jasper.grouping.config as mr_config
    from jasper.cli.doctor import aec as adoc
    from jasper.cli.doctor import audio as audoc

    monkeypatch.setattr(
        mr_config,
        "load_config",
        lambda *a, **k: _grouping_cfg(
            enabled=True,
            role="follower",
            channel="right",
            bond_id="b",
            leader_addr="jts.local",
        ),
    )
    checks = [
        adoc.check_aec_bridge_running,
        adoc.check_aec_bridge_output_health,
        adoc.check_chip_aec_alignment,
        adoc.check_audio_profile_runtime,
        lambda: audoc.check_mic_card_matches_config(None),
        lambda: audoc.check_mic_capture(None),
        renderers.check_bluetooth_pairing_policy,
        lambda: renderers.check_spotify_connect_device(None),
    ]
    for check in checks:
        r = check()
        assert r.status == "ok", r
        # Each domain module owns its reason vocabulary; all use this value here.
        assert r.reason == "parked_bonded_follower"


def test_resolve_device_falls_back_to_proc_environ(monkeypatch):
    """The running daemon's own environ beats `systemctl show`."""
    _seed_unit_environment(
        monkeypatch,
        **{"librespot.service": "JASPER_LIBRESPOT_DEVICE=librespot_substream"},
    )
    monkeypatch.setattr(
        renderers,
        "_unit_runtime_environ",
        lambda unit: {"JASPER_LIBRESPOT_DEVICE": "operator_override_pcm"},
    )

    assert (
        renderers._resolve_systemd_env_vars(
            "${JASPER_LIBRESPOT_DEVICE}", "librespot.service"
        )
        == "operator_override_pcm"
    )


def test_no_override_resolves_to_the_shipped_aloop_device(monkeypatch):
    _seed_unit_environment(
        monkeypatch,
        **{"librespot.service": "JASPER_LIBRESPOT_DEVICE=librespot_substream"},
    )
    monkeypatch.setattr(renderers, "_unit_runtime_environ", lambda unit: {})

    assert (
        renderers._resolve_systemd_env_vars(
            "${JASPER_LIBRESPOT_DEVICE}", "librespot.service"
        )
        == "librespot_substream"
    )


def test_unit_runtime_environ_parses_real_nul_delimited_bytes(monkeypatch, tmp_path):
    environ = tmp_path / "environ"
    environ.write_bytes(
        b"PATH=/usr/bin\x00JASPER_LIBRESPOT_DEVICE=operator_override_pcm\x00"
        b"EMPTY=\x00NOEQUALS\x00LANG=C.UTF-8\x00"
    )

    _seed_unit_states(**{"librespot.service": {"main_pid": 4242}})
    real_path = renderers.Path
    monkeypatch.setattr(
        renderers, "Path",
        lambda p: environ if str(p) == "/proc/4242/environ" else real_path(p),
    )

    env = renderers._unit_runtime_environ("librespot.service")
    assert env["JASPER_LIBRESPOT_DEVICE"] == "operator_override_pcm"
    assert env["PATH"] == "/usr/bin"
    assert env["EMPTY"] == "", "an empty value is a value, not an absence"
    assert "NOEQUALS" not in env, "a malformed entry is dropped, not crashed on"


def test_unit_runtime_environ_returns_empty_for_a_parked_unit():
    """MainPID 0 means stopped, parked or failed."""
    for mainpid in (0, None):
        _evidence.evidence.reset()
        _seed_unit_states(**{"librespot.service": {"main_pid": mainpid}})
        assert renderers._unit_runtime_environ("librespot.service") == {}, mainpid


# The runtime mux-mode reader is fail-open: missing or corrupt reads as "auto",
# so only this check shows a dropped manual pin.


@pytest.mark.parametrize(
    "payload, status, reason",
    [
        (None, "ok", ""),
        ("{ not json", "warn", renderers.REASON_MUX_MODE_CORRUPT),
        (json.dumps({"mode": "auto"}), "ok", ""),
        (
            json.dumps({"mode": "manual", "selected_source": "betamax"}),
            "warn",
            renderers.REASON_MUX_MODE_UNKNOWN_SOURCE,
        ),
    ],
    ids=["absent", "corrupt", "auto", "unknown-source"],
)
def test_classify_mux_mode_verdicts(tmp_path, payload, status, reason):
    p = tmp_path / "mux_mode.json"
    if payload is not None:
        p.write_text(payload, encoding="utf-8")

    res = _classify_mux_mode(p)

    assert res.status == status
    assert res.reason == reason


def test_classify_mux_mode_reports_a_valid_manual_pin(tmp_path):
    source = next(iter(MUSIC_SOURCES))
    p = tmp_path / "mux_mode.json"
    p.write_text(
        json.dumps({"mode": "manual", "selected_source": source.value}),
        encoding="utf-8",
    )

    res = _classify_mux_mode(p)

    assert res.status == "ok"
    assert res.reason == renderers.REASON_MUX_MODE_PINNED


# Secrets: exception text goes through `_shared.exception_detail` (redact and
# length cap), never bare `{e}`.


def test_check_spotify_connect_device_redacts_client_build_crash(monkeypatch):
    cfg = _fresh_cfg(monkeypatch, GEMINI_API_KEY="AIzaSyTest", SPOTIFY_CLIENT_ID="cid")
    import jasper.local_sources.spotify_router as spotify_router_mod

    def _boom(*a, **k):
        raise RuntimeError("token=abcdef0123456789 client build failed")

    monkeypatch.setattr(spotify_router_mod, "build_clients", _boom)

    result = renderers.check_spotify_connect_device(cfg)

    assert result.status == "warn"
    assert result.reason == renderers.REASON_SPOTIFY_CLIENT_BUILD_FAILED
    assert "abcdef0123456789" not in result.detail


def test_check_spotify_connect_device_redacts_devices_fetch_crash(monkeypatch):
    cfg = _fresh_cfg(monkeypatch, GEMINI_API_KEY="AIzaSyTest", SPOTIFY_CLIENT_ID="cid")
    cfg = dataclasses.replace(cfg, spotify_device_name="jts-test-device")
    import jasper.local_sources.spotify_router as spotify_router_mod
    from jasper.local_sources.spotify_accounts import Account

    class _OkSp:
        def devices(self):
            return {"devices": [{"name": "jts-test-device"}]}

    class _BoomSp:
        def devices(self):
            raise RuntimeError("token=abcdef0123456789 devices fetch failed")

    clients = {
        "good": spotify_router_mod.AccountClient(
            account=Account(name="good"), sp=_OkSp(),
        ),
        "bad": spotify_router_mod.AccountClient(
            account=Account(name="bad"), sp=_BoomSp(),
        ),
    }
    fake_result = spotify_router_mod.BuildResult(
        clients=clients, statuses=[], default_name="good",
    )
    monkeypatch.setattr(
        spotify_router_mod, "build_clients", lambda *a, **k: fake_result
    )

    result = renderers.check_spotify_connect_device(cfg)

    assert result.status == "warn"
    assert result.reason == renderers.REASON_SPOTIFY_DEVICE_VISIBLE_TO_SOME
    assert "abcdef0123456789" not in result.detail
