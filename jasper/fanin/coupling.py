# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""fan-in → CamillaDSP coupling vocabulary (ring devices, wire, emit kwargs).

The single source of truth for HOW fan-in's summed program reaches CamillaDSP's
capture. ONE transport, ``shm_ring``: fan-in writes Ring A (program.ring), which
CamillaDSP captures via ``jts_ring_capture``; CamillaDSP writes its post-DSP
program to Ring B, or to the ACTIVE ring on an armed roleful box. A topology the
ring cannot serve parks under its own name
(:mod:`jasper.control.transport_eligibility`); it never falls back. See ADR-0100.

Import-cheap on purpose: socket-activated web surfaces and the config emitters
resolve the ring without pulling in NumPy/SciPy.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Final, TypedDict, cast

from jasper.platform.env_file import read_value

COUPLING_SHM_RING = "shm_ring"

# The Rust daemon (``rust/jasper-fanin/src/config.rs``) spells both defaults as
# its own literals. The slot count must also match ``n_slots`` in the ioplug
# conf.d; the ring header check at attach refuses a disagreement.
RING_PATH_ENV_VAR = "JASPER_FANIN_RING_PATH"
DEFAULT_FANIN_RING_PATH = "/dev/shm/jts-ring/program.ring"
RING_SLOTS_ENV_VAR = "JASPER_FANIN_RING_SLOTS"
# Ring slot size in frames, compile-time on every other end too:
# rust/jasper-ring/src/layout.rs RING_SLOT_FRAMES and c/jts-ring-ioplug/
# pcm_jts_ring.c JTS_RING_DEFAULT_PERIOD.
RING_SLOT_FRAMES = 128
# 4 slots (512 frames ~= 10.7 ms): at 2 slots jts4 measured full_waits on nearly
# every period and ~120 CamillaDSP short-read WARNs/hour, producer and consumer
# in lockstep (#4124).
DEFAULT_FANIN_RING_SLOTS = 4


def ring_capacity_frames(pcm: str) -> int:
    """Frames the named ring PCM holds — the ALSA buffer size its ioplug reports.

    The bound a CamillaDSP ``chunksize`` crossing that PCM has to clear:
    CamillaDSP sets ``avail_min`` to its chunk, and ALSA refuses an ``avail_min``
    larger than the device's buffer. A property of the TRANSPORT, not of the
    fitted DAC. Not env-derived: the ioplug takes its slot count from the conf.d
    block, and a disagreeing pair fails the attach rather than resizing anything.
    """
    if pcm == RING_CAPTURE_DEVICE:
        slots = DEFAULT_FANIN_RING_SLOTS
    elif pcm in (RING_PLAYBACK_DEVICE, RING_ACTIVE_PLAYBACK_DEVICE):
        slots = DEFAULT_OUTPUTD_RING_SLOTS
    else:
        raise ValueError(f"{pcm!r} is not a ring PCM (see RING_PCM_DEVICES)")
    return RING_SLOT_FRAMES * slots


RING_CAMILLA_CHUNKSIZE = 128
RING_CAMILLA_TARGET_LEVEL = 128
RING_CAMILLA_QUEUELIMIT = 1
RING_CAMILLA_ENABLE_RATE_ADJUST = False


class RingCamillaGeometry(TypedDict):

    chunksize: int
    target_level: int
    queuelimit: int
    enable_rate_adjust: bool


# The one geometry of every ring-ended graph. Certified together: chunk 128 is
# one ring slot, queuelimit 1 makes the slot handshake blocking, and rate_adjust
# is off because that leaves the rate controller nothing to steer.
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

# Ring A's CAPTURE end, named by the ioplug conf.d block
# (``deploy/alsa/conf.d/60-jts-ring.conf``).
RING_CAPTURE_DEVICE = "jts_ring_capture"

RING_WIRE_FORMAT_WIDE = "S32_LE"

# fan-in's mixer is stereo and not configurable (``rust/jasper-pcm/src/lib.rs``
# ``CHANNELS``), so Ring A is 2 on every box — unlike Ring B's, this is not a
# per-topology axis.
RING_A_CHANNELS = 2

# Ring B: CamillaDSP writes its post-DSP stereo program to content.ring via the
# ``jts_ring_playback`` ioplug; jasper-outputd reads one slot per DAC period.
OUTPUTD_RING_PATH_ENV_VAR = "JASPER_OUTPUTD_SHM_RING_PATH"
DEFAULT_OUTPUTD_RING_PATH = "/dev/shm/jts-ring/content.ring"
# NOT env-derived: outputd's reader takes its depth from its compiled-in
# ``jasper_ring::RING_SLOTS`` (rust/jasper-ring/src/layout.rs), so this literal
# must track that constant.
DEFAULT_OUTPUTD_RING_SLOTS = 2

