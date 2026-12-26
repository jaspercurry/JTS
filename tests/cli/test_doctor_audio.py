# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The jasper-doctor audio domain. See ADR-0233."""

import os
import shutil
import subprocess
import sys
import types
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from jasper.cli.doctor import audio
from jasper.cli.doctor._evidence import evidence
from jasper.voice.mic_presence import MIC_ABSENT_NO_LOCAL_OR_ACCESSORY, MicPresence
from jasper.output.dac import (
    APPLE_USB_C_DONGLE_ID,
)
from jasper.output.classify import (
    OutputCardFact,
    OutputHardwareState,
    classify_output_cards,
    write_state,
)


from tests._sounddevice_stub import stub_sounddevice
from tests.active_speaker_fixtures import _active_topology, mono_output_topology
from tests.doctor_test_support import _fresh_cfg, record_active_dac
from jasper.output.topology_observation import declared_hardware_mismatch
from jasper.output.topology_store import save_output_topology


def _lsusb_only(stdout: str):
    def fake_run(cmd, *args, **kwargs):
        if cmd == ["lsusb"]:
            return SimpleNamespace(returncode=0, stdout=stdout, stderr="")
        raise AssertionError(cmd)
    return fake_run


def test_apple_dongle_check_never_assumes_apple_without_a_record(monkeypatch):
    monkeypatch.setenv("JASPER_AUDIO_DAC_ID", "apple_usb_c_dongle")
    monkeypatch.setattr(
        audio, "run", _lsusb_only("Bus 001 Device 002: ID 1d6b:0002 hub\n")
    )

    result = audio.check_apple_dongle_audio()

    assert result.status == "skipped"
    assert result.reason == audio.REASON_APPLE_DONGLE_ABSENT


def test_apple_dongle_check_warns_when_the_chip_is_on_usb_but_no_card_enumerated(
    monkeypatch,
):
    """A dongle with nothing in its jack is a USB device and no audio card, so only the
    bus shows it."""
    monkeypatch.setattr(
        audio, "run", _lsusb_only("Bus 001 Device 002: ID 05ac:110a Apple\n")
    )

    result = audio.check_apple_dongle_audio()

    assert result.status == "warn"
    assert result.reason == audio.REASON_APPLE_DONGLE_NO_AUDIO_CARD


def test_apple_dongle_check_skips_for_non_apple_output_dac(monkeypatch):
    def fail_probe(*_args, **_kwargs):
        raise AssertionError("Apple USB probe should not run")

    record_active_dac("hifiberry_dac8x")
    monkeypatch.setattr(audio, "run", fail_probe)

    result = audio.check_apple_dongle_audio()

    assert result.status == "skipped"
    assert result.reason == audio.REASON_APPLE_DONGLE_NOT_APPLICABLE


def test_apple_dongle_check_matches_usb_id_case_insensitively(monkeypatch):
    calls = []

    record_active_dac("apple_usb_c_dongle", card_id="Apple")

    def fake_run(cmd, *args, **kwargs):
        calls.append(cmd)
        if cmd == ["lsusb"]:
            return SimpleNamespace(
                returncode=0,
                stdout="Bus 001 Device 002: ID 05AC:110A Apple\n",
                stderr="",
            )
        raise AssertionError(cmd)

    monkeypatch.setattr(audio, "run", fake_run)

    result = audio.check_apple_dongle_audio()

    assert result.status == "ok"
    # The audio card comes from the reconciler's record, never a second probe.
    assert calls == [["lsusb"]]


def test_apple_dongle_check_reads_usb_id_from_active_profile(monkeypatch):
    record_active_dac("apple_usb_c_dongle", card_id="Apple")
    monkeypatch.setattr(
        audio,
        "_dac_profile_for",
        lambda _profile_id: SimpleNamespace(usb_ids=("1234:abcd",)),
    )

    def fake_run(cmd, *args, **kwargs):
        if cmd == ["lsusb"]:
            return SimpleNamespace(
                returncode=0,
                stdout="Bus 001 Device 002: ID 1234:ABCD Test adapter\n",
                stderr="",
            )
        raise AssertionError(cmd)

    monkeypatch.setattr(audio, "run", fake_run)

    result = audio.check_apple_dongle_audio()

    assert result.status == "ok"
    assert result.reason == ""


