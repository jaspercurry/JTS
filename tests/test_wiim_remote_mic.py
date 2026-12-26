# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import asyncio
import logging
import struct
import threading
from types import SimpleNamespace

import pytest
from dbus_next import Variant

from jasper.accessories import wiim_remote_mic
from jasper.accessories.constants import WIIM_REMOTE_2_MIC_UDP_PORT
from jasper.accessories.status import MicLink
from jasper.accessories.wiim_remote_mic import (
    BLUEZ_DEVICE_IFACE,
    BLUEZ_GATT_CHARACTERISTIC_IFACE,
    BLUEZ_GATT_DESCRIPTOR_IFACE,
    BLUEZ_OBJECT_MANAGER_IFACE,
    BLUEZ_PROPERTIES_IFACE,
    DEFAULT_UDP_PORT,
    HID_REPORT_UUID,
    MANUAL_MIC_FRAME_BYTES,
    REPORT_REFERENCE_UUID,
    WIIM_STREAM_GAP_SEC,
    WIIM_VOICE_PACKET_BYTES,
    WIIM_VOICE_PACKET_SAMPLES,
    WIIM_VOICE_REPORT_REFERENCE,
    DeviceNotReady,
    ImaAdpcmDecoder,
    WiimVoicePacketStream,
    _find_voice_characteristic,
    voice_characteristic_candidates,
)
from jasper.platform import restart_broker
from tests._log_events import event_field_maps

from ._async_wait import wait_until


class _FakeBus:
    """The D-Bus calls of a descriptor read, over canned values."""

    def __init__(self, results: dict[str, object] | None = None) -> None:
        self.results = results or {}
        self.introspected: list[str] = []

    async def introspect(self, service: str, path: str) -> str:
        assert service == "org.bluez"
        self.introspected.append(path)
        return path

    def get_proxy_object(self, service: str, path: str, intro: str):
        assert (service, intro) == ("org.bluez", path)

        async def call_read_value(options: dict) -> object:
            assert options == {}
            if isinstance(self.results[path], Exception):
                raise self.results[path]
            return self.results[path]

        def get_interface(interface: str):
            assert interface == BLUEZ_GATT_DESCRIPTOR_IFACE
            return SimpleNamespace(call_read_value=call_read_value)

        return SimpleNamespace(get_interface=get_interface)


def _managed_voice_reports(
    values: list[object | None], *, descriptorless: int = 0, separate_devices: bool = False, connected: bool = True,
) -> tuple[dict[str, dict[str, dict[str, object]]], list[str], list[str]]:
    """BlueZ's objects for one notifying HID report for each value, plus some
    with no descriptor: (managed, characteristic paths, descriptor paths)."""
    managed: dict[str, dict[str, dict[str, object]]] = {}
    chars: list[str] = []
    descs: list[str] = []
    for index, value in enumerate([*values, *[None] * descriptorless]):
        device = f"/org/bluez/hci0/dev_AA_BB_CC_DD_EE_{index if separate_devices else 255:02X}"
        managed[device] = {BLUEZ_DEVICE_IFACE: {"Connected": connected, "Alias": "WiiM Remote 2"}}
        chars.append(f"{device}/service0020/char{index:04x}")
        managed[chars[-1]] = {BLUEZ_GATT_CHARACTERISTIC_IFACE: {"UUID": HID_REPORT_UUID, "Flags": ["read", "notify"]}}
        if index < len(values):
            descs.append(f"{chars[-1]}/desc0001")
            managed[descs[-1]] = {BLUEZ_GATT_DESCRIPTOR_IFACE: {
                "UUID": REPORT_REFERENCE_UUID, **({} if value is None else {"Value": value})}}
    return managed, chars, descs


def _packet(seq: int, *, predictor: int = 0, index: int = 0) -> bytes:
    """A well-formed voice report: IMA block header + 128 ADPCM bytes."""
    adpcm = bytes(((seq + i) & 0xFF) for i in range(WIIM_VOICE_PACKET_BYTES - 3))
    return predictor.to_bytes(2, "big", signed=True) + bytes((index,)) + adpcm


