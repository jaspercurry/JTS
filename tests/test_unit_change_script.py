# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""deploy/bin/jasper-unit-change: the shell door for a change of config or
hardware (ADR-0487 decision 6)."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "deploy" / "bin" / "jasper-unit-change"

# A unit is `failed` until reset-failed; stop does not clear it, a start-limited
# unit refuses start, and reset-failed makes it inactive and startable.
_FAKE_SYSTEMCTL = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$STATE_DIR/log"
[[ "$1" == --no-block ]] && shift
verb="$1"; shift
for unit in "$@"; do
    state="$(cat "$STATE_DIR/$unit")"
    case "$verb" in
        reset-failed) [[ "$state" == failed ]] && echo inactive > "$STATE_DIR/$unit" ;;
        stop) [[ "$state" == active ]] && echo inactive > "$STATE_DIR/$unit" ;;
        start|restart) [[ "$state" == failed ]] && exit 1; echo active > "$STATE_DIR/$unit" ;;
    esac
done
exit 0
"""


def _run(tmp_path: Path, *args: str) -> tuple[int, list[str], str]:
    fake = tmp_path / "systemctl"
    fake.write_text(_FAKE_SYSTEMCTL)
    fake.chmod(0o755)
    (tmp_path / "x.service").write_text("failed\n")
    env = {**os.environ, "JASPER_SYSTEMCTL": str(fake), "STATE_DIR": str(tmp_path)}
    proc = subprocess.run([str(SCRIPT), *args], env=env, check=False)
    log = (tmp_path / "log").read_text().splitlines() if (tmp_path / "log").exists() else []
    return proc.returncode, log, (tmp_path / "x.service").read_text().strip()


@pytest.mark.parametrize(
    ("args", "calls", "state"),
    [
        (("restart", "x.service"), ["reset-failed x.service", "restart x.service"], "active"),
        (("--no-block", "start", "x.service"),
         ["reset-failed x.service", "--no-block start x.service"], "active"),
        (("stop", "x.service"), ["stop x.service", "reset-failed x.service"], "inactive"),
    ],
    ids=["restart", "start", "stop"],
)
def test_a_change_brings_a_failed_unit_to_its_wanted_state(tmp_path, args, calls, state):
    rc, log, final = _run(tmp_path, *args)

    assert (rc, log, final) == (0, calls, state)


@pytest.mark.parametrize("args", [(), ("reset-failed", "x.service"), ("restart",)])
def test_anything_but_a_change_verb_and_a_unit_is_a_usage_error(tmp_path, args):
    rc, log, _ = _run(tmp_path, *args)

    assert (rc, log) == (2, [])
