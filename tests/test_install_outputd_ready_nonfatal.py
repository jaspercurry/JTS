# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Regression: a transient jasper-outputd readiness miss must not abort the
whole install.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys

import pytest

from tests.install_surface import INSTALL_LIB_DIR, REPO, installer_text
from tests.status_socket_fixtures import JsonStatusSocket


def _call_site_indices(lines: list[str]) -> list[int]:
    """Line indexes that INVOKE require_outputd_ready (i.e. not its
    `require_outputd_ready() {` definition, and not a comment)."""
    hits = [
        i
        for i, line in enumerate(lines)
        if "require_outputd_ready" in line
        and "require_outputd_ready()" not in line
        and not line.lstrip().startswith("#")
    ]
    assert len(hits) == 1, (
        f"expected one shared require_outputd_ready call site, found {len(hits)} "
        f"(at line numbers {[h + 1 for h in hits]})"
    )
    return hits


def _logical_line(lines: list[str], idx: int) -> str:
    """Reconstruct one logical shell line starting at `idx`, joining physical
    lines linked by a trailing backslash."""
    parts = [lines[idx]]
    while parts[-1].rstrip().endswith("\\") and idx + 1 < len(lines):
        idx += 1
        parts.append(lines[idx])
    return " ".join(p.rstrip().rstrip("\\") for p in parts)


def test_require_outputd_ready_call_is_non_fatal_and_loud():
    """Profile-owned calls must be non-fatal — guarded so `set -euo pipefail`
    cannot abort the install on a transient probe miss — AND still WARN loudly
    about outputd (the project's 'no silent failure' bar; non-fatal is not
    silent)."""
    lines = installer_text().splitlines()
    for idx in _call_site_indices(lines):
        call_line = lines[idx]
        stripped = call_line.strip()
        # `set -e` is suppressed only when the command is on the LHS of `||` or is
        # the condition of an if/while/until. `&&` does NOT count — a failed LHS
        # still propagates its non-zero status and aborts under set -e.
        logical = _logical_line(lines, idx)
        non_fatal = "||" in logical or stripped.startswith(
            ("if ", "if!", "while ", "until ", "elif ")
        )
        assert non_fatal, (
            "require_outputd_ready must be non-fatal — guard it with `|| <warn>` or "
            "wrap it in an `if`. A bare call aborts the install on a transient "
            f"failure under set -e. Got: {call_line!r}"
        )
        # The WARN may sit a couple of lines down (a `then` block or after a
        # `\`-continuation); a small window keeps the 'no silent failure' check
        # idiom-independent without matching an unrelated distant WARN.
        low = " ".join(lines[idx : idx + 3]).lower()
        assert "warn" in low and "outputd" in low, (
            "the require_outputd_ready failure path must loudly WARN and name "
            f"outputd so the operator can act. Got: {lines[idx : idx + 3]!r}"
        )


def test_require_outputd_ready_is_owned_by_the_shared_core_graph_tail():
    """The one core-graph tail owns outputd runtime startup."""
    text = installer_text()
    tail = re.search(
        r"^_start_core_graph_units\(\)\s*\{\n(.*?)\n\}",
        text,
        re.S | re.M,
    )
    assert tail, "could not locate _start_core_graph_units()"
    assert tail.group(1).count("require_outputd_ready") == 1
    assert tail.group(1).index("require_outputd_ready") < tail.group(1).index(
        "reconcile_sound_dsp_state"
    )


@pytest.mark.parametrize(
    ("backend", "pcm", "ready"),
    [("alsa", "outputd_dac", True), ("null", "outputd_dac", False), ("alsa", "null", False)],
)
def test_the_probe_reads_the_dac_edge_and_makes_no_content_lane_claim(
    tmp_path, backend, pcm, ready
):
    daemon = tmp_path / "jasper-outputd"
    daemon.write_text("#!/bin/sh\n", encoding="utf-8")
    daemon.chmod(0o755)
    # The content lane belongs to the doctor (#2285).
    reply = {"backend": backend, "dac": {"pcm": pcm}, "content": {"pcm": "unattached"}}
    with JsonStatusSocket(reply) as socket_path:
        python = tmp_path / "python"
        python.write_text(
            f"#!{sys.executable}\nimport sys\n"
            "import jasper.platform.status_socket as status_socket\n"
            f"status_socket.OUTPUTD_STATUS_SOCKET = {str(socket_path)!r}\n"
            "exec(sys.stdin.read())\n",
            encoding="utf-8",
        )
        python.chmod(0o755)
        library = (INSTALL_LIB_DIR / "dsp-runtime.sh").read_text(encoding="utf-8")
        for installed, stub in (
            ("/opt/jasper/bin/jasper-outputd", daemon),
            ("/opt/jasper/.venv/bin/python", python),
            ("monotonic() + 3.0", "monotonic() + 0.3"),
        ):
            library = library.replace(installed, str(stub))
        result = subprocess.run(
            ["bash", "-c", f"systemctl() {{ :; }}\n{library}\nrequire_outputd_ready"],
            env={**os.environ, "PYTHONPATH": str(REPO)},
            capture_output=True, text=True, timeout=30,
        )

    assert (result.returncode == 0) is ready, result.stderr
