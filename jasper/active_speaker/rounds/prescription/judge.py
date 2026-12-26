# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Judge one document atomically; candidate_parts owns layer resolution (ADR-0303)."""
from __future__ import annotations

import json
import re
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, field, replace
from itertools import product
from pathlib import Path
from typing import Any

from jasper.active_speaker.bass import prescription as bass
from jasper.active_speaker.crossover import (
    alignment_prescription as alignment, blend_prescription as blend, topology_prescription as topology,
)
from jasper.active_speaker.crossover.alignment_evidence import commissioning_alignment, round_alignment
from jasper.active_speaker.declaration.driver_fields import MeasurementGraphRefused
from jasper.active_speaker.declaration.preset import SIDES_BY_LAYOUT, required_driver_roles
from jasper.active_speaker.drivers import prescription as driver
from jasper.active_speaker.drivers.prescription import DRIVER_TRIM_CHANGED
from jasper.active_speaker.graph import rear_stage as rear_calibration
from jasper.active_speaker.plan.phases import PHASE_MEASURE
from jasper.active_speaker.plan.programs import (
    PRESCRIPTION_SECTIONS, PROGRAM_DOCUMENT_ORDER, PURPOSE_SPEAKER, prescription_sections,
)
from jasper.active_speaker.plan.vocabulary import DRIVER_ROLE_WOOFER
from jasper.active_speaker.rear.preview import preview_rear_section
from jasper.active_speaker.refusals import refusal_copy_for
from jasper.active_speaker.room import prescription as room
from jasper.active_speaker.rounds.prescription.capture_prediction import ForwardModelError, capture_prediction
from jasper.active_speaker.rounds.prescription.compose import compose_candidate, resolve_alignment
from jasper.active_speaker.rounds.prescription.contract import (
    ADVISORY_THRESHOLDS_KEY, contract_digests, contract_json, contract_programs, prescription_contracts,
)
from jasper.active_speaker.takes.curves import take_curves
from jasper.active_speaker.takes.pose_curve import WINDOW_GATED
from jasper.active_speaker.takes.round_inputs import prescription_sources, read_run_manifest, round_inputs
from jasper.active_speaker.tune.applied import load_applied_baseline_profile_state
from jasper.active_speaker.tune.bank import BankedCandidate, CandidateBankRefusal
from jasper.active_speaker.tune.base import COMPOSITION_INVALID, program_charge_db, tuning_base
from jasper.active_speaker.tune.candidate import (
    REAR_TOPOLOGY_UNSUPPORTED, MeasuredCrossoverCandidate, MeasuredCrossoverCandidateError,
    linearization_filters_by_role,
)
from jasper.active_speaker.tune.section_rules import (
    PRESCRIPTION_MALFORMED, BlendPrescriptionRefused, advise, check_section_size, find_prohibited_keys, refuse,
)
from jasper.audio_measurement.evidence_reasons import REASON_UNREADABLE
from jasper.bass_extension.dynamic import as_dynamic_bass_descriptor, expected_boost_db
from jasper.camilla.config_contract import DEFAULT_SAMPLE_RATE
from jasper.output.speaker_layout import CardioidCabinet
from jasper.platform.json_fields import finite_float

DOCUMENT_KIND = "jts_prescription"
_SECTIONS = {section.name: section for section in PRESCRIPTION_SECTIONS}
SECTION_KINDS = {name: section.kind for name, section in _SECTIONS.items()}
SECTION_PROGRAMS = {section.name: row.purpose for row in PROGRAM_DOCUMENT_ORDER for section in row.sections}
_SECTION_LAYERS = {row.sections[0].name: row.candidate_fields[0].name for row in PROGRAM_DOCUMENT_ORDER if len(row.sections) == 1}
_JUDGE_ORDER = tuple(section.name for section in sorted(PRESCRIPTION_SECTIONS, key=lambda section: section.judge_order))
#: The seat median's takes played a layer that is added to it (ADR-0421).
ROOM_MEDIAN_PLAYED_LAYER = "room_median_played_layer"


def blamed_section(sections: Mapping[str, Any]) -> str | None:
    """The section an evidence refusal names: a stated room, whose median the round's
    set selects, else the first section stated, else the first named (document order)."""
    named = [name for name in SECTION_KINDS if name in sections]
    stated = [name for name in named if sections[name]]
    return "room" if "room" in stated else next(iter(stated or named), None)


