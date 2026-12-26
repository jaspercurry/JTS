# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the jasper-doctor CamillaDSP-graph checks."""

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from jasper.route import settings as audio_settings
from jasper.route import plan as route_plan
from jasper.camilla.client import CamillaUnavailable
from jasper.cli.doctor import (
    _shared,
    audio_runtime_camilla,
    audio_runtime_fanin,
    audio_runtime_outputd,
)
from jasper.cli.doctor._evidence import evidence
from jasper.platform.doctor_contract import summarize
from jasper.output.dac import APPLE_USB_C_DONGLE_ID

from ._doctor_audio_runtime_fixtures import (
    _patch_status_reader,
    _seed_units,
)
from .doctor_test_support import _own_group

_GETCONFIG_READBACK = (
    Path(__file__).parent / "fixtures" / "camilla_readback" / "camilladsp_4.1.3_getconfig.yml"
)


def test_check_camilla_service_ok_when_enabled_and_active(monkeypatch):
    _seed_units()

    result = audio_runtime_camilla.check_camilla_service()

    assert result.status == "ok"


@pytest.mark.parametrize(
    "enabled, active, reason, silent",
    [
        # Enabled but cleanly inactive is never `failed`, so no other check names
        # it (#2163).
        ("enabled", "inactive",
         audio_runtime_camilla.REASON_CAMILLA_INACTIVE, True),
        ("disabled", "inactive",
         audio_runtime_camilla.REASON_CAMILLA_UNIT_NOT_ENABLED, True),
        ("not-found", "inactive",
         audio_runtime_camilla.REASON_CAMILLA_UNIT_MISSING, True),
    ],
)
def test_check_camilla_service_failures(monkeypatch, enabled, active, reason, silent):
    _seed_units(enabled=enabled, active=active)

    result = audio_runtime_camilla.check_camilla_service()

    assert (result.status, result.reason, result.speaker_silent) == (
        "fail", reason, silent,
    )


def test_check_camilla_service_a_load_error_is_not_missing(monkeypatch):
    """Only ``"not-found"`` is missing (#2163)."""
    evidence.seed("units", {
        "jasper-camilla.service": {
            "unit": "jasper-camilla.service",
            "load_state": "error",
            "unit_file_state": "enabled",
            "active_state": "inactive",
        },
    })

    result = audio_runtime_camilla.check_camilla_service()

    assert (result.status, result.reason, result.speaker_silent) == (
        "fail", audio_runtime_camilla.REASON_CAMILLA_INACTIVE, True,
    )


# A deploy left /var/lib/camilladsp/configs without group-write (mode 2755), so the
# non-root jasper-web user could not write the staged active-speaker config.


@pytest.mark.parametrize(
    "mode, group, status, reason",
    [
        (0o2775, None, "ok", ""),
        (0o2755, None, "fail", audio_runtime_camilla.REASON_CAMILLA_CONFIG_DIR_NOT_WRITABLE),
        # Without setgid, a NEW subdirectory made by root is group-root.
        (0o0775, None, "fail", audio_runtime_camilla.REASON_CAMILLA_CONFIG_DIR_NOT_WRITABLE),
        (
            0o2775, "jts-no-such-group-xyz", "fail",
            audio_runtime_camilla.REASON_CAMILLA_CONFIG_DIR_NOT_WRITABLE,
        ),
        (None, None, "warn", audio_runtime_camilla.REASON_CAMILLA_CONFIG_DIR_MISSING),
    ],
    ids=["group-writable", "group-readonly", "setgid-lost", "wrong-group", "absent"],
)
def test_camilla_configs_writable_verdicts(monkeypatch, tmp_path, mode, group, status, reason):
    d = tmp_path / "configs"
    if mode is not None:
        d.mkdir()
        # BSD parents (macOS /private/tmp) hand a new dir their own group.
        os.chown(d, -1, os.getgid())
        os.chmod(d, mode)
        # macOS sandboxes clear setgid on chmod; pin the classifier's input mode.
        real_stat = Path.stat
        st = os.stat_result((d.stat().st_mode | (mode & 0o2000), *d.stat()[1:]))
        monkeypatch.setattr(Path, "stat", lambda path, **kwargs: st if path == d else real_stat(path, **kwargs))

    res = audio_runtime_camilla._camilla_configs_writable_result(
        d, expected_group=group or _own_group()
    )

    assert res.status == status
    assert res.reason == reason


