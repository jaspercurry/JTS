# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""NetworkManager Wi-Fi operations and guardian persistence.

PSKs travel only through nmcli's stdin. Failed connections clean up newly
created profiles before reactivating the previous network.
"""
from __future__ import annotations

import logging
import os
import re
import shlex
import subprocess
import time
from typing import Any

from jasper.platform.restart_broker import manage_units
from jasper.platform.atomic_io import read_json_mapping
from jasper.platform.json_fields import as_float
from jasper.platform.log_event import log_event
from jasper.platform.logging_setup import configure_logging
from jasper.platform.secret_redaction import redact_secrets
from . import wifi_guardian_persistence, wifi_scan_repair

logger = logging.getLogger(__name__)


class InvalidPassword(ValueError):
    """The password cannot be passed to nmcli's line-oriented prompt."""


_STASH_PATH = os.environ.get(
    "JASPER_WIFI_STASH_FILE", wifi_guardian_persistence.DEFAULT_PATH,
)


# Seconds. Most nmcli reads are sub-second; a scan blocks until results are ready, within
# 6-10 s on a Pi 5 + Realtek 8821CU.
_DEFAULT_NMCLI_TIMEOUT = 10
_SCAN_TIMEOUT = 20
# `nmcli --wait N` blocks until the connection activates OR N seconds pass; 30 s is enough
# for slow APs.
_CONNECT_WAIT = 30
_CONNECT_TIMEOUT = 45
# If the previous network is in range, NM brings it up in 5-8 s.
_ROLLBACK_WAIT = 20
_ROLLBACK_TIMEOUT = 30
_CONNECT_CLEANUP_TIMEOUT = 10
_SCAN_HEALTH_JOURNAL_LINES = 120
_SCAN_REPAIR_IFACE = os.environ.get("JASPER_WIFI_SCAN_REPAIR_IFACE", "wlan0")
_SCAN_REPAIR_UNIT = "jasper-wifi-scan-repair.service"
_SCAN_REPAIR_RETRY_DELAYS = (2.0, 3.0)
_NM_AUTOCONNECT_RETRIES_FOREVER = "0"
_SSID_FIELD = "802-11-wireless.ssid"
_PSK_FIELD = "802-11-wireless-security.psk"
_KEY_MGMT_FIELD = "802-11-wireless-security.key-mgmt"


_SCAN_REPAIR_ROOT_TIMEOUT = 20.0


