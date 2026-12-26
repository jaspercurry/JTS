# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import platform
import shutil
import threading
from http.server import ThreadingHTTPServer

import pytest

from jasper.control import system_metrics
from jasper.control.server import _make_handler
from jasper.control.system_metrics import SystemSampler, read_build_info
from jasper.platform.memory_policy import MemoryPressure
from tests.control_server_fixtures import FakeHaStatus, _get

MIB = 1024 * 1024
READS = {
    "_read_meminfo": {"total_mb": 2048, "available_mb": 1024, "used_mb": 1000, "swap_used_mb": 24},
    "_read_loadavg_1m": 0.5,
    "_read_net_dev": {"rx_bytes": 11, "tx_bytes": 12},
    "_read_disk": (50.0, 30.0),
    "_read_uptime": 3600.0,
    "_read_fan": None,
    "_read_memory_cgroup_enabled": False,
    "_read_cgroup_memory_breakdown": {"anon_mb": 900.0},
    "_tick_per_core": [12.5, 87.5],
    "read_service_states": {},
}


@pytest.fixture
def sampler(monkeypatch):
    """A sampler whose tick reads these values instead of the machine."""
    def build(pressure: MemoryPressure = MemoryPressure(None, None), **reads) -> SystemSampler:
        for name, value in {**READS, **reads}.items():
            monkeypatch.setattr(SystemSampler, name, lambda *_args, value=value, **_kwargs: value)
        monkeypatch.setattr(system_metrics, "memory_pressure", lambda: pressure)
        return SystemSampler(history_points=5)

    return build


def _tree(root, units: dict[str, dict[str, str]]) -> str:
    """Directories of one-line files, as sysfs and the cgroup tree lay them out."""
    for unit, files in units.items():
        (root / unit).mkdir(parents=True, exist_ok=True)
        for name, text in files.items():
            (root / unit / name).write_text(f"{text}\n")
    return str(root)


# ---------- ring buffer + snapshot --------------------------------------


def test_a_snapshot_before_the_first_tick_says_nothing_is_known() -> None:
    snap = SystemSampler().snapshot()
    assert snap["last_sample_at"] is None
    assert snap["services"] == []
    assert snap["history"] == {key: [] for key in (
        "t", "mem_available_mb", "mem_used_mb", "swap_used_mb", "load_1m", "fan_rpm", "fan_pwm", "temp_c")}
    assert snap["current"].items() >= {
        "fan_present": False, "fan_rpm": None, "fan_pwm": None, "fan_pwm_max": 255, "per_core_cpu_pct": [],
        "memory_cgroup_enabled": None, "memory_cgroup": None, "temp_c": None, "throttled_now": None,
        "throttled_history": None}.items()
    assert {"sample_interval_sec", "history_points"} <= snap.keys()
    assert {"mem_total_mb", "disk_used_pct", "net_rx_bytes", "net_tx_bytes"} <= snap["current"].keys()


@pytest.mark.parametrize(("fan", "present", "current", "history"), [
    ([{"rpm": 1200, "pwm": 40}, {"rpm": 2404, "pwm": 75}], True, (2404, 75), ([1200.0, 2404.0], [40.0, 75.0])),
    # No fan: the arrays stay as long as `t`, so the sparkline does not desync.
    ([None, None], False, (None, None), ([0.0] * 2, [0.0] * 2)),
])
def test_a_tick_publishes_every_reading(sampler, monkeypatch, fan, present, current, history) -> None:
    s = sampler()
    for reading in fan:
        monkeypatch.setattr(SystemSampler, "_read_fan", lambda *_args, reading=reading: reading)
        s._tick()
    snap = s.snapshot()

    assert snap["current"].items() >= {
        "mem_total_mb": 2048, "disk_used_pct": 50.0, "disk_total_gb": 30.0, "net_rx_bytes": 11, "net_tx_bytes": 12,
        "uptime_sec": 3600.0, "per_core_cpu_pct": [12.5, 87.5], "memory_cgroup_enabled": False,
        "memory_cgroup": {"anon_mb": 900.0}, "fan_present": present, "fan_rpm": current[0], "fan_pwm": current[1],
    }.items()
    ticks = snap["history"].pop("t")
    assert len(ticks) == 2 and snap["last_sample_at"] >= ticks[-1] > 1.7e9
    assert snap["history"] == {
        "mem_available_mb": [1024.0] * 2, "mem_used_mb": [1000.0] * 2, "swap_used_mb": [24.0] * 2,
        "load_1m": [0.5] * 2, "fan_rpm": history[0], "fan_pwm": history[1], "temp_c": []}


