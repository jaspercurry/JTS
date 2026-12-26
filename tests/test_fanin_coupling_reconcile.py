# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Ordered convergence of the fan-in -> CamillaDSP ring coupling."""

from __future__ import annotations

import fcntl
import logging
from pathlib import Path

import pytest

from jasper.active_speaker.graph.emit.parked import emit_active_speaker_parked_config
from jasper.camilla.client import CamillaUnavailable
from jasper.cli import fanin_coupling_reconcile
from jasper.fanin import ring_header
from jasper.fanin.coupling import COUPLING_SHM_RING, RING_WIRE_FORMAT_WIDE
from jasper.output.topology_store import save_output_topology
from jasper.platform import atomic_io, restart_broker
from jasper.platform import source_intent_units as units
from jasper.platform.atomic_io import advisory_file_lock
from jasper.platform.env_load import FANIN_ENV_PATH, OUTPUTD_ENV_PATH
from jasper.platform.log_event import log_event
from jasper.route import coupling, ring_assets
from jasper.active_speaker.graph import ring_wire
from jasper.route.coupling import CAMILLA_PARKED_DETAIL, SPEAKER_PARKED_REFUSAL, reconcile_coupling
from jasper.route.fanin_env_actions import _write_env_actions
from jasper.route.ring_readiness import ring_edge_width_ready
from jasper.route.settings import RuntimeEnvAction
from jasper.active_speaker.tune.apply import preference_eq
from jasper.sound.profile import SoundProfile, save_profile
from tests._lock_holder import spawn_lock_holder
from tests._log_events import event_fields, event_records
from tests.output_topology_fixtures import saved_group, saved_hardware, saved_topology
from tests.systemd_unit_helpers import value_for
from tests.test_reconcile_camilla_down import _DownCamilla, _flat_streambox, _roleful_box
from tests.test_ring_header import _write_ring_header

REPO = Path(__file__).resolve().parents[1]
# The conf.d this repo actually installs: the honest "box on the shipped wire"
# fixture for the gates that read both PCM blocks.
SHIPPED_RING_CONF_D = REPO / "deploy" / "alsa" / "conf.d" / "60-jts-ring.conf"


@pytest.fixture(autouse=True)
def _isolate_base_jasper_env(tmp_path, monkeypatch):
    isolate_base_jasper_env(tmp_path, monkeypatch)


def isolate_base_jasper_env(tmp_path, monkeypatch):
    """Keep effective-env tests independent of the host's /etc, /var/lib and
    /run state, on a commissioned passive stereo speaker: an empty layout means
    "unconfigured and silent", so it is no neutral default here."""
    for name, attribute in (("jasper.env", "BASE_ENV_PATH"), ("isolated-fanin.env", "FANIN_ENV_PATH")):
        (tmp_path / name).write_text("", encoding="utf-8")
        for module in ("jasper.platform.env_load", "jasper.route.ring_readiness"):
            monkeypatch.setattr(f"{module}.{attribute}", str(tmp_path / name))
    # One entry flock for each test, so parallel workers cannot contend.
    for module in ("jasper.route.coupling", "jasper.cli.fanin_coupling_reconcile"):
        monkeypatch.setattr(f"{module}.ENTRY_LOCK_PATH", str(tmp_path / "entry.lock"))
    topology_path = tmp_path / "output_topology.json"
    save_output_topology(
        saved_topology(
            saved_group("left"), saved_group("right", first=1),
            hardware=saved_hardware("apple_usb_c_dongle"),
        ),
        path=topology_path,
    )
    monkeypatch.setenv("JASPER_OUTPUT_TOPOLOGY_PATH", str(topology_path))


def _set_writer(_text):
    return (RuntimeEnvAction("set", "WRITER", "2"),)


def test_env_write_waits_out_a_concurrent_bash_holder(tmp_path):
    """ADR-0235 G8: the per-file lock closes the cross-language race."""
    env_file = tmp_path / "fanin.env"
    env_file.write_text("SEED=1\n", encoding="utf-8")

    with spawn_lock_holder(env_file, hold_seconds=0.5, write_back="HOLDER=1\n"):
        answer = _write_env_actions(env_file, _set_writer)

    expected = "SEED=1\nHOLDER=1\nWRITER=2\n"
    assert answer == (expected, True)
    assert env_file.read_text(encoding="utf-8") == expected


