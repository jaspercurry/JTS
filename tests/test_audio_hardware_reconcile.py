# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import contextlib
import dataclasses
import errno
import io
import json
import logging
import os
import re
import shlex
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

import pytest

from jasper.audio_hardware import reconcile as reconcile_module
from jasper.audio_hardware import reconcile_env_files, reconcile_units
from jasper.output import dac
from jasper.platform.env_file import read_env_file
from jasper.audio_hardware.output_probe import observe as _REAL_OBSERVE
from jasper.output.usb_port_role import (
    reconcile_boot_config as _real_boot_config,
)
from jasper.route import observe as route_observe
from jasper.fanin import ring_conf
from jasper.fanin.coupling import RING_SLOT_FRAMES, RingWire
from jasper.route.ring_assets import ring_conf_wire_report
from tests._lock_holder import spawn_lock_holder
from tests._log_events import parse_event, stderr_event, stderr_events
from tests.active_speaker_fixtures import _full_range_stereo, driver_domain_graph
from tests.output_topology_fixtures import saved_group, saved_hardware, saved_layout
from tests.systemd_unit_helpers import values_for
from tests.reconcile_fixtures import (
    fake_systemctl as _fake_systemctl,
    systemctl_log as _systemctl_log,
)
from jasper.output.topology_store import (
    save_output_topology,
    load_output_topology_strict,
    read_topology_fingerprint_stamp,
    statefile_unproved_stamp_path,
    topology_fingerprint_stamp,
)
from jasper.output.topology import OutputTopology


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "deploy" / "bin" / "jasper-audio-hardware-reconcile"
SHIPPED_RING_CONF = ROOT / "deploy" / "alsa" / "conf.d" / "60-jts-ring.conf"


def _script(tmp_path: Path, name: str, body: str) -> Path:
    """An executable stand-in at ``tmp_path/name`` whose whole job is ``body``."""
    script = tmp_path / name
    script.write_text(f"#!/usr/bin/env bash\n{body}", encoding="utf-8")
    script.chmod(0o755)
    return script


def _fake_aplay(tmp_path: Path, listing: str) -> Path:
    (tmp_path / "aplay-L.txt").write_text(listing, encoding="utf-8")
    return _script(tmp_path, "aplay", 'cat "$JASPER_FAKE_APLAY_LISTING"\n')


SELECTED_CONFIG_PATH = "/var/lib/camilladsp/configs/sound_current.yml"


def _converged(**kwargs: Any) -> SimpleNamespace:
    """Default success seam for tests not about graph convergence itself."""
    return SimpleNamespace(
        ok=True,
        error=None,
        statefile_written=True,
        topology=None,
        decision=SimpleNamespace(
            ok=True,
            status="select_flat",
            reason="ok",
            selected_config_path=SELECTED_CONFIG_PATH,
        ),
    )


def _reconcile_env(
    tmp_path: Path,
    listing: str,
    *,
    initial_env: str | None = None,
    initial_outputd_env: str | None = None,
    initial_fanin_env: str | None = None,
    initial_asound: str | None = None,
    initial_boot_config: str | None = None,
    board_model: str = "Raspberry Pi 5 Model B Rev 1.0",
    active_usb_role: str = "peripheral",
    extra_env: dict[str, str] | None = None,
) -> dict[str, str]:
    """Stage the fixtures one hermetic pass reads, and the env naming them."""
    fake_systemctl, systemctl_log = _fake_systemctl(tmp_path)
    fake_aplay = _fake_aplay(tmp_path, listing)
    source_template = tmp_path / "asoundrc.jasper.source"
    source_template.write_text(
        "__OUTPUTD_DAC_PCM_BLOCK__\n"
        "__OUTPUTD_DAC_CTL_BLOCK__\n"
        "defaults.pcm.rate_converter \"samplerate_medium\"\n",
        encoding="utf-8",
    )
    for text, name in (
        (initial_env, "jasper.env"),
        (initial_outputd_env, "outputd.env"),
        (initial_fanin_env, "fanin.env"),
        (initial_asound, "asound.conf"),
    ):
        if text is not None:
            (tmp_path / name).write_text(text, encoding="utf-8")
    model = tmp_path / "model"
    boot_config = tmp_path / "config.txt"
    udc = tmp_path / f"udc-{active_usb_role}"
    model.write_text(board_model, encoding="utf-8")
    boot_config.write_text(
        initial_boot_config or "[all]\ndtoverlay=dwc2,dr_mode=peripheral\n",
        encoding="utf-8",
    )
    udc.mkdir(parents=True, exist_ok=True)
    if active_usb_role == "peripheral":
        (udc / "3f980000.usb").mkdir(exist_ok=True)

    env = os.environ.copy()
    env.update(
        {
            "JASPER_ENV_FILE": str(tmp_path / "jasper.env"),
            "JASPER_OUTPUTD_ENV_FILE": str(tmp_path / "outputd.env"),
            "JASPER_FANIN_ENV_FILE": str(tmp_path / "fanin.env"),
            "JASPER_ASOUND_SOURCE_TEMPLATE": str(source_template),
            "JASPER_ASOUND_CONF": str(tmp_path / "asound.conf"),
            "JASPER_SYSTEMCTL": str(fake_systemctl),
            "JASPER_SYSTEMCTL_LOG": str(systemctl_log),
            "JASPER_APLAY": str(fake_aplay),
            "JASPER_FAKE_APLAY_LISTING": str(tmp_path / "aplay-L.txt"),
            "JASPER_OUTPUT_HARDWARE_STATE_PATH": str(
                tmp_path / "output_hardware.json"
            ),
            "JASPER_I2S_HAT_INTENT_FILE": str(tmp_path / "i2s_hat.env"),
            "JASPER_I2S_HAT_REBOOT_REQUIRED_PATH": str(tmp_path / "i2s-reboot"),
            "JASPER_INSTALL_PROFILE_FILE": str(tmp_path / "install_profile"),
            # Read only by the shim, which _run_shim exercises.
            "JASPER_OUTPUT_HARDWARE_PYTHON": sys.executable,
            "JASPER_PI_MODEL_FILE": str(model),
            "JTS_BOOT_CONFIG_FILE": str(boot_config),
            "JASPER_UDC_CLASS_DIR": str(udc),
            # Hermetic active-graph gate inputs: tmp paths that are ABSENT
            # unless a test stages them via _active_graph_env(). Without this
            # the gate reads the real /var/lib/jasper paths on a dev box.
            "JASPER_CAMILLA_STATEFILE": str(tmp_path / "outputd-statefile.yml"),
            "JASPER_OUTPUT_TOPOLOGY_PATH": str(tmp_path / "output_topology.json"),
            "JASPER_CAMILLA2_STATEFILE": str(tmp_path / "crossover-statefile.yml"),
            "JASPER_CAMILLA_CONF_DIR": str(tmp_path / "camilladsp"),
            # Hermetic: source the repo's shared lib, never a stale installed
            # copy under /usr/local/lib.
            "JASPER_ASOUND_RENDER_LIB": str(
                ROOT / "deploy" / "lib" / "jasper-asound-render.sh"
            ),
        }
    )
    if extra_env:
        env.update(extra_env)
    return env


@dataclass
class _Pass:
    """One in-process pass: what a caller of the unit's ExecStart observes."""

    returncode: int
    stdout: str
    stderr: str
    converge_calls: list[dict[str, Any]] = field(default_factory=list)


@contextlib.contextmanager
def _captured_events():
    """The `event=` stream the unit's StandardError carries to the journal."""
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(message)s"))
    handler.setLevel(logging.DEBUG)
    root = logging.getLogger()
    previous = root.level
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    try:
        yield stream
    finally:
        root.removeHandler(handler)
        root.setLevel(previous)


def _run_reconcile(
    tmp_path: Path,
    listing: str,
    *args: str,
    converge=_converged,
    patches: dict[str, Any] | None = None,
    **fixtures: Any,
) -> _Pass:
    """Run one pass in this process, the way the migrated siblings do."""
    env = _reconcile_env(tmp_path, listing, **fixtures)
    calls: list[dict[str, Any]] = []

    def recorded_converge(**kwargs: Any):
        calls.append(kwargs)
        return converge(**kwargs)

    out = io.StringIO()
    with contextlib.ExitStack() as stack:
        stack.enter_context(mock.patch.dict(os.environ, env, clear=True))
        stack.enter_context(
            mock.patch(
                "jasper.active_speaker.runtime_convergence.converge_boot_statefile",
                recorded_converge,
            )
        )
        # The listing in process: the probe's 2 s spawn bound is
        # tests/test_output_probe.py's subject, and a loaded box trips it.
        stack.enter_context(
            mock.patch(
                "jasper.audio_hardware.output_probe.probe_aplay_listing",
                lambda _aplay: listing,
            )
        )
        for target, replacement in (patches or {}).items():
            stack.enter_context(mock.patch(target, replacement))
        err = stack.enter_context(_captured_events())
        stack.enter_context(contextlib.redirect_stdout(out))
        code = reconcile_module.main(list(args))
    return _Pass(code, out.getvalue(), err.getvalue(), calls)


def _raises(exc: BaseException):
    """A probe replacement that fails the way a dead spawn did."""

    def _fail(*_args: Any, **_kwargs: Any):
        raise exc

    return _fail


def _run_shim(
    tmp_path: Path, listing: str, *args: str, script: Path = SCRIPT, **fixtures: Any
) -> subprocess.CompletedProcess[str]:
    """Run the shell shim itself — for the verbs it owns (``--changed``, the
    interpreter pin, signal mapping), which by contract never start Python."""
    return subprocess.run(
        ["bash", str(script), *args],
        check=False,
        cwd=ROOT,
        env=_reconcile_env(tmp_path, listing, **fixtures),
        text=True,
        capture_output=True,
        timeout=180,
    )


@pytest.mark.parametrize(
    "initial, interpreter_body, expected_rc, expected_live",
    (
        (True, "exit 0\n", 0, None),
        (True, "exit 7\n", 7, "old"),
        (True,
         'printf "new\\n" > "$JASPER_OUTPUTD_RECONCILE_PARK_STATE.next"\n'
         'mv "$JASPER_OUTPUTD_RECONCILE_PARK_STATE.next" "$JASPER_OUTPUTD_RECONCILE_PARK_STATE"\n', 0, "new"),
        (False, 'printf "new\\n" > "$JASPER_OUTPUTD_RECONCILE_PARK_STATE"\n', 0, "new"),
    ),
    ids=("success", "failure", "replaced-during-pass", "new-during-pass"),
)
def test_mutating_reconcile_retries_only_the_same_preexisting_outputd_park(
    tmp_path, initial, interpreter_body, expected_rc, expected_live
):
    park = tmp_path / "outputd.park"
    if initial:
        park.write_text("old\n")
    interpreter = _script(tmp_path, "reconcile-python", interpreter_body)

    result = _run_shim(
        tmp_path, "", "--reason", "test",
        extra_env={
            "JASPER_OUTPUT_HARDWARE_PYTHON": str(interpreter),
            "JASPER_OUTPUTD_RECONCILE_PARK_STATE": str(park),
        },
    )

    assert result.returncode == expected_rc, result.stderr
    if expected_live is None:
        assert not park.exists()
        assert Path(f"{park}.last").exists()
    else:
        assert park.read_text().strip() == expected_live
    retry = ["reset-failed jasper-outputd.service", "--no-block start jasper-outputd.service"]
    assert _systemctl_log(tmp_path).splitlines() == (retry if expected_live is None else [])


@pytest.mark.parametrize("args", (("--changed",), ("--print-env",)))
def test_read_only_reconcile_modes_never_release_an_outputd_park(tmp_path, args):
    park = tmp_path / "outputd.park"
    park.write_text("old\n")
    result = _run_shim(
        tmp_path,
        "",
        *args,
        extra_env={"JASPER_OUTPUTD_RECONCILE_PARK_STATE": str(park)},
    )

    assert result.returncode in (0, 1), result.stderr
    assert park.read_text().strip() == "old"
    assert "reset-failed jasper-outputd.service" not in _systemctl_log(tmp_path)


def _log_token(value: str) -> str:
    """Mirror `jasper_asound_log_token`'s `tr -c 'A-Za-z0-9_.:,-' '_'`."""
    return re.sub(r"[^A-Za-z0-9_.:,-]", "_", value)


def _assert_states(text: str, *needles: str) -> None:
    """Every needle present. Reports ALL that are missing, not just the first."""
    assert [n for n in needles if n not in text] == [], text


def _assert_omits(text: str, *needles: str) -> None:
    assert [n for n in needles if n in text] == [], text

def _outputd_env(tmp_path: Path) -> str:
    return (tmp_path / "outputd.env").read_text(encoding="utf-8")


def _asound_conf(tmp_path: Path) -> str:
    return (tmp_path / "asound.conf").read_text(encoding="utf-8")


