# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Select and persist the graph allowed by the saved output topology."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import yaml

from jasper.active_speaker.declaration.preset import ActiveSpeakerConfigError
from jasper.active_speaker.graph.emit.parked import PARKED_CONFIG_NAME
from jasper.active_speaker.graph.output_contract import (
    CONTRACT_UNCONFIGURED, OutputContract, classify_output_contract, topology_allows_flat_dac_graph,
)
from jasper.active_speaker.graph.output_route import ActiveLaneCapabilityGap, active_lane_capability_gap
from jasper.active_speaker.graph.proof.active import LINEARIZATION_HEADROOM_UNPROVEN_CODE
from jasper.active_speaker.graph.proof.classify import _required_output_width, _unsafe_boundary, classify_camilla_graph
from jasper.active_speaker.graph.proof.dynamic_bass import classify_bass_extension_graph
from jasper.active_speaker.graph.proof.loaded_graph import read_camilla_statefile_config_path
from jasper.active_speaker.graph.proof.verdict import (
    GRAPH_APPROVED_ACTIVE_RUNTIME, GRAPH_PARKED_ALL_MUTED, GRAPH_PROGRAM_BAKE_PIPE, GraphSafety,
)
from jasper.active_speaker.state_paths import baseline_profile_state_path
from jasper.output.topology import OutputTopology, OutputTopologyError
from jasper.output.topology_store import load_output_topology_strict, stamp_statefile_topology
from jasper.platform import paths
from jasper.platform.atomic_io import atomic_write_text
from jasper.platform.log_event import log_event

logger = logging.getLogger(__name__)

# The ONE flat outputd startup graph: a RING graph, because the ring is the only transport (ADR-0100).
DEFAULT_FLAT_OUTPUTD_CONFIG = Path("/etc/camilladsp/outputd-cutover.yml")

# The one silent boot graph (ADR-0504). A parked deploy SUCCEEDS: holding a speaker silent until its saved intent
# permits a real output graph is a legal end state, not a failure.
PARKED_MUTED_STATUS = "parked_muted"
PARKED_MUTED_REASON = (
    "roleful/protected topology has no legal active-speaker graph yet; "
    "parked with every output muted"
)
# The two exits out of parked, one text for every surface that names them.
PARKED_MUTED_EXITS = (
    "save the driver values and press Save to speaker at /sound/speaker/, "
    "or reset output setup and choose an explicit passive layout"
)
UNCONFIGURED_PARKED_EXIT = (
    "choose and save a mono or stereo speaker layout before turning audio on"
)
# On a DAC with no active outputd lane the first exit is IMPOSSIBLE: commissioning can never produce a graph that
# reaches hardware there (``graph.output_route.active_lane_capability_gap``).
PARKED_MUTED_EXITS_NO_ACTIVE_LANE = (
    "reset output setup at /sound/speaker/, then choose an explicit passive "
    "layout (passive sends full-range to every output and requires a built-in "
    "passive crossover), "
    "or attach an active-capable DAC"
)


def parked_muted_exits(topology: OutputTopology | None = None) -> str:
    """The exits out of parked that this hardware can reach. An unreadable topology falls back to the general pair
    rather than raising inside a reporting surface.
    """

    try:
        resolved = topology or load_output_topology_strict()
        if classify_output_contract(resolved).classification == CONTRACT_UNCONFIGURED:
            return UNCONFIGURED_PARKED_EXIT
        gap = active_lane_capability_gap(resolved)
    except (OutputTopologyError, OSError, ValueError, TypeError, KeyError):
        return PARKED_MUTED_EXITS
    # An unrecognized DAC profile is not proof that the active lane is impossible.
    if not isinstance(gap, ActiveLaneCapabilityGap):
        return PARKED_MUTED_EXITS
    return f"{gap.device_label} cannot drive an active speaker layout — {PARKED_MUTED_EXITS_NO_ACTIVE_LANE}"

