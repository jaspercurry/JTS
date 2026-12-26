# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The declared route claim and its post-DSP transport coherence, read by the
audio-health sampler on its slow (60 s) cadence.

The contradictions come from ``transport_coherence_errors``, the detector
jasper-doctor reads, so the dashboard and doctor share one definition.
"""
from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from ._health_fields import MONITOR_ERRORS
from jasper.platform import paths
from jasper.active_speaker.graph.output_route import (
    ActiveLaneCapabilityGap,
    active_lane_capability_gap,
)
from jasper.output.topology import OutputTopologyError
from jasper.output.topology_store import load_output_topology_strict, load_output_topology

logger = logging.getLogger(__name__)


def _empty_transport() -> dict[str, Any]:
    """A fresh "no contradictions" transport state. Built per call:
    ``dict(constant)`` is shallow, so callers would share one
    ``coherence_errors`` list and a single append would report the box as
    parked for the lifetime of the process.
    """
    return {"coherence_errors": [], "capability_gap": None}


def _transport_state(
    *,
    outputd_env: Mapping[str, str],
    camilla_devices: Mapping[str, Any] | None,
    topology: Any,
) -> dict[str, Any]:
    """The post-DSP transport contradictions, with the capability gap that says
    why they cannot self-heal when the saved layout needs hardware the DAC does
    not have.
    """
    from jasper.route.transport_coherence import transport_coherence_errors  # lazy: import cost, keeps route assembly off control startup

    errors = transport_coherence_errors(
        outputd_env=dict(outputd_env),
        camilla_devices=camilla_devices,
        allow_grouping_capture=True,
    )
    gap = active_lane_capability_gap(topology)
    return {
        "coherence_errors": list(errors),
        # An unrecognized DAC profile is not proof of a gap.
        "capability_gap": gap.to_dict() if isinstance(gap, ActiveLaneCapabilityGap) else None,
    }


def _parked_graph_transport() -> dict[str, Any]:
    """Transport state for the intentional PARKED graph, through the same
    ``coherence_errors`` channel the transport detector uses, so
    :func:`~jasper.control.audio_signal_path.parked_signal` stays the one writer
    of the parked wording.
    """
    from jasper.active_speaker.tune.apply.select import parked_muted_exits  # lazy: import cost, the graph verifier loads only for a parked graph

    try:
        topology = load_output_topology_strict()
    except OutputTopologyError:
        # Not an empty draft: that would tell a household to choose a new layout
        # while hiding a fault doctor fails on.
        return {
            "coherence_errors": [
                "Saved speaker layout is unavailable or invalid; run jasper-doctor"
            ],
            "capability_gap": None,
        }
    gap = active_lane_capability_gap(topology)
    return {
        "coherence_errors": [
            "CamillaDSP is holding the parked graph, so every output is muted "
            f"({parked_muted_exits(topology)})"
        ],
        "capability_gap": gap.to_dict() if isinstance(gap, ActiveLaneCapabilityGap) else None,
    }


def _read_transport_state(plan: Any) -> dict[str, Any]:
    """The transport evidence for ``plan``: the loaded CamillaDSP graph, from
    either statefile, against outputd's env.

    Silent when the loaded graph does not target a registered output endpoint:
    that is "coherence unknown", not a contradiction.

    ``plan.route_policy_errors`` is deliberately not read instead: it mixes
    these contradictions with USB low-latency route-policy errors, and a policy
    error is not a reason to tell a household its speaker is parked.
    """
    from jasper.route.observe import output_endpoint_evidence_from_statefiles  # lazy: import cost, keeps route assembly off control startup

    evidence = output_endpoint_evidence_from_statefiles(
        paths.camilla_statefile(), paths.crossover_statefile()
    )
    if evidence.parked:
        # The PARKED graph (#2135) writes to a File sink on purpose, so it names
        # no outputd lane. It must not read as ready because the detector has
        # nothing to compare.
        return _parked_graph_transport()
    if evidence.devices is None or not evidence.endpoint_recognized:
        return _empty_transport()
    # The plan's own merged outputd env (both EnvironmentFile= layers).
    outputd_env = dict(plan.outputd_env)
    return _transport_state(
        outputd_env=outputd_env,
        camilla_devices=evidence.devices,
        topology=load_output_topology(),
    )


def read_route_claim() -> dict[str, Any]:
    """The declared route and its transport coherence, from files alone."""
    try:
        from jasper.route.plan import build_audio_runtime_plan_from_system  # lazy: import cost, keeps route assembly off control startup

        plan = build_audio_runtime_plan_from_system()
        profile = plan.route_profile
        # Own try: a failed transport read must not take the route claim and
        # its latency card with it.
        try:
            transport = _read_transport_state(plan)
        except MONITOR_ERRORS:
            logger.debug("audio transport coherence read failed", exc_info=True)
            transport = _empty_transport()
        return {
            "status": "available",
            "route_id": profile.route_id,
            "source_id": profile.source_id,
            "fixed_sample_rate": profile.fixed_sample_rate,
            "low_latency_claim": profile.low_latency_claim,
            "route_config_hash": plan.route_config_hash,
            "transport": transport,
        }
    except MONITOR_ERRORS:
        logger.debug("audio route claim read failed", exc_info=True)
        return {
            "status": "unavailable",
            "route_id": None,
            "source_id": None,
            "fixed_sample_rate": None,
            "low_latency_claim": False,
            "route_config_hash": None,
            "transport": _empty_transport(),
        }