def _fake_sys_output_card(
    tmp_path: Path, *, card_index: int, card_id: str, usb_path: str, serial: str
) -> tuple[Path, Path]:
    sys_class = tmp_path / "sys" / "class" / "sound"
    proc_asound = tmp_path / "proc" / "asound"
    sys_class.mkdir(parents=True, exist_ok=True)
    proc_asound.mkdir(parents=True, exist_ok=True)
    usb_device = (
        tmp_path / "sys" / "devices" / "platform" / "xhci-hcd.0" / "usb1" / usb_path
    )
    card_dir = usb_device / "sound" / f"card{card_index}"
    card_dir.mkdir(parents=True, exist_ok=True)
    for name, value in {
        "idVendor": "05ac",
        "idProduct": "110a",
        "serial": serial,
        "busnum": "1",
        "devpath": usb_path,
        "product": "Apple USB-C to 3.5mm Headphone Jack",
    }.items():
        (usb_device / name).write_text(value, encoding="utf-8")
    (sys_class / f"card{card_index}").symlink_to(card_dir)
    proc_card = proc_asound / f"card{card_index}"
    proc_card.mkdir(parents=True, exist_ok=True)
    (proc_card / "id").write_text(card_id, encoding="utf-8")
    (proc_card / "pcm0p").mkdir()
    (proc_card / "stream0").write_text(
        "Playback:\n  Endpoint: 0x01 (SYNC)\n", encoding="utf-8"
    )
    return sys_class, proc_asound


# (card index, /proc/asound id, USB serial) of two attached Apple dongles.
_DUAL_APPLE_CARDS = ((1, "A", "left"), (2, "A_1", "right"))


def _dual_apple_cards(tmp_path: Path, cards=_DUAL_APPLE_CARDS) -> dict[str, str]:
    sys_class = proc_asound = Path()
    for card_index, card_id, serial in cards:
        sys_class, proc_asound = _fake_sys_output_card(
            tmp_path,
            card_index=card_index,
            card_id=card_id,
            usb_path=f"1-{card_index}",
            serial=serial,
        )
    return {
        "JASPER_SYS_CLASS_SOUND": str(sys_class),
        "JASPER_PROC_ASOUND": str(proc_asound),
    }


def _preset_and_topology(channels: int, *, strict: bool = False):
    from jasper.active_speaker.profile import ActiveSpeakerPreset
    from tests.test_active_speaker_profile import _three_way_preset, _two_way_preset
    from tests.active_speaker_fixtures import _active_topology

    known = {
        2: ("mono", "active_2_way", _two_way_preset),
        4: ("stereo", "active_2_way", _two_way_preset),
        6: ("stereo", "active_3_way", _three_way_preset),
    }
    if strict and channels not in known:
        raise AssertionError(f"unsupported test channel count: {channels}")
    shape, layout, preset_for = known.get(
        channels, ("mono", "active_2_way", _two_way_preset)
    )
    return (
        _active_topology(shape, layout),
        ActiveSpeakerPreset.from_mapping(preset_for(shape)),
    )


def _active_graph_env(
    tmp_path: Path, *, channels: int
) -> dict[str, str]:
    """Stage a legal active-speaker graph at ``channels`` width for the gate."""
    from jasper.active_speaker.camilla_yaml.emit_baseline import emit_active_speaker_baseline_config
    from jasper.fanin.coupling import RING_ACTIVE_PLAYBACK_DEVICE

    topology, preset = _preset_and_topology(channels)
    active_config = tmp_path / "active_speaker_baseline.yml"
    active_text = emit_active_speaker_baseline_config(
        preset,
        playback_device=RING_ACTIVE_PLAYBACK_DEVICE,
    )
    if channels not in {2, 4, 6}:
        active_text = active_text.replace(
            "channels: { in: 2, out: 2 }",
            f"channels: {{ in: 2, out: {channels} }}",
        ).replace(
            f'channels: 2\n    device: "{RING_ACTIVE_PLAYBACK_DEVICE}"',
            f'channels: {channels}\n    device: "{RING_ACTIVE_PLAYBACK_DEVICE}"',
        )
    active_config.write_text(active_text, encoding="utf-8")
    topology_path = tmp_path / "output_topology.json"
    save_output_topology(topology, path=topology_path)
    statefile = tmp_path / "outputd-statefile.yml"
    statefile.write_text(f"config_path: {active_config}\n", encoding="utf-8")
    return {"JASPER_CAMILLA_STATEFILE": str(statefile), "JASPER_OUTPUT_TOPOLOGY_PATH": str(topology_path)}


def _active_leader_graph_env(
    tmp_path: Path, *, channels: int = 2, write_crossover_statefile: bool = True
) -> dict[str, str]:
    from jasper.active_speaker.camilla_yaml.emit_program_bake import (
        emit_active_speaker_program_bake_config,
    )
    from jasper.fanin.coupling import RING_ACTIVE_PLAYBACK_DEVICE
    from jasper.sound.profile import SimpleEq, SoundProfile

    topology, preset = _preset_and_topology(channels, strict=True)
    bake_config = tmp_path / "grouping_active_leader_bake.yml"
    bake_config.write_text(
        emit_active_speaker_program_bake_config(
            SoundProfile(enabled=True, simple_eq=SimpleEq(bass_db=3.0)),
        ),
        encoding="utf-8",
    )
    crossover_config = tmp_path / "grouping_active_leader_crossover.yml"
    crossover_config.write_text(
        driver_domain_graph(
            preset,
            playback_device=RING_ACTIVE_PLAYBACK_DEVICE,
            program_channel="mono",
        ),
        encoding="utf-8",
    )
    topology_path = tmp_path / "output_topology.json"
    save_output_topology(topology, path=topology_path)
    outputd_statefile = tmp_path / "outputd-statefile.yml"
    outputd_statefile.write_text(f"config_path: {bake_config}\n", encoding="utf-8")
    crossover_statefile = tmp_path / "crossover-statefile.yml"
    if write_crossover_statefile:
        crossover_statefile.write_text(
            f"config_path: {crossover_config}\n", encoding="utf-8"
        )
    return {
        "JASPER_CAMILLA_STATEFILE": str(outputd_statefile),
        "JASPER_CAMILLA2_STATEFILE": str(crossover_statefile),
        "JASPER_OUTPUT_TOPOLOGY_PATH": str(topology_path),
    }


def _save_two_way_layout_for(tmp_path: Path, device_id: str) -> None:
    raw = _preset_and_topology(2)[0].to_dict()
    raw["hardware"] = {
        "device_id": device_id,
        "physical_output_count": dac.physical_output_count_for(device_id),
    }
    save_output_topology(
        OutputTopology.from_mapping(raw), path=tmp_path / "output_topology.json"
    )


APPLE_LISTING = """
hw:CARD=A,DEV=0
    Apple USB-C to 3.5mm Headphone Jack, USB Audio
"""

DUAL_APPLE_LISTING = """
hw:CARD=A,DEV=0
    Apple USB-C to 3.5mm Headphone Jack, USB Audio
hw:CARD=A_1,DEV=0
    Apple USB-C to 3.5mm Headphone Jack, USB Audio
"""

DAC8X_AND_APPLE_LISTING = """
hw:CARD=A,DEV=0
    Apple USB-C to 3.5mm Headphone Jack, USB Audio
hw:CARD=sndrpihifiberry,DEV=0
    snd_rpi_hifiberry_dac8x, HiFiBerry DAC8x
"""

DAC8X_STUDIO_LISTING = """
hw:CARD=DAC8XStudio,DEV=0
    HiFiBerry DAC8x Studio, USB Audio
"""

INNOMAKER_LISTING = """
hw:CARD=sndrpimerusamp,DEV=0
    snd_rpi_merus_amp, Merus Audio Amp ma120x0p-amp-0
"""


# An asound.conf already rendered for the Apple dongle's card, so a
# reconcile of that same card leaves render_changed=0.
# --- one pass over one box: everything it leaves -----------------------------

def _lane(dac_format: str, **changed: str) -> dict[str, str]:
    """outputd's env on a recognized DAC driven as ordinary stereo, by key
    without the JASPER_OUTPUTD_ prefix."""
    return {
        "BACKEND": "alsa", "DAC_PCM": "outputd_dac", "DAC_FORMAT": dac_format,
        "ACTIVE_CHANNELS": "", "ACTIVE_LANE": "", "RING_ACTIVE_ENDPOINT": "",
        "SHM_RING_PATH": "/dev/shm/jts-ring/content.ring", "DAC_BUFFER_FRAMES": "256",
    } | changed


def _armed(width: int) -> dict[str, str]:
    """The keys an active lane of ``width`` moves. outputd refuses an endpoint
    marker whose ring path has not followed it, and ACTIVE_LANE fences off its
    stereo-only TTS mixer."""
    return {
        "ACTIVE_CHANNELS": str(width), "ACTIVE_LANE": "1", "RING_ACTIVE_ENDPOINT": "1",
        "SHM_RING_PATH": "/dev/shm/jts-ring/active-content.ring",
    }


def _without(env: dict[str, str], *keys: str) -> dict[str, str]:
    return {key: value for key, value in env.items() if key not in keys}


def _env_text(env: dict[str, str]) -> str:
    return reconcile_env_files.OUTPUTD_ENV_HEADER + "".join(
        f"JASPER_OUTPUTD_{key}={value}\n" for key, value in env.items()
    )


def _sink(card: str | None) -> str:
    """The rendered asound.conf. No plug and no route: outputd's format request
    lands on the raw card."""
    pcm, ctl = f"    type hw\n    card {card}\n    device 0\n", f"ctl.outputd_dac {{\n    type hw\n    card {card}\n}}\n"
    if card is None:
        pcm, ctl = "    type null\n", ""
    return f'pcm.outputd_dac {{\n{pcm}}}\n{ctl}defaults.pcm.rate_converter "samplerate_medium"\n'


PARKED_LANE = _without(_lane("") | {"BACKEND": "fake"}, "DAC_BUFFER_FRAMES")

# RESTARTED, because RemainAfterExit makes a `start` a no-op once the oneshot
# has run, and at boot it can run before the record it reads exists.
PIN_RESTART = [
    "enable --no-reload jasper-dac-init.service",
    "reset-failed jasper-dac-init.service",
    "--no-block restart jasper-dac-init.service",
]
PIN_START = [*PIN_RESTART[:2], "start jasper-dac-init.service"]
OUTPUTD_RESTART = [
    "reset-failed jasper-outputd.service",
    "--no-block restart jasper-outputd.service",
]
FANIN_RESTART = [
    "reset-failed jasper-fanin.service",
    "--no-block restart jasper-fanin.service",
]
# --no-block IS THE DEADLOCK GUARD: the coupling pass kicks this script back
# SYNCHRONOUSLY inside its arm.
KICK = ["--no-block start jasper-fanin-coupling-auto.service"]
DAC_CHANGED = [
    *PIN_RESTART,
    "stop jasper-voice.service",
    *OUTPUTD_RESTART,
    "--no-block restart jasper-aec-reconcile.service",
    *KICK,
]
OUTPUTD_CHANGED = [*PIN_RESTART, *OUTPUTD_RESTART, *KICK]
PARK = [
    *PIN_RESTART,
    "stop jasper-voice.service jasper-outputd.service",
    "reset-failed jasper-voice.service jasper-outputd.service",
]

PASSIVE = "camilla_statefile_missing"

# listing -> what one pass over it leaves on a box with nothing saved.
_ROLES: dict[str, dict[str, Any]] = {
    # The dongle's USB descriptor advertises S16_LE and S24_3LE; the packed
    # 24-bit edge is the widest it will install.
    APPLE_LISTING: {"dac": ("apple_usb_c_dongle", "A"), "lane": _lane("S24_3LE")},
    INNOMAKER_LISTING: {"dac": ("innomaker_hifi_amp_pro", "sndrpimerusamp"), "lane": _lane("S32_LE", DAC_BUFFER_FRAMES="512")},
    # An Apple card is PRESENT here and still does not drive.
    DAC8X_AND_APPLE_LISTING: {"dac": ("hifiberry_dac8x", "sndrpihifiberry"), "lane": _lane("S32_LE")},
    DAC8X_STUDIO_LISTING: {"dac": ("hifiberry_dac8x_studio", "DAC8XStudio"), "lane": _lane("S32_LE")},
    **dict.fromkeys(("", DUAL_APPLE_LISTING), {
        "dac": ("unknown", "A"), "lane": PARKED_LANE, "sink": _sink(None), "calls": PARK,
        "status": "missing", "mode": ("parked", None, None, None),
    }),
}


def _role(listing: str, **changed: Any) -> dict[str, Any]:
    role = _ROLES[listing]
    return {
        "sink": _sink(role["dac"][1]), "calls": DAC_CHANGED, "fanin": {}, "status": "ready",
        "blockers": "none", "mode": ("single_alsa", None, None, PASSIVE), "renders": 1, "degraded": False,
    } | role | changed


def _left(tmp_path: Path, result: _Pass) -> dict[str, Any]:
    dac = read_env_file(str(tmp_path / "jasper.env"))
    written = dict(*stderr_events(result.stderr, "audio_hardware_reconcile.state_written"))
    (mode,) = {
        tuple(event.get(key) for key in ("mode", "active_channels", "active_lane_cap", "active_graph"))
        for event in stderr_events(result.stderr, "audio_hardware_reconcile.runtime_env")
    }
    return {
        "dac": (dac["JASPER_AUDIO_DAC_ID"], dac["JASPER_AUDIO_DAC_CARD"]),
        "lane": {
            key.removeprefix("JASPER_OUTPUTD_"): value
            for key, value in read_env_file(str(tmp_path / "outputd.env")).items()
        },
        "sink": _asound_conf(tmp_path),
        "calls": _systemctl_log(tmp_path).splitlines(),
        "fanin": read_env_file(str(tmp_path / "fanin.env")),
        "status": written.get("status"),
        "blockers": written.get("blockers"),
        "mode": mode,
        "renders": len(stderr_events(result.stderr, "audio_hardware_reconcile.asound_rendered")),
        "degraded": (tmp_path / "reconcile.degraded").exists(),
    }


