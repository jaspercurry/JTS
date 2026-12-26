# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Operational ``event=`` lines go through ``jasper.platform.log_event``. See ADR-0226."""
from __future__ import annotations

import ast
import functools
import re
from collections import defaultdict
from pathlib import Path
from typing import NamedTuple

ROOT = Path(__file__).resolve().parents[2]
JASPER = ROOT / "jasper"

# `warn` is the deprecated alias of `warning`.
_LOG_METHODS = frozenset(
    {"debug", "info", "warning", "warn", "error", "exception", "critical"}
)

# The charset is the vocabulary's own, so `event="…"` (a keyword argument), `event=${VAR}`
# and `event=[A-Za-z0-9_.:-]+` (an awk pattern) capture the empty name and are dropped.
_EVENT_IN_TEXT = re.compile(r"event=([a-z0-9_.]*)")

# `domain.action`: lower snake segments, at least one dot.
_SHAPE = re.compile(r"^[a-z0-9]+(?:_[a-z0-9]+)*(?:\.[a-z0-9]+(?:_[a-z0-9]+)*)+$")

# Files that read event names back. The rest of deploy/bin/ only emits its own from shell,
# where a Python AST collector cannot see them.
_READER_PATHS = (
    "jasper/cli/doctor",
    "jasper/control",
    "scripts/fetch-pi-logs.sh",
)

# Files that still hold hand-written event= lines. Delete an entry when its file is migrated.
# A field whose name collides with a parameter (chiefly `level`), or is not an identifier, is
# no reason for an entry: it goes in log_event's `fields=` mapping.
UNMIGRATED_FILES = (
    "jasper/active_speaker/graph/emit/baseline.py",
    "jasper/active_speaker/graph/emit/program.py",
    "jasper/active_speaker/graph/emit/program_bake.py",
    "jasper/active_speaker/graph/emit/flat.py",
)

# Event names with no `domain.action` dot.
FLAT_EVENT_NAMES = (
    "active_speaker_baseline_config_written",
    "active_speaker_program_bake_config_written",
    "active_speaker_program_config_written",
    "correction_calibration_lookup",
)

# Names a jasper/ reader reads and no jasper/ site emits: `usbsink_name.*` comes from
# deploy/usbsink/jasper-usbsink-name-patch, which a Python AST collector cannot see.
CONSUMED_ELSEWHERE = ("usbsink_name",)


class _Event(NamedTuple):
    name: str
    partial: bool
    path: str
    lineno: int
    fields: tuple[str, ...] = ()
    empty_fields: frozenset[str] = frozenset()


class _Scan(NamedTuple):
    violations: tuple[tuple[int, str], ...]
    events: tuple[_Event, ...]
    emit_linenos: frozenset[int]
    lines: tuple[str, ...]


def _literal_head(arg: ast.expr) -> tuple[str, bool] | None:
    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
        return arg.value, False
    if isinstance(arg, ast.JoinedStr) and arg.values:
        first = arg.values[0]
        if isinstance(first, ast.Constant) and isinstance(first.value, str):
            return first.value, True
    return None


def _event_name(prefix: str) -> str:
    after = prefix[len("event="):]
    return after.split()[0] if after.split() else ""


def _message_arg(node: ast.Call) -> ast.expr | None:
    func = node.func
    if not isinstance(func, ast.Attribute):
        return None
    if func.attr in _LOG_METHODS and node.args:
        return node.args[0]
    if func.attr == "log" and len(node.args) >= 2:
        return node.args[1]
    return None


def _rel(path: Path) -> str:
    try:
        return str(path.resolve().relative_to(ROOT))
    except ValueError:
        return path.name


def _is_empty_literal(value: ast.expr) -> bool:
    return isinstance(value, ast.Constant) and value.value == ""


def _named_event(
    arg: ast.expr,
    rel_path: str,
    fields: tuple[str, ...] = (),
    empty_fields: frozenset[str] = frozenset(),
) -> list[_Event]:
    head = _literal_head(arg)
    if head is None:
        return []
    return [_Event(head[0], head[1], rel_path, arg.lineno, fields, empty_fields)]


def _rendered_events(arg: ast.expr, rel_path: str) -> list[_Event]:
    head = _literal_head(arg)
    if head is None:
        return []
    text, truncated = head
    return [
        _Event(
            match.group(1),
            truncated and match.end() == len(text),
            rel_path,
            arg.lineno,
        )
        for match in _EVENT_IN_TEXT.finditer(text)
    ]


