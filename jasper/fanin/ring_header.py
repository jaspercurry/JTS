# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Binary ABI, read-only header decoding, and liveness/flow interpretation for the jts_ring transport."""

from __future__ import annotations

import os
import time
from dataclasses import dataclass

# Offsets are owned by rust/jasper-ring/src/layout.rs; Python cannot link the
# Rust const, so tests/test_ring_header.py compares these copies with it.
#
# ALL SIX declared geometry fields are read: the Rust/C attach compares every one
# field-by-field, so a guard reading fewer would report a coherent ring where the
# ioplug attach will fail.
_RING_MAGIC = 0x4A52_494E  # "JRIN" little-endian (layout.rs MAGIC)
_RING_HEADER_BYTES = 128  # layout.rs HEADER_BYTES
_RING_HEADER_VERSION = 1
_RING_OFF_MAGIC = 0  # u32
_RING_OFF_VERSION = 4  # u32
_RING_OFF_RATE = 8  # u32
_RING_OFF_CHANNELS = 12  # u32
_RING_OFF_SAMPLE_FORMAT = 16  # u32
_RING_OFF_PERIOD_FRAMES = 20  # u32
_RING_OFF_N_SLOTS = 24  # u32
# RUNTIME fields, little-endian u64; both heartbeats are CLOCK_MONOTONIC
# nanoseconds.
#   - the two SEQUENCE cursors are the only cross-process trace of DROPS. When
#     the writer demotes an absent reader it advances ``read_seq`` on that
#     reader's behalf, one slot per dropped publish, so while nothing live is
#     stamping ``reader_heartbeat_ns`` a rising ``read_seq`` IS the drop cursor.
#   - ``reader_pid`` separates "no reader has ever attached" (0 with a zero
#     heartbeat) from "a reader attached and stopped beating" (a pid with a
#     stale heartbeat). Only the second is a fault.
#   - ``writer_epoch`` counts writer REATTACHES, so a flapping writer is legible
#     without differencing journal lines.
_RING_OFF_WRITER_HEARTBEAT_NS = 64  # u64
_RING_OFF_READER_HEARTBEAT_NS = 80  # u64
_RING_OFF_WRITER_EPOCH = 32  # u64
_RING_OFF_WRITE_SEQ = 40  # u64
_RING_OFF_READ_SEQ = 48  # u64
_RING_OFF_WRITER_PID = 56  # u64
_RING_OFF_READER_PID = 72  # u64

# How far a heartbeat may fall behind before its stamper counts as gone. NOT a
# number chosen here: it is the C ioplug's own
# ``JTS_RING_WRITER_LIVENESS_TIMEOUT_NS`` (``jts_ring_shm.h``), the threshold at
# which the writer demotes a reader and free-runs. An observer with its own
# threshold would disagree with the writer about who is alive.
RING_LIVENESS_TIMEOUT_NS = 2_000_000_000

# The ring layout's channel accept-set (``jasper_ring::Geometry::validate_self``),
# so the topology side refuses a width the transport could not carry instead of
# deferring it to an attach failure.
MIN_RING_CHANNELS = 2
MAX_RING_CHANNELS = 8

# The ``sample_format`` header field's wire values (layout.rs), compared
# field-by-field on attach.
RING_SAMPLE_FORMAT_S16LE = 1
RING_SAMPLE_FORMAT_S32LE = 2
# Header sample_format id -> the ALSA format token the conf.d and the emitters spell.
RING_SAMPLE_FORMAT_NAMES = {
    RING_SAMPLE_FORMAT_S16LE: "S16_LE",
    RING_SAMPLE_FORMAT_S32LE: "S32_LE",
}


