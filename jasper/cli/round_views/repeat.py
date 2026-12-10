# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Mark-take repeatability: one set's repeated takes, or each driver's mark
takes within and between rounds, on the fit's own statistic (ADR-0341)."""

from __future__ import annotations

import argparse
from itertools import combinations, product
from pathlib import Path
from typing import Any, Mapping

from jasper.active_speaker.crossover_v2.round_inputs import SetTakes, with_records
from jasper.active_speaker.round_verdicts import common_measured_band, held_pairs, mark_takes, pair_spread
from jasper.active_speaker.run_manifest import view_sets
from jasper.platform.json_fields import finite_float
from jasper.active_speaker.repeat_floor import derive_repeat_floor, metric_summaries
from jasper.audio_measurement.evidence_reasons import REASON_NO_SHARED_MARK_TAKES
from jasper.cli._refusal import EXIT_UNREADABLE, stage

from ._common import (
    ARTIFACT_BY_VIEW, CATALOG, PROG,
    _ROUND_DIR_HELP,
    _ROUND_DIR_METAVAR, _ROUND_TOOL_ERRORS, _write,
    answer, calibration_id, read_run_manifest, resolve_set, round_inputs, RoundSetRefused, RoundViewsError,
    default_out, subject,
)

def _cmd_repeat_set(args: argparse.Namespace) -> int:
    if len(args.round_dirs) != 1:
        raise RoundViewsError("repeat --set needs one round")
    inputs = round_inputs(Path(args.round_dirs[0]))
    selected = resolve_set(inputs, args.set).with_records(inputs.session_dir)
    takes = selected.on_axis
    if len(takes) < 2:
        raise RoundViewsError("repeat needs two selected takes at the mark")
    if any(take["pose"] != takes[0]["pose"] for take in takes):
        raise RoundViewsError("repeat needs one fixed microphone pose")
    take_values: dict[str, list[float]] = {}
    trims: dict[str, list[float]] = {}
    for take in takes:
        analysis = take.get("analysis")
        if not isinstance(analysis, dict) or not isinstance(analysis.get("trim_db"), dict):
            raise RoundViewsError("take analysis is unavailable")
        polarity = {"normal": 1.0, "inverted": -1.0}.get(str(analysis.get("polarity")))
        for target, values in ((take_values, {"delay_us": analysis.get("delay_us"), "polarity": polarity,
                                              "ripple_db": analysis.get("predicted_ripple_db")}),
                               (trims, analysis["trim_db"])):
            for metric, value in values.items():
                number = finite_float(value)
                if number is None and metric == "delay_us" and value is None:
                    continue  # no measured timing on this take (ADR-0464)
                if number is None:
                    raise RoundViewsError(f"take analysis lacks {metric}")
                target.setdefault(metric, []).append(number)
    take_values = {metric: values for metric, values in take_values.items() if len(values) == len(takes)}
    if not trims or any(len(values) != len(takes) for values in trims.values()):
        raise RoundViewsError("takes have different driver roles")
    samples = {**take_values, **{f"{role}_trim_db": values for role, values in trims.items()}}
    floor = derive_repeat_floor(samples=samples, units={"delay_us": "us", "polarity": "sign"},
                                rounds=[{"take_id": take["take_id"]} for take in takes])
    summaries = metric_summaries(samples)
    held = mark_takes(selected, selected.role)
    band = common_measured_band(held, selected.role)
    marks = {"band_hz": band, **pair_spread(held_pairs(held), band, selected.role)}
    payload = {"set_id": selected.set_id, "take_ids": [take["take_id"] for take in takes],
               "take": {metric: summaries[metric] for metric in take_values},
               "roles": {role: {"trim_db": summaries[f"{role}_trim_db"]} for role in trims},
               "floor": floor, "mark_pairs": marks}
    spec = CATALOG[f"{PROG} repeat --set"]
    written = _write(payload, args.out, default_out(inputs, Path(args.round_dirs[0]), spec.artifact, selected.set_id),
                     schema=spec.schema)
    return answer(args.command, schema=spec.schema, subject=subject(inputs, selected, take_ids=payload["take_ids"]),
                  parameters={"band_hz": band, "calibration_id": calibration_id(selected.capture_basis.get("capture_calibration"))}, out=written,
                  line=f"repeat: {len(takes)} takes; mark spread {_db(marks)}", **payload)


