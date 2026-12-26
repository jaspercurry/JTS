# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The phases classification reads, and the lateral pose curves it pools."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import numpy as np

from jasper.active_speaker.plan.phases import PHASE_LATERAL, PHASE_MEASURE, PHASE_VERIFY
from jasper.active_speaker.plan.programs import PURPOSE_SPEAKER
from jasper.active_speaker.takes.curves import parse_curve_magnitude, take_curves
from jasper.active_speaker.takes.manifest import kept_measurements
from jasper.active_speaker.takes.pose_curve import WINDOW_GATED

ADMISSIBLE_PHASES = frozenset({PHASE_VERIFY, PHASE_LATERAL})


@dataclass(frozen=True)
class RoundPoseCurve:
    """One banked speaker take's one driver-role curve at its pose, magnitude only.
    ``band_hz`` is the role's own driven sweep band."""

    pose_id: str
    position_deg: int | None
    role: str
    freqs_hz: np.ndarray
    magnitude_db: np.ndarray
    band_hz: tuple[float, float]
    #: Signed whole-degree elevation above mark height; with ``position_deg`` it is
    #: the pose key, so a pooling read can tell a raised seat from its bearing.
    vertical_deg: int = 0


def load_round_pose_curves(bundle_dir: Path) -> tuple[RoundPoseCurve, ...]:
    """Every gated pose curve of a MEASURE or lateral speaker take this bundle's
    round kept, magnitude only: one entry per (kept take, role).

    ``bundle_dir`` is the commissioning bundle, not the round's own artifact
    directory. The run manifest keeps one take per stop, so a pooling read never
    averages a retake with the noise it replaced. Empty when the round kept no such
    take.
    """

    out: list[RoundPoseCurve] = []
    for row, record in kept_measurements(bundle_dir, phases=(PHASE_MEASURE, PHASE_LATERAL), purposes=(PURPOSE_SPEAKER,)):
        pose_id = Path(row.path).stem
        for curve in take_curves(record, WINDOW_GATED) or ():
            role = curve.get("role")
            if not isinstance(role, str):
                continue
            parsed = parse_curve_magnitude(curve)
            if parsed is None:
                continue
            freqs_arr, mag_arr, band_tuple = parsed
            out.append(
                RoundPoseCurve(
                    pose_id=pose_id,
                    position_deg=row.position_deg,
                    vertical_deg=row.vertical_deg,
                    role=role,
                    freqs_hz=freqs_arr,
                    magnitude_db=mag_arr,
                    band_hz=band_tuple,
                )
            )
    return tuple(out)
