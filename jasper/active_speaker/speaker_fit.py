# SPDX-FileCopyrightText: 2026 Jasper Curry
# SPDX-License-Identifier: Apache-2.0

"""Each kept driver take's fit: its filters, boost evidence and resolved trims."""

from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from typing import Any, Collection, Mapping, Sequence

import numpy as np

from jasper.active_speaker.design_draft import design_draft_view
from jasper.active_speaker.design_inputs import declared_by_target
from jasper.active_speaker.crossover_section import sections_by_role
from jasper.active_speaker.camilla_yaml import MAX_PROGRAM_HEADROOM_DB
from jasper.active_speaker.candidate_parts import COMPOSITION_INVALID, candidate_from_applied_profile, program_charge_db
from jasper.active_speaker.crossover_v2._prescription_common import advise
from jasper.active_speaker.crossover_v2.corner_rank import Chain, recomposed, tune_crossover
from jasper.active_speaker.crossover_v2.driver_fit import briefed, door_judge, driver_brief
from jasper.active_speaker.crossover_v2.intervention import (
    BranchFits, CloudFitTerms, DriverEvidence, NonFiniteTrimError, fit_branches, resolve_trims_after_fit,
)
from jasper.active_speaker.crossover_v2.pose_curve import WINDOW_GATED
from jasper.active_speaker.crossover_v2.position_cycle import take_curve
from jasper.active_speaker.crossover_v2.round_inputs import RoundInputs, RoundViewsError, capture_identity, default_take, latest_measure_takes, prescription_sources, resolve_set, take_order
from jasper.active_speaker.crossover_v2.round_views import response_from_banked_curve
from jasper.active_speaker.crossover_v2.spatial import primary_sweep_bands
from jasper.active_speaker.linearization_envelope import DEFAULT_ENVELOPE_GRID_HZ, ladder_smooth
from jasper.active_speaker.linearization_budget import fit_budgets_by_role
from jasper.active_speaker.linearization_fit import (
    FitVocabulary, LinearizationFit, complex_correction_response, unavailable_fit,
)
from jasper.active_speaker.measured_crossover_candidate import MeasuredCrossoverCandidate, MeasuredCrossoverCandidateError
from jasper.active_speaker.measurement_programs import POSE_KIND_BEARING, PURPOSE_SPEAKER, REGIME_SUMMED
from jasper.active_speaker.profile import ActiveSpeakerConfigError, CrossoverRegion
from jasper.active_speaker.run_manifest import view_sets
from jasper.audio_measurement.evidence_reasons import REASON_FIT_NOT_FINITE, EvidenceUnavailable, unavailable
from jasper.audio_measurement.interference_nulls import POSITION_VARIANT, feature_position_variance
from jasper.audio_measurement.mic_identity import mic_tier_for_model
from jasper.audio_measurement.program_analysis import DriverResponse
from jasper.audio_measurement.program import ExcitationProgram, stimulus_shape_id
from jasper.audio_measurement.series_stats import power_mean_db
from jasper.audio_measurement.spatial_combine import _band_spread


#: The design positions a position cloud, and so a boost seen at every spot, needs.
CLOUD_MIN_POSITIONS = 2
#: A fitted boost that rests on fewer than :data:`CLOUD_MIN_POSITIONS` microphone positions. See ADR-0461.
BOOST_ON_FEW_POSITIONS = "boost_on_few_positions"


def _round_candidate(sources: Mapping[str, Any]) -> MeasuredCrossoverCandidate:
    if candidate := sources.get("candidate"):
        return MeasuredCrossoverCandidate.from_mapping(candidate)
    if applied := sources.get("applied_profile"):
        return candidate_from_applied_profile(None, applied)
    raise RoundViewsError("the driver fit requires the round's candidate or a banked base")


