# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the jasper-doctor shared-memory-ring checks."""

import fcntl
import json
import os
import struct
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from jasper.active_speaker.camilla_yaml import emit_active_speaker_parked_config
from jasper.cli.doctor import _evidence, audio_runtime_ring
from jasper.cli.doctor._evidence import evidence
from jasper.route import coupling as coupling_reconcile
from jasper.control.transport_eligibility import (
    ACTIVE_ENDPOINT_REMEDY,
    SAVED_DAC_NOT_ATTACHED_REMEDY,
)
from jasper.camilla.config_contract import ACTIVE_OUTPUTD_PLAYBACK_DEVICE
from jasper.fanin.coupling import (
    DEFAULT_OUTPUTD_ACTIVE_RING_PATH,
    RING_ACTIVE_PLAYBACK_DEVICE,
    RING_PLAYBACK_DEVICE,
)
from jasper.grouping.snapfifo import SNAPFIFO
from jasper.output import topology_store as output_topology
from jasper.output.topology import OUTPUT_TOPOLOGY_KIND, OutputTopology, OutputTopologyError
from jasper.output.topology_store import save_output_topology
from jasper.route.grouping_ring import GROUPING_RING_PCM

from ._doctor_audio_runtime_fixtures import (
    _fanin_status_payload,
    _patch_status_reader,
    _seed_units,
)
from .active_speaker_fixtures import (
    PASSIVE_ONLY_DAC_ID,
    PASSIVE_ONLY_DAC_LABEL,
    _active_topology,
    passive_stereo_output_topology,
    register_passive_only_dac,
)
from .doctor_test_support import record_active_dac
from .ring_abi import ring_abi
from .test_ring_header import _ring


def _point_entry_lock_at(monkeypatch, tmp_path: Path) -> Path:
    """Aim the reconcile entry-lock probe at a per-test path, absent by default."""
    lock = tmp_path / "entry.lock"
    monkeypatch.setattr(coupling_reconcile, "ENTRY_LOCK_PATH", str(lock))
    return lock


# ===========================================================================
# check_ring_conf_floor_render
#
# A box whose DAC declares a LatencyFloor gets its ring conf.d rendered by
# jasper-audio-hardware-reconcile, and the rendered period is the ring slot.
# ===========================================================================

SHIPPED_RING_CONF = (
    Path(__file__).resolve().parents[1]
    / "deploy" / "alsa" / "conf.d" / "60-jts-ring.conf"
)


def _stage_floor_conf(monkeypatch, tmp_path, *, dac_id, conf_text=None, status="ready"):
    conf = tmp_path / "60-jts-ring.conf"
    if conf_text is None:
        conf.write_bytes(SHIPPED_RING_CONF.read_bytes())
    else:
        conf.write_text(conf_text, encoding="utf-8")
    monkeypatch.setattr(audio_runtime_ring, "_JTS_RING_CONF_D", str(conf))
    record_active_dac(dac_id, status=status)
    return conf


def _conf_text(period_frames):
    return (
        f"pcm.jts_ring_capture {{\n    period_frames {period_frames}\n"
        "    n_slots 2\n}\n"
        f"pcm.jts_ring_playback {{\n    period_frames {period_frames}\n"
        "    n_slots 2\n}\n"
    )


def _stage_no_active_dac(monkeypatch, tmp_path):
    """No reconciler record at all. The env's JASPER_AUDIO_DAC_ID is NOT
    consulted, so there is no declared floor to read (the missing record is
    another check's warn)."""
    monkeypatch.setenv("JASPER_AUDIO_DAC_ID", "apple_usb_c_dongle")
    monkeypatch.setattr(
        audio_runtime_ring, "_JTS_RING_CONF_D", str(tmp_path / "60-jts-ring.conf")
    )


def _stage_partial_record(monkeypatch, tmp_path):
    """A partial single-DAC record is not ACTIVE (the reconciler does not drive
    it), so it reaches the same branch as no record at all — even though the
    conf.d file itself exists on disk."""
    _stage_floor_conf(
        monkeypatch, tmp_path, dac_id="apple_usb_c_dongle", status="partial"
    )


def _stage_conf_absent(monkeypatch, tmp_path):
    monkeypatch.setattr(
        audio_runtime_ring, "_JTS_RING_CONF_D", str(tmp_path / "missing.conf")
    )
    record_active_dac("apple_usb_c_dongle")


@pytest.mark.parametrize(
    "stage, status, reason",
    [
        (
            _stage_no_active_dac,
            "skipped",
            audio_runtime_ring.REASON_RING_FLOOR_NO_ACTIVE_DAC,
        ),
        (
            _stage_partial_record,
            "skipped",
            audio_runtime_ring.REASON_RING_FLOOR_NO_ACTIVE_DAC,
        ),
        # An id the registry does not know declares no floor to read.
        (
            lambda mp, tp: _stage_floor_conf(mp, tp, dac_id="not_a_registered_dac"),
            "skipped",
            audio_runtime_ring.REASON_RING_FLOOR_NO_ACTIVE_DAC,
        ),
        # The golden Apple case: the shipped conf.d declares the slot.
        (
            lambda mp, tp: _stage_floor_conf(mp, tp, dac_id="apple_usb_c_dongle"),
            "ok",
            audio_runtime_ring.REASON_RING_FLOOR_RENDERED,
        ),
        # Real drift: a conf.d off the ring slot. Warn, not fail — an unrendered conf.d is inert until something
        # arms shm_ring against it.
        (
            lambda mp, tp: _stage_floor_conf(
                mp, tp, dac_id="apple_usb_c_dongle", conf_text=_conf_text(1024)
            ),
            "warn",
            audio_runtime_ring.REASON_RING_FLOOR_UNRENDERED,
        ),
        # Torn: the two PCMs disagree, so there is no single geometry.
        (
            lambda mp, tp: _stage_floor_conf(
                mp,
                tp,
                dac_id="apple_usb_c_dongle",
                conf_text=(
                    "pcm.jts_ring_capture {\n    period_frames 128\n}\n"
                    "pcm.jts_ring_playback {\n    period_frames 1024\n}\n"
                ),
            ),
            "warn",
            audio_runtime_ring.REASON_RING_FLOOR_CONF_PERIOD_INDETERMINATE,
        ),
        # No period_frames line at all.
        (
            lambda mp, tp: _stage_floor_conf(
                mp,
                tp,
                dac_id="apple_usb_c_dongle",
                conf_text="pcm.jts_ring_capture { type jts_ring }\n",
            ),
            "warn",
            audio_runtime_ring.REASON_RING_FLOOR_CONF_PERIOD_INDETERMINATE,
        ),
        (
            _stage_conf_absent,
            "warn",
            audio_runtime_ring.REASON_RING_FLOOR_CONF_PERIOD_INDETERMINATE,
        ),
    ],
    ids=[
        "no_active_dac",
        "partial_record",
        "unregistered_dac",
        "conf_matches_floor",
        "conf_off_the_slot",
        "conf_torn",
        "conf_has_no_period",
        "conf_absent",
    ],
)
def test_ring_conf_floor_render_verdicts(
    monkeypatch, tmp_path, stage, status, reason
):
    stage(monkeypatch, tmp_path)

    result = audio_runtime_ring.check_ring_conf_floor_render()

    assert result.status == status
    assert result.reason == reason


def test_check_is_registered_in_the_ring_runtime_module():
    from jasper.cli.doctor._registry import registered_checks

    entry = next(
        e for e in registered_checks()
        if e.func is audio_runtime_ring.check_ring_conf_floor_render
    )
    assert entry.module == "audio_runtime_ring"


# ===========================================================================
# check_ring_geometry_coherence
#
# Ring-A geometry must agree across three axes when shm_ring is armed:
# fan-in's resolved JASPER_FANIN_RING_SLOTS through the systemd env chain, the
# conf.d jts_ring_capture, and the on-disk program.ring header. Against the
# header it compares every axis the ioplug attach compares (n_slots,
# period_frames, sample_format, channels); a mismatch on any of them is the
# 2026-07-05 crash-loop class (hw_params EINVAL + ioplug attach_fatal).
# ===========================================================================

def _write_conf(tmp_path, *, capture_n_slots=4):
    conf = tmp_path / "60-jts-ring.conf"
    conf.write_text(
        f"pcm.jts_ring_capture {{\n    period_frames 128\n    n_slots {capture_n_slots}\n}}\n"
        "pcm.jts_ring_playback {\n    period_frames 128\n    n_slots 2\n}\n",
        encoding="utf-8",
    )
    return conf


def _write_ring(
    path,
    *,
    n_slots=4,
    period_frames=128,
    magic=0x4A52_494E,
    rate=48000,
    channels=2,
    sample_format=1,  # SAMPLE_FORMAT_S16LE
):
    hdr = bytearray(128)
    struct.pack_into("<I", hdr, 0, magic)
    struct.pack_into("<I", hdr, 4, 1)  # version
    struct.pack_into("<I", hdr, 8, rate)
    struct.pack_into("<I", hdr, 12, channels)
    struct.pack_into("<I", hdr, 16, sample_format)
    struct.pack_into("<I", hdr, 20, period_frames)
    struct.pack_into("<I", hdr, 24, n_slots)
    path.write_bytes(bytes(hdr) + b"\x00" * 256)