# Six consecutive reports captured off a WiiM Remote 2 on jts3 (issue #2198),
# starting at a button press — the remote restarts its encoder at predictor 0 /
# index 0 on each press, which is why the first header is all zeroes.
_HW_PACKETS = tuple(bytes.fromhex(h) for h in (
    (
        "0000000000000000000000000000000000000000000000000000000000000000"
        "0000000000000000000000000000000000000000000000000000000000000000"
        "00000000000000000000000000000000000000ffffffff0f0808800008800080"
        "0000000000000101111121212242223343324323253233532343334333435331"
        "812711"
    ),
    (
        "f0db1b2222522815212122334324323244312432433243038642303123242133"
        "3235151363102231321443302117302310333124324510445212332543120231"
        "150c8103430132700420b1962a15190148b920968100908e71088080d1080388"
        "2979ab3182811212109bb1461ac348a001b8310a1901012a29c3283101038d06"
        "2180aa"
    ),
    (
        "ffa50293500a24518039c3a4897290c348b4893a49f31028b13a00ff92089891"
        "18791c86889091802089000a9932e018a2801e018138f9ba811f1000b931bb96"
        "401a12c19128c4bb490ca9a017aad0380b15b9ba9adcb9b049d91a1aa1bc439a"
        "fa020998b85139ba25019da9962aa982ace239b891ff8889a1091978a380b2f4"
        "1b2309"
    ),
    (
        "fee30c1a50fb10929100818f319928b0f389852909488d20a392b3318b9a007a"
        "89c100a0bba0ea92309c013051808391d310419b1331ea93419d10901c011924"
        "f42f19898010a0a019bb9592091aa5cf80918880097b8781a1d30b242a2a1aea"
        "10a5010908af50908008f109121809199f38a0a114aa0198191131bb99b0a010"
        "a37baa"
    ),
    (
        "fe650612aa81b3b45c8932023aa0b3be321abaf188809b9f93982cbb2349e431"
        "095ba0810993a04b83ff89008008007283118ba021229ca58993701922caa010"
        "09730202289c34959119154000a990099d3132cba9b9211a90b0f11b01394b5e"
        "be860118000899100081901910b31f01ba98912039cc87ab3889951908b41932"
        "3a1197"
    ),
    (
        "fea407bfa09101009c790290a2e40b322b3b40f00a958801118f30991201f20a"
        "0508182aac38b281258b0990c9a940210eaa05902990c1192207392811e14029"
        "b233ca852bcb230171c8a012991293510113b0594089a95315b220134aff8801"
        "89819171808192d21d3388295bf928a4019002af32190098f4081010002b9f21"
        "f11128"
    ),
))


def _pcm_samples(pcm: bytes) -> list[int]:
    return list(struct.unpack(f"<{len(pcm) // 2}h", pcm))


def _header(packet: bytes, byteorder: str = "big") -> int:
    return int.from_bytes(packet[0:2], byteorder, signed=True)


def _decoded(packet: bytes) -> list[int]:
    """One report on its own, from the state in its own header."""
    decoder = ImaAdpcmDecoder()
    decoder.resync(_header(packet), packet[2])
    return decoder.decode(packet[3:])


def _fed(stream: WiimVoicePacketStream, packets, *, start: float = 0.0, spacing: float = 0.016) -> list[bytes]:
    """The UDP frames that a burst of reports yields."""
    return [frame for step, packet in enumerate(packets)
            for frame in stream.feed_notification(packet, now=start + step * spacing)]


def test_default_udp_port_matches_profile_constant():
    assert DEFAULT_UDP_PORT == WIIM_REMOTE_2_MIC_UDP_PORT


def test_a_stream_batches_80ms_frames_and_a_gap_drops_the_partial_one():
    """Five reports make one frame. Nothing is discarded at stream start: the
    first header is what aligns the decoder with the encoder (issue #2198)."""
    stream = WiimVoicePacketStream()
    assert _fed(stream, map(_packet, range(4))) == []
    (frame,) = _fed(stream, [_packet(4)], start=0.064)
    assert len(frame) == MANUAL_MIC_FRAME_BYTES == WIIM_VOICE_PACKET_SAMPLES * 5 * 2
    assert (stream.packets, stream.frames, stream.resets) == (5, 1, 0)

    # Two held reports are not spliced onto audio from the far side of a
    # silence: a full five are needed again.
    assert _fed(stream, map(_packet, (5, 6)), start=0.080) == []
    after_gap = 0.096 + WIIM_STREAM_GAP_SEC + 0.010
    assert _fed(stream, map(_packet, range(10, 14)), start=after_gap) == []
    assert (stream.frames, stream.resets) == (1, 1)
    assert len(_fed(stream, [_packet(14)], start=after_gap + 0.064)) == 1
    assert stream.frames == 2


