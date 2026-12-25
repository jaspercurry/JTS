# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The rear comparison over one banked batch of rear takes (issue #5330).

A SUMMED batch plays the incumbent tune and one to three candidates at the
same microphone positions, each graph at its own level (ADR-0423). Its
reference is a rear-off candidate, one whose rear section is empty or muted,
else the base, which is rear off when it plays no rear stage (ADR-0436). This
module selects those takes, freezes the batch's comparison band and
per-position reference curve ONCE, and hands
:mod:`jasper.audio_measurement.seat_figures` the arrays.

A PAIR batch plays ONE candidate, its parent with the rear calibration, bass
and room cleared so the two woofers are raw (ADR-0386, ADR-0436), and banks
each woofer alone beside their sum at every bearing. It carries no candidate
comparison because there is only one played candidate: it says what the two
woofers do separately and how far their superposition may be trusted, which is
what the no-sound preview predicts from.

Code computes, the LLM judges — see ADR-0325 for what a comparison does and
does not claim. Missing evidence carries a reason code and never a
filled-in figure, and nothing here reads which mover placed the microphone.
"""

from __future__ import annotations

import math
import statistics
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

import numpy as np

from jasper.active_speaker.baseline_profile import applied_layer_names
from jasper.active_speaker.branch_chain import rear_stage_response
from jasper.active_speaker.candidate_bank import CandidateBankRefusal, find_banked_candidate
from jasper.audio_measurement.evidence_reasons import (
    REASON_COVERAGE_SHORT,
    REASON_NON_BEARING,
    REASON_NO_COMPARISON,
    REASON_NO_EARLIER_REFERENCE,
    REASON_NO_REFERENCE_TAKE,
    REASON_REFERENCE_NOT_IN_SET,
    REASON_SEGMENT_MISSING,
    REASON_TOO_FEW_POSITIONS,
    REASON_UNREADABLE,
    REFUSE_NO_BRANCH_DIAGNOSTIC,
    REFUSE_NO_INCUMBENT,
    REFUSE_NO_REAR_TAKES,
    TAKE_CURVES_NOT_BANKED,
    EvidenceUnavailable,
    unavailable,
)
from ..measurement_programs import BRANCH_PAIR_FRONT_REAR, POSE_KIND_BEARING, POSE_KIND_BEHIND, PURPOSE_REAR
from jasper.active_speaker.rear_recipe import REAR_TAKE_GAP_UNREAD, REAR_TAKE_NOT_OPEN_SPACE, MeasuredCabinet
from jasper.active_speaker.rear_calibration import (
    REAR_CALIBRATION_INVALID, RearCalibrationError, changed_section_paths, read_rear_calibration, rear_is_silent,
    rear_operating_facts, section_change_family,
)
from jasper.active_speaker.run_manifest import view_sets
from jasper.audio_measurement import impulse_reading
from jasper.audio_measurement.measurement_geometry import boundary_prior, read_declared_geometry
from jasper.audio_measurement.band_ladders import (
    ARRIVAL_GAP_BAND_HZ, FRONT_GUARD_BANDS_HZ, LEVEL_BANDS_HZ, REAR_SCORE_BANDS_HZ,
)
from jasper.audio_measurement.gating import PHASE_GATE_LEAD_MS, f_trusted_floor_hz
from jasper.audio_measurement.recorded_impulse import RecordedImpulse
from jasper.audio_measurement.rear_evidence import (
    ARRIVAL_GAP_MIN_BAND_HZ, arrival_gap_ms, confident_arrival_gap_s, gradient_residual_db,
    pair_band_levels, rear_polarity, superposition_residual_db,
)
from jasper.audio_measurement.seat_figures import (
    BAND_SOURCE_COVERAGE, FIGURE_FRACTION, IMPULSE_FFT_SIZE, across_positions, band_level_changes, comparison_band,
    figure_level_db, late_energy_change, position_figures, reference_curve_db, repeat_spread,
)
from jasper.audio_measurement.series_stats import band_change_db
from jasper.platform.json_fields import finite_float

from ._prescription_common import Advisory, advise
from .contracts import on_design_axis
from .evidence_packet.incumbent import applied_profile_source
from .measure_spec import branch_target_ids_for
from .measurement_context import capture_basis, compare_capture_basis, shaped_capture_basis
from .pose_curve import WINDOW_UNGATED
from .position_cycle import parse_curve_complex, take_curve
from .record_index import take_pose_kind
from .room_selection import SeatTake, analyzed_purpose_takes, purpose_take_records
from .room_views import room_ceiling
from .round_captures import ON_AXIS_KEY_PREFIX, doc_pose_key
from .round_inputs import ROUND_INPUT_ERRORS, RoundInputs, SetTakes, banked_round_of, comparands, round_inputs
from .take_impulses import IMPULSES_KEY, TakeImpulsesUnreadable, impulse_for, take_impulses


ROLE_INCUMBENT = "incumbent"
ROLE_REAR_MUTED = "rear_muted"
ROLE_VARIANT = "variant"
ROLE_PAIR = "pair"


#: A pair take's three segments: the front woofer alone, the rear woofer alone,
#: then both together. The two solo identities come from the ONE owner of what a
#: ``front_rear`` branch pair excites, in the channel order it plays them.
PAIR_ROLES = (*branch_target_ids_for(BRANCH_PAIR_FRONT_REAR, ()), "summed")

#: How far past its scheduled start a pair take's solo is read, s.
PAIR_TAIL_S = 0.1

#: The capture facts every candidate in one batch must share for the figures to mean anything,
#: echoed from the takes' own basis: the stimulus's shape, not its level (ADR-0423).
LEVEL_FIELDS = ("level_db", "stimulus_shape_id", "calibration_applied", "calibration_reference")

#: The rear score (#5405 comment 5747658591). Behind the box the room refills an
#: ungated null, so the bands centred at or above REAR_SCORE_WINDOWED_FROM_HZ
#: read each take's kept impulse through REAR_SCORE_WINDOW_MS; each band's gain
#: is capped so that one deep band cannot buy the mean (#5404 comment 5746999024
#: item 2).
REAR_SCORE_WINDOWED_FROM_HZ = 150.0
REAR_SCORE_WINDOW_MS = 10.0
REAR_SCORE_CAP_DB = 12.0


def _shared(values: Sequence[Any]) -> Any:
    """The one value every take agrees on, or ``None`` when they disagree."""
    return values[0] if values and all(value == values[0] for value in values) else None


def _candidate_key(value: Any) -> str:
    """One key for the candidate a record or a manifest set names.

    The manifest's own ``base`` flag names the incumbent, so the engine never
    reads the arm's base-candidate spelling: that vocabulary stays front-end
    side (ADR-0228). A record and its own capture basis therefore agree here by
    construction — the basis is derived from the record.
    """
    return str(value or "")


def _mean_curve_db(takes: Sequence[SeatTake], freqs_hz: Any = None) -> tuple[np.ndarray, np.ndarray]:
    """One candidate's repeats at one position, averaged onto ``freqs_hz``."""
    grid = takes[0].freqs_hz if freqs_hz is None else np.asarray(freqs_hz, dtype=float)
    rows = np.vstack([np.interp(grid, take.freqs_hz, take.magnitude_db) for take in takes])
    return grid, np.asarray(np.mean(rows, axis=0))