def _run_nmcli(
    cmd: list[str],
    *,
    timeout: float = _DEFAULT_NMCLI_TIMEOUT,
    log_argv: bool = True,
    stdin_secret: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run an nmcli command; a timeout becomes a CompletedProcess with returncode 124.

    `stdin_secret` is written to the child's stdin, never put on argv: pair it with `--ask`
    so nmcli prompts for the missing secret. No argv element is ever a secret, so logging
    argv is always safe; `log_argv=False` just quiets frequent state probes."""
    if log_argv:
        logger.info("nmcli: %s", shlex.join(cmd))
    try:
        return subprocess.run(
            cmd,
            input=f"{stdin_secret}\n" if stdin_secret is not None else None,
            check=False,
            timeout=timeout,
            capture_output=True,
            text=True,
        )
    except subprocess.TimeoutExpired as e:
        log_event(
            logger,
            "wifi.nmcli_timeout",
            timeout=timeout,
            argv=shlex.join(cmd),
            level=logging.WARNING,
        )
        return subprocess.CompletedProcess(
            args=cmd, returncode=124,
            stdout=(e.stdout or b"").decode("utf-8", "replace") if isinstance(e.stdout, bytes) else (e.stdout or ""),
            stderr="Timed out waiting for nmcli",
        )


def _harden_wifi_profile(profile_name: str) -> None:
    """Best-effort NetworkManager resilience settings for JTS-owned WiFi.

    `802-11-wireless.powersave 2` is off: radio sleeps stall AirPlay 2's UDP, which has no
    retransmit.

    `connection.autoconnect-retries 0` is NetworkManager's "retry forever" value: `-1` falls
    back to NM's global default, and a long router flap can exhaust those retries before the
    AP is healthy again. `ipv6.method link-local` keeps mDNS fast for `.local` hostnames
    without routed IPv6; iOS/macOS clients otherwise wait on IPv6 mDNS before falling back to
    IPv4 when the profile is set to `ignore`.

    A hardening failure MUST NOT turn a successful user connect into a failed one. The
    guardian (`harden_profile`) writes the same key set;
    tests/net/test_wifi_profile_hardening_contract.py guards the drift.
    """
    try:
        proc = _run_nmcli(
            [
                "nmcli", "connection", "modify", profile_name,
                "connection.autoconnect", "yes",
                "connection.autoconnect-retries", _NM_AUTOCONNECT_RETRIES_FOREVER,
                "802-11-wireless.powersave", "2",
                "ipv6.method", "link-local",
            ],
            timeout=10,
        )
    except OSError as exc:
        # e.g. nmcli not on PATH.
        log_event(
            logger,
            "wifi.profile_harden_failed",
            profile=profile_name,
            err=f"{type(exc).__name__}: {exc}",
            level=logging.WARNING,
        )
        return
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip().splitlines()
        log_event(
            logger,
            "wifi.profile_harden_failed",
            profile=profile_name,
            err=err[0] if err else "unknown",
            level=logging.WARNING,
        )


def _parse_terse(line: str) -> list[str]:
    """Split an `nmcli -t` colon-separated line, respecting `\\:` escapes embedded in field
    values (BSSIDs use them, and SSIDs occasionally too)."""
    fields: list[str] = []
    cur: list[str] = []
    i = 0
    while i < len(line):
        c = line[i]
        if c == "\\" and i + 1 < len(line):
            cur.append(line[i + 1])
            i += 2
        elif c == ":":
            fields.append("".join(cur))
            cur = []
            i += 1
        else:
            cur.append(c)
            i += 1
    fields.append("".join(cur))
    return fields


def _devices() -> list[tuple[str, str]]:
    """(type, state) of each device NetworkManager sees; raises when nmcli fails."""
    proc = _run_nmcli(
        ["nmcli", "-t", "-f", "TYPE,STATE", "device", "status"],
        timeout=5, log_argv=False,
    )
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout or "").strip() or "nmcli failed")
    rows = map(_parse_terse, proc.stdout.splitlines())
    return [(row[0], row[1]) for row in rows if len(row) >= 2]


def _profile_fields(
    profile_name: str, *fields: str, secrets: bool = False,
) -> dict[str, str]:
    """The given fields of a saved connection profile; {} when nmcli fails.

    ``secrets`` adds ``nmcli -s``, which root, or jasper-web through its polkit
    grant, needs to read the PSK. Without it no PSK reaches this process.

    nmcli prints a single profile in multiline mode, where ``-t`` escapes nothing: a value
    is all of the line after the first ``:``."""
    proc = _run_nmcli(
        ["nmcli", *(["-s"] if secrets else []), "-t", "-f", ",".join(fields),
         "connection", "show", profile_name],
        timeout=5, log_argv=False,
    )
    if proc.returncode != 0:
        return {}
    rows = (line.partition(":") for line in proc.stdout.splitlines())
    return {field: value for field, colon, value in rows if colon}


def _radio_on() -> bool:
    proc = _run_nmcli(["nmcli", "radio", "wifi"], timeout=5, log_argv=False)
    if proc.returncode != 0:
        return False
    return proc.stdout.strip().lower() == "enabled"


def _current_wifi() -> dict[str, Any] | None:
    """The currently-active WiFi connection, or None if none is up."""
    proc = _run_nmcli(
        ["nmcli", "-t", "-f", "NAME,UUID,TYPE,DEVICE",
         "connection", "show", "--active"],
        timeout=5, log_argv=False,
    )
    if proc.returncode != 0:
        return None
    profile_name = None
    device = None
    for line in proc.stdout.splitlines():
        fields = _parse_terse(line)
        if len(fields) >= 4 and fields[2] in ("802-11-wireless", "wifi"):
            profile_name = fields[0]
            device = fields[3]
            break
    if not profile_name:
        return None

    profile = _profile_fields(profile_name, _SSID_FIELD, _KEY_MGMT_FIELD)

    signal = None
    proc3 = _run_nmcli(
        ["nmcli", "-t", "-f", "IN-USE,SIGNAL,SSID", "device", "wifi", "list",
         "ifname", device or ""],
        timeout=5, log_argv=False,
    )
    if proc3.returncode == 0:
        for line in proc3.stdout.splitlines():
            fields = _parse_terse(line)
            if len(fields) >= 3 and fields[0] == "*":
                try:
                    signal = int(fields[1])
                except ValueError:
                    pass
                break

    ip = None
    if device:
        proc4 = _run_nmcli(
            ["nmcli", "-t", "-f", "IP4.ADDRESS", "device", "show", device],
            timeout=5, log_argv=False,
        )
        if proc4.returncode == 0:
            for line in proc4.stdout.splitlines():
                fields = _parse_terse(line)
                if len(fields) >= 2 and fields[0].startswith("IP4.ADDRESS") and fields[1]:
                    ip = fields[1].split("/", 1)[0]
                    break

    return {
        "ssid": profile.get(_SSID_FIELD) or profile_name,
        "profileName": profile_name,
        "device": device,
        "security": _pretty_security(profile.get(_KEY_MGMT_FIELD, "")),
        "signal": signal,
        "ip": ip,
    }


def _list_saved() -> list[dict[str, Any]]:
    """The saved WiFi connection profiles, sorted by SSID.

    An NM profile's NAME (what activate / delete operate on) can differ from its SSID (what
    the user recognizes): profiles seeded by netplan, which is what Pi Imager's WiFi setup
    writes, are named `netplan-wlan0-<ssid>`. So both are returned."""
    proc = _run_nmcli(
        ["nmcli", "-t", "-f", "NAME,UUID,TYPE,AUTOCONNECT",
         "connection", "show"],
        timeout=5, log_argv=False,
    )
    if proc.returncode != 0:
        return []
    saved: list[dict[str, Any]] = []
    for line in proc.stdout.splitlines():
        fields = _parse_terse(line)
        if len(fields) < 4 or fields[2] not in ("802-11-wireless", "wifi"):
            continue
        name, uuid, _ctype, autoconnect = fields[0], fields[1], fields[2], fields[3]
        saved.append({
            "name": name,
            "ssid": _ssid_for_profile(name) or name,
            "uuid": uuid,
            "autoconnect": autoconnect.lower() == "yes",
        })
    saved.sort(key=lambda p: p["ssid"].lower())
    return saved


# nmcli sometimes reports 101+ on saturated meters.
_SIGNAL_MAX = 100


def _parse_scan_list(stdout: str) -> list[dict[str, Any]]:
    """Parse `nmcli -t ... device wifi list` output into UI rows. Hidden networks (empty SSID)
    are left out; users join them through the manual-entry flow."""
    by_ssid: dict[str, dict[str, Any]] = {}
    for line in stdout.splitlines():
        fields = _parse_terse(line)
        if len(fields) < 8:
            continue
        in_use, bssid, ssid, _mode, chan, _rate, signal_s, security = fields[:8]
        if not ssid:  # hidden — skip from the scan list
            continue
        try:
            signal = min(int(signal_s), _SIGNAL_MAX)
        except ValueError:
            signal = 0
        entry = {
            "ssid": ssid,
            "bssid": bssid,
            "channel": chan,
            "signal": signal,
            "security": _pretty_security(security or "--"),
            "secured": security not in ("", "--"),
            "inUse": in_use == "*",
        }
        # One row per SSID. Prefer the active BSSID, so the current network stays in-use even
        # when a stronger AP with the same SSID is visible.
        prev = by_ssid.get(ssid)
        if (
            prev is None
            or entry["inUse"]
            or (not prev.get("inUse") and entry["signal"] > prev["signal"])
        ):
            by_ssid[ssid] = entry

    networks = list(by_ssid.values())
    networks.sort(key=lambda n: (-n["signal"], n["ssid"].lower()))
    return networks


def _filter_available_networks(
    networks: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    return [network for network in networks if not network.get("inUse")]


def _recent_kernel_scan_suppressed() -> bool | None:
    """Whether recent kernel logs show the Pi 5 brcmfmac scan-suppression signature; None when
    the probe is unavailable. Never raises: scan health is diagnostic."""
    try:
        proc = subprocess.run(
            [
                "journalctl", "-k", "-b", "-n",
                str(_SCAN_HEALTH_JOURNAL_LINES), "--no-pager",
            ],
            check=False,
            timeout=2,
            capture_output=True,
            text=True,
        )
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    return wifi_scan_repair.text_mentions_scan_suppression(proc.stdout, proc.stderr)


def _scan_report(
    *,
    raw_networks: list[dict[str, Any]],
    rescan_proc: subprocess.CompletedProcess[str],
    list_proc: subprocess.CompletedProcess[str],
    recent_suppression_log: bool | None,
    repair: dict[str, Any] | None = None,
) -> dict[str, Any]:
    available_networks = _filter_available_networks(raw_networks)
    only_current = (
        len(raw_networks) == 1 and bool(raw_networks[0].get("inUse"))
    )
    nmcli_mentions_suppression = wifi_scan_repair.text_mentions_scan_suppression(
        rescan_proc.stdout, rescan_proc.stderr,
        list_proc.stdout, list_proc.stderr,
    )
    driver_suppressed = nmcli_mentions_suppression or (
        recent_suppression_log is True
        and (only_current or rescan_proc.returncode != 0 or list_proc.returncode != 0)
    )

    reason: str | None = None
    if driver_suppressed:
        reason = "driver_scan_suppressed"
    elif list_proc.returncode != 0:
        reason = "nmcli_scan_failed"
    elif rescan_proc.returncode != 0:
        reason = "nmcli_rescan_failed"

    degraded = reason is not None
    scan = {
        "ok": not degraded,
        "degraded": degraded,
        "suspect": only_current and not degraded,
        "reason": reason,
        "debug": {
            "rescanReturncode": rescan_proc.returncode,
            "listReturncode": list_proc.returncode,
            "networkCount": len(available_networks),
            "rawNetworkCount": len(raw_networks),
            "filteredCurrentCount": len(raw_networks) - len(available_networks),
            "onlyCurrentNetwork": only_current,
            "recentSuppressionLog": recent_suppression_log,
        },
    }
    if repair is not None:
        scan["repair"] = repair
    return {"networks": available_networks, "scan": scan}


def _scan_networks_report_once(
    *,
    repair: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Trigger a fresh scan once and return networks plus scan health.

    The health block keeps definite driver suppression apart from the softer "we only saw the
    current network": some homes really have one SSID in range."""
    # Without the rescan, the kernel-side cache can be stale by minutes on a quiet network.
    # The list call below is what blocks for results.
    rescan_proc = _run_nmcli(
        ["nmcli", "device", "wifi", "rescan"],
        timeout=_SCAN_TIMEOUT, log_argv=False,
    )
    # Without this settle delay, the list call sometimes returns the pre-rescan cache.
    time.sleep(1.5)

    proc = _run_nmcli(
        ["nmcli", "-t", "-f", "IN-USE,BSSID,SSID,MODE,CHAN,RATE,SIGNAL,SECURITY",
         "device", "wifi", "list"],
        timeout=_SCAN_TIMEOUT, log_argv=False,
    )
    if proc.returncode != 0:
        raw_networks: list[dict[str, Any]] = []
    else:
        raw_networks = _parse_scan_list(proc.stdout)
    return _scan_report(
        raw_networks=raw_networks,
        rescan_proc=rescan_proc,
        list_proc=proc,
        recent_suppression_log=_recent_kernel_scan_suppressed(),
        repair=repair,
    )


