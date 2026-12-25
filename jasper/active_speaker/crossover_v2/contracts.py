# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Crossover-v2 domain contracts: its refusal errors, a candidate's acoustic
context, and the engine's shared vocabulary."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from jasper.audio_measurement.design_axis import DESIGN_AXIS_DEG, on_design_axis  # re-exported: the kernel owns the mark test
from jasper.audio_measurement.evidence_identity import (
    FingerprintedRecord,
    json_fingerprint,
)
from jasper.platform.json_fields import require_finite

from ..crossover_section import CrossoverSection

__all__ = [
    "CandidateAcousticContext",
    "CandidateFcDisagreementError",
    "CrossoverV2ContractError",
    "CrossoverV2FlowError",
    "DESIGN_AXIS_DEG",
    "DRIVER_ROLES",
    "DRIVER_ROLE_TWEETER",
    "DRIVER_ROLE_WOOFER",
    "MEASURE_KINDS",
    "MEASURE_KIND_BASELINE",
    "MEASURE_KIND_CANDIDATE",
    "MEASURE_KIND_VERIFY",
    "NoCrossoverSectionsError",
    "POLARITY_INVERT",
    "POLARITY_KEEP",
    "POSITION_AXES",
    "POSITION_AXIS_HORIZONTAL",
    "POSITION_AXIS_VERTICAL",
    "on_design_axis",
]

SCHEMA_VERSION = 3


class CrossoverV2FlowError(RuntimeError):
    """The v2 session could not form a safe phase transition. Callers can catch
    all flow refusals at this boundary."""


class CrossoverV2ContractError(ValueError):
    """A crossover-v2 contract value is malformed, ambiguous, or inconsistent.
    ``refusal_reason`` is part of the contract; the message is not."""

    refusal_reason = "contract_invalid"


class NoCrossoverSectionsError(CrossoverV2ContractError):

    refusal_reason = "no_crossover_sections"


class CandidateFcDisagreementError(CrossoverV2ContractError):
    """Sections in one candidate context name more than one crossover corner."""

    refusal_reason = "candidate_fc_disagreement"



def _positive(value: Any, *, field_name: str) -> float:
    return require_finite(value, field=field_name, error=CrossoverV2ContractError, positive=True)


