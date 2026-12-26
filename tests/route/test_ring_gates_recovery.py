# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The ring's wire gates, and the geometry heals the convergence runs."""

from __future__ import annotations

import pytest

from jasper.fanin import ring_header
from jasper.route.ring_readiness import (
    ring_wire_caps_ready,
)

from tests.route.test_fanin_coupling_reconcile import SHIPPED_RING_CONF_D, isolate_base_jasper_env


@pytest.fixture(autouse=True)
def _isolate_base_jasper_env(tmp_path, monkeypatch):
    """The wire format resolves through jasper.env -> fanin.env, so the developer host's
    /etc state must not reach these tests."""
    isolate_base_jasper_env(tmp_path, monkeypatch)


def _wide_wire(monkeypatch):
    """Resolve a wire that renders a conf.d field a pre-ring-v2 ioplug refuses."""
    import jasper.fanin.coupling as fc
    import jasper.active_speaker.graph.ring_wire as ring_wire

    monkeypatch.setattr(
        ring_wire,
        "resolve_ring_wire",
        lambda topology=None: fc.RingWire(
            sample_format="S32_LE",
            ring_a_channels=2,
            ring_b_channels=2,
            period_frames=fc.RING_SLOT_FRAMES,
        ),
    )


def test_caps_gate_is_live_on_an_undeclared_box(monkeypatch, tmp_path):
    """See ADR-0178."""
    import jasper.route.ring_assets as ra

    monkeypatch.setattr(ra, "RING_IOPLUG_PROVENANCE", str(tmp_path / "absent"))
    ok, detail = ring_wire_caps_ready()
    assert ok is False
    assert "no provenance record" in detail
    assert "S32_LE" in detail


def test_caps_gate_refuses_a_wide_wire_with_no_record(monkeypatch, tmp_path):
    import jasper.route.ring_assets as ra

    _wide_wire(monkeypatch)
    monkeypatch.setattr(ra, "RING_IOPLUG_PROVENANCE", str(tmp_path / "absent"))
    ok, detail = ring_wire_caps_ready()
    assert ok is False
    assert "no provenance record" in detail


def _ring_file(path, *, sample_format, n_slots=2, period=128, channels=2):
    """Write a valid ring header (JRIN magic) with the given geometry."""
    import struct

    hdr = bytearray(ring_header._RING_HEADER_BYTES)
    struct.pack_into("<I", hdr, ring_header._RING_OFF_MAGIC, 0x4A52_494E)
    struct.pack_into("<I", hdr, ring_header._RING_OFF_VERSION, 1)
    struct.pack_into("<I", hdr, ring_header._RING_OFF_RATE, 48000)
    struct.pack_into("<I", hdr, ring_header._RING_OFF_CHANNELS, channels)
    struct.pack_into("<I", hdr, ring_header._RING_OFF_SAMPLE_FORMAT, sample_format)
    struct.pack_into("<I", hdr, ring_header._RING_OFF_PERIOD_FRAMES, period)
    struct.pack_into("<I", hdr, ring_header._RING_OFF_N_SLOTS, n_slots)
    path.write_bytes(bytes(hdr) + b"\x00" * 256)
    return path


def _point_ring_files_at(monkeypatch, tmp_path):
    import jasper.route.ring_assets as ra

    ring_a = tmp_path / "program.ring"
    ring_b = tmp_path / "content.ring"
    monkeypatch.setattr(ra, "RING_A_PROGRAM_FILE", str(ring_a))
    monkeypatch.setattr(ra, "RING_B_CONTENT_FILE", str(ring_b))
    monkeypatch.setattr(ra, "RING_CONF_D", str(SHIPPED_RING_CONF_D))
    return ring_a, ring_b


def test_stale_file_guard_deletes_a_format_mismatched_ring(tmp_path, monkeypatch):
    import jasper.route.coupling as cr

    ring_a, ring_b = _point_ring_files_at(monkeypatch, tmp_path)
    # Slots and period MATCH the shipped conf.d; only the format is stale.
    _ring_file(ring_a, sample_format=ring_header.RING_SAMPLE_FORMAT_S16LE)
    _ring_file(ring_b, sample_format=ring_header.RING_SAMPLE_FORMAT_S32LE)

    cr._delete_stale_ring_files("t")

    assert not ring_a.exists(), "a format-stale ring file must be deleted"
    assert ring_b.exists(), "a coherent ring file must be left alone"


def test_topology_read_fails_soft_when_its_module_will_not_import(monkeypatch):
    import sys

    from jasper.route import ring_readiness as rr

    monkeypatch.setitem(sys.modules, "jasper.output.topology", None)

    assert rr.load_topology_for_wire() is None
