# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The named parks of the one-audio-transport rule: which park a box is in.

Ring eligibility is read from ``jasper.active_speaker.output_contract``, never
re-derived here. Topology and env are re-read per call, never from
``os.environ``: jasper-control does not restart when a bond forms or
``outputd.env`` changes. See ADR-0100, ADR-0178 and ADR-0187; the three
non-park signals are ADR-0184 and ADR-0189.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Mapping

from ..output.dac import by_id as _dac_by_id, output_identity_id
from jasper.platform.env_load import outputd_reconciled_env
from jasper.output.classify import load_state as _load_output_hardware_state
from jasper.output.topology_store import load_output_topology_strict

if TYPE_CHECKING:
    from jasper.output.topology import OutputTopology

#: Park class tokens, matched by tests and by the web surface. See ADR-0178.
PARK_MONO_FULL_RANGE = "mono_full_range"
PARK_ROLEFUL_ACTIVE_ENDPOINT_UNCONVERGED = "roleful_active_endpoint_unconverged"

#: The tracked rebuild issue. ``roleful_active_endpoint_unconverged`` has none:
#: it needs no rebuild, only the remedy below.
ISSUE_MONO_ON_RING = "#3117"

#: The operator remedy for an unconverged ACTIVE endpoint. Both steps:
#: ``baseline-reemit --endpoint ring`` moves the graph, but the endpoint marker
#: this park reads has one writer, ``jasper-audio-hardware-reconcile``, which
#: derives it from that graph. The first step alone leaves the park standing.
#: The doctor's content transport coherence check adds its own third step.
ACTIVE_ENDPOINT_REMEDY = (
    "sudo /opt/jasper/.venv/bin/jasper-active-speaker baseline-reemit "
    "--endpoint ring && sudo systemctl start jasper-audio-hardware-reconcile"
)

#: No registry DAC was observed, so neither remedy step has anything to drive
#: (#2575).
NO_RECOGNIZED_DAC_REMEDY = "no recognized DAC; the remedy cannot converge"

#: The layout belongs to another DAC, so the lane stays disarmed (ADR-0508).
#: Reset, not save: a save keeps the hardware the stored layout names.
SAVED_DAC_NOT_ATTACHED_REMEDY = (
    "connect the DAC that the speaker layout was saved for, or reset the "
    "speaker setup at /sound/speaker/ and save a layout for the attached DAC"
)

#: Display name of the jasper-doctor check for an I2S box whose dtoverlay line
#: is missing from config.txt. Owned here because the control layer must not
#: import the cli layer.
I2S_DAC_OVERLAY_CHECK_NAME = "I2S DAC overlay persists"


def active_endpoint_remedy(topology: "OutputTopology") -> str:
    """The remedy for :data:`PARK_ROLEFUL_ACTIVE_ENDPOINT_UNCONVERGED`.

    Asks whether the DAC is *recognized* (``observed_profile_id``), never whether
    it is *driven* (``ready`` with a selected card): a recognized DAC that is not
    ready yet keeps the normal remedy. So does a missing record; only a record
    that positively names no DAC, or not the saved one, swaps the text.
    """
    state = _load_output_hardware_state()
    if state is None:
        return ACTIVE_ENDPOINT_REMEDY
    observed, saved = state.observed_profile_id, topology.hardware.device_id
    if observed is not None:
        if output_identity_id(observed) == output_identity_id(saved):
            return ACTIVE_ENDPOINT_REMEDY
        return SAVED_DAC_NOT_ATTACHED_REMEDY

    profile = _dac_by_id(saved)
    if profile is not None and profile.connection == "i2s":
        return (
            f"{NO_RECOGNIZED_DAC_REMEDY} — see jasper-doctor's "
            f'"{I2S_DAC_OVERLAY_CHECK_NAME}" check'
        )
    return NO_RECOGNIZED_DAC_REMEDY