def design_clouds(
    manifest: Mapping[str, Any], *, refused: dict[str, EvidenceUnavailable] | None = None,
) -> dict[str, CloudFitTerms]:
    """Each set's design cloud. A design pose without a fit input refuses by
    code; with ``refused``, its sets get no cloud and ``refused`` names the
    refusal by set id instead."""
    groups: dict[tuple[Any, ...], list[Mapping[str, Any]]] = {}
    for group in view_sets(manifest):
        basis = group["capture_basis"]
        key = (*capture_identity(basis, set_id=group["set_id"]), basis.get("role"))
        groups.setdefault(key, []).append(group)
    clouds: dict[str, CloudFitTerms] = {}
    for (_, _, _, _, role), members in groups.items():
        bearings = latest_measure_takes(
            ((group, take) for group in members for take in group["takes"]),
            key=lambda group, take: (take["pose"]["azimuth_deg"], take["pose"].get("elevation_deg")) if (
                role and role != REGIME_SUMMED
                and take["pose"].get("kind") == POSE_KIND_BEARING and take["pose"].get("azimuth_deg") is not None
            ) else None,
        )
        cloud = CloudFitTerms(n_positions=len(bearings))
        # Standard error needs two positions; see linearization_envelope.position_spread_db.
        if len(bearings) >= CLOUD_MIN_POSITIONS:
            try:
                responses = []
                lo, hi = 0.0, float("inf")
                for _group, take in bearings.values():
                    parsed = response_from_banked_curve(take_curve(take, role, WINDOW_GATED, required=True))
                    if parsed[0].role != role:
                        raise ValueError("design pose has no fit response")
                    responses.append(parsed[0])
                    lo = max(lo, parsed[1][0], parsed[0].freqs_hz[0], parsed[0].fit_floor_hz or 0.0)
                    hi = min(hi, parsed[1][1], parsed[0].freqs_hz[-1])
                grid = DEFAULT_ENVELOPE_GRID_HZ[(DEFAULT_ENVELOPE_GRID_HZ >= lo) & (DEFAULT_ENVELOPE_GRID_HZ <= hi)]
                if grid.size < 2:
                    raise ValueError("design poses have no shared fit band")
                stacked = np.stack([
                    np.interp(grid, response.freqs_hz, response.magnitude_db) for response in responses
                ])
                cloud = replace(cloud, band_spread=_band_spread(grid, stacked), boost_responses=tuple(responses))
            except EvidenceUnavailable as refusal:
                if refused is None:
                    raise
                refused.update((group["set_id"], refusal) for group in members)
                continue
            except (OSError, ValueError, TypeError, LookupError, StopIteration):
                pass
        clouds.update((group["set_id"], cloud) for group in members)
    return clouds


def fit_feature_curves(cloud: CloudFitTerms) -> list[tuple[np.ndarray, np.ndarray]]:
    curves = []
    for response in cloud.boost_responses:
        grid = DEFAULT_ENVELOPE_GRID_HZ
        grid = grid[(grid >= max(response.freqs_hz[0], response.fit_floor_hz or 0.0)) & (grid <= response.freqs_hz[-1])]
        if grid.size < 2: continue
        curves.append((grid, ladder_smooth(grid, np.interp(grid, response.freqs_hz, response.magnitude_db))))
    return curves


def _moving_feature_bands_hz(fit: LinearizationFit, cloud: CloudFitTerms) -> tuple[tuple[float, float], ...]:
    """Where each position-variant feature of the fit's bells moves across the cloud (ADR-0430)."""
    curves = fit_feature_curves(cloud)
    features = [feature_position_variance(curves, freq_hz=one.freq, q=one.q, gain_db=one.gain,
                                          positions_total=cloud.n_positions)
                for one in fit.filters if one.biquad_type == "Peaking"]
    return tuple(sorted({(min(feature["frequencies_hz"]), max(feature["frequencies_hz"]))
                         for feature in features if feature["classification"] == POSITION_VARIANT}))


def _fit_vocabularies(
    base: MeasuredCrossoverCandidate, budgets: Mapping[str, Mapping[str, Any]],
) -> dict[str, FitVocabulary]:
    try:
        # The charge without each role's own chain (#5909).
        spent = {role: program_charge_db(replace(base, linearization={
            name: fit for name, fit in base.linearization.items() if name != role})) for role in budgets}
    except (MeasuredCrossoverCandidateError, ActiveSpeakerConfigError) as exc:
        raise RoundViewsError(str(exc), code=getattr(exc, "code", COMPOSITION_INVALID)) from exc
    vocabularies = {}
    for role, budget in budgets.items():
        remaining = max(0.0, MAX_PROGRAM_HEADROOM_DB - spent[role])
        vocabularies[role] = FitVocabulary(
            allow_boost=True, per_filter_boost_cap_db=remaining, composed_boost_cap_db=remaining,
        ).with_budget(budget)
    return vocabularies


def _filters_finite(fit: LinearizationFit) -> bool:
    return bool(np.isfinite([(one.freq, one.q, one.gain) for one in fit.filters]).all())


@dataclass(frozen=True)
class TakeFitTerms:
    """One kept take's fit inputs, as :func:`fit_take` reads them."""

    take_id: str
    drivers: tuple[DriverEvidence, ...]
    tiers: Mapping[str, str]
    regions: tuple[CrossoverRegion, ...]
    vocabularies: Mapping[str, FitVocabulary]
    clouds: Mapping[str, CloudFitTerms]


