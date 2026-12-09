# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Emitter-config <-> ring-ioplug <-> CamillaDSP negotiation contract.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

from jasper.dsp_control import ring_conf
from jasper.dsp_control.fanin_coupling import (
    DEFAULT_FANIN_RING_SLOTS,
    RING_A_CHANNELS,
    RING_CAMILLA_CHUNKSIZE,
    RING_CAMILLA_ENABLE_RATE_ADJUST,
    RING_CAMILLA_QUEUELIMIT,
    RING_CAMILLA_TARGET_LEVEL,
    RING_SLOT_FRAMES,
)
from tests._ring_negotiation_model import accept, ioplug_constraints, negotiate
from jasper.sound.camilla_yaml import emit_flat_outputd_cutover_config
from tests.ring_abi import ring_abi
from jasper.platform.ring_header import (
    RING_SAMPLE_FORMAT_NAMES,
    RING_SAMPLE_FORMAT_S16LE,
    RING_SAMPLE_FORMAT_S32LE,
)


ROOT = Path(__file__).resolve().parents[1]
CONF_D = ROOT / "deploy" / "alsa" / "conf.d" / "60-jts-ring.conf"
IOPLUG_C = ROOT / "c" / "jts-ring-ioplug" / "pcm_jts_ring.c"
RUST_FANIN_CONFIG = ROOT / "rust" / "jasper-fanin" / "src" / "config.rs"
CAMILLADSP_TAG = "v4.1.3"
CAMILLADSP_COMMIT = "05e9cfc"


def _flat_ring_devices() -> dict:
    # The flat startup graph IS the ring graph now (ADR-0100): its `shm_ring`
    # sibling collapsed into it when the ring became the only transport.
    return yaml.safe_load(emit_flat_outputd_cutover_config())["devices"]


def _ioplug_default_period_frames() -> int:
    """The ioplug's compiled default period (JTS_RING_DEFAULT_PERIOD)."""
    m = re.search(
        r"#define\s+JTS_RING_DEFAULT_PERIOD\s+(\d+)",
        IOPLUG_C.read_text(encoding="utf-8"),
    )
    assert m is not None, "JTS_RING_DEFAULT_PERIOD must be defined in the ioplug"
    return int(m.group(1))


def _rust_declares_line(path: Path, line: str) -> bool:
    """Does ``path`` spell ``line`` as a WHOLE top-level line?
    """
    return line in path.read_text(encoding="utf-8").splitlines()


def _rust_ring_slot_frames() -> int:
    """The slot the crate BOTH daemons link declares, off the generated ABI.
    """
    return ring_abi()["ring_slot_frames"]


def test_ring_a_default_slots_match_conf_d_and_ioplug_period():
    period_frames = ring_conf.ring_conf_period_frames(str(CONF_D))
    n_slots = ring_conf.ring_conf_n_slots(ring_conf.RING_A_CONF_PCM, str(CONF_D))

    assert period_frames == _ioplug_default_period_frames() == RING_SLOT_FRAMES
    assert _rust_ring_slot_frames() == RING_SLOT_FRAMES
    # fan-in must READ that declaration rather than re-spell it; a second
    # literal here is what this pin exists to keep out.
    assert _rust_declares_line(
        RUST_FANIN_CONFIG, "pub use jasper_ring::RING_SLOT_FRAMES;"
    ), "rust/jasper-fanin/src/config.rs must re-export jasper_ring::RING_SLOT_FRAMES"
    assert n_slots == DEFAULT_FANIN_RING_SLOTS == 4
    assert n_slots * period_frames == 512


def test_ioplug_constraint_space_derives_from_product_constants():
    space = ioplug_constraints()

    assert space.ok
    assert space.period_frames == RING_SLOT_FRAMES
    assert space.periods == DEFAULT_FANIN_RING_SLOTS
    assert space.buffer_frames == RING_SLOT_FRAMES * DEFAULT_FANIN_RING_SLOTS


def test_ioplug_pinned_period_bytes_scale_with_the_wire_not_only_the_frames():
    """The pinned quantity is BYTES, so the wire is a factor in it.
    """

    narrow = ioplug_constraints()
    wide = ioplug_constraints(sample_format=RING_SAMPLE_FORMAT_NAMES[RING_SAMPLE_FORMAT_S32LE])
    eight_channel = ioplug_constraints(channels=8)

    # The frame view is identical across all three — that is the point.
    assert narrow.period_frames == wide.period_frames == RING_SLOT_FRAMES
    assert eight_channel.period_frames == RING_SLOT_FRAMES
    assert narrow.buffer_frames == wide.buffer_frames == eight_channel.buffer_frames

    # The byte view is not. S16_LE is 2 bytes per sample, S32_LE is 4.
    assert narrow.sample_format == RING_SAMPLE_FORMAT_NAMES[RING_SAMPLE_FORMAT_S16LE]
    assert narrow.channels == wide.channels == RING_A_CHANNELS
    assert narrow.period_bytes == RING_SLOT_FRAMES * RING_A_CHANNELS * 2
    assert wide.period_bytes == RING_SLOT_FRAMES * RING_A_CHANNELS * 4
    assert wide.period_bytes == 2 * narrow.period_bytes
    assert eight_channel.period_bytes == RING_SLOT_FRAMES * 8 * 2
    assert eight_channel.period_bytes == 4 * narrow.period_bytes

    # The buffer carries the same wire: PERIODS slots of PERIOD_BYTES.
    assert narrow.buffer_bytes == narrow.period_bytes * DEFAULT_FANIN_RING_SLOTS
    assert wide.buffer_bytes == 2 * narrow.buffer_bytes

    # The generic model defaults mirror the C ioplug, not the program wire.
    assert narrow.ok
    assert narrow == ioplug_constraints(
        sample_format=RING_SAMPLE_FORMAT_NAMES[RING_SAMPLE_FORMAT_S16LE], channels=RING_A_CHANNELS
    )


