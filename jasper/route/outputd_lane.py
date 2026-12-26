# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Admission proof for outputd's active content lane."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from jasper.platform import paths
from jasper.active_speaker.graph.proof.loaded_graph import parse_camilla_statefile_config_path
from jasper.active_speaker.graph.proof.verdict import (
    GRAPH_APPROVED_ACTIVE_RUNTIME,
    GRAPH_DRIVER_DOMAIN_BASELINE,
    GRAPH_PROGRAM_BAKE_PIPE,
    GraphSafety,
)
from jasper.active_speaker.graph.proof.dynamic_bass import classify_bass_extension_graph
from jasper.active_speaker.state_paths import baseline_profile_state_path
from jasper.output.dac import output_identity_id
from jasper.output.topology import OutputTopology
from jasper.output.topology_store import load_output_topology_strict
from jasper.fanin.coupling import RING_ACTIVE_PLAYBACK_DEVICE

# The ACTIVE RING is the only transport carrying POST-crossover per-driver
# channels to outputd. The endpoint width probe must reject everything outside
# this set, notably the STEREO ring (ADR-0100).
OUTPUTD_LEGAL_ENDPOINT_DEVICES = frozenset((
    RING_ACTIVE_PLAYBACK_DEVICE,
))
OUTPUTD_ENDPOINT_GRAPH_CLASSIFICATIONS = frozenset((
    GRAPH_APPROVED_ACTIVE_RUNTIME,
    GRAPH_DRIVER_DOMAIN_BASELINE,
    # GRAPH_PARKED_ALL_MUTED is deliberately ABSENT: a parked graph's sink is a
    # File, so outputd must not open the DAC's active lane for it.
))


@dataclass(frozen=True)
class OutputdActiveLaneDecision:
    """Whether outputd may open its active content lane, and at what width.

    ``endpoint_device`` exists so the reconciler's ring-endpoint marker derives
    from THIS decision rather than from a second read of the same graph: two
    independent classifications of one graph is how the marker and the width would
    come to describe different things.
    """

    ok: bool
    width: int | None
    reason: str
    source: str | None = None
    primary_graph: GraphSafety | None = None
    endpoint_graph: GraphSafety | None = None
    endpoint_device: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "width": self.width,
            "reason": self.reason,
            "source": self.source,
            "endpoint_device": self.endpoint_device,
            "primary_graph": (
                self.primary_graph.to_dict() if self.primary_graph else None
            ),
            "endpoint_graph": (
                self.endpoint_graph.to_dict() if self.endpoint_graph else None
            ),
        }


def _config_path_from_statefile_with_reason(
    statefile_path: str | Path,
    *,
    missing: str,
    unreadable: str,
    config_missing: str,
    target_missing: str,
) -> tuple[Path | None, str | None]:
    target = Path(statefile_path)
    try:
        text = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None, missing
    except OSError as exc:
        return None, f"{unreadable}:{type(exc).__name__}"

    config_path_s = parse_camilla_statefile_config_path(text)
    if not config_path_s:
        return None, config_missing

    config_path = Path(config_path_s)
    if not config_path.exists():
        return None, target_missing
    return config_path, None


def _outputd_endpoint_width(
    graph: GraphSafety,
    cap_channels: int,
    *,
    classifications: frozenset[str] = OUTPUTD_ENDPOINT_GRAPH_CLASSIFICATIONS,
    devices: frozenset[str] = OUTPUTD_LEGAL_ENDPOINT_DEVICES,
) -> tuple[int | None, str | None, str | None]:
    """``(width, problem, device)``: the width outputd should open, plus WHICH
    endpoint device was accepted."""
    if not graph.allowed:
        issue = graph.issues[0]["code"] if graph.issues else graph.classification
        return None, f"active_graph_unsafe:{issue}", None
    if graph.classification not in classifications:
        return None, f"active_graph_not_outputd_endpoint:{graph.classification}", None
    device = graph.playback_device
    if device not in devices:
        return None, "active_outputd_lane_missing", None

    got = int(graph.playback_channels or 0)
    if got < 2 or got > cap_channels:
        return (
            None,
            f"active_graph_width_out_of_range got={got} cap={cap_channels}",
            None,
        )
    return got, None, device


