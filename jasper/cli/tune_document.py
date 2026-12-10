# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""``jts-tune schema``, ``check`` and ``save``: what a prescription document may write, its verdict, and the
tune it banks (ADR-0460)."""
from __future__ import annotations

import argparse
import shlex
import json
import math
from collections import Counter
from collections.abc import Callable, Mapping
from functools import partial
from pathlib import Path
from typing import Any

from jasper.active_speaker.answer_schemas import ANSWER_SCHEMAS
from jasper.active_speaker.candidate_bank import (
    BankedCandidate, CandidateBankRefusal, find_banked_candidate, named_candidate_fingerprint, publish_authored_candidate,
)
from jasper.active_speaker.candidate_parts import program_charge_db
from jasper.active_speaker.commissioning_coordinator import programs_for_topology
from jasper.active_speaker.crossover_v2.blend_prescription import BlendPrescriptionRefused, read_prescription_bytes
from jasper.active_speaker.crossover_v2.corner_rank import rank_corners
from jasper.active_speaker.crossover_v2.evidence_packet import (
    CrossoverEvidencePacketError, contract_currency, round_evidence,
)
from jasper.active_speaker.crossover_v2.prescription_contract import (
    ADVISORY_CODES_KEY, ADVISORY_THRESHOLDS_KEY, contract_programs, prescription_contracts,
)
from jasper.active_speaker.crossover_v2.prescription_document import (
    DOCUMENT_KIND, SECTION_KINDS, SECTION_PROGRAMS, PrescriptionDocumentRefused, PrescriptionEvidence, blamed_section,
    judge_prescription_document, parse_vary_axis, preview_kind, preview_prescription_document,
    read_prescription_document, saved_base, section_contract, vary_document,
)
from jasper.active_speaker.crossover_v2.rear_preview import summary_rows
from jasper.active_speaker.crossover_v2.room_prescription import (
    ROOM_MEDIAN_UNAVAILABLE, RoomMedian, RoomPrescriptionRefused, read_room_median,
)
from jasper.active_speaker.crossover_v2.room_views import room_median_sha256
from jasper.active_speaker.crossover_v2.round_inputs import (
    RoundInputs, RoundSetRefused, SetTakes, default_out, named_set_id, prescription_sources, resolve_set, round_inputs,
    subject,
)
from jasper.active_speaker.measured_crossover_candidate import MeasuredCrossoverCandidateError
from jasper.active_speaker.measurement_programs import PRESCRIPTION_SECTIONS
from jasper.active_speaker.output_contract import classify_output_contract, rear_cabinet_channels
from jasper.active_speaker.round_view_artifacts import TAKES_THIS_ROUND, CatalogRow, view_rows
from jasper.active_speaker.tuning_calls import TUNE, tune_call
from jasper.audio_measurement.bundles import BundleError
from jasper.audio_measurement.evidence_reasons import REASON_UNREADABLE, REASON_UNWRITABLE, EvidenceUnavailable
from jasper.audio_routes.output_topology_store import load_output_topology
from jasper.platform.atomic_io import atomic_write_json

from ._refusal import (
    EXIT_REFUSED, EXIT_UNREADABLE, EXIT_WRITE_FAILED, answer, failed, help_from_rows, read_source_bytes,
)
from .round import PROG as ROUND
from .round_views._common import _ROUND_DIR_HELP, add_set_argument, round_ref

VERBS = ("schema", "check", "save")

#: A preview's shape, answered or written to a file (ADR-0344 §4).
_PREVIEW_SCHEMA = ANSWER_SCHEMAS["check --preview"]

#: A document's top level.
DOCUMENT = {
    "kind": DOCUMENT_KIND, "schema": 1, "base": "saved, or a banked tune's fingerprint or a unique start of it",
    "sections": {"<section>": "{...} sets it, null or {} clears it, left out keeps the base's"},
    "rationale": "why, in your words",
}

#: What the judge adds to an authored section, so a document leaves it out.
_ENVELOPE = {section.name: section.envelope for section in PRESCRIPTION_SECTIONS}

#: The keys of a section's contract its short ``schema`` answer keeps, beside its fields and example.
_SHORT_KEYS = ("status", "reason", "filters_are_a_total", "bounds", ADVISORY_THRESHOLDS_KEY, ADVISORY_CODES_KEY)

_LIMITS = (("exclusiveMinimum", ">"), ("minimum", ">="), ("exclusiveMaximum", "<"), ("maximum", "<="), ("multipleOf", "x"))


def evidence_code(exc: Exception) -> str:
    """The code an evidence error carries, else ``evidence_unreadable``."""
    return str(getattr(exc, "code", REASON_UNREADABLE))


def _next(*words: str, why: str) -> dict[str, str]:
    return {"call": tune_call(*words), "why": why}


def _on(args: argparse.Namespace, read: Mapping[str, Any]) -> list[str]:
    """The round and set a next call reads, as this call named them."""
    return [*(("--round", read.get("round_id") or args.round) if args.round else ()), *(("--set", args.set) if args.set else ())]


def _rounded(value: Any) -> Any:
    """``value`` with each float to 4 significant digits; ``--detail`` keeps them whole."""
    if isinstance(value, float):
        return float(f"{value:.4g}")
    if isinstance(value, Mapping):
        return {key: _rounded(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_rounded(item) for item in value]
    return value


def _field(schema: Any) -> Any:
    """One JSON-schema node, short: an object as its fields (an optional one ends in ``?``), a list as
    ``[item]``, ``=value`` for a constant, ``a|b`` for a choice, else its type and limits."""
    if not isinstance(schema, Mapping):
        return schema
    if "const" in schema:
        return f"={schema['const']}"
    if "enum" in schema:
        return "|".join(map(str, schema["enum"]))
    if "oneOf" in schema:
        return {"oneOf": [_field(one) for one in schema["oneOf"]]}
    extra = schema.get("additionalProperties")
    if "properties" in schema or isinstance(extra, Mapping):
        required = set(schema.get("required", ()))
        fields = {name + ("" if name in required else "?"): _field(one) for name, one in schema.get("properties", {}).items()}
        return {**fields, **({"*": _field(extra)} if isinstance(extra, Mapping) else {}),
                **({"allOf": schema["allOf"]} if "allOf" in schema else {})}
    if "items" in schema:
        limits = "".join(f" {op}{schema[key]}" for key, op in (("minItems", ">="), ("maxItems", "<=")) if key in schema)
        return [_field(schema["items"]), *([f"items{limits}"] if limits else [])]
    kind = schema.get("type", "any")
    text = ("|".join(kind) if isinstance(kind, list) else kind) + "".join(
        f" {op}{schema[key]:g}" for key, op in _LIMITS if key in schema)
    if "default" in schema:
        text += f" default {schema['default']}"
    return text + (f": {schema['description']}" if "description" in schema else "")


def _hoisted(tree: Any) -> tuple[Any, dict[str, Any]]:
    """``tree`` with each repeated part written once, under ``#n`` in the second value."""
    def key(value: Any) -> str:
        return json.dumps(value, sort_keys=True)

    seen: Counter[str] = Counter()

    def count(value: Any) -> None:
        if isinstance(value, (dict, list)):
            seen[key(value)] += 1
            for item in value.values() if isinstance(value, dict) else value:
                count(item)

    count(tree)
    parts: dict[str, Any] = {}

    def put(value: Any, around: int = 1, top: bool = False) -> Any:
        if not isinstance(value, (dict, list)):
            return value
        text = key(value)
        # A part repeats only where it appears more often than what holds it.
        if not top and seen[text] > around and len(text) > 40:
            if text not in parts:
                parts[text] = None
                parts[text] = put(value, seen[text], top=True)
            return f"#{list(parts).index(text) + 1}"
        if isinstance(value, dict):
            return {name: put(item, around) for name, item in value.items()}
        return [put(item, around) for item in value]

    return put(tree, top=True), {f"#{index}": part for index, part in enumerate(parts.values(), 1)}