# Wide, so CamillaDSP's float math stays wide all the way to outputd's i32
# program spine and the ONE deliberate output quantization happens at the DAC
# edge, at the DAC's own declared width.
DEFAULT_PLAYBACK_FORMAT = "S32_LE"

# The layout's accept-set (``jasper_ring::Geometry::validate_self``) admits both
# S16LE and S32LE, so :func:`jasper.route.ring_wire.resolve_ring_wire`, not the
# layout, holds this ring's wire to one of them.
RING_PLAYBACK_DEVICE = "jts_ring_playback"

# The ACTIVE ring carries a roleful box's POST-crossover per-driver program from
# CamillaDSP to outputd. The role is carried in the NAME, not inferred from a
# width: on a two-way box the active lane is also 2 channels, so no channel-count
# test can tell it apart from Ring B's stereo program.
#
# THE SPELLING IS LOAD-BEARING. ``forbidden_playback_token``
# (:mod:`jasper.active_speaker.camilla_yaml`) is a case-insensitive SUBSTRING
# test over tokens that include Ring B's name, so ``jts_ring_playback_active``
# would self-block every active emit.
RING_ACTIVE_PLAYBACK_DEVICE = "jts_ring_active_playback"
DEFAULT_OUTPUTD_ACTIVE_RING_PATH = "/dev/shm/jts-ring/active-content.ring"

# The marker that outputd's endpoint IS the active ring, written together with
# ``JASPER_OUTPUTD_ACTIVE_LANE`` (one fact, two consumers). outputd refuses to
# start on the marker without the lane, and enforces the biconditional "the
# active ring path may be read ONLY by an armed active endpoint, and an armed
# active endpoint may read ONLY that path".
OUTPUTD_RING_ACTIVE_ENDPOINT_ENV_VAR = "JASPER_OUTPUTD_RING_ACTIVE_ENDPOINT"


# The named transport SHAPES. Each distinct transport gets its own name, so an
# exhaustive match fails LOUD on one nobody handled.
#
# ``shm_ring_active`` is selected on the reconciler's endpoint MARKER,
# deliberately NOT on the observed ``camilla_playback_device``: that would make
# :func:`jasper.route.transport_coherence.transport_coherence_errors`'s playback
# comparison vacuous.
TRANSPORT_SHM_RING_ACTIVE = "shm_ring_active"
# A DUMB bonded member: outputd's content comes off the dac-content RETURN ring
# and no CENTRAL post-DSP ring is attached. Ring A is still live here and must
# keep being compared.
TRANSPORT_DAC_CONTENT_RING = "dac_content_ring"
TRANSPORT_SHAPES = frozenset(
    (
        COUPLING_SHM_RING,
        TRANSPORT_SHM_RING_ACTIVE,
        TRANSPORT_DAC_CONTENT_RING,
    )
)
# Every shape whose post-DSP hop is an SHM ring CamillaDSP drives. Test
# membership, never ``==`` on one name: a consumer that tested only ``shm_ring``
# would silently skip an active-ring box. The dac-content shape is NOT a member,
# so every camilla-endpoint comparison is meaningless there.
RING_TRANSPORT_SHAPES = frozenset((COUPLING_SHM_RING, TRANSPORT_SHM_RING_ACTIVE))


@dataclass(frozen=True)
class TransportTopology:
    """Resolved audio transport topology for status/doctor surfaces."""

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
    """Is outputd's content endpoint armed as the ACTIVE ring on this box?

    ``env`` is authoritative when passed. ``None`` reads the persisted
    ``outputd.env`` FILE FRESH: the socket-activated wizards and the long-lived
    control daemon never ``EnvironmentFile=`` it and stay alive across a
    reconcile, so ``os.environ`` is a stale reader of this key. Fail-SAFE to
    False on an unreadable file — an indeterminate marker must never assert an
    active-ring endpoint.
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
    """Read one on/off env value the way both Rust daemons' ``env_switch`` reads it."""
    return (raw or "").strip().lower() in SWITCH_ON_WORDS


#: The on-words of both Rust daemons' ``env_switch`` (``rust/jasper-env/src/lib.rs``).
SWITCH_ON_WORDS = frozenset(("1", "true", "yes", "on", "enabled"))

#: The outputd env key that arms the bonded dac-content ring as a box's content
#: source. A BARE marker, never a path: outputd derives the file from its own
#: ``DEFAULT_DAC_CONTENT_RING_PATH``, pinned equal to
#: :data:`jasper.route.dac_content_ring.DAC_CONTENT_RING_FILE`, so no env
#: can name that ring and the two ends have no second spelling to disagree on.
DAC_CONTENT_LANE_ENV = "JASPER_OUTPUTD_DAC_CONTENT_LANE"


