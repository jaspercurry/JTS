# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The rear stage's document, computed from the cabinet. See ADR-0479 and ADR-0480."""

from __future__ import annotations

import math
import statistics
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from jasper.active_speaker.graph.output_contract import topology_rear_cabinets
from jasper.active_speaker.graph.rear_stage import KIND, SCHEMA, chain, combo
from jasper.active_speaker.tune.section_rules import Advisory, BriefRefused, advise
from jasper.audio_measurement.evidence_reasons import unavailable
from jasper.audio_measurement.geometry import rig as measurement_geometry
from jasper.audio_measurement.geometry.rig import DeclaredGeometry
from jasper.audio_measurement.response.null_walk import DEFAULT_SOUND_SPEED_M_S
from jasper.camilla.config_contract import DEFAULT_SAMPLE_RATE
from jasper.output.topology import OutputTopology

#: The path around a box is ``depth + BAFFLE_FACTOR x sqrt(4 x width x height / pi)``, m (panel model).
BAFFLE_FACTOR = 0.69
DEFAULT_HANDOVER_HZ = 100.0
MAX_TOP_HZ = 400.0
#: The pair falls back to one woofer's level near ``c / (TOP_FACTOR x path x (1 + r))``, Hz.
TOP_FACTOR = 1.2
MIN_PATTERN_FACTOR = 0.5
#: The seat's bearing off the cabinet's axis, degrees, by the number of sides.
DEFAULT_SEAT_ANGLE_DEGREES = {1: 0.0, 2: 30.0}
#: A 4th-order Linkwitz-Riley low-pass and high-pass at one corner sum to this all-pass.
ALLPASS_Q = 1 / math.sqrt(2)
LR_ORDER = 4
#: Advice thresholds: the wall dip below ``WALL_DIP_FACTOR x hand-over``, a cabinet taller than
#: ``TOWER_RATIO x width`` (the baffle factor is for bookshelf shapes), a top below ``LOW_TOP_HZ``.
WALL_DIP_FACTOR = 1.2
TOWER_RATIO = 2.0
LOW_TOP_HZ = 250.0
#: A measured path this far from the computed one, percent, gets an advisory (ADR-0479, Consequences).
PATH_DIFFERS_PCT = 10.0

REAR_RECIPE_GEOMETRY_UNDECLARED = "rear_recipe_geometry_undeclared"
REAR_WALL_DIP_BELOW_BAND = "rear_wall_dip_below_band"
REAR_CABINET_IS_A_TOWER = "rear_cabinet_is_a_tower"
REAR_BAND_TOP_LOW = "rear_band_top_low"
REAR_PATTERN_FACTOR_HELD = "rear_pattern_factor_held"
REAR_TAKE_GAP_UNREAD = "rear_take_gap_unread"
REAR_TAKE_NOT_OPEN_SPACE = "rear_take_not_open_space"
REAR_MEASURED_PATH_DIFFERS = "rear_measured_path_differs"
REAR_BASIS_STALE = "rear_basis_stale"
#: A declared input that differs from the applied document's by less than this is the same (m, degrees).
BASIS_TOLERANCE = 5e-4
#: Each brief field, and where the recipe takes it from when the brief does not set it.
BRIEF_DEFAULTS = {
    "path_m": f"cabinet_depth_m + {BAFFLE_FACTOR:g} x sqrt(4 x cabinet_width_m x cabinet_height_m / pi)",
    "r": f"cos(toe_in_degrees + seat_angle_degrees), held at {MIN_PATTERN_FACTOR:g} or more",
    "handover_hz": f"{DEFAULT_HANDOVER_HZ:g}",
    "top_hz": f"min({MAX_TOP_HZ:g}, c / ({TOP_FACTOR:g} x path_m x (1 + r)))",
    "level_db": "0",
}
BRIEF_KEYS = frozenset(BRIEF_DEFAULTS)
_POSITIVE_BRIEF_KEYS = ("handover_hz", "top_hz", "path_m")
_CABINET = ("cabinet_width_m", "cabinet_height_m", "cabinet_depth_m")
#: The declared geometry the recipe computes from: the cabinet's outside sizes and its toe-in.
DECLARED_INPUTS = (*_CABINET, "toe_in_degrees")
#: The declared inputs each brief field is computed from when the brief does not set it.
BRIEF_INPUTS = {"path_m": _CABINET, "r": ("toe_in_degrees", "sides")}