@pytest.mark.parametrize("psi,oom,expected", [
    (12.34, 3, {"mem_psi_some_avg60": 12.34, "oom_kill": 3}),
    (0.0, 0, {"mem_psi_some_avg60": 0.0, "oom_kill": 0}),
    (None, None, {}),
])
def test_snapshot_omits_memory_pressure_fields_when_unreadable(sampler, psi, oom, expected) -> None:
    """Omitted, not zeroed: the dashboard must be able to tell "this kernel
    has no PSI" from "there is no pressure"."""
    s = sampler(MemoryPressure(psi, oom))
    s._tick()
    current = s.snapshot()["current"]
    assert {key: current[key] for key in ("mem_psi_some_avg60", "oom_kill") if key in current} == expected


@pytest.mark.parametrize("avail_mb, psi, oom, disk_pct, tones", [
    (1024.0, 1.0, 0, 50.0, ("ok", "ok", "ok")),
    (150.0, 12.0, 0, 85.0, ("warn", "warn", "warn")),
    (40.0, 25.0, 0, 95.0, ("danger", "danger", "danger")),
    (1024.0, None, 1, 84.94, ("ok", "danger", "ok")),
    (1024.0, None, None, 84.96, ("ok", "ok", "warn")),
], ids=["calm", "warn", "danger", "oom-outranks-psi", "disk-rounds-first"])
def test_snapshot_publishes_the_owner_judged_tones(sampler, avail_mb, psi, oom, disk_pct, tones) -> None:
    s = sampler(MemoryPressure(psi, oom), _read_disk=(disk_pct, 30.0),
                _read_meminfo={**READS["_read_meminfo"], "available_mb": avail_mb})
    s._tick()
    cur = s.snapshot()["current"]
    assert (cur["mem_tone"], cur["mem_psi_tone"], cur["disk_tone"]) == tones


def test_the_history_rotates_and_a_reader_gets_its_own_copy() -> None:
    """The dashboard serializes a snapshot while the sampler keeps ticking."""
    s = SystemSampler(history_points=4)
    for i in range(10):
        s._append(s._t, float(i))
    s.snapshot()["history"]["t"].append(999.0)
    assert s.snapshot()["history"]["t"] == [6.0, 7.0, 8.0, 9.0]

    s._service_state_snapshot = {"librespot.service": {"active_state": "failed"}}
    s.service_states_snapshot()["librespot.service"]["active_state"] = "active"
    assert s.service_states_snapshot() == {"librespot.service": {"active_state": "failed"}}


@pytest.mark.parametrize("interval,elapsed,expected", [
    (5.0, 0.0, 5.0), (5.0, 2.5, 2.5), (5.0, 4.5, 1.0), (5.0, 30.0, 1.0),
    # The floor never overrides a shorter configured cadence.
    (0.5, 10.0, 0.5),
])
def test_sampler_sleep_never_drops_below_the_floor(interval, elapsed, expected) -> None:
    """A tick slower than the interval must not turn the loop into a spin."""
    assert SystemSampler(sample_interval_sec=interval)._next_sleep_sec(elapsed) == pytest.approx(expected)


# ---------- the readers -------------------------------------------------


@pytest.mark.skipif(platform.system() != "Linux", reason="/proc is Linux-only")
def test_a_tick_reads_the_real_machine() -> None:
    s = SystemSampler(history_points=10)
    s._tick()
    current, history = s.snapshot()["current"], s.snapshot()["history"]
    assert 0 < history["mem_available_mb"][0] <= current["mem_total_mb"]
    assert history["mem_used_mb"][0] >= 0 <= history["swap_used_mb"][0]
    assert history["load_1m"][0] >= 0.0
    assert min(current[key] for key in ("disk_total_gb", "uptime_sec")) > 0
    assert min(current[key] for key in ("net_rx_bytes", "net_tx_bytes")) >= 0