def test_wiim_packet_stream_rejects_unexpected_report_lengths():
    stream = WiimVoicePacketStream()

    assert stream.feed_notification(b"\x00" * 130, now=0.0) == []
    assert stream.bad_packets == 1


def test_framing_header_is_big_endian_ima_state():
    """The 3 framing bytes are the encoder's own predictor + step index."""
    decoder = ImaAdpcmDecoder()
    little = 0
    for current, following in zip(_HW_PACKETS, _HW_PACKETS[1:]):
        tail = decoder.decode(current[3:])[-1]
        assert (_header(following), following[2]) == (tail, decoder.index)
        little += _header(following, "little") == tail
    assert little == 0


def test_resync_acts_only_after_a_real_break():
    """Adopting the header state is a no-op on an unbroken stream, and a lost
    report costs only that report."""
    decoder = ImaAdpcmDecoder()
    unbroken = [sample for packet in _HW_PACKETS for sample in decoder.decode(packet[3:])]
    survivors = _HW_PACKETS[:2] + _HW_PACKETS[3:]
    for packets, expected in (
        (_HW_PACKETS, unbroken), (survivors, [sample for packet in survivors for sample in _decoded(packet)]),
    ):
        stream = WiimVoicePacketStream()
        assert _pcm_samples(b"".join(_fed(stream, packets)) + bytes(stream._pcm)) == expected


def test_first_packet_after_a_gap_decodes_from_its_own_header():
    """The packet after the gap is not the natural continuation of the burst
    before it: consecutive packets share state by construction, so they cannot
    tell "adopted the header" from "carried state across"."""
    stream = WiimVoicePacketStream()
    _fed(stream, _HW_PACKETS[:2])
    assert _fed(stream, [_HW_PACKETS[4]], start=0.032 + WIIM_STREAM_GAP_SEC + 0.010) == []
    assert stream.resets == 1
    assert _pcm_samples(bytes(stream._pcm)) == _decoded(_HW_PACKETS[4])


def test_resync_clamps_a_corrupt_step_index():
    """A malformed header must not index past the step table and crash."""
    decoder = ImaAdpcmDecoder()
    decoder.resync(999999, 255)
    assert (decoder.predictor, decoder.index) == (32767, 88)

    stream = WiimVoicePacketStream()
    assert stream.feed_notification(_packet(0, index=255), now=0.0) == []
    assert (stream.packets, stream.bad_packets) == (1, 0)


def test_voice_characteristic_candidates_are_reports_of_a_connected_remote():
    managed, (char,), (desc,) = _managed_voice_reports([list(WIIM_VOICE_REPORT_REFERENCE)])
    (found,) = voice_characteristic_candidates(managed)
    assert (found.device_path, found.characteristic_path, found.descriptor_path) == (next(iter(managed)), char, desc)
    assert voice_characteristic_candidates(_managed_voice_reports([None], connected=False)[0]) == []


@pytest.mark.parametrize(("values", "shape", "reads", "answer"), [
    # A cached value needs no read; a missing one is read once.
    ([b"\x01\x01", Variant("ay", WIIM_VOICE_REPORT_REFERENCE)], {}, {}, 1),
    ([None], {}, {0: Variant("ay", WIIM_VOICE_REPORT_REFERENCE)}, 0),
    ([b"\x02\x01"], {"descriptorless": 1}, {}, DeviceNotReady),
    # Two remotes: which one to listen to is the person's call.
    ([WIIM_VOICE_REPORT_REFERENCE] * 2, {"separate_devices": True}, {}, DeviceNotReady),
    ([None], {}, {0: OSError("BlueZ read failed")}, OSError),
    # A match does not hide a later read that failed.
    ([WIIM_VOICE_REPORT_REFERENCE, None], {}, {1: OSError("BlueZ read failed")}, OSError),
], ids=["cached", "read", "no-match", "two-remotes", "read-fails", "read-fails-after-a-match"])
async def test_find_voice_characteristic_answers_one_report_or_raises(values, shape, reads, answer):
    managed, chars, descs = _managed_voice_reports(values, **shape)
    bus = _FakeBus({descs[index]: value for index, value in reads.items()})
    finding = _find_voice_characteristic(bus, managed, name_regex="WiiM Remote 2")
    if isinstance(answer, int):
        assert (await finding).characteristic_path == chars[answer]
    else:
        with pytest.raises(answer):
            await finding
    assert bus.introspected == [descs[index] for index in reads]


