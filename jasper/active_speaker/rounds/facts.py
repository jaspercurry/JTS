# SPDX-FileCopyrightText: 2026 Jasper Curry
# SPDX-License-Identifier: Apache-2.0

"""A banked round's measured facts, one stage at a time, selected from its stored packet (ADR-0460).

It computes nothing the packet already holds: :func:`~.packet.write_round_packet` computes; this module
selects and names. The one fit it runs is each bass take's sealed-box alignment, the one ``fit bass`` reads;
a room's features are read from its stored median by their owner. A fact the packet does not hold is listed in
``missing`` with the call that gives it.
"""

from __future__ import annotations

from datetime import datetime, timezone
from functools import partial
from types import MappingProxyType
from typing import Any, Callable, Mapping, Sequence

from jasper.active_speaker.bass.fit import SEALED, take_alignment
from jasper.active_speaker.crossover.alignment_evidence import commissioning_alignment, timing_numbers
from jasper.active_speaker.plan.programs import (
    PURPOSE_BASS, PURPOSE_REAR, PURPOSE_ROOM, PURPOSE_SPEAKER, prescription_sections, run_purpose,
)
from jasper.active_speaker.room.analysis import RoomMedian, median_features
from jasper.active_speaker.room.limits import BOOST_ADMISSION_BARS
from jasper.active_speaker.room.prescription import RoomPrescriptionRefused, read_room_median
from jasper.active_speaker.takes.round_inputs import default_take
from jasper.active_speaker.tuning_calls import tune_call
from jasper.audio_measurement.evidence_reasons import REASON_UNREADABLE, EvidenceUnavailable
from jasper.bass_extension.dynamic import LINKWITZ_Q_MAX

#: The stages ``facts`` reads, in tuning order.
STAGES = (PURPOSE_SPEAKER, PURPOSE_REAR, PURPOSE_BASS, PURPOSE_ROOM)
#: Characters of a set or candidate id the short answer prints: a unique start every view accepts.
SHORT_ID_CHARS = 12
#: Decimal places of a number in the short answer: 0.01 dB and 0.01 Hz.
_PLACES = 2
#: Points of a bass take's response the short answer prints.
_BASS_POINTS = 10
#: The bass block's advisory: the box is not the sealed box the fit's model describes.
BASS_FIT_ASSUMES_SEALED = "bass_fit_assumes_sealed"
#: Features of a room median the short answer prints, largest first.
_ROOM_FEATURES = 8
_FEATURE_COLUMNS = ("hz", "db", "width_octaves", "seats", "spread_db", "boost")

#: A stage reader's facts, default, missing facts and the one view to call next (``None`` when none helps).
_Read = tuple[Any, Any, list[Any], "dict[str, str] | None"]


class StageNotHeld(ValueError):
    """The round holds no facts of ``stage``; ``held`` names the stages it does hold."""

    def __init__(self, stage: str | None, held: Sequence[str]) -> None:
        super().__init__(stage)
        self.stage, self.held = stage, tuple(held)


def _own_stage(packet: Mapping[str, Any]) -> str | None:
    try:
        return run_purpose(packet.get("preset"))
    except ValueError:
        return None


def held_stages(packet: Mapping[str, Any]) -> tuple[str, ...]:
    """The round's own stage, then room and bass when it carries their views (an in-room round carries both)."""
    carried = (name for name in (PURPOSE_ROOM, PURPOSE_BASS) if packet.get(name))
    return tuple(name for name in dict.fromkeys((_own_stage(packet), *carried)) if name in STAGES)