def _recornered(response: DriverResponse, measured: Any, played: Any) -> DriverResponse:
    """``response`` and its repeats with ``played``'s crossover in place of the ``measured`` preset's (ADR-0474)."""
    freqs = response.freqs_hz
    tf = recomposed(response.complex_tf, response.role, tune_crossover(freqs, measured), tune_crossover(freqs, played))
    change_db = 20.0 * np.log10(np.abs(tf) / np.abs(response.complex_tf))
    return replace(response, complex_tf=tf, magnitude_db=response.magnitude_db + change_db, repeat_responses=tuple(
        _recornered(repeat, measured, played) for repeat in response.repeat_responses))


def corners(regions: Sequence[CrossoverRegion]) -> tuple[tuple[float, int], ...]:
    """Each region's ``(fc_hz, order)``."""
    return tuple((float(region.fc_hz), int(region.order)) for region in regions)


def take_fit_terms(
    inputs: RoundInputs, manifest: Mapping[str, Any], set_id: str | None, take_id: str | None = None,
    *, clouds_by_set: Mapping[str, CloudFitTerms] | None = None, sources: Mapping[str, Any] | None = None,
    composed: Any = None, target: Any = None,
) -> TakeFitTerms:
    """The fit's sections come from ``target``, else the round's candidate. With ``composed``, the preset the analysis
    put into the curves, each curve moves to the sections' crossover when the two corners differ (ADR-0474)."""
    selected = resolve_set(inputs, set_id, take=take_id, manifest=manifest)
    take_id = selected.take_id(take_id)
    record = next(take for take in selected.takes if take["take_id"] == take_id)
    program = ExcitationProgram.from_dict(record["program"])
    if program.phase != "measure":
        raise RoundViewsError("the driver fit requires a Speaker MEASURE take")
    if stimulus_shape_id(record["program"]) != selected.capture_basis.get("stimulus_shape_id"):
        raise RoundViewsError("selected take does not match its manifest")
    sources = prescription_sources(inputs) if sources is None else sources
    try:
        base = _round_candidate(sources)
    except (OSError, ValueError, TypeError, LookupError) as exc:
        raise RoundViewsError(str(exc), code=getattr(exc, "code", None)) from exc
    if not inputs.banked or inputs.design_draft_path is None:
        raise RoundViewsError("the driver fit requires the banked driver declaration")
    draft = sources.get("draft") or {}
    classes = declared_by_target(draft, "driver_class")
    budgets = fit_budgets_by_role(design_draft_view(draft).get("driver_safety_profile") or {})
    calibration = (record.get("capture_setup") or {}).get("calibration") or {}
    applied = record.get("capture_calibration") or {}
    model = calibration.get("model") if (
        applied.get("applied") is True and applied.get("calibration_id") == calibration.get("calibration_id")
    ) else None
    tier = mic_tier_for_model(model)
    bands = primary_sweep_bands(program)
    if not 1 <= len(bands) <= 2:
        raise RoundViewsError("the driver fit requires one or two measured driver roles")
    vocabularies = _fit_vocabularies(base, {role: budgets.get(role, {}) for role in bands})
    if clouds_by_set is None:
        clouds_by_set = design_clouds(manifest)
    clouds = {group["capture_basis"].get("role") or "": clouds_by_set[group["set_id"]]
              for group in manifest["sets"] if group["set_id"] in clouds_by_set
              and any(t["selected"] and t["take_id"] == take_id for t in group["takes"])}
    drivers = tuple(DriverEvidence(role, response_from_banked_curve(take_curve(record, role, WINDOW_GATED, required=True))[0],
                                   band, classes.get(role, "unknown")) for role, band in bands.items())
    return terms_at(TakeFitTerms(take_id, drivers, {driver.role: tier for driver in drivers}, (), vocabularies,
                                 {role: clouds[role] for role in bands if role in clouds}),
                    composed, base.source_preset if target is None else target)


def terms_at(terms: TakeFitTerms, composed: Any, target: Any) -> TakeFitTerms:
    """``terms`` with ``target``'s sections. With ``composed``, the preset the analysis put into the curves, each
    curve moves to ``target``'s crossover when the two corners differ (ADR-0474)."""
    drivers = terms.drivers
    if composed is not None and corners(composed.crossover_regions) != corners(target.crossover_regions):
        drivers = tuple(replace(driver, response=_recornered(driver.response, composed, target)) for driver in drivers)
    return replace(terms, drivers=drivers, regions=tuple(target.crossover_regions))


