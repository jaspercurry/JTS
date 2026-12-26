# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""fan-in → CamillaDSP coupling vocabulary (ring devices, wire, emit kwargs).

One transport, ``shm_ring``: fan-in writes Ring A (program.ring) and CamillaDSP
captures it as ``jts_ring_capture``. CamillaDSP writes to Ring B, or to the ACTIVE
ring on an armed box with driver roles. A topology that the ring cannot serve parks
(:mod:`jasper.control.transport_eligibility`). See ADR-0100.

Keep the imports cheap: socket-activated web pages load this module.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Final, TypedDict, cast

from jasper.platform.env_file import read_value

COUPLING_SHM_RING = "shm_ring"

# ``RING_PATH`` in ``rust/jasper-fanin/src/config.rs``.
DEFAULT_FANIN_RING_PATH = "/dev/shm/jts-ring/program.ring"
# ``RING_SLOT_FRAMES`` and ``PROGRAM_RING_SLOTS`` in ``rust/jasper-ring/src/layout.rs``;
# the Pi cannot read that crate's ``layout.json``.
RING_SLOT_FRAMES = 128
DEFAULT_FANIN_RING_SLOTS = 4


RING_CAMILLA_CHUNKSIZE = 128
RING_CAMILLA_TARGET_LEVEL = 128
RING_CAMILLA_QUEUELIMIT = 1
RING_CAMILLA_ENABLE_RATE_ADJUST = False


class RingCamillaGeometry(TypedDict):

    chunksize: int
    target_level: int
    queuelimit: int
    enable_rate_adjust: bool


# Certified together: chunk 128 is one ring slot, queuelimit 1 makes the slot
# handshake blocking, and that leaves rate_adjust nothing to steer.
RING_CAMILLA_GEOMETRY: Final[RingCamillaGeometry] = cast(
    RingCamillaGeometry,
    MappingProxyType(
        {
            "chunksize": RING_CAMILLA_CHUNKSIZE,
            "target_level": RING_CAMILLA_TARGET_LEVEL,
            "queuelimit": RING_CAMILLA_QUEUELIMIT,
            "enable_rate_adjust": RING_CAMILLA_ENABLE_RATE_ADJUST,
        }
    ),
)

# Defined in ``deploy/alsa/conf.d/60-jts-ring.conf``.
RING_CAPTURE_DEVICE = "jts_ring_capture"

RING_WIRE_FORMAT_WIDE = "S32_LE"

# ``CHANNELS`` in ``rust/jasper-pcm/src/lib.rs``.
RING_A_CHANNELS = 2

OUTPUTD_RING_PATH_ENV_VAR = "JASPER_OUTPUTD_SHM_RING_PATH"
DEFAULT_OUTPUTD_RING_PATH = "/dev/shm/jts-ring/content.ring"
# ``jasper_ring::RING_SLOTS`` (rust/jasper-ring/src/layout.rs).
DEFAULT_OUTPUTD_RING_SLOTS = 2

# Wide: the one quantization of the output is at the DAC, at the width it declares.
DEFAULT_PLAYBACK_FORMAT = "S32_LE"

RING_PLAYBACK_DEVICE = "jts_ring_playback"

# The program after the crossover, one channel for each driver. The width cannot tell
# it from Ring B: a two-way box has 2 channels on both.
#
# ``forbidden_playback_token`` (:mod:`jasper.active_speaker.graph.emit`) is a
# SUBSTRING test that includes Ring B's name, so ``jts_ring_playback_active`` would
# block every active graph.
RING_ACTIVE_PLAYBACK_DEVICE = "jts_ring_active_playback"
DEFAULT_OUTPUTD_ACTIVE_RING_PATH = "/dev/shm/jts-ring/active-content.ring"

# Written together with ``JASPER_OUTPUTD_ACTIVE_LANE``. outputd refuses to start on the
# marker without the lane, and on a ring path that does not agree with the marker.
OUTPUTD_RING_ACTIVE_ENDPOINT_ENV_VAR = "JASPER_OUTPUTD_RING_ACTIVE_ENDPOINT"


# Selected on the endpoint MARKER, not on the observed ``camilla_playback_device``:
# :func:`jasper.route.transport_coherence.transport_coherence_errors` compares the two.
TRANSPORT_SHM_RING_ACTIVE = "shm_ring_active"
# A bonded member: outputd reads the dac-content RETURN ring and no post-DSP ring.
# Ring A is still live.
TRANSPORT_DAC_CONTENT_RING = "dac_content_ring"
TRANSPORT_SHAPES = frozenset(
    (
        COUPLING_SHM_RING,
        TRANSPORT_SHM_RING_ACTIVE,
        TRANSPORT_DAC_CONTENT_RING,
    )
)
# The shapes whose post-DSP hop CamillaDSP drives.
RING_TRANSPORT_SHAPES = frozenset((COUPLING_SHM_RING, TRANSPORT_SHM_RING_ACTIVE))


