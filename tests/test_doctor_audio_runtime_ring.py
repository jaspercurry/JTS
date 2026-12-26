# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the jasper-doctor shared-memory-ring checks."""

import fcntl
import json
import os
import struct
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from jasper.active_speaker.camilla_yaml.emit_parked import emit_active_speaker_parked_config
from jasper.camilla.config_contract import ACTIVE_OUTPUTD_PLAYBACK_DEVICE
from jasper.cli.doctor import _evidence, audio_runtime_ring
from jasper.cli.doctor._evidence import evidence
from jasper.cli.doctor.audio_runtime_ring import (
    REASON_RECONCILE_IN_FLIGHT,
    REASON_RING_ASSET_MISSING,
    REASON_RING_CONF_INDETERMINATE,
    REASON_RING_CONF_PERIOD_OFF_SLOT,
    REASON_RING_HEADER_ABSENT,
    REASON_RING_HEADER_CONF_MISMATCH,
    REASON_RING_IOPLUG_UNOPENABLE,
    REASON_RING_OPEN_PROBE_SKIPPED,
    REASON_RING_PATH_LAGS_MARKER,
    REASON_RING_READER_NO_LIVE_RING,
    REASON_RING_READER_STALL_DROPS,
    REASON_RING_READER_STALLED,
    REASON_RING_SLOTS_ENV_CONF_MISMATCH,
    REASON_RING_SLOTS_ENV_INVALID,
    REASON_SPLIT_BONDED_RETURN_RING,
    REASON_SPLIT_ENDS_DISAGREE,
    REASON_SPLIT_GRAPH_UNREADABLE,
    REASON_SPLIT_PARKED,
    REASON_SPLIT_RING_UNFED,
    check_content_transport_coherence,
    check_ring_geometry_coherence,
    check_ring_platform_assets,
    check_ring_reader_stall,
    requires_roleful_graph,
)
from jasper.control.transport_eligibility import ACTIVE_ENDPOINT_REMEDY, SAVED_DAC_NOT_ATTACHED_REMEDY
from jasper.fanin.coupling import (
    DEFAULT_OUTPUTD_ACTIVE_RING_PATH,
    RING_ACTIVE_PLAYBACK_DEVICE,
    RING_PLAYBACK_DEVICE,
)
from jasper.grouping.snapfifo import SNAPFIFO
from jasper.output import topology_store as output_topology
from jasper.output.topology import OutputTopologyError
from jasper.output.topology_store import save_output_topology
from jasper.route import coupling as coupling_reconcile
from jasper.route import ring_assets
from jasper.route.grouping_ring import GROUPING_RING_PCM
from tests.output_topology_fixtures import saved_group, saved_hardware, saved_topology

from ._doctor_audio_runtime_fixtures import _fanin_status_payload, _patch_status_reader, _seed_units
from .active_speaker_fixtures import (
    PASSIVE_ONLY_DAC_ID,
    PASSIVE_ONLY_DAC_LABEL,
    _active_topology,
    passive_stereo_output_topology,
    register_passive_only_dac,
)
from .doctor_test_support import record_active_dac
from .test_ring_header import _ring

SHIPPED_CONF = Path(__file__).resolve().parents[1] / "deploy" / "alsa" / "conf.d" / "60-jts-ring.conf"


# --- the geometry of Ring A: fan-in's env, the conf.d and the file on disk ----------------------

SLOTS_8 = "JASPER_FANIN_RING_SLOTS=8\n"
RING = {"channels": 2, "sample_format": 1, "period_frames": 128, "n_slots": 4}


