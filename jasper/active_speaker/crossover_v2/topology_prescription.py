# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""ONE crossover corner and its order, PINNED for one round.

Pure functions, no I/O. A pinned round SOLVES at the named topology (trims,
linearization and delay re-solve underneath it).

Two hard limits refuse: a corner below the upper driver's declared floor
(:func:`.corner_admissibility._fc_rejection`) and an ``order * 6`` dB/octave
slope below the protected role's PUBLISHED condition. The slope check lives
here because nothing downstream enforces a crossover slope above 12
dB/octave. A corner above the lower driver's declared band, or below
the upper driver's band edge, is an advisory (ADR-0461, ADR-0471). Polarity is refused outright: it is
:mod:`.alignment_prescription`'s field. Refusals raise and are never clamped
or inherited.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from functools import partial
from typing import Any, Mapping

from jasper.platform.json_fields import finite_float

from ..driver_protection import PROTECTION_SLOPE_FLOOR_DB_PER_OCTAVE
from ..profile import SUPPORTED_LR_ORDERS
from ._prescription_common import Advisory, BlendPrescriptionRefused, advise, finite_number, read_artifacts
from .corner_admissibility import (
    FC_REJECT_ABOVE_LOWER_DRIVER_BAND,
    FC_REJECT_BELOW_DECLARED_FLOOR,
    _fc_rejection,
    recornered_preset,
)

__all__ = [
    "TOPOLOGY_ADVISORY_CODES",
    "TOPOLOGY_AUTHORITY_OPERATOR_PINNED",
    "TOPOLOGY_BELOW_UPPER_DRIVER_BAND",
    "TOPOLOGY_NO_CROSSOVER_REGION",
    "TOPOLOGY_PRESCRIPTION_KIND",
    "TOPOLOGY_PRESCRIPTION_REFUSAL_REASONS",
    "TOPOLOGY_PRESCRIPTION_SCHEMA_UNSUPPORTED",
    "TOPOLOGY_PRESCRIPTION_SCHEMA_VERSION",
    "TopologyPrescription",
    "TopologyPrescriptionRefused",
    "apply_topology_pin",
    "candidate_topology",
    "read_topology_prescription",
    "topology_prescription_response_format",
]

#: A document naming another version is refused, never best-effort parsed.
TOPOLOGY_PRESCRIPTION_SCHEMA_VERSION = 1

#: The ``kind`` discriminator, distinct from every sibling class's own string.
TOPOLOGY_PRESCRIPTION_KIND = "jts_crossover_topology_prescription"

#: Stamped by the gate onto every accepted prescription: a topology pin has no
#: measured ranking authority.
TOPOLOGY_AUTHORITY_OPERATOR_PINNED = "operator_pinned_no_measured_ranking"

#: The closed refusal vocabulary: a caller branches on a code, never on prose.
TOPOLOGY_MALFORMED = "topology_malformed"
TOPOLOGY_FC_INVALID = "topology_fc_invalid"
#: A way-1 speaker has no corner to re-topologize.
TOPOLOGY_NO_CROSSOVER_REGION = "topology_no_crossover_region"
TOPOLOGY_ORDER_INVALID = "topology_order_invalid"
#: An order the graph cannot emit; sends a prescriber to the supported set,
#: not the shape.
TOPOLOGY_ORDER_UNSUPPORTED = "topology_order_unsupported"
#: The published-slope bound: only a manufacturer's PUBLISHED condition may
#: refuse a corner, never the commissioning figure derived from it.
TOPOLOGY_SLOPE_BELOW_DECLARED_REQUIREMENT = "topology_slope_below_declared_requirement"
TOPOLOGY_PRESCRIPTION_SCHEMA_UNSUPPORTED = "topology_prescription_schema_unsupported"
TOPOLOGY_PRESCRIPTION_REFUSAL_REASONS = frozenset({
    TOPOLOGY_MALFORMED,
    TOPOLOGY_FC_INVALID,
    TOPOLOGY_NO_CROSSOVER_REGION,
    TOPOLOGY_ORDER_INVALID,
    TOPOLOGY_ORDER_UNSUPPORTED,
    TOPOLOGY_SLOPE_BELOW_DECLARED_REQUIREMENT,
    TOPOLOGY_PRESCRIPTION_SCHEMA_UNSUPPORTED,
    FC_REJECT_BELOW_DECLARED_FLOOR,
})
#: At or above the floor, below the upper driver's band edge (ADR-0471).
TOPOLOGY_BELOW_UPPER_DRIVER_BAND = "below_upper_driver_band"
#: The topology's taste rules: reported, never refused. See ADR-0461.
TOPOLOGY_ADVISORY_CODES = frozenset({FC_REJECT_ABOVE_LOWER_DRIVER_BAND, TOPOLOGY_BELOW_UPPER_DRIVER_BAND})

