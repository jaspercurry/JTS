# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Ratchet: no NEW hand-rolled tempfile+rename writers outside atomic_io.
"""
from __future__ import annotations

import ast
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent
_JASPER = _REPO / "jasper"

# Current offenders, frozen 2026-06-10. This is a burn-down list, not an
# endorsement — migrate entries to atomic_write_text when touching them
# (preserving each writer's published mode), EXCEPT where noted.
_ALLOWLIST = {
    # Deliberately different — KEEP. Neither site RENDERS the bytes it
    # publishes, which is all atomic_write_text can do: the outputd.env
    # candidate is filled over a whole pass (and each of those writes DOES go
    # through atomic_write_text) and published only once a validator accepts
    # it, and the asound template is filled by the shared bash renderer and
    # published only once `jasper-render-asound-conf` accepts it. The rename is
    # the publish step of a stage-validate-publish, not a hand-rolled write.
    "jasper/audio_hardware/reconcile_env_files.py",
    "jasper/audio_hardware/reconcile_render.py",
}


def _calls_tempfile_and_rename(tree: ast.AST) -> bool:
    has_tmp = has_rename = False
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else (
            func.id if isinstance(func, ast.Name) else None
        )
        if name in ("mkstemp", "NamedTemporaryFile"):
            has_tmp = True
        if isinstance(func, ast.Attribute) and func.attr in ("replace", "rename"):
            is_os_call = isinstance(func.value, ast.Name) and func.value.id == "os"
            # os.replace/os.rename are always the publish step. Any other
            # receiver's .replace()/.rename() (Path, ...) counts only in
            # the single-positional-arg, no-keywords rename shape — this
            # excludes str.replace(old, new) and dt.replace(field=...).
            takes_target_only = len(node.args) == 1 and not node.keywords
            if is_os_call or takes_target_only:
                has_rename = True
    return has_tmp and has_rename


def test_no_new_hand_rolled_atomic_writers():
    offenders = set()
    for path in sorted(_JASPER.rglob("*.py")):
        rel = path.relative_to(_REPO).as_posix()
        if rel == "jasper/platform/atomic_io.py":
            continue  # the canonical implementation itself
        if _calls_tempfile_and_rename(ast.parse(path.read_text())):
            offenders.add(rel)

    new = offenders - _ALLOWLIST
    assert not new, (
        "New hand-rolled tempfile+rename writer(s) detected:\n  "
        + "\n  ".join(sorted(new))
        + "\nUse jasper.platform.atomic_io.atomic_write_text instead (see this "
        "test's docstring for the mode-preservation note). Only add to "
        "the allowlist with a documented reason, e.g. fsync durability."
    )

    stale = _ALLOWLIST - offenders
    assert not stale, (
        "Allowlisted module(s) no longer hand-roll the pattern — remove "
        "them so the ratchet tightens:\n  " + "\n  ".join(sorted(stale))
    )
