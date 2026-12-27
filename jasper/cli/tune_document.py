# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""``jts-tune schema``, ``check`` and ``save``: what a prescription document may write, its verdict, and the
tune it banks (ADR-0460)."""
from __future__ import annotations

import argparse
import json
import math
from collections import Counter
from collections.abc import Callable, Collection, Mapping
from functools import partial
from pathlib import Path
from typing import Any

import numpy as np

from jasper.active_speaker.answer_schemas import ANSWER_SCHEMAS
from jasper.active_speaker.bass.fit import bass_enclosures
from jasper.active_speaker.tune.bank import BankedCandidate, CandidateBankRefusal, publish_authored_candidate
from jasper.active_speaker.tune.base import named_base, program_charge_db
from jasper.active_speaker.plan.programs import PURPOSE_ROOM, PURPOSE_SPEAKER, first_plan, programs_for_topology
from jasper.active_speaker.tune.section_rules import BlendPrescriptionRefused
from jasper.active_speaker.crossover.blend_prescription import read_prescription_bytes
from jasper.active_speaker.crossover.corner_rank import rank_corners
from jasper.active_speaker.takes.round_inputs import CrossoverEvidencePacketError
from jasper.active_speaker.rounds.evidence.document import contract_currency, round_evidence
from jasper.active_speaker.rounds.prescription.contract_short import section_line, short_section
from jasper.active_speaker.rounds.prescription.contract import contract_programs
from jasper.active_speaker.refusals import NEXT_CALLS
from jasper.active_speaker.rounds.prescription.judge import (
    DOCUMENT_KIND, SECTION_KINDS, SECTION_PROGRAMS, PrescriptionDocumentRefused,
    PrescriptionEvidence, base_contracts, blamed_section, judge_prescription_document,
    parse_vary_axis, preview_kind, preview_prescription_document, read_prescription_document,
    section_contract, unnamed_base, vary_document,
)
from jasper.active_speaker.rear.preview import summary_rows
from jasper.active_speaker.room.prescription import ROOM_MEDIAN_UNAVAILABLE, RoomPrescriptionRefused, read_room_median
from jasper.active_speaker.room.analysis import RoomMedian
from jasper.active_speaker.room.views import room_median_sha256
from jasper.active_speaker.takes.captures import (
    REFUSE_NO_CAPTURES, REFUSE_ROLE_NOT_RECORDED, discover_captures,
)
from jasper.active_speaker.takes.round_inputs import (
    RoundInputs,
    SetTakes,
    default_out,
    named_set_id,
    prescription_sources,
    resolve_set,
    round_inputs,
    subject,
)
from jasper.active_speaker.takes.manifest import RoundSetRefused
from jasper.active_speaker.tune.candidate import MeasuredCrossoverCandidateError
from jasper.active_speaker.graph.output_contract import topology_rear_cabinets
from jasper.active_speaker.declaration.preset import SIDES_BY_LAYOUT
from jasper.active_speaker.rounds.facts import sealed_advisories
from jasper.active_speaker.rounds.status import apply_call, current_round
from jasper.active_speaker.diagnosis.view_catalog import TAKES_THIS_ROUND, CatalogRow, view_rows
from jasper.active_speaker.drivers.prescription import PASSBAND_UNAVAILABLE
from jasper.active_speaker.drivers.round_fit import few_position_boosts
from jasper.active_speaker.tuning_calls import TUNE, program_call, tune_call
from jasper.audio_measurement.bundles import BundleError
from jasper.audio_measurement.evidence_reasons import (
    REASON_UNREADABLE, REASON_UNWRITABLE, SET_REQUIRED, EvidenceUnavailable, evidence_code, is_available,
)
from jasper.output.topology_store import load_output_topology
from jasper.platform.atomic_io import atomic_write_json

from ._refusal import (
    _ROUND_DIR_HELP, EXIT_REFUSED, EXIT_UNREADABLE, EXIT_WRITE_FAILED, NextCall, answer, failed, help_from_rows,
    read_source_bytes, round_ref,
)
from .round_views._common import add_set_argument

VERBS = ("schema", "check", "save")

#: A preview's shape, answered or written to a file (ADR-0344 §4).
_PREVIEW_SCHEMA = ANSWER_SCHEMAS["check --preview"]

#: A document's top level.
DOCUMENT = {
    "kind": DOCUMENT_KIND, "schema": 1, "base": "optional: a tune's fingerprint or a unique start of it; left out, the applied tune, else the declared tune",
    "sections": {"<section>": "{...} sets it, null or {} clears it (driver: its filters; the trims stay), left out keeps the base's"},
    "rationale": "why, in your words",
}

def _next(*words: str, why: str) -> dict[str, str]:
    """A ``jts-tune`` call as the speaker runs it, and why to make it."""
    return {"call": tune_call(*words, installed=True), "why": why}


def _on(args: argparse.Namespace, read: Mapping[str, Any]) -> list[str]:
    """The round, by its id, and the set, as this call named them."""
    named = read.get("round_id") or getattr(args, "round_id", None) or args.round
    return [*(("--round", named) if args.round else ()), *(("--set", args.set) if args.set else ())]


def _show_round(args: argparse.Namespace) -> NextCall:
    return (TUNE, "facts", "--round", _on(args, {})[1]), "lists the round's sets and takes, to name one"


#: Refusals of which set or take the call read: the fix is naming one, not the document.
_SELECTION_CODES = ("round_set", "round_take", SET_REQUIRED)
#: Refusals of evidence that a round holds, and that round's program: with no round named, neither the document nor the
#: speaker's setup is at fault.
_ROUND_HOLDS = {PASSBAND_UNAVAILABLE: PURPOSE_SPEAKER, ROOM_MEDIAN_UNAVAILABLE: PURPOSE_ROOM}
#: A forecast reads one take of each driver and the sum on one clock, played through the base: a round with no
#: such take is answered by the one speaker run that takes it.
_NO_BRANCH_TAKE = (REFUSE_NO_CAPTURES, REFUSE_ROLE_NOT_RECORDED)
_BRANCH_RUN = "branches/express"


def _resolving(args: argparse.Namespace, reason: str) -> NextCall:
    """The call that resolves an unavailable section's ``reason``."""
    if args.round and reason.startswith(_SELECTION_CODES):
        return _show_round(args)
    return NEXT_CALLS.get(reason, ((TUNE, "status"), "shows where tuning stands and what to do next"))


