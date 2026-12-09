# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Driver test-signal bounds for active speakers.

The global test-frequency range, the per-role sweep durations, and the
protective tweeter high-pass corner derived from a preset. Side-effect free.
"""

from __future__ import annotations

import math
from typing import Any

from jasper.platform.json_fields import as_float

from .profile import ActiveSpeakerPreset

PROTECTIVE_TWEETER_HP_MULTIPLIER = 2.0
MIN_DRIVER_TEST_FREQUENCY_HZ = 20.0
# Kept in lockstep with jasper.audio_measurement.program.MEASURE_SWEEP_F_HI_HZ
# (#1668): both name the same "no driver test tone goes above this" global
# ceiling. A test pins the two constants equal so they can't silently drift
# apart.
MAX_DRIVER_TEST_FREQUENCY_HZ = 23_000.0

# Sweep duration is part of the protected stimulus contract, not presentation
# policy.  Longer LF sweeps buy processing gain where domestic ambient noise is
# highest; a tweeter stays deliberately short to bound thermal exposure.
DRIVER_SWEEP_DURATIONS_S = {
    "subwoofer": 12.0,
    "woofer": 12.0,
    "mid": 8.0,
    "tweeter": 4.0,
}
DEFAULT_DRIVER_SWEEP_DURATION_S = 6.0
MAX_TWEETER_SWEEP_DURATION_S = 4.0


def driver_sweep_duration_s(role: str) -> float:
    """Return the protected measurement-sweep duration for ``role``.

    This is intentionally colocated with the driver test bounds:
    capture/UI code must not invent a second duration table.  The explicit
    tweeter clamp is defense in depth if the table is edited later.
    """

    role_id = str(role or "").strip().lower()
    duration = DRIVER_SWEEP_DURATIONS_S.get(
        role_id, DEFAULT_DRIVER_SWEEP_DURATION_S
    )
    if role_id == "tweeter":
        duration = min(duration, MAX_TWEETER_SWEEP_DURATION_S)
    return float(duration)


def strictest_crossover_highpass_hz(
    preset: ActiveSpeakerPreset,
    role: str,
) -> float | None:
    """The strictest (highest) crossover corner that high-passes ``role``.

    One derivation of "the crossover corner this driver is protected at", so
    the protective-high-pass clamp below, the staged metadata that publishes
    it, the L0 emit gate that refuses a below-floor graph
    (``camilla_yaml.gates._assert_tweeter_crossover_honours_declared_floor``), and
    the apply path's check
    (``crossover_declaration.assert_crossover_honours_declared_floor``) all
    compare the same number.
    """

    role_id = str(role or "").strip().lower()
    fc_values = [
        region.fc_hz
        for region in preset.crossover_regions
        if region.upper_driver == role_id
    ]
    return max(fc_values) if fc_values else None


def declared_protection_floor_hz(
    preset: ActiveSpeakerPreset,
    role: str,
) -> float | None:
    """The confirmed declared protection floor ``role``'s driver carries.

    A thin read of the preset-carried value; the floor itself is owned and
    parsed by ``driver_protection.declared_protection_highpass_floor_hz`` at
    the one point the preset is compiled (``preset_binding._driver_spec_from_preview``).
    """

    spec = preset.drivers.get(str(role or "").strip().lower())
    return _finite_positive(getattr(spec, "protection_highpass_floor_hz", None))


def protective_tweeter_highpass_frequency_hz(
    preset: ActiveSpeakerPreset,
    role: str,
) -> float | None:
    """Return the extra commissioning tweeter high-pass emitted in CamillaDSP.

    Defense in depth in series with the crossover high-pass, so it is derived
    at a multiple of the crossover corner — but it is CLAMPED UP to the
    driver's own declared protection floor. Without that clamp the protection
    tracks the crossover downwards: a candidate crossing 1.3 octaves below a
    5000 Hz declared floor produced a 4000 Hz "protective" high-pass, i.e. the
    guard followed the very error it exists to catch (issue #2491). The clamp
    only ever raises the corner, and only when
    a floor is declared; an undeclared driver keeps the unclamped multiple.
    """

    role_id = str(role or "").strip().lower()
    if role_id != "tweeter":
        return None
    strictest_fc = strictest_crossover_highpass_hz(preset, role_id)
    if strictest_fc is None:
        return None
    derived = strictest_fc * PROTECTIVE_TWEETER_HP_MULTIPLIER
    floor = declared_protection_floor_hz(preset, role_id)
    if floor is None:
        return derived
    return max(floor, derived)


def _finite_positive(value: Any) -> float | None:
    out = as_float(value)
    return out if out is not None and math.isfinite(out) and out > 0 else None
