# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The single home for systemd ``EnvironmentFile`` mechanics.

One quoting rule (:func:`_unquoted`, systemd's own) for two uses:

* **One key at a time**, order-preservingly, for reconcilers that own a single
  key in a file several units read: a co-reader's comments and blank lines
  survive verbatim. A rewrite canonicalizes assignment lines to ``KEY=value``.
* **The whole file**, for wizards: read it into a mapping or delete it.

Publication belongs to ``jasper.platform.atomic_io``. No interpolation, multi-line
values or ``export`` handling.
"""

from __future__ import annotations

import errno
import logging
import os
import re
from collections.abc import Mapping
from pathlib import Path

from jasper.platform.log_event import log_event

logger = logging.getLogger("jasper.env_file")

# A real assignment ``(key, value)``, or a line preserved verbatim (comment,
# blank, malformed) as ``(raw, None)``.
ParsedLine = tuple[str, str | None]


def parse_env_lines(text: str) -> list[ParsedLine]:
    """Ordered ``(key, value)`` / ``(raw_line, None)``, so a rewrite preserves the
    operator's file."""
    out: list[ParsedLine] = []
    for raw in text.splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            out.append((raw, None))
            continue
        key, _, value = stripped.partition("=")
        out.append((key.strip(), value))
    return out


def _unquoted(value: str) -> str:
    """Resolve a single-line quoted value per systemd.exec(5) EnvironmentFile=."""
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
        if value[0] == '"':
            return re.sub(r'\\([\\"`$])', r'\1', value[1:-1])
        return value[1:-1]
    return value


def quote_env_value(value: str) -> str:
    """Quote a value for both systemd EnvironmentFile and shell source."""
    escaped = (
        value
        .replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("$", "\\$")
        .replace("`", "\\`")
    )
    return f'"{escaped}"'


def _render(lines: list[ParsedLine]) -> str:
    return "\n".join(k if v is None else f"{k}={v}" for k, v in lines)


def read_value(text: str, key: str) -> str | None:
    """The (last) value assigned to ``key`` in ``text``, unquoted, or ``None`` if
    the key is absent. Last-wins mirrors systemd's ``EnvironmentFile``."""
    found: str | None = None
    for k, v in parse_env_lines(text):
        if v is not None and k == key:
            found = _unquoted(v)
    return found


def parse_env_mapping(text: str) -> dict[str, str]:
    """Every assignment in ``text``, unquoted and resolved last-wins."""
    return {k: _unquoted(v) for k, v in parse_env_lines(text) if v is not None}


def env_value(source: str | Mapping[str, str], key: str) -> str | None:
    """``key``'s value from raw env-file text or from an already-parsed mapping,
    for callers that may hold either shape."""
    if isinstance(source, str):
        return read_value(source, key)
    return source.get(key)


def upsert(text: str, key: str, value: str) -> tuple[str, bool]:
    """Set ``key=value``, replacing the first assignment in place or appending.

    Returns ``(new_text, changed)``; ``changed`` is False iff the key's existing
    value already RESOLVES to ``value`` (quotes/whitespace aside), so the caller
    can skip a write + restart. ``new_text`` is authoritative only when
    ``changed`` is True; it ends in a single trailing newline.
    """
    lines = parse_env_lines(text)
    new_lines: list[ParsedLine] = []
    found = False
    changed = False
    for k, v in lines:
        if v is not None and k == key:
            if found:
                # The first assignment becomes canonical.
                changed = True
                continue
            found = True
            if _unquoted(v) == value:
                # Key-side spacing is canonicalized even here, which surfaces only
                # if another key forces a rewrite.
                new_lines.append((k, v))
            else:
                changed = True
                new_lines.append((key, value))
        else:
            new_lines.append((k, v))
    if not found:
        new_lines.append((key, value))
        changed = True
    return _render(new_lines) + "\n", changed


def remove(text: str, key: str) -> tuple[str, bool]:
    """Strip every assignment of ``key`` from ``text``, preserving other lines.

    Returns ``(new_text, changed)``. On an empty result the caller should unlink
    the file, so the unit's own ``Environment=`` default (if any) is the single
    source of truth again.
    """
    lines = parse_env_lines(text)
    new_lines: list[ParsedLine] = []
    changed = False
    for k, v in lines:
        if v is not None and k == key:
            changed = True
            continue
        new_lines.append((k, v))
    body = _render(new_lines)
    return (body + "\n" if body else ""), changed


def read_env_file_text(
    path: str | os.PathLike[str],
) -> tuple[str | None, OSError | UnicodeError | None]:
    """``(text, None)`` when read, ``(None, None)`` when the file does not exist,
    ``(None, exc)`` when it exists but can't be read or decoded."""
    try:
        return Path(path).read_text(encoding="utf-8"), None
    except FileNotFoundError:
        return None, None
    except (OSError, UnicodeError) as e:
        return None, e


def read_env_file(path: str | os.PathLike[str]) -> dict[str, str]:
    """The assignments in the file at ``path``; ``{}`` when it is missing, or
    unreadable (a provisioning fault, so it is logged)."""
    text, err = read_env_file_text(path)
    if text is None:
        if err is not None:
            logger.warning("could not read %s: %s", path, err)
        return {}
    return parse_env_mapping(text)


def delete_env_file(path: str | os.PathLike[str]) -> None:
    """Unlink ``path``; an absent file (or ``""``) is success. Any other
    ``OSError`` is logged once, without the file name, and re-raised."""
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    except OSError as e:
        # The base name can carry an account name (token files): log the
        # directory and errno only.
        log_event(
            logger, "env_file.delete_failed", level=logging.WARNING,
            dir=os.path.dirname(os.fspath(path)),
            error=errno.errorcode.get(e.errno or 0, type(e).__name__),
        )
        raise
