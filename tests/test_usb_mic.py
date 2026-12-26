# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from collections import deque
import json
from pathlib import Path
import struct

import pytest

from jasper.local_sources.music_sources import Source
from jasper.local_sources.source_intent import intent_env_key
from jasper.platform.env_file import read_env_file
from jasper.usbsink import mic_relay
from jasper.usbsink.mic_relay import (
    ALSA_BUFFER_FRAMES,
    ALSA_PERIOD_BYTES,
    ALSA_PERIOD_FRAMES,
    ALSA_PERIODS,
    PACKET_BYTES,
    PERIOD_BYTES,
    QUEUE_PERIODS,
    AlsaGadgetSink,
    DropRegimeCounters,
    HostPcmSnapshot,
    HostProgressTracker,
    QueuedFrame,
    SequenceTracker,
    SourceAgeSnapshot,
    WriterSnapshot,
    _audio_health_snapshot,
    _decode_audio_packet,
    _read_host_pcm_status,
    _source_age_percentiles,
    _split_writer_periods,
)
from jasper.usbsink.usb_mic import (
    USB_MIC_HEADER_STRUCT,
    USB_MIC_LEG_KEY,
    USB_MIC_PACKET_MAGIC,
    USB_MIC_PACKET_VERSION,
    USB_MIC_PRIMARY_LEG,
    USB_MIC_RAW_XVF_LEG,
    build_usb_mic_status,
    read_intent,
    read_usb_mic_leg,
    relay_audio_issue,
    usb_mic_enabled,
    usb_mic_leg_choices,
    write_usb_mic_enabled,
    write_usb_mic_leg,
)

SILENCE = bytes(ALSA_PERIOD_BYTES)