@dataclass(frozen=True)
class SafeGraphDecision:
    """The graph the runtime contract selects for the saved topology.

    ``selected_config_path`` names a config that ALREADY EXISTS, except for ``PARKED_MUTED_STATUS`` (#2135): that
    graph is *generated*, and :func:`apply_safe_graph_decision_to_statefile` writes it. A read-only caller must not
    assume the file is there.
    """

    status: str
    selected_config_path: str | None
    reason: str
    topology_contract: OutputContract
    current_graph: GraphSafety | None = None
    preferred_graph: GraphSafety | None = None
    fallback_graph: GraphSafety | None = None
    issues: tuple[dict[str, str], ...] = ()

    @property
    def ok(self) -> bool:
        return self.status != "blocked" and self.selected_config_path is not None

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "selected_config_path": self.selected_config_path,
            "reason": self.reason,
            "ok": self.ok,
            "topology_contract": self.topology_contract.to_dict(),
            "current_graph": (
                self.current_graph.to_dict() if self.current_graph else None
            ),
            "preferred_graph": (
                self.preferred_graph.to_dict() if self.preferred_graph else None
            ),
            "fallback_graph": (
                self.fallback_graph.to_dict() if self.fallback_graph else None
            ),
            "issues": list(self.issues),
        }


def parked_muted_config_path(path: str | Path | None = None) -> Path:
    return Path(path or paths.CANONICAL_CAMILLA_CONFIG_DIR / PARKED_CONFIG_NAME)


def build_parked_muted_graph(
    topology: OutputTopology,
    *,
    config_path: str | Path | None = None,
) -> tuple[str | None, GraphSafety]:
    """Build the PARKED graph from the saved topology alone. No disk write. The text comes only with the verifier's
    verdict, so no caller can persist parked bytes that were not proved safe.
    """

    from jasper.active_speaker.graph.emit.parked import (  # lazy: test_active_speaker_runtime_contract patches graph.emit.parked
        emit_active_speaker_parked_config,
    )

    contract = classify_output_contract(topology)
    # A stereo capture feeds the mixer: a 1-output topology (a lone subwoofer) would emit a 2->1 graph whose extra
    # capture channel is silently dropped rather than muted.
    width = max(_required_output_width(contract), 2)
    try:
        text = emit_active_speaker_parked_config(
            output_count=width,
            topology_id=topology.topology_id,
        )
    except (ActiveSpeakerConfigError, ValueError) as exc:
        return None, _unsafe_boundary(
            "parked_graph_emit_failed",
            f"could not build a parked active-speaker graph: {type(exc).__name__}",
        )
    return text, classify_camilla_graph(
        topology=topology,
        text=text,
        config_path=str(parked_muted_config_path(config_path)),
    )


def parked_safe_graph_decision(
    topology: OutputTopology,
    *,
    graph: GraphSafety | None = None,
    config_path: str | Path | None = None,
    reason: str = "temporarily parked before changing saved speaker layout",
) -> SafeGraphDecision:
    """The independently proved all-muted holding graph for ``topology``.

    The only temporary graph a topology replacement may load before it writes new speaker intent: a File sink and
    every output terminally muted are legal for both the old and the proposed topology. ``graph`` is the verdict of a
    caller that built the parked graph itself.
    """

    contract = classify_output_contract(topology)
    if graph is None:
        _text, graph = build_parked_muted_graph(topology, config_path=config_path)
    if graph.allowed:
        return SafeGraphDecision(
            status=PARKED_MUTED_STATUS,
            selected_config_path=str(parked_muted_config_path(config_path)),
            reason=reason,
            topology_contract=contract,
            fallback_graph=graph,
        )
    return SafeGraphDecision(
        status="blocked",
        selected_config_path=None,
        reason="could not prove the parked all-muted graph",
        topology_contract=contract,
        fallback_graph=graph,
        issues=graph.issues,
    )