def _wall_dip_hz(walls: Mapping[str, float]) -> float | None:
    """The declared front-to-wall bounce's quarter-wave null, through the
    boundary prior's own derivation (ADR-0317) rather than a second copy."""
    if "front" not in walls:
        return None
    return boundary_prior((), walls={"front": walls["front"]})["walls"]["front"]["f_null_hz"]


def _rear_sections(
    inputs: RoundInputs, candidates: Sequence[str],
    *, base: str | None, profile: Mapping[str, Any] | None, profile_reason: str,
) -> dict[str, tuple[Mapping[str, Any], str]]:
    """Each played candidate's rear section, and why one is unreadable.

    The ``base`` candidate is the saved tune, so its section comes from the
    round's own banked applied profile — the snapshot every graph-safety proof
    recomposes from. Every other candidate is a fingerprint, read from the
    candidate bank rooted at this round's bank.
    """
    bank = banked_round_of(inputs.session_dir)
    found: dict[str, tuple[Mapping[str, Any], str]] = {}
    for candidate in candidates:
        if candidate == base:
            section, reason = _saved_rear_section(profile)
            found[candidate] = (section, reason or profile_reason)
            continue
        try:
            banked = find_banked_candidate(candidate, root=bank.parent if bank else None)
        except CandidateBankRefusal as exc:
            found[candidate] = ({}, exc.code)
            continue
        found[candidate] = (dict(banked.candidate.rear_calibration), "")
    return found


def _saved_rear_section(profile: Mapping[str, Any] | None) -> tuple[Mapping[str, Any], str]:
    """The applied profile's rear section, read; a section in another shape reads as none, with
    ``rear_calibration_invalid``."""
    section = ((profile or {}).get("recomposition_snapshot") or {}).get("rear_calibration") or {}
    if not section:
        return {}, ""
    try:
        return read_rear_calibration(section), ""
    except RearCalibrationError:
        return {}, REAR_CALIBRATION_INVALID


