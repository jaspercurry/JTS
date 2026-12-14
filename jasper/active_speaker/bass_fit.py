# SPDX-FileCopyrightText: 2026 Jasper Curry
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import math
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, fields
from typing import Any, NamedTuple

import numpy as np
from scipy.optimize import least_squares

from jasper.audio_measurement.analysis import smooth_fractional_octave
from jasper.audio_measurement.band_ladders import BASS_ALIGNMENT_BAND_HZ, BASS_BANDS_HZ
from jasper.audio_measurement.evidence_reasons import REASON_COVERAGE_SHORT, unavailable
from jasper.audio_measurement.trusted_band import TrustedBand, within_trusted
from jasper.audio_routes.output_topology import OutputTopology
from jasper.bass_extension.dynamic import (
    COMPRESSOR_THRESHOLD_DBFS_MAX, LINKWITZ_SOURCE_HZ_MAX, OPTIONAL_FIELDS, DynamicBassDescriptor,
    DynamicBassDescriptorError, as_dynamic_bass_descriptor, dynamic_bass_gain_reserve_db, expected_boost_db,
)
from jasper.dsp_control.camilla_config_contract import DEFAULT_SAMPLE_RATE
from jasper.platform.speaker_layout import measurement_target_id

from .branch_chain import rear_stage_response
from .crossover_v2.bass_prescription import ADVISED_RANGES
from .crossover_v2.position_cycle import curve_band, measured_curve_band
from .crossover_v2._prescription_common import BriefRefused
from .crossover_v2.room_fit import From
from .design_inputs import declared_by_target
from .measurement_bass import qualified_bins
from .output_contract import bass_extension_output_indexes, classify_output_contract
from .rear_calibration import read_rear_calibration

#: The one enclosure :func:`sealed_fit`'s model describes.
SEALED = "sealed"


def smooth_bass_curve(grid: np.ndarray, values: np.ndarray) -> np.ndarray:
    indices = np.flatnonzero(np.isfinite(values))
    # A qualification gap cannot contribute power to either neighbouring region.
    for section in np.split(indices, np.flatnonzero(np.diff(indices) > 1) + 1):
        if section.size:
            values[section] = smooth_fractional_octave(grid[section], values[section], fraction=3)
    return values


class SealedFit(NamedTuple):
    corner_hz: float
    q: float
    residual_db: float
    level_db: float
    model_db: np.ndarray
    #: Per parameter (level, corner, Q): -1 on its lower bound, 1 on its upper, 0 inside (``least_squares``).
    active_mask: np.ndarray


def sealed_fit(freqs: np.ndarray, y_db: np.ndarray, lo: float, hi: float,
               smooth: Callable[[np.ndarray], np.ndarray] = lambda db: db) -> SealedFit:
    """2nd-order high-pass fit of a level curve over lo..hi Hz, its model put
    through ``smooth``, the smoothing the curve had: its corner, Q, rms miss,
    passband level, the fitted curve at the bins it read, and which parameters
    stopped on a bound."""
    sel = (freqs >= lo) & (freqs <= hi)

    def model(p):
        s = 1j * freqs[sel] / p[1]
        return smooth(p[0] + 20 * np.log10(np.abs(s * s / (s * s + s / p[2] + 1))))

    fit = least_squares(lambda p: model(p) - y_db[sel], x0=(np.median(y_db[sel]), 70.0, 0.7),
                        bounds=((-300, ADVISED_RANGES["source_hz"][0], ADVISED_RANGES["source_q"][0]),
                                (300, LINKWITZ_SOURCE_HZ_MAX, 3.0)))
    return SealedFit(float(fit.x[1]), float(fit.x[2]), float(np.sqrt(np.mean(fit.fun ** 2))), float(fit.x[0]),
                     y_db[sel] + fit.fun, fit.active_mask)