def _graph(channels: int, layout_on: str | None = None):
    """A live active graph of ``channels``; ``layout_on`` moves the saved layout to that DAC."""
    def stage(tmp_path: Path) -> dict[str, str]:
        env = _active_graph_env(tmp_path, channels=channels)
        if layout_on:
            _save_two_way_layout_for(tmp_path, layout_on)
        return env
    return stage


def _leader(channels: int, layout_on: str | None = None, **graph: Any):
    def stage(tmp_path: Path) -> dict[str, str]:
        env = _active_leader_graph_env(tmp_path, channels=channels, **graph)
        if layout_on:
            _save_two_way_layout_for(tmp_path, layout_on)
        return env
    return stage


def _profile(marker: str | None):
    """An ``install_profile`` marker; ``None`` is one this pass cannot read."""
    def stage(tmp_path: Path) -> dict[str, str]:
        profile = tmp_path / "install_profile"
        profile.write_text(marker if marker is not None else "full\n", encoding="utf-8")
        if marker is None:
            profile.chmod(0)
        return {}
    return stage


def _solo_layout(tmp_path: Path) -> dict[str, str]:
    (tmp_path / "output_topology.json").write_text(
        json.dumps(saved_layout(hardware=saved_hardware("apple_usb_c_dongle", card_id="A"))), encoding="utf-8")
    return {}


#: The lane-cap probe has TWO names: the dac module's, and the module-scope
#: from-import in jasper/route/observe.py that the pass reaches lazily.
#: Patch both, and import that module ABOVE any patch — a first import taken
#: while the dac copy is a raising stub binds the stub for the whole session.
_LANE_CAP_TARGETS = (
    "jasper.output.dac.active_outputd_lane_channels_for",
    f"{route_observe.__name__}.active_outputd_lane_channels_for",
)
_LANE_LESS = dataclasses.replace(
    dac.INNOMAKER_HIFI_AMP_PRO, supports_active_outputd_lane=False, active_outputd_lane_channels=None)
_NO_BRAIN = [call for call in DAC_CHANGED if "voice" not in call and "aec" not in call]
_UNKNOWN_DAC_ENV = "JASPER_AUDIO_DAC_ID=A\nJASPER_AUDIO_DAC_CARD=A\n"
_APPLE_ENV = "JASPER_AUDIO_DAC_ID=apple_usb_c_dongle\nJASPER_AUDIO_DAC_CARD=A\n"
_ROUTE_ENV = "JASPER_AUDIO_ROUTE_PROFILE=usb_low_latency_48k\n"
_ROUTE_FANIN = {
    "JASPER_FANIN_INPUT_RESAMPLER_TARGET_FRAMES": "512",
    "JASPER_FANIN_INPUT_RESAMPLER_MAX_ADJUST_PPM": "500",
    "JASPER_FANIN_INPUT_RESAMPLER_WARMUP_CUSHION_FRAMES": "1536",
    "JASPER_FANIN_INPUT_RESAMPLER_RING_FRAMES": "4096",
}
_STALE_FLOOR = {
    "JASPER_CAMILLA_CHUNKSIZE": "512", "JASPER_CAMILLA_TARGET_LEVEL": "2048",
    "JASPER_OUTPUTD_DAC_BUFFER_FRAMES": "1024",
}
def _as_env(env: dict[str, str]) -> str:
    return "".join(f"{key}={value}\n" for key, value in env.items())


_STALE_FLOOR_TEXT = _as_env(_STALE_FLOOR)
_LIVE_APPLE = {"initial_env": _APPLE_ENV, "initial_asound": _sink("A")}
_GONE = _raises(RuntimeError("gone"))
_NO_CLASSIFIER = {"jasper.audio_hardware.reconcile_hardware.observe": _raises(OSError("no /proc"))}
_FLOOR_PLAN_PROBE_FAILS = {"jasper.route.plan.outputd_floor_plan": _GONE}
_EDGE_FORMAT_PROBE_FAILS = {"jasper.output.dac.final_edge_format_for": _GONE}


@pytest.mark.parametrize(
    ("listing", "stage", "fixtures", "left"),
    [
        pytest.param(APPLE_LISTING, None, {}, {}, id="apple"),
        pytest.param(INNOMAKER_LISTING, None, {}, {}, id="innomaker"),
        pytest.param(DAC8X_AND_APPLE_LISTING, None, {}, {}, id="dac8x-with-apple-present"),
        pytest.param(DAC8X_STUDIO_LISTING, None, {}, {}, id="dac8x-studio"),
        # A stale floor is DROPPED, not left as `=''`: the unit loads
        # outputd.env after jasper.env, so an empty key would clobber an
        # operator value (#27).
        pytest.param("", None, {"initial_outputd_env": _STALE_FLOOR_TEXT}, {}, id="no-dac"),
        # Two dongles are two DACs: the record is partial, and outputd gets the
        # parked single sink, never a sink it cannot open.
        pytest.param(DUAL_APPLE_LISTING, _dual_apple_cards, {}, {
            "status": "partial", "blockers": "multiple_registered_output_dacs"}, id="two-dongles"),
        pytest.param(APPLE_LISTING, _solo_layout, {}, {"mode": ("single_alsa", None, None, PASSIVE)},
                     id="saved-single-layout"),
        # Drive what we use: the width is the graph's own, never the DAC's cap.
        *(pytest.param(listing, _graph(width, saved_for), {}, {
            "lane": _ROLES[listing]["lane"] | _armed(width),
            "mode": ("single_alsa_active", str(width), str(cap), None),
        }, id=f"active-{width}-of-{cap}-{_ROLES[listing]['dac'][1]}")
          for listing, saved_for, width, cap in (
              (INNOMAKER_LISTING, "innomaker_hifi_amp_pro", 2, 2),
              (APPLE_LISTING, "apple_usb_c_dongle", 2, 2),
              (DAC8X_AND_APPLE_LISTING, None, 2, 8),
              (DAC8X_AND_APPLE_LISTING, None, 6, 8),
          )),
        pytest.param(DAC8X_AND_APPLE_LISTING, _leader(2), {}, {
            "lane": _lane("S32_LE") | _armed(2), "mode": ("single_alsa_active", "2", "8", None)},
                     id="active-leader-with-its-crossover"),
        pytest.param(DAC8X_AND_APPLE_LISTING, _leader(2, write_crossover_statefile=False), {}, {
            "mode": ("single_alsa", None, None,
                     "program_bake_pipe_without_active_crossover:camilla2_statefile_missing")},
                     id="active-leader-without-its-crossover"),
        pytest.param(APPLE_LISTING, _leader(6, "apple_usb_c_dongle"), {}, {
            "mode": ("single_alsa", None, None,
                     "program_bake_pipe_without_active_crossover:active_graph_output_count_mismatch")},
                     id="active-leader-crossover-wider-than-the-dac"),
        pytest.param(DAC8X_AND_APPLE_LISTING, _graph(16), {}, {
            "mode": ("single_alsa", None, None, "active_graph_unsafe:active_graph_output_count_mismatch")},
                     id="active-graph-wider-than-the-dac"),
        # The two reasons a DAC has no lane need different remedies: the first
        # is TRANSIENT, the second is the board.
        pytest.param(INNOMAKER_LISTING, None, {"patches": dict.fromkeys(_LANE_CAP_TARGETS, _GONE)}, {
            "mode": ("single_alsa", None, None, "lane_probe_failed"), "degraded": True}, id="lane-probe-died"),
        pytest.param(INNOMAKER_LISTING, None, {
            "patches": {"jasper.output.dac._BY_ID": {**dac._BY_ID, _LANE_LESS.id: _LANE_LESS}}}, {
            "mode": ("single_alsa", None, None, "dac_no_active_lane")}, id="dac-without-a-lane"),
        # A probe that could not answer leaves its value alone, and the marker
        # makes --changed run the next pass.
        pytest.param(APPLE_LISTING, None, {
            "initial_outputd_env": _STALE_FLOOR_TEXT, "patches": _FLOOR_PLAN_PROBE_FAILS}, {
            "lane": _lane("S24_3LE") | {"DAC_BUFFER_FRAMES": "1024"} | {
                key: value for key, value in _STALE_FLOOR.items() if "CAMILLA" in key},
            "degraded": True}, id="floor-probe-died"),
        pytest.param(APPLE_LISTING, None, {
            "initial_outputd_env": "JASPER_OUTPUTD_DAC_FORMAT=S16_LE\n", "patches": _EDGE_FORMAT_PROBE_FAILS}, {
            "lane": _lane("S16_LE"), "degraded": True}, id="edge-format-probe-died"),
        pytest.param("", None, {"patches": _NO_CLASSIFIER}, {
            "calls": [*PIN_START, *PARK[3:]], "status": None, "blockers": None, "degraded": True},
                     id="classifier-died"),
        pytest.param(INNOMAKER_LISTING, None, {
            "patches": {"jasper.route.plan.route_owned_env_actions": _raises(ValueError("x"))}}, {
            "lane": _without(_ROLES[INNOMAKER_LISTING]["lane"], "DAC_BUFFER_FRAMES"), "degraded": True},
                     id="route-plan-probe-died"),
        pytest.param(INNOMAKER_LISTING, None, {"patches": {
            **dict.fromkeys(_LANE_CAP_TARGETS, lambda _id: 4),
            "jasper.route.outputd_lane.outputd_active_lane_decision": _GONE}}, {
            "mode": ("single_alsa", None, None, "active_graph_contract_unavailable:RuntimeError:RuntimeError"), "degraded": True},
                     id="lane-decision-died"),
        # An operator's own floor stands: the outputd.env copy goes.
        *(pytest.param(APPLE_LISTING, None, {
            "initial_env": "JASPER_CAMILLA_CHUNKSIZE=512\nJASPER_OUTPUTD_DAC_BUFFER_FRAMES=4096\n",
            "initial_outputd_env": initial}, {"lane": _without(_lane("S24_3LE"), "DAC_BUFFER_FRAMES")}, id=name)
          for name, initial in (("operator-floor", None),
                                ("operator-floor-over-ours", "JASPER_OUTPUTD_DAC_BUFFER_FRAMES=512\n"))),
        # An install that stops halfway leaves this code beside the older
        # daemon, which cannot attach without the line. See ADR-0518.
        *(pytest.param(listing, None, {"initial_outputd_env": "JASPER_OUTPUTD_CONTENT_FORMAT=S32_LE\n"},
                       {"lane": _ROLES[listing]["lane"] | {"CONTENT_FORMAT": "S32_LE"}}, id=f"content-format-{name}")
          for name, listing in (("armed", APPLE_LISTING), ("parked", ""))),
        # The DAC changed under an ALSA sink that already names its card, with a
        # floor to write as well: the FULL path, since a DAC change can move
        # the mic profile.
        pytest.param(APPLE_LISTING, None, {"initial_env": _UNKNOWN_DAC_ENV, "initial_asound": _sink("A")},
                     {"renders": 0}, id="dac-id-changed-alone"),
        # These deltas cannot move the mic profile: outputd ALONE restarts.
        pytest.param(APPLE_LISTING, None, {**_LIVE_APPLE, "initial_outputd_env": "JASPER_OUTPUTD_BACKEND=fake\n"},
                     {"renders": 0, "calls": OUTPUTD_CHANGED}, id="outputd-env-changed-alone"),
        pytest.param(APPLE_LISTING, None, {
            **_LIVE_APPLE, "initial_outputd_env": _env_text(_without(_lane("S24_3LE"), "DAC_BUFFER_FRAMES"))},
                     {"renders": 0, "calls": OUTPUTD_CHANGED}, id="floor-changed-alone"),
        # The route's own daemon restarts and voice does not; outputd is only
        # started (ADR-0409).
        pytest.param(APPLE_LISTING, None, {
            "initial_env": _APPLE_ENV + _ROUTE_ENV, "initial_asound": _sink("A"),
            "initial_outputd_env": _env_text(_lane("S24_3LE")),
            "initial_fanin_env": _as_env(_ROUTE_FANIN | {"JASPER_FANIN_INPUT_RESAMPLER_WARMUP_CUSHION_FRAMES": "512"})}, {
            "renders": 0, "fanin": _ROUTE_FANIN,
            "calls": [*PIN_RESTART, "--no-block start jasper-outputd.service", *FANIN_RESTART, *KICK]},
                     id="route-changed-alone"),
        pytest.param(APPLE_LISTING, None, {
            "initial_env": _ROUTE_ENV, "initial_fanin_env": _as_env(_ROUTE_FANIN)}, {"fanin": _ROUTE_FANIN},
                     id="route-already-written"),
        # Only a full install has a brain to restart.
        *(pytest.param(INNOMAKER_LISTING, _profile(marker), {}, {"calls": calls}, id=f"profile-{name}", marks=marks)
          for name, marker, calls, marks in (
              ("full", "full\n", DAC_CHANGED, ()),
              ("streambox", "streambox\n", _NO_BRAIN, ()),
              ("empty", "", _NO_BRAIN, ()),
              ("invalid", "invalid\n", _NO_BRAIN, ()),
              ("unreadable", None, _NO_BRAIN, pytest.mark.skipif(
                  os.geteuid() == 0, reason="root bypasses the mode bits this asserts")),
          )),
    ],
)
def test_one_pass_leaves_the_whole_role(tmp_path: Path, listing: str, stage, fixtures, left):
    result = _run_reconcile(
        tmp_path, listing, "--reason", "test", extra_env=stage(tmp_path) if stage else None, **fixtures)

    assert result.returncode == 0, result.stderr
    assert _left(tmp_path, result) == _role(listing, **left)


