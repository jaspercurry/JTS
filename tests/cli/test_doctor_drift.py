# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the jasper-doctor install-settings-drift domain."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from jasper.cli.doctor import _evidence
from jasper.cli.doctor import drift as doctor_drift
from jasper.platform import memory_policy

from tests.doctor_test_support import (
    _make_unit_states_fake,
    _pretend_group_is_jasper,
)


def _oom_score_drift(monkeypatch, tmp_path, *, unit, pid, configured, live):
    """The OOM source against one rostered ``unit`` (``main_pid`` ``pid``, its
    ``OOMScoreAdjust`` ``configured``, its ``/proc`` score ``live``; ``None``
    = no proc file) and every other roster unit stopped."""
    proc = tmp_path / "proc"
    if live is not None:
        (proc / str(pid)).mkdir(parents=True)
        (proc / str(pid) / "oom_score_adj").write_text(f"{live}\n")
    monkeypatch.setattr(doctor_drift, "_PROC", proc)
    _evidence.evidence.reset()
    with patch.object(
        _evidence, "read_unit_states",
        side_effect=_make_unit_states_fake({unit: {"main_pid": pid}}),
    ), patch.object(
        _evidence, "read_unit_property",
        side_effect=lambda prop, units, *, timeout=None: [configured for _ in units],
    ):
        return doctor_drift._oom_score_drift()


_CAMILLA = "jasper-camilla.service"


@pytest.mark.parametrize(
    "unit, pid, configured, live, drifted, checked, noted",
    [
        pytest.param(_CAMILLA, 42, "-900", "-900", [], 1, False, id="configured-equals-live"),
        pytest.param(
            _CAMILLA, 42, "-900", "0", [(f"{_CAMILLA} oom_score_adj (live)", "0", "-900")],
            1, False, id="live-differs",
        ),
        pytest.param(_CAMILLA, 0, "-900", None, [], 0, False, id="unit-not-running"),
        pytest.param(_CAMILLA, 42, "0", "-1000", [], 0, False, id="no-score-configured"),
        pytest.param(_CAMILLA, 42, "-900", None, [], 0, True, id="live-unreadable"),
        pytest.param("ssh.service", 42, "-250", "-1000", [], 0, False, id="sshd-self-adjusts"),
    ],
)
def test_oom_row_compares_the_configured_score_with_the_live_one(
    monkeypatch, tmp_path, unit, pid, configured, live, drifted, checked, noted,
):
    items, count, notes = _oom_score_drift(
        monkeypatch, tmp_path, unit=unit, pid=pid, configured=configured, live=live,
    )
    assert [(d.item, d.got, d.want) for d in items] == drifted
    assert count == checked
    assert bool(notes) == noted


def test_oom_row_skips_when_systemctl_cannot_answer():
    _evidence.evidence.reset()
    with patch.object(_evidence, "read_unit_states", lambda units, *, timeout: None):
        items, checked, notes = doctor_drift._oom_score_drift()
    assert (items, checked) == ([], 0)
    assert notes


_INSTALLED_SYSCTL_CONF = """\
# JTS sysctl conf as written by install.sh
vm.swappiness = 100
vm.min_free_kbytes = 20296
"""


def _sysctl_drift(tmp_path, monkeypatch, conf, live):
    conf_path = tmp_path / "99-jts-vm.conf"
    if conf is not None:
        conf_path.write_text(conf)
    proc_vm = tmp_path / "vm"
    proc_vm.mkdir()
    for key, value in live.items():
        (proc_vm / key).write_text(value + "\n")
    monkeypatch.setattr(doctor_drift, "_JTS_SYSCTL_CONF", conf_path)
    monkeypatch.setattr(doctor_drift, "_PROC_SYS_VM", proc_vm)
    return doctor_drift._sysctl_drift()


def test_sysctl_expectations_come_from_the_installed_conf(tmp_path, monkeypatch):
    """install.sh computes vm.min_free_kbytes per-Pi (2% of RAM), so the
    conf — not a hardcoded number — is the expectation."""
    items, checked, _ = _sysctl_drift(
        tmp_path, monkeypatch, _INSTALLED_SYSCTL_CONF,
        {"swappiness": "100", "min_free_kbytes": "20296"},
    )
    assert (items, checked) == ([], 2)


def test_sysctl_drift_names_the_diverged_knob(tmp_path, monkeypatch):
    items, _, _ = _sysctl_drift(
        tmp_path, monkeypatch, _INSTALLED_SYSCTL_CONF,
        {"swappiness": "60", "min_free_kbytes": "20296"},
    )
    assert [(d.item, d.got, d.want) for d in items] == [
        ("vm.swappiness", "60", "100"),
    ]


