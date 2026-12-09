# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Write a librespot state fixture in the --onevent hook's file contract.
"""
from __future__ import annotations

from pathlib import Path


def write_librespot_state(path: str | Path, **keys: object) -> Path:
    """Write ``keys`` as the hook's ``KEY=value`` lines; returns ``path``.
    """
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("".join(
        f"{key.upper()}={1 if value is True else 0 if value is False else value}\n"
        for key, value in keys.items()
    ))
    return p