@dataclass(frozen=True)
class RingHeader:
    """The geometry fields read from an on-disk ring SHM file header.

    ``valid`` is False when the file is absent, too small for a header, does not
    carry the ``JRIN`` magic (a torn / partially-initialized / foreign file), or
    declares a layout ``version`` this parser does not describe: another version
    may put different meanings at these offsets, so its "geometry" would be
    fiction. ``version`` is still reported so a caller can name what it saw.
    """

    valid: bool
    magic: int = 0
    version: int = 0
    rate: int = 0
    channels: int = 0
    sample_format: int = 0
    period_frames: int = 0
    n_slots: int = 0
    # RUNTIME, not geometry: CLOCK_MONOTONIC ns, 0 when never stamped. The
    # writer stamps its own every publish/wait tick; the reader stamps its own
    # every DAC period, filled or not.
    writer_heartbeat_ns: int = 0
    reader_heartbeat_ns: int = 0
    # RUNTIME, not geometry. ``write_seq`` / ``read_seq`` are monotonic slot
    # cursors; a pid is 0 when that end is not attached.
    writer_epoch: int = 0
    write_seq: int = 0
    read_seq: int = 0
    writer_pid: int = 0
    reader_pid: int = 0

    @property
    def sample_format_name(self) -> str:
        """The header's ``sample_format`` as an ALSA token, or ``id=N`` for one
        outside the two the layout defines."""
        return RING_SAMPLE_FORMAT_NAMES.get(
            self.sample_format, f"id={self.sample_format}"
        )


def read_ring_header(path: str) -> RingHeader:
    """Read the geometry fields from a ring SHM file header (little-endian u32s).

    A plain read-only file read — no mmap, no ALSA, no writer disturbance. The
    magic gate matters: the Rust writer publishes ``JRIN`` LAST (a Release
    store), so a header without it is not yet a coherent ring and must not drive
    a delete/mismatch decision on its (zero) geometry fields.
    """
    import struct

    try:
        with open(path, "rb") as fh:
            head = fh.read(_RING_HEADER_BYTES)
    except OSError:
        return RingHeader(valid=False)
    if len(head) < _RING_HEADER_BYTES:
        return RingHeader(valid=False)
    magic = struct.unpack_from("<I", head, _RING_OFF_MAGIC)[0]
    if magic != _RING_MAGIC:
        return RingHeader(valid=False)
    version = struct.unpack_from("<I", head, _RING_OFF_VERSION)[0]
    if version != _RING_HEADER_VERSION:
        # Magic matched but the layout is not the one these offsets describe.
        return RingHeader(valid=False, magic=magic, version=version)
    return RingHeader(
        valid=True,
        magic=magic,
        version=version,
        rate=struct.unpack_from("<I", head, _RING_OFF_RATE)[0],
        channels=struct.unpack_from("<I", head, _RING_OFF_CHANNELS)[0],
        sample_format=struct.unpack_from("<I", head, _RING_OFF_SAMPLE_FORMAT)[0],
        period_frames=struct.unpack_from("<I", head, _RING_OFF_PERIOD_FRAMES)[0],
        n_slots=struct.unpack_from("<I", head, _RING_OFF_N_SLOTS)[0],
        writer_heartbeat_ns=struct.unpack_from(
            "<Q", head, _RING_OFF_WRITER_HEARTBEAT_NS
        )[0],
        reader_heartbeat_ns=struct.unpack_from(
            "<Q", head, _RING_OFF_READER_HEARTBEAT_NS
        )[0],
        writer_epoch=struct.unpack_from("<Q", head, _RING_OFF_WRITER_EPOCH)[0],
        write_seq=struct.unpack_from("<Q", head, _RING_OFF_WRITE_SEQ)[0],
        read_seq=struct.unpack_from("<Q", head, _RING_OFF_READ_SEQ)[0],
        writer_pid=struct.unpack_from("<Q", head, _RING_OFF_WRITER_PID)[0],
        reader_pid=struct.unpack_from("<Q", head, _RING_OFF_READER_PID)[0],
    )


def _heartbeat_age_ns(stamp: int, now_ns: int) -> int | None:
    """Saturating age of one heartbeat stamp, or None when never stamped.

    Saturating because a heartbeat stamped AFTER the observer sampled ``now_ns``
    would underflow and read as enormously stale — an alarm on a live ring.
    """
    if stamp == 0:
        return None
    return now_ns - stamp if now_ns > stamp else 0


