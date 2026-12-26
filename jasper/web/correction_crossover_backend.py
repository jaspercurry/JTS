# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Correction-side active-crossover status payload."""

from __future__ import annotations

import logging
from typing import Any

from jasper.active_speaker.tune.applied_identity import applied_identity
from jasper.active_speaker.tune.applied import (
    applied_previous, load_applied_baseline_profile_state, load_baseline_profile_state,
)
from jasper.active_speaker.crossover.applied_verdict import crossover_snapshot_state
from jasper.active_speaker.tune.apply.status import conductor_status
from jasper.active_speaker.takes.round_inputs import latest_banked_rounds
from jasper.active_speaker.crossover.timing_status import timing_status_lines
from jasper.output.topology import topology_config_fingerprint
from jasper.output.topology_store import load_output_topology

logger = logging.getLogger(__name__)


def status_payload() -> dict[str, Any]:
    """Return active-crossover targets and saved measurement evidence."""
    applied = load_applied_baseline_profile_state()
    identity = applied_identity(applied)
    payload = conductor_status()
    if payload["active"]:
        from jasper.active_speaker.declaration.draft import load_design_draft

        topology = load_output_topology()
        payload["setup"]["applied_crossover"] = crossover_snapshot_state(
            applied, expected_topology_id=topology.topology_id,
            expected_topology_fingerprint=topology_config_fingerprint(topology),
        )
        try:
            safety_draft = load_design_draft(topology=topology)
            payload["driver_safety_profile"] = safety_draft.get(
                "driver_safety_profile"
            )
        except (OSError, RuntimeError, TypeError, ValueError):
            payload["driver_safety_profile"] = None
    payload["applied_profile"] = applied
    payload["previous_tune"] = applied_previous(load_baseline_profile_state())
    recent = latest_banked_rounds(identity, programs=("speaker",)) if identity is not None else {}
    payload["timing"] = timing_status_lines(applied, recent.get("speaker"))
    # An unreadable v2 state must never take down the whole status surface.
    try:
        from .correction_crossover_v2_status import crossover_v2_status_block

        v2_block = crossover_v2_status_block()
    except (OSError, RuntimeError, TypeError, ValueError):
        logger.warning("crossover v2 status block unavailable", exc_info=True)
        v2_block = None
    if v2_block is not None:
        payload["crossover_v2"] = v2_block
    logger.debug("crossover status active=%s drivers=%d", payload["active"], len(payload["targets"]["drivers"]))
    return payload
