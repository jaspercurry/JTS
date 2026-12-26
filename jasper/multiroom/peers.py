# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Peer discovery and the cross-speaker control-plane RPC behind /sound/pair/.

:mod:`jasper.web.rooms_setup` owns the HTTP surface, the pairing/bond model and the page.
"""
from __future__ import annotations

import concurrent.futures
import ipaddress
import json
import socket
import threading
import time
import uuid

from ..identity import reader as identity
from . import household_credential
from ..platform.control_client import (
    CONTROL_PORT,
    PEER_RESPONSE_MAX_BYTES,
    ControlError,
    ControlResponseTooLarge,
    get as control_get,
    peer_detail,
    post as control_post,
)
from ..net.mdns import browse_once, instance_label
from ..grouping.config import is_private_or_loopback_ipv4
from ..multiroom.state import (
    GROUPING_READINESS_KEY,
    parse_grouping_readiness,
    parse_grouping_response,
)


# Fully-qualified with the trailing `.local.` per the python-zeroconf contract.
CONTROL_MDNS_TYPE = "_jasper-control._tcp.local."

CONTROL_HTTP_TIMEOUT_SEC = 5.0

# python-zeroconf re-broadcasts with backoff (1s, 2s, 4s); 2s captures the common
# PTR→SRV→TXT roundtrip on a home LAN.
DISCOVERY_TIMEOUT_SEC = 2.0

# The page re-polls /rooms.json every 7 s; a fresh zeroconf browse per poll would stand up
# and tear down a multicast listener ~8×/min, contending with the host's avahi responder.
DISCOVERY_CACHE_TTL_SEC = 30.0


def self_addresses() -> set[str]:
    """Best-effort set of this host's own LAN IPv4 addresses. Never raises: a failure
    yields a smaller set, and at worst a harmless self row on the page."""
    addrs: set[str] = set()
    # No packet is sent; connect() on a datagram socket just picks the route's source
    # address. 192.0.2.0/24 is TEST-NET-1 (RFC 5737), never routed.
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("192.0.2.1", 9))
        addrs.add(s.getsockname()[0])
    except OSError:
        pass
    finally:
        s.close()
    # Catches a second NIC the route trick missed.
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            addrs.add(str(info[4][0]))
    except OSError:
        pass
    return {a for a in addrs if a and not a.startswith("127.")}


def self_address(known: set[str] | None = None) -> str:
    """A representative LAN address for the self card, or "" when none resolves."""
    pool = known if known is not None else self_addresses()
    return next(iter(sorted(pool)), "")


def leader_handle() -> str:
    """This speaker's STABLE address to hand a follower as ``leader_addr``.

    The mDNS .local FQDN, NOT a NIC IP: ``reconcile_plan.snapclient_argv`` passes it verbatim
    to ``snapclient --host``, so the bond survives DHCP lease churn."""
    return identity.read_identity().hostname


def _hostname_label(server: str) -> str:
    """A clean speaker label from an mDNS SRV target host, e.g.
    `"jts3.local."` -> `"jts3"`."""
    host = (server or "").rstrip(".")
    if host.endswith(".local"):
        host = host[: -len(".local")]
    return host.strip()


def _peer_label(props: dict, server: str, full_name: str) -> str:
    """Pick the directory label for a discovered speaker, best-first: the `name=` TXT record
    `jasper.identity.control_advert` publishes, the SRV hostname (`jts3.local.` -> `jts3`),
    then the raw mDNS instance name (`"JTS jasper-control on jts"`), which is verbose in the
    UI."""
    txt = (props.get("name") or "").strip()
    if txt:
        return txt
    host = _hostname_label(server)
    if host:
        return host
    return instance_label(full_name, CONTROL_MDNS_TYPE)


def _discover_speakers(timeout: float = DISCOVERY_TIMEOUT_SEC) -> list[dict]:
    """Best-effort mDNS-SD browse of `_jasper-control._tcp`, at most one
    {name, hostname, room, address} dict per service name. [] on any failure.

    Self is NOT filtered here. `room` is "": the avahi advert publishes no `room=` TXT
    record."""
    out: list[dict] = []
    for svc in browse_once(CONTROL_MDNS_TYPE, timeout=timeout):
        if not svc.addresses:
            continue
        out.append(
            {
                "name": _peer_label(svc.txt, svc.server, svc.name),
                # Self-exclusion matches on this stable SRV hostname, not on the free-form
                # display name.
                "hostname": _hostname_label(svc.server),
                "room": (svc.txt.get("room") or "").strip(),
                "address": str(svc.addresses[0]),
            }
        )
    return out


# The wizard is a shared (socket-activated) process, so this cache persists
# across polls.
_disc_lock = threading.Lock()
_disc_cache: dict = {"at": 0.0, "result": []}


def discover_speakers_cached() -> list[dict]:
    """`_discover_speakers()` behind a TTL cache. The lock is held across the live browse, so
    concurrent /rooms.json requests do not each start one."""
    with _disc_lock:
        now = time.monotonic()
        if _disc_cache["result"] and (now - _disc_cache["at"]) < DISCOVERY_CACHE_TTL_SEC:
            return _disc_cache["result"]
        result = _discover_speakers()
        # A transient empty scan must not blank the directory for a full TTL,
        # so only a non-empty browse refreshes the cache.
        if result:
            _disc_cache["at"] = now
            _disc_cache["result"] = result
            return result
        return _disc_cache["result"]


def generate_bond_id() -> str:
    """An opaque label shared by a bond's members; the user never types it."""
    return "bond-" + uuid.uuid4().hex[:8]


