# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0


"""Wake-corpus capture-plan, bridge-output, and capture-health tests."""

from __future__ import annotations

import json
import logging
import subprocess
import threading
import time
from pathlib import Path

import numpy as np
import pytest

from jasper.audio_routes import aec_sweep
from jasper.service_state import wake_ports
from jasper.platform.env_file import read_env_file
from jasper.wake_corpus import (
    active_session,
    bridge_session,
    capture_plan,
    recording_backend,
    runtime_probe,
    session_store,
)

from tests._log_events import event_fields
from tests.wake_corpus_setup_fixtures import (
    _backend_fixture,
    _patch_udp,
    _session_metadata,
    _started_backend,
    _use_tmp_bridge_env,
)

_IMPORTED_FIXTURES = (_backend_fixture, _patch_udp)

# ---------------------------------------------------------------------------
# Raw mic 0 leg — 4th capture leg, opt-in per session
# ---------------------------------------------------------------------------


def test_legs_includes_raw0_in_tuple() -> None:
    """The LEGS tuple must include raw0 so downstream tools that
    iterate over it pick up the new quadrant directories."""
    assert "raw0" in runtime_probe.LEGS
    assert runtime_probe.BASE_LEGS == ("on", "off")
    assert runtime_probe.DTLN_LEG == "dtln"


def test_default_aec_raw0_port_constant_exposed() -> None:
    """One shared default port, so socket-activation + CLI both see the
    same number."""
    from jasper.cli.wake_enroll import DEFAULT_AEC_RAW0_PORT
    assert DEFAULT_AEC_RAW0_PORT == 9879


def test_default_ports_dict_includes_all_four_legs(tmp_path: Path) -> None:
    """A backend constructed without explicit ports defaults to all
    known leg ports (recorder subscribes to a session-selected subset)."""
    b = recording_backend.RecordingBackend(output_dir=tmp_path / "out")
    assert set(b._ports.keys()) == {
        "on", "off", "dtln", "raw0", "ref", "usb_raw",
        "usb_webrtc", "usb_dtln",
        "chip_aec_150", "chip_aec_210",
        "xvf_raw0_webrtc_aec3", "xvf_raw0_dtln",
        *runtime_probe.AEC3_SWEEP_LEGS,
    }


def test_build_ports_keeps_raw0_when_dtln_disabled() -> None:
    """Low-RAM installs can skip DTLN without losing the raw0 corpus leg."""
    ports = wake_ports.build_ports(
        aec_on_port=1111,
        aec_off_port=2222,
        aec_dtln_port=3333,
        aec_raw0_port=4444,
        aec_ref_port=5555,
        aec_usb_raw_port=6666,
        aec_usb_webrtc_port=7777,
        aec_usb_dtln_port=8888,
        include_chip_corpus=False,
        include_dtln=False,
    )
    assert ports == {
        "on": 1111,
        "off": 2222,
        "raw0": 4444,
        "ref": 5555,
        "usb_raw": 6666,
        "usb_webrtc": 7777,
        "usb_dtln": 8888,
        **wake_ports.DEFAULT_AEC3_SWEEP_PORTS,
    }


