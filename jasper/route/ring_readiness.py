# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Ring readiness: what this box can be proved to declare about the ring.

Read-only. Every gate answers ``(ok, detail)`` and fails closed (ADR-0100).
:mod:`jasper.control.fanin_converge` runs them. Heavy imports stay lazy because
``jasper.route.plan`` imports this module (ADR-0226).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any

from jasper.active_speaker.graph import ring_wire
from jasper.active_speaker.tune.bank import CandidateBankRefusal
from jasper.route import ring_assets
from jasper.fanin import ring_conf
from jasper.camilla.config_contract import (
    devices_playback_is_pipe,
    parse_camilla_devices_config,
)
from jasper.platform.env_file import read_value
from jasper.platform.env_load import OUTPUTD_ENV_PATH
from jasper.fanin.coupling import (
    RING_A_CHANNELS,
    RING_ACTIVE_PLAYBACK_DEVICE,
    RING_CAPTURE_DEVICE,
    RING_PCM_DEVICES,
    RING_WIRE_FORMAT_WIDE,
)
from jasper.grouping.snapfifo import SNAPFIFO
from jasper.route.grouping_ring import (
    GROUPING_RING_CHANNELS,
    GROUPING_RING_FORMAT,
    GROUPING_RING_PCM,
)
from jasper.platform.paths import crossover_statefile


RingGate = Callable[[], tuple[bool, str]]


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


# An absent key means 2: ``parse_content_channels`` in rust/jasper-outputd/src/config.rs.
_OUTPUTD_ACTIVE_CHANNELS_ENV_VAR = "JASPER_OUTPUTD_ACTIVE_CHANNELS"
_OUTPUTD_DEFAULT_CONTENT_CHANNELS = 2


RING_A = "A"
RING_B = "B"
RING_ACTIVE = "ACTIVE"


@dataclass(frozen=True)
class RingWireDeclaration:
    """What one end says that the ring wire is.

    None in ``sample_format`` or ``channels`` is a refusal, not a wildcard, unless
    ``note`` (for the format) or ``channels_excused`` says that this end cannot state it.
    """

    end: str
    source: str
    ring: str
    sample_format: str | None = None
    channels: int | None = None
    note: str = ""
    channels_excused: bool = False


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
                source=graph.path,
                ring=ring,
                sample_format=raw_format if isinstance(raw_format, str) else None,
                channels=raw_channels if isinstance(raw_channels, int) else None,
            )
        )
    return tuple(declarations)


def ring_wire_declarations(
    *,
    outputd_text: str,
    graph: LoadedCamillaGraph | None = None,
) -> tuple[RingWireDeclaration, ...]:
    # ``ring_assets_ready`` refuses an absent conf.d. A conf.d that is present and
    # cannot be parsed is refused here only.
    conf_present = ring_assets.ring_asset_presence().conf_present
    conf_absent_note = (
        ""
        if conf_present
        else f"{ring_assets.RING_CONF_D} absent — ring_assets_ready owns that refusal"
    )
    outputd_channels_raw = read_value(outputd_text, _OUTPUTD_ACTIVE_CHANNELS_ENV_VAR)
    try:
        outputd_channels = (
            int(outputd_channels_raw.strip())
            if outputd_channels_raw and outputd_channels_raw.strip()
            else _OUTPUTD_DEFAULT_CONTENT_CHANNELS
        )
    except ValueError:
        outputd_channels = None
    return (
        RingWireDeclaration(
            end="fan-in (Ring A writer)",
            source="fan-in fixed wire",
            ring=RING_A,
            sample_format=RING_WIRE_FORMAT_WIDE,
            channels=RING_A_CHANNELS,
        ),
        RingWireDeclaration(
            end=f"conf.d {ring_conf.RING_A_CONF_PCM}",
            source=ring_assets.RING_CONF_D,
            ring=RING_A,
            sample_format=ring_conf.ring_conf_format(ring_conf.RING_A_CONF_PCM, ring_assets.RING_CONF_D) if conf_present else None,
            channels=ring_conf.ring_conf_channels(ring_conf.RING_A_CONF_PCM, ring_assets.RING_CONF_D) if conf_present else None,
            note=conf_absent_note,
            channels_excused=not conf_present,
        ),
        RingWireDeclaration(
            end=f"conf.d {ring_conf.RING_B_CONF_PCM}",
            source=ring_assets.RING_CONF_D,
            ring=RING_B,
            sample_format=ring_conf.ring_conf_format(ring_conf.RING_B_CONF_PCM, ring_assets.RING_CONF_D) if conf_present else None,
            channels=ring_conf.ring_conf_channels(ring_conf.RING_B_CONF_PCM, ring_assets.RING_CONF_D) if conf_present else None,
            note=conf_absent_note,
            channels_excused=not conf_present,
        ),
        RingWireDeclaration(
            end="CamillaDSP emitted stanzas",
            source="capture_kwargs_for_coupling(shm_ring)",
            ring=RING_B,
            sample_format=str(ring_wire.capture_kwargs_for_coupling()["playback_format"]),
            note="counterfactual: what arming would emit",
            # These kwargs carry no channel count.
            channels_excused=True,
        ),
        RingWireDeclaration(
            end="outputd (Ring B reader)",
            source=str(OUTPUTD_ENV_PATH),
            ring=RING_B,
            # ``CONTENT_FORMAT`` in rust/jasper-outputd/src/config.rs.
            sample_format=RING_WIRE_FORMAT_WIDE,
            channels=outputd_channels,
        ),
        *(graph_wire_declarations(graph) if graph is not None else ()),
    )