def test_camilla_configs_writable_targets_the_constant_dir(monkeypatch, tmp_path):
    """The check reads CAMILLA_CONFIGS_DIR."""
    monkeypatch.setattr(audio_runtime_camilla, "CAMILLA_CONFIGS_DIR", tmp_path / "nope")

    res = audio_runtime_camilla.check_camilla_configs_writable()

    assert res.status == "warn"
    assert res.reason == audio_runtime_camilla.REASON_CAMILLA_CONFIG_DIR_MISSING


def _camilla_controller(monkeypatch, *, volume, clipped):
    constructed: list[tuple[str, int]] = []

    class Controller:
        def __init__(self, host: str, port: int) -> None:
            constructed.append((host, port))

        async def get_volume_db(self):
            if isinstance(volume, Exception):
                raise volume
            return volume

        async def get_clipped_samples(self):
            if isinstance(clipped, Exception):
                raise clipped
            return clipped

        async def close(self):
            pass

    monkeypatch.setattr(audio_runtime_camilla, "CamillaController", Controller)
    return constructed


@pytest.mark.parametrize(
    "volume, clipped, status, reason",
    [
        (-12.5, 0, "ok", ""),
        (
            CamillaUnavailable("operation exceeded 5.0s"), 0, "fail",
            audio_runtime_camilla.REASON_CAMILLA_UNREACHABLE,
        ),
        # clipped_samples is optional: its failure must not sink the probe.
        (-18.0, CamillaUnavailable("status command unavailable"), "ok", ""),
        # Non-negotiable 1 (hearing): a fader above the ceiling is a fail.
        (6.0, 0, "fail", audio_runtime_camilla.REASON_CAMILLA_VOLUME_ABOVE_CEILING),
    ],
    ids=["healthy", "timeout", "clipped-optional", "above-ceiling"],
)
async def test_check_camilla_websocket_verdicts(
    monkeypatch, volume, clipped, status, reason
):
    constructed = _camilla_controller(monkeypatch, volume=volume, clipped=clipped)
    cfg = SimpleNamespace(camilla_host="127.0.0.1", camilla_port=1234)

    result = await audio_runtime_camilla.check_camilla_websocket(cfg)

    assert result.status == status
    assert result.reason == reason
    assert constructed == [("127.0.0.1", 1234)]


_MISSING_VOLUME_LIMIT_CONFIGS = [
    "devices:\n  samplerate: 48000\n",
    "devices:\n  volume_limit: null\n",
    "devices:\n  volume_limit: invalid\n",
    "devices:\n  volume_limit: nan\n",
    "devices:\n  volume_limit: inf\n",
    "devices:\n  volume_limit: -inf\n",
    "devices:\n  playback:\n    volume_limit: 0.0\n",
    "devices:\n  volume_limit: 0.0\ndevices: {volume_limit: 9.0}\n",
    "devices:\n  volume_limit: 0.0\n  volume_limit: 6.0\n",
]


@pytest.mark.parametrize(
    "raw, status, reason",
    [
        (_GETCONFIG_READBACK.read_text(), "ok", ""),
        ("devices:\n  volume_limit: -3.0\n", "ok", ""),
        ("devices:\n  volume_limit: 6.0\n", "fail", "live_volume_limit_above_ceiling"),
        *((text, "fail", "live_volume_limit_absent") for text in _MISSING_VOLUME_LIMIT_CONFIGS),
        (None, "skipped", "live_volume_limit_no_active_graph"),
        (" \n", "skipped", "live_volume_limit_no_active_graph"),
        (CamillaUnavailable("unavailable"), "skipped", "live_volume_limit_unavailable"),
    ],
)
async def test_check_camilla_live_volume_limit_verdicts(monkeypatch, raw, status, reason):
    class Controller:
        async def get_active_config_raw(self):
            if isinstance(raw, Exception):
                raise raw
            return raw

        async def close(self):
            pass

    monkeypatch.setattr(audio_runtime_camilla, "primary_controller", Controller)

    result = await audio_runtime_camilla.check_camilla_live_volume_limit()

    assert (result.status, result.reason) == (status, reason)


