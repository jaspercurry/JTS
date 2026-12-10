#!/usr/bin/env python3
# Owns the generated blocks of the installed tuning docs.

# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Render the installed tuning docs' generated blocks from their owners.

See ADR-0204 and ADR-0393 for the CLI menu and ADR-0181 for one owner per fact.

Usage::

    PYTHONPATH=. .venv/bin/python scripts/generate-tuning-tool-menu.py          # write
    PYTHONPATH=. .venv/bin/python scripts/generate-tuning-tool-menu.py --check  # verify; exit 1 on drift
"""
from __future__ import annotations

import argparse
import importlib
import json
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any, cast

from jasper.active_speaker.round_view_artifacts import CATALOG, CatalogRow

ROOT = Path(__file__).resolve().parents[1]
RUNBOOK = ROOT / "docs" / "tuning-operator-runbook.md"
PLAYBOOK = ROOT / "docs" / "tuning-playbook.md"
BOUNDS_BEGIN = "<!-- BOUNDS_BEGIN -->"
BOUNDS_END = "<!-- BOUNDS_END -->"

BOUND_OWNERS = {
    "contract": "jasper.active_speaker.crossover_v2.prescription_contract:prescription_contracts()",
    "driver": "jasper.active_speaker.crossover_v2.driver_prescription:driver_prescription_response_format()",
    "blend": "jasper.active_speaker.crossover_v2.blend_prescription:prescription_response_format()",
    "room": "jasper.audio_measurement.room_limits",
    "alignment": "jasper.audio_measurement.program_analysis.model",
    "timing": "jasper.audio_measurement.program_analysis.response",
    "quality": "jasper.audio_measurement.quality_model",
    "safety": "jasper.active_speaker.profile",
    "gating": "jasper.audio_measurement.gating",
}

BOUND_SOURCES = {
    "Speaker": (
        ("driver.passband", "Hz", "contract.speaker.driver.bounds.passbands_hz"),
        ("driver.chain_scope", "rule", "contract.speaker.driver.bounds.chain_scope"),
        ("driver.trim_pin_scope", "rule", "contract.speaker.driver.bounds.trim_pin_scope"),
        ("driver.shape.freq", "Hz", "contract.speaker.driver.bounds.freq_hz"),
        ("driver.shape.Q", "Q", "contract.speaker.driver.bounds.q_range"),
        ("driver.advisory.boost_Q_max", "Q", "contract.speaker.driver.advisory_thresholds.q_max_boost"),
        ("driver.boost_headroom_rule", "dB", "contract.speaker.driver.bounds.boost_headroom_rule"),
        ("driver.cut_rule", "rule", "driver.bounds.cuts_are_free"),
        ("driver.advisory.filters_per_role", "count",
         "contract.speaker.driver.advisory_thresholds.max_filters_per_role"),
        ("driver.shelf_rule", "rule", "contract.speaker.driver.bounds.shelf_rule"),
        ("driver.shelf_Q", "Q", "contract.speaker.driver.bounds.shelf_q"),
        ("driver.boost_gain_below_protection_floor", "dB, octaves",
         "contract.speaker.driver.bounds.boost_gain_below_protection_floor"),
        ("driver.declared_tilt", "dB/octave", "contract.speaker.driver.schema.properties.declared_tilt_db_per_octave"),
        ("blend.shape.freq", "Hz", "contract.speaker.blend.bounds.freq_hz"),
        ("blend.shape.Q", "Q", "contract.speaker.blend.bounds.q_range"),
        ("blend.advisory.passband", "Hz", "contract.speaker.blend.advisory_thresholds.band_hz"),
        ("blend.gain_max", "dB", "contract.speaker.blend.bounds.max_gain_db"),
        ("blend.cut_rule", "rule", "blend.bounds.cuts_are_free"),
        ("blend.advisory.filters", "count", "contract.speaker.blend.advisory_thresholds.max_filters"),
        ("blend.filter_type", "type", "contract.speaker.blend.schema.properties.filters.items.properties.biquad_type.const"),
        ("blend.boost_route", "rule", "contract.speaker.blend.bounds.boost_route"),
        ("alignment.lobe", "us", "timing.half_period_us"),
        ("alignment.lobe_applies_to", "us", "contract.speaker.alignment.bounds.lobe_applies_to"),
        ("alignment.SNR_floor", "dB", "quality.DRIVER.alignment_snr_ok_db"),
        ("alignment.SPL_raise_margin", "dB", "safety.SPL_RAISE_MARGIN_DB"),
        ("gate.trusted_floor_multiplier", "cycles", "gating.TRUSTED_FLOOR_MULTIPLIER"),
    ),
    "Room": (
        ("shape.freq", "Hz", "contract.room.bounds.freq_hz"),
        ("shape.Q", "Q", "contract.room.bounds.q_range"),
        ("ceiling", "Hz", "contract.room.bounds.ceiling_hz"),
        ("filter_type", "type", "contract.room.schema.properties.sides.additionalProperties.items.properties.biquad_type.const"),
        ("advisory.passband", "Hz", "contract.room.advisory_thresholds.band_hz"),
        ("advisory.floor", "Hz", "room.ROOM_FLOOR_HZ"),
        ("advisory.Q", "Q", "contract.room.advisory_thresholds.q_range"),
        ("advisory.filter_boost_max", "dB", "contract.room.advisory_thresholds.max_filter_boost_db"),
        ("advisory.total_boost_max", "dB", "contract.room.advisory_thresholds.max_total_boost_db"),
        ("advisory.filters_per_side", "count", "contract.room.advisory_thresholds.max_filters_per_side"),
        ("advisory.composed_tolerance", "dB", "contract.room.advisory_thresholds.composed_tolerance_db"),
        ("advisory.boost_dip_max", "dB", "room.ROOM_BOOST_MAX_DIP_DB"),
        ("advisory.boost_dip_min", "dB", "room.ROOM_BOOST_MIN_DIP_DB"),
        ("advisory.boost_positions_min", "count", "room.ROOM_BOOST_MIN_POSITIONS"),
        ("advisory.boost_presence_min", "fraction", "room.ROOM_BOOST_PRESENCE_MIN_FRACTION"),
        ("advisory.boost_depth_agreement", "dB", "room.ROOM_BOOST_DEPTH_AGREEMENT_DB"),
        ("advisory.boost_width_min", "octaves", "room.ROOM_BOOST_MIN_WIDTH_OCTAVES"),
        ("advisory.taper", "octaves", "room.ROOM_TAPER_OCTAVES"),
        ("disclosure.cut_floor_before_spread_and_taper", "dB", "room.ROOM_MAX_CUT_DB"),
        ("disclosure.spread_tolerance", "dB", "room.TOLERABLE_STD_DB"),
    ),
    "Bass": (
        ("detector_lowpass", "Hz", "contract.bass.schema.properties.detector_lowpass_hz"),
        ("compressor_threshold", "dBFS", "contract.bass.schema.properties.compressor_threshold_dbfs"),
        ("compressor_factor", "ratio", "contract.bass.schema.properties.compressor_factor"),
        ("compressor_attack", "s", "contract.bass.schema.properties.compressor_attack_s"),
        ("compressor_release", "s", "contract.bass.schema.properties.compressor_release_s"),
        ("delta_highpass", "Hz", "contract.bass.schema.properties.delta_highpass_hz"),
        ("delta_highpass_exclusive_upper", "field", "contract.bass.bounds.delta_highpass_hz_exclusive_upper_field"),
        ("linkwitz_transform", "Hz, Q", "contract.bass.schema.properties.linkwitz_transform.properties"),
        ("linkwitz_transform_rules", "rule", "contract.bass.bounds.linkwitz_transform"),
        ("advisory.ranges", "Hz, dBFS, ratio, s, Q", "contract.bass.advisory_thresholds"),
        ("charged_layers", "layers", "contract.bass.shared_headroom.charged_layers"),
        ("uncharged_layers", "layers", "contract.bass.shared_headroom.uncharged_layers"),
    ),
    "Rear": (
        ("document_section", "field", "contract.rear.document_section"),
        ("case", "field", "contract.rear.case"),
        ("mode", "field", "contract.rear.mode"),
        ("freq_hz_upper_bound_rule", "rule", "contract.rear.bounds.freq_hz_upper_bound_rule"),
        ("max_filters_per_chain", "count", "contract.rear.bounds.max_filters_per_chain"),
        ("chain_gain_db", "dB", "contract.rear.bounds.chain_gain_db"),
        ("chain_gain_rule", "rule", "contract.rear.bounds.chain_gain_rule"),
        ("resonant_Q_max", "Q", "contract.rear.bounds.resonant_q_max"),
        ("allpass_Q_max", "Q", "contract.rear.bounds.allpass_q_max"),
        ("combo_order_max", "count", "contract.rear.bounds.combo_order_max"),
        ("biquad_kinds", "type", "contract.rear.bounds.biquad_kinds"),
        ("combo_kinds", "type", "contract.rear.bounds.combo_kinds"),
        ("gain_kinds", "type", "contract.rear.bounds.gain_kinds"),
        ("gain_rule", "rule", "contract.rear.bounds.gain_rule"),
        ("emitted_delay_rule", "rule", "contract.rear.bounds.emitted_delay_rule"),
        ("branch_delay_is_not_acoustic_delay", "rule", "contract.rear.bounds.branch_delay_is_not_acoustic_delay"),
        ("stage_kinds", "type", "contract.rear.bounds.stage_kinds"),
        ("boundary_correction_rule", "rule", "contract.rear.bounds.boundary_correction_rule"),
        ("comparison_scope", "rule", "contract.rear.bounds.comparison_scope"),
        ("rear_muted_reference", "rule", "contract.rear.bounds.rear_muted_reference"),
        ("inheritance_rule", "rule", "contract.rear.bounds.inheritance_rule"),
    ),
}


def _source_value(owner: str) -> Any:
    module, _, path = owner.partition(":")
    value = importlib.import_module(module)
    for name in path.split(".") if path else ():
        call = name.endswith("()")
        value = getattr(value, name.removesuffix("()"))
        if call:
            value = value()
    return value


def render_bounds() -> str:
    owners = {name: _source_value(source) for name, source in BOUND_OWNERS.items()}
    lines = [BOUNDS_BEGIN, "```text"]
    lines.extend(f"{name} = {source}" for name, source in BOUND_OWNERS.items())
    for program, entries in BOUND_SOURCES.items():
        lines += ["", program, "| Name | Value | Unit | Constant or function field |", "|---|---|---|---|"]
        for name, unit, source in entries:
            owner, *keys = source.split(".")
            value = owners[owner]
            for key in keys:
                value = value[key] if isinstance(value, Mapping) else getattr(value, key)
            rendered = (f"{value.__name__}(fc_hz)" if callable(value) else
                        json.dumps(value, ensure_ascii=False, separators=(",", ":")))
            rendered = rendered.replace("—", "--").replace("|", "\\|")
            lines.append(f"| {name} | {rendered} | {unit} | {source} |")
    return "\n".join([*lines, "```", BOUNDS_END])

BEGIN_MARKER = (
    "<!-- BEGIN GENERATED TOOL MENU "
    "(scripts/generate-tuning-tool-menu.py -- do not hand-edit) -->"
)
END_MARKER = "<!-- END GENERATED TOOL MENU -->"

# The tuning tools this table covers: the [project.scripts] entries from
# pyproject.toml that docs/tuning-operator-runbook.md's tool menu names, in
# the happy path's own order. Widening this list is a deliberate edit, not
# something the generator infers.
TUNING_TOOL_MODULES: tuple[str, ...] = (
    "jasper.cli.basic_profile",
    "jasper.cli.mic_calibration",
    "jasper.cli.angle_capture",
    "jasper.cli.crossover_prescriber",
    "jasper.cli.round",
    "jasper.cli.tune",
    "jasper.cli.audition",
    "jasper.cli.declare_geometry",
)


def _subcommand_names(parser: argparse.ArgumentParser) -> tuple[str, ...]:
    """Subcommand names, in the order ``add_parser`` added them.

    No public argparse API names this; ``format_usage`` walks the same
    private ``_subparsers`` action to build the ``{a,b,c}`` usage group this
    reads instead of re-parsing.
    """
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return tuple(action.choices)
    return ()


def _catalogued(prog: str, name: str, verb: argparse.ArgumentParser) -> bool:
    """A catalog row calls this verb as is, or with the option it cannot run without."""
    calls = [tuple(command.split()) for command in CATALOG]
    required = any(action.required and action.option_strings for action in verb._actions)
    return (prog, name) in calls or (required and any(call[:2] == (prog, name) for call in calls))


def _tool_row(module_name: str) -> str:
    """One CLI, naming only the verbs with no catalog line of their own."""
    module = importlib.import_module(module_name)
    parser = module.build_parser()
    verbs = next((action.choices for action in parser._actions if isinstance(action, argparse._SubParsersAction)), {})
    subcommands = [name for name, verb in verbs.items() if not _catalogued(parser.prog, name, verb)]
    tool = parser.prog + (" " + "\\|".join(subcommands) if subcommands else "")
    description = " ".join((parser.description or "").split())
    where = Path(cast(str, module.__file__)).resolve().relative_to(ROOT)
    return f"| `{tool}` | {description} | {module.AUTHORITY_TIER} | `{where}` |"


def _catalog_line(command: str, row: CatalogRow) -> str:
    """One catalog row: the call, what it answers and needs, what it reads, and whose rounds."""
    cells = (f"`{' '.join((command, *row.argv))}`", row.question, row.needs, row.reads, ", ".join(row.programs) or "all")
    return "| " + " | ".join(cell.replace("|", "\\|") for cell in cells) + " |"


def render_table() -> str:
    header = "| Tool | Does | Authority | Where |\n|---|---|---|---|"
    rows = "\n".join(_tool_row(name) for name in TUNING_TOOL_MODULES)
    catalog = "\n".join(_catalog_line(command, row) for command, row in CATALOG.items())
    return (f"{BEGIN_MARKER}\n{header}\n{rows}\n\n| Tool | Answers | Needs | Reads | Programs |\n"
            f"|---|---|---|---|---|\n{catalog}\n{END_MARKER}")


def _spliced(text: str, begin: str, end_marker: str, generated: str) -> str:
    """``text`` with the region between the markers replaced by ``generated``.

    Raises ``ValueError`` (uncaught, by design) if either marker is missing
    or out of order -- a generator that silently no-ops on a moved/deleted
    marker would let the runbook's committed table drift unnoticed, which is
    the exact failure this generator exists to close.
    """
    start = text.index(begin)
    end = text.index(end_marker, start) + len(end_marker)
    return text[:start] + generated + text[end:]


def spliced(text: str, generated: str) -> str:
    return _spliced(text, BEGIN_MARKER, END_MARKER, generated)


def render_document(text: str) -> str:
    return spliced(text, render_table())


def render_playbook(text: str) -> str:
    return _spliced(text, BOUNDS_BEGIN, BOUNDS_END, render_bounds())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--check", action="store_true",
        help="verify both installed docs match their regenerated blocks; "
             "write nothing, exit 1 on drift",
    )
    args = parser.parse_args(argv)

    stale = False
    for path, render in ((RUNBOOK, render_document), (PLAYBOOK, render_playbook)):
        current = path.read_text(encoding="utf-8")
        updated = render(current)
        if args.check and updated != current:
            stale = True
            print(
                f"error: {path} generated content is stale -- re-run "
                "scripts/generate-tuning-tool-menu.py without --check",
                file=sys.stderr,
            )
        elif not args.check and updated != current:
            path.write_text(updated, encoding="utf-8")
    return int(stale)


if __name__ == "__main__":
    raise SystemExit(main())
