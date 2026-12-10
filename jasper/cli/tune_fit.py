# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""``jts-tune fit <stage>``: code fits a stage's filters to the model's brief; the model reviews, edits and
checks the result (ADR-0460). The prediction is ``check --preview``'s and the advisories are ``check``'s."""
from __future__ import annotations

import argparse
import json
from collections.abc import Callable, Mapping
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Any

import numpy as np

from jasper.active_speaker.answer_schemas import ANSWER_SCHEMAS
from jasper.active_speaker.candidate_bank import CandidateBankRefusal
from jasper.active_speaker.candidate_parts import program_charge_db
from jasper.active_speaker.crossover_v2.contract_short import is_available
from jasper.active_speaker.crossover_v2.evidence_packet import CrossoverEvidencePacketError
from jasper.active_speaker.crossover_v2.prescription_contract import prescription_contracts
from jasper.active_speaker.crossover_v2.prescription_document import (
    DOCUMENT_KIND, SECTION_PROGRAMS, PrescriptionDocumentRefused, judge_prescription_document, section_contract,
)
from jasper.active_speaker.crossover_v2.room_fit import RoomBriefRefused, fit_room, room_brief
from jasper.active_speaker.crossover_v2.room_prescription import ROOM_MEDIAN_FIELD, RoomPrescriptionRefused
from jasper.active_speaker.crossover_v2.round_inputs import RoundSetRefused, prescription_sources, round_inputs
from jasper.active_speaker.measured_crossover_candidate import MeasuredCrossoverCandidateError
from jasper.active_speaker.profile import SIDES_BY_LAYOUT
from jasper.active_speaker.round_view_artifacts import TAKES_THIS_ROUND, CatalogRow
from jasper.active_speaker.tuning_calls import TUNE
from jasper.audio_measurement.evidence_reasons import REASON_UNWRITABLE
from jasper.platform.atomic_io import atomic_write_json

from ._refusal import EXIT_REFUSED, EXIT_UNREADABLE, EXIT_WRITE_FAILED, answer, failed, help_from_rows, read_source_bytes
from .round_views._common import _ROUND_DIR_HELP, add_set_argument, round_ref
from .tune_document import (
    DOCUMENT, _bound_room_median, _document_base, _document_evidence, _document_failure, _next, _on,
    _preview_document, _preview_summary, _resolving, evidence_code,
)

VERBS = ("fit",)


def _read_brief(text: str | None) -> Any:
    """The brief as typed: inline JSON, ``@FILE``, or ``-`` for stdin; none is the default brief."""
    if text is None:
        return None
    return json.loads(read_source_bytes(text[1:]) if text.startswith("@") else read_source_bytes(text) if text == "-" else text)


def _band_figures(before: Mapping[str, Any], after: Mapping[str, Any], band_hz: list[float]) -> dict[str, Any]:
    """Per side, inside the brief's band, each curve read about its own median there (a cut's level drop is no
    gain): the largest peak before and after, the deepest dip after, and the RMS before and after, dB."""
    freqs = np.asarray(after["residual"]["freqs_hz"])
    inside = (freqs >= band_hz[0]) & (freqs <= band_hz[1])
    if not inside.any():
        return {}

    def about_median(preview: Mapping[str, Any], side: str) -> np.ndarray:
        values = np.asarray(preview["residual"]["sides"][side])[inside]
        return values - np.median(values)

    figures = {}
    for side in after["residual"]["sides"]:
        was, now = about_median(before, side), about_median(after, side)
        peak, dip = int(np.argmax(now)), int(np.argmin(now))
        figures[side] = {
            "largest_peak_db": {"before": round(float(was.max()), 2), "after": round(float(now[peak]), 2),
                                "at_hz": round(float(freqs[inside][peak]), 1)},
            "largest_dip_db": {"after": round(float(now[dip]), 2), "at_hz": round(float(freqs[inside][dip]), 1)},
            "rms_db": {"before": round(float(np.sqrt(np.mean(was ** 2))), 2),
                       "after": round(float(np.sqrt(np.mean(now ** 2))), 2)}}
    return figures


def _again(args: argparse.Namespace) -> list[str]:
    """The round, set, bank root and base this call named, for a call that repeats it."""
    return [*_on(args, {}), *(("--root", args.root) if args.root else ()),
            *(("--base", args.base) if args.base != "saved" else ())]


def _fit_room(args: argparse.Namespace, raw_brief: Any) -> int:
    inputs = round_inputs(Path(args.round)) if args.round else None
    sources = prescription_sources(inputs, set_id=args.set)
    contract = section_contract(prescription_contracts(programs=(SECTION_PROGRAMS["room"],), **sources), "room")
    if not is_available(contract):
        reason = str(contract.get("reason", ""))
        return failed(EXIT_REFUSED, reason, "this round has no room median to fit; plan or measure a room round",
                      code=reason, evidence=contract.get("detail"), next_call=_resolving(args, reason))
    base, _ = _document_base({"base": args.base}, Path(args.root) if args.root else None)
    sides = SIDES_BY_LAYOUT[base.candidate.source_preset.channel_map.layout]
    thresholds = contract["advisory_thresholds"]
    try:
        brief, notes = room_brief(raw_brief, contract, sides)
    except RoomBriefRefused as exc:
        return failed(EXIT_UNREADABLE, "fit_brief_malformed", exc.detail, code="fit_brief_malformed",
                      evidence={"field": exc.field, **exc.failed},
                      next_call=((TUNE, "fit", "room", *_again(args)), "prints the default brief, every field filled"))
    document: dict[str, Any] = {"kind": DOCUMENT_KIND, "schema": 1, "base": args.base,
                                "rationale": f"{TUNE} fit room, brief {json.dumps(brief, separators=(',', ':'))}",
                                "sections": {"room": {"sides": {side: [] for side in sides}}}}
    before, _ = _preview_document(args, document, inputs)
    # The door reads the seat median with the composed bass boost added; the fit answers that same curve.
    median, sha = _bound_room_median(sources.get("room_median", {}))
    if (boost := before["preview"].get("bass_boost_db")) is not None:
        median = replace(median, median_db=median.median_db + np.asarray(boost))
    fit = fit_room(brief, median, thresholds)
    section: dict[str, Any] = {ROOM_MEDIAN_FIELD: sha, "sides": {side: fit.sides.get(side, []) for side in sides}}
    document["sections"]["room"] = section
    after, read = _preview_document(args, document, inputs)
    candidate = judge_prescription_document(document, base=base, evidence=_document_evidence(args, document, inputs))
    receipt = candidate.analysis["evidence"]["prescriptions"]["room"]
    out = Path(args.out) if args.out else None
    if out is not None:
        try:
            atomic_write_json(out, document)
        except OSError as exc:
            return failed(EXIT_WRITE_FAILED, REASON_UNWRITABLE, str(exc))
    gains = [entry["gain"] for entries in section["sides"].values() for entry in entries]
    if not any(section["sides"].values()):
        notes.append(f"no filter: the curve is within stop_at_db {brief['stop_at_db']:g} dB in the band, or every cap is closed")
    if brief["boost"] != "none":
        notes.append(f"boosts may sit only at {fit.boost_open_hz} Hz ({brief['boost']}, the caps and leave_hz)")
    if unfitted := [side for side in sides if side not in brief["sides"]]:
        notes.append(f"sides {', '.join(unfitted)} are not fitted and carry no filter")
    on = [*_on(args, read), *(("--root", args.root) if args.root else ())]
    # The door's own disclosures on the result: a cut past the depth the seat spread supports (ADR-0343).
    disclosed = [{"side": side, "filter": index, "freq_hz": entry["freq"], "cut_beyond_spread_db": entry["cut_beyond_spread_db"]}
                 for side, entries in receipt["sides"].items() for index, entry in enumerate(entries)
                 if "cut_beyond_spread_db" in entry]
    fields: dict[str, Any] = {
        "stage": "room", "brief": brief, "room": section,
        "predicted": {**_preview_summary(after),
                      "brief_band": _band_figures(before["preview"], after["preview"], brief["band_hz"])},
        "cost": {"filters": {side: len(entries) for side, entries in section["sides"].items()},
                 "boost_total_db": receipt["boost_db_total"], "largest_boost_db": max([0.0, *gains]),
                 "program_charge_db": program_charge_db(candidate)},
        "advisories": receipt.get("advisories", []), **({"disclosures": disclosed} if disclosed else {}), "notes": notes,
        "next": ([_next("check", str(out), *on, why="its verdict: check the fitted document"),
                  _next("check", str(out), "--preview", *on, why="the predicted seat curves, to judge the fit")] if out else
                 [_next("fit", "room", *on, *(("--base", args.base) if args.base != "saved" else ()),
                        *(("--brief", args.brief) if args.brief else ()), "--out", "<document.json>",
                        why="write the fitted document, then check it"),
                  _next("check", "<document.json>", *on, why="its verdict: check the fitted document")]),
    }
    if args.detail:
        residual = after["preview"]["residual"]
        fields["curves"] = {"freqs_hz": residual["freqs_hz"], "target_db": [0.0] * len(residual["freqs_hz"]),
                            "spread_db": None if median.spread_db is None else median.spread_db.tolist(),
                            "sides": {side: {"before_db": before["preview"]["residual"]["sides"][side], "after_db": curve}
                                      for side, curve in residual["sides"].items()}}
    return answer("fit", schema=ANSWER_SCHEMAS["fit"], subject=read, out=out, line="",
                  parameters={"stage": "room", "detail": args.detail}, **fields)


#: Each stage's fitter; a stage adds its brief reader and fitter here, never a second verb.
STAGES: dict[str, Callable[[argparse.Namespace, Any], int]] = {"room": _fit_room}


def _cmd_fit(args: argparse.Namespace) -> int:
    try:
        try:
            raw_brief = _read_brief(args.brief)
        except (OSError, ValueError) as exc:
            return failed(EXIT_UNREADABLE, "fit_brief_malformed", f"--brief is not readable JSON: {exc}",
                          code="fit_brief_malformed", evidence={"field": "brief"},
                          next_call=((TUNE, "fit", args.stage, *_again(args)), "prints the default brief, every field filled"))
        return STAGES[args.stage](args, raw_brief)
    except PrescriptionDocumentRefused as exc:
        return _document_failure(args, exc)
    except RoomPrescriptionRefused as exc:
        return _document_failure(args, PrescriptionDocumentRefused(exc.reason, "room", exc.detail, evidence=exc.evidence))
    except RoundSetRefused as exc:
        return _document_failure(args, PrescriptionDocumentRefused(exc.reason, "room", str(exc), evidence=exc.detail))
    except (CandidateBankRefusal, MeasuredCrossoverCandidateError) as exc:
        return _document_failure(args, PrescriptionDocumentRefused(exc.code, None, exc.detail))
    except (CrossoverEvidencePacketError, OSError, ValueError) as exc:
        return _document_failure(args, PrescriptionDocumentRefused(evidence_code(exc), None, str(exc)), EXIT_UNREADABLE)


_FIT_ROW = CatalogRow(
    argv=("room", "--round", TAKES_THIS_ROUND, "--brief", "<json or @file>", "--out", "<document.json>"),
    question="Which room filters fit the brief, what would they leave, and what would check advise on them?",
    avoid="judging a document, which check does; the brief sets the knobs, never the filters")


def add_parsers(sub: argparse._SubParsersAction, *, resolve_rounds: bool = True) -> None:
    """The ``fit`` verb."""
    round_type: Callable[[str], Any] = partial(round_ref, str) if resolve_rounds else str
    command = sub.add_parser("fit", help="fit a stage's filters to a brief; the answer prints the whole brief it used")
    command.add_argument("stage", choices=tuple(STAGES), help="the stage to fit")
    command.add_argument("--round", metavar="DIR", type=round_type, help=f"the round to read: {_ROUND_DIR_HELP}")
    add_set_argument(command)
    command.add_argument("--brief", metavar="JSON", help="the brief: JSON, @FILE, or - for stdin; omitted, the default brief")
    command.add_argument("--base", default="saved", help=f"the document's base: {DOCUMENT['base']}")
    command.add_argument("--root", help="tune bank root")
    command.add_argument("--out", metavar="FILE", help="write the whole document here, for check")
    command.add_argument("--detail", action="store_true", help="add the curves: before, after, target, seat spread")
    command.set_defaults(func=_cmd_fit, command="fit")
    help_from_rows(command, {f"{TUNE} fit": _FIT_ROW}, note=(
        "max_cut_db and max_boost_db bound the COMBINED response of the filters at any frequency, in the shape of "
        "the door's spread floor and taper. stop_at_db stops the fit when the band's RMS residual is below it and "
        "no peak is past twice it. predicted.brief_band reads each curve about the band's own median, so its "
        "figures differ from the level-normalised extremes. A brief that is not JSON, or has an unknown field or a wrong type, exits 2 as a "
        "refusal."))
