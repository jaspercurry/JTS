# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Drift guard: the always-on, network-facing daemons keep their hardening.

The hardening limits what a compromised daemon can do as root. The per-unit
exceptions are explicit here because one uniform block would break some units.
"""

from __future__ import annotations

import re
from pathlib import Path, PurePosixPath

import pytest

from jasper.platform import source_intent_units as units
from jasper.accessories import reconcile as accessory_reconcile
from jasper.accessories import status as accessory_status
from jasper.output.dac import APPLE_DONGLE_USB_ID
from jasper.aec import chip_init as aec_init
from jasper.multiroom import reconcile as multiroom_reconcile
from tests.install_surface import create_service_users
from tests.systemd_unit_helpers import (
    seconds_for,
    value_for,
    values_for,
)

ROOT = Path(__file__).resolve().parents[2]
SYSTEMD_UNIT_DIR = ROOT / "deploy/systemd"
USBSINK_READINESS_UNIT = ROOT / "deploy/systemd/jasper-usbsink.service"

TIER_A = {
    "jasper-voice": ROOT / "deploy/systemd/jasper-voice.service",
    "jasper-control": ROOT / "deploy/systemd/jasper-control.service",
    "jasper-web": ROOT / "deploy/systemd/jasper-web.service",
    "jasper-mux": ROOT / "deploy/systemd/jasper-mux.service",
    "jasper-input": ROOT / "deploy/systemd/jasper-input.service",
}

ACCESSORY_RECONCILERS = {
    "jasper-accessory-reconcile": (
        ROOT / "deploy/systemd/jasper-accessory-reconcile.service"
    ),
}

# TimeoutStartSec in seconds; a unit not named here must have 60.
RECONCILE_ONESHOT_TIMEOUTS = {
    # Runs jasper-aec-init, blocking, up to twice per pass. tests/aec/test_aec_init.py
    # pins the sum.
    "jasper-aec-reconcile": "210",
    "jasper-fanin-coupling-auto": str(
        int(units.COUPLING_AUTO_TIMEOUT_START_SEC)
    ),
    "jasper-grouping-reconcile": "3296",
    "jasper-source-intent-reconcile": str(int(units.RECONCILE_SYSTEMD_TIMEOUT_SECONDS)),
}

RECONCILE_ONESHOTS = {
    "jasper-aec-reconcile": ROOT / "deploy/systemd/jasper-aec-reconcile.service",
    "jasper-accessory-reconcile": (
        ROOT / "deploy/systemd/jasper-accessory-reconcile.service"
    ),
    "jasper-grouping-reconcile": (
        ROOT / "deploy/systemd/jasper-grouping-reconcile.service"
    ),
    "jasper-fanin-coupling-auto": (
        ROOT / "deploy/systemd/jasper-fanin-coupling-auto.service"
    ),
    "jasper-source-intent-reconcile": (
        ROOT / "deploy/systemd/jasper-source-intent-reconcile.service"
    ),
}

# Directives every Tier-A unit must carry (key -> required value, or None = any value).
REQUIRED_ALL = {
    "ProtectSystem": "strict",
    "ProtectHome": None,
    "PrivateTmp": "true",
    "NoNewPrivileges": "true",
    "ProtectKernelTunables": "true",
    "ProtectKernelModules": "true",
    "ProtectControlGroups": "true",
    "RestrictNamespaces": "true",
    "RestrictSUIDSGID": "true",
    "LockPersonality": "true",
    "SystemCallArchitectures": "native",
    "RestrictAddressFamilies": None,
}

# These two units run tools that read the kernel log ring buffer (dmesg).
KERNEL_LOGS_EXEMPT = {"jasper-control", "jasper-web"}

# These units need no home directory.
TMPFS_HOME = {"jasper-voice", "jasper-mux"}


def _directives(path: Path) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or s.startswith("[") or "=" not in s:
            continue
        key, _, value = s.partition("=")
        out.append((key.strip(), value.strip()))
    return out


def test_usbsink_readiness_marker_is_unprivileged_and_read_only():
    pairs = set(_directives(USBSINK_READINESS_UNIT))
    required = {
        ("User", "jasper-recon"),
        ("Group", "jasper"),
        ("CapabilityBoundingSet", ""),
        ("AmbientCapabilities", ""),
        ("NoNewPrivileges", "true"),
        ("SystemCallFilter", "@system-service"),
        ("ProtectSystem", "strict"),
        ("ProtectHome", "true"),
        ("PrivateTmp", "true"),
        ("PrivateDevices", "true"),
        ("ProtectKernelTunables", "true"),
        ("ProtectKernelModules", "true"),
        ("ProtectKernelLogs", "true"),
        ("ProtectControlGroups", "true"),
        ("RestrictNamespaces", "true"),
        ("RestrictSUIDSGID", "true"),
        ("RestrictRealtime", "true"),
        ("LockPersonality", "true"),
        ("MemoryDenyWriteExecute", "true"),
        ("RestrictAddressFamilies", "AF_UNIX"),
        ("RemoveIPC", "true"),
    }
    assert not (required - pairs)


@pytest.mark.parametrize("unit,path", sorted(TIER_A.items()))
def test_tier_a_unit_exists(unit, path):
    assert path.is_file(), f"{unit}: expected unit at {path}"


@pytest.mark.parametrize("unit,path", sorted(TIER_A.items()))
def test_tier_a_required_directives(unit, path):
    directives = _directives(path)
    keys = {k for k, _ in directives}
    pairs = set(directives)
    missing = []
    for key, want in REQUIRED_ALL.items():
        if want is None:
            if key not in keys:
                missing.append(f"{key}=<any>")
        elif (key, want) not in pairs:
            missing.append(f"{key}={want}")
    assert not missing, (
        f"{unit} ({path.name}) lost WS1 phase-1 hardening directive(s): {missing}."
    )


def test_accessory_bridge_host_keeps_the_folded_adapter_sandbox():
    """jasper-input also hosts the accessory mic adapter (ADR-0225).
    PrivateDevices= would hide /dev/input/event*."""
    pairs = set(_directives(TIER_A["jasper-input"]))
    for directive in (
        ("ProtectClock", "true"),
        ("ProtectHostname", "true"),
        ("RestrictRealtime", "true"),
        ("IPAddressDeny", "any"),
        ("IPAddressAllow", "localhost"),
        ("RemoveIPC", "true"),
        ("UMask", "0077"),
    ):
        assert directive in pairs, f"jasper-input lost {directive[0]}"
    # ProtectSystem=strict makes a bare mkdir under /run fail, so the unit must
    # own the directory of the supervisor's status file.
    status_dir = PurePosixPath(accessory_status.STATUS_PATH).parent
    assert status_dir.parent == PurePosixPath("/run")
    assert ("RuntimeDirectory", status_dir.name) in pairs
    assert ("PrivateDevices", "true") not in pairs
    # The service user holds the BlueZ grant, not the unit.
    assert not any(k == "SupplementaryGroups" and "bluetooth" in v for k, v in pairs)


@pytest.mark.parametrize("unit,path", sorted(ACCESSORY_RECONCILERS.items()))
def test_accessory_reconciler_unit_is_hardened_root_oneshot(unit, path):
    directives = _directives(path)
    pairs = set(directives)
    keys = {k for k, _ in directives}
    for key, want in REQUIRED_ALL.items():
        if want is None:
            assert key in keys, f"{unit}: missing {key}=<any>"
        else:
            assert (key, want) in pairs, f"{unit}: missing {key}={want}"
    assert ("Type", "oneshot") in pairs
    assert ("User", "root") not in pairs
    assert ("Group", "jasper") in pairs
    assert ("ProtectKernelLogs", "true") in pairs
    assert ("CapabilityBoundingSet", "") in pairs
    assert ("SystemCallFilter", "@system-service") in pairs
    assert ("PrivateDevices", "true") in pairs
    assert ("ProtectClock", "true") in pairs
    assert ("ProtectHostname", "true") in pairs
    assert ("ProtectProc", "invisible") in pairs
    assert ("ProcSubset", "pid") in pairs
    assert ("RestrictRealtime", "true") in pairs
    assert ("MemoryDenyWriteExecute", "true") in pairs
    assert ("RestrictAddressFamilies", "AF_UNIX") in pairs
    assert ("RemoveIPC", "true") in pairs
    assert ("UMask", "0022") in pairs
    rwpaths = " ".join(v for k, v in pairs if k == "ReadWritePaths")
    assert "/var/lib/jasper" in rwpaths
    # It enables no unit, so it must not be able to write unit files.
    assert "/etc/systemd/system" not in rwpaths


@pytest.mark.parametrize("unit,path", sorted(RECONCILE_ONESHOTS.items()))
def test_reconcile_oneshots_have_bounded_start_timeout(unit, path):
    """Without a limit, a blocked child leaves a reconciler in `activating` forever."""
    pairs = set(_directives(path))
    assert ("Type", "oneshot") in pairs
    expected_timeout = RECONCILE_ONESHOT_TIMEOUTS.get(unit, "60")
    assert ("TimeoutStartSec", expected_timeout) in pairs, (
        f"{unit}: reconcile oneshots need a finite start timeout so startup "
        f"dependency mistakes fail visibly instead of wedging voice offline "
        f"(expected TimeoutStartSec={expected_timeout})."
    )


HOTPLUG_BURST_RECONCILERS = {
    "jasper-audio-hardware-reconcile": (
        ROOT / "deploy/systemd/jasper-audio-hardware-reconcile.service"
    ),
    "jasper-aec-reconcile": RECONCILE_ONESHOTS["jasper-aec-reconcile"],
}


@pytest.mark.parametrize("unit,path", sorted(HOTPLUG_BURST_RECONCILERS.items()))
def test_hotplug_burst_reconcilers_disable_start_rate_limit(unit, path):
    """A hotplug event burst inside systemd's default limit (5 starts in 10 s)
    must not use up the starts before the pass that sees the hardware."""
    pairs = set(_directives(path))
    assert ("StartLimitIntervalSec", "0") in pairs, (
        f"{unit} must disable start-rate limiting so a hot-plug burst cannot "
        "spend the budget before a terminal pass runs (mirrors "
        "jasper-accessory-reconcile)"
    )


def test_grouping_timeout_outlasts_two_source_passes_and_the_snapcast_install():
    grouping_unit = RECONCILE_ONESHOTS["jasper-grouping-reconcile"]
    configured = float(dict(_directives(grouping_unit))["TimeoutStartSec"])
    assert configured > (
        2 * multiroom_reconcile._SOURCE_RECONCILE_START_TIMEOUT_SEC + 420
    )


def test_accessory_parallel_budget_matches_owner_and_caller_barriers():
    accessory_unit = ACCESSORY_RECONCILERS["jasper-accessory-reconcile"]
    owner_timeout = float(dict(_directives(accessory_unit))["TimeoutStartSec"])
    assert accessory_reconcile._ADAPTER_SYSTEMCTL_CALLS == 2
    assert accessory_reconcile._VOICE_REFRESH_SYSTEMCTL_CALLS == 2
    assert accessory_reconcile._OWNER_OPERATION_TIMEOUT_BUDGET_SEC < owner_timeout
    assert (
        units._OWNER_UNIT_ACTION_TIMEOUT_SEC[units._ACCESSORY_RECONCILE_UNIT]
        == owner_timeout + 5.0
    )


@pytest.mark.parametrize("unit,path", sorted(TIER_A.items()))
def test_protect_kernel_logs_present_unless_exempt(unit, path):
    has = ("ProtectKernelLogs", "true") in set(_directives(path))
    if unit in KERNEL_LOGS_EXEMPT:
        assert not has, (
            f"{unit} is documented as ProtectKernelLogs-exempt (spawns dmesg-reading "
            "subprocesses); if that changed, update KERNEL_LOGS_EXEMPT + the doc."
        )
    else:
        assert has, f"{unit} must set ProtectKernelLogs=true."


@pytest.mark.parametrize("unit", sorted(TMPFS_HOME))
def test_tmpfs_home_where_no_home_needed(unit):
    assert ("ProtectHome", "tmpfs") in set(_directives(TIER_A[unit])), (
        f"{unit} should hide /root via ProtectHome=tmpfs (it needs no home dir)."
    )


# unit -> (User=, exact SupplementaryGroups=). jasper-secrets reads the LLM keys
# and the Google tree; jasper-intsecrets reads the HA and Spotify secrets.
DROPPED = {
    "jasper-voice": ("jasper-voice", {"audio", "jasper-secrets", "jasper-intsecrets"}),
    "jasper-mux": ("jasper-mux", {"audio", "jasper-intsecrets"}),
    # NOT `bluetooth`: a group name that does not exist yet fails the unit with
    # 216/GROUP, and this unit carries the volume and push-to-talk buttons. The
    # service user has that group instead.
    "jasper-input": ("jasper-input", {"input"}),
    # Polkit grants the restarts and reboots. systemd-journal: /state reads the
    # journal. jts-ring: /state reads the ring header (0660 root:jts-ring).
    # video: `vcgencmd get_throttled` opens /dev/vcio. NOT jasper-secrets: it
    # needs only the provider name.
    "jasper-control": (
        "jasper-control",
        {"systemd-journal", "jasper-intsecrets", "jts-ring", "video"},
    ),
    # Polkit grants the NetworkManager writes. bluetooth: the speaker rename
    # (BlueZ Adapter1 Alias). systemd-journal: Wi-Fi diagnostics. jasper-secrets:
    # the wizards write the keys. audio + jts-ring: correction playback.
    "jasper-web": (
        "jasper-web",
        {
            "audio",
            "bluetooth",
            "systemd-journal",
            "jasper-secrets",
            "jasper-intsecrets",
            "jts-ring",
        },
    ),
}


@pytest.mark.parametrize("unit,expected", sorted(DROPPED.items()))
def test_user_drop(unit, expected):
    expected_user, expected_supp = expected
    directives = _directives(TIER_A[unit])
    pairs = set(directives)
    assert ("User", expected_user) in pairs, (
        f"{unit}: WS1 Phase 3b-1 requires User={expected_user} (non-root drop)."
    )
    assert ("Group", "jasper") in pairs, (
        f"{unit}: must join the shared `jasper` group for cross-daemon "
        "/run socket + /var/lib/jasper access."
    )
    # An empty value drops all capabilities.
    assert ("CapabilityBoundingSet", "") in pairs, (
        f"{unit}: must set CapabilityBoundingSet= (empty) to drop all caps."
    )
    assert ("SystemCallFilter", "@system-service") in pairs, (
        f"{unit}: must set SystemCallFilter=@system-service."
    )
    supp = set()
    for k, v in directives:
        if k == "SupplementaryGroups":
            supp.update(v.split())
    assert supp == expected_supp, (
        f"{unit}: expected SupplementaryGroups {expected_supp or '(none)'}, got "
        f"{supp or '(none)'}."
    )


def test_control_keeps_runtimedir_and_avahi_rwpaths_after_drop():
    pairs = set(_directives(TIER_A["jasper-control"]))
    assert ("Group", "jasper") in pairs
    assert ("RuntimeDirectory", "jasper-control") in pairs, (
        "the broker binds /run/jasper-control/restart.sock via RuntimeDirectory."
    )
    assert ("ProtectHome", "read-only") in pairs, (
        "control spawns jasper-doctor (home/ALSA/dmesg introspection); ProtectHome "
        "must stay read-only, NOT tmpfs."
    )
    rwpaths = " ".join(v for k, v in pairs if k == "ReadWritePaths")
    assert "/etc/avahi/services" in rwpaths, (
        "control renders the peering advert into /etc/avahi/services."
    )
    assert ("ProtectKernelLogs", "true") not in pairs, (
        "ProtectKernelLogs must stay omitted for the doctor's dmesg fingerprint read."
    )


def test_web_owns_the_active_speaker_runtime_dir():
    pairs = set(_directives(TIER_A["jasper-web"]))
    assert ("ProtectSystem", "strict") in pairs, (
        "this contract exists because /run is read-only for this unit."
    )
    assert ("RuntimeDirectory", "jasper-active-speaker") in pairs, (
        "jasper-web must own /run/jasper-active-speaker via RuntimeDirectory= — "
        "ProtectSystem=strict makes a bare mkdir under /run fail."
    )
    assert ("RuntimeDirectoryMode", "0755") in pairs
    assert ("RuntimeDirectoryPreserve", "yes") in pairs


def test_install_creates_every_dropped_user():
    """A unit fails to start when its User= does not exist, and D-Bus reads a
    group grant from the user database, not from the unit."""
    rc, _, users = create_service_users()
    assert rc == 0
    for unit, (user, supp) in DROPPED.items():
        primary, groups = users[user]
        assert primary == "jasper", unit
        assert supp <= groups, unit
    assert users["jasper-recon"] == ("jasper", {"audio"})


@pytest.mark.parametrize(
    "absent", ["audio", "bluetooth", "input", "systemd-journal", "video"]
)
def test_only_the_package_owned_group_may_be_absent(absent):
    """bluez makes `bluetooth` later in the install; without any other group a
    daemon would start without its access."""
    rc, _, users = create_service_users(absent=absent)
    if absent == "bluetooth":
        assert rc == 0
        assert all("bluetooth" not in groups for _, groups in users.values())
    else:
        assert rc != 0


def test_only_the_named_users_join_a_secrets_compartment():
    _, made, users = create_service_users()
    members = {
        group: {user for user, (_, groups) in users.items() if group in groups}
        for group in ("jasper-secrets", "jasper-intsecrets")
    }
    assert set(members) <= made
    assert members == {
        "jasper-secrets": {"jasper-voice", "jasper-web"},
        "jasper-intsecrets": {"jasper-voice", "jasper-control", "jasper-mux", "jasper-web"},
    }


def test_web_sources_only_the_operator_env_file():
    """A start-time copy of a wizard-owned file outlives a Clear on its page and
    puts the provider keys in the most network-exposed process's environment."""
    assert [v for k, v in _directives(TIER_A["jasper-web"]) if k == "EnvironmentFile"] == [
        "/etc/jasper/jasper.env",
    ]


