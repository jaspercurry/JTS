# SPDX-FileCopyrightText: 2026 Jasper Curry
# SPDX-License-Identifier: Apache-2.0

"""The speaker page's read model and draft operations; audio has its own apply door."""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any, Callable, Mapping, TypedDict

from jasper.active_speaker.rounds import setup_steps
from jasper.active_speaker.run import state as run_state
from jasper.active_speaker.declaration import draft as declaration_draft
from jasper.active_speaker.declaration.crossover import CROSSOVER_BELOW_DECLARED_FLOOR
from jasper.active_speaker.declaration.crossover_preview import build_crossover_preview
from jasper.active_speaker.declaration.driver_fields import MINIMUM_CROSSOVER_LABEL
from jasper.active_speaker.declaration.draft_inputs import declared_crossovers, drivers_by_target, resolve_design_inputs
from jasper.active_speaker.declaration.driver_pad import PAD_KINDS
from jasper.active_speaker.declaration.driver_safety import (
    build_driver_research_context, driver_floor_issues, driver_research_targets, SUPPORTED_ENCLOSURE_KINDS,
)
from jasper.active_speaker.declaration.research_prompt import build_driver_research_prompt
from jasper.active_speaker.declaration.installation import INSTALLATION_FIELDS
from jasper.active_speaker.declaration.level_trim import KEPT_TRIM, declared_driver_gains
from jasper.active_speaker.declaration.replaced_driver import without_replaced_drivers
from jasper.active_speaker.declaration.vocabulary import declaration_slope_db_per_octave, same_declared_filter_type
from jasper.active_speaker.plan.programs import PURPOSE_ROOM, PURPOSE_SPEAKER, plays_untuned, program_entries, programs_for_topology
from jasper.active_speaker.refusals import REASON_SPEAKER_SHAPE_UNSUPPORTED
from jasper.active_speaker.graph.output_contract import topology_rear_cabinets
from jasper.audio_measurement.evidence_reasons import is_available
from jasper.output.speaker_layout import physical_target_id
from jasper.output.topology import OutputTopologyError
from jasper.output.topology_store import load_output_topology, load_output_topology_strict
from jasper.active_speaker.declaration.layout import NO_OUTPUT_DEVICE, build_speaker_layout, layout_choices, output_device_remedy
from jasper.audio_measurement.geometry import rig
from jasper.platform.json_fields import CodedFieldError, issue

from . import sound_active_speaker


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
#: What the page calls each typed value; a refused one is named with the same words.
FIELD_LABELS = {
    **DRIVER_FIELDS, **{key: spec["label"] for key, spec in INSTALLATION_FIELDS.items()},
    "model": "Manufacturer and model", "frequency_hz": "Crossover (Hz)",
    "series_ohm": "Series resistor (ohms)", "shunt_ohm": "Shunt resistor (ohms)", "attenuation_db": "Attenuation (dB)",
    "driver_spacing_mm": "Distance between woofer and tweeter centres (mm)",
    "notes": "Build notes (optional)",
}
DRIVER_STYLES = (
    ("dome_tweeter", "Dome tweeter"), ("compression_driver", "Compression driver"),
    ("amt_tweeter", "AMT tweeter"), ("ribbon_tweeter", "Ribbon tweeter"),
    ("planar_tweeter", "Planar tweeter"), ("supertweeter", "Supertweeter"),
)
PAD_LABELS = {
    "none": "No resistor or L-pad", "series_resistor": "Series resistor", "l_pad": "L-pad (two resistors)",
    "direct_db": "I know the attenuation in dB",
}
TRIM_SOURCES = {
    "operator_pinned": "Custom",
    KEPT_TRIM: "Kept from before. The sensitivity of each driver gives a new one.",
    None: "Not set. The sensitivity of each driver gives it.",
}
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
#: The card that a driver issue opens, for each one that no field of the driver details solves.
ISSUE_CARDS = {"frequency_limits_missing": "research", "required_lowpass_missing": "research", "model_missing": "starting",
               "measurement_band_outside_hard_band": "starting", "lowpass_cutoff_outside_hard_band": "starting",
               "output_device_changed": "reset"}