def _round_required(args: argparse.Namespace, program: str) -> int:
    """The refusal of a call that reads a ``program`` round and names none: the same call on the current one, else the
    run that takes one."""
    if program not in programs_for_topology(load_output_topology()):
        return failed(EXIT_REFUSED, "prescription_section_unavailable", f"this speaker offers no {program} program",
                      next_call=((TUNE, "schema"), "the sections offered here"))
    round_id = current_round(program)
    return failed(EXIT_REFUSED, "round_required", f"this call reads a {program} round; name one", code="round_required",
                  next_call=((TUNE, *args.words, "--round", round_id), f"the same call on the current {program} round")
                  if round_id else ((TUNE, "plan", "--program", first_plan(program).preset), f"no {program} round is current: plans one"))


def _spelled(call: NextCall) -> dict[str, str]:
    words, why = call
    return {"call": program_call(*words, installed=True), "why": why}


def _cmd_schema(args: argparse.Namespace) -> int:
    inputs = round_inputs(Path(args.round)) if args.round else None
    sources = prescription_sources(inputs, set_id=args.set)
    programs = contract_programs(sources) if inputs is not None else programs_for_topology(load_output_topology())
    read = subject(inputs, resolve_set(inputs, args.set) if inputs is not None and args.set else None)
    on, section = _on(args, read), args.section
    offered = [name for name in SECTION_KINDS if SECTION_PROGRAMS[name] in programs]
    if section is not None and section not in offered:
        return failed(EXIT_REFUSED, "prescription_section_unavailable", f"this speaker offers no {section} section",
                      evidence={"sections": offered}, next_call=((TUNE, "schema", *on), "the sections offered here"))
    try:
        base = _args_base(args)
    except PrescriptionDocumentRefused as exc:
        return _document_failure(args, exc)
    except CandidateBankRefusal as exc:
        return _document_failure(args, PrescriptionDocumentRefused(exc.code, None, exc.detail))
    # A named section is built alone, so a section it never reads cannot refuse it.
    contracts = base_contracts(sources, base, (SECTION_PROGRAMS[section],) if section else programs)
    check = _next("check", "<document.json>", *on, why="check a document you wrote")
    fields: dict[str, Any]
    if section is None:
        lines = {name: section_line(section_contract(contracts, name)) for name in offered}
        first = next((name for name in offered if is_available(section_contract(contracts, name))), None)
        fields = {"document": DOCUMENT, "sections": lines, **({"contracts": contracts} if args.detail else {}),
                  "next": [_next("schema", first, *on, why="one section's fields, bounds and an example"), check] if first
                  else [_spelled(((TUNE, "status"), "no section is available here: where tuning stands"))]}
    else:
        contract = section_contract(contracts, section)
        usable = is_available(contract)
        fields = {"section": section, **({"contract": contract} if args.detail else short_section(section, contract)),
                  "next": [check] if usable else [_spelled(_resolving(args, str(contract.get("reason", ""))))]}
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
        sha = _bound_room_median(sources.get("room_median", {}))[1] if _reads_median(args, document) else ""
    except RoomPrescriptionRefused as exc:
        raise PrescriptionDocumentRefused(exc.reason, "room", exc.detail, evidence=exc.evidence) from exc
    return PrescriptionEvidence(sources, packet, sha, Path(args.round).name if args.round else "")


