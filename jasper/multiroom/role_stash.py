# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The CamillaDSP config path that each grouping arm restores on unbond.

Each arm (`leader_config`, `follower_config`, `active_leader_config`) keeps its
own persistent stash file, so the arms never share one."""
from __future__ import annotations

import os
from pathlib import Path

from jasper.platform import atomic_io


def camilla():
    """Return camilla#1 (jasper.camilla.client.primary_controller)."""
    from jasper.camilla.client import primary_controller

    return primary_controller()


def read_stash(path: str) -> str | None:
    """The stashed prior config path at ``path``, or None (no stash /
    unreadable)."""
    try:
        text = Path(path).read_text().strip()
    except OSError:
        return None
    return text or None


def write_stash(value: str, path: str) -> None:
    atomic_io.atomic_write_text(path, value + "\n", mode=0o644)


def clear_stash(path: str) -> None:
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
