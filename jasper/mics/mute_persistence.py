# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Persist + restore the user-driven mic mute flag across daemon restarts.

Mute is a privacy promise: without this, every jasper-voice restart (a deploy, a
wizard save, a watchdog timeout) silently un-mutes the mic.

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
    except (OSError, UnicodeError) as e:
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
    """Best-effort: a lost write should not crash the mute toggle."""
    p = Path(path)
    body = f"{_KEY}={1 if muted else 0}\n"
    try:
        # 0644: non-root readers inspect this file.
        atomic_write_text(p, body, mode=0o644)
    except OSError as e:
        logger.warning(
            "mic mute persistence: write to %s failed (%s)", p, e,
        )
