# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Ring readiness: what this box can be proved to declare about the ring.

Read-only. Heavy imports stay lazy because ``jasper.route.plan`` imports this
module (ADR-0226).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any

from jasper.active_speaker.graph import ring_wire
from jasper.route import ring_assets
from jasper.camilla.config_contract import (
    devices_playback_is_pipe,
    parse_camilla_devices_config,
)
from jasper.fanin.coupling import (
    RING_ACTIVE_PLAYBACK_DEVICE,
    RING_CAPTURE_DEVICE,
    RING_PCM_DEVICES,
)
from jasper.grouping.snapfifo import SNAPFIFO
from jasper.route.grouping_ring import (
    GROUPING_RING_CHANNELS,
    GROUPING_RING_FORMAT,
    GROUPING_RING_PCM,
)
from jasper.platform.paths import crossover_statefile


@dataclass(frozen=True)
class EnvSnapshot:
    path: Path
    text: str


def read_snapshot(path: str | Path) -> EnvSnapshot:
    env_path = Path(path)
    try:
        return EnvSnapshot(env_path, env_path.read_text(encoding="utf-8"))
    except OSError:
        return EnvSnapshot(env_path, "")


RING_A = "A"
RING_B = "B"
RING_ACTIVE = "ACTIVE"


@dataclass(frozen=True)
class RingWireDeclaration:
    """What one lane of a graph says that the ring wire is. None is a refusal, not a
    wildcard."""

    end: str
    ring: str
    sample_format: str | None
    channels: int | None


@dataclass(frozen=True)
class LoadedCamillaGraph:
    """One read of a CamillaDSP graph. ``note`` says why a graph could not be read: a new
    install has no statefile, so that is no exception."""

    path: str
    devices: Mapping[str, Any]
    note: str = ""


def read_loaded_camilla_graph(config_path: str | None = None) -> LoadedCamillaGraph:
    """The graph at ``config_path``, or the one that the primary statefile names."""
    from jasper.active_speaker.graph.proof.loaded_graph import (  # lazy: import cost
        read_camilla_statefile_config_path,
    )

    config_path = config_path or read_camilla_statefile_config_path()
    if not config_path:
        return LoadedCamillaGraph(
            path="",
            devices={},
            note="no CamillaDSP statefile config_path to read",
        )
    try:
        text = Path(config_path).read_text(encoding="utf-8")
    except OSError as exc:
        return LoadedCamillaGraph(
            path=config_path,
            devices={},
            note=f"{config_path} is unreadable ({exc.strerror or type(exc).__name__})",
        )
    devices = parse_camilla_devices_config(text)
    if not devices:
        return LoadedCamillaGraph(
            path=config_path,
            devices={},
            note=f"{config_path} declares no parseable devices block",
        )
    return LoadedCamillaGraph(path=config_path, devices=devices)


def load_topology_for_wire():
    """The saved output topology, or None on every error: ``resolve_ring_wire(None)``
    answers the shipped stereo geometry."""
    try:
        from jasper.output.topology import OutputTopologyError  # lazy: test boundary (tests/route/test_audio_runtime_plan.py)
        from jasper.output.topology_store import load_output_topology_strict  # lazy: import cost
    except ImportError:
        return None
    try:
        return load_output_topology_strict()
    except (OutputTopologyError, OSError, ValueError):
        return None


def saved_topology_reader() -> Callable[[], Any]:
    """A :func:`load_topology_for_wire` that reads the disk at most once."""
    return cache(lambda: load_topology_for_wire())


def graph_wire_declarations(
    graph: LoadedCamillaGraph,
) -> tuple[RingWireDeclaration, ...]:
    """What the graph declares for each lane that is a ring; none on an unarmed box."""
    declarations: list[RingWireDeclaration] = []
    for lane in ("capture", "playback"):
        device = graph.devices.get(f"{lane}_device")
        if not isinstance(device, str) or device not in RING_PCM_DEVICES:
            continue
        if device == RING_CAPTURE_DEVICE:
            ring = RING_A
        elif device == RING_ACTIVE_PLAYBACK_DEVICE:
            ring = RING_ACTIVE
        else:
            ring = RING_B
        raw_format = graph.devices.get(f"{lane}_format")
        raw_channels = graph.devices.get(f"{lane}_channels")
        declarations.append(
            RingWireDeclaration(
                end=f"loaded CamillaDSP graph ({lane} {device})",
                ring=ring,
                sample_format=raw_format if isinstance(raw_format, str) else None,
                channels=raw_channels if isinstance(raw_channels, int) else None,
            )
        )
    return tuple(declarations)


