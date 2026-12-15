# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Snapcast install on the grouping opt-in; ``install.sh`` ships only the units.

Snapcast (GPL-3.0) is installed from the distro repos and runs as a separate
process: never bundled or linked into a JTS artifact. A present install is a
fast no-op. A failed install records a ``failed`` status and never raises;
the snap units then fail to start and the box stays solo-safe. The next
reconcile or boot retries.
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

# The two binaries grouping needs: snapserver (the leader's timing master) and
# snapclient (every member's player). Both are in Trixie's apt repos
# (`snapserver` / `snapclient`).
SNAPCAST_BINARIES = ("snapserver", "snapclient")

# The snapclient version this design was validated against (Trixie's apt repo
# at authoring time). Deliberately NOT pinned into the apt install below — a
# pin would turn a routine Trixie point release into a failed install (the
# household loses grouping, and security updates get blocked for something
# that is not a safety hazard). Instead,
# `jasper.cli.doctor.grouping.check_grouping_snapcast_version` probes the
# live binary directly and warns on drift from this constant — visibility,
# not a gate.
VALIDATED_SNAPCAST_VERSION = "0.31.0"

# Live progress status for the /rooms wizard. /run (transient) — the durable
# truth is the binaries themselves (the doctor reads those directly); this file
# only carries the "installing…/installed/failed" progress for the live UI, and
# is recreated each boot in the reconciler-owned ARGS_DIR.
PROVISION_STATUS_FILE = "/run/jasper-grouping/provision-status.json"

# The distro's snapserver/snapclient apt packages ship enabled-by-default units
# that squat :1704 + advertise _snapcast._tcp — a rogue second server JTS never
# manages. install.sh neutralises them; a live apt-install re-enables them, so
# we must neutralise again here (mirror systemd-units.sh).
_DISTRO_UNITS = ("snapserver.service", "snapclient.service")

# apt is bounded so a stuck apt never wedges the reconcile (a timeout is a soft
# failure → status=failed → the next reconcile retries). Two robustness knobs
# address the two most common Pi apt failures: a best-effort `apt-get update`
# first refreshes a stale package index (the #1 cause of a spurious "Unable to
# locate package"), and the install waits out the dpkg lock
# (`DPkg::Lock::Timeout` — unattended-upgrades holds it daily) instead of
# instantly failing. Offline, BOTH fail fast (the update can't reach the mirrors,
# the install finds no index), so a misprovisioned + offline boot never sits in
# a multi-minute hang — the install error is the actionable one.
_APT_UPDATE_TIMEOUT_SEC = 120  # best-effort index refresh; result IGNORED
_APT_LOCK_TIMEOUT_SEC = 120    # apt waits this long for the dpkg lock
_APT_TIMEOUT_SEC = 300         # install subprocess ceiling (covers the lock wait)


def snapcast_present(*, which=shutil.which) -> bool:
    """True when BOTH snapcast binaries resolve on PATH. ``which`` is injectable
    for tests; production uses :func:`shutil.which` (the same check the doctor +
    the active-leader precheck use, so they can't disagree)."""
    return all(which(b) is not None for b in SNAPCAST_BINARIES)


def read_provision_status(path: str = PROVISION_STATUS_FILE) -> dict[str, str]:
    """Fresh-read the provision progress for ``/state`` / the wizard, or ``{}``
    when absent/unreadable. Total + fail-soft; never raises."""
    raw = atomic_io.read_json_mapping(path)
    if raw is None:
        return {}
    return {
        "state": str(raw.get("state") or ""),
        "detail": str(raw.get("detail") or ""),
    }


def _write_status(path: str, state: str, detail: str) -> None:
    """Atomically record the install progress. Fail-soft — a lost status write
    must not affect the install or the reconcile (the binaries are the truth)."""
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
    """Disable the distro's auto-enabled snapserver/snapclient units (mirror
    install.sh). Best-effort — a failure here does not fail the install (JTS owns
    jasper-snapserver/-snapclient; the distro units are merely dead weight)."""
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
    """Best-effort ``apt-get update`` — refresh a stale package index (the #1
    cause of a spurious "Unable to locate package"). Bounded + fail-soft: its
    result is IGNORED (the index may already be fresh; offline it fails fast and
    the install's own error is the actionable one)."""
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
    """Install the snapcast binaries if missing — the grouping opt-in.

    TOTAL + FAIL-SOFT: never raises. Returns ``{"state": ..., "detail": ...}``
    where ``state`` is one of ``present`` (already installed, no-op), ``installed``
    (just installed OK), or ``failed`` (apt error / missing after install — the
    detail carries the reason). Idempotent: a present install short-circuits to
    a ``snapcast_present`` check with no apt call. Writes the live progress to
    ``status_path`` for the ``/rooms`` wizard.

    ``runner`` / ``which`` / ``status_path`` / ``apt_timeout`` are injectable for
    tests; production drives real ``apt-get`` + ``shutil.which``.
    """
    if snapcast_present(which=which):
        _write_status(status_path, "present", "snapserver + snapclient already installed")
        return {"state": "present", "detail": ""}

    _write_status(status_path, "installing", "installing snapserver + snapclient (~1-2 min)")
    log_event(logger, "multiroom.provision.snapcast_install_start")
    # Refresh a stale index first (best-effort), then install — waiting out the
    # dpkg lock rather than failing instantly if unattended-upgrades holds it.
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

    # apt-get returned 0 — but verify the binaries actually resolve (a partial
    # index / held package can exit 0 without providing the binary).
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