# Non-negotiable 1 (hearing): CamillaDSP volume_limit.


def _point_at_config(monkeypatch, tmp_path, text, *, name="v1.yml"):
    config = tmp_path / name
    config.write_text(text)
    statefile = tmp_path / "statefile.yml"
    statefile.write_text(f"config_path: {config}\n")
    monkeypatch.setenv("JASPER_CAMILLA_STATEFILE", str(statefile))
    return config


@pytest.mark.parametrize(
    "text, status, reason",
    [
        ("devices:\n  volume_limit: 0.0\n", "ok", ""),
        ("devices:\n  volume_limit: -3.0\n", "ok", ""),
        ("devices:\n  volume_limit: 6.0\n", "fail", "volume_limit_above_ceiling"),
        *((text, "fail", "volume_limit_absent") for text in _MISSING_VOLUME_LIMIT_CONFIGS),
        (None, "fail", "camilla_config_unreadable"),
        (FileNotFoundError(), "fail", "camilla_config_missing"),
    ],
)
def test_check_camilla_volume_limit_verdicts(monkeypatch, tmp_path, text, status, reason):
    config = _point_at_config(monkeypatch, tmp_path, text if isinstance(text, str) else "")
    if not isinstance(text, str):
        config.unlink()
        if text is None:
            config.mkdir()

    result = audio_runtime_camilla.check_camilla_volume_limit()

    assert (result.status, result.reason) == (status, reason)


def _stage_ring_config(
    tmp_path,
    monkeypatch,
    chunksize: int,
    extra: str = "",
    *,
    capture_device: str | None = None,
    playback_device: str | None = None,
) -> None:
    from jasper.fanin.coupling import RING_CAPTURE_DEVICE, RING_PLAYBACK_DEVICE

    capture_device = RING_CAPTURE_DEVICE if capture_device is None else capture_device
    playback_device = RING_PLAYBACK_DEVICE if playback_device is None else playback_device
    _point_at_config(
        monkeypatch,
        tmp_path,
        "devices:\n"
        "  samplerate: 48000\n"
        f"  chunksize: {chunksize}\n"
        f"{extra}"
        "  capture:\n"
        "    type: Alsa\n"
        f'    device: "{capture_device}"\n'
        "  playback:\n"
        "    type: Alsa\n"
        f'    device: "{playback_device}"\n',
        name="ring.yml",
    )


def test_check_camilla_ring_chunk_fails_over_capacity(monkeypatch, tmp_path):
    """The ring cannot open this chunk, so the box is silent."""
    from jasper.fanin.coupling import RING_CAPTURE_DEVICE, ring_capacity_frames

    _stage_ring_config(tmp_path, monkeypatch, ring_capacity_frames(RING_CAPTURE_DEVICE) * 4)

    r = audio_runtime_camilla.check_camilla_ring_chunk_fits()

    assert r.status == "fail"
    assert r.reason == audio_runtime_camilla.REASON_RING_CHUNK_ABOVE_CAPACITY


