# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from dataclasses import dataclass

from jasper.platform.json_fields import require_finite

AUDIO_BAND_TOP_HZ: float = 20_000.0
#: No driver test signal goes above this (#1668).
MAX_DRIVER_TEST_FREQUENCY_HZ = 23_000.0


def _positive_number(value: object, *, field: str) -> float:
    return require_finite(value, field=field, positive=True)


@dataclass(frozen=True, slots=True)
class FrequencyBand:
    """A closed positive-frequency interval.

    A zero-width interval is intentional: it represents a single-frequency
    tone and participates in the same subset decision as a sweep.
    """

    lower_hz: float
    upper_hz: float

    def __post_init__(self) -> None:
        lower = _positive_number(self.lower_hz, field="lower_hz")
        upper = _positive_number(self.upper_hz, field="upper_hz")
        if lower > upper:
            raise ValueError("lower_hz must not exceed upper_hz")
        object.__setattr__(self, "lower_hz", lower)
        object.__setattr__(self, "upper_hz", upper)

    def is_subset_of(self, other: FrequencyBand) -> bool:
        """Return whether this closed interval is contained by ``other``."""

        return self.lower_hz >= other.lower_hz and self.upper_hz <= other.upper_hz

    def to_dict(self) -> dict[str, float]:
        return {"lower_hz": self.lower_hz, "upper_hz": self.upper_hz}
