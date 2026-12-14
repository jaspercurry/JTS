# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The read half of a park record.

``deploy/bin/jasper-recover`` writes one JSON record per failed unit under
:data:`PARK_DIR` (ADR-0487); :func:`read_unit` is its one reader.
``jasper-outputd-failure-reconcile`` and the CamillaDSP topology gate still
write ``key=value`` records, read through :func:`read`. Both share one
posture: a record that cannot be read is reported distinctly from one that
is not there, because a permissions regression must never read as a healthy
speaker. This module also owns the ``.last`` retirement convention
``deploy/bin/jasper-unpark`` writes.
"""
from __future__ import annotations

import json
import os
from typing import Any

from jasper.platform.env_file import parse_env_mapping
from jasper.platform.paths import resolve_state_path

#: Must equal ``PARK_DIR``'s default in ``deploy/bin/jasper-recover``.
PARK_DIR = "/run/jasper-park"

#: The keys ``deploy/bin/jasper-recover`` writes in every record.
UNIT_RECORD_KEYS = frozenset(
    {"unit", "parked_utc", "result", "exit_status", "kind", "retries"}
)

#: What ``deploy/bin/jasper-unpark`` appends to a park record's path when it
#: retires it.
LAST_SUFFIX = ".last"


def _read_text(path: str) -> tuple[dict[str, Any] | None, str]:
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return None, fh.read()
    except FileNotFoundError:
        return {"status": "absent", "parked": False, "path": path}, ""
    except OSError as exc:
        return {"status": "unreadable", "parked": False, "path": path, "error": str(exc)}, ""


def read(path: str) -> tuple[dict[str, Any] | None, dict[str, str]]:
    """Fail-soft read of a park record at ``path``.

    Returns ``(terminal, fields)``. A non-None ``terminal`` is the complete
    snapshot the caller must return — the ``absent`` or ``unreadable``
    verdict, both of which carry ``path`` (a reader that surfaces one but not
    the other must not have to branch to find it). Otherwise ``fields`` is
    the parsed record (empty when the text is malformed; that is the
    caller's to classify).

    Never raises.
    """
    terminal, text = _read_text(path)
    if terminal is not None:
        return terminal, {}
    try:
        fields = parse_env_mapping(text)
    except Exception:  # noqa: BLE001 - a malformed record must not raise here
        fields = {}
    return None, fields


def read_last(path: str) -> dict[str, str] | None:
    """Fields of the record most recently retired at ``path``, or ``None``.

    ``deploy/bin/jasper-unpark`` copies a park record plus ``unparked_at``
    to the ``.last`` sibling read here before removing the live record, so a
    reader can still answer "was this parked, and for how long" once the park
    itself is gone (R15, #4416). Absent, unreadable and malformed all answer
    ``None``: an unreadable retirement record is not evidence of a park.
    """
    terminal, fields = read(f"{path}{LAST_SUFFIX}")
    if terminal is not None or not fields:
        return None
    return fields


def epoch_seconds(raw: str | None) -> int | None:
    """A record's epoch-second field as an int, ``None`` when unparseable."""
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return None


def read_unit(unit: str) -> dict[str, Any]:
    """Fail-soft read of ``unit``'s ``jasper-recover`` park record.

    ``absent`` and ``unreadable`` as :func:`read`. ``unintelligible`` for a
    record that is not a JSON object carrying :data:`UNIT_RECORD_KEYS`.
    Otherwise ``{"status": "present", "parked": True, "path": ..., **record}``.

    Never raises.
    """
    park_dir = resolve_state_path(None, "JASPER_PARK_DIR", PARK_DIR)
    path = os.path.join(park_dir, f"{unit}.json")
    terminal, text = _read_text(path)
    if terminal is not None:
        return terminal
    try:
        record = json.loads(text)
    except ValueError:
        record = None
    if not isinstance(record, dict) or not UNIT_RECORD_KEYS <= record.keys():
        return {"status": "unintelligible", "parked": False, "path": path}
    return {"status": "present", "parked": True, "path": path, **record}