def outputd_active_lane_decision(
    cap_channels: int,
    *,
    dac_id: str,
    statefile_path: str | Path | None = None,
    crossover_statefile_path: str | Path | None = None,
    topology: OutputTopology | None = None,
    topology_path: str | Path | None = None,
    applied_baseline_path: str | Path | None = None,
) -> OutputdActiveLaneDecision:
    """Decide whether outputd may open its active content lane.

    Selects and loads no CamillaDSP graph. It only proves that the layout was
    saved for ``dac_id``, the attached DAC, and that the graph already live in the
    CamillaDSP statefile(s) is an outputd endpoint graph. See ADR-0508.
    """

    try:
        cap = int(cap_channels)
    except (TypeError, ValueError):
        return OutputdActiveLaneDecision(
            ok=False, width=None, reason="active_graph_cap_channels_invalid",
        )
    if cap < 2:
        return OutputdActiveLaneDecision(
            ok=False, width=None, reason=f"active_graph_cap_channels_invalid:{cap}",
        )

    primary_statefile = paths.camilla_statefile(statefile_path)
    _selected, primary_problem = _config_path_from_statefile_with_reason(
        primary_statefile,
        missing="camilla_statefile_missing",
        unreadable="camilla_statefile_unreadable",
        config_missing="camilla_statefile_config_path_missing",
        target_missing="active_config_missing",
    )
    if primary_problem:
        return OutputdActiveLaneDecision(
            ok=False,
            width=None,
            reason=primary_problem,
        )
    topology = topology or load_output_topology_strict(topology_path)
    if output_identity_id(topology.hardware.device_id) != output_identity_id(dac_id):
        return OutputdActiveLaneDecision(
            ok=False, width=None, reason="saved_hardware_mismatch",
        )
    baseline_path = Path(applied_baseline_path or baseline_profile_state_path())
    primary_graph = classify_bass_extension_graph(
        topology,
        evidence_source="persisted_boot",
        statefile_path=primary_statefile,
        applied_baseline_path=baseline_path,
    )
    width, problem, endpoint_device = _outputd_endpoint_width(primary_graph, cap)
    if width is not None:
        return OutputdActiveLaneDecision(
            ok=True,
            width=width,
            reason="active_outputd_endpoint",
            source="primary_statefile",
            primary_graph=primary_graph,
            endpoint_graph=primary_graph,
            endpoint_device=endpoint_device,
        )

    if primary_graph.classification != GRAPH_PROGRAM_BAKE_PIPE:
        if not primary_graph.allowed:
            _unused, authority_problem = _config_path_from_statefile_with_reason(
                primary_statefile,
                missing="camilla_statefile_missing",
                unreadable="camilla_statefile_unreadable",
                config_missing="camilla_statefile_config_path_missing",
                target_missing="active_config_missing",
            )
            if authority_problem:
                problem = authority_problem
        return OutputdActiveLaneDecision(
            ok=False,
            width=None,
            reason=problem or f"active_graph_not_outputd_endpoint:{primary_graph.classification}",
            primary_graph=primary_graph,
        )

    crossover_statefile = paths.crossover_statefile(crossover_statefile_path)
    crossover_graph = classify_bass_extension_graph(
        topology,
        evidence_source="persisted_boot",
        statefile_path=crossover_statefile,
        applied_baseline_path=baseline_path,
    )
    if not crossover_graph.allowed:
        _unused, crossover_problem = _config_path_from_statefile_with_reason(
            crossover_statefile,
            missing="camilla2_statefile_missing",
            unreadable="camilla2_statefile_unreadable",
            config_missing="camilla2_statefile_config_path_missing",
            target_missing="active_crossover_config_missing",
        )
        crossover_problem = crossover_problem or (
            crossover_graph.issues[0]["code"]
            if crossover_graph.issues
            else crossover_graph.classification
        )
        return OutputdActiveLaneDecision(
            ok=False,
            width=None,
            reason=f"program_bake_pipe_without_active_crossover:{crossover_problem}",
            primary_graph=primary_graph,
        )

    width, problem, endpoint_device = _outputd_endpoint_width(
        crossover_graph,
        cap,
        classifications=frozenset((GRAPH_DRIVER_DOMAIN_BASELINE,)),
    )
    if width is None:
        return OutputdActiveLaneDecision(
            ok=False,
            width=None,
            reason=f"program_bake_pipe_without_active_crossover:{problem}",
            primary_graph=primary_graph,
            endpoint_graph=crossover_graph,
        )

    return OutputdActiveLaneDecision(
        ok=True,
        width=width,
        reason="active_leader_crossover_endpoint",
        source="crossover_statefile",
        primary_graph=primary_graph,
        endpoint_graph=crossover_graph,
        endpoint_device=endpoint_device,
    )
