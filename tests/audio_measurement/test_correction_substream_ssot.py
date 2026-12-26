# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Contract: one owner for the correction/commissioning fan-in lane name
(issue #1789).
"""
from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

import pytest

from jasper.audio_measurement.stimulus.playback_lane import CORRECTION_SUBSTREAM

REPO_ROOT = Path(__file__).resolve().parents[2]
JASPER_ROOT = REPO_ROOT / "jasper"

# The one file allowed to declare the literal.
OWNING_MODULE = JASPER_ROOT / "audio_measurement" / "stimulus" / "playback_lane.py"


def _literal_occurrences(path: Path) -> list[tuple[int, str]]:
    """Every place in ``path`` where a string constant is EXACTLY the lane
    literal, as (line number, source line) pairs.
    """
    source = path.read_text(encoding="utf-8")
    if CORRECTION_SUBSTREAM not in source:
        return []
    tree = ast.parse(source, filename=str(path))
    lines = source.splitlines()
    return [
        (node.lineno, lines[node.lineno - 1].strip())
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and node.value == CORRECTION_SUBSTREAM
    ]


def test_no_new_literal_declarations_outside_the_owning_module() -> None:
    offenders = [
        f"{path.relative_to(REPO_ROOT)}:{lineno}: {line}"
        for path in sorted(JASPER_ROOT.rglob("*.py"))
        if path != OWNING_MODULE
        for lineno, line in _literal_occurrences(path)
    ]
    assert not offenders, (
        "the correction/commissioning fan-in lane literal "
        f"{CORRECTION_SUBSTREAM!r} was re-declared outside its owning module "
        f"({OWNING_MODULE.relative_to(REPO_ROOT)}) — import "
        "CORRECTION_SUBSTREAM from jasper.audio_measurement.stimulus.playback_lane "
        "instead of spelling the string again:\n" + "\n".join(offenders)
    )


def test_owning_module_value_is_the_expected_lane_name() -> None:
    # Pins the value itself, so a silent edit to the SSOT is visible here
    # rather than only surfacing later as a runtime ALSA "no such pcm"
    # failure.
    assert CORRECTION_SUBSTREAM == "correction_substream"


def test_guard_detects_a_reintroduced_literal(tmp_path) -> None:
    """The guard must fail on what it exists to catch, and not on prose."""
    offender = tmp_path / "offender.py"
    offender.write_text('ALSA_DEVICE = "correction_substream"\n')
    hits = _literal_occurrences(offender)
    assert hits == [(1, 'ALSA_DEVICE = "correction_substream"')]

    clean = tmp_path / "clean.py"
    clean.write_text(
        '"""Docstring mentioning correction_substream in prose."""\n'
        "# comment about correction_substream\n"
        'DERIVED_TAG = "correction_substream_continuous_tone"\n'
        "from jasper.audio_measurement.stimulus.playback_lane import CORRECTION_SUBSTREAM\n"
        "ALSA_DEVICE = CORRECTION_SUBSTREAM\n"
    )
    assert _literal_occurrences(clean) == []


# ---------------------------------------------------------------------------
# Check 3 — the placement promise, proven under a poisoned import.
# ---------------------------------------------------------------------------

# The consumers whose numpy-freeness is the whole reason the constant lives in
# jasper.audio_measurement.stimulus.playback_lane and not beside the sweep kernel.
_LIGHT_CONSUMERS = (
    "jasper.web.sound_setup",
)

# Poisoned so a transitive re-import can't hide behind an already-installed
# copy — same technique as test_web_wizard_import_chain.py's
# test_wizard_module_imports_without_heavy_deps.
_HEAVY_MODULES = ("numpy", "scipy")


@pytest.mark.parametrize("module", _LIGHT_CONSUMERS)
def test_lane_constant_consumers_stay_numpy_free(module: str) -> None:
    poison = "".join(f"sys.modules[{name!r}] = None\n" for name in _HEAVY_MODULES)
    code = f"import sys\n{poison}import {module}\nprint('ok')\n"
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        timeout=60,
        cwd=str(REPO_ROOT),
    )
    assert result.returncode == 0, (
        f"{module} cannot be imported with {_HEAVY_MODULES} poisoned — its "
        "import chain now transitively imports numpy or scipy. This is the "
        "placement promise jasper/audio_measurement/stimulus/playback_lane.py's "
        "docstring makes: the constant lives there, not beside the sweep "
        "kernel, precisely so this socket-activated module never pays for "
        "numpy on a 1 GB Pi. Check whether "
        "jasper/audio_measurement/__init__.py grew a convenience re-export "
        "of a heavy sibling module.\n\n"
        f"{result.stderr}"
    )
    assert result.stdout.strip() == "ok"
