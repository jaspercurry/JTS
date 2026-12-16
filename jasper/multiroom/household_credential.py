# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Household shared secret for device-to-device control (the ``X-JTS-Household`` bearer).

Minted only when a human bonds speakers, never at install, and never rotated.
``adopt`` never overwrites a stored secret. Never log the value; compare in
constant time. Absent secret accepts: the secret travels over the route it
gates, so failing closed would block the first bond and any re-bond. Read fresh
per call (read errors give ""): jasper-control is not restarted on bond. See
ADR-0451.
"""
from __future__ import annotations

import hmac
import os
import secrets

from jasper.platform.atomic_io import atomic_write_text

# Read as a module attribute at call time so tests can monkeypatch it.
# Mode 0640 group jasper (NOT 0600): jasper-web mints this file and
# jasper-control adopts, clears and verifies it, so each must read what the
# other wrote; the group comes from the writer's primary group and the setgid
# state dir (no chown here). Writes replace the file via a tempfile in the
# group-writable state dir, so group-read on the file suffices.
SECRET_FILE = os.environ.get(
    "JASPER_HOUSEHOLD_SECRET_FILE", "/var/lib/jasper/household_secret"
)
_MODE = 0o640


def current() -> str:
    """The stored secret, or "" when absent, empty or unreadable."""
    try:
        with open(SECRET_FILE, encoding="utf-8") as f:
            return f.read().strip()
    except (OSError, UnicodeError):
        return ""


def is_paired() -> bool:
    return bool(current())


def ensure() -> str:
    """Return the stored secret, minting one first if none exists."""
    existing = current()
    if existing:
        return existing
    value = secrets.token_urlsafe(32)
    atomic_write_text(SECRET_FILE, value + "\n", mode=_MODE)
    return value


def adopt(secret: str | None) -> bool:
    """Store a secret from a bonding peer iff none is stored; True iff written.

    Never re-keys a paired speaker: to re-key, the household unbonds, then
    re-bonds.
    """
    if not secret:
        return False
    if current():
        return False
    atomic_write_text(SECRET_FILE, secret + "\n", mode=_MODE)
    return True


def clear() -> None:
    """Best-effort: an IO error must not crash the grouping handler."""
    try:
        os.unlink(SECRET_FILE)
    except OSError:
        pass


def verify(provided: str | None) -> bool:
    """True iff *provided* may pass the ``/grouping/set`` gate.

    Fail-safe open when no secret is stored (see the module note); the exposure
    until re-bond is accepted because the LAN is the trust boundary (ADR-0451).
    """
    stored = current()
    if not stored:
        return True
    return hmac.compare_digest((provided or "").encode(), stored.encode())
