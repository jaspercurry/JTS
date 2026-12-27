# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import json
import os
import subprocess
import tomllib
from pathlib import Path

import pytest
import yaml

from tests.lane_fixtures import (
    lane_env,
    scratch_lane_repo,
    write_recording_pytest,
)

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"
TESTS_WORKFLOW = WORKFLOWS / "tests.yml"
ACTIONS_DIR = ROOT / ".github" / "actions"


def _pyproject() -> dict:
    return tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))


def _run(command: list[str], *, cwd: Path, env: dict[str, str] | None = None) -> str:
    result = subprocess.run(
        command,
        cwd=cwd,
        env=env,
        check=True,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    return result.stdout


def _dependabot() -> dict:
    return yaml.safe_load(
        (ROOT / ".github" / "dependabot.yml").read_text(encoding="utf-8")
    )


def _uv_update_entry() -> dict:
    entries = [
        entry
        for entry in _dependabot()["updates"]
        if entry["package-ecosystem"] == "uv"
    ]
    assert len(entries) == 1, "expected exactly one uv ecosystem entry"
    return entries[0]


def test_dependabot_dev_tooling_group_covers_every_dev_dependency() -> None:
    """A dev tool outside the group drops into `python-runtime` and can hold a
    runtime SDK update back. GitHub does not support `dependency-type:
    development` for `uv`, so the names must be enumerated.
    """

    import fnmatch

    patterns = _uv_update_entry()["groups"]["python-dev-tooling"]["patterns"]
    unmatched = [
        requirement
        for requirement in _pyproject()["dependency-groups"]["dev"]
        if not any(
            fnmatch.fnmatch(_requirement_name(requirement), pattern)
            for pattern in patterns
        )
    ]

    assert not unmatched, (
        "dev dependencies that would fall into the python-runtime catch-all; "
        f"extend python-dev-tooling patterns in .github/dependabot.yml: {unmatched}"
    )


def _requirement_name(requirement: str) -> str:
    name = requirement.strip()
    for separator in ("[", ">", "<", "=", "!", "~", ";", " "):
        name = name.split(separator, 1)[0]
    return name.strip()


def test_dependabot_dev_tooling_group_precedes_the_catch_all() -> None:
    """Dependabot assigns a dependency to the FIRST group that it matches."""

    groups = list(_uv_update_entry()["groups"])

    assert groups.index("python-dev-tooling") < groups.index("python-runtime")
    assert _uv_update_entry()["groups"]["python-runtime"]["patterns"] == ["*"]


def test_dependabot_groups_leave_security_updates_ungrouped() -> None:
    """`applies-to` defaults to "version-updates". Any other value would fold CVE
    fixes into a batched PR that one unrelated broken bump can hold up.
    """

    for entry in _dependabot()["updates"]:
        for name, config in entry.get("groups", {}).items():
            assert "applies-to" not in config, (
                f"{entry['package-ecosystem']} group {name!r} overrides "
                "applies-to; security updates must stay ungrouped"
            )
            assert config.get("patterns"), f"group {name!r} has no patterns"


def test_rust_workspace_owns_packages_resolution_and_release_profile() -> None:
    rust = ROOT / "rust"
    workspace = tomllib.loads((rust / "Cargo.toml").read_text())
    members = {path for pattern in workspace["workspace"]["members"] for path in rust.glob(pattern)}
    assert members == {manifest.parent for manifest in rust.glob("*/Cargo.toml")}
    assert list(rust.glob("**/Cargo.lock")) == [rust / "Cargo.lock"]
    assert workspace["workspace"]["resolver"] == "2"
    assert workspace["profile"]["release"] == {
        "opt-level": 3, "lto": "fat", "codegen-units": 1,
        "strip": "debuginfo", "panic": "abort",
    }
    package = workspace["workspace"]["package"]
    assert package["rust-version"] == "1.82"
    assert package["license"] == "Apache-2.0"
    assert package["repository"] == "https://github.com/jaspercurry/JTS"
    for member in members:
        manifest = tomllib.loads((member / "Cargo.toml").read_text())
        assert all(manifest["package"][key] == {"workspace": True} for key in package)
        alsa = manifest.get("dependencies", {}).get("alsa")
        if alsa is not None:
            assert alsa["workspace"] is True
    cargo_updates = [entry for entry in _dependabot()["updates"] if entry["package-ecosystem"] == "cargo"]
    assert len(cargo_updates) == 1
    assert cargo_updates[0]["directory"] == "/rust"


def test_hang_backstop_is_configured_and_uses_the_signal_method() -> None:
    """An unbounded await whose producer dies must fail a test, not block the suite.

    `thread` kills the whole pytest process; `signal` fails only that test. The
    floor on the value is there because this is a hang-breaker, not a timing
    assertion.
    """

    ini = _pyproject()["tool"]["pytest"]["ini_options"]

    assert any(
        _requirement_name(requirement) == "pytest-timeout"
        for requirement in _pyproject()["dependency-groups"]["dev"]
    ), "pytest-timeout must stay a dev dependency for the backstop to load"
    assert ini["timeout_method"] == "signal"
    assert ini["timeout"] >= 60


def _workflow_action_refs(
    node: object, path: tuple[str, ...] = ()
) -> list[str]:
    refs: list[str] = []
    if isinstance(node, dict):
        for key, value in node.items():
            is_job_action = len(path) == 2 and path[0] == "jobs"
            is_step_action = (
                len(path) == 4
                and path[0] == "jobs"
                and path[2:] == ("steps", "[]")
            )
            # A composite action.yml has its steps directly under `runs.steps`.
            is_composite_step_action = path == ("runs", "steps", "[]")
            if key == "uses" and (
                is_job_action or is_step_action or is_composite_step_action
            ):
                refs.append(value if isinstance(value, str) else repr(value))
            else:
                refs.extend(_workflow_action_refs(value, (*path, str(key))))
    elif isinstance(node, list):
        for value in node:
            refs.extend(_workflow_action_refs(value, (*path, "[]")))
    return refs


@pytest.mark.parametrize(
    ("workflow", "expected"),
    [
        (
            'jobs:\n  check:\n    steps:\n      - "uses": owner/action@v1\n',
            ["owner/action@v1"],
        ),
        (
            "jobs: {check: {steps: [{uses: owner/action@v1}]}}\n",
            ["owner/action@v1"],
        ),
        (
            'jobs:\n  check:\n    uses: "owner/action@' + "a" * 40 + '"\n',
            ["owner/action@" + "a" * 40],
        ),
        (
            "jobs:\n  check:\n    env: {uses: plain-value}\n    steps:\n"
            "      - run: |\n          echo 'uses: owner/action@v1'\n",
            [],
        ),
        (
            "runs:\n  using: composite\n  steps:\n    - uses: owner/action@v1\n",
            ["owner/action@v1"],
        ),
    ],
    ids=["quoted-key", "flow-mapping", "quoted-value", "run-block", "composite-step"],
)
def test_workflow_action_refs_follow_yaml_structure(
    workflow: str, expected: list[str]
) -> None:
    assert _workflow_action_refs(yaml.safe_load(workflow)) == expected


def test_workflow_actions_are_sha_pinned() -> None:
    """A tag is mutable upstream, so a re-tag would reach CI with no diff here.
    Dependabot moves the SHA value, so this pins the shape, not the value (#2713).
    """
    unpinned: list[str] = []
    workflow_paths = (
        *WORKFLOWS.glob("*.yml"),
        *WORKFLOWS.glob("*.yaml"),
        *ACTIONS_DIR.glob("*/action.yml"),
        *ACTIONS_DIR.glob("*/action.yaml"),
    )
    for path in sorted(workflow_paths):
        workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
        for ref in _workflow_action_refs(workflow):
            # An in-repo action has no upstream supply chain.
            if ref.startswith("./"):
                continue
            _, _, rev = ref.rpartition("@")
            if len(rev) != 40 or any(char not in "0123456789abcdef" for char in rev):
                unpinned.append(f"{path.name}: {ref}")

    assert not unpinned, (
        "workflow actions must be pinned to a 40-hex commit SHA, not a tag:\n  "
        + "\n  ".join(unpinned)
    )


def test_local_action_steps_follow_a_checkout_in_the_same_job() -> None:
    """A local composite action cannot check out the repo for itself."""

    parsed = yaml.safe_load(TESTS_WORKFLOW.read_text(encoding="utf-8"))
    for job_name, job in parsed["jobs"].items():
        checked_out = False
        for step in job.get("steps", ()):
            uses = step.get("uses", "")
            if uses.startswith("actions/checkout@"):
                checked_out = True
            elif uses.startswith("./"):
                assert checked_out, f"{job_name}: {uses} runs before actions/checkout"


def test_ci_pytest_gate_is_parallel_and_hardware_free(tmp_path: Path) -> None:
    """Each hardware-free test file runs once, and no paid voice-eval test runs."""

    job = yaml.safe_load(TESTS_WORKFLOW.read_text(encoding="utf-8"))["jobs"]["pytest"]
    [gate] = [step for step in job["steps"] if "test-merge" in step.get("run", "")]
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "ci-classify.py").symlink_to(ROOT / "scripts" / "ci-classify.py")
    lane = scripts / "test-merge"
    lane.write_text('#!/bin/sh\nprintf "%s\\n" "$@" >> ran.txt\n', encoding="utf-8")
    lane.chmod(0o755)

    count = len(job["strategy"]["matrix"]["shard"])
    for index in range(count):
        context = {
            "${{ strategy.job-index }}": str(index),
            "${{ strategy.job-total }}": str(count),
        }
        env = {name: context[value] for name, value in gate["env"].items()}
        _run(["bash", "-c", gate["run"]], cwd=tmp_path, env={**os.environ, **env})

    suite = (path.relative_to(ROOT) for path in (ROOT / "tests").rglob("test_*.py"))
    assert sorted((tmp_path / "ran.txt").read_text(encoding="utf-8").split()) == sorted(
        str(path) for path in suite if "voice_eval" not in path.parts
    )

    test_merge = (ROOT / "scripts" / "test-merge").read_text(encoding="utf-8")
    assert "-q --tb=short -n 4" in test_merge