def test_read_meminfo_propagates_an_unreadable_file(monkeypatch) -> None:
    """The outer guard of ``_run`` drops the whole tick: a zero-filled reading
    would be recorded as if it were real."""
    def raise_oserror(*names, **kwargs):
        raise OSError("permission denied")

    monkeypatch.setattr(system_metrics, "meminfo_fields", raise_oserror)
    with pytest.raises(OSError):
        SystemSampler._read_meminfo()


def test_read_disk_returns_pct_and_total() -> None:
    used_pct, total_gb = SystemSampler._read_disk()
    assert 0.0 <= used_pct <= 100.0
    assert total_gb > 0


@pytest.fixture
def vcgencmd(tmp_path, monkeypatch):
    """Put a vcgencmd with this shell body on PATH; ``None`` leaves it missing."""
    def install(body: str | None) -> None:
        if body is not None:
            script = tmp_path / "vcgencmd"
            script.write_text(f"#!/bin/sh\n{body}\n")
            script.chmod(0o755)
        monkeypatch.setenv("PATH", f"{tmp_path}:/bin:/usr/bin")
        monkeypatch.setattr(system_metrics, "VCGENCMD_TIMEOUT_SEC", 0.2 if body == "exec sleep 5" else 5.0)

    return install


@pytest.mark.parametrize(("zone", "body", "temp_c"), [
    ("45250", "echo temp=99.9", 45.25),
    (None, "echo \"temp=47.7'C\"", 47.7),
    (None, "echo garbage", None),
    (None, None, None),
], ids=["sysfs-first", "vcgencmd", "unparseable", "no-source"])
def test_read_soc_temp_c(vcgencmd, tmp_path, zone, body, temp_c) -> None:
    vcgencmd(body)
    if zone:
        (tmp_path / "temp").write_text(f"{zone}\n")
    assert system_metrics.read_soc_temp_c(str(tmp_path / "temp")) == temp_c


# Bit 0 = under-voltage NOW; bit 16 = under-voltage SINCE BOOT.
@pytest.mark.parametrize(("body", "bits"), [
    ("echo throttled=0x10001", (1, 1)), ("echo throttled=0x40000", (0, 4)), ("echo throttled=0x0", (0, 0)),
    (None, (None, None)), ("exit 255", (None, None)), ("echo throttled=0x0; exit 255", (None, None)),
    ("true", (None, None)), ("exec sleep 5", (None, None)),
], ids=["throttled", "earlier", "healthy", "missing", "refused", "nonzero-exit", "no-output", "hung"])
def test_unread_throttled_bits_are_not_reported_as_healthy(vcgencmd, body, bits) -> None:
    vcgencmd(body)
    s = SystemSampler()
    s._tick_vcgencmd()
    current = s.snapshot()["current"]
    assert (current["throttled_now"], current["throttled_history"]) == bits


# 12 points at the 5 s main cadence cover one minute: two 30 s vcgencmd samples.
@pytest.mark.parametrize(("temps", "current", "history"), [
    ([41.0, 42.0, 43.0], 43.0, [42.0, 43.0]), ([None], None, []), ([41.0, None], None, [41.0])])
def test_vcgencmd_tick_records_temperature_history(monkeypatch, temps, current, history) -> None:
    s = SystemSampler(sample_interval_sec=5.0, vcgencmd_interval_sec=30.0, history_points=12)
    monkeypatch.setattr(SystemSampler, "_read_throttled", staticmethod(lambda: (0, 0)))
    for temp in temps:
        monkeypatch.setattr(system_metrics, "read_soc_temp_c", lambda temp=temp: temp)
        s._tick_vcgencmd()
    snap = s.snapshot()
    assert (snap["current"]["temp_c"], snap["history"]["temp_c"]) == (current, history)