def test_knob_this_kernel_does_not_expose_is_not_drift(tmp_path, monkeypatch):
    items, checked, _ = _sysctl_drift(
        tmp_path, monkeypatch, _INSTALLED_SYSCTL_CONF, {"swappiness": "100"},
    )
    assert (items, checked) == ([], 1)


def test_unsubstituted_template_placeholder_is_drift(tmp_path, monkeypatch):
    """install.sh's sed step failed, so the kernel kept its own default."""
    items, _, _ = _sysctl_drift(
        tmp_path, monkeypatch,
        _INSTALLED_SYSCTL_CONF.replace("20296", "__VM_MIN_FREE_KBYTES__"),
        {"swappiness": "100", "min_free_kbytes": "16384"},
    )
    assert [d.item for d in items] == ["vm.min_free_kbytes"]


@pytest.mark.parametrize("conf", [None, "# nothing installed here\n"])
def test_missing_or_empty_sysctl_conf_is_drift(tmp_path, monkeypatch, conf):
    items, _, _ = _sysctl_drift(tmp_path, monkeypatch, conf, {})
    assert len(items) == 1


_INSTALLED_MGLRU_CONF = (
    "# comment\nw- /sys/kernel/mm/lru_gen/min_ttl_ms - - - - 1000\n"
)


def _mglru_conf(tmp_path, monkeypatch, text=_INSTALLED_MGLRU_CONF):
    conf = tmp_path / "jts-mglru.conf"
    conf.write_text(text)
    monkeypatch.setattr(doctor_drift, "_MGLRU_TMPFILES_CONF", conf)


@pytest.mark.parametrize(
    "live, expect_drift", [("1000", False), ("250", False), ("0", True)],
)
def test_mglru_only_the_kernel_default_is_drift(
    tmp_path, monkeypatch, live, expect_drift,
):
    """A non-zero value that is not ours is an operator override, not drift."""
    knob = tmp_path / "min_ttl_ms"
    knob.write_text(live + "\n")
    monkeypatch.setattr(doctor_drift, "_MGLRU_MIN_TTL", knob)
    _mglru_conf(tmp_path, monkeypatch)
    items, checked, notes = doctor_drift._mglru_drift()
    assert (bool(items), checked, notes) == (expect_drift, 1, [])


def test_mglru_drifted_item_wants_the_installed_conf_value(tmp_path, monkeypatch):
    """The expected value comes from the conf, not a hardcoded constant."""
    knob = tmp_path / "min_ttl_ms"
    knob.write_text("0\n")
    monkeypatch.setattr(doctor_drift, "_MGLRU_MIN_TTL", knob)
    _mglru_conf(
        tmp_path, monkeypatch,
        "w- /sys/kernel/mm/lru_gen/min_ttl_ms - - - - 750\n",
    )
    items, _, _ = doctor_drift._mglru_drift()
    assert [(d.got, d.want) for d in items] == [("0", "750")]


def test_mglru_absent_on_kernels_without_it(tmp_path, monkeypatch):
    monkeypatch.setattr(doctor_drift, "_MGLRU_MIN_TTL", tmp_path / "absent")
    items, checked, notes = doctor_drift._mglru_drift()
    assert (items, checked) == ([], 0)
    assert notes


def test_mglru_read_failure_is_disclosed_not_reported_as_drift(
    tmp_path, monkeypatch,
):
    """Re-running tmpfiles cannot fix a knob we could not read, so a read
    failure must not carry that remedy."""
    knob = tmp_path / "min_ttl_ms"
    knob.write_text("1000\n")
    monkeypatch.setattr(doctor_drift, "_MGLRU_MIN_TTL", knob)

    def boom(self, *a, **kw):
        raise OSError("EACCES")

    monkeypatch.setattr(Path, "read_text", boom)
    items, checked, notes = doctor_drift._mglru_drift()
    assert (items, checked) == ([], 0)
    assert notes


def test_mglru_conf_unreadable_is_disclosed_not_reported_as_drift(
    tmp_path, monkeypatch,
):
    """The kernel default (0) is present, but the conf naming the expected
    value cannot be read — disclose it, do not guess a "want"."""
    knob = tmp_path / "min_ttl_ms"
    knob.write_text("0\n")
    monkeypatch.setattr(doctor_drift, "_MGLRU_MIN_TTL", knob)
    monkeypatch.setattr(doctor_drift, "_MGLRU_TMPFILES_CONF", tmp_path / "absent.conf")
    items, checked, notes = doctor_drift._mglru_drift()
    assert (items, checked) == ([], 0)
    assert notes