@dataclass(frozen=True)
class TransportTopology:
    name: str
    fanin_to_camilla: Mapping[str, Any]
    camilla_to_outputd: Mapping[str, Any]
    camilla: Mapping[str, Any]
    outputd_content_source: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "fanin_to_camilla": dict(self.fanin_to_camilla),
            "camilla_to_outputd": dict(self.camilla_to_outputd),
            "camilla": dict(self.camilla),
            "outputd_content_source": self.outputd_content_source,
        }


def ring_active_endpoint_armed(env: "Mapping[str, str] | None" = None) -> bool:
    """Is outputd's content endpoint armed as the ACTIVE ring?

    ``None`` reads ``outputd.env`` from disk: the callers do not load it and outlive a
    reconcile, so their ``os.environ`` cannot answer. An unreadable file means no.
    """
    if env is None:
        from jasper.platform.env_load import OUTPUTD_ENV_PATH  # lazy: read at call time

        try:
            with open(OUTPUTD_ENV_PATH, encoding="utf-8") as fh:
                raw = read_value(fh.read(), OUTPUTD_RING_ACTIVE_ENDPOINT_ENV_VAR)
        except OSError:
            return False
    else:
        raw = env.get(OUTPUTD_RING_ACTIVE_ENDPOINT_ENV_VAR)
    return switch_is_on(raw)


def switch_is_on(raw: "str | None") -> bool:
    return (raw or "").strip().lower() in SWITCH_ON_WORDS


#: The on-words of both Rust daemons' ``env_switch`` (``rust/jasper-env/src/lib.rs``).
SWITCH_ON_WORDS = frozenset(("1", "true", "yes", "on", "enabled"))

#: On or off, never a path: outputd has the path compiled in
#: (:data:`jasper.route.dac_content_ring.DAC_CONTENT_RING_FILE`).
DAC_CONTENT_LANE_ENV = "JASPER_OUTPUTD_DAC_CONTENT_LANE"


@dataclass(frozen=True)
class RingWire:
    """The geometry that each end of the rings must declare; an attach compares it
    field by field. The depth is not here: it is compiled (:data:`RING_N_SLOTS`).

    ``ring_active_channels`` is None on a box without an active ring.
    """

    sample_format: str
    ring_a_channels: int
    ring_b_channels: int
    period_frames: int
    ring_active_channels: int | None = None


RING_PCM_DEVICES = (
    RING_CAPTURE_DEVICE,
    RING_PLAYBACK_DEVICE,
    RING_ACTIVE_PLAYBACK_DEVICE,
)

#: The compiled depth of each ring, by the ALSA PCM that attaches to it.
RING_N_SLOTS: Final[Mapping[str, int]] = MappingProxyType({
    RING_CAPTURE_DEVICE: DEFAULT_FANIN_RING_SLOTS,
    RING_PLAYBACK_DEVICE: DEFAULT_OUTPUTD_RING_SLOTS,
    RING_ACTIVE_PLAYBACK_DEVICE: DEFAULT_OUTPUTD_RING_SLOTS,
})


def ring_capacity_frames(pcm: str) -> int:
    """The ALSA buffer size of the ring PCM. A CamillaDSP ``chunksize`` must not be
    larger: CamillaDSP sets ``avail_min`` to it, and ALSA refuses that."""
    return RING_SLOT_FRAMES * RING_N_SLOTS[pcm]


def dac_content_lane_marker_armed(env: "Mapping[str, str]") -> bool:
    """Does outputd read the bonded RETURN ring, and no other?

    ``env`` is the merged :func:`jasper.platform.env_load.outputd_reconciled_env`: the
    marker is in ``grouping-outputd.env``.
    """
    return switch_is_on(env.get(DAC_CONTENT_LANE_ENV))


def resolve_outputd_ring_path(raw_path: str | None) -> str:
    if raw_path is None:
        return DEFAULT_OUTPUTD_RING_PATH
    value = raw_path.strip()
    return value or DEFAULT_OUTPUTD_RING_PATH


def outputd_ring_path_for(armed: bool) -> str:
    """outputd exits 78 on any other pair of marker and path, so write both together."""
    return DEFAULT_OUTPUTD_ACTIVE_RING_PATH if armed else DEFAULT_OUTPUTD_RING_PATH


CAPTURE_HALF_KEYS = ("capture_device", "capture_format")


def capture_half(kwargs: Mapping[str, object]) -> dict[str, object]:
    """Keep only :data:`CAPTURE_HALF_KEYS`, for an emit whose sink is already
    owned; see :func:`jasper.active_speaker.graph.ring_wire.capture_kwargs_for_coupling`."""
    return {key: value for key, value in kwargs.items() if key in CAPTURE_HALF_KEYS}