def _wire_channels_for_ring(ring: str, wire: Any) -> int | None:
    """None only for :data:`RING_ACTIVE` on a box without an active ring: a refusal, not a
    wildcard."""
    if ring == RING_A:
        return int(wire.ring_a_channels)
    if ring == RING_B:
        return int(wire.ring_b_channels)
    active = wire.ring_active_channels
    return None if active is None else int(active)


def ring_wire_caps_ready() -> tuple[bool, str]:
    """Can the INSTALLED ioplug open this wire?

    A failed ioplug build is only a warning in the installer, so an old ``.so`` can
    stand beside new daemons. It answers ``-EINVAL`` to a conf.d key that it does not
    know, and CamillaDSP then crash-loops.

    Compares the installer's record, never a probe: a probe disturbs a live ring.
    """
    wire = ring_wire.resolve_ring_wire(load_topology_for_wire())
    support = ring_assets.ring_ioplug_wire_supported(wire)
    return support.ok, support.detail


def graph_at_active_ring_endpoint(
    graph: LoadedCamillaGraph,
) -> tuple[bool, str]:
    """Does this graph capture Ring A and play the ACTIVE ring, at this box's wire?

    The leader of a speaker pair does it with two graphs: Ring A into the grouping
    pipe, then the grouping ring into the ACTIVE ring. Both are read.
    """
    graphs = [graph]
    capture_device = RING_CAPTURE_DEVICE
    if graph.devices.get("playback_type") == "File":
        from jasper.active_speaker.graph.proof.loaded_graph import read_camilla_statefile_config_path  # lazy: import cost

        if (
            graph.devices.get("capture_device") != RING_CAPTURE_DEVICE
            or not devices_playback_is_pipe(graph.devices, SNAPFIFO)
        ):
            return False, "the primary graph does not connect Ring A to the grouping pipe"
        path = read_camilla_statefile_config_path(crossover_statefile())
        if not path:
            return False, "the grouping crossover statefile has no config path"
        graph = read_loaded_camilla_graph(path)
        if graph.note:
            return False, graph.note
        graphs.append(graph)

    capture = graph.devices.get("capture_device")
    playback = graph.devices.get("playback_device")
    if len(graphs) > 1 or capture == GROUPING_RING_PCM:
        capture_device = GROUPING_RING_PCM
        for stage, lane in [(graph, "capture")] + (
            [(graphs[0], "playback")] if len(graphs) > 1 else []
        ):
            if (
                stage.devices.get(f"{lane}_format") != GROUPING_RING_FORMAT
                or stage.devices.get(f"{lane}_channels") != GROUPING_RING_CHANNELS
            ):
                return False, f"{stage.path} {lane} does not match the grouping ring wire"
    if capture != capture_device or playback != RING_ACTIVE_PLAYBACK_DEVICE:
        return False, (
            f"the loaded graph captures {capture!r} and plays {playback!r}, "
            f"not the ring endpoint pair (capture {capture_device!r} -> "
            f"playback {RING_ACTIVE_PLAYBACK_DEVICE!r})"
        )

    wire = ring_wire.resolve_ring_wire(load_topology_for_wire())
    problems: list[str] = []
    for decl in (decl for stage in graphs for decl in graph_wire_declarations(stage)):
        if decl.sample_format != wire.sample_format:
            problems.append(
                f"{decl.end} declares format {decl.sample_format}, expected "
                f"{wire.sample_format}"
            )
        want_channels = _wire_channels_for_ring(decl.ring, wire)
        if want_channels is None:
            problems.append(
                f"{decl.end} declares {decl.channels} channels, but this box's "
                "wire resolves NO active-ring width to prove that against"
            )
        elif decl.channels != want_channels:
            problems.append(
                f"{decl.end} declares {decl.channels} channels, expected "
                f"{want_channels}"
            )
    if problems:
        return False, (
            "the loaded graph is at the ring endpoint but does not state this "
            f"box's ring wire: {'; '.join(problems)}"
        )
    return True, (
        f"at the ACTIVE ring endpoint, stating the box's ring wire "
        f"({wire.sample_format})"
    )