_SOURCES = (
    "_oom_score_drift", "_unit_enablement_drift", "_sysctl_drift", "_mglru_drift",
    "_zram_drift", "_cgroup_drift", "_journald_drift",
)


def test_the_check_aggregates_every_source(monkeypatch, tmp_path):
    """The registered check must reach every reader — a dropped source is a
    whole class of drift going unreported."""
    captured = {}

    def source(item):
        return lambda *_a: (
            [doctor_drift.DriftItem(item, "got", "want", "fix")], 1, [item],
        )

    for name in _SOURCES + ("_state_dir_drift",):
        monkeypatch.setattr(doctor_drift, name, source(name))
    monkeypatch.setattr(
        doctor_drift, "_classify_drift",
        lambda drift, checked, notes: captured.update(
            drift=drift, checked=checked, notes=notes,
        ),
    )
    cfg = SimpleNamespace(
        usage_db=str(tmp_path / "usage.db"),
        volume_state_path=str(tmp_path / "volume.json"),
    )

    doctor_drift.check_installed_settings_drift(cfg)

    names = list(_SOURCES) + ["_state_dir_drift"]
    assert [d.item for d in captured["drift"]] == names
    assert captured["checked"] == len(names)
    assert captured["notes"] == names


def test_drift_row_is_ok_warn_or_fail_by_its_worst_item():
    assert doctor_drift._classify_drift([], 12, []).status == "ok"
    warn = doctor_drift.DriftItem("vm.swappiness", "60", "100", "fix-a")
    fail = doctor_drift.DriftItem("cgroup", "disabled", "enabled", "fix-b", "fail")
    drifted = doctor_drift._classify_drift([warn], 12, [])
    assert (drifted.status, drifted.reason) == ("warn", doctor_drift.REASON_SETTINGS_DRIFTED)
    assert drifted.evidence["vm.swappiness"] == "60 (want 100)"
    assert drifted.remedy == "fix-a"
    assert doctor_drift._classify_drift([warn, fail], 12, []).status == "fail"


def test_recover_timer_enablement_drift():
    def run(state):
        _evidence.evidence.reset()
        fake = _make_unit_states_fake({"jasper-wifi-recover.timer": state})
        with patch.object(_evidence, "read_unit_states", side_effect=fake):
            return doctor_drift._unit_enablement_drift()

    assert run({"load_state": "loaded", "unit_file_state": "enabled"})[:2] == ([], 1)
    assert run({"load_state": "not-found"})[:2] == ([], 0)
    items, _, _ = run({"load_state": "masked", "unit_file_state": "masked"})
    assert [(d.got, d.want) for d in items] == [("masked", "enabled")]


@pytest.mark.parametrize(
    "zram_pct, rpi_swap, dropin, drifted",
    [
        (50, True, False, False),
        (100, True, True, False),  # resize waits for the next boot
        (100, False, False, False),  # another zram manager owns the device
        (100, True, False, True),
    ],
    ids=["at-target", "dropin-awaits-reboot", "not-rpi-swap", "dropin-missing"],
)
def test_zram_drift(monkeypatch, tmp_path, zram_pct, rpi_swap, dropin, drifted):
    usage = memory_policy.ZramUsage(zram_pct * 1024, 100 * 1024, zram_pct)
    monkeypatch.setattr(doctor_drift, "zram_usage", lambda **_kw: usage)
    for name, present in (("_RPI_SWAP_CONF", rpi_swap), ("_ZRAM_DROPIN", dropin)):
        path = tmp_path / name
        if present:
            path.write_text("")
        monkeypatch.setattr(doctor_drift, name, path)
    items, checked, _ = doctor_drift._zram_drift()
    assert (bool(items), checked) == (drifted, 1)


@pytest.mark.parametrize(
    "controllers, item_status, checked",
    [("cpu io memory pids\n", None, 1), ("cpu io pids\n", "fail", 1), (None, None, 0)],
    ids=["enabled", "disabled-fails", "unreadable"],
)
def test_cgroup_memory_controller_drift(
    monkeypatch, tmp_path, controllers, item_status, checked,
):
    """Without the memory controller the audio slices' MemorySwapMax=0 is a
    no-op, so the drift is a fail, not a warn."""
    path = tmp_path / "cgroup.controllers"
    if controllers is not None:
        path.write_text(controllers)
    monkeypatch.setattr(doctor_drift, "_CGROUP_CONTROLLERS", path)
    items, got_checked, _ = doctor_drift._cgroup_drift()
    assert [d.status for d in items] == ([item_status] if item_status else [])
    assert got_checked == checked


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("500M", 500 * 1024**2), ("1G", 1024**3), ("2048K", 2048 * 1024),
        ("200000000", 200000000), (None, None), ("", None), ("notasize", None),
        ("-5M", None), ("M", None),
    ],
)
def test_parse_journald_size(raw, expected):
    assert doctor_drift._parse_journald_size(raw) == expected