def _read_scan_repair_state() -> dict[str, Any]:
    return read_json_mapping(wifi_scan_repair.DEFAULT_STATE_PATH) or {}


def _repair_scan_suppression(iface: str) -> dict[str, Any]:
    """Start the root scan-repair unit (``jasper.net.wifi_scan_repair``) and
    read its verdict from the helper's state file."""
    started_at = time.time()
    resp = manage_units(
        _SCAN_REPAIR_UNIT,
        verb="start",
        reason="wifi-scan-suppressed",
        no_block=False,
        timeout=_SCAN_REPAIR_ROOT_TIMEOUT,
    )
    result: dict[str, Any] = {
        "iface": iface,
        "attempted": False,
        "reason": "root_unit_start_failed",
        "unit": _SCAN_REPAIR_UNIT,
        "broker": resp,
    }
    if not resp.get("ok"):
        return result

    result["reason"] = "root_unit_started"
    state = _read_scan_repair_state()
    state_iface = state.get("iface")
    last_attempt_at = as_float(state.get("lastAttemptAt")) or 0.0
    if state_iface == iface and last_attempt_at >= started_at - 1.0:
        result["attempted"] = True
        result["ack"] = bool(state.get("lastAck"))
        if state.get("lastReason"):
            result["reason"] = str(state["lastReason"])
        if state.get("error"):
            result["error"] = str(state["error"])
    elif state.get("nextAllowedAt") is not None:
        next_allowed_at = as_float(state.get("nextAllowedAt"))
        remaining = (
            max(0.0, next_allowed_at - time.time())
            if next_allowed_at is not None
            else 0.0
        )
        result["reason"] = "cooldown"
        result["cooldownRemaining"] = round(remaining, 3)
    return result


