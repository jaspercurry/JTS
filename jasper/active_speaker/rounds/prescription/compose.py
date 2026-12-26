# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Compose a prescription's sections onto a base candidate. See ADR-0319."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from typing import Any, Literal

from jasper.active_speaker.crossover.topology_prescription import apply_topology_pin
from jasper.active_speaker.declaration.preset import required_driver_roles
from jasper.active_speaker.graph.emit.filters import ProgramHeadroomExhausted
from jasper.active_speaker.plan.programs import PRESCRIPTION_SECTIONS, PROGRAM_ROWS, PURPOSE_SPEAKER
from jasper.active_speaker.tune.bank import BankedCandidate, CandidateBankRefusal
from jasper.active_speaker.tune.base import emitted_config
from jasper.active_speaker.tune.candidate import (
    ROOM_MEDIAN_FIELD, MeasuredCrossoverAlignment, MeasuredCrossoverCandidate, alignment_to_candidate_fields,
    prove_candidate_config,
)

COMPOSITION_KIND = "jts_candidate_composition"
AlignmentSource = Literal["document", "cleared", "saved", "measured", "base"]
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


def resolve_alignment(
    base: MeasuredCrossoverCandidate, selected: Mapping[str, Any], *, roles: Sequence[str],
    saved: Mapping[str, Any] | None, read: Mapping[str, Any],
) -> tuple[MeasuredCrossoverAlignment, AlignmentSource]:
    """Resolve timing once for the trial graph and apply record. See ADR-0319."""
    from jasper.audio_measurement.program_analysis.model import TIMING_MEASURED  # lazy: import cost

    if "alignment" in selected:
        pin = selected["alignment"]
        if not pin:
            return MeasuredCrossoverAlignment(), "cleared"
        delay_us, role, _ = alignment_to_candidate_fields(
            {"alignment_status": "ok", "delay_us": pin.delay_us}, roles=roles)
        polarity = (pin.polarity if role else None) or base.alignment.polarity or "keep"
        return MeasuredCrossoverAlignment(delay_us, role, polarity), "document"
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
        text = emitted_config(candidate)
    except ProgramHeadroomExhausted as exc:
        raise CandidateBankRefusal(exc.code, str(exc), evidence=exc.evidence) from exc
    prove_candidate_config(candidate, text)
    return candidate