def test_apple_dongle_check_ok_for_a_partial_record_naming_its_card(monkeypatch):
    """This check reads observed hardware, and a partial record still names its card."""
    record_active_dac("apple_usb_c_dongle", card_id="A", status="partial")
    monkeypatch.setattr(
        audio, "run", _lsusb_only("Bus 001 Device 002: ID 05ac:110a Apple\n")
    )

    result = audio.check_apple_dongle_audio()

    assert result.status == "ok"
    assert result.reason == ""


def test_apple_dongle_check_defers_to_the_blocked_record_for_two_dongles(
    monkeypatch,
):
    """Two dongles enumerate two cards, so the jack advice would name the wrong cause."""
    write_state(
        classify_output_cards([
            OutputCardFact(card_id="A", device_id="apple_usb_c_dongle"),
            OutputCardFact(card_id="A_1", device_id="apple_usb_c_dongle"),
        ]),
        os.environ["JASPER_OUTPUT_HARDWARE_STATE_PATH"],
    )
    monkeypatch.setattr(
        audio,
        "run",
        _lsusb_only(
            "Bus 001 Device 002: ID 05ac:110a Apple\n"
            "Bus 001 Device 003: ID 05ac:110a Apple\n"
        ),
    )

    result = audio.check_apple_dongle_audio()

    assert result.status == "skipped"
    assert result.reason == audio.REASON_OUTPUT_HARDWARE_BLOCKED


def test_active_speaker_hardware_mismatch_is_separate_from_basic_output_health(
    monkeypatch,
    tmp_path,
):
    topology_path = tmp_path / "output_topology.json"
    save_output_topology(_active_topology("stereo", "active_2_way"), path=topology_path)
    monkeypatch.setenv("JASPER_OUTPUT_TOPOLOGY_PATH", str(topology_path))

    state = OutputHardwareState(
        profile_id=APPLE_USB_C_DONGLE_ID,
        profile_label="Apple USB-C audio adapter",
        status="ready",
        physical_output_count=2,
        selected_card_id="A",
        selected_pcm="hw:CARD=A,DEV=0",
        apple_dac_count=1,
        child_devices=(
            OutputCardFact(
                card_id="A",
                device_id=APPLE_USB_C_DONGLE_ID,
                serial="DWH00000000000001",
            ),
        ),
    )
    evidence.seed("output_hardware_state", state)

    output = audio.check_output_hardware_state()
    active = audio.check_active_speaker_output_hardware_match()

    assert output.status == "ok"
    assert output.reason == ""
    assert active.status == "fail"
    assert active.reason == audio.REASON_OUTPUT_HARDWARE_MISMATCH


@pytest.mark.parametrize(
    ("saved_id", "observed_id"),
    [
        ("hifiberry_dac8x", "hifiberry_dac8x_studio"),
        ("hifiberry_dac8x_studio", "hifiberry_dac8x"),
    ],
)
def test_a_dac8x_overlay_switch_keeps_the_saved_topology(
    monkeypatch, tmp_path, saved_id, observed_id
):
    """Base and Studio are one silicon on two driver stacks (ADR-0448)."""

    topology = mono_output_topology(device_id=saved_id)
    topology_path = tmp_path / "output_topology.json"
    save_output_topology(topology, path=topology_path)
    monkeypatch.setenv("JASPER_OUTPUT_TOPOLOGY_PATH", str(topology_path))
    observed = classify_output_cards(
        [OutputCardFact(card_id="card", device_id=observed_id, has_playback=True)]
    )
    evidence.seed("output_hardware_state", observed)

    assert audio.check_active_speaker_output_hardware_match().status == "ok"
    assert declared_hardware_mismatch(topology, observed) is None


@pytest.mark.parametrize(
    ("observed_id", "observed_count"),
    [("innomaker_hifi_amp_pro", 8), ("hifiberry_dac8x", 2)],
    ids=["device_only", "count_only"],
)
def test_hardware_that_differs_in_one_field_is_a_mismatch(
    monkeypatch, tmp_path, observed_id, observed_count
):
    topology_path = tmp_path / "output_topology.json"
    save_output_topology(mono_output_topology(), path=topology_path)
    monkeypatch.setenv("JASPER_OUTPUT_TOPOLOGY_PATH", str(topology_path))
    evidence.seed("output_hardware_state", OutputHardwareState(
        profile_id=observed_id, profile_label=observed_id, status="ready",
        physical_output_count=observed_count,
    ))

    active = audio.check_active_speaker_output_hardware_match()

    assert active.reason == audio.REASON_OUTPUT_HARDWARE_MISMATCH