def _db(spread: Mapping[str, Any]) -> str:
    value = spread["repeat_spread_db"]
    return f"{value:.2f} dB" if value is not None else str(spread["reason"])


def _cmd_repeat_rounds(args: argparse.Namespace) -> int:
    if len(args.round_dirs) < 2:
        raise RoundViewsError("repeat needs --set with one round, or two or more rounds")
    rounds = [(Path(path), stage(EXIT_UNREADABLE, _ROUND_TOOL_ERRORS, round_inputs, Path(path)))
              for path in args.round_dirs]
    marks: dict[tuple[Any, Any], list[tuple[int, str, list[Mapping[str, Any]]]]] = {}
    for index, (_path, inputs) in enumerate(rounds):
        for row in view_sets(with_records(inputs.session_dir, read_run_manifest(inputs))):
            basis = row["capture_basis"]
            takes = mark_takes(SetTakes.from_row(row), basis.get("role"))
            if takes:
                marks.setdefault((basis.get("side"), basis.get("role")), []).append((index, row["set_id"], takes))
    drivers = []
    for (side, role), sets in marks.items():
        band = common_measured_band([take for *_, takes in sets for take in takes], role)
        drivers.append({
            "side": side, "role": role, "band_hz": band,
            "within": [{"round": index, "set_id": set_id, "take_ids": [take["take_id"] for take in takes],
                        **pair_spread(held_pairs(takes), band, role)} for index, set_id, takes in sets],
            "between": [{"rounds": [a[0], b[0]], "set_ids": [a[1], b[1]],
                         **pair_spread(list(product(a[2], b[2])), band, role)}
                        for a, b in combinations(sets, 2) if a[0] != b[0]],
        })
    names = [str(path) for path, _ in rounds]
    if not any(driver["between"] for driver in drivers):
        raise RoundSetRefused(REASON_NO_SHARED_MARK_TAKES, rounds=names, drivers=[
            {"side": driver["side"], "role": driver["role"], "rounds": [row["round"] for row in driver["within"]]}
            for driver in drivers])
    spec = ARTIFACT_BY_VIEW[args.command]
    written = _write({"rounds": names, "drivers": drivers}, args.out,
                     default_out(rounds[0][1], rounds[0][0], spec.artifact), schema=spec.schema)
    keys = ("repeat_spread_db", "n_pairs", "reason")
    return answer(
        args.command, schema=spec.schema, subject=[subject(inputs) for _, inputs in rounds], parameters={},
        out=written, rounds=names, drivers=[
            {"side": driver["side"], "role": driver["role"], "band_hz": driver["band_hz"],
             "within": [{"round": row["round"], **{key: row[key] for key in keys}} for row in driver["within"]],
             "between": [{"rounds": row["rounds"], **{key: row[key] for key in keys}} for row in driver["between"]]}
            for driver in drivers],
        line=f"repeat: {len(names)} rounds; " + "; ".join(
            f"{driver['role']} within {', '.join(_db(row) for row in driver['within'])}, "
            f"between {', '.join(_db(row) for row in driver['between']) or 'none'}" for driver in drivers),
    )


def _cmd_repeat(args: argparse.Namespace) -> int:
    return _cmd_repeat_set(args) if args.set is not None else _cmd_repeat_rounds(args)


def add_parser(sub: argparse._SubParsersAction) -> None:
    repeat = sub.add_parser(
        "repeat", help="mark-take spread: one set with --set, otherwise each driver within and between rounds",
    )
    repeat.add_argument("--round", dest="round_dirs", nargs="+", required=True, metavar=_ROUND_DIR_METAVAR,
        help=f"one with --set, otherwise two or more: {_ROUND_DIR_HELP}",
    )
    repeat.add_argument("--set", help="manifest set of repeated Speaker takes")
    repeat.add_argument("--out", default=None, help="write the result here")
    repeat.set_defaults(func=_cmd_repeat)
