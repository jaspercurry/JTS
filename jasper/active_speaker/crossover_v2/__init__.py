# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Crossover-v2 domain modules.

Nothing here imports ``jasper.web`` or :mod:`jasper.active_speaker.crossover_v2_flow`:
the flow imports these modules (pinned in ``test_crossover_v2_journey.py``). Only
:mod:`.contracts` is re-exported: several of the rest pull ``numpy`` and the
measurement stack at import, so importers reach them by module path.
"""

from __future__ import annotations

from .contracts import (
    CandidateAcousticContext,
    CrossoverV2ContractError,
)

__all__ = [
    "CandidateAcousticContext",
    "CrossoverV2ContractError",
]