def bass_alignment(freqs_hz: np.ndarray, level_db: np.ndarray, band_hz: Sequence[float],
                   trusted: TrustedBand, qualified: np.ndarray) -> dict[str, Any]:
    """The sealed-box alignment one curve fits over ``band_hz`` clipped to its
    trusted band (ADR-0366), from its ``qualified`` bins alone, the curve and
    the model smoothed alike (ADR-0419): the Linkwitz transform's ``source_hz``
    and ``source_q`` (ADR-0359), the fit's rms miss and the bins it read. A band
    left with fewer qualified bins than the fit's three parameters, a corner or
    Q stopped on the fit's bound, or bins that do not straddle the corner
    cannot place it: its coverage gap, naming the trusted band that clipped the
    band and the qualified bins left."""
    grid, level = np.asarray(freqs_hz, dtype=float), np.asarray(level_db, dtype=float)
    within = within_trusted(band_hz, trusted)
    read = (np.asarray(qualified, dtype=bool) & np.isfinite(level) & (grid >= within[0]) & (grid <= within[1])
            if within else np.zeros(grid.shape, dtype=bool))
    count = int(np.count_nonzero(read))
    gap = {"band_hz": list(band_hz), "trusted_band": asdict(trusted), "qualified_bins": count,
           "curve_hz": [float(grid.min()), float(grid.max())] if grid.size else None}
    if count < 3:
        return unavailable(REASON_COVERAGE_SHORT, gap)

    def smoothed(values: np.ndarray) -> np.ndarray:
        full = np.full(grid.shape, np.nan)
        full[read] = values
        return smooth_bass_curve(grid, full)[read]

    freqs, level = grid[read], smoothed(level[read])
    fit = sealed_fit(freqs, level, freqs.min(), freqs.max(), smoothed)
    at_bound = [name for name, active in zip(("source_hz", "source_q"), fit.active_mask[1:]) if active]
    if at_bound or not freqs.min() < fit.corner_hz < freqs.max():
        return unavailable(REASON_COVERAGE_SHORT, {**gap, "source_hz": round(fit.corner_hz, 1),
                                                   "source_q": round(fit.q, 2), "at_bound": at_bound})
    return {"status": "available", "band_hz": [round(float(freqs.min()), 2), round(float(freqs.max()), 2)],
            "source_hz": round(fit.corner_hz, 1), "source_q": round(fit.q, 2), "residual_db": round(fit.residual_db, 2),
            "level_db": round(fit.level_db, 2), "freqs_hz": freqs.round(3).tolist(),
            "measured_db": level.round(3).tolist(), "model_db": fit.model_db.round(3).tolist()}


