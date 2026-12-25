# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from jasper.audio_measurement.evidence_reasons import unavailable

from ..journey import PHASE_LATERAL
from ..record_index import Measurement, whole_degrees

#: Where a round banks one JSON record per accepted take, inside the round
#: directory :func:`round_artifact_dir` returns:
#: :meth:`~.record_store.BankedRecordStore.bank` publishes
#: ``crossover_v2/{capture}/positions/{take_id}.json`` under
#: ``{EVIDENCE_ROOT}/artifacts/``.
POSITIONS_SUBDIR = "positions"

#: What a lateral take contributes: the identity, the pose, the verifier and
#: the candidate. ``candidate_id`` tells apart the takes a cycled pose measures
#: at ONE bearing.
_TAKE_FIELDS = ("index", "attempt", "take_id", "position_deg", "role",
                "wav_sha256", "vertical_deg", "candidate_id")


def _ordinal(value: Any) -> int:
    """A sort key from an identity field, or ``0`` when it is not a number."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _distinct_degrees(takes: list[Any], field: str) -> list[int]:
    """The sorted whole degrees ``field`` carries across ``takes``."""
    degrees = (whole_degrees(take.get(field)) for take in takes)
    return sorted({value for value in degrees if value is not None})


def _lateral_poses_block(takes_read: Iterable[tuple[Measurement, Mapping[str, Any]]]) -> dict[str, Any]:
    """The signed bearings a lateral walk banked, one row per accepted take.

    The rule is phase, not bearing presence: a banked cloud position also
    stamps ``position_deg``, but is a summed sweep judged by gating and ripple.

    ``position_deg`` is the SIGNED whole-degree bearing, negative LEFT of the
    design axis: a commanded pose recorded verbatim, so this block publishes no
    uncertainty. Survivors and superseded takes are both listed, since the
    speaker keeps both on disk deliberately.
    """
    takes = [{field: document.get(field) for field in _TAKE_FIELDS}
             for row, document in takes_read if row.phase == PHASE_LATERAL]
    if not takes:
        return {
            **unavailable("source_absent", (
                f"this round banked no {PHASE_LATERAL} take records under "
                f"{POSITIONS_SUBDIR}/ — its walk was refused at take time, its "
                "poses were never accepted, or the round ran no lateral walk "
                "at all"
            )),
            "n_takes": 0,
        }
    # Coerced rather than cast: a hand-edited sidecar with a non-numeric index
    # sorts first instead of raising.
    takes.sort(key=lambda take: (_ordinal(take["index"]), _ordinal(take["attempt"])))
    return {
        "status": "available",
        "n_takes": len(takes),
        "takes": takes,
        # ``bool`` subclasses ``int``, so a ``true`` in either field would
        # otherwise publish 1 as a degree.
        "angles_deg": _distinct_degrees(takes, "position_deg"),
        "elevations_deg": _distinct_degrees(takes, "vertical_deg"),
        "source": f"{POSITIONS_SUBDIR}/<take_id>.json",
        "note": (
            "position_deg is signed whole degrees, negative LEFT of the design "
            "axis. Membership is every ACCEPTED take, a superseded attempt "
            "included — which is a different set from the conductor's live "
            "lateral_poses, where a retake replaces the attempt it supersedes "
            "and only the latest per index survives"
        ),
    }
