# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import shutil
import subprocess
import urllib.error
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from jasper.cli.doctor import CheckResult, _evidence
from jasper.cli.doctor import network as doctor_network
from jasper.cli.doctor import web
from jasper.net.usb_network import (
    IPv4Observation,
    IPv4ObservationState,
    UsbNetworkPlanError,
    derive_plan,
    render_dnsmasq,
    render_nmconnection,
)

from tests.doctor_test_support import _registered_check_names, _write_identity_env


def _seed_unit_states(**by_unit):
    fields = ("unit", "load_state", "active_state", "sub_state",
              "unit_file_state", "result", "n_restarts", "main_pid")
    states = {
        unit: {f: overrides.get(f) for f in fields} | {"unit": unit}
        for unit, overrides in by_unit.items()
    }
    _evidence.evidence.seed("units", states)


def _completed(
    args=("command",),
    *,
    returncode: int = 0,
    stdout: str = "",
    stderr: str = "",
):
    return subprocess.CompletedProcess(
        args=args,
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
    )


def _nmcli_active_run(stdout: str):
    calls: list[list[str]] = []

    def fake_run(argv, *a, **kw):
        calls.append(list(argv))
        return _completed(argv, stdout=stdout)

    fake_run.calls = calls  # type: ignore[attr-defined]
    return fake_run


def test_active_wifi_connection_requests_the_colon_safe_field_order(monkeypatch):
    """NAME must come LAST, because an SSID can hold a colon of its own."""
    fake_run = _nmcli_active_run("802-11-wireless:wlan0:Home\\:2.4G\n")
    monkeypatch.setattr(doctor_network, "run", fake_run)

    assert doctor_network._active_wifi_connection("nmcli") == ("Home:2.4G", "wlan0")
    assert "TYPE,DEVICE,NAME" in fake_run.calls[0]


def test_active_wifi_connection_nonzero_returncode(monkeypatch):
    def fake_run(argv, *a, **kw):
        return _completed(argv, returncode=1)

    monkeypatch.setattr(doctor_network, "run", fake_run)
    assert doctor_network._active_wifi_connection("nmcli") == (None, None)


def _patch_doctor_iw_reg_get(monkeypatch, stdout: str, returncode: int = 0):
    def fake_run(cmd, timeout=5.0):
        assert cmd == ["iw", "reg", "get"]
        return _completed(
            cmd,
            returncode=returncode,
            stdout=stdout,
            stderr="boom" if returncode else "",
        )

    monkeypatch.setattr(doctor_network, "run", fake_run)


def _mock_nmcli_proc(stdout: str = "", returncode: int = 0):
    return _completed(
        ["nmcli"],
        returncode=returncode,
        stdout=stdout,
    )


def _patch_doctor_nmcli(monkeypatch, response_stack):
    monkeypatch.setattr(
        shutil,
        "which",
        lambda name: "/usr/bin/nmcli" if name == "nmcli" else None,
    )
    responses = iter(response_stack)

    def fake_run(cmd, timeout=5.0):
        try:
            r = next(responses)
        except StopIteration:
            return _mock_nmcli_proc(returncode=1)
        if isinstance(r, str):
            return _mock_nmcli_proc(stdout=r)
        return r

    monkeypatch.setattr(doctor_network, "run", fake_run)


def test_check_wifi_guardian_registered_in_sync_checks():
    assert "check_wifi_guardian" in _registered_check_names()


def test_check_wifi_link_local_ipv6_registered_in_sync_checks():
    assert "check_wifi_link_local_ipv6" in _registered_check_names()


def test_check_avahi_jasper_control_ok_on_partial_timeout(monkeypatch):
    """avahi-browse can hang on old records of other speakers after it saw the
    local service. That still proves the advertisement."""
    monkeypatch.setattr(
        doctor_network.shutil,
        "which",
        lambda name: "/usr/bin/avahi-browse" if name == "avahi-browse" else None,
    )

    def fake_run(cmd, timeout=5.0):
        raise subprocess.TimeoutExpired(
            cmd,
            timeout,
            output=(
                "+ wlan0 IPv4 JTS jasper-control on jts5 _jasper-control._tcp local\n"
            ),
        )

    monkeypatch.setattr(doctor_network, "run", fake_run)

    r = doctor_network.check_avahi_jasper_control()

    assert r.status == "ok"
    assert r.reason == doctor_network.REASON_AVAHI_BROWSE_PARTIAL_TIMEOUT


def test_check_avahi_jasper_control_skips_without_avahi_browse(monkeypatch):
    """Without the tool nothing was observed, so this is not a failure."""
    monkeypatch.setattr(doctor_network.shutil, "which", lambda _name: None)

    r = doctor_network.check_avahi_jasper_control()

    assert r.status == "skipped"
    assert r.reason == doctor_network.REASON_AVAHI_BROWSE_MISSING


def test_check_avahi_jasper_control_fails_on_timeout_without_service(
    monkeypatch,
):
    monkeypatch.setattr(
        doctor_network.shutil,
        "which",
        lambda name: "/usr/bin/avahi-browse" if name == "avahi-browse" else None,
    )

    def fake_run(cmd, timeout=5.0):
        raise subprocess.TimeoutExpired(cmd, timeout, output="")

    monkeypatch.setattr(doctor_network, "run", fake_run)

    r = doctor_network.check_avahi_jasper_control()

    assert r.status == "fail"
    assert r.reason == doctor_network.REASON_AVAHI_BROWSE_TIMEOUT