@pytest.mark.parametrize(("fanin_env", "base_env", "conf_period", "header", "status", "reason"), [
    ("", "", 128, RING, "ok", ""),
    # fan-in is restarting: the next writer creates a ring that fits.
    ("", "", 128, None, "ok", REASON_RING_HEADER_ABSENT),
    # Named before the ring file that disagrees: the file is right.
    ("", "", 1024, RING, "fail", REASON_RING_CONF_PERIOD_OFF_SLOT),
    ("", "", "x", RING, "warn", REASON_RING_CONF_INDETERMINATE),
    # The ioplug refuses to attach to a ring that differs on any axis. The
    # conf.d declares no rate, so there is no row for it.
    *(("", "", 128, {**RING, axis: other}, "fail", REASON_RING_HEADER_CONF_MISMATCH) for axis, other in (
        ("sample_format", 2), ("channels", 6), ("n_slots", 8), ("period_frames", 256))),
    (SLOTS_8, "", 128, None, "fail", REASON_RING_SLOTS_ENV_CONF_MISMATCH),
    (SLOTS_8, "", 128, {**RING, "n_slots": 8}, "fail", REASON_RING_SLOTS_ENV_CONF_MISMATCH),
    # jasper.env still decides the next start of fan-in, unless fanin.env does.
    ("", SLOTS_8, 128, {**RING, "n_slots": 8}, "fail", REASON_RING_SLOTS_ENV_CONF_MISMATCH),
    ("JASPER_FANIN_RING_SLOTS=4\n", SLOTS_8, 128, RING, "ok", ""),
    ("JASPER_FANIN_RING_SLOTS=99\n", "", 128, None, "fail", REASON_RING_SLOTS_ENV_INVALID),
])
def test_ring_geometry_coherence_verdicts(
    monkeypatch, tmp_path, fanin_env, base_env, conf_period, header, status, reason,
):
    paths = {name: tmp_path / name for name in ("fanin.env", "jasper.env", "ring.conf", "program.ring")}
    paths["fanin.env"].write_text(fanin_env)
    paths["jasper.env"].write_text(base_env)
    paths["ring.conf"].write_text("".join(
        f"pcm.{pcm} {{\n    period_frames {conf_period}\n    n_slots {slots}\n}}\n"
        for pcm, slots in (("jts_ring_capture", 4), ("jts_ring_playback", 2))))
    if header is not None:
        words = (0x4A52_494E, 1, 48000, *(header[key] for key in ("channels", "sample_format", "period_frames", "n_slots")))
        paths["program.ring"].write_bytes(struct.pack("<7I", *words).ljust(384, b"\0"))
    for target, name in (
            ("jasper.route.ring_assets.RING_CONF_D", "ring.conf"),
            ("jasper.cli.doctor.audio_runtime_ring._JTS_RING_CONF_D", "ring.conf"),
            ("jasper.route.ring_assets.RING_A_PROGRAM_FILE", "program.ring"),
            ("jasper.platform.env_load.FANIN_ENV_PATH", "fanin.env"),
            ("jasper.route.ring_readiness.FANIN_ENV_PATH", "fanin.env"),
            ("jasper.route.ring_readiness.BASE_ENV_PATH", "jasper.env")):
        monkeypatch.setattr(target, str(paths[name]))

    result = check_ring_geometry_coherence()
    assert (result.status, result.reason) == (status, reason), result.detail


# --- the ring platform: the plugin, the conf.d and the shared-memory directory -------------------


class _Platform:
    """All three assets, and an ALSA whose open creates a missing ring as the ioplug does."""

    def __init__(self, tmp_path: Path) -> None:
        self.so = tmp_path / ring_assets.RING_IOPLUG_SO
        self.so.write_bytes(b"\x7fELF")
        self.conf = tmp_path / "60-jts-ring.conf"
        self.conf.write_bytes(SHIPPED_CONF.read_bytes())
        self.shm = tmp_path / "jts-ring"
        self.shm.mkdir()
        self.commands: list[list[str]] = []
        self.answer: SimpleNamespace | Exception = SimpleNamespace(returncode=0, stdout="", stderr="")

    def ring(self, pcm: str) -> Path:
        return self.shm / {"jts_ring_capture": "program.ring", "jts_ring_playback": "content.ring",
                           "jts_ring_active_playback": "active-content.ring"}[pcm]

    def run(self, command, timeout=5.0):
        self.commands.append(command)
        self.ring(command[command.index("-D") + 1]).touch()
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer

    @property
    def opened(self) -> list[str]:
        return [command[2] for command in self.commands]


@pytest.fixture
def platform(monkeypatch, tmp_path) -> _Platform:
    """fan-in is stopped, so the check may open the rings."""
    fake = _Platform(tmp_path)
    monkeypatch.setattr(audio_runtime_ring, "_JTS_RING_ALSA_PLUGIN_DIR", str(tmp_path))
    monkeypatch.setattr(audio_runtime_ring, "_JTS_RING_CONF_D", str(fake.conf))
    monkeypatch.setattr(audio_runtime_ring, "_JTS_RING_SHM_DIR", str(fake.shm))
    monkeypatch.setattr(audio_runtime_ring.shutil, "which", lambda tool: f"/usr/bin/{tool}")
    monkeypatch.setattr(audio_runtime_ring, "run", fake.run)
    _seed_units(active="inactive")
    return fake


