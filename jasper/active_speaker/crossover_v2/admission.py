# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Whether a placement has one more take left, and what that take costs."""

from __future__ import annotations

from dataclasses import dataclass

from jasper.platform.json_fields import finite_float

from .refusal_copy import TakeCharge, TakeVerdict

__all__ = [
    "LEVEL_RETAKES",
    "MAX_EXTRA_ATTEMPTS_PER_POSITION",
    "AttemptOverspendError",
    "SlotAttempts",
]


#: A placement's takes after its free first, of every charge but a replay (ADR-0422).
MAX_EXTRA_ATTEMPTS_PER_POSITION = 2
#: The verdicts that retake at the level they name.
LEVEL_RETAKES = frozenset({"retake_louder", "retake_quieter"})


class AttemptOverspendError(RuntimeError):
    """A slot was charged an extra attempt it did not have."""


@dataclass
class SlotAttempts:
    admitted: int = 0
    by_household: int = 0
    by_speaker: int = 0
    charge: TakeCharge = "operator"
    #: The last take's fault and reading, when it was refused for a retake at its own level.
    refusal: tuple[str, float] | None = None
    #: A take repeated that refusal, so no retake here can change the answer (ADR-0428).
    repeated: bool = False

    def left(self) -> int:
        """Extra takes left: the placement's cap less every charged take (ADR-0422)."""
        return 0 if self.repeated else max(0, MAX_EXTRA_ATTEMPTS_PER_POSITION - self.by_household - self.by_speaker)

    def can_retry(self, charge: TakeCharge = "operator") -> bool:
        return charge == "replay" or self.left() > 0

    def can_admit(self, charge: TakeCharge) -> bool:
        return not self.admitted or self.can_retry(charge)

    def admit(self) -> None:
        """Count one admitted take: a slot's first is free, and each later one spends its charge."""
        if self.admitted:
            self.spend(self.charge)
        self.admitted += 1

    def spend(self, charge: TakeCharge) -> None:
        if not self.can_retry(charge):
            raise AttemptOverspendError("slot has no attempts left for this initiator")
        if charge == "speaker":
            self.by_speaker += 1
        elif charge != "replay":
            self.by_household += 1

    def note(self, verdict: TakeVerdict) -> None:
        """Keep a take's refusal for a retake at its own level: its fault, and its level
        reading or else its peak. One that repeats the last, its reading within
        ``SAME_POSE_DRIFT_DB``, spends the placement. A replay leaves the last as it is (ADR-0428)."""
        from .capture_dispatch import SAME_POSE_DRIFT_DB  # lazy: it loads scipy, and the arm-walk CLI imports this module
        if verdict.charge == "replay":
            return
        reading = finite_float(verdict.evidence.get("level_db_spl", verdict.evidence.get("peak_dbfs")))
        last, self.refusal = self.refusal, (
            (verdict.fault, reading) if verdict.fault and reading is not None and verdict.next not in LEVEL_RETAKES
            else None)
        if last and self.refusal and last[0] == self.refusal[0] and abs(last[1] - self.refusal[1]) <= SAME_POSE_DRIFT_DB:
            self.repeated = True