def briefed_fit(terms: TakeFitTerms, briefs: Mapping[str, Mapping[str, Any]], passbands: Mapping[str, Any],
                floors: Mapping[str, float], roles: Sequence[str],
                ) -> tuple[BranchFits, dict[str, list[dict[str, Any]]], dict[str, CloudFitTerms]]:
    """One take fitted to each role's brief, the driver door judging each filter: the fits, what the door shrank or
    dropped by role, and the clouds the fit read."""
    verdicts: dict[str, list[dict[str, Any]]] = {}
    vocabularies, clouds = dict(terms.vocabularies), dict(terms.clouds)
    for role, brief in briefs.items():
        judge = door_judge(role, passbands, floors, roles, verdicts, brief)
        vocabularies[role], cloud = briefed(brief, terms.vocabularies[role], terms.clouds.get(role), judge)
        clouds.update({role: cloud} if cloud is not None else {})
    branches, fitted_clouds, _ = fit_take(replace(terms, vocabularies=vocabularies, clouds=clouds), spread_required=False)
    return branches, verdicts, fitted_clouds


def fit_take(terms: TakeFitTerms, *, spread_required: bool = True) -> tuple[BranchFits, dict[str, CloudFitTerms], dict[str, FitVocabulary]]:
    """Every driver of one take fitted; features that move with angle stay uncorrected (ADR-0430)."""
    sections = sections_by_role(list(terms.regions))
    clouds, vocabularies = dict(terms.clouds), dict(terms.vocabularies)

    def fitted() -> BranchFits:
        return fit_branches(terms.drivers, sections=sections, mic_tiers=terms.tiers, vocabulary=vocabularies,
                            cloud=clouds, spread_required=spread_required)

    branches = fitted()
    moving = {role: _moving_feature_bands_hz(branches.fits[role], cloud) for role, cloud in clouds.items()}
    if any(moving.values()):
        clouds = {role: replace(cloud, excluded_bands_hz=(*cloud.excluded_bands_hz, *moving[role]))
                  for role, cloud in clouds.items()}
        vocabularies = {role: replace(vocabulary, boost_excluded_bands_hz=(
            *vocabulary.boost_excluded_bands_hz, *moving.get(role, ()))) for role, vocabulary in vocabularies.items()}
        branches = fitted()
    return branches, clouds, vocabularies


def solved_trims(drivers: Sequence[DriverEvidence], fits: Mapping[str, LinearizationFit],
                 regions: Sequence[CrossoverRegion]) -> dict[str, Any] | None:
    """The one solver's trims after ``fits``' filters, or why it has none; ``None`` for a lone driver (ADR-0466)."""
    if len(drivers) != 2:
        return None
    try:
        return {"committed_db": resolve_trims_after_fit(drivers, fits, regions)}
    except NonFiniteTrimError as exc:
        return unavailable(exc.refusal_reason)
    except ValueError:
        return unavailable("handover_band_unmeasured")


def corner_tunes(terms: TakeFitTerms, composed: Any, presets: Mapping[Any, Any], freqs: np.ndarray,
                 bounds: Mapping[str, Any], roles: Sequence[str],
                 ) -> tuple[dict[Any, tuple[Chain, tuple[float, float]]], list[dict[str, Any]]]:
    """The tune ``fit driver`` makes from ``terms`` (the take, ``composed`` in its curves) at each row's preset: the
    default brief's filters as each driver's response on ``freqs``, and the solved ``(woofer, tweeter)`` trims; and
    an advisory for each row that has none. See ADR-0475."""
    _, briefs = driver_brief(None, terms.vocabularies)
    floors = bounds["boost_gain_below_protection_floor"]["floors_hz"]
    tunes, lacks = {}, []
    for row, preset in presets.items():
        at = terms_at(terms, composed, preset)
        try:
            branches, _, _ = briefed_fit(at, briefs, bounds["passbands_hz"], floors, roles)
            solved = solved_trims(at.drivers, branches.fits, at.regions) or {}
        except EvidenceUnavailable as exc:
            solved = unavailable(exc.reason)
        if "committed_db" not in solved:
            lacks.append(advise("topology", solved["reason"], row._asdict(), 0, 1, "trims").to_dict())
            continue
        tunes[row] = (Chain(*(complex_correction_response(branches.fits[role].filters, freqs) for role in ("woofer", "tweeter"))),
                      (solved["committed_db"]["woofer"], solved["committed_db"]["tweeter"]))
    return tunes, lacks


