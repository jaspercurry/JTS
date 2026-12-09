# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Contract: one owner for the room band edge (issue #1787, RC1).
"""
from __future__ import annotations

import ast
import inspect
from pathlib import Path

import pytest

from jasper.active_speaker import flat_spec
from jasper.audio_measurement import peq, room_boundary, snr_policy

REPO_ROOT = Path(__file__).resolve().parents[1]


def _imported_module(path: Path, node: ast.ImportFrom) -> str:
    """The absolute dotted name an ``ImportFrom`` names, relative ones included.
    """
    if node.level == 0:
        return node.module or ""
    package = path.relative_to(REPO_ROOT).with_suffix("").parts[:-1]
    base = package[: len(package) - node.level + 1]
    return ".".join([*base, *([node.module] if node.module else [])])


#: The imports a row still admits, and why each one is not yet removable.
#: Keyed by package, then by the importing file; an entry is a promise that the
#: symbol genuinely belongs to the front end it is reached in, not a parking
#: space. Removing one is the work; adding one owes the row's own argument.
BOUNDARY_ALLOWLIST: dict[str, dict[str, frozenset[str]]] = {}


def _upward_imports(
    package: str, forbidden: tuple[tuple[str, ...], ...]
) -> tuple[list[str], set[tuple[str, str]]]:
    """Sites in ``package`` importing under a ``forbidden`` prefix, plus the
    allowlist entries those sites used.
    """
    allowed = BOUNDARY_ALLOWLIST.get(package, {})
    offenders: list[str] = []
    used: set[tuple[str, str]] = set()
    for path in sorted((REPO_ROOT / package).rglob("*.py")):
        rel = str(path.relative_to(REPO_ROOT))
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                module = _imported_module(path, node)
                names = [module]
                # A from-list inside a restricted module may name ordinary symbols.
                if tuple(module.split(".")[:2]) not in forbidden:
                    names.extend(f"{module}.{alias.name}" for alias in node.names)
            for name in names:
                if tuple(name.split(".")[:2]) not in forbidden:
                    continue
                if name in allowed.get(rel, frozenset()):
                    used.add((rel, name))
                    continue
                offenders.append(f"{rel}:{node.lineno}: imports {name}")
    return offenders, used


@pytest.mark.parametrize(
    "source,offender_count,uses_allowlist",
    [
        ("import jasper.active_speaker", 1, False),
        ("def probe():\n    import jasper.active_speaker", 1, False),
        ("from jasper.active_speaker import flat_spec", 1, False),
        ("from ..active_speaker import flat_spec", 1, False),
        ("from jasper import active_speaker as engine", 1, False),
        ("from .. import active_speaker", 1, False),
        ("import jasper.active_speaker.runtime_contract as contract", 0, True),
        ("from jasper.active_speaker.runtime_contract import DriverRuntimeContract", 0, True),
        ("from ..active_speaker.runtime_contract import DriverRuntimeContract, Caps", 0, True),
        ("from jasper.active_speaker.runtime_contract import *", 0, True),
        ("from jasper import audio_measurement", 0, False),
        ("from ..audio_measurement import active_speaker", 0, False),
        ("from jasper import __version__", 0, False),
    ],
)
def test_upward_import_forms(tmp_path, monkeypatch, source, offender_count, uses_allowlist):
    """The scanner's own form coverage, on a synthetic package.
    """
    relative = "jasper/probe/leaf.py"
    path = tmp_path / relative
    path.parent.mkdir(parents=True)
    path.write_text(source, encoding="utf-8")
    monkeypatch.setattr(f"{__name__}.REPO_ROOT", tmp_path)
    monkeypatch.setitem(
        BOUNDARY_ALLOWLIST,
        "jasper/probe",
        {relative: frozenset({"jasper.active_speaker.runtime_contract"})},
    )

    offenders, used = _upward_imports("jasper/probe", (("jasper", "active_speaker"),))

    assert len(offenders) == offender_count
    assert used == (
        {(relative, "jasper.active_speaker.runtime_contract")} if uses_allowlist else set()
    )


def test_clamp_bounds_and_spec_edge_are_the_ssots_values():
    """Co-ownership (plan D3 requirement 2).
    """
    assert room_boundary.GATED_SPEC_LOWER_EDGE_HZ == 250.0
    assert room_boundary.ROOM_BOUNDARY_DEFAULT_HZ == 350.0
    assert room_boundary.ROOM_BOUNDARY_MIN_HZ == 250.0
    assert room_boundary.ROOM_BOUNDARY_MAX_HZ == 500.0

    # flat_spec consumes the edge rather than re-declaring it.
    assert flat_spec.SPEC_BANDS[0][0] == room_boundary.GATED_SPEC_LOWER_EDGE_HZ
    assert flat_spec.REFERENCE_BAND_HZ[0] == room_boundary.GATED_SPEC_LOWER_EDGE_HZ


#: Package edges the tuning layers may not have, and why each one matters.
PACKAGE_BOUNDARIES: tuple[tuple[str, tuple[tuple[str, ...], ...], str], ...] = (
    (
        "jasper/audio_measurement",
        (("jasper", "active_speaker"), ("jasper", "cli")),
        "that is what makes it a valid home for the boundary SSOT",
    ),
    (
        "jasper/active_speaker",
        (("jasper", "web"), ("jasper", "cli")),
        "web/cli are front ends; the engine must not reach up into either",
    ),
    (
        "jasper/cli",
        (("jasper", "web"),),
        "the CLI is a front end beside the wizard, not a client of one",
    ),
)


@pytest.mark.parametrize(
    "package,forbidden,why",
    PACKAGE_BOUNDARIES,
    ids=[row[0] for row in PACKAGE_BOUNDARIES],
)
def test_package_boundary_holds(package, forbidden, why):
    """The invariant the SSOT's placement rests on (room_boundary's docstring).
    """
    offenders, used = _upward_imports(package, forbidden)
    assert not offenders, (
        f"{package} must not import "
        + " or ".join(".".join(prefix) for prefix in forbidden)
        + f" — {why}:\n"
        + "\n".join(offenders)
    )
    # An allowlist entry nobody imports pre-authorizes the very edge this row
    # exists to catch, so the row stays pinned at exactly the state it was left.
    stale = {
        (rel, name)
        for rel, names in BOUNDARY_ALLOWLIST.get(package, {}).items()
        for name in names
    } - used
    assert not stale, (
        f"{package}: allowlist entries no longer imported — delete them:\n"
        + "\n".join(f"{rel}: {name}" for rel, name in sorted(stale))
    )


def test_crossover_v2_imports_no_web_front_end():
    """The other half of the truth layer's membership.
    """
    offenders, _used = _upward_imports(
        "jasper/active_speaker/crossover_v2", (("jasper", "web"),)
    )
    assert not offenders, (
        "jasper/active_speaker/crossover_v2 must not import jasper.web — the "
        "dependency runs the other way, and that is what makes it part of the "
        "truth layer rather than part of the wizard:\n" + "\n".join(offenders)
    )


def test_the_documented_relation_between_the_two_edges_holds():
    """The room ceiling may never be clamped below the gated spec's edge.
    """
    assert room_boundary.ROOM_BOUNDARY_MIN_HZ >= room_boundary.GATED_SPEC_LOWER_EDGE_HZ
    assert room_boundary.ROOM_BOUNDARY_MAX_HZ > room_boundary.ROOM_BOUNDARY_MIN_HZ
    assert (
        room_boundary.ROOM_BOUNDARY_MIN_HZ
        <= room_boundary.ROOM_BOUNDARY_DEFAULT_HZ
        <= room_boundary.ROOM_BOUNDARY_MAX_HZ
    )


def test_every_routed_site_resolves_to_the_ssot_today():
    """Behaviour-identical: RC1 moved ownership, not values."""
    default = room_boundary.ROOM_BOUNDARY_DEFAULT_HZ

    assert inspect.signature(peq.design_peq).parameters["f_high"].default == default


# ---------------------------------------------------------------------------
# The deliberate non-mover.
# ---------------------------------------------------------------------------


def test_snr_band_tables_keep_their_static_edge():
    """TRAP GUARD (plan: "the one that must NOT move").
    """
    assert snr_policy.SNR_BANDS_HZ == (
        ("sub_bass", 20.0, 80.0),
        ("bass", 80.0, 160.0),
        ("upper_bass", 160.0, 350.0),
        ("transition", 350.0, 1000.0),
    )
    # The existing cross-instrument pins still hold.
    assert snr_policy.CROSSOVER_SNR_BANDS_HZ[:4] == snr_policy.SNR_BANDS_HZ