def _level_facts(observed: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """The capture facts every take in one batch must share, echoed from the
    takes' own basis."""
    return {
        **{field: _shared([basis.get(field) for basis in observed]) for field in LEVEL_FIELDS},
        "levels_differ": len({basis.get("level_db") for basis in observed}) > 1,
    }


def _declared_geometry(inputs: RoundInputs) -> tuple[Any, Mapping[str, float], str]:
    """The round's declared geometry, its boundary walls and why it has none."""
    geometry, error = read_declared_geometry(inputs.declared_geometry_path)
    if error is not None:
        raise error
    walls, reason = geometry.boundary_walls() if geometry else ({}, "geometry_undeclared")
    return geometry, walls, reason


def _applied_stack(profile: Mapping[str, Any] | None) -> dict[str, bool]:
    """Which layers the played candidates carry, from the packet's own sources."""
    return applied_layer_names(profile)


def _changes(grid: np.ndarray, level_db: np.ndarray, reference_db: np.ndarray,
             bands: Sequence[tuple[float, float]], swept_hz: Sequence[float]) -> list[float | None]:
    """Each band's level minus the reference's, by :func:`band_change_db` (ADR-0358);
    ``None`` for a band the takes did not sweep."""
    return [band_change_db(grid, level_db, reference_db, band)
            if swept_hz[0] <= band[0] and band[1] <= swept_hz[1] else None for band in bands]


def _front_guard(grid: np.ndarray, curve_db: np.ndarray, reference_db: np.ndarray,
                 swept_hz: Sequence[float]) -> list[dict[str, Any]]:
    """Each :data:`FRONT_GUARD_BANDS_HZ` band's change of the 1/6-octave level,
    candidate minus rear-muted; a band the takes did not sweep is a gap."""
    changes = _changes(grid, figure_level_db(grid, curve_db), figure_level_db(grid, reference_db),
                       FRONT_GUARD_BANDS_HZ, swept_hz)
    return [{"status": "available", "band_hz": list(band), "change_db": change} if change is not None
            else {**unavailable(REASON_COVERAGE_SHORT), "band_hz": list(band)}
            for band, change in zip(FRONT_GUARD_BANDS_HZ, changes)]


def _kept_impulses(
    session_dir: Path, record: Mapping[str, Any], roles: Sequence[str],
) -> list[RecordedImpulse]:
    """The impulses a take kept for ``roles`` (ADR-0354, ADR-0511). A take that kept
    none for a role, or whose file does not read back, refuses by name."""
    try:
        kept = take_impulses(session_dir, record)
    except TakeImpulsesUnreadable as exc:
        raise EvidenceUnavailable(REASON_UNREADABLE, {
            "take_id": record.get("take_id"), "detail": str(exc)}) from exc
    found = []
    for role in roles:
        impulse = impulse_for(kept, role)
        if impulse is None:
            raise EvidenceUnavailable(TAKE_CURVES_NOT_BANKED, {
                "take_id": record.get("take_id"), "field": IMPULSES_KEY, "role": role})
        found.append(impulse)
    return found


def _windowed_db(session_dir: Path, records: Sequence[Mapping[str, Any]], grid: np.ndarray) -> np.ndarray:
    """The takes' kept summed impulses read through :data:`REAR_SCORE_WINDOW_MS`
    from their peaks (ADR-0355), at 1/6 octave on ``grid``, averaged in dB."""
    curves = []
    for record in records:
        impulse, = _kept_impulses(session_dir, record, ("summed",))
        curves.append(impulse_reading.magnitude_db(
            impulse.samples, impulse.sample_rate_hz, peak_index=int(np.argmax(np.abs(impulse.samples))),
            window_ms=REAR_SCORE_WINDOW_MS, lead_ms=PHASE_GATE_LEAD_MS, grid_hz=grid,
            smoothing_fraction=FIGURE_FRACTION))
    return np.asarray(np.mean(curves, axis=0))


def _rear_score(
    session_dir: Path, takes: Mapping[str, Sequence[SeatTake]], reference: Mapping[str, Sequence[SeatTake]],
    records: Mapping[str, Mapping[str, Any]], *, front: set[str], behind: set[str], swept_hz: Sequence[float],
) -> dict[str, Any]:
    """The front-to-back gain in each :data:`REAR_SCORE_BANDS_HZ` band, against
    rear-muted: the mean change over the front poses minus the mean over the
    behind ones, whose bands from :data:`REAR_SCORE_WINDOWED_FROM_HZ` read
    through :func:`_windowed_db`. The score is the mean gain, each band's capped
    at :data:`REAR_SCORE_CAP_DB`; an impulse it cannot read gaps the score
    alone (ADR-0101)."""
    poses = {side: sorted(key for key in keys if key in takes and key in reference)
             for side, keys in (("front", front), ("behind", behind))}
    if not poses["front"] or not poses["behind"]:
        return unavailable(REASON_TOO_FEW_POSITIONS, {side: len(keys) for side, keys in poses.items()})

    def plain(key: str) -> list[float | None]:
        grid, zero = _mean_curve_db(reference[key])
        level = figure_level_db(grid, _mean_curve_db(takes[key], grid)[1])
        return _changes(grid, level, figure_level_db(grid, zero), REAR_SCORE_BANDS_HZ, swept_hz)

    def through_window(key: str) -> list[float | None]:
        grid = reference[key][0].freqs_hz
        level, zero = (_windowed_db(session_dir, [records[take.take_id] for take in side[key]], grid)
                       for side in (takes, reference))
        return _changes(grid, level, zero, REAR_SCORE_BANDS_HZ, swept_hz)

    ahead = [plain(key) for key in poses["front"]]
    behind_plain = [plain(key) for key in poses["behind"]]
    try:
        behind_read = [through_window(key) for key in poses["behind"]]
    except EvidenceUnavailable as refusal:
        return unavailable(refusal.reason, refusal.detail)
    rows: list[dict[str, Any]] = []
    gains: list[float] = []
    for index, band in enumerate(REAR_SCORE_BANDS_HZ):
        window = math.sqrt(band[0] * band[1]) >= REAR_SCORE_WINDOWED_FROM_HZ
        sides = [[row[index] for row in ahead], [row[index] for row in (behind_read if window else behind_plain)]]
        held = [[value for value in side if value is not None] for side in sides]
        if held != sides:
            return unavailable(REASON_COVERAGE_SHORT, {"band_hz": list(band)})
        front_db, behind_db = (float(np.mean(side)) for side in held)
        gains.append(front_db - behind_db)
        rows.append({"band_hz": list(band), "window_ms": REAR_SCORE_WINDOW_MS if window else None,
                     "below_trusted_floor": window and band[0] < f_trusted_floor_hz(REAR_SCORE_WINDOW_MS / 1e3),
                     "front_change_db": front_db, "behind_change_db": behind_db, "gain_db": gains[-1]})
    return {"status": "available", "ladder": "rear_score", "cap_db": REAR_SCORE_CAP_DB, **poses,
            "score_db": float(np.mean([min(gain, REAR_SCORE_CAP_DB) for gain in gains])),
            "below_trusted_floor_bands": sum(row["below_trusted_floor"] for row in rows), "bands": rows}


def _position_rows(
    poses: Mapping[str, Sequence[SeatTake]], zeros: Mapping[str, tuple[np.ndarray, np.ndarray]],
    reference_late: Mapping[str, Sequence[Mapping[str, float]]],
    reference_curve: Mapping[str, np.ndarray],
    *, band_hz: Sequence[float] | None, coverage_hz: Sequence[float], handover_hz: float | None,
    swept_hz: Sequence[float], bearing: set[str], incumbent: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """One candidate's figures at every position the batch froze a zero for."""
    rows: dict[str, Any] = {}
    for key, takes in poses.items():
        if key not in zeros:
            continue
        grid, reference_db = zeros[key]
        _, curve_db = _mean_curve_db(takes, grid)
        rows[key] = position_figures(
            grid, curve_db, reference_db=reference_db,
            band_hz=band_hz, coverage_hz=coverage_hz,
            handover_hz=handover_hz,
            incumbent=None if incumbent is None else incumbent.get(key),
        )
        rows[key]["late_energy"] = late_energy_change(
            [take.late_energy for take in takes if take.late_energy], reference_late.get(key, []),
        )
        rows[key]["front_guard"] = _front_guard(
            grid, curve_db, reference_curve[key], swept_hz,
        ) if key in bearing and key in reference_curve else []
        rows[key]["ladder"] = "rear_front_guard" if key in bearing else "rear_level"
        if key not in bearing:
            rows[key].update(trough_fill_db=None, trough_fill_reason=REASON_NON_BEARING)
            measured = band_level_changes(
                grid, curve_db, reference_db=reference_curve[key], coverage_hz=swept_hz,
                bands_hz=LEVEL_BANDS_HZ,
            ) if key in reference_curve else []
            by_band = {tuple(row["band_hz"]): {**row, "reason": ""} for row in measured}
            rows[key]["bands"] = [by_band.get(band, {
                "band_hz": list(band), "level_db": None, "reference_db": None, "change_db": None,
                "reason": REASON_COVERAGE_SHORT if key in reference_curve else REASON_NO_COMPARISON,
            }) for band in LEVEL_BANDS_HZ]
    return rows


def _declared_references(packet: Mapping[str, Any]) -> set[str]:
    """The reference set each rear comparison in a banked packet declared."""
    return {str(set_id) for entry in packet.get("rear") or ()
            if (set_id := ((entry.get("comparison") or {}).get("reference") or {}).get("set_id"))}


def _rear_takes(round_dir: Path) -> tuple[dict[str, tuple[str, Mapping[str, Any], SeatTake]], dict[str, Any] | None]:
    """A banked round's kept, analysed rear takes by id, each with its candidate
    and record; or, for a round whose takes this build cannot read, none and the
    gap a disclosure carries rather than refusing (ADR-0101). The reader raises
    a plain error for a take banked under a superseded schema (#2902)."""
    try:
        return {take.take_id: (_candidate_key(record.get("candidate_id")), record, take)
                for _, record, take in analyzed_purpose_takes(round_inputs(round_dir).session_dir, purpose=PURPOSE_REAR)
                if take is not None}, None
    except EvidenceUnavailable as refusal:
        return {}, unavailable(refusal.reason, refusal.detail)
    except ROUND_INPUT_ERRORS as error:
        return {}, unavailable(REASON_UNREADABLE, {"error": str(error)})


def _level_changes(now: Sequence[SeatTake], was: Sequence[SeatTake]) -> list[dict[str, Any]]:
    """Every ``rear_level`` band of ``now``'s mean against ``was``'s, over the band both swept."""
    grid, now_db = _mean_curve_db(now)
    _, was_db = _mean_curve_db(was, grid)
    edges = [take.band_hz for take in (*now, *was)]
    measured = {tuple(row["band_hz"]): row for row in band_level_changes(
        grid, now_db, reference_db=was_db, bands_hz=LEVEL_BANDS_HZ,
        coverage_hz=[max(lo for lo, _ in edges), min(hi for _, hi in edges)])}
    return [{"status": "available", **measured[band]} if band in measured
            else {**unavailable(REASON_COVERAGE_SHORT), "band_hz": list(band)} for band in LEVEL_BANDS_HZ]


def _previous_reference(
    inputs: RoundInputs, manifest: Mapping[str, Any], candidate: str,
    groups: Mapping[str, Sequence[SeatTake]], basis_of: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any]:
    """Each scored position's reference against the newest earlier banked
    round's reference there, by ADR-0391's rule (#5404 09-20 item 7): a
    disclosure, never a refusal (ADR-0101). Each side is its round's reference
    as the rear view reads it: every kept, analysed rear take of the reference
    candidate at the place, so a deselected retake is on neither side."""
    listed = {take["take_id"]: group for row in view_sets(manifest)
              if _candidate_key(row["capture_basis"].get("candidate_id")) == candidate
              for group in [SetTakes.from_row(row)] for take in group.takes}
    asked = {key: take_id for key, takes in sorted(groups.items())
             if (take_id := next((take.take_id for take in takes if take.take_id in listed), None))}
    found = dict(zip(asked, comparands(inputs.session_dir, [
        (listed[take_id].set_id, take_id, listed[take_id].role) for take_id in asked.values()],
        sets_of=_declared_references)))
    reads = {directory: _rear_takes(directory) for directory in {match.round_dir for match in found.values() if match}}
    previous: dict[str, Any] = {}
    for key in sorted(groups):
        take_id, match = asked.get(key), found.get(key)
        if take_id is None or match is None:
            previous[key] = unavailable(REASON_REFERENCE_NOT_IN_SET if take_id is None else REASON_NO_EARLIER_REFERENCE)
            continue
        named = {"round_id": match.round_dir.name, "set_id": match.set_id}
        read, gap = reads[match.round_dir]
        if gap is not None:
            previous[key] = {**gap, **named}
            continue
        home = next((read[one] for one in match.take_ids if one in read), None)
        if home is None:
            previous[key] = {**unavailable(TAKE_CURVES_NOT_BANKED, {"take_ids": list(match.take_ids)}), **named}
            continue
        owner, record, matched = home
        was = sorted((take for who, _, take in read.values() if (who, take.pose_key) == (owner, matched.pose_key)),
                     key=lambda take: take.take_id)
        previous[key] = {
            "status": "available", **named, "take_ids": [take.take_id for take in was],
            "basis": compare_capture_basis(basis_of[take_id], capture_basis(record)),
            "ladder": "rear_level", "bands": _level_changes(groups[key], was),
        }
    return previous


def rear_document(
    inputs: RoundInputs, *, manifest: Mapping[str, Any],
) -> dict[str, Any]:
    """The rear comparison one finished ``rear`` round carries in its packet.

    A SUMMED batch spans one manifest set per played candidate, so the document
    is keyed on the INCUMBENT's set and every candidate carries its own
    ``set_id``. Every advertised position is either scored for a candidate or
    disclosed with a reason: ``positions_unscored`` names one the reference
    take missed, and ``across_positions.positions_unavailable`` one a
    candidate itself missed. A round the manifest advertises as a PAIR batch
    (:func:`_pair_set`) answers :func:`_pair_document` instead, BEFORE the
    summed analyzer is asked for anything: a branch take's program is one the
    analyzer refuses, so running it first would refuse the whole round.
    Predictions belong to a later preview: nothing here is a modelled value.
    """
    pair_set = _pair_set(manifest)
    if pair_set is not None:
        return _pair_document(inputs, manifest=manifest, pair_set=pair_set)
    batch: dict[str, dict[str, list[SeatTake]]] = {}
    bases: dict[str, list[Mapping[str, Any]]] = {}
    basis_of: dict[str, Mapping[str, Any]] = {}
    on_axis: set[str] = set()
    bearing: set[str] = set()
    behind: set[str] = set()
    records: dict[str, Mapping[str, Any]] = {}
    for row, record, take in analyzed_purpose_takes(inputs.session_dir, purpose=PURPOSE_REAR):
        if take is None:
            continue
        candidate = _candidate_key(record.get("candidate_id"))
        batch.setdefault(candidate, {}).setdefault(take.pose_key, []).append(take)
        basis_of[take.take_id] = shaped_capture_basis(record)
        bases.setdefault(candidate, []).append(basis_of[take.take_id])
        records[take.take_id] = record
        if row.pose_kind == POSE_KIND_BEARING:
            bearing.add(take.pose_key)
        if row.pose_kind == POSE_KIND_BEHIND:
            behind.add(take.pose_key)
        # An on-axis reference must be a bearing pose: a non-bearing pose at
        # azimuth 0 (e.g. behind the cabinet) is never the front curve the
        # measured-dip search assumes.
        if on_design_axis(row.position_deg, row.vertical_deg) and row.pose_kind == POSE_KIND_BEARING:
            on_axis.add(take.pose_key)
    if not batch:
        raise EvidenceUnavailable(REFUSE_NO_REAR_TAKES, {"purpose": PURPOSE_REAR})
    sets = {_candidate_key(row["capture_basis"].get("candidate_id")): row
            for row in view_sets(manifest)}
    incumbent_id = next((name for name, row in sets.items() if row.get("base")), None)
    if incumbent_id not in batch:
        raise EvidenceUnavailable(REFUSE_NO_INCUMBENT, {"candidates": sorted(batch)})
    for poses in batch.values():
        for takes in poses.values():
            takes.sort(key=lambda take: take.take_id)

    profile, profile_reason = applied_profile_source(inputs.applied_profile_path)
    sections = _rear_sections(inputs, sorted(batch), base=incumbent_id,
                              profile=profile, profile_reason=profile_reason)
    incumbent_section = sections[incumbent_id][0]
    stage = rear_operating_facts(incumbent_section)
    ceiling = room_ceiling(profile)
    takes = [take for poses in batch.values() for group in poses.values() for take in group]
    swept_hz = [max(take.band_hz[0] for take in takes), min(take.band_hz[1] for take in takes)]
    coverage_hz = [swept_hz[0], min(ceiling.ceiling_hz, swept_hz[1])]
    captured = sorted({key for poses in batch.values() for key in poses})

    # A set that plays no rear stage plays its rear output muted (ADR-0436).
    muted = sorted(name for name, (section, reason) in sections.items()
                   if not reason and (not section or rear_is_silent(section)))
    reference_id = next((name for name in muted if name != incumbent_id), incumbent_id)
    reference_muted = reference_id in muted
    zeros: dict[str, tuple[np.ndarray, np.ndarray]] = {}
    reference_late: dict[str, list[Mapping[str, float]]] = {}
    reference_curve: dict[str, np.ndarray] = {}
    reference_on_axis: tuple[np.ndarray, np.ndarray] | None = None
    for key in captured:
        group = batch[reference_id].get(key)
        if not group:
            continue
        grid, mean_db = _mean_curve_db(group)
        zeros[key] = (grid, reference_curve_db(grid, mean_db))
        if reference_muted:
            reference_late[key] = [take.late_energy for take in group if take.late_energy]
            reference_curve[key] = mean_db
        if key in on_axis and reference_on_axis is None:
            reference_on_axis = (grid, mean_db)
    # A position is advertised only once the batch froze a zero for it, so the
    # advertised list IS the key set of every candidate's own figures; a
    # position the reference missed is named with its reason instead.
    positions = sorted(zeros)
    unscored = {key: REASON_NO_REFERENCE_TAKE for key in captured if key not in zeros}

    geometry, walls, geometry_reason = _declared_geometry(inputs)
    band = comparison_band(
        coverage_hz=coverage_hz, ceiling_hz=ceiling.ceiling_hz,
        reference_take=reference_on_axis, geometric_dip_hz=_wall_dip_hz(walls),
        section_band_hz=stage["band_hz"], handover_hz=stage["handover_hz"],
    )
    figures = {
        "band_hz": band["band_hz"], "coverage_hz": coverage_hz, "handover_hz": stage["handover_hz"],
        "swept_hz": swept_hz, "bearing": bearing,
    }
    incumbent_rows = _position_rows(
        batch[incumbent_id], zeros, reference_late, reference_curve, **figures)
    # The repeated pose is the only thing a difference may be called
    # inconclusive against, so the batch's spread is the incumbent's there.
    repeated = max(batch[incumbent_id], key=lambda key: (len(batch[incumbent_id][key]), key in bearing, key))
    repeats: list[Mapping[str, Any]] = []
    if repeated in zeros and repeated in bearing:
        grid, reference_db = zeros[repeated]
        repeats = [position_figures(grid, np.interp(grid, take.freqs_hz, take.magnitude_db),
                                    reference_db=reference_db, band_hz=band["band_hz"],
                                    coverage_hz=coverage_hz, handover_hz=stage["handover_hz"])
                   for take in batch[incumbent_id][repeated]]
    spread = {**repeat_spread(repeats), "candidate_id": incumbent_id, "position": repeated}

    candidates = []
    for name in sorted(batch):
        section, section_reason = sections[name]
        changed = ([] if name == incumbent_id or not section
                   else changed_section_paths(section, incumbent_section))
        rows = incumbent_rows if name == incumbent_id else _position_rows(
            batch[name], zeros, reference_late, reference_curve, incumbent=incumbent_rows, **figures)
        candidates.append({
            "candidate_id": name, "set_id": (sets.get(name) or {}).get("set_id"),
            "role": ROLE_INCUMBENT if name == incumbent_id
                    else ROLE_REAR_MUTED if name in muted else ROLE_VARIANT,
            "changed": changed, "change_family": section_change_family(changed),
            "section_reason": section_reason,
            "level_db": _shared([basis.get("level_db") for basis in bases[name]]),
            "repeats": {key: len(group) for key, group in sorted(batch[name].items())},
            "positions": rows,
            "across_positions": across_positions(
                rows, incumbent_rows=incumbent_rows, spread_db=spread["spread_db"]),
            "rear_score": _rear_score(
                inputs.session_dir, batch[name], batch[reference_id], records,
                front=bearing, behind=behind, swept_hz=swept_hz,
            ) if reference_muted else unavailable(REASON_NO_COMPARISON),
        })
    observed = [basis for rows in bases.values() for basis in rows]
    return {
        "set_id": sets[incumbent_id]["set_id"],
        "comparison": {
            "band_hz": band["band_hz"], "band_source": band["source"],
            "band_dip_hz": band["dip_hz"], "band_reason": band["reason"],
            "coverage_hz": coverage_hz, "ceiling": ceiling.to_dict(),
            "reference": {"candidate_id": reference_id,
                          "kind": ROLE_REAR_MUTED if reference_muted else ROLE_INCUMBENT,
                          "set_id": (sets.get(reference_id) or {}).get("set_id")},
            "previous_reference": _previous_reference(
                inputs, manifest, reference_id, {key: batch[reference_id][key] for key in positions}, basis_of),
            "positions": positions, "positions_unscored": unscored,
            "level": _level_facts(observed),
            "repeat_spread": spread,
        },
        "candidates": candidates,
        "stage": stage,
        "geometry": geometry.to_dict() if geometry else None,
        "geometry_reason": geometry_reason,
        "stack": _applied_stack(profile),
    }


def _pair_set(manifest: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """The set a pair round banked its SUM under, or ``None`` for a summed round.

    A round banks one manifest set per captured role, so a manifest carrying
    all of :data:`PAIR_ROLES` is the pair batch. The sum's set is the
    document's pointer, named rather than left to whichever row a
    candidate-keyed dict happened to iterate last.
    """
    by_role = {row["capture_basis"].get("role"): row for row in view_sets(manifest)}
    return by_role.get(PAIR_ROLES[-1]) if set(PAIR_ROLES) <= set(by_role) else None


@dataclass(frozen=True)
class PairTake:
    pose_key: str
    pose_kind: str
    sample_rate_hz: int
    freqs_hz: np.ndarray
    front: np.ndarray
    rear: np.ndarray
    coverage_hz: tuple[float, float]
    impulses: dict[str, np.ndarray]
    clock_shift_samples: dict[str, float]


def front_on_axis(pose_key: str, pose_kind: str) -> bool:
    return pose_kind == POSE_KIND_BEARING and pose_key.startswith(ON_AXIS_KEY_PREFIX)


def pair_diagnostic(record: Mapping[str, Any]) -> tuple[float, dict[str, Any]] | None:
    """Sample rate and solo rows of a pair take's record, without opening its impulses."""
    diagnostic = record.get("branch_diagnostic")
    if not isinstance(diagnostic, Mapping):
        return None
    responses = {row.get("role"): row for row in diagnostic.get("responses", ())}
    rate = finite_float(diagnostic.get("sample_rate_hz"))
    if rate is None or rate <= 0 or any(
        role not in responses or "pre_guard_samples" not in responses[role]
        for role in PAIR_ROLES[:2]
    ):
        return None
    return rate, responses


def pair_takes(session_dir: Path, records: Iterable[Mapping[str, Any]]) -> list[PairTake]:
    """Each pair take's two solos, from the impulses it kept, in one window: 5 ms
    before the front's scheduled start to :data:`PAIR_TAIL_S` after it."""
    takes = []
    for record in records:
        diagnostic = pair_diagnostic(record)
        if diagnostic is None:
            continue
        rate, responses = diagnostic
        roles = PAIR_ROLES[:2]
        kept = {role: one.samples for role, one in zip(roles, _kept_impulses(session_dir, record, roles))}
        start = max(0, int(responses[PAIR_ROLES[0]]["pre_guard_samples"]) - round(0.005 * rate))
        end = min(min(len(kept[role]), int(responses[role]["pre_guard_samples"]) + round(PAIR_TAIL_S * rate))
                  for role in roles)
        freqs = np.fft.rfftfreq(IMPULSE_FFT_SIZE, 1.0 / rate)
        impulses = {role: samples[start:end] for role, samples in kept.items()}
        shifts = {role: float(responses[role].get("clock_shift_samples", 0.0))
                  for role in roles}
        spectra = {role: np.fft.rfft(ir, n=IMPULSE_FFT_SIZE)
                   * np.exp(2j * np.pi * freqs * shifts[role] / rate)
                   for role, ir in impulses.items()}
        bands = [responses[role]["band_hz"] for role in roles]
        takes.append(PairTake(
            doc_pose_key(record), take_pose_kind(record), int(rate), freqs,
            spectra[PAIR_ROLES[0]], spectra[PAIR_ROLES[1]],
            (max(band[0] for band in bands), min(band[1] for band in bands)), impulses, shifts,
        ))
    return takes


def _pair_segments(
    record: Mapping[str, Any],
) -> tuple[np.ndarray, dict[str, np.ndarray], tuple[float, float]] | None:
    """One pair take's three segments as complex transfers on ONE grid, with
    the band all three were driven over.

    A branch take's segments are analyzed in one call at one FFT size and
    sampled at the nearest native bin, so the three banked curves stand on the
    same frequencies by construction and none is resampled here — a phase
    interpolated across a wrap is simply wrong.
    """
    parsed = {}
    for role in PAIR_ROLES:
        # A take that banked an empty list banked no segment, so it refuses by field (#2902).
        curve = take_curve(record, role, WINDOW_UNGATED, required=record.get("curves") == [])
        found = parse_curve_complex(curve) if curve is not None else None
        if found is None:
            return None
        parsed[role] = found
    return (parsed[PAIR_ROLES[0]][0],
            {role: transfer for role, (_, transfer, _) in parsed.items()},
            (max(band[0] for _, _, band in parsed.values()),
             min(band[1] for _, _, band in parsed.values())))


def _pair_position(
    session_dir: Path, records: Sequence[Mapping[str, Any]], *, ceiling_hz: float,
    arrival_gap_band_hz: Sequence[float] = ARRIVAL_GAP_BAND_HZ,
    arrival_gap_band_source: str = "default",
) -> tuple[dict[str, Any], np.ndarray] | None:
    """One microphone position's pair evidence, and the grid it was read on.

    The band figures and the trust number come from the FIRST readable repeat
    and the arrival gap is pooled over every one of them: the residual is a
    complex sum, and averaging repeats would smooth away exactly the
    non-linearity it exists to report. The coverage is the band this take
    itself drove, under the room ceiling.
    """
    read = [(record, found) for record in records if (found := _pair_segments(record)) is not None]
    if not read:
        return None
    first, (grid, transfers, swept_hz) = read[0]
    front, rear, summed = (transfers[role] for role in PAIR_ROLES)
    coverage_hz = [swept_hz[0], min(ceiling_hz, swept_hz[1])]
    bands = pair_band_levels(grid, front_tf=front, rear_tf=rear, pair_tf=summed,
                             coverage_hz=coverage_hz)
    band_hz = [bands[0]["band_hz"][0], bands[-1]["band_hz"][1]] if bands else None
    takes = pair_takes(session_dir, records)
    repeats = [(take.impulses[PAIR_ROLES[0]], take.impulses[PAIR_ROLES[1]],
                take.clock_shift_samples[PAIR_ROLES[1]] - take.clock_shift_samples[PAIR_ROLES[0]])
               for take in takes]
    rate = takes[0].sample_rate_hz if takes else 0
    gap = arrival_gap_ms(
        repeats if rate else (), sample_rate_hz=int(rate or 0),
        band_hz=(max(arrival_gap_band_hz[0], swept_hz[0]),
                 min(arrival_gap_band_hz[1], swept_hz[1])),
    )
    gap["arrival_gap_band_source"] = arrival_gap_band_source
    # The trust number has its own band gate, so a row whose residual is absent
    # is not a clean read however many bands the levels answered.
    residual = superposition_residual_db(grid, front_tf=front, rear_tf=rear, pair_tf=summed,
                                         band_hz=band_hz)
    return {
        "reason": "" if bands and residual is not None else REASON_COVERAGE_SHORT,
        "coverage_hz": coverage_hz, "band_hz": band_hz, "bands": bands, "arrival_gap": gap,
        "ladder": "third_octave_bass",
        "superposition_residual_db": residual,
        "rear_polarity": rear_polarity(grid, front_tf=front, rear_tf=rear, pair_tf=summed, band_hz=band_hz,
                                       arrival_gap=gap, sum_snr=_sum_snr(first)),
    }, grid


def _sum_snr(record: Mapping[str, Any]) -> list[tuple[Sequence[float], float | None]] | None:
    """The SNR the take's summed sweep banked per band (#5737 C4), or ``None`` when it banked none."""
    reading = (record.get("analysis") or {}).get("bass")
    return None if reading is None else [(band["band_hz"], band["estimated_snr_db"]) for band in reading["bands"]]


def _pair_document(
    inputs: RoundInputs, *, manifest: Mapping[str, Any], pair_set: Mapping[str, Any],
) -> dict[str, Any]:
    """The pair take's evidence: each woofer alone, their sum, and the trust number.

    Reads the banked take RECORDS (:func:`purpose_take_records`) rather than
    asking the summed analyzer, which refuses a branch take's two-channel
    program outright. ONE played candidate, so there is no candidate comparison
    and no frozen reference curve — nothing has been changed yet to compare
    against. The document is keyed on the SUM's manifest set (``pair_set``),
    the one of the round's three role-scoped sets the pair figures are read
    from. ``stage`` is the APPLIED document's rear section, whose
    ``gradient_residual_db`` is a fact about that document at the measured gap
    rather than about this take.
    """
    records: dict[str, list[Mapping[str, Any]]] = {}
    observed: list[Mapping[str, Any]] = []
    for _row, record in purpose_take_records(inputs.session_dir, purpose=PURPOSE_REAR):
        records.setdefault(doc_pose_key(record), []).append(record)
        observed.append(shaped_capture_basis(record))
    if not records:
        raise EvidenceUnavailable(REFUSE_NO_REAR_TAKES, {"purpose": PURPOSE_REAR})
    every = [record for rows in records.values() for record in rows]
    candidate = _shared([_candidate_key(record.get("candidate_id")) for record in every]) or ""
    if not any(record.get("branch_diagnostic") for record in every):
        raise EvidenceUnavailable(REFUSE_NO_BRANCH_DIAGNOSTIC, {
            "candidates": sorted({_candidate_key(record.get("candidate_id"))
                                  for record in every}),
            "takes": len(every),
        })
    profile, _profile_reason = applied_profile_source(inputs.applied_profile_path)
    ceiling = room_ceiling(profile)
    section, _reason = _saved_rear_section(profile)
    stage = rear_operating_facts(section)
    # The arrival gap reads no band narrower than its minimum, as the recipe's can be. See ADR-0438.
    gap_band = stage["band_hz"] if stage["band_hz"] and (
        stage["band_hz"][1] - stage["band_hz"][0] >= ARRIVAL_GAP_MIN_BAND_HZ) else None
    positions: dict[str, Any] = {}
    unscored: dict[str, str] = {}
    grids: list[np.ndarray] = []
    for key, rows in sorted(records.items()):
        found = _pair_position(inputs.session_dir, sorted(rows, key=lambda record: str(record.get("take_id") or "")),
                               ceiling_hz=ceiling.ceiling_hz,
                               arrival_gap_band_hz=gap_band or ARRIVAL_GAP_BAND_HZ,
                               arrival_gap_band_source="rear_document" if gap_band else "default")
        if found is None:
            unscored[key] = REASON_SEGMENT_MISSING
            continue
        positions[key], grid = found
        grids.append(grid)

    band_hz = _shared([row["band_hz"] for row in positions.values()])
    coverage_hz = _shared([row["coverage_hz"] for row in positions.values()])
    # One document-level figure, so it reads the MEDIAN of the BEARING
    # positions' gaps that may be built on: a non-bearing position (e.g. a mic
    # behind the cabinet) measures a different physical quantity and must not
    # blend into this median. With none of them confident, or with no
    # section, it is simply absent.
    held = [gap for key, row in positions.items()
            if take_pose_kind(records[key][0]) == POSE_KIND_BEARING
            and (gap := confident_arrival_gap_s(row["arrival_gap"])) is not None]
    ratio = None
    if grids and section:
        summed, direct = rear_stage_response(section, grids[0])
        ratio = summed / direct
    geometry, _walls, geometry_reason = _declared_geometry(inputs)
    set_id = pair_set.get("set_id")
    return {
        "set_id": set_id,
        "comparison": {
            "band_hz": band_hz, "band_source": BAND_SOURCE_COVERAGE, "band_dip_hz": None,
            "band_reason": "" if band_hz else REASON_COVERAGE_SHORT,
            "coverage_hz": coverage_hz, "ceiling": ceiling.to_dict(),
            "reference": {"candidate_id": candidate, "kind": ROLE_PAIR, "set_id": set_id},
            "positions": sorted(positions), "positions_unscored": unscored,
            "level": _level_facts(observed),
            # The summed path's spread answers "how small a candidate
            # difference is real?" A pair batch compares no candidates, so it
            # reads none of those figures; its repeat evidence rides on each
            # position's own ``arrival_gap``.
            "repeat_spread": {**repeat_spread(()), "reason": REASON_NO_COMPARISON,
                              "candidate_id": candidate, "position": None},
        },
        "candidates": [],
        "pair": {"candidate_id": candidate,
                 "cleared_layers": _shared([record.get("cleared_layers") for record in every]),
                 "positions": positions},
        "stage": {
            **stage,
            "gradient_residual_db": None if ratio is None else gradient_residual_db(
                grids[0], ratio, float(np.median(held)) if held else None, band_hz),
        },
        "geometry": geometry.to_dict() if geometry else None,
        "geometry_reason": geometry_reason,
        "stack": _applied_stack(profile),
    }


#: A pair take gives the cabinet's own path and level only with every declared wall this far or more, m:
#: nearer, the wall's image arrives inside the gap's window (ADR-0479).
OPEN_SPACE_WALL_M = 1.0


def measured_cabinet(pair_view: Mapping[str, Any], round_id: str) -> tuple[MeasuredCabinet | None, list[Advisory]]:
    """The cabinet's numbers from a pair round's rear view, or ``None`` and an advisory with the numbers.

    The gap is the median of the on-axis positions' confident arrival gaps; the walls are the round's own
    declared geometry. A take with a wall nearer than :data:`OPEN_SPACE_WALL_M`, or none declared, gives none.
    """
    positions = {key: row for key, row in (pair_view.get("pair") or {}).get("positions", {}).items()
                 if key.startswith(ON_AXIS_KEY_PREFIX)}
    gaps = [gap * 1e3 for row in positions.values() if (gap := confident_arrival_gap_s(row["arrival_gap"])) and gap > 0]
    if not gaps:
        return None, [advise("rear", REAR_TAKE_GAP_UNREAD, {"round_id": round_id, "positions": sorted(positions)},
                             0, 1, "positions")]
    gap_ms = round(statistics.median(gaps), 4)
    geometry = pair_view.get("geometry") or {}
    walls = {name: geometry.get(name) for name in ("cabinet_back_wall_m", "side_wall_m")}
    nearest = min((wall for wall in walls.values() if wall is not None), default=0.0)
    if walls["cabinet_back_wall_m"] is None or nearest < OPEN_SPACE_WALL_M:
        return None, [advise("rear", REAR_TAKE_NOT_OPEN_SPACE, {"round_id": round_id, "gap_ms": gap_ms, **walls},
                             nearest, OPEN_SPACE_WALL_M, "m")]
    bands = tuple((band["band_hz"][0], band["band_hz"][1], band["level_gap_db"])
                  for row in positions.values() for band in row["bands"])
    return MeasuredCabinet(round_id, gap_ms, bands), []
