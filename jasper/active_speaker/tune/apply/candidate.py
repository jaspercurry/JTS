# SPDX-FileCopyrightText: 2026 Jasper Curry
# SPDX-License-Identifier: Apache-2.0
"""Compose, check, load and record a declared or banked candidate."""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Callable, Mapping

from jasper.active_speaker.tune import (
    review as tune_review, applied as tune_applied, applied_record,
)
from jasper.active_speaker.tune.apply import load as apply_load
from jasper.active_speaker.graph.proof import dynamic_bass
from jasper.active_speaker.tune.bank import CandidateBankRefusal, bank_candidate, find_banked_candidate, load_applied_candidate
from jasper.active_speaker.tune.base import candidate_from_applied_profile, candidate_from_design_draft
from jasper.active_speaker.declaration.crossover import (
    CrossoverBelowDeclaredFloor, CrossoverGeometry, assert_crossover_honours_declared_floor,
    declaration_change_for_candidate, declared_crossover_geometry, manual_settings_for_crossover,
)
from jasper.active_speaker.refusals import REASON_SAVED_TUNE_UNAVAILABLE, CrossoverV2Refused
from jasper.active_speaker.declaration.draft import load_design_draft, save_design_draft
from jasper.active_speaker.tune.candidate import MeasuredCrossoverCandidate, MeasuredCrossoverCandidateError, candidate_on_declaration
from jasper.active_speaker.declaration.driver_fields import MeasurementGraphRefused
from jasper.active_speaker.tune.compile import compile_tuning_graph, load_tuning_declaration, require_candidate_speaker_identity
from jasper.active_speaker.declaration.preset import ActiveSpeakerConfigError
from jasper.active_speaker.graph.headroom import written_headroom_db
from jasper.active_speaker.state_paths import baseline_candidate_config_path
from jasper.platform.atomic_io import CONFIG_FILE_MODE, atomic_write_text
from jasper.camilla.apply import DspApplyError, dsp_writer_lock, validate_camilla_config
from jasper.platform.json_fields import sha256_text, utc_now_iso
from jasper.platform.log_event import log_event
from jasper.output.topology_store import load_output_topology
from jasper.sound import settings as sound_settings

logger = logging.getLogger(__name__)