def test_env_write_gives_up_after_the_bound_wait(tmp_path, monkeypatch):
    monkeypatch.setattr(atomic_io, "ENV_FILE_LOCK_TIMEOUT_SECONDS", 0.2)
    env_file = tmp_path / "fanin.env"
    env_file.write_text("SEED=1\n", encoding="utf-8")

    with spawn_lock_holder(env_file, hold_seconds=2.0), pytest.raises(TimeoutError):
        _write_env_actions(env_file, _set_writer)


def test_default_env_paths_are_reconciler_owned_envs():
    assert (FANIN_ENV_PATH, OUTPUTD_ENV_PATH) == ("/var/lib/jasper/fanin.env", "/var/lib/jasper/outputd.env")


# --- the command line and its entry flock -----------------------------------

COUPLED = coupling.CouplingResult(ok=True, changed=False)
AUTO = coupling.AutoResult(ok=True, gadget_present=True, usb_combo_changed=True, reason="")


@pytest.fixture
def cli(monkeypatch, tmp_path):
    """``main`` over recorded steps; ``steps.lock_held`` holds what a second
    pass would have met while each verb ran."""
    steps = []

    def lock_held() -> bool | None:
        path = Path(fanin_coupling_reconcile.ENTRY_LOCK_PATH)
        if path.is_dir():
            return None
        with open(path, "r+", encoding="utf-8") as fh:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return True
        return False

    def stub(name: str, answer):
        def step(*_args, **_kwargs):
            steps.append((name, lock_held()))
            return answer
        return step

    monkeypatch.setattr("jasper.platform.env_load.load_env_files", stub("hydrate", None))
    monkeypatch.setattr(fanin_coupling_reconcile, "reconcile_coupling", stub("coupling", COUPLED))
    monkeypatch.setattr(fanin_coupling_reconcile, "reconcile_auto", stub("auto", AUTO))
    return steps, lock_held


@pytest.mark.parametrize(("argv", "verb"), [(["--auto"], "auto"), ([COUPLING_SHM_RING], "coupling")])
@pytest.mark.parametrize("lock_opens", [True, False])
def test_cli_runs_its_verb_over_the_stored_env_under_the_entry_lock(
        monkeypatch, tmp_path, caplog, cli, argv, verb, lock_opens):
    """One flock serializes install, boot and operator passes, and is released
    after. A lock file that cannot be opened must not brick the reconcile."""
    if not lock_opens:
        monkeypatch.setattr(fanin_coupling_reconcile, "ENTRY_LOCK_PATH", str(tmp_path))
    steps, lock_held = cli
    held = True if lock_opens else None

    assert fanin_coupling_reconcile.main(argv) == 0

    assert steps == [("hydrate", held), (verb, held)]
    assert not lock_held()
    if not lock_opens:
        assert event_fields(caplog, "fanin.coupling_reconcile")["result"] == "entry_lock_unavailable"


@pytest.mark.parametrize(("argv", "exit_code", "level"), [
    (["--auto"], 0, logging.WARNING), ([COUPLING_SHM_RING], 1, logging.ERROR)])
def test_cli_entry_lock_contention_stops_before_the_verb(monkeypatch, caplog, cli, argv, exit_code, level):
    """#5868: a verb that loses the lock race stops BEFORE any env write or
    daemon op. `--auto` exits 0, so its oneshot never lands `failed` while the
    holder converges the box; the operator verb fails for the person watching."""
    monkeypatch.setattr(fanin_coupling_reconcile, "ENTRY_LOCK_TIMEOUT_SECONDS", 0.2)

    with advisory_file_lock(fanin_coupling_reconcile.ENTRY_LOCK_PATH):
        assert fanin_coupling_reconcile.main(argv) == exit_code

    assert cli[0] == []
    (record,) = event_records(caplog, "fanin.coupling_reconcile")
    assert (record.levelno, event_fields(caplog, "fanin.coupling_reconcile")["result"]) == (
        level, "entry_lock_contended")