def _example(schema: Mapping[str, Any], bounds: Mapping[str, Any], name: str = "") -> Any:
    """A minimal instance of ``schema``: its required fields, each at its default, its constant, its first
    choice, the middle of its choices or its range (the schema's, else the section's bound of the same name), or empty."""
    if "default" in schema:
        return schema["default"]
    if "const" in schema:
        return schema["const"]
    if "enum" in schema:
        return schema["enum"][len(schema["enum"]) // 2]
    if "oneOf" in schema:
        return _example(schema["oneOf"][0], bounds, name)
    if "properties" in schema:
        return {key: _example(schema["properties"][key], bounds, key) for key in schema.get("required", ())}
    kinds = schema.get("type")
    kinds = kinds if isinstance(kinds, list) else [kinds]
    if "null" in kinds:
        return None
    if "array" in kinds:
        return [_example(schema["items"], bounds, name)] * schema.get("minItems", 0)
    if "number" in kinds or "integer" in kinds:
        lo, hi = schema.get("minimum", schema.get("exclusiveMinimum")), schema.get("maximum", schema.get("exclusiveMaximum"))
        hint = bounds.get(name)
        if lo is None and hi is None and isinstance(hint, list) and len(hint) == 2:
            lo, hi = hint
        value = (lo + hi) / 2 if lo is not None and hi is not None else next((v for v in (lo, hi) if v is not None), 0)
        return int(value) if "integer" in kinds else value
    return {"boolean": False, "string": "", "object": {}}.get(kinds[0])


def _short_section(section: str, contract: Mapping[str, Any]) -> dict[str, Any]:
    """A section's contract, short: what refuses and what only advises, its fields and a minimal example."""
    schema, envelope = contract["schema"], _ENVELOPE[section]
    authored = {**schema, "properties": {key: value for key, value in schema["properties"].items() if key not in envelope},
                "required": [key for key in schema.get("required", ()) if key not in envelope]}
    fields, parts = _hoisted(_field(authored))
    bounds = contract.get("bounds") or {}
    kept = {key: contract[key] for key in _SHORT_KEYS if key in contract and contract[key] not in bounds.values()}
    return _rounded({**kept, "fields": fields,
                     **({"parts": parts} if parts else {}), "example": _example(authored, bounds)})


def _section_line(contract: Mapping[str, Any]) -> str:
    status = str(contract.get("status", "available"))
    return status + (f" ({contract['reason']})" if contract.get("reason") else "")


def _cmd_schema(args: argparse.Namespace) -> int:
    inputs = round_inputs(Path(args.round)) if args.round else None
    sources = prescription_sources(inputs, set_id=args.set)
    programs = contract_programs(sources) if inputs is not None else programs_for_topology(load_output_topology())
    read = subject(inputs, resolve_set(inputs, args.set) if inputs is not None and args.set else None)
    on, section = _on(args, read), args.section
    offered = [name for name in SECTION_KINDS if SECTION_PROGRAMS[name] in programs]
    if section is not None and section not in offered:
        return failed(EXIT_REFUSED, "prescription_section_unavailable",
                      {"section": section, "sections": offered, "next": [_next("schema", *on, why="the sections offered here")]})
    # A named section is built alone, so a section it never reads cannot refuse it.
    contracts = prescription_contracts(programs=(SECTION_PROGRAMS[section],) if section else programs, **sources)
    check = _next("check", "<document.json>", *on, why="check a document you wrote")
    fields: dict[str, Any]
    if section is None:
        lines = {name: _section_line(section_contract(contracts, name)) for name in offered}
        first = next((name for name, line in lines.items() if line == "available"), next(iter(lines), None))
        fields = {"document": DOCUMENT, "sections": lines, **({"contracts": contracts} if args.detail else {}),
                  "next": [*([_next("schema", first, *on, why="one section's fields, bounds and an example")] if first else []), check]}
    else:
        contract = section_contract(contracts, section)
        fields = {"section": section, **({"contract": contract} if args.detail else _short_section(section, contract)),
                  "next": [check]}
    return answer("schema", schema=ANSWER_SCHEMAS["schema"], subject=read,
                  parameters={"section": section, "detail": args.detail}, line="", **fields)


def _reads_median(args: argparse.Namespace, document: Mapping[str, Any]) -> bool:
    """Whether a document reads the round's seat median: a room section, or the in-room preview (ADR-0421)."""
    return bool(document["sections"].get("room")) or (bool(getattr(args, "preview", False))
                                                       and preview_kind(document) == "room")


def _document_set(args: argparse.Namespace, document: Mapping[str, Any], inputs: RoundInputs | None) -> SetTakes | None:
    """The set a document reads: the one ``--set`` names, else its seat median's only set."""
    if inputs is None or not (args.set or _reads_median(args, document)):
        return None
    return resolve_set(inputs, args.set)


def _document_evidence(
    args: argparse.Namespace, document: Mapping[str, Any], inputs: RoundInputs | None,
) -> PrescriptionEvidence:
    sections = document["sections"]
    sources = prescription_sources(inputs, set_id=args.set)
    packet = round_evidence(inputs) if inputs is not None and (sections.get("driver") or sections.get("blend")) else {}
    try:
        sha = room_median(sources.get("room_median", {}))[1] if _reads_median(args, document) else ""
    except RoomPrescriptionRefused as exc:
        raise PrescriptionDocumentRefused(exc.reason, "room", exc.detail, evidence=exc.evidence) from exc
    return PrescriptionEvidence(sources, packet, sha, Path(args.round).name if args.round else "")


def room_median(source: Path | Mapping[str, Any]) -> tuple[RoomMedian, str]:
    """Bind the canonical median independently of the document's incumbent."""
    try:
        document = json.loads(read_source_bytes(str(source))) if isinstance(source, Path) else source
        median = document.get("median", document) if isinstance(document, Mapping) else document
        return read_room_median(median), room_median_sha256(median)
    except RoomPrescriptionRefused:
        raise
    except (OSError, ValueError, RecursionError) as exc:
        raise RoomPrescriptionRefused(ROOM_MEDIAN_UNAVAILABLE, str(exc)) from exc


def _document_base(document: Mapping[str, Any], root: Path | None) -> tuple[BankedCandidate, Mapping[str, Any] | None]:
    if document["base"] == "saved":
        return saved_base()
    return find_banked_candidate(named_candidate_fingerprint(document["base"], root=root), root=root), None


def _preview_document(
    args: argparse.Namespace, document: Mapping[str, Any], inputs: RoundInputs | None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """The preview, and the :func:`subject` of the round, set and take it read."""
    kind = preview_kind(document)
    selected, capture_id, cabinet = None, None, None
    try:
        base, _ = _document_base(document, Path(args.root) if args.root else None)
        if kind == "rear_calibration":
            cabinet = rear_cabinet_channels(classify_output_contract(load_output_topology()))
        else:
            selected = _document_set(args, document, inputs)
        evidence = _document_evidence(args, document, inputs)
        if kind == "emitted_graph" and inputs is not None:
            selected = selected or resolve_set(inputs, args.set, take=args.take)
            capture_id = selected.with_records(inputs.session_dir, every_take=args.take is not None).take_id(args.take)
        result = preview_prescription_document(document, round_dir=Path(args.round) if args.round else None,
                                               base=base, evidence=evidence, capture_id=capture_id, cabinet=cabinet)
    except (RoundSetRefused, EvidenceUnavailable) as exc:
        raise PrescriptionDocumentRefused(exc.reason, blamed_section(document["sections"]), str(exc), evidence=exc.detail) from exc
    return result, subject(inputs, selected, take_ids=None if capture_id is None else [capture_id])


def _preview_parameters(result: Mapping[str, Any]) -> dict[str, Any]:
    """The gate and band the preview's engine recorded; null where its kind records none (ADR-0344 §3)."""
    summary = result["preview"].get("summary") or {}
    if result["section"] == "emitted_graph":
        return {"window_ms": summary["window"]["window_ms"], "band_hz": summary["reconstruction"]["compared_band_hz"]}
    return {"window_ms": None, "band_hz": summary.get("band_hz")}


def _preview_summary(result: Mapping[str, Any]) -> dict[str, Any]:
    """A preview's few numbers; its curves stay in its file."""
    if result["section"] == "rear_calibration":
        return {"program_charge_db": result["program_charge_db"], **summary_rows(result["preview"])}
    return {"summary": result["preview"].get("summary")}


def _cmd_vary(args: argparse.Namespace, document: Mapping[str, Any], inputs: RoundInputs | None) -> int:
    kind = preview_kind(document)
    axes = [parse_vary_axis(text) for text in args.vary]
    # A grid that moves the corner ranks its forecasts into a shortlist (ADR-0401).
    corners = any(path.split(".")[0] == "topology" for paths, _ in axes for path in paths)
    directory = Path(args.out_dir)
    rows: list[dict[str, Any]] = []
    forecasts: list[tuple[dict[str, Any], float, Mapping[str, Any]]] = []
    read = subject(inputs)
    for index, (values, variant) in enumerate(vary_document(document, axes), 1):
        try:
            result, read = _preview_document(args, variant, inputs)
        except PrescriptionDocumentRefused as exc:
            rows.append({"out": None, "values": values, "reason": exc.code, "error": exc.error})
            continue
        path = directory / f"variant-{index:02d}.json"
        try:
            directory.mkdir(parents=True, exist_ok=True)
            atomic_write_json(path, variant)
            atomic_write_json(path.with_suffix(".preview.json"), {**result, "schema": _PREVIEW_SCHEMA})
        except OSError as exc:
            return failed(EXIT_WRITE_FAILED, REASON_UNWRITABLE, str(exc))
        row = {"out": str(path), "values": values, **_preview_summary(result)}
        rows.append(row)
        if corners:
            forecasts.append((row, float(variant["sections"]["topology"]["fc_hz"]), result["preview"]["prediction"]))
    band = None
    if forecasts:
        band, figures = rank_corners([(fc_hz, prediction) for _, fc_hz, prediction in forecasts])
        for (row, _, _), figure in zip(forecasts, figures):
            row.update(figure)
        rows.sort(key=lambda row: row.get("rank", math.inf))
    return answer("check", schema=ANSWER_SCHEMAS["check --preview --vary"], subject=read, line="",
                  parameters={"axes": [{"paths": paths, "values": values} for paths, values in axes], "rank_band_hz": band},
                  section=kind, variants=rows, adopted=False, banked=False,
                  next=[_next("check", "<variant.json>", *_on(args, read), why="check the variant you pick")])


def _cmd_preview(args: argparse.Namespace, document: Mapping[str, Any], inputs: RoundInputs | None) -> int:
    """The whole preview to a file; the answer names it and keeps the preview's few numbers."""
    result, read = _preview_document(args, document, inputs)
    out = (Path(args.out) if args.out else default_out(inputs, Path(args.round), "preview.json", read.get("set_id"))
           if inputs is not None else Path.cwd() / "preview.json")
    try:
        atomic_write_json(out, {**result, "schema": _PREVIEW_SCHEMA})
    except OSError as exc:
        return failed(EXIT_WRITE_FAILED, REASON_UNWRITABLE, str(exc))
    return answer("check", schema=_PREVIEW_SCHEMA, subject=read, parameters=_preview_parameters(result), out=out, line="",
                  section=result["section"], sections=result["sections"], **_preview_summary(result),
                  adopted=False, banked=False, next=[_next("check", args.document, *_on(args, read), why="its verdict")])


#: Refusals of which set or take the call read: the fix is naming one, not the document.
_SELECTION_CODES = ("round_set", "round_take", "set_required")


def _document_failure(args: argparse.Namespace, refusal: PrescriptionDocumentRefused, exit_code: int | None = None) -> int:
    if exit_code is None:
        exit_code = {REASON_UNREADABLE: EXIT_UNREADABLE, REASON_UNWRITABLE: EXIT_WRITE_FAILED}.get(refusal.code, EXIT_REFUSED)
    if args.round and refusal.code.startswith(_SELECTION_CODES):
        pick = {"call": shlex.join([ROUND, "show", args.round]), "why": "the round's sets and takes, to name one"}
    else:
        words = ("schema", refusal.section) if refusal.section in SECTION_KINDS else ("schema",)
        pick = _next(*words, *_on(args, {}), why="what the section may write")
    return failed(exit_code, refusal.code, {**refusal.failure_detail(), "next": [pick]}, code=refusal.code)


def _cmd_document(args: argparse.Namespace) -> int:
    document: Mapping[str, Any] = {"sections": {}}
    try:
        try:
            raw = read_prescription_bytes(read_source_bytes(args.document))
        except BlendPrescriptionRefused as exc:
            raise PrescriptionDocumentRefused(exc.reason, None, exc.detail, evidence=exc.evidence) from exc
        document = read_prescription_document(raw)
        root = Path(args.root) if args.root else None
        inputs = round_inputs(Path(args.round)) if args.round else None
        if args.verb == "check" and args.preview:
            return _cmd_vary(args, document, inputs) if args.vary else _cmd_preview(args, document, inputs)
        base, base_profile = _document_base(document, root)
        selected = _document_set(args, document, inputs)
        evidence = _document_evidence(args, document, inputs)
        candidate = judge_prescription_document(document, base=base, evidence=evidence, base_profile=base_profile)
        read = subject(inputs, selected)
        fields: dict[str, Any] = {"candidate_fingerprint": candidate.fingerprint, "program_charge_db": program_charge_db(candidate)}
        currency = contract_currency(inputs) if inputs is not None else None
        if args.detail:
            fields.update(resolution=candidate.analysis["resolution"], measurement_status="unmeasured", adopted=False,
                          packet_contracts=currency)
        if args.verb == "check":
            receipts = candidate.analysis["evidence"]["prescriptions"]
            fields["sections"] = receipts if args.detail else {
                name: {"status": "accepted", "advisories": receipt.get("advisories", [])} for name, receipt in receipts.items()}
            fields.update(resolution=candidate.analysis["resolution"], contract_current=(currency or {}).get("contract_current"),
                          next=[_next("save", args.document, *_on(args, read), why="bank this tune")])
        else:
            try:
                fields["out"] = publish_authored_candidate(candidate, root=root).path
            except (OSError, BundleError) as exc:
                raise PrescriptionDocumentRefused(REASON_UNWRITABLE, None, str(exc)) from exc
            fields["next"] = [{"call": f"{ROUND} trial {candidate.fingerprint}", "why": "measure it in a round"},
                              {"call": f"{ROUND} apply {candidate.fingerprint}", "why": "apply it without a trial"}]
    except PrescriptionDocumentRefused as exc:
        return _document_failure(args, exc)
    except RoundSetRefused as exc:
        return _document_failure(args, PrescriptionDocumentRefused(exc.reason, blamed_section(document["sections"]), str(exc), evidence=exc.detail))
    except (CandidateBankRefusal, MeasuredCrossoverCandidateError) as exc:
        return _document_failure(args, PrescriptionDocumentRefused(exc.code, None, exc.detail))
    except (CrossoverEvidencePacketError, OSError, ValueError) as exc:
        return _document_failure(args, PrescriptionDocumentRefused(evidence_code(exc), None, str(exc)), EXIT_UNREADABLE)
    return answer(args.verb, schema=ANSWER_SCHEMAS[args.verb], subject=read,
                  parameters={"detail": args.detail}, line="", **fields)


#: The modes no catalog row covers: check and save answer no analysis question (ADR-0393).
_DOCUMENT_ARGV = ("<document.json>", "--round", TAKES_THIS_ROUND, "--set", "<set-id>")
_UNCATALOGUED = {
    "check": {f"{TUNE} check": CatalogRow(
        argv=_DOCUMENT_ARGV, question="Does a prescription document pass every gate, and what tune would it make?",
        avoid="the predicted response; check --preview predicts it")},
    "save": {f"{TUNE} save": CatalogRow(
        argv=_DOCUMENT_ARGV, question="Which tune does a checked document make, banked under its fingerprint?",
        avoid="checking a document, which check does without banking, or applying one")},
}
_DOCUMENT_NOTE = ("A document that is not valid JSON, or does not fit the document schema, exits 1 as a refusal. "
                  "Code 2 means the document file or the round cannot be read.")


def add_parsers(sub: argparse._SubParsersAction, *, resolve_rounds: bool = True) -> None:
    """The ``schema``, ``check`` and ``save`` verbs."""
    round_type: Callable[[str], Any] = partial(round_ref, str) if resolve_rounds else str
    schema = sub.add_parser("schema", help="what a prescription document may write; with a section, its fields and bounds")
    schema.add_argument("section", nargs="?", choices=tuple(SECTION_KINDS), help="one section; omitted lists the sections")
    schema.set_defaults(func=_cmd_schema)
    document_help = (f'a file, or - for stdin: {json.dumps(DOCUMENT)}; sections: {", ".join(SECTION_KINDS)}')
    for verb, help_text in (("check", "judge every section of a document; --preview predicts it"),
                            ("save", "judge, prove and bank one tune")):
        command = sub.add_parser(verb, help=help_text)
        command.add_argument("document", metavar="DOC", help=document_help)
        add_set_argument(command, take=verb == "check")
        if verb == "check":
            command.add_argument("--preview", action="store_true", help="predict driver, blend or topology with --round <branch diagnostic round>, bass and room with --round <room round>, or rear_calibration with --round <pair round>, compiling its stage at the declared cabinet's outputs; banks nothing")
            command.add_argument("--vary", action="append", metavar="AXIS", help="PATH[,PATH...]=VALUE[,VALUE...] axis; repeat for a Cartesian grid")
            command.add_argument("--out-dir", metavar="DIR", help="write grid documents and full previews")
            command.add_argument("--out", metavar="FILE", help="write the full preview here (default: beside the round); "
                                 "jts-tune view compare --a-preview reads it")
        command.add_argument("--root", help="tune bank root")
        command.set_defaults(func=_cmd_document)
    for verb in VERBS:
        command = sub.choices[verb]
        command.add_argument("--round", metavar="DIR", type=round_type, help=f"the round to read: {_ROUND_DIR_HELP}")
        if verb == "schema":
            add_set_argument(command)
        command.add_argument("--detail", action="store_true", help="the full answer")
        command.set_defaults(command=verb)
        help_from_rows(command, {**_UNCATALOGUED.get(verb, {}), **view_rows(verb, TUNE)}, note="" if verb == "schema" else _DOCUMENT_NOTE)


def usage_error(args: argparse.Namespace) -> str | None:
    """Why a parsed document call cannot run, else ``None``."""
    if args.verb == "check" and args.vary and (not args.preview or not args.out_dir):
        return "--vary requires --preview and --out-dir"
    if args.verb == "check" and args.out and (not args.preview or args.vary):
        return "--out requires --preview without --vary"
    return None


def run(args: argparse.Namespace) -> int:
    """One parsed document call; a typed set id is expanded to its full id here, once."""
    try:
        if args.round and args.set:
            args.set = named_set_id(round_inputs(Path(args.round)), args.set)
        return int(args.func(args))
    except RoundSetRefused as exc:
        pick = {"call": shlex.join([ROUND, "show", args.round]), "why": "the round's sets, to name one"}
        return failed(EXIT_REFUSED, exc.reason, {**exc.detail, "next": [pick]}, code=exc.reason)
    except (CrossoverEvidencePacketError, OSError, ValueError) as exc:
        return failed(EXIT_UNREADABLE, evidence_code(exc), str(exc))

