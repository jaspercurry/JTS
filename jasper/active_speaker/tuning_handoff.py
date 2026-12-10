# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The prompt a person copies from the speaker page into an AI agent: this speaker and two calls (ADR-0463)."""
from __future__ import annotations

from typing import Any, Mapping

from jasper.active_speaker.commissioning_coordinator import VIEW_STATUS_NOT_REQUIRED
from jasper.active_speaker.measurement_programs import PROGRAM_ENTRIES
from jasper.active_speaker.tuning_calls import tune_call
from jasper.identity.reader import SPEAKER_SETUP_PAGE_PATH, read_identity, speaker_url

HANDOFF_READY = "ready"
HANDOFF_NOT_READY = "not_ready"

NO_APPLIED_BASELINE = "no_applied_baseline"


def build_tuning_handoff_binding(design_draft: Mapping[str, Any]) -> dict[str, Any]:
    """Which speaker this prompt names, its page, and the declaration revision the page logs.

    **No credential of any kind belongs here** — not the household secret,
    not a PSK, not the peer id. Anything here is disclosed to a third-party chat.
    """
    identity = read_identity()
    revision = design_draft.get("revision")
    return {
        "speaker_name": identity.name,
        "hostname": identity.hostname,
        "declaration_url": speaker_url(SPEAKER_SETUP_PAGE_PATH),
        "design_draft_revision": revision if isinstance(revision, int) else 0,
    }


def _program_entry(program_id: str) -> dict[str, Any]:
    entry = next((item for item in PROGRAM_ENTRIES if item["id"] == program_id), None)
    if entry is None:
        raise ValueError(f"unknown tuning program: {program_id}")
    return entry


def build_tuning_handoff_prompt(binding: Mapping[str, Any], program_id: str) -> str:
    """The prompt the person pastes into an agent: this speaker, how to reach it, and two calls; the Skill and
    ``status`` say the rest (ADR-0463)."""
    entry = _program_entry(program_id)
    hostname = str(binding.get("hostname") or "")
    return "\n".join((
        "Tune my JTS speaker with its measurement microphone. You are the sound engineer; I place the microphone"
        " and listen.",
        f"Speaker: {binding.get('speaker_name') or hostname} ({hostname})",
        f"Speaker page: {binding.get('declaration_url') or ''}",
        f"Use existing SSH access to {hostname}; ask for a login only if access is missing.",
        f"First read the tuning Skill: {tune_call('docs', 'skill', installed=True)}",
        f"Then run {tune_call('status', installed=True)} and follow its next calls.",
        f"I want to start with: {entry['title']}.",
        "Ask me before any sound plays, and wait for my yes.",
    ))


def build_tuning_handoff(
    *,
    commissioning_view: Mapping[str, Any],
    design_draft: Mapping[str, Any],
    program_id: str = "speaker",
) -> dict[str, Any]:
    """See ADR-0312: declaration changes do not revoke an applied proof."""
    _program_entry(program_id)
    binding = build_tuning_handoff_binding(design_draft)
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
