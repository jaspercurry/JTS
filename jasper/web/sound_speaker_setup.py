# SPDX-FileCopyrightText: 2026 Jasper Curry
# SPDX-License-Identifier: Apache-2.0

"""The speaker page's read model and draft operations; audio has its own apply door."""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any, Mapping, TypedDict

from jasper.active_speaker.rounds import setup_steps
from jasper.active_speaker.declaration import draft as declaration_draft
from jasper.active_speaker.declaration.driver_fields import MINIMUM_CROSSOVER_LABEL
from jasper.active_speaker.declaration.draft_inputs import drivers_by_target, resolve_design_inputs
from jasper.active_speaker.declaration.driver_pad import PAD_KINDS
from jasper.active_speaker.declaration.driver_safety import (
    build_driver_research_context, driver_research_targets, SUPPORTED_ENCLOSURE_KINDS,
)
from jasper.active_speaker.declaration.research_prompt import build_driver_research_prompt
from jasper.active_speaker.declaration.installation import INSTALLATION_FIELDS
from jasper.active_speaker.declaration.level_trim import declared_driver_gains
from jasper.active_speaker.plan.programs import PURPOSE_SPEAKER, program_entries, programs_for_topology
from jasper.active_speaker.graph.output_contract import topology_rear_cabinets
from jasper.audio_measurement.evidence_reasons import is_available
from jasper.output.speaker_layout import physical_target_id
from jasper.output.topology import OutputTopologyError
from jasper.output.topology_store import load_output_topology, load_output_topology_strict
from jasper.active_speaker.declaration.layout import build_speaker_layout, layout_choices
from jasper.platform.json_fields import CodedFieldError, issue


class SpeakerSetupView(TypedDict):
    kind: str
    stage: str
    layout: dict[str, Any]
    draft: dict[str, Any]
    base_preview: dict[str, Any]
    applied: dict[str, Any]
    programs: list[dict[str, Any]]
    geometry: dict[str, Any]
    cardioid: dict[str, Any] | None
    issues: list[dict[str, Any]]


DRIVER_FIELDS = {
    "nominal_impedance_ohm": "Nominal impedance (ohms)",
    "sensitivity_db_2v83_1m": "Sensitivity (dB at 2.83 V / 1 m)",
    "recommended_highpass_hz": MINIMUM_CROSSOVER_LABEL,
    "recommended_highpass_slope_db_per_octave": "Minimum slope (dB/octave)",
    "recommended_lowpass_hz": "Maximum crossover (Hz)",
    "gain_offset_db": "Custom level trim (dB)",
}
DRIVER_STYLES = (
    ("dome_tweeter", "Dome tweeter"), ("compression_driver", "Compression driver"),
    ("amt_tweeter", "AMT tweeter"), ("ribbon_tweeter", "Ribbon tweeter"),
    ("planar_tweeter", "Planar tweeter"), ("supertweeter", "Supertweeter"),
)
#: Every field of the declared rig, in the units of ``jts-tune setup geometry``. The rig stores metres.
GEOMETRY_FIELDS = {
    "speaker_height_m": "Speaker height (m)",
    "mic_height_m": "Microphone height (m)",
    "distance_m": "Speaker to microphone (m)",
    "cabinet_back_wall_m": "Cabinet back to wall (mm)",
    "cabinet_depth_m": "Cabinet depth (mm)",
    "cabinet_width_m": "Cabinet width (mm)",
    "cabinet_height_m": "Cabinet height (mm)",
    "toe_in_degrees": "Toe-in (degrees)",
    "ceiling_height_m": "Ceiling height (m)",
    "side_wall_m": "Nearest side wall (m)",
}
MILLIMETRE_FIELDS = ("cabinet_back_wall_m", "cabinet_depth_m", "cabinet_width_m", "cabinet_height_m")


def _label(value: str) -> str:
    return value.replace("_", " ").capitalize()