def kept_driver_takes(manifest: Mapping[str, Any], set_id: str | None) -> tuple[dict[str, str], int, str | None]:
    """Each kept speaker take of a driver set, by id in capture order, with a set that holds it; how many takes
    the driver sets hold; and the default take's id."""
    rows = [(group, take) for group in view_sets(manifest) for take in group["takes"]
            if (group["capture_basis"].get("role") or REGIME_SUMMED) != REGIME_SUMMED and set_id in (None, group["set_id"])]
    latest = latest_measure_takes(rows, key=lambda _, take: (take["take_id"],) if take.get(
        "measurement_purpose") == PURPOSE_SPEAKER else None)
    kept = sorted(latest.values(), key=lambda row: take_order(row[1]))
    # With no set named, the base set's default take: a trial's set is read only when named.
    chosen = default_take([take for group, take in kept if group.get("base")] or [take for _, take in kept])
    return ({take["take_id"]: group["set_id"] for group, take in kept}, len({take["take_id"] for _, take in rows}),
            None if chosen is None else chosen["take_id"])


def kept_positions(manifest: Mapping[str, Any], take_ids: Collection[str]) -> dict[str, int]:
    """Each driver role's distinct microphone positions that hold one of ``take_ids``, the mark included, from a
    manifest read with its records."""
    poses: dict[str, set[tuple[Any, ...]]] = {}
    for group in view_sets(manifest):
        for take in group["takes"]:
            if take["take_id"] in take_ids:
                pose = tuple(take["pose"].get(key) for key in ("kind", "azimuth_deg", "elevation_deg", "distance_m"))
                for role in primary_sweep_bands(ExcitationProgram.from_dict(take["program"])):
                    poses.setdefault(role, set()).add(pose)
    return {role: len(held) for role, held in poses.items()}


def few_position_boosts(section: Mapping[str, Any], manifest: Mapping[str, Any], set_id: str | None) -> list[dict[str, Any]]:
    """One advisory per role a driver section boosts whose kept takes hold fewer microphone positions than a
    cloud needs, from a manifest read with its records."""
    boosted = dict.fromkeys(entry["role"] for entry in section.get("filters", ()) if float(entry["gain"]) > 0.0)
    positions = kept_positions(manifest, kept_driver_takes(manifest, set_id)[0]) if boosted else {}
    return [advise("driver", BOOST_ON_FEW_POSITIONS, {"role": role}, positions.get(role, 0), CLOUD_MIN_POSITIONS,
                   "positions").to_dict()
            for role in boosted if positions.get(role, 0) < CLOUD_MIN_POSITIONS]


def speaker_fit(
    inputs: RoundInputs, manifest: Mapping[str, Any], set_id: str | None, take_id: str | None = None,
    *, clouds_by_set: Mapping[str, CloudFitTerms] | None = None, sources: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """One kept take's fit of each driver it measured, and the trims resolved after it, as the round packet
    carries them."""
    terms = take_fit_terms(inputs, manifest, set_id, take_id, clouds_by_set=clouds_by_set, sources=sources)
    drivers, regions = terms.drivers, list(terms.regions)
    sections = sections_by_role(regions)
    branches, clouds, vocabularies = fit_take(terms)
    trim_decision = solved_trims(drivers, branches.fits, regions)
    finite = {role: _filters_finite(fit) for role, fit in branches.fits.items()}
    handover_shifts = {}
    for role, fit in branches.fits.items():
        grid = np.unique(np.concatenate([
            np.geomspace(section.fc_hz / 2, section.fc_hz * 2, 49)
            for section in sections.get(role, ())
        ])) if sections.get(role) else np.array([])
        correction_db = 20 * np.log10(np.maximum(np.abs(complex_correction_response(fit.filters, grid)), 1e-12))
        handover_shifts[role] = power_mean_db(correction_db) if grid.size and finite[role] else None
    linearization = {driver.role: {
        "boost_evidence": {"design_poses": cloud.n_positions, "band_spread": [asdict(band) for band in cloud.band_spread],
                           "excluded_bands_hz": [list(band) for band in cloud.excluded_bands_hz]},
        "per_filter_boost_cap_db": vocabularies[driver.role].per_filter_boost_cap_db,
        "composed_boost_cap_db": vocabularies[driver.role].composed_boost_cap_db,
        "handover_level_shift_db": handover_shifts[driver.role],
        "fit": (branches.fits[driver.role].to_dict() if finite[driver.role]
                else unavailable_fit(driver.role, REASON_FIT_NOT_FINITE)),
    } for driver in drivers for cloud in [clouds.get(driver.role, CloudFitTerms())]}
    return {"linearization": linearization, "trim_decision": trim_decision}