EARLIER_SETUP = issue("blocker", "earlier_setup_plays", "The speaker still plays its earlier setup. Press \"Save to speaker\" in "
                      "\"3. Starting configuration\" to play the values on this page.")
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
    from jasper.active_speaker.tune.rear_recipe import DECLARED_INPUTS  # lazy: import cost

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
    from jasper.active_speaker.tune.rear_recipe import declared_rear  # lazy: import cost
    from jasper.active_speaker.rounds.status import rear_basis_stale  # lazy: import cost

    declared = declared_rear(topology)
    if declared is None:
        return None
    rear = ((profile or {}).get("recomposition_snapshot") or {}).get("rear_calibration") or {}
    return {
        "applied": {"on": bool(rear) and not sound_active_speaker._applied_rear_reason(rear),
                    "source": (rear.get("basis") or {}).get("source"), "stale": rear_basis_stale(rear) is not None},
        "declared": {"on": is_available(declared),
                     "missing": [GEOMETRY_FIELDS[name] for name in (declared.get("detail") or {}).get("missing", ())]},
    }


def _shown_card(cards: Mapping[str, Mapping[str, Any]], target_id: str) -> Mapping[str, Any]:
    card = cards[target_id]
    return cards.get(card.get("same_as") or "", card)


def _share_cards(topology, targets: list[dict[str, Any]], manual: Mapping[str, Any]) -> None:
    """One card holds both sides of a pair while nothing that a person typed differs (ADR-0477): the right side names
    the card of the left one, which says if the research gave the two sides different values. A rear woofer names
    the card that fills what is left empty in its own."""
    by_id, rows = {target["target_id"]: target for target in targets}, drivers_by_target(manual)

    def typed(target: Mapping[str, Any]) -> tuple[Any, ...]:
        row = rows.get(target["target_id"], {})
        return (target["model"], target["driver_style"],
                {key: value for key, value in row.items() if key not in ("target_id", "role", "source")})

    def values(target: Mapping[str, Any]) -> dict[str, Any]:
        return {key: value for key, value in target["values"].items() if key not in ("target_id", "notes", "sources")}

    left = next((group.id for group in topology.speaker_groups if group.kind == "left"), "")
    for group in topology.speaker_groups:
        for channel in group.channels:
            target = by_id.get(channel.target_id(group.id))
            card = by_id.get(physical_target_id(left, channel.role, channel.output_variant))
            front = by_id.get(physical_target_id(group.id, channel.role))
            if group.kind == "right" and target and card and typed(target) == typed(card):
                target["same_as"] = card["target_id"]
                card["label"] = target["label"].replace(group.label, "Both speakers", 1)
                if values(target) != values(card):
                    card["note"] = ("The research has different values for the two speakers. This card shows those of the "
                                    "left one. To use one set for both, copy the research prompt again and load its result.")
            elif channel.output_variant == "rear" and target and front:
                target["front"] = front.get("same_as") or front["target_id"]


def _device_issues(topology, *, reconnect: bool = True) -> list[dict[str, Any]]:
    """No output device, or another one than the layout names. Without ``reconnect`` it is a note: a normal speaker
    without a tune does not use the active lane, which needs the DAC of the layout (ADR-0508)."""
    text = output_device_remedy(topology, reconnect=reconnect)
    return [issue("blocker" if reconnect else "warning",
                  "output_device_missing" if text == NO_OUTPUT_DEVICE else "output_device_changed", text)] if text else []


def _unreadable_layout() -> list[dict[str, Any]]:
    try:
        load_output_topology_strict()
    except OutputTopologyError:
        return [issue("blocker", "output_topology_unreadable",
                      "The saved speaker layout could not be read. Choose the speaker type and the outputs again.")]
    return []