@pytest.mark.parametrize(("hwmon", "fan"), [
    ({"hwmon0": {"name": "cpu_thermal", "temp1_input": "47400"}, "hwmon1": {"name": "rp1_adc"},
      "hwmon2": {"name": "pwmfan", "fan1_input": "2404", "pwm1": "75"}}, {"rpm": 2404, "pwm": 75}),
    # A Pi without an Active Cooler: no other device is taken for the fan.
    ({"hwmon0": {"name": "cpu_thermal", "temp1_input": "47400"}, "hwmon1": {"name": "rpi_volt"}}, None),
    ({"hwmon0": {"name": "pwmfan", "fan1_input": "not-a-number", "pwm1": "75"}}, None),
    ({}, None),
], ids=["pi5", "no-cooler", "malformed", "no-tree"])
def test_read_fan_finds_pwmfan_by_name(tmp_path, hwmon, fan) -> None:
    assert SystemSampler._read_fan(_tree(tmp_path / "hwmon", hwmon)) == fan


# ---------- per-service cgroup sampler ----------------------------------


def test_list_service_cgroups_finds_nested_jts_and_audio_units(tmp_path) -> None:
    root = _tree(tmp_path / "cgroup", {unit: {"cpu.stat": "usage_usec 1"} for unit in (
        "system.slice/jasper-control.service",
        "user.slice/user-1000.slice/dbus.service",
        "jts.slice/jts-audio.slice/shairport-sync.service",
        "jts.slice/jts-audio.slice/jasper-fanin.service",
        "jts.slice/jts-audio.slice/jasper-outputd.service",
        "jts.slice/jts-mic.slice/jasper-aec-bridge.service",
        "system.slice/jasper-accessory-reconcile.service",
        "system.slice/jasper-input.service",
        "system.slice/not-tracked.service")})
    services = SystemSampler._list_service_cgroups(root)
    assert {row["unit"]: row["group"] for row in services} == {
        "jasper-aec-bridge.service": "Mic", "jasper-fanin.service": "Audio", "jasper-outputd.service": "Audio",
        "shairport-sync.service": "Audio", "jasper-control.service": "Control",
        "jasper-accessory-reconcile.service": "Hardware", "jasper-input.service": "Hardware"}
    assert "/jts.slice/jts-mic.slice/jasper-aec-bridge.service" in {row["cgroup"] for row in services}


VOICE = "jasper-voice.service"


def _usage(usec: int) -> str:
    return f"usage_usec {usec}\nuser_usec 7\nsystem_usec 8"


@pytest.fixture
def clock(monkeypatch) -> list[float]:
    now = [100.0]
    monkeypatch.setattr(system_metrics.time, "monotonic", lambda: now[0])
    return now


@pytest.mark.parametrize(("usage", "cpu_pct"), [
    (1_500_000, 50.0),
    # A counter that went backwards is no negative load.
    (500_000, 0.0),
])
def test_a_service_needs_two_samples_for_its_cpu(tmp_path, clock, usage, cpu_pct) -> None:
    s = SystemSampler()
    root = _tree(tmp_path / "slice", {VOICE: {"cpu.stat": _usage(1_000_000), "memory.current": str(100 * MIB)}})
    (first,) = s._tick_services(root)
    assert first.items() >= {
        "name": "jasper-voice", "group": "Voice", "cgroup": f"/{VOICE}", "cpu_pct": None, "memory_mb": 100.0}.items()

    clock[0] += 1.0
    _tree(tmp_path / "slice", {VOICE: {"cpu.stat": _usage(usage)}})
    (second,) = s._tick_services(root)
    assert second["cpu_pct"] == cpu_pct


def test_an_unreadable_cgroup_file_reads_as_unknown(tmp_path) -> None:
    """A cgroup that gives nothing is a race with its teardown."""
    root = _tree(tmp_path / "slice", {
        "jasper-control.service": {}, VOICE: {"cpu.stat": _usage(1)}, "jasper-input.service": {"memory.current": str(MIB)}})
    rows = SystemSampler()._tick_services(root)
    assert {row["name"]: (row["cpu_pct"], row["memory_mb"]) for row in rows} == {
        "jasper-voice": (None, None), "jasper-input": (None, 1.0)}
    assert SystemSampler()._tick_services(str(tmp_path / "no-such-dir")) == []


