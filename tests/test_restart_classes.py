# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Every unit that restarts matches its restart class in ``docs/daemons.md``.

The roster in ``docs/daemons.md`` owns each unit's class and the class values;
the unit file owns its own values. This test holds no values. Recurrence it
guards: restart values drifted across hand-copied shapes and tables
(ADR-0487), and a unit with no real start limit looped without end
(``NRestarts=9032`` on jasper-voice). See ADR-0487, ADR-0492.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from tests.systemd_unit_helpers import seconds_for, value_for

ROOT = Path(__file__).resolve().parents[1]
SYSTEMD_DIR = ROOT / "deploy" / "systemd"
ROSTER = ROOT / "docs" / "daemons.md"

# The class keys, the section systemd reads each from, and how to compare it.
_SECTION = {
    "RestartSec": "[Service]",
    "StartLimitIntervalSec": "[Unit]",
    "StartLimitBurst": "[Unit]",
    "StartLimitAction": "[Unit]",
}
# systemd's values when a key is unset.
_DEFAULT = {
    "RestartSec": 0.1,
    "StartLimitIntervalSec": 10.0,
    "StartLimitBurst": 5,
    "StartLimitAction": "none",
}


def _normal(key: str, text: str) -> object:
    if key in ("RestartSec", "StartLimitIntervalSec"):
        return seconds_for(text, key, default=_DEFAULT[key])
    if key == "StartLimitBurst":
        return int(value_for(text, key) or _DEFAULT[key])
    return value_for(text, key) or _DEFAULT[key]


def _restarting_units() -> dict[str, list[Path]]:
    """Unit name -> the files that set its restart, for every unit with Restart=."""
    files: dict[str, list[Path]] = {p.name: [p] for p in SYSTEMD_DIR.glob("*.service")}
    for d in SYSTEMD_DIR.glob("*.service.d"):
        files[d.name[: -len(".d")]] = sorted(d.glob("*.conf"))
    return {
        name: paths
        for name, paths in sorted(files.items())
        if any(value_for(p.read_text(encoding="utf-8"), "Restart") for p in paths)
    }


def _tables(markdown: str) -> list[list[dict[str, str]]]:
    tables: list[list[dict[str, str]]] = []
    header: list[str] | None = None
    for line in markdown.splitlines() + [""]:
        if not line.startswith("|"):
            header = None
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if header is None:
            header = cells
            tables.append([])
        elif not set("".join(cells)) <= set("-: "):
            tables[-1].append(dict(zip(header, cells)))
    return tables


def _roster() -> tuple[dict[str, dict[str, str]], dict[str, tuple[str, set[str]]]]:
    """(class -> its values, unit -> (class, the keys it owns))."""
    classes: dict[str, dict[str, str]] = {}
    members: dict[str, tuple[str, set[str]]] = {}
    for table in _tables(ROSTER.read_text(encoding="utf-8")):
        for row in table:
            if "RestartSec" in row:
                classes[row["Class"].strip("`")] = row
            elif "Class" in row and "Unit" in row:
                unit = re.search(r"`([^`]+\.service)`", row["Unit"])
                assert unit, row["Unit"]
                name, _, own = row["Class"].replace("`", "").partition(";")
                keys = {k.strip() for k in own.strip().removeprefix("own").split(",")}
                members[unit.group(1)] = (name.strip(), keys - {""})
    return classes, members


UNITS = _restarting_units()


def test_the_roster_lists_exactly_the_units_that_restart():
    _, members = _roster()

    assert sorted(members) == sorted(UNITS)


@pytest.mark.parametrize("unit", sorted(UNITS))
def test_unit_matches_its_restart_class(unit):
    classes, members = _roster()
    class_name, owned = members[unit]
    assert owned <= set(_SECTION), owned
    want = classes[class_name]
    texts = [p.read_text(encoding="utf-8") for p in UNITS[unit]]
    text = "\n".join(texts)

    for key, section in _SECTION.items():
        got = _normal(key, text)
        expected = _normal(key, f"{key}={want[key]}")
        if key in owned:
            assert got != expected, (unit, key, "stale exception")
        else:
            assert got == expected, (unit, key, got, expected)
        for body in texts:
            current = None
            for line in body.splitlines():
                current = line if line.startswith("[") else current
                if line.partition("=")[0].strip() == key:
                    assert current == section, (unit, key, current)
    if _normal("StartLimitAction", text) == "reboot":
        # jasper-bootloop-guard discovers its units by this exact line.
        assert "\nStartLimitAction=reboot\n" in text, unit
