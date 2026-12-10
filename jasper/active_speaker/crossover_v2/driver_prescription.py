# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""ONE driver's full-band shape correction, prescribed from outside.

The per-driver intake for the prescriber loop; :mod:`.blend_prescription`
owns the sibling door onto the SUMMED region (same lifecycle, exception type
and packet-fingerprint anchoring). The band is
the DRIVER's declared band (:func:`driver_passbands_from_safety_profile`), not
the crossover region. The band bounds a boost only (ADR-0367): a boost below
its lower edge, the declared protection floor, is refused; every taste
threshold is an advisory in the receipt (ADR-0461).
"""

from __future__ import annotations

from ._prescription_common import (
    RATIONALE_MAX_CHARS, SECTION_PRESCRIPTION_MAX_BYTES, Advisory, advise, parse_peq, peq_list, refuse, read_prescriber, read_rationale,
)

import math
from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from typing import Any

import numpy as np

from jasper.platform.json_fields import finite_float
from jasper.platform.biquad import (
    EVALUABLE_HZ_MAX, EVALUABLE_HZ_MIN, EVALUABLE_Q_MAX, EVALUABLE_Q_MIN, RESPONSE_NYQUIST_HZ,
)

from jasper.active_speaker.branch_chain import (
    CHAIN_GRID_HZ,
    branch_chain_peak_db,
    _evaluation_grid,
    chain_response,
)
from jasper.active_speaker.branch_target import SIGNIFICANT_GAIN_DB, STOPBAND_GAIN_MARGIN_OCTAVES, octave_scaled
from jasper.active_speaker.camilla_yaml import (
    LINEARIZATION_BIQUAD_TYPES,
    linearization_slot,
)
from jasper.active_speaker.driver_protection import (
    declared_protection_highpass_floor_hz,
    declared_protection_lowpass_ceiling_hz,
)
# Three modules must agree on this key name or a hearing-relevant ceiling goes
# quiet.
from jasper.active_speaker.linearization_fit import MIC_TIER_FIELD
from jasper.platform.driver_gain import DRIVER_TRIM_MIN_DB

from .blend_prescription import (
    PACKET_FINGERPRINT_FIELD,
    PROHIBITED_PRESCRIPTION_KEYS,
    find_prohibited_keys,
)
#: The role-keyed bands a proposal is checked against.
DriverPassbands = Mapping[str, tuple[float, float]]

__all__ = [
    "DECLARED_TILT_BOUND_DB_PER_OCTAVE",
    "DRIVER_ADVISORY_CODES",
    "DECLARED_TILT_FIELD",
    "DRIVER_MAX_BOOST_Q",
    "DRIVER_MAX_FILTERS_PER_ROLE",
    "DRIVER_PRESCRIPTION_KIND",
    "DRIVER_PRESCRIPTION_REFUSAL_REASONS",
    "DRIVER_PRESCRIPTION_TOO_LARGE",
    "DRIVER_PRESCRIPTION_SCHEMA_VERSION",
    "LINEARIZATION_CANDIDATE_FIELD",
    "check_driver_document_size",
    "DriverPassbands",
    "DriverPrescription",
    "driver_passbands_from_safety_profile",
    "driver_protection_floors_from_safety_profile",
    "driver_prescription_response_format",
    "driver_prescription_to_candidate_fields",
    "read_driver_prescription",
]


#: Own version, not the blend class's: versioning them together would
#: invalidate the other's in-flight documents.
DRIVER_PRESCRIPTION_SCHEMA_VERSION = 1

DRIVER_PRESCRIPTION_KIND = "jts_crossover_driver_prescription"

#: The candidate field a per-driver prescription lands in: the role-keyed
#: ``MeasuredCrossoverCandidate.linearization``, re-validated by
#: ``camilla_yaml.filters._validated_linearization`` before CamillaDSP.
LINEARIZATION_CANDIDATE_FIELD = "linearization"

DECLARED_TILT_FIELD = "declared_tilt_db_per_octave"

#: Unit check, dB/octave: a larger slope is a value in the wrong slot.
DECLARED_TILT_BOUND_DB_PER_OCTAVE = 3.0


#: Advisory thresholds (ADR-0461): a boost's Q, and the filters one role
#: carries — the fit engine's own ``_PEAKING_Q_MAX`` and ``MAX_FILTERS_PER_DRIVER``.
DRIVER_MAX_BOOST_Q = 8.0
DRIVER_MAX_FILTERS_PER_ROLE = 8


# A SECOND set beside the blend gate's: `filter_outside_region` and
# `filter_outside_passband` name different bands with different owners, so a
# prescriber told the first when the second applied would re-read the crossover
# region while its filter was fine. The exception TYPE is shared.

DRIVER_PRESCRIPTION_TOO_LARGE = "driver_prescription_too_large"
DRIVER_PRESCRIPTION_MALFORMED = "driver_prescription_malformed"
DRIVER_PRESCRIPTION_SCHEMA_UNSUPPORTED = "driver_prescription_schema_unsupported"
DRIVER_PRESCRIPTION_PROHIBITED_FIELD = "driver_prescription_prohibited_field"
FILTER_MALFORMED = "driver_filter_malformed"
FILTER_COUNT_EXCEEDED = "driver_filter_count_exceeded"
ROLE_UNKNOWN = "driver_role_unknown"
PASSBAND_UNAVAILABLE = "driver_passband_unavailable"
#: A boost below its role's band floor: a hard limit (the declared protection floor).
FILTER_OUTSIDE_PASSBAND = "driver_filter_outside_passband"
#: The same floor judged on the composed chain (ADR-0462): a hard limit.
GAIN_BELOW_PROTECTION_FLOOR = "driver_gain_below_protection_floor"
FILTER_Q_OUT_OF_RANGE = "driver_filter_q_out_of_range"
BOOST_ABOVE_PASSBAND = "driver_boost_above_passband"
TRIM_PIN_MALFORMED = "driver_trim_pin_malformed"
DRIVER_EXPECTATION_MALFORMED = "driver_expectation_malformed"


DRIVER_PRESCRIPTION_REFUSAL_REASONS = frozenset({
    DRIVER_PRESCRIPTION_TOO_LARGE,
    DRIVER_PRESCRIPTION_MALFORMED,
    DRIVER_PRESCRIPTION_SCHEMA_UNSUPPORTED,
    DRIVER_PRESCRIPTION_PROHIBITED_FIELD,
    FILTER_MALFORMED,
    ROLE_UNKNOWN,
    PASSBAND_UNAVAILABLE,
    FILTER_OUTSIDE_PASSBAND,
    GAIN_BELOW_PROTECTION_FLOOR,
    TRIM_PIN_MALFORMED,
    DRIVER_EXPECTATION_MALFORMED,
})
#: The driver's taste rules: each is reported, never refused. See ADR-0461.
DRIVER_ADVISORY_CODES = frozenset({FILTER_COUNT_EXCEEDED, FILTER_Q_OUT_OF_RANGE, BOOST_ABOVE_PASSBAND})

#: Top-level fields a proposal may carry. Anything else is refused rather
#: than ignored: a misspelled ``filters`` that silently dropped the whole
#: prescription would be accepted as an empty one.
_PRESCRIPTION_FIELDS = frozenset({
    "artifact_schema_version",
    "kind",
    PACKET_FINGERPRINT_FIELD,
    "prescriber",
    "answers_packet",
    "filters",
    "pinned_trim_db",
    DECLARED_TILT_FIELD,
    "rationale",
    # The gate re-derives these fields if a request supplies them.
    "prescription_class",
    "passbands_hz",
    "rationale_dropped_chars",
    "cuts_outside_passband",
    "composed_boost_db",
    "composed_boost_role",
    "displaced_filters",
    "displaced_boost_db",
    "displaced_boost_role",
})

#: The field ONE filter carries beyond the shared PEQ record.
#: ``role_attenuations_db`` stays PROHIBITED: a prescriber may PIN one role's
#: trim through :data:`_PRESCRIPTION_FIELDS`' ``pinned_trim_db`` only, never
#: write the solver's output field or reach a level through a FILTER.
_ROLE_FIELD = frozenset({"role"})


@dataclass(frozen=True)
class DriverPrescription:
    """A validated per-driver correction and the evidence that justifies it.

    ``filters`` is a TOTAL for every role it names, not a delta; a role the
    document does not name is not changed.

    Every ``int | None`` / ``float | None`` disclosure below separates "nobody
    computed this" (``None``) from "computed, and the answer is none" (``0``).
    The ``displaced_*`` fields also report ``None`` after a request whenever
    the evidence carried no incumbent.
    """

    #: The prescribed biquads, in emission order, each naming its own role.
    filters: tuple[dict[str, Any], ...]
    #: ``"cut"`` or ``"boost"``, derived from the gains and never read from the
    #: document.
    prescription_class: str
    packet_fingerprint: str
    prescriber_model: str
    prescriber_operator: str
    #: The per-role bands the proposal was checked against, as
    #: ``((role, lo_hz, hi_hz), ...)`` sorted by role — a tuple rather than a
    #: mapping so the record stays hashable and ordered.
    passbands_hz: tuple[tuple[str, float, float], ...]
    #: How many characters of the submitted rationale were dropped to fit
    #: :data:`RATIONALE_MAX_CHARS`.
    rationale_dropped_chars: int = 0
    #: How many cuts sit outside their role's declared band — see
    #: :func:`_cuts_outside_passband`.
    cuts_outside_passband: int | None = None
    advisories: tuple[Advisory, ...] = ()
    #: The worst per-role composed boost the gate evaluated, dB.
    composed_boost_db: float | None = None
    #: Which role carried it. The emitter folds by worst BRANCH, so the number
    #: alone cannot say where the spend went.
    composed_boost_role: str | None = None
    #: How many incumbent filters the named roles REPLACE — see
    #: :func:`_check_displaced`.
    displaced_filters: int | None = None
    #: The worst amount the prescribed cascade sits ABOVE the incumbent one,
    #: dB, and the role that carried it (first role wins a tie).
    displaced_boost_db: float | None = None
    displaced_boost_role: str | None = None
    #: Roles whose trim this document NAMES, as ``((role, db), ...)`` sorted by
    #: role. Empty leaves every trim to the solver.
    #:
    #: A named trim is CARRIED, not re-solved: ``candidate_parts.compose_candidate``
    #: folds it over the round's solved value, so a transplanted filter chain
    #: keeps the ABSOLUTE per-driver level it was shaped against. It does NOT
    #: preserve the inter-driver delta; where the two disagree the pinned
    #: branch leaves the ceiling under-used (the safe direction, charged as
    #: headroom).
    #:
    #: Non-positive by the gate, the same bound ``MeasuredCrossoverCandidate``
    #: re-proves: the emitted graph refuses a positive per-driver Gain.
    pinned_trim_db: tuple[tuple[str, float], ...] = ()
    #: The prescriber's own words. NEVER parsed for behaviour.
    rationale: str = ""
    #: The declared voicing tilt, dB/octave, negative for a downward in-room
    #: tilt (methodology §8). Read by no gate.
    declared_tilt_db_per_octave: float | None = None
    answers_packet: bool | None = None

    @property
    def roles(self) -> tuple[str, ...]:
        """Every role this prescription names, in emission order, once each."""
        return tuple(dict.fromkeys(str(entry["role"]) for entry in self.filters))

    def filters_for(self, role: str) -> tuple[dict[str, Any], ...]:
        """This role's filters, in emission order, with ``role`` stripped.

        The emitter's per-branch shape is ``{biquad_type, freq, q, gain}`` and
        ``camilla_yaml.filters._validated_biquad_entry`` refuses the extra field.
        """
        return tuple(
            {key: value for key, value in entry.items() if key != "role"}
            for entry in self.filters
            if entry["role"] == role
        )

    def to_dict(self) -> dict[str, Any]:
        """The receipt's view: what was prescribed, and what justifies it."""
        return {
            "artifact_schema_version": DRIVER_PRESCRIPTION_SCHEMA_VERSION,
            "kind": DRIVER_PRESCRIPTION_KIND,
            "prescription_class": self.prescription_class,
            "filters": [dict(f) for f in self.filters],
            "pinned_trim_db": {role: db for role, db in self.pinned_trim_db},
            "passbands_hz": [
                [role, lo, hi] for role, lo, hi in self.passbands_hz
            ],
            PACKET_FINGERPRINT_FIELD: self.packet_fingerprint,
            "answers_packet": self.answers_packet,
            "prescriber": {
                "model": self.prescriber_model,
                "operator": self.prescriber_operator,
            },
            "rationale_dropped_chars": self.rationale_dropped_chars,
            "cuts_outside_passband": self.cuts_outside_passband,
            "advisories": [advisory.to_dict() for advisory in self.advisories],
            "composed_boost_db": self.composed_boost_db,
            "composed_boost_role": self.composed_boost_role,
            "displaced_filters": self.displaced_filters,
            "displaced_boost_db": self.displaced_boost_db,
            "displaced_boost_role": self.displaced_boost_role,
            DECLARED_TILT_FIELD: self.declared_tilt_db_per_octave,
            "rationale": self.rationale,
        }


