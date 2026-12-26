# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import importlib.util
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

import pytest

from tests.lane_fixtures import (
    BASH,
    TRUE_BIN,
    fast_lane_selected_tests,
    git,
    lane_env,
    scratch_lane_repo,
)

_REPO = Path(__file__).resolve().parents[2]
_SCRIPTS = _REPO / "scripts"

# The tools that the lanes call themselves. The FATAL block needs none: it uses the
# `printf` builtin, so that a broken $PATH cannot hide it.
_SANDBOX_TOOLS = (
    "git", "dirname", "python3", "mktemp", "rm", "awk", "sort", "sed", "find", "tee",
    "grep", "tail",
)

_LANES = ("test-fast", "test-merge")


def _other_gate_stand_ins(lane: str, stand_in: str = TRUE_BIN) -> dict[str, str]:
    if lane == "test-fast":
        return {"RUFF": stand_in}
    return {"MYPY": stand_in, "LINT_IMPORTS": stand_in}


@pytest.fixture
def lane_sandbox(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    repo = tmp_path / "worktree"
    (repo / "scripts").mkdir(parents=True)
    for name in (*_LANES, "_test_lane.sh"):
        shutil.copy2(_SCRIPTS / name, repo / "scripts" / name)
    shutil.copy2(_SCRIPTS / "ci-classify.py", repo / "scripts" / "ci-classify.py")
    subprocess.run(
        ["git", "init", "-q"], cwd=repo, check=True, capture_output=True
    )

    # Without the host's own $PATH, a global pytest cannot answer.
    sandbox_bin = tmp_path / "bin"
    sandbox_bin.mkdir()
    for tool in _SANDBOX_TOOLS:
        resolved = shutil.which(tool)
        assert resolved, f"sandbox needs {tool} on the host PATH"
        (sandbox_bin / tool).symlink_to(resolved)

    env = {
        "PATH": str(sandbox_bin),
        "HOME": str(tmp_path),
        "GIT_CONFIG_GLOBAL": str(tmp_path / "gitconfig"),
        "GIT_CONFIG_SYSTEM": os.devnull,
    }
    return repo, env


def _run(
    repo: Path,
    env: dict[str, str],
    lane: str,
    *,
    cwd: Path | None = None,
    argv0: str | None = None,
    args: tuple[str, ...] = (),
) -> subprocess.CompletedProcess:
    return subprocess.run(
        [BASH, argv0 or f"scripts/{lane}", *args],
        cwd=cwd or repo,
        env=env,
        capture_output=True,
        text=True,
    )


@pytest.mark.parametrize("lane", _LANES)
def test_lane_refuses_loudly_when_pytest_is_unresolvable(
    lane: str, lane_sandbox: tuple[Path, dict[str, str]]
) -> None:
    """Issue #1836: with no pytest the lane must not end green."""
    repo, env = lane_sandbox
    result = _run(repo, env, lane)

    assert result.returncode != 0, (
        f"{lane} exited 0 with no resolvable pytest -- this is the #1836 "
        f"false-green.\nstdout={result.stdout!r}\nstderr={result.stderr!r}"
    )
    combined = result.stdout + result.stderr
    assert "FATAL" in combined
    assert "pytest" in combined
    assert "NO TESTS WERE RUN" in combined
    assert "issue #1836" in combined


def test_test_fast_also_refuses_on_a_missing_ruff(
    lane_sandbox: tuple[Path, dict[str, str]],
) -> None:
    repo, env = lane_sandbox
    result = _run(repo, {**env, "PYTEST": TRUE_BIN}, "test-fast")

    assert result.returncode != 0
    combined = result.stdout + result.stderr
    assert "FATAL" in combined
    assert "ruff" in combined


@pytest.mark.parametrize("lane", _LANES)
def test_lane_announces_the_resolved_interpreter_on_stderr(
    lane: str, lane_sandbox: tuple[Path, dict[str, str]]
) -> None:
    """stdout must stay pure test output."""
    repo, env = lane_sandbox
    calls = repo / "calls.jsonl"
    pytest_stub = _recording_stub(repo, "pytest", calls)
    result = _run(
        repo,
        {**env, **_other_gate_stand_ins(lane), "PYTEST": str(pytest_stub)},
        lane,
    )

    assert result.stderr.splitlines()[:1] == [
        f"==> pytest: {pytest_stub} ($PYTEST override)"
    ], result.stderr
    assert str(pytest_stub) not in result.stdout
    assert result.returncode == 0, result
    assert "pytest" in calls.read_text(encoding="utf-8").splitlines(), (
        "the pytest stand-in must actually run, not just resolve"
    )


@pytest.mark.parametrize("lane", _LANES)
def test_lane_works_when_invoked_by_a_relative_path_from_a_subdirectory(
    lane: str, lane_sandbox: tuple[Path, dict[str, str]]
) -> None:
    repo, env = lane_sandbox
    (repo / "tests").mkdir()
    calls = repo / "calls.jsonl"
    pytest_stub = _recording_stub(repo, "pytest", calls)
    result = _run(
        repo,
        {**env, **_other_gate_stand_ins(lane), "PYTEST": str(pytest_stub)},
        lane,
        cwd=repo / "tests",
        argv0=f"../scripts/{lane}",
    )

    assert "_test_lane.sh: No such file or directory" not in result.stderr
    assert result.stderr.splitlines()[:1] == [
        f"==> pytest: {pytest_stub} ($PYTEST override)"
    ], result.stderr
    assert result.returncode == 0, result
    assert "pytest" in calls.read_text(encoding="utf-8").splitlines(), (
        "the pytest stand-in must actually run, not just resolve"
    )


@pytest.mark.parametrize("lane", _LANES)
def test_fatal_names_the_rejected_override_and_no_unsearched_path(
    lane: str, lane_sandbox: tuple[Path, dict[str, str]]
) -> None:
    """An override replaces the search, so the message must name no searched path."""
    repo, env = lane_sandbox
    typo = str(repo / "no" / "such" / "pytest")
    result = _run(repo, {**env, "PYTEST": typo}, lane)

    assert result.returncode != 0
    combined = result.stdout + result.stderr
    assert f"$PYTEST={typo}" in combined
    assert "./.venv/bin/pytest" not in combined
    assert "on $PATH" not in combined


def test_fatal_block_survives_an_empty_path(tmp_path: Path) -> None:
    shutil.copy2(_SCRIPTS / "_test_lane.sh", tmp_path / "_test_lane.sh")
    result = subprocess.run(
        [BASH, "-c", "source ./_test_lane.sh; resolve_lane_tool test-fast pytest PYTEST"],
        cwd=tmp_path,
        env={"PATH": ""},
        capture_output=True,
        text=True,
    )

    assert result.returncode != 0
    assert "command not found" not in result.stderr
    assert "FATAL" in result.stderr
    assert "NO TESTS WERE RUN" in result.stderr


def test_fatal_headline_survives_tail_truncation(
    lane_sandbox: tuple[Path, dict[str, str]],
) -> None:
    """Operators pipe the lanes through `| tail -N`."""
    repo, env = lane_sandbox
    last_line = _run(repo, env, "test-merge").stderr.rstrip("\n").splitlines()[-1]

    assert "NO TESTS WERE RUN" in last_line
    assert "pytest" in last_line
    assert "issue #1836" in last_line


@pytest.mark.parametrize(
    ("changed_path", "routed_tests", "test_contents", "absent"),
    [
        (
            "scripts/_test_lane.sh",
            (
                "tests/repo/test_test_lane_tool_resolution.py",
                "tests/repo/test_dependency_groups.py",
            ),
            None,
            (),
        ),
        (
            # A changed helper in tests/ selects the tests that contain its stem.
            "tests/widget_fixtures.py",
            (
                "tests/test_widget_a.py",
                "tests/test_widget_b.py",
                "tests/test_widget_c.py",
            ),
            {
                name: "from tests.widget_fixtures import x\n"
                for name in (
                    "tests/test_widget_a.py",
                    "tests/test_widget_b.py",
                    "tests/test_widget_c.py",
                )
            },
            (),
        ),
        (
            # Issue #3142: a module one directory deeper than its package.
            # test_doctor_env.py comes only from the glob for the whole family.
            "jasper/cli/doctor/audio_runtime_camilla.py",
            (
                "tests/test_audio_runtime_camilla.py",
                "tests/test_cli.py",
                "tests/cli/test_doctor_audio_runtime_camilla.py",
                "tests/cli/test_doctor_env.py",
            ),
            None,
            (),
        ),
        (
            # Selects the tests that name the script, and the tests that import a
            # helper that names it.
            "scripts/widget.sh",
            ("tests/test_basename.py", "tests/test_via_helper.py"),
            {
                "tests/test_basename.py": "widget.sh\n",
                "tests/test_via_helper.py": "from ._h import x\n",
                "tests/_h.py": "widget.sh\n",
                "tests/test_unrelated.py": "gadget.sh\n",
            },
            ("tests/_h.py", "tests/test_unrelated.py"),
        ),
        (
            "scripts/lonely.sh",
            (),
            {"tests/test_unrelated.py": "gadget.sh\n"},
            ("tests/test_unrelated.py",),
        ),
        (
            # The tests of an installer lib mostly name install.sh, which sources it.
            "deploy/lib/install/widget.sh",
            ("tests/test_basename.py", "tests/test_via_installer.py"),
            {
                "tests/test_basename.py": "widget.sh\n",
                "tests/test_via_installer.py": "deploy/install.sh\n",
                "tests/test_unrelated.py": "gadget.sh\n",
            },
            ("tests/test_unrelated.py",),
        ),
    ],
    ids=(
        "lane-resolver",
        "wake-feature-bank-fixtures",
        "doctor-nested-module",
        "add-tests-naming-basename-and-helper-importer",
        "add-tests-naming-names-nothing",
        "installer-lib-also-names-install-sh",
    ),
)
def test_fast_lane_routes_internal_support_files_to_their_guards(
    tmp_path: Path,
    changed_path: str,
    routed_tests: tuple[str, ...],
    test_contents: dict[str, str] | None,
    absent: tuple[str, ...],
) -> None:
    selected = fast_lane_selected_tests(
        tmp_path,
        changed_path=changed_path,
        routed_tests=routed_tests + absent,
        test_contents=test_contents,
    )

    assert set(routed_tests) <= selected, selected
    assert not (set(absent) & selected), selected


def _load_ci_classifier():
    spec = importlib.util.spec_from_file_location(
        "ci_classifier_for_lane_test", _SCRIPTS / "ci-classify.py"
    )
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


_ci_classifier = _load_ci_classifier()


def test_fast_lane_routes_deploy_index_html_to_the_landing_bundle(
    tmp_path: Path,
) -> None:
    landing_test_files: tuple[str, ...] = _ci_classifier.LANDING_TEST_FILES
    landing_targets: tuple[str, ...] = _ci_classifier.LANDING_PYTEST_TARGETS
    qualified_targets = tuple(target for target in landing_targets if "::" in target)
    bare_targets = tuple(target for target in landing_targets if "::" not in target)
    assert bare_targets == landing_test_files
    assert len(qualified_targets) == 1, qualified_targets

    stub_files = landing_test_files + tuple(
        target.split("::", 1)[0] for target in qualified_targets
    )

    selected = fast_lane_selected_tests(
        tmp_path,
        changed_path="deploy/index.html",
        routed_tests=stub_files,
    )

    assert set(landing_test_files) <= selected, selected
    for qualified in qualified_targets:
        assert qualified in selected, (
            f"{qualified!r} not queued for pytest -- got {selected}"
        )


def test_fast_lane_propagates_routing_policy_failure_before_later_work(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    for name in ("test-fast", "_test_lane.sh", "ci-classify.py"):
        shutil.copy2(_SCRIPTS / name, repo / "scripts" / name)
    git(repo, "init", "-q")

    calls = repo / "pytest-calls.jsonl"
    recorder = repo / "recording-pytest"
    recorder.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        "with open(os.environ['PYTEST_CALLS'], 'a', encoding='utf-8') as f:\n"
        "    f.write(json.dumps(sys.argv[1:]) + '\\n')\n"
        "raise SystemExit(23)\n",
        encoding="utf-8",
    )
    recorder.chmod(0o755)

    result = subprocess.run(
        [BASH, "scripts/test-fast", "--collect-only", "-k", "requested_test"],
        cwd=repo,
        env={
            **os.environ,
            "PYTEST": str(recorder),
            "PYTEST_CALLS": str(calls),
            "RUFF": str(repo / "missing-ruff"),
            "TEST_BASE": "missing-base",
        },
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 23, result
    assert "==> pytest CI routing policy" in result.stdout
    assert "==> ruff" not in result.stdout
    [call] = [
        json.loads(line) for line in calls.read_text(encoding="utf-8").splitlines()
    ]
    assert call == ["-q", "--tb=short", "tests/repo/test_ci_classifier.py"]


def _fake_pytest_script(path: Path, *, fail_argv_substring: str | None = None) -> None:
    path.write_text(
        "#!/usr/bin/env python3\n"
        "import sys\n"
        f"FAIL_MARKER = {fail_argv_substring!r}\n"
        "argv = sys.argv[1:]\n"
        "if FAIL_MARKER is not None and any(FAIL_MARKER in a for a in argv):\n"
        "    print('1 failed in 0.01s')\n"
        "    raise SystemExit(1)\n"
        "print('3 passed in 0.01s')\n"
        "raise SystemExit(0)\n",
        encoding="utf-8",
    )
    path.chmod(0o755)


@pytest.mark.parametrize(
    ("pytest_status", "tee_status"), [(0, 0), (17, 0), (0, 29), (5, 29)],
)
def test_lane_pipe_preserves_failures_in_a_conditional(
    tmp_path: Path, pytest_status: int, tee_status: int,
) -> None:
    pytest_stub = tmp_path / "pytest"
    pytest_stub.write_text(f"#!{BASH}\nprintf '3 passed in 0.01s\\n'\nexit {pytest_status}\n")
    pytest_stub.chmod(0o755)
    tee_stub = tmp_path / "tee"
    tee_stub.write_text(
        f"#!{BASH}\n{shlex.quote(shutil.which('tee'))} \"$@\"\nexit {tee_status}\n"
    )
    tee_stub.chmod(0o755)
    result = subprocess.run(
        [BASH, "-c", 'source "$1"; if lane_pipe_pytest "$2" "$3"; '
         'then exit 0; else exit $?; fi', "bash", str(_SCRIPTS / "_test_lane.sh"),
         str(tmp_path / "output"), str(pytest_stub)],
        env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"},
        capture_output=True, text=True,
    )
    assert result.returncode == (1 if tee_status else pytest_status)


@pytest.mark.parametrize("lane", _LANES)
def test_lane_prints_passed_sentinel_as_the_last_stdout_line_on_success(
    lane: str, lane_sandbox: tuple[Path, dict[str, str]]
) -> None:
    repo, env = lane_sandbox
    stand_in = repo / "fake-pytest"
    _fake_pytest_script(stand_in)
    result = _run(
        repo,
        {**env, **_other_gate_stand_ins(lane), "PYTEST": str(stand_in)},
        lane,
    )

    assert result.returncode == 0, result
    last_line = result.stdout.rstrip("\n").splitlines()[-1]
    prefix, suffix = f"==> {lane}: ", " passed"
    assert last_line.startswith(prefix) and last_line.endswith(suffix), result.stdout
    count = last_line[len(prefix) : -len(suffix)]
    assert count.isdigit(), result.stdout
    # Each pytest call of the stand-in reports 3.
    assert int(count) >= 3, result.stdout


@pytest.mark.parametrize("lane", _LANES)
def test_lane_prints_failed_sentinel_as_the_last_stdout_line_on_a_real_failure(
    lane: str, lane_sandbox: tuple[Path, dict[str, str]]
) -> None:
    repo, env = lane_sandbox
    stand_in = repo / "fake-pytest"
    # test-fast: the always-on guards phase, which is the last one in a fresh
    # sandbox. test-merge: its only call always has this argument.
    fail_marker = (
        "test_dependency_groups.py"
        if lane == "test-fast"
        else "--durations=25"
    )
    _fake_pytest_script(stand_in, fail_argv_substring=fail_marker)
    result = _run(
        repo,
        {**env, **_other_gate_stand_ins(lane), "PYTEST": str(stand_in)},
        lane,
    )

    assert result.returncode != 0, result
    last_line = result.stdout.rstrip("\n").splitlines()[-1]
    assert last_line == f"==> {lane}: FAILED", result.stdout


@pytest.mark.parametrize("lane", _LANES)
def test_lane_prints_failed_sentinel_as_the_last_stdout_line_when_unresolvable(
    lane: str, lane_sandbox: tuple[Path, dict[str, str]]
) -> None:
    repo, env = lane_sandbox
    result = _run(repo, env, lane)

    assert result.returncode != 0, result
    last_line = result.stdout.rstrip("\n").splitlines()[-1]
    assert last_line == f"==> {lane}: FAILED", result.stdout


@pytest.mark.parametrize("lane", _LANES)
def test_lane_verdict_sentinel_survives_tail_truncation_when_unresolvable(
    lane: str, lane_sandbox: tuple[Path, dict[str, str]]
) -> None:
    """Issue #1850: `<lane> 2>&1 | tail -3`."""
    repo, env = lane_sandbox
    result = subprocess.run(
        [BASH, f"scripts/{lane}"],
        cwd=repo,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )

    assert result.returncode != 0, result
    last_three = result.stdout.rstrip("\n").splitlines()[-3:]
    assert f"==> {lane}: FAILED" in last_three, result.stdout


# `search`, not `fullmatch`: the progress dots of `pytest -q` have no newline, so
# the verdict lands at the end of the dot line.
_PASSED_SENTINEL_RE = re.compile(r"==> \S+: \d+ passed$")

# Seconds. Long enough for a loaded CI machine.
_STUB_START_DEADLINE_SEC = 30.0
_LANE_EXIT_DEADLINE_SEC = 30.0


def _blocking_pytest_stub(repo: Path, marker: Path) -> Path:
    path = repo / "blocking-pytest"
    path.write_text(
        "#!/usr/bin/env python3\n"
        "import sys, time\n"
        f"MARKER = {str(marker)!r}\n"
        "sys.stdout.write('.' * 65)\n"
        "sys.stdout.flush()\n"
        "with open(MARKER, 'w', encoding='utf-8') as fh:\n"
        "    fh.write('running')\n"
        "time.sleep(120)\n"
        "raise SystemExit(1)\n",
        encoding="utf-8",
    )
    path.chmod(0o755)
    return path


def _kill_group(proc: "subprocess.Popen[str]", sig: int) -> None:
    try:
        os.killpg(os.getpgid(proc.pid), sig)
    except (ProcessLookupError, PermissionError):
        pass


def test_lane_killed_by_a_signal_does_not_print_a_passed_shaped_verdict(
    lane_sandbox: tuple[Path, dict[str, str]],
) -> None:
    """A lane that SIGTERM ends must not end in the shape of a success."""
    repo, env = lane_sandbox
    marker = repo / "pytest-started"
    proc = subprocess.Popen(
        [BASH, "scripts/test-merge"],
        cwd=repo,
        env={
            **env,
            **_other_gate_stand_ins("test-merge"),
            "PYTEST": str(_blocking_pytest_stub(repo, marker)),
        },
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        start_new_session=True,
    )
    try:
        deadline = time.monotonic() + _STUB_START_DEADLINE_SEC
        while not marker.exists():
            if proc.poll() is not None:
                pytest.fail(
                    "the lane exited before its pytest stand-in ever ran:\n"
                    f"{proc.communicate()[0]}"
                )
            if time.monotonic() >= deadline:
                pytest.fail("the blocking pytest stand-in never started")
            time.sleep(0.05)
        _kill_group(proc, signal.SIGTERM)
        stdout, _ = proc.communicate(timeout=_LANE_EXIT_DEADLINE_SEC)
    finally:
        if proc.poll() is None:
            _kill_group(proc, signal.SIGKILL)
            proc.communicate(timeout=_LANE_EXIT_DEADLINE_SEC)

    assert proc.returncode != 0, (
        "the lane's own process status was honest in the incident (143); if it "
        "is 0 here the test is no longer reproducing that shape"
    )
    last_line = stdout.rstrip("\n").splitlines()[-1]
    assert not _PASSED_SENTINEL_RE.search(last_line), (
        f"a signal-killed lane printed the SUCCESS shape: {last_line!r}\n{stdout}"
    )
    assert "INTERRUPTED" in last_line and last_line.endswith("NO VERDICT"), (
        f"expected an interrupted sentinel, got {last_line!r}\n{stdout}"
    )
    assert "==> test-merge: INTERRUPTED" in last_line, stdout


def _emit_verdict(status: int, *, preamble: str = "") -> subprocess.CompletedProcess:
    script = (
        "set -euo pipefail\n"
        f"source {shlex.quote(str(_SCRIPTS / '_test_lane.sh'))}\n"
        f"{preamble}\n"
        f"lane_emit_verdict test-merge {status}\n"
    )
    return subprocess.run(
        [BASH, "-c", script], capture_output=True, text=True
    )


def test_lane_emit_verdict_names_the_signal_when_the_status_is_honest() -> None:
    """A status of 128+N names signal N, and this check comes before all others."""
    result = _emit_verdict(
        143, preamble="_lane_finished=true\n_lane_summary_seen=1\n_lane_passed_total=7"
    )

    assert result.returncode == 0, result
    assert result.stdout.strip() == (
        "==> test-merge: INTERRUPTED (signal 15) -- NO VERDICT"
    ), result

    mid_run = _emit_verdict(130, preamble="_lane_summary_seen=1")

    assert mid_run.returncode == 0, mid_run
    assert mid_run.stdout.strip() == (
        "==> test-merge: INTERRUPTED (signal 2) -- NO VERDICT"
    ), (
        "an honest signal status must name its signal even when the lane never "
        f"reached its end -- got {mid_run.stdout!r}"
    )


def test_lane_emit_verdict_refuses_a_verdict_when_the_lane_never_finished() -> None:
    result = _emit_verdict(0, preamble="_lane_summary_seen=1\n_lane_passed_total=7")

    assert result.returncode == 0, result
    assert result.stdout.strip() == "==> test-merge: INTERRUPTED -- NO VERDICT", result
    assert "passed" not in result.stdout, result


@pytest.mark.parametrize("lane", _LANES)
def test_lane_that_parsed_no_pytest_summary_says_so_instead_of_zero_passed(
    lane: str, lane_sandbox: tuple[Path, dict[str, str]]
) -> None:
    repo, env = lane_sandbox
    stand_in = repo / "silent-pytest"
    stand_in.write_text(
        "#!/usr/bin/env python3\nraise SystemExit(0)\n", encoding="utf-8"
    )
    stand_in.chmod(0o755)
    result = _run(
        repo,
        {**env, **_other_gate_stand_ins(lane), "PYTEST": str(stand_in)},
        lane,
    )

    assert result.returncode == 0, result
    last_line = result.stdout.rstrip("\n").splitlines()[-1]
    assert last_line == f"==> {lane}: NO VERDICT (no pytest summary parsed)", (
        result.stdout
    )


@pytest.mark.parametrize(
    ("cached", "scope", "options", "status"),
    [
        ("empty", "default", (), 0), ("mixed", "default", (), 0),
        ("mixed", "files", (), 0), ("stale", "files", (), 0),
        ("mixed", "directory", (), 0),
        ("empty", "files", ("-k", "ci_classifier"), 0),
        ("empty", "environment", ("-k", "ci_classifier"), 0),
        ("empty", "environment", ("-n", "2", "--dist=loadfile"), 0),
        ("empty", "files", ("-k", "absent"), 5),
        ("empty", "files", ("-o", "python_functions=*", "-k", "helper"), 1),
    ],
)
def test_fast_lane_coalesces_targets_after_policy_and_prunes_stale_failures(
    tmp_path: Path, cached: str, scope: str, options: tuple[str, ...], status: int,
) -> None:
    repo = scratch_lane_repo(tmp_path)
    always_on = {
        "tests/repo/test_dependency_groups.py", "tests/repo/test_lint_contracts.py",
        "tests/install/test_deploy_wiring_guards.py", "tests/repo/test_shell_awk_environ_convention.py",
        "tests/platform/test_shell_env_source_convention.py",
        "tests/audio_measurement/test_audio_measurement_boundary_ssot.py",
        "tests/repo/test_runtime_import_closure.py", "tests/repo/test_log_event_conventions.py",
        *_ci_classifier.ROUTING_POLICY_PYTEST_TARGETS,
    }
    selected, requested, previous, untouched = (
        f"tests/test_{name}.py" for name in ("selected", "requested", "previous", "untouched")
    )
    test_files = always_on | {selected, requested, previous, untouched}
    for name in test_files:
        (repo / name).write_text(
            "import pytest\n"
            "@pytest.mark.parametrize('value', [0, 1])\n"
            "def test_ok(value): pass\n",
            encoding="utf-8",
        )
    for name in _ci_classifier.ROUTING_POLICY_PYTEST_TARGETS:
        with (repo / name).open("a") as stream:
            stream.write("def helper(): assert False\n")
    (repo / "conftest.py").write_text(
        "import json, os\n"
        "def pytest_runtest_call(item):\n"
        "    with open(os.environ['EXECUTED_TESTS'], 'a') as f:\n"
        "        f.write(json.dumps(item.nodeid) + '\\n')\n",
        encoding="utf-8",
    )
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "test subjects")
    for name in (selected, "tests/repo/test_dependency_groups.py", *
                 _ci_classifier.ROUTING_POLICY_PYTEST_TARGETS):
        with (repo / name).open("a") as stream:
            stream.write("\n")

    live_id, stale_id = f"{previous}::test_ok[0]", "tests/test_removed.py::test_old"
    cache_file = repo / ".pytest_cache/v/cache/lastfailed"
    cache_file.parent.mkdir(parents=True)
    cached_ids = [] if cached == "empty" else [stale_id]
    if cached == "mixed":
        cached_ids.append(live_id)
    cache_file.write_text(json.dumps(dict.fromkeys(cached_ids, True)), encoding="utf-8")

    calls, executed = repo / "calls.jsonl", repo / "executed.jsonl"
    recorder = repo / "recording-pytest"
    recorder.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "with open(os.environ['PYTEST_CALLS'], 'a') as f:\n"
        "    f.write(json.dumps(sys.argv[1:]) + '\\n')\n"
        "os.execv(sys.executable, [sys.executable, '-m', 'pytest', *sys.argv[1:]])\n",
        encoding="utf-8",
    )
    recorder.chmod(0o755)
    targets = [] if scope in {"default", "environment"} else ["tests"] if scope == "directory" else [
        selected, f"./{selected}::test_ok[0]", requested, f"{requested}::test_ok[0]",
    ]
    env = {**lane_env(recorder, calls), "EXECUTED_TESTS": str(executed)}
    cli_options = options
    if scope == "environment":
        env["PYTEST_ADDOPTS"] = shlex.join(options)
        cli_options = ()
    result = subprocess.run(
        [BASH, "scripts/test-fast", *targets, *cli_options], cwd=repo,
        env=env,
        capture_output=True, text=True,
    )
    assert result.returncode == status, result
    actual = [json.loads(line) for line in executed.read_text().splitlines()]
    policy_nodes = {
        f"{name}::test_ok[{value}]"
        for name in _ci_classifier.ROUTING_POLICY_PYTEST_TARGETS for value in (0, 1)
    }
    expected_files = test_files if scope == "directory" else always_on | {selected}
    if scope == "files":
        expected_files.add(requested)
    expected = {f"{name}::test_ok[{value}]" for name in expected_files for value in (0, 1)}
    if cached == "mixed":
        expected.add(live_id)
    if "-k" in options:
        expected = {item for item in expected if options[options.index("-k") + 1] in item}
    if status == 1:
        expected = {f"{name}::helper" for name in _ci_classifier.ROUTING_POLICY_PYTEST_TARGETS}
    if not targets and not cli_options:
        expected -= policy_nodes
    assert Counter(actual) == Counter([*policy_nodes, *expected])
    verdict = "FAILED" if status else f"{len(actual)} passed"
    assert result.stdout.splitlines()[-1] == f"==> test-fast: {verdict}"
    assert json.loads(cache_file.read_text()) == (
        dict.fromkeys(expected, True) if status == 1 else {}
    )
    argv = [json.loads(line) for line in calls.read_text().splitlines()]
    assert not any("--last-failed" in call for call in argv)
    assert len([call for call in argv if "--collect-only" not in call]) == 2


