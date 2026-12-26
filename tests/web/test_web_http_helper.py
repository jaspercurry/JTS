# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Node-driven behaviour pins for the shared front-end modules."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

_NODE = shutil.which("node")
_JS_DIR = Path(__file__).resolve().parents[1] / "js"

pytestmark = pytest.mark.skipif(_NODE is None, reason="node not on PATH")


@pytest.mark.parametrize(
    ("harness", "min_passed"),
    [
        ("http_stale_session_test.mjs", 22),
        ("polling_test.mjs", 14),
        ("settings_status_test.mjs", 31),
    ],
)
def test_shared_module_harness_via_node(harness: str, min_passed: int):
    proc = subprocess.run(
        [_NODE, str(_JS_DIR / harness)],
        capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 0, (
        f"{harness} errored:\nstdout={proc.stdout}\nstderr={proc.stderr}"
    )
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert out["ok"] is True
    assert out["passed"] >= min_passed