def test_secrets_compartment_phase4a():
    """The LLM keys, the Google secrets and the Routes key are readable only by
    jasper-voice and jasper-web (group jasper-secrets, see DROPPED). Voice only
    reads them, so it must not have the write grant. mux, control and input must
    not source them."""
    secret_keys = "/var/lib/jasper-secrets/voice_keys.env"
    secret_google = "/var/lib/jasper-secrets/google_credentials.env"
    secret_routes = "/var/lib/jasper-secrets/google_routes.env"

    voice_envfiles = " ".join(
        v for k, v in _directives(TIER_A["jasper-voice"]) if k == "EnvironmentFile"
    )
    for path in (secret_keys, secret_google, secret_routes):
        assert path in voice_envfiles, f"jasper-voice must source {path}"
    assert "/var/lib/jasper/google_credentials.env" not in voice_envfiles, (
        "jasper-voice still sources the pre-4a broad google_credentials.env path"
    )

    web_rw = " ".join(
        v for k, v in _directives(TIER_A["jasper-web"]) if k == "ReadWritePaths"
    )
    assert "/var/lib/jasper-secrets" in web_rw, (
        "jasper-web writes the compartment (OAuth tokens + wizard saves) and "
        "needs it in ReadWritePaths"
    )
    voice_rw = " ".join(
        v for k, v in _directives(TIER_A["jasper-voice"]) if k == "ReadWritePaths"
    )
    assert "/var/lib/jasper-secrets" not in voice_rw, (
        "jasper-voice only READS the compartment (keys via EnvironmentFile, "
        "Google tree via the group); it must NOT get a write grant"
    )

    for unit in ("jasper-mux", "jasper-control", "jasper-input"):
        pairs = list(_directives(TIER_A[unit]))
        envfiles = " ".join(v for k, v in pairs if k == "EnvironmentFile")
        assert secret_keys not in envfiles, (
            f"{unit} must NOT source {secret_keys} (Phase 4a compartmentalization)"
        )
        assert secret_routes not in envfiles, (
            f"{unit} must NOT source {secret_routes} (billable Routes API key)"
        )


