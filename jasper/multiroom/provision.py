# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Snapcast install on the grouping opt-in.

The full-speaker install ships only the JTS units; the streambox install also puts the two
binaries there (``install_streambox_deps`` in ``deploy/lib/install/deps.sh``).

Snapcast (GPL-3.0) is installed from the distro repos and runs as a separate process:
never bundled or linked into a JTS artifact. A failed install records a ``failed`` status
and never raises; the snap units then fail to start and the next reconcile retries.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess

from jasper.platform import atomic_io
from jasper.platform.log_event import log_event

logger = logging.getLogger(__name__)

# snapserver is the leader's timing master, snapclient every member's player. Both are in
# Trixie's apt repos, and deliberately unpinned: a pin would turn a routine Trixie point
# release into a failed install.
SNAPCAST_BINARIES = ("snapserver", "snapclient")

# Install progress for the /sound/pair/ page. The durable truth is the binaries themselves.
PROVISION_STATUS_FILE = "/run/jasper-grouping/provision-status.json"

# The distro packages ship enabled-by-default units that squat :1704 and advertise
# _snapcast._tcp: a rogue second server JTS never manages. systemd-units.sh disables them
# at install time; a live apt install enables them again.
_DISTRO_UNITS = ("snapserver.service", "snapclient.service")

# apt is bounded so a stuck apt never wedges the reconcile. The index refresh covers a
# stale package index (a spurious "Unable to locate package"); the lock wait covers
# unattended-upgrades, which holds the dpkg lock daily. Offline, both fail fast.
_APT_UPDATE_TIMEOUT_SEC = 120  # best-effort index refresh; result IGNORED
_APT_LOCK_TIMEOUT_SEC = 120    # apt waits this long for the dpkg lock
_APT_TIMEOUT_SEC = 300         # install subprocess ceiling (covers the lock wait)


def snapcast_present(*, which=shutil.which) -> bool:
    """True when BOTH snapcast binaries resolve on PATH."""
    return all(which(b) is not None for b in SNAPCAST_BINARIES)


def read_provision_status(path: str = PROVISION_STATUS_FILE) -> dict[str, str]:
    """The provision progress for the wizard, or ``{}`` when absent/unreadable."""
    raw = atomic_io.read_json_mapping(path)
    if raw is None:
        return {}
    return {
        "state": str(raw.get("state") or ""),
        "detail": str(raw.get("detail") or ""),
    }


def _write_status(path: str, state: str, detail: str) -> None:
    """Atomically record the install progress. Fail-soft: a lost status write must not
    affect the install or the reconcile."""
    try:
        atomic_io.atomic_write_text(
            path,
            json.dumps({"state": state, "detail": detail}, sort_keys=True) + "\n",
            mode=0o644,
        )
    except OSError as e:
        log_event(
            logger,
            "multiroom.provision.status_write_failed",
            path=path,
            error=e,
            level=logging.WARNING,
        )


def _neutralise_distro_units(runner) -> bool:
    """Disable the distro's auto-enabled units. Best-effort: a failure here does not fail
    the install."""
    try:
        result = runner(
            ["systemctl", "disable", "--now", *_DISTRO_UNITS],
            capture_output=True, text=True, timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as e:
        log_event(
            logger,
            "multiroom.provision.distro_unit_neutralise_failed",
            error=str(e),
            level=logging.WARNING,
        )
        return False
    rc = int(getattr(result, "returncode", 0) or 0)
    if rc != 0:
        detail = (
            ((getattr(result, "stderr", "") or "")
             + (getattr(result, "stdout", "") or "")).strip()[-300:]
            or f"systemctl exited {rc}"
        )
        log_event(
            logger,
            "multiroom.provision.distro_unit_neutralise_failed",
            rc=rc,
            detail=detail,
            level=logging.WARNING,
        )
        return False
    return True


def _apt_update(runner, *, timeout) -> None:
    """Best-effort ``apt-get update``. Its result is IGNORED: the install's own error is the
    actionable one."""
    try:
        runner(
            ["apt-get", "update"],
            capture_output=True, text=True, timeout=timeout,
            env={**os.environ, "DEBIAN_FRONTEND": "noninteractive"},
        )
    except (OSError, subprocess.SubprocessError) as e:
        log_event(
            logger,
            "multiroom.provision.apt_update_failed",
            error=str(e),
            level=logging.WARNING,
        )


def ensure_snapcast_installed(
    *,
    runner=subprocess.run,
    which=shutil.which,
    status_path: str = PROVISION_STATUS_FILE,
    apt_timeout: int = _APT_TIMEOUT_SEC,
    apt_update_timeout: int = _APT_UPDATE_TIMEOUT_SEC,
    apt_lock_timeout: int = _APT_LOCK_TIMEOUT_SEC,
) -> dict[str, str]:
    """Install the snapcast binaries if missing. Never raises.

    Returns ``{"state": ..., "detail": ...}``; ``state`` is ``present`` (no apt call),
    ``installed`` or ``failed``. Writes the live progress to ``status_path``.
    """
    if snapcast_present(which=which):
        _write_status(status_path, "present", "snapserver + snapclient already installed")
        return {"state": "present", "detail": ""}

    _write_status(status_path, "installing", "installing snapserver + snapclient (~1-2 min)")
    log_event(logger, "multiroom.provision.snapcast_install_start")
    _apt_update(runner, timeout=apt_update_timeout)
    try:
        result = runner(
            [
                "apt-get", "install", "-y",
                "-o", f"DPkg::Lock::Timeout={apt_lock_timeout}",
                "snapserver", "snapclient",
            ],
            capture_output=True,
            text=True,
            timeout=apt_timeout,
            env={**os.environ, "DEBIAN_FRONTEND": "noninteractive"},
        )
    except (OSError, subprocess.SubprocessError) as e:
        detail = f"apt-get could not run/complete: {e}"
        _write_status(status_path, "failed", detail)
        log_event(
            logger,
            "multiroom.provision.snapcast_install_failed",
            error=str(e),
            level=logging.ERROR,
        )
        return {"state": "failed", "detail": detail}

    if result.returncode != 0:
        detail = (
            ((result.stderr or "") + (result.stdout or "")).strip()[-300:]
            or f"apt-get exited {result.returncode}"
        )
        _write_status(status_path, "failed", detail)
        log_event(
            logger,
            "multiroom.provision.snapcast_install_failed",
            rc=result.returncode,
            detail=detail,
            level=logging.ERROR,
        )
        return {"state": "failed", "detail": detail}

    # apt-get can exit 0 without providing the binary (partial index, held package).
    if not snapcast_present(which=which):
        detail = "apt-get succeeded but snapserver/snapclient are still not on PATH"
        _write_status(status_path, "failed", detail)
        log_event(
            logger,
            "multiroom.provision.snapcast_install_failed",
            detail=detail,
            level=logging.ERROR,
        )
        return {"state": "failed", "detail": detail}

    _neutralise_distro_units(runner)
    _write_status(status_path, "installed", "snapserver + snapclient installed")
    log_event(logger, "multiroom.provision.snapcast_install_ok")
    return {"state": "installed", "detail": ""}