#: The field names a prescription may carry. Anything else is refused, so a
#: misspelled ``basis_artifact`` cannot leave a round claiming an undeclared
#: basis. ``polarity`` is refused BY THIS SET.
_PRESCRIPTION_FIELDS = frozenset({
    "kind",
    "artifact_schema_version",
    "fc_hz",
    "order",
    "basis_artifacts",
    "basis_note",
    # Tolerated, not required: a request that echoes a receipt is harmless,
    # since the gate overwrites each with what it actually checked.
    "authority",
    "checked_against_floor_hz",
    "checked_against_ceiling_hz",
    "checked_against_slope_db_per_octave",
    "beaming_ceiling_hz",
    "recommended_slope_db_per_octave",
    "slope_db_per_octave",
})


#: One refusal class for the whole prescription family (:mod:`._prescription_common`).
TopologyPrescriptionRefused = BlendPrescriptionRefused

_advise = partial(advise, "topology")


@dataclass(frozen=True)
class TopologyPrescription:
    """A validated crossover corner and order, and what proposed them.

    ``fc_hz`` is the one corner BOTH branches split at, and ``order`` the one
    Linkwitz-Riley order for both (``CrossoverSection`` has no per-role order).
    ``authority`` is stamped by the gate, never chosen.

    The ``checked_against_*`` fields, ``beaming_ceiling_hz`` and
    ``recommended_slope_db_per_octave`` are the GATE's record of what it
    compared this pin to. ``None`` means the record never went through the gate
    or the bound was not declared; a ``None``
    ``checked_against_slope_db_per_octave`` is NOT proof the maker prints no
    slope (an older safety profile reads the same way).
    """

    fc_hz: float
    order: int
    basis_artifacts: tuple[str, ...]
    basis_note: str = ""
    authority: str = ""
    checked_against_floor_hz: float | None = None
    checked_against_ceiling_hz: float | None = None
    checked_against_slope_db_per_octave: float | None = None
    #: The ka/beaming onset this corner was compared to, DISCLOSED and never
    #: enforced. ``None``: the lower driver declared no diameter.
    beaming_ceiling_hz: float | None = None
    #: This build's commissioning recommendation for a protective high-pass
    #: slope (``driver_protection.PROTECTION_SLOPE_FLOOR_DB_PER_OCTAVE``),
    #: DISCLOSED and never enforced: a code figure may not refuse anything.
    #: ``None`` only on a record that has not been through the gate.
    recommended_slope_db_per_octave: float | None = None
    advisories: tuple[Advisory, ...] = ()

    @property
    def slope_db_per_octave(self) -> float:
        """What this order attenuates at, in the units declarations use (``order * 6``)."""
        return float(self.order) * 6.0

    def to_dict(self) -> dict[str, Any]:
        """The receipt's view: what was pinned, and what it cleared."""
        return {
            "artifact_schema_version": TOPOLOGY_PRESCRIPTION_SCHEMA_VERSION,
            "kind": TOPOLOGY_PRESCRIPTION_KIND,
            "fc_hz": self.fc_hz,
            "order": self.order,
            "slope_db_per_octave": self.slope_db_per_octave,
            "basis_artifacts": list(self.basis_artifacts),
            "basis_note": self.basis_note,
            "authority": self.authority,
            "checked_against_floor_hz": self.checked_against_floor_hz,
            "checked_against_ceiling_hz": self.checked_against_ceiling_hz,
            "checked_against_slope_db_per_octave": (
                self.checked_against_slope_db_per_octave
            ),
            "beaming_ceiling_hz": self.beaming_ceiling_hz,
            "recommended_slope_db_per_octave": self.recommended_slope_db_per_octave,
            "advisories": [advisory.to_dict() for advisory in self.advisories],
        }


