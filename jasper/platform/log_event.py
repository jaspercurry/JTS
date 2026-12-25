# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Canonical structured-log emitter for JTS `event=` lines.

Renders the grep-friendly ``event=<domain>.<action> k=v`` shape, or JSON with
``JASPER_LOG_JSON=1``. Stdlib-only; it emits through the caller's own logger so
handler levels, the flight recorder and journald routing keep working.
"""
from __future__ import annotations

import json
import logging
import os
from typing import Any

__all__ = ["log_event", "render_logfmt", "render_json", "json_mode_enabled"]


# Printable characters that force a value to be quoted; `_unsafe_logfmt_char` adds
# the controls. Backslash too: a logfmt parser cannot round-trip a bare `C:\x`.
_NEEDS_QUOTING = (" ", "\t", "\n", "\r", "=", '"', "\\")


def _unsafe_logfmt_char(ch: str) -> bool:
    codepoint = ord(ch)
    return (
        codepoint < 0x20
        or codepoint == 0x7F
        or ch in {"\u0085", "\u2028", "\u2029"}
    )


def _escape_logfmt_text(text: str) -> str:
    escaped: list[str] = []
    for ch in text:
        codepoint = ord(ch)
        if ch == "\\":
            escaped.append("\\\\")
        elif ch == '"':
            escaped.append('\\"')
        elif ch == "\n":
            escaped.append("\\n")
        elif ch == "\r":
            escaped.append("\\r")
        elif ch == "\t":
            escaped.append("\\t")
        elif _unsafe_logfmt_char(ch):
            escaped.append(f"\\u{codepoint:04x}")
        else:
            escaped.append(ch)
    return "".join(escaped)


def json_mode_enabled(env: dict[str, str] | None = None) -> bool:
    """Read per call, so an operator or a test can flip the env. The set is the
    truthy half of ``jasper.platform.env_load.parse_bool_value``, spelled here to
    stay stdlib-only.
    """
    source = os.environ if env is None else env
    raw = source.get("JASPER_LOG_JSON")
    if not raw or not raw.strip():
        return False
    return raw.strip().lower() in {"1", "true", "yes", "on", "enabled"}


def _render_value(value: Any) -> str:
    """One field value as its logfmt token. ``bool`` is checked before int because
    it is an ``int`` subclass; ``repr`` keeps ``1.0`` from collapsing to ``1``."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        text = repr(value)
    else:
        text = str(value)
    if text == "" or any(
        ch in _NEEDS_QUOTING or _unsafe_logfmt_char(ch) for ch in text
    ):
        return f'"{_escape_logfmt_text(text)}"'
    return text


def render_logfmt(name: str, fields: dict[str, Any]) -> str:
    """``event=<name> k=v ...``, fields in call order. ``name`` is unescaped: it is
    from the ``domain.action`` vocabulary, never untrusted."""
    parts = [f"event={name}"]
    for key, value in fields.items():
        parts.append(f"{key}={_render_value(value)}")
    return " ".join(parts)


def render_json(name: str, fields: dict[str, Any]) -> str:
    """One JSON object, ``event`` first. A non-JSON-native value (an exception)
    falls back to ``str``."""
    payload: dict[str, Any] = {"event": name}
    payload.update(fields)
    return json.dumps(payload, default=str)


def log_event(
    logger: logging.Logger,
    name: str,
    /,
    *,
    level: int = logging.INFO,
    exc_info: Any = False,
    fields: dict[str, Any] | None = None,
    **kwfields: Any,
) -> None:
    """Emit one structured event line through ``logger``.

    ``name`` is the ``domain.action`` event name (e.g. ``"knob.action"``); keyword
    fields become ``k=v`` pairs in the order given. The line is fully rendered
    before it reaches ``logger``, so values containing ``%`` are safe.

    ``fields`` is merged *before* the keyword fields. Use it for a field whose name
    cannot be a keyword: ``level`` (the volume level), ``exc_info``, or one that is
    not a Python identifier. ``logger`` and ``name`` are positional-only so an event
    can carry fields with those names.
    """
    merged: dict[str, Any] = {**(fields or {}), **kwfields}
    if json_mode_enabled():
        message = render_json(name, merged)
    else:
        message = render_logfmt(name, merged)
    # The rendered message interpolates every field value, so a handler that groups
    # records by origin (jasper.platform.flight_recorder) needs the name separately.
    extra = {"jasper_event": name}
    if exc_info:
        logger.log(level, message, exc_info=exc_info, extra=extra)
    else:
        logger.log(level, message, extra=extra)
