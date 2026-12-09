# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Regression: a transient jasper-outputd readiness miss must not abort the
whole install.
"""

from __future__ import annotations

import re

from tests.install_surface import installer_text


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
    """Both install profiles (full + streambox) own outputd runtime startup,
    through the one core-graph tail they both call."""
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

    for starter in ("start_streambox_runtime_units", "install_systemd_units"):
        block = re.search(rf"^{starter}\(\)\s*\{{\n(.*?)\n\}}", text, re.S | re.M)
        assert block, f"could not locate {starter}()"
        assert "_start_core_graph_units" in block.group(1)


def test_the_readiness_probe_makes_no_content_lane_claim():
    """#2285 P2 (A6/A8 fallout): the probe carried a SECOND copy of doctor's rule.
    """
    text = installer_text()

    demands = [
        line
        for line in text.splitlines()
        if "outputd_active_content_capture" in line
        and not line.lstrip().startswith("#")
    ]
    assert demands == [], demands

    body = _require_outputd_ready_body(text)
    code = "\n".join(
        line for line in body.splitlines() if not line.lstrip().startswith("#")
    )
    for claim in ("content", "JASPER_OUTPUTD_ACTIVE_CHANNELS"):
        assert claim not in code, (claim, code)
    # ...and it still checks the edge it does own, so "no content claim" cannot
    # be satisfied by a probe that checks nothing.
    assert '"backend"' in code and '"dac"' in code, code


def _require_outputd_ready_body(text: str) -> str:
    match = re.search(
        r"require_outputd_ready\(\) \{.*?python3 - <<'PY'\n(?P<body>.*?)\nPY\n",
        text,
        re.S,
    )
    assert match is not None, "could not locate the require_outputd_ready probe"
    return match.group("body")