@dataclass(frozen=True)
class RingWire:
    """The geometry every end of the SHM ring must declare, resolved once.

    The ring's four independent ends — fan-in (the Ring A writer), the two
    ``jts_ring`` ioplug PCMs CamillaDSP opens, and outputd (the post-DSP ring's
    reader) — each declare a geometry, and the attach compares them
    field-by-field: ONE resolution, four declarers.

    **Equality only, never a ranking.** A declared wire either equals the
    resolved one or the end refuses to arm. ``S24_3LE``, live on the DAC edge,
    breaks any ordering by byte count.

    ``n_slots`` is deliberately NOT an axis here even though the attach compares
    it: Ring A's comes from an env this object cannot see
    (:func:`resolve_ring_slots`), and Ring B's is compiled into outputd.

    ``ring_active_channels`` is kept separate from ``ring_b_channels`` because
    one field per ring END is what keeps a 2-way box's identical widths from
    hiding a crossed answer. ``None`` means this box has no active ring.
    """

    sample_format: str
    ring_a_channels: int
    ring_b_channels: int
    period_frames: int
    ring_active_channels: int | None = None


# Every ALSA PCM name the ring ioplug owns: is this end of the graph a ring end?
RING_PCM_DEVICES = (
    RING_CAPTURE_DEVICE,
    RING_PLAYBACK_DEVICE,
    RING_ACTIVE_PLAYBACK_DEVICE,
)

def resolve_ring_path(raw_path: str | None) -> str:
    """Resolve the Ring A SHM ring file path from a raw env value."""
    if raw_path is None:
        return DEFAULT_FANIN_RING_PATH
    value = raw_path.strip()
    return value or DEFAULT_FANIN_RING_PATH


RING_SLOTS_MIN = 2
RING_SLOTS_MAX = 16


def resolve_ring_slots(raw_slots: str | None) -> int:
    """Resolve the Ring A n_slots from a raw env value.

    A present-but-out-of-range or unparseable value FAILS LOUD
    (:class:`ValueError`) rather than silently clamping: the ioplug conf.d block
    and the daemon would then disagree on the ring depth. The range mirrors
    ``MIN_N_SLOTS`` / ``MAX_N_SLOTS`` (rust/jasper-ring/src/layout.rs), on which
    fan-in refuses to start too.
    """
    if raw_slots is None:
        return DEFAULT_FANIN_RING_SLOTS
    stripped = raw_slots.strip()
    if not stripped:
        return DEFAULT_FANIN_RING_SLOTS
    try:
        value = int(stripped)
    except ValueError as exc:
        raise ValueError(
            f"{RING_SLOTS_ENV_VAR}={raw_slots!r} is not an integer; the SHM ring "
            "slot count must be a whole number"
        ) from exc
    if RING_SLOTS_MIN <= value <= RING_SLOTS_MAX:
        return value
    raise ValueError(
        f"{RING_SLOTS_ENV_VAR}={raw_slots!r} out of range "
        f"{RING_SLOTS_MIN}..={RING_SLOTS_MAX} — a shear-prone SHM ring geometry "
        "must fail loud, not silently clamp (the ioplug conf.d block and the "
        "daemon would disagree on the ring depth)"
    )


def dac_content_lane_marker_armed(env: "Mapping[str, str]") -> bool:
    """Does outputd take the bonded RETURN ring as its content source here?

    Armed, it is the only ring outputd attaches; not armed, outputd reads the
    CENTRAL post-DSP ring. Takes the MERGED env
    (:func:`jasper.platform.env_load.outputd_reconciled_env`): the marker lives
    in outputd's second ``EnvironmentFile=`` layer.

    A reader testing mere PRESENCE would call a cleared bond armed, since the
    writer (``jasper.multiroom.grouping_env.outputd_grouping_env``) clears the
    marker by writing the key EMPTY.
    """
    return switch_is_on(env.get(DAC_CONTENT_LANE_ENV))


def resolve_outputd_ring_path(raw_path: str | None) -> str:
    """Resolve the post-DSP ring's SHM file path from a raw env value."""
    if raw_path is None:
        return DEFAULT_OUTPUTD_RING_PATH
    value = raw_path.strip()
    return value or DEFAULT_OUTPUTD_RING_PATH


def outputd_ring_path_for(armed: bool) -> str:
    """The ring file outputd must read: the ACTIVE ring's when the endpoint
    marker is armed, else Ring B's.

    outputd refuses every other pairing at startup (exit 78), so the marker's
    writer writes this path in the same write as the marker.
    """
    return DEFAULT_OUTPUTD_ACTIVE_RING_PATH if armed else DEFAULT_OUTPUTD_RING_PATH


CAPTURE_HALF_KEYS = ("capture_device", "capture_format")


def capture_half(kwargs: Mapping[str, object]) -> dict[str, object]:
    """Keep only :data:`CAPTURE_HALF_KEYS`, for an emit whose sink is already
    owned; see :func:`jasper.route.ring_wire.capture_kwargs_for_coupling`."""
    return {key: value for key, value in kwargs.items() if key in CAPTURE_HALF_KEYS}