def take_alignment(record: Mapping[str, Any], curve: Mapping[str, Any], bands: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """:func:`bass_alignment` of one take's banked ``curve`` as played through the room: inside the band
    banked on it, over the bins its bass ``bands`` qualify. A curve that cannot be read raises
    ``ValueError``; one banked with no band refuses by that field."""
    parsed = measured_curve_band(curve)
    if parsed is None:
        raise ValueError(f"the banked {curve.get('role')} curve is unreadable")
    freqs, level, (low, high) = parsed
    spoken = (freqs >= low) & (freqs <= high)
    freqs = freqs[spoken]
    return bass_alignment(freqs, level[spoken], BASS_ALIGNMENT_BAND_HZ, curve_band(record, curve), qualified_bins(freqs, bands))


def bass_enclosures(draft: Mapping[str, Any]) -> dict[str, str]:
    """Each measurement target the bass extension boosts and its declared ``enclosure_kind``, ``unknown`` when
    it declares none; none for a draft whose topology cannot be read."""
    try:
        contract = classify_output_contract(OutputTopology.from_mapping(draft.get("topology")))
    except ValueError:
        return {}
    boosted = bass_extension_output_indexes(contract)
    cabinets = declared_by_target(draft, "cabinet")
    return {target: (cabinets.get(target) or {}).get("enclosure_kind") or "unknown"
            for target in sorted({measurement_target_id(item.role, item.output_variant)
                                  for item in contract.assignments if item.physical_output_index in boosted})}


#: The bass brief, by key: its shape and its default, or the rule that sets it (``fit bass --help`` prints both).
BASS_BRIEF: dict[str, tuple[str, Any]] = {
    "source": ('"median" | {"take": "<id start>"} | {"hz": n, "q": n}', "median"),
    "target_hz": ("Hz, above 0 (the door takes it below the source corner)", From("none: the answer is the price list")),
    "target_q": ("Q, above 0", 0.707),
    "threshold_dbfs": (f"dBFS at the woofer output, at most {COMPRESSOR_THRESHOLD_DBFS_MAX:g}",
                       From("none: the engineer's, from the amplifier (docs bass); the fit takes the rear excess off")),
    "detector_lowpass_hz": ("Hz, above 0", From("the source corner, rounded up to a whole hertz")),
    "delta_highpass_hz": ("Hz, above 0", From("target_hz/2^(1/3), to 0.1 Hz")),
}
#: The engineer's two choices: without both the answer prices targets and makes no section.
BASS_CHOICES = ("target_hz", "threshold_dbfs")
_THIRD_OCTAVE = 2.0 ** (1.0 / 3.0)
_LADDER_ROWS = 5


def bass_brief(raw: Any) -> dict[str, Any]:
    """The brief as typed, its type and sign checked, ``source`` and ``target_q`` filled; the door judges the rest."""
    raw = {} if raw is None else raw
    if not isinstance(raw, Mapping):
        raise BriefRefused("brief", "a brief must be a JSON object", {"valid": list(BASS_BRIEF)})
    if unknown := sorted(set(raw) - set(BASS_BRIEF)):
        raise BriefRefused(unknown[0], f"unknown brief field(s): {', '.join(map(str, unknown))}", {"valid": list(BASS_BRIEF)})
    brief = {"source": raw.get("source", "median"), "target_q": raw.get("target_q", BASS_BRIEF["target_q"][1]),
             **{key: raw[key] for key in BASS_BRIEF if key in raw and key not in ("source", "target_q")}}
    source = brief["source"]
    if source != "median" and not (isinstance(source, Mapping) and set(source) in ({"take"}, {"hz", "q"})):
        raise BriefRefused("source", 'source is "median", {"take": ...} or {"hz": ..., "q": ...}',
                           {"valid": ["median", {"take": "<id start>"}, {"hz": "<hz>", "q": "<q>"}]})
    numbers = {key: brief[key] for key in BASS_BRIEF.keys() - {"source"} if key in brief}
    numbers.update({f"source.{key}": source[key] for key in ("hz", "q")} if isinstance(source, Mapping) and "hz" in source else {})
    for key, value in numbers.items():
        limit = COMPRESSOR_THRESHOLD_DBFS_MAX if key == "threshold_dbfs" else 0.0
        valid = BASS_BRIEF.get(key, ("a number above 0",))[0]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise BriefRefused(key, f"{key} must be a finite number", {"value": value, "valid": valid})
        if value > limit if key == "threshold_dbfs" else value <= limit:
            raise BriefRefused(key, f"{key} is outside its range", {"value": value, "limit": limit, "valid": valid})
    return brief


def bass_source(choice: Any, fits: Sequence[tuple[str, Mapping[str, Any]]]) -> dict[str, Any] | None:
    """The corner and Q the transform starts from: the brief's own, one take's fit, or the median over ``fits``
    (each take's id and its ``source_hz``/``source_q``); ``None`` when the round holds no fit to read."""
    if isinstance(choice, Mapping) and "hz" in choice:
        return {"hz": float(choice["hz"]), "q": float(choice["q"]), "from": "brief"}
    if isinstance(choice, Mapping):
        named = [(take, fit) for take, fit in fits if str(take).startswith(str(choice["take"]))]
        if len(named) != 1:
            raise BriefRefused("source", "source.take names no one fitted take", {"valid": [take for take, _ in fits]})
        (take, fit), = named
        return {"hz": fit["source_hz"], "q": fit["source_q"], "from": take}
    if not fits:
        return None
    return {"hz": round(float(np.median([fit["source_hz"] for _, fit in fits])), 1),
            "q": round(float(np.median([fit["source_q"] for _, fit in fits])), 2), "from": "median", "n_fits": len(fits)}


def bass_section(source: Mapping[str, Any], brief: Mapping[str, Any]) -> dict[str, Any]:
    """The bass section the brief asks for: the Linkwitz transform from ``source`` to the target, the two corners
    by their brief rules, and every optional field at the descriptor's own default. ``brief`` holds a target."""
    target = brief["target_hz"]
    return {"linkwitz_transform": {"source_hz": source["hz"], "source_q": source["q"],
                                   "target_hz": target, "target_q": brief["target_q"]},
            "detector_lowpass_hz": brief.get("detector_lowpass_hz", math.ceil(source["hz"])),
            "delta_highpass_hz": brief.get("delta_highpass_hz", round(target / _THIRD_OCTAVE, 1)),
            "compressor_threshold_dbfs": brief.get("threshold_dbfs"),
            **{field.name: field.default for field in fields(DynamicBassDescriptor) if field.name in OPTIONAL_FIELDS}}


def rear_excess(rear: Mapping[str, Any] | None, detector_hz: float) -> dict[str, Any]:
    """How far the rear woofer's output runs over the front's, from the lowest bass band's floor to the detector's
    corner: its peak in dB, never below 0, and where. The detector reads the front and the amplifier clips on the
    louder channel, so the threshold gives this much up. ``None`` or an empty ``rear`` is no rear stage; a rear
    document in any other shape raises :class:`RearCalibrationError`. See ADR-0480."""
    if not rear:
        return {"db": 0.0, "at_hz": None}
    floor = BASS_BANDS_HZ[0][0]
    freqs = np.geomspace(floor, max(floor, detector_hz), 64)
    summed, direct = rear_stage_response(read_rear_calibration(rear, sample_rate=DEFAULT_SAMPLE_RATE), freqs)
    level = 20.0 * np.log10(np.maximum(np.abs(summed), 1e-12) / np.abs(direct))
    peak = int(np.argmax(level))
    return {"db": round(max(0.0, float(level[peak])), 2), "at_hz": round(float(freqs[peak]), 1)}


class BassRefused(ValueError):
    """A section the descriptor refuses: its code and field, and the number its bound refused."""

    def __init__(self, error: DynamicBassDescriptorError) -> None:
        super().__init__(str(error))
        self.reason, self.field = error.reason, error.field
        self.breach = error.breach


def bass_cost(section: Mapping[str, Any]) -> dict[str, Any]:
    """The boost at the target and at the low bass bands' floors, by hertz, and the reserve the owner prices, dB.
    The threshold enters neither, so a section the engineer has not set one on is priced at full scale. Raises
    :class:`BassRefused` for a section the descriptor refuses."""
    try:
        descriptor = as_dynamic_bass_descriptor({**section, "compressor_threshold_dbfs": COMPRESSOR_THRESHOLD_DBFS_MAX})
    except DynamicBassDescriptorError as exc:
        raise BassRefused(exc) from exc
    points = sorted({descriptor.linkwitz_transform.target_hz, *(low for low, _ in BASS_BANDS_HZ[:3])})
    return {"boost_db": [[hz, round(db, 1)] for hz, db in zip(points, expected_boost_db(descriptor, points))],
            "reserve_db": round(dynamic_bass_gain_reserve_db(descriptor), 1)}


def bass_ladder(source: Mapping[str, Any], brief: Mapping[str, Any]) -> tuple[list[list[float]], dict[str, Any] | None]:
    """``[target_hz, reserve_db]`` from the source corner (no extension) down in thirds of an octave, each a
    section of its own: the brief's source, ``target_q`` and corners, every other field at its default, to the
    first target the descriptor refuses; with that rung's ``at_hz`` and ``code``, ``None`` for a full ladder. A
    first rung whose transform it refuses raises :class:`BassRefused`: the source or the Q cannot be extended."""
    table = [[source["hz"], 0.0]]
    for step in range(1, _LADDER_ROWS):
        target = round(source["hz"] / _THIRD_OCTAVE ** step, 1)
        try:
            table.append([target, bass_cost(bass_section(source, {**brief, "target_hz": target}))["reserve_db"]])
        except BassRefused as exc:
            if step == 1 and exc.field == "linkwitz_transform":
                raise
            return table, {"at_hz": target, "code": exc.reason}
    return table, None

