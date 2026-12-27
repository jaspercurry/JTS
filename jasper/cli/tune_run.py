# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""``jts-tune plan``, ``measure`` and ``wait``: what a run would measure and cost, its start, and the wait for the
run or the person (ADR-0460)."""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from jasper.active_speaker.declaration.driver_safety import DriverSafetyProfileError
from jasper.active_speaker.run import arm_walk
from jasper.active_speaker.rounds import (
    setup_steps, bank as rounds_bank, packet as rounds_packet, status as rounds_status,
)
from jasper.active_speaker.answer_schemas import ANSWER_SCHEMAS
from jasper.active_speaker.state_paths import sessions_dir
from jasper.active_speaker.tune.bank import CandidateBankRefusal, find_banked_candidate, named_candidate_fingerprint
from jasper.active_speaker.plan.speaker_inputs import resolve_conductor_context
from jasper.active_speaker.plan.vocabulary import CrossoverV2FlowError
from jasper.active_speaker.refusals import (
    NEXT_CALLS, REASON_MEASUREMENT_BASELINE_UNAVAILABLE, REASON_MEASUREMENT_PROGRAM_NOT_OFFERED,
    REASON_MEASUREMENT_SIDE_UNKNOWN, REASON_USER_STOPPED, SETUP_CALLS, CrossoverV2Refused,
)
from jasper.active_speaker.takes.round_inputs import PACKET_FILENAME, round_artifact_dir
from jasper.active_speaker.plan.programs import (
    PURPOSE_REAR, RUNNABLE_PROGRAMS, DriverNotOfferedError, LayoutNotOfferedError,
    PosesNameALayoutError, UnknownPresetError, available_presets, first_plan, near_field_drivers,
    trial_preset,
)
from jasper.active_speaker.plan.movers import MOVER_ARM, MOVER_CONFIRMED, MOVERS
from jasper.active_speaker.run.preflight import PreflightIssue, PreflightReport, preflight
from jasper.active_speaker.run.preflight_facts import context_refusal_evidence, read_preflight_facts
from jasper.active_speaker.run.preset_catalog import preset_catalog
from jasper.active_speaker.run.words import packet_lines, status_lines
from jasper.active_speaker.run.request import REQUEST_KEYS, RunRequest, resolve_plan, run_envelope, run_mover
from jasper.active_speaker.tune.apply.status import conductor_status
from jasper.active_speaker.tuning_calls import FIT_REAR, TUNE, program_call, tune_call
from jasper.active_speaker.run.wizard_client import (
    CSRF_PAGE_PATH, REASON_ANSWER_LOST, REASON_RUN_NOT_LIVE, REASON_WAIT_TIMEOUT, WizardClient, connection_args,
    error_of, wait_for_round,
)
from jasper.output.topology_store import load_output_topology
from jasper.identity.reader import CROSSOVER_PAGE_PATH, speaker_url
from jasper.platform.atomic_io import read_json_mapping
from jasper.platform.logging_setup import configure_logging

from ._refusal import (
    EXIT_REFUSED, EXIT_UNREADABLE, EXIT_WRITE_FAILED, NextCall, answer, answered, envelope, failed, speaker_refused,
)

VERBS = ("plan", "measure", "wait")
#: ``wait --stop`` ends a sounding run and reads none of the speaker's state: no guard stands in front of it.
STOP = "stop"
NO_STATE_VERBS = (STOP,)
#: An agent's shell call usually ends at about 120 s.
WAIT_TIMEOUT_S = 90.0
#: ``measure --mover arm`` keeps the arm until its run ends, at most this long.
ARM_TIMEOUT_S = 900.0
#: argparse reads a lone negative number as a value, but not a bearing list that starts with one.
_BEARINGS = re.compile(r"^-\d+(\.\d+)?(,[+-]?\d+(\.\d+)?)*$")
_RUN_FLAGS = ("program", "tune", "request", *REQUEST_KEYS[1:])
_PLAN: NextCall = ((TUNE, "plan"), "lists the runs this speaker can measure now")
_WAIT_NOW: NextCall = ((TUNE, "wait", "--timeout", "0"), "reads where the run stands")
#: The call after a retry when no answer came back.
_NO_SERVICE: NextCall = ((TUNE, "status"), "the measurement service does not answer; run jasper-doctor --probe if it stays so")
_NO_RUN = ("No run is live on this speaker. A run ends when it finishes or stops, and when the speaker's "
           "measurement service restarts.")


def _call(*words: str, why: str) -> dict[str, str]:
    """A ``jts-tune`` call as the speaker runs it, and why to make it."""
    return {"call": tune_call(*words, installed=True), "why": why}


def _run_words(args: argparse.Namespace) -> list[str]:
    """The options that state the run, as typed, so one call names the same run for another verb."""
    words = [word for key in _RUN_FLAGS if (value := getattr(args, key)) is not None
             for word in (f"--{key.replace('_', '-')}", str(value))]
    return [*words, *(["--attest-rig-clear"] if args.attest_rig_clear else [])]


def read_request(args: argparse.Namespace) -> tuple[dict[str, Any], RunRequest]:
    """The run as the CLI posts it, keyed by the flags' names, and as the session door reads it."""
    stated = {key: getattr(args, key) for key in REQUEST_KEYS if getattr(args, key) is not None}
    if stated and args.request:
        raise ValueError("a request document already states its run parameters")
    asked = json.loads(args.request) if args.request else stated
    return asked, RunRequest.from_mapping(asked)