def _stage_ring_geometry(
    monkeypatch,
    tmp_path,
    *,
    fanin_env_text="",
    jasper_env_text="",
    capture_n_slots=4,
):
    conf = _write_conf(tmp_path, capture_n_slots=capture_n_slots)
    fanin_env = tmp_path / "fanin.env"
    jasper_env = tmp_path / "jasper.env"
    fanin_env.write_text(fanin_env_text, encoding="utf-8")
    jasper_env.write_text(jasper_env_text, encoding="utf-8")
    program = tmp_path / "program.ring"
    monkeypatch.setattr(audio_runtime_ring.ring_assets, "RING_CONF_D", str(conf))
    monkeypatch.setattr(audio_runtime_ring, "_JTS_RING_CONF_D", str(conf))
    monkeypatch.setattr(audio_runtime_ring.ring_assets, "RING_A_PROGRAM_FILE", str(program))
    # The check's own read is the evidence-memoized `fanin_env()`, sourced from
    # `env_load.FANIN_ENV_PATH`; `ring_readiness.FANIN_ENV_PATH` still needs
    # patching too since `resolve_effective_fanin_ring_slots` reports it as
    # the resolution's `source` label.
    monkeypatch.setattr("jasper.platform.env_load.FANIN_ENV_PATH", str(fanin_env))
    monkeypatch.setattr(
        "jasper.route.ring_readiness.FANIN_ENV_PATH", str(fanin_env)
    )
    monkeypatch.setattr(
        "jasper.route.ring_readiness.BASE_ENV_PATH", str(jasper_env)
    )
    return fanin_env, program


@pytest.mark.parametrize(
    "stage_kwargs, ring_kwargs, status, reason",
    [
        (
            {"fanin_env_text": "JASPER_FANIN_RING_SLOTS=8\n"},
            None,
            "fail",
            audio_runtime_ring.REASON_RING_SLOTS_ENV_CONF_MISMATCH,
        ),
        ({}, {}, "ok", ""),
        # The wire axes are COMPARED, not merely reported: a ring file whose
        # slots and period match while its format or channel count does not
        # would otherwise pass every Python guard and surface as CamillaDSP
        # failing the ioplug attach. `rate` is absent from this table because
        # the conf.d declares none, so the comparator skips that axis.
        ({}, {"sample_format": 2}, "fail", audio_runtime_ring.REASON_RING_HEADER_CONF_MISMATCH),
        ({}, {"channels": 6}, "fail", audio_runtime_ring.REASON_RING_HEADER_CONF_MISMATCH),
        # Default migration class: stale JASPER_FANIN_RING_SLOTS=8 vs conf.d's 4.
        (
            {"fanin_env_text": "JASPER_FANIN_RING_SLOTS=8\n"},
            {"n_slots": 8},
            "fail",
            audio_runtime_ring.REASON_RING_SLOTS_ENV_CONF_MISMATCH,
        ),
        # The effective env chain is /etc/jasper/jasper.env then fanin.env, so a
        # stale base-env value still controls the next fan-in start.
        (
            {"jasper_env_text": "JASPER_FANIN_RING_SLOTS=8\n"},
            {"n_slots": 8},
            "fail",
            audio_runtime_ring.REASON_RING_SLOTS_ENV_CONF_MISMATCH,
        ),
        # Later EnvironmentFile wins — the reconciler's fix writes exactly this
        # fanin.env override to neutralize stale base-env residue.
        (
            {
                "fanin_env_text": "JASPER_FANIN_RING_SLOTS=4\n",
                "jasper_env_text": "JASPER_FANIN_RING_SLOTS=8\n",
            },
            {"n_slots": 4},
            "ok",
            "",
        ),
        # env + conf.d agree, but the on-disk ring is stale on one axis or the
        # other; the ioplug attach fails on either.
        ({}, {"n_slots": 8}, "fail", audio_runtime_ring.REASON_RING_HEADER_CONF_MISMATCH),
        ({}, {"period_frames": 256}, "fail", audio_runtime_ring.REASON_RING_HEADER_CONF_MISMATCH),
        ({}, {"period_frames": 128}, "ok", ""),
        # No valid on-disk ring yet (fan-in restarting) — the ordinary state on
        # every restart, and the next writer create is coherent.
        ({}, None, "ok", audio_runtime_ring.REASON_RING_HEADER_ABSENT),
        (
            {"fanin_env_text": "JASPER_FANIN_RING_SLOTS=99\n"},
            None,
            "fail",
            audio_runtime_ring.REASON_RING_SLOTS_ENV_INVALID,
        ),
    ],
    ids=[
        "assessed_without_a_persisted_coupling",
        "all_three_axes_agree",
        "on_disk_format_shears",
        "on_disk_channels_shear",
        "fanin_env_disagrees_with_conf",
        "base_env_disagrees_with_conf",
        "fanin_env_overrides_stale_base_env",
        "on_disk_slots_disagree",
        "on_disk_period_disagrees",
        "slots_and_period_both_agree",
        "ring_file_absent",
        "env_value_invalid",
    ],
)
def test_ring_geometry_coherence_verdicts(
    monkeypatch, tmp_path, stage_kwargs, ring_kwargs, status, reason
):
    _fanin, program = _stage_ring_geometry(monkeypatch, tmp_path, **stage_kwargs)
    if ring_kwargs is not None:
        _write_ring(program, **ring_kwargs)

    res = audio_runtime_ring.check_ring_geometry_coherence()

    assert res.status == status, res.detail
    assert res.reason == reason


# ===========================================================================
# check_ring_platform_assets
#
# The inert-phase contract: a MISSING asset is warn (loopback still carries
# audio), an INSTALLED-but-unusable ioplug is fail. The check never touches a
# live ring — the open probe is fully mocked.
# ===========================================================================

# A minimal but COMPLETE three-block conf.d: every PCM name resolves, and none
# declares `format`/`channels`, so the ioplug's own absent-key defaults
# (2ch/S16_LE) answer all three. Needed because the probe now reads its wire off
# THIS text (`_jts_ring_probe_wire` sources `ring_conf_format`/
# `ring_conf_channels`, not the resolver) — a stub declaring only
# `jts_ring_capture` left `jts_ring_playback` indeterminate.
_VALID_RING_CONF = (
    "pcm.jts_ring_capture {\n"
    "    type jts_ring\n"
    '    path "/dev/shm/jts-ring/program.ring"\n'
    "    period_frames 128\n"
    "    n_slots 2\n"
    "}\n"
    "\n"
    "pcm.jts_ring_playback {\n"
    "    type jts_ring\n"
    '    path "/dev/shm/jts-ring/content.ring"\n'
    "    period_frames 128\n"
    "    n_slots 2\n"
    "}\n"
    "\n"
    # The ACTIVE ring block. The probe walks every PCM in _JTS_RING_PCMS, so a
    # stub missing this one leaves it indeterminate exactly as a stub missing
    # jts_ring_playback used to.
    "pcm.jts_ring_active_playback {\n"
    "    type jts_ring\n"
    '    path "/dev/shm/jts-ring/active-content.ring"\n'
    "    period_frames 128\n"
    "    n_slots 2\n"
    "}\n"
)


def _stage_ring_conf(monkeypatch, tmp_path, text=_VALID_RING_CONF):
    """Point `_JTS_RING_CONF_D` at a tmp conf.d declaring every PCM block."""
    conf = tmp_path / "60-jts-ring.conf"
    conf.write_text(text, encoding="utf-8")
    monkeypatch.setattr(audio_runtime_ring, "_JTS_RING_CONF_D", str(conf))
    return conf


def _stage_assets(monkeypatch, tmp_path, *, so=True, conf=True, shm=True):
    """Point the module constants at tmp paths and create/omit each asset."""
    plugin_dir = tmp_path / "alsa-lib"
    plugin_dir.mkdir()
    so_path = plugin_dir / audio_runtime_ring.ring_assets.RING_IOPLUG_SO
    if so:
        so_path.write_bytes(b"\x7fELF fake so")
    conf_path = tmp_path / "60-jts-ring.conf"
    if conf:
        conf_path.write_text(_VALID_RING_CONF, encoding="utf-8")
    shm_dir = tmp_path / "jts-ring"
    if shm:
        shm_dir.mkdir()

    monkeypatch.setattr(
        audio_runtime_ring, "_JTS_RING_ALSA_PLUGIN_DIR", str(plugin_dir))
    monkeypatch.setattr(audio_runtime_ring, "_JTS_RING_CONF_D", str(conf_path))
    monkeypatch.setattr(
        audio_runtime_ring, "_JTS_RING_SHM_DIR", str(shm_dir))


# --- check_ring_platform_assets ---------------------------------------
#
# Presence is always load-bearing since ADR-0100: the ring is the only
# transport, so a missing asset is a hard failure rather than a "loopback still
# carries audio" warn. The open-probe rides along ONLY where it cannot disturb
# anything — fan-in inactive AND the ring file absent — because a present but
# unloadable ioplug (the -DPIC / arch-mismatch class) passes presence.


def _probe_must_not_run(monkeypatch):
    """Fail loudly if the check open-probes. It must never touch a live ring."""

    def _boom(pcm, tool):  # pragma: no cover - must never be called
        raise AssertionError("check_ring_platform_assets must not open-probe")

    monkeypatch.setattr(audio_runtime_ring, "_jts_ring_pcm_resolves", _boom)


def _fanin_unit_state(monkeypatch, state: str):
    """Answer the run's one ``systemctl show`` with fan-in in ``state``."""
    _seed_units(active=state)