def test_secrets_compartment_phase4b():
    """The HA token and the Spotify secrets are in the jasper-intsecrets
    directory. spotipy can save refreshed tokens from voice, control, mux and
    web, so all four need the write grant. jasper-input has no access."""
    int_spotify = "/var/lib/jasper-intsecrets/spotify_credentials.env"
    int_ha = "/var/lib/jasper-intsecrets/home_assistant.env"
    int_dir = "/var/lib/jasper-intsecrets"

    for unit in ("jasper-voice", "jasper-control", "jasper-mux", "jasper-web"):
        pairs = list(_directives(TIER_A[unit]))
        envfiles = " ".join(v for k, v in pairs if k == "EnvironmentFile")
        if unit != "jasper-web":
            assert int_spotify in envfiles, f"{unit} must source {int_spotify}"
        assert "/var/lib/jasper/spotify_credentials.env" not in envfiles, (
            f"{unit} still sources the pre-4b broad spotify_credentials.env path"
        )
        rwpaths = " ".join(v for k, v in pairs if k == "ReadWritePaths")
        assert int_dir in rwpaths, (
            f"{unit} must be able to write {int_dir}; Spotify token refreshes "
            "persist through spotipy cache handlers in voice/control/mux/web."
        )

    voice_envfiles = " ".join(
        v for k, v in _directives(TIER_A["jasper-voice"]) if k == "EnvironmentFile"
    )
    assert int_ha in voice_envfiles, "jasper-voice must source relocated HA env"
    assert "/var/lib/jasper/home_assistant.env" not in voice_envfiles, (
        "jasper-voice still sources the pre-4b broad home_assistant.env path"
    )

    input_pairs = list(_directives(TIER_A["jasper-input"]))
    input_envfiles = " ".join(v for k, v in input_pairs if k == "EnvironmentFile")
    input_rwpaths = " ".join(v for k, v in input_pairs if k == "ReadWritePaths")
    assert int_spotify not in input_envfiles
    assert int_ha not in input_envfiles
    assert int_dir not in input_rwpaths