def _asset_verdict() -> tuple[str, str]:
    result = check_ring_platform_assets()
    return result.status, result.reason


def test_each_stopped_ring_is_opened_with_the_wire_that_its_conf_declares(platform):
    """The ioplug offers exactly what the conf.d on this box says."""
    playback = "n_slots 2\n    format S32_LE\n"
    assert playback in platform.conf.read_text()
    platform.conf.write_text(platform.conf.read_text().replace(playback, "n_slots 2\n    format S16_LE\n    channels 6\n", 1))

    assert _asset_verdict() == ("ok", "")

    wires = {"jts_ring_capture": ("arecord", "2", "S32_LE", "/dev/null"),
             "jts_ring_playback": ("aplay", "6", "S16_LE", "/dev/zero"),
             "jts_ring_active_playback": ("aplay", "2", "S32_LE", "/dev/zero")}
    assert platform.commands == [
        [tool, "-D", pcm, "-c", channels, "-r", "48000", "-f", sample_format, "-s", audio_runtime_ring.PROBE_FRAMES, sink]
        for pcm, (tool, channels, sample_format, sink) in wires.items()]
    # A ring that the probe leaves behind refuses the next arm.
    assert os.listdir(platform.shm) == []


@pytest.mark.parametrize(("answer", "tool", "no_block", "opened"), [
    # Present on disk, but ALSA cannot load it: wrong architecture, no -DPIC.
    (SimpleNamespace(returncode=1, stdout="", stderr="Unknown PCM"), True, False, 3),
    (subprocess.TimeoutExpired("aplay", 4.0), True, False, 3),
    (None, False, False, 0),
    (None, True, True, 0),
], ids=["open-fails", "open-hangs", "no-tool", "no-block"])
def test_a_plugin_that_alsa_cannot_open_is_a_hard_fail(monkeypatch, platform, answer, tool, no_block, opened):
    platform.answer = answer or platform.answer
    if not tool:
        monkeypatch.setattr(audio_runtime_ring.shutil, "which", lambda _tool: None)
    if no_block:
        platform.conf.write_text(platform.conf.read_text().replace("pcm.jts", "pcm.other"))
    result = check_ring_platform_assets()
    assert (result.status, result.reason) == ("fail", REASON_RING_IOPLUG_UNOPENABLE)
    # The error of ALSA is the evidence.
    assert (getattr(answer, "stderr", None) or "") in result.detail
    assert len(platform.commands) == opened
    assert os.listdir(platform.shm) == []


def test_a_ring_that_may_carry_audio_is_never_opened(platform):
    live = platform.ring("jts_ring_capture")
    live.write_bytes(b"live")
    assert _asset_verdict() == ("ok", "")
    assert platform.opened == ["jts_ring_playback", "jts_ring_active_playback"]
    # The ring can also appear between the check and the open.
    audio_runtime_ring._jts_ring_pcm_resolves("jts_ring_capture", "arecord")
    assert live.read_bytes() == b"live"


def test_a_running_fanin_is_never_probed(platform):
    evidence.reset()
    _seed_units(active="active")
    assert _asset_verdict() == ("ok", REASON_RING_OPEN_PROBE_SKIPPED)
    assert platform.commands == []


@pytest.mark.parametrize("missing", ["so", "conf", "shm"])
def test_any_missing_asset_is_a_hard_fail(platform, missing):
    """The ring is the only transport (ADR-0100)."""
    path = getattr(platform, missing)
    path.rename(path.with_name("gone"))
    assert _asset_verdict() == ("fail", REASON_RING_ASSET_MISSING)
    assert platform.commands == []


# --- a stalled reader: the header of the ring, or fan-in's STATUS when there is none -----------------


DRAINING = {"slots": 8, "occupancy": 2, "published": 123456, "full_waits": 0, "stuck_reader_drops": 0,
            "drop_no_reader": 0, "stall_active": False, "last_stall_ms": 0}
#: The episode is over; the counters stand until fan-in restarts.
RECOVERED = {**DRAINING, "stuck_reader_drops": 375, "last_stall_ms": 4200}
STALLED = {**RECOVERED, "occupancy": 8, "full_waits": 32, "stall_active": True}