@dataclass(frozen=True)
class TransportPark:

    park_class: str
    issue: str | None
    remedy: str | None
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "park_class": self.park_class,
            "issue": self.issue,
            "remedy": self.remedy,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class _Assessment:
    """One pass over the topology and env. The last three fields are operator
    signals: not a park, not a household claim."""

    parks: tuple[TransportPark, ...]
    #: Configured, yet no ring geometry of either kind resolved.
    ring_unresolved: bool
    #: The wide ring resolves a width, nothing has armed the endpoint that would
    #: carry it, and no park class covers the gap (ADR-0184).
    unproven_endpoint: bool
    #: Why the loaded graph is not at the endpoint its ARMED marker claims, or
    #: ``None``. See :func:`_endpoint_graph_refusal`.
    converge_refused: str | None
    #: A width resolves, the marker IS armed, and the layout declares no
    #: active-crossover mode (ADR-0189).
    endpoint_armed_without_active_modes: bool


def _endpoint_graph_refusal() -> str | None:
    """Why the loaded graph is not at the endpoint its marker claims, or ``None``.

    The shape the named classes and ADR-0184's seam all miss: a box the ring can
    serve, whose endpoint marker is armed, whose program was never moved onto
    that endpoint. :mod:`jasper.control.fanin_converge` refuses such a box on
    every unattended pass and leaves it as it found it. Not a park class: the
    graph already loaded keeps running, so "this box emits nothing" would be
    false.

    Answers only when it positively read a graph: an unreadable one is unknown,
    not a refusal.
    """
    from ..route.ring_readiness import (  # lazy: import cost, ring_readiness stays out of jasper-doctor; test patch boundary (tests/test_transport_eligibility.py)
        graph_at_active_ring_endpoint,
        read_loaded_camilla_graph,
    )

    try:
        graph = read_loaded_camilla_graph()
        if graph.note:
            return None
        converged, detail = graph_at_active_ring_endpoint(graph)
    except Exception:  # noqa: BLE001 - an optional signal must not mask the parks
        return None
    if converged:
        return None
    return (
        "outputd's active-ring endpoint marker is armed, but the loaded "
        f"CamillaDSP graph is not at that endpoint ({detail}), so the converge "
        "pass refuses every time and leaves the box as it found it"
    )