def _wire_channels_for_ring(ring: str, wire: Any) -> int | None:
    """None only for :data:`RING_ACTIVE` on a box without an active ring: a refusal, not a
    wildcard."""
    if ring == RING_A:
        return int(wire.ring_a_channels)
    if ring == RING_B:
        return int(wire.ring_b_channels)
    active = wire.ring_active_channels
    return None if active is None else int(active)


def ring_edge_width_ready(
    *,
    outputd_text: str | None = None,
    graph: LoadedCamillaGraph | None = None,
) -> tuple[bool, str]:
    """Do all the ends that declare a ring geometry declare the resolved one?

    The ACTIVE block of the conf.d is not compared. A graph that names no ring, or a
    missing one, is not a refusal: the box has not armed yet.
    """
    if outputd_text is None:
        outputd_text = read_snapshot(OUTPUTD_ENV_PATH).text
    if graph is None:
        graph = read_loaded_camilla_graph()

    wire = ring_wire.resolve_ring_wire(load_topology_for_wire())
    declarations = ring_wire_declarations(
        outputd_text=outputd_text,
        graph=graph,
    )

    problems: list[str] = []
    for decl in declarations:
        if decl.sample_format is not None and decl.sample_format != (
            wire.sample_format
        ):
            problems.append(
                f"{decl.end} declares format {decl.sample_format} "
                f"(from {decl.source})"
            )
        elif decl.sample_format is None and not decl.note:
            problems.append(
                f"{decl.end} declares no format at all (from {decl.source}) — "
                "an indeterminate end cannot be proven to match"
            )
        want_channels = _wire_channels_for_ring(decl.ring, wire)
        if want_channels is None:
            if decl.channels is not None:
                problems.append(
                    f"{decl.end} declares {decl.channels} channels, but this "
                    f"box's wire resolves NO active-ring width at all (from "
                    f"{decl.source}) — there is nothing to prove that against"
                )
        elif decl.channels is not None and decl.channels != want_channels:
            problems.append(
                f"{decl.end} declares {decl.channels} channels, expected "
                f"{want_channels} (from {decl.source})"
            )
        elif decl.channels is None and not decl.channels_excused:
            problems.append(
                f"{decl.end} declares no channel count at all (from "
                f"{decl.source}) — an indeterminate end cannot be proven to match"
            )
    if problems:
        return False, (
            f"the ring wire resolves to {wire.sample_format} / Ring A "
            f"{wire.ring_a_channels}ch / Ring B {wire.ring_b_channels}ch, but "
            "these ends disagree: "
            + "; ".join(problems)
            + ". Every declaring end must state the SAME wire or the gate "
            "fails closed and retains applied changes — "
            "never a fallback (ADR-0100) — until they agree"
        )
    inspected = ", ".join(decl.end for decl in declarations)
    graph_inspected = any(
        decl.end.startswith("loaded CamillaDSP graph") for decl in declarations
    )
    graph_clause = (
        ""
        if graph_inspected
        else (
            "; the loaded CamillaDSP graph was NOT one of them ("
            + (graph.note or "it names no ring PCM on either lane")
            + ") — it becomes a declaring end once the arm's first rung has "
            "re-emitted it against the ring"
        )
    )
    return True, (
        f"{len(declarations)} declaring ends state one ring wire "
        f"({wire.sample_format}, Ring A {wire.ring_a_channels}ch, Ring B "
        f"{wire.ring_b_channels}ch): {inspected}{graph_clause}"
    )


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


def ring_assets_ready() -> tuple[bool, str]:
    """Without the ioplug, the conf.d and the shm directory CamillaDSP would crash-loop on
    a graph whose devices do not resolve."""
    presence = ring_assets.ring_asset_presence()
    if presence.all_present:
        return True, "ring platform assets present (ioplug .so + conf.d + shm dir)"
    return False, "ring platform assets incomplete: " + "; ".join(presence.missing())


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


def ring_roleful_unattended_ready() -> tuple[bool, str]:
    """Admit an applied candidate that matches the live declaration."""
    from jasper.active_speaker.tune.applied import load_applied_baseline_profile_state  # lazy: import cost
    from jasper.active_speaker.tune.base import candidate_from_applied_profile  # lazy: import cost
    from jasper.active_speaker.tune.compile import (  # lazy: import cost
        load_tuning_declaration, require_candidate_speaker_identity,
    )
    from jasper.active_speaker.graph.output_contract import classify_output_contract  # lazy: import cost
    from jasper.output.topology import OutputTopologyError  # lazy: import cost
    from jasper.output.topology_store import load_output_topology_strict  # lazy: import cost

    try:
        topology = load_output_topology_strict()
        contract = classify_output_contract(topology)
    except (OutputTopologyError, OSError, ValueError) as exc:
        return False, (
            f"topology unreadable ({exc}); an unattended pass cannot prove this "
            "box is not roleful, so it leaves the graph alone (fail-closed)"
        )
    if not contract.requires_roleful_graph:
        return True, "topology is not roleful"

    stale_detail = ""
    applied = load_applied_baseline_profile_state()
    if applied is not None:
        try:
            if (applied.get("recomposition_snapshot") or {}).get("topology_id") != topology.topology_id:
                raise ValueError("applied_topology_mismatch")
            declaration = load_tuning_declaration(topology)
            candidate = candidate_from_applied_profile(topology, applied)
            require_candidate_speaker_identity(candidate, declaration.preset)
            return True, "roleful applied candidate matches the live speaker declaration"
        except (CandidateBankRefusal, OSError, ValueError) as exc:
            stale_detail = str(getattr(exc, "code", type(exc).__name__))

    return False, (
        "roleful topology, and the applied baseline is not proven "
        f"({stale_detail or 'no applied active-speaker profile on this box'}). "
        "Leaving the graph where it is; re-apply the speaker profile at "
        "/sound/speaker/, then run `jasper-fanin-coupling-reconcile shm_ring`."
    )