def scan_networks_report(*, allow_repair: bool = True) -> dict[str, Any]:
    """Trigger a fresh scan and optionally repair Pi 5 scan suppression."""
    report = _scan_networks_report_once()
    if not allow_repair or report["scan"].get("reason") != "driver_scan_suppressed":
        return report

    repair_dict = _repair_scan_suppression(_SCAN_REPAIR_IFACE)
    if not (repair_dict.get("attempted") and repair_dict.get("ack")):
        report["scan"]["repair"] = repair_dict
        return report

    last_report = report
    for delay_s in _SCAN_REPAIR_RETRY_DELAYS:
        time.sleep(delay_s)
        last_report = _scan_networks_report_once(repair=repair_dict)
        if not last_report["scan"].get("degraded"):
            return last_report
    return last_report


def _pretty_security(raw: str) -> str:
    """Map nmcli security strings to short display labels.

    `nmcli dev wifi list` SECURITY column: '', '--', 'WPA1', 'WPA2', 'WPA1 WPA2', 'WPA3',
    'WPA2 802.1X', 'WEP'. `key-mgmt` from `nmcli connection show`: 'none', 'wpa-psk',
    'wpa-eap', 'sae' (WPA3), 'wpa-psk wpa-eap'."""
    if not raw or raw in ("--", "none"):
        return "Open"
    raw_upper = raw.upper()
    if "802.1X" in raw_upper or "EAP" in raw_upper:
        return "WPA-Enterprise"  # we don't support connecting to these in v1
    if "SAE" in raw_upper or "WPA3" in raw_upper:
        return "WPA3"
    if "WPA-PSK" in raw_upper or "WPA2" in raw_upper or "WPA1" in raw_upper:
        return "WPA2"
    if "WEP" in raw_upper:
        return "WEP"
    return raw


