# SPDX-FileCopyrightText: 2026 Jasper Curry
# SPDX-License-Identifier: Apache-2.0

"""Analysis-side evidence codes, the one exception an evidence reader refuses with,
and the one shape of a gap inside a document.

Each code's household sentence and next action live in
``refusal_copy.REASON_REGISTRY`` (ADR-0300).
"""

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

#: A readable document whose field holds the wrong type, which ``field_null`` would misname.
FIELD_MALFORMED = "field_malformed"
#: A file handed to the builder that could not be read or parsed.
SOURCE_UNREADABLE = "source_unreadable"
CAPTURE_UNREADABLE_SIDECAR = "unreadable_sidecar"
EVIDENCE_NOT_BANKED = "evidence_not_banked"
NO_ADMISSIBLE_CAPTURES = "no_admissible_captures"
NO_FEATURES_DETECTED = "classification_no_features_detected"
NO_KEPT_TAKES = "classification_no_kept_takes"
REASON_COVERAGE_SHORT = "coverage_short"
REASON_FIT_BAND_UNAVAILABLE = "fit_band_unavailable"
REASON_FIT_NOT_FINITE = "fit_not_finite"
REASON_FIT_TOO_FEW_SWEEPS = "fit_too_few_sweeps"
REASON_GAP_NOT_CONFIDENT = "gap_not_confident"
REASON_GRAPH_MISMATCH = "graph_mismatch"
REASON_HARMONIC_WINDOW_OUT_OF_RANGE = "harmonic_window_out_of_range"
REASON_MARK_FIT_BAND_UNAVAILABLE = "mark_fit_band_unavailable"
REASON_MARK_RESPONSE_UNAVAILABLE = "mark_response_unavailable"
REASON_NON_BEARING = "non_bearing_pose"
REASON_NO_COMPARISON = "no_candidate_comparison"
REASON_NO_EARLIER_REFERENCE = "no_earlier_reference"
REASON_NO_IMPULSE = "no_impulse"
REASON_NO_MARK_PAIRS = "no_mark_pairs"
REASON_NO_REFERENCE_TAKE = "no_reference_take"
REASON_NO_REPEATS = "too_few_repeats"
REASON_NO_ROW = "no_row"
REASON_NO_SHARED_MARK_TAKES = "no_shared_mark_takes"
REASON_POLARITY_SNR_SHORT = "polarity_snr_short"
REASON_REFERENCE_NOT_IN_SET = "reference_take_not_in_set"
REASON_REFUSED = "round_views_refused"
REASON_SEGMENT_MISSING = "pair_segment_missing"
REASON_SNR_SHORT = "snr_short"
REASON_SWEEP_GRIDS_DISAGREE = "sweep_grids_disagree"
REASON_TOO_FEW_POSITIONS = "too_few_positions"
REASON_UNREADABLE = "evidence_unreadable"
REASON_UNWRITABLE = "output_unwritable"
REFUSE_NO_BRANCH_DIAGNOSTIC = "rear_pair_branch_diagnostic_missing"
REFUSE_NO_INCUMBENT = "rear_incumbent_set_unavailable"
REFUSE_NO_NEAR_FIELD_TAKES = "nearfield_no_kept_takes"
REFUSE_NO_REAR_TAKES = "rear_no_summed_takes"
ROOM_NOT_BANKED = "room_not_banked"
ROUND_SHAPE_INADMISSIBLE = "classification_round_shape_inadmissible"
SET_REQUIRED = "set_required"
TAKE_CURVES_NOT_BANKED = "take_curves_not_banked"


class EvidenceUnavailable(Exception):
    """The evidence cannot answer: ``reason`` is a code, ``detail`` the facts behind it."""

    def __init__(self, reason: str, detail: Mapping[str, Any]) -> None:
        super().__init__(f"{reason}: {json.dumps(detail, sort_keys=True, default=str)}")
        self.reason = reason
        self.detail = dict(detail)


def evidence_code(exc: Exception) -> str:
    return str(getattr(exc, "code", REASON_UNREADABLE))


def unavailable(reason: str, detail: Any = None) -> dict[str, Any]:
    """A gap inside a document; a present value reads ``{"status": "available"}`` (#5928)."""
    return {"status": "unavailable", "reason": reason, **({} if detail is None else {"detail": detail})}


def is_available(document: Mapping[str, Any]) -> bool:
    return document.get("status", "available") == "available"


def read_json(path: Path) -> tuple[Any, str, str]:
    """One artifact, or the code for why it is absent or unreadable and the sentence behind it."""
    if not path.exists():
        return None, "source_absent", ""
    try:
        return json.loads(path.read_text()), "", ""
    except (OSError, UnicodeDecodeError) as exc:
        return None, SOURCE_UNREADABLE, f"unreadable: {type(exc).__name__}"
    except json.JSONDecodeError as exc:
        return None, SOURCE_UNREADABLE, f"not valid JSON: {exc.msg}"


def absence(source_reason: str, present: bool, field: str, detail: str = "") -> dict[str, Any]:
    """Which absence this is, said as a code, with ``detail`` the sentence behind it."""
    if source_reason or not present:
        return {**unavailable(source_reason or "field_null", detail or None), "field": field}
    return {}