def _bound_room_median(source: Path | Mapping[str, Any]) -> tuple[RoomMedian, str]:
    """The round's seat median and its digest, bound independently of the document's incumbent."""
    try:
        document = json.loads(read_source_bytes(str(source))) if isinstance(source, Path) else source
        median = document.get("median", document) if isinstance(document, Mapping) else document
        return read_room_median(median), room_median_sha256(median)
    except RoomPrescriptionRefused:
        raise
    except (OSError, ValueError, RecursionError) as exc:
        raise RoomPrescriptionRefused(ROOM_MEDIAN_UNAVAILABLE, str(exc)) from exc


_BASE_HELP = ("a tune's fingerprint or a unique start of it; omitted, the document names no base: the applied tune, "
              "else the declared tune")


def _document_base(document: Mapping[str, Any], root: Path | None) -> tuple[BankedCandidate, Mapping[str, Any] | None]:
    if "base" not in document:
        return unnamed_base()
    return named_base(document["base"], root=root), None


def _args_base(args: argparse.Namespace) -> BankedCandidate:
    """The base ``--base`` names in ``--root``'s bank, else the unnamed one."""
    return _document_base({"base": args.base} if args.base else {}, Path(args.root) if args.root else None)[0]


def _preview_document(
    args: argparse.Namespace, document: Mapping[str, Any], inputs: RoundInputs | None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """The preview, and the :func:`subject` of the round, set and take it read."""
    kind = preview_kind(document)
    selected, capture_id, cabinets = None, None, {}
    try:
        base, _ = _document_base(document, Path(args.root) if args.root else None)
        if kind == "rear_calibration":
            cabinets = topology_rear_cabinets(load_output_topology())
        else:
            selected = _document_set(args, document, inputs)
        evidence = _document_evidence(args, document, inputs)
        if kind == "emitted_graph" and inputs is not None:
            # A round with no summed take cannot forecast: that reason comes before which set or take it read.
            discover_captures(Path(args.round), select=lambda _: False)
            selected = selected or resolve_set(inputs, args.set, take=args.take)
            capture_id = selected.with_records(inputs.session_dir, every_take=args.take is not None).take_id(args.take)
        result = preview_prescription_document(document, round_dir=Path(args.round) if args.round else None,
                                               base=base, evidence=evidence, capture_id=capture_id, cabinets=cabinets.values())
    except (RoundSetRefused, EvidenceUnavailable) as exc:
        detail = {**exc.detail, "base": base.fingerprint} if exc.reason in _NO_BRANCH_TAKE else exc.detail
        raise PrescriptionDocumentRefused(exc.reason, blamed_section(document["sections"]), str(exc), evidence=detail) from exc
    return result, subject(inputs, selected, take_ids=None if capture_id is None else [capture_id])


def _preview_parameters(result: Mapping[str, Any]) -> dict[str, Any]:
    """The gate and band the preview's engine recorded; null where its kind records none (ADR-0344 §3)."""
    summary = result["preview"].get("summary") or {}
    if result["section"] == "emitted_graph":
        return {"window_ms": summary["window"]["window_ms"], "band_hz": summary["reconstruction"]["compared_band_hz"]}
    return {"window_ms": None, "band_hz": summary.get("band_hz")}


def _extremes(preview: Mapping[str, Any], sections: Collection[str]) -> dict[str, Any]:
    """Per side, in the summary's band: the largest residual (the median is already level-normalised), and the
    largest change the document makes (the composed room filters, plus the bass boost when it writes bass, on the
    composed curve's grid), each as ``{db, hz}``; an in-room preview only."""
    residual, band = preview.get("residual"), (preview.get("summary") or {}).get("band_hz")
    if not residual or not band:
        return {}
    boost = preview.get("bass_boost_db") if "bass" in sections else None

    def peak(freqs: list[float], values: list[float]) -> dict[str, float] | None:
        inside = [(value, hz) for hz, value in zip(freqs, values) if band[0] <= hz <= band[1]]
        db, hz = max(inside, key=lambda row: abs(row[0]), default=(None, None))
        return None if db is None or hz is None else {"db": round(db, 2), "hz": round(hz, 1)}

    def change(composed: list[float]) -> dict[str, float] | None:
        if boost is None:
            return peak(preview["freqs_hz"], composed)
        grid = preview["freqs_hz"]
        return peak(grid, (np.asarray(composed) + np.interp(np.log(grid), np.log(residual["freqs_hz"]), boost)).tolist())

    return {side: {"largest_residual": peak(residual["freqs_hz"], curve),
                   "largest_change": change(preview["sides"][side]["composed_db"])}
            for side, curve in residual["sides"].items()}


def _preview_summary(result: Mapping[str, Any]) -> dict[str, Any]:
    """A preview's few numbers; its curves stay in its file."""
    if result["section"] == "rear_calibration":
        return {"program_charge_db": result["program_charge_db"], **summary_rows(result["preview"])}
    summary = result["preview"].get("summary")
    return {"summary": summary, **({"extremes": extremes} if (extremes := _extremes(result["preview"], result["sections"])) else {})}


def _model(kind: str, sections: Collection[str]) -> dict[str, Any]:
    """The preview's model and the document's sections. The in-room model's name "room" reads as a section beside
    the document's own, so it is left out of the answer; its file keeps it."""
    return {"sections": sorted(sections), **({"section": kind} if kind != "room" else {})}


def _cmd_vary(args: argparse.Namespace, document: Mapping[str, Any], inputs: RoundInputs | None) -> int:
    kind = preview_kind(document)
    axes = [parse_vary_axis(text) for text in args.vary]
    # A grid that moves the corner ranks its forecasts into a shortlist (ADR-0401).
    corners = any(path.split(".")[0] == "topology" for paths, _ in axes for path in paths)
    directory = Path(args.out_dir)
    rows: list[dict[str, Any]] = []
    refused: list[PrescriptionDocumentRefused] = []
    forecasts: list[tuple[dict[str, Any], float, Mapping[str, Any]]] = []
    read = subject(inputs)
    for index, (values, variant) in enumerate(vary_document(document, axes), 1):
        try:
            result, read = _preview_document(args, variant, inputs)
        except PrescriptionDocumentRefused as exc:
            rows.append({"out": None, "values": values, "reason": exc.code, "error": exc.error})
            refused.append(exc)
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
    if refused and len(refused) == len(rows):
        # Every variant failed: the grid is refused once, a refusal of the round (another call answers it) before
        # the most common refusal of a variant's values.
        codes = Counter(exc.code for exc in refused)
        lead = max(codes, key=lambda code: (code in NEXT_CALLS or code in _NO_BRANCH_TAKE, codes[code]))
        first = next(exc for exc in refused if exc.code == lead)
        return _document_failure(args, first, evidence={"variants": len(rows), "failed": dict(codes)},
                                 base_id=document.get("base"))
    band = None
    if forecasts:
        band, figures = rank_corners([(fc_hz, prediction) for _, fc_hz, prediction in forecasts])
        for (row, _, _), figure in zip(forecasts, figures):
            row.update(figure)
        rows.sort(key=lambda row: row.get("rank", math.inf))
    return answer("check", schema=ANSWER_SCHEMAS["check --preview --vary"], subject=read, line="",
                  parameters={"axes": [{"paths": paths, "values": values} for paths, values in axes], "rank_band_hz": band},
                  **_model(kind, document["sections"]), variants=rows, adopted=False, banked=False,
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
    if result["section"] == "room":
        # The same preview of the base: its room filters, its bass (left out = the base's, ADR-0421). The answer
        # carries it; the file stays the preview of the document.
        base, _ = _document_base(document, Path(args.root) if args.root else None)
        sides = base.candidate.room_correction.get("sides") or {
            side: [] for side in SIDES_BY_LAYOUT[base.candidate.source_preset.channel_map.layout]}
        before, _ = _preview_document(args, {**document, "sections": {"room": {"sides": sides}}}, inputs)
        for side, row in result["preview"]["summary"]["sides"].items():
            row["residual_rms_db_before"] = before["preview"]["summary"]["sides"][side]["residual_rms_db"]
    flat = {"residual_from_flat_at_db": round(level, 2)} if (level := (result["preview"].get("residual") or {}).get(
        "level_reference_db")) is not None else {}
    return answer("check", schema=_PREVIEW_SCHEMA, subject=read, parameters=_preview_parameters(result), out=out, line="",
                  **_model(result["section"], result["sections"]), **flat, **_preview_summary(result),
                  adopted=False, banked=False, next=[_next("check", args.document, *_on(args, read), why="its verdict")])


def _document_failure(args: argparse.Namespace, refusal: PrescriptionDocumentRefused, exit_code: int | None = None,
                      *, evidence: Mapping[str, Any] | None = None, base_id: str | None = None) -> int:
    if not args.round and refusal.code in _ROUND_HOLDS:
        return _round_required(args, _ROUND_HOLDS[refusal.code])
    if exit_code is None:
        exit_code = {REASON_UNREADABLE: EXIT_UNREADABLE, REASON_UNWRITABLE: EXIT_WRITE_FAILED}.get(refusal.code, EXIT_REFUSED)
    # A refusal of no section and not of the document's shape (a base, the round, the evidence): `schema`
    # cannot resolve it, so the call that can, else status.
    shaped = refusal.section is not None or refusal.code.startswith("prescription_") or refusal.code == REASON_UNREADABLE
    call: NextCall
    if refusal.code in _NO_BRANCH_TAKE and (base := refusal.evidence.get("base")):
        call = ((TUNE, "plan", "--program", _BRANCH_RUN, "--candidates", base),
                "the forecast needs one take through a saved tune: each driver and the sum, played through the base")
    elif refusal.evidence.get("field") == "base":
        call = (TUNE, "status"), "shows the base's id"
    elif not shaped or args.round and refusal.code.startswith(_SELECTION_CODES) or refusal.code in NEXT_CALLS:
        call = _resolving(args, refusal.code)
    else:
        words = ("schema", refusal.section) if refusal.section in SECTION_KINDS else ("schema",)
        # The document's base is the one judged: schema prints that base's contract.
        named = ("--base", base_id, *(("--root", args.root) if args.root else ())) if base_id else ()
        call = (TUNE, *words, *_on(args, {}), *named), "what the section may write"
    # The section a refusal names is one of its facts, so it stays when the call names the next step.
    return failed(exit_code, refusal.code, refusal.failure_detail(), code=refusal.code, next_call=call,
                  evidence={**({"section": refusal.section} if refusal.section else {}), **(evidence or {})} or None)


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
        receipts = candidate.analysis["evidence"]["prescriptions"]
        if args.verb == "check":
            # --detail prints the receipts save banks. The door judges a section, not the round's evidence: the
            # short answer adds what the fits read of it, the draft's box and the kept takes' positions.
            sources = evidence.sources
            held = {"bass": sealed_advisories(bass_enclosures(sources.get("draft") or {})),
                    **({"driver": few_position_boosts(document["sections"]["driver"], sources["manifest"], args.set)}
                       if "driver" in receipts else {})} if inputs is not None else {}
            fields["sections"] = receipts if args.detail else {
                name: {"status": "accepted", "advisories": [*receipt.get("advisories", []), *held.get(name, [])],
                       **{key: receipt[key] for key in ("bass_reserve_db",) if key in receipt}} for name, receipt in receipts.items()}
            fields.update(resolution=candidate.analysis["resolution"], contract_current=(currency or {}).get("contract_current"),
                          next=[_next("save", args.document, *_on(args, read), why="bank this tune")])
        else:
            if advisories := [advisory for receipt in receipts.values() for advisory in receipt.get("advisories", [])]:
                fields["advisories"] = advisories
            try:
                fields["out"] = publish_authored_candidate(candidate, root=root).path
            except (OSError, BundleError) as exc:
                raise PrescriptionDocumentRefused(REASON_UNWRITABLE, None, str(exc)) from exc
            fields["next"] = [apply_call(candidate.fingerprint, why="apply it without a trial"),
                              _next("measure", "--tune", candidate.fingerprint,
                                    why="only when it can change your choice: trials it beside base in a round")]
    except PrescriptionDocumentRefused as exc:
        return _document_failure(args, exc, base_id=document.get("base"))
    except RoundSetRefused as exc:
        return _document_failure(args, PrescriptionDocumentRefused(exc.reason, blamed_section(document["sections"]), str(exc), evidence=exc.detail),
                                 base_id=document.get("base"))
    except (CandidateBankRefusal, MeasuredCrossoverCandidateError) as exc:
        return _document_failure(args, PrescriptionDocumentRefused(exc.code, None, exc.detail), base_id=document.get("base"))
    except (CrossoverEvidencePacketError, OSError, ValueError) as exc:
        return _document_failure(args, PrescriptionDocumentRefused(evidence_code(exc), None, str(exc)), EXIT_UNREADABLE,
                                 base_id=document.get("base"))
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
    schema = sub.add_parser("schema")
    schema.add_argument("section", nargs="?", choices=tuple(SECTION_KINDS), help="one section; omitted lists the sections")
    schema.set_defaults(func=_cmd_schema)
    document_help = (f'a file, or - for stdin: {json.dumps(DOCUMENT)}; sections: {", ".join(SECTION_KINDS)}')
    for verb in ("check", "save"):
        command = sub.add_parser(verb)
        command.add_argument("document", metavar="DOC", help=document_help)
        add_set_argument(command, take=verb == "check")
        if verb == "check":
            command.add_argument("--preview", action="store_true", help="predict driver, blend or topology with --round <branch diagnostic round>, bass and room with --round <room round>, or rear_calibration with --round <pair round>, compiling its stage at every declared cabinet's outputs; banks nothing")
            command.add_argument("--vary", action="append", metavar="AXIS", help="PATH[,PATH...]=VALUE[,VALUE...] axis; repeat for a Cartesian grid; a speaker axis reads a branches/express round")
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
            command.add_argument("--base", metavar="FINGERPRINT", help=_BASE_HELP)
            command.add_argument("--root", help="tune bank root")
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
    try:
        inputs = round_inputs(Path(args.round)) if args.round else None
        args.round_id = subject(inputs).get("round_id") if inputs is not None else None
        if inputs is not None and args.set:
            args.set = named_set_id(inputs, args.set)
        return int(args.func(args))
    except RoundSetRefused as exc:
        return failed(EXIT_REFUSED, exc.reason, f"--set {exc.detail.get('set_id')} names no one set of this round",
                      evidence=exc.detail, code=exc.reason, next_call=_show_round(args))
    except (CrossoverEvidencePacketError, OSError, ValueError) as exc:
        return failed(EXIT_UNREADABLE, evidence_code(exc), str(exc), code=evidence_code(exc))

