# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The commissioning SPL stop has ONE owner: the ``SafetyEnvelope`` default.
"""
from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

from jasper.active_speaker import commission_wiring, preset_binding, tone_plan
from jasper.active_speaker.crossover_preview import build_crossover_preview
from jasper.active_speaker.measurement_programs import SEAT_LEVEL, SPOT_LEVEL
from jasper.active_speaker.profile import (
    ActiveSpeakerConfigError, SafetyEnvelope, ramp_bound_db_spl, spl_raise_bound_db_spl,
)
from jasper.active_speaker.tone_plan import load_active_speaker_preset
from tests.active_speaker_fixtures import (
    mono_output_topology,
    standard_design_draft,
)
from tests.test_active_speaker_local_subwoofer import _passive_1way_sub_topology_fc

_REPO = Path(__file__).resolve().parent.parent
_JASPER = _REPO / "jasper"
_PRESETS = _JASPER / "active_speaker" / "presets"

# The ruled stop. Sourced from the dataclass rather than restated as a literal,
# because a literal here would be the very defect this file exists to catch.
RULED_STOP_DB_SPL = SafetyEnvelope().max_commissioning_level_db_spl

_STOP_KWARG = "max_commissioning_level_db_spl"


def _restating_sites(tree: ast.AST) -> list[int]:
    """Line numbers of ``SafetyEnvelope(...)`` calls that could set the stop.
    """
    lines: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else (
            func.id if isinstance(func, ast.Name) else None
        )
        if name != "SafetyEnvelope":
            continue
        names_the_stop = any(kw.arg == _STOP_KWARG for kw in node.keywords)
        splats = any(kw.arg is None for kw in node.keywords)
        if names_the_stop or splats or node.args:
            lines.append(node.lineno)
    return lines


@pytest.mark.parametrize("legacy", [
    {},
    {"initial_sweep_level_db_spl": 55.0, "escalation_step_db": 1.0},
])
def test_the_ruled_stop_is_the_dataclass_default(legacy: dict) -> None:
    """The ruling in one assertion, so a silent default change is loud."""
    assert RULED_STOP_DB_SPL == 85.0
    assert SafetyEnvelope.from_mapping(legacy) == SafetyEnvelope()
    assert not legacy.keys() & SafetyEnvelope.from_mapping(legacy).to_dict().keys()
    # The ruled value is the validated ceiling, not an arbitrary number.
    SafetyEnvelope(max_commissioning_level_db_spl=85.0).validate()
    with pytest.raises(ActiveSpeakerConfigError):
        SafetyEnvelope(max_commissioning_level_db_spl=85.1).validate()


def test_no_production_site_restates_the_commissioning_stop() -> None:
    """No module under ``jasper/`` passes the stop to ``SafetyEnvelope(...)``.
    """
    offenders: dict[str, list[int]] = {}
    for path in sorted(_JASPER.rglob("*.py")):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError:  # pragma: no cover - a parse failure is another test's job
            continue
        lines = _restating_sites(tree)
        if lines:
            offenders[str(path.relative_to(_REPO))] = lines

    assert offenders == {}, (
        f"{_STOP_KWARG} is restated at {offenders}. The stop rides the "
        "SafetyEnvelope dataclass default (owner ruling 2026-08-23); delete "
        "the kwarg rather than setting it at a construction site."
    )


def test_every_bundled_preset_declares_the_ruled_stop() -> None:
    """Every shipped preset states the ruled stop — no per-preset asymmetry.

    Floor: whatever is under ``jasper/active_speaker/presets/``.
    """
    declared = {
        path.name: json.loads(path.read_text(encoding="utf-8"))["safety"][_STOP_KWARG]
        for path in sorted(_PRESETS.glob("*.json"))
    }

    assert declared == {
        "bc_de250_dayton_e150he44_v1.json": 85,
        "epique_e150he44_eminence_f110m8_safe_v1.json": 85,
    }


def test_preview_compiled_preset_rides_the_ruled_stop() -> None:
    """Arm 2 of the resolve chain: a compiled crossover preview."""
    topology = mono_output_topology()
    preview = build_crossover_preview(
        standard_design_draft(topology)
    )

    preset, issues, _gates = preset_binding.compile_preset_from_crossover_preview(
        topology, preview
    )

    assert [i for i in issues if i.get("severity") == "blocker"] == []
    assert preset is not None
    assert preset.safety.max_commissioning_level_db_spl == RULED_STOP_DB_SPL


def test_passive_sub_preset_rides_the_ruled_stop() -> None:
    """The sibling compile site (passive mains + local sub) rides it too."""
    preset, issues, _gates = preset_binding.build_passive_mains_preset(
        _passive_1way_sub_topology_fc(120.0)
    )

    assert [i for i in issues if i.get("severity") == "blocker"] == []
    assert preset is not None
    assert preset.safety.max_commissioning_level_db_spl == RULED_STOP_DB_SPL


def test_capture_preset_bundled_fallback_arm_yields_the_ruled_stop(
    monkeypatch,
) -> None:
    """Arm 3: no ready preview, so the bundled preset answers.
    """
    monkeypatch.delenv("JASPER_ACTIVE_SPEAKER_PRESET", raising=False)
    monkeypatch.setattr(
        commission_wiring, "resolve_commission_inputs", lambda: (None, None)
    )

    preset = commission_wiring.resolve_capture_preset(mono_output_topology())

    assert preset.preset_id == "epique-e150he44-eminence-f110m8-safe-v1"
    assert preset.safety.max_commissioning_level_db_spl == RULED_STOP_DB_SPL
    # The bundled default IS the file the fallback arm loads.
    assert (
        tone_plan.DEFAULT_PRESET_RESOURCE
        == "presets/epique_e150he44_eminence_f110m8_safe_v1.json"
    )


def test_capture_preset_explicit_arm_passes_its_presets_stop_through(
    monkeypatch,
) -> None:
    """Arm 1 is a pass-through: it yields whatever preset it is handed.
    """
    explicit = load_active_speaker_preset()
    monkeypatch.setattr(
        commission_wiring, "resolve_commission_inputs", lambda: (explicit, None)
    )

    preset = commission_wiring.resolve_capture_preset(mono_output_topology())

    assert preset is explicit
    assert preset.safety.max_commissioning_level_db_spl == RULED_STOP_DB_SPL


@pytest.mark.parametrize("level,bound", [(SPOT_LEVEL, spl_raise_bound_db_spl), (SEAT_LEVEL, ramp_bound_db_spl)],
                         ids=["first-spot", "first-seat-spot"])
def test_a_run_level_lands_under_its_bound_at_the_ruled_stop(level, bound) -> None:
    """A first spot lands at most on the admission bound under the stop, and a first
    seat spot at most on the ramp bound, so a later seat spot has room (ADR-0403 §4)."""
    assert level.target_db_spl + level.tolerance_db <= bound(RULED_STOP_DB_SPL)


def test_the_ruled_stop_sets_both_bounds() -> None:
    """A narrowed margin fails here; a raised target fails the pin above."""
    assert (ramp_bound_db_spl(RULED_STOP_DB_SPL), spl_raise_bound_db_spl(RULED_STOP_DB_SPL)) == (76.0, 82.0)
