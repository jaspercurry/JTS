# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Compose candidate parts and retain timing provenance. See ADR-0319."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Literal

from jasper.active_speaker.declaration.commission_preset import resolve_commission_preset
from jasper.active_speaker.declaration.crossover_preview import build_crossover_preview
from jasper.active_speaker.declaration.draft import load_design_draft
from jasper.active_speaker.declaration.draft_inputs import drivers_by_target, resolve_design_inputs
from jasper.active_speaker.declaration.driver_fields import MeasurementGraphRefused
from jasper.active_speaker.declaration.driver_safety import driver_research_targets
from jasper.active_speaker.declaration.level_trim import declared_driver_gains
from jasper.active_speaker.declaration.preset import required_driver_roles
from jasper.active_speaker.graph.emit.filters import ProgramHeadroomExhausted
from jasper.active_speaker.graph.headroom import graph_headroom_db
from jasper.active_speaker.refusals import REASON_MEASUREMENT_BASELINE_UNAVAILABLE, REASON_SAVED_TUNE_UNAVAILABLE
from jasper.active_speaker.state_paths import baseline_profile_state_path
from jasper.active_speaker.tune.applied import applied_record_unreadable, load_applied_baseline_profile_state
from jasper.active_speaker.tune.applied_identity import layer_fingerprints
from jasper.active_speaker.tune.applied_record import recomposition_snapshot_for
from jasper.active_speaker.tune.bank import (
    BankedCandidate, CandidateBankRefusal, find_banked_candidate, load_applied_candidate, named_candidate_fingerprint,
    publish_authored_candidate,
)
from jasper.active_speaker.tune.candidate import (
    MeasuredCrossoverCandidate, candidate_room_peqs, compile_candidate_config,
)
from jasper.active_speaker.tune.compile import load_tuning_declaration, require_candidate_speaker_identity
from jasper.active_speaker.tune.rear_recipe import declared_rear
from jasper.audio_measurement.evidence_reasons import is_available
from jasper.output.topology import OutputTopology
from jasper.output.topology_store import load_output_topology_strict
from jasper.platform.id_prefix import ids_named

#: What an emitter refusal that names no code of its own is refused as.
COMPOSITION_INVALID = "composition_invalid"
DECLARED_CROSSOVER_PROGRAM_ID = "jts_declared_crossover"
BaseSource = Literal["applied", "declared"]


def emitted_config(candidate: MeasuredCrossoverCandidate) -> str:
    return compile_candidate_config(candidate, playback_device="null", room_peqs=candidate_room_peqs(candidate))


def program_charge_db(candidate: MeasuredCrossoverCandidate) -> float:
    """:func:`~jasper.active_speaker.graph.headroom.graph_headroom_db` of the graph composition compiles for
    ``candidate``, so every judge agrees with the emitter. Past the ceiling, the charge the
    emitter refused.
    """
    try:
        return graph_headroom_db(emitted_config(candidate))
    except ProgramHeadroomExhausted as exc:
        return exc.charge_db


def candidate_from_applied_profile(
    topology: OutputTopology | None, applied_profile: Mapping[str, Any],
    *, find_candidate: Callable[[str], BankedCandidate] | None = None,
) -> MeasuredCrossoverCandidate:
    """Look up the applied candidate in the candidate bank."""
    if applied_profile.get("status") != "applied":
        raise CandidateBankRefusal(REASON_SAVED_TUNE_UNAVAILABLE, "there is no applied candidate")
    if find_candidate is None and applied_profile.get("candidate_artifact_path"):
        return load_applied_candidate(
            (applied_profile.get("source") or {}).get("measured_candidate_fingerprint", ""),
            applied_profile=applied_profile,
        ).candidate
    find_candidate = find_candidate or find_banked_candidate
    fingerprint = (applied_profile.get("source") or {}).get("measured_candidate_fingerprint")
    if not fingerprint:
        raise CandidateBankRefusal(REASON_SAVED_TUNE_UNAVAILABLE, "the applied tune names no candidate")
    try:
        return find_candidate(fingerprint).candidate
    except CandidateBankRefusal as exc:
        if exc.code != "not_found":
            raise
        raise CandidateBankRefusal(REASON_SAVED_TUNE_UNAVAILABLE, "the applied candidate is not banked") from exc


def candidate_from_design_draft(
    topology: OutputTopology, design_draft: Mapping[str, Any],
) -> MeasuredCrossoverCandidate:
    """Build the declared crossover, trims and computed cardioid in memory, without measured layers (ADR-0509)."""
    preview = build_crossover_preview(design_draft)
    preset = resolve_commission_preset(topology, preview)
    gains, _, _, issues = declared_driver_gains(required_driver_roles(preset.way_count), preview["drivers"])
    rear = declared_rear(topology) or {}
    return MeasuredCrossoverCandidate(
        program_id=DECLARED_CROSSOVER_PROGRAM_ID, analysis={"measurement_status": "unmeasured", "issues": issues},
        source_preset=preset, role_attenuations_db=gains, rear_calibration=rear if is_available(rear) else {},
    )


