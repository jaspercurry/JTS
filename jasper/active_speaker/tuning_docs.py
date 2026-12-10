# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The operator documents the install copies to the speaker (deploy/lib/install/python-runtime.sh)."""

from __future__ import annotations

READING_ORDER: tuple[tuple[str, str, str], ...] = (
    (
        "playbook",
        "tuning-playbook.md",
        "how to read a round, prescribe and stop; current bounds",
    ),
    (
        "entry and tool menu",
        "tuning-operator-runbook.md",
        "short entry contract, tool discovery and optional examples",
    ),
    (
        "optional methodology",
        "tuning-methodology.md",
        "measurement science and traps",
    ),
    (
        "optional doctrine",
        "measurement-loop-doctrine.md",
        "roles and physical constraints",
    ),
)