def _holds_another_crossover(crossovers: list[Mapping[str, Any]], profile: Mapping[str, Any] | None) -> bool:
    preset = ((profile or {}).get("recomposition_snapshot") or {}).get("preset") or {}
    applied = {(region["lower_driver"], region["upper_driver"]): region for region in preset.get("crossover_regions") or ()}
    return any((region["fc_hz"], declaration_slope_db_per_octave(region["order"])) != (row["proposed_frequency_hz"], row["slope_db_per_octave"])
               or not same_declared_filter_type(region["target_type"], row["filter_type"])
               for row in crossovers if (region := applied.get(tuple(row["between_roles"]))))


def _asks_for_save(coordinator: Mapping[str, Any], layers: Mapping[str, bool], cardioid: Mapping[str, Any] | None,
                   other_crossover: bool) -> bool:
    """Whether the applied tune does not fit the declaration, or a value of the page changed and no measured layer is
    applied: a save removes those, so a small change never asks for one. A changed trim or pad alone does not show."""
    computed = {"rear"} if cardioid and cardioid["applied"]["source"] == "geometry" else set()
    return not coordinator["review"]["ready"] or bool(
        (other_crossover or coordinator["applied_profile"]["disclosures"])
        and not any(on for name, on in layers.items() if name not in computed))


def _driver_refusals(topology, *, untuned: bool) -> list[dict[str, Any]]:
    """What the run door refuses in this declaration: the driver issues that a refusal lists, else its own words. An
    ``untuned`` speaker has no run, so these are the ones that a save refuses."""
    from jasper.active_speaker.plan.speaker_inputs import declaration_refusals  # lazy: import cost

    profile = declaration_draft.load_design_draft(topology=topology).get("driver_safety_profile") or {}
    if untuned:
        return driver_floor_issues(profile)
    return [entry for refusal in declaration_refusals(profile)
            for entry in refusal.issues or [issue("blocker", refusal.code, str(refusal))]]


def _page_issues(issues: list[dict[str, Any]], cards: Mapping[str, Mapping[str, Any]], opens: str) -> list[dict[str, Any]]:
    """``issues`` in the words of the page, blockers first: a driver by the label of its card, each text once, and
    the card where a person solves it (``opens`` for most). The page shows the first one."""
    said: dict[str, tuple[dict[str, Any], list[str]]] = {}
    for entry in sorted(issues, key=lambda entry: entry["severity"] != "blocker"):
        target_id = next((one for one in cards if entry["message"].startswith(f"{one}: ")), None)
        labels = said.setdefault(entry["message"].removeprefix(f"{target_id}: "), (entry, []))[1]
        if target_id:
            labels.append(_shown_card(cards, target_id)["label"])
    return [{"card": ISSUE_CARDS.get(entry["code"].rpartition(":")[2], opens), **entry,
             "message": f"{', '.join(dict.fromkeys(labels))}: {text}" if labels else text}
            for text, (entry, labels) in said.items()]


def _programs(topology, layers, next_program: str | None) -> list[dict[str, Any]]:
    return [{**entry, "applied": layers[entry["id"]], "next": entry["id"] == next_program} for entry in program_entries(topology)]


def _normal_setup_view(topology, profile: Mapping[str, Any] | None) -> SpeakerSetupView:
    """A normal speaker gets the whole signal: its page asks for the layout only (ADR-0485)."""
    from jasper.active_speaker.tune.applied import (  # lazy: import cost
        applied_layers, applied_previous, load_baseline_profile_state, playing_profile,
    )

    layers = applied_layers(playing_profile(profile))
    untuned = plays_untuned(topology)
    return {
        # With no program the layout card is the one card of the page, so it starts open.
        "kind": "normal", "stage": "layout" if untuned else "tune", "layout": layout_view(topology),
        "draft": {"operator_inputs": {}, "manual_settings": {}, "targets": []},
        "base_preview": {},
        "applied": {"layers": layers, "has_previous": applied_previous(load_baseline_profile_state()) is not None},
        "programs": [] if untuned else _programs(topology, layers, None if layers[PURPOSE_ROOM] else PURPOSE_ROOM),
        "geometry": _geometry_view(topology), "cardioid": None,
        "issues": _page_issues([
            *_device_issues(topology, reconnect=any(applied_layers(profile).values())),
            *([issue("warning", REASON_SPEAKER_SHAPE_UNSUPPORTED, "Tuning is not built yet for one mono speaker.")]
              if untuned else []),
        ], {}, "layout"),
    }


