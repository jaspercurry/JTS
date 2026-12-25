# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""A bounded relative-delay search (:class:`NullWalkSpec`), and a frozen JSON payload
(:class:`DspPredecessor`)."""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass, field
from typing import Any, Mapping

from jasper.audio_measurement.fingerprinted_record import FingerprintedRecord
from jasper.platform.json_fields import canonical_json_bytes, freeze_json, require_finite

MIN_STEP_US = 50.0
MAX_STEP_US = 100.0
DEFAULT_SOUND_SPEED_M_S = 343.0
MAX_DSP_DELAY_US = 20_000.0

_SPEC_KIND = "jts_null_walk_spec"
_SPEC_SCHEMA_VERSION = 2


class NullWalkError(ValueError):
    """The specification or payload violates the timing contract."""


def _canonical_state(
    state: Mapping[str, Any],
    *,
    field_name: str,
) -> tuple[str, str]:
    if not isinstance(state, Mapping) or not state:
        raise NullWalkError(f"{field_name} must be a non-empty mapping")
    canonical = canonical_json_bytes(freeze_json(state, field=field_name, error=NullWalkError))
    return canonical.decode("ascii"), hashlib.sha256(canonical).hexdigest()


@dataclass(frozen=True, init=False)
class DspPredecessor:
    """One JSON payload, frozen, with a stable identity.

    ``state`` returns a fresh copy, so a mutable caller object cannot silently
    move what was frozen. An ambiguous shape (:func:`freeze_json`) is refused.
    """

    _state_json: str = field(repr=False)
    fingerprint: str

    def __init__(self, state: Mapping[str, Any]) -> None:
        canonical, fingerprint = _canonical_state(
            state,
            field_name="predecessor state",
        )
        object.__setattr__(self, "_state_json", canonical)
        object.__setattr__(self, "fingerprint", fingerprint)

    @property
    def state(self) -> dict[str, Any]:
        state = json.loads(self._state_json)
        assert isinstance(state, dict)  # guaranteed by _canonical_state
        return state


def geometry_seed_us(
    signed_path_difference_m: Any,
    *,
    signed_transport_difference_us: Any = 0.0,
    sound_speed_m_s: Any = DEFAULT_SOUND_SPEED_M_S,
) -> float:
    """An a-priori relative delay from signed geometry plus known transport.

    Both signed differences are ``negative target minus positive target``. A
    positive result therefore means the positive target needs that much DSP
    delay; a negative result means the negative target needs its absolute value.
    """

    path = _finite(signed_path_difference_m, field="signed_path_difference_m")
    transport = _finite(
        signed_transport_difference_us,
        field="signed_transport_difference_us",
    )
    speed = _finite(sound_speed_m_s, field="sound_speed_m_s")
    if speed <= 0.0:
        raise NullWalkError("sound_speed_m_s must be positive")
    return path / speed * 1_000_000.0 + transport


def _finite(value: Any, *, field: str) -> float:
    return require_finite(value, field=field, error=NullWalkError)


def _canonical_payload(payload: Mapping[str, Any]) -> bytes:
    try:
        return canonical_json_bytes(dict(payload))
    except (TypeError, ValueError) as exc:
        raise NullWalkError("null-walk payload is not canonical JSON data") from exc


def _payload_fingerprint(payload: Mapping[str, Any]) -> str:
    return hashlib.sha256(_canonical_payload(payload)).hexdigest()


@dataclass(frozen=True)
class NullWalkSpec(FingerprintedRecord):
    """A geometry-seeded relative-delay search, held to half a crossover period
    either side of the seed."""

    crossover_fc_hz: float
    geometry_seed_us: float
    positive_delay_target: str
    negative_delay_target: str
    step_us: float = MAX_STEP_US

    def __post_init__(self) -> None:
        fc = _finite(self.crossover_fc_hz, field="crossover_fc_hz")
        seed = _finite(self.geometry_seed_us, field="geometry_seed_us")
        step = _finite(self.step_us, field="step_us")
        positive_target = str(self.positive_delay_target).strip().lower()
        negative_target = str(self.negative_delay_target).strip().lower()
        if fc <= 0.0:
            raise NullWalkError("crossover_fc_hz must be positive")
        if not MIN_STEP_US <= step <= MAX_STEP_US:
            raise NullWalkError(
                f"step_us must be between {MIN_STEP_US:g} and {MAX_STEP_US:g}"
            )
        if not positive_target or not negative_target:
            raise NullWalkError("delay targets must be non-empty")
        if positive_target == negative_target:
            raise NullWalkError("positive and negative delay targets must differ")
        object.__setattr__(self, "crossover_fc_hz", fc)
        object.__setattr__(self, "geometry_seed_us", seed)
        object.__setattr__(self, "step_us", step)
        object.__setattr__(self, "positive_delay_target", positive_target)
        object.__setattr__(self, "negative_delay_target", negative_target)

    @property
    def half_period_us(self) -> float:
        return 1_000_000.0 / (2.0 * self.crossover_fc_hz)

    @property
    def lower_bound_us(self) -> float:
        return self.geometry_seed_us - self.half_period_us

    @property
    def upper_bound_us(self) -> float:
        return self.geometry_seed_us + self.half_period_us

    @property
    def candidate_count(self) -> int:
        return 1 + 2 * self.steps_each_side

    @property
    def steps_each_side(self) -> int:
        return math.floor((self.half_period_us + self.step_us * 1e-9) / self.step_us)

    @property
    def fine_grid_index_min(self) -> int:
        return -self.steps_each_side

    @property
    def fine_grid_index_max(self) -> int:
        return self.steps_each_side

    @property
    def fingerprint(self) -> str:  # type: ignore[override]
        return _payload_fingerprint(self._core())

    def fine_grid_coordinate(self, index: Any) -> float:
        if type(index) is not int:
            raise NullWalkError("fine-grid index must be an integer")
        if not self.fine_grid_index_min <= index <= self.fine_grid_index_max:
            raise NullWalkError("fine-grid index is outside the physical half-period")
        coordinate = round(self.geometry_seed_us + index * self.step_us, 6)
        if abs(coordinate) > MAX_DSP_DELAY_US:
            raise NullWalkError(
                "bounded null walk exceeds the CamillaDSP 20 ms delay ceiling"
            )
        return coordinate

    def _core(self) -> dict[str, Any]:
        return {
            "schema_version": _SPEC_SCHEMA_VERSION,
            "kind": _SPEC_KIND,
            "crossover_fc_hz": self.crossover_fc_hz,
            "geometry_seed_us": self.geometry_seed_us,
            "positive_delay_target": self.positive_delay_target,
            "negative_delay_target": self.negative_delay_target,
            "half_period_us": self.half_period_us,
            "lower_bound_us": self.lower_bound_us,
            "upper_bound_us": self.upper_bound_us,
            "step_us": self.step_us,
            "candidate_count": self.candidate_count,
            "fine_grid_index_min": self.fine_grid_index_min,
            "fine_grid_index_max": self.fine_grid_index_max,
        }