def test_output_hardware_state_warns_without_a_record():
    evidence.seed("output_hardware_state", None)

    result = audio.check_output_hardware_state()

    assert result.status == "warn"
    assert result.reason == audio.REASON_OUTPUT_HARDWARE_STATE_UNAVAILABLE


def test_output_hardware_reconcile_degraded_marker_warns():
    evidence.seed("output_hardware_degraded", True)

    result = audio.check_output_hardware_reconcile_degraded()

    assert result.status == "warn"
    assert result.reason == audio.REASON_OUTPUT_HARDWARE_DEGRADED


def test_output_hardware_reconcile_not_degraded_carries_no_degraded_reason():
    evidence.seed("output_hardware_degraded", False)

    result = audio.check_output_hardware_reconcile_degraded()

    assert result.status == "ok"
    assert result.reason != audio.REASON_OUTPUT_HARDWARE_DEGRADED


@pytest.mark.parametrize(
    "case",
    ["no_dongle", "state_unavailable", "blocked_state", "active_apple_profile"],
)
def test_output_hardware_stray_apple_dongle_ok_cases(case):
    # Built here, not in the decorator: _I2S_STATE is defined later in this module.
    states = {
        "no_dongle": _I2S_STATE,
        "state_unavailable": None,
        "blocked_state": replace(
            _I2S_STATE, status="partial", profile_id="unknown", apple_dac_count=3
        ),
        "active_apple_profile": replace(
            _I2S_STATE, profile_id=APPLE_USB_C_DONGLE_ID, apple_dac_count=1
        ),
    }
    evidence.seed("output_hardware_state", states[case])

    result = audio.check_output_hardware_stray_apple_dongle()

    assert result.status == "ok"
    assert result.reason == ""


def test_output_hardware_stray_apple_dongle_warns_beside_a_registered_dac():
    """ADR-0235 D8: a HAT beside a stray Apple dongle classifies ``ready`` with no issue."""
    evidence.seed("output_hardware_state", replace(_I2S_STATE, apple_dac_count=1))

    result = audio.check_output_hardware_stray_apple_dongle()

    assert result.status == "warn"
    assert result.reason == audio.REASON_OUTPUT_HARDWARE_STRAY_APPLE_DONGLE


def test_extract_card_name_returns_none_for_shorthand():
    assert audio._extract_card_name("hw:7,1") is None
    assert audio._extract_card_name("plughw:0,0") is None


def test_extract_card_name_named_card_passthrough():
    assert audio._extract_card_name("Array") == "Array"
    assert audio._extract_card_name("plughw:CARD=Loopback") == "Loopback"


def test_check_arecord_l_card_device_match():
    fake_output = (
        "card 0: dongle [USB Audio], device 0: USB Audio [USB Audio]\n"
        "card 1: Array [XVF3800 Voice Capture], device 0: USB Audio\n"
        "card 6: Loopback [Loopback], device 0: Loopback PCM\n"
        "card 6: Loopback [Loopback], device 1: Loopback PCM\n"
        "card 7: LoopbackAEC [Loopback], device 0: Loopback PCM\n"
        "card 7: LoopbackAEC [Loopback], device 1: Loopback PCM\n"
    )
    with (
        patch.object(
            audio,
            "run",
            return_value=type(
                "FakeProc", (), {"stdout": fake_output, "returncode": 0}
            )(),
        ),
        patch.object(shutil, "which", return_value="/usr/bin/arecord"),
    ):
        assert audio._check_arecord_l_card_device(7, 1) is True
        assert audio._check_arecord_l_card_device(7, 0) is True
        assert audio._check_arecord_l_card_device(99, 0) is False


def test_check_arecord_l_does_not_match_wrong_card():
    """Both numbers must come from the same line."""
    fake_output = (
        "card 6: Loopback [Loopback], device 1: Loopback PCM\n"
        "card 7: LoopbackAEC [Loopback], device 0: Loopback PCM\n"
    )
    with (
        patch.object(
            audio,
            "run",
            return_value=type(
                "FakeProc", (), {"stdout": fake_output, "returncode": 0}
            )(),
        ),
        patch.object(shutil, "which", return_value="/usr/bin/arecord"),
    ):
        assert audio._check_arecord_l_card_device(7, 1) is False