def _declared(topology: OutputTopology) -> tuple[MeasuredCrossoverCandidate, dict[str, Any]]:
    """The declared tune and the design draft it is made from."""
    draft = load_design_draft(topology=topology)
    return candidate_from_design_draft(topology, draft), draft


def _require_this_speaker(candidate: MeasuredCrossoverCandidate, topology: OutputTopology) -> None:
    require_candidate_speaker_identity(candidate, resolve_commission_preset(
        topology, build_crossover_preview(load_design_draft(topology=topology))))


def is_for_this_speaker(candidate: MeasuredCrossoverCandidate) -> bool:
    """Whether ``candidate`` was made for today's drivers and layout: an apply refuses any other tune."""
    try:
        _require_this_speaker(candidate, load_output_topology_strict())
    except (CandidateBankRefusal, OSError, ValueError):
        return False
    return True


def tuning_base(*, bank: bool = True) -> tuple[BankedCandidate, Mapping[str, Any], BaseSource]:
    """The base of a tuning call that names none: the applied tune, else the declared tune, which ``bank`` banks
    as a run does; with the applied state it was read from, empty for the declared tune. See ADR-0465.

    An applied tune that does not load, or that was made for other drivers or another layout, refuses as
    :data:`REASON_SAVED_TUNE_UNAVAILABLE`: ``apply --reset all`` plays the declared tune in its place."""
    code = REASON_MEASUREMENT_BASELINE_UNAVAILABLE
    try:
        topology, state = load_output_topology_strict(), load_applied_baseline_profile_state()
        if state is None and applied_record_unreadable():
            code = REASON_SAVED_TUNE_UNAVAILABLE
            raise ValueError("the applied tune's record cannot be read")
        if state is not None:
            code = REASON_SAVED_TUNE_UNAVAILABLE
            applied = candidate_from_applied_profile(topology, state)
            _require_this_speaker(applied, topology)
            return BankedCandidate(applied, "", "", baseline_profile_state_path()), state, "applied"
        return declared_tune(topology, bank=bank), {}, "declared"
    except (CandidateBankRefusal, OSError, ValueError) as exc:
        raise MeasurementGraphRefused(code, str(exc)) from exc


def declared_tune(topology: OutputTopology, *, bank: bool = True) -> BankedCandidate:
    """The declared tune, banked as a run banks it unless not ``bank`` (ADR-0465)."""
    declared, _ = _declared(topology)
    return publish_authored_candidate(declared) if bank else BankedCandidate(declared, "", "", Path())


def named_base(typed: str, *, root: Path | None = None, bank: bool = True) -> BankedCandidate:
    """The base a call names: a banked tune by its fingerprint or a unique start of it, else the declared tune by
    the id ``status`` shows for it, banked or not (banked here unless not ``bank``, as a run banks it). See
    ADR-0465."""
    try:
        return find_banked_candidate(named_candidate_fingerprint(typed, root=root), root=root)
    except CandidateBankRefusal as exc:
        if exc.code != "not_found":
            raise
        try:
            declared, _, source = tuning_base(bank=False)
        except MeasurementGraphRefused:
            raise exc from None
        if source != "declared" or not ids_named(typed.strip(), [declared.fingerprint]):
            raise
        return publish_authored_candidate(declared.candidate, root=root) if bank else declared


def baseline_candidate_id() -> str:
    return tuning_base()[0].fingerprint


def declared_tune_is_ready() -> bool:
    """Whether the declared tune can be made and each driver of an active speaker is declared. If not, the person
    finishes the speaker's page first."""
    if not declared_layer_fingerprints():
        return False
    topology, draft = load_output_topology_strict(), load_design_draft(computed=False)
    declared = drivers_by_target(resolve_design_inputs(topology, draft.get("manual_settings"), draft.get("driver_research")))
    return all(target["role"] == "full_range" or target["target_id"] in declared
               for target in driver_research_targets(topology))


def declared_layer_fingerprints() -> dict[str, str]:
    """The layer fingerprints an apply of the declared tune would record, or none when it cannot be made: what a
    round measured with nothing applied played (ADR-0465 §4)."""
    try:
        topology = load_output_topology_strict()
        declared, draft = _declared(topology)
        snapshot = recomposition_snapshot_for(declared, design_draft=draft,
                                              declaration=load_tuning_declaration(topology, design_draft=draft))
    except (CandidateBankRefusal, OSError, ValueError):
        return {}
    return layer_fingerprints({"recomposition_snapshot": snapshot})