def test_ci_lints_and_tests_the_whole_rust_workspace(tmp_path: Path) -> None:
    """A weaker lint, a crate that is left out or a lost exit status would keep the `rust` job green."""

    job = yaml.safe_load(TESTS_WORKFLOW.read_text(encoding="utf-8"))["jobs"]["rust"]
    [cache] = [step for step in job["steps"] if step.get("uses", "").startswith("Swatinem/rust-cache@")]
    assert cache["with"]["workspaces"] == "rust"

    log = tmp_path / "cargo.log"
    for name, body in {
        "cargo": f'echo "$*" >> "{log}"',
        "rustup": '[ "$1" != run ] || { pin="+$2"; shift 3; cargo "$pin" "$@"; }',
        "uname": "echo Linux",
        "pkg-config": "exit 0",
    }.items():
        (tmp_path / name).write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
        (tmp_path / name).chmod(0o755)
    env = {**os.environ, **job["env"], "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}"}
    for step in job["steps"]:
        if "cargo" in step.get("run", "") or "check-rust" in step.get("run", ""):
            _run(["bash", "-c", step["run"]], cwd=ROOT / step.get("working-directory", "."), env=env)

    pin = f"+{job['env']['RUST_TOOLCHAIN']}"
    assert log.read_text(encoding="utf-8").splitlines() == [
        f"{pin} fmt --all -- --check",
        f"{pin} clippy --workspace --release --locked --all-targets --all-features -- --no-deps -D warnings",
        f"{pin} test --workspace --release --locked",
        f"{pin} test -p jasper-pcm -p jasper-ring -p jasper-tts-protocol --release --locked",
    ]

    for command in ("fmt", "clippy"):
        (tmp_path / "cargo").write_text(f'#!/bin/sh\n[ "$2" != {command} ] || exit 42\n', encoding="utf-8")
        assert subprocess.run(["scripts/check-rust.sh"], cwd=ROOT, env=env).returncode == 42


