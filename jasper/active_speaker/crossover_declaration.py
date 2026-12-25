"""The crossover geometry Sound DECLARES, and the change one candidate asks for.

``/sound``'s design draft spells a crossover as ``frequency_hz`` / ``filter_type`` / ``slope_db_per_octave``; a
measured candidate's :class:`~jasper.active_speaker.profile.CrossoverRegion` spells the same fact as ``fc_hz`` /
``target_type`` / ``order``. This is the one place the two are compared.

``measurement_emit.require_candidate_speaker_identity`` compares the candidate's ``source_preset``, crossover regions
included, with the preset recompiled *now* from the saved declaration. So a candidate measured at a crossover the
declaration does not carry can be applied only after the declaration carries it. The change is derived from the
candidate, never from a recommendation about it, so the declaration and the emitted graph cannot disagree. Nothing
here writes: ``jasper.web.sound_design_draft.apply_measured_crossover_geometry`` does.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from jasper.platform.json_fields import finite_float, issue
from .driver_protection import (
    format_protection_hz,
    protection_highpass_floor_satisfied,
)
from .test_signal_plan import (
    declared_protection_floor_hz,
    strictest_crossover_highpass_hz,
)
from .declaration_vocabulary import (
    declaration_filter_type,
    declaration_slope_db_per_octave,
    same_declared_filter_type,
)

__all__ = [
    "CROSSOVER_BELOW_DECLARED_FLOOR",
    "CrossoverBelowDeclaredFloor",
    "CrossoverDeclarationChange",
    "CrossoverGeometry",
    "assert_crossover_honours_declared_floor",
    "declaration_change_for_candidate",
    "declared_crossover_geometry",
    "matching_declared_candidate_index",
    "preset_crossover_geometry",
]

#: Frequencies this close are the same declared corner.
FC_SAME_HZ_TOL = 0.05

#: Slopes this close are the same declared slope. Tighter than the frequency tolerance on purpose:
#: ``declaration_vocabulary._slope_to_lr_order`` compiles exactly 12 / 24 / 48 dB/octave and refuses anything 0.01
#: away, so a looser tolerance could call two slopes the same that compile to different orders.
SLOPE_SAME_DB_TOL = 0.005

#: The role whose declared protection floor bounds a crossover corner.
_PROTECTED_ROLE = "tweeter"

CROSSOVER_BELOW_DECLARED_FLOOR = "crossover_below_declared_protection_floor"


class CrossoverBelowDeclaredFloor(ValueError):
    """A crossover corner sits below the protected driver's declared floor; the blocker's ``evidence`` holds both."""

    def __init__(self, message: str, evidence: Mapping[str, Any]) -> None:
        super().__init__(message)
        self.reason = CROSSOVER_BELOW_DECLARED_FLOOR
        self.issues = [{**issue("blocker", self.reason, message), "evidence": dict(evidence)}]


@dataclass(frozen=True)
class CrossoverGeometry:
    """One crossover in the *declared* spellings (``"Linkwitz-Riley"``, ``24.0``), never the preset's compiled ones
    (``"LinkwitzRiley"``, ``order=4``): this value is written back into ``/sound``.
    """

    fc_hz: float
    filter_type: str
    slope_db_per_octave: float

    def same_filter_as(self, other: "CrossoverGeometry") -> bool:
        """Asked of the module that compiles it: a household's ``"LR"`` is not a crossover change."""

        return same_declared_filter_type(self.filter_type, other.filter_type)

    def matches(self, other: "CrossoverGeometry") -> bool:
        return (
            math.isclose(self.fc_hz, other.fc_hz, abs_tol=FC_SAME_HZ_TOL)
            and self.same_filter_as(other)
            and math.isclose(
                self.slope_db_per_octave,
                other.slope_db_per_octave,
                abs_tol=SLOPE_SAME_DB_TOL,
            )
        )


@dataclass(frozen=True)
class CrossoverDeclarationChange:
    """``configured`` is read from the live draft, and the writer compares it before it writes; ``selected`` is read
    off the candidate's preset.
    """

    between_roles: tuple[str, str]
    configured: CrossoverGeometry
    selected: CrossoverGeometry


def _finite_positive(value: Any) -> float | None:
    number = finite_float(value)
    return number if number is not None and number > 0 else None


def preset_crossover_geometry(
    preset: Any,
) -> tuple[tuple[str, str], CrossoverGeometry] | None:
    """The single crossover a preset declares, in the declaration's vocabulary. ``None`` for anything but exactly one
    region compiled from one declared filter: a three-way declares two entries and this seam writes one.
    """

    regions = tuple(getattr(preset, "crossover_regions", None) or ())
    if len(regions) != 1:
        return None
    region = regions[0]
    fc_hz = _finite_positive(getattr(region, "fc_hz", None))
    filter_type = declaration_filter_type(getattr(region, "target_type", None))
    slope = declaration_slope_db_per_octave(getattr(region, "order", None))
    lower = str(getattr(region, "lower_driver", "") or "")
    upper = str(getattr(region, "upper_driver", "") or "")
    if fc_hz is None or filter_type is None or slope is None or not lower or not upper:
        return None
    return (lower, upper), CrossoverGeometry(
        fc_hz=fc_hz, filter_type=filter_type, slope_db_per_octave=slope
    )