# --------------------------------------------------------------------------- #
# the band — read from the driver's OWN declaration
# --------------------------------------------------------------------------- #


def driver_passbands_from_safety_profile(
    profile: Any,
) -> dict[str, tuple[float, float]]:
    """Each role's own declared band, from the confirmed driver-safety profile.

    ``measurement_band_hz`` (the driver's published response range) narrowed by
    the declared protective high-pass and low-pass, then clamped at Nyquist.
    An undeclared protection edge is not invented (the published lower edge
    stands). One chain drives every target of a role, so the role's band is the
    band all its targets share (ADR-0462). A role with a target that has no
    readable band, or whose shared edges cross, is OMITTED rather than guessed.
    """
    targets = profile.get("targets") if isinstance(profile, Mapping) else None
    if not isinstance(targets, Sequence) or isinstance(targets, (str, bytes)):
        return {}
    out: dict[str, tuple[float, float] | None] = {}
    for target in targets:
        if not isinstance(target, Mapping):
            continue
        role = target.get("role")
        if not isinstance(role, str) or not role.strip():
            continue
        role = role.strip()
        band = target.get("measurement_band_hz")
        if not isinstance(band, Sequence) or isinstance(band, (str, bytes)) or len(band) != 2:
            out[role] = None
            continue
        lo, hi = finite_float(band[0]), finite_float(band[1])
        if lo is None or hi is None or not 0.0 < lo < hi:
            out[role] = None
            continue
        floor = declared_protection_highpass_floor_hz(target)
        if floor is not None and floor > lo:
            lo = floor
        ceiling = declared_protection_lowpass_ceiling_hz(target)
        if ceiling is not None and ceiling < hi:
            hi = ceiling
        # A declared band is a datasheet fact and the evaluator's is arithmetic: a
        # supertweeter published to 40 kHz is honest, but a bound past Nyquist is
        # aliased. The edge is clamped, never dropped, and the packet publishes it.
        hi = min(hi, RESPONSE_NYQUIST_HZ)
        if role in out:
            shared = out[role]
            if shared is None:
                continue
            lo, hi = max(lo, shared[0]), min(hi, shared[1])
        out[role] = (lo, hi) if 0.0 < lo < hi else None
    return {role: band for role, band in out.items() if band is not None}