def test_ok_when_all_assets_present(monkeypatch, tmp_path):
    _stage_assets(monkeypatch, tmp_path)
    _fanin_unit_state(monkeypatch, "active")
    _probe_must_not_run(monkeypatch)
    res = audio_runtime_ring.check_ring_platform_assets()
    assert res.status == "ok"


def test_a_live_fanin_is_never_open_probed(monkeypatch, tmp_path):
    _stage_assets(monkeypatch, tmp_path)
    _probe_that_creates_the_ring(monkeypatch, tmp_path)
    _fanin_unit_state(monkeypatch, "active")

    assert audio_runtime_ring._jts_ring_probeable_pcms() == []


def test_a_ring_file_already_on_disk_is_never_open_probed(monkeypatch, tmp_path):
    """An existing ring may still be attached; an absent one cannot be."""
    _stage_assets(monkeypatch, tmp_path)
    rings = _probe_that_creates_the_ring(monkeypatch, tmp_path)
    _fanin_unit_state(monkeypatch, "inactive")
    rings["jts_ring_capture"].write_bytes(b"live-armed-ring-magic")

    probeable = dict(audio_runtime_ring._jts_ring_probeable_pcms())

    assert "jts_ring_capture" not in probeable
    assert "jts_ring_playback" in probeable


def test_an_ioplug_alsa_cannot_open_is_a_hard_fail(monkeypatch, tmp_path):
    """The -DPIC / arch-mismatch class: present on disk, unloadable by ALSA."""
    probe_reason = "probe-reason-sentinel"
    _stage_assets(monkeypatch, tmp_path)
    _fanin_unit_state(monkeypatch, "inactive")
    monkeypatch.setattr(
        audio_runtime_ring,
        "_jts_ring_pcm_resolves",
        lambda pcm, tool: (False, probe_reason),
    )

    res = audio_runtime_ring.check_ring_platform_assets()

    assert res.status == "fail"
    assert res.reason == audio_runtime_ring.REASON_RING_IOPLUG_UNOPENABLE


@pytest.mark.parametrize(
    "staged",
    [
        {"so": False},
        {"conf": False},
        {"shm": False},
        {"so": False, "conf": False, "shm": False},
    ],
)
def test_any_missing_asset_is_a_hard_fail(monkeypatch, tmp_path, staged):
    """A missing asset FAILs whatever the persisted file says, and says redeploy."""
    _stage_assets(monkeypatch, tmp_path, **staged)
    _probe_must_not_run(monkeypatch)
    res = audio_runtime_ring.check_ring_platform_assets()
    assert res.status == "fail"
    assert res.reason == audio_runtime_ring.REASON_RING_ASSET_MISSING


# --- _jts_ring_pcm_resolves (the open-probe helper) -------------------


def test_probe_ok_on_zero_exit(monkeypatch, tmp_path):
    _stage_ring_conf(monkeypatch, tmp_path)
    monkeypatch.setattr(audio_runtime_ring.shutil, "which", lambda t: f"/usr/bin/{t}")
    monkeypatch.setattr(
        audio_runtime_ring, "run",
        lambda cmd, timeout=5.0: SimpleNamespace(returncode=0, stdout="", stderr=""),
    )
    ok, detail = audio_runtime_ring._jts_ring_pcm_resolves("jts_ring_capture", "arecord")
    assert ok is True and detail == "resolved"


def test_probe_reports_stderr_on_nonzero_exit(monkeypatch, tmp_path):
    _stage_ring_conf(monkeypatch, tmp_path)
    monkeypatch.setattr(audio_runtime_ring.shutil, "which", lambda t: f"/usr/bin/{t}")
    monkeypatch.setattr(
        audio_runtime_ring, "run",
        lambda cmd, timeout=5.0: SimpleNamespace(
            returncode=1, stdout="", stderr="ALSA lib: Unknown PCM jts_ring_playback"
        ),
    )
    ok, detail = audio_runtime_ring._jts_ring_pcm_resolves("jts_ring_playback", "aplay")
    assert ok is False
    assert "Unknown PCM" in detail


def test_probe_fails_closed_when_tool_missing(monkeypatch):
    monkeypatch.setattr(audio_runtime_ring.shutil, "which", lambda t: None)
    ok, detail = audio_runtime_ring._jts_ring_pcm_resolves("jts_ring_capture", "arecord")
    assert ok is False
    assert "not found" in detail


def test_probe_fails_closed_when_conf_wire_is_indeterminate(monkeypatch, tmp_path):
    # No conf.d staged at all: `_JTS_RING_CONF_D` still points at its
    # production default, which is unreadable in the test environment. The
    # probe must refuse with a crisp reason rather than pass `None` to ALSA.
    monkeypatch.setattr(audio_runtime_ring.shutil, "which", lambda t: f"/usr/bin/{t}")
    monkeypatch.setattr(audio_runtime_ring, "_JTS_RING_CONF_D", str(tmp_path / "missing.conf"))

    def _must_not_be_called(cmd, timeout=5.0):  # pragma: no cover - must never run
        raise AssertionError("probe ran with an indeterminate wire")

    monkeypatch.setattr(
        audio_runtime_ring, "run", _must_not_be_called)
    ok, detail = audio_runtime_ring._jts_ring_pcm_resolves("jts_ring_capture", "arecord")
    assert ok is False
    assert "indeterminate" in detail


def test_probe_reports_hang_on_timeout(monkeypatch, tmp_path):
    _stage_ring_conf(monkeypatch, tmp_path)
    monkeypatch.setattr(audio_runtime_ring.shutil, "which", lambda t: f"/usr/bin/{t}")

    def _timeout(cmd, timeout=5.0):
        raise subprocess.TimeoutExpired(cmd, timeout)

    monkeypatch.setattr(
        audio_runtime_ring, "run", _timeout)
    ok, detail = audio_runtime_ring._jts_ring_pcm_resolves("jts_ring_playback", "aplay")
    assert ok is False
    assert "hung" in detail


def test_probe_uses_devnull_for_capture_and_devzero_for_playback(monkeypatch, tmp_path):
    _stage_ring_conf(monkeypatch, tmp_path)
    monkeypatch.setattr(audio_runtime_ring.shutil, "which", lambda t: f"/usr/bin/{t}")
    seen = {}

    def _capture_cmd(cmd, timeout=5.0):
        seen["cmd"] = cmd
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(
        audio_runtime_ring, "run", _capture_cmd)

    audio_runtime_ring._jts_ring_pcm_resolves("jts_ring_capture", "arecord")
    assert seen["cmd"][0] == "arecord"
    assert seen["cmd"][-1] == "/dev/null"

    audio_runtime_ring._jts_ring_pcm_resolves("jts_ring_playback", "aplay")
    assert seen["cmd"][0] == "aplay"
    assert seen["cmd"][-1] == "/dev/zero"


# --- residue cleanup (Finding 1: probe must not create a ring file) ---


def _probe_that_creates_the_ring(monkeypatch, tmp_path):
    """Repoint the SHM dir at tmp and make the mocked probe CREATE the ring
    file the ioplug's create-or-attach open would (O_CREAT|O_EXCL). Returns
    the ring Paths keyed by PCM name — one per block in _JTS_RING_PCMS."""
    shm_dir = tmp_path / "jts-ring"
    shm_dir.mkdir(exist_ok=True)  # _stage_assets may have created it already
    monkeypatch.setattr(
        audio_runtime_ring, "_JTS_RING_SHM_DIR", str(shm_dir))
    # Re-stage the conf.d even when _stage_assets already did (same content,
    # so this is a no-op then): the probe now reads its wire off the conf.d
    # text, and the standalone callers below never call _stage_assets at all.
    _stage_ring_conf(monkeypatch, tmp_path)
    monkeypatch.setattr(audio_runtime_ring.shutil, "which", lambda t: f"/usr/bin/{t}")

    def _run_creates(cmd, timeout=5.0):
        # cmd == [tool, "-D", pcm, ...]; emulate the ioplug's O_CREAT|O_EXCL
        # open: create the ring only when absent, never truncate a file that
        # is already there (a live ring the real ioplug would attach to).
        pcm = cmd[2]
        ring = audio_runtime_ring._jts_ring_path_for(pcm)
        if ring is not None and not os.path.exists(ring):
            open(ring, "wb").close()
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(
        audio_runtime_ring, "run", _run_creates)
    # Derived from the module's own PCM table so a new ring cannot leave this
    # helper silently covering a subset of what the probe actually opens.
    return {
        pcm: shm_dir / basename for pcm, _tool, basename in audio_runtime_ring._JTS_RING_PCMS
    }


def test_probe_unlinks_a_ring_it_created(monkeypatch, tmp_path):
    rings = _probe_that_creates_the_ring(monkeypatch, tmp_path)
    ok, detail = audio_runtime_ring._jts_ring_pcm_resolves("jts_ring_capture", "arecord")
    assert ok is True and detail == "resolved"
    # The probe created program.ring; residue cleanup must have removed it.
    assert not rings["jts_ring_capture"].exists(), (
        "probe left a ring file behind — violates P1 inertness"
    )