@pytest.mark.parametrize("layout_moved", [False, True])
def test_a_second_pass_only_starts_what_should_run(tmp_path: Path, layout_moved: bool):
    """Nothing the pass owns moved, so it writes and restarts nothing: a failure
    path never resets outputd's start count (ADR-0409), and a pin restart per
    pass would start an interpreter on every sound event (ADR-0226). The
    coupling is still kicked: the layout can move alone."""
    fixtures: dict[str, Any] = {"initial_env": _ROUTE_ENV}
    first = _run_reconcile(tmp_path, INNOMAKER_LISTING, "--reason", "test", **fixtures)
    assert first.returncode == 0, first.stderr
    before = _left(tmp_path, first)
    assert before["calls"] == [*DAC_CHANGED[:-1], *FANIN_RESTART, *KICK]
    (tmp_path / "systemctl.log").unlink()
    if layout_moved:
        save_output_topology(_full_range_stereo(), path=tmp_path / "output_topology.json")

    second = _run_reconcile(tmp_path, INNOMAKER_LISTING, "--reason", "test")

    assert second.returncode == 0, second.stderr
    assert _left(tmp_path, second) == before | {"renders": 0, "calls": [
        *PIN_START, "--no-block start jasper-outputd.service", *KICK]}
    complete = stderr_event(second.stderr, "audio_hardware_reconcile.complete")
    assert (complete["env_changed"], complete["outputd_committed"]) == ("0", "0")


@pytest.mark.parametrize(
    ("key", "filename", "dir_mode", "file_mode"),
    [
        # /var/lib/jasper is 0770 root:jasper so the non-root jasper-voice/-mux
        # can write speaker_volume.json; /etc/jasper is 0755 so the group-jasper
        # doctor-json oneshot can traverse it. jasper-control needs group read
        # of the env files when it refreshes /state, and the renderers read
        # asound.conf.
        ("JASPER_OUTPUTD_ENV_FILE", "outputd.env", 0o770, 0o640),
        ("JASPER_FANIN_ENV_FILE", "fanin.env", 0o770, 0o640),
        ("JASPER_ENV_FILE", "jasper.env", 0o755, 0o640),
        ("JASPER_ASOUND_CONF", "asound.conf", 0o700, 0o644),
    ],
)
def test_a_written_file_gets_its_mode_and_its_directory_keeps_its_own(
    tmp_path: Path, key: str, filename: str, dir_mode: int, file_mode: int
):
    written = tmp_path / "owned" / filename
    written.parent.mkdir()
    written.parent.chmod(dir_mode)  # explicit: mkdir's mode arg is masked by umask
    written.write_text("JASPER_SEEDED=1\n", encoding="utf-8")
    written.chmod(0o600)

    result = _run_reconcile(tmp_path, APPLE_LISTING, "--reason", "test", extra_env={key: str(written)})

    assert result.returncode == 0, result.stderr
    assert written.stat().st_mode & 0o777 == file_mode
    assert written.parent.stat().st_mode & 0o777 == dir_mode


def test_ring_conf_journal_line_carries_every_field_the_renderer_resolved(
    tmp_path: Path, declare_slot_floor
) -> None:

    declare_slot_floor()
    conf = _staged_ring_conf(tmp_path)
    # The listing has to name the profile `declare_slot_floor` declares for, or
    # the pass short-circuits at `no_declared_floor` and the whitelist below is
    # compared against the three keys that shape carries.
    result = _run_reconcile(
        tmp_path,
        DAC8X_AND_APPLE_LISTING,
        "--reason",
        "test",
        extra_env={"JASPER_RING_CONF_D": str(conf)},
    )

    assert result.returncode == 0, result.stderr
    resolved = ring_conf_wire_report(
        profile_id="hifiberry_dac8x",
        conf_d=str(conf),
        output_topology=str(tmp_path / "output_topology.json"),
    )
    assert resolved["ring_active_channels"], "the shape under test never rendered"
    fields = stderr_event(result.stderr, "audio_hardware_reconcile.ring_conf")
    # `conf` is journalled as a log token, so compare the key set plus the
    # values that travel verbatim.
    assert set(resolved) - {"conf"} <= set(fields)
    for name, value in resolved.items():
        if name != "conf":
            assert fields[name] == value, name


def test_camilla_waits_for_the_runtime_graph_reconcile_without_being_gated_on_it() -> None:
    """Requires= would defeat Restart=always after a failed oneshot.
    ExecCondition owns the topology proof instead (#4416 R8)."""
    units = ROOT / "deploy" / "systemd"
    camilla = (units / "jasper-camilla.service").read_text(encoding="utf-8")
    reconciler = "jasper-audio-hardware-reconcile.service"
    assert "/usr/local/sbin/jasper-audio-hardware-reconcile" in " ".join(
        values_for((units / reconciler).read_text(encoding="utf-8"), "ExecStart"))
    assert {key: reconciler in values_for(camilla, key) for key in ("Wants", "After", "Requires", "BindsTo")} == {
        "Wants": True, "After": True, "Requires": False, "BindsTo": False}
    assert "/usr/local/sbin/jasper-camilla-topology-gate" in values_for(camilla, "ExecCondition")


def test_a_blocking_lifecycle_verb_is_bounded_by_the_unit_not_the_manager_cap(
    tmp_path: Path, monkeypatch
) -> None:
    """``stop jasper-voice.service`` must be allowed to take its own
    ``TimeoutStopSec=14s``. Capped at the manager-liveness bound it would be KILLED, and
    the pass would then restart jasper-outputd against a half-stopped voice.
    """
    monkeypatch.setattr(reconcile_units, "SYSTEMCTL_TIMEOUT_SEC", 0.5)
    slow = _script(
        tmp_path,
        "slow-systemctl",
        'case "$*" in "stop jasper-voice.service") sleep 1 ;; esac\n'
        'printf \'%s\\n\' "$*" >> "$JASPER_SYSTEMCTL_LOG"\n',
    )

    result = _run_reconcile(
        tmp_path,
        APPLE_LISTING,
        "--reason",
        "test",
        extra_env={"JASPER_SYSTEMCTL": str(slow)},
    )

    assert result.returncode == 0, result.stderr
    transcript = _systemctl_log(tmp_path).splitlines()
    assert "stop jasper-voice.service" in transcript, transcript
    assert transcript.index("stop jasper-voice.service") < transcript.index(
        "--no-block restart jasper-outputd.service"
    ), transcript
    _assert_omits(result.stderr, "event=audio_hardware_reconcile.systemctl_timeout")


def test_a_candidate_refused_after_convergence_keeps_the_preliminary_env(
    tmp_path: Path,
) -> None:
    """Only the second candidate can enable final output; its refusal must
    preserve the already accepted preliminary facts needed for graph rendering."""
    seen: list[str] = []

    def accept_then_refuse(**_kwargs: Any) -> tuple[bool, tuple[str, ...]]:
        seen.append("validate")
        if len(seen) == 1:
            return True, ("ok",)
        return False, ("the converged graph does not validate this lane",)

    result = _run_reconcile(
        tmp_path,
        APPLE_LISTING,
        "--reason",
        "test",
        initial_outputd_env="JASPER_OUTPUTD_BACKEND=stale\n",
        patches={"jasper.route.observe.validate_outputd_env": accept_then_refuse},
    )

    assert result.returncode == 78, result.stderr
    assert len(seen) == 2, seen
    # The PRELIMINARY candidate stands: committed by the first validation, and
    # not rolled back to the stale value the box was found with.
    _assert_states(
        _outputd_env(tmp_path),
        "JASPER_OUTPUTD_BACKEND=alsa",
        "JASPER_OUTPUTD_DAC_PCM=outputd_dac",
    )
    refusal = stderr_events(result.stderr, "audio_hardware_reconcile.runtime_graph")[-1]
    assert refusal["reason"] == "post_convergence_outputd_env_rejected"
    assert refusal["action"] == "preserve_preliminary_env"
    # The mixer pin this pass's own changed record earned still ran; nothing
    # else was stopped or restarted, and no candidate was left behind.
    transcript = _systemctl_log(tmp_path)
    assert "--no-block restart jasper-dac-init.service" in transcript
    _assert_omits(
        transcript,
        "stop jasper-voice.service",
        "--no-block restart jasper-outputd.service",
    )
    assert list(tmp_path.glob(".outputd.env.candidate.*")) == []


def test_the_cutover_render_precedes_convergence_which_precedes_the_unit_gate(
    tmp_path: Path,
) -> None:
    """Convergence selects the rendered artifact; the unit gate reads its result."""
    order: list[str] = []
    gate = reconcile_units.gate_role_services

    def recorded_gate(run: reconcile_module.Pass) -> None:
        order.append("gate")
        return gate(run)

    def recorded_render(**_kwargs: Any) -> SimpleNamespace:
        order.append("render_cutover")
        return SimpleNamespace(changed=True)

    def recorded_converge(**kwargs: Any) -> SimpleNamespace:
        order.append("converge")
        return _converged(**kwargs)

    with mock.patch.object(
        reconcile_units, "gate_role_services", recorded_gate
    ):
        result = _run_reconcile(
            tmp_path,
            APPLE_LISTING,
            "--reason",
            "test",
            converge=recorded_converge,
            patches={
                "jasper.sound.camilla_yaml.render_flat_cutover_configs": (
                    recorded_render
                )
            },
        )

    assert result.returncode == 0, result.stderr
    assert order == ["render_cutover", "converge", "gate"]


# --- I2S HAT boot intent ------------------------------------------------------


def _statusless_observation(*args: Any, **kwargs: Any) -> tuple[Any, Any, bool]:
    """A classifier answer that stopped stating the profile status."""
    state, cards, record_changed = _REAL_OBSERVE(*args, **kwargs)
    return dataclasses.replace(state, status=""), cards, record_changed


def test_i2s_reboot_marker_tracks_desired_versus_observed(tmp_path: Path):
    model = "Raspberry Pi Zero 2 W Rev 1.0"
    (tmp_path / "install_profile").write_text("streambox\n", encoding="utf-8")
    intent = tmp_path / "i2s_hat.env"
    marker = tmp_path / "i2s-reboot"
    intent.write_text(
        "JASPER_I2S_HAT_PROFILE=innomaker_hifi_amp_pro\n", encoding="utf-8"
    )

    first = _run_reconcile(
        tmp_path, "", "--reason", "hat-enable",
        initial_boot_config="[all]\ndtoverlay=dwc2,dr_mode=host\n",
        board_model=model, active_usb_role="host",
    )
    applied_boot = (tmp_path / "config.txt").read_text(encoding="utf-8")
    assert first.returncode == 0, first.stderr
    assert marker.is_file()
    assert "dtoverlay=dwc2,dr_mode=peripheral" in applied_boot
    assert stderr_event(first.stderr, "audio_hardware_reconcile.output_parked")["recognized"] == "0"

    def rerun(listing: str = "", *, reason: str = "udev", **kwargs):
        return _run_reconcile(
            tmp_path, listing, "--reason", reason, initial_boot_config=applied_boot,
            board_model=model, active_usb_role="peripheral", **kwargs,
        )

    marker.unlink()  # a reboot naturally clears /run
    # The boot line is already in place, so this pass changes nothing -- and
    # the marker is still raised, because the desired HAT is not what is
    # running. State, not edge (an install-time pass can write the line first).
    second = rerun(reason="boot")
    assert second.returncode == 0, second.stderr
    assert marker.is_file()

    third = rerun()
    assert third.returncode == 0, third.stderr
    assert marker.is_file()

    (tmp_path / "systemctl.log").unlink(missing_ok=True)
    matched = rerun(INNOMAKER_LISTING)
    assert matched.returncode == 0, matched.stderr
    assert not marker.exists()  # desired and runtime now agree
    commands = _systemctl_log(tmp_path)
    assert "--no-block restart jasper-outputd.service" in commands
    assert "stop jasper-voice.service" not in commands
    assert "restart jasper-aec-reconcile.service" not in commands

    intent.unlink()
    # The intent FILE is gone now, not present-and-empty: absent means the
    # reconciler touches NEITHER the managed I2S block NOR the reboot
    # marker, no matter what gets observed -- including a malformed or
    # failed observation (#i2s-hat-intent).
    for extra_env, patches in (
        ({"JASPER_OUTPUT_HARDWARE_STATE_PATH": str(tmp_path)}, None),
        (None, {"jasper.audio_hardware.reconcile_hardware.observe": _statusless_observation}),
        (None, None),
    ):
        for marker_present in (False, True):
            marker.unlink(missing_ok=True)
            if marker_present:
                marker.touch()
            observed = rerun(
                INNOMAKER_LISTING, extra_env=extra_env, patches=patches
            )
            assert observed.returncode == 0, observed.stderr
            assert marker.exists() is marker_present
            config_text = (tmp_path / "config.txt").read_text()
            assert "dtoverlay=merus-amp" in config_text
            assert "dtoverlay=dwc2,dr_mode=peripheral" in config_text

    disabled_boot = (tmp_path / "config.txt").read_text(encoding="utf-8")
    marker.unlink()
    parked = _run_reconcile(
        tmp_path, "", initial_boot_config=disabled_boot,
        board_model=model, active_usb_role="host",
    )
    assert parked.returncode == 0 and not marker.exists(), parked.stderr
    assert stderr_event(parked.stderr, "audio_hardware_reconcile.output_parked")["recognized"] == "0"