# These root units have no User= yet. Adding one needs a hardware check and the
# matching installer user and group.

DEFERRED_PRIVILEGED_SUPPORT_UNITS = {
    "jasper-aec-reconcile": ROOT / "deploy/systemd/jasper-aec-reconcile.service",
    "jasper-aec-init": ROOT / "deploy/systemd/jasper-aec-init.service",
    "jasper-audio-hardware-reconcile": (
        ROOT / "deploy/systemd/jasper-audio-hardware-reconcile.service"
    ),
    "jasper-wifi-guardian": ROOT / "deploy/systemd/jasper-wifi-guardian.service",
    "jasper-wifi-recover": ROOT / "deploy/systemd/jasper-wifi-recover.service",
    "jasper-wifi-scan-repair": (
        ROOT / "deploy/systemd/jasper-wifi-scan-repair.service"
    ),
    # A raw HCI write needs CAP_NET_RAW.
    "jasper-wiim-remote-ce": ROOT / "deploy/systemd/jasper-wiim-remote-ce.service",
    "jasper-grouping-reconcile": (
        ROOT / "deploy/systemd/jasper-grouping-reconcile.service"
    ),
    "jasper-identity-reconcile": (
        ROOT / "deploy/systemd/jasper-identity-reconcile.service"
    ),
    # Loads libcomposite and writes ConfigFS, so it stays root.
    "jasper-usbgadget": ROOT / "deploy/systemd/jasper-usbgadget.service",
    "jasper-bootloop-guard": ROOT / "deploy/systemd/jasper-bootloop-guard.service",
}