# ---------------------------------------------------------------------------
# Per-segment delivery rate — the starved-link instrument.
# ---------------------------------------------------------------------------


def _segments(caplog) -> list[tuple[str, str, str]]:
    return [(row["packets"], row["duration_ms"], row["rate_hz"])
            for row in event_field_maps(caplog, "wiim_remote_mic.segment")]


@pytest.mark.parametrize(("packets", "spacing", "segments"), [
    (63, 0.016, [("63", "992", "62.5")]),
    # A starved link delivers the same packet count and never trips the gap
    # detector: only the rate can tell it from a healthy one.
    (63, 6 * 0.01125, [("63", "4185", "14.8")]),
    # One packet spans no gap, so it has no rate.
    (1, 0.016, []),
], ids=["healthy", "starved", "single-packet"])
@pytest.mark.parametrize("ended_by", ["next-press", "close"])
def test_a_hold_reports_its_delivery_rate_once(caplog, packets, spacing, segments, ended_by):
    """A hold that runs when the link drops never sees a gap, so the teardown
    closes it."""
    assert spacing < WIIM_STREAM_GAP_SEC
    caplog.set_level(logging.DEBUG, logger="jasper.accessories.wiim_remote_mic")
    stream = WiimVoicePacketStream()
    _fed(stream, map(_packet, range(packets)), spacing=spacing)
    assert _segments(caplog) == []
    assert event_field_maps(caplog, "wiim_remote_mic.stream_reset") == []

    if ended_by == "next-press":
        stream.feed_notification(_packet(0), now=packets * spacing + 5.0)
    for _ in range(2):
        stream.close_segment()
    assert _segments(caplog) == segments
    assert stream.bad_packets == 0


# ---------------------------------------------------------------------------
# BLE connection-event reservation request (see jasper/accessories/wiim_remote_ce.py).
#
# The adapter asks a root helper to reserve connection-event length on the
# live link every time notifications start. Without it BlueZ's hardcoded
# min/max CE of 0 leaves the remote's mic at ~24 % of realtime on a Pi Zero
# 2 W (measured on jts4: 196/190 packets vs 794/805 with the reservation).
# ---------------------------------------------------------------------------


async def test_ce_reservation_request_uses_the_start_only_helper(monkeypatch):
    """Exact broker call arguments. `start` is the only verb the helper is in
    the broker allowlist for, and the unit name has to match it verbatim."""
    calls = []

    def fake_manage_units(*units, **kwargs):
        calls.append((units, kwargs))
        return {"ok": True, "action": "start", "rc": 0}

    monkeypatch.setattr(restart_broker, "manage_units", fake_manage_units)
    await wiim_remote_mic._request_ce_reservation()

    assert calls == [(
        ("jasper-wiim-remote-ce.service",),
        {
            "verb": "start",
            "reason": "wiim-remote-mic-notify-started",
            "no_block": True,
            "timeout": 5.0,
        },
    )]


async def test_ce_reservation_request_does_not_block_the_event_loop(monkeypatch):
    """The 3c trap. `manage_units` is a blocking socket call and this loop is
    also delivering the mic notifications; running it inline stalls the loop
    and drops exactly the packets the reservation exists to save."""
    released = threading.Event()
    ticks = 0

    def fake_manage_units(*_units, **_kwargs):
        assert released.wait(timeout=5.0), (
            "the event loop did not run while the broker call was blocking — "
            "_request_ce_reservation must offload it to a thread"
        )
        return {"ok": True}

    async def ticker():
        nonlocal ticks
        for _ in range(3):
            await asyncio.sleep(0)
            ticks += 1
        released.set()

    monkeypatch.setattr(restart_broker, "manage_units", fake_manage_units)
    task = asyncio.ensure_future(ticker())
    await wiim_remote_mic._request_ce_reservation()
    await task
    assert ticks == 3


