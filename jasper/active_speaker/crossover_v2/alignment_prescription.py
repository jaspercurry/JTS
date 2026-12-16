# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Parse inter-driver delay, advise on its declared window and disclose its residual against an optional basis."""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from functools import partial
from typing import Any, Mapping, Sequence

from jasper.audio_measurement.null_walk import MAX_DSP_DELAY_US
from jasper.audio_measurement.program_analysis import ALIGNMENT_OK, ProgramAnalysis, half_period_us
from jasper.audio_measurement.program_analysis.model import TIMING_NEEDS_MEASUREMENT, fit_held_back
from jasper.platform.json_fields import finite_float

from ._prescription_common import (
    PRESCRIPTION_MALFORMED as _PRESCRIPTION_MALFORMED,
    Advisory,
    BlendPrescriptionRefused,
    advise,
    finite_number,
    read_artifacts,
)
from .contracts import POLARITY_INVERT, POLARITY_KEEP

__all__ = [
    "ALIGNMENT_ADVISORY_CODES",
    "ALIGNMENT_NO_CROSSOVER_REGION",
    "ALIGNMENT_PRESCRIPTION_KIND",
    "ALIGNMENT_PRESCRIPTION_MALFORMED",
    "ALIGNMENT_PRESCRIPTION_REFUSAL_REASONS",
    "ALIGNMENT_PRESCRIPTION_SCHEMA_UNSUPPORTED",
    "ALIGNMENT_PRESCRIPTION_SCHEMA_VERSION",
    "AlignmentPrescription",
    "AlignmentPrescriptionRefused",
    "alignment_delay_search_bounds_us",
    "alignment_prescription_response_format",
    "alignment_to_candidate_fields",
    "read_alignment_prescription",
]

# Milliseconds added to each declared window edge for the delay search.
ALIGNMENT_DELAY_PLAUSIBILITY_MARGIN_MS = 0.1


def _declared_alignment_delay_range_ms(
    source_preset: Any,
) -> tuple[Any, float, float] | None:
    """Return the single v2 region plus its valid declared delay range."""
    regions = getattr(source_preset, "crossover_regions", None)
    if not regions:
        return None
    region = regions[0]
    delay_range_ms = getattr(region, "delay_range_ms", None)
    if not (isinstance(delay_range_ms, (tuple, list)) and len(delay_range_ms) == 2):
        return None
    lo_ms, hi_ms = float(delay_range_ms[0]), float(delay_range_ms[1])
    if not (math.isfinite(lo_ms) and math.isfinite(hi_ms)) or lo_ms > hi_ms:
        return None
    return region, lo_ms, hi_ms


def alignment_delay_search_bounds_us(source_preset: Any) -> tuple[float, float] | None:
    """Flatness-search magnitude bounds from the preset's declaration."""
    declared = _declared_alignment_delay_range_ms(source_preset)
    if declared is None:
        return None
    _region, lo_ms, hi_ms = declared
    lo_ms = max(0.0, lo_ms - ALIGNMENT_DELAY_PLAUSIBILITY_MARGIN_MS)
    hi_ms += ALIGNMENT_DELAY_PLAUSIBILITY_MARGIN_MS
    return lo_ms * 1000.0, hi_ms * 1000.0


#: A document naming another version is refused, never best-effort parsed.
ALIGNMENT_PRESCRIPTION_SCHEMA_VERSION = 1

#: The ``kind`` discriminator, distinct from every sibling class's own string.
ALIGNMENT_PRESCRIPTION_KIND = "jts_crossover_alignment_prescription"

