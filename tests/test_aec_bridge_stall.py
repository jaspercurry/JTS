# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for jasper-aec-bridge stall-recovery.

The bridge's mic input is a PortAudio `InputStream` that is opened
once at startup and runs until process exit. When the underlying
ALSA capture PCM enters an unrecoverable state (typically a USB
underrun on the XVF chip's UAC2 capture endpoint), PortAudio
silently stops invoking the registered callback — no exception,
no error code, no recovery hook. The bridge sits there, draining
nothing onto its mic queue.

Without stall detection, `_aec_loop` would log a per-second
    warning forever, never sending fresh UDP mic frames, and the
    wake-word detector reading udp:9876 would stay deaf. This was
hit in production on 2026-05-11: ~10 minutes of silent failure,
"Hey Jarvis" got no response, no audible cue.

These tests pin the contract:
  - Threshold breach → `BridgeStalled` raised → process exits 1
    → systemd `Restart=on-failure` revives with a fresh stream.
  - Successful frame resets the counter (so a brief 1-2 s ALSA
    stutter doesn't flap the daemon).
"""
from __future__ import annotations

from dataclasses import replace
import logging
import os
from queue import Empty
import struct
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pytest

from jasper.cli import aec_bridge
from jasper.cli.aec_bridge import (
    BridgeStalled,
    _aec_loop,
    _shutdown,
)
from jasper.aec.bridge_capture import FRAME_SAMPLES
from jasper.aec.bridge_config import OUT_HOST, leg_default_port
from jasper.aec.bridge_telemetry import OUT_FRAME_BYTES, BridgeStats
from jasper.audio_routes.usb_mic import USB_MIC_HEADER_BYTES, USB_MIC_HEADER_STRUCT
from jasper.cues.registry import (
    VOICE_ASSETS_MISSING_CUE_SLUG,
)
from tests._log_events import event_fields
from tests._sounddevice_stub import stub_sounddevice
# The voice daemon's boot-park pins own these fakes; both parks now play
# through the same jasper.cues.park seam, so they are shared, not re-rolled.
from jasper.mics import xvf3800
from tests._playout import FakeTts
from tests.test_voice_input_gate import _ParkCues

# jasper.cli.aec_bridge reads ports off BridgeConfig / leg_default_port at
# runtime, never module-level constants — compute the expected values the
# same way the tests below assert against.
OUT_PORT = leg_default_port("on")
OUT_PORT_RAW0 = leg_default_port("raw0")
PLAN = xvf3800.SQUARE_FIXED_150_210_PLAN


class _AlwaysEmptyQ:
    """Queue stub whose `get` always raises Empty without blocking.
    Bypasses the real 1-second wait so the test runs in ms."""

    def get(self, timeout=None):
        raise Empty

    def get_nowait(self):
        raise Empty

    def qsize(self):
        return 0


class _ScriptedMicQ:
    """Mic-queue stub driven by a list of (Empty | bytes) items.
    When the script is exhausted, sets `_shutdown` and raises Empty
    so the loop exits cleanly (no BridgeStalled needed).

    Looks up the bridge module's `_shutdown` at call time (not at
    import) so `_aec_loop` and this queue always share the live Event.
    """

    def __init__(self, script):
        self._script = list(script)
        self._i = 0

    def get(self, timeout=None):
        if self._i >= len(self._script):
            aec_bridge._shutdown.set()  # live module ref, reload-safe
            raise Empty
        item = self._script[self._i]
        self._i += 1
        if item is Empty:
            raise Empty
        return item

    def get_nowait(self):
        # Same semantics as get() but never blocks. Used by the
        # raw0_q drain in _aec_loop.
        return self.get(timeout=0)

    def qsize(self):
        return max(0, len(self._script) - self._i)


@pytest.fixture(autouse=True)
def _reset_shutdown_and_stub_sd(monkeypatch):
    """Each test gets a clean `_shutdown` and stubbed PortAudio bindings.

    `_shutdown` is cleared through both the module attribute and this file's
    imported alias, because the loop's own check goes through the module-dict
    lookup. The `sounddevice` stub lands in `sys.modules`, which is what the
    device validators' function-local import reads.
    """
    aec_bridge._shutdown.clear()
    _shutdown.clear()
    stub_sounddevice(monkeypatch)
    aec_bridge._bridge_stats.reset()
    yield
    aec_bridge._shutdown.clear()
    _shutdown.clear()
    aec_bridge._bridge_stats.reset()


def test_bridge_stats_reference_input_is_null_before_first_frame(
    monkeypatch,
) -> None:
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(aec_bridge.time, "monotonic", lambda: clock.now)
    stats = BridgeStats(aec_bridge._STATS_IDENTITY)
    stats.reset(
        reference_source="outputd_udp",
        reference_endpoint="127.0.0.1:9891",
    )

    assert stats.snapshot()["reference_input"] == {
        "source": "outputd_udp",
        "endpoint": "127.0.0.1:9891",
        "frames_enqueued": 0,
        "last_frame_age_ms": None,
        "snapshot_monotonic_ms": 100_000,
        "process_age_ms": 0,
    }


def test_bridge_stats_reference_input_block_is_bounded_and_additive() -> None:
    stats = BridgeStats(aec_bridge._STATS_IDENTITY)
    snapshot = stats.snapshot()

    assert snapshot["schema_version"] == 5
    assert set(snapshot["reference_input"]) == {
        "source",
        "endpoint",
        "frames_enqueued",
        "last_frame_age_ms",
        "snapshot_monotonic_ms",
        "process_age_ms",
    }
    assert isinstance(snapshot["counters"], dict)


def _pcm(value: int) -> bytes:
    return np.full(FRAME_SAMPLES, value, dtype=np.int16).tobytes()


def _frames(base: int, n: int = 4) -> list[bytes]:
    return [_pcm(base + i) for i in range(n)]


def _run_loop(mic_script, *, chip150=None, chip210=None, raw0_q=None,
              ref_q=None, config=None):
    """Drive the real loop on the square plan with chip_aec_150 primary."""
    _aec_loop(
        ref_q or _AlwaysEmptyQ(),
        _ScriptedMicQ(mic_script),
        raw0_q=raw0_q,
        chip_aec_qs={
            "chip_aec_150": _ScriptedMicQ(chip150 or []),
            "chip_aec_210": _ScriptedMicQ(chip210) if chip210 else _AlwaysEmptyQ(),
        },
        chip_beam_plan=PLAN,
        chip_aec_primary_leg="chip_aec_150",
        config=config,
    )


class _Sockets:
    """`socket.socket` substitute; finds each leg's socket by destination."""

    def __init__(self, monkeypatch):
        import socket as real_socket

        self.created: list[MagicMock] = []
        self.fail_ports: set[int] = set()
        monkeypatch.setattr(real_socket, "socket", self._make)

    def _make(self, *_a, **_kw):
        sock = MagicMock()
        sock.sendto.side_effect = self._send
        self.created.append(sock)
        return sock

    def _send(self, _packet, dest):
        if dest[1] in self.fail_ports:
            raise BlockingIOError("send buffer full")

    def sent_to(self, port: int) -> list[bytes]:
        return [
            call.args[0]
            for sock in self.created
            for call in sock.sendto.call_args_list
            if call.args[1] == (OUT_HOST, port)
        ]


@pytest.fixture
def quiet_loop(monkeypatch):
    monkeypatch.setenv("JASPER_AEC_STALL_RESTART_SEC", "0")
    monkeypatch.delenv("JASPER_AEC_MIC_GAIN_DB", raising=False)
    monkeypatch.delenv("JASPER_MIC_DEVICE_CHIP_AEC_150", raising=False)
    monkeypatch.delenv("JASPER_MIC_DEVICE_CHIP_AEC_210", raising=False)
    return _Sockets(monkeypatch)


def test_raises_bridge_stalled_at_threshold(monkeypatch):
    """N consecutive empty-mic seconds = `BridgeStalled` raised,
    so `main()` returns 1 and systemd restarts us."""
    monkeypatch.setenv("JASPER_AEC_STALL_RESTART_SEC", "3")

    with pytest.raises(BridgeStalled) as excinfo:
        _aec_loop(_AlwaysEmptyQ(), _AlwaysEmptyQ(), chip_beam_plan=PLAN)

    assert "3s" in str(excinfo.value)
    assert aec_bridge._bridge_stats.snapshot()["counters"]["frames_processed"] == 0


def test_counter_resets_on_successful_frame(monkeypatch, quiet_loop):
    """A 2-second stutter followed by a recovering mic stream must
    NOT trip the 3-second threshold — only *consecutive* empties count."""
    monkeypatch.setenv("JASPER_AEC_STALL_RESTART_SEC", "3")

    _run_loop([Empty, Empty, _pcm(1), Empty], chip150=[_pcm(2)])

    assert aec_bridge._bridge_stats.snapshot()["counters"]["frames_processed"] == 1


def test_disabled_when_threshold_is_zero(quiet_loop):
    """`JASPER_AEC_STALL_RESTART_SEC=0` logs forever instead of exiting."""
    _run_loop([Empty] * 10)

    assert aec_bridge._bridge_stats.snapshot()["counters"]["frames_processed"] == 0


def test_aec_loop_forwards_the_primary_chip_beam_only_by_default(quiet_loop):
    """Four frames in -> one 1280-sample packet on :9876 carrying the primary
    beam; no extra fixed-beam outputs open without the reconciler's opt-in."""
    chip150, chip210 = _frames(1000), _frames(2000)

    _run_loop(_frames(1), chip150=chip150, chip210=chip210)

    assert quiet_loop.sent_to(OUT_PORT) == [b"".join(chip150)]
    assert len(quiet_loop.sent_to(OUT_PORT)[0]) == OUT_FRAME_BYTES
    assert quiet_loop.sent_to(leg_default_port("chip_aec_210")) == []
    sent = aec_bridge._bridge_stats.snapshot()["counters"]["packets_sent_by_leg"]
    assert {leg: n for leg, n in sent.items() if n} == {"on": 1}
    assert all(sock.close.called for sock in quiet_loop.created)


def test_aec_loop_skips_a_frame_with_no_primary_beam(quiet_loop, caplog):
    caplog.set_level(logging.WARNING, logger="jasper.aec_bridge")

    _run_loop(_frames(1), chip150=[], chip210=_frames(2000))

    assert quiet_loop.sent_to(OUT_PORT) == []
    assert event_fields(caplog, "aec_bridge.chip_primary_missing")["leg"] == "chip_aec_150"


def test_raw0_sendto_failure_does_not_affect_the_primary_stream(quiet_loop):
    """Independent sockets, independent failure domains."""
    quiet_loop.fail_ports.add(OUT_PORT_RAW0)
    chip150 = _frames(1000)

    _run_loop(_frames(1), chip150=chip150, raw0_q=_ScriptedMicQ(_frames(3000)))

    assert quiet_loop.sent_to(OUT_PORT) == [b"".join(chip150)]
    assert len(quiet_loop.sent_to(OUT_PORT_RAW0)) == 1


def test_aec_loop_emits_raw0_on_its_own_port(quiet_loop):
    raw0_frames = _frames(3000)

    _run_loop(_frames(1), chip150=_frames(1000), raw0_q=_ScriptedMicQ(raw0_frames))

    assert quiet_loop.sent_to(OUT_PORT_RAW0) == [b"".join(raw0_frames)]


@pytest.mark.parametrize(
    "raw0_supplied", [True, False],
    ids=["raw0-drained", "window-drained-no-raw0"],
)
def test_chip_rms_window_reports_the_raw_capture_level(
    quiet_loop, caplog, raw0_supplied,
):
    """The chip beams are already cancelled, so doctor's near-end gate needs
    the uncancelled capture channel. A window that drained no raw0 frames
    publishes the capture lane rather than zero, so the gate never reads a
    silent mic."""
    # `last_log` starts at 0.0, so the first frame closes a window: each
    # level below is the RMS of exactly one constant-amplitude frame.
    near, raw0 = 800, 2_900
    caplog.set_level(logging.INFO, logger="jasper.aec_bridge")

    _run_loop(
        [_pcm(near)] * 4,
        chip150=[_pcm(300)] * 4,
        chip210=[_pcm(near)] * 4,
        raw0_q=_ScriptedMicQ([_pcm(raw0)] * 4) if raw0_supplied else None,
    )

    rms_lines = [m for m in caplog.messages if m.startswith("chip_aec rms")]
    window = aec_bridge._bridge_stats.snapshot()["rms"]["windows"][-1]

    assert rms_lines, caplog.messages
    assert window["mic"] == (raw0 if raw0_supplied else near)
    assert raw0_supplied == all("raw0=" in m for m in rms_lines)


def test_aec_loop_chip_aec_extra_beams_are_explicit_opt_in(monkeypatch, quiet_loop):
    """The reconciler advertises optional chip-beam wake detector channels
    with JASPER_MIC_DEVICE_CHIP_AEC_*; only then does the bridge emit them."""
    monkeypatch.setenv("JASPER_MIC_DEVICE_CHIP_AEC_150", "udp:9887")
    monkeypatch.setenv("JASPER_MIC_DEVICE_CHIP_AEC_210", "udp:9888")
    chip150, chip210 = _frames(1000), _frames(2000)

    _run_loop(_frames(1), chip150=chip150, chip210=chip210)

    assert quiet_loop.sent_to(OUT_PORT) == [b"".join(chip150)]
    assert quiet_loop.sent_to(leg_default_port("chip_aec_150")) == [b"".join(chip150)]
    assert quiet_loop.sent_to(leg_default_port("chip_aec_210")) == [b"".join(chip210)]


def _usb_config(monkeypatch, usb_mic_leg="primary"):
    monkeypatch.setattr(
        aec_bridge.time, "clock_gettime_ns", MagicMock(side_effect=(1, 2, 3, 4)),
    )
    return replace(
        aec_bridge.BridgeConfig.from_env(),
        emit_usb_host_mic=True,
        usb_mic_leg=usb_mic_leg,
    )


def _usb_payloads(sockets, config) -> list[bytes]:
    return [
        packet[USB_MIC_HEADER_BYTES:]
        for packet in sockets.sent_to(config.out_port_usb_host_mic)
    ]


def test_aec_loop_selects_timestamped_emitter_for_usb_host(monkeypatch, quiet_loop):
    config = _usb_config(monkeypatch)
    chip150 = _frames(1000)

    _run_loop(_frames(1), chip150=chip150, config=config)

    assert quiet_loop.sent_to(config.out_port) == [b"".join(chip150)]
    packets = quiet_loop.sent_to(config.out_port_usb_host_mic)
    assert [p[USB_MIC_HEADER_BYTES:] for p in packets] == chip150
    assert [
        struct.unpack(USB_MIC_HEADER_STRUCT, p[:USB_MIC_HEADER_BYTES])[3]
        for p in packets
    ] == [0, 1, 2, 3]


def test_usb_host_mic_selects_plan_beam_without_changing_voice_gain(
    monkeypatch, quiet_loop,
):
    monkeypatch.setenv("JASPER_AEC_MIC_GAIN_DB", "6")
    config = _usb_config(monkeypatch, "chip_aec_210")
    chip150, chip210 = _frames(1000), _frames(2000)

    _run_loop(_frames(1), chip150=chip150, chip210=chip210, config=config)

    gain_lin = 10.0 ** (6.0 / 20.0)
    gained = lambda frames: [  # noqa: E731
        aec_bridge._apply_mic_output_gain(f, gain_lin)[0] for f in frames
    ]
    assert quiet_loop.sent_to(config.out_port) == [b"".join(gained(chip150))]
    assert _usb_payloads(quiet_loop, config) == gained(chip210)
    assert aec_bridge._bridge_stats.snapshot()["active_capture_plan"][
        "usb_mic_source"
    ] == {
        "selection": "chip_aec_210",
        "mode": "chip_aec",
        "leg": "chip_aec_210",
        "fallback_active": False,
    }


def test_usb_host_mic_routes_existing_raw0_without_changing_managed_voice(
    monkeypatch, quiet_loop,
):
    """Raw comparison export reuses channel 2 and leaves :9876 on chip AEC."""
    monkeypatch.setenv("JASPER_AEC_MIC_GAIN_DB", "6")
    config = _usb_config(monkeypatch, "raw0")
    raw0_frames, chip150 = _frames(3000), _frames(1000)

    _run_loop(
        _frames(1), chip150=chip150, raw0_q=_ScriptedMicQ(raw0_frames),
        config=config,
    )

    gain_lin = 10.0 ** (6.0 / 20.0)
    assert quiet_loop.sent_to(config.out_port) == [b"".join(
        aec_bridge._apply_mic_output_gain(f, gain_lin)[0] for f in chip150
    )]
    assert _usb_payloads(quiet_loop, config) == raw0_frames
    assert quiet_loop.sent_to(config.out_port_raw0) == [b"".join(raw0_frames)]
    stats = aec_bridge._bridge_stats.snapshot()
    assert stats["active_capture_plan"]["usb_mic_source"] == {
        "selection": "raw0",
        "mode": "raw",
        "leg": "raw0",
        "fallback_active": False,
    }
    assert stats["active_capture_plan"]["beam_plan"]["primary_leg"] == "chip_aec_150"
    assert stats["counters"]["usb_mic_source_fallback_frames"] == 0


def test_usb_host_mic_raw0_never_falls_back_to_managed_voice(monkeypatch, quiet_loop):
    """A missing comparison frame is skipped, not relabeled clean audio."""
    config = _usb_config(monkeypatch, "raw0")
    chip150 = _frames(1000)

    _run_loop(_frames(1), chip150=chip150, raw0_q=_AlwaysEmptyQ(), config=config)

    assert quiet_loop.sent_to(config.out_port) == [b"".join(chip150)]
    assert _usb_payloads(quiet_loop, config) == []
    stats = aec_bridge._bridge_stats.snapshot()
    assert stats["active_capture_plan"]["usb_mic_source"]["fallback_active"] is False
    assert stats["counters"]["usb_mic_source_fallback_frames"] == 0


def test_usb_host_mic_missing_selected_beam_falls_back_to_primary(
    monkeypatch, quiet_loop,
):
    config = _usb_config(monkeypatch, "chip_aec_210")
    chip150 = _frames(1000)

    _run_loop(_frames(1), chip150=chip150, config=config)

    assert _usb_payloads(quiet_loop, config) == chip150
    stats = aec_bridge._bridge_stats.snapshot()
    assert stats["active_capture_plan"]["usb_mic_source"] == {
        "selection": "chip_aec_210",
        "mode": "chip_aec",
        "leg": "chip_aec_150",
        "fallback_active": True,
    }
    assert stats["counters"]["usb_mic_source_fallback_frames"] == len(chip150)


# ---------------------------------------------------------------------------
# main()'s exit contract: a permanent fault parks, a transient restarts.
#
# jasper-aec-bridge.service carries RestartSec=5 / StartLimitBurst=4 /
# StartLimitAction=reboot, so a fault systemd counts as a failure reboots the
# box in ~20 s and comes back to the same fault. The permanent faults exit
# on codes the unit lists in SuccessExitStatus + RestartPreventExitStatus
# (66 78) so the unit parks instead; BridgeStalled is transient and keeps 1.
# ---------------------------------------------------------------------------

_MIC_DEVICE = "test-array"


def _arm_main(monkeypatch, tmp_path, *, mic_ok=True):
    """Env + PortAudio stub that carry `main()` to the guard under test.

    Every toggle main() branches on is pinned here, so a shape below names
    only the one it flips and the caller's ambient environment cannot decide
    which guard fires.
    """
    monkeypatch.setenv(
        "JASPER_AEC_BRIDGE_STATS_PATH", str(tmp_path / "aec_bridge_stats.json")
    )
    monkeypatch.setenv("JASPER_AEC_MIC_DEVICE", _MIC_DEVICE)
    monkeypatch.setenv("JASPER_OUTPUTD_CHIP_REF_PCM", "hw:Array,0")
    monkeypatch.setattr(
        aec_bridge._mic_profile, "chip_beam_plan_from_env", lambda _env: PLAN,
    )

    def _query_devices(device, kind):
        if device == _MIC_DEVICE and not mic_ok:
            raise ValueError(f"no input device matching {device!r}")
        return {"name": device}

    sd_mod = MagicMock()
    sd_mod.query_devices.side_effect = _query_devices
    stub_sounddevice(monkeypatch, sd_mod)


def _arm_park_cue(monkeypatch, *, cue_result: bool | BaseException = True):
    from jasper.cues import park as cue_park

    spy = _ParkCues(cue_result)
    monkeypatch.setattr(cue_park, "TtsPlayout", lambda **_kw: FakeTts())
    monkeypatch.setattr(cue_park, "build_env_cue_manager", lambda **_kw: spy)
    return spy


def _shape_no_beam_plan(monkeypatch, tmp_path):
    _arm_main(monkeypatch, tmp_path)
    monkeypatch.setattr(aec_bridge._mic_profile, "chip_beam_plan_from_env", lambda _env: None)


def _shape_chip_aec_without_reference(monkeypatch, tmp_path):
    _arm_main(monkeypatch, tmp_path)
    monkeypatch.setenv("JASPER_OUTPUTD_CHIP_REF_PCM", "")


def _shape_mic_absent(monkeypatch, tmp_path):
    _arm_main(monkeypatch, tmp_path, mic_ok=False)


@pytest.mark.parametrize(
    "shape,expected_code,expected_reason,expected_slug",
    [
        (
            _shape_no_beam_plan,
            os.EX_CONFIG,
            "no_validated_chip_beam_plan",
            VOICE_ASSETS_MISSING_CUE_SLUG,
        ),
        (
            _shape_chip_aec_without_reference,
            os.EX_CONFIG,
            "chip_aec_without_chip_reference",
            VOICE_ASSETS_MISSING_CUE_SLUG,
        ),
        (
            _shape_mic_absent,
            os.EX_NOINPUT,
            "mic_device_unavailable",
            None,
        ),
    ],
    ids=lambda value: getattr(value, "__name__", value),
)
def test_permanent_faults_park_on_a_code_the_unit_holds(
    shape, expected_code, expected_reason, expected_slug,
    monkeypatch, tmp_path, caplog,
):
    spy = _arm_park_cue(monkeypatch)
    shape(monkeypatch, tmp_path)

    with caplog.at_level(logging.INFO, logger="jasper.aec_bridge"):
        assert aec_bridge.main() == expected_code

    fields = event_fields(caplog, "aec_bridge.park")
    assert fields["reason"] == expected_reason
    assert fields["exit_code"] == str(expected_code)
    assert spy.played == ([expected_slug] if expected_slug else [])
    if expected_slug:
        assert event_fields(caplog, "aec_bridge.park_cue")["result"] == "ok"


def test_a_park_cue_that_cannot_play_still_parks_on_the_same_code(
    monkeypatch, tmp_path, caplog
):
    """A dead output path must not take the park with it. The bridge starts
    with only `After=`/`Wants=` on fan-in, so the socket the cue writes to can
    legitimately be missing; the failure is named on the wire instead."""
    _arm_park_cue(monkeypatch, cue_result=OSError("no output path"))
    _shape_no_beam_plan(monkeypatch, tmp_path)

    with caplog.at_level(logging.INFO, logger="jasper.aec_bridge"):
        assert aec_bridge.main() == os.EX_CONFIG

    assert event_fields(caplog, "aec_bridge.park_cue")["result"] == "play_error"


def test_a_stalled_loop_still_exits_1_so_systemd_restarts_the_bridge(
    monkeypatch, tmp_path
):
    """The contrast the park codes rest on.

    A stall is transient — a fresh process usually reopens the mic fine — so
    it must stay outside SuccessExitStatus and keep feeding Restart=on-failure.
    """
    _arm_main(monkeypatch, tmp_path)
    monkeypatch.setattr(aec_bridge, "Heartbeat", lambda **kw: MagicMock())
    for name in ("outputd_ref_udp_thread", "mic_thread", "_bridge_stats_writer"):
        monkeypatch.setattr(aec_bridge, name, lambda *a, **kw: None)

    def _stalled(*a, **kw):
        raise BridgeStalled("mic queue empty for 30 s")

    monkeypatch.setattr(aec_bridge, "_aec_loop", _stalled)

    assert aec_bridge.main() == 1


# ---------------------------------------------------------------------------
# Slow-drip stall watchdog (_MicStarvationWatchdog) — the rate-based detector
# that catches an intermittent trickle the consecutive-empty check misses.
# Regression for the 2026-05-31 incident: the bridge ran ~13 h effectively
# deaf (a frame every few seconds) without the continuous counter ever
# reaching its threshold, so it never restarted.
# ---------------------------------------------------------------------------


def test_starvation_watchdog_flags_sustained_slow_drip(caplog):
    """A mic delivering ~1 frame every 15 s (far below the per-window floor)
    trips the watchdog after max_starved_windows windows — the failure mode
    the consecutive-empty counter never catches, because each trickle resets
    it. The buildup is logged before the restart (observability)."""
    wd = aec_bridge._MicStarvationWatchdog(
        window_sec=10.0, min_frames_per_window=10, max_starved_windows=3,
    )
    stalled_at = None
    with caplog.at_level("WARNING"):
        for step in range(500):          # 50 s in 0.1 s steps
            now = step * 0.1
            if step % 150 == 0:          # one frame every 15 s
                wd.record_frame()
            if wd.stalled(now):
                stalled_at = now
                break
    assert stalled_at is not None, "watchdog never escalated on a slow drip"
    # 3 starved windows of 10 s, scored at window boundaries.
    assert 29.0 <= stalled_at <= 41.0
    # The collapse is visible in the journal, not a silent restart.
    assert any("mic starvation" in r.message for r in caplog.records)


def test_starvation_watchdog_healthy_mic_never_trips():
    """A full-rate mic (~12.5 frames/s) keeps every window well above the
    floor — the watchdog must never escalate."""
    wd = aec_bridge._MicStarvationWatchdog(
        window_sec=10.0, min_frames_per_window=10, max_starved_windows=3,
    )
    for step in range(900):              # 72 s at ~12.5 frames/s
        now = step * 0.08
        wd.record_frame()
        assert not wd.stalled(now)


def test_starvation_watchdog_brief_blip_recovers():
    """One starved window followed by recovery never reaches the consecutive
    count — a brief ALSA stutter must not flap the daemon."""
    wd = aec_bridge._MicStarvationWatchdog(
        window_sec=10.0, min_frames_per_window=10, max_starved_windows=3,
    )
    for step in range(900):
        now = step * 0.1
        if now >= 10.0:                  # silent for the first window, then healthy
            wd.record_frame()
        assert not wd.stalled(now)


def test_starvation_watchdog_disabled_when_max_windows_zero():
    """max_starved_windows=0 is the off switch — never escalates, even with a
    totally dead mic."""
    wd = aec_bridge._MicStarvationWatchdog(max_starved_windows=0)
    for step in range(1000):
        assert not wd.stalled(step * 1.0)   # no frames ever, still never trips