@pytest.mark.parametrize(
    "kwargs, status, reason",
    [
        ({}, "ok", ""),
        # avahi renamed this speaker, so the household cannot find it by name.
        (
            {"collision": "1", "drift": "1", "avahi": "jts3-2.local"},
            "fail",
            doctor_network.REASON_IDENTITY_COLLISION,
        ),
        ({"drift": "1"}, "warn", doctor_network.REASON_IDENTITY_DRIFT),
    ],
    ids=["coherent", "collision", "drift"],
)
def test_check_identity_coherence_verdicts(
    monkeypatch, tmp_path, kwargs, status, reason
):
    _write_identity_env(tmp_path, monkeypatch, **kwargs)

    r = doctor_network.check_identity_coherence()

    assert r.status == status
    assert r.reason == reason


@pytest.mark.parametrize(
    "checked_age_sec", [7200.0, None], ids=["timer-stopped", "never-ran-this-boot"],
)
def test_check_identity_coherence_discloses_a_stale_snapshot(
    monkeypatch, tmp_path, checked_age_sec,
):
    _write_identity_env(tmp_path, monkeypatch, checked_age_sec=checked_age_sec)

    r = doctor_network.check_identity_coherence()

    assert r.status == "ok"
    assert r.reason == doctor_network.REASON_IDENTITY_SNAPSHOT_STALE


def test_check_identity_coherence_stale_collision_warns(monkeypatch, tmp_path):
    """An old snapshot cannot prove a collision now."""
    _write_identity_env(
        tmp_path, monkeypatch,
        collision="1", avahi="jts3-2.local", checked_age_sec=7200.0,
    )

    r = doctor_network.check_identity_coherence()

    assert r.status == "warn"
    assert r.reason == doctor_network.REASON_IDENTITY_COLLISION


@pytest.mark.parametrize(
    "reconciler_installed, status, reason",
    [
        (False, "skipped", doctor_network.REASON_IDENTITY_NOT_INSTALLED),
        (True, "warn", doctor_network.REASON_IDENTITY_FILE_MISSING),
    ],
    ids=["off-pi", "reconciler-installed"],
)
def test_check_identity_coherence_absent_file(
    monkeypatch, tmp_path, reconciler_installed, status, reason
):
    monkeypatch.setenv("JASPER_IDENTITY_FILE", str(tmp_path / "absent.env"))
    monkeypatch.setattr(
        doctor_network.os.path,
        "exists",
        lambda p: reconciler_installed
        and p == "/usr/local/sbin/jasper-identity-reconcile",
    )

    r = doctor_network.check_identity_coherence()

    assert r.status == status
    assert r.reason == reason


PLAN = derive_plan("10000000abcdef01")


@pytest.fixture(autouse=True)
def _available_usb_role(monkeypatch, tmp_path):
    monkeypatch.setattr(
        doctor_network,
        "current_usb_data_role",
        lambda: SimpleNamespace(
            gadget_available=True,
            management_transport_available=True,
            reboot_required=False,
            reason="available",
        ),
    )
    monkeypatch.setattr(doctor_network, "load_usb_network_plan", lambda: PLAN)
    monkeypatch.setattr(
        doctor_network, "attest_usb_network_plan", lambda plan: plan
    )
    monkeypatch.setattr(
        doctor_network,
        "observe_ipv4_cidr",
        lambda _iface: IPv4Observation(
            IPv4ObservationState.OBSERVED, cidr=PLAN.device_cidr
        ),
    )
    pending = tmp_path / "usb-network-pending"
    nm = tmp_path / "jts-usb.nmconnection"
    dnsmasq = tmp_path / "usbnet-dnsmasq.conf"
    nm.write_text(render_nmconnection(PLAN))
    dnsmasq.write_text(render_dnsmasq(PLAN))
    monkeypatch.setattr(doctor_network, "DEFAULT_PENDING_PATH", pending)
    monkeypatch.setattr(doctor_network, "DEFAULT_NM_PATH", nm)
    monkeypatch.setattr(doctor_network, "DEFAULT_DNSMASQ_PATH", dnsmasq)


def test_usbnet_address_plan_valid_and_consistent_is_ok():
    result = doctor_network._usbnet_address_plan()

    assert result.status == "ok"
    assert result.reason == ""


def test_usbnet_address_plan_missing_fails_without_blocking_wifi(monkeypatch):
    monkeypatch.setattr(
        doctor_network,
        "load_usb_network_plan",
        lambda: (_ for _ in ()).throw(UsbNetworkPlanError("missing")),
    )

    result = doctor_network._usbnet_address_plan()

    assert result.status == "fail"
    assert result.reason == doctor_network.REASON_USBNET_PLAN_INVALID


def test_usbnet_address_plan_attests_current_pi_identity(monkeypatch):
    monkeypatch.setattr(
        doctor_network,
        "attest_usb_network_plan",
        lambda _plan: (_ for _ in ()).throw(
            UsbNetworkPlanError("does not match this Pi CPU serial")
        ),
    )

    result = doctor_network._usbnet_address_plan()

    assert result.status == "fail"
    assert result.reason == doctor_network.REASON_USBNET_PLAN_INVALID


def test_usbnet_address_plan_projection_drift_fails(monkeypatch, tmp_path):
    drifted = tmp_path / "jts-usb.nmconnection"
    drifted.write_text("wrong generation\n")
    monkeypatch.setattr(doctor_network, "DEFAULT_NM_PATH", drifted)

    result = doctor_network._usbnet_address_plan()

    assert result.status == "fail"
    assert result.reason == doctor_network.REASON_USBNET_PLAN_PROJECTION_DRIFT