class PrescriptionDocumentRefused(ValueError):
    def __init__(self, code: str, section: str | None, error: str, *, evidence: Mapping[str, Any] | None = None):
        super().__init__(error)
        self.code, self.section, self.error = code, section, error
        self.evidence = dict(evidence or {})

    def failure_detail(self) -> dict[str, Any]:
        """The CLI failure document's ``detail`` (ADR-0237)."""
        return {"section": self.section, "error": self.error, "evidence": self.evidence}

    def to_dict(self) -> dict[str, Any]:
        _, action = refusal_copy_for(self.code)
        return {"ok": False, "code": self.code, "section": self.section,
                "next_action": action, "error": self.error,
                **({"evidence": self.evidence} if self.evidence else {})}


@dataclass(frozen=True)
class PrescriptionEvidence:
    sources: Mapping[str, Any] = field(default_factory=lambda: prescription_sources(None))
    packet: Mapping[str, Any] = field(default_factory=dict)
    room_median_sha256: str = ""
    round_id: str = ""


def read_prescription_document(raw: Any) -> Mapping[str, Any]:
    if not isinstance(raw, Mapping) or raw.get("kind") != DOCUMENT_KIND:
        raise PrescriptionDocumentRefused("prescription_kind_unknown", None, "expected a jts_prescription document")
    if type(raw.get("schema")) is not int or raw["schema"] != 1:
        raise PrescriptionDocumentRefused("prescription_schema_unsupported", None, "unsupported document schema")
    if set(raw) - {"kind", "schema", "base", "sections", "rationale"}:
        raise PrescriptionDocumentRefused(PRESCRIPTION_MALFORMED, None, "unknown document fields")
    if "base" in raw and (not isinstance(raw["base"], str) or not raw["base"].strip()):
        raise PrescriptionDocumentRefused(PRESCRIPTION_MALFORMED, None, "base must be a tune's fingerprint or left out",
                                          evidence={"field": "base"})
    if not isinstance(raw.get("rationale"), str) or not isinstance(raw.get("sections"), Mapping):
        raise PrescriptionDocumentRefused(PRESCRIPTION_MALFORMED, None, "sections must be an object and rationale must be text")
    for name, value in raw["sections"].items():
        if name not in SECTION_KINDS:
            raise PrescriptionDocumentRefused("prescription_section_unknown", str(name), "unknown section")
        if value is not None and not isinstance(value, Mapping):
            raise PrescriptionDocumentRefused(PRESCRIPTION_MALFORMED, name, "section must be an object or null")
        prohibited = find_prohibited_keys(value) if name in {"driver", "blend", "room"} else []
        if prohibited:
            raise PrescriptionDocumentRefused(blend.PRESCRIPTION_PROHIBITED_FIELD, name, "prohibited fields", evidence={"fields": prohibited})
    return raw


def parse_vary_axis(text: str) -> tuple[tuple[str, ...], tuple[Any, ...]]:
    paths_text, separator, values_text = text.partition("=")
    paths = tuple(path.strip() for path in paths_text.split(","))
    if not separator or not all(paths) or not all(token.strip() for token in values_text.split(",")):
        raise PrescriptionDocumentRefused(PRESCRIPTION_MALFORMED, "sections", "expected PATH[,PATH...]=VALUE[,VALUE...]")
    values = []
    for token in values_text.split(","):
        try:
            value = json.loads(token)
        except json.JSONDecodeError:
            value = token.strip()
        if isinstance(value, (dict, list)):
            raise PrescriptionDocumentRefused(PRESCRIPTION_MALFORMED, "sections", "axis values must be JSON scalars")
        values.append(value)
    return paths, tuple(values)


def _vary_target(sections: Mapping[str, Any], path: str) -> tuple[Any, str | int]:
    section = path.split(".")[0]
    node: Any = sections
    try:
        for component in path.split("."):
            match = re.fullmatch(r"([^.[\]]+)(?:\[([0-9]+)\])?", component)
            if match is None:
                raise ValueError("expected a dotted key with an optional list index")
            key, index = match.groups()
            parent, node = node, node[key]
            if index is not None:
                if not isinstance(node, list):
                    raise TypeError("an index requires a list")
                key = int(index)
                parent, node = node, node[key]
        return parent, key
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        raise PrescriptionDocumentRefused(PRESCRIPTION_MALFORMED, section if section in sections else "sections",
                                          f"axis path does not resolve: {path}") from exc