def preflight_run(request: RunRequest) -> PreflightReport:
    """The plan the session door would resolve, judged on this speaker's own facts; nothing plays."""
    plan = resolve_plan(request, targets=lambda side: near_field_drivers(load_output_topology(), side))
    return preflight(plan, read_preflight_facts(plan, mover_available=arm_walk.mover_present(plan.mover)))


def _trial(args: argparse.Namespace) -> int | None:
    """Fold ``--tune`` into the run that trials it: the program its document states, beside base."""
    try:
        banked = find_banked_candidate(named_candidate_fingerprint(args.tune))
    except CandidateBankRefusal as exc:
        return failed(EXIT_REFUSED, exc.code, exc.detail, code=exc.code, evidence=exc.evidence)
    sections = sorted(name for name, source in banked.candidate.analysis.get("resolution", {}).items()
                      if source in ("document", "cleared"))
    selected = trial_preset(sections, args.mover, args.layout)
    if selected is None:
        return failed(EXIT_REFUSED, "trial_program_unknown", {}, code="trial_program_unknown",
                      evidence={"fingerprint": banked.fingerprint, "sections": sections},
                      next_call=((TUNE, "measure", "--program", "<program>", "--candidates", f"base,{banked.fingerprint}"),
                                 "names the program that measures this tune"))
    args.program, args.tune = selected.preset, None
    args.layout = args.layout or (None if args.poses else selected.layout)
    args.candidates = args.candidates or f"base,{banked.fingerprint}"
    return None


def _read(args: argparse.Namespace) -> tuple[dict[str, Any], RunRequest] | int:
    """The run the options state, or the refusal that names why they state none."""
    if args.tune and (refused := _trial(args)) is not None:
        return refused
    try:
        return read_request(args)
    except _SHAPE_ERRORS as exc:
        return _shape_refused(args, exc)


#: What a run's options raise when they state no run this speaker offers.
_SHAPE_ERRORS = (LayoutNotOfferedError, PosesNameALayoutError, DriverNotOfferedError, ValueError, OSError,
                 CrossoverV2FlowError)