def lan_target(addr: str, known: set[str] | None = None) -> str | None:
    """Resolve ``addr`` to a host safe to call on the home LAN, or None to refuse it. The
    SSRF guard for every cross-speaker control call.

    ``addr`` empty or one of this host's own addresses → ``"127.0.0.1"``. A remote target
    must parse as a PRIVATE or loopback IPv4; bare hostnames are refused (no DNS rebind
    surface).

    ``known`` is this host's own addresses. A fan-out passes a precomputed set, because
    ``self_addresses`` does a socket probe plus ``getaddrinfo``."""
    if known is None:
        known = self_addresses()
    if not addr:
        return "127.0.0.1"
    if not is_private_or_loopback_ipv4(addr):
        return None
    if addr in known:
        return "127.0.0.1"
    return addr


def post_grouping_to_member(
    addr: str, body: dict, known: set[str] | None = None,
    *, household: str | None = None,
) -> tuple[bool, str]:
    """Configure ONE member by POSTing to its jasper-control /grouping/set.

    Cross-device auth is the HOUSEHOLD CREDENTIAL (``X-JTS-Household``): ``household=`` when
    the caller pre-read it, else a fresh ``household_credential.current()`` read. The unbond
    path reads it ONCE before it clears, so concurrent peer POSTs can't race the secret out
    from under each other. A member with no secret yet accepts and adopts it. Returns
    (ok, detail); never raises.

    The jasper-control client never follows a redirect, so a member's 3xx cannot replay these
    headers to a host ``lan_target`` never vetted.
    """
    target = lan_target(addr, known)
    if target is None:
        try:
            ipaddress.ip_address(addr)
        except ValueError:
            return False, f"not an IP address: {addr!r}"
        return False, f"refusing non-LAN target {addr}"
    headers: dict[str, str] = {}
    cred = household if household is not None else household_credential.current()
    if cred:
        headers["X-JTS-Household"] = cred
    try:
        resp = control_post(
            "/grouping/set",
            body,
            base_url=f"http://{target}:{CONTROL_PORT}",
            timeout=CONTROL_HTTP_TIMEOUT_SEC,
            headers=headers,
            max_bytes=PEER_RESPONSE_MAX_BYTES,
        )
    except ControlError as e:
        # One peer's malformed or absent reply must not crash the fan-out batch.
        return False, peer_detail(str(e), cred or "")
    if resp.ok:
        return True, _grouping_set_success_detail(resp.status, resp.body)
    detail = peer_detail(resp.body, cred or "")
    return False, f"HTTP {resp.status}: {detail}".strip()