def test_usbnet_address_plan_pending_migration_is_ok(monkeypatch, tmp_path):
    pending = tmp_path / "pending"
    pending.write_text("pending\n")
    monkeypatch.setattr(doctor_network, "DEFAULT_PENDING_PATH", pending)

    result = doctor_network._usbnet_address_plan()

    assert result.status == "ok"
    assert result.reason == doctor_network.REASON_USBNET_PLAN_PENDING


def _stub_run(monkeypatch, table):
    """Match a call by the start of its command; any other call fails."""

    def run(cmd, timeout=5.0):
        for prefix, result in table.items():
            if tuple(cmd[: len(prefix)]) == prefix:
                return result
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="unstubbed call")

    monkeypatch.setattr(doctor_network, "run", run)


def test_usbnet_interface_kill_switched_no_iface_is_ok(monkeypatch, tmp_path):
    monkeypatch.setenv("JASPER_USB_NETWORK", "disabled")
    monkeypatch.setattr(
        doctor_network, "USBNET_SYS_CLASS_NET", tmp_path / "sys-class-net",
    )
    r = doctor_network._usbnet_interface()
    assert r.status == "ok"
    assert r.reason == doctor_network.REASON_USBNET_KILLSWITCHED


def test_usbnet_interface_kill_switched_but_iface_present_is_warn(monkeypatch, tmp_path):
    monkeypatch.setenv("JASPER_USB_NETWORK", "disabled")
    net_root = tmp_path / "sys-class-net"
    (net_root / "usb0").mkdir(parents=True)
    monkeypatch.setattr(doctor_network, "USBNET_SYS_CLASS_NET", net_root)
    r = doctor_network._usbnet_interface()
    assert r.status == "warn"
    assert r.reason == doctor_network.REASON_USBNET_IFACE_KILLSWITCH_DRIFT


def test_usbnet_interface_no_udc_pre_reboot_is_ok(monkeypatch, tmp_path):
    """Without a UDC the gadget cannot bind, so usb0 cannot exist yet.
    check_usb_data_role asks for the reboot."""
    monkeypatch.setenv("JASPER_USB_NETWORK", "enabled")
    monkeypatch.setattr(
        doctor_network, "USBNET_SYS_CLASS_NET", tmp_path / "sys-class-net",
    )
    # The directory exists but holds no controller.
    udc_dir = tmp_path / "udc"
    udc_dir.mkdir()
    monkeypatch.setenv("JASPER_UDC_CLASS_DIR", str(udc_dir))
    r = doctor_network._usbnet_interface()
    assert r.status == "skipped"
    assert r.reason == doctor_network.REASON_USBNET_NO_UDC


def test_usbnet_interface_absent_with_udc_is_fail(monkeypatch, tmp_path):
    """u_ether registers usb0 when the gadget binds, so a bound gadget always has
    usb0."""
    monkeypatch.setenv("JASPER_USB_NETWORK", "enabled")
    monkeypatch.setattr(
        doctor_network, "USBNET_SYS_CLASS_NET", tmp_path / "sys-class-net",
    )
    udc_dir = tmp_path / "udc"
    (udc_dir / "3f980000.usb").mkdir(parents=True)
    monkeypatch.setenv("JASPER_UDC_CLASS_DIR", str(udc_dir))
    r = doctor_network._usbnet_interface()
    assert r.status == "fail"
    assert r.reason == doctor_network.REASON_USBNET_BIND_FAILED


def test_usbnet_interface_intentional_host_role_is_ok(monkeypatch, tmp_path):
    monkeypatch.setenv("JASPER_USB_NETWORK", "enabled")
    monkeypatch.setattr(
        doctor_network, "USBNET_SYS_CLASS_NET", tmp_path / "sys-class-net"
    )
    monkeypatch.setattr(
        doctor_network,
        "current_usb_data_role",
        lambda: SimpleNamespace(
            gadget_available=False,
            management_transport_available=False,
            reboot_required=False,
            reason="shared_otg_usb_output_requires_host",
        ),
    )

    result = doctor_network._usbnet_interface()

    assert result.status == "skipped"
    assert result.reason == doctor_network.REASON_USBNET_NOT_APPLICABLE


def test_usbnet_interface_role_change_pending_is_ok(monkeypatch, tmp_path):
    monkeypatch.setenv("JASPER_USB_NETWORK", "enabled")
    monkeypatch.setattr(
        doctor_network, "USBNET_SYS_CLASS_NET", tmp_path / "sys-class-net"
    )
    monkeypatch.setattr(
        doctor_network,
        "current_usb_data_role",
        lambda: SimpleNamespace(
            gadget_available=False,
            management_transport_available=False,
            reboot_required=True,
            reason="role_change_pending_reboot",
        ),
    )

    r = doctor_network._usbnet_interface()
    assert r.status == "ok"
    assert r.reason == doctor_network.REASON_USBNET_ROLE_CHANGE_PENDING


