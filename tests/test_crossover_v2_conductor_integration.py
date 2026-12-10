# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Conductor W5a: the integration reorder, driver linearization, and spec-grading the prediction."""

from __future__ import annotations

from jasper.active_speaker.crossover_v2.refusal_copy import (
    REASON_REGISTRY,
)


def test_the_accountability_reasons_are_gone_from_the_registry():
    """No refusal, no registry row — the nanny burn-down's own bookkeeping."""
    assert "driver_levels_disagree" not in REASON_REGISTRY
    assert "correction_not_an_improvement" not in REASON_REGISTRY
    assert "prescribed_correction_not_an_improvement" not in REASON_REGISTRY


# SF2 / SF3 (adversarial review, 2026-07-24 — #1668 PR-C review)
#
# SF2: an eligible speaker whose fit engine raises must degrade EXACTLY to
# the ineligible path (raw trim, empty linearization) -- never fail the
# whole MEASURE accept. SF3: crossover_v2_measure_diag's new
# `linearization=` field names which of the five outcomes this attempt's
# candidate build took, for corpus-review greppability.