def layout_view(topology) -> dict[str, Any]:
    outputs = topology.hardware.to_dict().get("outputs") or []
    return {"topology": topology.to_dict(), "choices": layout_choices(topology),
            "outputs": [{"value": output["index"], "label": output.get("human_label") or f"Output {output['index'] + 1}"}
                        for output in outputs] or
                       [{"value": index, "label": f"Output {index + 1}"}
                        for index in range(topology.hardware.physical_output_count)],
            "driver_styles": [{"value": key, "label": label} for key, label in DRIVER_STYLES]}


def preview_layout(raw: Mapping[str, Any]) -> dict[str, Any]:
    return layout_view(build_speaker_layout(load_output_topology(), raw))


def _research_refuses(research: Any) -> bool:
    try:
        declaration_draft.normalise_driver_research(research)
    except CodedFieldError:
        return True
    return False


def _geometry_view(topology) -> dict[str, Any]:
    """The declared rig, and the fields of it that this layout uses; an unreadable one opens with the values it
    still names (ADR-0388)."""
    from jasper.active_speaker.tune.rear_recipe import DECLARED_INPUTS  # lazy: numpy; sound_setup imports numpy-free
    from jasper.audio_measurement.geometry import rig  # lazy: numpy; sound_setup imports numpy-free

    cabinet = list(DECLARED_INPUTS) if topology_rear_cabinets(topology) else []
    placement = list(rig.PLACEMENT_FIELDS) if PURPOSE_SPEAKER in programs_for_topology(topology) else []
    # Only the rear recipe uses the cabinet's face. Only an echo gate uses the placement and the ceiling, and a
    # seat take has none (ADR-0400).
    unused = {*(() if cabinet else ("cabinet_width_m", "cabinet_height_m")),
              *(() if placement else (*rig.PLACEMENT_FIELDS, "ceiling_height_m"))}
    view: dict[str, Any] = {"fields": {name: label for name, label in GEOMETRY_FIELDS.items() if name not in unused},
                            "placement_fields": placement, "cabinet_fields": cabinet, "millimetre_fields": MILLIMETRE_FIELDS}
    declared, error = rig.read_declared_geometry(rig.DEFAULT_PATH)
    if error is not None:
        field = getattr(error, "field", None) or type(error).__name__
        return {**view, "values": getattr(error, "declared", {}),
                "issue": issue("blocker", rig.DECLARED_GEOMETRY_UNREADABLE,
                               f"The saved placement cannot be read ({field}). Enter it again, then save.")}
    return {**view, "values": declared.to_dict() if declared else {}}