@pytest.fixture
def stall_verdict(monkeypatch, tmp_path):
    """The verdict on Ring A alone. A header is written; fan-in answers ``status`` or refuses."""
    for attribute in ("RING_A_PROGRAM_FILE", "RING_B_CONTENT_FILE", "RING_ACTIVE_CONTENT_FILE"):
        monkeypatch.setattr(ring_assets, attribute, str(tmp_path / f"absent-{attribute}"))

    def refused(path, *, timeout):
        raise OSError("connection refused")

    def verdict(header: dict | None, status: dict | None) -> tuple[str, str]:
        if header is not None:
            monkeypatch.setattr(ring_assets, "RING_A_PROGRAM_FILE", _ring(tmp_path, **header))
        if status is None:
            monkeypatch.setattr(_evidence, "read_status_socket", refused)
        else:
            payload = json.loads(_fanin_status_payload())
            payload["output"]["ring"] = {"path": "/dev/shm/jts-ring/program.ring", **status}
            _patch_status_reader(monkeypatch, json.dumps(payload).encode())
        result = check_ring_reader_stall()
        return result.status, result.reason

    return verdict


def test_the_header_of_ring_a_decides_when_it_can(stall_verdict):
    now = time.monotonic_ns()
    header = {"writer_pid": 1, "reader_pid": 2, "writer_hb": now - 5_000_000, "reader_hb": max(now - 3_000_000_000, 1)}
    assert stall_verdict(header, DRAINING) == ("warn", REASON_RING_READER_STALLED)


@pytest.mark.parametrize("header", [None, {}, {"magic": 0}], ids=["absent", "idle", "unreadable"])
@pytest.mark.parametrize(("ring_status", "expected"), [
    (STALLED, ("warn", REASON_RING_READER_STALLED)),
    (RECOVERED, ("ok", REASON_RING_READER_STALL_DROPS)),
    (None, ("skipped", REASON_RING_READER_NO_LIVE_RING)),
], ids=["stalled", "recovered", "no-status"])
def test_fanin_answers_for_a_ring_a_without_a_live_header(stall_verdict, header, ring_status, expected):
    """Issue #1524."""
    assert stall_verdict(header, ring_status) == expected


# --- fan-in -> CamillaDSP -> outputd: a crossed end is silent while every daemon is healthy ----------


def _graph(capture: str, playback: str) -> str:
    return f"devices:\n  samplerate: 48000\n  capture:\n{capture}  playback:\n{playback}filters:\n"


def _alsa(device: str, channels: int = 2) -> str:
    return f"    type: Alsa\n    channels: {channels}\n    device: {device}\n"


def _file(kind: str, path: str) -> str:
    return f"    type: {kind}\n    channels: 2\n    filename: {path}\n"


RING_A, ALOOP_TAP = _alsa("jts_ring_capture"), _alsa("plug:jasper_capture")
GROUPING_RING = _alsa(GROUPING_RING_PCM)
RING_B, ACTIVE_RING = _alsa(RING_PLAYBACK_DEVICE), _alsa(RING_ACTIVE_PLAYBACK_DEVICE)
RETIRED_LANE = _alsa(ACTIVE_OUTPUTD_PLAYBACK_DEVICE)
SNAPFIFO_SINK, BAKE = _file("File", SNAPFIFO), _file("File", "/dev/null")
PARKED = emit_active_speaker_parked_config(output_count=3)

ACTIVE_PATH = f"JASPER_OUTPUTD_SHM_RING_PATH={DEFAULT_OUTPUTD_ACTIVE_RING_PATH}\n"
#: The two keys that the hardware reconciler writes together on an armed active box.
ARMED = "JASPER_OUTPUTD_RING_ACTIVE_ENDPOINT=1\n" + ACTIVE_PATH


@pytest.fixture
def box(monkeypatch, tmp_path):
    """Writes both statefiles and both env layers, and returns the verdict."""
    lock = tmp_path / "entry.lock"
    monkeypatch.setattr(coupling_reconcile, "ENTRY_LOCK_PATH", str(lock))

    def verdict(primary: str | None, *, crossover: str = _graph(RING_A, BAKE), env="", member=False, bonded=False):
        """``primary=None`` names a config that is gone; ``member`` is the marker of the grouping env."""
        for name, text in (("outputd.env", env), ("grouping.env", "JASPER_OUTPUTD_DAC_CONTENT_LANE=1\n" if member else ""),
                           ("primary.yml", primary), ("crossover.yml", crossover)):
            if text is not None:
                (tmp_path / name).write_text(text)
        for name in ("primary", "crossover"):
            (tmp_path / f"{name}-state.yml").write_text(f"config_path: {tmp_path / name}.yml\n")
        monkeypatch.setenv("JASPER_OUTPUTD_ENV_FILE", str(tmp_path / "outputd.env"))
        monkeypatch.setattr("jasper.platform.env_load.OUTPUTD_ENV_PATH", str(tmp_path / "outputd.env"))
        monkeypatch.setattr("jasper.platform.env_load.OUTPUTD_GROUPING_ENV_FILE", str(tmp_path / "grouping.env"))
        monkeypatch.setattr("jasper.platform.paths.DEFAULT_CAMILLA2_STATEFILE", tmp_path / "crossover-state.yml")
        evidence.seed("camilla_config", (str(tmp_path / "primary-state.yml"), str(tmp_path / "primary.yml")))
        evidence.seed("grouping_config", SimpleNamespace(enabled=bonded))
        return check_content_transport_coherence()

    verdict.lock = lock
    return verdict


