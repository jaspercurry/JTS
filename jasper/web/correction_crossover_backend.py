# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Correction-side active-crossover status payload."""

from __future__ import annotations

import logging
from typing import Any

from jasper.active_speaker.applied_identity import applied_identity
from jasper.active_speaker.baseline_profile import (
    applied_previous, load_applied_baseline_profile_state, load_baseline_profile_state,
)
from jasper.active_speaker.crossover_contract import crossover_snapshot_state
from jasper.active_speaker.setup_status import conductor_status
from jasper.active_speaker.crossover_v2.round_inputs import latest_banked_rounds
from jasper.active_speaker.timing_status import timing_status_lines
from jasper.output.topology import topology_config_fingerprint
from jasper.output.topology_store import load_output_topology

from . import correction_capture

logger = logging.getLogger(__name__)

#: The timing block of the live run's first answer, keyed by (run, applied
#: record); see :func:`status_payload`.
_run_snapshot: dict[str, Any] | None = None


def status_payload() -> dict[str, Any]:
    """Return active-crossover targets and saved measurement evidence.

    While a capture holds the microphone, its reader thread shares this
    process (#5632). So the slow block, the banked-round timing, comes from
    the run's first answer, and ``snapshot_at`` says when that was read. The
    run's own packet shows in the first answer after the run ends. An apply
    changes the applied record, which ends the reuse.
    """
    global _run_snapshot
    applied = load_applied_baseline_profile_state()
    identity = applied_identity(applied)
    run = correction_capture.live_run_id()
    held = _run_snapshot
    snapshot = held if held is not None and held["key"] == (run, identity) else None
    payload = conductor_status()
    if payload["active"]:
        from jasper.active_speaker.design_draft import load_design_draft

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
    if snapshot is None:
        recent = latest_banked_rounds(identity, programs=("speaker",)) if identity is not None else {}
        payload["timing"] = timing_status_lines(applied, recent.get("speaker"))
    else:
        payload["timing"] = snapshot["timing"]
    # v2 session state. Fail-soft: an unreadable v2 state must
    # never take down the whole status surface.
    try:
        from .correction_crossover_v2_status import crossover_v2_status_block

        v2_block = crossover_v2_status_block()
    except (OSError, RuntimeError, TypeError, ValueError):
        logger.warning("crossover v2 status block unavailable", exc_info=True)
        v2_block = None
    if v2_block is not None:
        payload["crossover_v2"] = v2_block
    payload["snapshot_at"] = snapshot["at"] if snapshot else None
    if snapshot is None:
        _run_snapshot = None if run is None else {
            "key": (run, identity), "at": payload["generated_at"], "timing": payload["timing"],
        }
    logger.debug("crossover status active=%s drivers=%d", payload["active"], len(payload["targets"]["drivers"]))
    return payload
