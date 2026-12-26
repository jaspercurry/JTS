# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Read-only snapshot of ``jasper-camilla-topology-gate``'s refusal record.

The gate (``jasper-camilla.service``'s ``ExecCondition=``) skips the start
when the graph was proved against a different topology (#4416 R8), and clears
the record on every start it allows. The hardware pass clears it when it proves
a graph. So a present record is the current refusal. The read half lives in
``jasper.platform.park_record``.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from jasper.platform.json_fields import parse_utc_iso
from jasper.platform.paths import resolve_state_path
from jasper.platform import park_record

#: Must equal ``GATE_STATE``'s default in
#: ``deploy/bin/jasper-camilla-topology-gate``. Pinned against that script by
#: ``tests/camilla/test_camilla_topology_gate_script.py``.
DEFAULT_STATE_PATH = "/run/jasper-camilla-topology-gate.state"


def state_path(path: str | None = None) -> Path:
    return resolve_state_path(
        path, "JASPER_CAMILLA_TOPOLOGY_GATE_STATE", DEFAULT_STATE_PATH
    )


def snapshot(path: str | None = None) -> dict[str, Any]:
    """Fail-soft read of the gate's refusal record.

    ``absent`` and ``unreadable`` come from :mod:`jasper.platform.park_record`;
    on top of those a record carrying no ``reason`` is ``unintelligible`` (a
    partial write that still renamed). A ``present`` record carries the gate's
    own ``reason``/``detail``/``unproved``/``proved``/``action``/``re_arm``
    verbatim, plus ``refused_at`` (epoch seconds, ``None`` on a malformed
    stamp).

    ``refused`` is the single boolean a consumer branches on. Never raises.
    """
    target = str(state_path(path))
    terminal, fields = park_record.read(target)
    if terminal is not None:
        terminal.pop("parked", None)
        terminal["refused"] = False
        return terminal

    reason = fields.get("reason")
    if not reason:
        return {"status": "unintelligible", "refused": False, "path": target}

    refused_utc = fields.get("refused_utc")
    return {
        "status": "present",
        "refused": True,
        "path": target,
        "reason": reason,
        "detail": fields.get("detail"),
        "unproved": fields.get("unproved"),
        "proved": fields.get("proved"),
        "action": fields.get("action"),
        "re_arm": fields.get("re_arm"),
        "refused_utc": refused_utc,
        "refused_at": parse_utc_iso(refused_utc) if refused_utc else None,
    }
