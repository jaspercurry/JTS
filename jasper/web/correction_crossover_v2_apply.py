# SPDX-FileCopyrightText: 2026 Jasper Curry
# SPDX-License-Identifier: Apache-2.0
"""Compose, check, load and record a declared or banked candidate."""
from __future__ import annotations

from jasper.active_speaker.crossover_v2 import durable_state as v2durable
from jasper.web import correction_crossover_v2_state as v2state

import logging
from pathlib import Path
from typing import Any, Callable, Mapping

from jasper.active_speaker import applied_tune, baseline_apply, baseline_profile, baseline_record
from jasper.active_speaker.graph import bass_extension
from jasper.active_speaker.candidate_bank import CandidateBankRefusal, bank_candidate, find_banked_candidate, load_applied_candidate
from jasper.active_speaker.candidate_parts import candidate_from_applied_profile, candidate_from_design_draft
from jasper.active_speaker.crossover_declaration import (
    CrossoverBelowDeclaredFloor, assert_crossover_honours_declared_floor, declaration_change_for_candidate,
)
from jasper.active_speaker.crossover_v2.refusal_copy import REASON_SAVED_TUNE_UNAVAILABLE, CrossoverV2Refused
from jasper.active_speaker.design_draft import load_design_draft
from jasper.active_speaker.measured_crossover_candidate import MeasuredCrossoverCandidate, MeasuredCrossoverCandidateError, candidate_on_declaration
from jasper.active_speaker.measurement_emit import MeasurementGraphRefused, compile_tuning_graph, load_tuning_declaration
from jasper.active_speaker.profile import ActiveSpeakerConfigError
from jasper.active_speaker.program_headroom import written_headroom_db
from jasper.active_speaker.state_paths import baseline_candidate_config_path, baseline_config_path
from jasper.platform.atomic_io import CONFIG_FILE_MODE, atomic_write_text
from jasper.dsp_control.dsp_apply import DspApplyError, dsp_writer_lock, validate_camilla_config
from jasper.platform.json_fields import sha256_text, utc_now_iso
from jasper.platform.log_event import log_event
from jasper.audio_routes.output_topology_store import load_output_topology
from jasper.sound import settings as sound_settings
from .sound_design_draft import apply_measured_crossover_geometry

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
    async with dsp_writer_lock(baseline_config_path().parent, source="active_speaker_baseline_apply"):
        try:
            restored = baseline_profile.applied_previous(baseline_profile.load_baseline_profile_state()) if undo else None
            if undo and restored is None:
                raise CrossoverV2Refused("Nothing was applied before this tune.", code=baseline_profile.REASON_NO_PREVIOUS_TUNE)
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
            incumbent = baseline_profile.load_applied_baseline_profile_state()
            declaration = load_tuning_declaration(topology, design_draft=draft)
            if selected is None and incumbent and incumbent.get("candidate_artifact_path"):
                banked = load_applied_candidate(
                    (incumbent.get("source") or {}).get("measured_candidate_fingerprint", ""), applied_profile=incumbent)
                selected = banked.candidate
            if selected is None:
                selected = (candidate_from_applied_profile(topology, incumbent) if incumbent is not None
                             else candidate_from_design_draft(topology, draft))
            expected = selected.fingerprint
            assert_crossover_honours_declared_floor(candidate_on_declaration(selected, declaration.preset).source_preset)
            preference_filters, trim_db = sound_settings.saved_sound_layers()
            text = compile_tuning_graph(declaration, candidate=selected,
                preference_filters=preference_filters, output_trim_db=trim_db)
            sha = sha256_text(text)
            proof = bass_extension.prove_desired_graph(topology, text, snapshot=baseline_record.recomposition_snapshot_for(
                selected, declaration=declaration, design_draft=draft))
            if not bass_extension.desired_graph_approved(proof):
                raise CrossoverV2Refused("graph safety proof failed", code="baseline_graph_safety_proof_failed",
                                         issues=proof.issues)
            target = baseline_candidate_config_path(text)
            # One instant stamps the record and its measured timing.
            applied_at = utc_now_iso()
            prepared = baseline_record.prepare_applied_baseline_profile(banked or bank_candidate(selected), declaration=declaration, design_draft=draft,
                config_path=target, config_sha256=sha, applied_at=applied_at,
                saved_timing=(restored if restored is not None else incumbent or {}).get("timing"))
            prepared.update(issues=list(selected.analysis.get("issues") or []),
                            candidate_fingerprint=baseline_profile.baseline_candidate_fingerprint(prepared))
            if from_saved_draft or validate_before_load:
                atomic_write_text(target, text, mode=CONFIG_FILE_MODE)
                if not validate_camilla_config(target).ok_to_apply:
                    raise CrossoverV2Refused("invalid configuration", code="baseline_config_validation_failed")
            # For analysis only, never compensated at the fader (#1811).
            offset = written_headroom_db(_persisted_text(incumbent)) - written_headroom_db(text)
            summary = v2durable.candidate_summary(selected, topology_pinned=True)
            change = declaration_change_for_candidate(source_preset=selected.source_preset, design_draft=draft)
            load_config, get_current_config_path = v2state.baseline_apply_seams(camilla_factory())
            baseline_apply.apply_started(topology, prepared)
            async with baseline_apply.load_composed_graph(text, source="active_speaker_baseline_apply", profile=prepared,
                    load_config=load_config, get_current_config_path=get_current_config_path,
                    applied_at=applied_at) as (applied, profile):
                with v2state.v2_state_locked(timeout_s=v2state.POST_COMMIT_STATE_LOCK_TIMEOUT_S):
                    v2state.observe_apply_success(summary)
                update: dict[str, Any] = {"status": "unchanged"}
                if change:
                    try:
                        apply_measured_crossover_geometry(
                            between_roles=change.between_roles, configured=change.configured, selected=change.selected)
                        update = {"status": "updated"}
                    except Exception as exc:  # noqa: BLE001
                        update = {"status": "failed", "code": getattr(exc, "code", None) or getattr(exc, "reason", None) or type(exc).__name__, "error": str(exc)}
                        log_event(logger, "correction.crossover_v2_declaration_update", level=logging.WARNING, **update)
                result = await baseline_apply.apply_result(topology, profile, apply_state=applied)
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
            applied_tune.commissioning_refusal(prepared, exc)
            if not from_saved_draft:
                raise CrossoverV2Refused(str(exc), code=code, issues=getattr(exc, "issues", ())) from exc
            return {"status": "blocked", "profile": prepared, "apply": None, "issues": prepared["issues"]}
        except DspApplyError as exc:
            log_event(logger, "correction.crossover_v2_apply", status="apply_failed", code="apply_failed", candidate_fingerprint=expected)
            result = await baseline_apply.apply_result(topology, prepared, apply_state=exc.state, error=exc)
            return {**result, "issue": {"code": "apply_failed", "message": str(exc)}}


def _persisted_text(profile: Mapping[str, Any] | None) -> str | None:
    """The config ``profile`` was applied from, or None when it names no readable file."""
    path = ((profile or {}).get("config") or {}).get("path")
    try:
        return Path(str(path)).read_text(encoding="utf-8") if path else None
    except (OSError, UnicodeError):
        return None


def handle_v2_apply(raw: Mapping[str, Any], run_async: Any, camilla_factory: Any) -> dict[str, Any]:
    return run_async(apply_candidate(str(raw.get("expected_candidate_fingerprint") or "").strip(),
                                    camilla_factory=camilla_factory, undo=raw.get("undo") is True))