@pytest.mark.parametrize(("hand_written", "reboot_owed"), [("hifiberry-dac8x", False), ("merus-amp", True)])
def test_i2s_reboot_marker_follows_whether_a_reboot_can_reach_the_hat(
    tmp_path: Path, hand_written: str, reboot_owed: bool
):
    """A hand-written overlay line refuses the managed one. Naming ANOTHER
    overlay, it boots again after a reboot, so no restart is owed (#6113)."""
    model = "Raspberry Pi Zero 2 W Rev 1.0"
    (tmp_path / "install_profile").write_text("streambox\n", encoding="utf-8")
    (tmp_path / "i2s_hat.env").write_text(
        "JASPER_I2S_HAT_PROFILE=innomaker_hifi_amp_pro\n", encoding="utf-8"
    )
    marker = tmp_path / "i2s-reboot"
    marker.write_text("", encoding="utf-8")

    result = _run_reconcile(
        tmp_path, "", "--reason", "udev",
        initial_boot_config=f"[all]\ndtoverlay=dwc2,dr_mode=peripheral\ndtoverlay={hand_written}\n",
        board_model=model, active_usb_role="peripheral",
    )

    assert result.returncode == 0, result.stderr
    conflict = stderr_event(result.stderr, "hardware.i2s_hat_boot_config_conflict")
    assert conflict["colliding_overlays"] == hand_written
    assert marker.exists() is reboot_owed


def _not_durable_boot_config(**kwargs: Any):
    """A boot-config reconcile that published without a durable fsync.

    Stubbed rather than real because exit 74 needs a directory-fsync failure.
    """
    state, _changed, _hat, _profile, _durable, collision = _real_boot_config(**kwargs)
    return state, True, True, "innomaker_hifi_amp_pro", True, collision


_BOOT_CONFIG_TARGET = "jasper.output.usb_port_role.reconcile_boot_config"


@pytest.mark.parametrize(
    ("boot_config", "returncode", "event", "marker", "calls"),
    [
        # The boot config is preserved either way, but only 66 says so.
        (_raises(OSError("boot config unreadable")), 66,
         {"result": "error", "action": "preserve_boot_config"}, False, []),
        # 74 leaves before gate_role_services, so it restarts the pin that the
        # changed record earned.
        (_not_durable_boot_config, 74,
         {"result": "error", "error": "boot_config_published_not_durable"}, True, PIN_RESTART[1:]),
    ],
    ids=["unreadable", "published-not-durable"],
)
def test_a_boot_config_that_did_not_land_ends_the_pass(
    tmp_path: Path, boot_config, returncode: int, event: dict[str, str], marker: bool, calls: list[str]
):
    result = _run_reconcile(tmp_path, "", patches={_BOOT_CONFIG_TARGET: boot_config})

    assert result.returncode == returncode, result.stderr
    assert stderr_event(result.stderr, "audio_hardware_reconcile.i2s_hat_apply") == {"pass_reason": "manual", **event}
    assert (tmp_path / "i2s-reboot").exists() is marker
    assert _systemctl_log(tmp_path).splitlines() == calls


# --- identity: what the registry says reaches env, template and record --------


def test_the_pass_is_pinned_to_the_checkout_the_shim_ran_from(tmp_path: Path):
    """install.sh runs `--print-env` from the rsynced checkout BEFORE the venv
    is refreshed, so an unpinned spawn pairs the NEW shim with the PREVIOUS
    build's pass and every key that build never emitted reads as empty."""
    log = tmp_path / "pythonpath.log"
    fake = _script(
        tmp_path,
        "recording-python",
        'printf \'%s\\n\' "${PYTHONPATH:-}" >> "$JASPER_FAKE_PYTHONPATH_LOG"\n'
        'exec "$JASPER_FAKE_PYTHON_REAL" "$@"\n',
    )
    # An inherited PYTHONPATH that is NOT the checkout, so the pin below can
    # only be satisfied by the shim prepending its own tree.
    inherited = str(tmp_path / "inherited-site")
    result = _run_shim(
        tmp_path,
        DAC8X_AND_APPLE_LISTING,
        "--print-env",
        extra_env={
            "JASPER_OUTPUT_HARDWARE_PYTHON": str(fake),
            "JASPER_FAKE_PYTHON_REAL": sys.executable,
            "JASPER_FAKE_PYTHONPATH_LOG": str(log),
            "PYTHONPATH": inherited,
        },
    )

    assert result.returncode == 0, result.stderr
    recorded = log.read_text(encoding="utf-8").splitlines()
    assert recorded, "the pass never ran"
    assert recorded == [os.pathsep.join((str(ROOT), inherited))] * len(recorded)
    assert "OUTPUT_DAC_ID=hifiberry_dac8x" in result.stdout


#: The role values a box with no recognized output DAC answers with. Also what
#: the shim prints when the pass could not be reached at all, so the two are
#: pinned to one another rather than restated.
_PRINT_ENV_NO_DAC = {
    "DONGLE_CARD": "A",
    "APPLE_DONGLE_PRESENT": "0",
    "OUTPUT_DAC_CARD": "A",
    "OUTPUT_DAC_ID": "unknown",
    "OUTPUT_DAC_RECOGNIZED": "0",
}


def _parse_print_env(stdout: str) -> dict[str, str]:
    """Parse `--print-env`'s `KEY=value` lines, unquoting each value the way
    a `bash eval` of install.sh's consumer would (select_audio_hardware_roles
    in deploy/lib/install/alsa.sh)."""
    parsed: dict[str, str] = {}
    for line in stdout.splitlines():
        key, _, raw_value = line.partition("=")
        tokens = shlex.split(raw_value)
        parsed[key] = tokens[0] if tokens else ""
    return parsed


@pytest.mark.parametrize(
    ("listing", "patches", "found"),
    [
        (DAC8X_AND_APPLE_LISTING, None, {
            "APPLE_DONGLE_PRESENT": "1", "OUTPUT_DAC_CARD": "sndrpihifiberry", "OUTPUT_DAC_ID": "hifiberry_dac8x",
            "OUTPUT_DAC_RECOGNIZED": "1"}),
        (APPLE_LISTING, None, {
            "APPLE_DONGLE_PRESENT": "1", "OUTPUT_DAC_ID": "apple_usb_c_dongle", "OUTPUT_DAC_RECOGNIZED": "1"}),
        ("", None, {}),
        (DAC8X_STUDIO_LISTING, None, {
            "OUTPUT_DAC_CARD": "DAC8XStudio", "OUTPUT_DAC_ID": "hifiberry_dac8x_studio",
            "OUTPUT_DAC_RECOGNIZED": "1"}),
        # DONGLE_CARD is the first of the two cards, not "A_1".
        (DUAL_APPLE_LISTING, None, {"APPLE_DONGLE_PRESENT": "1"}),
        # The classifier owns all hardware facts (ADR-0235 R2), and install
        # must still succeed when it cannot answer.
        (DAC8X_AND_APPLE_LISTING, _NO_CLASSIFIER, {}),
    ],
    ids=["dac8x-with-apple-control", "apple", "no-dac", "dac8x-studio", "two-dongles", "classifier-died"],
)
@pytest.mark.parametrize(
    ("usb_role", "transport_marker"), [("host", True), ("peripheral", False)], ids=["would-clear", "would-raise"])
def test_print_env_answers_install_and_writes_nothing(
    tmp_path: Path, listing: str, patches, found: dict[str, str], usb_role: str, transport_marker: bool
):
    """install.sh evals and exports every key (select_audio_hardware_roles in
    deploy/lib/install/alsa.sh), mid-install and against a previous build."""
    if transport_marker:
        (tmp_path / "management-transport.ok").touch()
    staged = {"extra_env": _dual_apple_cards(tmp_path) if listing == DUAL_APPLE_LISTING else None,
              "active_usb_role": usb_role}
    _reconcile_env(tmp_path, listing, **staged)
    before = {path: path.stat().st_mtime_ns for path in tmp_path.iterdir()}

    result = _run_reconcile(tmp_path, listing, "--print-env", patches=patches, **staged)

    assert result.returncode == 0, result.stderr
    assert _parse_print_env(result.stdout) == _PRINT_ENV_NO_DAC | found
    assert result.stdout.count("\n") == len(_PRINT_ENV_NO_DAC)
    assert before.keys() == set(tmp_path.iterdir())
    assert _systemctl_log(tmp_path) == ""
    assert len(stderr_events(result.stderr, "audio_hardware_reconcile.state_observed_failed")) == bool(patches)


@pytest.mark.parametrize("locked_env", ["jasper.env", "fanin.env"])
def test_a_refused_env_lock_fails_the_pass_without_restarting(
    tmp_path: Path, locked_env: str
):
    """A refused lock fails the pass WITHOUT writing, and nothing restarts: a
    write that did not happen must not read as "changed" and restart
    jasper-outputd onto the old lane/PCM/format."""
    os.mkfifo(tmp_path / f".{locked_env}.lock")

    result = _run_reconcile(tmp_path, APPLE_LISTING, "--reason", "test")

    assert result.returncode != 0
    assert "restart" not in _systemctl_log(tmp_path)


def _stage_candidate_debris(tmp_path: Path) -> list[str]:
    return sorted(
        name
        for name in os.listdir(tmp_path)
        if name.lstrip(".").startswith("outputd.env.candidate.")
    )


def test_outputd_env_stage_waits_out_a_concurrent_whole_file_writer(
    tmp_path: Path,
) -> None:
    """The stage→validate→rename sequence must be serialized, not just atomic."""
    outputd_env = tmp_path / "outputd.env"
    outputd_env.write_text("", encoding="utf-8")

    # Longer than a whole unblocked pass, so the reconciler is provably still
    # at its first stage when the write-back lands.
    with spawn_lock_holder(
        outputd_env, hold_seconds=4, write_back="JASPER_OUTPUTD_HOLDER=1\n"
    ):
        result = _run_reconcile(tmp_path, APPLE_LISTING, "--reason", "test")

    assert result.returncode == 0, result.stderr
    committed = read_env_file(str(outputd_env))
    assert {"JASPER_OUTPUTD_HOLDER", "JASPER_OUTPUTD_BACKEND"} <= set(committed)
    # Each pass mktemps a new candidate name, and the single-key writer locks
    # beside it: an unswept sibling per changing pass would accumulate forever.
    assert _stage_candidate_debris(tmp_path) == []


def test_outputd_env_stage_refused_hold_publishes_without_touching_foreign_candidate(
    tmp_path: Path,
) -> None:
    """A refused hold permits publication but cannot sweep another holder's stage."""
    outputd_env = tmp_path / "outputd.env"
    outputd_env.write_text("JASPER_OUTPUTD_CONTENT_PCM=stale\n", encoding="utf-8")
    foreign_candidate = tmp_path / ".outputd.env.candidate.live"
    foreign_content = "JASPER_OUTPUTD_BACKEND=inflight\n"
    foreign_candidate.write_text(foreign_content, encoding="utf-8")

    # Held for the whole reconciler run: spawn_lock_holder's __exit__ kills
    # the holder instead of waiting hold_seconds out.
    with spawn_lock_holder(outputd_env, hold_seconds=300):
        result = _run_reconcile(tmp_path, APPLE_LISTING, "--reason", "test", patches={
            "jasper.audio_hardware.reconcile_env_files.ENV_FILE_LOCK_TIMEOUT_SECONDS": 0.05,
            "jasper.platform.atomic_io.ENV_FILE_LOCK_TIMEOUT_SECONDS": 0.05,
        })

    assert result.returncode == 0, result.stderr
    unheld = stderr_events(
        result.stderr, "audio_hardware_reconcile.outputd_env_stage_unlocked"
    )
    assert unheld, result.stderr
    assert {fields["reason"] for fields in unheld} == {"stage_lock_unheld"}
    assert read_env_file(str(outputd_env))["JASPER_OUTPUTD_BACKEND"] == "alsa"
    assert _stage_candidate_debris(tmp_path) == [foreign_candidate.name]
    assert foreign_candidate.read_text(encoding="utf-8") == foreign_content


def test_outputd_env_stage_sweeps_debris_from_an_earlier_pass(
    tmp_path: Path,
) -> None:
    """A pass SIGKILLed mid-stage leaves debris no trap could have swept."""
    stale_candidate = tmp_path / ".outputd.env.candidate.aaaaaa"
    stale_lock = tmp_path / "..outputd.env.candidate.aaaaaa.lock"
    stale_candidate.write_text("JASPER_OUTPUTD_BACKEND=stale\n", encoding="utf-8")
    stale_lock.write_text("", encoding="utf-8")

    result = _run_reconcile(tmp_path, APPLE_LISTING, "--reason", "test")

    assert result.returncode == 0, result.stderr
    assert _stage_candidate_debris(tmp_path) == []


def _event_names(stderr: str) -> list[str]:
    """Event names in emission order, so the terminal one is the last."""
    parsed = (parse_event(line) for line in stderr.splitlines())
    return [found[0] for found in parsed if found is not None]


