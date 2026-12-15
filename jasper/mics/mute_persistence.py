# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Persist + restore the user-driven mic mute flag across daemon restarts.

Without this, every jasper-voice restart (deploys, wizard saves, AEC
reconciler events, watchdog timeouts) silently un-mutes the mic. Mute is a
privacy promise.

File format mirrors wake_model.env: ``JASPER_MIC_MUTED=1``. Written atomically
(tempfile + rename), so the file is safe to read from another process
(jasper-doctor) without a lock.

A missing, unreadable or malformed file is treated as unmuted: listening beats
a corrupted byte silently deafening the speaker.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path

from jasper.platform.atomic_io import atomic_write_text
from jasper.platform.env_file import read_value
from jasper.platform.env_load import parse_bool_value

logger = logging.getLogger("jasper.mic_mute_persistence")


DEFAULT_PATH = "/var/lib/jasper/mic_mute.env"
_KEY = "JASPER_MIC_MUTED"


def read_mic_muted(path: str | os.PathLike) -> bool:
    p = Path(path)
    try:
        text = p.read_text(encoding="utf-8")
    except FileNotFoundError:
        return False
    except OSError as e:
        logger.warning("mic mute persistence: read %s failed (%s)", p, e)
        return False
    v = read_value(text, _KEY)
    if v is None:
        return False
    muted = parse_bool_value(v)
    if muted is None and v.strip():
        logger.warning(
            "mic mute persistence: %s has unrecognised value %r — "
            "treating as unmuted",
            p, v,
        )
    return muted is True


def write_mic_muted(path: str | os.PathLike, muted: bool) -> None:
    """Best-effort atomic write. Logs on failure but does not raise —
    losing the persistence write should not crash the mute toggle."""
    p = Path(path)
    body = f"{_KEY}={1 if muted else 0}\n"
    try:
        # mode 0644: jasper-doctor (and any non-root reader) inspects
        # this file; same mode the hand-rolled writer used pre-atomic_io.
        atomic_write_text(p, body, mode=0o644)
    except OSError as e:
        logger.warning(
            "mic mute persistence: write to %s failed (%s)", p, e,
        )