def _end_is_live(pid: int, heartbeat_ns: int, now_ns: int, timeout_ns: int) -> bool:
    """Is one end of a ring live, by the C ioplug's OWN predicate?

    ``reader_is_live`` / ``writer_is_live`` (``c/jts-ring-ioplug/jts_ring_shm.c``)
    require a non-zero pid, a non-zero heartbeat, and an age inside the liveness
    window. The pid clause must not be dropped: ``jts_ring_reader_close`` clears
    ``reader_pid`` but leaves the last heartbeat standing, so the heartbeat alone
    would report a cleanly-closed end as healthy for a full window while the
    writer is already free-running and losing audio.
    """
    if pid == 0 or heartbeat_ns == 0:
        return False
    age = _heartbeat_age_ns(heartbeat_ns, now_ns)
    return age is not None and age < timeout_ns


# Published verbatim as the ``state`` of ``/state``'s grouping ``ring`` block
# (``jasper.multiroom.state``), so the vocabulary is consumed off the box.
RING_FLOW_ABSENT = "absent"
RING_FLOW_UNREADABLE = "unreadable"
RING_FLOW_IDLE = "idle"
RING_FLOW_PRIMING = "priming"
RING_FLOW_READER_STALLED = "reader_stalled"
RING_FLOW_FLOWING = "flowing"


@dataclass(frozen=True)
class RingFlowState:
    """What is happening on one ring right now, in one word plus its evidence.

    **The reader's heartbeat, never ``read_seq``.** At demotion the writer
    advances ``read_seq`` on the absent reader's behalf, so a "``read_seq`` is
    flat" clause goes false exactly when the drops begin. Only a reader that runs
    its loop stamps ``reader_heartbeat_ns``.

    **The startup split.** A ring whose writer is live and whose reader has never
    stamped a heartbeat is the SAME instantaneous shape at second one of a cold
    start and at hour three of a wedged reader, because the ioplug's pacing
    governor (``jts_ring_pace_apply``) holds the stalled case to roughly nominal
    rather than letting it storm. ``write_seq``, the ring's own age, separates
    them: below one liveness window's worth of slots the ring is still
    :data:`RING_FLOW_PRIMING`. This splits only the NEVER-ATTACHED case: a ring
    that had a reader and lost it is never priming, however young.

    **The drop cursor.** There is no drop COUNT in the shared header (the
    writer's ``drop_no_reader`` is process-local), and a counter accumulated
    across polls would depend on who polled and how often. Two reads of
    ``read_seq`` while ``state`` is :data:`RING_FLOW_READER_STALLED` bound the
    drops between them exactly.

    ``writer_age_ns`` / ``reader_age_ns`` are None when that end has never
    stamped a heartbeat. The sequence/epoch fields are None whenever the header
    could not be read at all.
    """

    state: str
    detail: str = ""
    writer_age_ns: int | None = None
    reader_age_ns: int | None = None
    write_seq: int | None = None
    read_seq: int | None = None
    occupancy_slots: int | None = None
    writer_epoch: int | None = None


def _priming_slot_budget(header: RingHeader, timeout_ns: int) -> int:
    """Slots a nominal writer publishes in one liveness window: the startup grace.

    :func:`read_ring_header` gates on magic and version but NOT on the geometry's
    range, so a zero in either field is reachable (a torn read, or a foreign file
    carrying the magic). That answers 0 — a grace nobody can size must not be
    granted; the cost is one startup transient reported as a stall.
    """
    if header.rate <= 0 or header.period_frames <= 0:
        return 0
    return (timeout_ns * header.rate) // (header.period_frames * 1_000_000_000)