def test_check_camilla_ring_chunk_fails_when_it_fits_ring_a_but_not_ring_b(
    monkeypatch, tmp_path
):
    """CamillaDSP cannot open Ring B at a chunk above Ring B's capacity, and
    restart-loops (#4124)."""
    from jasper.fanin.coupling import (
        RING_CAPTURE_DEVICE,
        RING_PLAYBACK_DEVICE,
        ring_capacity_frames,
    )

    capture_capacity = ring_capacity_frames(RING_CAPTURE_DEVICE)
    playback_capacity = ring_capacity_frames(RING_PLAYBACK_DEVICE)
    assert capture_capacity > playback_capacity
    _stage_ring_config(tmp_path, monkeypatch, capture_capacity)

    r = audio_runtime_camilla.check_camilla_ring_chunk_fits()

    assert r.status == "fail"
    assert r.reason == audio_runtime_camilla.REASON_RING_CHUNK_ABOVE_CAPACITY


@pytest.mark.parametrize(
    "device_attr, other_role",
    [("RING_CAPTURE_DEVICE", "playback_device"), ("RING_PLAYBACK_DEVICE", "capture_device")],
    ids=["ring-a", "ring-b"],
)
def test_check_camilla_ring_chunk_ok_at_capacity(
    monkeypatch, tmp_path, device_attr, other_role
):
    """Ring A and Ring B have different capacities (#4124)."""
    from jasper.fanin import coupling as fanin_coupling
    from jasper.fanin.coupling import ring_capacity_frames

    device = getattr(fanin_coupling, device_attr)
    capacity = ring_capacity_frames(device)
    other_kwargs = {other_role: "not_a_ring_device"}
    _stage_ring_config(tmp_path, monkeypatch, capacity, **other_kwargs)

    r = audio_runtime_camilla.check_camilla_ring_chunk_fits()

    assert r.status == "ok"


def test_check_camilla_ring_chunk_fails_a_target_over_camillas_ceiling(
    monkeypatch, tmp_path
):
    """The chunk fits the ring, but the box is still dead."""
    _stage_ring_config(
        tmp_path, monkeypatch, 256, extra="  queuelimit: 4\n  target_level: 4096\n",
    )

    r = audio_runtime_camilla.check_camilla_ring_chunk_fits()

    assert r.status == "fail"
    assert r.reason == audio_runtime_camilla.REASON_RING_TARGET_LEVEL_ABOVE_CEILING


def test_check_camilla_ring_chunk_warns_on_a_target_over_the_ring_capacity(
    monkeypatch, tmp_path
):
    """The graph can never reach a fill that the whole ring cannot hold."""
    from jasper.fanin.coupling import RING_PLAYBACK_DEVICE, ring_capacity_frames

    capacity = ring_capacity_frames(RING_PLAYBACK_DEVICE)
    _stage_ring_config(
        tmp_path, monkeypatch, capacity,
        extra=f"  queuelimit: 4\n  target_level: {capacity * 2}\n",
    )

    r = audio_runtime_camilla.check_camilla_ring_chunk_fits()

    assert r.status == "warn"
    assert r.reason == audio_runtime_camilla.REASON_RING_TARGET_LEVEL_ABOVE_CAPACITY
    assert r.speaker_silent is False


def test_check_camilla_ring_chunk_not_applicable_off_the_ring(monkeypatch, tmp_path):
    _point_at_config(
        monkeypatch, tmp_path, "devices:\n  samplerate: 48000\n  chunksize: 1024\n",
    )

    r = audio_runtime_camilla.check_camilla_ring_chunk_fits()

    assert r.status == "skipped"
    assert r.reason == audio_runtime_camilla.REASON_RING_CHUNK_NOT_APPLICABLE


@pytest.mark.parametrize(
    ("check", "expected_status", "expected_reason"),
    [
        (
            audio_runtime_fanin.check_fanin_service,
            "fail",
            audio_runtime_fanin.REASON_FANIN_STATUS_MALFORMED,
        ),
        (
            audio_runtime_outputd.check_outputd_service,
            "fail",
            audio_runtime_outputd.REASON_OUTPUTD_STATUS_MALFORMED,
        ),
    ],
)
def test_status_consumers_classify_non_object_root_without_crashing(
    monkeypatch, check, expected_status, expected_reason
):
    _seed_units()
    _patch_status_reader(monkeypatch, b"[]")

    result = check()

    assert result.status == expected_status
    assert result.reason == expected_reason


