# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""What a datagram on outputd's ``:9891`` reference stream is.

Wire truth (``rust/jasper-outputd/src/reference.rs``): headerless LE interleaved
stereo int16 @ 48 kHz, one DAC period per datagram. The PERIOD is a per-box
declaration, not a constant, so callers pass it in (outputd's STATUS
``dac.period_frames``) or let the first datagram establish it.

This module owns what a ``:9891`` datagram IS for every reader of the port:
:func:`parse_udp_payload` (which packets are datagrams at all),
:func:`is_tap_period` (which datagrams are the tap), :func:`classify_frame`
(what to call the rest), and the ``unexpected_by_length`` / ``REFUSAL_*``
vocabulary for reporting them (#3509). ``scripts/jasper-pipe-probe``
consumes all of it -- including from the sniffer it runs on the box, which
imports this module out of ``/opt/jasper`` rather than copying it.
"""
from __future__ import annotations

import json
import struct
from pathlib import Path

# The tap is S16LE stereo BY CONTRACT (outputd's `i16_bytes` guard and the
# chip-reference geometry validator both pin it), so a datagram's frame count
# is its length divided by this and nothing has to be declared twice.
BYTES_PER_FRAME = 2 * 2
RATE = 48000

# Why a capture is worthless, when it is (`capture_refusal`).
REFUSAL_NO_PACKETS = "no_packets"
REFUSAL_ALL_ZERO = "all_zero"
REFUSAL_NO_GEOMETRY = "no_geometry"

REF_UDP_PORT = 9891
_IPPROTO_UDP = 17
_ETHERTYPE_IPV4 = 0x0800
# IPv4 flags+fragment-offset word: the low 13 bits are the offset and bit 13 is
# MF. Anything nonzero is a fragment, whose bytes are not a UDP datagram.
_IPV4_FRAG_MASK = 0x3FFF


def is_tap_period(payload_len: int, period_bytes: int) -> bool:
    """True when a ``:9891`` payload is exactly one tap datagram.

    outputd publishes one DAC period per datagram and nothing else, so the
    length IS the identity check: `period_frames * BYTES_PER_FRAME`, with
    `period_frames` read from the box rather than guessed. Every reader of
    this port shares this rule so that "not the tap" means one thing (#3509).
    """

    return payload_len > 0 and payload_len == period_bytes


CAPTURE_MANIFEST_KIND = "jts_pipe_probe_capture"
CAPTURE_MANIFEST_SCHEMA = 1

# How far below the requested window a capture may land before it is called
# short. NOT one period: a healthy 300 s jts3 capture came back 0.016 s (six
# periods) light, because the sniffer's loop stops on its own deadline
# mid-period and whatever is still in the socket buffer is never read. A
# one-period rule fires on every run and gets ignored; this catches a real
# mid-capture gap — the #3509 incident spanned a daemon restart — instead.
CAPTURE_SHORT_FRACTION = 0.01


def capture_manifest_path(raw_path: Path) -> Path:
    return raw_path.with_name(raw_path.name + ".json")


def capture_refusal(stored: int, all_zero: bool, *, period_bytes: int | None) -> str | None:
    """Why a ``:9891`` capture is worthless, when it is.

    ``period_bytes`` is None when outputd never said what a tap datagram
    looks like — a blind instrument before any byte is judged, which is not
    the same as one that looked and found nothing.
    """

    if period_bytes is None:
        return REFUSAL_NO_GEOMETRY
    if stored == 0:
        return REFUSAL_NO_PACKETS
    return REFUSAL_ALL_ZERO if all_zero else None


def build_capture_manifest(
    *,
    host: str,
    requested_seconds: float,
    period_bytes: int | None,
    records_seen: int,
    stored_payloads: int,
    unexpected_by_length: dict[int, int],
    rejected_by_header: dict[str, int],
    pairing_ok: bool,
    detail: str,
    pcm_bytes: int,
    all_zero: bool,
    start_monotonic_ns: int | None,
    start_realtime_ns: int | None,
) -> dict:
    """The sidecar manifest a ``:9891`` capture writes beside its .raw.

    Two reject buckets answer different questions: ``unexpected_by_length``
    is real UDP datagrams to the port that were not one period;
    ``rejected_by_header`` is packets that only looked like them to a parse
    checking neither protocol nor fragment. JSON object keys are strings, so
    the former's integer lengths read back as strings.

    ``pcm`` describes what was WRITTEN, not what arrived: on a pairing
    violation the payloads stay un-collapsed and a duration taken from the
    arrival count would read double.
    """

    frames = pcm_bytes // BYTES_PER_FRAME
    return {
        "schema_version": CAPTURE_MANIFEST_SCHEMA,
        "kind": CAPTURE_MANIFEST_KIND,
        "host": host,
        "requested_seconds": requested_seconds,
        "refusal": capture_refusal(stored_payloads, all_zero, period_bytes=period_bytes),
        "start_monotonic_ns": start_monotonic_ns,
        "start_realtime_ns": start_realtime_ns,
        "tap": {
            "udp_port": REF_UDP_PORT,
            "rate_hz": RATE,
            "bytes_per_frame": BYTES_PER_FRAME,
            "period_bytes": period_bytes,
        },
        "records": {
            "seen": records_seen,
            "stored": stored_payloads,
            "unexpected_by_length": unexpected_by_length,
        },
        "wire": {"rejected_by_header": rejected_by_header},
        "pairing_ok": pairing_ok,
        "detail": detail,
        "pcm": {
            "bytes": pcm_bytes,
            "frames": frames,
            "duration_s": frames / RATE,
            "all_zero": all_zero,
            # The identity check: audio that stops mid-window still writes a
            # well-formed file, so the two durations have to be compared.
            "short_of_requested": (
                frames / RATE < requested_seconds * (1.0 - CAPTURE_SHORT_FRACTION)
            ),
        },
    }


def read_capture_manifest(raw_path: Path) -> dict | None:
    """The manifest sidecar beside a ``:9891`` capture, if it is still there.

    Colocated with :func:`build_capture_manifest` so the schema has one
    owner. Without it, re-analyzing a saved .raw silently loses every
    honesty signal the capture recorded.
    """

    path = capture_manifest_path(raw_path)
    if not path.exists():
        return None
    try:
        manifest = json.loads(path.read_text())
    except ValueError:
        return None
    return manifest if manifest.get("kind") == CAPTURE_MANIFEST_KIND else None


def capture_provenance(manifest: dict | None) -> dict | None:
    """The subset of a capture manifest an analyzer should show its reader."""

    if manifest is None:
        return None
    return {
        "period_bytes": manifest.get("tap", {}).get("period_bytes"),
        "unexpected_by_length": manifest.get("records", {}).get("unexpected_by_length"),
        "rejected_by_header": manifest.get("wire", {}).get("rejected_by_header"),
        "all_zero": manifest.get("pcm", {}).get("all_zero"),
        "start_monotonic_ns": manifest.get("start_monotonic_ns"),
        "refusal": manifest.get("refusal"),
    }


def parse_udp_payload(frame: bytes, port: int) -> bytes | None:
    """The UDP payload an Ethernet frame carries to ``port``, or None.

    Every check here exists because skipping one manufactures a datagram
    that was never sent (#3509): an ICMP destination-unreachable quoting a
    loopback header is an IPv4 packet whose bytes at the UDP offsets read
    as a plausible port and payload, and a 576 B one yields exactly a
    548 B pseudo-datagram. So the protocol byte must say UDP, the packet
    must not be a fragment (a fragment's bytes are not a datagram), and the
    payload is bounded by the UDP length field rather than running to the
    end of the frame, which would append any trailer.
    """

    if len(frame) < 14 + 20 + 8:
        return None
    if struct.unpack(">H", frame[12:14])[0] != _ETHERTYPE_IPV4:
        return None
    if frame[14 + 9] != _IPPROTO_UDP:
        return None
    if struct.unpack(">H", frame[20:22])[0] & _IPV4_FRAG_MASK:
        return None
    udp_off = 14 + (frame[14] & 0x0F) * 4
    if len(frame) < udp_off + 8:
        return None
    if struct.unpack(">H", frame[udp_off + 2 : udp_off + 4])[0] != port:
        return None
    udp_len = struct.unpack(">H", frame[udp_off + 4 : udp_off + 6])[0]
    if udp_len < 8 or len(frame) < udp_off + udp_len:
        return None
    return frame[udp_off + 8 : udp_off + udp_len]


def _naive_dest_port(frame: bytes) -> int | None:
    """The destination port a parse checking neither protocol nor fragment
    reads. Kept only to count what such a read admits."""

    if len(frame) < 14 + 20 + 8:
        return None
    if struct.unpack(">H", frame[12:14])[0] != _ETHERTYPE_IPV4:
        return None
    off = 14 + (frame[14] & 0x0F) * 4
    if len(frame) < off + 8:
        return None
    return struct.unpack(">H", frame[off + 2 : off + 4])[0]


def classify_frame(frame: bytes, port: int) -> tuple[bytes | None, str | None]:
    """``(payload, reject_key)`` for one captured Ethernet frame.

    A real datagram yields its payload. A frame only a laxer read would
    call one -- the ICMP error quoting a loopback header that #3509 was --
    yields the key it is counted under in ``rejected_by_header``, so that
    bucket's producer sits beside the schema that declares it. Anything
    else is neither: most of what a loopback tap sees has nothing to do
    with this port, and counting it would read as evidence about the port.
    """

    payload = parse_udp_payload(frame, port)
    if payload is not None:
        return payload, None
    if _naive_dest_port(frame) != port:
        return None, None
    frag = 1 if struct.unpack(">H", frame[20:22])[0] & _IPV4_FRAG_MASK else 0
    return None, "proto=%d,frag=%d,wire_len=%d" % (frame[14 + 9], frag, len(frame))


__all__ = [
    "BYTES_PER_FRAME",
    "RATE",
    "REFUSAL_ALL_ZERO",
    "REFUSAL_NO_GEOMETRY",
    "REFUSAL_NO_PACKETS",
    "CAPTURE_MANIFEST_KIND",
    "CAPTURE_MANIFEST_SCHEMA",
    "REF_UDP_PORT",
    "build_capture_manifest",
    "capture_manifest_path",
    "capture_provenance",
    "capture_refusal",
    "classify_frame",
    "read_capture_manifest",
    "is_tap_period",
    "parse_udp_payload",
]
