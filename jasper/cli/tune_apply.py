# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""``jts-tune apply``: load a banked tune, reset one stage, or undo the last apply (ADR-0460). The speaker's
daemon composes, proves and loads the graph; this asks it and answers what it did."""
from __future__ import annotations

import argparse
from typing import Any, Mapping

from jasper.active_speaker.answer_schemas import ANSWER_SCHEMAS
from jasper.active_speaker.tune.applied_identity import BASE_LAYER, layer_fingerprints
from jasper.active_speaker.tune.applied import applied_previous, applied_profile_anchor, load_baseline_profile_state
from jasper.active_speaker.tune.bank import CandidateBankRefusal, named_candidate_fingerprint, publish_authored_candidate
from jasper.active_speaker.tune.base import (
    BaseSource, declared_layer_fingerprints, declared_tune, declared_tune_is_ready,
)
from jasper.active_speaker.rounds.prescription.judge import (
    PrescriptionDocumentRefused, judge_prescription_document, reset_prescription_document,
    unnamed_base,
)
from jasper.active_speaker.refusals import (
    REASON_MEASUREMENT_BASELINE_UNAVAILABLE, REASON_SAVED_TUNE_UNAVAILABLE, REASON_SPEAKER_SHAPE_UNSUPPORTED,
    TIMING_RESET_NOTE, refusal_copy_for,
)
from jasper.active_speaker.plan.programs import (
    PROGRAM_ROWS, PURPOSE_SPEAKER, RUNNABLE_PROGRAMS, cleared_layers, plays_untuned, preset, programs_for_topology,
)
from jasper.active_speaker.tuning_calls import TUNE, tune_call
from jasper.active_speaker.run.wizard_client import (
    CSRF_PAGE_PATH, REASON_ANSWER_LOST, WizardClient, apply_by_fingerprint, connection_args,
)
from jasper.output.topology_store import load_output_topology, load_output_topology_strict
from jasper.audio_measurement.bundles import BundleError
from jasper.audio_measurement.evidence_reasons import REASON_UNREADABLE

from ._refusal import EXIT_REFUSED, EXIT_UNREADABLE, EXIT_WRITE_FAILED, NextCall, answer, failed, speaker_refused

VERBS = ("apply",)
#: ``--reset all`` resets every stage.
ALL = "all"
#: The resets that empty the timing, so ``--keep-timing`` may keep it.
TIMED_RESETS = (PURPOSE_SPEAKER, ALL)
_STATUS: NextCall = ((TUNE, "status"), "shows the applied tune and what to do next")
#: The stage whose measurement checks a moved layer: the base layer is the speaker's crossover and timing.
_STAGE_OF_LAYER = {BASE_LAYER: PURPOSE_SPEAKER, **{row.candidate_fields[0].name: row.purpose for row in PROGRAM_ROWS}}
_ID_CHARS = 12
#: The same words are in the Skill's speaker page.
SPEAKER_RESET_NOTE = (
    "A speaker reset empties the driver filters, the blend and the timing; the crossover corner and slope and "
    "the applied trims stay. Without --keep-timing the saved timing is gone; only apply --undo brings it "
    "back. The person hears the driver and blend corrections go off, and the driver timing go back to the "
    "declared crossover's own values."
)


def add_parsers(sub: argparse._SubParsersAction) -> None:
    apply = sub.add_parser("apply")
    connection_args(apply)
    form = apply.add_mutually_exclusive_group(required=True)
    form.add_argument("tune", nargs="?", help="a banked tune's id, or a unique start of it")
    form.add_argument("--reset", metavar="<stage>", choices=(*RUNNABLE_PROGRAMS, ALL),
                      help=f"apply the applied tune, else the declared tune, with this stage's sections emptied ({', '.join(RUNNABLE_PROGRAMS)}, "
                           f"or {ALL}). {SPEAKER_RESET_NOTE}")
    form.add_argument("--undo", action="store_true", help="apply again the tune applied before, on its own timing")
    apply.add_argument("--keep-timing", action="store_true",
                       help=f"with --reset speaker or all: keep the saved timing. {TIMING_RESET_NOTE}")
    apply.set_defaults(command="apply")


def run(args: argparse.Namespace) -> int:
    before = applied_profile_anchor(load_baseline_profile_state()) or {}
    client = WizardClient(host_header=args.hostname, base_url=args.base_url, csrf_page_path=CSRF_PAGE_PATH)
    if args.undo:
        return _answer(args, apply_by_fingerprint(client, "", undo=True), before)
    stranded = False
    if args.reset:
        reset = _reset_tune(args)
        if isinstance(reset, int):
            return reset
        tune, stranded = reset
    else:
        try:
            tune = named_candidate_fingerprint(args.tune)
        except CandidateBankRefusal as exc:
            return failed(EXIT_REFUSED, exc.code, exc.detail, code=exc.code, evidence=exc.evidence or {"tune": args.tune},
                          next_call=_STATUS)
    return _answer(args, apply_by_fingerprint(client, tune), before, stranded=stranded)


def _reset_tune(args: argparse.Namespace) -> tuple[str, bool] | int:
    """The base (ADR-0465) with ``--reset``'s sections emptied, judged and banked, or for ``all`` (without
    ``--keep-timing``) on an applied tune that does not load the declared tune as it is, and which of the two; or
    the refusal's exit code."""
    try:
        topology = load_output_topology_strict()
        offered = programs_for_topology(topology)
        if plays_untuned(topology) and PURPOSE_SPEAKER not in offered:
            raise PrescriptionDocumentRefused(REASON_SPEAKER_SHAPE_UNSUPPORTED, None,
                                              refusal_copy_for(REASON_SPEAKER_SHAPE_UNSUPPORTED)[0])
        if args.reset not in (ALL, *offered):
            return failed(EXIT_REFUSED, "prescription_section_unavailable",
                          f"this speaker offers no {args.reset} stage: --reset takes {', '.join((*offered, ALL))}",
                          evidence={"stages": list(offered)}, next_call=_STATUS)
        try:
            base, applied = unnamed_base()
        except PrescriptionDocumentRefused as exc:
            if (args.reset, args.keep_timing, exc.code) != (ALL, False, REASON_SAVED_TUNE_UNAVAILABLE):
                raise
            if not declared_tune_is_ready():
                raise PrescriptionDocumentRefused(REASON_MEASUREMENT_BASELINE_UNAVAILABLE, None, str(exc)) from exc
            return declared_tune(topology).fingerprint, True
        trims_db = {role: values["gain_db"] for role, values in (applied.get("corrections") or {}).items()}
        document = reset_prescription_document(keep_timing=args.keep_timing, trims_db=trims_db,
                                               programs=offered if args.reset == ALL else (args.reset,))
        return publish_authored_candidate(judge_prescription_document(document, base=base, base_profile=applied)).fingerprint, False
    except PrescriptionDocumentRefused as exc:
        return failed(EXIT_UNREADABLE if exc.code == REASON_UNREADABLE else EXIT_REFUSED, exc.code,
                      exc.failure_detail(), code=exc.code)
    except (CandidateBankRefusal, BundleError, OSError, TypeError, ValueError) as exc:
        return failed(EXIT_UNREADABLE, "reset_compose_failed", str(exc), next_call=_STATUS)


