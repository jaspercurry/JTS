# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""ONE blend-region shape correction, prescribed from outside this process.

The model proposes; the harness disposes. Nothing here applies anything, loads
a graph, or grades a round: it reads one JSON document as hostile data and
returns a validated :class:`BlendPrescription` or a refusal naming which gate
said no, by slug from :data:`BLEND_PRESCRIPTION_REFUSAL_REASONS` and never by
prose. Refusals raise and are never clamped to the boundary.

A prescription is cuts only: :func:`_check_bounds` refuses every positive
gain, and :data:`BOOST_ROUTE_UNAVAILABLE` says why. The filter count and the
crossover region are advisories in the receipt (ADR-0461).
"""

from __future__ import annotations

from ._prescription_common import (
    PRESCRIPTION_MALFORMED as _PRESCRIPTION_MALFORMED,
    RATIONALE_MAX_CHARS, Advisory, BlendPrescriptionRefused, advise, parse_peq, peq_list, refuse, read_prescriber,
    read_rationale,
)

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from typing import Any

# Leaf of the crossover_v2 DAG: no session, no flow, no web. Bounds are
# imported from the ONE biquad evaluator and the deterministic solver, not
# restated.
from jasper.platform.biquad import EVALUABLE_HZ_MAX, EVALUABLE_HZ_MIN, EVALUABLE_Q_MAX, EVALUABLE_Q_MIN

from .blend_correction import BLEND_MAX_FILTERS

__all__ = [
    "BLEND_ADVISORY_CODES",
    "BLEND_CANDIDATE_FIELD",
    "BLEND_PRESCRIPTION_MALFORMED",
    "BLEND_PRESCRIPTION_REFUSAL_REASONS",
    "BOOST_ROUTE_UNAVAILABLE",
    "PRESCRIPTION_KIND",
    "PRESCRIPTION_MAX_BYTES",
    "PRESCRIPTION_MAX_GAIN_DB",
    "PRESCRIPTION_SCHEMA_VERSION",
    "PROHIBITED_PRESCRIPTION_KEYS",
    "BlendPrescription",
    "BlendPrescriptionRefused",
    "blend_prescription_to_candidate_fields",
    "find_prohibited_keys",
    "prescription_response_format",
    "prescription_sha256",
    "read_blend_prescription",
    "read_prescription_bytes",
]


#: A proposal naming a version this build does not speak is refused, never
#: best-effort parsed.
PRESCRIPTION_SCHEMA_VERSION = 1

#: The ``kind`` discriminator. This reader is pointed at operator-supplied
#: files and stdin, where "wrong file" is the likelier mistake.
PRESCRIPTION_KIND = "jts_crossover_blend_prescription"

PACKET_FINGERPRINT_FIELD = "packet_fingerprint"

#: Byte ceiling on one proposal document, read before it is parsed. The
#: largest legitimate proposal is under 1 KiB; the job is to stop a
#: pathological input being parsed at all. It lives with the reader because a
#: file, stdin and a POST body all reach here.
PRESCRIPTION_MAX_BYTES = 64 * 1024


# A prescribed CUT carries no depth ceiling and no composed ceiling
# (ADR-0207): a cut only removes level and cannot clip, and the round's own
# measured verify with auto-restore is the net. What else bounds a cut here is
# the evaluable range (`EVALUABLE_*`); the region and `BLEND_MAX_FILTERS` advise.

#: The highest gain one prescribed filter may carry, dB: cuts only
#: (:data:`BOOST_ROUTE_UNAVAILABLE`).
PRESCRIPTION_MAX_GAIN_DB = 0.0


PRESCRIPTION_TOO_LARGE = "prescription_too_large"
#: ``BLEND_PRESCRIPTION_`` prefixed so it does not collide with
#: :mod:`.alignment_prescription`'s bare one. The VALUE is
#: :data:`~._prescription_common.PRESCRIPTION_MALFORMED`, shared by the family.
BLEND_PRESCRIPTION_MALFORMED = _PRESCRIPTION_MALFORMED
PRESCRIPTION_SCHEMA_UNSUPPORTED = "prescription_schema_unsupported"
PRESCRIPTION_PROHIBITED_FIELD = "prescription_prohibited_field"
FILTER_MALFORMED = "filter_malformed"
FILTER_COUNT_EXCEEDED = "filter_count_exceeded"
FILTER_OUTSIDE_REGION = "filter_outside_region"
FILTER_Q_OUT_OF_RANGE = "filter_q_out_of_range"
#: The room door reports these two as advisories (ADR-0461); this door
#: refuses every boost as :data:`BOOST_ROUTE_UNAVAILABLE` instead. This door
#: refuses a Q outside the evaluable range as :data:`FILTER_MALFORMED`, and
#: :data:`FILTER_Q_OUT_OF_RANGE` is the room door's advisory.
FILTER_BOOST_TOO_HIGH = "filter_boost_too_high"
COMPOSED_BOOST_EXCEEDED = "composed_boost_exceeded"
REGION_UNAVAILABLE = "region_unavailable"

#: Any positive gain. The blend stage is cuts only (the emitter refuses a
#: positive gain, ``camilla_yaml.filters.MAX_BLEND_CORRECTION_GAIN_DB``), and a
#: summed packet cannot say which driver a region's deficit belongs to: a
#: common-mode boost reaches the tweeter with no band here to check it against
#: the tweeter's declared floor, so a boost is a driver-section proposal.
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

#: The candidate field a cut-class prescription lands in: the flat, pre-split,
#: common-mode list the deterministic solver writes.
BLEND_CANDIDATE_FIELD = "blend_correction"

#: Top-level fields a proposal may carry. Anything else is refused rather than
#: ignored: a misspelled ``filters`` would be accepted as an empty prescription.
_PRESCRIPTION_FIELDS = frozenset({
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
})

#: Keys no proposal may contain at any depth. Public because
#: :mod:`.driver_prescription` gates the same class of attempt and a second
#: blocklist would fall behind.
PROHIBITED_PRESCRIPTION_KEYS = frozenset({
    "audio_bytes",
    "camilladsp_config",
    "camilladsp_yaml",
    "coefficients",
    "command",
    "dsp_yaml",
    "execute",
    "fir_coefficients",
    "fir_taps",
    "raw_audio",
    "shell",
    "set_config_file_path",
    "set_volume",
    "volume",
    "volume_db",
    "yaml",
    # This domain's own two: the delay is `alignment_prescription`'s gate, and
    # the blend region is common-mode by construction, so it names no role.
    "delay_us",
    "role_attenuations_db",
})


@dataclass(frozen=True)
class BlendPrescription:
    """A validated blend-region correction and the evidence that justifies it.

    ``filters`` is a TOTAL, not a delta — the whole correction the next round
    applies, incumbent included.
    """

    #: The prescribed biquads, in emission order, normalized to the reduced
    #: record the emitter reads.
    filters: tuple[dict[str, Any], ...]
    #: Always ``"cut"``: the gate refuses every boost. The receipt's attribution
    #: key, spelled as the driver and room classes are.
    prescription_class: str
    packet_fingerprint: str
    prescriber_model: str
    prescriber_operator: str
    #: The region the proposal was checked against, echoed from the packet.
    band_hz: tuple[float, float]
    #: The prescriber's own words. NEVER parsed for behaviour — no branch here
    #: or in any caller reads it.
    rationale: str = ""
    #: How many characters of the submitted rationale were dropped to fit
    #: :data:`RATIONALE_MAX_CHARS`.
    rationale_dropped_chars: int = 0
    answers_packet: bool | None = None
    advisories: tuple[Advisory, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        """The receipt's view: what was prescribed, and what justifies it."""
        return {
            "artifact_schema_version": PRESCRIPTION_SCHEMA_VERSION,
            "kind": PRESCRIPTION_KIND,
            "prescription_class": self.prescription_class,
            "filters": [dict(f) for f in self.filters],
            "band_hz": [self.band_hz[0], self.band_hz[1]],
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
    """The contract a prescriber must satisfy, as data.

    One owner for the instructions a prescriber is given and the gate it is
    judged by. A PURE CONSTANT: nothing banked, measured, or
    household-authored reaches it, which makes prompt injection through the
    packet structurally impossible.
    """
    return {
        "artifact_schema_version": PRESCRIPTION_SCHEMA_VERSION,
        "kind": "jts_crossover_blend_prescription_contract",
        "required_top_level": {
            "artifact_schema_version": PRESCRIPTION_SCHEMA_VERSION,
            "kind": PRESCRIPTION_KIND,
            "filters": (
                "a list of objects, each exactly {biquad_type: 'Peaking', "
                "freq: <Hz>, q: <number>, gain: <dB>}"
            ),
        },
        "optional_top_level": {
            PACKET_FINGERPRINT_FIELD: "evidence echo; a mismatch is disclosed as answers_packet=false",
            "prescriber": {"model": "optional author", "operator": "optional operator"},
            "rationale": (
                f"free text; the first {RATIONALE_MAX_CHARS} characters are "
                "banked and any excess is dropped, with the dropped count on "
                "the receipt. It is stored for a human reader and is NEVER "
                "parsed for behaviour: no argument made here can widen a "
                "bound below."
            ),
        },
        "filters_are_a_total": (
            "prescribe the WHOLE correction the next round should apply, not a "
            "delta against the incumbent. The packet states the incumbent the "
            "measurement was taken through."
        ),
        "bounds": {
            "freq_hz": [EVALUABLE_HZ_MIN, EVALUABLE_HZ_MAX],
            "q_range": [EVALUABLE_Q_MIN, EVALUABLE_Q_MAX],
            "biquad_type": "Peaking",
            "max_gain_db": PRESCRIPTION_MAX_GAIN_DB,
            "cuts_are_free": (
                "a cut (gain <= 0) carries no depth ceiling and no composed "
                "ceiling: any depth the arithmetic can evaluate is "
                "admitted, and the round's own measured verify with "
                "auto-restore is the net. Its freq and Q must sit in freq_hz "
                "and q_range (ADR-0207) — not a policy ceiling but the range "
                "this system's evaluator and emitter realize faithfully"
            ),
        },
        "advisory_thresholds": {
            "max_filters": BLEND_MAX_FILTERS,
            "band_hz": "the blend contract's advisory_thresholds.band_hz",
        },
        "advisories": (
            "a choice past an advisory threshold is accepted; the section "
            "receipt lists it under advisories as {code, section, at, value, "
            "limit, unit}"
        ),
        "advisory_codes": sorted(BLEND_ADVISORY_CODES),
        "refusal_reasons": sorted(BLEND_PRESCRIPTION_REFUSAL_REASONS),
        "prohibited_keys": sorted(PROHIBITED_PRESCRIPTION_KEYS),
        "execution_boundary": {
            "model_may_propose": True,
            "model_may_execute": False,
            "model_may_grade_itself": False,
            "jts_validates_and_measures": True,
            "note": (
                "an accepted prescription becomes an ordinary measured "
                "candidate: the same admission, safety-envelope, headroom, "
                "variance and verify gates every automatic round faces, and "
                "the round's own adoption verdict decides keep or restore"
            ),
        },
    }



def find_prohibited_keys(value: Any, *, depth: int = 0) -> list[str]:
    """Every blocked key anywhere in the document, at any depth.

    Depth-bounded: the reader is pointed at operator-supplied files, and a
    deeply nested document is a cheap way to spend a recursion limit.
    """
    if depth > 12:
        return ["<nesting too deep>"]
    found: list[str] = []
    if isinstance(value, Mapping):
        for key, child in value.items():
            if str(key).strip().lower() in PROHIBITED_PRESCRIPTION_KEYS:
                found.append(str(key).strip().lower())
            found.extend(find_prohibited_keys(child, depth=depth + 1))
    elif isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        for child in value:
            found.extend(find_prohibited_keys(child, depth=depth + 1))
    return found


def _parse_filters(raw: Any) -> tuple[dict[str, Any], ...]:
    """The filter list's SHAPE, and none of its bounds."""
    raw = peq_list(raw, reason=FILTER_MALFORMED)
    # Peaking only (the default): a shelf across the blend region re-levels it,
    # which is the trim's fact.
    return tuple(
        parse_peq(entry, reason=FILTER_MALFORMED, where=f"filter {position}")
        for position, entry in enumerate(raw)
    )


_advise = partial(advise, "blend")


def _check_bounds(
    filters: tuple[dict[str, Any], ...], band_hz: tuple[float, float]
) -> list[Advisory]:
    """Refuse a boost and a filter the DSP cannot realise; advise on the count and the region."""
    lo, hi = band_hz
    advisories = [_advise(FILTER_COUNT_EXCEEDED, {}, len(filters), BLEND_MAX_FILTERS, "filters")
                  ] if len(filters) > BLEND_MAX_FILTERS else []
    for position, entry in enumerate(filters):
        freq = float(entry["freq"])
        q = float(entry["q"])
        gain = float(entry["gain"])
        # First: a boost is refused as one whatever its other bounds say, and
        # before the underflow probe below, which OVERFLOWS above ~+12330 dB.
        if gain > PRESCRIPTION_MAX_GAIN_DB:
            refuse(
                BOOST_ROUTE_UNAVAILABLE,
                f"filter {position} boosts {gain:g} dB, and a blend filter may "
                f"only cut (gain <= {PRESCRIPTION_MAX_GAIN_DB:g} dB). Propose a "
                "boost in the driver section, when the contract offers it",
                field=f"filters[{position}].gain",
                gain_db=gain,
                max_gain_db=PRESCRIPTION_MAX_GAIN_DB,
            )
        # Past these edges the emitter refuses the corner and the evaluator
        # clamps or loses the filter. See ADR-0374.
        if not EVALUABLE_HZ_MIN <= freq <= EVALUABLE_HZ_MAX:
            refuse(FILTER_MALFORMED, f"filter {position} at {freq:g} Hz is outside {EVALUABLE_HZ_MIN:g}-"
                   f"{EVALUABLE_HZ_MAX:g} Hz, where this system builds and evaluates it",
                   freq_hz=freq, evaluable_hz=[EVALUABLE_HZ_MIN, EVALUABLE_HZ_MAX])
        if not EVALUABLE_Q_MIN <= q <= EVALUABLE_Q_MAX:
            refuse(FILTER_MALFORMED, f"filter {position} Q {q:g} is outside {EVALUABLE_Q_MIN:g}-{EVALUABLE_Q_MAX:g}",
                   q=q, evaluable_q=[EVALUABLE_Q_MIN, EVALUABLE_Q_MAX])
        if not lo <= freq <= hi:
            advisories.append(_advise(FILTER_OUTSIDE_REGION, {"filter": position, "freq_hz": freq},
                                      freq, lo if freq < lo else hi, "Hz"))
        # 10**(gain/40) is exactly 0.0 below ~-12960 dB, and `biquad_coeffs`
        # divides by it — an uncaught ZeroDivisionError at evaluation time.
        if 10.0 ** (gain / 40.0) == 0.0:
            refuse(
                FILTER_MALFORMED,
                f"filter {position} gain {gain:g} dB underflows 64-bit "
                "arithmetic and cannot be evaluated or emitted",
            )
    return advisories


def _parse_prescription(
    raw: Mapping[str, Any],
) -> tuple[tuple[dict[str, Any], ...], str, str, str, str, int]:
    """Shape, identity and provenance — and none of the bounds.

    Shared whole between the request gate and the durable read-back.
    """
    if not isinstance(raw, Mapping):
        refuse(
            BLEND_PRESCRIPTION_MALFORMED,
            f"a prescription must be a mapping, got {type(raw).__name__}",
        )
    # BEFORE the unknown-field check: every prohibited key is also an unknown
    # one, so checking shape first would report a prescriber reaching for
    # `volume_db` as a typo.
    prohibited = sorted(set(find_prohibited_keys(raw)))
    if prohibited:
        refuse(
            PRESCRIPTION_PROHIBITED_FIELD,
            f"a prescription may not name {', '.join(prohibited)}: it supplies "
            "numbers into a fixed shape, never configuration, coefficients, or "
            "a per-role value",
            prohibited=prohibited,
        )
    unknown = sorted(set(raw) - _PRESCRIPTION_FIELDS)
    if unknown:
        refuse(
            BLEND_PRESCRIPTION_MALFORMED,
            f"unknown prescription field(s): {', '.join(unknown)}",
            unknown=unknown,
        )
    if raw.get("kind") != PRESCRIPTION_KIND:
        refuse(
            BLEND_PRESCRIPTION_MALFORMED,
            f"a prescription must name kind={PRESCRIPTION_KIND!r}, got "
            f"{raw.get('kind')!r}",
        )
    version = raw.get("artifact_schema_version")
    if version != PRESCRIPTION_SCHEMA_VERSION:
        refuse(
            PRESCRIPTION_SCHEMA_UNSUPPORTED,
            f"this build speaks prescription schema {PRESCRIPTION_SCHEMA_VERSION}, "
            f"got {version!r}",
            supported=PRESCRIPTION_SCHEMA_VERSION,
        )
    fingerprint = raw.get(PACKET_FINGERPRINT_FIELD, "")
    fingerprint = fingerprint.strip() if isinstance(fingerprint, str) else ""
    model, operator = read_prescriber(raw.get("prescriber"))
    rationale, rationale_dropped = read_rationale(raw.get("rationale"), reason=BLEND_PRESCRIPTION_MALFORMED)
    return (
        _parse_filters(raw.get("filters")),
        fingerprint,
        model,
        operator,
        rationale,
        rationale_dropped,
    )


def read_blend_prescription(
    raw: Mapping[str, Any] | None,
    *,
    packet_fingerprint: Any,
    band_hz: tuple[float, float] | None,
) -> BlendPrescription | None:
    """THE request gate. One point, and the one place every bound is applied.

    ``None`` when there is no prescription. Otherwise a validated
    :class:`BlendPrescription`, or :class:`BlendPrescriptionRefused` naming
    which gate said no.

    The two keywords are the evidence's answers: the packet's fingerprint and
    the blend contract's ``bounds.band_hz``. Taking VALUES keeps this module a
    leaf of the DAG. Both are required and undefaulted: a prescriber willing
    to lie cannot forge them, and a caller that forgot one would lose the
    evidence's opinion silently.

    Order is deliberate (shape, identity, region, per-filter bounds): each
    stage sends a prescriber somewhere different. The bounds are INCLUSIVE, so
    legality does not turn on float noise.
    """
    if raw is None:
        return None
    (
        filters, fingerprint, model, operator, rationale, rationale_dropped,
    ) = _parse_prescription(raw)

    if band_hz is None:
        refuse(
            REGION_UNAVAILABLE,
            "the blend contract names no band (bounds.band_hz), so there is no "
            "band a prescription could be checked against",
        )
    band = band_hz

    advisories = _check_bounds(filters, band)

    prescription = BlendPrescription(
        filters=filters,
        prescription_class="cut",
        packet_fingerprint=packet_fingerprint,
        answers_packet=fingerprint == packet_fingerprint if PACKET_FINGERPRINT_FIELD in raw else None,
        prescriber_model=model,
        prescriber_operator=operator,
        band_hz=band,
        rationale=rationale,
        rationale_dropped_chars=rationale_dropped,
        advisories=tuple(advisories),
    )
    return prescription


def blend_prescription_to_candidate_fields(
    prescription: BlendPrescription | None,
) -> dict[str, Any]:
    """The candidate fields a validated prescription contributes.

    The value must enter at CANDIDATE-BUILD time:
    ``MeasuredCrossoverCandidate.fingerprint`` is ``field(init=False)``, so a
    later application is invisible to it or refused as ``candidate_tampered``.
    ``{}`` for ``None``.
    """
    if prescription is None:
        return {}
    return {BLEND_CANDIDATE_FIELD: [dict(f) for f in prescription.filters]}


def read_prescription_bytes(payload: bytes) -> Mapping[str, Any]:
    """Decode one proposal document, treating every byte as hostile.

    The size cap is applied to the BYTES, before ``json.loads`` sees them.
    """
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
        # well under the byte cap: ~20 KB of `[[[[...]]]]` does it. A
        # RecursionError is a RuntimeError, so it matches neither arm above.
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
    """The digest of the bytes actually parsed — what was read, not what was
    meant, so a later reader can prove which document produced a round."""
    return hashlib.sha256(payload).hexdigest()
