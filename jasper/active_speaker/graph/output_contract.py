# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Runtime output contract of the saved speaker topology: its classification, the flat-DAC and roleful predicates, and
the ring widths. It reads no CamillaDSP graph (that is :mod:`jasper.active_speaker.graph.proof.classify`'s question),
so a caller that only classifies does not import the graph proofs.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable

from jasper.output.topology import (
    OutputTopology, SpeakerChannel, SpeakerGroup, crossover_speaker_groups, subwoofer_speaker_groups,
)
from jasper.output.speaker_layout import LOWEST_DRIVER_ROLE_BY_MAIN_MODE, CardioidCabinet, cardioid_cabinets

from jasper.camilla.emit import FLAT_PROGRAM_WIDTH
from jasper.platform.json_fields import issue as _issue
from jasper.fanin.ring_header import MAX_RING_CHANNELS, MIN_RING_CHANNELS

# The ``# Source:`` marks of graphs saved on a speaker. They are data, not module paths: a rename here makes a
# saved graph unreadable.
ACTIVE_BASELINE_SOURCE = (
    "jasper.active_speaker.camilla_yaml.emit_active_speaker_baseline_config"
)
# Grouped graph-family marker.
ACTIVE_DRIVER_DOMAIN_SOURCE = (
    "jasper.active_speaker.camilla_yaml.emit_active_speaker_driver_domain_config"
)

# The protected-neutral CHECK/MEASURE emit, named here only to REFUSE it by its own name: the runtime graph door has
# no proof arm for it, and program admission proves its protection per segment and per output index.
ACTIVE_PROGRAM_SOURCE = (
    "jasper.active_speaker.camilla_yaml.emit_active_speaker_program_config"
)

CONTRACT_UNCONFIGURED = "unconfigured"
CONTRACT_NORMAL_STEREO_FULL_RANGE = "normal_stereo_full_range"
CONTRACT_NORMAL_MONO_FULL_RANGE = "normal_mono_full_range"
CONTRACT_ACTIVE_MONO_2WAY = "active_mono_2way"
CONTRACT_ACTIVE_MONO_3WAY = "active_mono_3way"
CONTRACT_ACTIVE_STEREO_2WAY = "active_stereo_2way"
CONTRACT_ACTIVE_STEREO_3WAY = "active_stereo_3way"
CONTRACT_SUBWOOFER_PRESENT = "subwoofer_present"
CONTRACT_PROTECTED_OUTPUTS_PRESENT = "protected_outputs_present"
CONTRACT_UNKNOWN_OR_INVALID = "unknown_or_invalid"


@dataclass(frozen=True)
class OutputAssignment:
    speaker_group_id: str
    speaker_label: str
    speaker_kind: str
    speaker_mode: str
    role: str
    physical_output_index: int | None
    startup_muted: bool
    protection_required: bool
    output_variant: str = "primary"

    @property
    def roleful(self) -> bool:
        return self.role != "full_range"

    @property
    def protected(self) -> bool:
        return self.role == "tweeter" or self.protection_required

    @property
    def output_label(self) -> str:
        if self.physical_output_index is None:
            return "unassigned DAC output"
        return f"DAC output {self.physical_output_index + 1}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "speaker_group_id": self.speaker_group_id,
            "speaker_label": self.speaker_label,
            "speaker_kind": self.speaker_kind,
            "speaker_mode": self.speaker_mode,
            "role": self.role,
            **({"output_variant": self.output_variant} if self.output_variant != "primary" else {}),
            "physical_output_index": self.physical_output_index,
            "startup_muted": self.startup_muted,
            "protection_required": self.protection_required,
            "roleful": self.roleful,
            "protected": self.protected,
        }


@dataclass(frozen=True)
class OutputContract:
    classification: str
    topology_configured: bool
    main_layout: str
    active_modes: tuple[str, ...] = ()
    subwoofer_present: bool = False
    protected_outputs_present: bool = False
    roleful_outputs_present: bool = False
    requires_roleful_graph: bool = False
    assignments: tuple[OutputAssignment, ...] = ()
    issues: tuple[dict[str, str], ...] = ()

    @property
    def roleful_assignments(self) -> tuple[OutputAssignment, ...]:
        return tuple(item for item in self.assignments if item.roleful)

    @property
    def protected_assignments(self) -> tuple[OutputAssignment, ...]:
        return tuple(item for item in self.assignments if item.protected)

    def to_dict(self) -> dict[str, Any]:
        return {
            "classification": self.classification,
            "topology_configured": self.topology_configured,
            "main_layout": self.main_layout,
            "active_modes": list(self.active_modes),
            "subwoofer_present": self.subwoofer_present,
            "protected_outputs_present": self.protected_outputs_present,
            "roleful_outputs_present": self.roleful_outputs_present,
            "requires_roleful_graph": self.requires_roleful_graph,
            "assignments": [item.to_dict() for item in self.assignments],
            "issues": list(self.issues),
        }


