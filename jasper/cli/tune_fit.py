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

from jasper.active_speaker.alignment_evidence import (
    commissioning_alignment, round_alignment, timing_measurement, timing_numbers,
)
from jasper.active_speaker.answer_schemas import ANSWER_SCHEMAS
from jasper.active_speaker.bass_fit import (
    BASS_BRIEF, BASS_CHOICES, BassRefused, bass_brief, bass_cost, bass_enclosures, bass_ladder, bass_section, bass_source,
    rear_excess,
)
from jasper.active_speaker.candidate_bank import CandidateBankRefusal
from jasper.active_speaker.candidate_parts import program_charge_db
from jasper.active_speaker.crossover_v2.alignment_prescription import (
    ALIGNMENT_PRESCRIPTION_KIND, ALIGNMENT_PRESCRIPTION_SCHEMA_VERSION,
)
from jasper.active_speaker.crossover_v2.contract_short import is_available
from jasper.active_speaker.crossover_v2.blend_prescription import BlendPrescriptionRefused, read_prescription_bytes
from jasper.active_speaker.crossover_v2.contracts import POLARITY_INVERT, POLARITY_KEEP
from jasper.active_speaker.commission_wiring import resolve_commission_preset
from jasper.active_speaker.crossover_preview import build_crossover_preview
from jasper.active_speaker.crossover_v2.corner_admissibility import recornered_preset
from jasper.active_speaker.crossover_v2.corner_rank import (
    BankedPair, Chain, Corner, corner_ladder, corner_row, model_error_db, tune_crossover,
)
from jasper.active_speaker.crossover_v2.priors import configured_crossover_transfers
from jasper.active_speaker.crossover_v2.summed_alignment import played_delay, reference_from_graph
from jasper.active_speaker.design_draft import design_draft_view
from jasper.audio_routes.output_topology import OutputTopology
from jasper.active_speaker.crossover_v2._prescription_common import PRESCRIPTION_MALFORMED, advise
from jasper.active_speaker.crossover_v2.pose_curve import WINDOW_UNGATED
from jasper.active_speaker.crossover_v2.position_cycle import parse_curve_complex, take_curve
from jasper.active_speaker.crossover_v2.topology_prescription import (
    TOPOLOGY_BELOW_UPPER_DRIVER_BAND, TOPOLOGY_ORDER_UNSUPPORTED, TOPOLOGY_PRESCRIPTION_KIND, TOPOLOGY_PRESCRIPTION_SCHEMA_VERSION,
    TopologyPrescriptionRefused,
)
from jasper.active_speaker.crossover_v2.evidence_packet import CrossoverEvidencePacketError
from jasper.active_speaker.crossover_v2.prescription_contract import ADVISORY_THRESHOLDS_KEY, prescription_contracts
from jasper.active_speaker.crossover_v2.prescription_document import (
    DOCUMENT_KIND, SECTION_PROGRAMS, PrescriptionDocumentRefused, base_contracts, judge_prescription_document,
    judge_topology, read_prescription_document, section_contract,
)
from jasper.active_speaker.branch_chain import radiating_band_hz
from jasper.active_speaker.crossover_section import sections_by_role
from jasper.active_speaker.crossover_v2.driver_fit import FIELDS as DRIVER_BRIEF_FIELDS
from jasper.active_speaker.crossover_v2.driver_fit import (
    WHOLE_BRIEF_FIELDS, brief_defaults, driver_brief, role_answers, role_trims,
)
from jasper.active_speaker.crossover_v2.room_fit import BRIEF_FIELDS, BriefRefused, From, fit_room, room_brief
from jasper.active_speaker.crossover_v2.room_prescription import RoomPrescriptionRefused
from jasper.active_speaker.crossover_v2.round_inputs import (
    DESIGN_DRAFT_FILENAME, RoundSetRefused, RoundViewsError, banked_packet, default_take, named_set_id,
    named_take_id, prescription_sources,
    read_run_manifest, round_inputs, with_records,
)
from jasper.active_speaker.measured_crossover_candidate import (
    REAR_TOPOLOGY_UNSUPPORTED, ROOM_MEDIAN_FIELD, MeasuredCrossoverCandidateError,
)
from jasper.active_speaker.measurement_programs import (
    PURPOSE_BASS, PURPOSE_REFERENCE, PURPOSE_SPEAKER, available_presets, preset,
)
from jasper.active_speaker.output_contract import topology_rear_cabinets
from jasper.active_speaker.profile import SIDES_BY_LAYOUT, required_driver_roles
from jasper.active_speaker.rear_calibration import RearCalibrationError
from jasper.active_speaker.crossover_v2.rear_views import rear_document
from jasper.active_speaker.rear_recipe import (
    BRIEF_DEFAULTS, measured_cabinet, null_degrees, rear_recipe, rear_recipe_advice,
)
from jasper.active_speaker.round_facts import StageNotHeld, round_facts, sealed_advisories
from jasper.active_speaker.round_view_artifacts import TAKES_THIS_ROUND, CatalogRow
from jasper.active_speaker.run_manifest import view_sets
from jasper.active_speaker.speaker_fit import (
    briefed_fit, corner_tunes, corners, design_clouds, few_position_boosts, kept_driver_takes, solved_trims, take_fit_terms,
)
from jasper.active_speaker.tuning_calls import TUNE
from jasper.audio_measurement.evidence_reasons import REASON_UNREADABLE, REASON_UNWRITABLE, EvidenceUnavailable
from jasper.audio_measurement.measurement_geometry import DECLARED_GEOMETRY_UNREADABLE, load_declared_geometry
from jasper.audio_measurement.program_analysis.model import FIT_SAVED_TIMING_KEPT
from jasper.audio_measurement.timing_verification import timing_needs_hint
from jasper.audio_routes.output_topology_store import load_output_topology
from jasper.dsp_control.camilla_config_contract import DEFAULT_SAMPLE_RATE
from jasper.platform.atomic_io import atomic_write_json, read_json_mapping

from ._refusal import (
    _ROUND_DIR_HELP, EXIT_REFUSED, EXIT_UNREADABLE, NextCall, answer, failed, help_from_rows, read_source_bytes, round_ref,
)
from .declare_geometry import set_words
from .round_views._common import add_set_argument
from .tune_document import (
    _BASE_HELP, _bound_room_median, _document_base, _document_evidence, _document_failure, _next, _on,
    _preview_document, _preview_summary, _resolving, evidence_code,
)

VERBS = ("fit",)
#: A round that kept no driver take: nothing to fit a driver to.
NO_KEPT_DRIVER_TAKE = "fit_no_kept_driver_take"
#: ``trims: "solve"`` pinned no trim: a solved role has no filter entry to carry its pin.
TRIM_ROLE_WITHOUT_FILTER = "trim_role_without_filter"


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
            *(("--base", args.base) if args.base else ())]


def _held(args: argparse.Namespace) -> Mapping[str, Any] | None:
    """The document ``--out`` names, when it exists."""
    if not args.out or not Path(args.out).exists():
        return None
    try:
        return read_prescription_document(read_prescription_bytes(Path(args.out).read_bytes()))
    except BlendPrescriptionRefused as exc:
        raise PrescriptionDocumentRefused(exc.reason, None, exc.detail, evidence=exc.evidence) from exc


