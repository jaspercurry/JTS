# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Persist + restore jasper-mux's source-selection mode across restarts.

The landing page's Source selector can pin the speaker to one source (manual mode)
instead of latest-source-wins (auto mode). File format:

    {"mode": "manual", "selected_source": "airplay"}
    {"mode": "auto"}

Fail-open to Auto: falling back to latest-source-wins is better than a refusal to
start or a pin to a bogus source after one bad byte on disk.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from jasper.platform.atomic_io import atomic_write_text
from jasper.local_sources.music_sources import MUSIC_SOURCES, Source

logger = logging.getLogger("jasper.mux_mode_persistence")


# Not under /run: the RuntimeDirectory is wiped on a restart, and mux restarts on
# every deploy.
DEFAULT_PATH = "/var/lib/jasper/mux_mode.json"


def read_manual_source(path: str | Path) -> Source | None:
    """Return the persisted manual-pin source, or None for auto / no pin.

    None is also the answer for a missing, unreadable or malformed file and for a
    source label that isn't a selectable music source.
    """
    p = Path(path)
    try:
        raw = p.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as e:
        logger.warning("mux mode persistence: read %s failed (%s)", p, e)
        return None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        logger.warning("mux mode persistence: parse %s failed (%s)", p, e)
        return None
    if not isinstance(data, dict):
        logger.warning(
            "mux mode persistence: %s is not a JSON object; treating as auto",
            p,
        )
        return None
    if data.get("mode") != "manual":
        return None
    label = data.get("selected_source")
    if not isinstance(label, str) or not label:
        logger.warning(
            "mux mode persistence: %s is manual but has no source; "
            "treating as auto",
            p,
        )
        return None
    try:
        source = Source(label)
    except ValueError:
        logger.warning(
            "mux mode persistence: %s has unknown source %r; treating as auto",
            p, label,
        )
        return None
    if source not in MUSIC_SOURCES:
        logger.warning(
            "mux mode persistence: %s source %r is not selectable; "
            "treating as auto",
            p, label,
        )
        return None
    return source


def write_mode(path: str | Path, manual_source: Source | None) -> None:
    """Best-effort atomic write of the current mode; None means auto. Logs on
    failure but does not raise: a lost write must not crash a source switch."""
    payload: dict[str, Any] = {"mode": "auto"}
    if manual_source is not None:
        payload = {"mode": "manual", "selected_source": manual_source.value}
    try:
        atomic_write_text(path, json.dumps(payload) + "\n", mode=0o660)
    except OSError as e:
        logger.warning(
            "mux mode persistence: write to %s failed (%s)", path, e,
        )