def _read_order(value: Any) -> int:
    """The Linkwitz-Riley order, strictly, and only one the graph can emit.

    A non-integer is malformed; an unsupported integer asks for a filter this
    system does not build. A float is refused, never truncated (``int(4.7)``
    is a silently different candidate).
    """
    if isinstance(value, bool) or not isinstance(value, int):
        raise TopologyPrescriptionRefused(
            TOPOLOGY_ORDER_INVALID,
            f"order must be an integer, got {type(value).__name__}",
        )
    if value not in SUPPORTED_LR_ORDERS:
        raise TopologyPrescriptionRefused(
            TOPOLOGY_ORDER_UNSUPPORTED,
            f"order must be one of {sorted(SUPPORTED_LR_ORDERS)}, got {value}",
        )
    return int(value)


def _parse_prescription(raw: Mapping[str, Any]) -> TopologyPrescription:
    """The shape and the provenance, and NOT the bounds."""
    if not isinstance(raw, Mapping):
        raise TopologyPrescriptionRefused(
            TOPOLOGY_MALFORMED,
            f"a prescription must be a mapping, got {type(raw).__name__}",
        )
    unknown = sorted(set(raw) - _PRESCRIPTION_FIELDS)
    if unknown:
        raise TopologyPrescriptionRefused(
            TOPOLOGY_MALFORMED,
            f"unknown prescription field(s): {', '.join(unknown)}",
        )
    if raw.get("kind") != TOPOLOGY_PRESCRIPTION_KIND:
        raise TopologyPrescriptionRefused(
            TOPOLOGY_MALFORMED,
            f"a prescription must name kind={TOPOLOGY_PRESCRIPTION_KIND!r}, "
            f"got {raw.get('kind')!r}",
        )
    version = raw.get("artifact_schema_version")
    if version != TOPOLOGY_PRESCRIPTION_SCHEMA_VERSION:
        raise TopologyPrescriptionRefused(
            TOPOLOGY_PRESCRIPTION_SCHEMA_UNSUPPORTED,
            f"this build speaks topology-prescription schema "
            f"{TOPOLOGY_PRESCRIPTION_SCHEMA_VERSION}, got {version!r}",
        )
    if "fc_hz" not in raw:
        raise TopologyPrescriptionRefused(
            TOPOLOGY_FC_INVALID, "a prescription must state fc_hz",
        )
    fc_hz = finite_number(raw["fc_hz"], reason=TOPOLOGY_FC_INVALID, field="fc_hz")
    if fc_hz <= 0.0:
        raise TopologyPrescriptionRefused(
            TOPOLOGY_FC_INVALID, f"fc_hz must be above zero, got {fc_hz!r}",
        )
    if "order" not in raw:
        raise TopologyPrescriptionRefused(
            TOPOLOGY_ORDER_INVALID, "a prescription must state its order",
        )
    note = raw.get("basis_note", "")
    authority = raw.get("authority", "")
    if not isinstance(authority, str):
        raise TopologyPrescriptionRefused(
            TOPOLOGY_MALFORMED,
            f"authority must be text, got {type(authority).__name__}",
        )
    return TopologyPrescription(
        fc_hz=fc_hz,
        order=_read_order(raw["order"]),
        basis_artifacts=read_artifacts(raw.get("basis_artifacts")),
        basis_note=note if isinstance(note, str) else "",
        authority=authority,
        checked_against_floor_hz=finite_float(raw.get("checked_against_floor_hz")),
        checked_against_ceiling_hz=finite_float(
            raw.get("checked_against_ceiling_hz")
        ),
        checked_against_slope_db_per_octave=finite_float(
            raw.get("checked_against_slope_db_per_octave")
        ),
        beaming_ceiling_hz=finite_float(raw.get("beaming_ceiling_hz")),
        recommended_slope_db_per_octave=finite_float(
            raw.get("recommended_slope_db_per_octave")
        ),
    )