def vary_document(
    document: Mapping[str, Any], axes: Sequence[tuple[tuple[str, ...], tuple[Any, ...]]],
) -> Iterator[tuple[dict[str, Any], dict[str, Any]]]:
    seen: set[str] = set()
    for paths, _ in axes:
        for path in paths:
            _vary_target(document["sections"], path)
            if path in seen:
                section = path.split(".")[0]
                raise PrescriptionDocumentRefused(PRESCRIPTION_MALFORMED, section if section in document["sections"] else "sections",
                                                  f"axis path is repeated: {path}")
            seen.add(path)
    for combination in product(*(values for _, values in axes)):
        variant = deepcopy(dict(document))
        values_by_path = {path: value for (paths, _), value in zip(axes, combination) for path in paths}
        for path, value in values_by_path.items():
            parent, key = _vary_target(variant["sections"], path)
            parent[key] = value
        yield values_by_path, variant


def _played_layers(sources: Mapping[str, Any], names: Collection[str]) -> list[str]:
    """Of ``names``, the sections whose layer the seat median's takes may have played: one a take
    did not play cleared, unless the take played its run's base and that run's applied tune carried
    none. A median whose set the run manifest does not hold may have played every one."""
    manifest = sources.get("manifest") or {}
    set_id = (sources.get("room_median") or {}).get("set_id")
    group = next((row for row in manifest.get("sets", ()) if row.get("set_id") == set_id), None)
    if group is None:
        return sorted(names)
    applied = manifest.get("incumbent") if group.get("base") else None
    takes = [take for take in group["takes"] if take.get("selected")]
    return sorted(name for name in names if (applied is None or applied.get(SECTION_PROGRAMS[name]))
                  and any(_SECTION_LAYERS[name] not in (take.get("cleared_layers") or ()) for take in takes))


def _woofer_floor_hz(manifest: Mapping[str, Any]) -> float | None:
    """The highest trusted floor of a gated woofer curve over the round's kept speaker MEASURE takes (ADR-0424)."""
    return max((floor for group in manifest.get("sets", ()) for take in group["takes"]
                if take.get("selected") and take.get("phase") == PHASE_MEASURE
                and take.get("measurement_purpose") == PURPOSE_SPEAKER
                for curve in take_curves(take, WINDOW_GATED) or () if curve.get("role") == DRIVER_ROLE_WOOFER
                and (floor := finite_float(curve.get("trusted_floor_hz"))) is not None), default=None)


def _seat_median(evidence: PrescriptionEvidence, bass_layer: Mapping[str, Any] | None,
                 adds: Collection[str]) -> tuple[room.RoomMedian, list[float] | None]:
    """The round's seat median with ``bass_layer``'s boost added on its grid, its level reference
    the measured one, and the boost; refused when its takes played a section in ``adds`` (ADR-0421)."""
    median = room.read_room_median(evidence.sources.get("room_median", {}))
    if played := _played_layers(evidence.sources, adds):
        refuse(ROOM_MEDIAN_PLAYED_LAYER, f"the seat takes played {' and '.join(played)}, which this reading adds",
               sections=played, set_id=evidence.sources["room_median"].get("set_id"))
    if not bass_layer:
        return median, None
    boost = expected_boost_db(as_dynamic_bass_descriptor(bass_layer), median.freqs_hz)
    return replace(median, median_db=median.median_db + boost), boost


def judge_topology(raw: Mapping[str, Any], contract: Mapping[str, Any], *, way_count: int) -> topology.TopologyPrescription:
    """The topology door, read with its section ``contract``: the one call every topology section goes through."""
    bounds, thresholds = contract["bounds"], contract[ADVISORY_THRESHOLDS_KEY]
    return topology.read_topology_prescription(
        raw, declared_floor_hz=bounds["fc_floor_hz"], lower_driver_ceiling_hz=thresholds["fc_ceiling_hz"],
        upper_driver_band_low_hz=thresholds["tweeter_band_low_hz"],
        minimum_slope_db_per_octave=bounds["minimum_slope_db_per_octave"],
        beaming_ceiling_hz=bounds["beaming_ceiling_hz"], way_count=way_count,
    )