def test_journald_setting_last_wins_across_merged_config():
    merged = "Storage=volatile\nSystemMaxUse=200M\n; later\nStorage=persistent\n"
    assert doctor_drift._journald_setting_last_wins(merged, "Storage") == "persistent"
    assert doctor_drift._journald_setting_last_wins(merged, "SystemMaxUse") == "200M"
    assert doctor_drift._journald_setting_last_wins(merged, "Absent") is None


@pytest.mark.parametrize(
    "storage, effective_cap, installed_cap, drifted_item",
    [
        ("persistent", "500M", "500M", None),
        ("volatile", "500M", "500M", "journald Storage"),
        ("persistent", "200M", "500M", "journald SystemMaxUse"),
        ("persistent", "1G", "500M", None),
        (None, None, "500M", None),  # systemd-analyze absent: the drop-in suffices
        (None, None, None, "DROPIN"),
    ],
    ids=["healthy", "volatile", "cap-regressed", "cap-raised", "no-analyze",
         "no-dropin-no-config"],
)
def test_journald_drift(
    monkeypatch, tmp_path, storage, effective_cap, installed_cap, drifted_item,
):
    monkeypatch.setattr(doctor_drift, "_SYSTEMD_RUN", tmp_path)
    monkeypatch.setattr(
        doctor_drift, "_journald_effective_config", lambda: (storage, effective_cap),
    )
    dropin = tmp_path / "50-jts.conf"
    if installed_cap is not None:
        dropin.write_text(f"[Journal]\nSystemMaxUse={installed_cap}\n")
    monkeypatch.setattr(doctor_drift, "_JOURNALD_DROPIN", dropin)
    if drifted_item == "DROPIN":
        drifted_item = str(dropin)
    items, _, _ = doctor_drift._journald_drift()
    assert [d.item for d in items] == ([drifted_item] if drifted_item else [])


def test_journald_off_systemd_is_not_drift(monkeypatch, tmp_path):
    monkeypatch.setattr(doctor_drift, "_SYSTEMD_RUN", tmp_path / "absent")
    items, checked, notes = doctor_drift._journald_drift()
    assert (items, checked) == ([], 0)
    assert notes


def _state_tree(tmp_path, dir_mode, files):
    state = tmp_path / "state"
    state.mkdir()
    state.chmod(dir_mode)
    for name, mode in files.items():
        (state / name).write_text("x")
        (state / name).chmod(mode)
    return state


@pytest.mark.parametrize(
    "dir_mode, files, statuses",
    [
        (0o770, {}, []),  # no setgid needed: each writer declares Group=jasper
        (0o770, {"usage.db": 0o660, "timers.db": 0o660}, []),
        (0o700, {}, ["fail"]),
        (0o770, {"usage.db": 0o644}, ["warn"]),
        (0o770, {"conversation_history.db": 0o640}, ["warn"]),
    ],
    ids=["empty", "group-writable", "dir-locked", "db-readonly", "history-readonly"],
)
def test_state_dir_drift(monkeypatch, tmp_path, dir_mode, files, statuses):
    _pretend_group_is_jasper(monkeypatch)
    state = _state_tree(tmp_path, dir_mode, files)
    items, _, _ = doctor_drift._state_dir_drift(state / "usage.db", tmp_path / "vol.json")
    assert [d.status for d in items] == statuses


def test_state_dir_drift_reads_the_configured_volume_path(monkeypatch, tmp_path):
    _pretend_group_is_jasper(monkeypatch)
    state = _state_tree(tmp_path, 0o770, {})
    volume = tmp_path / "custom" / "vol_state.json"
    volume.parent.mkdir()
    volume.write_text("x")
    volume.chmod(0o640)
    items, _, _ = doctor_drift._state_dir_drift(state / "usage.db", volume)
    assert [d.item for d in items] == [str(volume)]


def test_missing_state_dir_is_a_warn(tmp_path):
    items, _, _ = doctor_drift._state_dir_drift(
        tmp_path / "absent" / "usage.db", tmp_path / "vol.json",
    )
    assert [d.status for d in items] == ["warn"]
