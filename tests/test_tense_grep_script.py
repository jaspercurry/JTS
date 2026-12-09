# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Contracts for scripts/tense-grep.sh's two scopes.
"""
from __future__ import annotations

from pathlib import Path
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "tense-grep.sh"

_GIT_ID = ["-c", "user.email=t@test", "-c", "user.name=t"]


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *_GIT_ID, *args],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    return proc.stdout.strip()


def _run(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(SCRIPT), *args],
        cwd=repo,
        capture_output=True,
        text=True,
        timeout=30,
    )


@pytest.fixture
def make_repo(tmp_path: Path):
    """Factory: commit `base_files` as origin/main, then (if non-empty)
    commit `branch_files` on top as the current branch -- the shape of a
    real PR, without a real clone/remote (`update-ref` is enough to make
    `git merge-base origin/main HEAD` resolve)."""
    state = {"n": 0}

    def _build(base_files: dict[str, str], branch_files: dict[str, str]) -> Path:
        state["n"] += 1
        repo = tmp_path / f"repo{state['n']}"
        repo.mkdir()
        _git(repo, "init", "-q", "-b", "main")
        for name, content in base_files.items():
            (repo / name).write_text(content, encoding="utf-8")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "base")
        base_sha = _git(repo, "rev-parse", "HEAD")
        _git(repo, "update-ref", "refs/remotes/origin/main", base_sha)

        for name, content in branch_files.items():
            (repo / name).write_text(content, encoding="utf-8")
        if branch_files:
            _git(repo, "add", "-A")
            _git(repo, "commit", "-qm", "branch")
        return repo

    return _build


@pytest.fixture
def branch_repo(make_repo) -> Path:
    """untouched_with_match.py and clean.py land on origin/main;
    changed_with_match.py is the branch's own commit on top."""
    return make_repo(
        {
            "untouched_with_match.py": (
                "# nothing writes this file yet -- placeholder\n"
            ),
            "clean.py": "def g():\n    return 2\n",
        },
        {"changed_with_match.py": "# currently a stub\n"},
    )


def test_default_scope_misses_a_match_outside_the_branch_diff(branch_repo, tmp_path):
    """#2325's regression, in the direction --all does not cover: the
    default (no-arg) scope must stay confined to the branch's own diff,
    never picking up untouched_with_match.py from origin/main."""
    result = _run(branch_repo)

    assert result.returncode == 0, result.stderr
    assert "changed_with_match.py" in result.stdout
    assert "untouched_with_match.py" not in result.stdout

    # No commits yet -> no merge base with origin/main -> the pre-existing
    # graceful skip, not a crash.
    empty_repo = tmp_path / "empty"
    empty_repo.mkdir()
    _git(empty_repo, "init", "-q", "-b", "main")
    empty_result = _run(empty_repo)
    assert empty_result.returncode == 0, empty_result.stderr


def test_all_mode_catches_a_match_outside_the_branch_diff(branch_repo):
    """The fix, and the mutation guard: if --all silently reused the
    changed-files scoping, untouched_with_match.py -- committed to
    origin/main, outside the branch diff -- would disappear from this
    output exactly like it would from the default (no-arg) scope's."""
    result = _run(branch_repo, "--all")

    assert result.returncode == 0, result.stderr
    assert "changed_with_match.py" in result.stdout
    assert "untouched_with_match.py" in result.stdout
    assert "clean.py" not in result.stdout  # no match in it -> no group
    assert "3 repo-tracked file(s)" in result.stdout


def test_script_is_valid_bash():
    subprocess.run(["bash", "-n", str(SCRIPT)], check=True, timeout=10)