# Every source plays through these three, so a fail from any of them is silence. They
# share `_shared.service_state_failure`; delete the guards below when it is replaced.
_OUTPUT_CHAIN_CHECKS = (
    audio_runtime_fanin.check_fanin_service,
    audio_runtime_camilla.check_camilla_service,
    audio_runtime_outputd.check_outputd_service,
)
_OUTPUT_CHAIN_IDS = [check.__name__ for check in _OUTPUT_CHAIN_CHECKS]


@pytest.mark.parametrize(
    "check, reason",
    [
        (audio_runtime_fanin.check_fanin_service,
         audio_runtime_fanin.REASON_FANIN_INACTIVE),
        (audio_runtime_outputd.check_outputd_service,
         audio_runtime_outputd.REASON_OUTPUTD_INACTIVE),
    ],
    ids=["check_fanin_service", "check_outputd_service"],
)
def test_a_stopped_output_chain_unit_reads_speaker_silent(check, reason):
    """camilla's rows are in ``test_check_camilla_service_failures``."""
    _seed_units(active="inactive")

    result = check()

    assert (result.status, result.reason, result.speaker_silent) == (
        "fail", reason, True,
    )


@pytest.mark.parametrize("check", _OUTPUT_CHAIN_CHECKS, ids=_OUTPUT_CHAIN_IDS)
def test_no_systemd_claims_nothing_about_the_speaker(check):
    """Nothing was observed, so the row may not assert silence."""
    evidence.seed("units", None)

    result = check()

    assert (result.status, result.reason, result.speaker_silent) == (
        "skipped", _shared.REASON_SYSTEMCTL_UNAVAILABLE, False,
    )


def test_a_broken_output_chain_makes_the_whole_report_read_silent():
    _seed_units(active="inactive")

    assert summarize([check() for check in _OUTPUT_CHAIN_CHECKS]) == {
        "fails": 3, "warns": 0, "speaker_silent": True,
    }


def test_audio_runtime_plan_doctor_warns_on_shadowed_knob(monkeypatch):
    plan = route_plan.build_audio_runtime_plan(
        base_env={"JASPER_CAMILLA_CHUNKSIZE": "512"},
        outputd_env={"JASPER_CAMILLA_CHUNKSIZE": "256"},
        profile_id=APPLE_USB_C_DONGLE_ID,
        route_mode="solo",
    )
    monkeypatch.setattr(
        route_plan,
        "build_audio_runtime_plan_from_system",
        lambda: plan,
    )

    r = audio_runtime_camilla.check_audio_runtime_plan()

    assert r.status == "warn"
    assert r.reason == audio_runtime_camilla.REASON_AUDIO_PLAN_WARNINGS


def test_audio_runtime_plan_doctor_reports_policy_and_emitted_apart(
    monkeypatch, tmp_path
):
    config = tmp_path / "sound_current.yml"
    config.write_text(
        "devices:\n"
        "  samplerate: 48000\n"
        "  chunksize: 256\n"
        "  target_level: 1536\n"
    )
    plan = route_plan.build_audio_runtime_plan(
        outputd_env={
            "JASPER_CAMILLA_CHUNKSIZE": "1024",
            "JASPER_CAMILLA_TARGET_LEVEL": "2048",
        },
        route_mode="solo",
        correction_config_path=str(config),
    )
    monkeypatch.setattr(
        route_plan,
        "build_audio_runtime_plan_from_system",
        lambda: plan,
    )

    r = audio_runtime_camilla.check_audio_runtime_plan()

    assert r.status == "ok"
    assert r.reason == ""
    assert plan.camilla_emitted is not None


def test_audio_runtime_plan_doctor_passes_a_ring_armed_bonded_box(monkeypatch):
    """A bonded box on the ring is a supported route."""
    plan = route_plan.build_audio_runtime_plan(
        route_mode="active_leader",
    )
    monkeypatch.setattr(
        route_plan,
        "build_audio_runtime_plan_from_system",
        lambda: plan,
    )

    assert audio_runtime_camilla.check_audio_runtime_plan().status == "ok"
    assert plan.errors == ()


