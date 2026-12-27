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
from pathlib import Path

import pytest

from tests.lane_fixtures import (
    BASH,
    TRUE_BIN,
    fast_lane_selected_tests,
    lane_env,
    scratch_lane_repo,
    write_recording_pytest,
)

_REPO = Path(__file__).resolve().parents[2]
_SCRIPTS = _REPO / "scripts"

# The tools that the lanes call themselves. The FATAL block needs none: it uses the
# `printf` builtin, so that a broken $PATH cannot hide it.
_SANDBOX_TOOLS = (
    "git", "dirname", "python3", "mktemp", "rm", "tee", "grep", "tail",
)

_LANES = ("test-fast", "test-merge")


def _other_gate_stand_ins(lane: str, stand_in: str = TRUE_BIN) -> dict[str, str]:
    gate = "RUFF" if lane == "test-fast" else "MYPY"
    return {gate: stand_in, "LINT_IMPORTS": stand_in}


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


@pytest.mark.parametrize(
    ("gate", "present"), [("ruff", ()), ("lint-imports", ("RUFF",))]
)
def test_test_fast_also_refuses_on_a_missing_gate(
    gate: str, present: tuple[str, ...], lane_sandbox: tuple[Path, dict[str, str]],
) -> None:
    repo, env = lane_sandbox
    stand_ins = dict.fromkeys(("PYTEST", *present), TRUE_BIN)
    result = _run(repo, {**env, **stand_ins}, "test-fast")

    assert result.returncode != 0
    combined = result.stdout + result.stderr
    assert "FATAL" in combined
    assert f"could not resolve '{gate}'" in combined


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
    ("changed_path", "routed", "absent"),
    [
        pytest.param(
            "scripts/_test_lane.sh",
            {"tests/repo/test_dependency_groups.py": "",
             "tests/repo/test_test_lane_tool_resolution.py": ""},
            {},
            id="guarded path",
        ),
        pytest.param(
            # Issue #3142: a module one directory deeper than its tests.
            "jasper/cli/doctor/widget.py",
            {"tests/cli/test_doctor_widget_rows.py": "",
             "tests/web/test_a.py": "from jasper.cli.doctor.widget import x\n",
             "tests/web/test_b.py": "def f():\n    from jasper.cli.doctor import (\n        env,\n        widget,\n    )\n",
             "tests/web/test_c.py": "setattr('jasper.cli.doctor.widget.x', 1)\n",
             "tests/active_speaker/tune/test_widget.py": "",
             "tests/cli/test_via_helper.py": "from tests._h import x\n"},
            {"tests/_h.py": "from jasper.cli.doctor.widget import x\n",
             "tests/cli/test_doctor_env.py": "from jasper.cli.doctor import env\n",
             "tests/web/test_via_helper.py": "from tests._h import x\n",
             "tests/web/test_widget_page.py": "from jasper.web.widget import x\n",
             "tests/voice_eval/regression/test_widget.py": "from jasper.cli.doctor import widget\n"},
            id="product module",
        ),
        pytest.param(
            "jasper/cli/doctor/widget.py",
            {"tests/cli/test_env.py": "", "tests/cli/test_rows.py": "",
             "tests/web/test_widget.py": "from jasper.web.widget import x\n"},
            {"tests/web/test_a.py": ""},
            id="product module without a test of its own",
        ),
        pytest.param(
            "tests/_widget.py",
            {"tests/cli/test_a.py": "from tests._widget import x\n",
             "tests/web/test_b.py": "from tests import _widget\n",
             "tests/web/test_c.py": "from tests._gadget import y\n"},
            {"tests/_gadget.py": "from tests._widget import x\n",
             "tests/web/test_d.py": "x = '_widget'\n"},
            id="test helper",
        ),
        pytest.param(
            "tests/cli/test_widget.py",
            {"tests/cli/test_widget.py": "",
             "tests/web/test_a.py": "from tests.cli.test_widget import x\n"},
            {"tests/web/test_b.py": "# as in test_widget.py\n"},
            id="test that lends a name",
        ),
        pytest.param(
            "tests/voice_eval/regression/test_widget.py",
            {},
            {"tests/voice_eval/regression/test_widget.py": ""},
            id="paid test",
        ),
        pytest.param(
            "scripts/widget.sh",
            {"tests/cli/test_basename.py": "widget.sh\n",
             "tests/web/test_via_helper.py": "from tests._h import x\n"},
            {"tests/_h.py": "widget.sh\n", "tests/web/test_unrelated.py": "gadget.sh\n"},
            id="script",
        ),
        pytest.param(
            # A bare word needs its quotes.
            "scripts/use",
            {"tests/cli/test_a.py": "SCRIPTS / \"use\"\n"},
            {"tests/cli/test_b.py": "x = 'use it'\n"},
            id="script with a bare word as its name",
        ),
        pytest.param(
            "deploy/bin/jasper-widget",
            {"tests/net/test_a.py": "BIN / 'jasper-widget'\n"},
            {"tests/net/test_b.py": "jasper-gadget\n"},
            id="deploy/bin script",
        ),
        pytest.param(
            # install.sh sources it, and most tests of an installer lib name install.sh.
            "deploy/lib/install/widget.sh",
            {"tests/install/test_basename.py": "widget.sh\n",
             "tests/install/test_via_installer.py": "deploy/install.sh\n"},
            {"tests/install/test_unrelated.py": "gadget.sh\n"},
            id="installer lib",
        ),
        pytest.param(
            "deploy/systemd/jasper-widget.service",
            {"tests/net/test_gadget_systemd.py": "",
             "tests/install/test_restart_classes.py": ""},
            {"tests/net/test_gadget.py": ""},
            id="systemd unit",
        ),
        pytest.param(
            # In two parts: a file that holds the whole suffix runs for each page script.
            "deploy/assets/widget/js/main.js",
            {"tests/web/test_a.py": "widget_test." "mjs\n"},
            {"tests/web/test_b.py": "widget_test.js\n"},
            id="page script",
        ),
        pytest.param(
            "deploy/nginx/widget.conf",
            {"tests/net/test_a.py": "from tests import nginx_site\n"},
            {"tests/net/test_b.py": "nginx_site\n"},
            id="nginx site",
        ),
        pytest.param(
            "deploy/polkit/widget.rules",
            {"tests/platform/test_polkit_rules.py": ""},
            {},
            id="polkit rule",
        ),
    ],
)
def test_fast_lane_routes_a_changed_file_to_its_tests(
    tmp_path: Path, changed_path: str, routed: dict[str, str], absent: dict[str, str],
) -> None:
    selected = fast_lane_selected_tests(
        tmp_path, changed_path=changed_path, files={**routed, **absent}
    )

    assert routed.keys() <= selected, selected
    assert not (absent.keys() & selected), selected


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
        tmp_path, changed_path="deploy/index.html", files=dict.fromkeys(stub_files, "")
    )

    assert set(landing_test_files) <= selected, selected
    for qualified in qualified_targets:
        assert qualified in selected, (
            f"{qualified!r} not queued for pytest -- got {selected}"
        )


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
    stand_in = _recording_stub(repo, "pytest", repo / "calls.jsonl")
    result = _run(
        repo,
        {**env, **_other_gate_stand_ins(lane), "PYTEST": str(stand_in)},
        lane,
    )

    assert result.returncode == 0, result
    assert result.stdout.splitlines()[-1] == f"==> {lane}: 3 passed"


@pytest.mark.parametrize("lane", _LANES)
def test_lane_prints_failed_sentinel_as_the_last_stdout_line_on_a_real_failure(
    lane: str, lane_sandbox: tuple[Path, dict[str, str]]
) -> None:
    repo, env = lane_sandbox
    stand_in = _recording_stub(repo, "pytest", repo / "calls.jsonl", exit_code=1)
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


def test_fast_lane_makes_one_pytest_call_that_ends_with_the_options_of_the_caller(
    tmp_path: Path,
) -> None:
    repo = scratch_lane_repo(tmp_path)
    calls = repo / "calls.jsonl"
    options = ["tests/web/test_a.py", "-k", "absent", "-n", "2", "--dist=loadfile"]

    subprocess.run(
        [BASH, "scripts/test-fast", *options],
        cwd=repo,
        env=lane_env(write_recording_pytest(repo / "recording-pytest"), calls),
        check=True,
        capture_output=True,
    )

    [call] = map(json.loads, calls.read_text(encoding="utf-8").splitlines())
    assert call[-len(options):] == options
    assert set(_ci_classifier.ALWAYS_ON_TEST_FILES) <= set(call)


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
