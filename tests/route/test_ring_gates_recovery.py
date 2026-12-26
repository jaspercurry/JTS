# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The ring's wire gates, and the geometry heals the convergence runs."""

from __future__ import annotations

import pytest

from jasper.fanin import ring_header
from jasper.route.ring_readiness import (
    ring_edge_width_ready,
    ring_wire_caps_ready,
)

from jasper.fanin.ring_header import (
    RING_SAMPLE_FORMAT_NAMES,
    RING_SAMPLE_FORMAT_S16LE,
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


@pytest.mark.parametrize(
    ("outputd_text", "expected_substrings"),
    [
        pytest.param(
            "JASPER_OUTPUTD_ACTIVE_CHANNELS=6\n",
            ("6 channels", "outputd (Ring B reader)"),
            id="outputd_channels_the_ring_does_not_carry",
        ),
        pytest.param(
            "JASPER_OUTPUTD_ACTIVE_CHANNELS=stereo\n",
            ("outputd (Ring B reader)", "declares no channel count at all"),
            id="outputd_channels_will_not_parse",
        ),
    ],
)
def test_wire_gate_names_the_end_that_disagrees(
    monkeypatch, outputd_text, expected_substrings
):
    import jasper.route.ring_assets as ra

    monkeypatch.setattr(ra, "RING_CONF_D", str(SHIPPED_RING_CONF_D))
    ok, detail = ring_edge_width_ready(
        outputd_text=outputd_text
    )
    assert ok is False
    for substring in expected_substrings:
        assert substring in detail


def test_wire_gate_defers_an_absent_conf_d_to_the_asset_gate(monkeypatch, tmp_path):
    """``ring_assets_ready`` owns the absent conf.d: a second refusal here would bury
    the one that names the fix."""
    import jasper.route.ring_assets as ra

    monkeypatch.setattr(ra, "RING_CONF_D", str(tmp_path / "nope.conf"))
    monkeypatch.setattr(
        ra, "ring_asset_presence", lambda **kw: ra.RingAssetPresence(True, False, True)
    )
    ok, _ = ring_edge_width_ready(outputd_text="")
    assert ok is True


def test_wire_gate_refuses_a_conf_d_that_is_present_but_unreadable(
    monkeypatch, tmp_path
):
    """No other gate refuses a torn conf.d."""
    import jasper.route.ring_assets as ra

    monkeypatch.setattr(ra, "RING_CONF_D", str(tmp_path / "torn.conf"))
    monkeypatch.setattr(
        ra, "ring_asset_presence", lambda **kw: ra.RingAssetPresence(True, True, True)
    )
    ok, detail = ring_edge_width_ready(outputd_text="")
    assert ok is False
    assert "declares no format at all" in detail


def test_wire_gate_refuses_an_indeterminate_channel_count_like_an_indeterminate_format(
    monkeypatch, tmp_path
):
    import jasper.route.ring_assets as ra

    torn = tmp_path / "torn.conf"
    torn.write_text(
        "pcm.jts_ring_capture {\n    period_frames 128\n    n_slots 2\n"
        "    format S16_LE\n    channels 2\n    channels 4\n}\n"
        "pcm.jts_ring_playback {\n    period_frames 128\n    n_slots 2\n}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(ra, "RING_CONF_D", str(torn))
    monkeypatch.setattr(
        ra, "ring_asset_presence", lambda **kw: ra.RingAssetPresence(True, True, True)
    )
    ok, detail = ring_edge_width_ready(outputd_text="")
    assert ok is False
    assert "declares no channel count at all" in detail
    assert "jts_ring_capture" in detail
    # The format axis is fine in this file.
    assert "declares no format at all" not in detail


def test_wire_gate_does_not_invent_a_channels_refusal_for_ends_that_state_none(
    monkeypatch,
):
    """Two ends legitimately state no channel count."""
    import jasper.route.ring_assets as ra

    monkeypatch.setattr(ra, "RING_CONF_D", str(SHIPPED_RING_CONF_D))
    ok, detail = ring_edge_width_ready(outputd_text="")
    assert ok is True, detail


def test_wire_gate_passes_on_the_shipped_wire(monkeypatch):
    import jasper.route.ring_assets as ra

    monkeypatch.setattr(ra, "RING_CONF_D", str(SHIPPED_RING_CONF_D))
    ok, detail = ring_edge_width_ready(outputd_text="")
    assert ok is True, detail
    assert "declaring ends state one ring wire" in detail
    # An unarmed box loads a NON-ring graph, so the graph is not one of the ends.
    assert "fan-in (Ring A writer)" in detail
    assert "outputd (Ring B reader)" in detail
    assert "loaded CamillaDSP graph was NOT one of them" in detail


def _mono_two_way_topology():
    """The jts3 shape: a roleful mono 2-way on a single coherent 8-ch DAC."""
    from tests.active_speaker_fixtures import mono_output_topology

    return mono_output_topology()


def _ring_graph_text(*, device, sample_format, channels=2):
    return (
        "---\n"
        "devices:\n"
        "  samplerate: 48000\n"
        "  chunksize: 128\n"
        "  target_level: 128\n"
        "  capture:\n"
        "    type: Alsa\n"
        "    channels: 2\n"
        '    device: "plug:jasper_capture"\n'
        "    format: S32_LE\n"
        "  playback:\n"
        "    type: Alsa\n"
        f"    channels: {channels}\n"
        f'    device: "{device}"\n'
        f"    format: {sample_format}\n"
    )


def test_wire_gate_refuses_the_jts3_graph_shear_and_names_the_graph_end(
    monkeypatch, tmp_path
):
    """Every env end agrees; only the loaded graph declares another wire."""
    import jasper.route.ring_assets as ra
    from jasper.fanin.coupling import (
        RING_ACTIVE_PLAYBACK_DEVICE,
        RING_WIRE_FORMAT_WIDE,
    )

    monkeypatch.setattr(ra, "RING_CONF_D", str(SHIPPED_RING_CONF_D))
    monkeypatch.setattr(
        "jasper.route.ring_readiness.load_topology_for_wire", _mono_two_way_topology
    )
    config = tmp_path / "active-speaker-baseline.yml"
    config.write_text(
        _ring_graph_text(
            device=RING_ACTIVE_PLAYBACK_DEVICE,
            sample_format=RING_SAMPLE_FORMAT_NAMES[RING_SAMPLE_FORMAT_S16LE],
        ),
        encoding="utf-8",
    )
    statefile = tmp_path / "outputd-statefile.yml"
    statefile.write_text(f"config_path: {config}\n", encoding="utf-8")
    monkeypatch.setenv("JASPER_CAMILLA_STATEFILE", str(statefile))

    # With no snapshot the gate reads the graph itself, as the arm does.
    ok, detail = ring_edge_width_ready(outputd_text="")

    assert ok is False, detail
    assert f"loaded CamillaDSP graph (playback {RING_ACTIVE_PLAYBACK_DEVICE})" in detail
    assert f"declares format {RING_SAMPLE_FORMAT_NAMES[RING_SAMPLE_FORMAT_S16LE]}" in detail
    assert str(config) in detail, "the refusal must name the file to fix"

    # CONTROL: a gate that refused every ring graph would block every legitimate arm.
    config.write_text(
        _ring_graph_text(
            device=RING_ACTIVE_PLAYBACK_DEVICE, sample_format=RING_WIRE_FORMAT_WIDE
        ),
        encoding="utf-8",
    )
    ok, detail = ring_edge_width_ready(outputd_text="")
    assert ok is True, detail
    assert f"loaded CamillaDSP graph (playback {RING_ACTIVE_PLAYBACK_DEVICE})" in detail
    assert "was NOT one of them" not in detail


def test_wire_gate_refuses_a_graph_whose_active_width_is_not_the_resolved_one(
    monkeypatch, tmp_path
):
    import jasper.route.ring_assets as ra
    from jasper.fanin.coupling import (
        RING_ACTIVE_PLAYBACK_DEVICE,
        RING_WIRE_FORMAT_WIDE,
    )

    monkeypatch.setattr(ra, "RING_CONF_D", str(SHIPPED_RING_CONF_D))
    monkeypatch.setattr(
        "jasper.route.ring_readiness.load_topology_for_wire", _mono_two_way_topology
    )
    config = tmp_path / "active-speaker-baseline.yml"
    config.write_text(
        _ring_graph_text(
            device=RING_ACTIVE_PLAYBACK_DEVICE,
            sample_format=RING_WIRE_FORMAT_WIDE,
            channels=4,
        ),
        encoding="utf-8",
    )
    statefile = tmp_path / "outputd-statefile.yml"
    statefile.write_text(f"config_path: {config}\n", encoding="utf-8")
    monkeypatch.setenv("JASPER_CAMILLA_STATEFILE", str(statefile))

    ok, detail = ring_edge_width_ready(outputd_text="")

    assert ok is False, detail
    assert "declares 4 channels, expected 2" in detail
    assert f"loaded CamillaDSP graph (playback {RING_ACTIVE_PLAYBACK_DEVICE})" in detail


def _three_way_topology():
    """A roleful mono 3-WAY: the one shape where the ring widths disagree."""
    from tests.active_speaker_fixtures import mono_output_topology

    return mono_output_topology(mode="active_3_way")


def _stage_graph(monkeypatch, tmp_path, text):
    config = tmp_path / "active-speaker-baseline.yml"
    config.write_text(text, encoding="utf-8")
    statefile = tmp_path / "outputd-statefile.yml"
    statefile.write_text(f"config_path: {config}\n", encoding="utf-8")
    monkeypatch.setenv("JASPER_CAMILLA_STATEFILE", str(statefile))
    return config


def test_wire_gate_holds_the_active_ring_to_its_OWN_width_not_ring_bs(
    monkeypatch, tmp_path
):
    """A two-way speaker cannot tell the two widths apart: both are 2."""
    import jasper.route.ring_assets as ra
    from jasper.fanin.coupling import (
        RING_ACTIVE_PLAYBACK_DEVICE,
        RING_WIRE_FORMAT_WIDE,
    )
    from jasper.active_speaker.graph.ring_wire import resolve_ring_wire

    monkeypatch.setattr(ra, "RING_CONF_D", str(SHIPPED_RING_CONF_D))
    monkeypatch.setattr(
        "jasper.route.ring_readiness.load_topology_for_wire", _three_way_topology
    )

    wire = resolve_ring_wire(_three_way_topology())
    assert wire.ring_active_channels == 3 and wire.ring_b_channels == 2, (
        "this fixture stopped discriminating the two ring widths; the test below "
        "would pass against code reading either one"
    )

    _stage_graph(
        monkeypatch,
        tmp_path,
        _ring_graph_text(
            device=RING_ACTIVE_PLAYBACK_DEVICE,
            sample_format=RING_WIRE_FORMAT_WIDE,
            channels=3,
        ),
    )
    ok, detail = ring_edge_width_ready(outputd_text="")
    assert ok is True, detail

    # Ring B's width is NOT the active ring's.
    _stage_graph(
        monkeypatch,
        tmp_path,
        _ring_graph_text(
            device=RING_ACTIVE_PLAYBACK_DEVICE,
            sample_format=RING_WIRE_FORMAT_WIDE,
            channels=2,
        ),
    )
    ok, detail = ring_edge_width_ready(outputd_text="")
    assert ok is False, detail
    assert "declares 2 channels, expected 3" in detail
    assert f"loaded CamillaDSP graph (playback {RING_ACTIVE_PLAYBACK_DEVICE})" in detail


def test_wire_gate_holds_a_non_ring_graph_to_nothing(monkeypatch, tmp_path):
    import jasper.route.ring_assets as ra

    monkeypatch.setattr(ra, "RING_CONF_D", str(SHIPPED_RING_CONF_D))
    monkeypatch.setattr(
        "jasper.route.ring_readiness.load_topology_for_wire", _mono_two_way_topology
    )
    config = tmp_path / "active-speaker-baseline.yml"
    config.write_text(
        _ring_graph_text(
            device="outputd_active_content_playback", sample_format="S32_LE"
        ),
        encoding="utf-8",
    )
    statefile = tmp_path / "outputd-statefile.yml"
    statefile.write_text(f"config_path: {config}\n", encoding="utf-8")
    monkeypatch.setenv("JASPER_CAMILLA_STATEFILE", str(statefile))

    ok, detail = ring_edge_width_ready(outputd_text="")

    assert ok is True, detail
    assert "it names no ring PCM on either lane" in detail


def test_wire_gate_says_so_when_it_could_not_read_the_graph(monkeypatch, tmp_path):
    """An unreadable graph changes the message, never the verdict."""
    import jasper.route.ring_assets as ra

    monkeypatch.setattr(ra, "RING_CONF_D", str(SHIPPED_RING_CONF_D))
    monkeypatch.setattr(
        "jasper.route.ring_readiness.load_topology_for_wire", _mono_two_way_topology
    )
    statefile = tmp_path / "outputd-statefile.yml"
    statefile.write_text(f"config_path: {tmp_path / 'gone.yml'}\n", encoding="utf-8")
    monkeypatch.setenv("JASPER_CAMILLA_STATEFILE", str(statefile))

    ok, detail = ring_edge_width_ready(outputd_text="")

    assert ok is True, detail
    assert "was NOT one of them" in detail
    assert "is unreadable" in detail


def test_topology_read_fails_soft_when_its_module_will_not_import(monkeypatch):
    import sys

    from jasper.route import ring_readiness as rr

    monkeypatch.setitem(sys.modules, "jasper.output.topology", None)

    assert rr.load_topology_for_wire() is None