def driver_protection_floors_from_safety_profile(profile: Any) -> dict[str, float]:
    """Each role's declared protective high-pass floor, Hz, strictest target wins.

    A role that declares none is absent: it keeps the corner test alone (ADR-0462).
    """
    targets = profile.get("targets") if isinstance(profile, Mapping) else None
    out: dict[str, float] = {}
    for target in targets if isinstance(targets, list) else ():
        role = target.get("role") if isinstance(target, Mapping) else None
        floor = declared_protection_highpass_floor_hz(target)
        if isinstance(role, str) and role.strip() and floor is not None:
            out[role.strip()] = max(floor, out.get(role.strip(), floor))
    return out


def check_driver_document_size(payload: bytes) -> None:
    """This class's own size bound, applied once the document has named itself.

    See :data:`~._prescription_common.SECTION_PRESCRIPTION_MAX_BYTES`.
    """
    if len(payload) > SECTION_PRESCRIPTION_MAX_BYTES:
        refuse(
            DRIVER_PRESCRIPTION_TOO_LARGE,
            f"a per-driver prescription may be at most "
            f"{SECTION_PRESCRIPTION_MAX_BYTES} bytes, got {len(payload)}",
            max_bytes=SECTION_PRESCRIPTION_MAX_BYTES,
            got_bytes=len(payload),
        )


def _parse_filters(raw: Any) -> tuple[dict[str, Any], ...]:
    """Parse the filter list."""
    out: list[dict[str, Any]] = []
    for position, entry in enumerate(peq_list(raw, reason=FILTER_MALFORMED)):
        # The EMITTER's type set, so a type outside it cannot be accepted here
        # and raise at emission.
        peq = parse_peq(
            entry, reason=FILTER_MALFORMED, where=f"filter {position}",
            biquad_types=LINEARIZATION_BIQUAD_TYPES, extra_fields=_ROLE_FIELD,
        )
        role = entry.get("role")
        if not isinstance(role, str) or not role.strip():
            refuse(
                FILTER_MALFORMED,
                f"filter {position} must name the driver role it belongs to",
            )
        out.append({"role": role.strip(), **peq})
    _check_shelf_placement(out)
    return tuple(out)


def _check_shelf_placement(filters: Sequence[dict[str, Any]]) -> None:
    """The other half of the emitter's filter vocabulary: WHERE a shelf may sit.

    ``camilla_yaml`` accepts a shelf leading a role's chain, or a trailing
    ``Highshelf`` taper after a ``Lowshelf`` lead, and raises on any other
    placement; ``linearization_slot`` is that classifier, consumed rather than
    restated. Applied PER ROLE in document order.
    """
    for role in dict.fromkeys(str(entry["role"]) for entry in filters):
        indexed = [
            (position, entry)
            for position, entry in enumerate(filters)
            if str(entry["role"]) == role
        ]
        role_filters = [entry for _, entry in indexed]
        count = len(role_filters)
        for index, (position, entry) in enumerate(indexed):
            biquad_type = str(entry["biquad_type"])
            if biquad_type == "Peaking":
                continue
            if linearization_slot(index, count, role_filters) != "peak":
                continue
            refuse(
                FILTER_MALFORMED,
                f"filter {position} is a {biquad_type} at position {index} of "
                f"the {role}'s {count} filter(s), which the emitter cannot "
                "build: a shelf may only lead a driver's chain, or (a Highshelf "
                "taper) end it after a Lowshelf lead. Put the shelf first",
                role=role,
                biquad_type=biquad_type,
                role_position=index,
                role_filters=count,
            )