APPLE_DONGLE_UDEV_RULE = ROOT / "deploy/udev/99-jasper-apple-dongle.rules"
TIER_B_DAC_MIXER_UNITS = {
    "jasper-dac-init": ROOT / "deploy/systemd/jasper-dac-init.service",
}


@pytest.mark.parametrize(
    "unit,path",
    sorted(DEFERRED_PRIVILEGED_SUPPORT_UNITS.items()),
)
def test_privileged_support_units_stay_root_until_validated(unit, path):
    assert path.is_file(), f"{unit}: expected unit at {path}"
    assert not any(k == "User" for k, _ in _directives(path)), (
        f"{unit}: gained User= without updating the WS1 Tier-B plan and "
        "validation guard. Drop these units one vertical slice at a time."
    )


WIIM_REMOTE_CE_UNIT = ROOT / "deploy/systemd/jasper-wiim-remote-ce.service"


def test_wiim_remote_ce_unit_grants_only_raw_hci():
    """It writes one raw HCI command (CAP_NET_RAW + AF_BLUETOOTH) and asks BlueZ
    over D-Bus (AF_UNIX). It has no [Install]: the adapter asks for it on every
    reconnect, and at boot there is no link to tune."""
    assert WIIM_REMOTE_CE_UNIT.is_file(), f"missing {WIIM_REMOTE_CE_UNIT}"
    pairs = set(_directives(WIIM_REMOTE_CE_UNIT))
    keys = {k for k, _ in pairs}

    boundings = [v for k, v in pairs if k == "CapabilityBoundingSet"]
    assert boundings, "jasper-wiim-remote-ce must set CapabilityBoundingSet="
    assert boundings[-1].split() == ["CAP_NET_RAW"], (
        "the HCI connection update needs CAP_NET_RAW and nothing else; "
        f"got {boundings[-1]!r}"
    )

    families = [v for k, v in pairs if k == "RestrictAddressFamilies"]
    assert families, "jasper-wiim-remote-ce must set RestrictAddressFamilies="
    assert set(families[-1].split()) == {"AF_BLUETOOTH", "AF_UNIX"}, (
        "AF_BLUETOOTH is the raw HCI socket, AF_UNIX is the D-Bus system bus; "
        f"nothing else is used. got {families[-1]!r}"
    )

    assert ("Type", "oneshot") in pairs
    assert ("ProtectSystem", "strict") in pairs
    assert ("NoNewPrivileges", "true") in pairs
    assert ("ProtectKernelModules", "true") in pairs
    assert ("ProtectKernelTunables", "true") in pairs
    # The measured peak is about 22 MB; the Zero 2 W has about 139 MB free.
    assert ("MemoryMax", "64M") in pairs, (
        "the helper must stay bounded at the measured-and-justified 64M; "
        "changing it means re-doing the measurement in the unit's comment"
    )
    # RuntimeMaxSec has no effect on a oneshot.
    assert "TimeoutStartSec" in keys
    assert "WantedBy" not in keys, (
        "jasper-wiim-remote-ce is started on demand, never enabled — it must "
        "not carry an [Install] section."
    )

    # The adapter asks again on every reconnect, at most every 2 s. systemd's
    # default limit (5 starts in 10 s) would leave the unit `failed` and the
    # link at about 24% of real time.
    assert ("StartLimitIntervalSec", "0") in pairs, (
        "jasper-wiim-remote-ce must disable start-rate limiting (mirrors "
        "jasper-fanin-coupling-auto / jasper-source-intent-reconcile)"
    )
    # During a deploy the binary can be missing: the unit must skip, because
    # nothing resets it from `failed`.
    assert (
        "ConditionPathExists",
        "/opt/jasper/.venv/bin/jasper-wiim-remote-ce",
    ) in pairs


