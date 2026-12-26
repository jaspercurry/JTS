# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import os
import struct
from dataclasses import asdict
from pathlib import Path

import pytest

from jasper.fanin import ring_header
from jasper.fanin.ring_header import (
    RING_FLOW_ABSENT,
    RING_FLOW_FLOWING,
    RING_FLOW_IDLE,
    RING_FLOW_PRIMING,
    RING_FLOW_READER_STALLED,
    RING_FLOW_UNREADABLE,
    RING_LIVENESS_TIMEOUT_NS,
    RING_SAMPLE_FORMAT_S16LE,
    RING_SAMPLE_FORMAT_S32LE,
    RingHeader,
    read_ring_header,
    ring_flow_state,
)
from tests.ring_abi import ring_abi

#: The budget that a real grouping ring gets: 2 s x 48000 / 128 slots.
_PRIMING_BUDGET = 750

#: A CLOCK_MONOTONIC sample after about 1000 s of uptime.
_NOW_NS = 1_000_000_000_000
_FRESH = _NOW_NS - 5_000_000
_STALE = _NOW_NS - 47_000_000_000

_WORDS = ("magic", "version", "rate", "channels", "sample_format", "period_frames", "n_slots")
_LONGS = ("writer_epoch", "write_seq", "read_seq", "writer_pid", "writer_heartbeat_ns", "reader_pid", "reader_heartbeat_ns")


def _write_ring_header(path: Path, *, period: int = 128, writer_hb: int = 0, reader_hb: int = 0, **fields: int) -> None:
    """A ring file, written through the ABI that Rust generates."""
    abi = ring_abi()
    values = {"magic": abi["magic"], "version": 1, "rate": 48_000, "channels": 2, "n_slots": 2,
              "sample_format": RING_SAMPLE_FORMAT_S16LE, "period_frames": period,
              "writer_heartbeat_ns": writer_hb, "reader_heartbeat_ns": reader_hb, **fields}
    head = bytearray(abi["header_bytes"] + 256)
    for name, value in values.items():
        struct.pack_into("<I" if name in _WORDS else "<Q", head, abi[f"off_{name}"], value)
    path.write_bytes(head)


def _ring(tmp_path: Path, **fields: int) -> str:
    path = tmp_path / "grouping.ring"
    _write_ring_header(path, **{"n_slots": 16, "writer_epoch": 1, **fields})
    return str(path)


# --- the header, and the generated ABI that owns its numbers ---------------------------
#
# ``rust/jasper-ring/layout.json`` comes from ``jasper_ring::layout``. Python can
# link neither the Rust constant nor the C ``#define``, and a drift is silent: the
# parser reads its fields out of the wrong words. The C half of this pin is
# ``c/jts-ring-ioplug/test_ring_core.c``.


def test_every_field_is_read_from_the_word_that_the_abi_gives_it(tmp_path):
    fields = {name: number for number, name in enumerate((*_WORDS[2:], *_LONGS), start=300)}
    ring = tmp_path / "wide.ring"
    _write_ring_header(ring, **fields)
    assert read_ring_header(str(ring)) == RingHeader(valid=True, magic=ring_abi()["magic"], version=1, **fields)


def test_python_ring_constants_match_the_generated_abi():
    abi = ring_abi()
    assert {
        "magic": ring_header._RING_MAGIC, "header_bytes": ring_header._RING_HEADER_BYTES,
        "version": ring_header._RING_HEADER_VERSION, "writer_liveness_timeout_ns": RING_LIVENESS_TIMEOUT_NS,
        "sample_format_s16le": RING_SAMPLE_FORMAT_S16LE, "sample_format_s32le": RING_SAMPLE_FORMAT_S32LE,
        **{f"off_{name}": getattr(ring_header, f"_RING_OFF_{name.upper()}") for name in (*_WORDS, *_LONGS)},
    }.items() <= abi.items()