def _judge_section(name: str, raw: Mapping[str, Any], *, base: BankedCandidate,
                   contracts: Mapping[str, Any], evidence: PrescriptionEvidence,
                   fc_hz: float | None, bass_layer: Mapping[str, Any] | None = None,
                   timing: Mapping[str, Any] | None = None) -> tuple[Any, Mapping[str, Any]]:
    packet = dict(evidence.packet)
    speaker = contracts.get("speaker", {})
    if name == "driver":
        check_section_size(raw, reason=driver.DRIVER_PRESCRIPTION_TOO_LARGE)
        prescription = driver.read_driver_prescription(
            raw, packet_fingerprint=packet.get("packet_fingerprint"),
            passbands_hz=speaker["driver"]["bounds"]["passbands_hz"],
            incumbent_filters=linearization_filters_by_role(base.candidate.linearization),
            speaker_roles=required_driver_roles(base.candidate.source_preset.way_count),
            protection_floors_hz=speaker["driver"]["bounds"]["boost_gain_below_protection_floor"]["floors_hz"],
        )
        fields = driver.driver_prescription_to_candidate_fields(prescription)
        return {**fields, "role_attenuations_db": dict(prescription.pinned_trim_db)}, prescription.to_dict()
    if name == "blend":
        prescription_blend = blend.read_blend_prescription(
            raw, packet_fingerprint=packet.get("packet_fingerprint"),
            band_hz=speaker["blend"][ADVISORY_THRESHOLDS_KEY]["band_hz"], fc_hz=fc_hz,
        )
        return blend.blend_prescription_to_candidate_fields(prescription_blend)["blend_correction"], prescription_blend.to_dict()
    if name == "alignment":
        pin = alignment.read_alignment_prescription(
            raw, fc_hz=fc_hz,
            declared_bounds_us=speaker["alignment"][ADVISORY_THRESHOLDS_KEY]["declared_delay_magnitude_us"],
            way_count=base.candidate.source_preset.way_count, fit=timing,
        )
        return pin, pin.to_dict()
    if name == "topology":
        topology_pin = judge_topology(raw, speaker["topology"], way_count=base.candidate.source_preset.way_count)
        return topology_pin, topology_pin.to_dict()
    if name == "room":
        check_section_size(raw, reason=room.ROOM_PRESCRIPTION_TOO_LARGE)
        room_pin = room.read_room_prescription(
            raw, room_median=_seat_median(evidence, bass_layer, ("bass",) if bass_layer else ())[0],
            room_median_sha256=evidence.room_median_sha256, round_id=evidence.round_id,
            sides=SIDES_BY_LAYOUT[base.candidate.source_preset.channel_map.layout],
        )
        return room.room_prescription_to_candidate_fields(room_pin)["room_correction"], {**room_pin.to_dict(), "measured_basis": room_pin.measured_basis}
    if name == "bass":
        bass_pin = bass.read_bass_prescription(raw, evidence=evidence.sources["bass_evidence"])
        return bass_pin.descriptor, bass_pin.to_dict()
    if name == "rear_calibration":
        document = rear_calibration.read_rear_calibration(raw, sample_rate=DEFAULT_SAMPLE_RATE)
        return document, document
    raise PrescriptionDocumentRefused("prescription_kind_unknown", name, "unknown section kind")


def base_contracts(sources: Mapping[str, Any], base: BankedCandidate,
                   programs: Collection[str] | None = None) -> dict[str, Any]:
    """The contracts a document is judged on: the round's ``sources`` on ``base``'s tune (ADR-0468)."""
    sources = {**sources, "candidate": base.candidate.to_dict()}
    return prescription_contracts(programs=contract_programs(sources) if programs is None else programs, **sources)


def section_contract(contracts: Mapping[str, Any], name: str) -> Mapping[str, Any]:
    """Section ``name``'s contract: a one-section program's is its program's; the speaker's nests each section's."""
    program = contracts[SECTION_PROGRAMS[name]]
    return program.get(name, program)


def _section_payload(name: str, section: Mapping[str, Any], rationale: str,
                     contracts: Mapping[str, Any]) -> Mapping[str, Any]:
    row = _SECTIONS[name]
    header: dict[str, Any] = {"kind": row.kind, "rationale": rationale}
    if "artifact_schema_version" in row.envelope:
        header["artifact_schema_version"] = section_contract(contracts, name)["schema"]["properties"]["artifact_schema_version"]["const"]
    section = {**{key: header[key] for key in row.envelope}, **section}
    if row.kind is not None and section.get("kind") != row.kind:
        raise PrescriptionDocumentRefused("prescription_kind_unknown", name, "section kind does not match its name")
    return section