def _text(value: Any, *, field_name: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise CrossoverV2ContractError(
            f"{field_name} must be a non-empty trimmed string"
        )
    return value



@dataclass(frozen=True, init=False)
class CandidateAcousticContext(FingerprintedRecord):
    """One candidate preset's crossover corner and the sections that realize it.

    Agreement is EXACT, not toleranced: these sections are built in-process from
    a single float, so any inequality is a real disagreement. A role with no
    sections is legitimate (a driver with no crossover region runs full range),
    but at least one section must exist overall.
    """

    fc_hz: float
    _sections: tuple[tuple[str, tuple[CrossoverSection, ...]], ...] = field(repr=False)
    fingerprint: str = field(init=False)

    def __init__(
        self,
        *,
        fc_hz: float,
        sections_by_role: Mapping[str, Sequence[CrossoverSection]],
    ) -> None:
        corner = _positive(fc_hz, field_name="fc_hz")
        if not isinstance(sections_by_role, Mapping):
            raise CrossoverV2ContractError("sections_by_role must be a mapping")
        normalized: list[tuple[str, tuple[CrossoverSection, ...]]] = []
        total = 0
        for role, sections in sections_by_role.items():
            name = _text(role, field_name="section role")
            if isinstance(sections, (str, bytes)) or not isinstance(
                sections, Sequence
            ):
                raise CrossoverV2ContractError(
                    f"sections for role {name!r} must be a sequence"
                )
            frozen: list[CrossoverSection] = []
            for section in sections:
                if not isinstance(section, CrossoverSection):
                    raise CrossoverV2ContractError(
                        f"sections for role {name!r} must be CrossoverSection values"
                    )
                if float(section.fc_hz) != corner:
                    raise CandidateFcDisagreementError(
                        "candidate section Fc "
                        f"{float(section.fc_hz)!r} Hz disagrees with candidate "
                        f"context Fc {corner!r} Hz for role {name!r}"
                    )
                frozen.append(section)
                total += 1
            normalized.append((name, tuple(frozen)))
        if not normalized:
            raise NoCrossoverSectionsError("sections_by_role must not be empty")
        if total == 0:
            raise NoCrossoverSectionsError(
                "a candidate acoustic context needs at least one crossover section"
            )
        object.__setattr__(self, "fc_hz", corner)
        object.__setattr__(self, "_sections", tuple(sorted(normalized)))
        object.__setattr__(self, "fingerprint", json_fingerprint(self._core()))

    @classmethod
    def from_sections(
        cls, sections_by_role: Mapping[str, Sequence[CrossoverSection]]
    ) -> "CandidateAcousticContext":
        """Derive the corner from the sections themselves, which must be
        unanimous."""

        corners = {
            float(section.fc_hz)
            for sections in (sections_by_role or {}).values()
            for section in sections
        }
        if not corners:
            raise NoCrossoverSectionsError(
                "a candidate acoustic context needs at least one crossover section"
            )
        if len(corners) != 1:
            raise CandidateFcDisagreementError(
                f"candidate sections name {len(corners)} different crossover "
                f"corners: {sorted(corners)!r}"
            )
        return cls(fc_hz=corners.pop(), sections_by_role=sections_by_role)

    @property
    def sections_by_role(self) -> dict[str, tuple[CrossoverSection, ...]]:

        return {role: sections for role, sections in self._sections}

    @property
    def roles(self) -> tuple[str, ...]:
        return tuple(role for role, _ in self._sections)

    def _core(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "kind": "jts_crossover_v2_candidate_acoustic_context",
            "fc_hz": self.fc_hz,
            "sections_by_role": {
                role: [
                    {
                        "fc_hz": float(section.fc_hz),
                        "order": int(section.order),
                        "highpass": bool(section.highpass),
                    }
                    for section in sections
                ]
                for role, sections in self._sections
            },
        }


# The engine's measure/analyze parameter vocabulary (ADR-0228). Declared here
# so that a spec costs no NumPy import.
MEASURE_KIND_BASELINE = "baseline"
MEASURE_KIND_CANDIDATE = "candidate"
MEASURE_KIND_VERIFY = "verify"
MEASURE_KINDS = (
    MEASURE_KIND_BASELINE,
    MEASURE_KIND_CANDIDATE,
    MEASURE_KIND_VERIFY,
)

#: ``kind`` on the speaker's own per-take record. Records without it are not a
#: take reader's input. Here because `record_store` writes it and
#: `record_index` reads it; either owning it would put a cycle in the package
#: graph.
POSITION_EVIDENCE_KIND = "jts_crossover_v2_position_evidence"

#: Where the per-take JSON records land, RELATIVE to the evidence store's
#: artifacts root: `publish_json_artifact` prefixes
#: `{EVIDENCE_ROOT}/artifacts/`. A wrong glob matches nothing, silently.
BANKED_TAKE_GLOB = "crossover_v2/*/positions/*.json"

#: The key a banked file carries its MEASUREMENT kind under; a record's own
#: `kind` is its ARTIFACT kind.
MEASURE_KIND_KEY = "measure_kind"

POLARITY_KEEP = "keep"
POLARITY_INVERT = "invert"

#: A 2-way's driver branches. Owner: `profile.DRIVER_ROLES_BY_WAY[2]`.
DRIVER_ROLE_WOOFER = "woofer"
DRIVER_ROLE_TWEETER = "tweeter"
DRIVER_ROLES = (DRIVER_ROLE_WOOFER, DRIVER_ROLE_TWEETER)

#: A pose whose STATED displacement from the mark lies in the HORIZONTAL plane.
#: A compound move records its extra rise in
#: `spatial.PositionGeometry.vertical_deg`, never in `axis`.
POSITION_AXIS_HORIZONTAL = "horizontal"

#: A pose stated as a move ABOVE or BELOW mark height. Nothing rotates in
#: elevation, so such a pose commands no horizontal bearing: its
#: `spatial.PositionGeometry.degrees` is `None`, a different fact from "0 deg".
POSITION_AXIS_VERTICAL = "vertical"

POSITION_AXES = (POSITION_AXIS_HORIZONTAL, POSITION_AXIS_VERTICAL)