def test_audio_runtime_plan_doctor_leaves_the_transport_to_its_own_row(
    monkeypatch, tmp_path
):
    config = tmp_path / "sound_current.yml"
    config.write_text(_ALSA_DEVICES)
    plan = route_plan.build_audio_runtime_plan(
        route_mode="solo", correction_config_path=str(config)
    )
    monkeypatch.setattr(
        route_plan,
        "build_audio_runtime_plan_from_system",
        lambda: plan,
    )

    assert set(plan.route_policy_reason_codes) == {
        route_plan.ROUTE_POLICY_TRANSPORT_INCOHERENT
    }
    assert audio_runtime_camilla.check_audio_runtime_plan().status == "ok"


def test_audio_runtime_plan_doctor_fails_the_usb_route_on_a_bonded_member(monkeypatch):
    plan = route_plan.build_audio_runtime_plan(
        base_env={
            audio_settings.AUDIO_ROUTE_PROFILE_KEY: (
                audio_settings.ROUTE_USB_LOW_LATENCY_48K
            )
        },
        grouping_outputd_env={"JASPER_OUTPUTD_DAC_CONTENT_LANE": "1"},
        route_mode="solo",
    )
    monkeypatch.setattr(
        route_plan,
        "build_audio_runtime_plan_from_system",
        lambda: plan,
    )

    r = audio_runtime_camilla.check_audio_runtime_plan()

    assert r.status == "fail"
    assert r.reason == audio_runtime_camilla.REASON_AUDIO_PLAN_ERRORS


_RAWFILE_DEVICES = """\
devices:
  capture:
    type: RawFile
    filename: "/run/jasper-fanin/camilla.pipe"
  playback:
    type: File
    filename: "/run/jasper-outputd/content.pipe"
filters:
"""

_ALSA_DEVICES = _RAWFILE_DEVICES.replace(
    'type: RawFile\n    filename: "/run/jasper-fanin/camilla.pipe"',
    'type: Alsa\n    device: "plug:jasper_capture"',
)


@pytest.mark.parametrize(
    "text, expected",
    [
        # The File playback must not be read as the capture type.
        (_RAWFILE_DEVICES, {"capture_type": "RawFile", "playback_type": "File"}),
        (_ALSA_DEVICES, {"capture_type": "Alsa", "playback_type": "File"}),
        # No devices block means nothing to compare.
        ("filters:\n  x: 1\n", {}),
    ],
    ids=["rawfile", "alsa", "no-devices-block"],
)
def test_loaded_device_fields_reads_every_lane_from_one_config(
    tmp_path, text, expected
):
    cfg = tmp_path / "c.yml"
    cfg.write_text(text)

    fields = audio_runtime_camilla.loaded_device_fields(cfg)

    assert {k: fields.get(k) for k in expected} == expected
    if not expected:
        assert fields == {}


def test_loaded_device_fields_is_empty_for_a_config_that_is_not_there(tmp_path):
    assert audio_runtime_camilla.loaded_device_fields(tmp_path / "gone.yml") == {}
    assert audio_runtime_camilla.loaded_device_fields(None) == {}


# If the emitter's DEFAULT_PLAYBACK_FORMAT and the loaded file disagree, only this
# check says so.

_S16_PLAYBACK_CFG = """\
devices:
  samplerate: 48000
  capture:
    type: Alsa
    channels: 2
    device: "plug:jasper_capture"
    format: S32_LE
  playback:
    type: Alsa
    channels: 2
    device: "outputd_content_playback"
    format: S16_LE
filters:
"""

_S32_PLAYBACK_CFG = """\
devices:
  samplerate: 48000
  capture:
    type: Alsa
    channels: 2
    device: "plug:jasper_capture"
    format: S32_LE
  playback:
    type: Alsa
    channels: 2
    device: "outputd_content_playback"
    format: S32_LE
filters:
"""


