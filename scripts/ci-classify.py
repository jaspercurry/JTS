#!/usr/bin/env python3

# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Choose the fail-closed GitHub Actions lane for a JTS change, and the tests a run needs.

The one narrow lane is ``docs``; every other diff runs the complete CI farm.
The narrow lane needs a *subject* file present, so a companion-test-only diff
cannot select it on its own.

The tests: one shard of the suite for CI, or the tests of the changed files for
``scripts/test-fast``.
"""

from __future__ import annotations

import argparse
import functools
import html
import os
import re
import subprocess
import sys
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]

# The tests of deploy/index.html.
LANDING_TEST_FILES = (
    "tests/web/test_landing_page_html.py",
    "tests/web/test_web_design_system.py",
    "tests/web/test_web_landing.py",
)
LANDING_PYTEST_TARGETS = (
    *LANDING_TEST_FILES,
    "tests/install/test_install_helpers.py"
    "::test_landing_page_app_css_version_uses_resolved_build_sha",
)
# Slow files, as many as CI has shards: each shard takes one of them.
SLOW_TEST_FILES = (
    "tests/active_speaker/rear/test_round_views_rear.py",
    "tests/audio_measurement/test_audio_measurement_anchor_resolution.py",
    "tests/audio_measurement/test_audio_measurement_program_analysis.py",
    "tests/cli/test_laptop_onboarding_scripts.py",
)
RUST_PATHS = frozenset((
    "deploy/install.sh",
    "deploy/systemd/jasper-fanin.service",
    "deploy/systemd/jasper-outputd.service",
    ".github/workflows/tests.yml",
    "scripts/check-rust.sh",
))

ROUTING_POLICY_PYTEST_TARGETS = ("tests/repo/test_ci_classifier.py",)

DOCS_PROSE_FILES = frozenset((
    ".github/PULL_REQUEST_TEMPLATE.md",
    "AGENTS.md",
    "CLAUDE.md",
    ".github/CODE_OF_CONDUCT.md",
    ".github/CONTRIBUTING.md",
    "LICENSE-third-party.md",
    "PLAN.md",
    "README.md",
    "SECURITY.md",
))
# Bundle members whose document read tests/repo/test_ci_classifier.py's AST
# discovery structurally cannot see: a generic `rglob("*")` sweep, or a read
# in a child process.  The value is the reason, held as data so the guard can
# assert this set is exactly ``DOCS_TEST_FILES - discovered`` in BOTH
# directions -- an undiscoverable entry cannot arrive with no reason, and a
# note cannot outlive the entry becoming discoverable.
DOCS_HAND_REGISTERED_READERS = {
    "tests/repo/test_launch_blocker_docs_exist.py": (
        "stats each document for existence and size; reads no text"
    ),
}
# Registered tests that read documentation.  Keep sorted.  Over-registering is
# safe (a few seconds of bundle runtime); under-registering would let a prose
# edit merge green past a contract it breaks.
DOCS_TEST_FILES = (
    "tests/cli/test_tune_docs.py",
    "tests/install/test_restart_classes.py",
    "tests/repo/test_build_and_ci_contracts.py",
    "tests/repo/test_ci_classifier.py",
    "tests/repo/test_docs_linkcheck.py",
    "tests/repo/test_launch_blocker_docs_exist.py",
    "tests/voice/test_voice_eval_registry.py",
)
# The bundle RUNS the routing-policy test, so every docs PR re-validates its
# own registration guard.  Admitting it as a COMPANION as well would let a
# docs PR weaken the guard with only the weakened guard running.
DOCS_POLICY_TEST_FILES = frozenset(ROUTING_POLICY_PYTEST_TARGETS)
DOCS_COMPANION_TEST_FILES = frozenset(DOCS_TEST_FILES) - DOCS_POLICY_TEST_FILES

# Scanners of the whole repository. No file owns one, so no changed file selects one.
# test_lazy_imports is one too, but slow: only the merge lane runs it.
ALWAYS_ON_TEST_FILES = (
    "tests/install/test_deploy_wiring_guards.py",
    "tests/platform/test_shell_env_source_convention.py",
    "tests/repo/test_dependency_groups.py",
    "tests/repo/test_lint_contracts.py",
    "tests/repo/test_log_event_conventions.py",
    "tests/repo/test_runtime_import_closure.py",
    "tests/repo/test_shell_awk_environ_convention.py",
)
# Changed paths, and the tests that no import and no name leads to. The first row that fits
# counts. ``*`` also spans ``/``.
GUARDED_PATHS = (
    # The Python and the bash redactor share one case table. The rest run redact_secrets on the
    # surfaces of non-negotiable 3, or pin its key vocabulary.
    (
        (
            "jasper/platform/secret_redaction.py",
            "scripts/_diagnostic_redaction.sh",
            "scripts/fetch-pi-logs.sh",
            "scripts/pi-bundle.sh",
            "scripts/pi-run-diagnostic.sh",
            "scripts/tail-pi-logs.sh",
        ),
        (
            "tests/cli/test_diagnostic_redaction_scripts.py",
            "tests/cli/test_doctor_core.py",
            "tests/cli/test_doctor_env.py",
            "tests/net/test_wifi.py",
            "tests/platform/test_flight_recorder.py",
            "tests/platform/test_logging_setup.py",
            "tests/platform/test_secret_redaction.py",
            "tests/voice/test_failure_detail.py",
            "tests/web/test_voice_setup.py",
            "tests/web/test_web_transit_setup.py",
            "tests/web/test_web_wifi_setup.py",
        ),
    ),
    # It loads the vendored script by its path.
    (("jasper/turntable/*",), ("tests/active_speaker/run/test_arm_walk.py",)),
    # Their tests reach them only through the WakeLoop and through the control server.
    (
        ("jasper/voice/wake_telemetry.py",),
        ("tests/voice/test_voice_daemon_wake_funnel_telemetry.py",),
    ),
    (
        ("jasper/control/handlers/measurement.py",),
        ("tests/measurement_window/test_measurement_hold.py",),
    ),
    (
        (
            ".github/CONTRIBUTING.md",
            ".github/workflows/tests.yml",
            "AGENTS.md",
            "pyproject.toml",
            "scripts/_test_lane.sh",
            "scripts/check-rust.sh",
            "scripts/ci-classify.py",
            "scripts/test-*",
            "uv.lock",
        ),
        (
            "tests/repo/test_check_rust_script.py",
            "tests/repo/test_dependency_groups.py",
            "tests/repo/test_test_lane_tool_resolution.py",
        ),
    ),
    (
        ("deploy/assets/*/js/*.js", "tests/js/*.mjs"),
        ("tests/web/test_dialog_helper.py", "tests/web/test_local_web_host_js.py"),
    ),
    (("deploy/index.html", "deploy/assets/*"), LANDING_PYTEST_TARGETS),
    (("deploy/systemd/jasper-wifi-guardian*",), ("tests/net/test_wifi_guardian_script.py",)),
    # The static guards of the Rust sources: not every machine can run cargo.
    (
        ("rust/*",),
        (
            "tests/fanin/test_outputd_wiring.py",
            "tests/fanin/test_route_health_counter_contract.py",
            "tests/repo/test_rust_runtime_panic_freedom.py",
        ),
    ),
)
# A test runs these by path, so its text holds the file name.
NAMED_PATHS = (".env.example", "deploy/*.sh", "deploy/bin/*", "scripts/*")


def is_docs_subject(path: str) -> bool:
    if path in DOCS_PROSE_FILES:
        return True
    return path.startswith("docs/") and path.endswith(".md")


def is_docs_lane_path(path: str) -> bool:
    return is_docs_subject(path) or path in DOCS_COMPANION_TEST_FILES


TARGET_REGISTRIES = {
    "docs-pytest-targets": (
        DOCS_TEST_FILES,
        "registered documentation-contract pytest targets",
    ),
    "routing-policy-pytest-targets": (
        ROUTING_POLICY_PYTEST_TARGETS,
        "CI-routing policy pytest targets",
    ),
}


_FROM_IMPORT = re.compile(
    r"^[ \t]*from[ \t]+(\S+)[ \t]+import[ \t]+(\([^)]*|[^\n]*)", re.MULTILINE
)


@functools.cache
def _suite() -> dict[str, str]:
    """The text of each test file and each helper of the hardware-free suite, in path order.

    A line ``a.b`` stands after the text for each ``from a import b``.
    """

    suite = {}
    for path in sorted((ROOT / "tests").rglob("*.py")):
        relative = path.relative_to(ROOT)
        if "voice_eval" not in relative.parts:
            text = path.read_text(encoding="utf-8")
            names = [
                f"{module}.{name}"
                for module, imported in _FROM_IMPORT.findall(text)
                for name in re.findall(r"\w+", imported)
            ]
            suite[relative.as_posix()] = "\n".join((text, *names))
    return suite


def _is_test(path: str) -> bool:
    return path.rpartition("/")[2].startswith("test_")


def _module(path: str) -> str:
    return path[: -len(".py")].replace("/", ".")


def _holders(needle: str) -> set[str]:
    """The files of the suite that hold ``needle``, and not only as the start of a longer word."""

    holds = re.compile(re.escape(needle) + r"(?!\w)").search
    return {path for path, text in _suite().items() if holds(text)}


def _holders_or_borrowers(needle: str) -> set[str]:
    """Also the files that import a helper that holds ``needle``."""

    holders = _holders(needle)
    helpers = [path for path in holders if not _is_test(path)]
    return holders.union(*(_holders(_module(helper)) for helper in helpers))


def _tests_of_module(path: str) -> set[str]:
    """The tests that import a product module, and the tests of its folder that have its name.

    A module without such a test gets every test of its folder. That is the deepest folder of
    ``tests/`` on the path of the module. Two groups come on top: ``test_<module>.py`` of any
    folder, and the tests of its folder that import a helper that imports it.
    """

    folder, stem = "tests/" + path[len("jasper/") : -len(".py")], Path(path).stem
    siblings: set[str] = set()
    while not siblings and "/" in folder:
        siblings = {test for test in filter(_is_test, _suite()) if test.startswith(f"{folder}/")}
        folder = folder.rpartition("/")[0]
    own = set(filter(_is_test, _holders(_module(path))))
    own |= {test for test in siblings if stem in test.rpartition("/")[2]}
    namesakes = {test for test in _suite() if test.endswith(f"/test_{stem}.py")}
    return (own or siblings) | namesakes | siblings & _holders_or_borrowers(_module(path))


def _tests_of(path: str) -> set[str]:
    found: set[str] = set()
    for patterns, targets in GUARDED_PATHS:
        if any(fnmatchcase(path, pattern) for pattern in patterns):
            found.update(targets)
            break
    if fnmatchcase(path, "jasper/*.py"):
        found |= _tests_of_module(path)
    elif fnmatchcase(path, "tests/*.py"):
        found |= _holders_or_borrowers(_module(path)) | ({path} & _suite().keys())
    elif any(fnmatchcase(path, pattern) for pattern in NAMED_PATHS):
        name = path.rpartition("/")[2]
        if name.endswith(".py"):
            name = name[: -len(".py")]
        elif "." not in name and "-" not in name:
            # A bare word such as ``use`` is in most test files.
            name = f'"{name}"'
        found |= _holders_or_borrowers(name)
        if path.startswith("deploy/lib/install/"):
            # install.sh sources these files, and most of their tests name install.sh.
            found |= _holders_or_borrowers("install.sh")
    return set(filter(_is_test, found))


def changed_pytest_targets(paths: Iterable[str]) -> tuple[str, ...]:
    """The tests of the changed ``paths`` and the guards that every run needs."""

    targets = set(ALWAYS_ON_TEST_FILES)
    for path in sorted(set(filter(None, paths))):
        found = _tests_of(path)
        if not found:
            print(f"==> no test found for {path}", file=sys.stderr)
        targets |= found
    return tuple(sorted(targets))


def pytest_shard(index: int, count: int) -> tuple[str, ...]:
    """Every ``count``-th file of the hardware-free suite, from ``index``: the slow files first."""

    tests = sorted(filter(_is_test, _suite()), key=lambda path: path not in SLOW_TEST_FILES)
    return tuple(tests[index::count])


def _print_pytest_targets(targets: Sequence[str]) -> int:
    # Pytest collects a file named on its command line even inside
    # `norecursedirs`, the setting that keeps the paid suite out.
    if not targets or any("voice_eval" in Path(item).parts for item in targets):
        print("pytest targets are empty or name a paid test", file=sys.stderr)
        return 1
    print("\n".join(targets))
    return 0


class ChangedFileError(RuntimeError):
    """The PR changed-file comparison could not be trusted."""


@dataclass(frozen=True)
class Change:
    status: str
    paths: tuple[str, ...]

    def __post_init__(self) -> None:
        if not self.status or not self.paths:
            raise ValueError("a change needs a status and at least one path")


@dataclass(frozen=True)
class Decision:
    lane: str
    reason: str
    changes: tuple[Change, ...] = ()
    rust: bool = True


Runner = Callable[..., subprocess.CompletedProcess[bytes]]


def parse_name_status_z(payload: bytes) -> tuple[Change, ...]:
    """Parse ``git diff --name-status -z`` without losing rename sources."""

    fields = payload.split(b"\0")
    if fields and fields[-1] == b"":
        fields.pop()

    changes: list[Change] = []
    cursor = 0
    try:
        while cursor < len(fields):
            status = fields[cursor].decode("utf-8")
            cursor += 1
            # Empty passes isascii()/isprintable(), so reject it here rather
            # than letting Change raise a ValueError past this contract.
            if not status or not status.isascii() or not status.isprintable():
                raise ChangedFileError("unsafe or invalid change status")
            path_count = 2 if status.startswith(("R", "C")) else 1
            raw_paths = fields[cursor : cursor + path_count]
            if len(raw_paths) != path_count:
                raise ChangedFileError(f"incomplete name-status record for {status!r}")
            cursor += path_count
            paths = tuple(path.decode("utf-8") for path in raw_paths)
            # `isprintable()` also excludes the newline that would otherwise
            # let a path forge extra GITHUB_OUTPUT keys or summary lines.
            if any(
                not path or path.startswith("/") or not path.isprintable()
                for path in paths
            ):
                raise ChangedFileError(f"unsafe or invalid path for {status!r}")
            changes.append(Change(status=status, paths=paths))
    except UnicodeDecodeError as exc:
        raise ChangedFileError("changed paths are not valid UTF-8") from exc
    return tuple(changes)


def changed_files_from_git(
    base: str,
    head: str,
    *,
    runner: Runner = subprocess.run,
) -> tuple[Change, ...]:
    """Read a PR's complete merge-base diff or raise ``ChangedFileError``."""

    if not base or not head:
        raise ChangedFileError("pull-request base/head SHA is missing")
    try:
        result = runner(
            ["git", "diff", "--name-status", "-z", "--find-renames",
             f"{base}...{head}", "--"],
            cwd=ROOT,
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        return parse_name_status_z(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        # First line only: the reason becomes a single GITHUB_OUTPUT value.
        detail = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
        raise ChangedFileError(detail) from exc


def classify(event_name: str, changes: Sequence[Change]) -> Decision:
    """Apply the deterministic allowlist; every ambiguity selects ``full``."""

    frozen = tuple(changes)
    if event_name != "pull_request":
        return Decision(
            "full", f"{event_name or 'unknown'} event runs the complete CI farm", frozen
        )
    paths = frozenset(path for change in frozen for path in change.paths)
    rust = any(
        path.startswith(("rust/", "c/jts-ring-ioplug/")) or path in RUST_PATHS
        for path in paths
    )
    if not frozen:
        return Decision("full", "empty pull-request diff", frozen, rust)
    for change in frozen:
        if change.status in {"A", "M"}:
            continue
        # See #4036.
        if (change.status.startswith("R") or change.status == "D") and all(
            is_docs_lane_path(path) for path in change.paths
        ):
            continue
        return Decision(
            "full",
            f"change status {change.status!r} is not safe for a narrow lane",
            frozen,
            rust,
        )

    subjects = [path for path in paths if is_docs_subject(path)]
    if not subjects:
        return Decision("full", "no docs subject in the pull-request diff", frozen, rust)
    disallowed = sorted(path for path in paths if not is_docs_lane_path(path))
    if disallowed:
        return Decision(
            "full",
            "path outside the docs allowlist: " + ", ".join(disallowed),
            frozen,
            rust,
        )
    return Decision(
        "docs",
        f"{len(subjects)} docs subject(s) plus "
        f"{len(paths) - len(subjects)} registered companion path(s)",
        frozen,
        rust,
    )


def decision_from_git(
    event_name: str,
    base: str,
    head: str,
    *,
    runner: Runner = subprocess.run,
) -> Decision:
    """Choose a lane, converting comparison failures into a full decision."""

    if event_name != "pull_request":
        return classify(event_name, ())
    try:
        changes = changed_files_from_git(base, head, runner=runner)
    except ChangedFileError as exc:
        return Decision("full", f"changed-file comparison failed closed: {exc}")
    return classify(event_name, changes)


def render_summary(decision: Decision) -> str:
    """Render the visible Actions summary without trusting path markup."""

    lines = [
        "## CI lane",
        "",
        f"- Lane: **{html.escape(decision.lane)}**",
        f"- Reason: <code>{html.escape(decision.reason)}</code>",
        "- Changed paths:",
    ]
    if not decision.changes:
        lines.append("  - _(unavailable or not needed for this event)_")
    for change in decision.changes:
        rendered = " → ".join(
            f"<code>{html.escape(path)}</code>" for path in change.paths
        )
        lines.append(f"  - <code>{html.escape(change.status)}</code> {rendered}")
    return "\n".join(lines) + "\n"


def _write_github_files(decision: Decision) -> None:
    output_path = os.environ.get("GITHUB_OUTPUT")
    if output_path:
        with open(output_path, "a", encoding="utf-8") as output:
            output.write(f"lane={decision.lane}\n")
            output.write(f"reason={decision.reason}\n")
            output.write(f"rust={str(decision.rust).lower()}\n")

    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as summary:
            summary.write(render_summary(decision))


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--event", default=os.environ.get("GITHUB_EVENT_NAME", ""))
    parser.add_argument("--base", default=os.environ.get("GITHUB_BASE_SHA", ""))
    parser.add_argument("--head", default=os.environ.get("GITHUB_HEAD_SHA", ""))
    for flag, (_, label) in TARGET_REGISTRIES.items():
        parser.add_argument(
            f"--{flag}", action="store_true", help=f"print the {label} and exit"
        )
    parser.add_argument(
        "--changed-pytest-targets",
        action="store_true",
        help="read changed paths from stdin, print the pytest targets they need and exit",
    )
    parser.add_argument(
        "--pytest-shard",
        nargs=2,
        type=int,
        metavar=("INDEX", "COUNT"),
        help="print one zero-based shard of the hardware-free test files and exit",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    for flag, (targets, _) in TARGET_REGISTRIES.items():
        if getattr(args, flag.replace("-", "_")):
            return _print_pytest_targets(targets)
    if args.changed_pytest_targets:
        return _print_pytest_targets(changed_pytest_targets(sys.stdin.read().splitlines()))
    if args.pytest_shard:
        return _print_pytest_targets(pytest_shard(*args.pytest_shard))

    decision = decision_from_git(args.event, args.base, args.head)
    print(f"lane={decision.lane}")
    print(f"reason={decision.reason}")
    print(f"rust={str(decision.rust).lower()}")
    for change in decision.changes:
        print(f"change={change.status} {' -> '.join(change.paths)}")
    _write_github_files(decision)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