def matching_declared_candidate_index(
    candidates: Sequence[Any], between_roles: tuple[str, str]
) -> int | None:
    """Index of the ONE declared crossover entry for ``between_roles``; ``None`` when it is missing or ambiguous."""

    matches = [
        index
        for index, item in enumerate(candidates)
        if isinstance(item, Mapping)
        and tuple(item.get("between_roles") or ()) == between_roles
    ]
    return matches[0] if len(matches) == 1 else None


def declared_crossover_geometry(
    design_draft: Any, between_roles: tuple[str, str]
) -> CrossoverGeometry | None:
    """What ``/sound`` declares for ``between_roles`` right now. ``None`` too for an entry omitting any of the three
    fields: ``design_draft`` drops empty fields on save, and a slope nobody declared must not be made up.
    """

    manual = design_draft.get("manual_settings") if isinstance(design_draft, Mapping) else None
    if not isinstance(manual, Mapping):
        return None
    raw = manual.get("crossover_candidates")
    candidates = list(raw) if isinstance(raw, list) else []
    index = matching_declared_candidate_index(candidates, between_roles)
    if index is None:
        return None
    entry = candidates[index]
    fc_hz = _finite_positive(entry.get("frequency_hz"))
    slope = _finite_positive(entry.get("slope_db_per_octave"))
    filter_type = entry.get("filter_type")
    if fc_hz is None or slope is None or not isinstance(filter_type, str) or not filter_type:
        return None
    return CrossoverGeometry(
        fc_hz=fc_hz, filter_type=filter_type, slope_db_per_octave=slope
    )


def declaration_change_for_candidate(
    *, source_preset: Any, design_draft: Any
) -> CrossoverDeclarationChange | None:
    """The declaration change this candidate needs. ``None`` writes nothing to ``/sound``: the candidate was measured
    at the declared crossover, or the two cannot be reconciled.
    """

    resolved = preset_crossover_geometry(source_preset)
    if resolved is None:
        return None
    between_roles, selected = resolved
    configured = declared_crossover_geometry(design_draft, between_roles)
    if configured is None or configured.matches(selected):
        return None
    return CrossoverDeclarationChange(
        between_roles=between_roles, configured=configured, selected=selected
    )


def assert_crossover_honours_declared_floor(preset: Any) -> None:
    """Refuse a preset whose crossover is below the protected driver's floor: the apply path's BOUNDARY re-check, on
    the emit gate's own condition (``driver_protection.protection_highpass_floor_satisfied``). *At* the floor is
    legal, an undeclared floor is honoured unchanged, and a declared floor with no readable corner is refused.
    """

    floor_hz = declared_protection_floor_hz(preset, _PROTECTED_ROLE)
    crossover_hz = strictest_crossover_highpass_hz(preset, _PROTECTED_ROLE)
    if protection_highpass_floor_satisfied(
        highpass_hz=crossover_hz, floor_hz=floor_hz
    ):
        return
    # Unreachable with floor_hz None: the shared predicate honours an absent floor.
    assert floor_hz is not None
    floor = format_protection_hz(floor_hz)
    if crossover_hz is None:
        detail = (
            "this speaker declares no crossover corner that high-passes the "
            f"{_PROTECTED_ROLE}, so it cannot be proven to honour that "
            f"driver's own declared protective high-pass floor of {floor}"
        )
    else:
        detail = (
            f"it crosses at {format_protection_hz(crossover_hz)}, below the "
            f"{_PROTECTED_ROLE}'s own declared protective high-pass floor of "
            f"{floor}; raise the crossover to at least {floor} (or correct "
            "that driver's declared required_protection_filters)"
        )
    raise CrossoverBelowDeclaredFloor(
        "refusing to apply this crossover: " + detail,
        {**({} if crossover_hz is None else {"value": crossover_hz}), "limit": floor_hz, "unit": "Hz"},
    )


def manual_settings_for_crossover(draft: Mapping[str, Any], between_roles: tuple[str, str], selected: CrossoverGeometry) -> dict[str, Any]:
    manual = dict(draft.get("manual_settings") or {})
    candidates = [dict(row) for row in manual.get("crossover_candidates", [])]
    index = matching_declared_candidate_index(candidates, between_roles)
    if index is None:
        raise ValueError("Sound's matching crossover setting is missing or ambiguous")
    candidates[index].update(frequency_hz=float(selected.fc_hz), filter_type=selected.filter_type,
                             slope_db_per_octave=float(selected.slope_db_per_octave))
    return {**manual, "crossover_candidates": candidates}