def ring_flow_state(
    path: str,
    *,
    now_ns: int | None = None,
    timeout_ns: int = RING_LIVENESS_TIMEOUT_NS,
) -> RingFlowState:
    """Classify one ring file into a single operator-facing state.

    One read-only read of 128 bytes on tmpfs, no lock, so it can run against a
    ring carrying live audio without perturbing it. Total: every failure resolves
    to a state, never an exception.

    :data:`RING_FLOW_ABSENT` (a ring file exists only once something opens the
    PCM) and :data:`RING_FLOW_UNREADABLE` are kept apart deliberately: collapsing
    them would let a permission problem read as an idle speaker.
    """
    header = read_ring_header(path)
    if not header.valid:
        if not os.path.exists(path):
            return RingFlowState(
                state=RING_FLOW_ABSENT,
                detail="no ring file — nothing has opened this PCM",
            )
        if not os.access(path, os.R_OK):
            # Names the requirement, not a mode: ring files are group `jts-ring`
            # by the setgid directory (deploy/tmpfiles/jts-ring.conf), but their
            # MODE is the creating unit's umask — 0660 under UMask=0007, 0640
            # under systemd's default. Both grant the group read an observer needs.
            return RingFlowState(
                state=RING_FLOW_UNREADABLE,
                detail=(
                    f"{path} exists but is not readable by this process — ring "
                    "files are group-readable by `jts-ring`; this process is not "
                    "in that group"
                ),
            )
        return RingFlowState(
            state=RING_FLOW_UNREADABLE,
            detail="ring file carries no coherent v1 JRIN header",
        )

    if now_ns is None:
        now_ns = time.monotonic_ns()
    writer_age = _heartbeat_age_ns(header.writer_heartbeat_ns, now_ns)
    reader_age = _heartbeat_age_ns(header.reader_heartbeat_ns, now_ns)
    # An over-range pair (the writer lapped a wedged reader, or a torn read) or an
    # inverted one is published as None: the C resolves an out-of-range W - R by
    # resyncing to the tip, so the raw difference is not an occupancy. The raw
    # cursors stay published.
    raw_occupancy = header.write_seq - header.read_seq
    occupancy: int | None = (
        raw_occupancy if 0 <= raw_occupancy <= header.n_slots else None
    )
    evidence = {
        "writer_age_ns": writer_age,
        "reader_age_ns": reader_age,
        "write_seq": header.write_seq,
        "read_seq": header.read_seq,
        "occupancy_slots": occupancy,
        "writer_epoch": header.writer_epoch,
    }

    writer_live = _end_is_live(
        header.writer_pid, header.writer_heartbeat_ns, now_ns, timeout_ns
    )
    reader_live = _end_is_live(
        header.reader_pid, header.reader_heartbeat_ns, now_ns, timeout_ns
    )

    if not writer_live:
        if header.writer_heartbeat_ns == 0:
            why = "ring has never been written (no writer heartbeat)"
        elif header.writer_pid == 0:
            why = "the writer has closed the ring (writer pid cleared)"
        else:
            why = (
                f"writer heartbeat is itself stale ({(writer_age or 0) / 1e6:.0f} ms)"
            )
        return RingFlowState(
            state=RING_FLOW_IDLE,
            detail=f"{why} — an idle or stopped ring, not a stall",
            **evidence,
        )
    if reader_live:
        return RingFlowState(
            state=RING_FLOW_FLOWING,
            detail=(
                f"both ends live (writer {(writer_age or 0) / 1e6:.0f} ms, reader "
                f"{(reader_age or 0) / 1e6:.0f} ms behind)"
            ),
            **evidence,
        )

    never_attached = header.reader_pid == 0 and header.reader_heartbeat_ns == 0
    budget = _priming_slot_budget(header, timeout_ns)
    if never_attached and header.write_seq <= budget:
        return RingFlowState(
            state=RING_FLOW_PRIMING,
            detail=(
                f"writer live, no reader attached yet — {header.write_seq} slot(s) "
                f"published, inside the {budget}-slot startup window"
            ),
            **evidence,
        )
    if never_attached:
        why = f"no reader has ever attached ({header.write_seq} slots published)"
    elif header.reader_pid == 0:
        # True the instant a reader closes cleanly, not only after it wedges: the
        # writer stops honouring a pid-less reader immediately.
        why = "the reader closed the ring and has not come back"
    else:
        why = (
            f"reader pid {header.reader_pid} stopped stamping its heartbeat "
            f"({(reader_age or 0) / 1e6:.0f} ms behind)"
        )
    return RingFlowState(
        state=RING_FLOW_READER_STALLED,
        detail=(
            f"{why} while the writer is live — the ioplug has demoted the reader "
            "and is free-running, dropping the oldest slot per publish. read_seq "
            "is being advanced by the WRITER, so its rise is the drop cursor"
        ),
        **evidence,
    )