def test_ioplug_space_refuses_a_wire_it_cannot_size():
    """A format outside the ring's two has no PERIOD_BYTES, so the space is not ok.
    """

    unsizeable = ioplug_constraints(sample_format="S24_3LE")

    assert not unsizeable.ok
    assert unsizeable.bytes_per_frame == 0
    assert "S24_3LE" in unsizeable.invalid_reason()

    no_channels = ioplug_constraints(channels=0)

    assert not no_channels.ok
    assert "channels must be > 0" in no_channels.invalid_reason()


def test_camilla_request_is_documented_but_negotiated_outcome_is_fixed():
    """CamillaDSP's request formula is not what drives the asserted outcome.
    """

    outcome = negotiate(chunksize=RING_CAMILLA_CHUNKSIZE)

    assert outcome.requested_buffer_frames >= outcome.negotiated_buffer_frames
    assert outcome.negotiated_buffer_frames == RING_SLOT_FRAMES * DEFAULT_FANIN_RING_SLOTS
    assert outcome.requested_period_frames == outcome.negotiated_buffer_frames // 8
    assert outcome.negotiated_period_frames == RING_SLOT_FRAMES


def test_ring_coupled_camilla_emitter_matches_shipped_ring_geometry():
    devices = _flat_ring_devices()
    chunksize = devices["chunksize"]
    target_level = devices["target_level"]
    queuelimit = devices["queuelimit"]
    enable_rate_adjust = devices["enable_rate_adjust"]
    period_frames = ring_conf.ring_conf_period_frames(str(CONF_D))
    n_slots = ring_conf.ring_conf_n_slots(ring_conf.RING_A_CONF_PCM, str(CONF_D))

    assert chunksize == RING_CAMILLA_CHUNKSIZE == 128
    assert target_level == RING_CAMILLA_TARGET_LEVEL == 128
    assert queuelimit == RING_CAMILLA_QUEUELIMIT == 1
    assert enable_rate_adjust is RING_CAMILLA_ENABLE_RATE_ADJUST is False
    assert period_frames == RING_SLOT_FRAMES
    assert n_slots == DEFAULT_FANIN_RING_SLOTS

    outcome = negotiate(chunksize=chunksize, slot_frames=period_frames, n_slots=n_slots)
    ok, reason = accept(outcome, chunk=chunksize, target_level=target_level)
    assert ok, reason


@pytest.mark.parametrize(
    ("n_slots", "chunk", "target_level", "accepted", "reason_fragment"),
    [
        pytest.param(
            8,
            256,
            1536,
            True,
            "accepted",
            id="8-slot chunk-256 target-1536 deployed-day-anchor",
        ),
        pytest.param(
            DEFAULT_FANIN_RING_SLOTS,
            RING_CAMILLA_CHUNKSIZE,
            RING_CAMILLA_TARGET_LEVEL,
            True,
            "accepted",
            id="4-slot chunk-128 product-path-anchor",
        ),
        pytest.param(
            # Fixed historical anchor, not the product default (#4124 widened
            # the shipped ring to 4 slots): the pairing this case exists to
            # reject — one chunk consuming the entire buffer — only recurs at
            # the OLD 2-slot depth.
            2,
            256,
            RING_CAMILLA_TARGET_LEVEL,
            False,
            "chunk == entire buffer",
            id="2-slot chunk-256 zero-headroom-rejected-anchor",
        ),
    ],
)
def test_camilladsp_ioplug_acceptance_hardware_anchors(
    n_slots: int,
    chunk: int,
    target_level: int,
    accepted: bool,
    reason_fragment: str,
) -> None:
    """Validate the source-derived model against the three on-hardware anchors.
    """

    assert CAMILLADSP_TAG == "v4.1.3"
    assert CAMILLADSP_COMMIT == "05e9cfc"

    outcome = negotiate(chunksize=chunk, n_slots=n_slots)
    ok, reason = accept(outcome, chunk=chunk, target_level=target_level)

    assert ok is accepted
    assert reason_fragment in reason