@pytest.mark.parametrize(
    "ip_stdout,pending_exists,role_reboot_required,expected_reason",
    [
        pytest.param(
            "3: usb0    <no address>\n", True, False,
            "REASON_USBNET_ADDR_PENDING", id="addr_pending",
        ),
        pytest.param(
            f"3: usb0    inet {PLAN.device_cidr} brd {PLAN.broadcast_address} "
            "scope global usb0\n",
            False, True,
            "REASON_USBNET_ROLE_CHANGE_PENDING", id="role_change_pending",
        ),
    ],
)
def test_usbnet_interface_pending_rows_are_ok(
    monkeypatch, tmp_path, ip_stdout, pending_exists, role_reboot_required,
    expected_reason,
):
    """Both rows wait for a reboot after a change that is already applied (ADR-0233)."""
    monkeypatch.setenv("JASPER_USB_NETWORK", "enabled")
    net_root = tmp_path / "sys-class-net"
    (net_root / "usb0").mkdir(parents=True)
    monkeypatch.setattr(doctor_network, "USBNET_SYS_CLASS_NET", net_root)
    _stub_run(monkeypatch, {
        ("ip", "-4", "-o", "addr", "show", "dev", "usb0"):
            subprocess.CompletedProcess([], 0, stdout=ip_stdout, stderr=""),
    })
    pending = tmp_path / ("pending" if pending_exists else "no-such-pending")
    if pending_exists:
        pending.write_text("pending\n")
    monkeypatch.setattr(doctor_network, "DEFAULT_PENDING_PATH", pending)
    monkeypatch.setattr(
        doctor_network,
        "current_usb_data_role",
        lambda: SimpleNamespace(
            gadget_available=True,
            management_transport_available=True,
            reboot_required=role_reboot_required,
            reason="role_change_pending_reboot" if role_reboot_required else "available",
        ),
    )

    r = doctor_network._usbnet_interface()
    assert r.status == "ok"
    assert r.reason == getattr(doctor_network, expected_reason)


@pytest.mark.parametrize("carrier, reason", [
    ("1", doctor_network.REASON_USBNET_CARRIER_UP),
    ("0", doctor_network.REASON_USBNET_CARRIER_DOWN),
    (None, doctor_network.REASON_USBNET_CARRIER_UNKNOWN),
])
def test_usbnet_interface_present_with_address_is_ok(monkeypatch, tmp_path, carrier, reason):
    monkeypatch.setenv("JASPER_USB_NETWORK", "enabled")
    net_root = tmp_path / "sys-class-net"
    iface = net_root / "usb0"
    iface.mkdir(parents=True)
    if carrier is not None:
        (iface / "carrier").write_text(carrier + "\n")
    monkeypatch.setattr(doctor_network, "USBNET_SYS_CLASS_NET", net_root)
    _stub_run(monkeypatch, {
        ("ip", "-4", "-o", "addr", "show", "dev", "usb0"): subprocess.CompletedProcess(
            [], 0,
            stdout=f"3: usb0    inet {PLAN.device_cidr} brd {PLAN.broadcast_address} scope global usb0\n",
            stderr="",
        ),
    })
    r = doctor_network._usbnet_interface()
    assert r.status == "ok"
    assert r.reason == reason


def test_usbnet_interface_present_missing_address_is_fail(monkeypatch, tmp_path):
    monkeypatch.setenv("JASPER_USB_NETWORK", "enabled")
    net_root = tmp_path / "sys-class-net"
    iface = net_root / "usb0"
    iface.mkdir(parents=True)
    monkeypatch.setattr(doctor_network, "USBNET_SYS_CLASS_NET", net_root)
    _stub_run(monkeypatch, {
        ("ip", "-4", "-o", "addr", "show", "dev", "usb0"): subprocess.CompletedProcess(
            [], 0, stdout="3: usb0    <no address>\\n", stderr="",
        ),
    })
    r = doctor_network._usbnet_interface()
    assert r.status == "fail"
    assert r.reason == doctor_network.REASON_USBNET_ADDR_MISSING


def test_usbnet_interface_ip_command_failure_is_warn(monkeypatch, tmp_path):
    """sysfs says that usb0 exists, so `ip` failed because usb0 went away during the
    probe."""
    monkeypatch.setenv("JASPER_USB_NETWORK", "enabled")
    net_root = tmp_path / "sys-class-net"
    (net_root / "usb0").mkdir(parents=True)
    monkeypatch.setattr(doctor_network, "USBNET_SYS_CLASS_NET", net_root)
    _stub_run(monkeypatch, {
        ("ip", "-4", "-o", "addr", "show", "dev", "usb0"): subprocess.CompletedProcess(
            [], 1, stdout="", stderr="Device \"usb0\" does not exist.",
        ),
    })
    r = doctor_network._usbnet_interface()
    assert r.status == "warn"
    assert r.reason == doctor_network.REASON_USBNET_ADDR_PROBE_FAILED


def test_usbnet_nm_profile_skips_no_iface(monkeypatch, tmp_path):
    monkeypatch.setattr(
        doctor_network, "USBNET_SYS_CLASS_NET", tmp_path / "sys-class-net",
    )
    r = doctor_network._usbnet_nm_profile()
    assert r.status == "skipped"
    assert r.reason == doctor_network.REASON_USBNET_NOT_APPLICABLE


def test_usbnet_nm_profile_skips_no_nmcli(monkeypatch, tmp_path):
    net_root = tmp_path / "sys-class-net"
    (net_root / "usb0").mkdir(parents=True)
    monkeypatch.setattr(doctor_network, "USBNET_SYS_CLASS_NET", net_root)
    monkeypatch.setattr(doctor_network.shutil, "which", lambda name: None)
    r = doctor_network._usbnet_nm_profile()
    assert r.status == "skipped"
    assert r.reason == doctor_network.REASON_USBNET_SKIPPED_NO_NMCLI


def _with_usb0_and_nmcli(monkeypatch, tmp_path):
    net_root = tmp_path / "sys-class-net"
    (net_root / "usb0").mkdir(parents=True)
    monkeypatch.setattr(doctor_network, "USBNET_SYS_CLASS_NET", net_root)
    monkeypatch.setattr(
        doctor_network.shutil, "which", lambda name: "/usr/bin/nmcli",
    )