def _profile_exists(name: str) -> bool:
    """True if a connection profile with this name already exists. A failed connect deletes
    only a profile that did not exist before the attempt."""
    proc = _run_nmcli(
        ["nmcli", "-t", "-f", "NAME", "connection", "show"],
        timeout=5, log_argv=False,
    )
    if proc.returncode != 0:
        return False
    for line in proc.stdout.splitlines():
        fields = _parse_terse(line)
        if fields and fields[0] == name:
            return True
    return False


def _connect_wifi_command(
    ssid: str,
    password: str | None,
    *,
    hidden: bool = False,
) -> list[str]:
    """Build the nmcli argv for a new-network connect. The PSK never appears here: `--ask`
    makes nmcli prompt for it, and `_run_nmcli(..., stdin_secret=password)` feeds it."""
    cmd = ["nmcli", "--wait", str(_CONNECT_WAIT)]
    if password:
        cmd.append("--ask")
    cmd += ["device", "wifi", "connect", ssid]
    if hidden:
        cmd.extend(["hidden", "yes"])
    return cmd


def _readable_nmcli_error(
    proc: subprocess.CompletedProcess[str], password: str | None = None,
) -> str:
    err = (proc.stderr or proc.stdout or "").strip() or "Connection failed"
    # Scrub any echoed PSK BEFORE trimming/returning: nmcli can echo the submitted password in
    # error text, and this string is both logged and shipped to the browser. The literal covers
    # an echo the shapes cannot see; the shapes cover the echo we hold no literal for.
    err = redact_secrets(err, (password or "",))
    # Trim nmcli's "Error: " prefix and "Connection activation failed: (NN) " wrapper.
    err = re.sub(r"^Error:\s*", "", err)
    err = re.sub(r"^Connection activation failed:\s*\(\d+\)\s*", "", err)
    if err.lower().startswith("secrets were required"):
        return "Wrong or missing password."
    return err.splitlines()[0].rstrip(".") + "." if err else "Connection failed."