def _outside_band(band: tuple[float, float] | None, freq: float) -> bool:
    return band is None or not band[0] <= freq <= band[1]


def _cuts_outside_passband(
    filters: Sequence[Mapping[str, Any]], passbands: DriverPassbands
) -> int:
    """How many cuts sit outside their role's declared band, or where none is declared.

    **It refuses nothing** (ADR-0367): a cut only removes level, so the band
    bounds a boost alone.
    """
    return sum(
        1
        for entry in filters
        if float(entry["gain"]) <= 0.0
        and _outside_band(passbands.get(str(entry["role"])), float(entry["freq"]))
    )


_advise = partial(advise, "driver")


def check_driver_bounds(
    filters: tuple[dict[str, Any], ...],
    passbands: DriverPassbands,
    branch_roles: Collection[str],
) -> tuple[str, list[Advisory]]:
    """Refuse a shape the DSP cannot realise and a boost below its role's band;
    advise on each taste threshold. Returns the class the gains add up to:
    ``"boost"`` when any gain is positive, else ``"cut"``.

    Only a boost is bounded by its role's band (ADR-0367). The band's lower
    edge is the declared protection floor where one is declared, so a boost
    below it stays refused; past its upper edge a boost is advised (ADR-0461).
    """
    advisories = [
        _advise(FILTER_COUNT_EXCEEDED, {"role": role}, count, DRIVER_MAX_FILTERS_PER_ROLE, "filters")
        for role, count in Counter(str(entry["role"]) for entry in filters).items()
        if count > DRIVER_MAX_FILTERS_PER_ROLE
    ]
    for position, entry in enumerate(filters):
        role = str(entry["role"])
        freq = float(entry["freq"])
        q = float(entry["q"])
        gain = float(entry["gain"])
        band = passbands.get(role)
        if band is None and role not in branch_roles:
            refuse(ROLE_UNKNOWN, f"filter {position} names role {role!r}, which this speaker does not have",
                   role=role, declared_roles=sorted(passbands), speaker_roles=sorted(branch_roles))
        # Past these edges the emitter refuses the corner, round-off at Q up to
        # EVALUABLE_Q_MAX rises above the 24-bit floor, and a boost's realized
        # peak outruns the f64 evaluator. See ADR-0374.
        if not EVALUABLE_HZ_MIN <= freq <= EVALUABLE_HZ_MAX:
            refuse(FILTER_MALFORMED, f"filter {position} at {freq:g} Hz is outside {EVALUABLE_HZ_MIN:g}-"
                   f"{EVALUABLE_HZ_MAX:g} Hz, where this system builds and evaluates it faithfully",
                   role=role, freq_hz=freq, evaluable_hz=[EVALUABLE_HZ_MIN, EVALUABLE_HZ_MAX])
        if not EVALUABLE_Q_MIN <= q <= EVALUABLE_Q_MAX:
            refuse(FILTER_MALFORMED, f"filter {position} Q {q:g} is outside {EVALUABLE_Q_MIN:g}-{EVALUABLE_Q_MAX:g}",
                   q=q, evaluable_q=[EVALUABLE_Q_MIN, EVALUABLE_Q_MAX])
        # 10**(gain/40) is exactly 0.0 below ~-12960 dB, and `biquad_coeffs`
        # divides by it — an uncaught ZeroDivisionError at evaluation time.
        if gain / 40.0 > math.log10(float(np.finfo(np.float64).max)) or 10.0 ** (gain / 40.0) == 0.0:
            refuse(
                FILTER_MALFORMED,
                f"filter {position} gain {gain:g} dB exceeds finite 64-bit "
                "arithmetic and cannot be evaluated or emitted",
            )
        if gain <= 0.0:
            continue
        if band is None:
            refuse(
                PASSBAND_UNAVAILABLE,
                f"filter {position} boosts the {role}, for which this speaker's "
                "evidence declares no band to check it against. The bands come "
                "from --drivers <design draft JSON>'s confirmed driver-safety "
                "profile — its own measurement_band_hz and "
                "required_protection_filters",
                role=role,
            )
        lo, hi = band
        if freq < lo:
            refuse(
                FILTER_OUTSIDE_PASSBAND,
                f"filter {position} boosts at {freq:.1f} Hz, below the {role}'s own "
                f"declared band {lo:.1f}-{hi:.1f} Hz",
                role=role,
                freq_hz=freq,
                passband_hz=[lo, hi],
            )
        at = {"role": role, "filter": position, "freq_hz": freq}
        if freq > hi:
            advisories.append(_advise(BOOST_ABOVE_PASSBAND, at, freq, hi, "Hz"))
        if q > DRIVER_MAX_BOOST_Q:
            advisories.append(_advise(FILTER_Q_OUT_OF_RANGE, at, q, DRIVER_MAX_BOOST_Q, "Q"))
    return ("boost" if any(float(e["gain"]) > 0.0 for e in filters) else "cut"), advisories


#: How densely one role's band is sampled before the filter centres go in.
#: 2048 points over a 3.6-octave band is ~0.0018 octaves, two orders inside a
#: Q-8 filter's own half-power width; it is the BACKGROUND sampling, and
#: :func:`_composed_grid` is what makes a narrow filter's peak visible.
_COMPOSED_GRID_POINTS = 2048


def _composed_grid(
    role_filters: Sequence[Mapping[str, Any]], lo: float, hi: float
) -> np.ndarray:
    """Full-spectrum grid for comparing a replacement with its incumbent.

    Mixed-sign cascades can peak outside their declared band. The dense
    per-band sweep also resolves narrow differences between two cascades.
    """
    return _evaluation_grid(
        role_filters,
        np.concatenate([
            CHAIN_GRID_HZ, np.geomspace(lo, hi, _COMPOSED_GRID_POINTS),
        ]),
    )


