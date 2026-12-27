# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Ring (shm_ring) wire agreement + statefile seeding (P2)."""

from __future__ import annotations

from pathlib import Path

from jasper.active_speaker.graph.output_contract import RING_STEREO_PROGRAM_CHANNELS
from jasper.active_speaker.tune.apply.select import safe_graph_for_current_topology
from jasper.active_speaker.graph.emit.flat import emit_flat_outputd_cutover_config

from tests.active_speaker_fixtures import _active_topology, _full_range_stereo, _subwoofer_topology


def test_ring_stereo_program_channels_agrees_with_the_ring_a_declaration():
    """One number, reached from the topology side and from the wire side."""
    from jasper.fanin.coupling import RING_A_CHANNELS

    assert RING_STEREO_PROGRAM_CHANNELS == RING_A_CHANNELS


# --- statefile seeding has ONE flat graph -----------------------------------


def test_the_one_flat_graph_is_seeded(tmp_path: Path):
    """ADR-0100: the flat startup graph IS the ring graph."""
    flat = tmp_path / "outputd-cutover.yml"
    flat.write_text(emit_flat_outputd_cutover_config())

    decision = safe_graph_for_current_topology(
        _full_range_stereo(),
        flat_config_path=flat,
    )
    assert decision.status == "select_flat", decision.reason
    assert decision.selected_config_path == str(flat)


def _render_names(tmp_path: Path, topology) -> set[str]:
    from jasper.active_speaker.graph.emit.flat import render_flat_cutover_config

    out = tmp_path / "camilladsp"
    out.mkdir(parents=True)
    render_flat_cutover_config(config_dir=out, topology=topology)
    return {p.name for p in out.iterdir()}


def test_the_flat_cutover_renders_on_every_topology(tmp_path: Path):
    """One file, rendered whatever the topology — its surplus channels are hard
    muted by the emitter rather than the file being withheld."""
    for factory in (
        _full_range_stereo,
        lambda: _active_topology("stereo", "active_2_way"),
        _subwoofer_topology,
    ):
        names = _render_names(tmp_path / str(id(factory)), factory())
        assert names == {"outputd-cutover.yml"}