def _path_matches(left: str | Path | None, right: str | Path | None) -> bool:
    if not left or not right:
        return False
    try:
        return Path(left).expanduser().resolve(strict=False) == Path(right).expanduser().resolve(strict=False)
    except OSError:
        return str(left) == str(right)


def _linearization_headroom_regression(
    *graphs: GraphSafety | None,
) -> tuple[dict[str, str], ...]:
    """The numeric headroom refusals in ``graphs``, and no other refusal reason. De-duplicated, because the two graphs
    asked here are usually the SAME FILE; two branches that both regressed still give one line each.
    """
    seen: list[dict[str, str]] = []
    for graph in graphs:
        if graph is None:
            continue
        for issue in graph.issues:
            if issue.get("code") != LINEARIZATION_HEADROOM_UNPROVEN_CODE:
                continue
            if issue not in seen:
                seen.append(issue)
    return tuple(seen)


def safe_graph_for_current_topology(
    topology: OutputTopology | None = None,
    *,
    statefile_path: str | Path | None = None,
    current_config_path: str | Path | None = None,
    preferred_config_path: str | Path | None = None,
    flat_config_path: str | Path = DEFAULT_FLAT_OUTPUTD_CONFIG,
    parked_config_path: str | Path | None = None,
    applied_baseline_path: str | Path | None = None,
    consider_applied_baseline: bool = True,
) -> SafeGraphDecision:
    """Select the only safe persisted CamillaDSP graph for this topology: the approved graph a roleful box has, loaded
    or applied, else the one flat file where the layout allows it, else the silent parked graph (ADR-0504).

    A stale baseline that still names an ALSA lane is the graph the box has, and ``jasper-active-speaker
    baseline-reemit --endpoint ring`` repairs it. This adds no refusal for it: that would turn a recoverable stale
    artifact into a box that cannot seed a graph at all.
    """

    topology = topology or load_output_topology_strict()
    contract = classify_output_contract(topology)
    # Empty is a deliberate state, not implicit stereo. Decided before the current graph is read, so a flat graph
    # loaded earlier is not preserved after a reset.
    if contract.classification == CONTRACT_UNCONFIGURED:
        return parked_safe_graph_decision(
            topology,
            config_path=parked_config_path,
            reason="no speaker layout is configured; parked with every output muted",
        )
    statefile = paths.camilla_statefile(statefile_path)
    applied_path = Path(applied_baseline_path or baseline_profile_state_path())
    if current_config_path:
        current_path = str(current_config_path)
        current_graph = classify_bass_extension_graph(
            topology,
            evidence_source="persisted_candidate",
            candidate_kind="explicit",
            candidate_path=Path(current_config_path),
            applied_baseline_path=applied_path,
        )
    else:
        current_graph = classify_bass_extension_graph(
            topology,
            evidence_source="persisted_boot",
            statefile_path=statefile,
            applied_baseline_path=applied_path,
        )
        current_path = current_graph.config_path
    preferred_graph = (
        classify_bass_extension_graph(
            topology,
            evidence_source="persisted_candidate",
            candidate_kind="applied_baseline",
            applied_baseline_path=applied_path,
        )
        if consider_applied_baseline
        else None
    )
    preferred_path = preferred_graph.config_path if preferred_graph else None
    if preferred_config_path and preferred_path and not _path_matches(
        preferred_config_path, preferred_path
    ):
        preferred_graph = _unsafe_boundary(
            "applied_baseline_locator_mismatch",
            "preferred graph does not match the applied-baseline authority",
        )

    def decide(status: str, path: str | None, reason: str, **extra: Any) -> SafeGraphDecision:
        return SafeGraphDecision(
            status, path, reason, contract,
            current_graph=current_graph, preferred_graph=preferred_graph, **extra,
        )

    allows_flat = topology_allows_flat_dac_graph(contract)
    # Two legal graphs are NOT preserved on a flat box. A program-bake pipe's File sink feeds the snapserver FIFO, so
    # on a solo speaker the DAC is silent. The PARKED graph is legal for ANY topology, so it would stay forever after
    # a reset.
    if current_graph.allowed and (
        current_graph.classification not in (GRAPH_PROGRAM_BAKE_PIPE, GRAPH_PARKED_ALL_MUTED)
        if allows_flat
        else current_graph.classification == GRAPH_APPROVED_ACTIVE_RUNTIME
    ):
        kind = "CamillaDSP" if allows_flat else "approved active-speaker runtime"
        return decide(
            "preserve_current", current_path, f"current {kind} graph is legal for saved topology"
        )
    if (
        preferred_graph
        and preferred_graph.allowed
        and preferred_graph.classification == GRAPH_APPROVED_ACTIVE_RUNTIME
    ):
        return decide(
            "select_active_baseline",
            preferred_path,
            "saved applied active-speaker baseline is legal for saved topology",
        )

    if allows_flat:
        fallback = classify_bass_extension_graph(
            topology,
            evidence_source="persisted_candidate",
            candidate_kind="explicit",
            candidate_path=Path(flat_config_path),
            applied_baseline_path=applied_path,
        )
        if fallback.allowed:
            return decide(
                "select_flat",
                str(flat_config_path),
                "saved topology is an explicit valid passive layout",
                fallback_graph=fallback,
            )
        return decide(
            "blocked",
            None,
            "flat outputd fallback is unavailable or invalid",
            fallback_graph=fallback,
            issues=fallback.issues,
        )

    # A commissioned box whose OWN boot graph no longer proves on the headroom arithmetic must not park: that fall is
    # legal, so the deploy stays GREEN and the speaker goes SILENT. The refusal makes the boot writer re-emit the
    # baseline (#2847).
    #
    # Only the NUMERIC refusal fires it. A shape refusal has a different remedy, and every other reason to park is one
    # this function is SUPPOSED to resolve silently.
    regressed = _linearization_headroom_regression(current_graph, preferred_graph)
    if regressed:
        return decide(
            "blocked",
            None,
            "the active-speaker graph this box boots no longer proves its "
            "own headroom charge; parking would silence the speaker on a "
            "green deploy. Re-emit the "
            "baseline (`jasper-active-speaker baseline-reemit`) and re-run",
            issues=regressed,
        )
    # LAST on purpose, so a parked file never shadows a graph that carries driver protection.
    parked = parked_safe_graph_decision(
        topology, config_path=parked_config_path, reason=PARKED_MUTED_REASON
    )
    return replace(
        parked,
        current_graph=current_graph,
        preferred_graph=preferred_graph,
        # Parking is legal past a topology blocker (#2145) but never silent about it.
        issues=tuple(contract.issues) if parked.ok else parked.issues,
    )


