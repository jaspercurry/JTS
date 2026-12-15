# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Wizard-owned SSOT for tool pack and tool UI state in ``tool_state.env``.

A missing or malformed file means nothing disabled. A disabled tool does not
register, and it plays no cue: it is the user's choice, not a failure. The
setup-enabled pack set is UI intent only; nothing registers until the pack is
configured.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path

from jasper.platform.atomic_io import atomic_write_text
from jasper.platform.env_file import parse_env_mapping
from jasper.platform.env_load import TOOL_STATE_ENV_PATH

logger = logging.getLogger(__name__)

_TOOLS_KEY = "JASPER_DISABLED_TOOLS"
_PACKS_KEY = "JASPER_DISABLED_TOOL_PACKS"
_SETUP_PACKS_KEY = "JASPER_ENABLED_SETUP_TOOL_PACKS"


@dataclass(frozen=True)
class ToolState:
    disabled_tools: frozenset[str] = frozenset()
    disabled_packs: frozenset[str] = frozenset()
    setup_enabled_packs: frozenset[str] = frozenset()


def _parse_csv(value: str) -> frozenset[str]:
    v = value.strip().strip('"').strip("'")
    return frozenset(n.strip() for n in v.split(",") if n.strip())


def read_tool_state(path: str | os.PathLike = TOOL_STATE_ENV_PATH) -> ToolState:
    """Return the disabled pack/tool sets. Empty sets (= nothing disabled)
    on missing/unreadable/malformed file."""
    p = Path(path)
    try:
        text = p.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ToolState()
    except (OSError, UnicodeDecodeError) as e:
        # UnicodeDecodeError (not an OSError) covers a non-UTF-8/corrupt
        # file — exactly the FS-corruption class the fail-safe exists for.
        logger.warning(
            "tool_state: read %s failed (%s) — treating as none disabled", p, e,
        )
        return ToolState()
    values = parse_env_mapping(text)
    return ToolState(
        disabled_tools=_parse_csv(values.get(_TOOLS_KEY, "")),
        disabled_packs=_parse_csv(values.get(_PACKS_KEY, "")),
        setup_enabled_packs=_parse_csv(values.get(_SETUP_PACKS_KEY, "")),
    )


def write_tool_state(path: str | os.PathLike, state: ToolState) -> None:
    """Atomically write the disabled pack/tool sets. Mode 0644 (no secret;
    jasper-doctor + non-root readers inspect it)."""
    tools = ",".join(sorted(n.strip() for n in state.disabled_tools if n.strip()))
    packs = ",".join(sorted(n.strip() for n in state.disabled_packs if n.strip()))
    setup_packs = ",".join(
        sorted(n.strip() for n in state.setup_enabled_packs if n.strip())
    )
    lines = []
    if packs:
        lines.append(f"{_PACKS_KEY}={packs}")
    if setup_packs:
        lines.append(f"{_SETUP_PACKS_KEY}={setup_packs}")
    lines.append(f"{_TOOLS_KEY}={tools}")
    atomic_write_text(Path(path), "\n".join(lines) + "\n", mode=0o644)