@pytest.mark.parametrize("argv", [[], [COUPLING_SHM_RING, "--auto"], ["loopback"]])
def test_cli_takes_the_one_transport_or_auto(cli, argv):
    with pytest.raises(SystemExit) as refused:
        fanin_coupling_reconcile.main(argv)
    assert refused.value.code == 2
    assert cli[0] == []


@pytest.mark.parametrize("detail", [CAMILLA_PARKED_DETAIL, ""])
def test_the_cli_prints_a_detail_only_when_the_arm_has_one(monkeypatch, capsys, cli, detail):
    monkeypatch.setattr(fanin_coupling_reconcile, "reconcile_coupling",
                        lambda **_kwargs: coupling.CouplingResult(ok=True, changed=True, detail=detail))
    assert fanin_coupling_reconcile.main([COUPLING_SHM_RING]) == 0
    assert ("detail=" in capsys.readouterr().out) is bool(detail)


def test_cli_main_configures_info_logging(cli, capsys):
    """Without a root handler the lastResort handler (WARNING+) drops the
    INFO-level ``event=`` lines from the oneshot's journal."""
    root = logging.getLogger()
    saved_handlers, saved_level = root.handlers[:], root.level
    # A fresh interpreter has no root handler; pytest's own capture handlers
    # would make basicConfig a no-op.
    root.handlers.clear()
    try:
        assert fanin_coupling_reconcile.main([COUPLING_SHM_RING]) == 0
        log_event(coupling.logger, "fanin.coupling_reconcile", result="confirmed")
    finally:
        for handler in root.handlers:
            if handler not in saved_handlers:
                handler.close()
        root.handlers[:] = saved_handlers
        root.setLevel(saved_level)
    assert "event=fanin.coupling_reconcile result=confirmed" in capsys.readouterr().err


# --- the CamillaDSP step: "re-emit AND LOAD" --------------------------------


@pytest.mark.parametrize("build", [_flat_streambox, _roleful_box])
@pytest.mark.parametrize("force", [False, True])
def test_a_camilla_down_reconcile_never_satisfies_the_camilla_step(build, force, tmp_path, monkeypatch):
    """The REAL reconcile over a REAL camilla-down box: it succeeds over the
    statefile, and nothing was loaded."""
    _config, config_dir, _statefile = build(tmp_path, monkeypatch)
    profile_path = tmp_path / "sound_profile.json"
    save_profile(SoundProfile(), profile_path)
    real_reconcile, payloads = preference_eq.reconcile_current_dsp, []

    async def over_the_box(**kwargs):
        payloads.append(await real_reconcile(
            profile_path=profile_path, config_dir=config_dir, camilla_factory=_DownCamilla, **kwargs))
        return payloads[0]

    monkeypatch.setattr(preference_eq, "reconcile_current_dsp", over_the_box)
    ok, detail = coupling._reconcile_camilla(reason="t", force=force)

    assert payloads[0]["transport"] == "statefile"
    assert payloads[0]["status"] in ("reconciled", "unchanged")
    assert ok is False
    assert "camilla down" in detail and "statefile" in detail


@pytest.mark.parametrize(("answer", "statefile_names", "accepted"), [
    ({"status": "reconciled"}, None, (True, "reconciled")),
    ({"status": "unchanged"}, None, (True, "unchanged")),
    ({"status": "skipped", "reason": "eq_on_active_not_wired"}, "parked.yml", (False, "eq_on_active_not_wired")),
    ({"status": "skipped", "reason": "eq_on_active_bonded_member"}, None, (False, "eq_on_active_bonded_member")),
    (CamillaUnavailable("[Errno 111] Connection refused"), None, (False, "Connection refused")),
    # A reset box holds the all-muted parked graph (#6113): the pass converges
    # when that graph is the runtime's own pick, and the daemon answered.
    ({"status": "skipped", "reason": SPEAKER_PARKED_REFUSAL, "transport": "websocket"}, "parked.yml",
     (True, CAMILLA_PARKED_DETAIL)),
    ({"status": "skipped", "reason": SPEAKER_PARKED_REFUSAL, "transport": "websocket"}, "other.yml",
     (False, SPEAKER_PARKED_REFUSAL)),
    ({"status": "skipped", "reason": SPEAKER_PARKED_REFUSAL, "transport": "statefile"}, "parked.yml",
     (False, "camilla down")),
], ids=["reconciled", "unchanged", "eq-not-wired", "bonded-member", "daemon-down", "parked", "parked-not-picked",
        "parked-over-the-statefile"])