def _preview_emitted_graph(document: Mapping[str, Any], *, round_dir: Path,
                           base: BankedCandidate, evidence: PrescriptionEvidence,
                           capture_id: str) -> dict[str, Any]:
    composed = judge_prescription_document(document, base=base, evidence=evidence)
    section = blamed_section(document["sections"])
    try:
        return capture_prediction(round_dir, capture_id=capture_id,
                                  candidate=composed, basis_candidate=base.candidate)
    except ForwardModelError as exc:
        raise PrescriptionDocumentRefused(exc.refusal_reason, section, str(exc), evidence=exc.detail) from exc


def _preview_in_room(document: Mapping[str, Any], *, base: BankedCandidate,
                     evidence: PrescriptionEvidence) -> dict[str, Any]:
    """The seat median with the composed bass boost and room set added; each layer is the
    document's, cleared, or the base's, as composition resolves it (ADR-0421)."""
    sections = document["sections"]
    bass_layer: Mapping[str, Any] = {} if "bass" in sections else base.candidate.bass_extension
    if sections.get("bass"):
        try:
            bass_layer = bass.read_bass_prescription(sections["bass"], evidence=evidence.sources["bass_evidence"]).descriptor
        except room.RoomPrescriptionRefused as exc:
            raise PrescriptionDocumentRefused(exc.reason, "bass", exc.detail, evidence=exc.evidence) from exc
    sides = SIDES_BY_LAYOUT[base.candidate.source_preset.channel_map.layout]
    inherited = {} if "room" in sections else base.candidate.room_correction
    section = sections.get("room") or {"sides": inherited.get("sides") or {side: [] for side in sides}}
    contracts = base_contracts(evidence.sources, base)
    median, boost = _seat_median(evidence, bass_layer, _PREVIEW_ROWS["room"])
    preview = room.preview_room_prescription(
        _section_payload("room", section, document["rationale"], contracts), room_median=median,
        room_median_sha256=evidence.room_median_sha256, round_id=evidence.round_id, sides=sides)
    resolution = {name: "base" if name not in sections else "document" if sections[name] else "cleared"
                  for name in sorted(_PREVIEW_ROWS["room"])}
    return {**preview, "resolution": resolution, "bass_boost_db": boost}


_PREVIEW_ROWS = {kind: set(names) for _, kind, names in sorted(row.preview for row in PROGRAM_DOCUMENT_ORDER if row.preview)}


def preview_kind(document: Mapping[str, Any]) -> str:
    sections = set(document["sections"])
    for kind, names in _PREVIEW_ROWS.items():
        if sections & names:
            if sections <= names:
                return kind
            raise PrescriptionDocumentRefused(PRESCRIPTION_MALFORMED, sorted(sections & names)[0],
                                              "preview sections must use one model")
    raise PrescriptionDocumentRefused(PRESCRIPTION_MALFORMED, None, "no preview model for these sections")