def read_topology_prescription(
    raw: Mapping[str, Any] | None,
    *,
    declared_floor_hz: float | None,
    lower_driver_ceiling_hz: float | None,
    upper_driver_band_low_hz: float | None,
    minimum_slope_db_per_octave: float | None,
    beaming_ceiling_hz: float | None,
    way_count: int | None = None,
) -> TopologyPrescription | None:
    """THE request gate, and the one place a bound is applied.

    ``None`` when the request carries no prescription. Otherwise a validated
    :class:`TopologyPrescription`, or :class:`TopologyPrescriptionRefused`.

    Every keyword is required and undefaulted so a caller cannot silently lose
    the hardware's own opinion. ``None`` is a legal VALUE: that bound was not
    declared. With no floor every corner is refused; with no ceiling none is advised.

    ``declared_floor_hz`` and ``lower_driver_ceiling_hz`` are
    :func:`~.corner_admissibility._fc_rejection`'s ``hf_hard_floor_hz`` /
    ``lower_driver_hard_ceiling_hz``: the floor refuses, the ceiling advises.
    ``upper_driver_band_low_hz`` advises a corner at or above the floor and
    below it (ADR-0471).
    ``minimum_slope_db_per_octave`` is the PROTECTED (upper) role's PUBLISHED
    high-pass condition only; ``None`` means none is on the safety profile, and
    the commissioning figure never stands in.

    Bounds are INCLUSIVE at every edge. ``way_count`` ``1`` has no corner to
    pin; ``None`` means the caller did not state it.
    """
    if raw is None:
        return None
    # Before the parse: a way-1 main declares no crossover.
    if way_count == 1:
        raise TopologyPrescriptionRefused(
            TOPOLOGY_NO_CROSSOVER_REGION,
            "this speaker is full_range_passive (way-1): it has no crossover "
            "region, so there is no corner or order to re-topologize",
        )
    if declared_floor_hz is None:
        raise TopologyPrescriptionRefused(
            TOPOLOGY_MALFORMED, "the upper driver declares no floor a corner must sit above",
        )
    ceiling = math.inf if lower_driver_ceiling_hz is None else float(lower_driver_ceiling_hz)
    prescription = _parse_prescription(raw)
    # Frequency before slope: they send a prescriber to different places.
    # ``corner_admissibility._fc_rejection`` names the bound a corner crosses.
    # It has no beaming term; the onset rides ``beaming_ceiling_hz`` as disclosure.
    reason = _fc_rejection(prescription.fc_hz, float(declared_floor_hz), ceiling)
    if reason == FC_REJECT_BELOW_DECLARED_FLOOR:
        raise TopologyPrescriptionRefused(
            reason,
            f"{prescription.fc_hz:.1f} Hz is below the upper driver's declared "
            f"floor of {float(declared_floor_hz):.1f} Hz",
            evidence={"value": prescription.fc_hz, "limit": float(declared_floor_hz), "unit": "Hz"},
        )
    if minimum_slope_db_per_octave is not None:
        published_slope = float(minimum_slope_db_per_octave)
        if prescription.slope_db_per_octave < published_slope:
            raise TopologyPrescriptionRefused(
                TOPOLOGY_SLOPE_BELOW_DECLARED_REQUIREMENT,
                f"order {prescription.order} crosses at "
                f"{prescription.slope_db_per_octave:.0f} dB/octave, below the "
                f"protected driver's published minimum of {published_slope:g} "
                "dB/octave",
                evidence={"value": prescription.slope_db_per_octave, "limit": published_slope, "unit": "dB/octave"},
            )
    at = {"fc_hz": prescription.fc_hz}
    advisories = tuple(one for one in (
        _advise(reason, at, prescription.fc_hz, ceiling, "Hz") if reason == FC_REJECT_ABOVE_LOWER_DRIVER_BAND else None,
        _advise(TOPOLOGY_BELOW_UPPER_DRIVER_BAND, at, prescription.fc_hz, float(upper_driver_band_low_hz), "Hz")
        if upper_driver_band_low_hz is not None and prescription.fc_hz < float(upper_driver_band_low_hz) else None,
    ) if one is not None)
    # What the bounds were evaluated against, plus the authority caveat.
    return replace(
        prescription,
        authority=TOPOLOGY_AUTHORITY_OPERATOR_PINNED,
        checked_against_floor_hz=float(declared_floor_hz),
        checked_against_ceiling_hz=None if lower_driver_ceiling_hz is None else ceiling,
        checked_against_slope_db_per_octave=(
            None if minimum_slope_db_per_octave is None
            else float(minimum_slope_db_per_octave)
        ),
        beaming_ceiling_hz=(
            None if beaming_ceiling_hz is None else float(beaming_ceiling_hz)
        ),
        recommended_slope_db_per_octave=PROTECTION_SLOPE_FLOOR_DB_PER_OCTAVE,
        advisories=advisories,
    )