@dataclass(frozen=True)
class MeasuredCabinet:
    """An open-space pair take's numbers: the rear's arrival after the front at the on-axis microphone, ms,
    and the rear-over-front level per band as ``(low_hz, high_hz, dB)``."""

    round_id: str
    gap_ms: float
    level_bands: tuple[tuple[float, float, float], ...]

    @property
    def path_m(self) -> float:
        return DEFAULT_SOUND_SPEED_M_S * self.gap_ms / 1e3


def rear_recipe(geometry: DeclaredGeometry | None, *, sides: int | None, sample_rate: int,
                brief: Mapping[str, float] | None = None, measured: MeasuredCabinet | None = None) -> dict[str, Any]:
    """The rear document for this cabinet, or ``rear_recipe_geometry_undeclared`` naming each input it lacks.

    ``brief`` overrides any of :data:`BRIEF_KEYS`; ``level_db`` is the cancellation branch's gain.
    ``measured`` replaces the computed path and the 0 dB level where the brief does not set them: the
    level is the median rear-over-front level of the bands centred in the hand-over to top, held at 0 dB
    or lower. A brief of the wrong shape raises :class:`BriefRefused`.
    """
    brief = _brief({} if brief is None else brief)
    seat_deg = DEFAULT_SEAT_ANGLE_DEGREES[sides] if sides is not None else None
    computed_path_m = _declared_path_m(geometry)
    measured_path_m = None if measured is None else measured.path_m
    path_m = brief["path_m"] if "path_m" in brief else measured_path_m or computed_path_m
    r = brief["r"] if "r" in brief else _declared_r(geometry, seat_deg)
    if path_m is None or r is None:
        held = {**brief, **({"path_m": path_m} if path_m else {})}
        return unavailable(REAR_RECIPE_GEOMETRY_UNDECLARED, {"missing": _undeclared(geometry, held, sides)})
    declared = {name: getattr(geometry, name, None) for name in DECLARED_INPUTS}
    path_m, r = round(path_m, 4), round(r, 4)
    speed = DEFAULT_SOUND_SPEED_M_S
    handover_hz = float(brief.get("handover_hz", DEFAULT_HANDOVER_HZ))
    top_hz = round(brief.get("top_hz", min(MAX_TOP_HZ, speed / (TOP_FACTOR * path_m * (1.0 + r)))), 4)
    measured_level_db = None if measured is None else _band_median_db(measured.level_bands, handover_hz, top_hz)
    level_db = float(brief.get("level_db", 0.0 if measured_level_db is None else measured_level_db))
    used = [key for key, value in (("path_m", measured_path_m), ("level_db", measured_level_db))
            if value is not None and key not in brief]
    delay_ms = round(r * path_m / speed * sample_rate) * 1e3 / sample_rate
    return {
        "kind": KIND, "schema": SCHEMA, "sample_rate_hz": sample_rate,
        "direct_allpass": [{"freq": handover_hz, "q": ALLPASS_Q}, {"freq": top_hz, "q": ALLPASS_Q}],
        "rear": {
            "bass": chain(0.0, 0.0, [combo("LinkwitzRileyLowpass", handover_hz, LR_ORDER)]),
            "cancellation": chain(level_db, delay_ms, [combo("LinkwitzRileyHighpass", handover_hz, LR_ORDER),
                                                       combo("LinkwitzRileyLowpass", top_hz, LR_ORDER)],
                                  inverted=True),
        },
        "rear_muted": False,
        "basis": {"source": "measured" if used else "geometry", **declared, "seat_angle_degrees": seat_deg,
                  "sides": sides, "path_m": path_m, "r": r, "handover_hz": handover_hz, "top_hz": top_hz,
                  "level_db": level_db, "overridden": sorted(brief),
                  **({} if measured is None else {"measured": _measured_basis(measured, used, measured_level_db,
                                                                              computed_path_m)})},
    }