def _shape_refused(args: argparse.Namespace, exc: Exception) -> int:
    if isinstance(exc, (LayoutNotOfferedError, PosesNameALayoutError, DriverNotOfferedError)):
        return failed(EXIT_REFUSED, exc.reason, exc.detail, code=exc.reason, next_call=_PLAN)
    if isinstance(exc, DriverSafetyProfileError):  # a stored driver row, which no option states
        return failed(EXIT_REFUSED, REASON_MEASUREMENT_BASELINE_UNAVAILABLE, str(exc))
    usage: NextCall = ((TUNE, args.verb, "--help"), "shows the options that state a run")
    # A program with no preset of its own is measured by its row's start run (ADR-0429, ADR-0431 §3).
    if isinstance(exc, UnknownPresetError) and exc.preset in RUNNABLE_PROGRAMS:
        start = first_plan(exc.preset)
        return failed(EXIT_REFUSED, "program_plan_shape_invalid", str(exc),
                      evidence={"program": exc.preset, "start": {"preset": start.preset, "layout": start.layout}},
                      next_call=[((TUNE, "plan", "--program", start.preset, "--layout", start.layout),
                                  f"{exc.preset} rides on the in-room round: plan its run"), usage])
    return failed(EXIT_REFUSED, getattr(exc, "reason", "program_plan_shape_invalid"), str(exc), next_call=usage)


def _short_preflight(report: PreflightReport) -> dict[str, Any]:
    spots = Counter(tuple(capture.pose) for capture in report.schedule)
    return {"issues": [{"code": issue.code, "detail": issue.detail, "blocking": issue.blocking} for issue in report.issues],
            "spots": [{"pose": list(pose), "captures": count} for pose, count in spots.items()],
            "price": dict(report.price), "spl_ceiling_db_spl": report.spl_ceiling_db_spl,
            "level": report.plan.level.to_dict()}


def _catalog_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """A preset at its default layout: what it measures, its spots and seconds, and whether it runs here."""
    layout = next(layout for layout in row["layouts"] if layout["layout"] == row["layout"])
    return {"preset": row["preset"], "measures": row["description"], "spots": len(layout["poses"]),
            "seconds": layout["seconds"],
            **({"ready": False, "reason": layout["refused"]} if layout["refused"] else {"ready": True}),
            **({"layouts": [one["layout"] for one in row["layouts"]]} if len(row["layouts"]) > 1 else {})}


def _plan_refused(issue: PreflightIssue, words: Sequence[str], evidence: Mapping[str, Any]) -> int:
    """The refusal of ``plan`` with ``words`` by the blocker ``issue``. Words this speaker cannot run lead to the list
    of runs, a run that must name its side to the same call with one; any other blocker is the person's to remove
    before the same call. The list itself leads to status."""
    action = issue.next_action["id"]
    next_call: NextCall = (
        ((TUNE, "status"), f"shows where tuning stands: {issue.code} blocks every run here") if not words else
        ((TUNE, "status"), "prints the whole id of each candidate") if action == "select_candidate" else
        ((TUNE, "plan", *words, "--side", issue.evidence["sides"][0]), "checks this run on one side")
        if issue.code == REASON_MEASUREMENT_SIDE_UNKNOWN
        and "side" not in evidence["parameters"] and "--request" not in words else
        _PLAN if action in ("review_plan", "split_walk") else ((TUNE, "plan", *words), "checks this run again"))
    return failed(EXIT_REFUSED, issue.code, issue.detail, code=issue.code, next_action=issue.next_action,
                  evidence={**issue.evidence, **evidence}, next_call=next_call)