USBNET_DHCP_UNIT = ROOT / "deploy/systemd/jasper-usbnet-dhcp.service"


def test_usbnet_dhcp_unit_is_hardened_scoped_dnsmasq():
    assert USBNET_DHCP_UNIT.is_file()
    pairs = set(_directives(USBNET_DHCP_UNIT))
    keys = {k for k, _ in pairs}

    assert ("ProtectSystem", "strict") in pairs
    assert ("NoNewPrivileges", "true") in pairs
    assert ("ProtectKernelModules", "true") in pairs
    assert ("ProtectKernelTunables", "true") in pairs
    assert ("RestrictSUIDSGID", "true") in pairs

    # dnsmasq needs CAP_SETUID/CAP_SETGID to drop to nobody:nogroup; a failed
    # drop is fatal to it.
    boundings = [v for k, v in pairs if k == "CapabilityBoundingSet"]
    assert boundings, "jasper-usbnet-dhcp must set CapabilityBoundingSet="
    bounding = boundings[-1].split()
    for cap in (
        "CAP_NET_BIND_SERVICE",
        "CAP_NET_ADMIN",
        "CAP_NET_RAW",
        "CAP_SETUID",
        "CAP_SETGID",
    ):
        assert cap in bounding, (
            f"{cap} must be in the CapabilityBoundingSet — without "
            "CAP_SETUID/CAP_SETGID dnsmasq's privilege drop to nobody fails "
            "fatally (review core-1)."
        )
    ambients = [v for k, v in pairs if k == "AmbientCapabilities"]
    assert ambients, "jasper-usbnet-dhcp must set AmbientCapabilities="
    ambient = ambients[-1].split()
    assert "CAP_SETUID" not in ambient and "CAP_SETGID" not in ambient, (
        "CAP_SETUID/CAP_SETGID must NOT be ambient — the process must not "
        "retain the ability to change identity after dropping to nobody."
    )

    assert "MemoryMax" in keys, "the DHCP server must be MemoryMax-bounded"
    assert "RuntimeDirectory" in keys, "lease file lives in a tmpfs RuntimeDirectory"
    assert ("BindsTo", "sys-subsystem-net-devices-usb0.device") in pairs
    assert ("WantedBy", "sys-subsystem-net-devices-usb0.device") in pairs
    after = [v for k, v in pairs if k == "After"]
    assert any("sys-subsystem-net-devices-usb0.device" in v for v in after), (
        "the unit must order After= the usb0 device unit"
    )


def _effective_units() -> dict[str, str]:
    """Each shipped unit's text plus its drop-ins in lexical order, as PID 1 reads
    them. A distro daemon with only drop-ins here also gets an entry."""
    merged: dict[str, list[str]] = {}
    for path in SYSTEMD_UNIT_DIR.glob("*.service"):
        merged.setdefault(path.name, []).append(path.read_text(encoding="utf-8"))
    for directory in sorted(SYSTEMD_UNIT_DIR.glob("*.service.d")):
        for path in sorted(directory.glob("*.conf")):
            merged.setdefault(directory.stem, []).append(
                path.read_text(encoding="utf-8")
            )
    return {name: "\n".join(parts) for name, parts in merged.items()}


