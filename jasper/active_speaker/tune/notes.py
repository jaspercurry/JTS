# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The speaker's one tuning notes file: its path, the append and the tail read (ADR-0460 §10).

One line per note, ``<UTC time> <text>``, appended and never rewritten. Plain data: it prints nothing.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from jasper.active_speaker.tune.bank import campaign_root
from jasper.platform.json_fields import utc_iso, utc_now_iso

NOTES_FILE = "agent_notes.md"
MAX_NOTE_CHARS = 1000
#: A quoted note is cut to its last this many characters.
NOTE_CHARS = 280
#: The tail read: the last notes ``--detail`` shows fit in it, at 4 bytes a character.
_TAIL_BYTES = 20 * (MAX_NOTE_CHARS * 4 + 32)
_CHUNK = 64 * 1024


class NoteRefused(ValueError):
    """A note of the wrong shape, with the number that decided it."""

    def __init__(self, detail: str, *, value: int, limit: int, unit: str) -> None:
        super().__init__(detail)
        self.value, self.limit, self.unit = value, limit, unit


def notes_path() -> Path:
    """The speaker's notes file, in its tuning folder."""
    return campaign_root() / NOTES_FILE


def append_note(text: str, *, now: float | None = None) -> dict[str, Any]:
    """Append ``text`` as one line; the time stamped on it and its length in characters."""
    if not text.strip():
        raise NoteRefused("A note holds at least one character.", value=0, limit=1, unit="characters")
    if (breaks := text.count("\n") + text.count("\r")):
        raise NoteRefused("A note is one line.", value=breaks, limit=0, unit="line breaks")
    if len(text) > MAX_NOTE_CHARS:
        raise NoteRefused(f"A note holds at most {MAX_NOTE_CHARS} characters.", value=len(text),
                          limit=MAX_NOTE_CHARS, unit="characters")
    at = utc_now_iso() if now is None else utc_iso(now)
    fd = os.open(notes_path(), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o640)
    with os.fdopen(fd, "a", encoding="utf-8") as notes:
        notes.write(f"{at} {text}\n")
    return {"at": at, "chars": len(text)}


def read_notes(last: int) -> dict[str, Any]:
    """The notes file's path, how many notes it holds, and its ``last`` notes, oldest first, each cut to
    :data:`NOTE_CHARS`. Only the file's tail is read as text."""
    path = notes_path()
    try:
        with path.open("rb") as notes:
            count = sum(chunk.count(b"\n") for chunk in iter(lambda: notes.read(_CHUNK), b""))
            size = notes.tell()
            notes.seek(max(0, size - _TAIL_BYTES))
            # Only a newline ends a note: splitlines() would also split one at U+2028 or a form feed.
            tail = [line for line in notes.read().decode("utf-8", errors="replace").split("\n") if line]
    except FileNotFoundError:
        return {"path": str(path), "n": 0}
    except OSError as exc:
        return {"path": str(path), "n": None, "error": exc.strerror or type(exc).__name__}
    if size > _TAIL_BYTES:
        tail = tail[1:]
    return {"path": str(path), "n": count,
            "latest": [line if len(line) <= NOTE_CHARS else "..." + line[-NOTE_CHARS:] for line in tail[-last:]]}