def _run_format_check(monkeypatch, tmp_path, cfg_text):
    cfg = tmp_path / "sound_current.yml"
    cfg.write_text(cfg_text)
    evidence.seed("camilla_config", (cfg.parent, str(cfg)))
    return audio_runtime_camilla.check_camilla_playback_format()


def test_playback_format_ok_when_alsa_lane_matches_the_wide_default(
    monkeypatch, tmp_path
):
    # The ALSA content lane carries DEFAULT_PLAYBACK_FORMAT (S32_LE).
    res = _run_format_check(monkeypatch, tmp_path, _S32_PLAYBACK_CFG)
    assert res.status == "ok"
    assert res.reason == ""


def test_playback_format_fails_on_a_half_flipped_narrow_alsa_lane(
    monkeypatch, tmp_path
):
    # A stale S16_LE file on the raw active lane makes outputd's open fail: it does
    # not convert.
    res = _run_format_check(monkeypatch, tmp_path, _S16_PLAYBACK_CFG)
    assert res.status == "fail"
    assert res.reason == audio_runtime_camilla.REASON_PLAYBACK_FORMAT_MISMATCH


def test_playback_format_skipped_when_no_config_loaded(monkeypatch, tmp_path):
    evidence.seed("camilla_config", (tmp_path, None))
    res = audio_runtime_camilla.check_camilla_playback_format()
    assert res.status == "skipped"
    assert res.reason == audio_runtime_camilla.REASON_PLAYBACK_FORMAT_NO_CONFIG


def test_playback_format_skipped_when_config_has_no_format_field(monkeypatch, tmp_path):
    res = _run_format_check(monkeypatch, tmp_path, "filters:\n")
    assert res.status == "skipped"
    assert res.reason == audio_runtime_camilla.REASON_PLAYBACK_FORMAT_FIELD_ABSENT


# The check is lane-aware: it is keyed on the playback type.

_S16_FILE_PLAYBACK_CFG = """\
devices:
  samplerate: 48000
  capture:
    type: Alsa
    channels: 2
    device: "plug:jasper_capture"
    format: S32_LE
  playback:
    type: File
    channels: 2
    filename: "/run/jasper-snapserver/snapfifo"
    format: S16_LE
filters:
"""

_S32_FILE_PLAYBACK_CFG = """\
devices:
  samplerate: 48000
  capture:
    type: Alsa
    channels: 2
    device: "plug:jasper_capture"
    format: S32_LE
  playback:
    type: File
    channels: 2
    filename: "/run/jasper-snapserver/snapfifo"
    format: S32_LE
filters:
"""


_S16_RING_PLAYBACK_CFG = """\
devices:
  samplerate: 48000
  capture:
    type: Alsa
    channels: 2
    device: "jts_ring_capture"
    format: S16_LE
  playback:
    type: Alsa
    channels: 2
    device: "jts_ring_playback"
    format: S16_LE
filters:
"""

_S32_RING_PLAYBACK_CFG = _S16_RING_PLAYBACK_CFG.replace(
    '    device: "jts_ring_playback"\n    format: S16_LE',
    '    device: "jts_ring_playback"\n    format: S32_LE',
)


def test_playback_format_ok_for_the_fixed_wide_ring(
    monkeypatch, tmp_path
):
    from jasper.fanin.coupling import DEFAULT_PLAYBACK_FORMAT, RING_PLAYBACK_DEVICE
    from jasper.active_speaker.graph.ring_wire import resolve_ring_wire

    assert resolve_ring_wire().sample_format == DEFAULT_PLAYBACK_FORMAT
    assert RING_PLAYBACK_DEVICE in _S32_RING_PLAYBACK_CFG
    res = _run_format_check(monkeypatch, tmp_path, _S32_RING_PLAYBACK_CFG)
    assert res.status == "ok"
    assert res.reason == ""