def declared_rear(topology: OutputTopology) -> dict[str, Any] | None:
    """The rear stage of the declared tune: the recipe of the declared cabinet with no brief and no take, or the gap
    that leaves the rear woofer muted; ``None`` when the speaker is not a cardioid. See ADR-0509."""
    cabinets = topology_rear_cabinets(topology)
    if not cabinets:
        return None
    geometry, error = measurement_geometry.read_declared_geometry(measurement_geometry.DEFAULT_PATH)
    if error is not None:
        return unavailable(measurement_geometry.DECLARED_GEOMETRY_UNREADABLE)
    return rear_recipe(geometry, sides=len(cabinets), sample_rate=DEFAULT_SAMPLE_RATE)


def _measured_basis(measured: MeasuredCabinet, used: list[str], level_db: float | None,
                    computed_path_m: float | None) -> dict[str, Any]:
    """What the take measured beside what the cabinet computes, and which of the two the document took."""
    return {"round_id": measured.round_id, "gap_ms": measured.gap_ms, "used": used,
            "path_m": round(measured.path_m, 4), "level_db": level_db,
            "computed_path_m": None if computed_path_m is None else round(computed_path_m, 4),
            "difference_pct": None if computed_path_m is None
            else round(100.0 * (measured.path_m - computed_path_m) / computed_path_m, 1)}


def _band_median_db(bands: Sequence[tuple[float, float, float]], low_hz: float, high_hz: float) -> float | None:
    inside = [level for lo, hi, level in bands if low_hz <= math.sqrt(lo * hi) <= high_hz]
    return round(min(0.0, statistics.median(inside)), 2) if inside else None


def rear_recipe_advice(basis: Mapping[str, Any], cabinet_back_wall_m: float | None) -> list[Advisory]:
    """What the cabinet and the wall cost the recipe's ``basis``, with the numbers; never a refusal (ADR-0461)."""
    advice: list[Advisory] = []
    speed = DEFAULT_SOUND_SPEED_M_S
    handover_hz, depth = basis["handover_hz"], basis["cabinet_depth_m"]
    if cabinet_back_wall_m is not None and depth is not None:
        dip_hz = speed / (4.0 * (cabinet_back_wall_m + depth / 2.0))
        limit_hz = WALL_DIP_FACTOR * handover_hz
        if dip_hz < limit_hz:
            advice.append(advise("rear", REAR_WALL_DIP_BELOW_BAND, {
                "cabinet_back_wall_m": cabinet_back_wall_m,
                "move_closer_than_m": round(speed / (4.0 * limit_hz) - depth / 2.0, 3),
                "or_handover_hz": round(dip_hz / WALL_DIP_FACTOR, 1),
            }, round(dip_hz, 1), limit_hz, "Hz"))
    width, height = basis["cabinet_width_m"], basis["cabinet_height_m"]
    if width is not None and height is not None and height > TOWER_RATIO * width:
        advice.append(advise("rear", REAR_CABINET_IS_A_TOWER, {"cabinet_width_m": width}, height,
                             TOWER_RATIO * width, "m"))
    if basis["top_hz"] < LOW_TOP_HZ:
        advice.append(advise("rear", REAR_BAND_TOP_LOW, {"path_m": basis["path_m"]}, basis["top_hz"], LOW_TOP_HZ,
                             "Hz"))
    if (pct := (basis.get("measured") or {}).get("difference_pct")) is not None and abs(pct) > PATH_DIFFERS_PCT:
        measured = basis["measured"]
        advice.append(advise("rear", REAR_MEASURED_PATH_DIFFERS, {
            "measured_path_m": measured["path_m"], "computed_path_m": measured["computed_path_m"], "adr": "ADR-0479",
        }, pct, PATH_DIFFERS_PCT, "%"))
    if "r" not in basis["overridden"] and (cos := _cos(basis["toe_in_degrees"], basis["seat_angle_degrees"])) < MIN_PATTERN_FACTOR:
        advice.append(advise("rear", REAR_PATTERN_FACTOR_HELD, {
            "toe_in_degrees": basis["toe_in_degrees"], "seat_angle_degrees": basis["seat_angle_degrees"],
        }, round(cos, 4), MIN_PATTERN_FACTOR, "ratio"))
    return advice


