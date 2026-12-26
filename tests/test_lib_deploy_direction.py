# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
LIB = ROOT / "scripts" / "_lib.sh"
DEPLOY = ROOT / "scripts" / "deploy-to-pi.sh"

_GIT_ID = ["-c", "user.email=t@test", "-c", "user.name=t"]


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *_GIT_ID, *args],
        capture_output=True, text=True, timeout=30, check=True,
    )
    return proc.stdout.strip()


def _git_shim_dir(tmp_path: Path, *, fail_on_call: int | None = None) -> Path:
    """A `git` wrapper whose `merge-base --is-ancestor` exits 128: a git error, not a clean
    exit-1 "no"."""
    real_git = shutil.which("git")
    assert real_git, "git not found on PATH"
    shim_dir = tmp_path / "gitshim"
    shim_dir.mkdir()
    counter = shim_dir / "count"
    if fail_on_call is None:
        guard = "  exit 128\n"
    else:
        guard = (
            f'  n=$(( $(cat "{counter}" 2>/dev/null || echo 0) + 1 ))\n'
            f'  echo "$n" > "{counter}"\n'
            f'  [[ "$n" == "{fail_on_call}" ]] && exit 128\n'
        )
    shim = shim_dir / "git"
    shim.write_text(
        "#!/usr/bin/env bash\n"
        'if [[ "$1" == "merge-base" && "$2" == "--is-ancestor" ]]; then\n'
        f"{guard}"
        f'  exec "{real_git}" "$@"\n'
        "fi\n"
        f'exec "{real_git}" "$@"\n'
    )
    shim.chmod(0o755)
    return shim_dir