@pytest.mark.parametrize("force", [False, True])
def test_the_camilla_step_accepts_a_load_or_the_parked_pick(
        monkeypatch, tmp_path, answer, statefile_names, accepted, force):
    (tmp_path / "parked.yml").write_text(emit_active_speaker_parked_config(output_count=3), encoding="utf-8")
    (tmp_path / "other.yml").write_text("devices: {}\n", encoding="utf-8")
    statefile = tmp_path / "statefile.yml"
    statefile.write_text(f"config_path: {tmp_path / str(statefile_names)}\n", encoding="utf-8")
    monkeypatch.setenv("JASPER_CAMILLA_STATEFILE", str(statefile))
    asked = []

    async def answers(**kwargs):
        asked.append(kwargs)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(preference_eq, "reconcile_current_dsp", answers)
    ok, detail = coupling._reconcile_camilla(reason="t", force=force)

    assert (ok, accepted[1] in detail) == (accepted[0], True), detail
    # An unchanged source pass may verify DSP drift, never force a reload.
    assert asked == [{"force": force}]


# --- the pass over the ring files -------------------------------------------


@pytest.mark.parametrize(("fanin_text", "program_slots", "camilla_detail", "calls", "detail"), [
    # A matching ring stays: camilla alone is confirmed, and no pass writes the
    # operator's slot count.
    ("JASPER_FANIN_RING_SLOTS=4\n", 4, "reconciled", ["camilla"], ""),
    ("# no ring yet\n", None, "reconciled", ["camilla"], ""),
    ("", None, CAMILLA_PARKED_DETAIL, ["camilla"], CAMILLA_PARKED_DETAIL),
    # A stale geometry goes before the daemons bounce: the reader of the
    # post-DSP ring, then the writer of Ring A, then camilla on both.
    ("", 8, "reconciled", ["outputd", "fanin", "camilla"], ""),
    ("", 8, CAMILLA_PARKED_DETAIL, ["outputd", "fanin", "camilla"], CAMILLA_PARKED_DETAIL),
], ids=["matching", "absent", "absent-parked", "stale", "stale-parked"])
def test_a_pass_bounces_the_daemons_only_for_a_stale_ring(
        tmp_path, monkeypatch, fanin_text, program_slots, camilla_detail, calls, detail):
    program, content = tmp_path / "program.ring", tmp_path / "content.ring"
    wide = {"sample_format": ring_header.RING_SAMPLE_FORMAT_S32LE}
    _write_ring_header(content, n_slots=2, **wide)
    if program_slots:
        _write_ring_header(program, n_slots=program_slots, **wide)
    monkeypatch.setattr(ring_assets, "RING_CONF_D", str(SHIPPED_RING_CONF_D))
    monkeypatch.setattr(ring_assets, "RING_A_PROGRAM_FILE", str(program))
    monkeypatch.setattr(ring_assets, "RING_B_CONTENT_FILE", str(content))
    fanin_env = tmp_path / "fanin.env"
    fanin_env.write_text(fanin_text, encoding="utf-8")
    seen = []

    def step(name, answer=""):
        return lambda: (seen.append(name), (True, answer))[1]

    result = reconcile_coupling(
        reason="t", env_path=fanin_env, restart_outputd=step("outputd"), restart_fanin=step("fanin"),
        reconcile_camilla=step("camilla", camilla_detail))

    stale = program_slots == 8
    assert (result.ok, result.changed, result.detail, seen) == (True, stale, detail, calls)
    assert (result.restarted_outputd, result.restarted_fanin, result.reconciled_camilla) == (stale, stale, True)
    assert (program.exists(), content.exists()) == (program_slots == 4, True)
    assert fanin_env.read_text(encoding="utf-8") == fanin_text


