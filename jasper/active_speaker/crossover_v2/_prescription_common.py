# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Shared strict parsing and the advisory shape; each prescription judge supplies its codes."""
from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, NoReturn

from jasper.platform.biquad import SHELF_Q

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
