# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import ast
import functools
import importlib.util
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
ACTIVE_SPEAKER_SOURCES = sorted((REPO_ROOT / "jasper/active_speaker").rglob("*.py"))


def _module_path(dotted: str) -> Path | None:
    base = REPO_ROOT / Path(*dotted.split("."))
    if (base / "__init__.py").exists():
        return base / "__init__.py"
    leaf = base.with_suffix(".py")
    return leaf if leaf.exists() else None


def _dotted(path: Path) -> str:
    parts = path.relative_to(REPO_ROOT).with_suffix("").parts
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


@functools.cache
def _bound_names(path: Path) -> set[str] | None:
    """Every name ``path``'s module scope binds; ``None`` if it cannot be read."""

    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if node.name == "__getattr__":
                return None
            names.add(node.name)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                if alias.name == "*":
                    return None
                names.add(alias.asname or alias.name.split(".")[0])
        elif isinstance(node, ast.Assign):
            names.update(n.id for t in node.targets for n in ast.walk(t) if isinstance(n, ast.Name))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
    return names


@pytest.mark.parametrize("path", ACTIVE_SPEAKER_SOURCES, ids=_dotted)
def test_every_jasper_import_resolves(path):
    """A def moved between modules leaves imports naming its old home."""

    package = _dotted(path)
    if path.name != "__init__.py":
        package = package.rpartition(".")[0]
    unresolved = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            unresolved.extend(
                f"line {node.lineno}: {alias.name}"
                for alias in node.names
                if alias.name.split(".")[0] == "jasper"
                and _module_path(alias.name) is None
            )
            continue
        if not isinstance(node, ast.ImportFrom):
            continue
        dotted = node.module or ""
        if node.level:
            dotted = importlib.util.resolve_name("." * node.level + dotted, package)
        if dotted.split(".")[0] != "jasper":
            continue
        target = _module_path(dotted)
        if target is None:
            unresolved.append(f"line {node.lineno}: {dotted}")
            continue
        bound = _bound_names(target)
        if bound is None:
            continue
        unresolved.extend(
            f"line {node.lineno}: {dotted}.{alias.name}"
            for alias in node.names
            if alias.name not in bound and _module_path(f"{dotted}.{alias.name}") is None
        )
    assert not unresolved, "; ".join(unresolved)
