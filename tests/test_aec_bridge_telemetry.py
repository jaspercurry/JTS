# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Wire + stats pin for `jasper.aec.bridge_telemetry`.

Consumers read the emitted packets (jasper-voice, jasper-usbmic) and the
counter deltas in the stats file (jasper-doctor),
so one fixed emit sequence pins both surfaces together.
"""
from __future__ import annotations

import json
import struct
import time

import pytest

from jasper.aec import bridge_telemetry
from jasper.aec.bridge_telemetry import (
    BRIDGE_STATS_STALE_SEC,
    DropLogDebouncer,
    LegEmitter,
    TimestampedLegEmitter,
    BridgeStats,
    bridge_stats_freshness,
)
from jasper.cli.doctor import aec as doctor_aec
from jasper.audio_routes.usb_mic import (
    USB_MIC_HEADER_BYTES,
    USB_MIC_HEADER_STRUCT,
    USB_MIC_PACKET_MAGIC,
    USB_MIC_PACKET_VERSION,
)
from tests._aec_bridge_helpers import IDENTITY

ON_DEST = ("127.0.0.1", 9876)
USB_DEST = ("127.0.0.1", 9894)
FRAMES = [
    bytes((i * 7 + j) % 256 for j in range(320 * 2))
    for i in range(10)
]


class _FakeSock:
    def __init__(self, refuse: frozenset[int] = frozenset()) -> None:
        self.refuse = refuse
        self.attempts = 0
        self.sent: list[tuple[bytes, tuple[str, int]]] = []

    def sendto(self, packet: bytes, dest: tuple[str, int]) -> None:
        self.attempts += 1
        if self.attempts in self.refuse:
            raise BlockingIOError("full")
        self.sent.append((packet, dest))


def test_emit_sequence_pins_packets_and_stats_snapshot(
    monkeypatch, tmp_path,
) -> None:
    monkeypatch.setattr(
        "jasper.aec.bridge_telemetry.time.monotonic", lambda: 1234.5,
    )
    clock_ids = []

    def clock_gettime_ns(clock_id: int) -> int:
        clock_ids.append(clock_id)
        return 7_000_000_123

    monkeypatch.setattr(
        "jasper.aec.bridge_telemetry.time.clock_gettime_ns",
        clock_gettime_ns,
    )
    stats = BridgeStats(IDENTITY)
    on_sock = _FakeSock(refuse=frozenset({2}))
    usb_sock = _FakeSock()
    on = LegEmitter(
        sock=on_sock,  # type: ignore[arg-type]
        dest=ON_DEST,
        batch=bytearray(),
        stats_key="on",
        stats=stats,
    )
    usb = TimestampedLegEmitter(
        sock=usb_sock,  # type: ignore[arg-type]
        dest=USB_DEST,
        batch=bytearray(),
        stats_key="usb_host_mic",
        stats=stats,
        frame_samples=320,
    )

    for frame in FRAMES:
        on.emit(frame)
        usb.emit(frame)

    # Ten 320-sample frames batch into two 1280-sample wake packets; the
    # second sendto is refused and is dropped rather than retried.
    assert on_sock.attempts == 2
    assert on_sock.sent == [(b"".join(FRAMES[:4]), ON_DEST)]
    assert [dest for _packet, dest in usb_sock.sent] == [USB_DEST] * 10
    assert [packet[USB_MIC_HEADER_BYTES:] for packet, _dest in usb_sock.sent] == FRAMES
    assert clock_ids == [time.CLOCK_MONOTONIC] * 10
    assert [
        struct.unpack(USB_MIC_HEADER_STRUCT, packet[:USB_MIC_HEADER_BYTES])
        for packet, _dest in usb_sock.sent
    ] == [
        (
            USB_MIC_PACKET_MAGIC,
            USB_MIC_PACKET_VERSION,
            0,
            seq,
            7_000_000_123,
        )
        for seq in range(10)
    ]

    stats.inc("frames_processed", 10)
    stats.inc("ref_starved_frames")
    stats.inc_nested("queue_drops", "mic", 3)
    stats.record_reference_frames(4)
    stats.set_active_capture_plan(
        usb_mic_source={"selection": "primary", "mode": "raw0", "leg": "raw0"},
    )
    stats.set_usb_mic_effective_source(
        mode="chip_aec", leg="chip_aec_150", fallback_active=True,
    )
    stats.record_rms_window(ref=1_200.4, mic=2_400.6)

    path = tmp_path / "aec_bridge_stats.json"
    stats.write_snapshot(path)
    written = json.loads(path.read_text())

    snapshot = stats.snapshot()
    written.pop("updated_epoch_sec")
    snapshot.pop("updated_epoch_sec")
    assert written == snapshot

    assert snapshot == {
        "schema_version": 5,
        "counters": {
            "frames_processed": 10,
            "ref_starved_frames": 1,
            "queue_drops": {"mic": 3, "chip": 0, "raw0": 0, "ref": 0},
            "packets_sent_by_leg": {"on": 1, "usb_host_mic": 10},
            "udp_send_drops_by_leg": {"on": 1},
        },
        "rms": {
            "windows": [
                {"ref": 1200, "mic": 2401, "monotonic_ms": 1234500},
            ],
        },
        "reference_input": {
            "source": "outputd_udp",
            "endpoint": "127.0.0.1:9891",
            "frames_enqueued": 4,
            "last_frame_age_ms": 0,
            "snapshot_monotonic_ms": 1234500,
            "process_age_ms": 0,
        },
        "active_capture_plan": {
            "usb_mic_source": {
                "selection": "primary",
                "mode": "chip_aec",
                "leg": "chip_aec_150",
                "fallback_active": True,
            },
        },
    }


def test_timestamped_sequence_wraps_and_survives_a_refused_send(
    monkeypatch,
) -> None:
    """The u32 sequence is the receiver's only drop detector, so it wraps
    rather than widening and still advances across a refused send."""
    monkeypatch.setattr(
        "jasper.aec.bridge_telemetry.time.clock_gettime_ns",
        lambda _clock: 1,
    )
    stats = BridgeStats(IDENTITY)
    sock = _FakeSock(refuse=frozenset({2}))
    emitter = TimestampedLegEmitter(
        sock=sock,  # type: ignore[arg-type]
        dest=USB_DEST,
        batch=bytearray(),
        stats_key="usb_host_mic",
        stats=stats,
        frame_samples=320,
    )
    emitter._seq = 0xFFFFFFFF

    for frame in FRAMES[:3]:
        emitter.emit(frame)

    # The dropped middle packet still consumes sequence 0: the receiver sees
    # the gap rather than a renumbered stream.
    assert [
        struct.unpack(USB_MIC_HEADER_STRUCT, packet[:USB_MIC_HEADER_BYTES])[3]
        for packet, _dest in sock.sent
    ] == [0xFFFFFFFF, 1]
    assert sock.attempts == 3
    counters = stats.snapshot()["counters"]
    assert counters["udp_send_drops_by_leg"]["usb_host_mic"] == 1
    assert counters["packets_sent_by_leg"]["usb_host_mic"] == 2


def test_drop_log_debouncer_aggregates_one_second_windows():
    debouncer = DropLogDebouncer()

    assert debouncer.record(10.0) == (1, 1.0)
    assert debouncer.record(10.25) is None
    assert debouncer.record(10.50) is None

    drops, window_sec = debouncer.record(11.10)
    assert drops == 3
    assert window_sec == pytest.approx(1.1)


def _read_via_shared(path, monkeypatch):
    del monkeypatch
    return bridge_telemetry.read_bridge_stats(path=path)


def _read_via_doctor(path, monkeypatch):
    monkeypatch.setenv(bridge_telemetry.BRIDGE_STATS_PATH_ENV, str(path))
    return doctor_aec._read_bridge_stats_snapshot()


_READERS = {
    "shared": _read_via_shared,
    "doctor": _read_via_doctor,
}

# `None` means "leave the file missing"; every other value is written as
# raw bytes so an undecodable file is exercised, not just malformed JSON.
# Every shape of unreadable snapshot is exercised only via the `shared`
# reader (`bridge_telemetry.read_bridge_stats`, which delegates to
# `atomic_io.read_json_mapping`) — that helper's own contract owns those
# cases now. `doctor` gets one case, to pin that its env-var plumbing still
# reaches the shared reader.
_UNREADABLE_CASES = [
    ("missing_file", None),
    ("invalid_utf8", b"\xff\xfe{"),
    ("invalid_json", b"{"),
    ("non_dict_json", b"[1,2]"),
]

_UNREADABLE_PARAMS = [
    pytest.param("shared", content, id=f"shared-{case_id}")
    for case_id, content in _UNREADABLE_CASES
] + [
    pytest.param("doctor", None, id="doctor-missing_file"),
]


@pytest.mark.parametrize("reader, content", _UNREADABLE_PARAMS)
def test_bridge_stats_readers_return_none_on_unreadable_snapshot(
    monkeypatch, tmp_path, reader, content,
) -> None:
    """The shared reader and jasper-doctor each read
    `/run/jasper/aec_bridge_stats.json` independently; both must
    degrade a missing, undecodable, malformed, or wrongly-shaped snapshot to
    `None` rather than raising, since every caller maps `None` to unknown
    health instead of crashing."""
    path = tmp_path / "aec_bridge_stats.json"
    if content is not None:
        path.write_bytes(content)

    assert _READERS[reader](path, monkeypatch) is None


@pytest.mark.parametrize(
    ("pass_path", "env_value", "expected"),
    [
        (True, "{env}", {"which": "arg"}),
        (False, "  {env}  ", {"which": "env"}),
        (False, None, {"which": "default"}),
    ],
    ids=("arg-over-env", "stripped-env-over-default", "default"),
)
def test_read_bridge_stats_takes_the_arg_then_the_env_then_the_default(
    monkeypatch, tmp_path, pass_path, env_value, expected,
) -> None:
    paths = {}
    for which in ("arg", "env", "default"):
        paths[which] = tmp_path / f"{which}.json"
        paths[which].write_text(json.dumps({"which": which}), encoding="utf-8")
    monkeypatch.setattr(bridge_telemetry, "BRIDGE_STATS_PATH", paths["default"])
    if env_value is None:
        monkeypatch.delenv(bridge_telemetry.BRIDGE_STATS_PATH_ENV, raising=False)
    else:
        monkeypatch.setenv(
            bridge_telemetry.BRIDGE_STATS_PATH_ENV, env_value.format(env=paths["env"])
        )

    path = paths["arg"] if pass_path else None
    assert bridge_telemetry.read_bridge_stats(path=path) == expected


def _stamped(stamp_ms: object) -> dict:
    return {"reference_input": {"snapshot_monotonic_ms": stamp_ms}}


@pytest.mark.parametrize(
    ("stats", "state", "age_sec"),
    [
        (_stamped(100_000), "fresh", 0.0),
        (_stamped(100_000 - BRIDGE_STATS_STALE_SEC * 1000), "fresh", BRIDGE_STATS_STALE_SEC),
        (_stamped(99_000 - BRIDGE_STATS_STALE_SEC * 1000), "stale", BRIDGE_STATS_STALE_SEC + 1),
        (None, "absent", None),
        ({"updated_epoch_sec": 100.0}, "unreadable", None),
        (_stamped(None), "unreadable", None),
        (_stamped(True), "unreadable", None),
        (_stamped(-1), "unreadable", None),
        (_stamped(float("nan")), "unreadable", None),
        (_stamped(10**1000), "unreadable", None),
        (_stamped(101_000), "unreadable", -1.0),
    ],
    ids=[
        "now", "at-limit", "past-limit", "no-snapshot", "no-monotonic-stamp",
        "null", "bool", "negative", "nan", "overflow", "future",
    ],
)
def test_bridge_stats_freshness_judges_the_monotonic_stamp(stats, state, age_sec) -> None:
    freshness = bridge_stats_freshness(stats, now_monotonic_sec=100.0)

    assert (freshness.state, freshness.age_sec) == (state, age_sec)
    assert freshness.stale_sec == BRIDGE_STATS_STALE_SEC