def test_test_merge_also_refuses_on_a_missing_mypy(
    lane_sandbox: tuple[Path, dict[str, str]],
) -> None:
    repo, env = lane_sandbox
    result = _run(repo, {**env, "PYTEST": TRUE_BIN}, "test-merge")

    assert result.returncode != 0
    combined = result.stdout + result.stderr
    assert "FATAL" in combined
    # The exact phrase, because "mypy" can appear elsewhere in the output.
    assert "could not resolve 'mypy'" in combined
    assert "NO TESTS WERE RUN" in combined


def _recording_stub(repo: Path, name: str, calls_path: Path, *, exit_code: int = 0) -> Path:
    path = repo / f"recording-{name}"
    path.write_text(
        "#!/usr/bin/env python3\n"
        "import os\n"
        f"NAME = {name!r}\n"
        f"CALLS = {str(calls_path)!r}\n"
        "with open(CALLS, 'a', encoding='utf-8') as f:\n"
        "    f.write(NAME + '\\n')\n"
        "print('3 passed in 0.01s')\n"
        f"raise SystemExit({exit_code})\n",
        encoding="utf-8",
    )
    path.chmod(0o755)
    return path


@pytest.mark.parametrize(
    ("args", "ran"),
    [((), ["lint-imports", "mypy", "pytest"]), (("tests/test_a.py",), ["pytest"])],
)
def test_test_merge_runs_its_gates_before_a_whole_suite_only(
    args: tuple[str, ...], ran: list[str], lane_sandbox: tuple[Path, dict[str, str]]
) -> None:
    repo, env = lane_sandbox
    calls = repo / "calls.jsonl"
    mypy_stub = _recording_stub(repo, "mypy", calls)
    lint_imports_stub = _recording_stub(repo, "lint-imports", calls)
    pytest_stub = _recording_stub(repo, "pytest", calls)

    result = _run(
        repo,
        {
            **env,
            "MYPY": str(mypy_stub),
            "LINT_IMPORTS": str(lint_imports_stub),
            "PYTEST": str(pytest_stub),
        },
        "test-merge",
        args=args,
    )

    assert result.returncode == 0, result
    assert calls.read_text(encoding="utf-8").splitlines() == ran, result.stdout + result.stderr