#: The closed refusal vocabulary: a caller branches on a code, never on prose.
ALIGNMENT_PRESCRIPTION_MALFORMED = _PRESCRIPTION_MALFORMED
PRESCRIPTION_DELAY_INVALID = "prescription_delay_invalid"
PRESCRIPTION_FC_UNKNOWN = "prescription_fc_unknown"
#: A way-1 speaker: no corner and no second driver, so nothing to align. Its
#: own reason because an unknown corner is a number to go and derive while this
#: one never exists.
ALIGNMENT_NO_CROSSOVER_REGION = "alignment_no_crossover_region"
#: The preset's declared delay SEARCH window (``CrossoverRegion.delay_range_ms``),
#: a preference and not the DSP's reach: an advisory (ADR-0461).
PRESCRIPTION_OUTSIDE_DECLARED_WINDOW = "prescription_outside_declared_window"
#: A ``polarity`` outside the candidate's two action words. Its own reason so a
#: misspelled basin sends the operator to the vocabulary, not to the shape.
PRESCRIPTION_POLARITY_INVALID = "prescription_polarity_invalid"
ALIGNMENT_PRESCRIPTION_SCHEMA_UNSUPPORTED = "alignment_prescription_schema_unsupported"
ALIGNMENT_PRESCRIPTION_REFUSAL_REASONS = frozenset({
    ALIGNMENT_PRESCRIPTION_MALFORMED,
    PRESCRIPTION_DELAY_INVALID,
    ALIGNMENT_NO_CROSSOVER_REGION,
    PRESCRIPTION_POLARITY_INVALID,
    ALIGNMENT_PRESCRIPTION_SCHEMA_UNSUPPORTED,
})
#: The pinned delay differs from the round's fit by more than the fit's repeat spread, in us (ADR-0464).
PRESCRIPTION_DELAY_OFF_FIT = "prescription_delay_off_fit"
#: The pinned delay is the round's fit, which the commit rule holds back: its polarity margin against the repeat
#: spread, in dB (ADR-0464 decision 5).
PRESCRIPTION_FIT_HELD_BACK = "prescription_fit_held_back"
#: The pinned polarity is not the polarity of a fit the commit rule passes; value and limit are the polarity
#: signs, +1 keep or normal, -1 invert or inverted (ADR-0464 decision 5).
PRESCRIPTION_POLARITY_OFF_FIT = "prescription_polarity_off_fit"
ALIGNMENT_ADVISORY_CODES = frozenset({
    PRESCRIPTION_OUTSIDE_DECLARED_WINDOW, PRESCRIPTION_DELAY_OFF_FIT, PRESCRIPTION_FIT_HELD_BACK,
    PRESCRIPTION_POLARITY_OFF_FIT,
})

_PRESCRIPTION_FIELDS = frozenset({
    "kind",
    "artifact_schema_version",
    "delay_us",
    "basis_delay_us",
    "basis_artifacts",
    "basis_note",
    # Optional; absent is the automatic path.
    "polarity",
    # Not required by the gate, but tolerated: a request that echoes a receipt
    # this gate emitted is harmless (the gate overwrites the first two, and
    # ``residual_us``/``out_of_lobe`` are properties, never read).
    "checked_at_fc_hz",
    "lobe_us",
    "residual_us",
    "out_of_lobe",
})


#: One refusal class for the whole prescription family (:mod:`._prescription_common`),
#: so a caller's one ``except`` and the CLI's one handler cover every door.
AlignmentPrescriptionRefused = BlendPrescriptionRefused

_advise = partial(advise, "alignment")


