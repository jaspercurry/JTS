# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from jasper.audio_measurement.evidence_reasons import unavailable
from jasper.platform.json_fields import as_mapping

from ..prescription_contract import CONTRACT_COMMAND, snr_shape
from ..record_index import Measurement
from .offline_reads import exact_json_value
from .positions import POSITIONS_SUBDIR

#: The substring that identifies a signal-to-noise field in a banked take's
#: flat ``diagnostic`` block. A substring, not a name list: the producer
#: (:func:`~jasper.audio_measurement.program_analysis.analysis_diagnostic_summary`)
#: composes most names onto a ROLE the packet cannot know.
_DIAGNOSTIC_SNR_MARKER = "snr"


def _capture_snr_block(takes: Sequence[tuple[Measurement, Mapping[str, Any]]]) -> dict[str, Any]:
    """Per-capture signal-to-noise, off the round's own banked takes.

    Publishes the SNR columns out of the analysis's flat ``diagnostic`` block,
    one row per take that carried one. Read from the BUNDLE, so a take under
    its own artifacts root is this bundle's by construction. Each capture is
    named by ``take_id`` and ``wav_sha256`` (the ``lateral_poses`` identities)
    so a reader can join them.
    """
    captures: list[dict[str, Any]] = []
    non_finite: set[str] = set()
    undeclared: set[str] = set()
    declared_as: dict[str, str] = {}
    for _row, take in takes:
        diagnostic = as_mapping(take.get("diagnostic"))
        if not diagnostic:
            continue
        snr = {}
        for column, value in sorted(diagnostic.items()):
            if _DIAGNOSTIC_SNR_MARKER not in column and column != "pilot_ambient":
                continue
            shape = snr_shape(column)
            if shape is None:
                undeclared.add(column)
            else:
                declared_as[column] = shape
            snr[column] = exact_json_value(value, column, non_finite)
        captures.append({
            "take_id": take.get("take_id"),
            "wav_sha256": take.get("wav_sha256"),
            "stimulus_wav_sha256": take.get("stimulus_wav_sha256"),
            "phase": take.get("phase"),
            "snr": snr,
        })
    return {
        **({"status": "available"} if captures else unavailable("field_null", (
            f"this round banked {len(takes)} take(s) and none of them carries a "
            "diagnostic block — the round was banked before a take carried "
            "its own analysis, or every analysis it ran produced none"
        ))),
        "n_captures": len(captures),
        "n_takes_seen": len(takes),
        "captures": captures,
        "non_finite_fields": sorted(non_finite),
        "undeclared_fields": sorted(undeclared),
        "declared_as": dict(sorted(declared_as.items())),
        "source": f"{POSITIONS_SUBDIR}/<take_id>.json, the diagnostic block",
        "uncertainty": CONTRACT_COMMAND,
        "note": (
            "one row per banked take that carried an analysis, named by the "
            "same take_id and wav_sha256 the lateral_poses takes carry so a "
            "reader can join them. n_takes_seen is every take this "
            "round banked; the difference is takes whose record carries no "
            "diagnostic block at all"
        ),
    }