@pytest.mark.parametrize("failing_gate", ("lint-imports", "mypy"))
def test_test_merge_gate_failure_stops_before_pytest_and_fails_the_lane(
    failing_gate: str, lane_sandbox: tuple[Path, dict[str, str]]
) -> None:
    repo, env = lane_sandbox
    calls = repo / "calls.jsonl"
    pytest_stub = _recording_stub(repo, "pytest", calls)
    overrides = {
        var: str(
            _recording_stub(
                repo, gate, calls, exit_code=1 if gate == failing_gate else 0
            )
        )
        for gate, var in (("lint-imports", "LINT_IMPORTS"), ("mypy", "MYPY"))
    }

    result = _run(repo, {**env, **overrides, "PYTEST": str(pytest_stub)}, "test-merge")

    assert result.returncode != 0, result
    last_line = result.stdout.rstrip("\n").splitlines()[-1]
    assert last_line == "==> test-merge: FAILED", result.stdout
    ran = calls.read_text(encoding="utf-8").splitlines()
    assert ran[-1] == failing_gate, ran
    assert "pytest" not in ran, "pytest must never run once a gate fails"


@pytest.mark.parametrize(
    ("script", "routed_tests", "expected"),
    (
        (
            "jasper-recover",
            ("tests/platform/test_recover_script.py",),
            "named",
        ),
        ("jasper-apply-airplay-mode", ("tests/fanin/test_airplay_render.py",), "grep"),
        (
            # Issue #3846: a second test file for one script must also run.
            "jasper-aec-reconcile",
            ("tests/aec/test_aec_reconcile.py", "tests/test_aec_reconcile_rule_pins.py"),
            "glob",
        ),
    ),
)
def test_fast_lane_routes_deploy_bin_scripts_to_their_tests(
    tmp_path: Path,
    script: str,
    routed_tests: tuple[str, ...],
    expected: str,
) -> None:
    selected = fast_lane_selected_tests(
        tmp_path,
        changed_path=f"deploy/bin/{script}",
        routed_tests=routed_tests,
        test_contents=(
            {routed_tests[0]: f"# exercises {script}\n"}
            if expected == "grep"
            else None
        ),
    )

    assert set(routed_tests) <= selected, selected
