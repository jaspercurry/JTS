# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The emitted graph, the ALSA conf, the ioplug and the Rust slot share one ring geometry."""

from __future__ import annotations

import re
from pathlib import Path

import yaml

from jasper.fanin import ring_conf
from jasper.fanin.coupling import (
    DEFAULT_FANIN_RING_SLOTS,
    RING_CAMILLA_CHUNKSIZE,
    RING_CAMILLA_ENABLE_RATE_ADJUST,
    RING_CAMILLA_QUEUELIMIT,
    RING_CAMILLA_TARGET_LEVEL,
    RING_SLOT_FRAMES,
)
from jasper.active_speaker.graph.emit.flat import emit_flat_outputd_cutover_config
from tests.ring_abi import ring_abi

ROOT = Path(__file__).resolve().parents[2]
CONF_D = ROOT / "deploy" / "alsa" / "conf.d" / "60-jts-ring.conf"
IOPLUG_C = ROOT / "c" / "jts-ring-ioplug" / "pcm_jts_ring.c"
RUST_FANIN_CONFIG = ROOT / "rust" / "jasper-fanin" / "src" / "config.rs"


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
    """Does ``path`` spell ``line`` as a WHOLE top-level line?"""
    return line in path.read_text(encoding="utf-8").splitlines()


def _rust_ring_slot_frames() -> int:
    """The slot the crate BOTH daemons link declares, off the generated ABI."""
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
    # On hardware, CamillaDSP v4.1.3 refused a chunk that fills the whole ring.
    assert chunksize < period_frames * n_slots