OK = ("ok", "")
DISAGREE = ("fail", REASON_SPLIT_ENDS_DISAGREE)
UNFED = ("fail", REASON_SPLIT_RING_UNFED)
LAGS = ("fail", REASON_RING_PATH_LAGS_MARKER)
RETURN_RING = ("skipped", REASON_SPLIT_BONDED_RETURN_RING)


@pytest.mark.parametrize(("primary", "options", "expected"), [
    (_graph(RING_A, RING_B), {}, OK),
    (_graph(RING_A, ACTIVE_RING), {"env": ARMED}, OK),
    # The capture end.
    (_graph(ALOOP_TAP, RING_B), {}, DISAGREE),
    (_graph(_file("RawFile", "/run/jasper-fanin/camilla.pipe"), RING_B), {}, DISAGREE),
    (_graph(GROUPING_RING, RING_B), {}, DISAGREE),
    (_graph(GROUPING_RING, ACTIVE_RING), {"env": ARMED, "bonded": True}, OK),
    (_graph(RING_A, SNAPFIFO_SINK), {"member": True, "bonded": True}, RETURN_RING),
    (_graph(RING_A, SNAPFIFO_SINK), {"member": True, "bonded": True, "env": ACTIVE_PATH}, RETURN_RING),
    (_graph(ALOOP_TAP, SNAPFIFO_SINK), {"member": True, "bonded": True}, DISAGREE),
    # A member on the stereo ring: its content comes from the bond.
    (_graph(RING_A, RING_B), {"member": True}, RETURN_RING),
    # The playback end.
    (_graph(RING_A, _file("File", "/run/jasper-outputd/content.pipe")), {}, UNFED),
    (_graph(RING_A, RETIRED_LANE), {}, UNFED),
    (_graph(RING_A, RING_B), {"env": ARMED}, DISAGREE),
    (_graph(RING_A, _alsa(RING_PLAYBACK_DEVICE, channels=4)), {}, DISAGREE),
    # An active leader bakes the program in the primary graph; camilla#2 has the
    # endpoint. A primary that names a deleted config looks the same.
    (_graph(RING_A, BAKE), {"crossover": _graph(RING_A, ACTIVE_RING), "env": ARMED}, OK),
    (None, {"crossover": _graph(RING_A, ACTIVE_RING), "env": ARMED}, OK),
    # outputd refuses a ring path that lags its marker and stays down.
    (_graph(RING_A, RING_B), {"env": "JASPER_OUTPUTD_RING_ACTIVE_ENDPOINT=1\n"
                                     "JASPER_OUTPUTD_SHM_RING_PATH=/dev/shm/jts-ring/content.ring\n"}, LAGS),
    (_graph(RING_A, RING_B), {"env": "JASPER_OUTPUTD_RING_ACTIVE_ENDPOINT=\n" + ACTIVE_PATH}, LAGS),
    # A reset box (#6113): a parked graph feeds no ring by decision, whatever
    # camilla#2's old statefile names.
    (PARKED, {"crossover": _graph(RING_A, ACTIVE_RING)}, ("ok", REASON_SPLIT_PARKED)),
    (PARKED, {"crossover": _graph(RING_A, ACTIVE_RING), "env": ACTIVE_PATH}, LAGS),
    (PARKED.replace("jts_ring_capture", "plug:jasper_capture"), {}, ("warn", REASON_SPLIT_ENDS_DISAGREE)),
    # Two `devices:` blocks: nothing says which one is live.
    (_graph(RING_A, RING_B) * 2, {}, ("skipped", REASON_SPLIT_GRAPH_UNREADABLE)),
], ids=["stereo", "active", "capture-aloop", "capture-pipe", "capture-bond-on-a-solo-box", "active-follower",
        "bonded-leader", "bonded-leader-stale-path", "bonded-leader-capture-aloop", "member", "local-pipe",
        "retired-lane", "stereo-ring-under-the-marker", "width", "active-leader", "primary-gone", "marker-without-path",
        "path-without-marker", "parked", "parked-crossed-path", "parked-capture-aloop", "two-devices-blocks"])