def test_test_lane_scripts_are_agent_facing_and_executable() -> None:
    for relpath in (
        "scripts/test-fast",
        "scripts/test-merge",
        "scripts/check-rust.sh",
    ):
        path = ROOT / relpath
        assert path.is_file(), f"{relpath} must exist"
        assert path.stat().st_mode & 0o111, f"{relpath} must be executable"


def test_fast_lane_routes_untracked_tests_before_staging(tmp_path: Path) -> None:
    """Brand-new files must affect the fast lane before an agent stages them."""

    repo = scratch_lane_repo(tmp_path)
    (repo / "tests" / "web").mkdir()
    (repo / "tests" / "web" / "test_new_feature.py").write_text("", encoding="utf-8")

    pytest_calls = repo / "pytest-calls.jsonl"
    recorder = write_recording_pytest(repo / "recording-pytest")
    _run(["scripts/test-fast"], cwd=repo, env=lane_env(recorder, pytest_calls))

    calls = [
        json.loads(line)
        for line in pytest_calls.read_text(encoding="utf-8").splitlines()
    ]
    assert any("tests/web/test_new_feature.py" in call for call in calls), calls


def test_linux_only_c_extensions_have_platform_markers() -> None:
    """macOS contributor installs must not try to build Linux-only wheels."""

    data = _pyproject()
    dependencies = list(data["project"]["dependencies"])
    for group in data["project"]["optional-dependencies"].values():
        dependencies.extend(group)
    expected = {
        "pyalsaaudio": "pyalsaaudio>=0.11; sys_platform == 'linux'",
        "evdev": "evdev>=2.0; sys_platform == 'linux'",
    }

    for package, requirement in expected.items():
        matches = [dep for dep in dependencies if dep.startswith(f"{package}>=")]
        assert matches, package
        assert set(matches) == {requirement}


def test_documented_venv_build_commands_install_test_runtime_extras() -> None:
    """A bare `uv sync` installs only the dev tools, and uv has no
    `default-extras` setting, so every surface must spell the extra out.

    `--all-groups` is the plausible wrong answer: it syncs dependency GROUPS and
    uninstalls the `full` extra that the suite imports, after which pytest still
    resolves (#1836).
    """

    # Tokens, not the exact command, so that a reformat does not fail.
    surfaces = {
        ".github/CONTRIBUTING.md": (ROOT / ".github/CONTRIBUTING.md").read_text(encoding="utf-8"),
        "tests/conftest.py": (ROOT / "tests" / "conftest.py").read_text(encoding="utf-8"),
        "scripts/_test_lane.sh": (
            ROOT / "scripts" / "_test_lane.sh"
        ).read_text(encoding="utf-8"),
    }
    for name, text in surfaces.items():
        assert "uv sync" in text, f"{name} should document `uv sync`"
        assert "--extra full" in text, f"{name} `uv sync` must include `--extra full`"
        assert "--all-groups" not in text, (
            f"{name} must not tell anyone to run `uv sync --all-groups`; it syncs "
            "dependency groups and uninstalls the extra the suite imports"
        )

    # The conftest pip fallback must also pull the extra.
    assert "'.[full]' --group dev" in surfaces["tests/conftest.py"]