def _assess(
    topology: "OutputTopology | None",
    env: Mapping[str, str] | None,
) -> _Assessment:
    from ..active_speaker.output_contract import (  # lazy: import cost
        CONTRACT_NORMAL_MONO_FULL_RANGE,
        active_ring_channels_for_topology,
        classify_output_contract,
        ring_channels_for_topology,
    )
    from jasper.fanin.coupling import (  # lazy: test patch boundary (tests/test_ring_active_endpoint.py)
        ring_active_endpoint_armed,
    )

    if topology is None:
        # STRICT, not the fail-soft loader: that one degrades a corrupt or
        # unreadable topology to an empty draft, which would report the box as
        # healthy. A missing file is still an empty draft: a fresh box must not
        # park.
        topology = load_output_topology_strict()
    if env is None:
        env = outputd_reconciled_env(require_readable=True)

    contract = classify_output_contract(topology)
    stereo_ring = ring_channels_for_topology(topology)
    active_ring = active_ring_channels_for_topology(topology)
    ring_unresolved = bool(
        contract.topology_configured and stereo_ring is None and active_ring is None
    )

    parks: list[TransportPark] = []

    if ring_unresolved:
        # A shape with no name here is disclosed as unclassified rather than
        # reported servable.
        if contract.classification == CONTRACT_NORMAL_MONO_FULL_RANGE:
            parks.append(
                TransportPark(
                    park_class=PARK_MONO_FULL_RANGE,
                    issue=ISSUE_MONO_ON_RING,
                    remedy=None,
                    detail=(
                        "this box declares a 1-channel full-range layout, "
                        "and its contract carries issues that keep it from "
                        "resolving the 2-channel ring a clean mono box rides"
                    ),
                )
            )

    endpoint_armed = ring_active_endpoint_armed(env)

    # ACTIVE-CROSSOVER boxes only. `requires_roleful_graph` is also True for a
    # passive stereo box that merely adds a subwoofer or a protected output, and
    # those have no active-speaker baseline to re-emit: the remedy could not run.
    if active_ring is not None and contract.active_modes and not endpoint_armed:
        parks.append(
            TransportPark(
                park_class=PARK_ROLEFUL_ACTIVE_ENDPOINT_UNCONVERGED,
                issue=None,
                remedy=active_endpoint_remedy(topology),
                detail=(
                    f"this active-crossover box resolves a {active_ring}-channel "
                    "ACTIVE ring, but its endpoint marker has not converged onto "
                    "it, so nothing carries the post-crossover program"
                ),
            )
        )

    # The complement of the class above (`active_modes` inverted), so the two can
    # never both describe one box.
    unproven_endpoint = bool(
        active_ring is not None and not contract.active_modes and not endpoint_armed
    )

    # Only an armed marker on an active-crossover box reads the graph; any other
    # box pays nothing for this.
    converge_refused = (
        _endpoint_graph_refusal()
        if active_ring is not None and contract.active_modes and endpoint_armed
        else None
    )

    # The marker's writer arms it for an accepted active-speaker graph, so on a
    # box with no active mode it means reconfiguration lag (the hardware
    # reconciler disarms on its next pass) or a genuine mismatch (ADR-0189).
    endpoint_armed_without_active_modes = bool(
        active_ring is not None
        and not contract.active_modes
        and endpoint_armed
    )

    return _Assessment(
        parks=tuple(parks),
        ring_unresolved=ring_unresolved,
        unproven_endpoint=unproven_endpoint,
        converge_refused=converge_refused,
        endpoint_armed_without_active_modes=endpoint_armed_without_active_modes,
    )


def snapshot(
    topology: "OutputTopology | None" = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Fail-soft park verdict for jasper-doctor, ``/system/snapshot`` and the
    audio card. Never raises.

    Shapes, discriminated by ``status``:

    ``{"status": "ok", "parked": False, "parks": []}``
        The ring resolves a geometry for this box, or it is not configured yet.

    ``{"status": "parked", "parked": True, "parks": [...]}``
        No ring serves this box: it emits NOTHING. Loud on every surface.

    ``{"status": "unclassified", "parked": False, "parks": []}``
        Configured, no ring geometry of either kind, and no class names it (a
        layout with an unassigned lane, say). Not a park class and not a
        household incident; it refuses to claim that the ring serves this box.

    ``{"status": "unavailable", "parked": False, "parks": [], "error": ...}``
        Topology or env could not be read, reported apart from a healthy box.

    ``unproven_endpoint``, ``converge_refused`` and
    ``endpoint_armed_without_active_modes`` (see :class:`_Assessment`) are always
    present beside ``status``. They change no status and never reach the
    household card; each is ``False``/``None`` when it cannot be assessed.
    """
    try:
        assessment = _assess(topology, env)
    except Exception as exc:  # noqa: BLE001 - a park reader must not raise here
        return {
            "status": "unavailable",
            "parked": False,
            "parks": [],
            "unproven_endpoint": False,
            "converge_refused": None,
            "endpoint_armed_without_active_modes": False,
            "error": str(exc),
        }

    parks = assessment.parks
    if parks:
        status = "parked"
    elif assessment.ring_unresolved:
        status = "unclassified"
    else:
        status = "ok"

    return {
        "status": status,
        "parked": status == "parked",
        "parks": [park.to_dict() for park in parks],
        "unproven_endpoint": assessment.unproven_endpoint,
        "converge_refused": assessment.converge_refused,
        "endpoint_armed_without_active_modes": (
            assessment.endpoint_armed_without_active_modes
        ),
    }
