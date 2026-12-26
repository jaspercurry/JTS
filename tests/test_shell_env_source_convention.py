# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import re
from pathlib import Path, PurePosixPath

import pytest

from jasper.platform.env_load import ENV_FILES

from ._shell_corpus import shell_files

ROOT = Path(__file__).resolve().parents[1]
SCAN_DIRS = ("deploy", "scripts")

# `/var/lib/jasper` is a prefix, so it covers `-secrets` and `-intsecrets` too.
JASPER_ENV_ROOTS = ("/etc/jasper", "/var/lib/jasper")

# Basenames catch the same files when the directory is a variable that the script never
# assigns, as in deploy/lib/install/*. ENV_FILES is the union of every unit's persistent
# EnvironmentFile=; the two that are added here are in no unit's EnvironmentFile=.
JASPER_ENV_BASENAMES = tuple(
    sorted(
        {PurePosixPath(path).name for path in ENV_FILES}
        | {"wifi_guardian.env", "grouping-airplay.env"}
    )
)

# Empty by design: a site that sources an env file is a bug.
# REMOVAL CONDITION: delete this guard when no bash reader of a JTS env file is left in
# deploy/ and scripts/.
ALLOWLIST: frozenset[str] = frozenset()

# Out of scope: `eval "$(cat FILE)"`, `export $(grep … | xargs)`, `source /dev/stdin <<EOF`,
# array-element loops, a `source` whose path is on the line after a `\`, and a `set -a` in the
# caller of a helper that sources.

# `source X` / `. X` at the start of a command: at line start, after a separator, after
# `then`/`else`/`do`, or in a `$(` substitution.
_SOURCE = re.compile(
    r"(?:^|[;&|(){}]|\bthen\b|\belse\b|\bdo\b)[ \t]*"
    r"(?:(?:builtin|command|eval)[ \t]+)?"
    r"(?:source|\.)[ \t]+"
    r"(?P<arg>[^;&|\n]+)"
)
_ASSIGN = re.compile(
    r"^[ \t]*(?:local[ \t]+|export[ \t]+|declare[ \t]+(?:-\w+[ \t]+)?)?"
    r"(?P<name>[A-Za-z_][A-Za-z0-9_]*)=(?P<rhs>.*)$"
)
# `for VAR in PATHS; do . "$VAR"; done` binds VAR to the list.
_FOR_IN = re.compile(
    r"^[ \t]*for[ \t]+(?P<name>[A-Za-z_][A-Za-z0-9_]*)[ \t]+in[ \t]+"
    r"(?P<rhs>[^;\n]+)"
)
_VAR = re.compile(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)")
_POSITIONAL = re.compile(r"\$\{?(?:[1-9][0-9]*|@|\*)\b|\$\{?[1-9][0-9]*\}")
# Not anchored: in `f(){ set -a; . "$1"; set +a; }` the toggle and the source share a line.
_SET_PREFIX = r"(?:^|[;&|(){}]|\bthen\b|\belse\b|\bdo\b)[ \t]*set[ \t]+"
_ALLEXPORT_ON = re.compile(_SET_PREFIX + r"(?:-a\b|-o[ \t]+allexport\b)")
_ALLEXPORT_OFF = re.compile(_SET_PREFIX + r"(?:\+a\b|\+o[ \t]+allexport\b)")

_MAX_RESOLVE_PASSES = 6


def _assignments(text: str) -> dict[str, list[str]]:
    """Every right-hand side is kept: any one of them can be the real target."""
    found: dict[str, list[str]] = {}
    for line in text.splitlines():
        if line.lstrip().startswith("#"):
            continue
        match = _ASSIGN.match(line) or _FOR_IN.match(line)
        if match:
            found.setdefault(match.group("name"), []).append(match.group("rhs"))
    return found


def _resolve(arg: str, assignments: dict[str, list[str]]) -> str:
    resolved = arg
    # Splice each name once: `PATH="$PATH:/x"` would grow its own reference on every pass.
    expanded: set[str] = set()
    for _ in range(_MAX_RESOLVE_PASSES):
        names = {
            name
            for name in _VAR.findall(resolved)
            if name in assignments and name not in expanded
        }
        if not names:
            break
        expanded |= names
        for name in names:
            spliced = " ".join(assignments[name])
            resolved = re.sub(
                r"\$\{" + name + r"(?:[:#%/^,-][^}]*)?\}|\$" + name + r"\b",
                lambda _match, value=spliced: value,
                resolved,
            )
    return resolved


