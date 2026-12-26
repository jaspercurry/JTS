# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Compose candidate parts and retain timing provenance. See ADR-0319."""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
from pathlib import Path
from typing import Any, Literal

from jasper.audio_measurement.evidence_reasons import is_available
from jasper.output.topology import OutputTopology
from jasper.output.topology_store import load_output_topology_strict
from jasper.platform.id_prefix import ids_named

from .camilla_yaml import ProgramHeadroomExhausted
from .candidate_bank import (
    BankedCandidate, CandidateBankRefusal, find_banked_candidate, load_applied_candidate, named_candidate_fingerprint,
    publish_authored_candidate,
)
from .applied_identity import layer_fingerprints
from .baseline_profile import applied_record_unreadable, load_applied_baseline_profile_state
from .baseline_record import recomposition_snapshot_for
from .crossover_v2.refusal_copy import REASON_MEASUREMENT_BASELINE_UNAVAILABLE, REASON_SAVED_TUNE_UNAVAILABLE
from .crossover_v2.topology_prescription import apply_topology_pin
from .crossover_preview import build_crossover_preview
from .design_draft import load_design_draft
from .commission_wiring import resolve_commission_preset
from .measured_crossover_candidate import (
    ROOM_MEDIAN_FIELD,
    MeasuredCrossoverAlignment,
    MeasuredCrossoverCandidate,
    candidate_room_peqs,
    compile_candidate_config,
    prove_candidate_config,
)

from .level_trim import declared_driver_gains
from ._common import MeasurementGraphRefused
from .measurement_emit import load_tuning_declaration
from .measurement_programs import PRESCRIPTION_SECTIONS, PROGRAM_ROWS, PURPOSE_SPEAKER
from .profile import required_driver_roles
from .program_headroom import graph_headroom_db
from .rear_recipe import declared_rear
from .state_paths import baseline_profile_state_path

COMPOSITION_KIND = "jts_candidate_composition"
#: What an emitter refusal that names no code of its own is refused as.
COMPOSITION_INVALID = "composition_invalid"
DECLARED_CROSSOVER_PROGRAM_ID = "jts_declared_crossover"
AlignmentSource = Literal["document", "cleared", "saved", "measured", "base"]
BaseSource = Literal["applied", "declared"]
_SPEAKER_SECTIONS = frozenset(section.name for row in PROGRAM_ROWS if row.purpose == PURPOSE_SPEAKER
                              for section in row.sections)


def _source(parent: BankedCandidate) -> dict[str, str]:
    return {"fingerprint": parent.fingerprint, "artifact_path": str(parent.path)}


def _linearization_entry(filters: Any, *, role: str, roles: Collection[str]) -> dict[str, Any]:
    if (
        role not in roles or not isinstance(filters, Sequence) or isinstance(filters, (str, bytes))
        or any(not isinstance(item, Mapping) for item in filters)
    ):
        raise CandidateBankRefusal("composition_filters_invalid", f"invalid filters for {role}")
    return {"filters": [dict(item) for item in filters]}


def _emitted(candidate: MeasuredCrossoverCandidate) -> str:
    return compile_candidate_config(candidate, playback_device="null", room_peqs=candidate_room_peqs(candidate))


def program_charge_db(candidate: MeasuredCrossoverCandidate) -> float:
    """:func:`~.program_headroom.graph_headroom_db` of the graph composition compiles for
    ``candidate``, so every judge agrees with the emitter. Past the ceiling, the charge the
    emitter refused.
    """
    try:
        return graph_headroom_db(_emitted(candidate))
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


def tuning_base(*, bank: bool = True) -> tuple[BankedCandidate, Mapping[str, Any], BaseSource]:
    """The base of a tuning call that names none: the applied tune, else the declared tune, which ``bank`` banks
    as a run does; with the applied state it was read from, empty for the declared tune. See ADR-0465.

    An applied tune that does not load refuses as :data:`REASON_SAVED_TUNE_UNAVAILABLE`: ``apply --reset all`` plays
    the declared tune in its place."""
    code = REASON_MEASUREMENT_BASELINE_UNAVAILABLE
    try:
        topology, state = load_output_topology_strict(), load_applied_baseline_profile_state()
        if state is None and applied_record_unreadable():
            code = REASON_SAVED_TUNE_UNAVAILABLE
            raise ValueError("the applied tune's record cannot be read")
        if state is not None:
            code = REASON_SAVED_TUNE_UNAVAILABLE
            applied = candidate_from_applied_profile(topology, state)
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


def resolve_alignment(
    base: MeasuredCrossoverCandidate, selected: Mapping[str, Any], *, roles: Sequence[str],
    saved: Mapping[str, Any] | None, read: Mapping[str, Any],
) -> tuple[MeasuredCrossoverAlignment, AlignmentSource]:
    """Resolve timing once for the trial graph and apply record. See ADR-0319."""
    from jasper.audio_measurement.program_analysis.model import TIMING_MEASURED  # lazy: import cost
    from .crossover_v2.alignment_prescription import alignment_to_candidate_fields  # lazy: import cost

    if "alignment" in selected:
        pin = selected["alignment"]
        if not pin:
            return MeasuredCrossoverAlignment(), "cleared"
        fields = alignment_to_candidate_fields(pin, roles=roles)
        return MeasuredCrossoverAlignment(*fields[:2], fields[2] or base.alignment.polarity or "keep"), "document"
    source: AlignmentSource = "saved" if saved is not None else "measured"
    pair = saved if saved is not None else read.get("committed") or {}
    if saved is not None or read.get("timing_verdict") == TIMING_MEASURED:
        fields = alignment_to_candidate_fields({**pair, "alignment_status": "ok"}, roles=roles)
        return MeasuredCrossoverAlignment(*fields), source
    return base.alignment, "base"