def _scan(path: Path) -> _Scan:
    rel_path = _rel(path)
    source = path.read_text(encoding="utf-8")
    # Each name looked for below holds this word.
    tree = ast.parse(source if "event" in source else "", filename=str(path))
    violations: list[tuple[int, str]] = []
    events: list[_Event] = []
    emit_linenos: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        called = (
            func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
        )
        if called == "log_event" and len(node.args) >= 2:
            emit_linenos.update({node.lineno, node.args[1].lineno})
            events += _named_event(
                node.args[1], rel_path,
                tuple(kw.arg for kw in node.keywords if kw.arg),
                frozenset(
                    kw.arg for kw in node.keywords
                    if kw.arg and _is_empty_literal(kw.value)
                ),
            )
        for keyword in node.keywords:
            if keyword.arg and (
                keyword.arg == "event" or keyword.arg.endswith("_event")
            ):
                emit_linenos.update({node.lineno, keyword.value.lineno})
                events += _named_event(keyword.value, rel_path)
        message = _message_arg(node)
        if message is not None:
            head = _literal_head(message)
            if head is not None and head[0].startswith("event="):
                violations.append((node.lineno, _event_name(head[0])))
                emit_linenos.update({node.lineno, message.lineno})
                events += _rendered_events(message, rel_path)
        if called in {"print", "write"} and node.args:
            head = _literal_head(node.args[0])
            if head is not None and "event=" in head[0]:
                emit_linenos.update({node.lineno, node.args[0].lineno})
                events += _rendered_events(node.args[0], rel_path)
    lines = tuple(source.splitlines())
    return _Scan(tuple(violations), tuple(events), frozenset(emit_linenos), lines)


@functools.lru_cache(maxsize=1)
def _tree_scan() -> dict[str, _Scan]:
    return {_rel(path): _scan(path) for path in sorted(JASPER.rglob("*.py"))}


def _events() -> tuple[_Event, ...]:
    return tuple(event for scan in _tree_scan().values() for event in scan.events)


@functools.lru_cache(maxsize=1)
def _consumed() -> dict[str, tuple[str, ...]]:
    """``{event name: where a reader names it}``, minus the readers' own emissions."""
    found: dict[str, list[str]] = defaultdict(list)
    for entry in _READER_PATHS:
        root = ROOT / entry
        for file in sorted(root.rglob("*.py")) if root.is_dir() else [root]:
            rel_path = _rel(file)
            scan = _tree_scan().get(rel_path)
            emitted_at = scan.emit_linenos if scan else frozenset()
            # The tree scan does not read the .sh readers.
            lines = (
                scan.lines
                if scan
                else tuple(file.read_text(encoding="utf-8").splitlines())
            )
            for lineno, line in enumerate(lines, 1):
                if lineno in emitted_at:
                    continue
                for match in _EVENT_IN_TEXT.finditer(line):
                    # A trailing dot is prose ("… see event=fanin.ring.opened.") or a glob stem
                    # ("event=multiroom.reconcile.*").
                    name = match.group(1).rstrip(".")
                    if name:
                        found[name].append(f"{rel_path}:{lineno}")
    return {name: tuple(where) for name, where in found.items()}


def test_no_unmigrated_event_logger_calls():
    offending = [
        f"{rel_path}:{lineno}  event={name or '<dynamic>'}"
        for rel_path, scan in _tree_scan().items()
        if rel_path not in UNMIGRATED_FILES
        for lineno, name in scan.violations
    ]
    assert not offending, (
        "Hand-written `event=` logger call(s) found — use "
        "`log_event(logger, \"<domain.action>\", k=v, ...)` from "
        "jasper.platform.log_event instead (it escapes untrusted field values). "
        "If a site genuinely cannot migrate, add its file to UNMIGRATED_FILES "
        "in this test with a reason:\n  " + "\n  ".join(offending)
    )


def test_event_names_are_domain_action():
    offending = sorted(
        f"{event.path}:{event.lineno}  {event.name}"
        for event in _events()
        if not _SHAPE.match(f"{event.name}x" if event.partial else event.name)
        and event.name not in FLAT_EVENT_NAMES
    )
    assert not offending, (
        "Event name(s) outside the `domain.action` vocabulary (lower snake "
        "segments, at least one dot):\n  " + "\n  ".join(offending)
    )