async def test_ce_reservation_request_is_fail_soft(monkeypatch):
    """Degraded audio beats no adapter."""
    def broken(*_args, **_kwargs):
        raise OSError("broker socket vanished")

    for broker in (broken, lambda *_args, **_kwargs: {"ok": False, "error": "unit(s) not in allowlist"}):
        monkeypatch.setattr(restart_broker, "manage_units", broker)
        await wiim_remote_mic._request_ce_reservation()


class _FakeSink:
    def __init__(self, host: str, port: int) -> None:
        self.addr = (host, port)
        self.frames: list[bytes] = []
        self.closed = False

    def send(self, frame: bytes) -> None:
        self.frames.append(frame)

    def close(self) -> None:
        self.closed = True


class _SubscriptionBus:
    def __init__(self, managed: dict, char_path: str, device_path: str) -> None:
        self.managed = managed
        self.char_path = char_path
        self.device_path = device_path
        self.journal: list[str] = []
        self.handlers: dict = {}
        self._gone: asyncio.Future = asyncio.get_running_loop().create_future()

    async def connect(self):
        return self

    async def wait_for_disconnect(self) -> None:
        await self._gone

    async def introspect(self, service: str, path: str) -> str:
        assert service == "org.bluez"
        return path

    def get_proxy_object(
        self, service: str, path: str, intro: str
    ) -> SimpleNamespace:
        assert (service, intro) == ("org.bluez", path)

        def recorded(name: str, answer=None):
            async def call():
                if name:
                    self.journal.append(name)
                return answer
            return call

        return SimpleNamespace(get_interface={
            BLUEZ_OBJECT_MANAGER_IFACE: SimpleNamespace(call_get_managed_objects=recorded("", self.managed)),
            BLUEZ_GATT_CHARACTERISTIC_IFACE: SimpleNamespace(
                call_start_notify=recorded("start_notify"), call_stop_notify=recorded("stop_notify")),
            BLUEZ_PROPERTIES_IFACE: SimpleNamespace(
                on_properties_changed=lambda handler: self.handlers.__setitem__(path, handler)),
        }.__getitem__)

    def disconnect(self) -> None:
        self.journal.append("bus_disconnect")

    def push_voice_packet(self, payload: bytes) -> None:
        self.handlers[self.char_path](
            BLUEZ_GATT_CHARACTERISTIC_IFACE,
            {"Value": Variant("ay", payload)},
            [],
        )

    def push_disconnect(self) -> None:
        self.handlers[self.device_path](
            BLUEZ_DEVICE_IFACE,
            {"Connected": Variant("b", False)},
            [],
        )

    def push_bus_loss(self) -> None:
        if not self._gone.done():
            self._gone.set_result(None)


def _subscription_harness(monkeypatch, broker_answer=None) -> tuple[_SubscriptionBus, _FakeSink]:
    managed, chars, _descs = _managed_voice_reports([WIIM_VOICE_REPORT_REFERENCE])
    bus = _SubscriptionBus(managed, chars[0], next(iter(managed)))
    sink = _FakeSink("127.0.0.1", DEFAULT_UDP_PORT)

    def manage_units(*units, **kwargs):
        assert (units, kwargs["verb"]) == ((wiim_remote_mic.CE_HELPER_UNIT,), "start")
        bus.journal.append("ce_request")
        return broker_answer or {"ok": True}

    monkeypatch.setattr(wiim_remote_mic, "MessageBus", lambda **_kwargs: bus)
    monkeypatch.setattr(wiim_remote_mic, "UdpPcmSink", lambda host, port: sink)
    monkeypatch.setattr(restart_broker, "manage_units", manage_units)
    return bus, sink


def _subscribe(link: MicLink | None = None):
    return wiim_remote_mic._run_subscription(wiim_remote_mic.MicAdapterConfig(), link or MicLink())


async def _subscribed_until(bus, end, link: MicLink | None = None) -> None:
    """Run one subscription, and ``end`` once its reservation was asked for."""
    async def drive():
        await wait_until(lambda: "ce_request" in bus.journal, timeout=5.0)
        end()

    await asyncio.wait_for(asyncio.gather(_subscribe(link), drive()), timeout=20)