@pytest.mark.parametrize(
    "arecord_l, status, reason",
    [
        (
            "card 7: LoopbackAEC [Loopback], device 1: Loopback PCM\n",
            "ok", "",
        ),
        (
            "card 0: dongle [USB Audio], device 0: USB Audio\n",
            "fail", audio.REASON_MIC_CARD_ABSENT,
        ),
    ],
    ids=["present", "absent"],
)
def test_check_mic_card_routes_shorthand_through_arecord_l(
    monkeypatch, arecord_l, status, reason
):
    cfg = _fresh_cfg(
        monkeypatch,
        GEMINI_API_KEY="AIzaSyTest",
        JASPER_MIC_DEVICE="hw:7,1",
    )
    with (
        patch.object(
            audio,
            "run",
            return_value=type(
                "FakeProc", (), {"stdout": arecord_l, "returncode": 0}
            )(),
        ),
        patch.object(shutil, "which", return_value="/usr/bin/arecord"),
    ):
        r = audio.check_mic_card_matches_config(cfg)
    assert r.status == status
    assert r.reason == reason


def test_check_mic_capture_falls_back_to_daemon_active(monkeypatch):
    """The daemon that holds the capture handle IS the evidence."""
    cfg = _fresh_cfg(
        monkeypatch,
        GEMINI_API_KEY="AIzaSyTest",
        JASPER_MIC_DEVICE="hw:7,1",
    )

    class FakeSD:
        def rec(self, *a, **kw):
            raise ValueError("No input device matching 'hw:7,1'")

    stub_sounddevice(monkeypatch, FakeSD())
    with patch.object(audio, "_jasper_voice_active", return_value=True):
        r = audio.check_mic_capture(cfg)
    assert r.status == "skipped"
    assert r.reason == audio.REASON_MIC_HELD_BY_VOICE


def test_check_mic_capture_fails_hard_when_daemon_inactive(monkeypatch):
    cfg = _fresh_cfg(
        monkeypatch,
        GEMINI_API_KEY="AIzaSyTest",
        JASPER_MIC_DEVICE="hw:7,1",
    )

    class FakeSD:
        def rec(self, *a, **kw):
            raise ValueError("No input device matching 'hw:7,1'")

    stub_sounddevice(monkeypatch, FakeSD())
    with patch.object(audio, "_jasper_voice_active", return_value=False):
        r = audio.check_mic_capture(cfg)
    assert r.status == "fail"
    assert r.reason == audio.REASON_MIC_CAPTURE_OPEN_FAILED


def _sync_mode_state(*syncs):
    return OutputHardwareState(
        profile_id=APPLE_USB_C_DONGLE_ID,
        profile_label="Apple USB-C audio adapter",
        status="ready",
        physical_output_count=2,
        apple_dac_count=len(syncs),
        child_devices=tuple(
            OutputCardFact(
                card_id=f"A{i or ''}",
                device_id=APPLE_USB_C_DONGLE_ID,
                endpoint_sync=tag,
                has_playback=True,
            )
            for i, tag in enumerate(syncs)
        ),
    )


_I2S_STATE = OutputHardwareState(
    profile_id="hifiberry_dac8x",
    profile_label="HiFiBerry DAC8x",
    status="ready",
    physical_output_count=8,
    child_devices=(
        OutputCardFact(
            card_id="DAC8x",
            device_id="hifiberry_dac8x",
            endpoint_sync=None,
            has_playback=True,
        ),
    ),
)

def test_dac_sync_mode_skips_before_probing_when_no_xvf_mic(monkeypatch):
    """Chip-AEC is moot without the mic."""
    monkeypatch.setattr(audio.xvf3800, "is_present", lambda: False)
    monkeypatch.setattr(
        audio,
        "_output_hardware_state_or_none",
        lambda: (_ for _ in ()).throw(AssertionError("must not probe")),
    )

    result = audio.check_dac_usb_sync_mode()

    assert result.status == "skipped"
    assert result.reason == audio.REASON_DAC_SYNC_NOT_APPLICABLE