def _assignments(topology: OutputTopology) -> tuple[OutputAssignment, ...]:
    out: list[OutputAssignment] = []
    for group in topology.speaker_groups:
        for channel in group.channels:
            out.append(_assignment(group, channel))
    return tuple(out)


def _assignment(group: SpeakerGroup, channel: SpeakerChannel) -> OutputAssignment:
    return OutputAssignment(
        speaker_group_id=group.id,
        speaker_label=group.label,
        speaker_kind=group.kind,
        speaker_mode=group.mode,
        role=channel.role,
        output_variant=channel.output_variant,
        physical_output_index=channel.physical_output_index,
        startup_muted=bool(channel.startup_muted),
        protection_required=bool(channel.protection_required),
    )


def _main_layout(groups: Iterable[SpeakerGroup]) -> str:
    kinds = {group.kind for group in groups if group.kind != "subwoofer"}
    if "mono" in kinds:
        return "mono"
    if {"left", "right"} <= kinds:
        return "stereo"
    if not kinds:
        return "unconfigured"
    return "unknown"


def rear_cabinets(contract: OutputContract) -> dict[str, CardioidCabinet]:
    """Each side's cardioid cabinet from the SAVED topology (ADR-0481)."""
    return _cabinets(contract.assignments)


def topology_rear_cabinets(topology: OutputTopology) -> dict[str, CardioidCabinet]:
    """:func:`rear_cabinets` of ``topology``, without classifying the rest of it."""
    return _cabinets(_assignments(topology))


def _cabinets(assignments: Iterable[OutputAssignment]) -> dict[str, CardioidCabinet]:
    return cardioid_cabinets(
        (item.speaker_group_id, item.role, item.output_variant, int(item.physical_output_index))
        for item in assignments
        if item.physical_output_index is not None
    )


def classify_output_contract(topology: OutputTopology) -> OutputContract:
    assignments = _assignments(topology)
    roleful = tuple(item for item in assignments if item.roleful)
    protected = tuple(item for item in assignments if item.protected)
    active_groups = crossover_speaker_groups(topology)
    subwoofers = subwoofer_speaker_groups(topology)
    layout = _main_layout(topology.speaker_groups)
    active_modes = tuple(sorted({group.mode for group in active_groups}))
    issues = tuple(
        _issue(
            str(item.get("severity") or "blocker"),
            str(item.get("code") or "topology_issue"),
            str(item.get("message") or item.get("code") or "topology issue"),
        )
        for item in topology.evaluation().get("blockers", [])
        if isinstance(item, dict)
    )

    if not topology.speaker_groups:
        classification = CONTRACT_UNCONFIGURED
    elif subwoofers and not active_groups:
        classification = CONTRACT_SUBWOOFER_PRESENT
    elif not active_groups and protected:
        classification = CONTRACT_PROTECTED_OUTPUTS_PRESENT
    elif not active_groups:
        classification = (
            CONTRACT_NORMAL_STEREO_FULL_RANGE
            if layout == "stereo"
            else CONTRACT_NORMAL_MONO_FULL_RANGE
            if layout == "mono"
            else CONTRACT_UNKNOWN_OR_INVALID
        )
    elif layout == "mono" and active_modes == ("active_2_way",):
        classification = CONTRACT_ACTIVE_MONO_2WAY
    elif layout == "mono" and active_modes == ("active_3_way",):
        classification = CONTRACT_ACTIVE_MONO_3WAY
    elif layout == "stereo" and active_modes == ("active_2_way",):
        classification = CONTRACT_ACTIVE_STEREO_2WAY
    elif layout == "stereo" and active_modes == ("active_3_way",):
        classification = CONTRACT_ACTIVE_STEREO_3WAY
    else:
        classification = CONTRACT_UNKNOWN_OR_INVALID

    # A subwoofer is roleful even without tweeter protection: flat stereo must not be selected as its fallback.
    requires_roleful_graph = bool(roleful or protected or subwoofers)
    return OutputContract(
        classification=classification,
        topology_configured=bool(topology.speaker_groups),
        main_layout=layout,
        active_modes=active_modes,
        subwoofer_present=bool(subwoofers),
        protected_outputs_present=bool(protected),
        roleful_outputs_present=bool(roleful),
        requires_roleful_graph=requires_roleful_graph,
        assignments=assignments,
        issues=issues,
    )


def topology_allows_flat_dac_graph(contract: OutputContract) -> bool:
    """Whether this explicit topology may send a flat program to a DAC. Not the opposite of
    ``requires_roleful_graph``: an empty draft has no roleful outputs, but it has not declared any speaker either.
    """

    return (
        contract.classification
        in (CONTRACT_NORMAL_STEREO_FULL_RANGE, CONTRACT_NORMAL_MONO_FULL_RANGE)
        and not contract.issues
    )


def active_topology_requires_roleful_graph(topology: OutputTopology) -> bool:
    return classify_output_contract(topology).requires_roleful_graph


# The channel count Ring B carries. Everything upstream of CamillaDSP is stereo (``jasper_pcm::CHANNELS``), and on a
# ring-eligible box CamillaDSP's output is the same stereo program.
RING_STEREO_PROGRAM_CHANNELS = 2


