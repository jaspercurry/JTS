# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Single-secret-file gate mechanics, parametrised on the path.

Security properties: the file is read fresh on every call (a re-bond needs no
restart); read errors resolve to "" and never raise; ``verify`` is fail-safe
OPEN when the file is absent or empty (the caller relies on this direction);
a stored secret is compared in constant time; the file is mode 0640, group
jasper.
"""
from __future__ import annotations

import hmac
import os
import secrets

from jasper.platform.atomic_io import atomic_write_text

_MODE = 0o640


def read(path: str) -> str:
    """The stripped secret at *path*, or "" when absent/empty/unreadable."""
    try:
        with open(path, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def is_set(path: str) -> bool:
    """True iff *path* holds a non-empty secret."""
    return bool(read(path))


def ensure(path: str) -> str:
    """Generate + persist a secret at *path* if none exists; return it.

    Idempotent: an existing secret is returned unchanged, never rotated.
    """
    existing = read(path)
    if existing:
        return existing
    value = secrets.token_urlsafe(32)
    atomic_write_text(path, value + "\n", mode=_MODE)
    return value


def adopt(path: str, value: str | None) -> bool:
    """Persist *value* at *path* iff none is stored yet. Returns True iff written.

    Refuses to overwrite an existing secret; an empty/None *value* is a no-op.
    """
    if not value:
        return False
    if read(path):
        return False
    atomic_write_text(path, value + "\n", mode=_MODE)
    return True


def clear(path: str) -> None:
    """Remove *path*. Idempotent and best-effort (a missing/unremovable file is fine)."""
    try:
        os.unlink(path)
    except OSError:
        pass


def verify(path: str, provided: str | None) -> bool:
    """True iff *provided* matches the secret at *path*, fail-safe-open when absent."""
    stored = read(path)
    if not stored:
        return True
    return hmac.compare_digest(provided or "", stored)