def test_provider_events_name_the_adapter_they_came_from():
    """Every voice adapter shares the family, so the adapter is a field, not a part of the name."""
    offending = sorted(
        f"{event.path}:{event.lineno}  {event.name}"
        for event in _events()
        if event.name.startswith("provider.")
        and ("provider" not in event.fields or "provider" in event.empty_fields)
    )
    assert not offending, (
        "`provider.*` event(s) emitted without a non-empty `provider=` "
        "field — add it, or give the event a name outside the shared "
        "family:\n  "
        + "\n  ".join(offending)
    )


def test_consumed_event_names_are_emitted():
    """A producer rename that breaks a doctor hint or /state's journal scan fails here first."""
    emitted = {event.name for event in _events() if not event.partial}
    families = {event.name for event in _events() if event.partial}

    def is_emitted(name: str) -> bool:
        return (
            name in emitted
            or any(other.startswith(f"{name}.") for other in emitted)
            or any(family.startswith(name) for family in families)
        )

    missing = sorted(
        f"{name}  (read at {', '.join(where)})"
        for name, where in _consumed().items()
        if not is_emitted(name) and name not in CONSUMED_ELSEWHERE
    )
    resolved = sorted(name for name in CONSUMED_ELSEWHERE if is_emitted(name))
    unread = sorted(name for name in CONSUMED_ELSEWHERE if name not in _consumed())
    assert not missing, (
        "A reader names an event nothing in jasper/ emits — restore the name or "
        "fix the reader:\n  " + "\n  ".join(missing)
    )
    assert not resolved and not unread, (
        "CONSUMED_ELSEWHERE is stale — drop entries now emitted from jasper/ "
        f"{resolved} or no longer read {unread}"
    )


def test_detector_catches_both_logging_forms(tmp_path):
    src = (
        "import logging\n"
        "logger = logging.getLogger(__name__)\n"
        'logger.info("event=demo.level_method k=v")\n'
        'logger.log(logging.WARNING, "event=demo.log_form k=v")\n'
        "logger.log(logging.INFO, _rendered)\n"  # a variable message
        'log_event(logger, "demo.canonical")\n'  # a bare name, no prefix
    )
    snippet = tmp_path / "snippet.py"
    snippet.write_text(src)
    names = sorted(name for _, name in _scan(snippet).violations)
    assert names == ["demo.level_method", "demo.log_form"]


def test_collector_sees_every_emission_form(tmp_path):
    """A name that an f-string completes is known only by its literal head."""
    src = (
        'log_event(logger, "demo.canonical")\n'
        'log_event(logger, f"demo.family.{suffix}")\n'
        'helper(unit, refusal_event="demo.kwarg")\n'
        'print(f"event=demo.printed path={path}")\n'
        'print(f"event=demo.split_{suffix}")\n'
        'stream.write(f"flightrec event=demo.written n={count}\\n")\n'
        'logger.warning("event=demo.raw k=v")\n'
        'logger.info("nothing to see here")\n'
    )
    snippet = tmp_path / "snippet.py"
    snippet.write_text(src)
    assert sorted((e.name, e.partial) for e in _scan(snippet).events) == [
        ("demo.canonical", False),
        ("demo.family.", True),
        ("demo.kwarg", False),
        ("demo.printed", False),
        ("demo.raw", False),
        ("demo.split_", True),
        ("demo.written", False),
    ]


def test_a_literal_empty_field_value_is_tracked(tmp_path):
    """A non-literal value cannot be judged statically, so it does not count as empty."""
    src = (
        'log_event(logger, "demo.blank", provider="")\n'
        'log_event(logger, "demo.attr", provider=self._conn.PROVIDER_NAME)\n'
        'log_event(logger, "demo.guarded", provider=getattr(x, "PROVIDER_NAME", ""))\n'
    )
    snippet = tmp_path / "snippet.py"
    snippet.write_text(src)
    events = {e.name: e for e in _scan(snippet).events}
    assert events["demo.blank"].empty_fields == frozenset({"provider"})
    assert events["demo.attr"].empty_fields == frozenset()
    assert events["demo.guarded"].empty_fields == frozenset()