def _audio(sample: bytes) -> bytes:
    return sample * (PERIOD_BYTES // 2)


def _halves(pcm: bytes) -> list[bytes]:
    return [pcm[:ALSA_PERIOD_BYTES], pcm[ALSA_PERIOD_BYTES:]]


# --- the person's choice --------------------------------------------------------


def test_the_intent_and_the_leg_are_kept_beside_each_other(tmp_path: Path) -> None:
    path = tmp_path / "usb_mic.env"
    assert (read_intent(path).valid, read_intent(path).absent) == (False, True)
    assert (usb_mic_enabled(path), read_usb_mic_leg(path)) == (False, USB_MIC_PRIMARY_LEG)

    write_usb_mic_enabled(True, path)
    assert read_env_file(str(path)) == {"JASPER_USB_MIC": "enabled"}
    write_usb_mic_leg(USB_MIC_RAW_XVF_LEG, path)
    assert (usb_mic_enabled(path), read_usb_mic_leg(path)) == (True, USB_MIC_RAW_XVF_LEG)

    write_usb_mic_enabled(False, path)
    assert (usb_mic_enabled(path), read_usb_mic_leg(path)) == (False, USB_MIC_RAW_XVF_LEG)
    assert (read_intent(path).valid, read_intent(path).absent) == (True, False)
    assert read_env_file(str(path))[USB_MIC_LEG_KEY] == USB_MIC_RAW_XVF_LEG

    with pytest.raises(ValueError):
        write_usb_mic_leg("  ", path)


def test_intent_reads_reject_symlinks_and_oversized_files(tmp_path: Path) -> None:
    target, link, oversized = (tmp_path / name for name in ("target.env", "link.env", "oversized.env"))
    target.write_text("JASPER_USB_MIC=enabled\n")
    link.symlink_to(target)
    oversized.write_bytes(b"JASPER_USB_MIC=enabled\n" + b"x" * 4096)
    for path in (link, oversized):
        assert (read_intent(path).valid, read_intent(path).absent, usb_mic_enabled(path)) == (False, False, False)


def test_usb_mic_leg_choices_follow_active_chip_beam_plan() -> None:
    choices = usb_mic_leg_choices({
        "JASPER_XVF_CHIP_BEAM_PLAN": "xvf_square_fixed_150_210",
    })

    assert [choice["value"] for choice in choices] == ["primary", "raw0", "chip_aec_150", "chip_aec_210"]
    assert [choice.get("comparison_only", False) for choice in choices] == [False, True, False, False]
    assert [choice.get("azimuth_deg") for choice in choices[2:]] == [150.0, 210.0]
    assert all(choice["label"] and choice["description"] for choice in choices)
    assert usb_mic_leg_choices({}) == choices[:1]


# --- what the page and /state read -----------------------------------------------


def _status(tmp_path: Path, relay: dict | None = None, *, revision: str = "0x0210", enabled: bool = True,
            usb_source: str = "enabled", plugged: bool = True) -> dict:
    intent, source_intent, gadget = (tmp_path / name for name in ("usb_mic.env", "source_intent.env", "gadget"))
    write_usb_mic_enabled(enabled, intent)
    source_intent.write_text(f"{intent_env_key(Source.USBSINK)}={usb_source}\n")
    if plugged:
        function = gadget / "functions/uac2.usb0"
        function.mkdir(parents=True)
        (function / "p_chmask").write_text("1\n")
        (gadget / "bcdDevice").write_text(f"{revision}\n")
        (tmp_path / "status.json").write_text(json.dumps({
            "updated_epoch_sec": 100.0, "state": "running", "host_streaming": True, **(relay or {})}))
    return build_usb_mic_status(
        {"bridge_active": True, "microphone": {"detected": True}, "audio_profile": {"active": "xvf_chip_aec"}},
        intent_path=intent, source_intent_path=source_intent, gadget_path=gadget,
        relay_status_path=tmp_path / "status.json", systemd_active=lambda _unit: plugged, now=100.5)


@pytest.mark.parametrize(("box", "facts"), [
    ({}, {"state": "streaming", "enabled": True, "advertised": True, "host_streaming": True, "toggle_enabled": True,
          "descriptor_revision_ok": True}),
    ({"revision": "0x0200"}, {"state": "degraded", "descriptor_revision_ok": False}),
    ({"relay": {"host_streaming": False, "audio_stalled": True, "source_stalled": True}}, {"state": "degraded"}),
    # An idle host clock is no fault, whatever its queue dropped.
    ({"relay": {"host_streaming": False, "audio_stalled": False, "sustained_drops": True}},
     {"state": "ready", "host_streaming": False}),
    # The microphone rides on USB Audio Input.
    ({"enabled": False, "usb_source": "disabled", "plugged": False},
     {"state": "off", "enabled": False, "toggle_enabled": False}),
    # USB reconnects to take the microphone away.
    ({"enabled": False}, {"state": "stopping", "enabled": False, "toggle_enabled": True}),
], ids=["streaming", "stale-descriptor", "stalled", "idle-host", "usb-audio-off", "stopping"])
def test_status_reports_streaming_only_when_descriptor_and_relay_are_live(
        monkeypatch, tmp_path: Path, box, facts) -> None:
    monkeypatch.setattr("jasper.usbsink.usb_mic.runtime_name", lambda: "Kitchen")
    # The assistant's pause is not an input to the USB export.
    (tmp_path / "mic_mute.env").write_text("JASPER_MIC_MUTED=1\n")

    status = _status(tmp_path, **box)

    assert status.items() >= facts.items()
    assert "mic_muted" not in status
    assert status["label"] == "Kitchen Mic"
    assert status["detail"]
    # A change drops the USB management link with the audio, so the page says so.
    assert bool(status["notice"])
    if status["state"] == "streaming":
        assert "Kitchen Mic" in status["detail"]


def test_each_cause_of_a_stall_has_words_of_its_own() -> None:
    causes = ({"source_stalled": True}, {"sustained_drops": True}, {})
    assert len({relay_audio_issue({"audio_stalled": True, **cause}) for cause in causes}) == len(causes)


def test_status_surfaces_relay_latency_and_loss_telemetry(tmp_path: Path) -> None:
    telemetry = {
        "source_age_basis": "bridge_emit_monotonic_v2",
        "source_age_scope": "bridge_emit_to_relay_dequeue",
        "source_age_sample_count": 100,
        "source_age_samples_appended": 1234,
        "source_age_window_generation": 4,
        "source_age_window_started_epoch_sec": 95.0,
        "source_age_ms_p50": 31.2,
        "source_age_ms_p95": 47.8,
        "source_age_ms_p99": 52.1,
        "packets_lost": 2,
        "sequence_resets": 1,
        "sequence_reorders": 2,
        "sequence_discontinuities": 3,
        "periods_dropped_streaming": 3,
        "periods_dropped_idle": 40,
        "drop_regime_basis": "status_interval_host_hw_ptr_advance",
        "writer_fill_ms": 15.75,
        "writer_target_ms": 20.0,
        "writer_pcm_rate_hz": 16_000,
        "writer_pcm_period_frames": 160,
        "writer_pcm_buffer_frames": 640,
        "writer_splices": 2,
        "writer_xruns": 0,
        "writer_resets": 1,
    }
    status = _status(tmp_path, {"schema_version": 3, **telemetry})
    assert status.items() >= {"relay_schema_version": 3, **telemetry}.items()


# --- the ALSA writer --------------------------------------------------------------


def test_usb_mic_transport_uses_one_aec_frame_and_conservative_buffers() -> None:
    assert (QUEUE_PERIODS, ALSA_PERIODS, ALSA_PERIOD_FRAMES, ALSA_BUFFER_FRAMES) == (2, 4, 160, 640)
    assert ALSA_PERIOD_BYTES == PERIOD_BYTES // 2
    assert mic_relay.WRITER_POLL_SECONDS < mic_relay.ALSA_PERIOD_MS / 1000.0


class _FakePcm:
    """A gadget PCM. ``ring``, if any, is the host clock its writes feed."""

    def __init__(self, *write_results: int, ring: "_ClockedRing | None" = None, **info: int) -> None:
        self.writes: list[bytes] = []
        self.write_results = deque(write_results)
        self.ring = ring
        self.dropped = self.closed = False
        self.info_values = {"rate": 16_000, "channels": 1, "period_size": 160, "buffer_size": 640, **info}

    def info(self) -> dict[str, int]:
        return dict(self.info_values)

    def write(self, data: bytes) -> int:
        self.writes.append(data)
        written = self.write_results.popleft() if self.write_results else ALSA_PERIOD_FRAMES
        if written > 0 and self.ring:
            self.ring.appl_ptr += written * 3
        return written

    def state(self) -> int:
        return 3

    def drop(self) -> None:
        self.dropped = True

    def close(self) -> None:
        self.closed = True


class _ClockedRing:
    """The host's 48 kHz view of the ring: pointers move as it plays."""

    hw_ptr = appl_ptr = 0

    def __call__(self) -> HostPcmSnapshot:
        return HostPcmSnapshot(True, self.hw_ptr, self.appl_ptr)


class _FakeAlsa:
    PCM_PLAYBACK = 0
    PCM_NONBLOCK = 1
    PCM_FORMAT_S16_LE = 2
    PCM_STATE_XRUN = 4
    ALSAAudioError = RuntimeError

    def __init__(self, *pcms: _FakePcm | Exception) -> None:
        self.pcms = list(pcms)
        self.calls: list[dict] = []

    def PCM(self, **kwargs):
        self.calls.append(kwargs)
        pcm = self.pcms.pop(0)
        if isinstance(pcm, Exception):
            raise pcm
        return pcm


@pytest.fixture
def make_sink():
    """An AlsaGadgetSink over these PCMs, past its settling writes and with the
    host clock last seen at ``hw_ptr``; no writer thread runs."""
    sinks = []

    def build(*pcms: _FakePcm | Exception, status=HostPcmSnapshot(True, 200, 1160), hw_ptr: int = 100):
        alsa = _FakeAlsa(*pcms)
        sink = AlsaGadgetSink(
            alsaaudio_module=alsa, status_reader=status if callable(status) else lambda: status, start_thread=False)
        sinks.append(sink)
        sink._settling = False
        sink._last_hw_ptr = hw_ptr
        sink._frozen_since_monotonic = 1.0
        return sink, alsa

    yield build
    for sink in sinks:
        sink.close()


def test_alsa_gadget_sink_opens_nonblocking_playback_pcm(make_sink) -> None:
    pcm = _FakePcm()
    _sink, alsa = make_sink(pcm)
    assert alsa.calls == [{
        "type": alsa.PCM_PLAYBACK, "mode": alsa.PCM_NONBLOCK, "device": mic_relay.UAC2_DEVICE, "rate": 16_000,
        "channels": 1, "format": alsa.PCM_FORMAT_S16_LE, "periodsize": 160, "periods": 4}]
    assert pcm.writes == [SILENCE] * 4


def test_alsa_gadget_sink_refuses_a_pcm_it_cannot_use(make_sink) -> None:
    other_geometry = _FakePcm(buffer_size=1280)
    for pcm in (other_geometry, RuntimeError("device busy")):
        with pytest.raises(mic_relay.RelayError):
            make_sink(pcm)
    assert other_geometry.closed is True


def test_source_frame_splits_into_two_exact_alsa_periods() -> None:
    frame = QueuedFrame(123, 7, b"\x01\x02" * (PERIOD_BYTES // 4) + b"\x03\x04" * (PERIOD_BYTES // 4))
    periods = _split_writer_periods(frame)
    assert [period.pcm for period in periods] == _halves(frame.pcm)
    assert [len(period.pcm) for period in periods] == [320, 320]
    assert [period.record_source_age for period in periods] == [False, True]


def test_writer_sanitizes_frozen_idle_once_with_only_silence(make_sink) -> None:
    first, sanitized, spare = _FakePcm(), _FakePcm(), _FakePcm()
    sink, alsa = make_sink(first, sanitized, spare, status=HostPcmSnapshot(True, 100, 2020))
    sink.queue.put(QueuedFrame(1, 1, _audio(b"\x55\xaa")))

    sink._writer_step(now_monotonic=1.25)
    assert (first.dropped, first.closed) == (True, True)
    assert sanitized.writes == [SILENCE] * 4

    sink._writer_step(now_monotonic=1.50)
    assert len(alsa.calls) == 2
    assert spare.writes == []


def test_writer_resume_reset_primes_silence_then_only_freshest_audio(make_sink) -> None:
    resumed = _FakePcm()
    sink, _alsa = make_sink(_FakePcm(), resumed, status=HostPcmSnapshot(True, 200, 2120))
    fresh = _audio(b"\x33\x44")
    sink.queue.put(QueuedFrame(1, 1, _audio(b"\x11\x22")))
    sink.queue.put(QueuedFrame(2, 2, fresh))
    sink._idle_sanitized = True

    sink._writer_step(now_monotonic=1.25)

    assert resumed.writes == [SILENCE] * 2 + _halves(fresh)
    assert sink.writer_snapshot().resets == 1


def test_writer_measures_the_age_of_each_frame_it_writes(monkeypatch, make_sink) -> None:
    pcm, audio = _FakePcm(), _audio(b"\x01\x02")
    sink, _alsa = make_sink(pcm)
    pcm.writes.clear()
    packet = _packet(7, 1_000_000_000, audio)
    frame = _decode_audio_packet(packet, received_monotonic_ns=9_000_000_000)
    assert (frame, len(packet)) == (QueuedFrame(1_000_000_000, 7, audio), PACKET_BYTES)
    sink.queue.put(frame)
    monkeypatch.setattr(mic_relay.time, "clock_gettime_ns", lambda _clock: 1_050_000_000)

    sink._writer_step(now_monotonic=2.0)

    assert pcm.writes == _halves(audio)
    assert (sink.source_age_snapshot().samples_ms, sink.source_age_snapshot().samples_appended) == ((50.0,), 1)
    assert _source_age_percentiles(sink.source_age_snapshot().samples_ms) == {
        "source_age_ms_p50": 50.0, "source_age_ms_p95": 50.0, "source_age_ms_p99": 50.0}


# Fill = (appl - hw) / 48 ms: 40 ms, 5 ms and 35 ms.
@pytest.mark.parametrize(("appl_ptr", "held", "queued", "written", "pending", "splices"), [
    # Newer audio replaces held audio only at the high watermark.
    (2120, b"\x01\x02", b"\x03\x04", [], b"\x03\x04", 1),
    # Silence goes in only when the ring is low and the source stays empty.
    (440, None, None, [SILENCE] * 2, None, 1),
    # A write is never projected above the high watermark.
    (1880, None, b"\x03\x04", [], b"\x03\x04", 0),
], ids=["replaces-held-audio", "silence-when-low", "waits-below-the-watermark"])
def test_writer_keeps_the_ring_between_its_watermarks(
        make_sink, appl_ptr, held, queued, written, pending, splices) -> None:
    pcm = _FakePcm()
    sink, _alsa = make_sink(pcm, status=HostPcmSnapshot(True, 200, appl_ptr))
    pcm.writes.clear()
    if held:
        sink._pending.extend(_split_writer_periods(QueuedFrame(1, 1, _audio(held))))
    if queued:
        sink.queue.put(QueuedFrame(2, 2, _audio(queued)))

    sink._writer_step(now_monotonic=2.0)

    assert pcm.writes == written
    assert [period.pcm for period in sink._pending] == (_halves(_audio(pending)) if pending else [])
    assert sink.writer_snapshot().splices == splices
    if not splices:
        assert sink.writer_snapshot().fill_ms == 35.0


@pytest.mark.parametrize(("result", "pending", "splices", "xruns"), [
    # Backpressure drops the attempted period; a negative or short write is an xrun.
    (0, 1, 1, 0), (-32, 0, 0, 1), (80, 0, 0, 1)])
def test_writer_survives_a_write_that_does_not_take_a_whole_period(
        make_sink, result, pending, splices, xruns) -> None:
    broken, recovered = _FakePcm(160, 160, 160, 160, result), _FakePcm()
    sink, _alsa = make_sink(broken, recovered)
    sink.queue.put(QueuedFrame(1, 1, bytes(PERIOD_BYTES)))

    sink._writer_step(now_monotonic=2.0)

    snapshot = sink.writer_snapshot()
    assert (len(sink._pending), snapshot.splices, snapshot.xruns, broken.closed) == (
        pending, splices, xruns, bool(xruns))
    assert recovered.writes == [SILENCE] * 4 * xruns


def test_writer_bounds_repeated_xrun_recovery(make_sink) -> None:
    sink, _alsa = make_sink(*(_FakePcm() for _ in range(7)))
    for index in range(5):
        sink._recover_xrun(detail="test", now_monotonic=1.0 + index)
    with pytest.raises(mic_relay.RelayError):
        sink._recover_xrun(detail="test", now_monotonic=6.0)


def test_writer_fails_after_a_bounded_grace_without_a_plausible_fill(make_sink) -> None:
    for appl_ptr in (199, 2200, None):
        assert AlsaGadgetSink._fill_from_snapshot(HostPcmSnapshot(True, 200, appl_ptr)) is None
    sink, _alsa = make_sink(_FakePcm(), status=HostPcmSnapshot(True, 200, None))
    sink._writer_step(now_monotonic=2.0)
    with pytest.raises(mic_relay.RelayError):
        sink._writer_step(now_monotonic=4.1)


def test_writer_sustains_clocked_ring_and_has_catch_up_authority(make_sink) -> None:
    ring = _ClockedRing()
    sink, _alsa = make_sink(_FakePcm(ring=ring), status=ring, hw_ptr=480)
    ring.hw_ptr = 720

    for tick in range(1, 401):
        if tick % 4 == 1:
            sink.queue.put(QueuedFrame(tick, tick, _audio(bytes([tick % 251 + 1, 0]))))
        ring.hw_ptr += 240
        assert ring.hw_ptr <= ring.appl_ptr
        sink._writer_step(now_monotonic=2.0 + tick * 0.005)
        fill_ms = (ring.appl_ptr - ring.hw_ptr) / 48.0
        assert 20.0 <= fill_ms <= 40.0

    assert sink.writer_snapshot() == WriterSnapshot(fill_ms, 0, 0, 0)


def test_writer_writes_two_periods_to_recover_from_missed_deadline(make_sink) -> None:
    ring, audio = _ClockedRing(), _audio(b"\x12\x34")
    pcm = _FakePcm(ring=ring)
    sink, _alsa = make_sink(pcm, status=ring, hw_ptr=960)
    pcm.writes.clear()
    ring.hw_ptr = 1920
    sink.queue.put(QueuedFrame(1, 1, audio))

    sink._writer_step(now_monotonic=2.02)

    assert pcm.writes == _halves(audio)
    assert sink.writer_snapshot().fill_ms == 20.0


def test_source_age_window_reset_clears_prior_session(monkeypatch, make_sink) -> None:
    sink, _alsa = make_sink(_FakePcm())
    sink._source_ages_ms = deque((10.0, 20.0), maxlen=512)
    sink._source_age_generation = 3
    sink._source_age_started_epoch_sec = 100.0
    monkeypatch.setattr(mic_relay.time, "time", lambda: 200.0)
    sink.reset_source_age_window()
    assert sink.source_age_snapshot() == SourceAgeSnapshot((), 4, 200.0)
    assert set(_source_age_percentiles(sink.source_age_snapshot().samples_ms).values()) == {None}


# --- the relay --------------------------------------------------------------------


def _packet(seq: int, bridge_emit_ns: int, pcm: bytes, *, magic=USB_MIC_PACKET_MAGIC,
            version=USB_MIC_PACKET_VERSION, flags: int = 0) -> bytes:
    """What the AEC bridge's USB mic leg sends."""
    return struct.pack(USB_MIC_HEADER_STRUCT, magic, version, flags, seq, bridge_emit_ns) + pcm


@pytest.mark.parametrize("packet", [
    _packet(1, 1_000, bytes(PERIOD_BYTES), magic=b"NO"),
    _packet(1, 1_000, bytes(PERIOD_BYTES), version=99),
    _packet(1, 1_000, bytes(PERIOD_BYTES), flags=1),
    _packet(1, 0, bytes(PERIOD_BYTES)),
    # Emitted after it was received.
    _packet(1, 2_001, bytes(PERIOD_BYTES)),
    bytes(PERIOD_BYTES),
], ids=["magic", "version", "flags", "no-stamp", "future-stamp", "no-header"])
def test_relay_rejects_malformed_v2_headers(packet: bytes) -> None:
    assert _decode_audio_packet(packet, received_monotonic_ns=2_000) is None


class _StopRelay(Exception):
    pass


class _FakeSocket:
    def __init__(self, *packets: bytes) -> None:
        self.packets = list(packets)

    def recvfrom(self, *_args):
        if not self.packets:
            raise _StopRelay
        return self.packets.pop(0), None

    def __getattr__(self, _name):
        return lambda *_args: None


class _FakeSink:
    """Takes the relay's frames; it is also its own queue."""

    def __init__(self, *, drops_each: int = 0) -> None:
        self.queue = self
        self.frames: list[QueuedFrame] = []
        self.drops_each = drops_each
        self.dropped = self.age_window_resets = 0

    def put(self, frame: QueuedFrame) -> None:
        self.frames.append(frame)
        self.dropped += self.drops_each

    def check(self) -> None:
        pass

    def close(self) -> None:
        pass

    def progress_monotonic(self) -> float:
        return 1.4

    def source_age_snapshot(self) -> SourceAgeSnapshot:
        return SourceAgeSnapshot((10.0, 20.0, 30.0), self.age_window_resets, 900.0)

    def writer_snapshot(self) -> WriterSnapshot:
        return WriterSnapshot(20.0, 2, 0, 1)

    def reset_source_age_window(self) -> None:
        self.age_window_resets += 1


def _run_relay(monkeypatch, sink: _FakeSink, *packets: bytes, host=lambda: HostPcmSnapshot(False, None),
               on_status=lambda *_args: None) -> None:
    monkeypatch.setattr(mic_relay.signal, "signal", lambda *_args: None)
    monkeypatch.setattr(mic_relay.socket, "socket", lambda *_args: _FakeSocket(*packets))
    monkeypatch.setattr(mic_relay, "AlsaGadgetSink", lambda: sink)
    monkeypatch.setattr(mic_relay, "_read_host_pcm_status", host)
    monkeypatch.setattr(mic_relay, "_write_status", on_status)
    with pytest.raises(_StopRelay):
        mic_relay.run_relay()


def test_relay_forwards_nonzero_pcm_unchanged(monkeypatch) -> None:
    """Assistant pause cannot turn the independent USB export into silence."""
    sink = _FakeSink()
    _run_relay(monkeypatch, sink, _packet(7, 1, _audio(b"\x01\x02")))
    assert [frame.pcm for frame in sink.frames] == [_audio(b"\x01\x02")]


def test_relay_reports_v2_loss_percentiles_and_drop_regimes(monkeypatch) -> None:
    statuses: list[dict] = []

    def capture_status(_path: str, payload: dict) -> None:
        statuses.append(payload)
        if len(statuses) == 3:
            raise _StopRelay

    monotonic = iter((1_000.0, 1_000.1, 1_000.2, 1_000.7, 1_000.8, 1_001.3, 1_001.4))
    host = iter(HostPcmSnapshot(True, hw_ptr) for hw_ptr in (100, 100, 200))
    monkeypatch.setattr(mic_relay.time, "monotonic", lambda: next(monotonic))
    monkeypatch.setattr(mic_relay.time, "clock_gettime_ns", lambda _clock: 2_000_000_000)
    sink = _FakeSink(drops_each=1)
    _run_relay(monkeypatch, sink, *(_packet(seq, 1_000_000_000 + seq, bytes(PERIOD_BYTES)) for seq in (0, 1, 3)),
               host=lambda: next(host), on_status=capture_status)

    # A stopped relay publishes the same counters.
    *_, status, stopped = statuses
    assert (status["state"], stopped["state"]) == ("running", "stopped")
    assert stopped["packets_lost"] == 1
    assert sink.age_window_resets == 2
    assert status.items() >= {
        "packets_lost": 1,
        "sequence_resets": 0,
        "sequence_reorders": 0,
        "sequence_discontinuities": 0,
        "source_age_scope": "bridge_emit_to_alsa_write",
        "source_age_window_generation": 2,
        "source_age_window_started_epoch_sec": 900.0,
        "source_age_samples_appended": 0,
        "source_age_ms_p50": 20.0,
        "source_age_ms_p95": 30.0,
        "source_age_ms_p99": 30.0,
        "periods_dropped_idle": 2,
        "periods_dropped_streaming": 1,
        "periods_dropped": 3,
        "drop_regime_basis": "status_interval_host_hw_ptr_advance",
        "writer_fill_ms": 20.0,
        "writer_pcm_rate_hz": 16_000,
        "writer_pcm_period_frames": 160,
        "writer_pcm_buffer_frames": 640,
        "writer_splices": 2,
        "writer_xruns": 0,
        "writer_resets": 1,
    }.items()


def test_status_writer_owns_schema_and_timestamp(monkeypatch, tmp_path: Path) -> None:
    path = tmp_path / "status.json"
    monkeypatch.setattr(mic_relay.time, "time", lambda: 123.5)
    mic_relay._write_status(str(path), {"schema_version": 2, "updated_epoch_sec": 1.0, "state": "running"})
    assert json.loads(path.read_text()) == {"schema_version": 4, "updated_epoch_sec": 123.5, "state": "running"}


# --- loss, drops and the host clock ------------------------------------------------


@pytest.mark.parametrize(("last", "seen", "lost", "counted"), [
    (None, (0, 1, 3), [0, 0, 1], (0, 0, 0)),
    (0xFFFFFFFF, (0,), [0], (0, 0, 0)),
    (0x80000001, (0, 1), [0, 0], (1, 0, 0)),
    (100, (99, 101), [0, 0], (0, 1, 0)),
    (0, (4098,), [0], (0, 0, 1)),
], ids=["loss", "wrap", "reset", "reorder", "discontinuity"])
def test_sequence_tracker_counts_only_plausible_forward_loss(last, seen, lost, counted) -> None:
    tracker = SequenceTracker(last_seq=last)
    assert [tracker.observe(seq) for seq in seen] == lost
    assert (tracker.resets, tracker.reorders, tracker.discontinuities) == counted


def test_relay_splits_drops_by_regime() -> None:
    counters = DropRegimeCounters()
    for dropped, advancing in ((3, False), (2, True), (0, True)):
        counters.record(dropped, host_clock_advancing=advancing)
    assert (counters.idle, counters.streaming) == (3, 2)


@pytest.mark.parametrize(("pointers", "advanced"), [
    ([(100, None), (200, None), (200, None)], [False, True, False]),
    # A pointer that restarts at zero is no advance.
    ([(10_000, 11_000), (0, 1920), (480, 1920)], [False, False, True]),
], ids=["interval", "reset"])
def test_host_progress_reports_only_the_advance_of_this_interval(pointers, advanced) -> None:
    tracker = HostProgressTracker()
    assert [tracker.observe(HostPcmSnapshot(True, *pointer), now_monotonic=1.0 + step / 2)
            for step, pointer in enumerate(pointers)] == advanced


@pytest.mark.parametrize(("observed", "now", "drops", "healthy", "streaming"), [
    ([(100, 1.0), (200, 1.5)], 1.6, False, True, True),
    ([(100, 1.0), (200, 1.5)], 1.6, True, False, False),
    # An idle host is ready, whether it ever streamed or not.
    ([(100, 1.0), (100, 3.5)], 3.5, True, True, False),
    ([(100, 1.0), (200, 1.2), (200, 3.5)], 3.5, True, True, False),
], ids=["streaming", "sustained-drops", "never-started", "went-idle"])
def test_host_streaming_requires_advancing_host_and_sink_progress(observed, now, drops, healthy, streaming) -> None:
    tracker = HostProgressTracker()
    for hw_ptr, at in observed:
        tracker.observe(HostPcmSnapshot(True, hw_ptr), now_monotonic=at)
    health = _audio_health_snapshot(
        now_monotonic=now, started_monotonic=1.0, last_packet_monotonic=now - 0.1,
        last_sink_progress_monotonic=min(now - 0.1, 1.5), host_snapshot=HostPcmSnapshot(True, observed[-1][0]),
        host_progress=tracker, sustained_drops=drops)
    assert (health["audio_healthy"], health["host_streaming"]) == (healthy, streaming)
    if not healthy:
        assert (health["source_stalled"], health["sustained_drops"]) == (False, True)


def test_host_pcm_status_parser_reads_hw_and_application_pointers(tmp_path: Path) -> None:
    status = tmp_path / "status"
    status.write_text("state: RUNNING\nhw_ptr      : 4800\nappl_ptr    : 6240\n")
    assert _read_host_pcm_status(status) == HostPcmSnapshot(True, 4800, 6240)