@dataclass(frozen=True)
class AlignmentPrescription:
    """Signed delay (D_woofer - D_tweeter): positive delays the tweeter.

    The named measurement supplies the basis, not the incumbent delay.
    """

    delay_us: float
    basis_delay_us: float | None
    basis_artifacts: tuple[str, ...]
    basis_note: str = ""
    polarity: str | None = None
    checked_at_fc_hz: float | None = None
    lobe_us: float | None = None
    advisories: tuple[Advisory, ...] = ()

    @property
    def polarity_sign(self) -> int | None:
        """The pin in the MEASUREMENT frame, or ``None`` when unpinned."""
        if self.polarity is None:
            return None
        return -1 if self.polarity == POLARITY_INVERT else 1

    @property
    def residual_us(self) -> float | None:
        return self.delay_us - self.basis_delay_us if self.basis_delay_us is not None else None

    @property
    def out_of_lobe(self) -> bool | None:
        if self.residual_us is None or self.lobe_us is None:
            return None
        return abs(self.residual_us) > self.lobe_us

    def to_dict(self) -> dict[str, Any]:
        """The receipt's view: what was prescribed, and what justifies it."""
        return {
            "artifact_schema_version": ALIGNMENT_PRESCRIPTION_SCHEMA_VERSION,
            "kind": ALIGNMENT_PRESCRIPTION_KIND,
            "delay_us": self.delay_us,
            "basis_delay_us": self.basis_delay_us,
            "residual_us": self.residual_us,
            "basis_artifacts": list(self.basis_artifacts),
            "basis_note": self.basis_note,
            "polarity": self.polarity,
            "checked_at_fc_hz": self.checked_at_fc_hz,
            "lobe_us": self.lobe_us,
            "out_of_lobe": self.out_of_lobe,
            "advisories": [advisory.to_dict() for advisory in self.advisories],
        }


def _parse_prescription(raw: Mapping[str, Any]) -> AlignmentPrescription:
    """The shape and the provenance, and NOT the bound."""
    if not isinstance(raw, Mapping):
        raise AlignmentPrescriptionRefused(
            ALIGNMENT_PRESCRIPTION_MALFORMED,
            f"a prescription must be a mapping, got {type(raw).__name__}",
        )
    unknown = sorted(set(raw) - _PRESCRIPTION_FIELDS)
    if unknown:
        raise AlignmentPrescriptionRefused(
            ALIGNMENT_PRESCRIPTION_MALFORMED,
            f"unknown prescription field(s): {', '.join(unknown)}",
        )
    if raw.get("kind") != ALIGNMENT_PRESCRIPTION_KIND:
        raise AlignmentPrescriptionRefused(
            ALIGNMENT_PRESCRIPTION_MALFORMED,
            f"a prescription must name kind={ALIGNMENT_PRESCRIPTION_KIND!r}, "
            f"got {raw.get('kind')!r}",
        )
    version = raw.get("artifact_schema_version")
    if version != ALIGNMENT_PRESCRIPTION_SCHEMA_VERSION:
        raise AlignmentPrescriptionRefused(
            ALIGNMENT_PRESCRIPTION_SCHEMA_UNSUPPORTED,
            f"this build speaks alignment-prescription schema "
            f"{ALIGNMENT_PRESCRIPTION_SCHEMA_VERSION}, got {version!r}",
        )
    if "delay_us" not in raw:
        raise AlignmentPrescriptionRefused(
            PRESCRIPTION_DELAY_INVALID, "a prescription must state delay_us",
        )
    delay_us = finite_number(
        raw["delay_us"], reason=PRESCRIPTION_DELAY_INVALID, field="delay_us",
    )
    if abs(delay_us) > MAX_DSP_DELAY_US:
        raise AlignmentPrescriptionRefused(PRESCRIPTION_DELAY_INVALID, f"{delay_us:.1f} us is past the DSP delay's reach")
    basis_delay_us = finite_float(raw.get("basis_delay_us"))
    artifacts = read_artifacts(raw.get("basis_artifacts"))
    note = raw.get("basis_note", "")
    return AlignmentPrescription(
        delay_us=delay_us,
        basis_delay_us=basis_delay_us,
        basis_artifacts=artifacts,
        basis_note=note if isinstance(note, str) else "",
        polarity=_read_polarity(raw.get("polarity")),
        checked_at_fc_hz=finite_float(raw.get("checked_at_fc_hz")),
        lobe_us=finite_float(raw.get("lobe_us")),
    )


_PINNABLE_POLARITIES = frozenset({POLARITY_KEEP, POLARITY_INVERT})


