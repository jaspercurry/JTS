# SPDX-FileCopyrightText: 2026 Jasper Curry
# SPDX-License-Identifier: Apache-2.0

"""The layout, research and profile steps for a new speaker, and the next program to run once it is applied."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping

from jasper.active_speaker.declaration.crossover_preview import build_crossover_preview
from jasper.active_speaker.declaration.draft import load_design_draft
from jasper.active_speaker.declaration.driver_safety import driver_floor_issues
from jasper.active_speaker.plan.programs import (
    IN_ROOM_OPTIONS, PROGRAM_ROWS, PURPOSE_BASS, PURPOSE_ROOM, PURPOSE_SPEAKER, near_field_drivers,
    programs_for_topology,
)
from jasper.active_speaker.tune.applied_identity import applied_identity
from jasper.identity.reader import SPEAKER_SETUP_PAGE_PATH
from jasper.output.topology import OutputTopology
from jasper.output.topology_store import load_output_topology

COORDINATOR_KIND = "jts_active_speaker_commissioning_view"
VIEW_STATUS_NOT_REQUIRED = "not_required"
COMMISSIONING_STEP_PAGE_TITLES = {
    "layout": "Choose speaker layout",
    "research": "Driver details",
    "profile": "Save to speaker",
}
_MEASURE_LABELS = {row.purpose: row.measure_label for row in PROGRAM_ROWS}


def next_program_action(
    profile: Mapping[str, Any] | None,
    recent_rounds: Mapping[str, Mapping[str, Any]],
    *,
    programs: tuple[str, ...],
) -> dict[str, Any]:
    """Choose from applied layers and each program's latest round, current before stale."""
    from jasper.active_speaker.tune.applied import applied_layers  # lazy: import cost

    # Decision d18 / ADR-0301: the trial verifies an apply; a new baseline round is not required.
    layers = applied_layers(profile)
    # A layer under the in-room program changed since the stack room's round was banked on, unless the room layer
    # changed since too and the round still names a current set; bass is an option inside it (ADR-0420, ADR-0429,
    # ADR-0437, ADR-0445).
    room = recent_rounds.get(PURPOSE_ROOM) or {}
    changed = room.get("base_stale_by") or ()
    upstream_changed = layers[PURPOSE_ROOM] and any(name not in (PURPOSE_ROOM, *IN_ROOM_OPTIONS) for name in changed) \
        and not (PURPOSE_ROOM in changed and room.get("set_id"))
    program = next((name for name in programs if name not in IN_ROOM_OPTIONS and not layers[name]
                    or name == PURPOSE_ROOM and upstream_changed), None)
    if program is None:
        # Bass added later is designed on the in-room round's set and trialled, with no new round (ADR-0441).
        bass = recent_rounds.get(PURPOSE_BASS) or {}
        return {"id": None, "enabled": False, "program": None, "label": "Tuning complete", "reason_code": "complete",
                **({"round_dir": bass["round_dir"], "set_id": bass["set_id"]} if bass.get("set_id") else {})}
    round_ = recent_rounds.get(program) or {}
    # Room is designed on a current set that played bass and room off; another program's round need only be current.
    copies = round_.get("set_id") if program == PURPOSE_ROOM else not layers[program] and round_ and not round_.get("stale")
    reason = ("upstream_changed" if program == PURPOSE_ROOM and upstream_changed else "round_available" if copies else
              "round_stale" if round_.get("stale") else "layer_not_applied" if profile is not None else "never_measured")
    if copies:
        return {"id": "copy_prompt", "label": f"Copy the {program} prompt", "enabled": True, "program": program,
                "round_dir": round_["round_dir"], **({"set_id": round_["set_id"]} if round_.get("set_id") else {}),
                "reason_code": reason}
    return {"id": "run_program", "enabled": True, "program": program, "label": _MEASURE_LABELS[program], "reason_code": reason}