def _cmd_catalog(args: argparse.Namespace) -> int:
    try:
        context = resolve_conductor_context(conductor_status())
    except CrossoverV2Refused as exc:
        return _plan_refused(PreflightIssue.from_code(exc.code or "measure_box_not_ready", str(exc)), (),
                             context_refusal_evidence(exc))
    except DriverSafetyProfileError as exc:
        return _shape_refused(args, exc)
    presets = preset_catalog(context)
    short = [_catalog_row(row) for row in presets]
    rows = presets if args.detail else [row for row in short if row.get("reason") != REASON_MEASUREMENT_PROGRAM_NOT_OFFERED]
    action = setup_steps.load_commissioning_view(review=False).get("next_action") or {}
    ready = next((row["preset"] for row in short if row["ready"]), None)
    words: tuple[str, ...]
    if action.get("id") == "run_program":
        words, why = FIT_REAR if action["program"] == PURPOSE_REAR else (
            ("plan", "--program", action["program"]), f"{action['label']} ({action['reason_code']})")
    elif ready:
        words, why = ("plan", "--program", ready), "the preflight and price of one run"
    else:
        words, why = ("plan", "--detail"), "each preset's layouts and why it is blocked"
    return answer("plan", schema=ANSWER_SCHEMAS["plan"], subject={}, parameters={"detail": args.detail},
                  line=f"{len(rows)} presets", presets=rows, next=[_call(*words, why=why)])


def _cmd_plan(args: argparse.Namespace) -> int:
    words = _run_words(args)
    if not words:
        return _cmd_catalog(args)
    read = _read(args)
    if isinstance(read, int):
        return read
    try:
        report = preflight_run(read[1])
    except _SHAPE_ERRORS as exc:
        return _shape_refused(args, exc)
    subject, parameters = run_envelope(report.plan)
    short = _short_preflight(report)
    if report.blocking:
        return _plan_refused(report.blocking_issue, words, {"subject": subject, "parameters": parameters, **short})
    return answer("plan", schema=ANSWER_SCHEMAS["plan --program"], subject=subject, parameters=parameters, line="",
                  **(report.to_dict() if args.detail else short), next=[_call("measure", *words, why="starts this run")])


def _refused(http: int, reason: str, payload: Any, next_call: NextCall, retry: tuple[str, ...] = ()) -> int:
    """The speaker's refusal of a call; a run that is gone names the plan next. With ``http`` 0 no answer came back,
    so nothing was refused."""
    if http == 0:
        return failed(EXIT_UNREADABLE, REASON_ANSWER_LOST, {}, next_call=[next_call, _NO_SERVICE],
                      evidence={"http": http, **({"error": payload} if isinstance(payload, str) else {})})
    error = error_of(payload)
    code = error.get("code") if isinstance(error, dict) else None
    if code == REASON_RUN_NOT_LIVE:
        return failed(EXIT_REFUSED, REASON_RUN_NOT_LIVE, _NO_RUN, code=REASON_RUN_NOT_LIVE, next_call=_PLAN)
    if code == "capture_slot_busy":  # another run is live, which no plan shows
        next_call = _WAIT_NOW
    return speaker_refused(EXIT_REFUSED, reason, payload, retry=retry, next_call=next_call, evidence={"http": http})


def _person_next(mover: str | None, spot: int) -> list[dict[str, str]]:
    """The calls for a run that waits for the person at ``spot``: this CLI confirms a ``confirmed`` mover's
    placement; a ``human`` mover confirms it on the speaker's page."""
    confirm = (_call("wait", "--placed", "--pose", str(spot), why=f"after the person put the microphone at spot {spot}")
               if mover == MOVER_CONFIRMED else
               _call("wait", why=f"waits while the person confirms spot {spot} on the speaker's page"))
    return [confirm, _call("wait", "--stop", why="ends the run")]


def _prompt(screen: Any) -> dict[str, str]:
    """A placement prompt's plain words."""
    screen = screen if isinstance(screen, Mapping) else {}
    return {key: str(screen[key]) for key in ("progress", "title", "body") if screen.get(key)}


