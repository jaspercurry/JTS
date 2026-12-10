# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The crossover sections a branch runs through, as a numpy-free leaf: a
contract or an emitter that names them does not pay :mod:`.branch_chain`'s
maths."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Iterable, Mapping


@dataclass(frozen=True)
class CrossoverSection:
    """One Linkwitz-Riley section a branch runs through. ``order`` is the LR order the graph
    emits (:data:`jasper.active_speaker.profile.SUPPORTED_LR_ORDERS`).
    """

    fc_hz: float
    order: int
    highpass: bool


def sections_by_role(regions: Iterable[Any]) -> dict[str, tuple[CrossoverSection, ...]]:
    """Map each driver role to the Linkwitz-Riley sections its branch runs through, from a
    preset's crossover regions. The single derivation for both the session and the
    emitter, so the two cannot drift apart. A role with no region gets no sections (runs
    FULL RANGE in the emitted graph). ``regions`` are duck-typed on
    ``lower_driver``/``upper_driver``/``fc_hz``/``order``, mirroring
    ``camilla_yaml.filters._emit_baseline_driver_definitions``.
    """
    out: dict[str, list[CrossoverSection]] = {}
    for region in regions:
        fc_hz = float(getattr(region, "fc_hz", 0.0))
        order = int(getattr(region, "order", 0))
        lower = getattr(region, "lower_driver", None)
        upper = getattr(region, "upper_driver", None)
        if lower is not None:
            out.setdefault(str(lower), []).append(
                CrossoverSection(fc_hz=fc_hz, order=order, highpass=False)
            )
        if upper is not None:
            out.setdefault(str(upper), []).append(
                CrossoverSection(fc_hz=fc_hz, order=order, highpass=True)
            )
    return {role: tuple(sections) for role, sections in out.items()}


class RoleProtectionDisagrees(ValueError):
    """Two outputs of one role confirm different protection sections.

    The emitted role chain is ONE grouped pipeline step over every output of
    the role, so it cannot carry a per-output corner. Refused rather than
    unioned: a union would apply a rear-only high-pass to the front driver.
    """

    code = "role_protection_sections_disagree"

    def __init__(self, role: str) -> None:
        self.role = role
        super().__init__(f"{self.code}:{role}")


def confirmed_protection_sections(
    safety_profile: Mapping[str, Any], role_targets: Mapping[str, str] | None = None,
) -> dict[str, tuple[CrossoverSection, ...]]:
    """Resolve confirmed role protection; unrepresentable shapes fail closed."""
    targets = safety_profile.get("targets")
    if not isinstance(targets, list):
        raise ValueError("confirmed safety profile has no target list")
    out: dict[str, tuple[CrossoverSection, ...]] = {}
    requested = (role_targets.items() if role_targets is not None else (
        (target["role"], target["target_fingerprint"]) for target in targets
    ))
    # Matched on the fingerprint alone: it already identifies ONE physical
    # target, and a role carries more than one of them on a cardioid speaker
    # (ADR-0316), whose rear rides its role's protection chain.
    for key, fingerprint in sorted(requested):
        matches = [
            target for target in targets
            if isinstance(target, Mapping)
            and target.get("target_fingerprint") == fingerprint
        ]
        if len(matches) != 1:
            raise ValueError(f"confirmed protection target is not unique for {key}")
        role = str(matches[0].get("role") or "")
        raw_filters = matches[0].get("required_protection_filters")
        if not isinstance(raw_filters, list):
            raise ValueError(f"confirmed protection filters are missing for {role}")
        sections: list[CrossoverSection] = []
        for raw in raw_filters:
            if not isinstance(raw, Mapping) or raw.get("kind") not in {
                "highpass", "lowpass",
            }:
                raise ValueError(f"confirmed protection filter is invalid for {role}")
            cutoff = float(raw.get("cutoff_hz", 0.0))
            slope = float(raw.get("minimum_slope_db_per_octave", 0.0))
            order = next((value for value in (2, 4, 8) if value * 6.0 >= slope), 0)
            if not (math.isfinite(cutoff) and math.isfinite(slope)) or cutoff <= 0 or not order:
                raise ValueError(f"confirmed protection filter is unsupported for {role}")
            sections.append(CrossoverSection(cutoff, order, raw["kind"] == "highpass"))
        if role in out and out[role] != tuple(sections):
            raise RoleProtectionDisagrees(role)
        out[role] = tuple(sections)
    return out