def test_usbnet_nm_profile_active_matches_is_ok(monkeypatch, tmp_path):
    _with_usb0_and_nmcli(monkeypatch, tmp_path)
    _stub_run(monkeypatch, {
        ("/usr/bin/nmcli", "-t", "-f", "TYPE,DEVICE,NAME"): subprocess.CompletedProcess(
            [], 0,
            stdout="tun:usb0:jts-usb\n802-11-wireless:wlan0:Home WiFi\n",
            stderr="",
        ),
    })
    r = doctor_network._usbnet_nm_profile()
    assert r.status == "ok"
    assert r.reason == ""


def test_usbnet_nm_profile_no_active_connection_on_usb0_is_fail(monkeypatch, tmp_path):
    _with_usb0_and_nmcli(monkeypatch, tmp_path)
    _stub_run(monkeypatch, {
        ("/usr/bin/nmcli", "-t", "-f", "TYPE,DEVICE,NAME"): subprocess.CompletedProcess(
            [], 0, stdout="802-11-wireless:wlan0:Home WiFi\n", stderr="",
        ),
    })
    r = doctor_network._usbnet_nm_profile()
    assert r.status == "fail"
    assert r.reason == doctor_network.REASON_USBNET_NM_PROFILE_MISSING


def test_usbnet_nm_profile_wrong_profile_on_usb0_is_fail(monkeypatch, tmp_path):
    _with_usb0_and_nmcli(monkeypatch, tmp_path)
    _stub_run(monkeypatch, {
        ("/usr/bin/nmcli", "-t", "-f", "TYPE,DEVICE,NAME"): subprocess.CompletedProcess(
            [], 0, stdout="tun:usb0:netplan-usb0-legacy\n", stderr="",
        ),
    })
    r = doctor_network._usbnet_nm_profile()
    assert r.status == "fail"
    assert r.reason == doctor_network.REASON_USBNET_NM_PROFILE_MISMATCH


def test_usbnet_nm_profile_nmcli_failure_is_warn(monkeypatch, tmp_path):
    _with_usb0_and_nmcli(monkeypatch, tmp_path)
    _stub_run(monkeypatch, {
        ("/usr/bin/nmcli", "-t", "-f", "TYPE,DEVICE,NAME"): subprocess.CompletedProcess(
            [], 1, stdout="", stderr="nmcli: command failed",
        ),
    })
    r = doctor_network._usbnet_nm_profile()
    assert r.status == "warn"
    assert r.reason == doctor_network.REASON_USBNET_NM_QUERY_FAILED


def test_usbnet_nm_profile_colon_bearing_name_mismatches(monkeypatch, tmp_path):
    _with_usb0_and_nmcli(monkeypatch, tmp_path)
    _stub_run(monkeypatch, {
        ("/usr/bin/nmcli", "-t", "-f", "TYPE,DEVICE,NAME"): subprocess.CompletedProcess(
            [], 0, stdout="tun:usb0:legacy\\:profile\n", stderr="",
        ),
    })
    r = doctor_network._usbnet_nm_profile()
    assert r.status == "fail"
    assert r.reason == doctor_network.REASON_USBNET_NM_PROFILE_MISMATCH


def test_usbnet_dhcp_unit_skips_no_systemctl(monkeypatch):
    monkeypatch.setattr(doctor_network.shutil, "which", lambda name: None)
    r = doctor_network._usbnet_dhcp_unit()
    assert r.status == "skipped"
    assert r.reason == doctor_network.REASON_USBNET_SKIPPED_NO_SYSTEMCTL


def test_usbnet_dhcp_unit_skips_not_installed(monkeypatch):
    monkeypatch.setattr(
        doctor_network.shutil, "which", lambda name: "/bin/systemctl",
    )
    _seed_unit_states(**{
        doctor_network.USBNET_DHCP_UNIT: {"load_state": "not-found"},
    })
    r = doctor_network._usbnet_dhcp_unit()
    assert r.status == "skipped"
    assert r.reason == doctor_network.REASON_USBNET_DHCP_NOT_INSTALLED


def test_usbnet_dhcp_unit_active_with_iface_present_is_ok(monkeypatch, tmp_path):
    monkeypatch.setattr(
        doctor_network.shutil, "which", lambda name: "/bin/systemctl",
    )
    net_root = tmp_path / "sys-class-net"
    (net_root / "usb0").mkdir(parents=True)
    monkeypatch.setattr(doctor_network, "USBNET_SYS_CLASS_NET", net_root)
    _seed_unit_states(**{
        doctor_network.USBNET_DHCP_UNIT: {
            "load_state": "loaded", "active_state": "active",
        },
    })
    r = doctor_network._usbnet_dhcp_unit()
    assert r.status == "ok"
    assert r.reason == ""


def test_usbnet_dhcp_unit_inactive_with_iface_absent_is_ok(monkeypatch, tmp_path):
    """With no usb0 the unit is correctly not started."""
    monkeypatch.setattr(
        doctor_network.shutil, "which", lambda name: "/bin/systemctl",
    )
    monkeypatch.setattr(
        doctor_network, "USBNET_SYS_CLASS_NET", tmp_path / "sys-class-net",
    )
    _seed_unit_states(**{
        doctor_network.USBNET_DHCP_UNIT: {
            "load_state": "loaded", "active_state": "inactive",
        },
    })
    r = doctor_network._usbnet_dhcp_unit()
    assert r.status == "ok"
    assert r.reason == doctor_network.REASON_USBNET_DHCP_IDLE