@pytest.mark.parametrize(("emitted", "ok"), [(None, True), ("S16_LE", False)])
def test_ring_edge_width_ready_holds_the_emitted_stanza_to_the_program_wire(monkeypatch, emitted, ok):
    if emitted:
        real = ring_wire.capture_kwargs_for_coupling
        monkeypatch.setattr(ring_wire, "capture_kwargs_for_coupling", lambda: {**real(), "playback_format": emitted})
    ready, detail = ring_edge_width_ready()
    assert ready is ok
    assert RING_WIRE_FORMAT_WIDE in detail
    assert ok or emitted in detail


# --- daemon ops through the restart broker ----------------------------------


def _units(monkeypatch, answer=lambda unit, verb: {"ok": True}) -> list[tuple]:
    calls = []

    def manage_units(*units, verb="restart", reason="", no_block=True, timeout=5.0):
        calls.extend((unit, verb, no_block, timeout) for unit in units)
        return [answer(unit, verb) for unit in units][-1]

    monkeypatch.setattr(restart_broker, "manage_units", manage_units)
    return calls


def test_a_deliberate_restart_clears_only_a_crash_budget_daemon(monkeypatch):
    calls = _units(monkeypatch)

    assert coupling._restart_outputd(reason="t") == (True, "")
    assert coupling.start_audio_hardware_reconcile(reason="t") == (True, "")

    assert [call[:2] for call in calls] == [
        (coupling.OUTPUTD_UNIT, "reset-failed"), (coupling.OUTPUTD_UNIT, "restart"),
        (coupling.AUDIO_HARDWARE_RECONCILE_UNIT, "start")]
    # The oneshot blocks: the caller returns with the env actions re-emitted.
    assert calls[-1][2:] == (False, 15.0)
    # The broker permits each of these verbs, or the defence degrades to a
    # warning for every restart. It denies the oneshot a reset.
    assert "reset-failed" in restart_broker.ALLOWED_VERBS
    assert all(restart_broker._unit_allowed_for_verb(unit, "reset-failed") for unit in coupling._CRASH_BUDGET_UNITS)
    assert [restart_broker._unit_allowed_for_verb(coupling.AUDIO_HARDWARE_RECONCILE_UNIT, verb)
            for verb in ("start", "reset-failed")] == [True, False]


def test_repeated_config_applies_never_reach_fanin_start_limit_reboot(monkeypatch):
    """#2175: a household member toggling a source must never reboot the
    speaker. systemd counts every start of the unit against its burst."""
    unit = (REPO / "deploy/systemd/jasper-fanin.service").read_text(encoding="utf-8")
    burst = int(value_for(unit, "StartLimitBurst"))
    assert value_for(unit, "StartLimitAction") == "reboot"
    starts = []

    def systemd(_unit, verb):
        starts.append(verb) if verb != "reset-failed" else starts.clear()
        return {"ok": len(starts) <= burst}

    _units(monkeypatch, systemd)
    for _ in range(burst * 2):
        assert coupling._restart_fanin(reason="source enable/disable") == (True, "")
    assert starts == ["restart"]


def test_coupling_auto_unit_ceiling_matches_the_derived_enumeration():
    """The shipped ceiling is the enumeration plus its stated headroom."""
    assert units._COUPLING_AUTO_CEILING_HEADROOM_SEC > 0
    assert units.COUPLING_AUTO_TIMEOUT_START_SEC == (
        units.COUPLING_AUTO_ENUMERATED_WORST_SEC + units._COUPLING_AUTO_CEILING_HEADROOM_SEC)
    unit = (REPO / "deploy/systemd/jasper-fanin-coupling-auto.service").read_text(encoding="utf-8")
    assert value_for(unit, "TimeoutStartSec") == str(int(units.COUPLING_AUTO_TIMEOUT_START_SEC))