def _read_polarity(value: Any) -> str | None:
    """The optional basin pin, strictly, or ``None`` for the automatic path.

    ``None`` and absent are one answer here, unlike ``delay_us``.
    """
    if value is None:
        return None
    # ``isinstance`` before membership: a JSON list is unhashable, so
    # ``value in frozenset`` would raise TypeError past every refusal handler.
    if not isinstance(value, str) or value not in _PINNABLE_POLARITIES:
        raise AlignmentPrescriptionRefused(
            PRESCRIPTION_POLARITY_INVALID,
            f"polarity must be one of {sorted(_PINNABLE_POLARITIES)} or absent, "
            f"got {value!r}",
        )
    return value


def read_alignment_prescription(
    raw: Mapping[str, Any] | None,
    *,
    fc_hz: float | None,
    declared_bounds_us: tuple[float, float] | None,
    way_count: int | None = None,
    fit: Mapping[str, Any] | None = None,
) -> AlignmentPrescription | None:
    """Advise against the preset's declared delay window and the round's timing fit; disclose the optional lobe.

    ``declared_bounds_us`` is the preset's unsigned delay-magnitude window,
    margin-expanded by ``alignment_delay_search_bounds_us``. ``None`` means
    the preset declares no window. ``fit`` is the round's timing evidence row
    (``alignment_evidence.round_alignment``), or ``None``. A way-1 speaker has
    nothing to align.
    """
    if raw is None:
        return None
    # Before the parse and the corner: on a way-1 speaker any other answer
    # sends a prescriber to re-derive a number that cannot exist.
    if way_count == 1:
        raise AlignmentPrescriptionRefused(
            ALIGNMENT_NO_CROSSOVER_REGION,
            "this speaker is full_range_passive (way-1): it has no crossover "
            "region, so there is no handoff for a delay to align",
        )
    prescription = _parse_prescription(raw)
    corner = finite_float(fc_hz)
    if corner is not None and corner <= 0.0:
        corner = None
    advisories: tuple[Advisory, ...] = ()
    if declared_bounds_us is not None:
        lo_us, hi_us = (abs(float(b)) for b in declared_bounds_us)
        lo_us, hi_us = min(lo_us, hi_us), max(lo_us, hi_us)
        magnitude_us = abs(prescription.delay_us)
        if not (lo_us <= magnitude_us <= hi_us):
            advisories = (_advise(PRESCRIPTION_OUTSIDE_DECLARED_WINDOW, {"delay_us": prescription.delay_us},
                                  magnitude_us, lo_us if magnitude_us < lo_us else hi_us, "us"),)
    advisories += _fit_advisories(prescription, fit or {})
    return replace(prescription, checked_at_fc_hz=corner, advisories=advisories,
                   lobe_us=half_period_us(corner) if corner is not None else None)


def _fit_advisories(prescription: AlignmentPrescription, fit: Mapping[str, Any]) -> tuple[Advisory, ...]:
    """A pin away from the round's fit by more than its repeat spread, else a pin on a fit the commit rule holds
    back; and a pinned polarity against a fit the rule commits. None without a fit and its spread (ADR-0464
    decision 5)."""
    delay_us = prescription.delay_us
    fit_us, spread_us = finite_float(fit.get("fit_delay_us")), finite_float(fit.get("repeat_spread_us"))
    if fit_us is None or spread_us is None:
        return ()
    at = {"delay_us": delay_us, "fit_delay_us": fit_us}
    margin_db, spread_db = finite_float(fit.get("margin_db")), finite_float(fit.get("repeat_spread_db"))
    held = None if margin_db is None else fit_held_back(margin_db, spread_db, bool(fit.get("left_anchor_lobe")))
    fit_sign = {"normal": 1, "inverted": -1}.get(str(fit.get("fit_polarity")))
    advisories: tuple[Advisory, ...] = ()
    if margin_db is not None and held is None and fit_sign and prescription.polarity_sign not in (None, fit_sign):
        advisories += (_advise(PRESCRIPTION_POLARITY_OFF_FIT, {"polarity": prescription.polarity,
                                                               "fit_polarity": fit["fit_polarity"]},
                               prescription.polarity_sign, fit_sign, "sign"),)
    if abs(delay_us - fit_us) > spread_us:
        advisories += (_advise(PRESCRIPTION_DELAY_OFF_FIT, at, round(abs(delay_us - fit_us), 1), spread_us, "us"),)
    elif held and margin_db is not None and spread_db is not None:
        advisories += (_advise(PRESCRIPTION_FIT_HELD_BACK, {**at, "reason": held}, margin_db, spread_db, "dB"),)
    return advisories


