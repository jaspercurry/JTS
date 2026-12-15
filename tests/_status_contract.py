# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The STATUS contract each Rust daemon commits at
``rust/jasper-<daemon>/status-contract.json``; the daemon's own
``status_contract_is_committed`` test derives it from real snapshots.

An object maps each key to its contract, an array is ``[<item contract>]``,
and a leaf names the value's JSON kinds (``"null|number"``).
"""
from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any

_RUST = Path(__file__).resolve().parents[1] / "rust"


@lru_cache(maxsize=None)
def status_contract(daemon: str) -> dict[str, Any]:
    return json.loads((_RUST / f"jasper-{daemon}" / "status-contract.json").read_text())


def contract_at(daemon: str, path: tuple[str, ...]) -> Any:
    """The contract under ``path`` (arrays are walked through), or None."""
    node: Any = status_contract(daemon)
    for key in path:
        while isinstance(node, list):
            node = node[0] if node else None
        if not isinstance(node, dict) or key not in node:
            return None
        node = node[key]
    return node


def contract_key_names(daemon: str) -> set[str]:
    """Every key the daemon's STATUS carries, at any depth."""
    names: set[str] = set()
    stack: list[Any] = [status_contract(daemon)]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            names.update(node)
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
    return names