def check_protection_floor(
    filters: tuple[dict[str, Any], ...], passbands: DriverPassbands, floors: Mapping[str, float],
) -> None:
    """Refuse boosts that lift a protected role above the limit below floor ÷ 2^margin (ADR-0462).

    Cuts do not count. Below the limit frequency a bell centred at or above it and a
    high shelf only rise with frequency and a low shelf only falls, so the sum of each
    one's gain at the limit (a low shelf's full gain; a bell centred below the limit,
    its full gain) bounds the boosts' composed gain there, with no sampling grid.
    """
    for role, declared in sorted(floors.items()):
        below_hz = octave_scaled(max(passbands.get(role, (declared,))[0], declared), -STOPBAND_GAIN_MARGIN_OCTAVES)
        bound_db = 0.0
        for entry in filters:
            gain = float(entry["gain"])
            if entry["role"] != role or gain <= 0.0:
                continue
            kind = str(entry["biquad_type"])
            if kind == "Lowshelf" or (kind == "Peaking" and float(entry["freq"]) < below_hz):
                bound_db += gain
                continue
            alone = [{k: v for k, v in entry.items() if k != "role"}]
            bound_db += 20.0 * math.log10(abs(complex(chain_response(alone, np.array([below_hz]))[0])))
        if bound_db > SIGNIFICANT_GAIN_DB:
            refuse(GAIN_BELOW_PROTECTION_FLOOR,
                   f"the {role}'s boosts may gain up to {bound_db:.2f} dB below {below_hz:.1f} Hz; there they "
                   f"may gain at most {SIGNIFICANT_GAIN_DB:g} dB, and cuts do not count",
                   role=role, value=bound_db, limit=SIGNIFICANT_GAIN_DB, unit="dB", below_hz=below_hz)


def _check_composed(
    filters: tuple[dict[str, Any], ...], passbands: DriverPassbands,
) -> tuple[float, str | None]:
    """Disclose the largest composed boost across the replacement cascades."""
    worst_boost = 0.0
    worst_role: str | None = None
    for role in sorted(passbands):
        role_filters = [
            {key: value for key, value in entry.items() if key != "role"}
            for entry in filters
            if entry["role"] == role
        ]
        if not role_filters:
            continue
        peak_boost = branch_chain_peak_db(role_filters)
        if not math.isfinite(peak_boost):
            refuse(FILTER_MALFORMED, "cascade cannot be evaluated in finite arithmetic", role=role)
        if peak_boost > 0.0 and (worst_role is None or peak_boost > worst_boost):
            worst_boost, worst_role = peak_boost, role
    return worst_boost, worst_role


def _check_displaced(
    filters: tuple[dict[str, Any], ...],
    incumbent: Mapping[str, Sequence[Mapping[str, Any]]] | None,
    passbands: DriverPassbands,
) -> tuple[int | None, float | None, str | None]:
    """What this document DELETES, and what deleting it changes. Never refuses.

    Returns ``(incumbent filters the named roles replace, the worst amount the
    prescribed cascade sits ABOVE the incumbent one in dB, the role that
    carried it)``, or ``(None, None, None)`` when the evidence carries no
    incumbent. ``filters`` is a TOTAL for every role it names, so an incumbent
    filter a naming document does not repeat is deleted, a change
    :func:`_check_composed` cannot see.

    It DISCLOSES and never refuses: dropping an incumbent cut adds nothing to
    the cascade the emitter charges, and a driver's protective corners are not
    in this map at all (they are ``required_protection_filters``, enforced by
    ``graph_safety``, ``path_safety`` and ``excitation_safety_plan``).

    Measured against the INCUMBENT, which at authoring time is what the speaker
    is playing. A PER-BRANCH number: removing an incumbent BOOST also releases
    the pre-split attenuation it was charged, a whole-speaker step this does
    not report.
    """
    if incumbent is None:
        return None, None, None
    displaced = 0
    worst_boost = 0.0
    worst_role: str | None = None
    for role in sorted({str(entry["role"]) for entry in filters} or incumbent.keys()):
        previous = [dict(entry) for entry in incumbent.get(role) or ()]
        displaced += len(previous)
        if not previous:
            continue
        role_filters = [
            {key: value for key, value in entry.items() if key != "role"}
            for entry in filters
            if entry["role"] == role
        ]
        lo, hi = passbands.get(role, (EVALUABLE_HZ_MIN, EVALUABLE_HZ_MAX))
        # One grid over BOTH cascades, so neither extremum falls between the
        # other's sample points.
        grid = _composed_grid(role_filters + previous, lo, hi)
        delta = 20.0 * np.log10(
            np.maximum(np.abs(np.asarray(chain_response(role_filters, grid))), 1e-12)
            / np.maximum(np.abs(np.asarray(chain_response(previous, grid))), 1e-12)
        )
        peak = max(0.0, float(np.max(delta)))
        # `> 0.0` and first-role-wins, both read off `_check_composed`.
        if peak > 0.0 and (worst_role is None or peak > worst_boost):
            worst_boost, worst_role = peak, role
    return displaced, worst_boost, worst_role


def _declared_tilt(raw: Mapping[str, Any]) -> float | None:
    """Refused rather than dropped, for :func:`_parse_pinned_trim`'s reason: a
    value outside the bound was never written by this door."""
    value = raw.get(DECLARED_TILT_FIELD)
    if value is None:
        return None
    number = finite_float(value)
    bound = DECLARED_TILT_BOUND_DB_PER_OCTAVE
    if number is None or abs(number) > bound:
        refuse(
            DRIVER_EXPECTATION_MALFORMED,
            f"{DECLARED_TILT_FIELD} must be a finite number between {-bound:g} "
            f"and {bound:g}, got {value!r}",
            field=DECLARED_TILT_FIELD, bound=bound,
        )
    return number