def test_service_cgroup_walk_is_cached_until_the_unit_set_changes(tmp_path, monkeypatch) -> None:
    """The walk is the sampler's dominant cost, so a steady unit set must
    not re-walk every tick — but a stop (cgroup gone) and a start (caught
    by the periodic rescan) both have to reach the table."""
    root = _tree(tmp_path / "slice", {
        unit: {"cpu.stat": _usage(1)} for unit in (VOICE, "jasper-control.service")})
    walks = []
    real_list = SystemSampler._list_service_cgroups

    def counting_list(root_dir):
        walks.append(root_dir)
        return real_list(root_dir)

    monkeypatch.setattr(SystemSampler, "_list_service_cgroups", staticmethod(counting_list))
    s = SystemSampler()

    def names() -> list[str]:
        return sorted(row["name"] for row in s._tick_services(root))

    assert [names() for _ in range(3)] == [["jasper-control", "jasper-voice"]] * 3
    assert len(walks) == 1

    # A stopped unit takes its cgroup with it — visible on the next tick.
    shutil.rmtree(tmp_path / "slice" / VOICE)
    assert names() == ["jasper-control"]
    assert len(walks) == 2
    assert f"/{VOICE}" not in s._service_samples

    # A started unit keeps every cached path valid, so only the periodic
    # rescan can pick it up.
    _tree(tmp_path / "slice", {"jasper-outputd.service": {"cpu.stat": _usage(1)}})
    before_rescan = system_metrics.SERVICE_CGROUP_RESCAN_TICKS - 1
    assert [names() for _ in range(before_rescan)] == [["jasper-control"]] * before_rescan
    assert names() == ["jasper-control", "jasper-outputd"]
    assert len(walks) == 3

    # os.walk swallows its own errors, so an empty walk may be a failed one:
    # it must not blank the table for a whole rescan window.
    s, root = SystemSampler(), str(tmp_path / "no-cgroups")
    assert [names(), names()] == [[], []]
    assert len(walks) == 5


def test_a_failed_unit_without_a_cgroup_surfaces_and_an_idle_one_does_not(tmp_path) -> None:
    failed = {"active_state": "failed", "sub_state": "failed", "result": "exit-code", "n_restarts": 5, "main_pid": 0,
              "tasks_current": None, "control_group": ""}
    idle = {"active_state": "inactive", "sub_state": "dead", "result": "success", "n_restarts": 0}
    rows = SystemSampler()._tick_services(str(tmp_path / "no-cgroups"), service_states={
        "librespot.service": failed, VOICE: idle})
    failed.pop("control_group")
    assert rows == [{"name": "librespot", "unit": "librespot.service", "group": "Audio", "cgroup": "",
                     "cpu_pct": None, "memory_mb": None, "load_state": None, **failed}]


# ---------- per-core CPU sampler ----------------------------------------


def _proc_stat(path, *cores: tuple[int, int, int, int, int]) -> str:
    """/proc/stat with (user, nice, system, idle, iowait) for each core; the
    aggregate line would double every percentage."""
    path.write_text("cpu 9 9 9 9 9 9 9 9 0 0\n" + "".join(
        f"cpu{i} {' '.join(map(str, core))} 1 2 3 0 0\n" for i, core in enumerate(cores)) + "intr 0\nctxt 0\n")
    return str(path)


def test_read_per_core_jiffies_counts_iowait_as_idle(tmp_path) -> None:
    stat = _proc_stat(tmp_path / "stat", (100, 0, 50, 800, 50), (200, 10, 100, 600, 90))
    assert SystemSampler._read_per_core_jiffies(stat) == [(156, 1006), (316, 1006)]
    assert SystemSampler._read_per_core_jiffies(str(tmp_path / "no-such-file")) == []


