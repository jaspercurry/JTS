# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""One round's banked evidence, gathered into one document a reader can answer.

Grades nothing and writes nothing. Its one impurity is reading JSON files: the
round's own, and views filed beside it (the classification and H2/H3 views into
:data:`DERIVED_VIEWS`, which the fingerprint skips; the room view into
``contracts``, which it covers, ADR-0371). No clock, no network, no CamillaDSP
handle.

Absence is a code, never merged with another: ``source_absent`` (the artifact
was not handed to this builder), ``source_unreadable`` (it was, and could not
be read) and ``field_null`` (it was read, and the field is null).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from jasper.active_speaker.design_draft import design_draft_view
from jasper.active_speaker.measured_crossover_candidate import MeasuredCrossoverCandidateError
from jasper.audio_measurement.evidence_reasons import EVIDENCE_NOT_BANKED, unavailable
from jasper.audio_measurement.measurement_geometry import DECLARED_GEOMETRY_UNREADABLE, read_declared_geometry
from jasper.platform.json_fields import as_mapping

from ...driver_safety import driver_passbands_from_safety_profile
from ..prescription_contract import (
    SECTIONS,
    contract_digests,
    contract_programs,
    prescription_contracts,
)
from ..record_index import Measurement, bundle_measurements
from ..round_inputs import (
    NO_ROUND_ARTIFACTS_REASON,
    ROUND_INPUT_ERRORS,
    CrossoverEvidencePacketError,
    RoundInputs,
    RoundViewsError,
    bank_of,
    banked_packet,
    contract_sources,
    round_artifact_dir,
    round_inputs,
)
from .incumbent import (
    _incumbent_block,
    applied_profile_source,
    read_applied_profile,
)
from .offline_reads import (
    CLASSIFICATION_ARTIFACT,
    HARMONICS_ARTIFACT,
    SOURCE_UNREADABLE,
    _derived_views_block,
    absence,
    read_json,
)
from .positions import (
    POSITIONS_SUBDIR,
    _lateral_poses_block,
)
from .readers import (
    DERIVED_VIEWS,
    PACKET_KIND,
    PACKET_SCHEMA_VERSION,
    _fingerprint,
    fingerprinted,
    packet_driver_passbands_hz,
    packet_feature_classifications,
)
from .uncertainty import _capture_snr_block

__all__ = [
    "CLASSIFICATION_ARTIFACT",
    "DERIVED_VIEWS",
    "HARMONICS_ARTIFACT",
    "NO_CANDIDATE_TAKES",
    "NO_ROUND_ARTIFACTS_REASON",
    "PACKET_KIND",
    "PACKET_SCHEMA_VERSION",
    "CrossoverEvidencePacketError",
    "EVIDENCE_KEY",
    "EVIDENCE_NOT_BANKED",
    "build_crossover_evidence_packet",
    "build_round_evidence",
    "contract_currency",
    "fingerprinted",
    "round_evidence",
    "packet_driver_passbands_hz",
    "packet_feature_classifications",
    "round_artifact_dir",
    "applied_profile_source",
]

#: ``packet.json``'s copy of the packet its bank built, less the derived views
#: and the fingerprint, which ``packet.json`` carries beside it.
EVIDENCE_KEY = "evidence"

def _declared_geometry_block(path: Path | None) -> dict[str, Any]:
    """The household's own tape measure, in metres, or WHICH absence this is.

    Read from the path the CALLER resolved. ``None`` is a round that banked no
    declaration, a different fact from one this install could not read.
    """

    geometry, error = read_declared_geometry(path)
    if error is not None:
        refused = getattr(error, "field", None)
        return {**absence(DECLARED_GEOMETRY_UNREADABLE, False, "declared_geometry", f"unreadable: {type(error).__name__}"),
                **({"refused_field": refused} if refused else {})}
    if geometry is None:
        return absence("source_absent", False, "declared_geometry")
    return geometry.to_dict()


#: No banked take names a candidate. A candidate scope refuses a spec without
#: one, so the round cycled no candidates.
NO_CANDIDATE_TAKES = "no_candidate_takes"