def _looks_like_ssid_lookup_failure(message: str) -> bool:
    msg = message.lower()
    return any(
        marker in msg
        for marker in (
            "no network with ssid",
            "ssid not found",
            "no wifi network",
            "no wi-fi network",
            "not found",
        )
    )


def _read_profile_secrets(profile_name: str) -> tuple[str, str, str] | None:
    """``(ssid, psk, key_mgmt)`` of a saved NM profile, from NetworkManager's
    own keyfile; None when nmcli fails or the profile has no SSID."""
    profile = _profile_fields(
        profile_name, _SSID_FIELD, _PSK_FIELD, _KEY_MGMT_FIELD, secrets=True,
    )
    ssid = profile.get(_SSID_FIELD)
    if not ssid:
        return None
    return (
        ssid,
        profile.get(_PSK_FIELD, ""),
        (profile.get(_KEY_MGMT_FIELD) or "none").lower(),
    )


def _stash_after_saved(profile_name: str) -> None:
    """Refresh the guardian stash from the NM profile a successful connect just activated,
    never from the password in the request body.

    A failure here MUST NOT fail the connect: the stash is a recovery aid. Skips
    WPA-Enterprise, which the guardian can't recreate (no cert/identity in the stash)."""
    try:
        secrets = _read_profile_secrets(profile_name)
        if secrets is None:
            log_event(
                logger,
                "wifi_guardian.stash_skip",
                profile=profile_name,
                reason="secrets_unavailable",
            )
            return
        ssid, psk, key_mgmt = secrets
        if key_mgmt == "wpa-eap":
            log_event(
                logger,
                "wifi_guardian.stash_skip",
                ssid=ssid,
                reason="enterprise",
            )
            return
        wifi_guardian_persistence.write_stash(
            _STASH_PATH, ssid, psk, key_mgmt,
        )
        log_event(
            logger,
            "wifi_guardian.stash_written",
            ssid=ssid,
            key_mgmt=key_mgmt,
        )
    except Exception as e:  # noqa: BLE001
        log_event(
            logger,
            "wifi_guardian.stash_write_failed",
            profile=profile_name,
            err=repr(e),
            level=logging.WARNING,
        )