def test_full_check_leaves_no_ring_files(monkeypatch, tmp_path):
    # End-to-end: all assets present, the (mocked) open probe creates EVERY ring
    # file it opens, and after the check NONE of them exists on disk. Walking
    # the probe's own results rather than naming two files is what keeps this an
    # inertness proof for the whole set — including the ACTIVE ring, whose
    # accidental creation would poison the first real arm exactly as Ring A's
    # would.
    #
    # THREE is written out, not derived from the table under test. Comparing the
    # probe's coverage against `len(_JTS_RING_PCMS)` made the assertion
    # self-referential: deleting a ring from that table shrinks both sides
    # together and the test stays green while a shipped PCM goes unprobed. The
    # literal is the claim — a fourth ring must come here and say so.
    _stage_assets(monkeypatch, tmp_path)
    rings = _probe_that_creates_the_ring(monkeypatch, tmp_path)
    res = audio_runtime_ring.check_ring_platform_assets()
    assert res.status == "ok", res.detail
    assert len(rings) == 3, (
        f"the ring conf.d ships three PCMs; the probe covered {sorted(rings)}"
    )
    for pcm, ring in rings.items():
        assert not ring.exists(), f"{pcm} left {ring} behind — violates inertness"


def test_probe_preserves_a_preexisting_live_ring(monkeypatch, tmp_path):
    # A live armed ring pre-exists. The probe (which here would EBUSY on real
    # hardware, but we mock a benign run) must NOT unlink it — only files the
    # probe itself created are removed.
    rings = _probe_that_creates_the_ring(monkeypatch, tmp_path)
    live = rings["jts_ring_capture"]
    live.write_bytes(b"live-armed-ring-magic")
    audio_runtime_ring._jts_ring_pcm_resolves("jts_ring_capture", "arecord")
    assert live.exists(), "residue cleanup removed a pre-existing (live) ring"
    assert live.read_bytes() == b"live-armed-ring-magic"


def test_probe_unlinks_even_when_open_fails(monkeypatch, tmp_path):
    # An ioplug can create the ring FILE and then fail the open (nonzero exit).
    # The residue cleanup runs in a finally, so a failing probe still leaves
    # no ring file behind.
    shm_dir = tmp_path / "jts-ring"
    shm_dir.mkdir()
    monkeypatch.setattr(
        audio_runtime_ring, "_JTS_RING_SHM_DIR", str(shm_dir))
    _stage_ring_conf(monkeypatch, tmp_path)
    monkeypatch.setattr(audio_runtime_ring.shutil, "which", lambda t: f"/usr/bin/{t}")
    ring = shm_dir / "program.ring"

    def _run_creates_then_fails(cmd, timeout=5.0):
        ring.write_bytes(b"half-baked")
        return SimpleNamespace(returncode=1, stdout="", stderr="some open error")

    monkeypatch.setattr(
        audio_runtime_ring, "run", _run_creates_then_fails)
    ok, _ = audio_runtime_ring._jts_ring_pcm_resolves("jts_ring_capture", "arecord")
    assert ok is False
    assert not ring.exists(), "residue left behind after a failed probe"


# --- The verdict is unconditional -------------------------------------------


def test_a_missing_asset_fails(monkeypatch, tmp_path):
    """The verdict does NOT turn on a transport declaration, and that is the fix.
    See ADR-0100.
    """
    _stage_assets(monkeypatch, tmp_path, so=False)

    res = audio_runtime_ring.check_ring_platform_assets()
    assert res.status == "fail"
    assert res.reason == audio_runtime_ring.REASON_RING_ASSET_MISSING


# --- The open-probe asks for what the CONF.D DECLARES, never the resolver ----


