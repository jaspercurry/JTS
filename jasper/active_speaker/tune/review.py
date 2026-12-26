# SPDX-FileCopyrightText: 2026 Jasper Curry
# SPDX-License-Identifier: Apache-2.0

"""Resolve saved tune inputs separately from configuration and record building,
and review a tune before it is applied: compile and prove the graph an apply
would load."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Mapping, Sequence

from jasper.active_speaker.declaration import draft as design_drafts
from jasper.active_speaker.declaration.crossover import assert_crossover_honours_declared_floor
from jasper.active_speaker.graph.proof import dynamic_bass as bass_extension
from jasper.active_speaker.state_paths import baseline_candidate_config_path
from jasper.active_speaker.tune import (
    applied as baseline_profile, applied_record as baseline_record, bank as candidate_bank, compile as measurement_emit,
)
from jasper.active_speaker.tune.candidate import candidate_on_declaration
from jasper.output import topology_store as output_topology
from jasper.output.topology import OutputTopology
from jasper.platform.biquad import FilterSpec
from jasper.platform.json_fields import issue as _issue, sha256_text
from jasper.sound import settings as sound_settings


@dataclass(frozen=True)
class AppliedTune:
    banked: candidate_bank.BankedCandidate
    declaration: measurement_emit.MeasurementGraphProfile
    draft: Mapping[str, Any]
    applied: Mapping[str, Any]


def load_applied_tune() -> AppliedTune:
    applied = baseline_profile.load_applied_baseline_profile_state() or {}
    banked = candidate_bank.load_applied_candidate(
        (applied.get("source") or {}).get("measured_candidate_fingerprint", ""), applied_profile=applied,
    )
    topology = output_topology.load_output_topology_strict()
    draft = design_drafts.load_design_draft(topology=topology)
    declaration = measurement_emit.load_tuning_declaration(topology, design_draft=draft)
    measurement_emit.require_candidate_speaker_identity(banked.candidate, declaration.preset)
    bound = candidate_on_declaration(banked.candidate, declaration.preset)
    assert_crossover_honours_declared_floor(bound.source_preset)
    return AppliedTune(banked, declaration, draft, applied)


def compile_applied_tune(
    tune: AppliedTune, *, preference_filters: Sequence[FilterSpec], output_trim_db: float,
) -> tuple[str, dict[str, Any]]:
    text = measurement_emit.compile_tuning_graph(tune.declaration, candidate=tune.banked.candidate,
        preference_filters=preference_filters, output_trim_db=output_trim_db)
    prepared = baseline_record.prepare_applied_baseline_profile(tune.banked, declaration=tune.declaration,
        design_draft=tune.draft, provenance=tune.applied)
    proof = bass_extension.prove_desired_graph(tune.declaration.topology, text,
                                                 snapshot=prepared.get("recomposition_snapshot"))
    if not bass_extension.desired_graph_approved(proof):
        raise ValueError(proof.classification)
    return text, prepared


def reviewed_candidate_refusal(
    candidate: Mapping[str, Any], expected_candidate_fingerprint: str,
) -> dict[str, Any] | None:
    if expected_candidate_fingerprint and candidate.get("candidate_fingerprint") == expected_candidate_fingerprint:
        return None
    refused = dict(candidate)
    refused["issues"] = [*(refused.get("issues") or []), _issue(
        "blocker", "baseline_candidate_fingerprint_mismatch",
        "the crossover candidate changed after review; refresh and review the current candidate before applying",
    )]
    return {"status": "blocked", "profile": refused, "apply": None, "issues": refused["issues"]}


def commissioning_refusal(profile: dict[str, Any], exc: Exception) -> None:
    """Mark ``profile`` blocked by ``exc``: its own issues, or one naming its code."""
    profile.update(status="blocked", permissions={"may_compile": False})
    profile["issues"] = getattr(exc, "issues", None) or [_issue(
        "blocker", getattr(exc, "code", None) or getattr(exc, "reason", None) or "compose_refused", str(exc),
    )]


def compile_commissioning_profile(
    *, applied_profile: Mapping[str, Any] | None, topology: OutputTopology | None = None,
    design_draft: Mapping[str, Any] | None = None,
    find_candidate: Callable[[str], candidate_bank.BankedCandidate] | None = None,
) -> dict[str, Any]:
    """Review the applied candidate, or bootstrap from the declared crossover.

    The review compiles and proves the graph an apply would load and writes no
    CamillaDSP config."""
    profile: dict[str, Any] = {"artifact_schema_version": baseline_profile.SCHEMA_VERSION,
                              "kind": baseline_profile.BASELINE_PROFILE_KIND,
                              "status": "blocked", "permissions": {"may_compile": False}, "issues": []}
    try:
        topology = topology if topology is not None else output_topology.load_output_topology()
        draft = design_draft if design_draft is not None else design_drafts.load_design_draft(topology=topology)
        declaration = measurement_emit.load_tuning_declaration(topology, design_draft=draft)
        applied = applied_profile
        if applied is not None:
            fingerprint = (applied.get("source") or {}).get("measured_candidate_fingerprint", "")
            banked = (find_candidate(fingerprint) if find_candidate is not None
                      else candidate_bank.load_applied_candidate(fingerprint, applied_profile=applied))
        else:
            from jasper.active_speaker.tune.base import (  # lazy: import cost (the program analysis)
                candidate_from_design_draft,
            )

            banked = candidate_bank.bank_candidate(
                candidate_from_design_draft(topology, draft), find_candidate=find_candidate)
        candidate = banked.candidate
        preference_filters, trim_db = sound_settings.saved_sound_layers()
        text = measurement_emit.compile_tuning_graph(declaration, candidate=candidate,
                                                     preference_filters=preference_filters, output_trim_db=trim_db)
        target = baseline_candidate_config_path(text)
        profile.update(baseline_record.prepare_applied_baseline_profile(
            banked, declaration=declaration, design_draft=draft,
            config_path=target, config_sha256=sha256_text(text), saved_timing=(applied or {}).get("timing"),
        ))
        profile["issues"] = list(candidate.analysis.get("issues") or [])
        profile["candidate_fingerprint"] = baseline_profile.baseline_candidate_fingerprint(profile)
        profile["config"]["exists"] = target.exists()
        proof = bass_extension.prove_desired_graph(topology, text, snapshot=profile.get("recomposition_snapshot"))
        if not bass_extension.desired_graph_approved(proof):
            raise measurement_emit.MeasurementGraphRefused("baseline_graph_safety_proof_failed", proof.classification)
        profile.update(status="ready_to_compile", permissions={"may_compile": True})
    except (candidate_bank.CandidateBankRefusal, ValueError) as exc:
        commissioning_refusal(profile, exc)
    return profile