def adopt_active_profile() -> None:
    """The install's Wi-Fi step, for a speaker that got its Wi-Fi from the Imager, raspi-config
    or nmcli: harden the active profile, and stash it when no stash exists.

    Remove the stash part when the /wifi/ page is the only way to set up Wi-Fi."""
    try:
        active = _run_nmcli(
            ["nmcli", "-t", "-f", wifi_guardian_persistence.NMCLI_ACTIVE_WIFI_FIELDS,
             "connection", "show", "--active"],
            log_argv=False,
        )
    except OSError as exc:
        log_event(
            logger, "wifi.adopt_skip", reason="nmcli_unavailable",
            err=type(exc).__name__, level=logging.WARNING,
        )
        return
    profile, device = wifi_guardian_persistence.active_wifi_connection(active.stdout)
    if not profile or not device:
        log_event(logger, "wifi.adopt_skip", reason="no_active_wifi")
        return
    _harden_wifi_profile(profile)
    # Some brcmfmac variants refuse this; the change then waits for a reconnect.
    _run_nmcli(["nmcli", "device", "reapply", device])
    if not os.path.exists(_STASH_PATH):
        _stash_after_saved(profile)


def _stash_clear_if_matches(ssid: str) -> None:
    """Clear the stash if it points at ``ssid``, so the guardian does not recreate a forgotten
    network at next boot. Forgetting a DIFFERENT SSID leaves it alone."""
    try:
        existing = wifi_guardian_persistence.read_stash(_STASH_PATH)
        if existing is None:
            return
        if existing.ssid != ssid:
            return
        wifi_guardian_persistence.clear_stash(_STASH_PATH)
        log_event(logger, "wifi_guardian.stash_cleared", ssid=ssid)
    except Exception as e:  # noqa: BLE001
        log_event(
            logger,
            "wifi_guardian.stash_clear_failed",
            ssid=ssid,
            err=repr(e),
            level=logging.WARNING,
        )


def connect_new(
    ssid: str,
    password: str | None,
    *,
    hidden: bool = False,
) -> tuple[bool, str]:
    """Connect to an SSID; without `password` it is treated as open.

    On failure, delete the profile the attempt created and bring the previously-active WiFi
    profile back up, so the user isn't left disconnected.

    Returns (ok, human-readable message)."""
    if password is not None and not isinstance(password, str):
        raise InvalidPassword("password must be a string or null")
    # nmcli's --ask prompt reads one line; control characters truncate the PSK.
    if isinstance(password, str) and any(c in password for c in "\r\n\0"):
        raise InvalidPassword("password must not contain line breaks or NUL")
    prev = _current_wifi()
    existed_before = _profile_exists(ssid)
    stdin_secret = password or None

    cmd = _connect_wifi_command(ssid, password, hidden=hidden)
    proc = _run_nmcli(cmd, timeout=_CONNECT_TIMEOUT, stdin_secret=stdin_secret)
    err = _readable_nmcli_error(proc, password)

    # Retry with `hidden yes` for a true hidden SSID, and for a Pi 5 brcmfmac scan-suppressed
    # radio whose scan cache can't find a visible SSID although directed association may work.
    # Only for SSID-lookup failures, so a wrong password gets no confusing second path.
    if (
        proc.returncode != 0
        and not hidden
        and _looks_like_ssid_lookup_failure(err)
    ):
        hidden_cmd = _connect_wifi_command(ssid, password, hidden=True)
        hidden_proc = _run_nmcli(
            hidden_cmd, timeout=_CONNECT_TIMEOUT, stdin_secret=stdin_secret,
        )
        proc = hidden_proc
        if hidden_proc.returncode != 0:
            err = _readable_nmcli_error(hidden_proc, password)

    if proc.returncode == 0:
        # NetworkManager may satisfy the connect with a saved profile under
        # another name (the OS imager's `netplan-wlan0-<SSID>`), so harden
        # and stash the profile it activated, not the SSID.
        current = _current_wifi()
        profile = current["profileName"] if current else ssid
        _harden_wifi_profile(profile)
        _stash_after_saved(profile)
        return True, f"Connected to {ssid}"

    # Delete only a profile this attempt created: a previously-working one may have failed to
    # reactivate for a temporary reason such as signal loss.
    if not existed_before:
        _run_nmcli(
            ["nmcli", "connection", "delete", ssid],
            timeout=_CONNECT_CLEANUP_TIMEOUT, log_argv=False,
        )

    if prev:
        rb = _run_nmcli(
            ["nmcli", "--wait", str(_ROLLBACK_WAIT),
             "connection", "up", prev["profileName"]],
            timeout=_ROLLBACK_TIMEOUT,
        )
        if rb.returncode == 0:
            return False, f"{err} Restored previous network ({prev['ssid']})."
        return False, (
            f"{err} Rollback to previous network ({prev['ssid']}) "
            "also failed; you may need to reconnect manually."
        )

    return False, err


