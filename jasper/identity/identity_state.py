# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Read the speaker's *effective* network identity.

``jasper-identity-reconcile`` (boot + 5-min systemd timer, the single writer)
snapshots into ``/var/lib/jasper/identity.env`` the OS hostname, Avahi's
effective mDNS hostname (differs after an RFC 6762 collision rename to
``<name>-2.local``) and ``JASPER_HOSTNAME`` (the *intended* identity that the
TLS cert, OAuth bounce and spoken URLs derive from).

Long-lived daemons re-read this file fresh, never the ``os.environ`` snapshot
taken at process start. :func:`effective_hostnames` and
:func:`configured_hostname` sit on the management request path, so they read
through one mtime/size-keyed cache; a consumer that caches its answer
(``Config.from_env``) still needs a restart after a rename. :func:`snapshot`
reads fresh, derives a status and never raises. A missing file degrades to "no
extra names / status=absent".

Scope split with :mod:`jasper.identity.reader`: that module reads the
*intended* identity, this one the *observed* network identity. The one meeting
point is ``JASPER_IDENTITY_CONFIGURED_HOSTNAME`` (intent): this file is the one
place a process can read it fresh (a CLI over ssh has no ``EnvironmentFile=``;
a daemon's copy is frozen at unit start), so ``jasper.identity.reader`` takes
its hostname from here first.
"""
from __future__ import annotations

import os
import threading
from typing import Any

from jasper.platform.env_load import parse_env_file
from ..net import http_security

DEFAULT_PATH = "/var/lib/jasper/identity.env"
# The reconciler touches this on every good run; identity.env itself is written
# only on a change.
CHECKED_PATH = "/run/jasper-identity.checked"


def identity_path() -> str:
    return os.environ.get("JASPER_IDENTITY_FILE", DEFAULT_PATH)


def read_identity(path: str | None = None) -> dict[str, str]:
    """Parse the identity file fresh. ``{}`` for missing/unreadable."""
    return parse_env_file(path or identity_path())


def _checked_at() -> float | None:
    try:
        return os.stat(
            os.environ.get("JASPER_IDENTITY_CHECKED_FILE", CHECKED_PATH)
        ).st_mtime
    except OSError:
        return None


def _names_from(identity: dict[str, str]) -> frozenset[str]:
    """Derive the allowlist-shaped name set from a parsed identity file.

    For each recorded hostname both the bare and ``.local`` forms are
    included, mirroring ``net.http_security._configured_hostnames``'s
    treatment of the configured name — a browser may present either."""
    names: set[str] = set()
    for key in (
        "JASPER_IDENTITY_OS_HOSTNAME",
        "JASPER_IDENTITY_AVAHI_HOSTNAME",
        "JASPER_IDENTITY_CONFIGURED_HOSTNAME",
    ):
        value = http_security.normalize_host(identity.get(key, ""))
        if not value:
            continue
        names.add(value)
        if value.endswith(".local"):
            names.add(value[: -len(".local")])
        else:
            names.add(f"{value}.local")
    return frozenset(names)


# (path, mtime_ns, size) -> (parsed identity, allowlist names). One entry —
# there is one identity file per speaker; the tuple key just makes staleness
# detection exact.
_cache_lock = threading.Lock()
_cache_key: tuple[str, int, int] | None = None
_cache_value: tuple[dict[str, str], frozenset[str]] = ({}, frozenset())


def _cached(path: str | None = None) -> tuple[dict[str, str], frozenset[str]]:
    """Parsed identity file and its name set, re-parsed only when the
    reconciler rewrote it. ``({}, frozenset())`` when the file is absent."""
    global _cache_key, _cache_value
    resolved = path or identity_path()
    try:
        st = os.stat(resolved)
        key = (resolved, st.st_mtime_ns, st.st_size)
    except OSError:
        return ({}, frozenset())
    with _cache_lock:
        if key == _cache_key:
            return _cache_value
    identity = parse_env_file(resolved)
    value = (identity, _names_from(identity))
    with _cache_lock:
        _cache_key = key
        _cache_value = value
    return value


def effective_hostnames(path: str | None = None) -> frozenset[str]:
    """Hostnames this speaker is *actually* reachable as, per the last
    reconciler run. Empty when the file is absent (reconciler hasn't run)."""
    return _cached(path)[1]


def configured_hostname(path: str | None = None) -> str:
    """The reconciler's snapshot of ``JASPER_HOSTNAME``; "" when absent."""
    return _cached(path)[0].get("JASPER_IDENTITY_CONFIGURED_HOSTNAME", "").strip()


def management_read_allowed(headers: http_security.HeadersLike) -> tuple[bool, str]:
    """:func:`jasper.net.http_security.management_read_allowed` with this
    speaker's observed names folded into the allowlist."""
    return http_security.management_read_allowed(
        headers, extra_hosts=effective_hostnames,
    )


def mutating_request_allowed(headers: http_security.HeadersLike) -> tuple[bool, str]:
    """:func:`jasper.net.http_security.mutating_request_allowed` with this
    speaker's observed names folded into the allowlist."""
    return http_security.mutating_request_allowed(
        headers, extra_hosts=effective_hostnames,
    )


def snapshot(path: str | None = None) -> dict[str, Any]:
    """State surface for jasper-doctor's identity-coherence check.

    Always returns a dict, never raises. ``status`` is one of:

      * ``absent``    — reconciler hasn't written the file yet
      * ``collision`` — Avahi renamed us; another device owns our name
      * ``drift``     — intended ``JASPER_HOSTNAME`` differs from what
                        the LAN resolves (stale env after a rename)
      * ``ok``        — all three names agree

    ``checked_at`` is the epoch time of the reconciler's last good run, or
    ``None`` when it has not run since boot.
    """
    identity = read_identity(path)
    if not identity:
        return {"status": "absent", "detail": "identity.env not written yet"}
    collision = identity.get("JASPER_IDENTITY_COLLISION") == "1"
    drift = identity.get("JASPER_IDENTITY_DRIFT") == "1"
    status = "collision" if collision else ("drift" if drift else "ok")
    return {
        "status": status,
        "os_hostname": identity.get("JASPER_IDENTITY_OS_HOSTNAME", ""),
        "avahi_hostname": identity.get("JASPER_IDENTITY_AVAHI_HOSTNAME", ""),
        "configured_hostname": identity.get(
            "JASPER_IDENTITY_CONFIGURED_HOSTNAME", ""),
        "avahi_available": identity.get(
            "JASPER_IDENTITY_AVAHI_AVAILABLE", "") == "1",
        "checked_at": _checked_at(),
    }