def _cmd_measure(client: WizardClient, args: argparse.Namespace) -> int:
    """Post the run as a request; the session door resolves, admits and stages it, as it does the page's (#5737)."""
    words = _run_words(args)
    plan_call: NextCall = ((TUNE, "plan", *words), "shows why this run cannot start")
    read = _read(args)
    if isinstance(read, int):
        return read
    asked, request = read
    try:
        mover = run_mover(request)
    except _SHAPE_ERRORS as exc:
        return _shape_refused(args, exc)
    http, payload = client.open_session(asked, attest_rig_clear=args.attest_rig_clear)
    if http != 200:
        return _refused(http, "run_refused", payload, _WAIT_NOW if http == 0 else plan_call, (TUNE, "measure", *words))
    capture = payload.get("capture", payload) if isinstance(payload, dict) else None
    run_id = capture.get("session_id") if isinstance(capture, dict) else None
    if not isinstance(capture, dict) or not isinstance(run_id, str) or not run_id:
        return failed(EXIT_UNREADABLE, "run_answer_invalid", {}, next_call=_WAIT_NOW)
    if mover == MOVER_ARM:
        configure_logging()
        arm_walk.install_park_on_signals()
        with arm_walk.RunOwnedArm(
            arm_walk.TurntableMover(),
            arm_walk.LoopbackSession(host_header=args.hostname, base_url=args.base_url),
            arm_walk.WalkConfig(),
        ) as arm:
            return _wait(client, args, run_id=run_id, timeout_s=ARM_TIMEOUT_S, finish_arm=arm.finish)
    staged = payload.get("staged") if isinstance(payload, dict) else None
    if not isinstance(staged, dict) or not {"subject", "parameters", "schedule"} <= staged.keys():
        return failed(EXIT_UNREADABLE, "run_answer_invalid", {}, next_call=_WAIT_NOW)
    schedule = staged["schedule"]
    per_spot = list(Counter(json.dumps(row["pose"]) for row in schedule.get("schedule", ())).values())
    return answer("measure", schema=ANSWER_SCHEMAS["measure"], subject=staged["subject"],
                  parameters=staged["parameters"], line="Run ready; place the microphone to start.",
                  state="needs_person", spot=1, spots=len(per_spot), captures_per_spot=per_spot,
                  seconds=(schedule.get("price") or {}).get("seconds"), prompt=_prompt(capture.get("first_prompt")),
                  link=speaker_url(CROSSOVER_PAGE_PATH), next=_person_next(mover, 1))


def _round_session_dir(capture_id: str) -> str:
    found = ""
    try:
        for bundle in sessions_dir().iterdir():
            if not (bundle / "info.json").is_file():
                continue
            round_dir, _ = round_artifact_dir(bundle)
            if round_dir is not None and round_dir.name == capture_id:
                if found:
                    return ""
                found = str(bundle)
    except OSError:
        return ""
    return found


def _live(args: argparse.Namespace, result: Mapping[str, Any]) -> int:
    """A run that still runs: it waits for the person, or it plays."""
    pending = result.get("pending") or {}
    spot = int(result.get("pose") or 1)
    fields: dict[str, Any] = {"spot": spot, "spots": result.get("poses"),
                              **({"fault": result["code"]} if result.get("code") else {})}
    if pending:
        fields |= {"state": "needs_person", "prompt": _prompt(pending.get("prompt")),
                   "link": speaker_url(CROSSOVER_PAGE_PATH), "next": _person_next(pending.get("mover"), spot)}
    else:
        fields |= {"state": "running", "progress": status_lines(result),
                   "next": [_call("wait", why="waits for the run or the person")]}
    return answer(args.verb, schema=ANSWER_SCHEMAS["wait"], subject={}, parameters={}, line="", **fields)


def _end(reason: Any) -> str:
    """How a run that did not measure all it planned ended: the person stopped it, or a stop or fault did."""
    return "stopped" if reason == REASON_USER_STOPPED else "failed"


def _ended_next(code: Any) -> dict[str, str]:
    """The call after a run that ended before it captured: its code's setup call or own next, else a new plan."""
    if (setup := SETUP_CALLS.get(str(code))) is not None:
        return {"call": program_call(*setup.words, installed=True), "why": setup.why,
                **({"person": setup.person} if setup.person else {})}
    words, why = NEXT_CALLS.get(str(code), ((TUNE, "plan"), "plans a new run"))
    return {"call": program_call(*words, installed=True), "why": why}