def preview_prescription_document(
    document: Mapping[str, Any], *, round_dir: Path | None, base: BankedCandidate,
    evidence: PrescriptionEvidence, capture_id: str | None = None,
    cabinets: Collection[CardioidCabinet] = (),
) -> dict[str, Any]:
    """``cabinets`` are the declared cardioid sides a rear preview compiles its
    stage at, one per side (ADR-0481); without one it refuses."""
    kind = preview_kind(document)
    sections = document["sections"]
    payload: Any = document
    kwargs: dict[str, Any]
    preview_function: Callable[..., dict[str, Any]]
    extra: dict[str, Any] = {}
    try:
        if kind == "rear_calibration":
            if not cabinets:
                raise PrescriptionDocumentRefused(
                    REAR_TOPOLOGY_UNSUPPORTED, kind,
                    "not every side of the declared layout is a cabinet of one front woofer, one rear woofer and one tweeter")
            if round_dir is None:
                raise PrescriptionDocumentRefused(REASON_UNREADABLE, kind, "a rear preview needs --round <pair round>")
            preview_function = preview_rear_section
            inputs = round_inputs(round_dir)
            payload = sections[kind]
            kwargs = {"inputs": inputs, "manifest": read_run_manifest(inputs)}
        else:
            if kind == "emitted_graph" and (round_dir is None or capture_id is None):
                raise PrescriptionDocumentRefused(REASON_UNREADABLE, blamed_section(sections),
                                                  "a speaker preview needs --round <diagnostic round>")
            if kind == "room":
                preview_function = _preview_in_room
                kwargs = {"base": base, "evidence": evidence}
            else:
                preview_function = _preview_emitted_graph
                kwargs = {"round_dir": round_dir, "base": base, "evidence": evidence, "capture_id": capture_id}
        preview = preview_function(payload, **kwargs)
        if kind == "rear_calibration":
            validated = rear_calibration.read_rear_calibration(payload, sample_rate=DEFAULT_SAMPLE_RATE)
            extra["compiled_stage"] = rear_calibration.compile_rear_stages(
                validated, cabinets, channel_count=max(max(cabinet) for cabinet in cabinets) + 1)
            extra["program_charge_db"] = program_charge_db(judge_prescription_document(document, base=base, evidence=evidence))
    except room.RoomPrescriptionRefused as exc:
        raise PrescriptionDocumentRefused(exc.reason, kind, exc.detail, evidence=exc.evidence) from exc
    except rear_calibration.RearCalibrationError as exc:
        raise PrescriptionDocumentRefused(rear_calibration.REAR_CALIBRATION_INVALID, kind, str(exc)) from exc
    except PrescriptionDocumentRefused:
        raise
    except (KeyError, TypeError, ValueError) as exc:
        raise PrescriptionDocumentRefused(REASON_UNREADABLE, kind, str(exc)) from exc
    return {"section": kind, "sections": sorted(sections), "preview": preview, **extra,
            "adopted": False, "banked": False}


def _refused_section(code: str) -> str | None:
    """The section a composition refusal came from, when its code names one."""
    if code == "composition_topology_required":
        return "topology"
    return "rear_calibration" if code.startswith("rear_calibration_") else None


def unnamed_base() -> tuple[BankedCandidate, Mapping[str, Any]]:
    """The base of a document that names none: :func:`tuning_base`, with the applied state it was read from, since
    composing on it needs the same state and this is the one read of it. See ADR-0465."""
    try:
        base, state, _ = tuning_base()
    except MeasurementGraphRefused as exc:
        raise PrescriptionDocumentRefused(exc.code, None, str(exc.detail)) from exc
    return base, state


def saved_document(sections: Mapping[str, Any], rationale: str) -> dict[str, Any]:
    """A prescription document that composes ``sections`` on the tuning base (it names none)."""
    return {"kind": DOCUMENT_KIND, "schema": 1, "sections": dict(sections), "rationale": rationale}


def reset_prescription_document(
    *, keep_timing: bool, trims_db: Mapping[str, float] | None, program: str | None = None,
) -> dict[str, Any]:
    sections: dict[str, Any] = {
        name: None if name == "rear_calibration" else {}
        for name in prescription_sections(program) if not (keep_timing and name == "alignment")
    }
    if "driver" in sections:
        sections["driver"] = {"filters": [], **({"pinned_trim_db": dict(trims_db)} if trims_db else {})}
    return saved_document(sections, "Reset the applied tuning layers.")


def _with_trim_moves(receipt: Mapping[str, Any], base_trims: Mapping[str, float],
                     pins: Mapping[str, float]) -> Mapping[str, Any]:
    """The driver receipt with one advisory per role whose pinned trim differs from the base's at 0.01 dB."""
    rounded = {role: (round(base_trims.get(role, 0.0), 2), round(db, 2)) for role, db in sorted(pins.items())}
    moves = [advise("driver", DRIVER_TRIM_CHANGED, {"role": role, "from_db": was, "to_db": now},
                    round(now - was, 2), 0.0, "dB").to_dict() for role, (was, now) in rounded.items() if now != was]
    return {**receipt, "advisories": [*receipt["advisories"], *moves]} if moves else receipt


def _without_rule_hold(receipt: Mapping[str, Any], pin: Any, *, base: BankedCandidate,
                       saved: Mapping[str, Any] | None, read: Mapping[str, Any]) -> Mapping[str, Any]:
    """The alignment receipt, less the held-back advisory when the pin is the timing the rule resolves with no
    pin (ADR-0464 decision 5)."""
    roles = required_driver_roles(base.candidate.source_preset.way_count)
    rule, pinned = (resolve_alignment(base.candidate, selected, roles=roles, saved=saved, read=read)[0]
                    for selected in ({}, {"alignment": pin}))
    if rule != pinned:
        return receipt
    return {**receipt, "advisories": [advisory for advisory in receipt["advisories"]
                                      if advisory["code"] != alignment.PRESCRIPTION_FIT_HELD_BACK]}