async def apply_candidate(
    candidate: MeasuredCrossoverCandidate | str | None = None, *,
    camilla_factory: Callable[[], Any],
    validate_before_load: bool = False,
    undo: bool = False,
) -> dict[str, Any]:
    """Compose, prove, load and record ``candidate``: a banked fingerprint, a candidate, or None for the saved
    draft. ``undo`` applies the record's ``previous`` tune again, on the timing it played with."""
    from_saved_draft = candidate is None and not undo
    expected = candidate if isinstance(candidate, str) else ""
    prepared: dict[str, Any] = {}
    async with dsp_writer_lock(source="active_speaker_baseline_apply"):
        try:
            restored = tune_applied.applied_previous(tune_applied.load_baseline_profile_state()) if undo else None
            if undo and restored is None:
                raise CrossoverV2Refused("Nothing was applied before this tune.", code=tune_applied.REASON_NO_PREVIOUS_TUNE)
            if restored is not None:
                candidate = expected = str(restored["tune"])
            if isinstance(candidate, str):
                try:
                    banked = find_banked_candidate(candidate)
                except CandidateBankRefusal as exc:
                    if restored is None or exc.code != "not_found":
                        raise
                    raise CandidateBankRefusal(REASON_SAVED_TUNE_UNAVAILABLE, "the tune applied before cannot be read") from exc
                selected = banked.candidate
            else:
                banked, selected = None, candidate
            topology = load_output_topology()
            draft = load_design_draft(topology=topology)
            incumbent = tune_applied.load_applied_baseline_profile_state()
            declaration = load_tuning_declaration(topology, design_draft=draft)
            if selected is None and incumbent and incumbent.get("candidate_artifact_path"):
                banked = load_applied_candidate(
                    (incumbent.get("source") or {}).get("measured_candidate_fingerprint", ""), applied_profile=incumbent)
                selected = banked.candidate
            if selected is None:
                selected = (candidate_from_applied_profile(topology, incumbent) if incumbent is not None
                             else candidate_from_design_draft(topology, draft))
            expected = selected.fingerprint
            require_candidate_speaker_identity(selected, declaration.preset)
            assert_crossover_honours_declared_floor(candidate_on_declaration(selected, declaration.preset).source_preset)
            preference_filters, trim_db = sound_settings.saved_sound_layers()
            text = compile_tuning_graph(declaration, candidate=selected,
                preference_filters=preference_filters, output_trim_db=trim_db)
            sha = sha256_text(text)
            proof = dynamic_bass.prove_desired_graph(topology, text, snapshot=applied_record.recomposition_snapshot_for(
                selected, declaration=declaration, design_draft=draft))
            if not dynamic_bass.desired_graph_approved(proof):
                raise CrossoverV2Refused("graph safety proof failed", code="baseline_graph_safety_proof_failed",
                                         issues=proof.issues)
            target = baseline_candidate_config_path(text)
            # One instant stamps the record and its measured timing.
            applied_at = utc_now_iso()
            prepared = applied_record.prepare_applied_baseline_profile(banked or bank_candidate(selected), declaration=declaration, design_draft=draft,
                config_path=target, config_sha256=sha, applied_at=applied_at,
                saved_timing=(restored if restored is not None else incumbent or {}).get("timing"))
            prepared.update(issues=list(selected.analysis.get("issues") or []),
                            candidate_fingerprint=tune_applied.baseline_candidate_fingerprint(prepared))
            if from_saved_draft or validate_before_load:
                atomic_write_text(target, text, mode=CONFIG_FILE_MODE)
                if not validate_camilla_config(target).ok_to_apply:
                    raise CrossoverV2Refused("invalid configuration", code="baseline_config_validation_failed")
            # For analysis only, never compensated at the fader (#1811).
            offset = written_headroom_db(_persisted_text(incumbent)) - written_headroom_db(text)
            change = declaration_change_for_candidate(source_preset=selected.source_preset, design_draft=draft)
            camilla = camilla_factory()
            apply_load.apply_started(topology, prepared)
            async with apply_load.load_composed_graph(text, source="active_speaker_baseline_apply", profile=prepared,
                    load_config=lambda path: camilla.set_config_file_path(path, best_effort=False),
                    get_current_config_path=lambda: camilla.get_config_file_path(best_effort=False),
                    applied_at=applied_at) as (applied, profile):
                update: dict[str, Any] = {"status": "unchanged"}
                if change:
                    try:
                        apply_measured_crossover_geometry(
                            between_roles=change.between_roles, configured=change.configured, selected=change.selected)
                        update = {"status": "updated"}
                    except Exception as exc:  # noqa: BLE001
                        update = {"status": "failed", "code": getattr(exc, "code", None) or getattr(exc, "reason", None) or type(exc).__name__, "error": str(exc)}
                        log_event(logger, "correction.crossover_v2_declaration_update", level=logging.WARNING, **update)
                result = await apply_load.apply_result(topology, profile, apply_state=applied)
            log_event(logger, "correction.crossover_v2_apply", status="applied", candidate_fingerprint=expected, config_sha256=sha,
                      expected_post_apply_offset_db=round(offset, 3))
            if update["status"] == "failed":
                result = {**result, "status": "needs_attention", "code": "declaration_update_failed",
                          "issues": [{"code": "declaration_update_failed", "message": "The crossover is applied to the "
                                      "speaker, but the speaker setup could not record it."}, *result["issues"]]}
            return {**result, "declaration_update": update, "expected_post_apply_offset_db": round(offset, 3)}
        except (CandidateBankRefusal, CrossoverV2Refused, MeasurementGraphRefused,
                MeasuredCrossoverCandidateError, ActiveSpeakerConfigError, CrossoverBelowDeclaredFloor) as exc:
            code = getattr(exc, "code", None) or getattr(exc, "reason", None) or "compose_refused"
            log_event(logger, "correction.crossover_v2_apply", status="blocked", code=code, candidate_fingerprint=expected)
            tune_review.commissioning_refusal(prepared, exc)
            if not from_saved_draft:
                raise CrossoverV2Refused(str(exc), code=code, issues=getattr(exc, "issues", ())) from exc
            return {"status": "blocked", "profile": prepared, "apply": None, "issues": prepared["issues"]}
        except DspApplyError as exc:
            log_event(logger, "correction.crossover_v2_apply", status="apply_failed", code="apply_failed", candidate_fingerprint=expected)
            result = await apply_load.apply_result(topology, prepared, apply_state=exc.state, error=exc)
            return {**result, "issue": {"code": "apply_failed", "message": str(exc)}}


def _persisted_text(profile: Mapping[str, Any] | None) -> str | None:
    """The config ``profile`` was applied from, or None when it names no readable file."""
    path = ((profile or {}).get("config") or {}).get("path")
    try:
        return Path(str(path)).read_text(encoding="utf-8") if path else None
    except (OSError, UnicodeError):
        return None


def apply_measured_crossover_geometry(
    *, between_roles: tuple[str, str], configured: CrossoverGeometry, selected: CrossoverGeometry,
) -> dict[str, Any]:
    """Write a measured crossover onto the declaration, fsynced.

    Corner, filter type and slope go in one write: ``speaker_identity()`` includes the
    crossover regions, slope and all, so a candidate measured at another slope is as
    unreconcilable with the saved declaration as one measured at another corner.
    """
    topology = load_output_topology()
    draft = load_design_draft(topology=topology)
    current = declared_crossover_geometry(draft, between_roles)
    if current is None or not current.matches(configured):
        raise ValueError("Sound changed since this measurement; review afresh")
    saved = save_design_draft(
        topology, driver_research=draft.get("driver_research"),
        manual_settings=manual_settings_for_crossover(draft, between_roles, selected),
        operator_inputs=draft.get("operator_inputs"), durable=True,
    )
    summary = saved.get("summary") or {}
    log_event(
        logger, "sound.active_speaker_design_draft_save", status=str(saved.get("status")),
        topology_id=topology.topology_id, driver_count=str(summary.get("driver_count")),
        candidate_count=str(summary.get("crossover_candidate_count")),
        manual_driver_count=str(summary.get("manual_driver_count")),
        manual_candidate_count=str(summary.get("manual_crossover_candidate_count")),
        safety_profile_issues=",".join(
            issue["code"] for issue in (saved.get("driver_safety_profile") or {}).get("issues", [])),
        issues=len(saved.get("issues") or []),
    )
    return saved
