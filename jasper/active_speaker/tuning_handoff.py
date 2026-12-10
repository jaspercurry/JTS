# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Device-bound entry prompts for the shared tuning programs, built from the program and preset rows."""
from __future__ import annotations

import json
import shlex
from typing import Any, Collection, Mapping

from jasper.active_speaker.commissioning_coordinator import VIEW_STATUS_NOT_REQUIRED
from jasper.active_speaker.design_inputs import declared_by_target
from jasper.active_speaker.excitation_safety_plan import role_sensitivities
from jasper.active_speaker.measurement_programs import (
    IN_ROOM_OPTIONS, PROGRAM_ENTRIES, PURPOSE_BASS, PURPOSE_REAR, PURPOSE_REFERENCE, PURPOSE_ROOM, PURPOSE_SPEAKER,
    RUNNABLE_PROGRAMS, available_presets,
    first_plan, offered_here, preset,
)
from jasper.active_speaker.tuning_docs import reading_order
from jasper.identity.reader import (
    CROSSOVER_PAGE_PATH,
    SPEAKER_SETUP_PAGE_PATH,
    read_identity,
    speaker_url,
)

HANDOFF_READY = "ready"
HANDOFF_NOT_READY = "not_ready"

NO_APPLIED_BASELINE = "no_applied_baseline"

#: Installed console-script paths, not bare names: an SSH session gets no
#: ``EnvironmentFile=`` and /opt/jasper/.venv is not on the default PATH.
_BIN = "/opt/jasper/.venv/bin"
#: The tuning programs not yet moved into ``jts-tune`` (plan #6400): each name is said here only.
PRESCRIBER = "jasper-crossover-prescriber"
ROUND = "jasper-round"
_PRESCRIBER = f"sudo {_BIN}/{PRESCRIBER}"

#: The laptop-side cabinet model can seed these programs (ADR-0353).
_CABINET_MODEL_NOTE = ("If this machine has the CAD repo with a solved Boundary Lab case for this cabinet, "
                       "scripts/cabinet-model can seed this program; see the runbook's Cabinet model section.")
#: The line only these programs' prompts carry, after their row's words.
PROGRAM_NOTES = {**dict.fromkeys((PURPOSE_REAR, PURPOSE_ROOM), _CABINET_MODEL_NOTE),
                 PURPOSE_SPEAKER: ("Apply the fitted speaker change without a preview (a preview needs a branches/express"
                                   " take); trial it only if I ask (ADR-0444).")}


#: The one tuning program (ADR-0460).
TUNE = "jts-tune"


def program_call(program: str, *words: str, installed: bool = False) -> str:
    """How a call of ``program`` is spelled; ``installed`` spells it as an SSH session runs it."""
    return shlex.join([*(("sudo", f"{_BIN}/{program}") if installed else (program,)), *words])


def tune_call(*words: str, installed: bool = False) -> str:
    """How a ``jts-tune`` call is spelled (see :func:`program_call`)."""
    return program_call(TUNE, *words, installed=installed)


def pointer_commands(program_id: str, round_dir: str | None = None, set_id: str | None = None) -> tuple[str, str, str]:
    """Where tuning stands, what the agent can ask, and what a document may write, its bounds
    evaluated on ``round_dir``, and its set ``set_id``, when there is one (#5928 TB6)."""
    on_round = (*(("--round", round_dir) if round_dir else ()), *(("--set", set_id) if set_id else ()))
    return (program_call(PRESCRIBER, "status", installed=True), tune_call("view", "--program", program_id, installed=True),
            program_call(PRESCRIBER, "contract", *on_round, "--section", program_id, installed=True))


def _design_lines(round_dir: str, set_id: str) -> tuple[str, ...]:
    """The room or bass prompt's next step when the next-program pointer names an in-room round and set: design
    on that set, which measured the tune that plays with bass and room off, then trial the candidate (ADR-0437,
    ADR-0441)."""
    on = f"--round {shlex.quote(round_dir)} --set {shlex.quote(set_id)}"
    return (f"Design on round {round_dir}, set {set_id}: it measured the tune that plays, with bass and room off,"
            " so measure no new room round unless the speaker, the seats or the microphone moved.",
            f"Preview: {_PRESCRIBER} judge --preview <document.json> {on}",
            f"Bank: {_PRESCRIBER} compose <document.json> {on}",
            f"Trial: sudo {_BIN}/{ROUND} trial <fingerprint>")