@pytest.mark.parametrize(("before", "after", "busy"), [
    ([(100, 0, 0, 900, 0)], [(600, 0, 0, 1400, 0)], [50.0]),
    # Counters that went backwards, and more active than total.
    ([(500, 0, 0, 500, 0)], [(100, 0, 0, 200, 0)], [0.0]),
    ([(0, 0, 0, 1000, 0)], [(2000, 0, 0, 0, 0)], [100.0]),
    # A new core count is a new baseline.
    ([(100, 0, 0, 900, 0)] * 2, [(200, 0, 0, 900, 0)], []),
], ids=["half", "backwards", "over", "core-count"])
def test_tick_per_core_measures_from_its_last_sample(tmp_path, before, after, busy) -> None:
    s = SystemSampler()
    assert s._tick_per_core(_proc_stat(tmp_path / "stat", *before)) == []
    assert s._tick_per_core(_proc_stat(tmp_path / "stat", *after)) == busy
    assert s._tick_per_core(str(tmp_path / "gone")) == []


# ---------- memory cgroup detection -------------------------------------


# The Pi 5 default cmdline carries `cgroup_disable=memory`: the file exists
# without the controller, and only that asks for a reboot on the dashboard.
@pytest.mark.parametrize(("controllers", "enabled"), [
    ("cpuset cpu io memory hugetlb pids rdma misc", True), ("cpuset cpu io hugetlb pids rdma misc", False),
    (None, None)])
def test_read_memory_cgroup_enabled(tmp_path, controllers, enabled) -> None:
    path = tmp_path / "cgroup.controllers"
    if controllers:
        path.write_text(f"{controllers}\n")
    assert SystemSampler._read_memory_cgroup_enabled(str(path)) is enabled


def test_read_cgroup_memory_breakdown_parses_stat_split(tmp_path) -> None:
    root = _tree(tmp_path, {"slice": {
        "memory.current": str(256 * MIB), "memory.stat": f"anon {100 * MIB}\nfile {50 * MIB}\nkernel {25 * MIB}"}})
    assert SystemSampler._read_cgroup_memory_breakdown(
        f"{root}/slice/memory.current", f"{root}/slice/memory.stat",
    ) == {"total_mb": 256.0, "anon_mb": 100.0, "file_mb": 50.0, "kernel_mb": 25.0, "other_mb": 81.0}


# ---------- build manifest ----------------------------------------------


@pytest.mark.parametrize(("text", "info"), [
    (None, {}),
    ("JASPER_GIT_SHA=abc1234\nJASPER_INSTALL_AT=2026-05-11T15:30:00-04:00\n",
     {"JASPER_GIT_SHA": "abc1234", "JASPER_INSTALL_AT": "2026-05-11T15:30:00-04:00"}),
    ("# comment\n\nJASPER_GIT_SHA=abc\n", {"JASPER_GIT_SHA": "abc"}),
], ids=["missing", "install.sh", "comments"])
def test_read_build_info(tmp_path, text, info) -> None:
    if text is not None:
        (tmp_path / "build.txt").write_text(text)
    assert read_build_info(str(tmp_path / "build.txt")) == info


# ---------- /system/snapshot HTTP endpoint ----------------------------


@pytest.mark.parametrize("wired", [True, False], ids=["sampler", "no-sampler"])
def test_snapshot_endpoint_returns_metrics_and_build(monkeypatch, sampler, wired) -> None:
    """A server without a sampler answers metrics=None rather than a 500."""
    ticked = sampler() if wired else None
    if ticked:
        ticked._tick()
    monkeypatch.setattr(system_metrics, "read_build_info", lambda *a, **kw: {"JASPER_GIT_SHA": "test123"})
    server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(
        "127.0.0.1", 1234, "/nonexistent.sock", ticked, ha_status_cache=FakeHaStatus()))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        status, body = _get(f"http://127.0.0.1:{server.server_port}/system/snapshot")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    assert (status, body["build"]) == (200, {"JASPER_GIT_SHA": "test123"})
    if ticked:
        assert body["metrics"]["history"]["mem_available_mb"] == [1024.0]
        assert body["metrics"]["current"].items() >= {"mem_total_mb": 2048, "uptime_sec": 3600.0}.items()
    else:
        assert body["metrics"] is None
