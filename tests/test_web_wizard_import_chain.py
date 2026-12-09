# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Wizard import-chain contract: every setup page imports light.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parent.parent

# Modules whose import must fail inside a wizard module's import chain.
# Extend deliberately — each addition is a contract for every wizard.
_POISONED_MODULES = ("httpx", "onnxruntime")

_WIZARD_MODULES = sorted(
    f"jasper.web.{p.stem}"
    for p in (_REPO / "jasper" / "web").glob("*_setup.py")
)


def test_wizard_glob_found_modules():
    """If the glob silently breaks, every case below vacuously passes."""
    assert len(_WIZARD_MODULES) >= 15, _WIZARD_MODULES


@pytest.mark.parametrize("module", _WIZARD_MODULES)
def test_wizard_module_imports_without_heavy_deps(module: str):
    poison = "".join(
        f"sys.modules[{name!r}] = None\n" for name in _POISONED_MODULES
    )
    code = (
        "import sys\n"
        f"{poison}"
        f"import {module}\n"
        "print('ok')\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        timeout=60,
        cwd=str(_REPO),
    )
    assert result.returncode == 0, (
        f"{module} cannot be imported with {_POISONED_MODULES} poisoned.\n"
        "A wizard module (or something it imports at top level) grew a "
        "top-level import of a heavy dep. Make it lazy at the I/O point — "
        "see the documented convention in "
        "jasper/transit/providers/nyc_bus.py.\n\n"
        f"{result.stderr}"
    )
    assert result.stdout.strip() == "ok"