def load_setup_view() -> SpeakerSetupView:
    from jasper.active_speaker.tune.applied import applied_layers, load_applied_baseline_profile_state  # lazy: import cost

    topology = load_output_topology()
    profile = load_applied_baseline_profile_state()
    if topology.speaker_groups and PURPOSE_SPEAKER not in programs_for_topology(topology):
        return _normal_setup_view(topology, profile)
    layers, untuned = applied_layers(profile), plays_untuned(topology)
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
    for row in manual["drivers"]:
        # No person typed it, so it shows with the starting values only. A save keeps it.
        if row.get("gain_offset_db_provenance") == KEPT_TRIM:
            del row["gain_offset_db"], row["gain_offset_db_provenance"]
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
    cardioid = _cardioid_view(topology, profile)
    issues = _unreadable_layout() if stage == "layout" else refused
    if stage in ("apply", "tune"):
        # A save refuses each of these. The crossover's own issue says what is missing or too low, so it replaces the
        # general one. With a tune on record the review judges that tune, which the save replaces.
        own = [{**entry, "severity": "blocker"} for crossover in crossovers for entry in crossover["issues"]
               if entry["severity"] == "blocker" or entry["code"] == CROSSOVER_BELOW_DECLARED_FLOOR]
        lacks = _driver_refusals(topology, untuned=untuned)
        issues = [*lacks, *own] if stage == "tune" else [
            *(entry for entry in coordinator["review"]["issues"] if not applied["exists"]
              and (not own or entry["code"] not in ("crossover_preview_not_ready", "compose_refused"))), *own, *lacks]
        if stage == "tune" and _asks_for_save(coordinator, layers, cardioid, _holds_another_crossover(crossovers, profile)):
            # A save that works comes before what a measurement lacks.
            works = coordinator["driver_values"]["complete"] and not own
            issues.insert(0 if works else len(issues), {**EARLIER_SETUP, "card": "starting"})
    return {
        "kind": "active", "stage": stage, "layout": layout_view(topology),
        "draft": {"operator_inputs": draft.get("operator_inputs") or {},
                  "manual_settings": manual,
                  "targets": targets, "resolved": resolved, "prompt": prompt,
                  "researched_crossovers": declared_crossovers({}, draft.get("driver_research") or {}),
                  "labels": FIELD_LABELS, "driver_fields": DRIVER_FIELDS, "installation_fields": INSTALLATION_FIELDS,
                  "enclosures": [{"value": kind, "label": _label(kind)} for kind in sorted(SUPPORTED_ENCLOSURE_KINDS)],
                  "pads": [{"value": kind, "label": PAD_LABELS[kind]} for kind in PAD_KINDS]},
        "base_preview": {"crossovers": crossovers,
                         "trims": [{"role": role, "gain_db": gain, "source": TRIM_SOURCES.get(provenance.get(role), "Estimated")}
                                   for role, gain in gains.items()]},
        "applied": {**applied, "layers": layers},
        "programs": [] if untuned else _programs(topology, layers, coordinator.get("next_action", {}).get("program")),
        "geometry": _geometry_view(topology), "cardioid": cardioid,
        "issues": _page_issues([*_device_issues(topology), *issues], {target["target_id"]: target for target in targets},
                               "details" if stage in ("apply", "tune") else stage),
    }