def test_playback_format_fails_on_a_ring_config_that_drifted_narrow(
    monkeypatch, tmp_path
):
    """A stale narrow graph must not pass because its device is a ring."""
    res = _run_format_check(monkeypatch, tmp_path, _S16_RING_PLAYBACK_CFG)
    assert res.status == "fail"
    assert res.reason == audio_runtime_camilla.REASON_PLAYBACK_FORMAT_MISMATCH


def test_playback_format_ok_for_file_sink_pinned_narrow_while_the_lane_is_wide(
    monkeypatch, tmp_path
):
    # The pipe sink and the parked graph's /dev/null sink are pinned to
    # DEFAULT_PIPE_SINK_FORMAT, independently of the ALSA lane.
    from jasper.camilla.config_contract import DEFAULT_PIPE_SINK_FORMAT
    from jasper.fanin.coupling import DEFAULT_PLAYBACK_FORMAT

    assert DEFAULT_PIPE_SINK_FORMAT != DEFAULT_PLAYBACK_FORMAT
    res = _run_format_check(monkeypatch, tmp_path, _S16_FILE_PLAYBACK_CFG)
    assert res.status == "ok"
    assert res.reason == ""


def test_playback_format_fails_on_a_deliberately_wide_file_sink_config(
    monkeypatch, tmp_path
):
    # Not every File sink passes: S32 is what the ALSA lane wants, not this one.
    res = _run_format_check(monkeypatch, tmp_path, _S32_FILE_PLAYBACK_CFG)
    assert res.status == "fail"
    assert res.reason == audio_runtime_camilla.REASON_PLAYBACK_FORMAT_MISMATCH


def test_expected_playback_format_names_one_owner_per_lane(monkeypatch, tmp_path):
    from jasper.camilla.config_contract import DEFAULT_PIPE_SINK_FORMAT
    from jasper.fanin.coupling import (
        DEFAULT_PLAYBACK_FORMAT,
        RING_ACTIVE_PLAYBACK_DEVICE,
        RING_PLAYBACK_DEVICE,
    )
    from jasper.active_speaker.graph.ring_wire import resolve_ring_wire

    ring_wire = resolve_ring_wire().sample_format

    assert audio_runtime_camilla._expected_playback_format("File", None) == (
        DEFAULT_PIPE_SINK_FORMAT,
        "DEFAULT_PIPE_SINK_FORMAT",
    )
    for device in (RING_PLAYBACK_DEVICE, RING_ACTIVE_PLAYBACK_DEVICE):
        assert audio_runtime_camilla._expected_playback_format("Alsa", device) == (
            ring_wire,
            "resolve_ring_wire",
        )
    assert audio_runtime_camilla._expected_playback_format(
        "Alsa", "outputd_content_playback"
    ) == (DEFAULT_PLAYBACK_FORMAT, "DEFAULT_PLAYBACK_FORMAT")


def test_no_doctor_remedy_names_a_coupling_the_cli_rejects():
    """See ADR-0100."""
    import re
    from pathlib import Path

    import jasper.cli.fanin_coupling_reconcile as cr
    from jasper.cli import doctor as doctor_pkg

    modules = sorted(Path(doctor_pkg.__file__).parent.glob("*.py"))
    assert len(modules) > 1, "the doctor package glob found nothing to judge"
    source = "\n".join(m.read_text(encoding="utf-8") for m in modules)
    # The same source line only: a split remedy or a comment has no verb here.
    named = {
        m.group(1)
        for m in re.finditer(
            r"jasper-fanin-coupling-reconcile[^\S\n]+([A-Za-z_][\w-]*)", source
        )
    }
    assert named, "the doctor stopped printing this remedy at all"

    for token in sorted(named):
        accepted = True
        try:
            cr.main([token, "--help"])
        except SystemExit as exc:
            # 0 = --help printed (the token parsed); 2 = argparse rejected it.
            accepted = exc.code == 0
        assert accepted, (
            f"the doctor prints `jasper-fanin-coupling-reconcile {token}`, which "
            "the CLI rejects"
        )