def test_probe_sources_the_conf_declared_wire_not_the_resolver(monkeypatch, tmp_path):
    """The ioplug advertises EXACTLY the conf-declared format/channels as its
    hardware constraint, so the probe must read `ring_conf_format` /
    `ring_conf_channels` off THIS box's conf.d — never `resolve_ring_wire`."""
    conf = tmp_path / "60-jts-ring.conf"
    conf.write_text(
        "pcm.jts_ring_capture {\n"
        "    type jts_ring\n"
        '    path "/dev/shm/jts-ring/program.ring"\n'
        "    period_frames 128\n"
        "    n_slots 2\n"
        "    format S32_LE\n"
        "}\n"
        "\n"
        "pcm.jts_ring_playback {\n"
        "    type jts_ring\n"
        '    path "/dev/shm/jts-ring/content.ring"\n'
        "    period_frames 128\n"
        "    n_slots 2\n"
        "    format S32_LE\n"
        "    channels 6\n"
        "}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(audio_runtime_ring, "_JTS_RING_CONF_D", str(conf))
    monkeypatch.setattr(audio_runtime_ring.shutil, "which", lambda t: f"/usr/bin/{t}")

    import jasper.route.ring_wire as ring_wire

    def _must_not_be_called(*a, **k):  # pragma: no cover - must never run
        raise AssertionError(
            "the probe must never consult resolve_ring_wire — its answer is "
            "independently gated from what the conf.d actually declares"
        )

    monkeypatch.setattr(ring_wire, "resolve_ring_wire", _must_not_be_called)

    seen = {}

    def _capture_cmd(cmd, timeout=5.0):
        seen[cmd[2]] = cmd
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(
        audio_runtime_ring, "run", _capture_cmd)

    audio_runtime_ring._jts_ring_pcm_resolves("jts_ring_capture", "arecord")
    audio_runtime_ring._jts_ring_pcm_resolves("jts_ring_playback", "aplay")

    ring_a = seen["jts_ring_capture"]
    ring_b = seen["jts_ring_playback"]
    assert ring_a[ring_a.index("-f") + 1] == "S32_LE"
    assert ring_b[ring_b.index("-f") + 1] == "S32_LE"
    # Ring A declares no `channels` -> the ioplug default (2); Ring B's
    # explicit `channels 6` line must be honored.
    assert ring_a[ring_a.index("-c") + 1] == "2"
    assert ring_b[ring_b.index("-c") + 1] == "6"


def test_probe_asks_for_the_shipped_wire_today(monkeypatch, tmp_path):
    """On the REAL shipped (never-rendered) conf.d, the probe asks for 2
    channels / S32_LE."""
    from jasper.route.ring_wire import resolve_ring_wire

    shipped = (
        Path(__file__).resolve().parents[1]
        / "deploy" / "alsa" / "conf.d" / "60-jts-ring.conf"
    )
    conf = tmp_path / "60-jts-ring.conf"
    conf.write_bytes(shipped.read_bytes())
    monkeypatch.setattr(audio_runtime_ring, "_JTS_RING_CONF_D", str(conf))

    wire = resolve_ring_wire()
    for pcm in ("jts_ring_capture", "jts_ring_playback"):
        channels, sample_format = audio_runtime_ring._jts_ring_probe_wire(pcm)
        assert channels == 2
        assert sample_format == "S32_LE"
    assert (wire.sample_format, wire.ring_a_channels, wire.ring_b_channels) == (
        "S32_LE",
        2,
        2,
    )


# --- the ring writer-lock exclusivity guard (audio-graph consolidation #2285,
# --- P9-C). The C ioplug records the residual this closes verbatim: an flock's
# --- identity is the PATHNAME, not the inode, so unlinking `<ring>.writer.lock`
# --- while a writer holds it voids exclusivity SILENTLY and two live writers
# --- proceed with no log line between them. The guard reads the KERNEL's view
# --- (who holds an fd on the lock) because the shared header structurally
# --- cannot answer: `writer_pid` is a single slot a second attach overwrites.
#
# --- These build a synthetic /proc so the shapes are deterministic and the
# --- tests run on any host (macOS has no /proc at all). The same shapes were
# --- observed end-to-end against real processes on a real Linux box; the PR
# --- body carries that transcript.

_SHM = "/dev/shm/jts-ring"
_LOCK = f"{_SHM}/active-content.ring.writer.lock"


def _fake_proc(tmp_path, holders, *, unreadable_pids=()):
    """Build a /proc-shaped tree."""
    root = tmp_path / "proc"
    root.mkdir(parents=True)
    (root / "self").mkdir()  # a non-numeric entry, must be skipped
    for pid, targets in holders.items():
        fd_dir = root / str(pid) / "fd"
        fd_dir.mkdir(parents=True)
        for i, target in enumerate(targets):
            os.symlink(target, fd_dir / str(i))
    for pid in unreadable_pids:
        fd_dir = root / str(pid) / "fd"
        fd_dir.mkdir(parents=True)
        fd_dir.chmod(0o000)
    return root


def _run_guard(monkeypatch, root):
    monkeypatch.setattr(
        audio_runtime_ring, "_PROC_ROOT", str(root))
    monkeypatch.setattr(
        audio_runtime_ring, "_WRITER_LOCK_CONFIRM_DELAY_SEC", 0.0)
    return audio_runtime_ring.check_ring_writer_lock_exclusivity()


def test_writer_lock_guard_ok_with_one_writer(monkeypatch, tmp_path):
    """NEGATIVE CONTROL: the normal armed box — one C writer holding one ring's
    writer lock, plus the Rust reader's mapping of the ring FILE itself — is
    `ok`."""
    root = _fake_proc(
        tmp_path,
        {
            41: [_LOCK, "/dev/null", f"{_SHM}/active-content.ring"],
            42: [f"{_SHM}/active-content.ring", "/dev/snd/pcmC0D0p"],
        },
    )

    result = _run_guard(monkeypatch, root)

    assert result.status == "ok"
    assert result.reason == ""


def test_writer_lock_guard_ok_when_nothing_holds_a_lock(monkeypatch, tmp_path):
    """An unarmed box holds no writer lock at all — `ok`, not a false alarm."""
    root = _fake_proc(tmp_path, {41: ["/dev/null"], 42: [f"{_SHM}/program.ring"]})

    result = _run_guard(monkeypatch, root)

    assert result.status == "ok"


def test_writer_lock_guard_fails_on_two_live_writers(monkeypatch, tmp_path):
    """POSITIVE CONTROL: the recorded residual. One incumbent holding the
    UNLINKED inode plus a fresh writer on a re-created file at the same
    pathname — two live writers, no log line between them — is `fail`."""
    root = _fake_proc(
        tmp_path,
        {
            41: [f"{_LOCK} (deleted)"],
            42: [_LOCK],
        },
    )

    result = _run_guard(monkeypatch, root)

    assert result.status == "fail"
    assert result.reason == audio_runtime_ring.REASON_WRITER_LOCK_TWO_WRITERS


def test_writer_lock_guard_fails_on_two_writers_without_an_unlink(
    monkeypatch, tmp_path
):
    """Two live holders of the SAME inode is equally a broken SPSC contract,
    so the guard keys on holder COUNT, not on the deleted marker alone."""
    root = _fake_proc(tmp_path, {41: [_LOCK], 42: [_LOCK]})

    result = _run_guard(monkeypatch, root)

    assert result.status == "fail"
    assert result.reason == audio_runtime_ring.REASON_WRITER_LOCK_TWO_WRITERS


def test_writer_lock_guard_ignores_a_contender_that_gave_up(monkeypatch, tmp_path):
    """`acquire_writer_lock` OPENS the lock file and only THEN spins on flock
    for up to JTS_RING_OPEN_LOCK_WAIT_TIMEOUT_MS, so a healthy box legitimately
    shows two fd holders for up to that long."""
    first = _fake_proc(tmp_path, {41: [_LOCK], 42: [_LOCK]})
    second = _fake_proc(tmp_path / "after", {41: [_LOCK]})
    seen = []

    real = audio_runtime_ring._ring_writer_lock_holders

    def sampling(**kwargs):
        seen.append(len(seen))
        root = first if len(seen) == 1 else second
        return real(proc_root=str(root), shm_dir=_SHM)

    monkeypatch.setattr(
        audio_runtime_ring, "_ring_writer_lock_holders", sampling)
    monkeypatch.setattr(
        audio_runtime_ring, "_PROC_ROOT", str(first))
    monkeypatch.setattr(
        audio_runtime_ring, "_WRITER_LOCK_CONFIRM_DELAY_SEC", 0.0)

    result = audio_runtime_ring.check_ring_writer_lock_exclusivity()

    assert len(seen) == 2, "a suspected two-writer read must be CONFIRMED"
    assert result.status == "ok"


def test_writer_lock_confirm_delay_outlasts_the_ring_open_budget():
    """The confirm sample must land AFTER a legitimate contender has given up."""
    budget_sec = ring_abi()["open_lock_wait_timeout_ms"] / 1000.0

    assert audio_runtime_ring._WRITER_LOCK_CONFIRM_DELAY_SEC > budget_sec


def test_writer_lock_guard_warns_on_a_lone_orphaned_holder(monkeypatch, tmp_path):
    """One writer whose lock file was unlinked out from under it: exclusivity
    is ALREADY void (the next opener creates a fresh inode and is not
    excluded), so warn before the second writer arrives."""
    root = _fake_proc(tmp_path, {41: [f"{_LOCK} (deleted)"]})

    result = _run_guard(monkeypatch, root)

    assert result.status == "warn"
    assert result.reason == audio_runtime_ring.REASON_WRITER_LOCK_ORPHANED


def test_writer_lock_guard_skips_when_proc_is_partially_unreadable(
    monkeypatch, tmp_path
):
    """A non-root sweep cannot read other users' /proc/<pid>/fd. That is a
    BLIND SPOT, so the guard says so rather than reporting a clean bill."""
    if os.geteuid() == 0:
        pytest.skip("root can read every /proc/<pid>/fd")
    root = _fake_proc(tmp_path, {41: ["/dev/null"]}, unreadable_pids=(77,))
    try:
        result = _run_guard(monkeypatch, root)
    finally:
        (root / "77" / "fd").chmod(0o755)

    assert result.status == "skipped"
    assert result.reason == audio_runtime_ring.REASON_WRITER_LOCK_PROC_UNREADABLE


def test_writer_lock_guard_ignores_locks_outside_the_ring_dir(monkeypatch, tmp_path):
    """Scoped to the ring tmpfs, and to the WRITER lock: some other subsystem's
    `.writer.lock`, and the ring's own `.open.lock` (a transaction lock BOTH
    C and Rust take), are none of this guard's business."""
    root = _fake_proc(
        tmp_path,
        {
            41: ["/var/lib/other/thing.writer.lock"],
            42: ["/var/lib/other/thing.writer.lock"],
            43: [f"{_SHM}/active-content.ring.open.lock"],
            44: [f"{_SHM}/active-content.ring.open.lock"],
        },
    )

    result = _run_guard(monkeypatch, root)

    assert result.status == "ok"


def test_writer_lock_guard_counts_one_pid_once(monkeypatch, tmp_path):
    """A single writer with several fds on one lock is still ONE writer."""
    root = _fake_proc(tmp_path, {41: [_LOCK, _LOCK, f"{_LOCK} (deleted)"]})

    result = _run_guard(monkeypatch, root)

    # Not a fail (one pid), but the unlinked fd still earns the warn.
    assert result.status == "warn"


# ===========================================================================
# check_ring_reader_stall — Ring A's fan-in STATUS witness (issue #1524).
#
# The header-only, four-ring sweep is pinned in test_ring_stall_alarm.py.
# This section pins Ring A's fallback: fan-in's `output.ring.stall_active`
# stands in for a header this check cannot judge (absent, unreadable or idle),
# and its cumulative stuck_reader_drops/drop_no_reader ride along as Ring A
# detail, read through the evidence memo (`evidence.fanin_status()`) — no
# second socket read of a daemon another check already asked this run.
# ===========================================================================

_RING_A_DRAINING = {
    "path": "/dev/shm/jts-ring/program.ring",
    "slots": 8, "occupancy": 2, "published": 123456,
    "full_waits": 0, "stuck_reader_drops": 0, "drop_no_reader": 0,
    "stall_active": False, "last_stall_ms": 0,
}
#: A ring that RECOVERED: the episode is over, its cumulative drop counters
#: stand until fan-in restarts.
_RING_A_RECOVERED = dict(_RING_A_DRAINING, stuck_reader_drops=375, last_stall_ms=4200)
_RING_A_STATUS_STALLED = {
    "path": "/dev/shm/jts-ring/program.ring",
    "slots": 8, "occupancy": 8, "published": 500,
    "full_waits": 32, "stuck_reader_drops": 375, "drop_no_reader": 0,
    "stall_active": True, "last_stall_ms": 4200,
}


def _fanin_payload_with_ring(ring: dict | None) -> bytes:
    """A shm_ring-transport fan-in STATUS payload with (or without) a ring block."""
    payload = json.loads(_fanin_status_payload().decode())
    if ring is not None:
        payload["output"]["ring"] = ring
    return json.dumps(payload).encode()


def _absent_other_rings(monkeypatch, tmp_path):
    """Point Ring B / ACTIVE at absent paths so only Ring A (its header, or its
    fan-in witness, set separately per test) can produce a verdict."""
    import jasper.route.ring_assets as ring_assets

    for attr in ("RING_B_CONTENT_FILE", "RING_ACTIVE_CONTENT_FILE"):
        monkeypatch.setattr(ring_assets, attr, str(tmp_path / f"absent-{attr}"))


def test_ring_reader_stall_warns_on_ring_a_header_stall(monkeypatch, tmp_path):
    """The shared header judge decides when it CAN judge Ring A; fan-in's own
    `stall_active` flag is not consulted."""
    import time

    import jasper.route.ring_assets as ring_assets

    _absent_other_rings(monkeypatch, tmp_path)
    real_now = time.monotonic_ns()
    stalled_path = _ring(
        tmp_path,
        writer_pid=1,
        reader_pid=2,
        writer_hb=real_now - 5_000_000,
        reader_hb=max(real_now - 3_000_000_000, 1),
    )
    monkeypatch.setattr(ring_assets, "RING_A_PROGRAM_FILE", stalled_path)
    _patch_status_reader(monkeypatch, _fanin_payload_with_ring(_RING_A_DRAINING))

    r = audio_runtime_ring.check_ring_reader_stall()

    assert r.status == "warn"
    assert r.reason == audio_runtime_ring.REASON_RING_READER_STALLED


@pytest.mark.parametrize(
    "header",
    [
        pytest.param(None, id="absent"),
        pytest.param({}, id="idle"),
        pytest.param({"magic": 0}, id="unreadable"),
    ],
)
@pytest.mark.parametrize(
    ("ring_status", "expected_status", "expected_reason"),
    [
        pytest.param(
            _RING_A_STATUS_STALLED,
            "warn",
            audio_runtime_ring.REASON_RING_READER_STALLED,
            id="stall_active_is_the_only_witness_left",
        ),
        pytest.param(
            _RING_A_RECOVERED,
            "ok",
            audio_runtime_ring.REASON_RING_READER_STALL_DROPS,
            id="recovered_drops_ride_along_as_detail",
        ),
        pytest.param(
            None,
            "skipped",
            audio_runtime_ring.REASON_RING_READER_NO_LIVE_RING,
            id="no_status_either_keeps_the_header_only_verdict",
        ),
    ],
)
def test_ring_reader_stall_without_a_ring_a_header(
    monkeypatch, tmp_path, header, ring_status, expected_status, expected_reason,
):
    """No live Ring A header to judge: fan-in STATUS decides status and reason."""
    import jasper.route.ring_assets as ring_assets

    _absent_other_rings(monkeypatch, tmp_path)
    ring_a = str(tmp_path / "absent-ring-a")
    if header is not None:
        ring_a = _ring(tmp_path, **header)
    monkeypatch.setattr(ring_assets, "RING_A_PROGRAM_FILE", ring_a)
    if ring_status is None:
        def refused(path, *, timeout):
            raise OSError("connection refused")

        monkeypatch.setattr(_evidence, "read_status_socket", refused)
    else:
        _patch_status_reader(monkeypatch, _fanin_payload_with_ring(ring_status))

    r = audio_runtime_ring.check_ring_reader_stall()

    assert r.status == expected_status
    assert r.reason == expected_reason


# ===========================================================================
# check_content_transport_coherence (#2285 P2, design §10.3)
#
# The state under test: the loaded CamillaDSP graph and outputd's content
# bridge disagree about the ring, in either direction. Nothing carries the
# program across the post-DSP hop, so the speaker is silent while every daemon
# is healthy. Each conjunct is pinned separately: a two-term conjunction passes
# a single-conjunct test while still being wrong.
# ===========================================================================

RING_BRIDGE = "shm_ring"
DIRECT_BRIDGE = "direct"
#: The two keys the hardware reconciler writes together on an armed active box.
ARMED_ENDPOINT = (
    "JASPER_OUTPUTD_RING_ACTIVE_ENDPOINT=1\n"
    f"JASPER_OUTPUTD_SHM_RING_PATH={DEFAULT_OUTPUTD_ACTIVE_RING_PATH}\n"
)


def _write_pair(tmp_path, name: str, playback_device: str | None):
    """Write a real statefile + the CamillaDSP config it points at."""
    config = tmp_path / f"{name}-config.yml"
    playback = (
        f"  playback:\n    type: Alsa\n    device: {playback_device}\n"
        if playback_device
        else "  playback:\n    type: File\n    filename: /dev/null\n"
    )
    config.write_text(
        "devices:\n"
        "  samplerate: 48000\n"
        "  chunksize: 1024\n"
        "  capture:\n    type: Alsa\n    device: jts_ring_capture\n"
        + playback,
        encoding="utf-8",
    )
    statefile = tmp_path / f"{name}-statefile.yml"
    statefile.write_text(f"config_path: {config}\n", encoding="utf-8")
    return statefile


def _arrange(
    monkeypatch,
    tmp_path,
    *,
    bridge: str,
    playback_device: str | None,
    crossover_playback_device: str | None = None,
    primary_config_missing: bool = False,
    marker_armed: bool = False,
    env_lines: str = "",
) -> None:
    """Put the box in one (content-bridge, loaded-graph-playback) combination."""
    evidence.reset()
    outputd_env = tmp_path / "outputd.env"
    outputd_env.write_text(
        f"JASPER_OUTPUTD_CONTENT_BRIDGE={bridge}\n" + env_lines, encoding="utf-8"
    )
    # The env-file seam the doctor's layered reader honours for the FIRST layer;
    # the module constant is what the ring-path derivation still reads.
    monkeypatch.setenv("JASPER_OUTPUTD_ENV_FILE", str(outputd_env))
    monkeypatch.setattr(
        "jasper.platform.env_load.OUTPUTD_ENV_PATH", str(outputd_env)
    )
    # The SECOND env layer, exactly where a bonded member's marker really lives
    # — never in the first file. Writing it here is what proves the doctor reads
    # the merge and not just `outputd.env`.
    grouping_env = tmp_path / "grouping-outputd.env"
    grouping_env.write_text(
        "JASPER_OUTPUTD_DAC_CONTENT_LANE=1\n" if marker_armed else "",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "jasper.platform.env_load.OUTPUTD_GROUPING_ENV_FILE", str(grouping_env)
    )
    _point_entry_lock_at(monkeypatch, tmp_path)
    primary = _write_pair(tmp_path, "primary", playback_device)
    if primary_config_missing:
        # The statefile parses but names a config that is gone — evidence
        # carries an error string and the primary contributes nothing.
        primary.write_text(
            f"config_path: {tmp_path / 'deleted-config.yml'}\n", encoding="utf-8"
        )
    crossover = _write_pair(tmp_path, "crossover", crossover_playback_device)
    config = "deleted" if primary_config_missing else "primary"
    evidence.seed(
        "camilla_config", (str(primary), str(tmp_path / f"{config}-config.yml"))
    )
    monkeypatch.setattr("jasper.platform.paths.DEFAULT_CAMILLA2_STATEFILE", crossover)


@pytest.mark.parametrize(
    ("env_lines", "status", "reason"),
    [
        ("", "ok", audio_runtime_ring.REASON_SPLIT_PARKED),
        # A crossed file: marker cleared, path still the active ring.
        (
            "JASPER_OUTPUTD_SHM_RING_PATH=/dev/shm/jts-ring/active-content.ring\n",
            "fail",
            audio_runtime_ring.REASON_RING_PATH_LAGS_MARKER,
        ),
    ],
)
def test_a_parked_box_is_not_a_split_but_its_ring_path_is_still_judged(
    monkeypatch, tmp_path, env_lines, status, reason
) -> None:
    """A reset box (#6113): the parked graph feeds no ring by decision, and
    camilla#2's install-seeded statefile still names an old ring graph. The
    ring-path half does not depend on the graph, so it still runs."""
    _arrange(
        monkeypatch,
        tmp_path,
        bridge="shm_ring",
        playback_device=None,
        crossover_playback_device=RING_ACTIVE_PLAYBACK_DEVICE,
        env_lines=env_lines,
    )
    (tmp_path / "primary-config.yml").write_text(
        emit_active_speaker_parked_config(output_count=3), encoding="utf-8"
    )

    result = audio_runtime_ring.check_content_transport_coherence()
    assert result.status == status, result
    assert result.reason == reason


@pytest.mark.parametrize(
    "playback_device", [RING_ACTIVE_PLAYBACK_DEVICE, RING_PLAYBACK_DEVICE]
)
def test_a_stranded_ring_fails_loudly(monkeypatch, tmp_path, playback_device) -> None:
    """EITHER post-DSP ring, written while outputd reads its ALSA lane, is SILENT."""
    _arrange(
        monkeypatch, tmp_path, bridge=DIRECT_BRIDGE, playback_device=playback_device
    )

    result = audio_runtime_ring.check_content_transport_coherence()

    assert result.status == "fail", result
    assert result.reason == audio_runtime_ring.REASON_SPLIT_RING_UNCONSUMED


def test_a_bridge_waiting_on_a_ring_nobody_writes_fails_too(
    monkeypatch, tmp_path
) -> None:
    """The other direction of the same disagreement, and just as silent."""
    _arrange(
        monkeypatch,
        tmp_path,
        bridge=RING_BRIDGE,
        playback_device="outputd_content_playback",
    )

    result = audio_runtime_ring.check_content_transport_coherence()

    assert result.status == "fail", result
    assert result.reason == audio_runtime_ring.REASON_SPLIT_RING_UNFED


def test_a_marker_armed_member_on_the_stereo_ring_is_not_a_split(
    monkeypatch, tmp_path
) -> None:
    """THE FALSE FAIL the cutover would otherwise create."""
    _arrange(
        monkeypatch,
        tmp_path,
        bridge="",
        playback_device=RING_PLAYBACK_DEVICE,
        marker_armed=True,
    )

    result = audio_runtime_ring.check_content_transport_coherence()
    assert result.status == "skipped", result
    assert result.reason == audio_runtime_ring.REASON_SPLIT_BONDED_RETURN_RING

    # CONTROL: the identical pair with the marker cleared is still the split it
    # has always been, so what is carved out is the marker and not the shape.
    _arrange(
        monkeypatch,
        tmp_path,
        bridge=DIRECT_BRIDGE,
        playback_device=RING_PLAYBACK_DEVICE,
    )
    assert audio_runtime_ring.check_content_transport_coherence().status == "fail"


def test_the_marker_stand_down_needs_a_cleared_bridge(monkeypatch, tmp_path) -> None:
    """The stand-down is for a SERVED member, not a merely armed one.
    See ADR-0220.
    """
    for playback in ("outputd_content_playback", RING_PLAYBACK_DEVICE):
        _arrange(
            monkeypatch,
            tmp_path,
            bridge=RING_BRIDGE,
            playback_device=playback,
            marker_armed=True,
        )
        result = audio_runtime_ring.check_content_transport_coherence()
        assert result.status == "skipped", (playback, result)
        assert result.reason == audio_runtime_ring.REASON_SPLIT_MARKER_CONTRADICTED


# --- Per-conjunct pins. A two-term conjunction passes a single-conjunct test
# --- while still being wrong, so each term gets its own negative case.


def test_conjunct_one_the_bridge_term_alone_does_not_fire(monkeypatch, tmp_path) -> None:
    """A direct bridge with a NON-ring graph is a coherent pair, not a split."""
    _arrange(
        monkeypatch,
        tmp_path,
        bridge=DIRECT_BRIDGE,
        playback_device="outputd_content_playback",
    )

    assert audio_runtime_ring.check_content_transport_coherence().status == "ok"


def test_conjunct_two_the_graph_term_alone_does_not_fire(monkeypatch, tmp_path) -> None:
    """graph@ring with the ring bridge is a correctly ARMED box."""
    _arrange(
        monkeypatch, tmp_path, bridge=RING_BRIDGE,
        playback_device=RING_ACTIVE_PLAYBACK_DEVICE, env_lines=ARMED_ENDPOINT,
    )

    assert audio_runtime_ring.check_content_transport_coherence().status == "ok"


@pytest.mark.parametrize("missing", [None, ""])
def test_an_unreadable_graph_does_not_manufacture_a_fault(
    monkeypatch, tmp_path, missing
) -> None:
    """No loaded playback device is no evidence — never a FAIL on the ring side."""
    _arrange(monkeypatch, tmp_path, bridge=DIRECT_BRIDGE, playback_device=missing)

    assert audio_runtime_ring.check_content_transport_coherence().status == "ok"


# --- The union of BOTH statefiles (#2285 panel finding C1). These two shapes
# --- were measured going quiet from every doctor surface: the folded-away
# --- `check_outputd_service` transport note saw them (it read both statefiles),
# --- and this check did not (it read only the primary). The de-duplication was
# --- only correct once the survivor read what the deleted branch read.


def test_a_program_bake_in_the_primary_does_not_hide_the_ring_in_camilla2(
    monkeypatch, tmp_path
) -> None:
    """An active leader keeps a bake in the primary and its endpoint in camilla#2."""
    _arrange(
        monkeypatch,
        tmp_path,
        bridge=DIRECT_BRIDGE,
        playback_device=None,
        crossover_playback_device=RING_ACTIVE_PLAYBACK_DEVICE,
    )

    result = audio_runtime_ring.check_content_transport_coherence()

    assert result.status == "fail", result
    assert result.reason == audio_runtime_ring.REASON_SPLIT_RING_UNCONSUMED


def test_a_primary_statefile_pointing_at_a_deleted_config_does_not_hide_the_split(
    monkeypatch, tmp_path
) -> None:
    """The primary parses but its config is gone — evidence errors, not absence."""
    _arrange(
        monkeypatch,
        tmp_path,
        bridge=DIRECT_BRIDGE,
        playback_device=RING_ACTIVE_PLAYBACK_DEVICE,
        crossover_playback_device=RING_ACTIVE_PLAYBACK_DEVICE,
        primary_config_missing=True,
    )

    assert audio_runtime_ring.check_content_transport_coherence().status == "fail"


def test_camilla2_evidence_still_respects_the_bridge_term(
    monkeypatch, tmp_path
) -> None:
    """The union widens the GRAPH term only — the conjunction still holds."""
    _arrange(
        monkeypatch,
        tmp_path,
        bridge=RING_BRIDGE,
        playback_device=None,
        crossover_playback_device=RING_ACTIVE_PLAYBACK_DEVICE,
        env_lines=ARMED_ENDPOINT,
    )

    assert audio_runtime_ring.check_content_transport_coherence().status == "ok"


# ---------------------------------------------------------------------------
# The ENDPOINT rung of the same merged check.
#
# The sibling above owns every state where the graph and the bridge disagree
# about the ring. These pin the other side of that partition: with outputd ON
# the ring bridge, the ring PATH lagging its endpoint MARKER.
# ---------------------------------------------------------------------------


def _arrange_projection(monkeypatch, tmp_path, *, marker: str, carried: str, **kw):
    """The endpoint rung: a box whose graph and bridge already agree ON the ring."""
    _arrange(
        monkeypatch,
        tmp_path,
        bridge=RING_BRIDGE,
        playback_device=RING_PLAYBACK_DEVICE,
        env_lines=(
            f"JASPER_OUTPUTD_RING_ACTIVE_ENDPOINT={marker}\n"
            f"JASPER_OUTPUTD_SHM_RING_PATH={carried}\n"
        ),
        **kw,
    )


@pytest.mark.parametrize(
    "marker,carried,derived",
    [
        # Marker armed, path still Ring B.
        ("1", "/dev/shm/jts-ring/content.ring", "/dev/shm/jts-ring/active-content.ring"),
        # Marker cleared, path still the active ring.
        ("", "/dev/shm/jts-ring/active-content.ring", "/dev/shm/jts-ring/content.ring"),
    ],
)
def test_a_ring_path_lagging_its_marker_fails_with_the_runnable_remedy(
    monkeypatch, tmp_path, marker, carried, derived
) -> None:
    """A crossed pair must produce a doctor line, and it must be actionable."""
    _arrange_projection(monkeypatch, tmp_path, marker=marker, carried=carried)

    result = audio_runtime_ring.check_content_transport_coherence()

    assert result.status == "fail", result
    assert result.reason == audio_runtime_ring.REASON_RING_PATH_LAGS_MARKER


def test_a_coherent_off_ring_pair_says_the_path_rung_did_not_run(
    monkeypatch, tmp_path
) -> None:
    """A box coherently OFF the ring is `ok`, and says which rung it skipped.
    See ADR-0233.
    """
    _arrange(
        monkeypatch,
        tmp_path,
        bridge=DIRECT_BRIDGE,
        playback_device="outputd_content_playback",
        env_lines=(
            "JASPER_OUTPUTD_RING_ACTIVE_ENDPOINT=1\n"
            "JASPER_OUTPUTD_SHM_RING_PATH=/dev/shm/jts-ring/content.ring\n"
        ),
    )

    result = audio_runtime_ring.check_content_transport_coherence()

    assert result.status == "ok", result
    assert result.reason == audio_runtime_ring.REASON_RING_PATH_NOT_CENTRAL_RING


def _graph(capture: str, playback: str) -> str:
    return (
        "devices:\n  samplerate: 48000\n"
        f"  capture:\n{capture}  playback:\n{playback}filters:\n"
    )


_RING_A = "    type: Alsa\n    channels: 2\n    device: jts_ring_capture\n"
_ALOOP_TAP = "    type: Alsa\n    channels: 2\n    device: plug:jasper_capture\n"
_FANIN_PIPE = "    type: RawFile\n    channels: 2\n    filename: /run/jasper-fanin/camilla.pipe\n"
_GROUPING_RING = f"    type: Alsa\n    channels: 2\n    device: {GROUPING_RING_PCM}\n"
_RING_B = f"    type: Alsa\n    channels: 2\n    device: {RING_PLAYBACK_DEVICE}\n"
_ACTIVE_RING = f"    type: Alsa\n    channels: 2\n    device: {RING_ACTIVE_PLAYBACK_DEVICE}\n"
_ALOOP_LANE = f"    type: Alsa\n    channels: 2\n    device: {ACTIVE_OUTPUTD_PLAYBACK_DEVICE}\n"
_SNAPFIFO = f"    type: File\n    channels: 2\n    filename: {SNAPFIFO}\n"
_LOCAL_PIPE = "    type: File\n    channels: 2\n    filename: /run/jasper-outputd/content.pipe\n"
_PARKED = emit_active_speaker_parked_config(output_count=3)
_DISAGREE = audio_runtime_ring.REASON_SPLIT_ENDS_DISAGREE
_UNFED = audio_runtime_ring.REASON_SPLIT_RING_UNFED
_RETURN_RING = audio_runtime_ring.REASON_SPLIT_BONDED_RETURN_RING


@pytest.mark.parametrize(
    "config_text, arranged, bonded, expected",
    [
        pytest.param(_graph(_RING_A, _RING_B), {}, False, ("ok", ""), id="converged"),
        # THE CAPTURE AXIS, on every shape of box.
        pytest.param(_graph(_ALOOP_TAP, _RING_B), {}, False, ("fail", _DISAGREE), id="capture-off-the-ring"),
        pytest.param(_graph(_FANIN_PIPE, _RING_B), {}, False, ("fail", _DISAGREE), id="capture-is-a-pipe"),
        pytest.param(_graph(_GROUPING_RING, _RING_B), {}, False, ("fail", _DISAGREE), id="solo-box-captures-the-bond"),
        pytest.param(_graph(_GROUPING_RING, _ACTIVE_RING), {"env_lines": ARMED_ENDPOINT}, True, ("ok", ""), id="active-follower"),
        pytest.param(_PARKED.replace("jts_ring_capture", "plug:jasper_capture"), {}, False, ("warn", _DISAGREE), id="parked-capture-off-the-ring"),
        pytest.param(_graph(_RING_A, _SNAPFIFO), {"bridge": "", "marker_armed": True}, True, ("skipped", _RETURN_RING), id="bonded-leader"),
        pytest.param(_graph(_ALOOP_TAP, _SNAPFIFO), {"bridge": "", "marker_armed": True}, True, ("fail", _DISAGREE), id="bonded-leader-capture-off-the-ring"),
        # THE PLAYBACK AXIS.
        pytest.param(_graph(_RING_A, _LOCAL_PIPE), {}, False, ("fail", _UNFED), id="stale-local-pipe"),
        pytest.param(_graph(_RING_A, _RING_B), {"env_lines": ARMED_ENDPOINT}, False, ("fail", _DISAGREE), id="stereo-ring-under-an-armed-marker"),
        pytest.param(_graph(_RING_A, _ALOOP_LANE), {"bridge": DIRECT_BRIDGE}, False, ("fail", _DISAGREE), id="retired-lane-off-the-ring"),
        # THE WIRE.
        pytest.param(_graph(_RING_A, _RING_B), {"env_lines": "JASPER_OUTPUTD_CONTENT_FORMAT=S16_LE\n"}, False, ("fail", _DISAGREE), id="format-shear"),
        # Two `devices:` keys: the subset parser refuses to guess which is live.
        pytest.param(_graph(_RING_A, _RING_B) * 2, {}, False, ("skipped", audio_runtime_ring.REASON_SPLIT_GRAPH_UNREADABLE), id="devices-block-unparsed"),
    ],
)
def test_one_row_judges_every_end_of_the_transport(
    monkeypatch, tmp_path, config_text, arranged, bonded, expected
) -> None:
    _arrange(
        monkeypatch, tmp_path, **{"bridge": RING_BRIDGE, "playback_device": None, **arranged}
    )
    (tmp_path / "primary-config.yml").write_text(config_text, encoding="utf-8")
    evidence.seed("grouping_config", SimpleNamespace(enabled=bonded))

    result = audio_runtime_ring.check_content_transport_coherence()

    assert (result.status, result.reason) == expected, result.detail


@pytest.mark.parametrize(
    "env_lines, playback_device",
    [("", RING_ACTIVE_PLAYBACK_DEVICE), (ARMED_ENDPOINT, ACTIVE_OUTPUTD_PLAYBACK_DEVICE)],
    ids=["marker-clear", "marker-armed-retired-lane"],
)
def test_a_roleful_box_is_sent_up_the_ladder_and_never_at_the_stereo_ring(
    monkeypatch, tmp_path, env_lines, playback_device
) -> None:
    """The stereo ring carries a full-range program, so no active driver may
    ever be pointed at it."""
    monkeypatch.setattr(audio_runtime_ring, "requires_roleful_graph", lambda: True)
    _arrange(
        monkeypatch, tmp_path, bridge=RING_BRIDGE, playback_device=playback_device,
        env_lines=env_lines,
    )

    result = audio_runtime_ring.check_content_transport_coherence()

    assert result.status == "fail"
    assert ACTIVE_ENDPOINT_REMEDY in result.detail
    assert RING_PLAYBACK_DEVICE not in result.detail


_CROSSED_ARRANGEMENTS = [
    lambda m, t: _arrange(
        m, t, bridge=DIRECT_BRIDGE, playback_device=RING_ACTIVE_PLAYBACK_DEVICE,
    ),
    lambda m, t: _arrange(
        m, t, bridge=RING_BRIDGE, playback_device="outputd_content_playback",
    ),
]
_CROSSED_IDS = ["ring_unconsumed", "ring_unfed"]


def _hold_entry_lock(tmp_path: Path):
    """Hold the reconcile entry lock the way a pass holds it: a real exclusive
    flock on a real file, for the length of the test.
    """
    fh = (tmp_path / "entry.lock").open("w", encoding="utf-8")
    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    return fh


@pytest.mark.parametrize("arrange", _CROSSED_ARRANGEMENTS, ids=_CROSSED_IDS)
def test_a_crossed_pair_under_a_held_entry_lock_is_not_called_silence(
    monkeypatch, tmp_path, arrange
) -> None:
    """A healer cannot tell an arm ladder mid-flight from a wedge; the ladder's
    own entry lock can. While a pass holds it every crossed rung is one reason a
    consumer can wait on, and claims no silence."""
    arrange(monkeypatch, tmp_path)
    fh = _hold_entry_lock(tmp_path)
    try:
        result = audio_runtime_ring.check_content_transport_coherence()
    finally:
        fh.close()

    assert result.status == "warn", result
    assert result.reason == audio_runtime_ring.REASON_RECONCILE_IN_FLIGHT


@pytest.mark.parametrize("arrange", _CROSSED_ARRANGEMENTS, ids=_CROSSED_IDS)
@pytest.mark.parametrize("lock_exists", [True, False], ids=["free", "absent"])
def test_a_crossed_pair_with_nobody_reconciling_is_the_silence_fail(
    monkeypatch, tmp_path, arrange, lock_exists
) -> None:
    """Both ways of answering "no pass is in flight" — the lock file present and
    unheld, and never created since boot — are the wedge, not a window."""
    arrange(monkeypatch, tmp_path)
    if lock_exists:
        (tmp_path / "entry.lock").write_text("", encoding="utf-8")

    result = audio_runtime_ring.check_content_transport_coherence()

    assert result.status == "fail", result


def _write_no_lane_active_topology(path: Path) -> None:
    """Save a roleful layout on a DAC that declares no active outputd lane.

    Uses the synthetic passive-only profile: every DAC in the shipped registry
    now declares an active lane, so this remedy is pinned against the stand-in
    for the next lane-less board. Callers must register it first with
    ``register_passive_only_dac(monkeypatch)``.
    """

    save_output_topology(
        OutputTopology.from_mapping({
            "artifact_schema_version": 1,
            "kind": OUTPUT_TOPOLOGY_KIND,
            "topology_id": "default",
            "name": "Mono active 2-way",
            "status": "verified",
            "hardware": {
                "device_id": PASSIVE_ONLY_DAC_ID,
                "device_label": PASSIVE_ONLY_DAC_LABEL,
                "physical_output_count": 2,
            },
            "speaker_groups": [
                {
                    "id": "main",
                    "label": "Main active speaker",
                    "kind": "mono",
                    "mode": "active_2_way",
                    "channels": [
                        {
                            "role": "woofer",
                            "physical_output_index": 0,
                            "identity_verified": True,
                        },
                        {
                            "role": "tweeter",
                            "physical_output_index": 1,
                            "identity_verified": True,
                            "startup_muted": True,
                            "protection_required": True,
                        },
                    ],
                }
            ],
            "routing": {"mono_group_id": "main"},
        }),
        path,
    )


def test_route_disconnect_remedy_does_not_recommend_an_impossible_reconcile(
    monkeypatch,
    tmp_path,
):
    """When the saved layout needs a lane the DAC does not have, running the
    reconciler cannot help — it is already resolving passive correctly. The
    remedy must say what actually clears it instead of sending the operator
    into a loop.

    Asserted on the remedy STRING because that string is this helper's whole
    output; the check itself is pinned on status + reason above.
    """
    register_passive_only_dac(monkeypatch)
    topo_path = tmp_path / "output_topology.json"
    monkeypatch.setenv("JASPER_OUTPUT_TOPOLOGY_PATH", str(topo_path))
    _write_no_lane_active_topology(topo_path)

    remedy = audio_runtime_ring._transport_remedy()

    assert PASSIVE_ONLY_DAC_LABEL in remedy
    assert "/sound/speaker/" in remedy
    assert "audio-hardware-reconcile" not in remedy
    # Passive is not a free remedy: it sends full-range into every assigned
    # output, which on an actively-wired cabinet reaches a bare tweeter. An
    # operator following doctor's advice must be told that.
    assert "full-range audio to every output" in remedy
    assert "its own crossover" in remedy
    assert "attach an active-capable DAC" in remedy


@pytest.mark.parametrize(
    ("layout", "attached", "saved_dac_missing"),
    [
        pytest.param(
            _active_topology("mono", "active_2_way"), "apple_usb_c_dongle", True,
            id="another-dac",
        ),
        pytest.param(
            _active_topology("mono", "active_2_way"), "hifiberry_dac8x_studio", False,
            id="same-dac-family",
        ),
        # No driver split to hold back: a reconcile clears this one.
        pytest.param(
            passive_stereo_output_topology(), "apple_usb_c_dongle", False,
            id="normal-speaker-on-another-dac",
        ),
    ],
)
def test_the_row_asks_for_the_saved_dac_when_a_reconcile_cannot_help(
    monkeypatch, tmp_path, layout, attached, saved_dac_missing
):
    """The reconciler clears the active lane on another DAC. See ADR-0508."""
    topology_path = tmp_path / "output_topology.json"
    monkeypatch.setenv("JASPER_OUTPUT_TOPOLOGY_PATH", str(topology_path))
    save_output_topology(layout, topology_path)
    record_active_dac(attached)
    _arrange(
        monkeypatch, tmp_path, bridge=RING_BRIDGE,
        playback_device=RING_ACTIVE_PLAYBACK_DEVICE,
    )

    result = audio_runtime_ring.check_content_transport_coherence()

    assert result.status == "fail"
    assert (SAVED_DAC_NOT_ATTACHED_REMEDY in result.detail) is saved_dac_missing


# --- `requires_roleful_graph` fail-soft DIRECTION ----------------------------


@pytest.mark.parametrize(
    "exc",
    [
        # The real-world case first. It subclasses ValueError, so the bare
        # ValueError below is the same except-arm — named separately because a
        # reader should not have to know the hierarchy to see it is covered.
        OutputTopologyError("topology has an unsupported shape"),
        OSError("topology unreadable"),
        ValueError("topology malformed"),
    ],
)
def test_an_unreadable_topology_fails_soft_to_not_roleful(monkeypatch, tmp_path, exc):
    """The documented direction, pinned — an unreadable topology asserts NOTHING."""

    def _raise(*_a, **_kw):
        raise exc

    monkeypatch.setattr(output_topology, "load_output_topology_strict", _raise)

    assert audio_runtime_ring.requires_roleful_graph() is False


def test_a_roleful_topology_is_reported_roleful(monkeypatch, tmp_path):
    """The other direction, so the fail-soft pin cannot be satisfied by a stub."""
    from tests.active_speaker_fixtures import _active_topology

    topology = _active_topology("mono", "active_2_way")
    monkeypatch.setattr(
        output_topology, "load_output_topology_strict", lambda *a, **kw: topology
    )

    assert audio_runtime_ring.requires_roleful_graph() is True