@pytest.mark.parametrize(
    "state, status, reason",
    [
        (_sync_mode_state("SYNC"), "ok", ""),
        (_sync_mode_state("ADAPTIVE"), "ok", ""),
        # Advisory only: the binding chip-AEC gate is fixed DAC qualification.
        (_sync_mode_state("ASYNC"), "warn", audio.REASON_DAC_SYNC_ASYNC),
        # An I2S HAT has no USB endpoint sync tag.
        (_I2S_STATE, "skipped", audio.REASON_DAC_SYNC_I2S),
        (None, "warn", audio.REASON_OUTPUT_HARDWARE_STATE_UNAVAILABLE),
    ],
    ids=["sync", "adaptive", "async", "i2s", "state-unavailable"],
)
def test_check_dac_usb_sync_mode_verdicts(monkeypatch, state, status, reason):
    monkeypatch.setattr(audio.xvf3800, "is_present", lambda: True)
    monkeypatch.setattr(
        audio, "_output_hardware_state_or_none", lambda: state
    )

    result = audio.check_dac_usb_sync_mode()

    assert result.status == status
    assert result.reason == reason


# An absent microphone gives one yellow `microphone` row and no red row: the card and
# capture checks defer to jasper.voice.mic_presence and do not probe ALSA again.


_CFG = types.SimpleNamespace(
    mic_device="Array", mic_capture_rate=16000, mic_capture_channels=1
)


def _absent() -> MicPresence:
    return MicPresence(
        present=False,
        reason=MIC_ABSENT_NO_LOCAL_OR_ACCESSORY,
        detail="no candidate microphone present and no accessory microphone paired",
    )


def _present() -> MicPresence:
    return MicPresence(present=True, is_xvf=True, alsa_card="Array", capture_channels=6)


def _present_non_xvf() -> MicPresence:
    return MicPresence(present=True)


def _push_to_talk_only() -> MicPresence:
    """Gate open (a remote is paired), but no local mic to probe."""
    return MicPresence(present=True, accessory_sources=("wiim_remote_2",))


def _local_mic_and_accessory() -> MicPresence:
    """A healthy non-XVF local mic on a box that ALSO has a remote paired."""
    return MicPresence(present=True, accessory_sources=("wiim_remote_2",))


@pytest.fixture(autouse=True)
def _not_bonded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(audio, "parked_follower_result", lambda _label: None)


@pytest.mark.parametrize(
    "presence, status, reason",
    [
        (_absent, "warn", audio.REASON_MIC_ABSENT),
        (_present, "ok", ""),
        # No XVF enrichment, but it IS a microphone.
        (_present_non_xvf, "ok", ""),
        # The headline reads the OR verdict; `mic ALSA card` and `mic capture` tell a
        # remote from a local mic (issue #2205).
        (_push_to_talk_only, "ok", ""),
        (_local_mic_and_accessory, "ok", ""),
    ],
    ids=["absent", "xvf", "non-xvf", "accessory-only", "local-plus-accessory"],
)
def test_microphone_headline_verdicts(
    monkeypatch: pytest.MonkeyPatch, presence, status, reason
) -> None:
    evidence.seed("mic_presence", presence())
    r = audio.check_microphone()
    assert r.name == "microphone"
    assert r.status == status
    assert r.reason == reason


def test_card_and_capture_defer_when_absent() -> None:
    evidence.seed("mic_presence", _absent())
    card = audio.check_mic_card_matches_config(_CFG)
    cap = audio.check_mic_capture(_CFG)
    # Nothing was probed, so neither row may claim a green tick.
    assert card.status == "skipped"
    assert card.reason == audio.REASON_MIC_ABSENT_DEFERRED
    assert cap.status == "skipped"
    assert cap.reason == audio.REASON_MIC_ABSENT_DEFERRED


def test_absent_mic_is_one_flag_zero_failures() -> None:
    evidence.seed("mic_presence", _absent())
    statuses = [
        r.status for r in (
            audio.check_microphone(),
            audio.check_mic_card_matches_config(_CFG),
            audio.check_mic_capture(_CFG),
        )
    ]
    assert statuses.count("fail") == 0
    assert statuses.count("warn") == 1


def test_soften_never_upgrades_a_passing_or_warning_result() -> None:
    presence = _push_to_talk_only()
    for status in ("ok", "warn"):
        original = audio.CheckResult(
            "mic capture", status, "detail",
            reason="" if status == "ok" else "mic_capture_iffy",
        )
        assert audio._soften_for_push_to_talk(original, presence) is original