def _write_out(args: argparse.Namespace, document: Mapping[str, Any], stage: str,
               held: Mapping[str, Any] | None = None) -> tuple[Path | None, dict[str, Any]]:
    """Write the fit's one ``stage`` section to ``--out``: a document already there (``held``, when the caller read
    it) keeps its wrapper and every other section. The path, and the sections the file now holds."""
    if not args.out:
        return None, {}
    out = Path(args.out)
    if (held := held or _held(args)) is not None:
        kept = {name: value for name, value in held["sections"].items() if name != stage}
        document = {**held, "sections": {**kept, **document["sections"]}}
    try:
        atomic_write_json(out, document)
    except OSError as exc:
        raise PrescriptionDocumentRefused(REASON_UNWRITABLE, None, str(exc)) from exc
    return out, {"sections": sorted(document["sections"])}


def _fit_room(args: argparse.Namespace, raw_brief: Any) -> int:
    inputs = round_inputs(Path(args.round)) if args.round else None
    sources = prescription_sources(inputs, set_id=args.set)
    contract = section_contract(prescription_contracts(programs=(SECTION_PROGRAMS["room"],), **sources), "room")
    if not is_available(contract):
        reason = str(contract.get("reason", ""))
        return failed(EXIT_REFUSED, reason, "this round has no room median to fit; plan or measure a room round",
                      code=reason, evidence=contract.get("detail"), next_call=_resolving(args, reason))
    base, _ = _document_base({"base": args.base} if args.base else {}, Path(args.root) if args.root else None)
    sides = SIDES_BY_LAYOUT[base.candidate.source_preset.channel_map.layout]
    thresholds = contract["advisory_thresholds"]
    try:
        brief, notes = room_brief(raw_brief, contract, sides)
    except BriefRefused as exc:
        return failed(EXIT_UNREADABLE, "fit_brief_malformed", exc.detail, code="fit_brief_malformed",
                      evidence={"field": exc.field, **exc.failed},
                      next_call=((TUNE, "fit", "room", *_again(args)), "prints the default brief, every field filled"))
    document: dict[str, Any] = {"kind": DOCUMENT_KIND, "schema": 1, **({"base": args.base} if args.base else {}),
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
    out, written = _write_out(args, document, "room")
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
                 [_next("fit", "room", *on, *(("--base", args.base) if args.base else ()),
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
                  parameters={"stage": "room", "detail": args.detail}, **fields, **written)


def _chosen_take(inputs: Any, manifest: Mapping[str, Any], set_id: str | None, kept: dict[str, str],
                 typed: str | None, sources: Mapping[str, Any], default: str) -> str:
    """The kept take ``typed`` names, or the default take; a take the round did not keep refuses with its
    record's verdict, or as one no kept driver take holds."""
    chosen = named_take_id(inputs, typed) if typed else default
    if chosen not in kept:
        take_fit_terms(inputs, manifest, set_id, chosen, sources=sources)
        raise RoundSetRefused("round_take_unknown", take_id=chosen, take_ids=tuple(kept))
    return chosen


def _fit_driver(args: argparse.Namespace, raw_brief: Any) -> int:
    inputs = round_inputs(Path(args.round)) if args.round else None
    sources = prescription_sources(inputs, set_id=args.set)
    contract = section_contract(prescription_contracts(programs=(SECTION_PROGRAMS["driver"],), **sources), "driver")
    if inputs is None or not is_available(contract):
        reason = str(contract.get("reason", "")) or "round_required"
        return failed(EXIT_REFUSED, reason, "this round declares no driver band to fit against; name a speaker round",
                      code=reason, evidence=contract.get("detail"), next_call=_resolving(args, reason))
    manifest = with_records(inputs.session_dir, read_run_manifest(inputs), every_take=args.take is not None)
    set_id = named_set_id(inputs, args.set) if args.set else None
    kept, takes, default = kept_driver_takes(manifest, set_id)
    if default is None:
        return _no_kept_driver_take(manifest, takes)
    base, _ = _document_base({"base": args.base} if args.base else {}, Path(args.root) if args.root else None)
    bounds = contract["bounds"]
    passbands, floors = bounds["passbands_hz"], bounds["boost_gain_below_protection_floor"]["floors_hz"]
    roles = required_driver_roles(base.candidate.source_preset.way_count)
    clouds_by_set = design_clouds(manifest)
    chosen = _chosen_take(inputs, manifest, set_id, kept, args.take, sources, default)
    composed, measured, unreadable, target = None, None, None, None
    try:
        composed, measured = round_preset(sources.get("draft") or {})
    except RoundTuneUnreadable as exc:
        unreadable = exc
    out_document = _held(args)
    if topology := ((out_document or {}).get("sections") or {}).get("topology"):
        if unreadable is not None:
            return _round_tune_unreadable(args, unreadable, (
                (TUNE, "fit", "driver", *_again(args)), "fits at the round's own corner; this round cannot move a corner"))
        try:
            corner = Corner(float(topology["fc_hz"]), int(topology["order"]))
        except (KeyError, TypeError, ValueError) as exc:
            raise PrescriptionDocumentRefused(PRESCRIPTION_MALFORMED, "topology", str(exc)) from exc
        target = recornered_preset(composed, fc_hz=corner.fc_hz, order=corner.order)
    terms = [take_fit_terms(inputs, manifest, held, take_id, clouds_by_set=clouds_by_set, sources=sources,
                            composed=composed, target=target) for take_id, held in kept.items()]
    fitted = corners(terms[-1].regions)
    fitted_at = Corner(*fitted[0]) if measured is not None and fitted != (tuple(measured),) else None
    try:
        whole, briefs = driver_brief(raw_brief, terms[-1].vocabularies)
    except BriefRefused as exc:
        return failed(EXIT_UNREADABLE, "fit_brief_malformed", exc.detail, code="fit_brief_malformed",
                      evidence={"field": exc.field, **exc.failed},
                      next_call=((TUNE, "fit", "driver", *_again(args)), "prints the default brief, every field filled"))
    fits = [(one.take_id, *briefed_fit(one, briefs, passbands, floors, roles)) for one in terms]
    index = list(kept).index(chosen)
    take_id, branches, verdicts, clouds = fits[index]
    radiating = {role: radiating_band_hz(sections) for role, sections in sections_by_role(list(terms[-1].regions)).items()}
    section: dict[str, Any] = {"filters": [{"role": role, **one.to_dict()} for role, fit in branches.fits.items()
                                           for one in fit.filters]}
    solved = [solved_trims(one.drivers, branches.fits, one.regions) for one in terms]
    trims = role_trims(solved[index], solved, base.candidate.role_attenuations_db, list(branches.fits))
    named = {entry["role"] for entry in section["filters"]}
    solved_roles = [role for role, trim in trims.items() if "solved_db" in trim] if whole["trims"] == "solve" else []
    # The door takes a pin only for a role a filter names: the pair is pinned whole or not at all.
    unpinnable = [role for role in solved_roles if named and role not in named]
    if solved_roles and not unpinnable:
        section["pinned_trim_db"] = {role: trims[role]["solved_db"] for role in solved_roles}
    brief = {**whole, **briefs}
    document: dict[str, Any] = {"kind": DOCUMENT_KIND, "schema": 1, **({"base": args.base} if args.base else {}),
                                "rationale": f"{TUNE} fit driver, brief {json.dumps(brief, separators=(',', ':'))}",
                                "sections": {"driver": section}}
    candidate = judge_prescription_document(document, base=base, evidence=_document_evidence(args, document, inputs))
    receipt = candidate.analysis["evidence"]["prescriptions"]["driver"]
    out, written = _write_out(args, document, "driver", out_document)
    roles_fitted, trust = role_answers(branches, briefs, verdicts, radiating, clouds,
                                       [(take, other) for take, other, _, _ in fits])
    for role, trim in trims.items():
        roles_fitted[role]["trim"] = trim
    on = [*_on(args, {}), *(("--root", args.root) if args.root else ())]
    fields: dict[str, Any] = {
        "stage": "driver", "take": take_id, **({"fitted_at": fitted_at._asdict()} if fitted_at else {}),
        "brief": brief, "driver": section, "roles": roles_fitted, "trust": trust,
        "cost": {"composed_boost_db": round(receipt.get("composed_boost_db") or 0.0, 2), "program_charge_db": program_charge_db(candidate)},
        "advisories": [*receipt.get("advisories", []), *few_position_boosts(section, manifest, set_id)],
        **({"trims_not_pinned": {"roles": unpinnable, "code": TRIM_ROLE_WITHOUT_FILTER}} if unpinnable else {}),
        "next": ([_next("check", str(out), *on, why="its verdict: check the fitted document")] if out else
                 [_next("fit", "driver", *on, *(("--take", args.take) if args.take else ()), *(("--base", args.base) if args.base else ()),
                        *(("--brief", args.brief) if args.brief else ()), "--out", "<document.json>",
                        why="write the fitted document, then check it")]),
    }
    if args.detail:
        fields["envelopes"] = {role: {"freqs_hz": envelope.freqs_hz.round(1).tolist(),
                                      "allowed_depth_db": envelope.allowed_depth_db.round(2).tolist()}
                               for role, envelope in branches.envelopes.items()}
    return answer("fit", schema=ANSWER_SCHEMAS["fit"], subject={"round_id": Path(args.round).name}, out=out, line="",
                  parameters={"stage": "driver", "detail": args.detail}, **fields, **written)


#: The alignment brief, one row per key: (key, values, default). ``rule`` writes no section, so the timing is
#: what composition resolves; ``use: fit`` pins the fit, also one the commit rule holds back (ADR-0464).
ALIGNMENT_BRIEF = (("use", ("rule", "fit"), "rule"),)
#: A round whose timing fit did not run for no reason it states.
NO_TIMING_FIT = "fit_no_timing_fit"
_USE_FIT = json.dumps({"use": "fit"}, separators=(",", ":"))
_PLAN_WHY = "the run that takes the summed capture at the mark the timing fit reads"


def _alignment_brief(raw: Any) -> dict[str, Any]:
    raw = {} if raw is None else raw
    if not isinstance(raw, Mapping):
        raise BriefRefused("brief", "a brief must be a JSON object")
    if unknown := sorted(set(raw) - {key for key, _, _ in ALIGNMENT_BRIEF}):
        raise BriefRefused(unknown[0], f"unknown brief field(s): {', '.join(map(str, unknown))}")
    for key, values, _ in ALIGNMENT_BRIEF:
        if key in raw and raw[key] not in values:
            raise BriefRefused(key, f"{key} must be one of {', '.join(values)}", {"value": raw[key]})
    return {key: raw.get(key, default) for key, _, default in ALIGNMENT_BRIEF}


def _fit_section(fit: Mapping[str, Any], round_id: str) -> dict[str, Any]:
    return {"kind": ALIGNMENT_PRESCRIPTION_KIND, "artifact_schema_version": ALIGNMENT_PRESCRIPTION_SCHEMA_VERSION,
            "delay_us": fit["delay_us"], "polarity": POLARITY_INVERT if fit["polarity"] == "inverted" else POLARITY_KEEP,
            "basis_delay_us": fit["delay_us"], "basis_artifacts": [f"round {round_id}: fit of the measured sum"],
            "basis_note": f"{TUNE} fit alignment: the fit of the measured sum"}


def _fit_alignment(args: argparse.Namespace, raw_brief: Any) -> int:
    if not args.round:
        return failed(EXIT_REFUSED, "round_required", "the timing fit reads a speaker round; name one",
                      code="round_required", next_call=_resolving(args, "round_required"))
    try:
        brief = _alignment_brief(raw_brief)
    except BriefRefused as exc:
        return failed(EXIT_UNREADABLE, "fit_brief_malformed", exc.detail, code="fit_brief_malformed",
                      evidence={"field": exc.field, **exc.failed},
                      next_call=((TUNE, "fit", "alignment", *_again(args)), "prints the default brief, every field filled"))
    round_id = Path(args.round).name
    inputs = round_inputs(Path(args.round))
    sources = prescription_sources(inputs, set_id=args.set)
    manifest = sources.get("manifest") or {}
    rows, verdict = round_alignment({**manifest, "round_id": round_id}, sources)
    saved = (verdict or {}).get("saved")

    def no_fit(row: Mapping[str, Any] | None) -> int:
        needs = (row or {}).get("timing_needs") or {}
        code = str(needs.get("reason") or (NO_TIMING_FIT if row else NO_KEPT_DRIVER_TAKE))
        detail = (timing_needs_hint(needs)["label"] if needs else
                  "no timing fit ran on this take" if row else "this round kept no driver take at the mark")
        return failed(EXIT_REFUSED, code, detail, code=code,
                      evidence={**needs, "verdict": (row or {}).get("timing_verdict")},
                      next_call=((TUNE, "plan", *timing_measurement(manifest)), _PLAN_WHY))

    # Before the base: a round with no fit refuses with the measurement to make, whatever the base.
    if timing_numbers(any_row := commissioning_alignment(rows), saved)["fit"] is None:
        return no_fit(any_row)
    base, _ = _document_base({"base": args.base} if args.base else {}, Path(args.root) if args.root else None)
    row = commissioning_alignment(rows, base.fingerprint)
    numbers = timing_numbers(row, saved)
    if (fit := numbers["fit"]) is None:
        return no_fit(row)

    def judged(sections: Mapping[str, Any]) -> tuple[dict[str, Any], Any]:
        document = {"kind": DOCUMENT_KIND, "schema": 1, **({"base": args.base} if args.base else {}),
                    "sections": dict(sections),
                    "rationale": f"{TUNE} fit alignment, brief {json.dumps(brief, separators=(',', ':'))}"}
        return document, judge_prescription_document(document, base=base, evidence=_document_evidence(args, document, inputs))

    # The timing a document with no alignment section composes to: composition owns the order (ADR-0464).
    document, candidate = judged({})
    source = candidate.analysis["resolution"]["alignment"]
    section = _fit_section(fit, round_id) if brief["use"] == "fit" else None
    if section is not None:
        document, candidate = judged({"alignment": section})
    out, written = _write_out(args, document, "alignment")
    held = None if source == "measured" else {
        "reason": numbers["reason"] or (FIT_SAVED_TIMING_KEPT if source == "saved" else None),
        "margin_db": fit["margin_db"], "spread_db": fit["spread_db"]}
    on = [*_on(args, {}), *(("--root", args.root) if args.root else ())]
    pin = _next("fit", "alignment", *_again(args), "--brief", _USE_FIT, "--out", "<document.json>",
                why="pins a held-back fit; check then advises on it")
    if section is not None:
        follow = [_next("check", str(out), *on, why="its verdict: check the fitted document") if out else
                  {**pin, "why": "write the document with the fit's alignment section, then check it"}]
    elif held is None:
        follow = [_next("status", "--round", _on(args, {})[1],
                        why="the timing carries forward without a document; where tuning goes next")]
    elif held["reason"] == FIT_SAVED_TIMING_KEPT:
        follow = [pin]
    else:
        follow = [_next("plan", *timing_measurement(manifest),
                        why="the margin is inside the spread; one more run at the mark can settle it"), pin]
    fields: dict[str, Any] = {
        "stage": "alignment", "brief": brief, "alignment": section, "source": source,
        **{key: numbers[key] for key in ("roles", "fit", "saved", "difference_us")}, "held": held,
        "advisories": (candidate.analysis["evidence"]["prescriptions"].get("alignment") or {}).get("advisories", []),
        "next": follow,
    }
    if args.detail:
        fields["repeats"] = (row or {}).get("repeat_fits")
    return answer("fit", schema=ANSWER_SCHEMAS["fit"], subject={"round_id": round_id}, out=out, line="",
                  parameters={"stage": "alignment", "detail": args.detail}, **fields, **written)


#: A round that holds no bass take whose curve fits a corner, under a brief that names no source of its own.
NO_BASS_FIT = "fit_no_bass_fit"


#: The engineer's choices as a ``next`` form leaves them open, each by its placeholder.
_BASS_PLACEHOLDERS = {"target_hz": "<hz>", "threshold_dbfs": "<dBFS>"}


def _compact(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"))


def _box_lead(args: argparse.Namespace) -> list[NextCall]:
    """The box's own corner and Q: the near-field reference run, then the fit from the numbers it gives."""
    near_field = next(name for name in available_presets() if PURPOSE_REFERENCE in (row := preset(name)).purposes
                      and any(pose.near_field for pose in row.poses))
    return [((TUNE, "plan", "--program", near_field), "the box's own corner and Q, without the room"),
            ((TUNE, "fit", "bass", *_again(args), "--brief", '{"source":{"hz":<hz>,"q":<q>}}'),
             "the price list from the corner and Q that view bass-alignment reads on the near-field round")]


def _fit_bass(args: argparse.Namespace, raw_brief: Any) -> int:
    def malformed(exc: BriefRefused) -> int:
        return failed(EXIT_UNREADABLE, "fit_brief_malformed", exc.detail, code="fit_brief_malformed",
                      evidence={"field": exc.field, **exc.failed},
                      next_call=((TUNE, "fit", "bass", *_again(args)), "the price list: the source and each target's cost"))

    if not args.round:
        return failed(EXIT_REFUSED, "round_required", "the bass fit reads a bass round; name one",
                      code="round_required", next_call=_resolving(args, "round_required"))
    try:
        brief = bass_brief(raw_brief)
    except BriefRefused as exc:
        return malformed(exc)
    inputs = round_inputs(Path(args.round))
    enclosures = bass_enclosures(read_json_mapping(inputs.design_draft_path) or {} if inputs.design_draft_path else {})
    try:
        facts = round_facts(banked_packet(inputs), banked_at=None, stage=PURPOSE_BASS, enclosures=enclosures)["facts"]
    except StageNotHeld:
        facts = {"takes": [], "alignment": {}}
    try:
        source = bass_source(brief["source"], [(take["take"], take["fit"]) for take in facts["takes"]
                                               if "source_q" in take["fit"]])
    except BriefRefused as exc:
        return malformed(exc)
    if source is None:
        return failed(EXIT_REFUSED, NO_BASS_FIT, "this round holds no bass take whose curve fits a corner",
                      code=NO_BASS_FIT, evidence={"takes": len(facts["takes"])}, next_call=_box_lead(args))
    spread = {key: value for key, value in facts["alignment"].get("spread", {}).items() if key != "n_fits"}
    if source["from"] == "median" and spread:
        source["spread"] = spread
    needs = [key for key in BASS_CHOICES if key not in brief]
    try:
        table, stopped = bass_ladder(source, brief)
        proposed = bass_section(source, brief) if "target_hz" in brief else None
        cost = bass_cost(proposed) if proposed else None
    except BassRefused as exc:
        lead = (_box_lead(args) if str(exc.breach.get("at", "")).startswith("linkwitz_transform.source")
                else ((TUNE, "fit", "bass", *_again(args)), "the price list: the targets this source allows"))
        return failed(EXIT_REFUSED, exc.reason, str(exc), code=exc.reason,
                      evidence={"section": "bass", "field": exc.field, **exc.breach}, next_call=lead)
    on = [*_on(args, {}), *(("--root", args.root) if args.root else ())]
    advisories = sealed_advisories(enclosures)
    written: dict[str, Any] = {}
    out = section = None
    excess: dict[str, Any] | None = None
    line = ""
    if needs:
        given = [f"{_compact(key)}:{_compact(value)}" for key, value in (raw_brief or {}).items()]
        typed = "{" + ",".join([*given, *(f'"{key}":{_BASS_PLACEHOLDERS[key]}' for key in needs)]) + "}"
        follow = [_next("fit", "bass", *_again(args), "--brief", typed, "--out", "<document.json>",
                        why="the engineer's two choices: a target from the table, the threshold from the amplifier (docs bass)")]
        if source["from"] == "median":
            (words, why), _ = _box_lead(args)
            follow.append(_next(*words[1:], why=why))
        detector = bass_section(source, {**brief, "target_hz": source["hz"]})["detector_lowpass_hz"]
        optional = {key: value for key, value in (("detector_lowpass_hz", detector),
                                                  ("delta_highpass_hz", BASS_BRIEF["delta_highpass_hz"][1].source))
                    if key not in brief}
    else:
        base, _ = _document_base({"base": args.base} if args.base else {}, Path(args.root) if args.root else None)
        held = _held(args)
        # The rear stage the written document composes: its own section, else the base's (ADR-0480).
        kept = held["sections"] if held is not None else {}
        origin = "document" if "rear_calibration" in kept else "base"
        rear = kept["rear_calibration"] if origin == "document" else base.candidate.rear_calibration
        section = dict(proposed or {})
        try:
            found = rear_excess(rear, section["detector_lowpass_hz"])
        except RearCalibrationError as exc:
            raise PrescriptionDocumentRefused("rear_calibration_invalid", "rear_calibration", str(exc)) from exc
        excess = {**found, "from": origin if rear else None}
        if found["db"]:
            section["compressor_threshold_dbfs"] = round(brief["threshold_dbfs"] - found["db"], 2)
            line = (f"threshold {brief['threshold_dbfs']:g} dBFS less the rear woofer's excess, {found['db']:g} dB at "
                    f"{found['at_hz']:g} Hz from the {origin}: {section['compressor_threshold_dbfs']:g} dBFS")
        document: dict[str, Any] = {"kind": DOCUMENT_KIND, "schema": 1, **({"base": args.base} if args.base else {}),
                                    "rationale": f"{TUNE} fit bass, brief {_compact(brief)}", "sections": {"bass": section}}
        candidate = judge_prescription_document(document, base=base, evidence=_document_evidence(args, document, inputs))
        advisories = [*candidate.analysis["evidence"]["prescriptions"]["bass"].get("advisories", []), *advisories]
        out, written = _write_out(args, document, "bass", held)
        follow = ([_next("check", str(out), *on, why="its verdict: check the fitted document")] if out else
                  [_next("fit", "bass", *_again(args), "--brief", _compact(raw_brief), "--out", "<document.json>",
                         why="write the fitted document, then check it")])
    fields: dict[str, Any] = {"stage": "bass", "brief": brief, "source": source, "bass": section, "cost": cost,
                              "rear_excess": excess,
                              "table": {"columns": ["target_hz", "reserve_db"], "rows": table,
                                        **({"stopped": stopped} if stopped else {})},
                              "advisories": advisories, **({"needs": needs, "optional": optional} if needs else {}),
                              "next": follow}
    return answer("fit", schema=ANSWER_SCHEMAS["fit"], subject={"round_id": Path(args.round).name}, out=out, line=line,
                  parameters={"stage": "bass"}, **fields, **written)


#: The topology brief, one row per key: (key, shape, default).
TOPOLOGY_BRIEF = (("fc_hz", "number", From("none: the answer is the table, no section")),
                  ("order", "one of the supported orders", From("the base's order")),
                  ("corners_hz", "[number, ...]", From("sixth octaves from the floor to the ceiling, the base among them")),
                  ("orders", "[order, ...]", From("the order alone")))
_TABLE_COLUMNS = ["fc_hz", "order", "flatness_db", "reverse_null_db", "tweeter_travel_db"]
#: What a row is, said once in the answer.
_ROW_IS = "the tune fit driver makes at the corner: default brief, solved trims, the base's timing; the base row is the reference, not judged"
#: The take the table reads banked no arrival gap between the drivers: its rows carry no sum metric.
TABLE_NO_ARRIVAL_GAP = "corner_table_no_arrival_gap"
#: The round kept no timing take with a banked sum to score the table's model against.
TABLE_NO_MEASURED_SUM = "corner_table_no_measured_sum"


def _topology_brief(raw: Any, orders: list[int]) -> dict[str, Any]:
    """The brief's shape; the door judges each corner and order it asks for."""
    raw = {} if raw is None else raw
    if not isinstance(raw, Mapping):
        raise BriefRefused("brief", "a brief must be a JSON object")
    if unknown := sorted(set(raw) - {key for key, _, _ in TOPOLOGY_BRIEF}):
        raise BriefRefused(unknown[0], f"unknown brief field(s): {', '.join(map(str, unknown))}",
                           {"valid": [key for key, _, _ in TOPOLOGY_BRIEF]})

    def hz(value: Any) -> bool:
        return isinstance(value, (int, float)) and not isinstance(value, bool) and 0 < value < float("inf")

    def order(value: Any) -> bool:
        return type(value) is int

    for key, ok, valid in (("fc_hz", hz, None), ("order", order, orders),
                           ("corners_hz", lambda v: isinstance(v, list) and bool(v) and all(map(hz, v)), None),
                           ("orders", lambda v: isinstance(v, list) and bool(v) and all(map(order, v)), orders)):
        if key in raw and not ok(raw[key]):
            raise BriefRefused(key, f"{key} is not {dict((k, s) for k, s, _ in TOPOLOGY_BRIEF)[key]}",
                               {"value": raw[key], **({"valid": valid} if valid else {})})
    return dict(raw)


class RoundTuneUnreadable(Exception):
    pass


class NoCornerTake(Exception):
    """No kept driver take holds both ungated curves: ``kept`` of the driver sets' ``takes`` kept."""

    def __init__(self, kept: int, takes: int) -> None:
        super().__init__(kept, takes)
        self.kept, self.takes = kept, takes


def round_preset(draft: Mapping[str, Any]) -> tuple[Any, Corner]:
    """The preset MEASURE composed into the round's driver curves: the crossover compiled from the design draft the
    round banked, by the function the measurement used (``conductor_context.resolve_conductor_context``)."""
    try:
        topology = OutputTopology.from_mapping(draft.get("topology"))
        preset = resolve_commission_preset(topology, crossover_preview=build_crossover_preview(
            design_draft_view(draft, topology=topology)))
        region, = preset.crossover_regions
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        raise RoundTuneUnreadable(str(exc)) from exc
    return preset, Corner(float(region.fc_hz), int(region.order))


def corner_evidence(manifest: Mapping[str, Any], draft: Mapping[str, Any], set_id: str | None,
                    ) -> tuple[dict[str, tuple[Any, Any]], Mapping[str, Any], Any, Corner]:
    """Whether a round can price a corner, and what from: each kept driver take's ungated woofer and tweeter curves
    by take id, the default take of those, and :func:`round_preset` of the round's ``draft``. ``manifest`` is read
    with its records. Raises :class:`NoCornerTake` or :class:`RoundTuneUnreadable`."""
    kept, takes, _ = kept_driver_takes(manifest, set_id)
    held = {take["take_id"]: take for group in view_sets(manifest) for take in group["takes"] if take["take_id"] in kept}
    curves = {take_id: (w, t) for take_id, take in held.items()
              if (w := parse_curve_complex(take_curve(take, "woofer", WINDOW_UNGATED) or {})) is not None
              and (t := parse_curve_complex(take_curve(take, "tweeter", WINDOW_UNGATED) or {})) is not None}
    chosen = default_take(held[take_id] for take_id in curves)
    if chosen is None:
        raise NoCornerTake(len(held), takes)
    return curves, chosen, *round_preset(draft)


def _model_error(manifest: Mapping[str, Any], pair: BankedPair, measured_fc_hz: float, anchor_us: float | None,
                 preset: Any) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """The table's model against the measured sum of the round's kept timing take, through the chain it played."""
    take = default_take(take for group in manifest.get("sets", ()) if group.get("capture_basis", {}).get("graph_scope") == "timing"
                        for take in group["takes"] if take.get("selected") and take_curve(take, "summed", WINDOW_UNGATED))
    graph = ((take or {}).get("provenance") or {}).get("graph", {}).get("config")
    parsed = parse_curve_complex(take_curve(take, "summed", WINDOW_UNGATED, required=True)) if take and graph else None
    configured, polarity = configured_crossover_transfers(preset)
    played = None if parsed is None else reference_from_graph(
        parsed[0], 20.0 * np.log10(np.maximum(np.abs(parsed[1]), 1e-12)), graph,
        output_channels=preset.channel_map.primary_index_by_role, configured_response_by_role=configured,
        configured_polarity_by_role=polarity, band_hz=(parsed[2][0], np.inf), played=True)
    if take is None or played is None:
        return {"sum_rms_db": None}, [advise("topology", TABLE_NO_MEASURED_SUM, {"take": (take or {}).get("take_id")},
                                             0, 1, "takes").to_dict()]
    if anchor_us is None:
        return {"sum_rms_db": None}, []
    return {"sum_rms_db": round(model_error_db(pair, measured_fc_hz, anchor_us, played), 2), "take": take["take_id"]}, []


def _round_tune_unreadable(args: argparse.Namespace, exc: RoundTuneUnreadable, next_call: NextCall | None = None) -> int:
    return failed(EXIT_REFUSED, REASON_UNREADABLE, "the round's record of the tune it was run with cannot be read",
                  code=REASON_UNREADABLE, evidence={"record": DESIGN_DRAFT_FILENAME, "error": str(exc)},
                  next_call=next_call or _resolving(args, REASON_UNREADABLE))


def _no_kept_driver_take(manifest: Mapping[str, Any], takes: int, kept: int = 0) -> int:
    """The refusal by its true cause: no driver take kept, or none of the ``kept`` holds both ungated curves."""
    detail, evidence = (("this round kept no driver take to fit", {"kept": 0, "takes": takes}) if not kept else
                        ("this round kept no driver take with both ungated curves to price a corner with",
                         {"kept": kept, "with_ungated_curves": 0}))
    program = str(manifest.get("preset") or "")
    return failed(EXIT_REFUSED, NO_KEPT_DRIVER_TAKE, detail, code=NO_KEPT_DRIVER_TAKE, evidence=evidence,
                  next_call=((TUNE, "plan", "--program", program if program.startswith(PURPOSE_SPEAKER) else PURPOSE_SPEAKER),
                             "plans a speaker round whose driver takes can be kept"))


def _fit_topology(args: argparse.Namespace, raw_brief: Any) -> int:
    if not args.round:
        return failed(EXIT_REFUSED, "round_required", "the corner table reads a speaker round; name one",
                      code="round_required", next_call=_resolving(args, "round_required"))
    inputs = round_inputs(Path(args.round))
    base, _ = _document_base({"base": args.base} if args.base else {}, Path(args.root) if args.root else None)
    sources = prescription_sources(inputs, set_id=args.set)
    contract = section_contract(base_contracts(sources, base, (SECTION_PROGRAMS["topology"],)), "topology")
    if not is_available(contract):
        reason = str(contract.get("reason", ""))
        return failed(EXIT_REFUSED, reason, "this speaker has no crossover corner to price", code=reason,
                      evidence=contract.get("detail"), next_call=_resolving(args, reason))
    bounds, ceiling = contract["bounds"], contract[ADVISORY_THRESHOLDS_KEY]["fc_ceiling_hz"]
    band_low = contract[ADVISORY_THRESHOLDS_KEY]["tweeter_band_low_hz"]
    table_call = ((TUNE, "fit", "topology", *_again(args)), "the table: each corner from the floor to the ceiling")
    try:
        brief = _topology_brief(raw_brief, bounds["supported_orders"])
    except BriefRefused as exc:
        return failed(EXIT_UNREADABLE, "fit_brief_malformed", exc.detail, code="fit_brief_malformed",
                      evidence={"field": exc.field, **exc.failed}, next_call=table_call)
    manifest = with_records(inputs.session_dir, read_run_manifest(inputs))
    set_id = named_set_id(inputs, args.set) if args.set else None
    try:
        curves, chosen, measured_preset, measured = corner_evidence(manifest, sources["draft"], set_id)
    except NoCornerTake as exc:
        return _no_kept_driver_take(manifest, exc.takes, exc.kept)
    except RoundTuneUnreadable as exc:
        return _round_tune_unreadable(args, exc)
    (w, t), anchor_us = curves[chosen["take_id"]], (chosen.get("analysis") or {}).get("anchor_delay_us")
    pair = BankedPair(w[0], w[1], t[1], w[2], t[2])
    corner = Corner(float(bounds["base"]["fc_hz"]), int(bounds["base"]["order"]))
    ceiling_hz = float(ceiling) if ceiling is not None else min(w[2][1], t[2][1])
    order = brief.get("order", corner.order)
    corners = brief.get("corners_hz") or ([brief["fc_hz"]] if "fc_hz" in brief else
                                          corner_ladder(float(bounds["fc_floor_hz"]), ceiling_hz, corner.fc_hz))
    rows = [row for row in dict.fromkeys(Corner(float(hz), one) for one in brief.get("orders", [order]) for hz in corners)
            if row != corner]
    error, advisories = _model_error(manifest, pair, measured.fc_hz, anchor_us, measured_preset)
    for row in rows:
        try:
            pin = judge_topology({"kind": TOPOLOGY_PRESCRIPTION_KIND, "artifact_schema_version": TOPOLOGY_PRESCRIPTION_SCHEMA_VERSION,
                                  "fc_hz": row.fc_hz, "order": row.order}, contract,
                                 way_count=base.candidate.source_preset.way_count)
        except TopologyPrescriptionRefused as exc:
            valid = {"valid": bounds["supported_orders"]} if exc.reason == TOPOLOGY_ORDER_UNSUPPORTED else {}
            return failed(EXIT_REFUSED, exc.reason, exc.detail, code=exc.reason, evidence={**(exc.evidence or {}), **valid},
                          next_call=table_call)
        # The table shows the band edge once (``tweeter_band_low_hz``), not on each row it is under (ADR-0471); a
        # written corner carries the door's advisories, below.
        if "fc_hz" not in brief:
            advisories += [one.to_dict() for one in pin.advisories if one.code != TOPOLOGY_BELOW_UPPER_DRIVER_BAND]

    def document(sections: Mapping[str, Any]) -> dict[str, Any]:
        return {"kind": DOCUMENT_KIND, "schema": 1, **({"base": args.base} if args.base else {}),
                "rationale": f"{TUNE} fit topology, brief {json.dumps(brief, separators=(',', ':'))}", "sections": dict(sections)}

    # A row's timing is the one any topology-only document composes: the base's, whatever its corner.
    tune = judge_prescription_document(document({}), base=base, evidence=_document_evidence(args, document({}), inputs))
    alignment = tune.alignment
    delays = {role: played_delay(pair.freqs_hz, (alignment.delay_us or 0.0) / 1000.0 if alignment.delay_role == role else 0.0)
              for role in ("woofer", "tweeter")}
    timing = Chain(delays["woofer"], delays["tweeter"] * (-1 if alignment.polarity == POLARITY_INVERT else 1))
    out, written, section = None, dict[str, Any](), None
    if "fc_hz" in brief:
        written_document = document({"topology": {"fc_hz": brief["fc_hz"], "order": order}})
        section = written_document["sections"]["topology"]
        door = judge_prescription_document(written_document, base=base,
                                           evidence=_document_evidence(args, written_document, inputs))
        advisories += door.analysis["evidence"]["prescriptions"]["topology"].get("advisories", [])
        out, written = _write_out(args, written_document, "topology")
    if anchor_us is None:
        advisories.append(advise("topology", TABLE_NO_ARRIVAL_GAP, {"take": chosen["take_id"]}, 0, 1, "gaps").to_dict())
    on = [*_on(args, {}), *(("--root", args.root) if args.root else ())]
    follow = ([_next("fit", "driver", *on, *(("--base", args.base) if args.base else ()), "--brief", '{"trims":"solve"}',
                     "--out", str(out), why="the row's driver filters and solved trims, into the same document"),
               _next("check", str(out), *on, why="its verdict: check the document")] if out else
              [_next("fit", "topology", *_again(args), "--brief", json.dumps(brief, separators=(",", ":")) if section else
                     '{"fc_hz":<hz>}', "--out", "<document.json>", why="writes the topology section for the corner you pick")])
    measured_c = tune_crossover(pair.freqs_hz, measured_preset)
    presets = {row: recornered_preset(base.candidate.source_preset, fc_hz=row.fc_hz, order=row.order)
               for row in sorted({corner, *rows})}
    driver = section_contract(prescription_contracts(programs=(SECTION_PROGRAMS["driver"],), **sources), "driver")
    take = chosen["take_id"]
    try:
        terms = take_fit_terms(inputs, manifest, kept_driver_takes(manifest, set_id)[0][take], take, sources=sources,
                               composed=measured_preset, target=measured_preset)
        tunes, lacks = corner_tunes(terms, measured_preset, presets, pair.freqs_hz, driver["bounds"],
                                    required_driver_roles(base.candidate.source_preset.way_count))
    except (EvidenceUnavailable, RoundViewsError) as exc:
        tunes, lacks = {}, [advise("topology", getattr(exc, "reason", None) or evidence_code(exc), {"take": take}, 0, 1,
                                   "takes").to_dict()]
    advisories += lacks
    base_c = tune_crossover(pair.freqs_hz, presets[corner])
    fields: dict[str, Any] = {
        "stage": "topology", "brief": brief, "take": chosen["take_id"], "base": corner._asdict(),
        "measured_at": measured._asdict(), "floor_hz": bounds["fc_floor_hz"], "ceiling_hz": ceiling_hz,
        **({"tweeter_band_low_hz": band_low} if band_low is not None and band_low > bounds["fc_floor_hz"] else {}),
        "supported_orders": bounds["supported_orders"],
        "timing": {"delay_us": alignment.delay_us or 0.0, "delay_role": alignment.delay_role,
                   "polarity": alignment.polarity or POLARITY_KEEP, "source": tune.analysis["resolution"]["alignment"]},
        "error": error,
        "table": {"row": _ROW_IS, "columns": _TABLE_COLUMNS, "rows": [
            [figures[column] for column in _TABLE_COLUMNS]
            for row, preset in presets.items()
            for figures in (corner_row(pair, measured_c, base_c, row, tune_crossover(pair.freqs_hz, preset), timing,
                                       tunes.get(row), anchor_us),)]},
        "topology": section, "advisories": advisories, **({} if section else {"needs": ["fc_hz"]}), "next": follow}
    return answer("fit", schema=ANSWER_SCHEMAS["fit"], subject={"round_id": Path(args.round).name}, out=out, line="",
                  parameters={"stage": "topology"}, **fields, **written)


def _fit_rear(args: argparse.Namespace, raw_brief: Any) -> int:
    """The rear document from the declared cabinet: every number is the recipe's (ADR-0479); the door judges it."""
    sides = len(topology_rear_cabinets(load_output_topology()))
    if not sides:
        return failed(EXIT_REFUSED, REAR_TOPOLOGY_UNSUPPORTED, "this speaker has no cardioid cabinet",
                      code=REAR_TOPOLOGY_UNSUPPORTED, next_call=((TUNE, "status"), "the programs this speaker offers"))
    try:
        geometry = load_declared_geometry()
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return failed(EXIT_UNREADABLE, DECLARED_GEOMETRY_UNREADABLE, str(exc), code=DECLARED_GEOMETRY_UNREADABLE,
                      next_call=((TUNE, "setup", "geometry", "set", "--help"), "the flags that declare it again"))
    measured, take_advice = None, []
    if args.round:
        inputs = round_inputs(Path(args.round))
        measured, take_advice = measured_cabinet(rear_document(inputs, manifest=read_run_manifest(inputs)),
                                                 Path(args.round).name)
    try:
        recipe = rear_recipe(geometry, sides=sides, sample_rate=DEFAULT_SAMPLE_RATE, brief=raw_brief,
                             measured=measured)
    except BriefRefused as exc:
        return failed(EXIT_UNREADABLE, "fit_brief_malformed", exc.detail, code="fit_brief_malformed",
                      evidence={"field": exc.field, **exc.failed},
                      next_call=((TUNE, "fit", "rear", *_again(args)), "the recipe from the declared cabinet alone"))
    if not is_available(recipe):
        missing = recipe["detail"]["missing"]
        return failed(EXIT_REFUSED, recipe["reason"], f"declare {', '.join(missing)}: the recipe computes from them",
                      code=recipe["reason"], evidence=recipe["detail"],
                      next_call=(set_words(geometry, missing), "declares the cabinet; set keeps each value shown"))
    base, _ = _document_base({"base": args.base} if args.base else {}, Path(args.root) if args.root else None)
    basis = recipe["basis"]
    document: dict[str, Any] = {"kind": DOCUMENT_KIND, "schema": 1, **({"base": args.base} if args.base else {}),
                                "rationale": f"{TUNE} fit rear, brief {_compact(raw_brief or {})}",
                                "sections": {"rear_calibration": recipe}}
    candidate = judge_prescription_document(document, base=base, evidence=_document_evidence(args, document, None))
    receipt = candidate.analysis["evidence"]["prescriptions"]["rear_calibration"]
    out, written = _write_out(args, document, "rear_calibration")
    delay_ms = recipe["rear"]["cancellation"]["delay_ms"]
    root = ("--root", args.root) if args.root else ()
    fields: dict[str, Any] = {
        "stage": "rear", "sides": sides,
        "brief": {key: {"value": basis[key], "from": "brief" if key in basis["overridden"]
                        else f"measured, round {measured.round_id}" if measured and key in basis["measured"]["used"]
                        else source}
                  for key, source in BRIEF_DEFAULTS.items()},
        **({"measured": basis["measured"]} if measured else {}),
        "delay": {"ms": delay_ms, "samples": round(delay_ms * recipe["sample_rate_hz"] / 1e3)},
        "null_degrees": null_degrees(basis["r"]),
        "rear_calibration": recipe,
        "cost": {"program_charge_db": program_charge_db(candidate)},
        "advisories": [*(one.to_dict() for one in take_advice),
                       *(one.to_dict() for one in rear_recipe_advice(basis, getattr(geometry, "cabinet_back_wall_m", None))),
                       *receipt.get("advisories", [])],
        "next": ([_next("check", str(out), *root, why="its verdict: check the fitted document")] if out else
                 [_next("fit", "rear", *_again(args), *(("--brief", args.brief) if args.brief else ()),
                        "--out", "<document.json>", why="write the fitted document, then check it")]),
    }
    return answer("fit", schema=ANSWER_SCHEMAS["fit"], subject={"round_id": Path(args.round).name} if args.round else {},
                  out=out, line="", parameters={"stage": "rear"},
                  **fields, **written)


#: Each stage's fitter, by the stage it fits; a stage adds its brief reader and fitter here, never a
#: second verb.
STAGES: dict[str, Callable[[argparse.Namespace, Any], int]] = {"room": _fit_room, "driver": _fit_driver,
                                                               "alignment": _fit_alignment, "bass": _fit_bass,
                                                               "topology": _fit_topology, "rear": _fit_rear}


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
        return _document_failure(args, PrescriptionDocumentRefused(exc.reason, args.stage, str(exc), evidence=exc.detail))
    except EvidenceUnavailable as exc:
        return _document_failure(args, PrescriptionDocumentRefused(exc.reason, args.stage, str(exc), evidence=exc.detail),
                                 EXIT_UNREADABLE)
    except (CandidateBankRefusal, MeasuredCrossoverCandidateError) as exc:
        return _document_failure(args, PrescriptionDocumentRefused(exc.code, None, exc.detail))
    except (CrossoverEvidencePacketError, OSError, ValueError) as exc:
        return _document_failure(args, PrescriptionDocumentRefused(evidence_code(exc), None, str(exc)), EXIT_UNREADABLE)


_AVOID = "judging a document, which check does; the brief sets the knobs, never the filters"
_FIT_ARGV = ("--round", TAKES_THIS_ROUND, "--brief", "<json or @file>", "--out", "<document.json>")
_FIT_ROWS = {
    "room": CatalogRow(argv=_FIT_ARGV, avoid=_AVOID,
                       question="Which room filters fit the brief, what would they leave, and what would check advise on them?"),
    "driver": CatalogRow(argv=_FIT_ARGV, avoid=_AVOID,
                         question="Which filters fit each driver to the brief, and what would check advise on them?"),
    "alignment": CatalogRow(argv=_FIT_ARGV, avoid="reading the delay off the delay landscape, whose axis is an offset",
                            question="What delay and polarity does the round's timing fit give, and does the commit "
                                     "rule take it?"),
    "bass": CatalogRow(argv=_FIT_ARGV, avoid="computing the threshold, which is the amplifier's (docs bass)",
                       question="How deep may the box play, what does each target cost, and what section does it make?"),
    "topology": CatalogRow(argv=_FIT_ARGV, avoid="a rank: the table has no best row; check judges the section",
                           question="What does each crossover corner cost, predicted from this round's driver curves?"),
    "rear": CatalogRow(argv=_FIT_ARGV, avoid="editing the rear document by hand; the brief sets the recipe's inputs",
                       question="What rear stage does the declared cabinet give, and what do the cabinet and the wall cost it?"),
}
_BRIEF_NOTE = "A brief that is not JSON, or has an unknown field or a wrong type, exits 2 as a refusal."
_STAGE_NOTES = {
    "room": ("max_cut_db and max_boost_db bound the COMBINED response of the filters at any frequency, in the shape "
             "of the door's spread floor and taper. stop_at_db stops the fit when the band's RMS residual is below it "
             "and no peak is past twice it. predicted.brief_band reads each curve about the band's own median, so its "
             "figures differ from the level-normalised extremes."),
    "driver": ("The top-level fields set every driver and a role's own object overrides them; the driver door judges "
               "each filter and shrinks or drops what it refuses; a shelf is judged by its corner frequency."),
    "alignment": ("The default writes no alignment section: the timing is what composition resolves (saved, else a "
                  "fit the commit rule passes, else the base). use fit pins the fit; check then advises on it."),
    "bass": ("Without both target_hz and threshold_dbfs the answer is the price list: the source and the table, "
             "no section. Table rows [target_hz, reserve_db] run from the source corner down in thirds of an octave, "
             "each with the brief's source, target_q and corners, every other field at its default. The door judges the section; "
             "a source or target it refuses exits 1. The section's threshold is threshold_dbfs less rear_excess: the rear "
             "woofer's peak over the front below the detector corner, from the --out document's rear stage, else the base's."),
    "topology": ("Without fc_hz the answer is the table, no section; with fc_hz it prices that corner and the base, "
                 "and --out writes the topology section. A row is the tune fit driver makes at the corner (default brief, "
                 "solved trims) with the base's timing; linear, at the mark, on axis. error is this model against the timing take's measured sum. "
                 "A corner below the floor exits 1. To write the section by hand: schema topology."),
    "rear": ("No round and no microphone: the recipe computes the rear_calibration section from the declared cabinet "
             "(setup geometry) and the speaker's sides. A rear/pair --round taken with the cabinet 1 m or more from "
             "every wall replaces the computed path and the 0 dB level with measured ones; nearer, it only advises. "
             "A brief field replaces that number. An undeclared cabinet field exits 1 and names the setup call. "
             "Advisories never change the exit."),
}


def _brief_lines(stage: str) -> str:
    """The brief's fields, one line each: its shape and its default, from the brief readers' own table."""
    head = "BRIEF (the answer prints the whole brief it used"
    if stage == "room":
        rows = [(name, shape, default) for name, (shape, default) in BRIEF_FIELDS.items()]
        head += ")"
    elif stage == "bass":
        rows = [(name, shape, default) for name, (shape, default) in BASS_BRIEF.items()]
        head += ")"
    elif stage == "alignment":
        rows = [(name, " | ".join(values), default) for name, values, default in ALIGNMENT_BRIEF]
        head += ")"
    elif stage == "topology":
        rows, head = list(TOPOLOGY_BRIEF), head + ")"
    elif stage == "rear":
        rows, head = [(name, "number", From(source)) for name, source in BRIEF_DEFAULTS.items()], head + ")"
    else:
        defaults = brief_defaults()
        rows = [*((name, " | ".join(values), defaults[name]) for name, values in WHOLE_BRIEF_FIELDS.items()),
                *((name, BRIEF_FIELDS[name][0], defaults[name]) for name in DRIVER_BRIEF_FIELDS)]
        rows.append(("<role>", "{field: value, ...}", From("the top-level fields")))
        head += "; a role's declared fit budget sets its max_filters, max_cut_db and max_boost_db)"
    return "\n".join([head, *(f"  {name}: {shape}; default {_shown(default)}" for name, shape, default in rows)])


def _shown(default: Any) -> str:
    if isinstance(default, From):
        return default.source
    if default is None:
        return "the role's own band"
    if isinstance(default, float):
        return f"{default:g}"
    return default if isinstance(default, str) else json.dumps(default)


def add_parsers(sub: argparse._SubParsersAction, *, resolve_rounds: bool = True) -> None:
    """The ``fit`` verb: a sub-verb per stage, each with its brief's fields on its ``--help``."""
    round_type: Callable[[str], Any] = partial(round_ref, str) if resolve_rounds else str
    command = sub.add_parser("fit", help="fit a stage's filters to a brief; the answer prints the whole brief it used")
    stages = command.add_subparsers(dest="stage", required=True, metavar="<stage>")
    for stage in STAGES:
        child = stages.add_parser(stage, help=f"fit {stage} filters; its --help lists the brief's fields")
        child.add_argument("--round", metavar="DIR", type=round_type, help=f"the round to read: {_ROUND_DIR_HELP}")
        if stage not in ("bass", "rear"):
            add_set_argument(child)
        if stage == "driver":
            child.add_argument("--take", help="the kept take to fit (a unique start of its id); default: the last kept take")
        child.add_argument("--brief", metavar="JSON", help="the brief: JSON, @FILE, or - for stdin; omitted, the default brief")
        child.add_argument("--base", metavar="FINGERPRINT", help=_BASE_HELP)
        child.add_argument("--root", help="tune bank root")
        child.add_argument("--out", metavar="FILE", help="write the whole document here, for check")
        if stage not in ("bass", "rear"):
            child.add_argument("--detail", action="store_true", help="add the curves: before, after, target, seat spread")
        child.set_defaults(func=_cmd_fit, command="fit", round=None, take=None, set=None, detail=False)
        help_from_rows(child, {f"{TUNE} fit {stage}": _FIT_ROWS[stage]}, note=f"{_STAGE_NOTES[stage]} {_BRIEF_NOTE}")
        child.epilog = f"{_brief_lines(stage)}\n\n{child.epilog}"
    command.set_defaults(func=_cmd_fit, command="fit")
    help_from_rows(command, {f"{TUNE} fit {stage}": row for stage, row in _FIT_ROWS.items()}, note=_BRIEF_NOTE)