def alignment_to_candidate_fields(
    analysis: ProgramAnalysis | Mapping[str, Any] | AlignmentPrescription, *, roles: Sequence[str],
) -> tuple[float | None, str | None, str | None]:
    """Map a MEASURE ``AlignmentEstimate`` to ``(delay_us, delay_role, polarity)``.

    Sign contract (design §5.6.5): ``analysis.delay_us`` is
    ``(D_woofer − D_tweeter)``, so positive ⇒ the TWEETER branch is delayed,
    negative ⇒ the woofer is. ``MeasuredCrossoverAlignment`` wants a
    non-negative magnitude plus the delayed role, so the sign folds into the
    role choice. ``(None, None, None)`` when no alignment is trustworthy or
    there is a lone branch — the candidate falls back to a trims-only apply.
    """
    if isinstance(analysis, Mapping):
        if analysis.get("timing_verdict") == TIMING_NEEDS_MEASUREMENT:
            return None, None, None
        status, delay, measured_polarity = (analysis.get(key) for key in ("alignment_status", "delay_us", "polarity"))
    elif isinstance(analysis, AlignmentPrescription):
        status, delay = ALIGNMENT_OK, analysis.delay_us
        polarity = analysis.polarity
    else:
        if getattr(getattr(analysis, "candidate", None), "timing_verdict", None) == TIMING_NEEDS_MEASUREMENT:
            return None, None, None
        est = analysis.alignment
        status, delay, measured_polarity = (est.status, est.delay_us, est.polarity) if est else (None, None, None)
    if not isinstance(analysis, AlignmentPrescription):
        polarity = POLARITY_INVERT if measured_polarity == "inverted" else POLARITY_KEEP
    if status != ALIGNMENT_OK or delay is None or len(roles) < 2:
        return None, None, None
    delay_us = float(delay)
    return abs(delay_us), roles[1] if delay_us >= 0 else roles[0], polarity


def alignment_prescription_response_format() -> dict[str, Any]:
    """What a prescriber writes in a document's ``alignment`` section to pin the inter-driver delay."""
    return {
        "severity": (
            "a refused section refuses the whole document; it is never "
            "clamped to the nearest legal delay and never partially applied"
        ),
        "fields": {
            "kind": f"required, must be exactly {ALIGNMENT_PRESCRIPTION_KIND!r}",
            "artifact_schema_version": (
                "required, must be exactly "
                f"{ALIGNMENT_PRESCRIPTION_SCHEMA_VERSION}"
            ),
            "delay_us": (
                "required number, signed (D_woofer - D_tweeter): positive "
                "delays the tweeter, negative delays the woofer"
            ),
            "basis_delay_us": (
                "optional number, the delay the named measurement says would "
                "leave the drivers coincident"
            ),
            "basis_artifacts": (
                "optional list of names — what this delay was "
                "measured from"
            ),
            "basis_note": "optional human line beside the artifacts",
            "polarity": (
                "optional, one of "
                + ", ".join(sorted(_PINNABLE_POLARITIES))
                + " — pins the basin the automatic objective would otherwise "
                "solve; absent leaves it to the objective"
            ),
        },
        "bound": f"abs(delay_us) at most {MAX_DSP_DELAY_US:g} us, the DSP delay's reach",
        "disclosures": "residual_us, lobe_us and out_of_lobe compare the optional basis at this round's corner",
        "refusals": sorted(ALIGNMENT_PRESCRIPTION_REFUSAL_REASONS),
        "advisory_codes": sorted(ALIGNMENT_ADVISORY_CODES),
    }