def _parse_pinned_trim(
    raw: Any, filters: Sequence[Mapping[str, Any]]
) -> tuple[tuple[str, float], ...]:
    """Pins protect the level context of a replaced or cleared chain."""
    if raw is None:
        return ()
    if not isinstance(raw, Mapping):
        refuse(
            TRIM_PIN_MALFORMED,
            f"pinned_trim_db must be an object keyed by driver role, got "
            f"{type(raw).__name__}",
        )
    named = {str(entry["role"]) for entry in filters}
    out: dict[str, float] = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not key.strip():
            refuse(TRIM_PIN_MALFORMED, "pinned_trim_db keys must name a driver role")
        role = key.strip()
        if role in out:
            # Two keys differing only in whitespace strip to one role; a silent
            # last-wins would ship whichever the dict iterated last.
            refuse(
                TRIM_PIN_MALFORMED,
                f"pinned_trim_db names role {role!r} more than once",
                role=role,
            )
        if filters and role not in named:
            refuse(
                TRIM_PIN_MALFORMED,
                f"pinned_trim_db names role {role!r}, which this document "
                "neither replaces nor clears the chain for",
                role=role,
                document_names=sorted(named),
            )
        db = finite_float(value)
        if db is None:
            refuse(
                TRIM_PIN_MALFORMED,
                f"pinned_trim_db[{role!r}] must be a finite number of dB, got "
                f"{value!r}",
                role=role,
            )
        if db > 0.0 or db < DRIVER_TRIM_MIN_DB:
            refuse(
                TRIM_PIN_MALFORMED,
                f"pinned_trim_db[{role!r}] must be between {DRIVER_TRIM_MIN_DB} "
                "and 0 dB: a per-driver trim attenuates, and the emitted graph "
                "refuses a positive per-driver gain",
                role=role,
                pinned_trim_db=db,
                floor_db=DRIVER_TRIM_MIN_DB,
            )
        out[role] = db
    return tuple(sorted(out.items()))


def _parse_prescription(
    raw: Mapping[str, Any],
) -> tuple[
    tuple[dict[str, Any], ...], tuple[tuple[str, float], ...], str, str, str, str, int
]:
    """Parse the prescription shape, identity and provenance."""
    if not isinstance(raw, Mapping):
        refuse(
            DRIVER_PRESCRIPTION_MALFORMED,
            f"a prescription must be a mapping, got {type(raw).__name__}",
        )
    # BEFORE the unknown-field check: every prohibited key is also an unknown
    # one, so checking shape first would report a prescriber reaching for
    # `role_attenuations_db` as a typo.
    prohibited = sorted(set(find_prohibited_keys(raw)))
    if prohibited:
        refuse(
            DRIVER_PRESCRIPTION_PROHIBITED_FIELD,
            f"a prescription may not name {', '.join(prohibited)}: it supplies "
            "numbers into a fixed shape, never configuration, coefficients, or "
            "a per-role level",
            prohibited=prohibited,
        )
    unknown = sorted(set(raw) - _PRESCRIPTION_FIELDS)
    if unknown:
        refuse(
            DRIVER_PRESCRIPTION_MALFORMED,
            f"unknown prescription field(s): {', '.join(unknown)}",
        )
    if raw.get("kind") != DRIVER_PRESCRIPTION_KIND:
        refuse(
            DRIVER_PRESCRIPTION_MALFORMED,
            f"a prescription must name kind={DRIVER_PRESCRIPTION_KIND!r}, got "
            f"{raw.get('kind')!r}",
        )
    version = raw.get("artifact_schema_version")
    if version != DRIVER_PRESCRIPTION_SCHEMA_VERSION:
        refuse(
            DRIVER_PRESCRIPTION_SCHEMA_UNSUPPORTED,
            f"this build speaks driver-prescription schema "
            f"{DRIVER_PRESCRIPTION_SCHEMA_VERSION}, got {version!r}",
            supported=DRIVER_PRESCRIPTION_SCHEMA_VERSION,
        )
    filters = _parse_filters(raw.get("filters"))
    fingerprint = raw.get(PACKET_FINGERPRINT_FIELD, "")
    fingerprint = fingerprint.strip() if isinstance(fingerprint, str) else ""
    model, operator = read_prescriber(raw.get("prescriber"))
    rationale, dropped = read_rationale(raw.get("rationale"), reason=DRIVER_PRESCRIPTION_MALFORMED)
    return (
        filters,
        _parse_pinned_trim(raw.get("pinned_trim_db"), filters),
        fingerprint,
        model,
        operator,
        rationale,
        dropped,
    )


def read_driver_prescription(
    raw: Mapping[str, Any] | None,
    *,
    packet_fingerprint: Any,
    passbands_hz: DriverPassbands | None,
    incumbent_filters: Mapping[str, Sequence[Mapping[str, Any]]] | None,
    speaker_roles: Collection[str],
    protection_floors_hz: Mapping[str, float],
) -> DriverPrescription | None:
    """Validate total role replacements for a speaker with ``speaker_roles``.

    Unnamed roles keep their incumbent filters; an empty filter list clears all
    roles. Composition judges the program headroom the result spends.
    ``protection_floors_hz`` names the roles with a declared protective
    high-pass (:func:`driver_protection_floors_from_safety_profile`); empty
    means none declares one.
    """
    if raw is None:
        return None
    (
        filters, pinned_trim_db, fingerprint, model, operator, rationale,
        rationale_dropped,
    ) = _parse_prescription(raw)
    declared_tilt = _declared_tilt(raw)

    passbands = dict(passbands_hz or {})
    prescription_class, advisories = check_driver_bounds(filters, passbands, speaker_roles)
    check_protection_floor(filters, passbands, protection_floors_hz)
    # A pin beside filters names one of their roles (_parse_pinned_trim), and
    # check_driver_bounds has judged those.
    for role, _ in pinned_trim_db:
        if not filters and role not in passbands and role not in speaker_roles:
            refuse(ROLE_UNKNOWN, "unknown speaker role", role=role,
                    speaker_roles=sorted(set(passbands) | set(speaker_roles)))
    composed_boost_db, composed_boost_role = _check_composed(filters, passbands)
    displaced_filters, displaced_boost_db, displaced_boost_role = _check_displaced(
        filters, incumbent_filters, passbands
    )

    return DriverPrescription(
        filters=filters,
        pinned_trim_db=pinned_trim_db,
        prescription_class=prescription_class,
        packet_fingerprint=packet_fingerprint,
        answers_packet=fingerprint == packet_fingerprint if PACKET_FINGERPRINT_FIELD in raw else None,
        prescriber_model=model,
        prescriber_operator=operator,
        passbands_hz=tuple(
            (role, lo, hi) for role, (lo, hi) in sorted(passbands.items())
        ),
        rationale_dropped_chars=rationale_dropped,
        cuts_outside_passband=_cuts_outside_passband(filters, passbands),
        advisories=tuple(advisories),
        composed_boost_db=composed_boost_db,
        composed_boost_role=composed_boost_role,
        displaced_filters=displaced_filters,
        displaced_boost_db=displaced_boost_db,
        displaced_boost_role=displaced_boost_role,
        rationale=rationale,
        declared_tilt_db_per_octave=declared_tilt,
    )