def ring_channels_for_topology(topology: OutputTopology) -> int | None:
    """Channels Ring B carries for this topology, or ``None`` if no ring can. A WIDTH and not a yes/no: the ring's
    four ends (fan-in, the two ioplug PCMs, outputd) must each declare the same geometry.

    **A mono BOX is not a mono SIGNAL PATH**: every ring end stays two channels wide on a mono cabinet, because the
    fold lives in the GRAPH, downstream of them all.

    A roleful, protected or subwoofer topology has no Ring B: its POST-crossover per-driver program rides the ACTIVE
    ring (:func:`active_ring_channels_for_topology`).
    """
    contract = classify_output_contract(topology)
    if contract.requires_roleful_graph:
        return None
    # An empty topology is deliberately silent: treating it as implicit stereo would give ``speaker_groups=[]`` two
    # meanings.
    if contract.issues:
        return None
    if contract.classification in {
        CONTRACT_NORMAL_STEREO_FULL_RANGE,
        CONTRACT_NORMAL_MONO_FULL_RANGE,
    }:
        return RING_STEREO_PROGRAM_CHANNELS
    return None


def active_ring_channels_for_topology(topology: OutputTopology) -> int | None:
    """Channels the ACTIVE ring (``jts_ring_active_playback``) carries for this topology: a roleful box's
    POST-crossover per-driver program, from CamillaDSP to outputd.

    Kept apart from :func:`ring_channels_for_topology`, which is stamped into the STEREO ring's conf.d block: an
    ACTIVE width landing there is invisible on a 2-way box, where both are 2.

    It is the COMMISSIONED width, the roleful outputs the saved topology assigns, never the DAC profile's capability.
    ``None`` for a topology that needs no roleful graph, and for assignments with no contiguous width in the ring
    layout's accept-set: the ioplug attach compares the stamped block field by field, so an indeterminate width must
    never be stamped.
    """
    contract = classify_output_contract(topology)
    if not contract.requires_roleful_graph:
        return None
    indices = {
        int(item.physical_output_index)
        for item in contract.assignments
        if item.physical_output_index is not None
    }
    if len(indices) != len(contract.assignments) or not indices:
        # An unassigned output (or a duplicate index) leaves the driven width indeterminate.
        return None
    width = max(indices) + 1
    if width != len(indices):
        # Outputs 0 and 2 with nothing at 1 is not a width the graph and the ring can both mean the same thing by.
        return None
    if not (MIN_RING_CHANNELS <= width <= MAX_RING_CHANNELS):
        return None
    return width


def subwoofer_output_indexes(contract: OutputContract) -> set[int]:
    return {
        int(item.physical_output_index)
        for item in contract.assignments
        if item.role == "subwoofer" and item.physical_output_index is not None
    }


def mains_lowest_driver_indexes(contract: OutputContract) -> set[int]:
    """Physical outputs of each main side's LOWEST driver: the woofer of an active main, the full-range driver of a
    passive one. They MUST carry the complementary bass-management high-pass when a local subwoofer is present.
    Read from the saved topology, not from the emitter's preset.
    """
    out: set[int] = set()
    for item in contract.assignments:
        if item.physical_output_index is None:
            continue
        if item.speaker_kind == "subwoofer" or item.speaker_mode == "subwoofer":
            continue
        if LOWEST_DRIVER_ROLE_BY_MAIN_MODE.get(item.speaker_mode) == item.role:
            out.add(int(item.physical_output_index))
    return out


def bass_extension_output_indexes(contract: OutputContract) -> set[int]:
    """The outputs a dynamic bass extension boosts: the subwoofers, else each main side's lowest driver."""
    return subwoofer_output_indexes(contract) or mains_lowest_driver_indexes(contract)


def flat_full_range_outputs(contract: OutputContract) -> frozenset[int]:
    """The physical outputs a flat full-range graph may emit on: the saved ``full_range`` assignments and nothing
    else. The flat renderer's mutes and the flat verifier's demand both read this set, so they cannot disagree.
    """

    return frozenset(
        item.physical_output_index
        for item in contract.assignments
        if item.role == "full_range" and item.physical_output_index is not None
    )


def flat_graph_muted_outputs(contract: OutputContract) -> frozenset[int]:
    """Playback channels a flat graph must hard-mute: every channel the saved topology does not claim as
    ``full_range`` would send full-range program to an output the household never declared.
    ``jasper.active_speaker.graph.proof.flat`` proves the mutes again off the emitted YAML.

    EMPTY where silencing would only disguise a louder failure: **nothing claimed** (runtime selection parks an
    unconfigured speaker), a **roleful/protected** topology (the flat graph is illegal there whatever is muted), and a
    **claim outside the graph** (a mono box on output 3 of a wide DAC: no channel here reaches it, and the unmuted
    graph lets the checker refuse).
    """

    program = frozenset(range(FLAT_PROGRAM_WIDTH))
    claimed = flat_full_range_outputs(contract)
    if contract.requires_roleful_graph or not claimed or not claimed <= program:
        return frozenset()
    return program - claimed
