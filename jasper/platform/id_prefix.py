# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Name a full id by a unique start of it, as ``git`` names a commit.

Only a caller's typed id is matched here; code stores and compares full ids.
"""

from __future__ import annotations

from typing import Any, Iterable, Sequence

#: The shortest start that names an id, as ``git`` requires.
MIN_PREFIX_CHARS = 4

#: A typed id starts more than one known id.
ID_AMBIGUOUS = "id_ambiguous"

_MATCHES_SHOWN = 8


def ids_named(typed: str, known: Iterable[str]) -> list[str]:
    """The ids of ``known`` that ``typed`` names: itself when known, else each
    that starts with it, and none when it is shorter than
    :data:`MIN_PREFIX_CHARS`. One id is a match; more is :data:`ID_AMBIGUOUS`."""
    ids = set(known)
    if typed in ids:
        return [typed]
    if len(typed) < MIN_PREFIX_CHARS:
        return []
    return sorted(one for one in ids if one.startswith(typed))


def ambiguity(matches: Sequence[str]) -> dict[str, Any]:
    """The evidence an :data:`ID_AMBIGUOUS` refusal carries, so a caller can pick."""
    return {"matches": list(matches[:_MATCHES_SHOWN]), "match_count": len(matches)}
