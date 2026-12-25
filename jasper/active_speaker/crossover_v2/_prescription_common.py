# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Shared strict parsing and the advisory shape; each prescription judge supplies its codes."""
from __future__ import annotations

import json
import math
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, NoReturn

from jasper.platform.biquad import EVALUABLE_HZ_MAX, EVALUABLE_HZ_MIN, EVALUABLE_Q_MAX, EVALUABLE_Q_MIN, SHELF_Q

RATIONALE_MAX_CHARS = 1_200

#: The byte ceiling on ONE driver or room section, applied once its class is
#: known: a CONTENT bound, unlike the family's
#: :data:`~.blend_prescription.PRESCRIPTION_MAX_BYTES` (64 KiB), which runs
#: before the document names its kind. 32 KiB is five times the largest
#: legitimate driver document (8 filters x 4 roles, full provenance and a
#: 1,200-character rationale: ~6 KiB pretty-printed).
SECTION_PRESCRIPTION_MAX_BYTES = 32 * 1024

#: The reduced filter record ``chain_response`` and the emitter both speak.
PEQ_FIELDS = frozenset({"biquad_type", "freq", "q", "gain"})
_PEAKING_ONLY = frozenset({"Peaking"})

#: The shape refusal every judge in this family raises under its own prefixed
#: name (``ALIGNMENT_PRESCRIPTION_MALFORMED``, ``BLEND_PRESCRIPTION_MALFORMED``,
#: ...). One string, one owner, so a caller comparing codes across doors is
#: comparing the same value rather than two literals that happened to match.
PRESCRIPTION_MALFORMED = "prescription_malformed"


class BriefRefused(ValueError):
    """A fit brief whose shape is wrong: the field, and the number that failed where one did."""

    def __init__(self, field: str, detail: str, failed: Mapping[str, Any] | None = None) -> None:
        super().__init__(detail)
        self.field, self.detail, self.failed = field, detail, dict(failed or {})


class BlendPrescriptionRefused(ValueError):
    """A judge refusal with its code and measured evidence."""

    def __init__(
        self,
        reason: str,
        detail: str,
        *,
        evidence: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(detail)
        self.reason = reason
        self.detail = detail
        self.evidence: Mapping[str, Any] = dict(evidence or {})


def refuse(reason: str, detail: str, **evidence: Any) -> NoReturn:
    raise BlendPrescriptionRefused(reason, detail, evidence=evidence or None)


@dataclass(frozen=True)
class Advisory:
    """A taste threshold a document crossed: the choice stands, and the receipt
    shows the number. ``at`` locates it (side, filter index, Hz). See ADR-0461."""

    code: str
    section: str
    at: Mapping[str, Any]
    value: float
    limit: float
    unit: str

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "section": self.section, "at": dict(self.at),
                "value": self.value, "limit": self.limit, "unit": self.unit}


def advise(section: str, code: str, at: Mapping[str, Any], value: float, limit: float, unit: str) -> Advisory:
    return Advisory(code=code, section=section, at=at, value=float(value), limit=float(limit), unit=unit)


#: Keys no proposal may contain at any depth: configuration, coefficients and
#: commands, and the levels and delays that another section or the solver owns.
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
    "delay_us",
    "role_attenuations_db",
})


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


@dataclass(frozen=True)
class Header:
    """What one door's envelope must name, the fields it may carry and the codes it refuses with."""

    kind: str
    version: int
    fields: frozenset[str]
    malformed: str
    unsupported: str
    #: ``None``: a prohibited key is refused as any other unknown field.
    prohibited: str | None = None
    #: Which of ``unknown`` and ``supported`` a refusal carries as evidence.
    evidence: frozenset[str] = frozenset()


def check_header(raw: Any, header: Header) -> None:
    """Refuse a document that is not this door's, before any content field is read."""
    if not isinstance(raw, Mapping):
        refuse(header.malformed, f"a prescription must be a mapping, got {type(raw).__name__}")
    # Before the unknown fields, which hold every prohibited key too.
    if header.prohibited and (prohibited := sorted(set(find_prohibited_keys(raw)))):
        refuse(header.prohibited, f"a prescription may not name {', '.join(prohibited)}: it supplies numbers into a "
               "fixed shape, never configuration, coefficients, or a per-role level", prohibited=prohibited)
    if unknown := sorted(set(raw) - header.fields):
        refuse(header.malformed, f"unknown prescription field(s): {', '.join(unknown)}",
               **({"unknown": unknown} if "unknown" in header.evidence else {}))
    if raw.get("kind") != header.kind:
        refuse(header.malformed, f"a prescription must name kind={header.kind!r}, got {raw.get('kind')!r}")
    if (version := raw.get("artifact_schema_version")) != header.version:
        refuse(header.unsupported, f"this build speaks {header.kind} schema {header.version}, got {version!r}",
               **({"supported": header.version} if "supported" in header.evidence else {}))


def check_section_size(raw: Mapping[str, Any], *, reason: str) -> None:
    size = len(json.dumps(raw).encode())
    if size > SECTION_PRESCRIPTION_MAX_BYTES:
        refuse(reason, f"this section may be at most {SECTION_PRESCRIPTION_MAX_BYTES} bytes, got {size}",
               max_bytes=SECTION_PRESCRIPTION_MAX_BYTES, got_bytes=size)


