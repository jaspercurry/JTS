# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""memory-resilience.sh writes each running unit's configured OOM score live."""
from __future__ import annotations

import os
import shlex
from pathlib import Path

import pytest

from tests.shell_runner import run_bash

MEMORY_RESILIENCE_SH = (
    Path(__file__).parent.parent / "deploy" / "lib" / "install" / "memory-resilience.sh"
)

# (unit, MainPID, configured OOMScoreAdjust, proc dir exists, file content after)
_CASES = [
    ("running.service", "101", "-123", True, "-123\n"),
    ("dropin.service", "102", "200", True, "200\n"),
    ("stopped.service", "0", "-300", False, None),
    ("unset.service", "103", "0", True, "7\n"),
    ("garbage.service", "104", "abc", True, "7\n"),
    ("too-low.service", "105", "-1001", True, "7\n"),
    ("leading-zero.service", "106", "-0050", True, "7\n"),
    ("empty.service", "107", "", True, "7\n"),
    ("exited.service", "108", "-500", False, None),
]


def _host(tmp_path: Path, *, show_rc: int = 0) -> tuple[dict[str, str], Path, Path]:
    repo = tmp_path / "repo"
    units = repo / "deploy" / "systemd"
    units.mkdir(parents=True)
    for unit, *_ in _CASES:
        if unit == "dropin.service":
            (units / f"{unit}.d").mkdir()
            for conf in ("a.conf", "b.conf"):
                (units / f"{unit}.d" / conf).write_text("[Service]\n")
        else:
            (units / unit).write_text("[Service]\n")
    (units / "templated@.service").write_text("[Service]\n")
    (units / "other.timer").write_text("[Timer]\n")

    proc = tmp_path / "proc"
    for _, pid, _, exists, _ in _CASES:
        if exists:
            (proc / pid).mkdir(parents=True)
            (proc / pid / "oom_score_adj").write_text("7\n")

    show = "\n\n".join(
        f"Id={unit}\nMainPID={pid}\nOOMScoreAdjust={want}" for unit, pid, want, *_ in _CASES
    )
    (tmp_path / "show").write_text(show + "\n")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "systemctl").write_text(
        "#!/bin/bash\n"
        f'printf "%s\\n" "$@" > {shlex.quote(str(tmp_path / "args"))}\n'
        f"cat {shlex.quote(str(tmp_path / 'show'))}\n"
        f"exit {show_rc}\n"
    )
    (bin_dir / "logger").write_text("#!/bin/bash\nexit 0\n")
    for tool in ("systemctl", "logger"):
        (bin_dir / tool).chmod(0o755)
    env = dict(os.environ)
    env["PATH"] = f"{bin_dir}:{env['PATH']}"
    env["JTS_PROC_ROOT"] = str(proc)
    env["REPO_DIR"] = str(repo)
    return env, proc, tmp_path / "args"


def _run(env: dict[str, str]):
    script = (
        f"set -euo pipefail; source {shlex.quote(str(MEMORY_RESILIENCE_SH))}; "
        "_apply_jts_oom_score_adj_live"
    )
    return run_bash(["-c", script], timeout=10, env=env)


def test_each_running_unit_gets_its_configured_score(tmp_path: Path) -> None:
    env, proc, args = _host(tmp_path)
    r = _run(env)
    assert r.returncode == 0, r.stderr
    for _unit, pid, _want, _exists, after in _CASES:
        path = proc / pid / "oom_score_adj"
        if after is None:
            assert not path.exists()
        else:
            assert path.read_text() == after
    asked = args.read_text().split("\n")
    assert sorted(u for u in asked if u.endswith(".service")) == sorted(
        unit for unit, *_ in _CASES
    )


def test_a_failed_systemctl_read_writes_nothing_and_never_fails_install(
    tmp_path: Path,
) -> None:
    env, proc, _ = _host(tmp_path, show_rc=1)
    r = run_bash(
        [
            "-c",
            f"set -euo pipefail; source {shlex.quote(str(MEMORY_RESILIENCE_SH))}; "
            "_apply_jts_oom_score_adj_live || echo rc=$?",
        ],
        timeout=10,
        env=env,
    )
    assert r.returncode == 0, r.stderr
    assert r.stdout.splitlines()[-1] == "rc=1"
    assert (proc / "101" / "oom_score_adj").read_text() == "7\n"


@pytest.mark.parametrize("want", ["1000", "-1000"])
def test_the_kernel_range_ends_are_written(tmp_path: Path, want: str) -> None:
    env, proc, _ = _host(tmp_path)
    show = (tmp_path / "show").read_text().replace(
        "OOMScoreAdjust=-123", f"OOMScoreAdjust={want}",
    )
    (tmp_path / "show").write_text(show)
    assert _run(env).returncode == 0
    assert (proc / "101" / "oom_score_adj").read_text() == f"{want}\n"