@pytest.mark.parametrize(
    ("mode", "expected_rc"),
    [("success", 0), ("early_refusal", 66), ("mid_stage_abort", 1)],
)
def test_every_pass_ends_with_one_exit_event_carrying_its_own_status(
    tmp_path: Path, mode: str, expected_rc: int
) -> None:
    extra: dict[str, str] = {}
    patches: dict[str, Any] | None = None
    read_only = tmp_path / "read-only"
    if mode == "early_refusal":
        patches = {_BOOT_CONFIG_TARGET: _raises(OSError("boot config unreadable"))}
    elif mode == "mid_stage_abort":
        # A jasper.env this pass cannot lock aborts it between
        # stage_outputd_env and the commit — the one window in which the
        # teardown's cleanup arm, not finish_outputd_env_stage, ends the stage.
        read_only.mkdir()
        (read_only / "jasper.env").write_text(
            "JASPER_AUDIO_DAC_ID=stale\n", encoding="utf-8"
        )
        read_only.chmod(0o555)
        extra["JASPER_ENV_FILE"] = str(read_only / "jasper.env")
    try:
        result = _run_reconcile(
            tmp_path, APPLE_LISTING, "--reason", "test", extra_env=extra,
            patches=patches,
        )
    finally:
        if read_only.is_dir():
            read_only.chmod(0o755)

    assert result.returncode == expected_rc, result.stderr
    names = _event_names(result.stderr)
    assert names[-1] == "audio_hardware_reconcile.exit", result.stderr
    assert stderr_event(result.stderr, "audio_hardware_reconcile.exit") == {
        "pass_reason": "test",
        "signal": "none",
        "status": str(expected_rc),
    }
    # The nine result fields exist only where the pass got that far, so
    # `complete` stays the success-only line the terminal one closes over.
    assert ("audio_hardware_reconcile.complete" in names) == (mode == "success")
    assert _stage_candidate_debris(tmp_path) == []


def test_help_publishes_no_event_because_reading_usage_is_not_a_pass(
    tmp_path: Path,
) -> None:
    """The interpreter ban applies to ExecCondition, not --help."""
    result = _run_shim(tmp_path, "", "--help")

    assert result.returncode == 0, result.stderr
    assert "--changed" in result.stdout
    assert "--print-env" in result.stdout
    assert _event_names(result.stderr) == [], result.stderr


def _failing_interpreter(tmp_path: Path, rc: int) -> dict[str, str]:
    """An interpreter that cannot start: 127 absent, 126 not executable."""
    return {
        "JASPER_OUTPUT_HARDWARE_PYTHON": str(
            _script(tmp_path, f"unstartable-{rc}", f"exit {rc}\n")
        )
    }


@pytest.mark.parametrize("rc", [126, 127], ids=["not-executable", "not-found"])
def test_print_env_degrades_to_the_no_dac_row_when_the_pass_cannot_start(
    tmp_path: Path, rc: int
) -> None:
    """Install evals every key under set -u. Only 126/127 mean no pass ran;
    a reached verdict must still propagate."""
    result = _run_shim(
        tmp_path, "", "--print-env", extra_env=_failing_interpreter(tmp_path, rc)
    )

    assert result.returncode == 0, result.stderr
    assert _parse_print_env(result.stdout) == _PRINT_ENV_NO_DAC


def test_the_shim_propagates_a_verdict_the_pass_itself_reached(tmp_path: Path) -> None:
    """Install probes the checkout it will install. A broken render library
    is the pass's own refusal, not an absent interpreter."""
    result = _run_shim(
        tmp_path,
        "",
        "--print-env",
        extra_env={"JASPER_ASOUND_RENDER_LIB": str(tmp_path / "absent-render-lib.sh")},
    )

    assert result.returncode == 66, result.stderr
    assert result.stdout == ""


@pytest.mark.parametrize(
    "args",
    [
        pytest.param(("--changed", "--resaon", "boot"), id="misspelled-flag"),
        pytest.param(("--changed", "--reason"), id="reason-without-a-value"),
    ],
)
def test_the_shim_rejects_bad_arguments_before_the_changed_predicate(
    tmp_path: Path, args: tuple[str, ...]
) -> None:
    """--changed answers and exits before the Python parser would ever see the
    argv, so a typo would otherwise be swallowed into a needless full pass (or
    a pass whose reason is the next flag)."""
    result = _run_shim(tmp_path, "", *args)

    assert result.returncode == 2, result.stdout


def test_reading_usage_survives_an_interpreter_that_cannot_start(
    tmp_path: Path,
) -> None:
    """`set -euo pipefail` plus a failing interpreter would kill the shell
    before the case arm's own exit 0, so the shim states every flag itself."""
    result = _run_shim(
        tmp_path, "", "--help", extra_env=_failing_interpreter(tmp_path, 127)
    )

    assert result.returncode == 0, result.stderr
    _assert_states(result.stdout, "--changed", "--print-env")


def _signal_self(signum: int):
    """A probe that takes the signal systemd sends at TimeoutStartSec."""

    def _probe(*_args: Any, **_kwargs: Any):
        os.kill(os.getpid(), signum)
        raise AssertionError("the signal did not interrupt the pass")

    return _probe


def test_a_signal_between_render_and_publish_leaves_no_asound_debris(
    tmp_path: Path,
) -> None:
    """/var/lib is not tmpfs, so a candidate leaked here survives reboots
    and accumulates one file per killed pass — nothing else sweeps this prefix
    the way the outputd.env stage sweeps its own."""
    real_replace = os.replace

    def _signal_at_the_asound_publish(src, dst, *args: Any, **kwargs: Any):
        if str(dst) == str(tmp_path / "asound.conf"):
            os.kill(os.getpid(), signal.SIGTERM)
            raise AssertionError("the signal did not interrupt the pass")
        return real_replace(src, dst, *args, **kwargs)

    result = _run_reconcile(
        tmp_path,
        APPLE_LISTING,
        "--reason",
        "test",
        patches={
            "jasper.audio_hardware.reconcile.os.replace": (
                _signal_at_the_asound_publish
            )
        },
    )

    assert result.returncode == 143, result.stderr
    assert list(tmp_path.glob("asound.conf.*")) == []


@pytest.mark.parametrize(
    ("signum", "name", "status"),
    [
        (signal.SIGTERM, "TERM", 143),
        (signal.SIGHUP, "HUP", 129),
        (signal.SIGINT, "INT", 130),
    ],
)
def test_a_signalled_pass_names_the_signal_and_exits_128_plus_it(
    tmp_path: Path, signum: int, name: str, status: int
) -> None:
    """A pass systemd kills at TimeoutStartSec reports 143, not 0, and the
    terminal line names the signal — the only place the cause is recorded."""
    result = _run_reconcile(
        tmp_path,
        APPLE_LISTING,
        "--reason",
        "test",
        patches={"jasper.audio_hardware.reconcile_hardware.observe": _signal_self(signum)},
    )

    assert result.returncode == status, result.stderr
    assert _event_names(result.stderr)[-1] == "audio_hardware_reconcile.exit"
    assert stderr_event(result.stderr, "audio_hardware_reconcile.exit") == {
        "pass_reason": "test",
        "signal": name,
        "status": str(status),
    }


def _terminate_shim(tmp_path: Path, *args: str, started, extra_env: dict[str, str]) -> tuple[int, str]:
    """TERM the shim once ``started()``; (its status, its stderr)."""
    process = subprocess.Popen(
        ["bash", str(SCRIPT), "--reason", "test", *args],
        cwd=ROOT,
        env=_reconcile_env(tmp_path, APPLE_LISTING, extra_env=extra_env),
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        # Its own group, so the signal reaches the shim AND the pass it is
        # waiting on — systemd's default KillMode=control-group.
        start_new_session=True,
    )
    deadline = time.monotonic() + 60
    while not started():
        assert process.poll() is None, "the shim ended before it was signalled"
        assert time.monotonic() < deadline, "the shim never started"
        time.sleep(0.02)
    os.killpg(os.getpgid(process.pid), signal.SIGTERM)
    _, stderr = process.communicate(timeout=180)
    return process.returncode, stderr


def test_the_shim_maps_a_signal_to_the_status_systemd_expects(tmp_path: Path) -> None:
    """The shim waits on the pass, so it must publish the mapped code rather
    than die of the signal itself and report `killed`."""
    marker = tmp_path / "pass-started"
    sleeper = _script(tmp_path, "sleeper", f': > "{marker}"\nsleep 30\n')

    status, stderr = _terminate_shim(
        tmp_path, started=marker.exists, extra_env={"JASPER_OUTPUT_HARDWARE_PYTHON": str(sleeper)})

    assert status == 143, stderr


def test_a_signalled_changed_predicate_exits_rather_than_dying_of_the_signal(tmp_path: Path) -> None:
    """`--changed` is the unit's ExecCondition=, where exit 1..254 skips the
    unit and death BY SIGNAL fails it."""
    # A FIFO with no writer: the fingerprint's `cat` blocks on it, which is the
    # window a TimeoutStartSec SIGTERM lands in.
    blocking = tmp_path / "blocking-topology"
    extra_env = {"JASPER_OUTPUT_TOPOLOGY_PATH": str(blocking)}
    converged = _run_reconcile(tmp_path, APPLE_LISTING, extra_env=extra_env)
    assert converged.returncode == 0, converged.stderr
    assert (tmp_path / "reconcile.inputs").is_file()
    os.mkfifo(blocking)
    began = time.monotonic()

    status, stderr = _terminate_shim(
        tmp_path, "--changed", started=lambda: time.monotonic() > began + 2, extra_env=extra_env)

    assert status == 143, (status, stderr)


@pytest.mark.parametrize(
    ("listing", "armed"),
    [
        pytest.param(DAC8X_AND_APPLE_LISTING, True, id="saved-dac"),
        pytest.param(DAC8X_STUDIO_LISTING, True, id="same-dac-family"),
        pytest.param(APPLE_LISTING, False, id="apple"),
        pytest.param(INNOMAKER_LISTING, False, id="innomaker"),
    ],
)
def test_an_armed_active_lane_stands_only_on_the_dac_its_layout_was_saved_for(
    tmp_path: Path, listing: str, armed: bool
):
    """A crossover split on another DAC can put the woofer band on a tweeter.
    See ADR-0508."""
    from jasper.active_speaker.runtime_convergence import converge_boot_statefile

    fixtures = {
        "converge": converge_boot_statefile,
        "extra_env": _active_graph_env(tmp_path, channels=2),
    }
    saved = _run_reconcile(tmp_path, DAC8X_AND_APPLE_LISTING, **fixtures)
    assert saved.returncode == 0, saved.stderr
    before = _outputd_env(tmp_path)

    result = _run_reconcile(tmp_path, listing, **fixtures)

    assert result.returncode == 0, result.stderr
    assert (_outputd_env(tmp_path) == before) is armed
    lane = read_env_file(str(tmp_path / "outputd.env"))
    assert (
        lane["JASPER_OUTPUTD_ACTIVE_LANE"],
        lane["JASPER_OUTPUTD_RING_ACTIVE_ENDPOINT"],
        lane["JASPER_OUTPUTD_ACTIVE_CHANNELS"],
        lane["JASPER_OUTPUTD_SHM_RING_PATH"],
    ) == (
        ("1", "1", "2", "/dev/shm/jts-ring/active-content.ring") if armed
        else ("", "", "", "/dev/shm/jts-ring/content.ring")
    )
    assert {
        found.get("active_graph")
        for found in stderr_events(result.stderr, "audio_hardware_reconcile.runtime_env")
    } == {None if armed else "saved_hardware_mismatch"}


def test_reconcile_publishes_the_management_transport_verdict_as_a_marker(
    tmp_path: Path,
):
    """The gadget reads this field with `test -e` instead of an interpreter, so
    it has to CLEAR when the board stops being a peripheral."""
    marker = tmp_path / "management-transport.ok"

    peripheral = _run_reconcile(tmp_path, INNOMAKER_LISTING, "--reason", "test")
    assert peripheral.returncode == 0, peripheral.stderr
    assert marker.exists()
    record = json.loads((tmp_path / "output_hardware.json").read_text(encoding="utf-8"))
    assert record["usb_data_role"]["management_transport_available"] is True
    assert stderr_event(peripheral.stderr, "hardware.usb_role_resolved")["active"] == "peripheral"

    host = _run_reconcile(
        tmp_path, INNOMAKER_LISTING, "--reason", "test", active_usb_role="host",
    )
    assert host.returncode == 0, host.stderr
    assert not marker.exists()


# --- the asound render is never allowed to clobber live ALSA ------------------


def _stub_render_lib(tmp_path: Path, body: str) -> Path:
    """A drop-in jasper-asound-render.sh with an overridable template
    renderer.
    """
    real = ROOT / "deploy" / "lib" / "jasper-asound-render.sh"
    return _script(
        tmp_path,
        "stub-asound-render.sh",
        f"source {real}\njasper_asound_render_template() {{\n{body}\n}}\n",
    )


def test_the_render_lib_resolves_the_checkout_sibling_before_the_installed_copy(
    tmp_path: Path,
) -> None:
    """install.sh runs a --print-env pass from the rsynced checkout BEFORE
    /usr/local/lib is refreshed, so installed-first would pair new code with a
    stale library."""
    with mock.patch.dict(os.environ, {}, clear=True):
        assert reconcile_module._resolve_asound_render_lib() == str(
            ROOT / "deploy" / "lib" / "jasper-asound-render.sh"
        )
    override = tmp_path / "override-render.sh"
    override.write_text("", encoding="utf-8")
    with mock.patch.dict(os.environ, {"JASPER_ASOUND_RENDER_LIB": str(override)}):
        assert reconcile_module._resolve_asound_render_lib() == str(override)


