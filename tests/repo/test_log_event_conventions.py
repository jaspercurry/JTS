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

from tests.event_vocabulary import (
    CONSUMED_ELSEWHERE,
    FLAT_EVENT_NAMES,
    PREFIX_OWNERS,
)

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

# Active-crossover and sound files that still hold hand-written event= lines. {"*"} exempts
# the whole file. An entry goes when its file is migrated.
DEFERRED_ACTIVE_ZONE: dict[str, set[str]] = {
    "jasper/active_speaker/graph/emit/baseline.py": {"*"},
    "jasper/active_speaker/graph/emit/program.py": {"*"},
    "jasper/active_speaker/graph/emit/program_bake.py": {"*"},
    "jasper/active_speaker/graph/emit/flat.py": {"*"},
}

# These keep DEFERRED_ACTIVE_ZONE from taking in other files.
_ACTIVE_ZONE_PREFIXES = (
    "jasper/active_speaker/",
    "jasper/sound/",
)

# No permanent exemption: a field whose name collides with a parameter (chiefly `level`), or
# is not an identifier, goes in log_event's `fields=` mapping.
ALLOWLIST: dict[str, set[str]] = dict(DEFERRED_ACTIVE_ZONE)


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


def _violations_in(path: Path) -> list[tuple[int, str]]:
    scan = _tree_scan().get(_rel(path)) or _scan(path)
    return list(scan.violations)


def _all_violations() -> dict[str, list[tuple[int, str]]]:
    return {
        rel_path: list(scan.violations)
        for rel_path, scan in _tree_scan().items()
        if scan.violations
    }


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


def _is_allowed(rel_path: str, event_name: str) -> bool:
    exempt = ALLOWLIST.get(rel_path)
    if exempt is None:
        return False
    return "*" in exempt or event_name in exempt


def test_no_unmigrated_event_logger_calls():
    offending: list[str] = []
    for rel_path, hits in _all_violations().items():
        for lineno, name in hits:
            if not _is_allowed(rel_path, name):
                offending.append(f"{rel_path}:{lineno}  event={name or '<dynamic>'}")
    assert not offending, (
        "Hand-written `event=` logger call(s) found — use "
        "`log_event(logger, \"<domain.action>\", k=v, ...)` from "
        "jasper.platform.log_event instead (it escapes untrusted field values). "
        "If a site genuinely cannot migrate, add it to ALLOWLIST in this "
        "test with a reason:\n  " + "\n  ".join(offending)
    )


def test_allowlist_is_not_stale():
    violations = _all_violations()
    stale: list[str] = []
    for rel_path, exempt in ALLOWLIST.items():
        hits = violations.get(rel_path, [])
        if "*" in exempt:
            if not hits:
                stale.append(
                    f"{rel_path}: allowlisted '*' but no hand-written event= "
                    "logger line remains — remove this entry"
                )
            continue
        present = {name for _, name in hits}
        for name in exempt:
            if name not in present:
                stale.append(
                    f"{rel_path}: allowlisted event '{name}' is gone "
                    "(migrated?) — remove it from ALLOWLIST"
                )
    assert not stale, "Stale ALLOWLIST entries:\n  " + "\n  ".join(stale)


def test_deferred_entries_are_active_zone_only():
    misplaced = [
        path
        for path in DEFERRED_ACTIVE_ZONE
        if not path.startswith(_ACTIVE_ZONE_PREFIXES)
    ]
    assert not misplaced, (
        "DEFERRED_ACTIVE_ZONE may only hold active-zone paths "
        f"(prefixes {_ACTIVE_ZONE_PREFIXES}); these are not: {misplaced}. "
        "A non-active-zone file should be migrated to log_event, not deferred."
    )


def test_sound_setup_migration_has_no_exemption_or_backdoor_prefix():
    rel_paths = (
        "jasper/web/sound_setup.py",
        "jasper/web/sound_profile_apply.py",
        "jasper/web/sound_active_speaker.py",
    )

    for rel_path in rel_paths:
        assert _violations_in(ROOT / rel_path) == []
        assert rel_path not in DEFERRED_ACTIVE_ZONE
        assert rel_path not in ALLOWLIST
        assert not any(rel_path.startswith(prefix) for prefix in _ACTIVE_ZONE_PREFIXES)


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


def test_flat_event_names_only_shrink():
    emitted = {event.name for event in _events() if not event.partial}
    stale = sorted(name for name in FLAT_EVENT_NAMES if name not in emitted)
    dotted = sorted(name for name in FLAT_EVENT_NAMES if "." in name)
    assert not stale, (
        "FLAT_EVENT_NAMES entries nothing emits any more (renamed? deleted?) — "
        "drop them, the list only shrinks:\n  " + "\n  ".join(stale)
    )
    assert not dotted, (
        "FLAT_EVENT_NAMES holds flat names only; these conform already and "
        f"must be dropped: {dotted}"
    )


def test_event_prefixes_stay_within_their_recorded_packages():
    owners: dict[str, set[str]] = defaultdict(set)
    for event in _events():
        if "." in event.name or event.partial:
            # jasper/<pkg>/… is owned by <pkg>, a top-level module by `jasper`.
            parts = event.path.split("/")
            owners[event.name.split(".")[0]].add(
                parts[1] if len(parts) > 2 else "jasper"
            )
    widened = sorted(
        f"{prefix}: now {sorted(packages)}, "
        f"recorded {list(PREFIX_OWNERS.get(prefix, ()))}"
        for prefix, packages in owners.items()
        if len(packages) > 1 and not packages <= set(PREFIX_OWNERS.get(prefix, ()))
    )
    stale = sorted(
        f"{prefix}: recorded {list(recorded)}, no longer emitted from "
        f"{sorted(set(recorded) - owners.get(prefix, set()))}"
        for prefix, recorded in PREFIX_OWNERS.items()
        if not set(recorded) <= owners.get(prefix, set())
    )
    assert not widened, (
        "An event prefix reached a new package — give the family one owner, or "
        "record the spread in PREFIX_OWNERS:\n  " + "\n  ".join(widened)
    )
    assert not stale, (
        "PREFIX_OWNERS is stale — trim these entries:\n  " + "\n  ".join(stale)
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
    names = sorted(name for _, name in _violations_in(snippet))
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