def connect_saved(name: str) -> tuple[bool, str]:
    proc = _run_nmcli(
        ["nmcli", "--wait", str(_CONNECT_WAIT), "connection", "up", name],
        timeout=_CONNECT_TIMEOUT,
    )
    if proc.returncode == 0:
        _harden_wifi_profile(name)
        _stash_after_saved(name)
        return True, f"Connected to {name}"
    err = (proc.stderr or proc.stdout or "").strip() or "Activation failed"
    err = re.sub(r"^Error:\s*", "", err).splitlines()[0]
    return False, err


def _ssid_for_profile(profile_name: str) -> str | None:
    """The profile's SSID, or None when it cannot be read or is not set."""
    return _profile_fields(profile_name, _SSID_FIELD).get(_SSID_FIELD) or None


def forget(name: str) -> tuple[bool, str]:
    """Delete a saved connection profile. If it's currently active, nmcli takes the device
    down with it."""
    # Resolve the SSID while the profile still exists. A failed forget leaves the stash alone.
    ssid_to_forget = _ssid_for_profile(name)

    proc = _run_nmcli(
        ["nmcli", "connection", "delete", name],
        timeout=10,
    )
    if proc.returncode == 0:
        # The profile NAME and SSID may differ (netplan-seeded profiles), so compare on SSID.
        if ssid_to_forget:
            _stash_clear_if_matches(ssid_to_forget)
        return True, f"Forgot {name}"
    err = (proc.stderr or proc.stdout or "").strip() or "Delete failed"
    return False, err


def set_radio(on: bool) -> tuple[bool, str]:
    """Toggle the WiFi radio kill switch. Off immediately drops any active wifi connection."""
    proc = _run_nmcli(
        ["nmcli", "radio", "wifi", "on" if on else "off"],
        timeout=10,
    )
    if proc.returncode == 0:
        return True, "Radio on" if on else "Radio off"
    err = (proc.stderr or proc.stdout or "").strip() or "Radio toggle failed"
    return False, err


def gather_state() -> dict[str, Any]:
    """One-shot snapshot for the /wifi/ page.

    Lockout risk: "low" when ethernet is connected, else "high": any wifi change risks locking
    the user out.
    """
    devices = _devices()
    adapter_present = any(kind == "wifi" for kind, _state in devices)
    has_eth = ("ethernet", "connected") in devices
    radio = _radio_on() if adapter_present else False
    current = _current_wifi() if adapter_present and radio else None
    saved = _list_saved() if adapter_present else []
    risk = "low" if has_eth else "high"
    return {
        "adapterPresent": adapter_present,
        "radioOn": radio,
        "hasEthernet": has_eth,
        "lockoutRisk": risk,
        "current": current,
        "saved": saved,
    }


if __name__ == "__main__":
    configure_logging(fmt="%(message)s")
    adopt_active_profile()