def null_degrees(r: float) -> float | None:
    """The bearing of the pair's null off the front, degrees: where cos = -r; none outside -1 to 1."""
    return round(math.degrees(math.acos(-r)), 1) if -1.0 <= r <= 1.0 else None


def rear_basis_changes(document: Mapping[str, Any] | None, geometry: DeclaredGeometry | None,
                       sides: int | None) -> list[dict[str, Any]]:
    """Each input of the recipe's ``document`` whose declared value today is not the one it was computed from.

    An input feeding only a number the brief set or a take measured is not compared; a document whose ``basis`` lacks
    the recipe's inputs (one the recipe did not write) has none."""
    basis = (document or {}).get("basis") or {}
    if not {"overridden", *(name for names in BRIEF_INPUTS.values() for name in names)} <= set(basis):
        return []
    now = {name: getattr(geometry, name, None) for name in DECLARED_INPUTS} | {"sides": sides}
    not_declared = {*(basis.get("overridden") or ()), *(basis.get("measured") or {}).get("used", ())}
    return [{"field": name, "was": basis.get(name), "now": now[name]}
            for key, names in BRIEF_INPUTS.items() if key not in not_declared for name in names
            if not _same(basis.get(name), now[name])]


def _same(was: Any, now: Any) -> bool:
    if isinstance(was, (int, float)) and isinstance(now, (int, float)):
        return math.isclose(was, now, rel_tol=0.0, abs_tol=BASIS_TOLERANCE)
    return was == now


def _brief(raw: Any) -> dict[str, float]:
    """Each brief value a finite real number, and a path or corner above 0; nothing else is judged (ADR-0461)."""
    if not isinstance(raw, Mapping):
        raise BriefRefused("brief", "a brief must be a JSON object")
    if unknown := sorted(set(raw) - BRIEF_KEYS):
        raise BriefRefused(unknown[0], f"unknown brief field(s): {', '.join(map(str, unknown))}",
                           {"valid": sorted(BRIEF_KEYS)})
    for key, value in raw.items():
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise BriefRefused(key, f"{key} must be a finite number")
        if key in _POSITIVE_BRIEF_KEYS and value <= 0:
            raise BriefRefused(key, f"{key} must be above 0", {"value": value, "limit": 0})
    return {key: float(value) for key, value in raw.items()}


def _undeclared(geometry: DeclaredGeometry | None, brief: Mapping[str, float], sides: int | None) -> list[str]:
    """Each input the recipe needs that is not declared and ``brief`` does not override, in :data:`BRIEF_INPUTS` order."""
    return [name for key, names in BRIEF_INPUTS.items() if key not in brief for name in names
            if (sides if name == "sides" else getattr(geometry, name, None)) is None]


def _declared_path_m(geometry: DeclaredGeometry | None) -> float | None:
    if geometry is None or geometry.cabinet_width_m is None or geometry.cabinet_height_m is None \
            or geometry.cabinet_depth_m is None:
        return None
    return geometry.cabinet_depth_m + BAFFLE_FACTOR * math.sqrt(
        4.0 * geometry.cabinet_width_m * geometry.cabinet_height_m / math.pi)


def _declared_r(geometry: DeclaredGeometry | None, seat_deg: float | None) -> float | None:
    if geometry is None or geometry.toe_in_degrees is None or seat_deg is None:
        return None
    return max(MIN_PATTERN_FACTOR, _cos(geometry.toe_in_degrees, seat_deg))


def _cos(toe_in_degrees: float, seat_angle_degrees: float) -> float:
    """The pattern factor before it is held: the null aims at the wall bounce that reaches the seat."""
    return math.cos(math.radians(abs(toe_in_degrees) + seat_angle_degrees))