def apply_topology_pin(
    prescription: TopologyPrescription | None, *, preset: Any, fc_hz: float | None,
) -> tuple[Any, float | None]:
    """What a pin DOES to a session's topology: ``(preset, fc_hz)``.

    Unchanged when there is no pin. BOTH stages call this, so a round cannot be
    measured at one corner and graded at another.
    """
    if prescription is None:
        return preset, None if fc_hz is None else float(fc_hz)
    return (
        recornered_preset(
            preset, fc_hz=prescription.fc_hz, order=prescription.order,
        ),
        prescription.fc_hz,
    )


def candidate_topology(candidate: Any) -> dict[str, Any] | None:
    """WHERE one built candidate crosses, read off the candidate's OWN preset.

    ``None`` when the candidate declares no crossover region. Duck-typed on
    ``source_preset.crossover_regions``.
    """
    regions = getattr(
        getattr(candidate, "source_preset", None), "crossover_regions", (),
    )
    region = next(iter(regions or ()), None)
    if region is None:
        return None
    fc_hz = finite_float(getattr(region, "fc_hz", None))
    order = getattr(region, "order", None)
    if fc_hz is None or isinstance(order, bool) or not isinstance(order, int):
        return None
    return {"fc_hz": fc_hz, "order": order, "slope_db_per_octave": order * 6.0}


def topology_prescription_response_format() -> dict[str, Any]:
    """What a prescriber writes in a document's ``topology`` section to pin a corner."""
    return {
        "severity": (
            "a refused section refuses the whole document; it is never "
            "clamped to a legal corner and never partially applied"
        ),
        "authority": TOPOLOGY_AUTHORITY_OPERATOR_PINNED,
        "fields": {
            "kind": (
                f"required, must be exactly {TOPOLOGY_PRESCRIPTION_KIND!r}"
            ),
            "artifact_schema_version": (
                "required, must be exactly "
                f"{TOPOLOGY_PRESCRIPTION_SCHEMA_VERSION}"
            ),
            "fc_hz": "required number, the corner BOTH branches split at",
            "order": (
                "required integer, one of "
                + ", ".join(str(o) for o in sorted(SUPPORTED_LR_ORDERS))
                + "; its slope is order * 6 dB/octave. Refused only when the "
                "protected driver's MAKER published a steeper minimum — a "
                "shallower order than this build commissions at is admitted "
                "and disclosed on the record instead"
            ),
            "basis_artifacts": (
                "optional list of names — what proposed this corner"
            ),
            "basis_note": "optional human line beside the artifacts",
        },
        "refusals": sorted(TOPOLOGY_PRESCRIPTION_REFUSAL_REASONS),
        "advisory_codes": sorted(TOPOLOGY_ADVISORY_CODES),
        "not_accepted": {
            "polarity": (
                "pinned in the document's alignment section, which owns the "
                "field; sending it here is refused as an unknown field"
            ),
        },
    }
