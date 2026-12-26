# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The declared protection floor, and the refusal of a boost that reaches below it (ADR-0462, ADR-0472)."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from typing import Any, NoReturn

import numpy as np

from jasper.active_speaker.declaration.draft import load_design_draft
from jasper.active_speaker.declaration.driver_protection import declared_protection_highpass_floor_hz
from jasper.active_speaker.graph.branch_chain import chain_response
from jasper.active_speaker.graph.branch_target import SIGNIFICANT_GAIN_DB, STOPBAND_GAIN_MARGIN_OCTAVES, octave_scaled
from jasper.active_speaker.tune.section_rules import refuse

DriverPassbands = Mapping[str, tuple[float, float]]

#: A boost below its role's declared protection floor: a hard limit (ADR-0472).
FILTER_OUTSIDE_PASSBAND = "driver_filter_outside_passband"

#: The same floor judged on the composed chain (ADR-0462): a hard limit.
GAIN_BELOW_PROTECTION_FLOOR = "driver_gain_below_protection_floor"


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


def today_protection_floors_hz() -> dict[str, float]:
    """:func:`driver_protection_floors_from_safety_profile` of today's declaration; none saved, none. See ADR-0476."""
    return driver_protection_floors_from_safety_profile(load_design_draft().get("driver_safety_profile") or {})


def _refuse_below(position: int, entry: Mapping[str, Any], limit: float,
                  band: tuple[float, float] | None) -> NoReturn:
    role, freq = str(entry["role"]), float(entry["freq"])
    refuse(
        FILTER_OUTSIDE_PASSBAND,
        f"filter {position} boosts at {freq:.1f} Hz, below {limit:.1f} Hz, "
        f"the lowest frequency the {role} takes a boost",
        role=role, value=freq, limit=limit, unit="Hz",
        **({} if band is None else {"passband_hz": list(band)}),
    )


def check_protection_floor(filters: Sequence[Mapping[str, Any]], floors: Mapping[str, float],
                           passbands: DriverPassbands | None = None) -> None:
    """The protection floor's two tests on boosts, in this order: a boost centred
    below its role's floor is refused (ADR-0472), then the boosts' gain below the
    floor ÷ 2^margin (ADR-0462, ADR-0473). ``floors`` is
    :func:`driver_protection_floors_from_safety_profile`; ``passbands`` only add
    the band to the first test's evidence. See ADR-0476.
    """
    for position, entry in enumerate(filters):
        floor = floors.get(str(entry["role"]))
        if float(entry["gain"]) > 0.0 and floor is not None and float(entry["freq"]) < floor:
            _refuse_below(position, entry, floor, (passbands or {}).get(str(entry["role"])))
    _check_gain_below_floor(filters, floors)


def _check_gain_below_floor(filters: Sequence[Mapping[str, Any]], floors: Mapping[str, float]) -> None:
    """Refuse boosts that lift a protected role above the limit below its declared floor ÷ 2^margin.

    The limit frequency reads the declared floor, never a band (ADR-0462, ADR-0473).
    Cuts do not count. Below the limit frequency a bell centred at or above it and a
    high shelf only rise with frequency and a low shelf only falls, so the sum of each
    one's gain at the limit (a low shelf's full gain; a bell centred below the limit,
    its full gain) bounds the boosts' composed gain there, with no sampling grid.
    """
    for role, declared in sorted(floors.items()):
        below_hz = octave_scaled(declared, -STOPBAND_GAIN_MARGIN_OCTAVES)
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
                   f"the {role}'s boosts may gain up to {bound_db:.2f} dB below {below_hz:.1f} Hz (its declared protection "
                   f"floor moved down {STOPBAND_GAIN_MARGIN_OCTAVES:g} octave); there they "
                   f"may gain at most {SIGNIFICANT_GAIN_DB:g} dB, and cuts do not count",
                   role=role, value=bound_db, limit=SIGNIFICANT_GAIN_DB, unit="dB", below_hz=below_hz)
