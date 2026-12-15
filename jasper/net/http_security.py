# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Small HTTP guardrails for JTS' LAN-local management surfaces.

JTS intentionally runs on a trusted household LAN, but browsers make
"LAN-only" less crisp than it sounds: a hostile public web page can try
to POST to private IPs, and DNS rebinding can put a private service
behind an attacker-controlled Host header. These helpers keep the
management endpoints ergonomic for curl, dials, and local dashboards
while rejecting the browser shapes that should never reach a speaker.
"""
from __future__ import annotations

import ipaddress
import os
import socket
import urllib.parse
from collections.abc import Callable, Mapping, Set as AbstractSet
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from email.message import Message

    HeadersLike = Mapping[str, str] | Message[str, str]


DEFAULT_MANAGEMENT_HOSTNAME = "jts.local"

_RFC1918_IPV4_NETWORKS = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
)
_ULA_IPV6_NETWORK = ipaddress.ip_network("fc00::/7")


def _header(headers: HeadersLike, name: str) -> str:
    value = headers.get(name)
    if value is not None:
        return str(value)
    wanted = name.lower()
    for key, value in headers.items():
        if key.lower() == wanted:
            return str(value)
    return ""


def normalize_host(value: str | None) -> str:
    """Return a lowercase host without port or trailing dot.

    Accepts normal Host values (`jts.local:8780`), bracketed IPv6
    (`[::1]:8780`), and bare IPv6 (`::1`). Invalid or empty inputs
    normalize to the empty string, which callers treat as "no Host
    header" rather than as an allowed hostname.
    """
    raw = (value or "").strip()
    if not raw:
        return ""
    if raw.startswith("["):
        end = raw.find("]")
        if end <= 0:
            return raw.lower().rstrip(".")
        return raw[1:end].lower().rstrip(".")
    if "@" in raw:
        # Host headers do not have userinfo. Return a value that will
        # fail the allowlist instead of trying to salvage it.
        return raw.lower().rstrip(".")
    if raw.count(":") == 1:
        raw = raw.rsplit(":", 1)[0]
    return raw.lower().rstrip(".")


def _configured_hostnames(configured_hostname: str | None = None) -> set[str]:
    configured = normalize_host(
        configured_hostname
        or os.environ.get("JASPER_HOSTNAME")
        or DEFAULT_MANAGEMENT_HOSTNAME,
    )
    names = {"localhost"}
    local_hostname = normalize_host(socket.gethostname())
    if local_hostname:
        names.add(local_hostname)
        names.add(f"{local_hostname}.local")
    if configured:
        names.add(configured)
        if configured.endswith(".local"):
            names.add(configured[:-len(".local")])
        else:
            names.add(f"{configured}.local")
    for raw in os.environ.get("JASPER_MANAGEMENT_ALLOWED_HOSTS", "").split(","):
        extra = normalize_host(raw)
        if extra:
            names.add(extra)
    return names


def _parse_ip(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        return None


def _is_private_or_loopback_ip(
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> bool:
    if ip.is_loopback or ip.is_link_local:
        return True
    if isinstance(ip, ipaddress.IPv4Address):
        return any(ip in network for network in _RFC1918_IPV4_NETWORKS)
    return ip in _ULA_IPV6_NETWORK


def _is_avahi_suffix_of_local_hostname(host: str) -> bool:
    """True when ``host`` is Avahi's RFC 6762 collision rename of THIS
    machine's hostname: ``jts`` → ``jts-2`` / ``jts-3`` / …, with or
    without ``.local``.

    When two devices claim the same name, Avahi silently renames the
    loser; the OS hostname doesn't change, so the static allowlist
    would reject the only name the speaker is still reachable as — a
    full management-UI lockout with no self-heal. Accepting the
    numeric-suffix family of *our own* hostname closes that window with
    zero subprocess/file I/O: ``.local`` names can't be attacker
    public-DNS names (RFC 6762 reserves them for mDNS), and a
    non-numeric or foreign-base suffix still fails."""
    base = host[: -len(".local")] if host.endswith(".local") else host
    local = normalize_host(socket.gethostname())
    if local.endswith(".local"):
        local = local[: -len(".local")]
    # `hostname` may be an FQDN on some images; Avahi renames track the
    # short form.
    local = local.split(".", 1)[0]
    if not local or not base.startswith(f"{local}-"):
        return False
    suffix = base[len(local) + 1:]
    return bool(suffix) and suffix.isdigit()


def is_allowed_management_host(
    host: str | None,
    *,
    configured_hostname: str | None = None,
    extra_hosts: Callable[[], AbstractSet[str]] = frozenset,
) -> bool:
    """Return True for hostnames/IPs a household should legitimately use.

    ``extra_hosts`` yields normalized names the caller observed this
    speaker actually answering to — the OS hostname and Avahi's
    post-collision FQDN, which the static rules cannot derive once
    ``hostname`` and the advertised name diverge. A callable, called only
    once the static rules miss, so the common request pays no lookup;
    ``jasper.identity.identity_state`` binds it (a ``stat()`` of identity.env) and
    owns the composition — this module sits below it.
    """
    normalized = normalize_host(host)
    if not normalized:
        # HTTP/1.0 clients and a few tiny embedded clients omit Host.
        # That is not a browser DNS-rebinding shape, so keep it working.
        return True
    if normalized in _configured_hostnames(configured_hostname):
        return True
    if _is_avahi_suffix_of_local_hostname(normalized):
        return True
    if normalized in extra_hosts():
        return True
    ip = _parse_ip(normalized)
    return bool(ip and _is_private_or_loopback_ip(ip))


def _origin_host(origin: str) -> str | None:
    raw = origin.strip()
    if not raw or raw == "null":
        return None
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return None
    return normalize_host(parsed.hostname)


def is_loopback_name(host: str) -> bool:
    if host == "localhost":
        return True
    ip = _parse_ip(host)
    return bool(ip and ip.is_loopback)


def _same_request_origin(raw_host: str, origin: str) -> bool:
    """Same host and same port. A Host with no port (nginx forwards `$host`)
    matches an Origin on its scheme's default port; two explicit ports must
    be equal. See ADR-0451."""
    request_host, origin_host = normalize_host(raw_host), _origin_host(origin)
    if request_host != origin_host and not (
        is_loopback_name(request_host) and is_loopback_name(origin_host or "")
    ):
        return False
    raw = raw_host.strip()
    tail = raw.rpartition("]")[2] if raw.startswith("[") else raw
    host_port = tail.rpartition(":")[2] if tail.count(":") == 1 else ""
    parsed = urllib.parse.urlparse(origin.strip())
    default = 443 if parsed.scheme == "https" else 80
    try:
        origin_port = parsed.port or default
    except ValueError:
        return False
    return host_port == str(origin_port) if host_port else origin_port == default


def _fetch_metadata_allowed(headers: HeadersLike) -> tuple[bool, str]:
    fetch_site = _header(headers, "Sec-Fetch-Site").strip().lower()
    if fetch_site == "cross-site":
        return False, "cross_site_request"
    return True, "ok"


def management_read_allowed(
    headers: HeadersLike,
    *,
    configured_hostname: str | None = None,
    extra_hosts: Callable[[], AbstractSet[str]] = frozenset,
) -> tuple[bool, str]:
    """Validate Host + Fetch Metadata for GET management requests."""
    request_host = normalize_host(_header(headers, "Host"))
    if request_host and not is_allowed_management_host(
        request_host,
        configured_hostname=configured_hostname,
        extra_hosts=extra_hosts,
    ):
        return False, "host_not_allowed"
    return _fetch_metadata_allowed(headers)


def mutating_request_allowed(
    headers: HeadersLike,
    *,
    configured_hostname: str | None = None,
    extra_hosts: Callable[[], AbstractSet[str]] = frozenset,
) -> tuple[bool, str]:
    """Validate Host/Origin for a state-changing management request.

    Returns `(allowed, reason)`, where `reason` is stable enough for
    logs/tests. Browser requests with an Origin header must come from
    the same normalized host as the target request. Non-browser clients
    are allowed when their Host header is missing or on the management
    allowlist.
    """
    request_host = normalize_host(_header(headers, "Host"))
    if request_host and not is_allowed_management_host(
        request_host,
        configured_hostname=configured_hostname,
        extra_hosts=extra_hosts,
    ):
        return False, "host_not_allowed"

    ok, reason = _fetch_metadata_allowed(headers)
    if not ok:
        return ok, reason

    origin = _header(headers, "Origin").strip()
    if not origin:
        return True, "ok"
    origin_host = _origin_host(origin)
    if not origin_host:
        return False, "origin_not_allowed"
    if not is_allowed_management_host(
        origin_host,
        configured_hostname=configured_hostname,
        extra_hosts=extra_hosts,
    ):
        return False, "origin_not_allowed"
    if request_host and not _same_request_origin(_header(headers, "Host"), origin):
        return False, "origin_host_mismatch"
    return True, "ok"