def test_one_row_judges_every_end_of_the_transport(box, primary, options, expected):
    result = box(primary, **options)
    assert (result.status, result.reason) == expected, result.detail


@pytest.mark.parametrize(("env", "playback"), [("", ACTIVE_RING), (ARMED, RETIRED_LANE)])
def test_a_roleful_box_is_sent_up_the_ladder_and_never_at_the_stereo_ring(monkeypatch, box, env, playback):
    """The stereo ring carries a full-range program: no active driver may play it."""
    monkeypatch.setattr(audio_runtime_ring, "requires_roleful_graph", lambda: True)
    result = box(_graph(RING_A, playback), env=env)
    assert result.status == "fail"
    assert ACTIVE_ENDPOINT_REMEDY in result.detail
    assert RING_PLAYBACK_DEVICE not in result.detail


@pytest.mark.parametrize(("lock", "expected"), [
    ("held", ("warn", REASON_RECONCILE_IN_FLIGHT)), ("free", UNFED), ("absent", UNFED)])
def test_only_a_held_entry_lock_explains_a_crossed_pair(box, lock, expected):
    """A reconcile moves the graph and the env one at a time."""
    if lock != "absent":
        box.lock.touch()
    with open(box.lock if lock == "held" else os.devnull, "w") as handle:
        if lock == "held":
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = box(_graph(RING_A, _alsa("outputd_content_playback")))
    assert (result.status, result.reason) == expected


# --- what the person is told to do ------------------------------------------------------------------------


@pytest.fixture
def save_layout(monkeypatch, tmp_path):
    path = tmp_path / "output_topology.json"
    monkeypatch.setenv("JASPER_OUTPUT_TOPOLOGY_PATH", str(path))
    return lambda layout: save_output_topology(layout, path)


def test_a_dac_without_an_active_lane_is_never_sent_to_the_reconciler(monkeypatch, save_layout):
    """It cannot help. The other way out sends full-range sound to every output, and the person must know that."""
    register_passive_only_dac(monkeypatch)
    save_layout(saved_topology(saved_group("mono", "active_2_way"), hardware=saved_hardware(PASSIVE_ONLY_DAC_ID)))
    remedy = audio_runtime_ring._transport_remedy()
    for words in (PASSIVE_ONLY_DAC_LABEL, "/sound/speaker/", "full-range audio to every output", "its own crossover",
                  "attach an active-capable DAC"):
        assert words in remedy
    assert "audio-hardware-reconcile" not in remedy


@pytest.mark.parametrize(("layout", "attached", "saved_dac_missing"), [
    (_active_topology("mono", "active_2_way"), "apple_usb_c_dongle", True),
    (_active_topology("mono", "active_2_way"), "hifiberry_dac8x_studio", False),
    # No driver split to hold back: a reconcile clears this one.
    (passive_stereo_output_topology(), "apple_usb_c_dongle", False),
], ids=["another-dac", "same-dac-family", "normal-speaker-on-another-dac"])
def test_the_row_asks_for_the_saved_dac_when_a_reconcile_cannot_help(box, save_layout, layout, attached, saved_dac_missing):
    """ADR-0508."""
    save_layout(layout)
    record_active_dac(attached)
    result = box(_graph(RING_A, ACTIVE_RING))
    assert result.status == "fail"
    assert (SAVED_DAC_NOT_ATTACHED_REMEDY in result.detail) is saved_dac_missing


@pytest.mark.parametrize(("answer", "roleful"), [
    (_active_topology("mono", "active_2_way"), True),
    # An unreadable layout asserts nothing.
    (OutputTopologyError("unsupported shape"), False),
    (OSError("unreadable"), False),
    (ValueError("malformed"), False),
])
def test_only_a_readable_active_layout_is_roleful(monkeypatch, answer, roleful):
    def load(*_args, **_kwargs):
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(output_topology, "load_output_topology_strict", load)
    assert requires_roleful_graph() is roleful