@pytest.fixture
def history(tmp_path):
    """A → B on main; C forked from A on `sibling`."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "f").write_text("a\n")
    _git(repo, "add", "f")
    _git(repo, "commit", "-qm", "A")
    sha_a = _git(repo, "rev-parse", "HEAD")
    (repo / "f").write_text("b\n")
    _git(repo, "commit", "-qam", "B")
    sha_b = _git(repo, "rev-parse", "HEAD")
    _git(repo, "switch", "-qc", "sibling", sha_a)
    (repo / "g").write_text("c\n")
    _git(repo, "add", "g")
    _git(repo, "commit", "-qm", "C")
    sha_c = _git(repo, "rev-parse", "HEAD")
    _git(repo, "switch", "-q", "main")
    return repo, sha_a, sha_b, sha_c


def _shim_env(shim_dir: Path | None) -> dict[str, str] | None:
    if shim_dir is None:
        return None
    env = os.environ.copy()
    env["PATH"] = f"{shim_dir}{os.pathsep}{env['PATH']}"
    return env


def _classify(
    repo: Path, local_sha: str, installed_sha: str, *, git_shim: Path | None = None
) -> str:
    script = (
        f'JTS_LIB_TARGET_OPTIONAL=1 source "{LIB}"; '
        f'classify_deploy_direction "$1" "$2"'
    )
    proc = subprocess.run(
        ["bash", "-c", script, "bash", local_sha, installed_sha],
        capture_output=True, text=True, timeout=30, cwd=repo,
        env=_shim_env(git_shim),
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


def test_same_commit_is_a_redeploy(history):
    repo, _a, b, _c = history
    assert _classify(repo, b, b) == "same"


def test_dirty_suffixes_are_stripped_before_comparison(history):
    # build.txt records "-dirty" when the deployed tree had uncommitted changes.
    repo, a, b, _c = history
    assert _classify(repo, b, f"{b}-dirty") == "same"
    assert _classify(repo, f"{a}-dirty", b) == "downgrade"


def test_installed_ancestor_of_local_is_forward(history):
    repo, a, b, _c = history
    assert _classify(repo, b, a) == "forward"


def test_local_ancestor_of_installed_is_downgrade(history):
    # The Pi runs B, and a checkout that is still on A deploys.
    repo, a, b, _c = history
    assert _classify(repo, a, b) == "downgrade"


def test_split_histories_are_diverged(history):
    repo, _a, b, c = history
    assert _classify(repo, b, c) == "diverged"
    assert _classify(repo, c, b) == "diverged"


def test_unresolvable_installed_sha_is_unknown(history):
    repo, _a, b, _c = history
    assert _classify(repo, b, "f" * 40) == "unknown_installed"


def test_empty_installed_sha_is_unknown(history):
    repo, _a, b, _c = history
    assert _classify(repo, b, "") == "unknown_installed"


def test_git_error_during_ancestry_is_unknown_not_diverged(history, tmp_path):
    # A git error is not a "no". `a` is the parent of `b`, so the true answer is "forward"; on an
    # error the caller must fetch and try again.
    repo, a, b, _c = history
    shim = _git_shim_dir(tmp_path)
    assert _classify(repo, b, a, git_shim=shim) == "unknown_installed"


def test_git_error_on_second_ancestry_probe_is_unknown(history, tmp_path):
    # The first probe gives a clean "no" and the second one fails. The healthy answer for these
    # siblings is "diverged".
    repo, _a, b, c = history
    shim = _git_shim_dir(tmp_path, fail_on_call=2)
    assert _classify(repo, b, c, git_shim=shim) == "unknown_installed"


def _manifest_value(manifest: str, key: str) -> str:
    script = (
        f'JTS_LIB_TARGET_OPTIONAL=1 source "{LIB}"; '
        f'build_manifest_value "$1" "$2"'
    )
    proc = subprocess.run(
        ["bash", "-c", script, "bash", manifest, key],
        capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


def test_manifest_value_extracts_key():
    manifest = (
        "JASPER_GIT_SHA=8637206e\n"
        "JASPER_GIT_SHA_FULL=8637206ea21ff1b49e8f95723793ccbb22fb96c0\n"
        "JASPER_GIT_BRANCH=HEAD\n"
        "JASPER_INSTALL_AT=2026-06-11T12:43:09-04:00\n"
    )
    assert _manifest_value(manifest, "JASPER_GIT_SHA_FULL") == (
        "8637206ea21ff1b49e8f95723793ccbb22fb96c0"
    )
    assert _manifest_value(manifest, "JASPER_GIT_BRANCH") == "HEAD"


def test_manifest_value_tolerates_crlf_from_interactive_sudo():
    # `ssh -tt` rewrites \n as \r\n, which would put a \r into the SHA.
    manifest = "JASPER_GIT_SHA_FULL=abc123\r\nJASPER_GIT_BRANCH=main\r\n"
    assert _manifest_value(manifest, "JASPER_GIT_SHA_FULL") == "abc123"


def test_manifest_value_absent_key_is_empty_and_exits_zero():
    # A non-zero rc would abort the deploy script's `set -euo pipefail` on a fresh Pi.
    assert _manifest_value("JASPER_GIT_SHA=abc\n", "JASPER_GIT_SHA_FULL") == ""


# A stale build misses newer safety gates, so the deploy warns when the Pi is behind origin/main.


@pytest.fixture
def main_history(tmp_path):
    """A → B → C on main with origin/main at B; D forked from A on `sibling`."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "f").write_text("a\n")
    _git(repo, "add", "f")
    _git(repo, "commit", "-qm", "A")
    sha_a = _git(repo, "rev-parse", "HEAD")
    (repo / "f").write_text("b\n")
    _git(repo, "commit", "-qam", "B")
    sha_b = _git(repo, "rev-parse", "HEAD")
    (repo / "f").write_text("c\n")
    _git(repo, "commit", "-qam", "C")
    sha_c = _git(repo, "rev-parse", "HEAD")
    _git(repo, "switch", "-qc", "sibling", sha_a)
    (repo / "g").write_text("d\n")
    _git(repo, "add", "g")
    _git(repo, "commit", "-qm", "D")
    sha_d = _git(repo, "rev-parse", "HEAD")
    _git(repo, "switch", "-q", "main")
    _git(repo, "update-ref", "refs/remotes/origin/main", sha_b)
    return repo, sha_a, sha_b, sha_c, sha_d