def _page_label(path: str, raw: Mapping[str, Any]) -> str:
    """The card and the label of the typed value at ``path`` of the posted details."""
    row = re.match(r"manual_settings\.drivers\[(\d+)\]", path)
    target_id = (raw["manual_settings"]["drivers"][int(row[1])].get("target_id") if row
                 else path.removeprefix("operator_inputs.target_models."))
    cards = {target["target_id"]: target for target in load_setup_view()["draft"]["targets"]}
    card = cards.get(target_id)
    key = path.rpartition(".")[2] if row or not card else "model"
    label = FIELD_LABELS.get(key, key)
    return f"{_shown_card(cards, target_id)['label']}: {label}" if card else label


def save_details(raw: Mapping[str, Any]) -> dict[str, Any]:
    try:
        return _save_details(raw)
    except CodedFieldError as exc:
        if path := getattr(exc, "field", ""):
            exc.args = (str(exc).replace(path, _page_label(path, raw)),)
        raise


def _save_details(raw: Mapping[str, Any]) -> dict[str, Any]:
    topology = load_output_topology()
    prior = declaration_draft.load_design_draft(computed=False)
    # The page posts the crossovers only when a person changed them: a tune can store one while the page is open.
    manual = {"crossover_candidates": (prior.get("manual_settings") or {}).get("crossover_candidates") or [],
              **(raw.get("manual_settings") or {})}
    # Built before the driver type is stored, so that a refused value stores nothing.
    typed = declaration_draft.build_design_draft(
        topology, manual_settings=manual, operator_inputs=raw.get("operator_inputs"))
    styles, other_type = raw.get("driver_styles") or {}, False
    changed = topology.to_dict()
    for group, group_data in zip(topology.speaker_groups, changed["speaker_groups"]):
        for channel, channel_data in zip(group.channels, group_data["channels"]):
            target = channel.target_id(group.id)
            if channel.role == "tweeter" and target in styles and (styles[target] or None) != channel.driver_style:
                channel_data["driver_style"] = styles[target] or None
                other_type = other_type or bool(channel.driver_style)
    style_changed = changed != topology.to_dict()
    result = save_layout({"output_topology": changed}) if style_changed else {}
    topology = load_output_topology() if style_changed else topology
    # The research stays while the new details accept it, but not through a change to another type of driver.
    research = None if other_type else prior.get("driver_research")
    try:
        declaration_draft.build_design_draft(topology, driver_research=research, manual_settings=manual,
                                             operator_inputs=raw.get("operator_inputs"))
    except CodedFieldError:
        research = None
    declaration_draft.save_design_draft(topology, driver_research=research, operator_inputs=raw.get("operator_inputs"),
                                        manual_settings=without_replaced_drivers(topology, prior, typed, research))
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


def save_layout(raw: Mapping[str, Any]) -> dict[str, Any]:
    return sound_active_speaker._save_output_topology_payload(dict(raw))


def save_geometry(raw: Mapping[str, Any]) -> None:
    # A form posts the fields a person changed, a cleared one as null; `jts-tune` can store others meanwhile.
    stored = _geometry_view(load_output_topology())["values"]
    try:
        rig.DeclaredGeometry.from_dict({**stored, **raw}).save(rig.DEFAULT_PATH)
    except rig.GeometryFieldError as exc:
        if exc.limits is None:
            raise
        lowest, highest = (limit * (1000 if exc.field in MILLIMETRE_FIELDS else 1) for limit in exc.limits)
        raise ValueError(f"{GEOMETRY_FIELDS[exc.field]} must be from {lowest:g} to {highest:g}.") from exc


def apply_draft(camilla_factory: Callable[[], Any]) -> dict[str, Any]:
    from jasper.active_speaker.tune.base import candidate_from_design_draft  # lazy: import cost

    topology = load_output_topology()
    candidate = candidate_from_design_draft(topology, declaration_draft.load_design_draft(topology=topology))
    return asyncio.run(sound_active_speaker._active_speaker_baseline_profile_apply_payload(
        candidate=candidate, camilla_factory=camilla_factory))


def reset(raw: Mapping[str, Any]) -> dict[str, Any]:
    result = sound_active_speaker._reset_output_topology_payload(raw)
    # Else the measure page shows the old run's failure until a new run is staged.
    run_state.reset()
    return result