def write_camilla_statefile(
    statefile_path: str | Path,
    config_path: str | Path,
    *,
    channel_slots: int = 5,
) -> None:
    """Write CamillaDSP's persisted config path, atomically: a truncated statefile is a CamillaDSP that cannot start,
    and install runs this, where a power cut or an OOM kill is most likely (#2664).
    """

    target = Path(statefile_path)
    slots = max(1, int(channel_slots))
    payload: dict[str, Any] = {}
    try:
        existing = yaml.safe_load(target.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        existing = None
    if isinstance(existing, dict):
        payload.update(existing)
    payload["config_path"] = str(config_path)
    if "mute" not in payload:
        payload["mute"] = [False] * slots
    if "volume" not in payload:
        payload["volume"] = [0.0] * slots
    ordered = {"config_path": payload.pop("config_path")}
    ordered.update(payload)
    atomic_write_text(target, yaml.safe_dump(ordered, sort_keys=False), mode=0o644)


def apply_safe_graph_decision_to_statefile(
    decision: SafeGraphDecision,
    *,
    statefile_path: str | Path,
    topology: OutputTopology | None = None,
) -> bool:
    """Persist the selected graph if the statefile is absent or names another one; ``True`` when it was written. The
    parked graph is generated here from ``topology`` and proved all-muted AGAIN before the bytes reach disk.
    """

    if not decision.ok or not decision.selected_config_path:
        return False
    materialise_safe_graph_decision(decision, topology=topology)
    if decision.status == PARKED_MUTED_STATUS:
        # Logged here and not at decision time, because read-only callers decide too. It also fires when the statefile
        # does not change: it means "this apply resolved to parked".
        log_event(
            logger,
            "active_speaker.runtime_graph",
            decision=PARKED_MUTED_STATUS,
            reason=decision.reason,
            topology_mode=decision.topology_contract.classification,
            statefile=str(statefile_path),
            config_path=decision.selected_config_path,
        )
    # The proof stamp goes down only AFTER the pointer it certifies: stamped first, a failed write would claim that
    # the OLD statefile was proved against the NEW topology, which the boot gate reads as "no mismatch".
    current = read_camilla_statefile_config_path(statefile_path)
    if _path_matches(current, decision.selected_config_path):
        stamp_statefile_topology(statefile_path, topology)
        return False
    write_camilla_statefile(statefile_path, decision.selected_config_path)
    stamp_statefile_topology(statefile_path, topology)
    return True


def materialise_safe_graph_decision(
    decision: SafeGraphDecision,
    *,
    topology: OutputTopology | None = None,
) -> None:
    """Write a generated graph without taking statefile ownership: jasper-web parks before a save, where the
    generated-config directory is writable and CamillaDSP's root-owned statefile is not. The websocket load
    persists that pointer.
    """

    if (
        decision.ok
        and decision.selected_config_path
        and decision.status == PARKED_MUTED_STATUS
    ):
        _materialise_parked_muted_config(
            decision.selected_config_path,
            topology=topology,
        )


def _materialise_parked_muted_config(
    config_path: str | Path,
    *,
    topology: OutputTopology | None,
) -> None:
    """Write the parked graph to disk, refusing anything not proved all-muted.

    Runs on every apply, not only when the statefile changes: a statefile that points at a missing config is how
    CamillaDSP fails to start. Equal bytes on disk are a NO-OP, which saves a new inode and a ``camilladsp --check``
    subprocess on every deploy.
    """

    import tempfile

    from jasper.camilla.apply import (  # lazy: test_active_speaker_runtime_contract patches camilla.apply.validate_camilla_config
        validate_camilla_config,
    )

    topology = topology or load_output_topology_strict()
    text, graph = build_parked_muted_graph(topology, config_path=config_path)
    if text is None or not graph.allowed:
        raise ActiveSpeakerConfigError(
            "refusing to write a parked active-speaker graph that is not "
            "proved all-muted: "
            + "; ".join(issue["code"] for issue in graph.issues)
        )
    target = Path(config_path)
    try:
        if target.read_text(encoding="utf-8") == text:
            return
    except (OSError, UnicodeError):
        pass
    target.parent.mkdir(parents=True, exist_ok=True)
    # An unloadable parked config would crash-loop jasper-camilla, so a graph that CamillaDSP rejects is refused. The
    # probe is a unique temp sibling: two concurrent writers in this shared dir cannot unlink each other's. A missing
    # camilladsp binary passes through.
    handle, probe_name = tempfile.mkstemp(
        dir=target.parent, prefix=f".{target.name}.check-", suffix=".yml"
    )
    os.close(handle)
    probe = Path(probe_name)
    try:
        atomic_write_text(probe, text, mode=0o640)
        validation = validate_camilla_config(probe)
    finally:
        probe.unlink(missing_ok=True)
    if not validation.ok_to_apply:
        raise ActiveSpeakerConfigError(
            "generated parked active-speaker graph failed CamillaDSP "
            f"validation ({validation.status.value}): {validation.error}"
        )
    atomic_write_text(target, text, mode=0o640)