def _candidates_block(rows: Sequence[Measurement]) -> dict[str, Any]:
    """Which candidates this round played, and at which poses.

    Selected on the take index's ``candidate_id`` column across EVERY phase (the
    engine's capture record carries no phase). An INVENTORY, not a verdict.
    """
    labelled = [row for row in rows if row.candidate_id]
    if not labelled:
        return absence(NO_CANDIDATE_TAKES, False, "banked takes' candidate_id")
    by_candidate: dict[str, list[Measurement]] = {}
    for row in labelled:
        by_candidate.setdefault(row.candidate_id, []).append(row)
    candidates = []
    for candidate_id in sorted(by_candidate):
        takes = by_candidate[candidate_id]
        poses = sorted(
            {(row.position_deg, row.vertical_deg) for row in takes},
            # A take with no commanded bearing sorts last rather than raising.
            key=lambda pose: (pose[0] is None, pose[0] or 0, pose[1]),
        )
        candidates.append({
            "candidate_id": candidate_id,
            "n_takes": len(takes),
            "poses": [
                {"position_deg": position_deg, "vertical_deg": vertical_deg}
                for position_deg, vertical_deg in poses
            ],
        })
    return {
        "status": "available",
        "candidates": candidates,
        "source": (
            f"{POSITIONS_SUBDIR}/<take_id>.json candidate_id, selected through "
            "record_index.bundle_measurements"
        ),
        "note": (
            "two candidates measured at different poses are not comparable on "
            "these takes alone; the candidate cycle holds one pose and swaps "
            "the graph under it"
        ),
    }


def _drivers_block(draft: Mapping[str, Any], reason: str, detail: str) -> dict[str, Any]:
    """Each role's own declared band: the bound a per-driver filter sits inside.

    Composed by :func:`~.driver_prescription.driver_passbands_from_safety_profile`
    from the design draft's ``driver_safety_profile``. Deliberately NOT derived
    from ``branch_chain.radiating_band_hz``, which is the narrower bound on a
    LIFT; the whole driver is meant to be correctable.
    """
    profile = as_mapping(design_draft_view(draft).get("driver_safety_profile"))
    passbands = driver_passbands_from_safety_profile(profile)
    absent = absence(reason, bool(passbands), "driver_safety_profile.targets", detail)
    if absent:
        return absent
    return {
        "status": "available",
        "passbands_hz": {
            role: [lo, hi] for role, (lo, hi) in sorted(passbands.items())
        },
        "source": (
            "design_draft.driver_safety_profile.targets[].measurement_band_hz, "
            "floored/capped by that target's own required_protection_filters"
        ),
        "issues": profile.get("issues", []),
        "note": (
            "the driver's published response range narrowed by whatever "
            "protective corners it declares. A per-driver prescription's "
            "filters must sit inside the band of the role they name"
        ),
    }


def build_crossover_evidence_packet(
    session_dir: Path,
    *,
    round_context: RoundInputs | None = None,
    driver_draft_path: Path | None = None,
    applied_profile_path: Path | None = None,
    declared_geometry_path: Path | None = None,
) -> dict[str, Any]:
    """Assemble one round's banked evidence into one versioned document.

    ``session_dir`` is a commissioning bundle: an ``info.json`` beside an
    ``evidence/v1/artifacts/crossover_v2/<capture-session-id>/`` directory
    holding the run manifest and the per-take records.

    Every other path is OPTIONAL and INJECTED, never resolved here, so a round's
    ``packet_fingerprint`` cannot depend on the BUILDING machine. Each absence
    costs the packet something:

    * ``applied_profile_path`` — the applied-baseline-profile SSOT, which
      answers "what is this speaker playing" for ``incumbent``; without it a
      per-driver prescription's displacement is ``unknown``. See
      :func:`_incumbent_block`.
    * ``driver_draft_path`` — the design draft used to compute driver limits;
      without it the per-driver prescription class refuses by name.
    * ``declared_geometry_path`` — the household's declared rig geometry, the
      only source for the room's entanglement floor.

    Raises :class:`CrossoverEvidencePacketError` only when ``session_dir`` is
    not a crossover-v2 session bundle at all.
    """
    if not session_dir.is_dir():
        raise CrossoverEvidencePacketError(f"not a directory: {session_dir}")
    info_raw = _bundle_info(session_dir)
    round_dir, round_reason = round_artifact_dir(session_dir)
    if round_dir is None:
        raise CrossoverEvidencePacketError(f"{round_reason}: {session_dir}")

    inputs = round_context or round_inputs(session_dir)
    applied_profile, profile_reason, profile_detail = read_applied_profile(applied_profile_path)

    draft_raw: Any = None
    draft_reason, draft_detail = "source_absent", "no driver design draft was supplied"
    if driver_draft_path is not None:
        draft_raw, draft_reason, draft_detail = read_json(driver_draft_path)
    take_rows = bundle_measurements(session_dir)
    packet: dict[str, Any] = {
        "artifact_schema_version": PACKET_SCHEMA_VERSION,
        "kind": PACKET_KIND,
        "session": {
            **_bundle_session(info_raw),
            "capture_session_id": round_dir.name,
            "declared_geometry": _declared_geometry_block(declared_geometry_path),
            "note": (
                "bundle_session_id and capture_session_id are different id "
                "namespaces; the round artifacts are filed under the capture id"
            ),
        },
        "incumbent": _incumbent_block(applied_profile, profile_reason, profile_detail),
        "lateral_poses": _lateral_poses_block(session_dir, take_rows),
        "candidates": _candidates_block(take_rows),
        "capture_snr": _capture_snr_block(session_dir, take_rows),
        "drivers": _drivers_block(as_mapping(draft_raw), draft_reason, draft_detail),
        "contracts": _contract_digests(inputs, as_mapping(draft_raw), applied_profile),
        DERIVED_VIEWS: _derived_views_block(inputs),
    }
    packet["packet_fingerprint"] = _fingerprint(packet)
    return packet