def judge_prescription_document(raw: Any, *, base: BankedCandidate,
                               evidence: PrescriptionEvidence | None = None,
                               base_profile: Mapping[str, Any] | None = None) -> MeasuredCrossoverCandidate:
    document = read_prescription_document(raw)
    evidence = evidence or PrescriptionEvidence()
    contracts = base_contracts(evidence.sources, base)
    selected: dict[str, Any] = {}
    judged: dict[str, Any] = {}
    fc_hz = contracts["speaker"]["alignment"]["bounds"]["fc_hz"] if "speaker" in contracts else None
    try:
        rows, _ = round_alignment({**(evidence.sources.get("manifest") or {}), "round_id": evidence.round_id},
                                 evidence.sources) if evidence.round_id else ([], {})
        read = commissioning_alignment(rows, base.fingerprint)
    except (ValueError, TypeError, KeyError) as exc:
        raise PrescriptionDocumentRefused(COMPOSITION_INVALID, None, str(exc)) from exc
    for name in _JUDGE_ORDER:
        if name not in document["sections"]:
            continue
        section = document["sections"][name]
        if not section and name == "driver" and SECTION_PROGRAMS[name] in contracts:
            section = {"filters": []}  # judged as no filters, so it makes the same tune
        if not section:
            selected[name] = None
            continue
        if SECTION_PROGRAMS[name] not in contracts:
            raise PrescriptionDocumentRefused("prescription_section_unavailable", name, "section unavailable for this topology")
        section = _section_payload(name, section, document["rationale"], contracts)
        try:
            selected[name], judged[name] = _judge_section(
                name, section, base=base, contracts=contracts, evidence=evidence, fc_hz=fc_hz,
                bass_layer=selected.get("bass"), timing=read,
            )
            if name == "topology":
                fc_hz = selected[name].fc_hz
            if name == "driver":
                judged[name] = _with_trim_moves(judged[name], base.candidate.role_attenuations_db,
                                                selected[name]["role_attenuations_db"])
        except (BlendPrescriptionRefused, alignment.AlignmentPrescriptionRefused,
                topology.TopologyPrescriptionRefused) as exc:
            raise PrescriptionDocumentRefused(exc.reason, name, exc.detail, evidence=getattr(exc, "evidence", {})) from exc
        except rear_calibration.RearCalibrationError as exc:
            raise PrescriptionDocumentRefused(rear_calibration.REAR_CALIBRATION_INVALID, name, str(exc)) from exc
        except (ValueError, TypeError, KeyError) as exc:
            raise PrescriptionDocumentRefused(PRESCRIPTION_MALFORMED, name, str(exc)) from exc
    try:
        if evidence.round_id and "base" in document:
            base_profile = evidence.sources.get("applied_profile")
        elif base_profile is None:
            # Not resolved with the base (:func:`unnamed_base` hands its state over).
            base_profile = load_applied_baseline_profile_state()
        if selected.get("alignment"):
            judged["alignment"] = _without_rule_hold(judged["alignment"], selected["alignment"], base=base,
                                                     saved=(base_profile or {}).get("timing"), read=read or {})
        return compose_candidate(
            base, sections=selected, rationale=document["rationale"],
            base_profile=base_profile, trusted_floor_hz=_woofer_floor_hz(evidence.sources.get("manifest") or {}),
            room_prescription_sha256=(blend.prescription_sha256(contract_json(judged["room"]).encode())
                                      if selected.get("room") else ""),
            room_measured_basis=judged.get("room", {}).get("measured_basis"),
            evidence={"packet_fingerprint": evidence.packet.get("packet_fingerprint"),
                      "contracts": contract_digests(contracts), "prescriptions": judged,
                      **({"commissioning": {"alignment": read}} if read is not None else {})},
        )
    except (CandidateBankRefusal, MeasuredCrossoverCandidateError) as exc:
        raise PrescriptionDocumentRefused(exc.code, _refused_section(exc.code), exc.detail,
                                          evidence=getattr(exc, "evidence", None)) from exc
    except (ValueError, TypeError, KeyError) as exc:
        raise PrescriptionDocumentRefused(COMPOSITION_INVALID, None, str(exc)) from exc