@pytest.mark.parametrize(("sample_format", "name"), [
    (RING_SAMPLE_FORMAT_S16LE, "S16_LE"), (RING_SAMPLE_FORMAT_S32LE, "S32_LE"),
    # An id that the layout does not have is not printed as one that it has.
    (9, "id=9")])
def test_a_sample_format_has_its_alsa_name(sample_format, name):
    assert RingHeader(valid=True, sample_format=sample_format).sample_format_name == name


@pytest.mark.parametrize(("content", "size", "known"), [
    (None, 0, {}),
    ({}, 64, {}),
    # A torn or foreign file: the writer publishes the magic last.
    ({"magic": 0xDEADBEEF, "n_slots": 2}, 384, {}),
    # These offsets are not the ones of another layout, so only its version is given.
    ({"version": 7, "period": 999, "n_slots": 9}, 384, {"magic": 0x4A52_494E, "version": 7}),
], ids=["absent", "short", "magic", "version"])
def test_a_file_without_a_coherent_header_vouches_for_nothing(tmp_path, content, size, known):
    ring = tmp_path / "grouping.ring"
    if content is not None:
        _write_ring_header(ring, **content)
        os.truncate(ring, size)
    header = asdict(read_ring_header(str(ring)))
    assert header == {**dict.fromkeys(header, 0), **known}
    # A ring exists only once something opened the PCM, so ``absent`` is normal.
    assert ring_flow_state(str(ring), now_ns=_NOW_NS).state == (
        RING_FLOW_ABSENT if content is None else RING_FLOW_UNREADABLE)


@pytest.mark.skipif(os.geteuid() == 0, reason="root bypasses the DAC read check")
def test_a_ring_this_process_cannot_read_is_not_absent(tmp_path):
    path = _ring(tmp_path, writer_pid=1, writer_hb=_FRESH)
    os.chmod(path, 0o000)
    try:
        flow = ring_flow_state(path, now_ns=_NOW_NS)
    finally:
        os.chmod(path, 0o600)
    assert (flow.state, flow.write_seq) == (RING_FLOW_UNREADABLE, None)
    assert "jts-ring" in flow.detail


def test_reading_a_ring_header_never_opens_it_for_writing(tmp_path, monkeypatch):
    """jasper-control reads it as a member of ``jts-ring``, and that group can
    write to every ring on the box."""
    modes: list[str] = []
    real_open = open

    def _spy(path, mode="r", *args, **kwargs):
        modes.append(mode)
        return real_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(ring_header, "open", _spy, raising=False)
    ring = _ring(tmp_path, writer_pid=1, reader_pid=2, writer_hb=_FRESH)
    read_ring_header(ring)
    ring_flow_state(ring, now_ns=_NOW_NS)
    assert set(modes) == {"rb"}


# --- what flows, from one read (#2786) ---------------------------------------------------

_BOTH = {"writer_pid": 101, "reader_pid": 202, "writer_hb": _FRESH, "reader_hb": _FRESH}
_WRITER = {"writer_pid": 101, "writer_hb": _FRESH}


