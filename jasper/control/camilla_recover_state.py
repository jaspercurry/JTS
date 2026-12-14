# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""CamillaDSP's park record, in the shape ``jasper-doctor`` reads.

``deploy/bin/jasper-recover`` writes the record when jasper-camilla.service
is ``failed`` and starts it again on every sweep unless the exit was a
deliberate park (ADR-0487). The record itself is read by
:func:`jasper.control.park_record.read_unit`.
"""
from __future__ import annotations

from typing import Any

from jasper.platform.json_fields import parse_utc_iso
from . import park_record

UNIT = "jasper-camilla.service"


def snapshot() -> dict[str, Any]:
    """Fail-soft verdict: ``absent``, ``unreadable``, ``unintelligible`` or
    ``present`` (``parked: True``, with ``reason``/``detail``/``action``/
    ``re_arm``/``parked_utc``/``parked_at``). ``last_park`` is always ``None``:
    a recovered unit's record is deleted and its journal line is the history.

    Never raises.
    """
    record = park_record.read_unit(UNIT)
    if record["status"] != "present":
        return {**record, "last_park": None}
    kind = record["kind"]
    if kind == "deliberate":
        action = (
            f"fix why CamillaDSP refused to run (exit {record['exit_status']}), "
            f"then: systemctl start {UNIT}"
        )
        re_arm = "not retried until it is started by hand or a deploy"
    else:
        action = (
            f"the event=recovery.evidence lines in journalctl -u jasper-recover@{UNIT} "
            "name what held the ALSA devices"
        )
        re_arm = "jasper-recover starts it again every 3 minutes"
    parked_utc = record["parked_utc"]
    return {
        "status": "present",
        "parked": True,
        "path": record["path"],
        "reason": kind,
        "detail": (
            f"result={record['result']} exit={record['exit_status']}, "
            f"started again {record['retries']} times"
        ),
        "action": action,
        "re_arm": re_arm,
        "parked_utc": parked_utc,
        "parked_at": parse_utc_iso(parked_utc) if parked_utc else None,
        "last_park": None,
    }