def driver_prescription_to_candidate_fields(
    prescription: DriverPrescription | None,
    *,
    fitted: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """The candidate fields a validated prescription contributes — MERGED BY ROLE.

    The value must enter at CANDIDATE-BUILD time:
    ``MeasuredCrossoverCandidate.fingerprint`` is ``field(init=False)``, so a
    value stamped on afterwards is refused as ``candidate_tampered``.

    Named roles replace those roles' filters; unnamed roles keep their fitted
    ones. An explicitly empty filter list clears every role's chain. The
    per-role value carries ``filters`` and no fit-quality claim, except
    :data:`MIC_TIER_FIELD`, carried forward from the replaced entry: it names
    the MICROPHONE that measured the round.

    ``{}`` for a ``None`` prescription, whatever ``fitted`` holds.
    """
    if prescription is None:
        return {}
    field = LINEARIZATION_CANDIDATE_FIELD
    if not prescription.filters:
        return {field: {}}
    merged: dict[str, Any] = {
        str(role): value
        for role, value in (fitted or {}).items()
        if isinstance(role, str) and role.strip()
    }
    pinned_roles = {role for role, _db in prescription.pinned_trim_db}
    for role in prescription.roles:
        entry: dict[str, Any] = {
            "filters": [dict(f) for f in prescription.filters_for(role)],
        }
        # The BIT, never the number: the pinned value is the candidate's own
        # ``role_attenuations_db`` entry once ``compose_candidate`` folds it, and
        # two copies is how they come to disagree.
        if role in pinned_roles:
            entry["trim_pinned"] = True
        # Read off the entry being REPLACED, so a role the fit never reached
        # carries no tier and the ceiling's reader is told rather than left to
        # infer.
        previous = merged.get(role)
        if isinstance(previous, Mapping) and previous.get(MIC_TIER_FIELD):
            entry[MIC_TIER_FIELD] = str(previous[MIC_TIER_FIELD])
        merged[role] = entry
    return {field: merged}



def driver_prescription_response_format() -> dict[str, Any]:
    """The contract a per-driver prescriber must satisfy, as data.

    One owner for the instructions a prescriber is given and the gate it is
    judged by, so the two cannot describe different shapes. It is a PURE
    CONSTANT — nothing banked, measured, or household-authored reaches it,
    which is what makes prompt injection through the packet structurally
    impossible. That is also why the per-role BANDS and the banked VERDICTS are
    not here: those are evidence and live in the packet's evidence blocks.
    """
    return {
        "artifact_schema_version": DRIVER_PRESCRIPTION_SCHEMA_VERSION,
        "kind": "jts_crossover_driver_prescription_contract",
        "what_this_class_is_for": (
            "one DRIVER's own full-band shape, corrected in that driver's own "
            "branch. Use it for a defect that belongs to one driver — a "
            "breakup mode, a cone or diaphragm resonance, a horn artefact — "
            "anywhere inside that driver's declared band, including well "
            "outside the crossover window. The blend class is the other "
            "instrument and it is for genuinely system-level shaping inside "
            "the crossover region; a shared filter is the wrong tool for a "
            "one-driver problem and charges both branches for it"
        ),
        "required_top_level": {
            "artifact_schema_version": DRIVER_PRESCRIPTION_SCHEMA_VERSION,
            "kind": DRIVER_PRESCRIPTION_KIND,
            "filters": (
                "0 or more objects, each {role: <driver role>, biquad_type: "
                "<one of the biquad_types below>, freq: <Hz>, gain: <dB, "
                "negative to cut or positive to boost>}, plus q: <number> on a "
                "Peaking. A shelf takes no q: it is emitted at one fixed "
                "Butterworth steepness, so any q you send is replaced by it"
            ),
        },
        "optional_top_level": {
            PACKET_FINGERPRINT_FIELD: "evidence echo; a mismatch is disclosed as answers_packet=false",
            "prescriber": {"model": "optional author", "operator": "optional operator"},
            "pinned_trim_db": (
                "{<role>: <dB, between "
                f"{DRIVER_TRIM_MIN_DB} and 0>}} — pin that driver's LEVEL "
                "instead of letting this round re-solve it. Only for a role "
                "whose chain you replace or clear; filters: [] clears every "
                "role's chain and admits trim pins. Use it when the chain you are "
                "prescribing was shaped against a level this round will not "
                "re-derive: the trim is re-solved every round from a "
                "level-match datum, so a chain carried over from another round "
                "otherwise rides a level it was not shaped against. A trim you "
                "name is CARRIED, never re-solved, and it is never a "
                "measurement of this round"
            ),
            DECLARED_TILT_FIELD: (
                "the voicing tilt you are DECLARING: dB/octave, negative for "
                "a downward in-room tilt, magnitude at most "
                f"{DECLARED_TILT_BOUND_DB_PER_OCTAVE:g}. Declare one whenever "
                "you apply one — undeclared it reads as a defect next round"
            ),
            "rationale": (
                f"free text. The first {RATIONALE_MAX_CHARS} characters are "
                "banked and anything past them is dropped — a long rationale is "
                "truncated and disclosed as prescription."
                "rationale_dropped_chars, never refused. It is stored for a "
                "human reader and is NEVER parsed for behaviour: no argument "
                "made here can widen a bound below."
            ),
        },
        "filters_are_a_total": (
            "for every role you name, prescribe the WHOLE per-driver "
            "correction that branch should carry, not a delta. A role you do "
            "not name is not changed. An empty filters list clears every role's "
            "chain; named trim pins still apply and other trims stay at the base. "
            "Keeping what a branch already carries means listing it again: read "
            "the packet's incumbent.linearization block and repeat what you mean "
            "to keep. The receipt's displaced_filters counts the incumbent "
            "filters the named roles replace, and displaced_boost_db is the worst "
            "amount the new cascade sits above the old one; a disclosure, never "
            "a refusal"
        ),
        "bounds": {
            "freq_hz": [EVALUABLE_HZ_MIN, EVALUABLE_HZ_MAX],
            "q_range": [EVALUABLE_Q_MIN, EVALUABLE_Q_MAX],
            # The EMITTER's set, so the contract a prescriber reads and the
            # graph it will be built into name the same filters.
            "biquad_types": sorted(LINEARIZATION_BIQUAD_TYPES),
            "where_a_shelf_may_sit": (
                "leading a role's chain, or — a Highshelf only — ending it "
                "after a Lowshelf lead. Anywhere else the emitter cannot name "
                "the filter and the document is refused. Peaking sits anywhere"
            ),
            "cuts_are_free": (
                "a cut (gain <= 0) carries no depth ceiling and no composed "
                "ceiling: it only removes level and cannot clip at any "
                "depth, and the round's own measured verify with "
                "auto-restore is the net. Its Q must sit in q_range "
                "(ADR-0207) — not a policy ceiling but the range this "
                "system's evaluator and emitter realize faithfully"
            ),
            "boost_headroom": "Per-role bounds.boost_headroom in the speaker contract",
            "freq_must_be_inside": (
                "for a BOOST, at or above the lower edge of the named role's own "
                "band in the packet's drivers block — the driver's published "
                "response range, floored by any protective high-pass it "
                "declares and capped by any protective low-pass. A boost above "
                "the upper edge is advised. A cut outside that band, or on a "
                "speaker that declares none, is admitted and counted onto "
                "prescription.cuts_outside_passband (ADR-0367). Every filter, "
                "cut or boost, must sit within freq_hz (ADR-0374)"
            ),
            "boost_gain_below_protection_floor": (
                "for a role with a declared protective high-pass, its boosts "
                f"together may gain at most {SIGNIFICANT_GAIN_DB:g} dB anywhere "
                f"below its band's lower edge moved down {STOPBAND_GAIN_MARGIN_OCTAVES:g} "
                "octave, judged as each bell and high shelf's gain there plus "
                "each low shelf's full gain (ADR-0462). A wide boost near the "
                "floor lifts the range below it: narrow the bell or lower its gain"
            ),
            "cuts_do_not_cancel_a_boost_below_the_floor": (
                "cuts do not count in that sum: a cut cannot make room for a "
                "boost below the protection floor"
            ),
            "composed_cap_is_evaluated": (
                "the composed cap is checked per role on the evaluated biquad "
                "cascade over that role's whole band, not on a sum of gains: "
                "two filters whose skirts overlap deliver more than either "
                "alone"
            ),
            "match_a_cut_to_its_feature": (
                "the packet's classification block reports each feature's own "
                "measured Q in feature_classification.verdicts[]. A filter "
                "wider than its target spends most of its action on the "
                "skirts, which the 2026-08-19 round measured as damage there"
            ),
        },
        "advisory_thresholds": {
            "max_filters_per_role": DRIVER_MAX_FILTERS_PER_ROLE,
            "q_max_boost": DRIVER_MAX_BOOST_Q,
            "boost_above_passband": "the upper edge of the named role's own band",
        },
        "advisories": (
            "a choice past an advisory threshold is accepted; the section "
            "receipt lists it under advisories as {code, section, at, value, "
            "limit, unit}"
        ),
        "advisory_codes": sorted(DRIVER_ADVISORY_CODES),
        "boosts": {
            "note": (
                "a positive gain is admitted, and it costs the household "
                "maximum SPL rather than safety: the graph attenuates the "
                "program before the split by what the worst branch puts above "
                "unity, so a boosted graph is never LOUDER at any frequency "
                "than an unboosted one at full scale — it reaches full scale "
                "at a lower volume setting. Boost only where the evidence says "
                "the driver has a real dip, and only as deep as the dip"
            ),
            "a_boost_owes_nothing_a_cut_does_not": (
                "both signs use the same shape checks. What differs is the "
                "COST: a boost spends maximum SPL, up to the speaker contract's "
                "boost_headroom_rule — which is also why a boost is the one "
                "sign advised past a WIDTH (q_max_boost) and bounded by its "
                "role's declared band. "
                "Boost no deeper than the dip the verdict measured (its "
                "depth_db is in the packet) — nothing refuses a deeper one, "
                "and nothing makes it work either"
            ),
            "spend_is_a_step_function": (
                "a branch that stays at or under unity is charged NOTHING. The "
                "first admissible boost in a band the branch already runs at "
                "full output costs about 1.5 dB of maximum SPL (its own "
                "magnitude plus a 1 dB margin), and each further dB costs about "
                "1 dB. A boost buried in that branch's own crossover stopband "
                "reaches nothing and is charged nothing"
            ),
            "refusals": sorted({FILTER_OUTSIDE_PASSBAND, PASSBAND_UNAVAILABLE, GAIN_BELOW_PROTECTION_FLOOR}),
        },
        "refusal_reasons": sorted(DRIVER_PRESCRIPTION_REFUSAL_REASONS),
        "prohibited_keys": sorted(PROHIBITED_PRESCRIPTION_KEYS),
        "execution_boundary": {
            "model_may_propose": True,
            "model_may_execute": False,
            "model_may_grade_itself": False,
            "jts_validates_and_measures": True,
            "note": (
                "An admitted prescription is an unmeasured candidate until "
                "captured. Driver protection, headroom and capture integrity "
                "still apply. Prediction quality informs the experiment and "
                "does not veto it. The measured adoption result records keep "
                "or restore; either result can inform another experiment."
            ),
        },
    }