def _violations_in(text: str) -> list[tuple[int, str, str]]:
    out: list[tuple[int, str, str]] = []
    assignments = _assignments(text)
    allexport = False
    for lineno, line in enumerate(text.splitlines(), start=1):
        # The last toggle on a line carries to the lines after it.
        ons = [m.start() for m in _ALLEXPORT_ON.finditer(line)]
        offs = [m.start() for m in _ALLEXPORT_OFF.finditer(line)]
        line_allexport = allexport or bool(ons)
        if ons or offs:
            allexport = max(ons, default=-1) > max(offs, default=-1)
        if line.lstrip().startswith("#"):
            continue
        for match in _SOURCE.finditer(line):
            arg = match.group("arg").strip()
            resolved = _resolve(arg, assignments)
            named = next(
                (r for r in JASPER_ENV_ROOTS if r in resolved),
                None,
            ) or next(
                (b for b in JASPER_ENV_BASENAMES if b in resolved), None
            )
            if named:
                out.append((lineno, line.strip(), f"sources a JTS env file ({named})"))
            elif line_allexport and _POSITIONAL.search(resolved):
                out.append(
                    (
                        lineno,
                        line.strip(),
                        "sources a caller-supplied path under `set -a` "
                        "(a generic env-file loader)",
                    )
                )
    return out


def test_scanner_sees_the_shell_corpus():
    """With too few files found, the guard below would pass on nothing."""
    files = shell_files(*SCAN_DIRS)
    assert len(files) >= 40, [str(p) for p in files]
    assert any(p.name == "install.sh" for p in files)
    assert any(p.name == "jasper-aec-reconcile" for p in files)
    assert any(p.name == "jasper-apply-airplay-mode" for p in files)


@pytest.mark.parametrize(
    "bad",
    [
        'JASPER_ENV_FILE="${JASPER_ENV_FILE:-/etc/jasper/jasper.env}"\n'
        'source "$JASPER_ENV_FILE"\n',
        'ENV_FILE="${JASPER_GROUPING_AIRPLAY_ENV_FILE:-/var/lib/jasper/grouping-airplay.env}"\n'
        '. "$ENV_FILE" 2>/dev/null || true\n',
        '. /var/lib/jasper-secrets/voice_keys.env\n',
        'if [ -r /etc/jasper/jasper.env ]; then . /etc/jasper/jasper.env; fi\n',
        'name="$(. /etc/jasper/jasper.env; printf %s "$X")"\n',
        # The generic loader: it exports a path that the caller gives.
        'load_env_file() {\n    local file="$1"\n    set -a\n'
        '    source "$file"\n    set +a\n}\n',
        'load_env_file() { set -a; . "$1"; set +a; }\n',
        # The directory is never assigned here, so only the basename shows.
        '. "${ENV_DIR}/jasper.env"\n',
        'source "${STATE_DIR}/speaker_name.env"\n',
        'for f in /var/lib/jasper/*.env; do . "$f"; done\n',
        'builtin source "/etc/jasper/jasper.env"\n',
        'command . /etc/jasper/jasper.env\n',
        'eval . /etc/jasper/jasper.env\n',
        'if [ -n "$1" ]; then set -a; . "$1"; set +a; fi\n',
        'for f in "$1"; do set -a; . "$f"; set +a; done\n',
    ],
)
def test_classifier_catches_known_bad_shapes(bad):
    assert _violations_in(bad), bad


@pytest.mark.parametrize(
    "good",
    [
        # A shell library is code, not an env file.
        'ENV_FILE_LIB="/usr/local/lib/jasper/jasper-env-file.sh"\n'
        'source "$ENV_FILE_LIB"\n',
        'source "${REPO_DIR}/deploy/lib/install/state-and-secrets.sh"\n',
        '. "$(dirname "$0")/lib/jasper-sed-inplace.sh"\n',
        # Laptop-side state, outside the JTS env trees.
        'REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"\n'
        'set -a\n. "${REPO_ROOT}/.env.local"\nset +a\n',
        # Nothing is exported.
        'read_lib() {\n    local file="$1"\n    source "$file"\n}\n',
        # Prose about the pattern.
        '# Never `source /etc/jasper/jasper.env` — read it instead.\n',
        'jasper_env_file_get /etc/jasper/jasper.env JASPER_MIC_DEVICE\n'
        'jasper_env_file_export /var/lib/jasper/aec_mode.env\n',
        'ENV_FILE_LIB="/usr/local/lib/jasper/jasper-env-file.sh"\n'
        'command source "$ENV_FILE_LIB"\n',
        'REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"\n'
        'if [ -f "${REPO_ROOT}/.env.local" ]; then set -a; '
        '. "${REPO_ROOT}/.env.local"; set +a; fi\n',
    ],
)
def test_classifier_allows_benign_shapes(good):
    assert not _violations_in(good), good


def test_no_bash_script_sources_a_jasper_env_file():
    failures = []
    for path in shell_files(*SCAN_DIRS):
        rel = str(path.relative_to(ROOT))
        if rel in ALLOWLIST:
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        for lineno, line, reason in _violations_in(text):
            failures.append(f"{rel}:{lineno}: {reason}\n    {line}")
    assert not failures, (
        "JTS env files carry operator text and must never be shell-sourced "
        "(a `$(…)`, space or `#` in a value executes, splits or truncates); "
        "use jasper_env_file_get / jasper_env_file_export from "
        "deploy/lib/jasper-env-file.sh:\n" + "\n".join(failures)
    )