def _wait(client: WizardClient, args: argparse.Namespace, *, timeout_s: float, run_id: str | None = None,
          finish_arm: Callable[[], dict[str, Any]] = lambda: {}) -> int:
    previous_lines: list[str] = []

    def show_progress(progress: Mapping[str, Any]) -> None:
        nonlocal previous_lines
        lines = status_lines(progress, pending=bool(progress.get("pending")))
        if lines != previous_lines:
            print("\n".join(lines), file=sys.stderr)
            previous_lines = lines

    result = wait_for_round(client, run_id=run_id, timeout_s=timeout_s, on_progress=show_progress)
    arm = finish_arm()
    if arm.get("arm", {}).get("exit") == "arm_park_unconfirmed":
        return failed(EXIT_UNREADABLE, "arm_park_unconfirmed", {}, code="arm_park_unconfirmed", evidence=arm,
                      next_call=_WAIT_NOW)
    session_dir = ""
    if result["status"] in ("lost", "failed"):
        code = str(result["reason"])
        # A restart of the service drops the run, not the session it had begun to bank.
        cut = rounds_bank.cut_bundle() if code == REASON_RUN_NOT_LIVE and run_id is None else None
        if cut is None:
            return failed(EXIT_UNREADABLE if result["status"] == "lost" else EXIT_REFUSED, code,
                          _NO_RUN if code == REASON_RUN_NOT_LIVE else {}, code=code,
                          next_call=_PLAN if code == REASON_RUN_NOT_LIVE else
                          [_WAIT_NOW, _NO_SERVICE] if code == REASON_ANSWER_LOST else _WAIT_NOW)
        session_dir, result = str(cut), {}
    elif result["status"] != "terminal":
        if arm:
            return failed(EXIT_UNREADABLE, REASON_WAIT_TIMEOUT, {}, evidence=arm,
                          next_call=((TUNE, "wait", "--stop"), "ends the run the arm no longer walks"))
        return _live(args, result)
    if result.get("captured") is False:
        return answer(args.verb, schema=ANSWER_SCHEMAS["wait"], subject={}, parameters={}, line="",
                      state=_end(result.get("code")), reason=result.get("code"), **arm,
                      next=[_ended_next(result.get("code"))])
    session_dir = session_dir or _round_session_dir(str(result["run_id"]))
    if not session_dir:
        return failed(EXIT_UNREADABLE, "capture_bundle_unavailable", {}, evidence=arm, next_call=_WAIT_NOW)
    banked, error = rounds_bank.finish_round(Path(session_dir))
    if banked is None:
        known = error if isinstance(error, rounds_bank.RoundBankError) else None
        return failed(EXIT_REFUSED if known else EXIT_WRITE_FAILED, known.reason if known else "write_failed", str(error),
                      evidence=arm, next_call=((TUNE, "wait", "--timeout", "0"), "banks the round again"))
    coverage = packet_lines(str(banked.path))
    round_id = banked.path.name
    found = rounds_packet.wait_answer(banked, result, verbose=getattr(args, "detail", False))
    done = found.get("result") == "complete"
    first = rounds_status.first_calls(read_json_mapping(banked.path / PACKET_FILENAME) or {}, round_id)
    again = [] if done or not found.get("preset") else [_call("plan", "--program", found["preset"], why="plans this run again")]
    return answered(envelope(args.verb, schema=ANSWER_SCHEMAS["wait"], subject={"round_id": round_id}, parameters={},
                             state="done" if done else _end(found.get("reason")), **found, **arm, next=[*first, *again]),
                    "\n".join([f"Run banked at {banked.path}", *([] if coverage == previous_lines else coverage)]),
                    sort_keys=False)