def compose_candidate(
    base: BankedCandidate,
    *,
    rationale: str = "",
    room_prescription_sha256: str = "",
    room_measured_basis: Mapping[str, Any] | None = None,
    sections: Mapping[str, Any] | None = None,
    evidence: Mapping[str, Any] | None = None,
    base_profile: Mapping[str, Any] | None = None,
    trusted_floor_hz: float | None = None,
) -> MeasuredCrossoverCandidate:
    """Replace selected parts and retain unchanged measured timing.

    ``trusted_floor_hz`` is the floor of the round the document was judged on;
    a document that names no speaker section keeps its base's (ADR-0424)."""
    from jasper.audio_measurement.program_analysis.model import TIMING_MEASURED  # lazy: import cost
    from .crossover_v2.alignment_prescription import alignment_to_candidate_fields  # lazy: import cost

    selected = dict(sections or {})
    evidence = dict(evidence or {})
    if "topology" in selected and not selected["topology"]:
        raise CandidateBankRefusal("composition_topology_required", "the hardware topology cannot be cleared")
    preset = base.candidate.source_preset
    trims = dict(base.candidate.role_attenuations_db)
    linearization = dict(base.candidate.linearization)
    preset, _ = apply_topology_pin(selected.get("topology"), preset=preset, fc_hz=None)
    if "driver" in selected:
        driver = selected["driver"] or {}
        trims.update(driver.get("role_attenuations_db") or {})
        linearization = {**linearization, **driver["linearization"]} if driver.get("linearization") else {}
    linearization = {
        role: _linearization_entry(entry["filters"], role=role, roles=trims)
        for role, entry in linearization.items()
    }
    roles = required_driver_roles(preset.way_count)
    resolved_alignment, alignment_source = resolve_alignment(
        base.candidate, selected, roles=roles, saved=(base_profile or {}).get("timing"),
        read=(evidence.get("commissioning") or {}).get("alignment") or {},
    )
    base_analysis = base.candidate.analysis
    read = ((base_analysis.get("evidence") or {}).get("commissioning") or {}).get("alignment") or {}
    if alignment_source == "base" and read.get("committed") and (
        (base_analysis.get("resolution") or {}).get("alignment") == "measured"
        or read.get("timing_verdict") == TIMING_MEASURED
    ):
        fields = alignment_to_candidate_fields({**read["committed"], "alignment_status": "ok"}, roles=roles)
        if resolved_alignment == base.candidate.alignment == MeasuredCrossoverAlignment(*fields):
            evidence["commissioning"] = {
                **(evidence.get("commissioning") or {}), "alignment": {**read, "timing_verdict": TIMING_MEASURED},
            }
            alignment_source = "measured"
    room = dict(selected.get("room", base.candidate.room_correction) or {})
    bass = dict(selected.get("bass", base.candidate.bass_extension) or {})
    rear = dict(selected.get("rear_calibration", base.candidate.rear_calibration) or {})
    # Empty rear sections stay absent from pre-cardioid fingerprints (ADR-0322).
    names = [section.name for section in PRESCRIPTION_SECTIONS if section.compose
             and (section.name != "rear_calibration" or rear or section.name in selected)]
    resolution = {
        name: "base" if name not in selected else "document" if selected[name] else "cleared"
        for name in names
    }
    resolution["alignment"] = alignment_source
    analysis: dict[str, Any] = {
        "kind": COMPOSITION_KIND,
        "measurement_status": "unmeasured",
        "resolution": resolution,
        "evidence": evidence,
        "base": _source(base),
        "rationale": rationale,
    }
    if room and "room" not in selected:
        analysis["room_source"] = dict(base.candidate.analysis.get("room_source", {}))
        analysis["room_source"].pop("base_match", None)
    elif room:
        measured_basis = dict(room_measured_basis or {})
        analysis["room_source"] = {
            "prescription_sha256": room_prescription_sha256,
            ROOM_MEDIAN_FIELD: room["basis"][ROOM_MEDIAN_FIELD],
            "measured_basis": measured_basis,
        }
    floor = base.candidate.exclusion_evidence
    if _SPEAKER_SECTIONS & selected.keys():
        floor = {} if trusted_floor_hz is None else {"trusted_floor_hz": trusted_floor_hz}
    candidate = MeasuredCrossoverCandidate(
        program_id=COMPOSITION_KIND, analysis=analysis, source_preset=preset, role_attenuations_db=trims,
        alignment=resolved_alignment,
        linearization=linearization,
        exclusion_evidence=floor,
        blend_correction=selected.get("blend", base.candidate.blend_correction) or (),
        room_correction=room, bass_extension=bass, rear_calibration=rear,
    )
    # The room set is emitted here so the emitter's headroom charge is judged
    # at compose rather than at apply (#5909).
    try:
        text = _emitted(candidate)
    except ProgramHeadroomExhausted as exc:
        raise CandidateBankRefusal(exc.code, str(exc), evidence=exc.evidence) from exc
    prove_candidate_config(candidate, text)
    return candidate