def test_usbnet_dhcp_unit_iface_present_but_unit_inactive_is_fail(monkeypatch, tmp_path):
    monkeypatch.setattr(
        doctor_network.shutil, "which", lambda name: "/bin/systemctl",
    )
    net_root = tmp_path / "sys-class-net"
    (net_root / "usb0").mkdir(parents=True)
    monkeypatch.setattr(doctor_network, "USBNET_SYS_CLASS_NET", net_root)
    _seed_unit_states(**{
        doctor_network.USBNET_DHCP_UNIT: {
            "load_state": "loaded", "active_state": "inactive",
        },
    })
    r = doctor_network._usbnet_dhcp_unit()
    assert r.status == "fail"
    assert r.reason == doctor_network.REASON_USBNET_DHCP_NOT_SERVING


def test_usbnet_dhcp_unit_iface_absent_but_unit_active_is_warn(monkeypatch, tmp_path):
    """The unit outlived usb0. No link is broken, because no interface is left."""
    monkeypatch.setattr(
        doctor_network.shutil, "which", lambda name: "/bin/systemctl",
    )
    monkeypatch.setattr(
        doctor_network, "USBNET_SYS_CLASS_NET", tmp_path / "sys-class-net",
    )
    _seed_unit_states(**{
        doctor_network.USBNET_DHCP_UNIT: {
            "load_state": "loaded", "active_state": "active",
        },
    })
    r = doctor_network._usbnet_dhcp_unit()
    assert r.status == "warn"
    assert r.reason == doctor_network.REASON_USBNET_DHCP_TEARDOWN_DRIFT


def test_usbnet_probe_skips_no_iface(monkeypatch, tmp_path):
    monkeypatch.setattr(
        doctor_network, "USBNET_SYS_CLASS_NET", tmp_path / "sys-class-net",
    )
    r = doctor_network._usbnet_management_probe()
    assert r.status == "skipped"
    assert r.reason == doctor_network.REASON_USBNET_NOT_APPLICABLE


def test_usbnet_probe_skips_no_nginx_site(monkeypatch, tmp_path):
    net_root = tmp_path / "sys-class-net"
    (net_root / "usb0").mkdir(parents=True)
    monkeypatch.setattr(doctor_network, "USBNET_SYS_CLASS_NET", net_root)
    monkeypatch.setattr(web, "NGINX_SITE", tmp_path / "absent.conf")
    r = doctor_network._usbnet_management_probe()
    assert r.status == "skipped"
    assert r.reason == doctor_network.REASON_USBNET_NGINX_NOT_INSTALLED


def _iface_and_nginx(monkeypatch, tmp_path):
    net_root = tmp_path / "sys-class-net"
    (net_root / "usb0").mkdir(parents=True)
    monkeypatch.setattr(doctor_network, "USBNET_SYS_CLASS_NET", net_root)
    site = tmp_path / "jasper.conf"
    site.write_text("# nginx site\n")
    monkeypatch.setattr(web, "NGINX_SITE", site)


@pytest.mark.parametrize(
    "check,address,http_reason,no_answer_reason",
    [
        (web.check_management_surface, "127.0.0.1",
         web.REASON_MANAGEMENT_HTTP_ERROR, web.REASON_MANAGEMENT_NO_ANSWER),
        (doctor_network._usbnet_management_probe, PLAN.device_address,
         doctor_network.REASON_USBNET_PROBE_HTTP_ERROR,
         doctor_network.REASON_USBNET_PROBE_NO_ANSWER),
    ],
    ids=["loopback", "usb"],
)
@pytest.mark.parametrize(
    "outcome", [200, 403, 502, 503, "bodyless", "refused", "timeout"],
)
def test_management_probes(
    monkeypatch, tmp_path, check, address, http_reason, no_answer_reason, outcome,
):
    _iface_and_nginx(monkeypatch, tmp_path)
    monkeypatch.setenv("JASPER_HOSTNAME", "jts3.local")
    url = f"http://{address}/system/"
    response = MagicMock(status=200)
    response.__enter__.return_value = response
    response.read.return_value = b"{}"
    failure = None
    if isinstance(outcome, int) and outcome != 200:
        failure = urllib.error.HTTPError(url, outcome, "failed", None, response)
    elif outcome == "bodyless":
        failure = urllib.error.HTTPError(url, 502, "failed", None, None)
    elif outcome == "refused":
        failure = urllib.error.URLError(ConnectionRefusedError(111, "refused"))
    elif outcome == "timeout":
        failure = TimeoutError()

    with patch("urllib.request.urlopen", return_value=response, side_effect=failure) as opened:
        result = check()

    expected_reason = (
        "" if outcome == 200 else
        no_answer_reason if outcome in ("refused", "timeout") else http_reason
    )
    assert (result.status, result.reason, result.speaker_silent) == (
        "ok" if outcome == 200 else "fail", expected_reason, False,
    )
    req = opened.call_args.args[0]
    assert req.full_url == url
    assert req.get_header("Host") == "jts3.local"
    assert opened.call_args.kwargs == {"timeout": 6.0}
    if isinstance(outcome, int):
        response.read.assert_called_once_with(512)
    else:
        response.read.assert_not_called()


def test_usbnet_probe_ipv4_inspection_error_fails_loudly(monkeypatch, tmp_path):
    _iface_and_nginx(monkeypatch, tmp_path)
    monkeypatch.setattr(
        doctor_network,
        "observe_ipv4_cidr",
        lambda _iface: IPv4Observation(
            IPv4ObservationState.ERROR, error="inspection denied"
        ),
    )

    result = doctor_network._usbnet_management_probe()

    assert result.status == "fail"
    assert result.reason == doctor_network.REASON_USBNET_PROBE_IPV4_UNREADABLE