def _cardioid_view(topology, profile: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Whether the applied ``profile`` plays the rear woofer, and whether a save would, or which sizes it lacks
    (ADR-0509); ``None`` when the speaker is not a cardioid."""
    from jasper.active_speaker.tune.rear_recipe import declared_rear  # lazy: numpy; sound_setup imports numpy-free
    from jasper.active_speaker.rounds.status import rear_basis_stale  # lazy: import cost
    from .sound_active_speaker import _applied_rear_reason  # lazy: existing reader of the applied rear

    declared = declared_rear(topology)
    if declared is None:
        return None
    rear = ((profile or {}).get("recomposition_snapshot") or {}).get("rear_calibration") or {}
    return {
        "applied": {"on": bool(rear) and not _applied_rear_reason(rear),
                    "source": (rear.get("basis") or {}).get("source"), "stale": rear_basis_stale(rear) is not None},
        "declared": {"on": is_available(declared),
                     "missing": [GEOMETRY_FIELDS[name] for name in (declared.get("detail") or {}).get("missing", ())]},
    }


def _share_cards(topology, targets: list[dict[str, Any]], manual: Mapping[str, Any]) -> None:
    """One card holds both sides of a pair while nothing that a person typed differs (ADR-0477): the right side names
    the card of the left one. A rear woofer names the card that fills what is left empty in its own."""
    by_id, rows = {target["target_id"]: target for target in targets}, drivers_by_target(manual)

    def typed(target: Mapping[str, Any]) -> tuple[Any, ...]:
        row = rows.get(target["target_id"], {})
        return (target["model"], target["driver_style"],
                {key: value for key, value in row.items() if key not in ("target_id", "role", "source")})

    left = next((group.id for group in topology.speaker_groups if group.kind == "left"), "")
    for group in topology.speaker_groups:
        for channel in group.channels:
            target = by_id.get(channel.target_id(group.id))
            card = by_id.get(physical_target_id(left, channel.role, channel.output_variant))
            front = by_id.get(physical_target_id(group.id, channel.role))
            if group.kind == "right" and target and card and typed(target) == typed(card):
                target["same_as"] = card["target_id"]
                card["label"] = target["label"].replace(group.label, "Both speakers", 1)
            elif channel.output_variant == "rear" and target and front:
                target["front"] = front.get("same_as") or front["target_id"]


def _layout_issues() -> list[dict[str, Any]]:
    """Why a speaker opens with no layout, when its stored one cannot be read."""
    try:
        load_output_topology_strict()
    except OutputTopologyError:
        return [issue("blocker", "output_topology_unreadable",
                      "The saved speaker layout could not be read. Choose the speaker type and the outputs again.")]
    return []


def _run_refusals(topology) -> list[dict[str, Any]]:
    """What the run door refuses in this declaration, each refusal before the driver issues it lists."""
    from jasper.active_speaker.plan.speaker_inputs import declaration_refusals  # lazy: refusal copy imports NumPy; sound_setup imports numpy-free

    profile = declaration_draft.load_design_draft(topology=topology).get("driver_safety_profile") or {}
    return [entry for refusal in declaration_refusals(profile)
            for entry in (issue("blocker", refusal.code, str(refusal)), *refusal.issues)]


def _programs(topology, layers, next_program: str | None = None) -> list[dict[str, Any]]:
    return [{**entry, "applied": layers[entry["id"]], "next": entry["id"] == next_program} for entry in program_entries(topology)]


def _normal_setup_view(topology, layers) -> SpeakerSetupView:
    """A normal speaker gets the whole signal: its page asks for the layout only (ADR-0485)."""
    from jasper.active_speaker.tune.applied import applied_previous, load_baseline_profile_state  # lazy: graph domain

    return {
        "kind": "normal", "stage": "tune", "layout": layout_view(topology),
        "draft": {"operator_inputs": {}, "manual_settings": {}, "targets": []},
        "base_preview": {},
        "applied": {"layers": layers, "has_previous": applied_previous(load_baseline_profile_state()) is not None},
        "programs": _programs(topology, layers), "geometry": _geometry_view(topology), "cardioid": None,
        "issues": [],
    }


def load_setup_view() -> SpeakerSetupView:
    from jasper.active_speaker.tune.applied import applied_layers, load_applied_baseline_profile_state  # lazy: graph domain
    from jasper.active_speaker.declaration.crossover_preview import build_crossover_preview  # lazy: graph domain

    topology = load_output_topology()
    profile = load_applied_baseline_profile_state()
    layers = applied_layers(profile)
    if topology.speaker_groups and PURPOSE_SPEAKER not in programs_for_topology(topology):
        return _normal_setup_view(topology, layers)
    draft = declaration_draft.load_design_draft(computed=False)
    refused: list[dict[str, Any]] = []
    try:
        coordinator = setup_steps.load_commissioning_view(topology)
    except CodedFieldError as exc:
        # A stored shape this build refuses still opens here, where it is fixed (#2902).
        declared = getattr(exc, "declared", None)
        refused = [{**issue("blocker", getattr(exc, "code", "invalid_design_draft"), str(exc)),
                    **({"declared": declared} if declared else {})}]
        coordinator = {"applied_profile": {}, "programs": ()}
    manual = resolve_design_inputs(topology, draft.get("manual_settings"), None)
    resolved = resolve_design_inputs(topology, manual, draft.get("driver_research"))
    preview = {} if refused else build_crossover_preview(draft)
    applied = coordinator["applied_profile"]
    models = (draft.get("operator_inputs") or {}).get("target_models") or {}
    facts = {driver["target_id"]: driver for driver in resolved["drivers"]}
    researchable = {target["target_id"] for target in driver_research_targets(topology)}
    targets = []
    for group in topology.speaker_groups:
        rear = any(channel.output_variant == "rear" for channel in group.channels)
        for channel in group.channels:
            target_id = channel.target_id(group.id)
            if target_id not in researchable:
                continue
            values = facts.get(target_id, {})
            name = ("Rear woofer" if channel.output_variant == "rear" else "Front woofer") if rear and channel.role == "woofer" else _label(channel.role)
            targets.append({"target_id": target_id, "role": channel.role,
                            "label": f"{group.label} · {name}", "driver_style": channel.driver_style,
                            "model": models.get(target_id) or values.get("model") or
                                     (draft.get("operator_inputs") or {}).get(channel.role, ""),
                            "values": values})
    _share_cards(topology, targets, manual)
    has_models = bool(targets) and all(target["model"] for target in targets)
    # A refused draft opens where its fix lives: a new import, or the driver cards (#2902).
    stage = ("layout" if not topology.speaker_groups else
             ("research" if _research_refuses(draft.get("driver_research")) else "details") if refused else
             "tune" if applied["stands"] else
             "details" if not has_models else "apply" if coordinator["driver_values"]["complete"] or draft.get("driver_research") or manual.get("crossover_candidates") else "research")
    prompt = ""
    if has_models:
        context = build_driver_research_context(topology, {**(draft.get("operator_inputs") or {}),
                    "target_models": {target["target_id"]: target["model"] for target in targets}}, draft.get("manual_settings"))
        prompt = build_driver_research_prompt(context)
    drivers = preview.get("drivers") or {}
    gains, provenance, _, _ = declared_driver_gains(tuple(drivers), drivers)
    crossovers = [crossover for group in preview.get("groups", []) for crossover in group["crossovers"]]
    issues = refused or [
        *(coordinator["review"]["issues"] if stage == "apply" else ()),
        *(_run_refusals(topology) if stage in ("apply", "tune") else ())]
    if any(crossover["status"] == "blocked" for crossover in crossovers):
        # The page shows the crossover's own issue, which says what is missing.
        issues = [entry for entry in issues if entry["code"] != "crossover_preview_not_ready"]
    return {
        "kind": "active", "stage": stage, "layout": layout_view(topology),
        "draft": {"operator_inputs": draft.get("operator_inputs") or {},
                  "manual_settings": manual,
                  "targets": targets, "resolved": resolved, "prompt": prompt,
                  "driver_fields": DRIVER_FIELDS, "installation_fields": INSTALLATION_FIELDS,
                  "enclosures": [{"value": kind, "label": _label(kind)} for kind in sorted(SUPPORTED_ENCLOSURE_KINDS)],
                  "pads": [{"value": kind, "label": "No resistor or L-pad" if kind == "none" else _label(kind)} for kind in PAD_KINDS]},
        "base_preview": {"crossovers": crossovers,
                         "trims": [{"role": role, "gain_db": gain, "source": "Custom" if provenance.get(role) == "operator_pinned" else "Estimated"}
                                   for role, gain in gains.items()]},
        "applied": {**applied, "layers": layers},
        "programs": _programs(topology, layers, coordinator.get("next_action", {}).get("program")),
        "geometry": _geometry_view(topology), "cardioid": _cardioid_view(topology, profile),
        # The save and the measurement door name one fact in the same words: a person reads it once.
        "issues": _layout_issues() if stage == "layout" else list({entry["message"]: entry for entry in issues}.values()),
    }


def save_details(raw: Mapping[str, Any]) -> dict[str, Any]:
    from .sound_active_speaker import _save_output_topology_payload  # lazy: existing topology operation owner

    topology = load_output_topology()
    prior = declaration_draft.load_design_draft(computed=False)
    inputs = declaration_draft.normalise_operator_inputs(raw.get("operator_inputs"))
    styles = raw.get("driver_styles") or {}
    changed = topology.to_dict()
    for group, group_data in zip(topology.speaker_groups, changed["speaker_groups"]):
        for channel, channel_data in zip(group.channels, group_data["channels"]):
            target = channel.target_id(group.id)
            if channel.role == "tweeter" and target in styles and (styles[target] or None) != channel.driver_style:
                channel_data["driver_style"] = styles[target] or None
    style_changed = changed != topology.to_dict()
    result = _save_output_topology_payload({"output_topology": changed}) if style_changed else {}
    topology = load_output_topology() if style_changed else topology
    def models(values):
        return {(group.id, channel.role, channel.output_variant):
                (values.get("target_models") or {}).get(channel.target_id(group.id)) or values.get(channel.role)
                for group in topology.speaker_groups for channel in group.channels}
    same_drivers = not style_changed and models(inputs) == models(prior.get("operator_inputs") or {})
    # Refused research is not in effect, and its refusal already asks for a new import (#2902).
    research = prior.get("driver_research") if same_drivers and not _research_refuses(prior.get("driver_research")) else None
    declaration_draft.save_design_draft(topology, driver_research=research,
                                  manual_settings=raw.get("manual_settings"), operator_inputs=raw.get("operator_inputs"))
    return result if (result.get("save") or {}).get("status") == "needs_attention" else {}


def import_research(raw: Mapping[str, Any]) -> None:
    text = raw.get("text")
    if not isinstance(text, str):
        raise ValueError("Paste the research result first.")
    fence = re.search(r"```(?:json)?\s*([\s\S]*?)```", text, re.IGNORECASE)
    try:
        research = json.loads(fence[1] if fence else text)
    except json.JSONDecodeError as exc:
        raise ValueError("The result is not valid JSON. Paste the complete result and try again.") from exc
    if not isinstance(research, dict):
        raise ValueError("The result is not a JSON object. Paste the complete result and try again.")
    topology = load_output_topology()
    prior = declaration_draft.load_design_draft(computed=False)
    declaration_draft.save_design_draft(topology, driver_research=research,
                                  manual_settings=prior.get("manual_settings"), operator_inputs=prior.get("operator_inputs"))


def update_setup(path: str, raw: Mapping[str, Any], *, camilla_factory) -> dict[str, Any]:
    from .sound_active_speaker import (  # lazy: HTTP adapters share existing operation owners
        _save_output_topology_payload, _reset_output_topology_payload,
        _active_speaker_baseline_profile_apply_payload,
    )

    result: dict[str, Any] = {}
    if path == "/setup/layout":
        return {"layout": preview_layout(raw)}
    if path == "/setup/save-layout":
        result = _save_output_topology_payload(dict(raw))
    elif path == "/setup/details":
        result = save_details(raw)
    elif path == "/setup/research":
        import_research(raw)
    elif path == "/setup/geometry":
        from jasper.audio_measurement.geometry import rig  # lazy: numpy; sound_setup imports numpy-free

        # A form posts the fields a person changed, a cleared one as null; `jts-tune` can store others meanwhile.
        stored = _geometry_view(load_output_topology())["values"]
        try:
            rig.DeclaredGeometry.from_dict({**stored, **raw}).save(rig.DEFAULT_PATH)
        except rig.GeometryFieldError as exc:
            if exc.limits is None:
                raise
            lowest, highest = (limit * (1000 if exc.field in MILLIMETRE_FIELDS else 1) for limit in exc.limits)
            raise ValueError(f"{GEOMETRY_FIELDS[exc.field]} must be from {lowest:g} to {highest:g}.") from exc
    elif path == "/setup/apply":
        from jasper.active_speaker.tune.base import candidate_from_design_draft  # lazy: graph compilation

        topology = load_output_topology()
        candidate = candidate_from_design_draft(topology, declaration_draft.load_design_draft(topology=topology))
        result = asyncio.run(_active_speaker_baseline_profile_apply_payload(candidate=candidate, camilla_factory=camilla_factory))
    elif path == "/setup/reset":
        from .correction_crossover_v2_state import reset_v2_journey_state  # lazy: import cost on the socket-activated sound host's start

        result = _reset_output_topology_payload(raw)
        # Else the measure page shows the old run's failure until a new run is staged.
        reset_v2_journey_state()
    else:
        raise ValueError("Unknown setup operation")
    return {"result": result, "setup": load_setup_view()}