@pytest.mark.parametrize(("fields", "state", "occupancy"), [
    ({**_BOTH, "write_seq": 900_000, "read_seq": 899_998}, RING_FLOW_FLOWING, 2),
    # A clock that is ahead is not a stale one.
    ({**_BOTH, "writer_hb": _NOW_NS + 1_000_000, "reader_hb": _NOW_NS + 1_000_000}, RING_FLOW_FLOWING, 0),
    # A torn read, or a writer that lapped its reader: no occupancy is better than a wrong one.
    ({**_BOTH, "write_seq": 900_000}, RING_FLOW_FLOWING, None),
    ({**_BOTH, "write_seq": 10, "read_seq": 99}, RING_FLOW_FLOWING, None),
    # Before the first reader, one liveness window of slots is a start and no stall.
    ({**_WRITER, "write_seq": 120, "read_seq": 104}, RING_FLOW_PRIMING, 16),
    ({**_WRITER, "write_seq": _PRIMING_BUDGET}, RING_FLOW_PRIMING, None),
    ({**_WRITER, "write_seq": _PRIMING_BUDGET + 1}, RING_FLOW_READER_STALLED, None),
    # A header without a geometry cannot size a grace.
    ({**_WRITER, "write_seq": 1, "period": 0}, RING_FLOW_READER_STALLED, 1),
    ({**_WRITER, "write_seq": 1, "rate": 0}, RING_FLOW_READER_STALLED, 1),
    # A close clears the pid and leaves the heartbeat, and the writer drops at once.
    ({**_BOTH, "reader_pid": 0, "write_seq": 5}, RING_FLOW_READER_STALLED, 5),
    # The writer moves ``read_seq`` for a reader that is gone, so no cursor can hide it.
    *(({**_BOTH, "reader_hb": _STALE, "write_seq": write, "read_seq": read}, RING_FLOW_READER_STALLED,
       write - read if 0 <= write - read <= 16 else None)
      for write in (0, 4096, 2**40) for read in (0, 1, 4096, 2**40)),
    ({**_BOTH, "reader_hb": _STALE, "write_seq": 900_000, "read_seq": 899_984}, RING_FLOW_READER_STALLED, 16),
    # Without a live writer there is no audio to lose.
    ({}, RING_FLOW_IDLE, 0),
    ({"reader_hb": _STALE}, RING_FLOW_IDLE, 0),
    ({**_BOTH, "writer_hb": _STALE, "reader_hb": _STALE}, RING_FLOW_IDLE, 0),
    ({**_BOTH, "writer_pid": 0, "write_seq": 16}, RING_FLOW_IDLE, 16),
])
def test_one_read_tells_a_start_a_stall_and_an_idle_ring_apart(tmp_path, fields, state, occupancy):
    flow = ring_flow_state(_ring(tmp_path, **fields), now_ns=_NOW_NS)
    assert (flow.state, flow.occupancy_slots) == (state, occupancy)
    # With the drop cursor, and how long it has been so.
    assert (flow.write_seq, flow.read_seq, flow.writer_epoch) == (fields.get("write_seq", 0), fields.get("read_seq", 0), 1)
    assert (flow.writer_age_ns, flow.reader_age_ns) == tuple(
        max(0, _NOW_NS - fields[stamp]) if stamp in fields else None for stamp in ("writer_hb", "reader_hb"))


@pytest.mark.parametrize(("state", "causes"), [
    (RING_FLOW_IDLE, [{}, {**_BOTH, "writer_pid": 0, "writer_hb": _STALE}, {**_BOTH, "writer_hb": _STALE}]),
    (RING_FLOW_READER_STALLED, [{**_WRITER, "write_seq": 900}, {**_BOTH, "reader_pid": 0, "reader_hb": _STALE},
                                {**_BOTH, "reader_hb": _STALE}]),
], ids=["idle", "stalled"])
def test_the_detail_tells_never_there_from_closed_and_from_stuck(tmp_path, state, causes):
    flows = [ring_flow_state(_ring(tmp_path, **fields), now_ns=_NOW_NS) for fields in causes]
    assert [flow.state for flow in flows] == [state] * 3
    assert len({flow.detail for flow in flows}) == 3
    assert ["47000 ms" in flow.detail for flow in flows] == [False, False, True]


def test_the_age_limit_is_the_liveness_window_of_the_ioplug(tmp_path):
    ring = _ring(tmp_path, **{**_BOTH, "reader_hb": _NOW_NS - RING_LIVENESS_TIMEOUT_NS + 1})
    assert ring_flow_state(ring, now_ns=_NOW_NS).state == RING_FLOW_FLOWING
    assert ring_flow_state(ring, now_ns=_NOW_NS + 1).state == RING_FLOW_READER_STALLED