def _contract_digests(inputs: RoundInputs, draft: Mapping[str, Any],
                      applied_profile: dict[str, Any] | None) -> dict[str, Any]:
    """Each contract section's digest. A section the round's banked candidate refuses is a gap
    with that refusal's code, so the packet still builds from banked inputs (ADR-0371)."""
    sources = {**contract_sources(inputs), "draft": draft, "applied_profile": applied_profile or {}}
    programs = contract_programs(sources)
    digests: dict[str, Any] = {}
    for name in (section for section in SECTIONS if section in programs):
        try:
            digests.update(contract_digests(prescription_contracts(programs=(name,), **sources)))
        except MeasuredCrossoverCandidateError as exc:
            digests[name] = absence(exc.code, False, "candidate.json")
    return digests


def contract_currency(inputs: RoundInputs) -> dict[str, Any] | None:
    """Whether the contract digests a banked round's packet stores are the ones its bank's
    inputs give under the code that runs now.

    ``None`` when no bank stored the round's contracts. A bank input that cannot be read leaves
    ``contract_current`` null beside an ``error`` gap.
    """
    # See ADR-0371
    bank = bank_of(inputs)
    banked = inputs if inputs.banked or bank is None else round_inputs(bank)
    stored = as_mapping(banked_packet(banked).get(EVIDENCE_KEY)).get("contracts")
    round_dir, _ = round_artifact_dir(banked.session_dir)
    if not isinstance(stored, dict) or round_dir is None:
        return None
    try:
        draft = read_json(banked.design_draft_path)[0] if banked.design_draft_path else None
        now = _contract_digests(banked, as_mapping(draft), applied_profile_source(banked.applied_profile_path)[0])
    except ROUND_INPUT_ERRORS as exc:
        return {"contract_current": None, "stored": stored, "now": None, "error": unavailable(SOURCE_UNREADABLE, str(exc))}
    return {"contract_current": stored == now, "stored": stored, "now": now}


def build_round_evidence(inputs: RoundInputs) -> dict[str, Any]:
    """The packet built from the round's own inputs, as its bank builds it."""
    return build_crossover_evidence_packet(
        inputs.session_dir, round_context=inputs,
        driver_draft_path=inputs.design_draft_path, applied_profile_path=inputs.applied_profile_path,
        declared_geometry_path=inputs.declared_geometry_path,
    )


def _bundle_info(session_dir: Path) -> dict[str, Any]:
    info_raw, info_reason, info_detail = read_json(session_dir / "info.json")
    if not isinstance(info_raw, dict):
        raise CrossoverEvidencePacketError(f"bundle missing a readable info.json ({info_detail or info_reason}): {session_dir}")
    return info_raw


def _bundle_session(info_raw: Mapping[str, Any]) -> dict[str, Any]:
    """The ``session`` fields the bundle's own ``info.json`` states."""
    return {
        "bundle_session_id": info_raw.get("session_id"),
        "state": info_raw.get("state"),
        "started_at": info_raw.get("started_at"),
    }


def round_evidence(inputs: RoundInputs) -> dict[str, Any]:
    """The round's packet as its bank stored it in ``packet.json``, derived views read now.

    A live session, which no bank holds, is built from its inputs. A banked
    round whose ``packet.json`` holds no :data:`EVIDENCE_KEY` refuses
    :data:`EVIDENCE_NOT_BANKED`.
    """
    # See ADR-0371, ADR-0383
    bank = bank_of(inputs)
    if bank is None:
        return build_round_evidence(inputs)
    stored = banked_packet(inputs)
    evidence = stored.get(EVIDENCE_KEY)
    if not isinstance(evidence, dict):
        raise RoundViewsError(f"{bank}: packet.json holds no {EVIDENCE_KEY}", code=EVIDENCE_NOT_BANKED)
    return {**evidence, DERIVED_VIEWS: _derived_views_block(inputs), "packet_fingerprint": stored.get("packet_fingerprint")}