def test_no_restart_always_daemon_hard_depends_on_a_oneshot():
    """systemd does not retry a start that failed through `Requires=` or
    `BindsTo=`, so a failed oneshot would leave a Restart=always daemon down
    (#4416). `After=` alone still holds the order, and an `ExecCondition=` can
    refuse a start. Targets with no unit file here are distro daemons."""
    shipped = _effective_units()
    offenders = {
        name: sorted(
            target
            for key in ("Requires", "BindsTo")
            for target in values_for(text, key)
            if value_for(shipped.get(target, ""), "Type") == "oneshot"
        )
        for name, text in shipped.items()
        if value_for(text, "Restart") == "always"
    }
    assert not {name: hits for name, hits in offenders.items() if hits}


USB_NETWORK_PLAN_UNIT = ROOT / "deploy/systemd/jasper-usb-network-plan.service"


def test_usb_network_plan_unit_allows_netlink_for_if_nameindex():
    """glibc's if_nameindex() opens an AF_NETLINK socket. Without that family the
    unit fails with errno 97 and jasper-usbgadget.service, which requires it,
    does not start (#2436). Tests run without the systemd sandbox, so only this
    check can catch it."""
    assert USB_NETWORK_PLAN_UNIT.is_file()
    pairs = set(_directives(USB_NETWORK_PLAN_UNIT))
    families = [v for k, v in pairs if k == "RestrictAddressFamilies"]
    assert families, "jasper-usb-network-plan.service must set RestrictAddressFamilies="
    assert set(families[-1].split()) == {"AF_INET", "AF_NETLINK", "AF_UNIX"}, (
        "AF_INET is the SIOCGIFADDR/SIOCGIFNETMASK ioctl socket "
        "(observe_ipv4_cidr's address/netmask read); AF_NETLINK is opened "
        "internally by socket.if_nameindex() and must stay allowed or the "
        f"gate dies with errno 97 (issue #2436). got {families[-1]!r}"
    )


@pytest.mark.parametrize("unit,path", sorted(TIER_B_DAC_MIXER_UNITS.items()))
def test_dac_mixer_units_run_as_recon_user(unit, path):
    pairs = set(_directives(path))
    assert ("User", "jasper-recon") in pairs, (
        f"{unit}: Apple DAC mixer pinning should run as jasper-recon."
    )
    assert ("Group", "jasper") in pairs, (
        f"{unit}: jasper-recon primary group must stay jasper."
    )
    assert ("SupplementaryGroups", "audio") in pairs, (
        f"{unit}: amixer needs /dev/snd/controlC* via the audio group."
    )
    assert ("CapabilityBoundingSet", "") in pairs, (
        f"{unit}: must set CapabilityBoundingSet= (empty) to drop all caps."
    )
    assert ("SystemCallFilter", "@system-service") in pairs, (
        f"{unit}: must set SystemCallFilter=@system-service."
    )
    assert ("NoNewPrivileges", "true") in pairs, (
        f"{unit}: must set NoNewPrivileges=true."
    )


def test_apple_dongle_udev_mixer_fast_path_remains_root_exception():
    """udev runs RUN+= as root, so this rule is a second root writer of
    Headphone=100% next to jasper-dac-init.service."""
    vendor, product = APPLE_DONGLE_USB_ID.split(":")
    text = APPLE_DONGLE_UDEV_RULE.read_text(encoding="utf-8")
    assert (
        'RUN+="/usr/bin/amixer -c $env{JASPER_DONGLE_CARDNUM} '
        'sset Headphone 100%% unmute"'
    ) in text
    assert (
        'ACTION=="add", SUBSYSTEM=="usb", ENV{DEVTYPE}=="usb_device", '
        f'ATTR{{idVendor}}=="{vendor}", ATTR{{idProduct}}=="{product}", '
        'ATTR{power/control}="on"'
    ) in text
    assert f'SUBSYSTEM=="usb", ATTRS{{idVendor}}=="{vendor}"' not in text


def test_camilla_unit_rate_limits_external_log_floods():
    text = (ROOT / "deploy/systemd/jasper-camilla.service").read_text(encoding="utf-8")
    assert "LogRateLimitIntervalSec=60s" in text
    assert "LogRateLimitBurst=120" in text


def test_snapclient_unit_rate_limits_leader_offline_log_floods():
    text = (ROOT / "deploy/systemd/jasper-snapclient.service").read_text(
        encoding="utf-8"
    )
    assert "LogRateLimitIntervalSec=60s" in text
    assert "LogRateLimitBurst=30" in text


# connect() on a UNIX socket needs write permission. These root daemons join the
# `jasper` group with UMask=0007 so that the non-root voice and mux can connect.
_CROSS_USER_IPC_DAEMONS = {
    "jasper-fanin": ROOT / "deploy/systemd/jasper-fanin.service",
    "jasper-outputd": ROOT / "deploy/systemd/jasper-outputd.service",
}


@pytest.mark.parametrize("unit,path", sorted(_CROSS_USER_IPC_DAEMONS.items()))
def test_cross_user_ipc_socket_contract(unit, path):
    pairs = set(_directives(path))
    assert ("Group", "jasper") in pairs, (
        f"{unit}: must join Group=jasper so its UDS is group-`jasper` (the "
        "non-root jasper-voice/jasper-mux connect to it)."
    )
    assert ("UMask", "0007") in pairs, (
        f"{unit}: must set UMask=0007 so its bind()'d socket is 0770 (group "
        "write) — connect() needs write permission; the umask-default 0755 "
        "only let root connect, which crash-looped non-root voice."
    )
    assert ("RuntimeDirectoryMode", "0750") in pairs, (
        f"{unit}: RuntimeDirectory must be 0750 (root:jasper) so the `jasper` "
        "group can traverse to the socket."
    )