def finite_number(value: Any, *, reason: str, field: str) -> float:
    """One numeric field, strictly — no coercion, ever.

    ``bool`` is refused because it is an ``int`` and ``gain=True`` would read as
    a +1 dB boost; strings because ``float("1900")`` succeeds.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        refuse(reason, f"{field} must be a number, got {type(value).__name__}")
    try:
        number = float(value)
    except OverflowError:
        # `10 ** 400` is a legal JSON number and a legal Python int that passes
        # the isinstance check, and `float()` raises rather than returning inf.
        # Refusing here keeps it inside the closed vocabulary instead of
        # escaping the gate as an OverflowError.
        refuse(reason, f"{field} is too large to be a filter coefficient")
    if not math.isfinite(number):
        refuse(reason, f"{field} must be finite, got {number!r}")
    return number


def peq_list(raw: Any, *, reason: str) -> Sequence[Any]:
    """A prescription's filter list: an array, never absent, an object or text."""
    if raw is None:
        refuse(reason, "a prescription must state a filters list")
    if isinstance(raw, (Mapping, str, bytes)) or not isinstance(raw, Sequence):
        refuse(reason, f"filters must be a list, got {type(raw).__name__}")
    return raw


def parse_peq(
    entry: Any,
    *,
    reason: str,
    where: str,
    biquad_types: frozenset[str] = _PEAKING_ONLY,
    extra_fields: frozenset[str] = frozenset(),
    default_type: str | None = None,
) -> dict[str, Any]:
    """One filter's shape, and none of its bounds; every failure is ``reason``."""
    if not isinstance(entry, Mapping):
        refuse(reason, f"{where} must be an object, got {type(entry).__name__}")
    unknown = sorted(set(entry) - PEQ_FIELDS - extra_fields)
    if unknown:
        refuse(reason, f"{where} carries unknown field(s): {', '.join(unknown)}")
    biquad_type = entry.get("biquad_type", default_type)
    if not isinstance(biquad_type, str) or biquad_type not in biquad_types:
        refuse(reason, f"{where} must be one of {sorted(biquad_types)}, got {biquad_type!r}")
    freq = finite_number(entry.get("freq"), reason=reason, field=f"{where} freq")
    gain = finite_number(entry.get("gain"), reason=reason, field=f"{where} gain")
    # A shelf has no steepness of its own: the emitter's shelf has no `q` and
    # the evaluator forces SHELF_Q, so a stated one is replaced, not honoured.
    # Written into the record because `_validated_biquad_entry` needs a `q`.
    q = (
        finite_number(entry.get("q"), reason=reason, field=f"{where} q")
        if biquad_type == "Peaking" else SHELF_Q
    )
    if freq <= 0.0:
        refuse(reason, f"{where} freq must be positive")
    return {"biquad_type": biquad_type, "freq": freq, "q": q, "gain": gain}


#: Above this a gain's 10**(gain/40) overflows 64-bit arithmetic.
_GAIN_DB_EVALUABLE_MAX = 40.0 * math.log10(sys.float_info.max)


def check_evaluable(entry: Mapping[str, Any], *, reason: str, where: str, **hz_evidence: Any) -> None:
    """Refuse a filter the emitter cannot build or the evaluator cannot evaluate. See ADR-0374."""
    freq, q, gain = float(entry["freq"]), float(entry["q"]), float(entry["gain"])
    if not EVALUABLE_HZ_MIN <= freq <= EVALUABLE_HZ_MAX:
        refuse(reason, f"{where} at {freq:g} Hz is outside {EVALUABLE_HZ_MIN:g}-{EVALUABLE_HZ_MAX:g} Hz, "
               "where this system builds and evaluates it", **hz_evidence, freq_hz=freq,
               evaluable_hz=[EVALUABLE_HZ_MIN, EVALUABLE_HZ_MAX])
    if not EVALUABLE_Q_MIN <= q <= EVALUABLE_Q_MAX:
        refuse(reason, f"{where} Q {q:g} is outside {EVALUABLE_Q_MIN:g}-{EVALUABLE_Q_MAX:g}",
               q=q, evaluable_q=[EVALUABLE_Q_MIN, EVALUABLE_Q_MAX])
    # 10**(gain/40) is exactly 0.0 below ~-12960 dB, and `biquad_coeffs` divides by it.
    if gain > _GAIN_DB_EVALUABLE_MAX or 10.0 ** (gain / 40.0) == 0.0:
        refuse(reason, f"{where} gain {gain:g} dB exceeds finite 64-bit arithmetic "
               "and cannot be evaluated or emitted")


def read_prescriber(raw: Any) -> tuple[str, str]:
    if not isinstance(raw, Mapping):
        return "", ""
    values: list[str] = []
    for field in ("model", "operator"):
        value = raw.get(field)
        values.append(" ".join(value.split()) if isinstance(value, str) else "")
    return values[0], values[1]


def read_artifacts(value: Any) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)):
        return ()
    return tuple(entry.strip() for entry in value if isinstance(entry, str) and entry.strip())


def read_rationale(raw: Any, *, reason: str) -> tuple[str, int]:
    """The prescriber's own words, banked to the ceiling, and what was dropped.

    Truncates rather than refusing (ADR-0207), counting the loss onto
    :attr:`BlendPrescription.rationale_dropped_chars`. Still strictly TEXT.
    """
    if raw is None:
        return "", 0
    if not isinstance(raw, str):
        refuse(
            reason,
            f"rationale must be text, got {type(raw).__name__}",
        )
    text = " ".join(raw.split())
    return text[:RATIONALE_MAX_CHARS], max(0, len(text) - RATIONALE_MAX_CHARS)
