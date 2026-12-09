# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Shared pieces for driving scripts/test-fast in a scratch repo and
recording what it selects, rather than letting it actually run pytest.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent
_SCRIPTS = _REPO / "scripts"
BASH = shutil.which("bash") or "/bin/bash"

TRUE_BIN = shutil.which("true") or "/usr/bin/true"

RECORDING_PYTEST_SOURCE = (
    "#!/usr/bin/env python3\n"
    "import json, os, sys\n"
    "with open(os.environ['PYTEST_CALLS'], 'a', encoding='utf-8') as f:\n"
    "    f.write(json.dumps(sys.argv[1:]) + '\\n')\n"
    "raise SystemExit(0)\n"
)


def write_recording_pytest(path: Path) -> Path:
    """Writes the argv-recording pytest stand-in to `path`, made executable."""

    path.write_text(RECORDING_PYTEST_SOURCE, encoding="utf-8")
    path.chmod(0o755)
    return path


def lane_env(pytest_path: Path, calls_path: Path) -> dict[str, str]:
    """Env for a scripts/test-fast run using the recording pytest above.
    """

    return {
        **os.environ,
        "PYTEST": str(pytest_path),
        "PYTEST_CALLS": str(calls_path),
        "RUFF": TRUE_BIN,
        "TEST_BASE": "missing-base",
    }


def git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def scratch_lane_repo(tmp_path: Path) -> Path:
    """Creates tmp_path/repo with scripts/test-fast and its two siblings
    (the tool resolver test-fast sources, and ci-classify.py the routing
    policy phase imports) copied in and committed as the repo's base state.
    """

    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    (repo / "tests").mkdir()
    for name in ("test-fast", "_test_lane.sh", "ci-classify.py"):
        shutil.copy2(_SCRIPTS / name, repo / "scripts" / name)
    git(repo, "init", "-q")
    git(repo, "config", "user.email", "tests@example.invalid")
    git(repo, "config", "user.name", "JTS Tests")
    git(repo, "config", "commit.gpgsign", "false")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "base")
    return repo


def fast_lane_selected_tests(
    tmp_path: Path,
    *,
    changed_path: str,
    routed_tests: tuple[str, ...],
    test_contents: dict[str, str] | None = None,
) -> set[str]:
    """Runs scripts/test-fast in a scratch repo with `changed_path` edited.
    """

    repo = scratch_lane_repo(tmp_path)
    for relative in (changed_path, *routed_tests):
        path = repo / relative
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text((test_contents or {}).get(relative, ""), encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "content")
    changed = repo / changed_path
    changed.write_text(
        changed.read_text(encoding="utf-8") + "\n# edited\n", encoding="utf-8"
    )

    calls = repo / "pytest-calls.jsonl"
    recorder = write_recording_pytest(repo / "recording-pytest")

    subprocess.run(
        [BASH, "scripts/test-fast"],
        cwd=repo,
        env=lane_env(recorder, calls),
        check=True,
        capture_output=True,
        text=True,
    )

    return {
        arg
        for line in calls.read_text(encoding="utf-8").splitlines()
        for arg in json.loads(line)
    }
