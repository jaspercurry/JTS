# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Linux's current boot identity, read one bounded, validated way."""
from __future__ import annotations

import uuid

from jasper.platform.atomic_io import read_regular_bytes_nofollow

BOOT_ID_FILE = "/proc/sys/kernel/random/boot_id"
MAX_BOOT_ID_BYTES = 128


def normalise_boot_id(value: object) -> str:
    """Return one canonical UUID boot id, or ``""`` for untrusted input."""

    if not isinstance(value, str):
        return ""
    try:
        parsed = uuid.UUID(value.strip())
    except (AttributeError, ValueError):
        return ""
    # The all-zero UUID is not a real Linux boot identity. Rejecting it keeps a
    # fabricated placeholder from turning a persistent grant into a fresh one.
    return "" if parsed.int == 0 else str(parsed)


def read_current_boot_id(path: str = BOOT_ID_FILE) -> str:
    """Read Linux's current boot identity through the bounded safe reader.

    The helper is total: unavailable, oversized, non-UTF-8, or malformed input
    returns ``""``; callers treat that as "this boot is unproven".
    """

    try:
        data = read_regular_bytes_nofollow(path, max_bytes=MAX_BOOT_ID_BYTES)
        raw = data.decode("ascii")
    except (OSError, UnicodeError):
        return ""
    return normalise_boot_id(raw)