@pytest.mark.parametrize("stage", ["connect", "sink", "introspect", "reservation"])
@pytest.mark.parametrize("error", [OSError, asyncio.CancelledError])
async def test_subscription_setup_failure_releases_acquired_resources(
    monkeypatch, stage, error,
):
    bus, sink = _subscription_harness(monkeypatch)

    def fail(*_args, **_kwargs):
        raise error()

    async def fail_async(*args, **kwargs):
        fail(*args, **kwargs)

    if stage == "sink":
        monkeypatch.setattr(wiim_remote_mic, "UdpPcmSink", fail)
    elif stage == "reservation":
        monkeypatch.setattr(wiim_remote_mic, "_request_ce_reservation", fail_async)
    else:
        monkeypatch.setattr(bus, stage, fail_async)

    with pytest.raises(error):
        await _subscribe()

    expected = ["start_notify", "stop_notify"] if stage == "reservation" else []
    assert bus.journal == [*expected, "bus_disconnect"]
    assert sink.closed == (stage not in {"connect", "sink"})


async def test_run_subscription_bounds_a_hung_connect_and_disconnects(monkeypatch):
    bus, sink = _subscription_harness(monkeypatch)

    async def hang(*_args, **_kwargs):
        await asyncio.Future()

    monkeypatch.setattr(bus, "connect", hang)
    monkeypatch.setattr(wiim_remote_mic, "BUS_CONNECT_TIMEOUT_SEC", 0.01)

    with pytest.raises(TimeoutError):
        await _subscribe()

    assert bus.journal == ["bus_disconnect"]
    assert sink.closed is False


@pytest.mark.parametrize("broker_answer", [
    None, {"ok": False, "error": "unit(s) not in allowlist"}], ids=["reserved", "refused"])
async def test_a_subscription_streams_and_tears_down_with_or_without_the_reservation(
        monkeypatch, caplog, broker_answer):
    """The CE reservation acts on the live notifying link."""
    caplog.set_level(logging.DEBUG, logger="jasper.accessories.wiim_remote_mic")
    bus, sink = _subscription_harness(monkeypatch, broker_answer)

    def hold_then_drop():
        for seq in range(5):
            bus.push_voice_packet(_packet(seq))
        bus.push_disconnect()

    await _subscribed_until(bus, hold_then_drop)

    assert bus.journal == ["start_notify", "ce_request", "stop_notify", "bus_disconnect"]
    assert (len(sink.frames), sink.closed) == (1, True)
    # The hold was still active: no gap published its rate, the teardown did.
    assert event_field_maps(caplog, "wiim_remote_mic.stream_reset") == []
    assert [packets for packets, _duration, _rate in _segments(caplog)] == ["5"]


@pytest.mark.parametrize(
    ("lost", "connected_after"), [("remote", False), ("bus", None)],
)
async def test_the_link_is_ready_from_notify_start_until_it_goes(
    monkeypatch, lost, connected_after,
):
    """The published link facts (issue #3346): a reconnect goes straight to
    ready, a remote that goes to sleep reads disconnected, and a dead bus
    (bluetoothd restarted) ends the subscription and says nothing about the
    remote."""
    bus, sink = _subscription_harness(monkeypatch)
    link = MicLink()
    published: list[dict] = []
    link.register(lambda: published.append(dict(link.facts)))

    await _subscribed_until(bus, bus.push_disconnect if lost == "remote" else bus.push_bus_loss, link)

    assert published == [
        {"connected": True, "subscribed": True},
        {"connected": connected_after, "subscribed": False},
    ]
    assert sink.closed


@pytest.mark.parametrize(
    ("remote_connected", "report", "connected"),
    [
        (False, WIIM_VOICE_REPORT_REFERENCE, False),
        (True, bytes((0x01, 0x01)), True),
    ],
    ids=["asleep", "no_voice_report"],
)
async def test_an_attempt_that_cannot_subscribe_publishes_what_bluez_said(
    monkeypatch, remote_connected, report, connected,
):
    """A sleeping remote reads disconnected, not a fault; a connected one the
    adapter cannot subscribe to stays visible as such."""
    bus, _sink = _subscription_harness(monkeypatch)
    for ifaces in bus.managed.values():
        if BLUEZ_DEVICE_IFACE in ifaces:
            ifaces[BLUEZ_DEVICE_IFACE]["Connected"] = remote_connected
        if BLUEZ_GATT_DESCRIPTOR_IFACE in ifaces:
            ifaces[BLUEZ_GATT_DESCRIPTOR_IFACE]["Value"] = report
    link = MicLink()

    with pytest.raises(DeviceNotReady):
        await _subscribe(link)

    assert link.facts == {"connected": connected, "subscribed": False}