def _classify_vs_main(
    repo: Path,
    installed_sha: str,
    main_ref: str = "origin/main",
    *,
    git_shim: Path | None = None,
) -> str:
    script = (
        f'JTS_LIB_TARGET_OPTIONAL=1 source "{LIB}"; '
        f'classify_installed_vs_main "$1" "$2"'
    )
    proc = subprocess.run(
        ["bash", "-c", script, "bash", installed_sha, main_ref],
        capture_output=True, text=True, timeout=30, cwd=repo,
        env=_shim_env(git_shim),
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


def test_installed_equals_main_tip_is_current(main_history):
    repo, _a, b, _c, _d = main_history
    assert _classify_vs_main(repo, b) == "current"


def test_installed_descendant_of_main_is_current(main_history):
    # Ahead of the tip, so there is nothing to update to.
    repo, _a, _b, c, _d = main_history
    assert _classify_vs_main(repo, c) == "current"


def test_installed_ancestor_of_main_is_behind(main_history):
    repo, a, _b, _c, _d = main_history
    assert _classify_vs_main(repo, a) == "behind"


def test_installed_diverged_from_main_is_behind(main_history):
    # The sibling does not contain the tip.
    repo, _a, _b, _c, d = main_history
    assert _classify_vs_main(repo, d) == "behind"


def test_dirty_suffix_stripped_before_main_comparison(main_history):
    repo, a, _b, c, _d = main_history
    assert _classify_vs_main(repo, f"{c}-dirty") == "current"
    assert _classify_vs_main(repo, f"{a}-dirty") == "behind"


def test_empty_installed_vs_main_is_unknown(main_history):
    # No manifest: skip the advisory, never guess.
    repo, *_ = main_history
    assert _classify_vs_main(repo, "") == "unknown"


def test_unresolvable_installed_vs_main_is_unknown(main_history):
    repo, *_ = main_history
    assert _classify_vs_main(repo, "f" * 40) == "unknown"


def test_unresolvable_main_ref_is_unknown(main_history):
    # Offline, no remote, or never fetched.
    repo, _a, _b, c, _d = main_history
    assert _classify_vs_main(repo, c, "origin/does-not-exist") == "unknown"


def test_git_error_during_ancestry_is_unknown_not_behind(main_history, tmp_path):
    # C contains origin/main, so the true answer is "current". An error must never read as "behind".
    repo, _a, _b, c, _d = main_history
    shim = _git_shim_dir(tmp_path)
    assert _classify_vs_main(repo, c, git_shim=shim) == "unknown"


def test_default_main_ref_is_origin_main(main_history):
    repo, _a, _b, c, _d = main_history
    script = f'JTS_LIB_TARGET_OPTIONAL=1 source "{LIB}"; classify_installed_vs_main "$1"'
    proc = subprocess.run(
        ["bash", "-c", script, "bash", c],
        capture_output=True, text=True, timeout=30, cwd=repo,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "current"


# These tests run the real preflight_deploy_direction body from deploy-to-pi.sh. Only the ssh
# manifest read and the network fetch are stubs.


@pytest.fixture
def deploy_history(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "f").write_text("a\n")
    _git(repo, "add", "f")
    _git(repo, "commit", "-qm", "A")
    sha_a = _git(repo, "rev-parse", "HEAD")
    (repo / "f").write_text("b\n")
    _git(repo, "commit", "-qam", "B")
    (repo / "f").write_text("c\n")
    _git(repo, "commit", "-qam", "C")
    sha_c = _git(repo, "rev-parse", "HEAD")
    _git(repo, "update-ref", "refs/remotes/origin/main", sha_c)
    return repo, sha_a, sha_c


# @NAME@ placeholders, because str.format would trip on the bash braces.
_PREFLIGHT_HARNESS = r"""
set -o pipefail
JTS_LIB_TARGET_OPTIONAL=1 source "@LIB@"
# Extract the real preflight_deploy_direction() — its def line through the
# first column-0 '}'. Eval defines it; nothing else in the script runs.
eval "$(awk '/^preflight_deploy_direction\(\) \{/{f=1} f{print} f&&/^\}$/{exit}' "@DEPLOY@")"
declare -F preflight_deploy_direction >/dev/null || { echo "harness: extraction failed" >&2; exit 99; }
# Stub the two external seams only: the ssh manifest read and the fetch.
ensure_origin_fetched() { :; }
read_pi_file() { printf '%s\n' "$MANIFEST"; }
SUDO_INTERACTIVE=@SUDO@; DIRTY=""; BRANCH=main
PI_HOST="@HOST@"; SHA_FULL="@LOCAL@"; SHA="${SHA_FULL:0:8}"
MANIFEST="JASPER_GIT_SHA_FULL=@INSTALLED@
JASPER_GIT_BRANCH=main
JASPER_INSTALL_AT=2026-01-01T00:00:00-00:00"
preflight_deploy_direction
"""


def _run_preflight(repo, *, installed, local, sudo, host="bench-pi.local"):
    script = (
        _PREFLIGHT_HARNESS
        .replace("@LIB@", str(LIB))
        .replace("@DEPLOY@", str(DEPLOY))
        .replace("@HOST@", host)
        .replace("@LOCAL@", local)
        .replace("@INSTALLED@", installed)
        .replace("@SUDO@", str(sudo))
    )
    return subprocess.run(
        ["bash", "-c", script],
        capture_output=True, text=True, timeout=30, cwd=repo,
    )


@pytest.mark.parametrize("sudo", [0, 1])
def test_preflight_warns_on_stderr_when_pi_is_behind(deploy_history, sudo):
    # origin/main is C, and the Pi runs A.
    repo, sha_a, sha_c = deploy_history
    proc = _run_preflight(repo, installed=sha_a, local=sha_c, sudo=sudo)
    assert proc.returncode == 0, proc.stderr        # advisory never blocks
    assert "is behind origin/main" in proc.stderr
    assert "bench-pi.local" in proc.stderr
    assert sha_a[:8] in proc.stderr
    assert "is behind origin/main" not in proc.stdout


@pytest.mark.parametrize("sudo", [0, 1])
def test_preflight_quiet_when_pi_is_current(deploy_history, sudo):
    repo, _sha_a, sha_c = deploy_history
    proc = _run_preflight(repo, installed=sha_c, local=sha_c, sudo=sudo)
    assert proc.returncode == 0
    assert "behind origin/main" not in proc.stdout
    assert "behind origin/main" not in proc.stderr


@pytest.mark.parametrize("sudo", [0, 1])
def test_preflight_skips_gracefully_when_origin_main_absent(deploy_history, sudo):
    # Offline or never fetched.
    repo, sha_a, sha_c = deploy_history
    _git(repo, "update-ref", "-d", "refs/remotes/origin/main")
    proc = _run_preflight(repo, installed=sha_a, local=sha_c, sudo=sudo)
    assert proc.returncode == 0
    assert "skipped (origin/main unavailable" in proc.stdout
    assert "is behind origin/main" not in proc.stderr


# A fetch just after a merge can miss GitHub's ref advance. The stale HEAD would then deploy
# again and look like a real change (#2447).

_VERIFY_SAME_SHA_HARNESS = r"""
set -o pipefail
JTS_LIB_TARGET_OPTIONAL=1 source "@LIB@"
eval "$(awk '/^preflight_deploy_direction\(\) \{/{f=1} f{print} f&&/^\}$/{exit}' "@DEPLOY@")"
eval "$(awk '/^verify_manifest_advanced\(\) \{/{f=1} f{print} f&&/^\}$/{exit}' "@DEPLOY@")"
declare -F preflight_deploy_direction >/dev/null || { echo "harness: preflight extraction failed" >&2; exit 99; }
declare -F verify_manifest_advanced >/dev/null || { echo "harness: verify extraction failed" >&2; exit 99; }
ensure_origin_fetched() { :; }
read_pi_file() { printf '%s\n' "$MANIFEST"; }
SUDO_INTERACTIVE=0; DIRTY=""; BRANCH=main
PI_HOST="@HOST@"; SHA_FULL="@LOCAL@"; SHA="${SHA_FULL:0:8}"
MANIFEST="JASPER_GIT_SHA_FULL=@INSTALLED@
JASPER_GIT_BRANCH=main
JASPER_INSTALL_AT=2026-01-01T00:00:00-00:00"
preflight_deploy_direction
# By the time install.sh has run, the manifest names whatever local HEAD
# is (the redeploy target) rather than what was installed before.
MANIFEST="JASPER_GIT_SHA_FULL=@LOCAL@
JASPER_INSTALL_STATUS=ok"
verify_manifest_advanced "$MANIFEST"
"""


def _run_verify_same_sha(repo, *, installed, local, host="bench-pi.local"):
    script = (
        _VERIFY_SAME_SHA_HARNESS
        .replace("@LIB@", str(LIB))
        .replace("@DEPLOY@", str(DEPLOY))
        .replace("@HOST@", host)
        .replace("@LOCAL@", local)
        .replace("@INSTALLED@", installed)
    )
    return subprocess.run(
        ["bash", "-c", script],
        capture_output=True, text=True, timeout=30, cwd=repo,
    )


def test_verify_flags_same_sha_redeploy_distinctly(deploy_history):
    repo, _sha_a, sha_c = deploy_history
    proc = _run_verify_same_sha(repo, installed=sha_c, local=sha_c)
    assert proc.returncode == 0, proc.stderr
    assert "✓ build manifest advanced" in proc.stdout
    assert "same-SHA redeploy" in proc.stdout
    assert "no new commit landed" in proc.stdout


def test_verify_stays_quiet_on_same_sha_line_for_a_real_change(deploy_history):
    repo, sha_a, sha_c = deploy_history
    proc = _run_verify_same_sha(repo, installed=sha_a, local=sha_c)
    assert proc.returncode == 0, proc.stderr
    assert "✓ build manifest advanced" in proc.stdout
    assert "same-SHA redeploy" not in proc.stdout
