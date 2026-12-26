# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import shlex
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
INSTALL = ROOT / "deploy/install.sh"


@pytest.mark.parametrize(("seconds", "command", "expected"), [
    (10, "exit 0", 0), (10, "exit 7", 7), (0.05, "sleep 5", 124),
])
def test_bounded_install_command_preserves_status_and_stops_a_stall(seconds, command, expected):
    script = f"""
source "{INSTALL}"
jasper_install_log() {{ :; }}
install_run_bounded {seconds} -- bash -c {shlex.quote(command)}
"""
    result = subprocess.run(
        ["bash", "-c", script], capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == expected