def round_facts(
    packet: Mapping[str, Any], *, banked_at: float | None, stage: str | None = None, detail: bool = False,
    unviewed: Mapping[str, str] = MappingProxyType({}), fit_stages: Sequence[str] = (),
    enclosures: Mapping[str, str] = MappingProxyType({}), measured_at: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """The short answer for one stage of a banked round's ``packet``; ``detail`` adds the stage's stored slice.

    With no ``stage``, the round's own stage. Raises :class:`StageNotHeld` for a stage the round does not hold.
    ``unviewed`` maps each set no view takes (a timing set, a level probe) to the manifest's word for it: the
    answer names that word, never the set's id, so every id it prints is one a view accepts. A stage whose first
    section is in ``fit_stages`` (those ``jts-tune fit`` fits) names its fit call first, unless ``missing`` names it.
    ``enclosures`` maps each target the bass extension boosts to its declared box
    (:func:`~jasper.active_speaker.bass.fit.bass_enclosures`).
    A speaker stage prints ``measured_at``, the crossover its round was measured with, when one is given; it names
    ``fit topology`` when ``fit_stages`` holds it, else ``schema topology``.
    """
    held = held_stages(packet)
    stage = stage or _own_stage(packet)
    if stage not in held:
        raise StageNotHeld(stage, held)
    round_id = str(packet["round_id"])
    reader = partial(_bass, enclosures=enclosures) if stage == PURPOSE_BASS else _STAGE_READERS[stage]
    facts, default, missing, view = reader(packet, round_id, unviewed)
    section = prescription_sections(stage)[0]
    fit = [_fit_call(packet, section, round_id)] if section in fit_stages else []
    # The bass target is chosen before a room fit is accepted (reference/bass.md).
    if stage == PURPOSE_ROOM and PURPOSE_BASS in fit_stages and any(entry.get("takes") for entry in packet.get("bass") or ()):
        fit.insert(0, _fit_call(packet, PURPOSE_BASS, round_id))
    answer: dict[str, Any] = {
        "round": _header(packet, banked_at), "applied": _applied(packet.get("applied") or {}),
        **({"measured_at": dict(measured_at)} if measured_at and stage == PURPOSE_SPEAKER else {}),
        "sets": [_set_row(group) for group in packet.get("sets") or () if group.get("set_id") not in unviewed],
        "stage": stage, "facts": facts, **({"default": default} if default else {}), "missing": missing,
        "next": [*(one for one in fit if one["call"] not in {row.get("call") for row in missing}),
                 _call("schema", section, "--round", round_id,
                       why=f"prints what the {section} section may hold, its bounds read on this round"),
                 *(([_call("fit", "topology", "--round", round_id, why="prices each crossover corner from this round")]
                    if "topology" in fit_stages else
                    [_call("schema", "topology", "--round", round_id,
                           why="the crossover bounds; no corner to price")])
                   if stage == PURPOSE_SPEAKER else []),
                 *([view] if view else [])],
    }
    if detail:
        answer["detail"] = _detail(packet, stage)
    return answer


def _fit_call(packet: Mapping[str, Any], section: str, round_id: str) -> dict[str, str]:
    """The section's fit call; for a driver or room section that no kept take can feed, the measurement the fit's
    own refusal names instead."""
    fed = {"driver": any(series.get("selected") and series.get("role") not in (None, "summed")
                         for series in packet.get("series") or ()),
           PURPOSE_ROOM: bool(packet.get("room"))}
    if not fed.get(section, True):
        return _call("plan", "--program", str(packet.get("preset")), why=f"measures a {section} take the fit can use")
    return _call("fit", section, "--round", round_id, why="prices bass extension from the box fit" if section == PURPOSE_BASS
                 else f"fits {section} filters to the default brief")


def _n(value: Any) -> Any:
    return round(value, _PLACES) if isinstance(value, float) else value


def _rounded(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: _rounded(one) for key, one in value.items()}
    return [_rounded(one) for one in value] if isinstance(value, list) else _n(value)


def _short(value: Any) -> Any:
    return value[:SHORT_ID_CHARS] if isinstance(value, str) else value


def _call(*words: str, why: str) -> dict[str, str]:
    return {"call": tune_call(*words, installed=True), "why": why}


def _missing(fact: str, why: str, call: dict[str, str]) -> dict[str, str]:
    return {"fact": fact, "why": why, "call": call["call"]}


def _header(packet: Mapping[str, Any], banked_at: float | None) -> dict[str, Any]:
    at = datetime.fromtimestamp(banked_at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if banked_at else None
    return {"id": packet.get("round_id"), "program": packet.get("preset"), "layout": packet.get("layout"),
            "banked_at": at, "result": packet.get("result"),
            **({"reason": packet["reason"]} if packet.get("reason") else {})}


def _applied(applied: Mapping[str, Any]) -> dict[str, Any]:
    return {"tune": applied.get("candidate"), "layers": [name for name, on in (applied.get("layers") or {}).items() if on]}


def _set_ref(set_id: Any, unviewed: Mapping[str, str], take_id: Any = None) -> dict[str, Any]:
    """Where facts come from: the set's short id and the take's id, or only the manifest's word for a set no view
    takes, since every view refuses its ids."""
    if set_id in unviewed:
        return {"scope": unviewed[set_id]}
    return {"set": _short(set_id), **({"take": take_id} if take_id is not None else {})}


def _viewed_takes(packet: Mapping[str, Any], unviewed: Mapping[str, str]) -> set[Any]:
    return {take.get("take_id") for group in packet.get("sets") or () if group.get("set_id") not in unviewed
            for take in group.get("takes") or ()}


def _set_row(group: Mapping[str, Any]) -> dict[str, Any]:
    takes = group.get("takes") or ()
    return {"id": _short(group.get("set_id")), "role": next((take.get("role") for take in takes), None),
            "base": bool(group.get("base")), "candidate": _short(group.get("candidate_id")),
            "kept": sum(bool(take.get("selected")) for take in takes), "takes": len(takes)}


def _stat(row: Mapping[str, Any] | None) -> Any:
    """A series statistic's value; ``None`` below the trusted floor, where it is not the speaker's."""
    return None if not row or row.get("below_trusted_floor") else _n(row.get("value"))


def _weakest_snr(packet: Mapping[str, Any], role: str) -> dict[str, Any]:
    """The lowest of the role's per-capture SNRs, with its verdict; the pilot's when no sweep SNR was banked."""
    captures = ((packet.get("evidence") or {}).get("capture_snr") or {}).get("captures") or ()
    for kind in ("snr", "pilot_snr"):
        rows = [(snr[f"{role}_{kind}_db"], snr.get(f"{role}_{kind}_verdict")) for capture in captures
                if isinstance(snr := capture.get("snr"), Mapping) and isinstance(snr.get(f"{role}_{kind}_db"), (int, float))]
        if rows:
            value, verdict = min(rows, key=lambda row: row[0])
            return {f"weakest_{kind}_db": _n(value), **({"snr_verdict": verdict} if verdict else {})}
    return {}


def _speaker(packet: Mapping[str, Any], round_id: str, unviewed: Mapping[str, str]) -> _Read:
    kept: dict[str, list[Mapping[str, Any]]] = {}
    for series in packet.get("series") or ():
        if series.get("selected") and series.get("role"):
            kept.setdefault(series["role"], []).append(series)
    fits: dict[str, list[Mapping[str, Any]]] = {}
    for fit in packet.get("fits") or ():
        fits.setdefault(fit["role"], []).append(fit)
    roles: dict[str, Any] = {}
    default: dict[str, Any] = {}
    viewed = _viewed_takes(packet, unviewed)
    taken: dict[str, Any] = {}
    # The default take is the base set's, as the run marks it; a trial's set is read only when named.
    based = {group.get("set_id") for group in packet.get("sets") or () if group.get("base")}
    for role, rows in kept.items():
        taken[role] = (default_take([one for one in rows if one.get("set_id") in based] or rows) or {}).get("take_id")
        mine = [one for one in rows if one.get("take_id") == taken[role]]
        row = next((one for one in mine if one.get("window") == "gated"), mine[0])
        stats = row.get("stats") or {}
        flatness = stats.get("flatness_rms_db") or {}
        roles[role] = {
            **_set_ref(row.get("set_id"), unviewed, row.get("take_id")), "window": row.get("window"),
            "takes_kept": len({one.get("take_id") for one in rows}),
            "trusted_floor_hz": _n(row.get("trusted_floor_hz")), "gate_ms": _n(row.get("gate_window_ms")),
            "band_means_db": {hz: _n(band["value"]) for hz, band in (stats.get("band_means_db") or {}).items()
                              if band.get("value") is not None and not band.get("below_trusted_floor")},
            "tilt_db_per_decade": _stat(stats.get("tilt_db_per_decade")),
            "flatness_rms_db": _stat(flatness), "flatness_band_hz": [_n(hz) for hz in flatness.get("band_hz") or ()],
            **_weakest_snr(packet, role),
        }
    for role, rows in fits.items():
        fit = next((one for one in rows if one.get("take_id") == taken.get(role)), None) or default_take(rows) or rows[0]
        verdict = fit.get("verdict") or {}
        spread = fit.get("crossover_band_spread")
        roles.setdefault(role, {}).update({
            **({"repeat_spread_db": _n(verdict["repeat_spread_db"])} if verdict.get("repeat_spread_db") is not None
               else {}),
            **({"repeat_spread_reason": verdict["reason"]} if verdict.get("reason") else {}),
            **({"crossover_band_spread_db": {label: _n(band.get("sigma_db")) for label, band in spread.items()}}
               if isinstance(spread, Mapping) else
               {"crossover_band_spread_reason": fit.get("crossover_band_spread_reason")}),
        })
        filters = fit.get("filters")
        default[role] = {
            **({"take": fit.get("take_id")} if fit.get("take_id") in viewed else {}), "fits": len(rows),
            "filters": len(filters) if isinstance(filters, list) else None,
            "residual_rms_db": _n(fit.get("residual_rms_db")), "residual_max_db": _n(fit.get("residual_max_db")),
            "position_spread_db": _n(fit.get("position_spread_db")),
            "trim_db": _n((fit.get("resolved_trim_db") or {}).get(role)),
            **({"reason": fit["reason_summary"]} if filters is None and fit.get("reason_summary") else {}),
        }
    verdict = packet.get("alignment_verdict") or {}
    timing = timing_numbers(commissioning_alignment(packet.get("alignment") or ()), verdict.get("saved"))
    facts = {"roles": roles, "timing": {
        **{key: _rounded(timing.get(key)) for key in ("fit", "saved", "difference_us", "verdict", "reason")},
        **({"verification": verdict["verification"].get("status")} if verdict.get("verification") else {}),
        **({"next_action": packet["next_action"].get("label")} if packet.get("next_action") else {}),
    }}
    missing = []
    unkept = sorted({take.get("role") for group in packet.get("sets") or () for take in group.get("takes") or ()
                     if take.get("role")} - set(kept))
    replan = _call("plan", "--program", str(packet.get("preset")), why="plans this run again")
    if unkept:
        missing.append(_missing(", ".join(unkept), "no take of this role was kept", replan))
    if not fits:
        missing.append(_missing("default, repeat_spread_db, crossover_band_spread_db",
                                "the packet holds no driver fit", _fit_call(packet, "driver", round_id)))
    return facts, default, missing, _call("view", "frequency", "--round", round_id, why="draws each take's response")


def _third_octave_points(median: RoomMedian) -> list[list[Any]]:
    """The median's bins nearest each third-octave centre: ``[hz, median_db, spread_db]``, against its 0 dB."""
    freqs, (low, high) = median.freqs_hz.tolist(), median.band_hz
    picked: dict[int, None] = {}
    for step in range(-17, 14):
        centre = 1000.0 * 2 ** (step / 3)
        if low <= centre <= high:
            picked[min(range(len(freqs)), key=lambda index: abs(freqs[index] / centre - centre / freqs[index]))] = None
    spread = [None] * len(freqs) if median.spread_db is None else median.spread_db.tolist()
    return [[_n(freqs[index]), _n(float(median.median_db[index])), _n(spread[index])] for index in sorted(picked)]


def _features(median: RoomMedian) -> dict[str, Any]:
    """The median's largest features; a dip's ``boost`` is the boost rule's verdict, with the reading that holds
    it back against its limit, and ``evaluated_at_hz`` when the rule judged it at another dip's bottom."""
    found = median_features(median)
    rows = []
    for feature in found[:_ROOM_FEATURES]:
        finding = feature.get("boost")
        boost = None if finding is None else {"admitted": True} if finding.admitted else {
            "admitted": False, "reason": finding.reason, "value": _n(getattr(finding, BOOST_ADMISSION_BARS[finding.reason][0])),
            "limit": _n(BOOST_ADMISSION_BARS[finding.reason][1])}
        if finding is not None and boost is not None and finding.evaluated_at_hz != feature["hz"]:
            boost["evaluated_at_hz"] = _n(finding.evaluated_at_hz)
        rows.append([*(_n(feature[column]) for column in _FEATURE_COLUMNS[:-1]), boost])
    return {"columns": list(_FEATURE_COLUMNS), "rows": rows, "more": len(found) - len(rows)}


def _room_median(raw: Mapping[str, Any]) -> dict[str, Any]:
    """The seat median ``fit room`` reads, level removed: its 3-per-octave table and its features, both against
    its 0 dB; the measurement level it removed is ``level_db``."""
    try:
        median = read_room_median(raw)
    except RoomPrescriptionRefused as exc:
        return {"reason": exc.reason}
    return {"level_db": _n(median.level_reference_db),
            "median": {"columns": ["hz", "median_db", "spread_db"], "rows": _third_octave_points(median)},
            "features": _features(median)}


def _room(packet: Mapping[str, Any], round_id: str, unviewed: Mapping[str, str]) -> _Read:
    rooms = []
    for entry in packet.get("room") or ():
        median = entry.get("median") or {}
        ceiling = entry.get("ceiling") or {}
        rooms.append({
            **_set_ref(entry.get("set_id"), unviewed), "n_seats": median.get("n_positions"),
            "ceiling_hz": _n(ceiling.get("hz")), "ceiling_source": (ceiling.get("provenance") or {}).get("ceiling_source"),
            "spread_rms_db": _n(entry.get("spread_rms_db")),
            **_room_median(median),
            "room_median_sha256": entry.get("room_median_sha256"),
        })
    if not rooms:
        return {"rooms": rooms}, None, [_missing("rooms", "the round kept no room set",
                                                 _fit_call(packet, PURPOSE_ROOM, round_id))], None
    return {"rooms": rooms}, None, [], _call("view", "room", "--round", round_id, "--set", str(_short(packet["room"][0].get("set_id"))),
                                             why="writes the median, spread and each seat at every bin to the file it names")


def _worst_harmonic(order: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """The qualified bin where the harmonic stands highest above the fundamental."""
    if not order:
        return None
    rows = [(level, hz) for hz, level, ok in zip(order.get("freqs_hz") or (), order.get("relative_db") or (),
                                                 order.get("qualified") or ()) if ok and level is not None]
    if not rows:
        return None
    level, hz = max(rows)
    return {"hz": _n(hz), "relative_db": _n(level)}


def _bass(packet: Mapping[str, Any], round_id: str, unviewed: Mapping[str, str],
          enclosures: Mapping[str, str] = MappingProxyType({})) -> _Read:
    takes = []
    for entry in packet.get("bass") or ():
        for take in entry.get("takes") or ():
            freqs, levels = take.get("freqs_hz") or [], take.get("fundamental_db") or []
            qualified = take.get("fundamental_qualified") or [None] * len(freqs)
            picks = sorted({round(index * (len(freqs) - 1) / (_BASS_POINTS - 1)) for index in range(_BASS_POINTS)}) if freqs else []
            snr = [(band["estimated_snr_db"], band.get("band_hz")) for band in take.get("bands") or ()
                   if isinstance(band.get("estimated_snr_db"), (int, float))]
            weakest = min(snr, key=lambda row: row[0]) if snr else None
            harmonics = take.get("harmonics") or {}
            record = take.get("record") or {}
            takes.append({
                **_set_ref(entry.get("set_id"), unviewed, record.get("take_id")),
                "sweep_band_hz": take.get("sweep_band_hz"),
                "weakest_snr": {"db": _n(weakest[0]), "band_hz": weakest[1]} if weakest else None,
                "response": {"columns": ["hz", "db", "qualified"],
                                "rows": [[_n(freqs[index]), _n(levels[index]), qualified[index]] for index in picks]},
                "worst_h2": _worst_harmonic(harmonics.get("2")), "worst_h3": _worst_harmonic(harmonics.get("3")),
                "capture": record.get("pose_kind"), "fit": _take_fit(record, take),
            })
    return {"takes": takes, "alignment": _alignment(takes, enclosures)}, None, [], None


def _take_fit(record: Mapping[str, Any], take: Mapping[str, Any]) -> dict[str, Any]:
    """The sealed-box corner and Q the take's curve fits as played, or the reason it fits none."""
    try:
        fit = take_alignment(record, take.get("frequency_curve") or {}, take.get("bands") or ())
    except EvidenceUnavailable as exc:
        return {"reason": exc.reason}
    except ValueError:
        return {"reason": REASON_UNREADABLE}
    if fit["status"] != "available":
        return {"reason": fit["reason"]}
    return {key: fit[key] for key in ("source_hz", "source_q", "residual_db", "band_hz")}


def _alignment(takes: Sequence[Mapping[str, Any]], enclosures: Mapping[str, str]) -> dict[str, Any]:
    """Over the fitted takes: the spread of corner and Q, the transform's Q bound when a fit stands above it, and
    the declared box of each boosted target; one advisory names the targets not declared sealed."""
    fits = [take["fit"] for take in takes if "source_q" in take["fit"]]
    highest = max((fit["source_q"] for fit in fits), default=None)
    return {
        "spread": {"n_fits": len(fits), **({key: _n(max(fit[key] for fit in fits) - min(fit[key] for fit in fits))
                                            for key in ("source_hz", "source_q")} if len(fits) > 1 else {})},
        **({"limit": {"at": "linkwitz_transform.source_q", "value": highest, "limit": LINKWITZ_Q_MAX, "unit": "Q"}}
           if highest is not None and highest > LINKWITZ_Q_MAX else {}),
        "enclosure_kind": dict(enclosures),
        **({"advisories": advisories} if (advisories := sealed_advisories(enclosures)) else {}),
    }


def sealed_advisories(enclosures: Mapping[str, str]) -> list[dict[str, Any]]:
    """The one advisory when a target the bass extension boosts is not declared sealed, or none is declared."""
    unsealed = {target: kind for target, kind in enclosures.items() if kind != SEALED}
    return ([{"code": BASS_FIT_ASSUMES_SEALED, "section": PURPOSE_BASS, "at": {"targets": sorted(unsealed)},
              "value": sorted(set(unsealed.values())) or ["unknown"], "limit": SEALED}]
            if unsealed or not enclosures else [])


def _rear(packet: Mapping[str, Any], round_id: str, unviewed: Mapping[str, str]) -> _Read:
    entries = []
    for entry in packet.get("rear") or ():
        comparison = entry.get("comparison") or {}
        reference = comparison.get("reference") or {}
        spread = comparison.get("repeat_spread") or {}
        entries.append({
            **_set_ref(entry.get("set_id"), unviewed), "band_hz": [_n(hz) for hz in comparison.get("band_hz") or ()],
            "band_source": comparison.get("band_source"), "positions": len(comparison.get("positions") or ()),
            "reference": {"kind": reference.get("kind"), "candidate": _short(reference.get("candidate_id"))},
            "level": {key: _n(value) for key, value in (comparison.get("level") or {}).items()
                      if key != "stimulus_shape_id"},
            **({"repeat_spread_db": {figure: _n(value) for figure, value in spread["spread_db"].items()}}
               if isinstance(spread.get("spread_db"), Mapping) else {}),
            **({"repeat_spread_reason": spread["reason"]} if spread.get("reason") else {}),
            "candidates": [{
                "candidate": _short(candidate.get("candidate_id")), "role": candidate.get("role"),
                "change_family": candidate.get("change_family"), "level_db": _n(candidate.get("level_db")),
                "worst_regression": ({key: _n(value) for key, value in worst.items()}
                                     if (worst := (candidate.get("across_positions") or {}).get("worst_regression"))
                                     else None),
            } for candidate in entry.get("candidates") or ()],
        })
    missing = [] if entries else [_missing("rear comparison", "the round banked no rear comparison",
                                           _call("plan", "--program", str(packet.get("preset")), why="plans this run again"))]
    view = _call("view", "candidates", "--round", round_id, why="where the round's candidates differ, pose by pose")
    return {"comparisons": entries}, None, missing, view if entries else None


_STAGE_READERS: dict[str, Callable[[Mapping[str, Any], str, Mapping[str, str]], _Read]] = {PURPOSE_SPEAKER: _speaker, PURPOSE_ROOM: _room, PURPOSE_BASS: _bass, PURPOSE_REAR: _rear}


def _detail(packet: Mapping[str, Any], stage: str) -> dict[str, Any]:
    """The stage's slice of the packet as stored; a bass take's embedded record and full curve stay in the bass
    view. It grows with the round's takes and is not bounded."""
    if stage == PURPOSE_SPEAKER:
        return {key: packet.get(key) for key in ("series", "fits", "verdicts", "alignment", "alignment_verdict")} | {
            "capture_snr": (packet.get("evidence") or {}).get("capture_snr")}
    if stage == PURPOSE_BASS:
        return {"bass": [{**entry, "takes": [{key: value for key, value in take.items()
                                              if key not in ("record", "frequency_curve")}
                                             for take in entry.get("takes") or ()]}
                         for entry in packet.get("bass") or ()]}
    return {stage: packet.get(stage)}
