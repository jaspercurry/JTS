# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Light read-side view of the tool catalog: the fresh disabled set overlaid on
the catalog JSON jasper-voice wrote.

The wizard saves the disabled set without restarting voice, so the baked
``status`` goes stale on every toggle; this view re-derives it and reports a
pending restart. It must stay light: the socket-activated wizard and the
doctor import it, and the catalog builder imports every tool factory.
"""
from __future__ import annotations

import json
import logging
from typing import Any

from jasper.platform.env_load import TOOL_STATE_ENV_PATH
from .tool_prompt_overrides import DEFAULT_PATH as PROMPT_OVERRIDES_PATH
from .tool_prompt_overrides import read_prompt_overrides
from .tool_state import ToolState, read_tool_state

logger = logging.getLogger(__name__)

DEFAULT_CATALOG_PATH = "/run/jasper/tools.json"
CATALOG_SCHEMA_VERSION = 2

# "Backend configured": the wizard CAN re-derive on/off for these from the
# disabled set. "needs_setup" needs the live registry, so voice's baked value
# stands.
_CONFIGURED = ("active", "off")


def _pack_id_for_tool(t: dict[str, Any]) -> str | None:
    pack = t.get("pack")
    pack_id = pack.get("id") if isinstance(pack, dict) else None
    if isinstance(pack_id, str) and pack_id:
        return pack_id
    name = t.get("name")
    return f"tool:{name}" if isinstance(name, str) and name else None


def _unavailable() -> dict[str, Any]:
    return {
        "schema_version": CATALOG_SCHEMA_VERSION,
        "tools": [],
        "packs": [],
        "unavailable": True,
    }


def read_catalog_json(path: str = DEFAULT_CATALOG_PATH) -> dict[str, Any]:
    """A missing or malformed file resolves to an explicit `unavailable` empty
    catalog, e.g. in the seconds while a voice restart rewrites /run/jasper."""
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return _unavailable()
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
        # UnicodeDecodeError is a ValueError, not an OSError: a corrupt file
        # must not crash /state or the doctor.
        logger.warning("tool catalog read %s failed: %s", path, e)
        return _unavailable()
    if not isinstance(data, dict) or not isinstance(data.get("tools"), list):
        logger.warning("tool catalog %s has unexpected shape", path)
        return _unavailable()
    return data


def _pack_status(tools: list[dict[str, Any]]) -> str:
    statuses = {t.get("status") for t in tools}
    if statuses == {"active"}:
        return "active"
    if statuses == {"off"}:
        return "off"
    if statuses == {"needs_setup"}:
        return "needs_setup"
    return "partial"


def build_pack_payloads(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    packs: dict[str, dict[str, Any]] = {}
    for tool in tools:
        pack = tool.get("pack")
        name = tool.get("name")
        if not isinstance(name, str):
            continue
        if isinstance(pack, dict) and isinstance(pack.get("id"), str):
            pid = pack["id"]
            seed = {
                "id": pid,
                "title": pack.get("title") or pid,
                "summary": pack.get("summary") or "",
                "setup_url": pack.get("setup_url"),
                "category": tool.get("category") or "Utilities",
                "tool_names": [],
            }
        else:
            pid = f"tool:{name}"
            seed = {
                "id": pid,
                "title": name,
                "summary": tool.get("summary") or "",
                "setup_url": tool.get("setup_url"),
                "category": tool.get("category") or "Utilities",
                "tool_names": [],
                "singleton_tool_name": name,
            }
        if pid not in packs:
            packs[pid] = seed
        packs[pid]["tool_names"].append(name)
    by_name = {t.get("name"): t for t in tools if isinstance(t.get("name"), str)}
    out: list[dict[str, Any]] = []
    for pack in packs.values():
        members = [
            by_name[name]
            for name in pack["tool_names"]
            if isinstance(name, str) and name in by_name
        ]
        out.append({
            **pack,
            "tool_names": [t["name"] for t in members],
            "status": _pack_status(members),
            "tool_count": len(members),
            "active_count": sum(1 for t in members if t.get("status") == "active"),
            "off_count": sum(1 for t in members if t.get("status") == "off"),
            "needs_setup_count": sum(
                1 for t in members if t.get("status") == "needs_setup"
            ),
            "setup_required_count": sum(
                1 for t in members if t.get("requires_setup")
            ),
            "customized_count": sum(
                1 for t in members if t.get("prompt_customized")
            ),
        })
    return out


def overlay(
    catalog: dict[str, Any],
    state: ToolState | frozenset[str],
    prompt_overrides: dict[str, str] | None = None,
) -> dict[str, Any]:
    """A copy of `catalog` with each CONFIGURED tool's status re-derived from
    `disabled`. `pending` is True iff applying `disabled` would change what voice
    baked; it counts only tools present in the catalog."""
    if isinstance(state, frozenset):
        state = ToolState(disabled_tools=state)
    prompt_overrides = prompt_overrides or {}
    tools_out: list[Any] = []
    pending = False
    for t in catalog.get("tools", []):
        if not isinstance(t, dict):
            continue
        name = t.get("name")
        orig = t.get("status")
        pack_id = _pack_id_for_tool(t)
        disabled_by_pack = (
            isinstance(pack_id, str) and pack_id in state.disabled_packs
        )
        if orig in _CONFIGURED and isinstance(name, str):
            desired = (
                "off"
                if disabled_by_pack or name in state.disabled_tools
                else "active"
            )
            if desired != orig:
                pending = True
                t = {**t, "status": desired}
            if disabled_by_pack:
                t = {**t, "disabled_by_pack": True}
        elif (
            orig == "needs_setup"
            and isinstance(pack_id, str)
            and t.get("setup_url")
        ):
            setup_enabled = pack_id in state.setup_enabled_packs
            t = {
                **t,
                "requires_setup": True,
                "setup_enabled": setup_enabled,
            }
            if not setup_enabled:
                t = {**t, "status": "off", "disabled_by_pack": True}
        if isinstance(name, str):
            has_prompt_surface = (
                "description" in t
                or "default_description" in t
                or name in prompt_overrides
            )
            if has_prompt_surface:
                default_description = (
                    t.get("default_description") or t.get("description") or ""
                )
                desired_prompt = prompt_overrides.get(name, default_description)
                if desired_prompt != t.get("description"):
                    pending = True
                t = {
                    **t,
                    "description": desired_prompt,
                    "summary": t.get("summary") or desired_prompt,
                    "prompt_customized": name in prompt_overrides,
                }
        tools_out.append(t)
    return {
        **catalog,
        "tools": tools_out,
        "packs": build_pack_payloads([t for t in tools_out if isinstance(t, dict)]),
        "pending": pending,
    }


def catalog_view(
    catalog_path: str = DEFAULT_CATALOG_PATH,
    state_path: str = TOOL_STATE_ENV_PATH,
    prompt_overrides_path: str = PROMPT_OVERRIDES_PATH,
) -> dict[str, Any]:
    """The wizard's /catalog.json payload. Correct the instant a toggle writes
    tool_state.env, independent of the restart."""
    return overlay(
        read_catalog_json(catalog_path),
        read_tool_state(state_path),
        read_prompt_overrides(prompt_overrides_path),
    )


def summary(
    catalog_path: str = DEFAULT_CATALOG_PATH,
    state_path: str = TOOL_STATE_ENV_PATH,
    prompt_overrides_path: str = PROMPT_OVERRIDES_PATH,
) -> dict[str, Any]:
    """Compact catalog state for /state + jasper-doctor."""
    state = read_tool_state(state_path)
    overrides = read_prompt_overrides(prompt_overrides_path)
    view = overlay(read_catalog_json(catalog_path), state, overrides)
    return {
        "catalog_present": not view.get("unavailable", False),
        "count": len(view.get("tools", [])),
        "pack_count": len(view.get("packs", [])),
        "disabled": sorted(state.disabled_tools),
        "disabled_packs": sorted(state.disabled_packs),
        "disabled_count": len(state.disabled_tools),
        "disabled_pack_count": len(state.disabled_packs),
        "setup_enabled_packs": sorted(state.setup_enabled_packs),
        "setup_enabled_pack_count": len(state.setup_enabled_packs),
        "prompt_overrides": sorted(overrides),
        "prompt_override_count": len(overrides),
        "pending": bool(view.get("pending", False)),
    }