def _cmd_wait(client: WizardClient, args: argparse.Namespace) -> int:
    if args.command == STOP:
        http, payload = client.stop(None)
        if http != 200:
            return _refused(http, "stop_refused", payload, ((TUNE, "wait", "--stop"), "stops the run again"))
    elif args.placed:
        http, payload = client.placed(None, args.pose)
        if http != 200:
            return _refused(http, "placement_refused", payload, _WAIT_NOW)
    return _wait(client, args, timeout_s=args.timeout)


def _timeout(value: str) -> float:
    result = float(value)
    if not math.isfinite(result) or result < 0:
        raise argparse.ArgumentTypeError("timeout must be finite and nonnegative")
    return result


def add_parsers(sub: argparse._SubParsersAction) -> None:
    host = argparse.ArgumentParser(add_help=False)
    connection_args(host)
    run = argparse.ArgumentParser(add_help=False)
    named = run.add_mutually_exclusive_group()
    named.add_argument("--program", help=f"a preset ({', '.join(available_presets())}); a program name runs its "
                       "first preset")
    named.add_argument("--tune", help="a banked tune's id, or a unique start of it: trial it with the program its "
                       "document states, beside base")
    run.add_argument("--request", help="the run as a JSON object keyed by the plan-building flags' names "
                     "(program, layout, poses, driver, side, candidates, repeats, mover, level_db); used without them")
    poses = run.add_mutually_exclusive_group()
    poses.add_argument("--poses", help="comma-separated bearings in degrees, or a JSON list of poses")
    poses.add_argument("--layout", help="a named layout the preset offers")
    run.add_argument("--driver", help="play only this output (woofer, woofer:rear) at the preset's poses for its role")
    run.add_argument("--side", help="play only this side (left, right) of a speaker with two sides: a driver's pose "
                     "or a branch pair (ADR-0482)")
    run.add_argument("--candidates", help="comma-separated fingerprints (or base); supplied means trial")
    run.add_argument("--repeats", type=int, help="takes per pose and configuration")
    run.add_argument("--mover", choices=MOVERS, help="who moves the microphone; arm blocks until the run ends")
    run.add_argument("--level-db", type=float, help="the most the run's fader may be, in dB; the run still finds "
                     "its own level with a probe")
    run.add_argument("--attest-rig-clear", action="store_true",
                     help="state that the arm's full sweep path is clear for this run")
    plan = sub.add_parser("plan", parents=[run])
    plan.add_argument("--detail", action="store_true", help="the full preset records, or the full preflight report")
    measure = sub.add_parser("measure", parents=[run, host])
    for verb in (plan, measure):
        # A bearing list that starts with a negative bearing is a value, not an option.
        verb._negative_number_matcher = _BEARINGS
    wait = sub.add_parser("wait", parents=[host])
    action = wait.add_mutually_exclusive_group()
    action.add_argument("--placed", action="store_true", help="the microphone is at the spot the run asks for; then wait")
    action.add_argument("--stop", dest="command", action="store_const", const=STOP, help="stop the run; then wait")
    wait.add_argument("--pose", type=int, help="with --placed: refuse unless the run waits at this spot")
    wait.add_argument("--timeout", type=_timeout, default=WAIT_TIMEOUT_S,
                      help=f"wait limit in seconds (default {WAIT_TIMEOUT_S:g}); 0 answers at once")
    wait.add_argument("--detail", action="store_true", help="a banked round's view results")
    for parser, function in ((plan, None), (measure, _cmd_measure), (wait, _cmd_wait)):
        parser.set_defaults(command=parser.prog.split()[-1], func=function)


def run(args: argparse.Namespace) -> int:
    if args.verb == "plan":
        return _cmd_plan(args)
    client = WizardClient(host_header=args.hostname, base_url=args.base_url, csrf_page_path=CSRF_PAGE_PATH)
    return int(args.func(client, args))