@pytest.mark.parametrize(
    ("stub_body", "good", "reason"),
    [
        pytest.param(
            "    return 64",
            "GOOD LIVE ALSA CONFIG — must survive a render failure\n",
            "render-fail",
            id="renderer-fails-before-writing",
        ),
        pytest.param(
            '    : > "$2"\n    return 0',
            "GOOD LIVE ALSA CONFIG — survives an empty render\n",
            "render-empty",
            id="renderer-returns-an-empty-file",
        ),
    ],
)
def test_failed_or_empty_render_preserves_the_live_asound_conf(
    tmp_path: Path,
    stub_body: str,
    good: str,
    reason: str,
):
    """Neither a nonzero render nor an empty result may clobber live ALSA."""
    result = _run_reconcile(
        tmp_path,
        APPLE_LISTING,
        "--reason",
        reason,
        initial_asound=good,
        extra_env={"JASPER_ASOUND_RENDER_LIB": str(_stub_render_lib(tmp_path, stub_body))},
    )

    assert result.returncode == 0, result.stderr
    assert _asound_conf(tmp_path) == good
    assert stderr_event(result.stderr, "audio_hardware_reconcile.asound_render_failed")["preserved_existing"] == "1"
    assert not stderr_events(result.stderr, "audio_hardware_reconcile.asound_rendered")
    assert list(tmp_path.glob("asound.conf.*")) == []


def test_an_asound_conf_that_cannot_be_published_fails_the_pass_without_restarting(
    tmp_path: Path,
) -> None:
    """The changed record still earns its mixer restart, and nothing restarts
    against an asound.conf that names the previous DAC."""
    good = "GOOD LIVE ASOUND.CONF\n"
    real_replace = os.replace

    def _refuse_the_asound_publish(src, dst, *args: Any, **kwargs: Any):
        if str(dst) == str(tmp_path / "asound.conf"):
            raise OSError(errno.EROFS, os.strerror(errno.EROFS))
        return real_replace(src, dst, *args, **kwargs)

    result = _run_reconcile(
        tmp_path,
        DAC8X_AND_APPLE_LISTING,
        "--reason",
        "test",
        initial_asound=good,
        patches={"jasper.audio_hardware.reconcile.os.replace": _refuse_the_asound_publish},
    )

    assert result.returncode == 78, result.stderr
    assert stderr_event(
        result.stderr, "audio_hardware_reconcile.asound_render_failed"
    )["stage"] == "asound_conf"
    assert _asound_conf(tmp_path) == good
    assert list(tmp_path.glob("asound.conf.*")) == []
    commands = _systemctl_log(tmp_path)
    assert "--no-block restart jasper-dac-init.service" in commands, commands
    _assert_omits(
        commands,
        "restart jasper-outputd.service",
        "stop jasper-voice.service",
    )


def _override_store(tmp_path: Path, **values: str) -> dict[str, str]:
    store = tmp_path / "audio_runtime_overrides.json"
    store.write_text(
        json.dumps({
            "kind": "jts_audio_runtime_overrides",
            "schema_version": 1,
            "overrides": {
                key: {"value": value, "reason": "test invalid staged outputd env"}
                for key, value in values.items()
            },
        }),
        encoding="utf-8",
    )
    return {"JASPER_AUDIO_RUNTIME_OVERRIDES_PATH": str(store)}


_LIVE_ACTIVE_LANE = _env_text({
    "BACKEND": "alsa", "CONTENT_PCM": "outputd_active_content_capture", "ACTIVE_CHANNELS": "8", "ACTIVE_LANE": "1",
    "DAC_BUFFER_FRAMES": "256"})


@pytest.mark.parametrize(
    ("listing", "prior", "patches"),
    [
        # 200 frames is smaller than two ring slots.
        pytest.param(INNOMAKER_LISTING, _LIVE_ACTIVE_LANE, None, id="over-a-live-active-lane"),
        pytest.param(APPLE_LISTING, _env_text(_lane("S24_3LE")), None, id="over-ordinary-stereo"),
        pytest.param(APPLE_LISTING, _env_text(_lane("S24_3LE")), {"jasper.route.observe.validate_outputd_env": _GONE},
                     id="validator-died"),
    ],
)
def test_a_refused_outputd_candidate_leaves_every_service_running(
    tmp_path: Path, listing: str, prior: str, patches
):
    """Only the mixer pin that the changed record earned restarts. The unproved
    stamp precedes every early exit, not just convergence."""
    graph = _graph(2, _ROLES[listing]["dac"][0])(tmp_path)
    result = _run_reconcile(
        tmp_path, listing, "--reason", "test", initial_outputd_env=prior, patches=patches,
        extra_env={**graph, **_override_store(tmp_path, JASPER_OUTPUTD_DAC_BUFFER_FRAMES="200")},
    )

    assert result.returncode == 78, result.stderr
    assert _outputd_env(tmp_path) == prior
    assert not (tmp_path / "asound.conf").exists()
    assert _systemctl_log(tmp_path).splitlines() == PIN_RESTART[1:]
    assert (tmp_path / "reconcile.degraded").exists() is bool(patches)
    invalid = stderr_event(result.stderr, "audio_hardware_reconcile.outputd_env_invalid")
    assert (invalid["preserved"], invalid["outputd_env"]) == ("1", str(tmp_path / "outputd.env"))
    if not patches:
        # The candidate is deleted on exit, so the reported origin is the
        # override store, never the candidate's own path.
        for origin in ("outputd.env", "audio_runtime_overrides.json"):
            assert _log_token(str(tmp_path / origin)) in invalid["detail"]
        assert "outputd.env.candidate" not in invalid["detail"]
    rejected = stderr_event(result.stderr, "audio_hardware_reconcile.outputd_candidate_rejected")
    assert (rejected["action"], rejected["services"]) == ("preserve_runtime_env", "unchanged")
    assert result.converge_calls == []
    assert read_topology_fingerprint_stamp(
        statefile_unproved_stamp_path(Path(graph["JASPER_CAMILLA_STATEFILE"]))
    ) == topology_fingerprint_stamp(load_output_topology_strict(graph["JASPER_OUTPUT_TOPOLOGY_PATH"]))


# --- per-box shm-ring conf.d render -------------------------------------------
#
# The rule: the reconciler renders the ring conf.d slot period ONLY from the
# active DAC profile's DECLARED LatencyFloor. No declared floor — and any
# unrecognized DAC — leaves the SHIPPED conf.d genuinely untouched (byte AND
# mtime), so that box keeps its current coupling.


def _staged_ring_conf(tmp_path: Path) -> Path:
    conf = tmp_path / "60-jts-ring.conf"
    conf.write_bytes(SHIPPED_RING_CONF.read_bytes())
    return conf


def _drifted_ring_conf(tmp_path: Path, period_frames: int = 1024) -> Path:
    """The shipped conf.d with its period drifted off the transport slot."""
    conf = _staged_ring_conf(tmp_path)
    conf.write_text(
        conf.read_text(encoding="utf-8").replace(
            f"period_frames {RING_SLOT_FRAMES}", f"period_frames {period_frames}"
        ),
        encoding="utf-8",
    )
    return conf


def _render_ring_conf(conf: Path, topology: Path | None = None) -> dict[str, str]:
    """The renderer the reconciler itself calls, over the same two inputs."""

    return ring_conf_wire_report(
        profile_id="hifiberry_dac8x",
        conf_d=str(conf),
        output_topology=str(topology) if topology is not None else None,
    )


@pytest.fixture
def declare_slot_floor(monkeypatch):
    """Declare a synthetic LatencyFloor for hifiberry_dac8x and nothing else."""

    def _declare() -> None:
        from jasper.output.dac import LatencyFloor

        floor = LatencyFloor(outputd_dac_buffer_frames=8 * RING_SLOT_FRAMES)
        monkeypatch.setattr(
            "jasper.route.ring_assets.latency_floor_for",
            lambda profile_id: floor if profile_id == "hifiberry_dac8x" else None,
        )

    return _declare


@pytest.mark.parametrize("listing", [APPLE_LISTING, DAC8X_STUDIO_LISTING, DAC8X_AND_APPLE_LISTING, ""],
                         ids=["apple", "dac8x-studio", "dac8x", "no-dac"])
def test_reconcile_preserves_a_ring_conf_that_needs_no_render(tmp_path: Path, listing: str):
    conf = _staged_ring_conf(tmp_path)
    before = (conf.read_bytes(), conf.stat().st_mtime_ns)

    result = _run_reconcile(tmp_path, listing, "--reason", "test", extra_env={"JASPER_RING_CONF_D": str(conf)})

    assert result.returncode == 0, result.stderr
    fields = stderr_event(result.stderr, "audio_hardware_reconcile.ring_conf")
    fields.pop("ring_conf", None)
    assert fields == {"pass_reason": "test"} | ({
        "result": "unchanged", "reason": "none", "output_dac_id": _ROLES[listing]["dac"][0], "topology": "loaded",
        "period_frames": "128", "previous_period_frames": "128", "sample_format": "S32_LE",
        "ring_a_channels": "2", "ring_b_channels": "2", "ring_active_channels": "2",
    } if listing else {"result": "skipped", "reason": "dac_unrecognized"})
    assert (conf.read_bytes(), conf.stat().st_mtime_ns) == before


def test_a_ring_render_that_cannot_be_right_leaves_the_conf_alone(tmp_path: Path, declare_slot_floor) -> None:
    """The ring transport carries only the slot period, and a torn conf is
    reported, never filled in."""
    declare_slot_floor()
    conf = _staged_ring_conf(tmp_path)
    shipped = conf.read_bytes()
    with pytest.raises(ValueError):
        ring_conf.render_ring_conf_wire(
            RingWire(sample_format="S16_LE", ring_a_channels=2, ring_b_channels=2,
                     period_frames=2 * RING_SLOT_FRAMES), conf_d=str(conf))
    assert conf.read_bytes() == shipped

    conf.write_text("pcm.jts_ring_capture { type jts_ring }\n", encoding="utf-8")
    with pytest.raises(ValueError):
        _render_ring_conf(conf)
    assert conf.read_text(encoding="utf-8") == "pcm.jts_ring_capture { type jts_ring }\n"


@pytest.mark.parametrize(
    ("topology_json", "expected"),
    [
        # An absent file is a loaded empty draft: "not configured yet" is a
        # ring-eligible shape, not an unreadable one.
        pytest.param(None, "loaded", id="no-topology-argument"),
        # Fail-safe direction for a RENDERER: a topology it cannot read never
        # moves the conf.d off what the box is already running.
        pytest.param("{not json", "topology_unreadable", id="corrupt-topology"),
        pytest.param("<stereo>", "loaded", id="readable-topology"),
    ],
)
def test_ring_render_reports_the_wire_and_the_topology_it_resolved(
    tmp_path: Path, declare_slot_floor, topology_json: str | None, expected: str
) -> None:
    """Reconcile runs on every boot and udev event, so a converged box stops
    writing: the second render moves neither the bytes nor the mtime."""
    conf = _drifted_ring_conf(tmp_path)
    declare_slot_floor()
    topology_path: Path | None = None
    if topology_json is not None:
        topology_path = tmp_path / "output_topology.json"
        topology_path.write_text(
            topology_json.replace("<stereo>", json.dumps(_full_range_stereo().to_dict())), encoding="utf-8")

    rendered = _render_ring_conf(conf, topology_path)
    settled = (conf.read_bytes(), conf.stat().st_mtime_ns)
    again = _render_ring_conf(conf, topology_path)

    assert rendered == {
        "result": "rendered", "conf": str(conf), "topology": expected,
        "period_frames": str(RING_SLOT_FRAMES), "previous_period_frames": "1024", "sample_format": "S32_LE",
        "ring_a_channels": "2", "ring_b_channels": "2", "ring_active_channels": "2",
    }
    assert again == rendered | {"result": "unchanged", "previous_period_frames": str(RING_SLOT_FRAMES)}
    assert (conf.read_bytes(), conf.stat().st_mtime_ns) == settled
    # EVERY ring PCM the conf.d defines converges onto the one slot period.
    assert conf.read_text(encoding="utf-8").count(
        f"    period_frames {RING_SLOT_FRAMES}") == len(ring_conf.RING_CONF_PCMS)
    for pcm in (ring_conf.RING_A_CONF_PCM, ring_conf.RING_B_CONF_PCM):
        assert (ring_conf.ring_conf_format(pcm, str(conf)), ring_conf.ring_conf_channels(pcm, str(conf))) == ("S32_LE", 2)


# --- the flat cutover render --------------------------------------------------
#
# The startup graph is width-matched to the SAVED output topology, so it goes
# stale whenever the layout changes. The two paths that change it — the
# /sound/ topology save and jasper-output-topology-reset — run inside
# jasper-web's sandbox, which has no /etc/camilladsp write path
# (WS1-deliberate). Both kick THIS reconciler, which runs as root.


def _cutover_env(tmp_path: Path) -> dict[str, str]:
    conf_dir = tmp_path / "camilladsp"
    conf_dir.mkdir(exist_ok=True)
    return {
        "JASPER_CAMILLA_CONF_DIR": str(conf_dir),
        "PYTHONPATH": str(ROOT),
    }


