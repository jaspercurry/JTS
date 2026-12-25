# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""What KIND of feature is that: the verdict FORMAT and its typed reader.
:mod:`.feature_classifier` computes the verdicts.

Verdict strings must match banked records byte for byte. ``defect-*`` is
necessary, NOT sufficient: it says EQ is not barred, never that EQ will help.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from jasper.platform.json_fields import finite_float

__all__ = [
    "CLASSIFICATIONS",
    "DEFECT_BOOSTABLE",
    "DEFECT_CUTTABLE",
    "EGD_AMBIGUOUS",
    "EGD_MIN_PHASE",
    "EGD_NON_MIN_PHASE",
    "GATE_MOVED",
    "GATE_STABLE",
    "INTERFERENCE_BARRED",
    "LAB_ROW_FIELDS",
    "LAB_ROW_NOT_AN_UNCERTAINTY",
    "LAB_ROW_UNCERTAINTY",
    "ROOM",
    "UNCERTAINTY_KINDS",
    "UNCERTAINTY_RANDOM",
    "UNCERTAINTY_SYSTEMATIC",
    "UNCERTAINTY_UNSEPARATED",
    "UNRESOLVED",
    "FeatureVerdict",
    "read_feature_verdicts",
]


#: The excess-group-delay test's answer. A feature whose excess group delay
#: is a large fraction of the matched non-minimum-phase scale is a
#: cancellation, and a filter aimed at one lowers the direct sound and the
#: delayed copy together. A row carries both ``egd_verdict`` (what the
#: instrument ASSERTS) and ``egd_verdict_raw`` (before the known-answer
#: controls gate it).
EGD_MIN_PHASE = "MIN-PHASE"
EGD_NON_MIN_PHASE = "NON-MIN-PHASE"
EGD_AMBIGUOUS = "ambiguous"

#: The gate-invariance test's answer, against a matched-Q minimum-phase null
#: model so ordinary gate-driven shrinkage is subtracted rather than misread.
#: ``MOVED`` means the feature is a property of the window. A row whose
#: ladder did not run reports :data:`UNRESOLVED`: ``STABLE`` is a finding.
GATE_STABLE = "STABLE"
GATE_MOVED = "MOVED"

#: The composed verdict. A NON-MIN-PHASE reading bars the feature whatever the
#: gate said, and a MOVED gate makes it the room's whatever the phase said.
INTERFERENCE_BARRED = "interference-barred"
ROOM = "room"
DEFECT_CUTTABLE = "defect-cuttable (min-phase peak)"
DEFECT_BOOSTABLE = "defect-boostable (min-phase dip)"
UNRESOLVED = "ambiguous"

CLASSIFICATIONS = frozenset({
    INTERFERENCE_BARRED,
    ROOM,
    DEFECT_CUTTABLE,
    DEFECT_BOOSTABLE,
    UNRESOLVED,
})


#: Every column a classification row carries, in the order the instrument
#: writes them. It is also a READER'S allowlist: the evidence packet copies a
#: banked row through it and publishes the names of anything it held back.
LAB_ROW_FIELDS: tuple[str, ...] = (
    "hz",
    "classification",
    "egd_verdict",
    "egd_verdict_raw",
    "gate_verdict",
    "confidence",
    "measured_q",
    "depth_db",
    "pooled_db",
    "is_dip",
    "excursion_us",
    "excursion_sd_us",
    "nbhd_sd_us",
    "p2p_us",
    "nmp_scale_us",
    "frac_of_nmp",
    "z_local",
    "lead_sensitivity_us",
    "clean",
    "resolved_gates",
    "excess_loss_vs_null",
    "gate_slack",
    "gate_notes",
    "controls_ok",
    "timing_corroborated",
    "gate_rungs",
    "gate_sensitivity",
    "pose_persistence",
    "decay",
    "fdw_rungs",
    "cycles_in_primary_gate",
)

#: The two kinds an uncertainty can be. RANDOM is repeat scatter and averages
#: down; SYSTEMATIC is a choice or bias the repeats all share, so measuring
#: again does not move it. The two are never added.
UNCERTAINTY_RANDOM = "random"
UNCERTAINTY_SYSTEMATIC = "systematic"

UNCERTAINTY_KINDS = frozenset({UNCERTAINTY_RANDOM, UNCERTAINTY_SYSTEMATIC})

#: The label for a spread that contains both kinds and the evidence cannot
#: separate. Deliberately not a member of :data:`UNCERTAINTY_KINDS`: a figure
#: carrying it is published under ``uncertainty.unseparated``.
UNCERTAINTY_UNSEPARATED = "unseparated"