def build_commissioning_view(
    topology: OutputTopology,
    *,
    design_draft: Mapping[str, Any] | None = None,
    crossover_preview: Mapping[str, Any] | None = None,
    baseline_profile: Mapping[str, Any] | None = None,
    applied_profile: Mapping[str, Any] | None = None,
    applied_profile_verdict: str = "",
    recent_rounds: Mapping[str, Mapping[str, Any]] | None = None,
    programs: tuple[str, ...] | None = None,
) -> dict[str, Any]:
    from jasper.active_speaker.tune.applied import APPLIED_PROFILE_DISPLACED  # lazy: import cost
    from jasper.active_speaker.tune.review import reviewed_candidate_refusal  # lazy: import cost

    draft, preview, review = design_draft or {}, crossover_preview or {}, baseline_profile or {}
    programs = programs_for_topology(topology) if programs is None else programs
    passive = PURPOSE_SPEAKER not in programs
    has_layout = bool(topology.speaker_groups)
    design_ready = passive or draft.get("status") == "ready_for_review"
    preview_ready = passive or preview.get("status") == "ready"
    safety_ready = passive or bool(draft.get("driver_safety_profile")) and not driver_floor_issues(draft["driver_safety_profile"])
    values_ready = design_ready and preview_ready and safety_ready
    profile_applied = applied_profile is not None and applied_profile_verdict != APPLIED_PROFILE_DISPLACED
    applied = applied_identity(applied_profile) or {}
    review_ready = bool((review.get("permissions") or {}).get("may_compile"))
    disclosures = []
    if applied_profile is not None:
        refusal = reviewed_candidate_refusal(review, str(applied_profile.get("candidate_fingerprint") or ""))
        if refusal:
            disclosures = [{**refusal["issues"][-1], "severity": "warning", "status": "disclosed_stale"}]
    messages = {
        "layout": "Declare the speaker layout and assign each driver to its output.",
        "research": "Save the driver values and crossover settings.",
        "profile": "Save the starting crossover and trims to the speaker.",
    }
    steps = []
    active = False
    for step_id, done, not_required in (
        ("layout", has_layout, False), ("research", values_ready, passive),
        ("profile", profile_applied, passive),
    ):
        status = "not_required" if not_required else "done" if done else "todo" if active else "active"
        active = active or status == "active"
        steps.append({"id": step_id, "label": COMMISSIONING_STEP_PAGE_TITLES[step_id],
                      "status": status, "message": messages[step_id]})
    current = next((step["id"] for step in steps if step["status"] == "active"),
                   "layout" if passive else "profile")
    if profile_applied or (has_layout and passive):
        status = "applied" if profile_applied else VIEW_STATUS_NOT_REQUIRED
        action = next_program_action(applied_profile, recent_rounds or {}, programs=programs)
    elif not has_layout:
        status = "needs_layout"
        action = {"id": "declare_speaker", "label": "Declare the speaker", "enabled": True,
                  "endpoint": SPEAKER_SETUP_PAGE_PATH, "method": "GET", "body": {}}
    elif not values_ready:
        status = "needs_driver_safety_profile" if design_ready and preview_ready else "needs_driver_values"
        action = {"id": "save_driver_values", "label": "Save values", "enabled": True}
    else:
        status = "ready_to_save_profile" if review_ready else "blocked"
        action = {"id": "save_baseline_profile", "label": "Save to speaker", "enabled": review_ready}
    return {
        "artifact_schema_version": 1, "kind": COORDINATOR_KIND, "status": status,
        "steps": steps, "current_step": current, "next_action": action, "programs": programs,
        "near_field_drivers": near_field_drivers(topology),
        "applied_profile": {
            "stands": profile_applied, "verdict": applied_profile_verdict if profile_applied else "",
            "exists": applied_profile is not None,
            "candidate_fingerprint": applied.get("candidate"), "record": applied.get("record"),
            "applied_at": applied.get("applied_at"),
            "config_path": applied.get("config_path"), "disclosures": disclosures,
        },
        "review": {"ready": review_ready, "status": review.get("status"), "issues": list(review.get("issues") or [])},
        "driver_values": {"complete": values_ready, "design_ready": design_ready,
                          "preview_ready": preview_ready, "driver_floors_declared": safety_ready},
    }


def load_commissioning_view(topology: OutputTopology | None = None, *, review: bool = True) -> dict[str, Any]:
    """Commissioning inputs for /sound/ and the crossover envelope. The review compiles and proves the tune; the next
    program and the offered programs need none.
    """
    from jasper.active_speaker.takes.round_inputs import latest_banked_rounds  # lazy: import cost
    from jasper.active_speaker.tune.applied import (  # lazy: import cost
        APPLIED_PROFILE_DISPLACED, load_applied_baseline_profile_state,
    )
    from jasper.active_speaker.tune.base import declared_layer_fingerprints  # lazy: import cost (graph compilation)
    from jasper.active_speaker.tune.review import compile_commissioning_profile  # lazy: import cost (graph compilation)

    if topology is None:
        topology = load_output_topology()
    design_draft = load_design_draft(topology=topology)
    preview = build_crossover_preview(design_draft)
    applied = load_applied_baseline_profile_state()
    verdict = read_applied_profile_verdict(applied)
    # The speaker does not play a displaced tune, and a save replaces it: the review is then of what the save plays.
    baseline = compile_commissioning_profile(
        applied_profile=None if verdict == APPLIED_PROFILE_DISPLACED else applied,
        topology=topology, design_draft=design_draft) if review else None
    programs = programs_for_topology(topology)
    return build_commissioning_view(
        topology,
        design_draft=design_draft,
        crossover_preview=preview,
        baseline_profile=baseline,
        applied_profile=applied,
        recent_rounds=latest_banked_rounds(applied_identity(applied) or {"layer_fingerprints": declared_layer_fingerprints()},
                                           programs=programs, include_stale=True),
        programs=programs,
        applied_profile_verdict=verdict,
    )


def read_applied_profile_verdict(applied: Mapping[str, Any] | None) -> str:
    """``""`` while the speaker still plays the applied profile, else one of
    :func:`~jasper.active_speaker.tune.applied.applied_profile_displacement`'s verdicts, or
    :data:`~jasper.active_speaker.tune.applied.APPLIED_PROFILE_CONFIG_MISSING`: the record's own
    ``config.exists`` is frozen at apply time, so only a fresh stat sees the file go missing under it.
    """

    from jasper.active_speaker.tune.applied import (  # lazy: import cost — jasper-web loads this module
        APPLIED_PROFILE_CONFIG_MISSING, applied_profile_displacement,
    )

    if applied is None:
        return ""
    verdict = applied_profile_displacement(applied)
    if verdict:
        return verdict
    config = applied.get("config") if isinstance(applied.get("config"), Mapping) else {}
    recorded = str(config.get("path") or "")
    return "" if Path(recorded).exists() else APPLIED_PROFILE_CONFIG_MISSING