def test_usbnet_probe_existing_interface_without_ipv4_fails(monkeypatch, tmp_path):
    _iface_and_nginx(monkeypatch, tmp_path)
    monkeypatch.setattr(
        doctor_network,
        "observe_ipv4_cidr",
        lambda _iface: IPv4Observation(IPv4ObservationState.NO_ADDRESS),
    )

    result = doctor_network._usbnet_management_probe()

    assert result.status == "fail"
    assert result.reason == doctor_network.REASON_USBNET_PROBE_NO_ADDRESS


def _wifi_case_regdom_ok_unlabeled_phy(monkeypatch, tmp_path):
    _patch_doctor_iw_reg_get(
        monkeypatch,
        """global
country US: DFS-FCC
\t(2400 - 2472 @ 40), (N/A, 30), (N/A)

phy#0
country 99: DFS-UNSET
\t(2402 - 2482 @ 40), (6, 20), (N/A)
""",
    )
    return doctor_network.check_wifi_regdom()


def _wifi_case_regdom_warns_country_unset(monkeypatch, tmp_path):
    _patch_doctor_iw_reg_get(
        monkeypatch,
        """global
country 00: DFS-UNSET

phy#0
country 99: DFS-UNSET
""",
    )
    return doctor_network.check_wifi_regdom()


def _wifi_case_regdom_skips(stdout, returncode):
    def _case(monkeypatch, tmp_path):
        _patch_doctor_iw_reg_get(monkeypatch, stdout, returncode=returncode)
        return doctor_network.check_wifi_regdom()

    return _case


def _wifi_case_regdom_ok_no_phy(monkeypatch, tmp_path):
    _patch_doctor_iw_reg_get(
        monkeypatch,
        """global
country DE: DFS-ETSI
""",
    )
    return doctor_network.check_wifi_regdom()


def _wifi_case_guardian_ok_stash_matches_active(monkeypatch, tmp_path):
    stash = tmp_path / "wifi_guardian.env"
    stash.write_text(
        "JASPER_WIFI_SSID=Home\nJASPER_WIFI_PSK=p\nJASPER_WIFI_KEY_MGMT=wpa-psk\n",
    )
    monkeypatch.setenv("JASPER_WIFI_STASH_FILE", str(stash))
    _patch_doctor_nmcli(
        monkeypatch,
        ["802-11-wireless:wlan0:Home\n", "802-11-wireless.ssid:Home\n"],
    )
    return doctor_network.check_wifi_guardian()


def _wifi_case_guardian_ok_ethernet_only(monkeypatch, tmp_path):
    monkeypatch.setenv("JASPER_WIFI_STASH_FILE", str(tmp_path / "missing.env"))
    _patch_doctor_nmcli(monkeypatch, ["802-3-ethernet:eth0:Wired connection 1\n"])
    return doctor_network.check_wifi_guardian()


def _wifi_case_guardian_warns_stash_missing_but_active(monkeypatch, tmp_path):
    monkeypatch.setenv("JASPER_WIFI_STASH_FILE", str(tmp_path / "missing.env"))
    _patch_doctor_nmcli(monkeypatch, ["802-11-wireless:wlan0:Home\n", "802-11-wireless.ssid:Home\n"])
    return doctor_network.check_wifi_guardian()


def _wifi_case_guardian_warns_ssid_drift(monkeypatch, tmp_path):
    stash = tmp_path / "wifi_guardian.env"
    stash.write_text(
        "JASPER_WIFI_SSID=Home\nJASPER_WIFI_PSK=p\nJASPER_WIFI_KEY_MGMT=wpa-psk\n",
    )
    monkeypatch.setenv("JASPER_WIFI_STASH_FILE", str(stash))
    _patch_doctor_nmcli(monkeypatch, ["802-11-wireless:wlan0:Cafe\n", "802-11-wireless.ssid:Cafe\n"])
    return doctor_network.check_wifi_guardian()


def _wifi_case_guardian_matches_colon_ssid(monkeypatch, tmp_path):
    stash = tmp_path / "wifi_guardian.env"
    stash.write_text(
        "JASPER_WIFI_SSID=Home:5G\nJASPER_WIFI_PSK=p\nJASPER_WIFI_KEY_MGMT=wpa-psk\n",
    )
    monkeypatch.setenv("JASPER_WIFI_STASH_FILE", str(stash))
    _patch_doctor_nmcli(
        monkeypatch,
        [
            # nmcli -t escapes the colon.
            "802-11-wireless:wlan0:Home\\:5G\n",
            # The SSID lookup fails, so the check uses the profile name.
            _mock_nmcli_proc(returncode=1),
        ],
    )
    return doctor_network.check_wifi_guardian()


def _wifi_case_guardian_warns_active_wifi_missing(monkeypatch, tmp_path):
    stash = tmp_path / "wifi_guardian.env"
    stash.write_text(
        "JASPER_WIFI_SSID=Home\nJASPER_WIFI_PSK=p\nJASPER_WIFI_KEY_MGMT=wpa-psk\n",
    )
    monkeypatch.setenv("JASPER_WIFI_STASH_FILE", str(stash))
    _patch_doctor_nmcli(monkeypatch, [""])
    return doctor_network.check_wifi_guardian()


def _wifi_case_guardian_skipped_without_nmcli(monkeypatch, tmp_path):
    monkeypatch.setattr(shutil, "which", lambda name: None if name == "nmcli" else f"/usr/bin/{name}")
    return doctor_network.check_wifi_guardian()


def _wifi_case_link_local_ipv6_ok(monkeypatch, tmp_path):
    _patch_doctor_nmcli(
        monkeypatch,
        ["802-11-wireless:wlan0:Home\n", "link-local\n", "2: wlan0    inet6 fe80::1/64 scope link\n"],
    )
    return doctor_network.check_wifi_link_local_ipv6()