#: Which :data:`LAB_ROW_FIELDS` columns ARE uncertainties, and of what. All
#: three are microsecond figures qualifying the same row's ``excursion_us``.
LAB_ROW_UNCERTAINTY: dict[str, dict[str, str]] = {
    "excursion_sd_us": {
        "kind": UNCERTAINTY_RANDOM,
        "of": (
            "capture-to-capture scatter of this row's excursion_us: the sample "
            "standard deviation over the round's captures, published as 0.0 at "
            "one capture, where it is undefined. It CONVERGES as captures are "
            "added rather than shrinking — going from one capture to two "
            "typically moves it up off 0.0. What falls with more captures is "
            "the standard error of the pooled mean, sd/sqrt(n), and this block "
            "does not publish n"
        ),
    },
    "nbhd_sd_us": {
        "kind": UNCERTAINTY_RANDOM,
        "of": (
            "the excess-group-delay trace's own scatter across the feature's "
            "+/-1/3-octave neighbourhood with the feature band excluded, "
            "averaged over the round's captures. It is the local noise floor "
            "this row's z_local divides by, and being a mean of per-capture "
            "scatters it likewise converges rather than shrinking"
        ),
    },
    "lead_sensitivity_us": {
        "kind": UNCERTAINTY_SYSTEMATIC,
        "of": (
            "how far excursion_us moves when the phase window's 1 ms pre-peak "
            "lead is taken away — the same captures read through one different "
            "analysis choice. Repetition does not reduce it, which is the whole "
            "difference between this row's kind and the two above"
        ),
    },
}

#: Columns shaped like an uncertainty that are NOT one: ``gate_slack`` is the
#: dB bar a reading is TESTED against, not that reading's error bar.
LAB_ROW_NOT_AN_UNCERTAINTY: dict[str, str] = {
    "p2p_us": (
        "peak-to-peak of the excess-group-delay trace across the whole "
        "+/-1/3-octave neighbourhood — the BROAD detector run beside the local "
        "one, because a gentle all-pass lifts a neighbourhood together and the "
        "local metric reads that as flat. It is a signal, not a spread about a "
        "reading"
    ),
    "gate_slack": (
        "the DECISION threshold, in dB, that excess_loss_vs_null is tested "
        "against: how far the null-model-corrected depth may move across the "
        "window ladder before the feature is called the room's. It bounds a "
        "verdict rather than quantifying one — a fixed instrument choice, not "
        "a spread about any reading"
    ),
}


@dataclass(frozen=True)
class FeatureVerdict:
    """One classified feature: a deliberate SUBSET of the lab row
    (:data:`LAB_ROW_FIELDS` is all of it)."""

    freq_hz: float
    #: One of :data:`CLASSIFICATIONS`, or any other string the artifact carried,
    #: kept so a reader can quote it.
    classification: str
    egd_verdict: str
    gate_verdict: str
    #: ``"high"`` / ``"medium"`` / ``"low"``, the shared
    #: :data:`~jasper.audio_measurement.quality_model.TrustLevel` words. Any
    #: other string is kept verbatim.
    confidence: str
    #: The feature's own measured Q, when the artifact carried one: what a cut's
    #: width should match. A filter narrower than its target is a cheaper
    #: mistake than one wider than it.
    measured_q: float | None
    #: How far the feature departs from its neighbours, dB, unsigned, when the
    #: artifact carried one.
    depth_db: float | None

    def to_dict(self) -> dict[str, Any]:
        """The verdict in the banked row's own keys, so
        :func:`read_feature_verdicts` reads it back."""
        return {
            "hz": self.freq_hz,
            "classification": self.classification,
            "egd_verdict": self.egd_verdict,
            "gate_verdict": self.gate_verdict,
            "confidence": self.confidence,
            "measured_q": self.measured_q,
            "depth_db": self.depth_db,
        }


def read_feature_verdicts(raw: Any) -> tuple[FeatureVerdict, ...]:
    """Type a banked classification artifact's rows. Never raises.

    ``raw`` is the artifact's ``rows`` list or the whole artifact mapping. A row
    without a readable frequency or classification is DROPPED, never kept as
    ``ambiguous``: an unreadable record is not a feature the classifier could
    not resolve.
    """
    rows: Any = raw
    if isinstance(raw, Mapping):
        rows = raw.get("rows")
    if not isinstance(rows, Sequence) or isinstance(rows, (str, bytes)):
        return ()
    out: list[FeatureVerdict] = []
    for entry in rows:
        if not isinstance(entry, Mapping):
            continue
        freq = finite_float(entry.get("hz"))
        if freq is None or freq <= 0.0:
            continue
        classification = entry.get("classification")
        if not isinstance(classification, str) or not classification.strip():
            continue
        out.append(
            FeatureVerdict(
                freq_hz=freq,
                classification=classification.strip(),
                egd_verdict=_text(entry.get("egd_verdict")),
                gate_verdict=_text(entry.get("gate_verdict")),
                confidence=_text(entry.get("confidence")),
                measured_q=finite_float(entry.get("measured_q")),
                depth_db=finite_float(entry.get("depth_db")),
            )
        )
    return tuple(out)


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""
