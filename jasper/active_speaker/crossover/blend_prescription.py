# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""ONE blend-region shape correction, prescribed from outside this process.

Nothing here applies anything, loads a graph, or grades a round: it reads one
JSON document as hostile data and returns a validated
:class:`BlendPrescription` or a refusal naming, by slug from
:data:`BLEND_PRESCRIPTION_REFUSAL_REASONS`, which gate said no. Refusals raise
and are never clamped to the boundary. The filter count and the crossover
region are advisories (ADR-0461).
"""

from __future__ import annotations

from ..tune.section_rules import (
    PRESCRIPTION_MALFORMED as _PRESCRIPTION_MALFORMED, Advisory, BlendPrescriptionRefused, Header,
    advise, check_evaluable, check_header, parse_peq, peq_list, refuse, read_prescriber,
    read_rationale,
)

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from functools import partial
from typing import Any

# Leaf of the crossover_v2 DAG: no session, no flow, no web.
from jasper.platform.biquad import EVALUABLE_HZ_MAX, EVALUABLE_HZ_MIN, EVALUABLE_Q_MAX, EVALUABLE_Q_MIN

__all__ = [
    "BLEND_ADVISORY_CODES",
    "BLEND_CANDIDATE_FIELD",
    "BLEND_MAX_FILTERS",
    "BLEND_PRESCRIPTION_MALFORMED",
    "BLEND_PRESCRIPTION_REFUSAL_REASONS",
    "BOOST_ROUTE_UNAVAILABLE",
    "PRESCRIPTION_KIND",
    "PRESCRIPTION_MAX_BYTES",
    "PRESCRIPTION_MAX_GAIN_DB",
    "PRESCRIPTION_SCHEMA_VERSION",
    "BlendPrescription",
    "BlendPrescriptionRefused",
    "blend_prescription_to_candidate_fields",
    "prescription_response_format",
    "prescription_sha256",
    "read_blend_prescription",
    "read_prescription_bytes",
]


PRESCRIPTION_SCHEMA_VERSION = 1

#: The ``kind`` discriminator: this reader is pointed at operator-supplied files
#: and stdin, where "wrong file" is the likelier mistake.
PRESCRIPTION_KIND = "jts_crossover_blend_prescription"

PACKET_FINGERPRINT_FIELD = "packet_fingerprint"

#: Byte ceiling on one proposal document, read before it is parsed. The
#: largest legitimate proposal is under 1 KiB.
PRESCRIPTION_MAX_BYTES = 64 * 1024


#: How many Peaking cuts one blend correction should carry (an advisory, ADR-0461).
#: Two: one mono sweep per position, a mask that removes bins inside the window
#: being corrected and an uncalibrated null detector do not support fine sculpting.
BLEND_MAX_FILTERS = 2

#: The highest gain one prescribed filter may carry, dB: cuts only.
PRESCRIPTION_MAX_GAIN_DB = 0.0


PRESCRIPTION_TOO_LARGE = "prescription_too_large"
#: Prefixed so it does not collide with :mod:`.alignment_prescription`'s bare one.
BLEND_PRESCRIPTION_MALFORMED = _PRESCRIPTION_MALFORMED
PRESCRIPTION_SCHEMA_UNSUPPORTED = "prescription_schema_unsupported"
PRESCRIPTION_PROHIBITED_FIELD = "prescription_prohibited_field"
FILTER_MALFORMED = "filter_malformed"
FILTER_COUNT_EXCEEDED = "filter_count_exceeded"
FILTER_OUTSIDE_REGION = "filter_outside_region"
#: The next three are the room door's advisories (ADR-0461); this door refuses a
#: Q outside the evaluable range as :data:`FILTER_MALFORMED` and every boost as
#: :data:`BOOST_ROUTE_UNAVAILABLE`.
FILTER_Q_OUT_OF_RANGE = "filter_q_out_of_range"
FILTER_BOOST_TOO_HIGH = "filter_boost_too_high"
COMPOSED_BOOST_EXCEEDED = "composed_boost_exceeded"
REGION_UNAVAILABLE = "region_unavailable"

#: Any positive gain. A blend filter is emitted before the split, so it reaches
#: the tweeter channel; the emitter is cuts-only for blend and the blend stage
#: charges no headroom, so a boost is a driver-section proposal.
BOOST_ROUTE_UNAVAILABLE = "boost_route_unavailable"

BLEND_PRESCRIPTION_REFUSAL_REASONS = frozenset({
    PRESCRIPTION_TOO_LARGE,
    BLEND_PRESCRIPTION_MALFORMED,
    PRESCRIPTION_SCHEMA_UNSUPPORTED,
    PRESCRIPTION_PROHIBITED_FIELD,
    FILTER_MALFORMED,
    REGION_UNAVAILABLE,
    BOOST_ROUTE_UNAVAILABLE,
})
#: The blend's taste rules: each is reported, never refused. See ADR-0461.
BLEND_ADVISORY_CODES = frozenset({FILTER_COUNT_EXCEEDED, FILTER_OUTSIDE_REGION})

#: The candidate field a prescription lands in: a flat, pre-split, common-mode list.
BLEND_CANDIDATE_FIELD = "blend_correction"

#: A field the header does not list is refused rather than ignored: a misspelled
#: ``filters`` would be accepted as an empty prescription.
_HEADER = Header(PRESCRIPTION_KIND, PRESCRIPTION_SCHEMA_VERSION, frozenset({
    "artifact_schema_version",
    "kind",
    PACKET_FINGERPRINT_FIELD,
    "prescriber",
    "answers_packet",
    "filters",
    "rationale",
    # Written BY the gate and accepted back so a durable block round-trips;
    # the gate re-derives every one.
    "prescription_class",
    "band_hz",
    "rationale_dropped_chars",
}), malformed=BLEND_PRESCRIPTION_MALFORMED, unsupported=PRESCRIPTION_SCHEMA_UNSUPPORTED,
    prohibited=PRESCRIPTION_PROHIBITED_FIELD, evidence=frozenset({"unknown", "supported"}))


@dataclass(frozen=True)
class BlendPrescription:
    """A validated blend-region correction. ``filters`` is a TOTAL, not a delta:
    the whole correction the next round applies, incumbent included."""

    filters: tuple[dict[str, Any], ...]
    #: Always ``"cut"``: the gate refuses every boost.
    prescription_class: str
    packet_fingerprint: str
    prescriber_model: str
    prescriber_operator: str
    #: The region the proposal was checked against; None when the packet names no band.
    band_hz: tuple[float, float] | None
    #: The prescriber's own words. NEVER parsed for behaviour.
    rationale: str = ""
    rationale_dropped_chars: int = 0
    answers_packet: bool | None = None
    advisories: tuple[Advisory, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "artifact_schema_version": PRESCRIPTION_SCHEMA_VERSION,
            "kind": PRESCRIPTION_KIND,
            "prescription_class": self.prescription_class,
            "filters": [dict(f) for f in self.filters],
            "band_hz": None if self.band_hz is None else [self.band_hz[0], self.band_hz[1]],
            PACKET_FINGERPRINT_FIELD: self.packet_fingerprint,
            "answers_packet": self.answers_packet,
            "prescriber": {
                "model": self.prescriber_model,
                "operator": self.prescriber_operator,
            },
            "rationale": self.rationale,
            "rationale_dropped_chars": self.rationale_dropped_chars,
            "advisories": [advisory.to_dict() for advisory in self.advisories],
        }



def prescription_response_format() -> dict[str, Any]:
    """What the blend contract states and this gate owns: a PURE CONSTANT, see
    :func:`~jasper.active_speaker.drivers.prescription.driver_prescription_response_format`.
    """
    return {
        "filters_are_a_total": (
            "prescribe the WHOLE correction the next round should apply, not a "
            "delta against the incumbent. The packet states the incumbent the "
            "measurement was taken through."
        ),
        "bounds": {
            "freq_hz": [EVALUABLE_HZ_MIN, EVALUABLE_HZ_MAX],
            "q_range": [EVALUABLE_Q_MIN, EVALUABLE_Q_MAX],
        },
        "advisory_codes": sorted(BLEND_ADVISORY_CODES),
    }


def answers_packet(raw: Mapping[str, Any], packet_fingerprint: Any) -> bool | None:
    """Whether the document echoes the packet it is judged on; ``None`` when it states no echo."""
    if PACKET_FINGERPRINT_FIELD not in raw:
        return None
    echo = raw[PACKET_FINGERPRINT_FIELD]
    return (echo.strip() if isinstance(echo, str) else "") == packet_fingerprint


def _parse_filters(raw: Any) -> tuple[dict[str, Any], ...]:
    raw = peq_list(raw, reason=FILTER_MALFORMED)
    # Peaking only (the default): a shelf across the blend region re-levels it,
    # which is the trim's fact.
    return tuple(
        parse_peq(entry, reason=FILTER_MALFORMED, where=f"filter {position}")
        for position, entry in enumerate(raw)
    )


_advise = partial(advise, "blend")


def _check_bounds(
    filters: tuple[dict[str, Any], ...], band_hz: tuple[float, float] | None
) -> list[Advisory]:
    """Refuse a boost and a filter the DSP cannot realise; advise on the count and the region."""
    advisories = [_advise(FILTER_COUNT_EXCEEDED, {}, len(filters), BLEND_MAX_FILTERS, "filters")
                  ] if len(filters) > BLEND_MAX_FILTERS else []
    for position, entry in enumerate(filters):
        freq, gain = float(entry["freq"]), float(entry["gain"])
        if gain > PRESCRIPTION_MAX_GAIN_DB:
            refuse(
                BOOST_ROUTE_UNAVAILABLE,
                f"filter {position} boosts {gain:g} dB, and a blend filter may "
                f"only cut (gain <= {PRESCRIPTION_MAX_GAIN_DB:g} dB). Propose a "
                "boost in the driver section, when the contract offers it",
                field=f"filters[{position}].gain",
                value=gain, limit=PRESCRIPTION_MAX_GAIN_DB, unit="dB",
            )
        check_evaluable(entry, reason=FILTER_MALFORMED, where=f"filter {position}")
        if band_hz is not None and not band_hz[0] <= freq <= band_hz[1]:
            advisories.append(_advise(FILTER_OUTSIDE_REGION, {"filter": position, "freq_hz": freq},
                                      freq, min(max(freq, band_hz[0]), band_hz[1]), "Hz"))
    return advisories


def read_blend_prescription(
    raw: Mapping[str, Any],
    *,
    packet_fingerprint: Any,
    band_hz: tuple[float, float] | None,
    fc_hz: float | None,
) -> BlendPrescription:
    """THE request gate: a validated :class:`BlendPrescription`, or
    :class:`BlendPrescriptionRefused` naming which gate said no.

    The keywords are the evidence's answers: the packet's fingerprint, the
    blend contract's advisory band and the crossover corner. All are undefaulted,
    so a caller cannot lose the evidence's opinion silently. The bounds are
    INCLUSIVE, so legality does not turn on float noise.
    """
    check_header(raw, _HEADER)
    rationale, rationale_dropped = read_rationale(raw.get("rationale"), reason=BLEND_PRESCRIPTION_MALFORMED)
    filters = _parse_filters(raw.get("filters"))
    if fc_hz is None:
        refuse(REGION_UNAVAILABLE, "the speaker has no crossover corner, so there is no blend region")
    advisories = _check_bounds(filters, band_hz)
    model, operator = read_prescriber(raw.get("prescriber"))
    return BlendPrescription(
        filters=filters,
        prescription_class="cut",
        packet_fingerprint=packet_fingerprint,
        answers_packet=answers_packet(raw, packet_fingerprint),
        prescriber_model=model,
        prescriber_operator=operator,
        band_hz=band_hz,
        rationale=rationale,
        rationale_dropped_chars=rationale_dropped,
        advisories=tuple(advisories),
    )


def blend_prescription_to_candidate_fields(prescription: BlendPrescription) -> dict[str, Any]:
    """The candidate fields a validated prescription contributes.

    The value must enter at CANDIDATE-BUILD time:
    ``MeasuredCrossoverCandidate.fingerprint`` is ``field(init=False)``, so a
    later application is invisible to it or refused as ``candidate_tampered``.
    """
    return {BLEND_CANDIDATE_FIELD: [dict(f) for f in prescription.filters]}


def read_prescription_bytes(payload: bytes) -> Mapping[str, Any]:
    """Decode one proposal document. The size cap is applied to the BYTES, before
    ``json.loads`` sees them."""
    if len(payload) > PRESCRIPTION_MAX_BYTES:
        refuse(
            PRESCRIPTION_TOO_LARGE,
            f"a prescription may be at most {PRESCRIPTION_MAX_BYTES} bytes, got "
            f"{len(payload)}",
            max_bytes=PRESCRIPTION_MAX_BYTES,
            got_bytes=len(payload),
        )
    try:
        document = json.loads(payload.decode("utf-8"))
    except UnicodeDecodeError:
        refuse(BLEND_PRESCRIPTION_MALFORMED, "a prescription must be UTF-8 text")
    except json.JSONDecodeError as exc:
        refuse(
            BLEND_PRESCRIPTION_MALFORMED,
            f"a prescription must be valid JSON: {exc.msg}",
        )
    except RecursionError:
        # Deeply nested arrays exhaust the interpreter stack inside the parser,
        # well under the byte cap: ~20 KB of `[[[[...]]]]` does it.
        refuse(
            BLEND_PRESCRIPTION_MALFORMED, "a prescription is nested too deeply to parse"
        )
    if not isinstance(document, dict):
        refuse(
            BLEND_PRESCRIPTION_MALFORMED,
            f"a prescription must be a JSON object, got {type(document).__name__}",
        )
    return document


def prescription_sha256(payload: bytes) -> str:
    """The digest of the bytes actually parsed, so a later reader can prove which
    document produced a round."""
    return hashlib.sha256(payload).hexdigest()