def _grouping_set_success_detail(status: int, raw: bytes) -> str:
    try:
        payload = json.loads(raw.decode("utf-8", errors="replace"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return f"HTTP {status}"
    if not isinstance(payload, dict):
        return f"HTTP {status}"
    live = payload.get("live_apply")
    if isinstance(live, dict):
        mode = str(live.get("mode") or "")
        if live.get("applied"):
            return "Applied live." if mode != "noop" else "Already applied."
        if payload.get("reconciler_kicked"):
            return "Saved; audio update scheduled."
    if payload.get("reconciler_kicked"):
        return "Saved; audio update scheduled."
    return f"HTTP {status}"


# Caps the blocking-HTTP threads; 8 covers any realistic bond in a single wave.
_PEER_FANOUT_MAX_WORKERS = 8


def map_peers(fn, items):
    """Run ``fn(item)`` over ``items`` on a bounded thread pool, results in INPUT order.

    A serial loop would block ~5 s per unreachable peer. ``fn`` MUST NOT raise: ``pool.map``
    surfaces the first exception out of the batch, so the peer-call helpers return a value on
    every failure instead."""
    items = list(items)
    if not items:
        return []
    workers = min(_PEER_FANOUT_MAX_WORKERS, len(items))
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(fn, items))


def fan_out_grouping(
    targets: list[tuple[str, dict]], *, known: set[str] | None = None,
    household: str | None = None,
) -> list[tuple[bool, str]]:
    """POST a grouping config to several members concurrently, ``(ok, detail)`` results in
    INPUT order.

    Pass ``household`` explicitly when the fan-out also mutates the secret (the unbond
    clear), so a per-member live read can't race the clear."""
    if known is None:
        known = self_addresses()
    return map_peers(
        lambda t: post_grouping_to_member(
            t[0], t[1], known, household=household,
        ),
        targets,
    )


def _get_member_grouping_response(
    addr: str, known: set[str] | None = None, *,
    timeout: float = CONTROL_HTTP_TIMEOUT_SEC,
) -> tuple[dict | None, str | None]:
    """Read ONE member's GET /grouping envelope, under the same SSRF guard as the POST path.

    Returns ``(payload, None)`` or ``(None, household-facing reason)``.
    """
    target = lan_target(addr, known)
    if target is None:
        return None, "speaker address is not on the private home network"
    return _get_remote_json_result(target, "/grouping", timeout=timeout)


def get_member_grouping(
    addr: str, known: set[str] | None = None, *,
    timeout: float = CONTROL_HTTP_TIMEOUT_SEC,
) -> dict | None:
    """One member's grouping snapshot, or None on every failure, so one unreachable peer
    cannot break a dissolve."""
    parsed, _error = _get_member_grouping_response(addr, known, timeout=timeout)
    if parsed is None:
        return None
    return parse_grouping_response(parsed)


def _get_member_grouping_readiness(
    addr: str, known: set[str] | None = None, *,
    timeout: float = CONTROL_HTTP_TIMEOUT_SEC,
) -> tuple[dict | None, str | None]:
    """Read one member's pre-mutation verdict from GET /grouping. The target computes it
    through the same policy seam as POST /grouping/set's final active-speaker guard."""
    parsed, error = _get_member_grouping_response(addr, known, timeout=timeout)
    if parsed is None:
        return None, error
    readiness = parse_grouping_readiness(parsed)
    if readiness is None:
        if GROUPING_READINESS_KEY in parsed:
            return (
                None,
                "speaker could not determine grouping readiness — "
                "open its System page for diagnostics, then retry",
            )
        return (
            None,
            "speaker software does not provide grouping readiness — "
            "update both speakers, then retry",
        )
    return readiness, None


def _get_remote_json_result(
    target: str,
    path: str,
    *,
    timeout: float,
) -> tuple[dict | None, str | None]:
    """GET one bounded peer JSON object, or a household-facing reason."""
    try:
        resp = control_get(
            path,
            base_url=f"http://{target}:{CONTROL_PORT}",
            timeout=timeout,
            max_bytes=PEER_RESPONSE_MAX_BYTES,
        )
    except ControlResponseTooLarge:
        # The speaker ANSWERED, so its power and cabling are fine.
        return None, "speaker returned an oversized response"
    except ControlError:
        return None, "speaker is unreachable — check its power and network"
    if not resp.ok:
        return None, f"speaker returned HTTP {resp.status}"
    try:
        parsed = resp.json()
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None, "speaker returned an invalid response"
    if not isinstance(parsed, dict):
        return None, "speaker returned an invalid response"
    return parsed, None


def preflight_grouping_target(
    addr: str, body: dict, known: set[str] | None = None,
) -> tuple[bool, str]:
    """Fail closed when a member cannot safely join this bond."""
    if not body.get("enabled"):
        return True, "disabled"
    readiness, error = _get_member_grouping_readiness(addr, known)
    if readiness is None:
        return False, error or "could not read grouping readiness"
    if not readiness["allowed"]:
        return False, readiness["detail"]
    return True, readiness["detail"]


def _peer_name_from_directory(addr: str) -> str:
    """Display name for a peer address from the cached directory, or ""."""
    target = str(addr or "").strip()
    if not target:
        return ""
    for peer in discover_speakers_cached():
        if str(peer.get("address") or "").strip() == target:
            return str(peer.get("name") or "").strip()
    return ""


def stereo_pair_members_from_intent(peer_addr: str) -> list[dict]:
    """The members of the page's "create stereo pair" intent."""
    return [
        {"addr": "", "role": "leader", "channel": "left"},
        {
            "addr": peer_addr,
            "role": "follower",
            "channel": "right",
            "name": _peer_name_from_directory(peer_addr),
        },
    ]
