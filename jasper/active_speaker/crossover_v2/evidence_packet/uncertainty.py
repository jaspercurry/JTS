# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

from jasper.audio_measurement.evidence_reasons import unavailable
from jasper.platform.json_fields import as_mapping

from ..contracts import POSITION_EVIDENCE_KIND
from ..prescription_contract import CONTRACT_COMMAND, snr_shape
from ..record_index import Measurement
from .offline_reads import exact_json_value, read_json
from .positions import POSITIONS_SUBDIR, banked_takes

#: What :func:`_capture_snr_block` reads off one banked take: the two
#: identities the packet's other take rows carry, the digest of the stimulus
#: that was PLAYED (not ``wav_sha256``, the captured audio's), the phase that
#: says which capture it was, and the analysis block holding the SNR columns.
_TAKE_DIAGNOSTIC_FIELDS = (
    "take_id", "wav_sha256", "stimulus_wav_sha256", "phase", "diagnostic",
)

#: The substring that identifies a signal-to-noise field in a banked take's
#: flat ``diagnostic`` block. A substring, not a name list: the producer
#: (:func:`~jasper.audio_measurement.program_analysis.analysis_diagnostic_summary`)
#: composes most names onto a ROLE the packet cannot know.
_DIAGNOSTIC_SNR_MARKER = "snr"


def _read_take_diagnostic(path: Path) -> dict[str, Any] | None:
    """One banked take narrowed to its identity and its analysis, or ``None``.

    Takes every phase: an SNR is an SNR whichever capture produced it.
    """
    raw = read_json(path)[0]
    if not isinstance(raw, dict):
        return None
    if raw.get("kind") != POSITION_EVIDENCE_KIND:
        return None
    return {field: raw.get(field) for field in _TAKE_DIAGNOSTIC_FIELDS}


def _capture_snr_block(
    session_dir: Path, rows: Sequence[Measurement],
) -> dict[str, Any]:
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
    seen = 0
    for take in banked_takes(session_dir, rows, None, _read_take_diagnostic):
        seen += 1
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
            f"this round banked {seen} take(s) and none of them carries a "
            "diagnostic block — the round was banked before a take carried "
            "its own analysis, or every analysis it ran produced none"
        ))),
        "n_captures": len(captures),
        "n_takes_seen": seen,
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
