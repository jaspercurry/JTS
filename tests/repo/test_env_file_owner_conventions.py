# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Ratchet: every production writer of a single-writer env file names itself."""
from __future__ import annotations

import ast
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
_JASPER = _REPO / "jasper"

_OWNER_AWARE_WRITERS = {
    "write_env_file",
    "locked_update_env_file",
    "locked_transform_env_file",
}

# Every current call site already passes owner=. Add here ONLY with a
# documented reason (e.g. a second genuinely multi-writer file discovered
# later) — this is a ratchet, not a place to silence a real gap.
_ALLOWLIST: set[str] = set()


def _missing_owner_calls(tree: ast.AST) -> list[int]:
    lines = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else (
            func.id if isinstance(func, ast.Name) else None
        )
        if name not in _OWNER_AWARE_WRITERS:
            continue
        if any(kw.arg == "owner" for kw in node.keywords):
            continue
        lines.append(node.lineno)
    return lines


def test_every_owner_aware_env_writer_names_itself():
    offenders: dict[str, list[int]] = {}
    for path in sorted(_JASPER.rglob("*.py")):
        rel = path.relative_to(_REPO).as_posix()
        if rel in ("jasper/platform/env_file.py", "jasper/platform/atomic_io.py"):
            continue  # the implementations themselves, not callers
        text = path.read_text()
        if not any(name in text for name in _OWNER_AWARE_WRITERS):
            continue
        missing = _missing_owner_calls(ast.parse(text))
        if missing:
            offenders[rel] = missing

    new = {k: v for k, v in offenders.items() if k not in _ALLOWLIST}
    assert not new, (
        "Env-file writer call(s) missing owner= (AGENTS.md single-writer "
        "header invariant):\n  "
        + "\n  ".join(f"{k}:{v}" for k, v in sorted(new.items()))
    )

    stale = _ALLOWLIST - offenders.keys()
    assert not stale, (
        "Allowlisted module(s) now pass owner= everywhere — remove them so "
        "the ratchet tightens:\n  " + "\n  ".join(sorted(stale))
    )