def test_the_flat_cutover_follows_the_saved_layout(tmp_path: Path):
    """No layout yet seeds the golden graph, which authorizes no playback. A
    mono layout claims output 0, so channel 1 is muted; the next pass moves
    neither bytes nor mtime. A corrupt layout must FAIL the render: an unmuted
    graph over the good one is the harm."""
    topology = tmp_path / "output_topology.json"
    cutover = tmp_path / "camilladsp" / "outputd-cutover.yml"
    mono = json.dumps(saved_layout(
        saved_group("mono"), hardware=saved_hardware("innomaker_hifi_amp_pro", card_id="sndrpimerusamp")))
    seen = []
    for layout in (None, mono, mono, "{not json"):
        if layout is not None:
            topology.write_text(layout, encoding="utf-8")
        result = _run_reconcile(tmp_path, INNOMAKER_LISTING, "--reason", "test", extra_env=_cutover_env(tmp_path))
        assert result.returncode == 0, result.stderr
        event = stderr_event(result.stderr, "audio_hardware_reconcile.flat_cutover")
        seen.append((event["result"], event.get("changed"), b"as_out1_commission_mute" in cutover.read_bytes(),
                     cutover.stat().st_mtime_ns))

    assert [row[:3] for row in seen] == [
        ("ok", "yes", False), ("ok", "yes", True), ("ok", "no", True), ("failed", None, True)]
    assert seen[1][3] == seen[2][3] == seen[3][3]
    assert cutover.stat().st_mode & 0o777 == 0o644


# The registry probe that must degrade rather than write a guess.
# Every probe whose failure leaves an owned value UNWRITTEN, with the exit that
# failure produces. The two renderers are deliberately absent: a failed render
# leaves the previous artifact in place and states so on its own event, which
# is why the shell reconciler marked degraded only when the probe could not be
# reached at all.
# --- the DAC-swap edge into the coupling reconciler ---------------------------
#
# udev already reached this script on every controlC* event; the chain stopped
# here. These pin the edge that continues it, and the guard that keeps the two
# reconcilers from kicking each other forever.

@pytest.mark.parametrize(
    ("converge", "degraded"),
    [
        (lambda **_: SimpleNamespace(ok=False, error="statefile refused", statefile_written=False, topology=None,
                                     decision=SimpleNamespace(ok=False, status="parked_muted", reason="stale")), False),
        (_raises(RuntimeError("selector gone")), True),
    ],
    ids=["refused", "died"],
)
def test_a_failed_runtime_convergence_fails_the_pass_and_withholds_the_coupling_kick(
    tmp_path: Path, converge, degraded: bool
):
    """A stale graph must not reach the coupling pass."""
    result = _run_reconcile(tmp_path, INNOMAKER_LISTING, "--reason", "udev", converge=converge)

    assert result.returncode == 1, result.stderr
    assert stderr_event(result.stderr, "audio_hardware_reconcile.complete")["runtime_converge_failed"] == "1"
    left = _left(tmp_path, result)
    assert (left["calls"], left["degraded"]) == (DAC_CHANGED[:-1], degraded)


# --- skipping a pass whose inputs have not moved ---
#
# The stamp and the `--changed` predicate are the shim's, because
# ExecCondition= may not start an interpreter (ADR-0226 rule 2). Each case here
# runs a real pass in-process to bring the box to its converged state, then
# drives the shim over a stand-in pass whose outcome is the variable under
# test - the real convergence writes outside tmp, so it cannot run hermetically
# in a subprocess.


def _fake_proc_asound(tmp_path: Path) -> dict[str, str]:
    root = tmp_path / "proc-asound"
    root.mkdir(exist_ok=True)
    (root / "cards").write_text(" 0 [Loopback]: Loopback\n", encoding="utf-8")
    (root / "pcm").write_text("00-00: Loopback : playback 1\n", encoding="utf-8")
    return {"JASPER_PROC_ASOUND": str(root)}


def _stub_pass(
    tmp_path: Path, name: str = "clean", *, body: str = "", rc: int = 0
) -> dict[str, str]:
    """A stand-in for the Python pass, so the shim's own stamp contract can be
    driven through each outcome the real pass can reach."""
    stub = _script(tmp_path, f"stub-pass-{name}", f"{body}\nexit {rc}\n")
    return {"JASPER_OUTPUT_HARDWARE_PYTHON": str(stub)}


def test_a_failed_outputd_retry_leaves_no_successful_reconcile_stamp(tmp_path):
    common = {**_fake_proc_asound(tmp_path), **_cutover_env(tmp_path)}
    converged = _run_reconcile(
        tmp_path, APPLE_LISTING, "--reason", "converge", extra_env=common
    )
    assert converged.returncode == 0, converged.stderr
    boot_config = (tmp_path / "config.txt").read_text(encoding="utf-8")
    park = tmp_path / "outputd.park"
    park.write_text("old\n")
    failing_systemctl = _script(
        tmp_path,
        "failing-reset-systemctl",
        'printf \'%s\\n\' "$*" >> "$JASPER_SYSTEMCTL_LOG"\n'
        '[[ "$*" != "reset-failed jasper-outputd.service" ]]\n',
    )

    result = _run_shim(
        tmp_path,
        APPLE_LISTING,
        "--reason",
        "retry-fails",
        initial_boot_config=boot_config,
        extra_env={
            **common,
            **_stub_pass(tmp_path, "retry-fails"),
            "JASPER_OUTPUTD_RECONCILE_PARK_STATE": str(park),
            "JASPER_SYSTEMCTL": str(failing_systemctl),
        },
    )

    assert result.returncode != 0
    assert park.exists()
    assert not (tmp_path / "reconcile.stamp").exists()


# mode -> (stub kwargs, expected rc, stamp written, stamp_skipped reason)
_STUB_MODES: dict[str, tuple[dict[str, Any], int, bool, str | None]] = {
    "clean": ({}, 0, True, None),
    "first-pass": ({"body": 'cp "$JASPER_SAVED_INPUTS" "${JASPER_OUTPUT_HARDWARE_STATE_PATH%/*}/reconcile.inputs"'}, 0, False, "inputs_changed"),
    "invalid-list": ({}, 0, False, "inputs_changed"),
    "print-env": ({}, 0, False, None),
    "pass-fails": ({"rc": 78}, 78, False, None),
    "card-moves-mid-pass": (
        {
            "body": (
                "printf ' 9 [Late]: USB-Audio - Late arrival\\n'"
                ' >> "$JASPER_PROC_ASOUND/cards"'
            )
        },
        0,
        False,
        "hardware_moved_mid_pass",
    ),
    "probe-unavailable": (
        {"body": ': > "${JASPER_OUTPUT_HARDWARE_STATE_PATH%/*}/reconcile.degraded"'},
        0,
        False,
        "probe_unavailable",
    ),
}


def _toggle(path: Path) -> None:
    path.unlink() if path.exists() else path.touch()


def _rewrite_inputs(change):
    def move(tmp_path: Path) -> None:
        manifest = tmp_path / "reconcile.inputs"
        manifest.write_text(change(manifest.read_text()), encoding="utf-8")
    return move


# What moves between the stamped pass and the check.
_MOVED_INPUTS = {
    "cards": lambda tmp: (tmp / "proc-asound" / "cards").write_text(" 1 [Dongle]: USB-Audio - Apple USB-C\n"),
    "topology": lambda tmp: (tmp / "output_topology.json").write_text("{}\n"),
    "management-transport": lambda tmp: _toggle(tmp / "management-transport.ok"),
    "missing-list": lambda tmp: (tmp / "reconcile.inputs").unlink(),
    "malformed-list": _rewrite_inputs(lambda _: "not a path list\n"),
    "stale-list": _rewrite_inputs(lambda text: text.replace("V1", "V0", 1)),
    "code": lambda tmp: (tmp / "reconcile.py").write_text("new code\n"),
    "build": lambda tmp: (tmp / "build.txt").write_text("new build\n"),
    # A mid-install --print-env leaves the marker and the older stamp.
    "degraded": lambda tmp: (tmp / "reconcile.degraded").touch(),
}


@pytest.mark.parametrize(
    ("mode", "mutate", "expected_rc"),
    [
        pytest.param("clean", None, 1, id="unchanged-skips"),
        pytest.param("clean", "cards", 0, id="card-set-moved-runs"),
        pytest.param("clean", "topology", 0, id="input-file-moved-runs"),
        pytest.param("clean", "management-transport", 0, id="management-marker-moved-runs"),
        pytest.param("clean", "missing-list", 0, id="missing-list-runs"),
        pytest.param("clean", "malformed-list", 0, id="malformed-list-runs"),
        pytest.param("clean", "stale-list", 0, id="stale-list-runs"),
        pytest.param("clean", "override", 0, id="path-override-runs"),
        pytest.param("clean", "code", 0, id="new-code-runs"),
        pytest.param("clean", "build", 0, id="new-build-runs"),
        pytest.param("clean", "degraded", 0, id="degraded-marker-runs"),
        pytest.param("first-pass", None, 0, id="first-list-needs-hardware-snapshot"),
        pytest.param("invalid-list", None, 0, id="invalid-prior-list-cannot-stamp"),
        pytest.param("print-env", None, 0, id="print-env-leaves-no-stamp"),
        pytest.param("pass-fails", None, 0, id="failed-pass-left-no-stamp"),
        pytest.param("card-moves-mid-pass", None, 0, id="mid-pass-hotplug-no-stamp"),
        pytest.param("probe-unavailable", None, 0, id="probe-unavailable-no-stamp"),
    ],
)
def test_changed_check_skips_only_after_a_successful_pass_over_the_same_inputs(
    tmp_path: Path, mode: str, mutate: str | None, expected_rc: int
) -> None:
    """ExecCondition uses exit 0 to run the unit and exit 1 to skip it."""
    common = {**_fake_proc_asound(tmp_path), **_cutover_env(tmp_path)}
    code = tmp_path / "reconcile.py"
    build = tmp_path / "build.txt"
    code.write_text("old code\n", encoding="utf-8")
    build.write_text("old build\n", encoding="utf-8")
    converged = _run_reconcile(
        tmp_path, APPLE_LISTING, "--reason", "converge", extra_env=common,
        patches={
            "jasper.audio_hardware.reconcile_inputs.__file__": str(tmp_path / "reconcile_inputs.py"),
            "jasper.audio_hardware.reconcile_inputs.BUILD_MANIFEST_FILE": build,
        },
    )
    assert converged.returncode == 0, converged.stderr
    boot_config = (tmp_path / "config.txt").read_text(encoding="utf-8")

    manifest = tmp_path / "reconcile.inputs"
    assert manifest.is_file()
    if mode == "first-pass":
        saved = tmp_path / "saved.inputs"
        manifest.rename(saved)
        common["JASPER_SAVED_INPUTS"] = str(saved)
    elif mode == "invalid-list":
        manifest.write_text(manifest.read_text() + "input\t-\trelative", encoding="utf-8")
    stub_kwargs, seed_rc, stamped, skip_reason = _STUB_MODES[mode]
    stub_env = _stub_pass(tmp_path, mode, **stub_kwargs)
    seed = _run_shim(
        tmp_path,
        APPLE_LISTING,
        "--reason",
        "seed",
        *([f"--{mode}"] if mode == "print-env" else []),
        initial_boot_config=boot_config,
        extra_env={**common, **stub_env},
    )
    assert seed.returncode == seed_rc, seed.stderr
    assert (tmp_path / "reconcile.stamp").exists() is stamped, seed.stderr
    if skip_reason is not None:
        assert stderr_event(
            seed.stderr, "audio_hardware_reconcile.stamp_skipped"
        )["reason"] == skip_reason

    if mutate == "override":
        common["JASPER_OUTPUT_TOPOLOGY_PATH"] = str(tmp_path / "other-topology.json")
    elif mutate is not None:
        _MOVED_INPUTS[mutate](tmp_path)

    launched = tmp_path / "check-launched"
    check_stub = _stub_pass(tmp_path, "changed", body=f'touch "{launched}"', rc=99)
    issued_before = len(_systemctl_log(tmp_path).splitlines())
    check = _run_shim(
        tmp_path,
        APPLE_LISTING,
        "--reason",
        "unit-start",
        "--changed",
        # A pass may rewrite the boot config; _reconcile_env would otherwise
        # reset it under the check and manufacture a change.
        initial_boot_config=boot_config,
        extra_env={**common, **check_stub},
    )
    assert not launched.exists()
    assert check.returncode == expected_rc, check.stderr
    verdict = "skipped" if expected_rc == 1 else "changed"
    assert stderr_event(check.stderr, f"audio_hardware_reconcile.{verdict}")
    # The check decides; it never reconciles.
    assert _systemctl_log(tmp_path).splitlines()[issued_before:] == []
    assert not stderr_events(check.stderr, "audio_hardware_reconcile.complete")
    if mode == "first-pass":
        settled = _run_shim(
            tmp_path, APPLE_LISTING, initial_boot_config=boot_config,
            extra_env={**common, **_stub_pass(tmp_path)},
        )
        assert settled.returncode == 0
        assert (tmp_path / "reconcile.stamp").is_file()
        assert _run_shim(
            tmp_path, APPLE_LISTING, "--changed", initial_boot_config=boot_config,
            extra_env={**common, **check_stub},
        ).returncode == 1
        assert not launched.exists()


