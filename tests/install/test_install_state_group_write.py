# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""`heal_shared_state_modes` in deploy/lib/install/state-and-secrets.sh."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from tests.install_surface import JASPER_GROUP_STUBS
from tests.shell_runner import run_bash

ROOT = Path(__file__).resolve().parents[2]
LIB = ROOT / "deploy" / "lib" / "install" / "state-and-secrets.sh"
MODEL_STAGING = ROOT / "deploy" / "lib" / "install" / "model-staging.sh"

# A new file already has the primary group, so use another one. A user can have only one.
_GID = next((g for g in os.getgroups() if g != os.getgid()), os.getgid())
_STUBS = f"getent() {{ echo jasper:x:{_GID}:; }}\n"


def _extract(name: str, lib: Path = LIB) -> str:
    out = subprocess.run(
        ["sed", "-n", rf"/^{name}()/,/^}}/p", str(lib)],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert f"{name}()" in out, f"could not extract {name} from {lib}"
    return out


def _heal(root: Path) -> subprocess.CompletedProcess[str]:
    script = (
        "set -euo pipefail\n"
        + _STUBS
        + _extract("heal_shared_state_modes")
        + f'\nSTATE_DIR="{root}" ENV_DIR="{root}/etc" CAMILLA_CONFIGS_DIR="{root}/configs"\n'
        + "heal_shared_state_modes\n"
    )
    return run_bash(["-c", script], timeout=30)


def _run_heal(root: Path) -> None:
    _heal(root).check_returncode()


def _mk(p: Path, mode: int) -> Path:
    p.write_text("x", encoding="utf-8")
    p.chmod(mode)
    return p


def _mode(p: Path) -> int:
    return p.stat().st_mode & 0o777


def test_heal_makes_shared_dbs_group_writable(tmp_path):
    (tmp_path / "wake-events").mkdir()
    usage = _mk(tmp_path / "usage.db", 0o644)
    wal = _mk(tmp_path / "usage.db-wal", 0o644)
    timers = _mk(tmp_path / "timers.db", 0o644)
    wake = _mk(tmp_path / "wake-events" / "wake-events.sqlite3", 0o644)
    vol = _mk(tmp_path / "speaker_volume.json", 0o644)
    audio_incidents = _mk(tmp_path / "audio_health_incidents.json", 0o644)
    topology = _mk(tmp_path / "output_topology.json", 0o640)
    design_draft = _mk(tmp_path / "active_speaker_design_draft.json", 0o600)
    # Grouping config + its write-lock: a pre-UMask=0007 lock (0644, non-owner)
    # blocks /grouping/set and /rooms bonding (the 2026-06-23 sub bring-up).
    grouping = _mk(tmp_path / "grouping.env", 0o644)
    grouping_lock = _mk(tmp_path / ".grouping.env.lock", 0o644)
    source_intent = _mk(tmp_path / "source_intent.env", 0o644)
    source_update_lock = _mk(tmp_path / ".source_intent.env.lock", 0o644)
    source_request_lock = _mk(tmp_path / "source_intent.env.request.lock", 0o644)
    source_reconcile_lock = _mk(
        tmp_path / "source_intent.env.reconcile.lock", 0o644,
    )

    _run_heal(tmp_path)

    assert _mode(usage) == 0o660
    assert _mode(wal) == 0o660  # SQLite sidecars healed too
    assert _mode(timers) == 0o660
    assert _mode(wake) == 0o660
    assert _mode(vol) == 0o660
    assert _mode(audio_incidents) == 0o660
    assert _mode(topology) == 0o640
    assert _mode(design_draft) == 0o640
    assert _mode(grouping) == 0o660
    assert _mode(grouping_lock) == 0o660  # the lock /grouping/set opens a+
    assert _mode(source_intent) == 0o660
    assert _mode(source_update_lock) == 0o660
    assert _mode(source_request_lock) == 0o660
    assert _mode(source_reconcile_lock) == 0o660
    # The wake-events dir needs group rwx so a non-owner can create WAL files.
    assert _mode(tmp_path / "wake-events") & 0o070 == 0o070


def test_heal_repairs_state_the_de_rooted_wizard_units_left_behind(tmp_path):
    # A capture tree a root measurement arm made with a bare mkdir under
    # UMask=0077 — 0700, which the dropped writer cannot even traverse.
    captures = tmp_path / "active_speaker"
    captures.mkdir(mode=0o700)

    _run_heal(tmp_path)

    # setgid so anything measured into it keeps inheriting group `jasper`.
    assert captures.stat().st_mode & 0o7777 == 0o2770


# `install -d` for real, minus the -o/-g an unprivileged runner cannot honour,
# with the staging helper's hard-coded /var/lib/jasper redirected into tmp.
_INSTALL_REDIRECT_STUB = r"""
ensure_state_dir() { :; }
install() {
    local -a args=()
    while (( $# )); do
        case "$1" in
            -o|-g) shift 2 ;;
            /var/lib/jasper*) args+=("${STATE_DIR}${1#/var/lib/jasper}"); shift ;;
            *) args+=("$1"); shift ;;
        esac
    done
    command install "${args[@]}"
}
"""


def test_a_later_creator_does_not_re_mode_what_the_heal_repaired(tmp_path):
    """The heal is ONE install step, so every creator that runs after it must
    agree with the allowlist."""
    wake_events = tmp_path / "wake-events"
    wake_events.mkdir()
    wake_events.chmod(0o700)  # what a pre-heal box carries
    venv_python = tmp_path / "opt" / ".venv" / "bin" / "python"
    venv_python.parent.mkdir(parents=True)
    venv_python.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    venv_python.chmod(0o755)

    script = (
        "set -euo pipefail\n"
        + JASPER_GROUP_STUBS
        + _INSTALL_REDIRECT_STUB
        + _extract("heal_shared_state_modes")
        + _extract("stage_wake_models", MODEL_STAGING)
        + f'\nSTATE_DIR="{tmp_path}"\nINSTALL_DIR="{tmp_path}/opt"\n'
        + f'ENV_DIR="{tmp_path}/etc" CAMILLA_CONFIGS_DIR="{tmp_path}/configs"\n'
        + "heal_shared_state_modes\nstage_wake_models\n"
    )
    proc = run_bash(
        ["-c", script], timeout=10,
    )

    assert proc.returncode == 0, proc.stderr
    assert _mode(wake_events) == 0o770


def test_heal_never_widens_an_unlisted_owner_only_file(tmp_path):
    """The heal is an allowlist, so a blanket chmod cannot widen an owner-only
    file it does not name."""
    owner_only = _mk(tmp_path / "unlisted.env", 0o600)
    # A shared DB present too, so the heal actually does its work this run.
    usage = _mk(tmp_path / "usage.db", 0o644)

    _run_heal(tmp_path)

    assert _mode(usage) == 0o660  # healed
    assert _mode(owner_only) == 0o600


def test_heal_is_noop_on_fresh_install(tmp_path):
    """No shared files yet → the heal does nothing and does not fail."""
    _run_heal(tmp_path)  # empty dir; must not raise
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("name,mode", [
    ("source_intent.env", 0o660),
    (".source_intent.env.lock", 0o660),
    ("source_intent.env.request.lock", 0o660),
    ("source_intent.env.reconcile.lock", 0o660),
    (".grouping.env.lock", 0o660),
    (".wake_model.env.lock", 0o660),
    ("active_speaker_baseline_profile.json", 0o640),
    ("etc/jasper.env", 0o640),
    ("voice_provider.env", 0o640),
    ("household_secret", 0o640),
    ("sound_profile.json", 0o640),
    ("sound_settings.json", 0o640),
    ("transit.env", 0o640),
    ("weather.env", 0o640),
    ("configs/a graph.yml", 0o640),
])
def test_heal_repairs_a_file_and_refuses_a_link_in_its_place(tmp_path, name, mode):
    target = _mk(tmp_path / "root-owned-secret", 0o600)
    path = tmp_path / name
    path.parent.mkdir(exist_ok=True)
    path.symlink_to(target)

    assert _heal(tmp_path).returncode != 0
    assert _mode(target) == 0o600

    path.unlink()
    _mk(path, 0o600)
    _run_heal(tmp_path)
    assert (_mode(path), path.stat().st_gid) == (mode, _GID)


def test_heal_refuses_source_intent_fifo_without_blocking(tmp_path):
    os.mkfifo(tmp_path / "source_intent.env")

    assert _heal(tmp_path).returncode != 0


def test_heal_refuses_a_hardlinked_grouping_lock_without_mutating_target(tmp_path):
    """The hardlink variant O_NOFOLLOW cannot catch."""
    target = _mk(tmp_path / "root-owned-secret", 0o600)
    os.link(target, tmp_path / ".grouping.env.lock")

    assert _heal(tmp_path).returncode != 0
    assert _mode(target) == 0o600