def test_combined_web_entrypoint_includes_raw0_port(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The socket-activated jasper-web path must also pass raw0.

    Regression guard for the production path: RecordingBackend defaults
    included raw0, but jasper.web.__main__ supplied an explicit 3-leg
    map, so raw0-enabled sessions could silently produce only 3 WAVs.
    """
    from jasper.web import __main__ as web_main

    monkeypatch.setenv("JASPER_WAKE_CORPUS_AEC_ON_PORT", "1100")
    monkeypatch.setenv("JASPER_WAKE_CORPUS_AEC_OFF_PORT", "2200")
    monkeypatch.setenv("JASPER_WAKE_CORPUS_AEC_DTLN_PORT", "3300")
    monkeypatch.setenv("JASPER_WAKE_CORPUS_AEC_RAW0_PORT", "4400")
    monkeypatch.setenv("JASPER_WAKE_CORPUS_AEC_REF_PORT", "5500")
    monkeypatch.setenv("JASPER_WAKE_CORPUS_AEC_USB_RAW_PORT", "6600")
    monkeypatch.setenv("JASPER_WAKE_CORPUS_AEC_USB_WEBRTC_PORT", "7700")
    monkeypatch.setenv("JASPER_WAKE_CORPUS_AEC_USB_DTLN_PORT", "8800")
    monkeypatch.setenv("JASPER_WAKE_CORPUS_AEC_CHIP_AEC_150_PORT", "8810")
    monkeypatch.setenv("JASPER_WAKE_CORPUS_AEC_CHIP_AEC_210_PORT", "8820")
    monkeypatch.setenv(
        "JASPER_WAKE_CORPUS_AEC_XVF_RAW0_WEBRTC_AEC3_PORT",
        "8890",
    )
    monkeypatch.setenv("JASPER_WAKE_CORPUS_AEC_XVF_RAW0_DTLN_PORT", "8900")
    monkeypatch.setenv("JASPER_WAKE_CORPUS_AEC3_SWEEP_AEC3_VARIANT_1_PORT", "9901")
    monkeypatch.setenv("JASPER_WAKE_CORPUS_AEC3_SWEEP_AEC3_VARIANT_2_PORT", "9902")
    monkeypatch.setenv("JASPER_WAKE_CORPUS_AEC3_SWEEP_AEC3_VARIANT_3_PORT", "9903")

    assert web_main._wake_corpus_ports_from_env() == {
        "on": 1100,
        "off": 2200,
        "dtln": 3300,
        "raw0": 4400,
        "ref": 5500,
        "usb_raw": 6600,
        "usb_webrtc": 7700,
        "usb_dtln": 8800,
        "chip_aec_150": 8810,
        "chip_aec_210": 8820,
        "xvf_raw0_webrtc_aec3": 8890,
        "xvf_raw0_dtln": 8900,
        "aec3_variant_1": 9901,
        "aec3_variant_2": 9902,
        "aec3_variant_3": 9903,
    }


def test_combined_web_entrypoint_keeps_raw0_when_dtln_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from jasper.web import __main__ as web_main

    monkeypatch.setenv("JASPER_WAKE_CORPUS_DTLN", "0")
    monkeypatch.setenv("JASPER_WAKE_CORPUS_AEC_RAW0_PORT", "4400")

    ports = web_main._wake_corpus_ports_from_env()
    assert "dtln" not in ports
    assert ports["raw0"] == 4400
    assert ports["ref"] == wake_ports.DEFAULT_AEC_REF_PORT
    assert ports["usb_dtln"] == wake_ports.DEFAULT_AEC_USB_DTLN_PORT
    assert ports["aec3_variant_1"] == wake_ports.DEFAULT_AEC3_SWEEP_PORTS[
        "aec3_variant_1"
    ]


def test_combined_web_lazy_wake_corpus_serves_after_first_request(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The lazy loader must not overwrite BaseHTTPRequestHandler.handle.

    Regression guard for the production 502: the first request loaded
    wake_corpus_setup successfully, then later requests accepted and
    immediately closed because the lazy class had copied socketserver's
    no-op BaseRequestHandler.handle onto itself.
    """
    import http.client

    from jasper.web import __main__ as web_main

    monkeypatch.setattr(bridge_session, "voice_daemon_active", lambda: False)
    monkeypatch.setattr(
        bridge_session,
        "bridge_output_status",
        lambda: {
            "dtln": True,
            "ref": False,
            "usb": False,
            "usb_dtln": False,
            "env_path": str(tmp_path / "wake_corpus_bridge.env"),
        },
    )

    server = web_main._make_lazy_wake_corpus_server(
        ("127.0.0.1", 0),
        output_dir=tmp_path / "out",
        ports={"on": 9876, "off": 9877},
    )
    port = server.server_address[1]
    th = threading.Thread(target=server.serve_forever, daemon=True)
    th.start()

    def get(path: str) -> tuple[int, bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
        try:
            conn.request("GET", path)
            resp = conn.getresponse()
            return resp.status, resp.read()
        finally:
            conn.close()

    try:
        status, body = get("/")
        assert status == 200
        assert b"Wake corpus" in body

        status, body = get("/api/status")
        assert status == 200
        payload = json.loads(body)
        assert payload["voice_daemon_active"] is False

        status, body = get("/api/sessions")
        assert status == 200
        assert json.loads(body) == {"sessions": []}
    finally:
        backend_obj = getattr(server.RequestHandlerClass, "backend", None)
        server.shutdown()
        server.server_close()
        if backend_obj is not None:
            backend_obj.shutdown()
        th.join(timeout=2)


def test_begin_session_default_excludes_raw0(backend) -> None:
    """Default begin_session() does NOT opt into raw0 — historical
    pre-flag sessions shouldn't suddenly start capturing 4 legs."""
    backend.begin_session("jasper")
    assert backend.status_snapshot()["include_raw_mic_0"] is False
    assert backend.status_snapshot()["include_dtln"] is True


def test_begin_session_can_disable_dtln(backend, tmp_path: Path) -> None:
    """XVF DTLN is session-selectable so low-RAM corpus runs can stay
    on the two cheap production legs."""
    backend.begin_session("jasper", include_dtln=False)
    assert backend.status_snapshot()["include_dtln"] is False
    assert backend.status_snapshot()["enabled_legs"] == ["on", "off"]

    backend.start_recording("quiet", "near")
    time.sleep(0.1)
    clip = backend.stop_recording()

    out = tmp_path / "out"
    assert (out / "aec_on_nomusic").is_dir()
    assert (out / "aec_off_nomusic").is_dir()
    assert not (out / "aec_dtln_nomusic").exists()
    assert set(clip.files.keys()) == {"on", "off"}


def test_begin_session_with_raw0_records_4_legs(
    backend, tmp_path: Path,
) -> None:
    """A session opened with include_raw_mic_0=True captures all 4
    legs per clip into aec_<leg>_<condition_dir>/ quadrants."""
    backend.begin_session("jasper", include_raw_mic_0=True)
    assert backend.status_snapshot()["include_raw_mic_0"] is True
    backend.start_recording("ambient", "near")
    time.sleep(0.1)
    clip = backend.stop_recording()

    out = tmp_path / "out"
    # All 4 quadrants exist with 1 file each
    for leg in ("on", "off", "dtln", "raw0"):
        d = out / f"aec_{leg}_ambient"
        assert d.is_dir(), f"missing dir: {d}"
        wavs = list(d.glob("*.aec-*.wav"))
        assert len(wavs) == 1, f"expected 1 wav in {d}, got {len(wavs)}"
    # ClipMetadata.files maps all 4 legs
    assert set(clip.files.keys()) == {"on", "off", "dtln", "raw0"}


def test_begin_session_without_raw0_records_3_legs(
    backend, tmp_path: Path,
) -> None:
    """Without the flag, only the 3 base legs are captured — the
    raw0 quadrant directories should NOT be created (keeps the
    on-disk layout clean for non-raw0 sessions)."""
    backend.begin_session("jasper", include_raw_mic_0=False)
    backend.start_recording("quiet", "near")
    time.sleep(0.1)
    clip = backend.stop_recording()

    out = tmp_path / "out"
    for leg in ("on", "off", "dtln"):
        assert (out / f"aec_{leg}_nomusic").is_dir()
    # raw0 dir absent
    assert not (out / "aec_raw0_nomusic").exists()
    # ClipMetadata.files has 3 keys
    assert set(clip.files.keys()) == {"on", "off", "dtln"}


def test_begin_session_with_usb_mic_records_corpus_experiment_legs(
    backend, tmp_path: Path,
) -> None:
    """USB/ref opt-in adds the corpus-only cheap-mic legs without
    needing to change the production base leg set."""
    backend.begin_session("jasper", include_usb_mic=True)
    assert backend.status_snapshot()["include_usb_mic"] is True
    assert set(backend.status_snapshot()["enabled_legs"]) == {
        "on", "off", "dtln", "ref", "usb_raw", "usb_webrtc",
    }
    backend.start_recording("ambient", "near")
    time.sleep(0.1)
    clip = backend.stop_recording()

    out = tmp_path / "out"
    for leg in ("ref", "usb_raw", "usb_webrtc"):
        d = out / f"aec_{leg}_ambient"
        assert d.is_dir(), f"missing dir: {d}"
        assert len(list(d.glob("*.aec-*.wav"))) == 1
    assert set(clip.files.keys()) == {
        "on", "off", "dtln", "ref", "usb_raw", "usb_webrtc",
    }


def test_begin_session_with_usb_dtln_records_companion_legs(
    backend, tmp_path: Path,
) -> None:
    """USB DTLN can be tested independently of USB WebRTC, but it
    still records ref + USB raw so the comparison is interpretable."""
    backend.begin_session("jasper", include_usb_dtln=True)
    snap = backend.status_snapshot()
    assert snap["include_usb_mic"] is False
    assert snap["include_usb_dtln"] is True
    assert set(snap["enabled_legs"]) == {
        "on", "off", "dtln", "ref", "usb_raw", "usb_dtln",
    }

    backend.start_recording("ambient", "near")
    time.sleep(0.1)
    clip = backend.stop_recording()

    out = tmp_path / "out"
    for leg in ("ref", "usb_raw", "usb_dtln"):
        d = out / f"aec_{leg}_ambient"
        assert d.is_dir(), f"missing dir: {d}"
        assert len(list(d.glob("*.aec-*.wav"))) == 1
    assert set(clip.files.keys()) == {
        "on", "off", "dtln", "ref", "usb_raw", "usb_dtln",
    }
    assert "usb_webrtc" not in clip.files


def test_begin_session_with_xvf_raw0_dtln_records_companion_legs(backend) -> None:
    backend.begin_session(
        "jasper",
        include_raw_mic_0=False,
        include_xvf_raw0_dtln=True,
    )

    snap = backend.status_snapshot()
    assert snap["include_raw_mic_0"] is True
    assert snap["include_xvf_raw0_dtln"] is True
    assert set(snap["enabled_legs"]) == {
        "on", "off", "dtln", "raw0", "xvf_raw0_dtln",
    }


def test_begin_session_chip_profile_records_comparison_legs(backend) -> None:
    backend.begin_session(
        "jasper",
        corpus_profile=runtime_probe.PROFILE_CHIP_AEC_COMPARISON,
        include_dtln=True,  # ignored here; this is not the raw0 DTLN path.
        include_raw_mic_0=False,  # forced by the chip profile.
        include_usb_mic=False,
        include_usb_dtln=False,
        include_xvf_raw0_dtln=True,
        include_aec3_sweep=True,  # incompatible pilot sweep is parked.
    )

    snap = backend.status_snapshot()
    assert snap["corpus_profile"] == runtime_probe.PROFILE_CHIP_AEC_COMPARISON
    assert snap["include_raw_mic_0"] is True
    assert snap["include_usb_mic"] is False
    assert snap["include_aec3_sweep"] is False
    assert snap["enabled_legs"] == [
        "chip_aec_150",
        "chip_aec_210",
        "raw0",
        "xvf_raw0_webrtc_aec3",
        "ref",
        "xvf_raw0_dtln",
    ]


def test_begin_session_chip_profile_records_usb_legs_when_requested(
    backend,
) -> None:
    backend.begin_session(
        "jasper",
        corpus_profile=runtime_probe.PROFILE_CHIP_AEC_COMPARISON,
        include_usb_mic=True,
        include_usb_dtln=True,
    )

    assert backend.status_snapshot()["include_usb_mic"] is True
    assert backend.status_snapshot()["enabled_legs"] == [
        "chip_aec_150",
        "chip_aec_210",
        "raw0",
        "xvf_raw0_webrtc_aec3",
        "ref",
        "usb_raw",
        "usb_webrtc",
        "usb_dtln",
    ]


def test_begin_session_with_aec3_sweep_records_variant_legs(
    backend, tmp_path: Path,
) -> None:
    """AEC3 sweep captures XVF reference plus USB baseline/variants."""
    backend.begin_session(
        "jasper", include_dtln=False, include_aec3_sweep=True,
    )
    assert backend.status_snapshot()["include_aec3_sweep"] is True
    assert backend.status_snapshot()["enabled_legs"] == [
        "on", "off", "ref", "usb_raw", "usb_webrtc",
        *runtime_probe.AEC3_SWEEP_LEGS,
    ]

    backend.start_recording("music", "far")
    time.sleep(0.1)
    clip = backend.stop_recording()

    out = tmp_path / "out"
    for leg in (
        "on", "off", "ref", "usb_raw", "usb_webrtc",
        *runtime_probe.AEC3_SWEEP_LEGS,
    ):
        d = out / f"aec_{leg}_music"
        assert d.is_dir(), f"missing dir: {d}"
        assert len(list(d.glob("*.aec-*.wav"))) == 1
    assert set(clip.files.keys()) == {
        "on", "off", "ref", "usb_raw", "usb_webrtc",
        *runtime_probe.AEC3_SWEEP_LEGS,
    }
    assert "dtln" not in clip.files


def test_capture_plan_detects_disabled_usb_and_dtln(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    _use_tmp_bridge_env(monkeypatch, tmp_path)

    plan = capture_plan.build_capture_plan(
        wake_ports.build_ports(),
        include_dtln=True,
        include_usb_mic=True,
        include_usb_dtln=True,
        include_aec3_sweep=True,
    )

    assert plan["bridge"]["missing_outputs"] == [
        "dtln", "ref", "usb", "usb_dtln", "aec3_sweep",
    ]


def test_parse_amixer_bool_accepts_common_forms() -> None:
    assert bridge_session._parse_amixer_bool("Mono: Capture [on]") is True
    assert bridge_session._parse_amixer_bool(": values=off") is False
    assert bridge_session._parse_amixer_bool("no boolean here") is None


def test_usb_mic_status_reports_hardware_agc(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    _use_tmp_bridge_env(
        monkeypatch,
        tmp_path,
        corpus_env=(
            "JASPER_AEC_USB_MIC_DEVICE=USB PnP Sound Device\n"
            "JASPER_AEC_USB_MIXER_CARD=4\n"
        ),
    )
    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(
            cmd, 0, stdout="Mono: Capture [on]\n", stderr="",
        )

    monkeypatch.setattr(bridge_session.subprocess, "run", fake_run)

    status = bridge_session.usb_mic_status()

    assert status["device"] == "USB PnP Sound Device"
    assert status["hardware_agc"]["mixer_card"] == "4"
    assert status["hardware_agc"]["control"] == "Auto Gain Control"
    assert status["hardware_agc"]["available"] is True
    assert status["hardware_agc"]["enabled"] is True
    assert calls == [["amixer", "-c", "4", "get", "Auto Gain Control"]]


def test_restart_aec_bridge_resets_start_limit_before_restart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # restart_aec_bridge asks jasper-control's restart broker (reset-failed to clear any
    # start-limit lockout, then restart) instead of shelling out to systemctl, so the wake-corpus
    # flow needs no privilege of its own, since jasper-web runs as a non-root service user.
    from jasper.control import restart_broker

    calls: list[tuple[tuple[str, ...], str | None]] = []

    def fake_manage(*units: str, **kwargs: object):
        calls.append((units, kwargs.get("verb")))
        return {"ok": True}

    monkeypatch.setattr(restart_broker, "manage_units", fake_manage)

    bridge_session.restart_aec_bridge()

    assert calls == [
        ((runtime_probe.BRIDGE_UNIT,), "reset-failed"),
        ((runtime_probe.BRIDGE_UNIT,), "restart"),
    ]


def test_set_bridge_outputs_matches_selected_session_outputs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    _, bridge_path = _use_tmp_bridge_env(
        monkeypatch,
        tmp_path,
        corpus_env=(
            "JASPER_AEC_DTLN_ENABLED=1\n"
            "JASPER_AEC_CORPUS_REF_ENABLED=1\n"
            "JASPER_AEC_CORPUS_USB_ENABLED=1\n"
            "JASPER_AEC_CORPUS_USB_DTLN_ENABLED=1\n"
            "JASPER_AEC_CORPUS_AEC3_SWEEP_ENABLED=1\n"
            "JASPER_AEC_USB_MIC_DEVICE=Studio Mic\n"
        ),
    )
    restarts: list[str] = []
    monkeypatch.setattr(
        bridge_session,
        "restart_aec_bridge",
        lambda: restarts.append("restart"),
    )

    changed = bridge_session.set_bridge_outputs_for_session(
        include_dtln=False,
        include_usb_mic=True,
        include_usb_dtln=False,
    )

    values = read_env_file(bridge_path)
    assert changed is True
    assert "JASPER_AEC_DTLN_ENABLED" not in values
    assert "JASPER_AEC_CORPUS_USB_DTLN_ENABLED" not in values
    assert "JASPER_AEC_CORPUS_AEC3_SWEEP_ENABLED" not in values
    assert values["JASPER_AEC_CORPUS_REF_ENABLED"] == "1"
    assert values["JASPER_AEC_CORPUS_USB_ENABLED"] == "1"
    assert values["JASPER_AEC_USB_MIC_DEVICE"] == "Studio Mic"
    assert restarts == ["restart"]


def test_set_bridge_outputs_enables_aec3_sweep_and_parks_dtln(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    _, bridge_path = _use_tmp_bridge_env(
        monkeypatch,
        tmp_path,
        system_env="JASPER_AEC_DTLN_ENABLED=1\n",
    )
    monkeypatch.setattr(bridge_session, "restart_aec_bridge", lambda: None)

    changed = bridge_session.set_bridge_outputs_for_session(
        include_dtln=False,
        include_usb_mic=False,
        include_usb_dtln=False,
        include_aec3_sweep=True,
    )

    values = read_env_file(bridge_path)
    assert changed is True
    assert values["JASPER_AEC_DTLN_ENABLED"] == "0"
    assert values["JASPER_AEC_CORPUS_AEC3_SWEEP_ENABLED"] == "1"


def test_set_bridge_outputs_enables_chip_profile_stack(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    _, bridge_path = _use_tmp_bridge_env(monkeypatch, tmp_path)
    restarts: list[str] = []
    monkeypatch.setattr(
        runtime_probe,
        "chip_ref_pcm_for_env",
        lambda env=None: "plughw:CARD=Test,DEV=0",
    )
    monkeypatch.setattr(
        bridge_session,
        "restart_unit",
        lambda unit, timeout=bridge_session.BRIDGE_RESTART_TIMEOUT_SEC: (
            restarts.append(unit)
        ),
    )
    monkeypatch.setattr(
        bridge_session,
        "restart_aec_bridge",
        lambda: restarts.append(runtime_probe.BRIDGE_UNIT),
    )

    changed = bridge_session.set_bridge_outputs_for_session(
        corpus_profile=runtime_probe.PROFILE_CHIP_AEC_COMPARISON,
        include_dtln=False,
        include_usb_mic=False,
        include_usb_dtln=True,
        include_xvf_raw0_dtln=True,
        include_aec3_sweep=True,
    )

    values = read_env_file(bridge_path)
    assert changed is True
    assert values["JASPER_AEC_CORPUS_REF_ENABLED"] == "1"
    assert values["JASPER_AEC_CORPUS_USB_ENABLED"] == "1"
    assert values["JASPER_AEC_CORPUS_USB_DTLN_ENABLED"] == "1"
    assert values["JASPER_AEC_CORPUS_CHIP_AEC_ENABLED"] == "1"
    assert values["JASPER_AEC_CORPUS_XVF_RAW0_WEBRTC_AEC3_ENABLED"] == "1"
    assert values["JASPER_AEC_CORPUS_XVF_RAW0_DTLN_ENABLED"] == "1"
    assert values["JASPER_OUTPUTD_CHIP_REF_PCM"] == "plughw:CARD=Test,DEV=0"
    assert values["JASPER_OUTPUTD_REFERENCE_UDP_TARGET"] == runtime_probe.OUTPUTD_REF_UDP_TARGET
    assert (
        values["JASPER_OUTPUTD_CHIP_REF_SAMPLE_RATE"]
        == runtime_probe.DEFAULT_CHIP_REF_SAMPLE_RATE
    )
    assert (
        values["JASPER_OUTPUTD_CHIP_REF_PERIOD_FRAMES"]
        == runtime_probe.DEFAULT_CHIP_REF_PERIOD_FRAMES
    )
    assert (
        values["JASPER_OUTPUTD_CHIP_REF_BUFFER_FRAMES"]
        == runtime_probe.DEFAULT_CHIP_REF_BUFFER_FRAMES
    )
    assert "JASPER_AEC_CORPUS_AEC3_SWEEP_ENABLED" not in values
    assert restarts == [
        bridge_session.OUTPUTD_UNIT,
        bridge_session.AEC_INIT_UNIT,
        runtime_probe.BRIDGE_UNIT,
    ]


def test_chip_ref_pcm_prefers_resolved_xvf_card() -> None:
    assert runtime_probe.chip_ref_pcm_for_env(
        {
            "JASPER_XVF_ALSA_CARD": "L16K6Ch",
            "JASPER_AEC_MIC_DEVICE": "Array",
        }
    ) == "plughw:CARD=L16K6Ch,DEV=0"


def test_set_bridge_outputs_chip_profile_without_usb_enables_ref_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    _, bridge_path = _use_tmp_bridge_env(monkeypatch, tmp_path)
    restarts: list[str] = []
    monkeypatch.setattr(
        bridge_session,
        "restart_unit",
        lambda unit, timeout=bridge_session.BRIDGE_RESTART_TIMEOUT_SEC: (
            restarts.append(unit)
        ),
    )
    monkeypatch.setattr(
        bridge_session,
        "restart_aec_bridge",
        lambda: restarts.append(runtime_probe.BRIDGE_UNIT),
    )

    changed = bridge_session.set_bridge_outputs_for_session(
        corpus_profile=runtime_probe.PROFILE_CHIP_AEC_COMPARISON,
        include_dtln=False,
        include_usb_mic=False,
        include_usb_dtln=False,
        include_xvf_raw0_dtln=False,
        include_aec3_sweep=False,
    )

    values = read_env_file(bridge_path)
    assert changed is True
    assert values["JASPER_AEC_CORPUS_REF_ENABLED"] == "1"
    assert "JASPER_AEC_CORPUS_USB_ENABLED" not in values
    assert "JASPER_AEC_USB_MIC_DEVICE" not in values
    assert values["JASPER_AEC_CORPUS_CHIP_AEC_ENABLED"] == "1"
    assert values["JASPER_AEC_CORPUS_XVF_RAW0_WEBRTC_AEC3_ENABLED"] == "1"
    assert values["JASPER_OUTPUTD_REFERENCE_UDP_TARGET"] == (
        runtime_probe.OUTPUTD_REF_UDP_TARGET
    )
    assert restarts == [
        bridge_session.OUTPUTD_UNIT,
        bridge_session.AEC_INIT_UNIT,
        runtime_probe.BRIDGE_UNIT,
    ]


def test_set_bridge_outputs_chip_profile_parks_production_dtln(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    _, bridge_path = _use_tmp_bridge_env(
        monkeypatch,
        tmp_path,
        system_env="JASPER_AEC_DTLN_ENABLED=1\n",
    )
    monkeypatch.setattr(bridge_session, "restart_unit", lambda *args, **kwargs: None)
    monkeypatch.setattr(bridge_session, "restart_aec_bridge", lambda: None)

    changed = bridge_session.set_bridge_outputs_for_session(
        corpus_profile=runtime_probe.PROFILE_CHIP_AEC_COMPARISON,
        include_dtln=False,
        include_usb_mic=True,
        include_usb_dtln=True,
        include_xvf_raw0_dtln=True,
    )

    values = read_env_file(bridge_path)
    assert changed is True
    assert values["JASPER_AEC_DTLN_ENABLED"] == "0"
    assert values["JASPER_AEC_CORPUS_USB_DTLN_ENABLED"] == "1"
    assert values["JASPER_AEC_CORPUS_XVF_RAW0_DTLN_ENABLED"] == "1"
    assert values["JASPER_AEC_CORPUS_CHIP_AEC_ENABLED"] == "1"


def test_set_bridge_outputs_rolls_back_when_restart_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    _, bridge_path = _use_tmp_bridge_env(
        monkeypatch,
        tmp_path,
        corpus_env="JASPER_AEC_DTLN_ENABLED=0\n",
    )
    attempts = 0

    def fake_restart() -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise subprocess.CalledProcessError(
                1, ["systemctl", "restart", "jasper-aec-bridge.service"],
                stderr="USB corpus mic unavailable",
            )

    monkeypatch.setattr(
        bridge_session, "restart_aec_bridge", fake_restart,
    )

    with pytest.raises(subprocess.CalledProcessError):
        bridge_session.set_bridge_outputs_for_session(
            include_dtln=True,
            include_usb_mic=True,
            include_usb_dtln=True,
        )

    assert read_env_file(bridge_path) == {"JASPER_AEC_DTLN_ENABLED": "0"}
    assert attempts == 2  # failed new config, then restarted rollback config


def test_disable_bridge_outputs_rolls_back_when_restart_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    _, bridge_path = _use_tmp_bridge_env(
        monkeypatch,
        tmp_path,
        corpus_env=(
            "JASPER_AEC_CORPUS_REF_ENABLED=1\n"
            "JASPER_AEC_USB_MIC_DEVICE=Studio Mic\n"
        ),
    )
    original = read_env_file(bridge_path)
    attempts = 0

    def fake_restart() -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OSError("bridge unavailable")

    monkeypatch.setattr(bridge_session, "restart_aec_bridge", fake_restart)

    with pytest.raises(OSError, match="bridge unavailable"):
        bridge_session.disable_bridge_corpus_outputs()

    assert read_env_file(bridge_path) == original
    assert attempts == 2


def test_bridge_env_rollback_deletes_new_file_and_logs_one_restart_failure(
    caplog: pytest.LogCaptureFixture, tmp_path: Path,
) -> None:
    env_path = tmp_path / "new-corpus.env"
    attempts = 0

    def restart() -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OSError("initial bridge restart failed")
        raise subprocess.TimeoutExpired(["systemctl", "restart"], 1.0)

    with caplog.at_level(logging.WARNING), pytest.raises(
        OSError, match="initial bridge restart failed"
    ):
        bridge_session._write_env_and_restart_with_rollback(
            env_path=str(env_path),
            existed=False,
            old_values={},
            values={"JASPER_AEC_CORPUS_REF_ENABLED": "1"},
            restart=restart,
            failure_context="configure",
        )

    assert not env_path.exists()
    assert attempts == 2
    assert event_fields(caplog, "wake_corpus.bridge_rollback_restart_failed") == {
        "failure_context": "configure",
        "error": "Command '['systemctl', 'restart']' timed out after 1.0 seconds",
    }


def test_disable_bridge_outputs_restarts_chip_stack_in_safe_order(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    _, bridge_path = _use_tmp_bridge_env(
        monkeypatch,
        tmp_path,
        corpus_env=(
            "JASPER_AEC_CORPUS_CHIP_AEC_ENABLED=1\n"
            "JASPER_AEC_CORPUS_REF_ENABLED=1\n"
        ),
    )
    restarts: list[str] = []
    monkeypatch.setattr(
        bridge_session,
        "restart_unit",
        lambda unit, timeout=bridge_session.BRIDGE_RESTART_TIMEOUT_SEC: (
            restarts.append(unit)
        ),
    )
    monkeypatch.setattr(
        bridge_session,
        "restart_aec_bridge",
        lambda: restarts.append(runtime_probe.BRIDGE_UNIT),
    )

    assert bridge_session.disable_bridge_corpus_outputs() is True

    assert not bridge_path.exists()
    assert restarts == [
        bridge_session.OUTPUTD_UNIT,
        bridge_session.AEC_INIT_UNIT,
        runtime_probe.BRIDGE_UNIT,
    ]


def _chip_corpus_disable_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> tuple[Path, list[str]]:
    """A chip-corpus box whose aec-init restart fails on the way out.

    Returns (bridge env path, restart log).
    """
    _, bridge_path = _use_tmp_bridge_env(
        monkeypatch,
        tmp_path,
        corpus_env=(
            "JASPER_AEC_CORPUS_CHIP_AEC_ENABLED=1\n"
            "JASPER_AEC_CORPUS_REF_ENABLED=1\n"
        ),
    )
    restarts: list[str] = []

    def fake_restart_unit(
        unit: str, timeout: float = bridge_session.BRIDGE_RESTART_TIMEOUT_SEC,
    ) -> None:
        restarts.append(unit)
        if unit == bridge_session.AEC_INIT_UNIT:
            raise subprocess.CalledProcessError(
                1,
                ["systemctl", "restart", unit],
                stderr="Job for jasper-aec-init.service failed",
            )

    monkeypatch.setattr(bridge_session, "restart_unit", fake_restart_unit)
    monkeypatch.setattr(
        bridge_session,
        "restart_aec_bridge",
        lambda: restarts.append(runtime_probe.BRIDGE_UNIT),
    )
    return bridge_path, restarts


def test_disable_on_a_box_with_no_corpus_overrides_touches_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """A box that was never in corpus mode restarts nothing at all."""
    _, bridge_path = _use_tmp_bridge_env(monkeypatch, tmp_path)
    restarts: list[str] = []
    monkeypatch.setattr(
        bridge_session,
        "restart_unit",
        lambda unit, timeout=bridge_session.BRIDGE_RESTART_TIMEOUT_SEC: (
            restarts.append(unit)
        ),
    )
    monkeypatch.setattr(
        bridge_session,
        "restart_aec_bridge",
        lambda: restarts.append(runtime_probe.BRIDGE_UNIT),
    )

    assert bridge_session.disable_bridge_corpus_outputs() is False

    assert restarts == []
    assert not bridge_path.exists()


def test_corpus_exit_still_rolls_back_a_genuine_aec_init_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """An aec-init fault on the way out keeps the rollback. An unproven K
    never fails aec-init (ADR-0450), so the #2254 exit trap cannot recur."""
    bridge_path, restarts = _chip_corpus_disable_env(monkeypatch, tmp_path)
    original = read_env_file(bridge_path)

    with pytest.raises(subprocess.CalledProcessError):
        bridge_session.disable_bridge_corpus_outputs()

    assert read_env_file(bridge_path) == original
    # Rollback re-runs the same closure, so aec-init is attempted twice.
    assert restarts.count(bridge_session.AEC_INIT_UNIT) == 2


def test_session_configure_keeps_rollback_when_leaving_a_chip_profile(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Configuring a session that cannot run must keep failing loudly rather
    than reporting a session it did not apply."""
    _, bridge_path = _use_tmp_bridge_env(
        monkeypatch,
        tmp_path,
        corpus_env=(
            "JASPER_AEC_CORPUS_CHIP_AEC_ENABLED=1\n"
            "JASPER_AEC_CORPUS_REF_ENABLED=1\n"
        ),
    )
    original = read_env_file(bridge_path)

    def fake_restart_unit(
        unit: str, timeout: float = bridge_session.BRIDGE_RESTART_TIMEOUT_SEC,
    ) -> None:
        if unit == bridge_session.AEC_INIT_UNIT:
            raise subprocess.CalledProcessError(
                1, ["systemctl", "restart", unit],
            )

    monkeypatch.setattr(bridge_session, "restart_unit", fake_restart_unit)
    monkeypatch.setattr(bridge_session, "restart_aec_bridge", lambda: None)

    with pytest.raises(subprocess.CalledProcessError):
        bridge_session.set_bridge_outputs_for_session(
            corpus_profile=runtime_probe.PROFILE_STANDARD,
            include_dtln=False,
            include_usb_mic=False,
            include_usb_dtln=False,
        )

    assert read_env_file(bridge_path) == original


def test_disable_bridge_outputs_removes_overrides_and_preserves_device(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    _, bridge_path = _use_tmp_bridge_env(
        monkeypatch,
        tmp_path,
        corpus_env=(
            "JASPER_AEC_DTLN_ENABLED=1\n"
            "JASPER_AEC_CORPUS_REF_ENABLED=1\n"
            "JASPER_AEC_CORPUS_USB_ENABLED=1\n"
            "JASPER_AEC_CORPUS_USB_DTLN_ENABLED=1\n"
            "JASPER_AEC_USB_MIC_DEVICE=Studio Mic\n"
        ),
    )
    restarts: list[str] = []
    monkeypatch.setattr(
        bridge_session,
        "restart_aec_bridge",
        lambda: restarts.append("restart"),
    )

    bridge_session.disable_bridge_corpus_outputs()

    values = read_env_file(bridge_path)
    assert "JASPER_AEC_DTLN_ENABLED" not in values
    assert "JASPER_AEC_CORPUS_REF_ENABLED" not in values
    assert "JASPER_AEC_CORPUS_USB_ENABLED" not in values
    assert "JASPER_AEC_CORPUS_USB_DTLN_ENABLED" not in values
    assert values["JASPER_AEC_USB_MIC_DEVICE"] == "Studio Mic"
    assert restarts == ["restart"]


def test_disable_bridge_outputs_restores_system_dtln_intent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    _use_tmp_bridge_env(
        monkeypatch,
        tmp_path,
        system_env="JASPER_AEC_DTLN_ENABLED=1\n",
        corpus_env=(
            "JASPER_AEC_DTLN_ENABLED=0\n"
            "JASPER_AEC_CORPUS_REF_ENABLED=1\n"
        ),
    )
    monkeypatch.setattr(bridge_session, "restart_aec_bridge", lambda: None)

    before = runtime_probe.bridge_output_status()
    bridge_session.disable_bridge_corpus_outputs()
    after = runtime_probe.bridge_output_status()

    assert before["active"] is True
    assert before["dtln"] is False
    assert after["active"] is False
    assert after["dtln"] is True


def test_build_capture_health_marks_bridge_drop_compromised() -> None:
    frame = np.zeros(1280, dtype=np.int16)
    start = {
        "pid": 123,
        "started_epoch_sec": 1.0,
        "updated_epoch_sec": 2.0,
        "counters": {
            "frames_processed": 10,
            "ref_starved_frames": 0,
            "queue_drops": {"mic": 0, "raw0": 0, "usb": 0, "ref": 0},
            "udp_send_drops_by_leg": {"on": 0},
            "packets_sent_by_leg": {"on": 0},
        },
    }
    stop = {
        "pid": 123,
        "started_epoch_sec": 1.0,
        "updated_epoch_sec": 3.0,
        "counters": {
            "frames_processed": 20,
            "ref_starved_frames": 0,
            "queue_drops": {"mic": 1, "raw0": 0, "usb": 0, "ref": 0},
            "udp_send_drops_by_leg": {"on": 0},
            "packets_sent_by_leg": {"on": 1},
        },
    }

    health = bridge_session.build_capture_health(
        wall_duration_sec=0.08,
        buffers={"on": [frame]},
        bridge_start=start,
        bridge_stop=stop,
    )

    assert health["status"] == "compromised"
    assert health["bridge_delta"]["queue_drops"]["mic"] == 1
    assert health["legs"]["on"]["status"] == "compromised"
    assert health["legs"]["on"]["bridge_drop_counts"]["mic_queue_full"] == 1


def test_build_capture_health_marks_aec3_sweep_bridge_drops() -> None:
    """AEC3 sweep legs use the same XVF mic/ref frames as the baseline
    AEC leg, so their per-leg health must inherit mic/ref bridge drops."""
    leg = runtime_probe.AEC3_SWEEP_LEGS[0]
    frame = np.zeros(1280, dtype=np.int16)
    start = {
        "pid": 123,
        "started_epoch_sec": 1.0,
        "updated_epoch_sec": 2.0,
        "counters": {
            "frames_processed": 10,
            "ref_starved_frames": 0,
            "queue_drops": {"mic": 0, "raw0": 0, "usb": 0, "ref": 0},
            "udp_send_drops_by_leg": {leg: 0},
            "packets_sent_by_leg": {leg: 0},
        },
    }
    stop = {
        "pid": 123,
        "started_epoch_sec": 1.0,
        "updated_epoch_sec": 3.0,
        "counters": {
            "frames_processed": 20,
            "ref_starved_frames": 0,
            "queue_drops": {"mic": 1, "raw0": 0, "usb": 0, "ref": 2},
            "udp_send_drops_by_leg": {leg: 0},
            "packets_sent_by_leg": {leg: 1},
        },
    }

    health = bridge_session.build_capture_health(
        wall_duration_sec=0.08,
        buffers={leg: [frame]},
        bridge_start=start,
        bridge_stop=stop,
    )

    drop_counts = health["legs"][leg]["bridge_drop_counts"]
    assert health["status"] == "compromised"
    assert health["legs"][leg]["status"] == "compromised"
    assert drop_counts["mic_queue_full"] == 1
    assert drop_counts["ref_queue_full"] == 2


def test_build_capture_health_marks_usb_aec3_sweep_bridge_drops() -> None:
    """When the sweep source is USB, variant legs inherit USB/ref drops
    instead of XVF mic drops."""
    leg = runtime_probe.AEC3_SWEEP_LEGS[0]
    frame = np.zeros(1280, dtype=np.int16)
    start = {
        "pid": 123,
        "started_epoch_sec": 1.0,
        "updated_epoch_sec": 2.0,
        "counters": {
            "frames_processed": 10,
            "ref_starved_frames": 0,
            "queue_drops": {"mic": 0, "raw0": 0, "usb": 0, "ref": 0},
            "udp_send_drops_by_leg": {leg: 0},
            "packets_sent_by_leg": {leg: 0},
        },
    }
    stop = {
        "pid": 123,
        "started_epoch_sec": 1.0,
        "updated_epoch_sec": 3.0,
        "counters": {
            "frames_processed": 20,
            "ref_starved_frames": 0,
            "queue_drops": {"mic": 4, "raw0": 0, "usb": 1, "ref": 2},
            "udp_send_drops_by_leg": {leg: 0},
            "packets_sent_by_leg": {leg: 1},
        },
    }

    health = bridge_session.build_capture_health(
        wall_duration_sec=0.08,
        buffers={leg: [frame]},
        bridge_start=start,
        bridge_stop=stop,
        aec3_sweep_source="usb",
    )

    drop_counts = health["legs"][leg]["bridge_drop_counts"]
    assert health["status"] == "compromised"
    assert "mic_queue_full" not in drop_counts
    assert drop_counts["usb_queue_full"] == 1
    assert drop_counts["ref_queue_full"] == 2


def test_build_capture_health_unknown_without_bridge_stats() -> None:
    frame = np.zeros(1280, dtype=np.int16)

    health = bridge_session.build_capture_health(
        wall_duration_sec=0.08,
        buffers={"on": [frame]},
        bridge_start=None,
        bridge_stop=None,
    )

    assert health["status"] == "unknown"
    assert health["legs"]["on"]["packets"] == 1
    assert health["legs"]["on"]["audio_duration_sec"] == pytest.approx(0.08)


def test_metadata_persists_include_raw_mic_0_flag(
    backend, tmp_path: Path,
) -> None:
    """The session JSON sidecar must persist include_raw_mic_0 so
    recovery + list_sessions can show it."""
    backend.begin_session("jasper", include_raw_mic_0=True)
    backend.start_recording("quiet", "near")
    time.sleep(0.05)
    backend.stop_recording()

    _, data = _session_metadata(tmp_path)
    assert data["include_raw_mic_0"] is True
    assert data["include_dtln"] is True
    assert data["enabled_legs"] == ["on", "off", "dtln", "raw0"]


def test_metadata_persists_include_usb_mic_flag(
    backend, tmp_path: Path,
) -> None:
    backend.begin_session("jasper", include_usb_mic=True)
    backend.start_recording("quiet", "near")
    time.sleep(0.05)
    backend.stop_recording()

    _, data = _session_metadata(tmp_path)
    assert data["include_usb_mic"] is True
    assert data["include_usb_dtln"] is False
    assert data["enabled_legs"] == [
        "on", "off", "dtln", "ref", "usb_raw", "usb_webrtc",
    ]


def test_metadata_persists_dtln_session_flags(
    backend, tmp_path: Path,
) -> None:
    backend.begin_session(
        "jasper", include_dtln=False, include_usb_dtln=True,
    )
    backend.start_recording("quiet", "near")
    time.sleep(0.05)
    backend.stop_recording()

    _, data = _session_metadata(tmp_path)
    assert data["include_dtln"] is False
    assert data["include_usb_dtln"] is True
    assert data["enabled_legs"] == ["on", "off", "ref", "usb_raw", "usb_dtln"]


def test_metadata_persists_aec3_sweep_flags(
    backend, tmp_path: Path,
) -> None:
    backend.begin_session(
        "jasper", include_dtln=False, include_aec3_sweep=True,
    )
    backend.start_recording("music", "far")
    time.sleep(0.05)
    backend.stop_recording()

    _, data = _session_metadata(tmp_path)
    assert data["include_aec3_sweep"] is True
    assert data["include_usb_mic"] is True
    assert data["aec3_sweep_source"] == "usb"
    assert data["enabled_legs"] == [
        "on", "off", "ref", "usb_raw", "usb_webrtc",
        *runtime_probe.AEC3_SWEEP_LEGS,
    ]
    assert data["aec3_sweep_variants"] == aec_sweep.variant_metadata(
        input_source="usb",
    )
    assert data["aec3_sweep_config"]["input_source"] == "usb"


def test_loaded_aec3_sweep_session_refreshes_current_variant_legs() -> None:
    """A loaded pilot session should use the current sweep registry even
    if its saved metadata names an older retired variant."""
    ports = {
        "on": 9876,
        "off": 9877,
        **{
            leg: 9884 + index
            for index, leg in enumerate(runtime_probe.AEC3_SWEEP_LEGS)
        },
    }
    data = {
        "include_aec3_sweep": True,
        "enabled_legs": [
            "on",
            "aec3_hf_relaxed",
            "aec3_nearend_fast",
            "aec3_slow_attack",
            "off",
        ],
    }

    assert session_store._enabled_legs_from_metadata(data, ports) == (
        "on", *runtime_probe.AEC3_SWEEP_LEGS, "off",
    )


def test_recovery_restores_include_raw_mic_0_flag(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """A recovered session must restore the include_raw_mic_0 flag
    so a follow-up clip inherits the original session's leg set
    (not silently degraded to the 3-base default)."""
    out = tmp_path / "out"
    md = out / "metadata"
    md.mkdir(parents=True)
    (md / "enroll_jasper_x.json").write_text(json.dumps({
        "session_id": "x", "member": "jasper",
        "ports": {"on": 9876, "off": 9877, "dtln": 9878, "raw0": 9879},
        "include_raw_mic_0": True,
        "clips": [],
    }))
    (md / active_session.ACTIVE_SESSION_MARKER).write_text(json.dumps({
        "session_id": "x",
    }))
    with _started_backend(monkeypatch, tmp_path) as b:
        assert b.status_snapshot()["include_raw_mic_0"] is True
        assert b.status_snapshot()["include_dtln"] is True


def test_recovery_restores_usb_dtln_flag(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    out = tmp_path / "out"
    md = out / "metadata"
    md.mkdir(parents=True)
    (md / "enroll_jasper_x.json").write_text(json.dumps({
        "session_id": "x", "member": "jasper",
        "ports": {
            "on": 9876, "off": 9877, "dtln": 9878,
            "ref": 9880, "usb_raw": 9881, "usb_dtln": 9883,
        },
        "include_dtln": False,
        "include_usb_dtln": True,
        "clips": [],
    }))
    (md / active_session.ACTIVE_SESSION_MARKER).write_text(json.dumps({
        "session_id": "x",
    }))
    with _started_backend(monkeypatch, tmp_path) as b:
        snap = b.status_snapshot()
        assert snap["include_dtln"] is False
        assert snap["include_usb_dtln"] is True
        assert snap["enabled_legs"] == ["on", "off", "ref", "usb_raw", "usb_dtln"]


def test_recovery_handles_pre_raw0_session_metadata(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Sessions recorded BEFORE this feature don't have the
    include_raw_mic_0 key. Recovery must treat the missing key as
    False (backward compat with existing on-disk corpora)."""
    out = tmp_path / "out"
    md = out / "metadata"
    md.mkdir(parents=True)
    (md / "enroll_jasper_old.json").write_text(json.dumps({
        "session_id": "old", "member": "jasper",
        "ports": {"on": 9876, "off": 9877, "dtln": 9878},
        "clips": [],
        # NO include_raw_mic_0 key
    }))
    (md / active_session.ACTIVE_SESSION_MARKER).write_text(json.dumps({
        "session_id": "old",
    }))
    with _started_backend(monkeypatch, tmp_path) as b:
        assert b.status_snapshot()["include_raw_mic_0"] is False


def test_recovery_handles_pre_audio_context_session_metadata(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Older sidecars do not have audio_context or per-clip selected_legs."""
    out = tmp_path / "out"
    md = out / "metadata"
    md.mkdir(parents=True)
    (md / "enroll_jasper_old.json").write_text(json.dumps({
        "session_id": "old", "member": "jasper",
        "ports": {"on": 9876, "off": 9877, "dtln": 9878},
        "include_dtln": True,
        "clips": [
            {"clip_id": "1", "member": "jasper", "condition": "quiet",
             "distance": "near", "session_id": "old", "seq": 1,
             "start_ts": "x", "stop_ts": "y", "duration_sec": 1.0,
             "files": {}, "deleted": False, "auto_stopped": False, "notes": ""},
        ],
    }))
    (md / active_session.ACTIVE_SESSION_MARKER).write_text(json.dumps({
        "session_id": "old",
    }))
    with _started_backend(monkeypatch, tmp_path) as b:
        assert b.status_snapshot()["audio_context"] is None
        clips = b.list_clips(include_deleted=True)
        assert len(clips) == 1
        assert clips[0].selected_legs == []
        assert clips[0].audio_context == {}


# ---------------------------------------------------------------------------
# Sessions management — list / load / delete
# ---------------------------------------------------------------------------
