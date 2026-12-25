# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The frames a measurement capture lost, as its recorder counted them (#2094, ADR-0506). No
thresholds: any nonzero loss is a fail, since one missing period is a phase discontinuity that
corrupts the whole deconvolution regardless of what fraction of frames it is (#1765).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

__all__ = [
    "FrameLedger",
    "LOST_AT_CAPTURE_OVERRUN",
    "REPORT_KEY_CAPTURE_GAPS",
    "REPORT_KEY_CAPTURE_GAP_FRAMES",
    "reconcile_capture_frames",
]

#: The keys read from a capture's ``capture_integrity`` report.
REPORT_KEY_CAPTURE_GAPS = "capture_gaps"
REPORT_KEY_CAPTURE_GAP_FRAMES = "capture_gap_frames"

LOST_AT_CAPTURE_OVERRUN = "capture_overrun"


def _count(value: Any) -> int | None:
    """``None`` if untrustworthy (``bool`` included — it subclasses ``int``)."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


@dataclass(frozen=True)
class FrameLedger:
    """``None`` means "not reported", never zero, matching
    :class:`~.program_analysis.model.CaptureIntegrity`'s convention."""

    #: Taken BEFORE ``cap_capture_length`` truncates.
    received_frames: int
    capture_gaps: int | None = None
    capture_gap_frames: int | None = None

    @property
    def capture_gap_evaluated(self) -> bool:
        return self.capture_gap_frames is not None

    @property
    def lost_at(self) -> tuple[str, ...]:
        """Where this capture is short; empty when clean."""
        return (LOST_AT_CAPTURE_OVERRUN,) if self.capture_gap_frames else ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "received_frames": self.received_frames,
            "capture_gaps": self.capture_gaps,
            "capture_gap_frames": self.capture_gap_frames,
            "lost_at": list(self.lost_at),
        }


def reconcile_capture_frames(
    report: Mapping[str, Any] | None,
    *,
    received_frames: int,
) -> FrameLedger:
    """Pure and total: an unreadable ``report`` degrades to "nothing reported" rather than a
    fabricated loss."""
    if not isinstance(report, Mapping):
        report = {}
    return FrameLedger(
        received_frames=max(0, int(received_frames)),
        capture_gaps=_count(report.get(REPORT_KEY_CAPTURE_GAPS)),
        capture_gap_frames=_count(report.get(REPORT_KEY_CAPTURE_GAP_FRAMES)),
    )