def test_soften_leaves_failures_alone_without_an_accessory() -> None:
    original = audio.CheckResult(
        "mic capture", "fail", "Array: no such device",
        reason="mic_capture_missing",
    )
    assert audio._soften_for_push_to_talk(original, _present_non_xvf()) is original


def test_recorded_silence_stays_a_failure_even_with_an_accessory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A mic that OPENS but records silence is broken, not absent."""
    evidence.seed("mic_presence", _push_to_talk_only())
    rec = types.SimpleNamespace()

    class _FakeSd:
        @staticmethod
        def rec(*_a: object, **_k: object) -> object:
            return rec

    class _FakeNp:
        @staticmethod
        def abs(_x: object) -> object:
            return types.SimpleNamespace(max=lambda: 0)

    stub_sounddevice(monkeypatch, _FakeSd)
    # Its import chain needs the real `numpy.lib`, so import it before the stub below
    # replaces `sys.modules["numpy"]`.
    import jasper.voice.mic_capture  # noqa: F401

    monkeypatch.setitem(sys.modules, "numpy", _FakeNp)
    result = audio.check_mic_capture(_CFG)
    assert result.status == "fail"
    assert result.reason == audio.REASON_MIC_CAPTURE_SILENT


# The call sites of `_soften_for_push_to_talk`. The one in `check_mic_capture` matters most:
# on a push-to-talk box voice exits 66, so the `_jasper_voice_active()` short-circuit above
# it does not fire, and a lost softening makes jasper-doctor exit 1 on a correct speaker.


def _drive_hw_shorthand_site(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(audio, "_check_arecord_l_card_device", lambda *a: False)
    cfg = types.SimpleNamespace(
        mic_device="hw:7,1", mic_capture_rate=16000, mic_capture_channels=1,
    )
    return audio.check_mic_card_matches_config(cfg)


def _drive_card_name_site(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(
        audio, "check_alsa_card",
        lambda *a, **k: audio.CheckResult(
            "mic ALSA card (Array)", "fail", "absent",
            reason=audio.REASON_ALSA_CARD_ABSENT,
        ),
    )
    return audio.check_mic_card_matches_config(_CFG)


def _drive_capture_open_failure_site(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(audio, "_jasper_voice_active", lambda: False)

    class _FakeSd:
        @staticmethod
        def rec(*_a: object, **_k: object) -> object:
            raise OSError("no such device")

    stub_sounddevice(monkeypatch, _FakeSd)
    # Its import chain needs the real `numpy.lib`, which the stub below replaces.
    import jasper.voice.mic_capture  # noqa: F401

    monkeypatch.setitem(sys.modules, "numpy", types.SimpleNamespace())
    return audio.check_mic_capture(_CFG)


@pytest.mark.parametrize(
    "scenario,probe_reason",
    [
        (_drive_hw_shorthand_site, audio.REASON_MIC_CARD_ABSENT),
        (_drive_card_name_site, audio.REASON_ALSA_CARD_ABSENT),
        (_drive_capture_open_failure_site, audio.REASON_MIC_CAPTURE_OPEN_FAILED),
    ],
    ids=lambda v: getattr(v, "__name__", v),
)
def test_every_soften_call_site_keeps_the_probe_reason(
    monkeypatch: pytest.MonkeyPatch, scenario, probe_reason
) -> None:
    evidence.seed("mic_presence", _push_to_talk_only())

    result = scenario(monkeypatch)

    assert result.status == "warn"
    assert result.reason == probe_reason


@pytest.mark.parametrize(
    "aplay_l, status, reason",
    [
        ("null\nhw:CARD=Loopback,DEV=0\n", "ok", ""),
        ("null\ndefault\n", "fail", audio.REASON_LOOPBACK_MISSING),
    ],
    ids=["present", "missing"],
)
def test_check_loopback_verdicts(monkeypatch, aplay_l, status, reason) -> None:
    def fake_run(cmd: list[str], timeout: float = 5.0) -> subprocess.CompletedProcess:
        assert timeout == 5.0
        assert cmd == ["aplay", "-L"]
        return subprocess.CompletedProcess(cmd, 0, stdout=aplay_l, stderr="")

    monkeypatch.setattr(audio, "run", fake_run)

    result = audio.check_loopback()

    assert result.name == "snd-aloop"
    assert result.status == status
    assert result.reason == reason