def _declared_components(design_draft: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Each declared driver output by its target id (speaker group, then output): its role, its
    physical output, its role's passband as ``status`` reports it, its diameter (ADR-0384) and its
    sensitivity after its pad, or its role's when it declares none (ADR-0382 §3)."""
    from jasper.active_speaker.crossover_v2.driver_prescription import driver_passbands_from_safety_profile  # lazy: keeps jasper.web numpy-free (tests/test_correction_substream_ssot.py)

    profile = design_draft.get("driver_safety_profile") or {}
    targets = profile.get("targets") or []
    passbands = driver_passbands_from_safety_profile(profile)
    sensitivities, _disagreeing = role_sensitivities(targets)
    diameters = declared_by_target(design_draft, "radiating_diameter_mm")
    components = []
    for target in targets:
        role, band, own = target["role"], passbands.get(target["role"]), target.get("effective_sensitivity_db_2v83_1m")
        components.append({
            "target_id": target["target_id"], "role": role, "physical_output_index": target.get("physical_output_index"),
            "role_passband_hz": list(band) if band else None,
            "radiating_diameter_mm": diameters.get(target["target_id"].removeprefix(f"{target['speaker_group_id']}:")),
            "effective_sensitivity_db_2v83_1m": sensitivities.get(role) if own is None else own,
        })
    return components


def _one_driver_presets(programs: Collection[str], drivers: Collection[str]) -> list[str]:
    """The presets whose every pose plays one driver alone, among those this speaker runs."""
    return [row.preset for row in map(preset, available_presets())
            if all(pose.driver for pose in row.poses) and offered_here(row, programs=programs, targets=drivers)]


def build_tuning_handoff_binding(
    design_draft: Mapping[str, Any], commissioning_view: Mapping[str, Any],
) -> dict[str, Any]:
    """Which speaker, declarations, applied tune and round this prompt names.

    **No credential of any kind belongs here** — not the household secret,
    not a PSK, not the peer id. Anything here is disclosed to a third-party chat.
    """
    identity = read_identity()
    revision = design_draft.get("revision")
    applied = commissioning_view.get("applied_profile")
    applied = applied if isinstance(applied, Mapping) else {}
    has_applied = applied.get("exists") is True
    action = commissioning_view.get("next_action") or {}
    in_room = ({key: action[key] for key in ("round_dir", "set_id")}
               if action.get("program") in (PURPOSE_ROOM, None) and action.get("set_id") else None)
    return {
        "speaker_name": identity.name,
        "hostname": identity.hostname,
        "declaration_url": speaker_url(SPEAKER_SETUP_PAGE_PATH),
        "crossover_url": speaker_url(CROSSOVER_PAGE_PATH),
        "design_draft_revision": revision if isinstance(revision, int) else 0,
        "components": _declared_components(design_draft),
        "one_driver_presets": _one_driver_presets(commissioning_view.get("programs") or (),
                                                  commissioning_view.get("near_field_drivers") or ()),
        "applied_candidate_fingerprint": applied.get("candidate_fingerprint") if has_applied else None,
        "applied_record": applied.get("record") if has_applied else None,
        "applied_at": applied.get("applied_at") if has_applied else None,
        # The round the next-program pointer names, which it offers only while the round is current (ADR-0420 §5).
        "latest_round_dir": action.get("round_dir"),
        # The in-room round and set the pointer names: room designs on it when room is next, bass whenever it is
        # named (ADR-0437, ADR-0441).
        "room_round": in_room if action.get("program") == PURPOSE_ROOM else None,
        "bass_round": in_room,
    }


def _program_entry(program_id: str) -> dict[str, Any]:
    entry = next((item for item in PROGRAM_ENTRIES if item["id"] == program_id), None)
    if entry is None:
        raise ValueError(f"unknown tuning program: {program_id}")
    return entry


def build_tuning_handoff_prompt(binding: Mapping[str, Any], program_id: str) -> str:
    entry = _program_entry(program_id)
    first = first_plan(program_id)
    hostname = str(binding.get("hostname") or "")
    documents = "\n".join(f"{i}. {item['path']}" for i, item in enumerate(reading_order(), 1))
    applied = (
        "Applied tune:\n"
        f"candidate fingerprint: {binding.get('applied_candidate_fingerprint')}\n"
        f"record id: {binding.get('applied_record')}\n"
        f"applied at: {binding.get('applied_at')}"
        if binding.get("applied_candidate_fingerprint") or binding.get("applied_record")
        else "no baseline applied"
    )
    latest_round = binding.get("latest_round_dir")
    components = binding.get("components") or ()
    presets = binding.get("one_driver_presets") or ()
    design = binding.get({PURPOSE_ROOM: "room_round", PURPOSE_BASS: "bass_round"}.get(program_id, ""))
    status, catalog, contract = pointer_commands(
        program_id, *((design["round_dir"], design["set_id"]) if design else (latest_round,)))
    return "\n".join((
        "Read these documents in this order:",
        documents,
        "",
        "This speaker:",
        f"name: {binding.get('speaker_name') or hostname}",
        f"hostname: {hostname}",
        f"declaration: {binding.get('declaration_url') or ''}",
        f"crossover: {binding.get('crossover_url') or ''}",
        f"declaration revision: {binding.get('design_draft_revision')}",
        *(("declared components:", *map(json.dumps, components)) if components else ()),
        *(("one-driver presets:", *(f"{name}: {preset(name).use_when}" for name in presets),
           f"Tools for their rounds: {tune_call('view', '--program', PURPOSE_REFERENCE, installed=True)}") if presets else ()),
        "",
        applied,
        *((f"Latest round directory: {latest_round}",) if latest_round else ()),
        "",
        f"Run the tuning programs in order: {' → '.join(name for name in RUNNABLE_PROGRAMS if name not in IN_ROOM_OPTIONS)}"
        " (skip rear if there is no rear driver).",
        *(() if design else ("Redo room after a change under it; status names the round and set to design on"
                             " when no new round is needed.",)),
        f"Program: {entry['title']}",
        entry["description"],
        *((PROGRAM_NOTES[program_id],) if program_id in PROGRAM_NOTES else ()),
        *(_design_lines(design["round_dir"], design["set_id"]) if design else (
            f"Run: sudo {_BIN}/{ROUND} run --program {first.preset} --layout {first.layout}",)),
        "",
        f"Use existing SSH access to {hostname}; ask for a login only if access is missing.",
        f"Where tuning stands: {status}",
        f"What you can ask: {catalog}",
        f"What a document may write: {contract}",
        "Create the measurement session, then give me its returned link. Explain the next step briefly; I place the microphone and start each batch. Show the change and its limits, and get my choice before saving.",
    ))


def build_tuning_handoff(
    *,
    commissioning_view: Mapping[str, Any],
    design_draft: Mapping[str, Any],
    program_id: str = "speaker",
) -> dict[str, Any]:
    """See ADR-0312: declaration changes do not revoke an applied proof."""
    _program_entry(program_id)
    binding = build_tuning_handoff_binding(design_draft, commissioning_view)
    applied = commissioning_view.get("applied_profile")
    ready = (commissioning_view.get("status") == VIEW_STATUS_NOT_REQUIRED
             or isinstance(applied, Mapping) and applied.get("stands") is True)
    reason = None if ready else NO_APPLIED_BASELINE
    return {
        "status": HANDOFF_READY if ready else HANDOFF_NOT_READY,
        "reason": reason,
        "binding": binding,
        "driver_spacing_mm": commissioning_view.get("driver_spacing_mm"),
        "rear_woofer_spacing_mm": commissioning_view.get("rear_woofer_spacing_mm"),
        "programs": [_program_entry(name) for name in commissioning_view["programs"]],
        "program": program_id,
        "prompt": build_tuning_handoff_prompt(binding, program_id) if ready else "",
    }
