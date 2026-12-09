# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0


from __future__ import annotations

import ast
from pathlib import Path


# --------------------------------------------------------------------------- #
# the engine seams have one caller
# --------------------------------------------------------------------------- #


#: Modules allowed to call through ``EngineSeams``. Exactly one: the session
#: the seams belong to. A burn-down list that must never grow — an entry here
#: would be a front end doing engine work.
_ENGINE_SEAM_CALLERS = frozenset({"jasper/active_speaker/crossover_v2/session.py"})


def _seam_reach_through_sites() -> list[str]:
    """Every ``<x>.seams.<y>`` attribute access under ``jasper/``."""
    root = Path(__file__).resolve().parents[1]
    found: list[str] = []
    for path in sorted((root / "jasper").rglob("*.py")):
        relative = path.relative_to(root).as_posix()
        if relative in _ENGINE_SEAM_CALLERS:
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (SyntaxError, UnicodeDecodeError):
            continue
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Attribute)
                and isinstance(node.value, ast.Attribute)
                and node.value.attr == "seams"
            ):
                found.append(f"{relative}:{node.lineno}: .seams.{node.attr}")
    return found


def test_no_front_end_reaches_through_the_engine_seams():
    """Wave 2's enforcement pin, landing now that a front end exists.
    """
    offenders = _seam_reach_through_sites()

    assert not offenders, (
        "a front end reaches through EngineSeams — only TuningSession may. "
        "Drive the four verbs instead:\n  " + "\n  ".join(offenders)
    )


def test_the_seam_reach_through_scan_detects_the_shape_it_guards():
    """Anti-vacuity: a guard that cannot see its subject reports silence.
    """
    tree = ast.parse("session.seams.records.bank(record)\n")
    hits = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Attribute)
        and node.value.attr == "seams"
    ]

    assert [node.attr for node in hits] == ["records"]