# More than one of these daemons writes the same files in /var/lib/jasper. With
# the default umask those files are 0644, and the second writer fails with
# "attempt to write a readonly database".
_SHARED_STATE_WRITERS = {
    "jasper-voice": TIER_A["jasper-voice"],
    "jasper-mux": TIER_A["jasper-mux"],
    "jasper-control": TIER_A["jasper-control"],
    "jasper-web": TIER_A["jasper-web"],
}


@pytest.mark.parametrize("unit,path", sorted(_SHARED_STATE_WRITERS.items()))
def test_shared_state_writers_set_group_write_umask(unit, path):
    pairs = set(_directives(path))
    assert ("UMask", "0007") in pairs, (
        f"{unit}: must set UMask=0007 so files it creates in /var/lib/jasper are "
        "group-`jasper`-writable (0660). Without it shared state lands 0644 and a "
        "non-owner same-group daemon hits 'attempt to write a readonly database' "
        "(the 2026-06-19 incident)."
    )


def test_single_statedirectory_owner():
    """systemd gives a StateDirectory= to the user of the unit that started last,
    so two owners would break each other's writes."""
    voice = set(_directives(TIER_A["jasper-voice"]))
    mux = _directives(TIER_A["jasper-mux"])
    assert ("StateDirectory", "jasper") in voice, (
        "jasper-voice must remain the StateDirectory=jasper owner (it creates + "
        "owns /var/lib/jasper for every group-`jasper` daemon)."
    )
    assert ("StateDirectory", "jasper") not in set(mux), (
        "jasper-mux must NOT declare StateDirectory=jasper (S2: single owner). "
        "Co-ownership makes systemd re-chown /var/lib/jasper to whichever daemon "
        "restarted last, flipping ownership and breaking the non-owner's writes."
    )
    mux_rwp = " ".join(v for k, v in mux if k == "ReadWritePaths")
    assert "/var/lib/jasper" in mux_rwp, (
        "with no StateDirectory, mux must reach /var/lib/jasper via ReadWritePaths "
        "(its source pin + speaker_volume.json writes under ProtectSystem=strict)."
    )
    # mux writes no CamillaDSP config, so it must not have this path.
    assert "/var/lib/camilladsp/configs" not in mux_rwp, (
        "mux no longer live-swaps CamillaDSP configs (lean lane deleted); drop "
        "/var/lib/camilladsp/configs from its ReadWritePaths."
    )


def _stop_sec(unit: str) -> float:
    return seconds_for(
        (SYSTEMD_UNIT_DIR / unit).read_text(encoding="utf-8"), "TimeoutStopSec"
    )


@pytest.mark.parametrize(
    "budget, spent",
    [
        pytest.param(
            # park_output_audio stops both, blocking, inside this start budget.
            lambda: seconds_for(
                (SYSTEMD_UNIT_DIR / "jasper-audio-hardware-reconcile.service").read_text(),
                "TimeoutStartSec",
            ),
            lambda: _stop_sec("jasper-voice.service") + _stop_sec("jasper-outputd.service"),
            id="hardware-reconcile-outlasts-the-voice-and-outputd-stops",
        ),
        pytest.param(
            # The settle wait covers the stop of one outputd restart.
            lambda: aec_init.OUTPUTD_ENV_SETTLE_SEC,
            lambda: _stop_sec("jasper-outputd.service"),
            id="aec-init-settle-outlasts-the-outputd-stop",
        ),
    ],
)
def test_code_budgets_outlast_the_unit_stop_timeouts(budget, spent):
    assert budget() > spent()


def _shipped_oom_scores() -> dict[str, int]:
    scores: dict[str, int] = {}
    paths = [*SYSTEMD_UNIT_DIR.glob("*.service"), *SYSTEMD_UNIT_DIR.glob("*.service.d/*.conf")]
    for path in paths:
        raw = value_for(path.read_text(encoding="utf-8"), "OOMScoreAdjust")
        if raw is None:
            continue
        name = path.parent.name.removesuffix(".service.d") if path.suffix == ".conf" else path.stem
        assert re.fullmatch(r"-?\d+", raw) and -1000 <= int(raw) <= 1000, (name, raw)
        scores[name] = int(raw)
    return scores


def test_oom_scores_keep_the_audio_path_last_to_die():
    """The kernel kills the highest score first. The unit files own the numbers
    (ADR-0487); this pins only their order."""
    scores = _shipped_oom_scores()
    ladder = ["jasper-outputd", "jasper-camilla", "jasper-fanin", "jasper-aec-bridge"]
    rest = [scores[u] for u in scores if u not in ladder]
    assert [scores[u] for u in ladder] == sorted({scores[u] for u in ladder})
    assert rest and scores["jasper-aec-bridge"] < min(rest)
    web = [u for u in scores if re.fullmatch(r"jasper-(.+-)?web(-.+)?", u)]
    assert web and all(scores[u] > 0 for u in web), {u: scores[u] for u in web}