def _wifi_case_link_local_ipv6_warns_ignores_ipv6(monkeypatch, tmp_path):
    _patch_doctor_nmcli(monkeypatch, ["802-11-wireless:wlan0:Home\\:5G\n", "ignore\n"])
    return doctor_network.check_wifi_link_local_ipv6()


def _wifi_case_link_local_ipv6_warns_link_local_missing(monkeypatch, tmp_path):
    _patch_doctor_nmcli(monkeypatch, ["802-11-wireless:wlan0:Home\n", "auto\n", ""])
    return doctor_network.check_wifi_link_local_ipv6()


_N = doctor_network


@pytest.mark.parametrize(
    "setup, expected_status, expected_reason",
    [
        pytest.param(_wifi_case_regdom_ok_unlabeled_phy, "ok", "", id="test_check_wifi_regdom_ok_when_global_country_valid_and_phy_unlabeled"),
        pytest.param(_wifi_case_regdom_warns_country_unset, "warn", _N.REASON_REGDOM_UNSET, id="test_check_wifi_regdom_warns_when_global_country_unset"),
        pytest.param(_wifi_case_regdom_skips("", 1), "skipped", _N.REASON_REGDOM_PROBE_FAILED, id="test_check_wifi_regdom_skips_when_no_country_was_observed[probe-failed]"),
        pytest.param(_wifi_case_regdom_skips("global\n", 0), "skipped", _N.REASON_REGDOM_UNPARSEABLE, id="test_check_wifi_regdom_skips_when_no_country_was_observed[no-global-country]"),
        pytest.param(_wifi_case_regdom_ok_no_phy, "ok", "", id="test_check_wifi_regdom_ok_with_valid_global_and_no_phy"),
        pytest.param(_wifi_case_guardian_ok_stash_matches_active, "ok", "", id="test_check_wifi_guardian_ok_when_stash_matches_active"),
        pytest.param(_wifi_case_guardian_ok_ethernet_only, "skipped", _N.REASON_GUARDIAN_NOT_APPLICABLE, id="test_check_wifi_guardian_ok_ethernet_only"),
        pytest.param(_wifi_case_guardian_warns_stash_missing_but_active, "warn", _N.REASON_GUARDIAN_STASH_MISSING, id="test_check_wifi_guardian_warns_when_stash_missing_but_active"),
        pytest.param(_wifi_case_guardian_warns_ssid_drift, "warn", _N.REASON_GUARDIAN_SSID_DRIFT, id="test_check_wifi_guardian_warns_on_ssid_drift"),
        pytest.param(_wifi_case_guardian_matches_colon_ssid, "ok", "", id="test_check_wifi_guardian_matches_colon_ssid"),
        pytest.param(_wifi_case_guardian_warns_active_wifi_missing, "warn", _N.REASON_GUARDIAN_NO_ACTIVE_WIFI, id="test_check_wifi_guardian_warns_when_active_wifi_missing"),
        pytest.param(_wifi_case_guardian_skipped_without_nmcli, "skipped", _N.REASON_GUARDIAN_SKIPPED_NO_NMCLI, id="test_check_wifi_guardian_skipped_without_nmcli"),
        pytest.param(_wifi_case_link_local_ipv6_ok, "ok", "", id="test_check_wifi_link_local_ipv6_ok"),
        pytest.param(_wifi_case_link_local_ipv6_warns_ignores_ipv6, "warn", _N.REASON_IPV6_METHOD_DISABLED, id="test_check_wifi_link_local_ipv6_warns_when_profile_ignores_ipv6"),
        pytest.param(_wifi_case_link_local_ipv6_warns_link_local_missing, "warn", _N.REASON_IPV6_LINK_LOCAL_MISSING, id="test_check_wifi_link_local_ipv6_warns_when_link_local_missing"),
    ],
)
def test_check_wifi_status(monkeypatch, tmp_path, setup, expected_status, expected_reason):
    r = setup(monkeypatch, tmp_path)

    assert r.status == expected_status
    assert r.reason == expected_reason


@pytest.mark.parametrize(
    "statuses, reported",
    [
        (("ok", "skipped", "skipped", "ok", "skipped"), 1),
        (("ok", "ok", "warn", "fail", "ok"), 3),
        (("ok", "ok", "warn", "ok", "ok"), 2),
        (("ok", "raise", "warn", "ok", "ok"), 1),
    ],
    ids=["usb0-absent", "first-fail-wins", "warn-without-fail", "raise-fails-one-stage"],
)
def test_usb_management_network_is_one_row_for_its_worst_stage(
    monkeypatch, statuses, reported,
):
    def stage(i, status):
        bad = status in ("warn", "fail")

        def run_stage():
            if status == "raise":
                raise OSError("boom")
            return CheckResult(f"stage{i}", status, "d", reason=f"r{i}" if bad else "")

        run_stage.__name__ = f"stage{i}"
        return run_stage

    monkeypatch.setattr(
        doctor_network, "_USBNET_STAGES",
        tuple(stage(i, s) for i, s in enumerate(statuses)),
    )
    r = doctor_network.check_usb_management_network()
    raised = statuses[reported] == "raise"
    assert r.status == ("fail" if raised else statuses[reported])
    assert r.reason == (
        doctor_network.REASON_USBNET_STAGE_RAISED if raised
        else f"r{reported}" if r.status in ("warn", "fail") else ""
    )
    expected = {f"stage{i}": ("fail" if s == "raise" else s) for i, s in enumerate(statuses)}
    if raised:
        expected[f"stage{reported}.error"] = "OSError"
    assert r.evidence == expected