def _entry(record: Mapping[str, Any]) -> dict[str, Any]:
    tune = record.get("tune") or (record.get("source") or {}).get("measured_candidate_fingerprint")
    return {"tune": tune, "at": record.get("at") or record.get("applied_at")}


def _source(before: Mapping[str, Any]) -> BaseSource:
    return "applied" if before else "declared"


def _changed(before: Mapping[str, Any], after: Mapping[str, Any]) -> list[str]:
    """The stages whose applied layers differ between the two records, in tuning order; with nothing applied
    before, the declared tune's layers were playing (ADR-0465)."""
    old, new = layer_fingerprints(before) if before else declared_layer_fingerprints(), layer_fingerprints(after)
    moved = {_STAGE_OF_LAYER[name] for name in old.keys() | new.keys() if old.get(name) != new.get(name)}
    return [row.purpose for row in PROGRAM_ROWS if row.purpose in moved]


def _answer(args: argparse.Namespace, result: Mapping[str, Any], before: Mapping[str, Any], *,
            stranded: bool = False) -> int:
    """``stranded``: the declared tune played in place of an applied tune that does not load, so no undo."""
    payload = result["payload"] if isinstance(result["payload"], Mapping) else {}
    profile: Mapping[str, Any] = payload["profile"] if isinstance(payload.get("profile"), Mapping) else {}
    tune = _entry(profile)["tune"] or result["candidate_fingerprint"] or (applied_previous(before) or {}).get("tune")
    evidence = {"tune": str(tune)[:_ID_CHARS]} if tune else {}
    if result["status"] == "needs_attention":
        return speaker_refused(EXIT_WRITE_FAILED, str(result["reason"]), payload, evidence={**evidence, "graph_live": True},
                               next_call=(_STATUS[0], "shows the true state: the graph is live, but a record after it failed"))
    if result["status"] != "applied":
        lost = result["reason"] == REASON_ANSWER_LOST
        return speaker_refused(
            EXIT_UNREADABLE if lost else EXIT_REFUSED, str(result["reason"]),
            result["payload"] if result["payload"] is not None else "refused before any request left this speaker",
            evidence={**evidence, "http": result["http"]},
            next_call=(_STATUS[0], "the apply may have taken effect: shows the applied tune") if lost
            else _STATUS if args.undo else None,
        )
    state = payload.get("apply") or {}
    previous = applied_previous(profile)
    changed = _changed(before, profile)
    proof = {"apply": state.get("result"), "op_id": state.get("op_id"),
             "graph_sha256": (profile.get("config") or {}).get("sha256"),
             "expected_post_apply_offset_db": payload.get("expected_post_apply_offset_db"),
             "declaration_update": (payload.get("declaration_update") or {}).get("status")}
    next_calls = [{"call": tune_call(*_STATUS[0][1:], installed=True), "why": _STATUS[1]}]
    if args.undo:
        # An undo recomposes the old tune on today's sound layers: the same bytes only when they have not moved.
        proof["same_graph"] = proof["graph_sha256"] == (applied_previous(before) or {}).get("graph")
    else:
        next_calls[0]["person"] = "listens to music they know first"
        if previous and not stranded:
            next_calls.append({"call": tune_call("apply", "--undo", installed=True),
                               "why": f"puts back the previous tune {str(previous['tune'])[:_ID_CHARS]}",
                               "person": "listens first, and says which of the two they like more"})
        offered = programs_for_topology(load_output_topology())
        if stage := next((name for name in changed if name in offered), None):
            # The first run of the rear program plays the rear stage off (ADR-0386); its trial plays it.
            run = next(row.trial[0][0] for row in PROGRAM_ROWS if row.purpose == stage)
            round_name = run.partition("/")[0]
            where = "" if round_name == stage else f", in the {round_name} round"
            plan = preset(run)
            # A base take plays these applied layers off, so only the tune named beside it is what plays now.
            off = layer_fingerprints(profile).keys() & set(cleared_layers(plan.purpose, base=True, regime=plan.regime)).difference(
                cleared_layers(plan.purpose, base=False, regime=plan.regime))
            named = ("--candidates", f"base,{tune}") if off else ()
            next_calls.append({"call": tune_call("plan", "--program", run, *named, installed=True),
                               "why": f"only if its answer could change a decision: the run that measures the {stage} stage{where}"
                                      + (", beside the same tune without its room and bass layers" if off else "")
                                      + ("; the declared tune plays as it is, its level trims too" if stranded else "")})
    fields: dict[str, Any] = {"applied": {**_entry(profile), "tune": tune}, "base": {"source": "declared" if stranded else _source(before)},
                              "changed": changed, "proof": proof, "next": next_calls}
    if previous:
        fields["previous"] = _entry(previous)
    parameters = {"undo": True} if args.undo else {"reset": args.reset, "keep_timing": args.keep_timing} if args.reset else {}
    return answer("apply", schema=ANSWER_SCHEMAS["apply"], subject={"tune": fields["applied"]["tune"]},
                  parameters=parameters, line=f"applied {fields['applied']['tune']}", **fields)
