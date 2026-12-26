# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Multiroom grouping configuration: the ``/var/lib/jasper/grouping.env`` loader.

The file holds no secrets. Privileged reconcilers parse it as data and never
import it into a root environment; the root Snapcast units read only the
reconciler's derived argv file under ``/run``. A missing or malformed file is
grouping OFF; an explicit ON that is inconsistent stays ON with an ``error``
string for the doctor.
"""
from __future__ import annotations

import ipaddress
import logging
import re
from dataclasses import dataclass

from jasper.platform.env_load import GROUPING_ENV_FILE, read_env_file_or_warn

logger = logging.getLogger(__name__)


# The snapserver stream id. snapcast PERSISTS group->stream assignments in server.json, so a
# stale binding silently mutes a bond behind green health.
SNAP_STREAM_ID = "jts"


# "stereo" is the solo / unsplit default.
ALLOWED_CHANNELS = ("stereo", "left", "right", "mono")

# Empty string = unset.
ALLOWED_ROLES = ("leader", "follower")

# snapcast playout buffer (ms). Higher = more drift headroom at the cost of latency.
# Clamped, never an error.
DEFAULT_BUFFER_MS = 400
BUFFER_MS_LO = 150
BUFFER_MS_HI = 1500

# Compensates one snapclient's fixed PCM/DAC/backend path offset (ms). The default
# COMPENSATES NOTHING: no measurement has produced an offset that generalises across DACs,
# so a household that hears its pair drift sets its own value.
DEFAULT_CLIENT_LATENCY_MS = 0
CLIENT_LATENCY_MS_LO = 0
CLIENT_LATENCY_MS_HI = 1500

# Leader-owned room/pair acoustic delay (ms), baked into the rendered stereo stream by
# CamillaDSP. Positive-only: delay the early side to meet the late side.
CHANNEL_DELAY_MS_LO = 0.0
CHANNEL_DELAY_MS_HI = 100.0

# "flac" is lossless (good drift tolerance, modest CPU); "pcm" is uncompressed (lowest CPU,
# highest bandwidth); "opus" is lossy (lowest bandwidth). An unknown codec is fail-LOUD,
# never silently corrected, because snapserver would refuse to start.
ALLOWED_CODECS = ("pcm", "flac", "opus")
DEFAULT_CODEC = "flac"

LOCAL_SOURCES_PARK_REASON_BONDED_FOLLOWER = "bonded_follower"

# Pair-balance trim (dB). Attenuate-only: a boost would cost headroom and risk hearing
# safety (outputd refuses it again). The -24 floor marks "misconfigured, not unbalanced"
# (industry trim ranges are ±10-15).
TRIM_DB_MIN = -24.0
TRIM_DB_MAX = 0.0

# hostname/IPv4-shaped, because leader_addr is also built into URLs (the control-API volume
# forward, the landing page's leader link): a string with '/', '@' or whitespace would
# reshape the URL. The same alphabet as deploy/assets/shared/js/local-web-host.js.
_LEADER_ADDR_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]{0,253}$")


def is_private_or_loopback_ipv4(value: str) -> bool:
    """Whether ``value`` is a private/loopback IPv4 literal: the one acceptance predicate
    shared by bond-member validation and the outbound SSRF guard. Hostnames and every IPv6
    form fail closed.
    """
    try:
        ip = ipaddress.ip_address(value)
    except ValueError:
        return False
    return ip.version == 4 and (ip.is_private or ip.is_loopback)


@dataclass(frozen=True)
class BondMember:
    """One follower in a leader's bond roster: its LAN IPv4, directory display name, and
    channel."""

    addr: str
    name: str
    channel: str


@dataclass(frozen=True)
class GroupingConfig:
    """Resolved multiroom grouping configuration; construct it via `load_config()`.

    `error` is the fail-LOUD signal: non-None only when grouping is enabled but the config is
    internally invalid.
    """

    enabled: bool
    role: str            # "" | "leader" | "follower"
    channel: str         # one of ALLOWED_CHANNELS
    bond_id: str
    # A follower's leader address: a literal IPv4 or an mDNS name like "jts3.local", which
    # survives the leader's DHCP IP churn.
    leader_addr: str
    buffer_ms: int
    codec: str           # one of ALLOWED_CODECS
    error: str | None    # human-readable reason an ENABLED config is invalid; else None
    # Pair-balance trim (TRIM_DB_MIN..0; 0 = none).
    trim_db: float = 0.0
    client_latency_ms: int = DEFAULT_CLIENT_LATENCY_MS
    # Leader-owned: the leader's graph applies these to the shared stereo stream; a follower
    # persists but does not execute them.
    left_delay_ms: float = 0.0
    right_delay_ms: float = 0.0
    # LEADER only: its pair sibling, recorded at bond time, because inferring membership from
    # "who on the LAN claims my bond_id" is ambiguous whenever a third device transiently
    # claims it. peer_addr is an IPv4 (the cross-speaker calls are IP-only by SSRF design);
    # peer_name lets discovery re-find the peer when DHCP moves its IP.
    peer_addr: str = ""
    peer_name: str = ""
    # LEADER only: every follower recorded at bond time, so unbond disables ALL members.
    roster: tuple[BondMember, ...] = ()


# Returned whenever the file is absent, unreadable, or grouping is not explicitly ON.
_DISABLED = GroupingConfig(
    enabled=False,
    role="",
    channel="stereo",
    bond_id="",
    leader_addr="",
    buffer_ms=DEFAULT_BUFFER_MS,
    codec=DEFAULT_CODEC,
    trim_db=0.0,
    client_latency_ms=DEFAULT_CLIENT_LATENCY_MS,
    left_delay_ms=0.0,
    right_delay_ms=0.0,
    error=None,
)


def _parse_enabled(raw: str) -> bool:
    """ON only on an exact (trimmed, case-insensitive) "on": a broken value must never leave
    grouping ON."""
    return raw.strip().lower() == "on"


def _parse_buffer_ms(raw: str) -> int:
    """Parse the playout buffer and clamp it; non-int falls back to the default."""
    try:
        val = int(raw.strip())
    except (ValueError, AttributeError):
        return DEFAULT_BUFFER_MS
    return max(BUFFER_MS_LO, min(BUFFER_MS_HI, val))


def _parse_client_latency_ms(raw: str) -> tuple[int, str | None]:
    if not raw.strip():
        return DEFAULT_CLIENT_LATENCY_MS, None
    try:
        val = int(raw.strip())
    except (ValueError, AttributeError):
        return DEFAULT_CLIENT_LATENCY_MS, (
            f"JASPER_GROUPING_CLIENT_LATENCY_MS={raw!r} is not an integer"
        )
    if not (CLIENT_LATENCY_MS_LO <= val <= CLIENT_LATENCY_MS_HI):
        return val, (
            f"JASPER_GROUPING_CLIENT_LATENCY_MS={val} must be between "
            f"{CLIENT_LATENCY_MS_LO} and {CLIENT_LATENCY_MS_HI}"
        )
    return val, None


def _parse_channel_delay_ms(raw: str, *, key: str) -> tuple[float, str | None]:
    if not raw.strip():
        return 0.0, None
    try:
        val = float(raw.strip())
    except (ValueError, AttributeError):
        return 0.0, f"{key}={raw!r} is not a number"
    if not (CHANNEL_DELAY_MS_LO <= val <= CHANNEL_DELAY_MS_HI):
        return val, (
            f"{key}={val} must be between {CHANNEL_DELAY_MS_LO} "
            f"and {CHANNEL_DELAY_MS_HI}"
        )
    return val, None


def _scrub_roster_field(value: str) -> str:
    """Replace the roster delimiters ("|" ",") and control chars with a space, so an untrusted
    value cannot RESHAPE the serialization (inject, split or drop a member)."""
    return "".join(" " if (c in "|," or ord(c) < 32) else c for c in value)


def format_roster(members) -> str:
    """Serialize :class:`BondMember` entries for JASPER_GROUPING_ROSTER:
    ``addr|name|channel`` joined by ",". Inverse of :func:`_parse_roster`.

    A member with an empty addr is skipped. ALL THREE fields are scrubbed, stripped and
    length-capped (the name is an untrusted mDNS directory name)."""
    out: list[str] = []
    for m in members:
        addr = _scrub_roster_field(str(m.addr)).strip()[:64]
        if not addr:
            continue
        name = _scrub_roster_field(str(m.name)).strip()[:64]
        channel = _scrub_roster_field(str(m.channel)).strip()[:32]
        out.append(f"{addr}|{name}|{channel}")
    return ",".join(out)


def _parse_roster(raw: str) -> tuple[BondMember, ...]:
    """Parse JASPER_GROUPING_ROSTER into a tuple of :class:`BondMember`. Never raises: an
    entry without exactly three parts, or with an empty addr, is silently skipped; the loud
    checks are :func:`validate_grouping`'s."""
    members: list[BondMember] = []
    for entry in (raw or "").split(","):
        parts = entry.split("|")
        if len(parts) != 3:
            continue
        addr = parts[0].strip()
        if not addr:
            continue
        members.append(
            BondMember(addr=addr, name=parts[1].strip(), channel=parts[2].strip())
        )
    return tuple(members)


def validate_grouping(
    *,
    role: str,
    channel: str,
    bond_id: str,
    leader_addr: str,
    codec: str = DEFAULT_CODEC,
    trim_db: float = 0.0,
    client_latency_ms: int = DEFAULT_CLIENT_LATENCY_MS,
    left_delay_ms: float = 0.0,
    right_delay_ms: float = 0.0,
    peer_addr: str = "",
    peer_name: str = "",
    roster: tuple[BondMember, ...] = (),
) -> str | None:
    """The single grouping-validation rule for an ENABLED config: an error string, or None
    when valid. Used by :func:`load_config` on read AND by the ``/grouping/set`` endpoint
    before it persists.

    ``/grouping/set`` passes no ``codec``: it never writes that operator-tuned key, and
    :func:`load_config` validates the persisted value.
    """
    if not bond_id:
        return "JASPER_GROUPING_BOND_ID is empty (grouping is on)"
    if channel not in ALLOWED_CHANNELS:
        return (
            f"JASPER_GROUPING_CHANNEL={channel!r} is not one of "
            f"{', '.join(ALLOWED_CHANNELS)}"
        )
    if codec not in ALLOWED_CODECS:
        return (
            f"JASPER_GROUPING_CODEC={codec!r} is not one of "
            f"{', '.join(ALLOWED_CODECS)}"
        )
    if role not in ALLOWED_ROLES:
        return (
            f"JASPER_GROUPING_ROLE={role!r} is not one of "
            f"{', '.join(ALLOWED_ROLES)}"
        )
    if role == "follower" and not leader_addr:
        return "JASPER_GROUPING_LEADER_ADDR is empty for role=follower"
    if leader_addr and not _LEADER_ADDR_RE.match(leader_addr):
        return (
            f"JASPER_GROUPING_LEADER_ADDR={leader_addr!r} is not a "
            "hostname or IPv4 address"
        )
    if not (TRIM_DB_MIN <= trim_db <= TRIM_DB_MAX):
        return (
            f"JASPER_GROUPING_TRIM_DB={trim_db} must be between "
            f"{TRIM_DB_MIN} and {TRIM_DB_MAX} (attenuate-only pair trim)"
        )
    if not (CLIENT_LATENCY_MS_LO <= client_latency_ms <= CLIENT_LATENCY_MS_HI):
        return (
            f"JASPER_GROUPING_CLIENT_LATENCY_MS={client_latency_ms} must be "
            f"between {CLIENT_LATENCY_MS_LO} and {CLIENT_LATENCY_MS_HI}"
        )
    for key, value in (
        ("JASPER_GROUPING_LEFT_DELAY_MS", left_delay_ms),
        ("JASPER_GROUPING_RIGHT_DELAY_MS", right_delay_ms),
    ):
        if not (CHANNEL_DELAY_MS_LO <= value <= CHANNEL_DELAY_MS_HI):
            return (
                f"{key}={value} must be between {CHANNEL_DELAY_MS_LO} "
                f"and {CHANNEL_DELAY_MS_HI}"
            )
    if peer_addr:
        if not is_private_or_loopback_ipv4(peer_addr):
            return (
                f"JASPER_GROUPING_PEER_ADDR={peer_addr!r} is not a "
                "private/loopback IPv4 address"
            )
    if peer_name and (len(peer_name) > 64
                      or any(ord(c) < 32 for c in peer_name)):
        return (
            "JASPER_GROUPING_PEER_NAME must be printable and at most "
            "64 characters"
        )
    # The SAME rule the writer runs on a DISABLED request.
    return validate_roster(roster)


def validate_roster(roster: tuple[BondMember, ...]) -> str | None:
    """Validate a bond roster; an error naming the bad field, or None. An empty roster is
    valid.

    Standalone, NOT gated on enabled: ``/grouping/set`` runs it whenever a roster key is
    present, including a disabled request whose full :func:`validate_grouping` is skipped, so
    an injected foreign addr can never be persisted as an unbond target."""
    for m in roster:
        if not is_private_or_loopback_ipv4(m.addr):
            return (
                f"JASPER_GROUPING_ROSTER member addr={m.addr!r} is not a "
                "private/loopback IPv4 address"
            )
        if m.channel not in ALLOWED_CHANNELS:
            return (
                f"JASPER_GROUPING_ROSTER member channel={m.channel!r} is not "
                f"one of {', '.join(ALLOWED_CHANNELS)}"
            )
        if len(m.name) > 64 or any(ord(c) < 32 for c in m.name):
            return (
                f"JASPER_GROUPING_ROSTER member name={m.name!r} must be "
                "printable and at most 64 characters"
            )
    return None


def load_config(path: str = GROUPING_ENV_FILE) -> GroupingConfig:
    """Load the GroupingConfig from the wizard-owned env file. Never raises.

    An absent/unreadable file, or JASPER_GROUPING not exactly "on", is the all-off config with
    no error. An enabled config that :func:`validate_grouping` refuses keeps ``enabled=True``
    and carries the reason in ``error``. buffer_ms is clamped, never an error.
    """
    src = read_env_file_or_warn(path, logger=logger)

    if not _parse_enabled(src.get("JASPER_GROUPING", "off")):
        return _DISABLED

    role = src.get("JASPER_GROUPING_ROLE", "").strip()
    channel = src.get("JASPER_GROUPING_CHANNEL", "").strip() or "stereo"
    bond_id = src.get("JASPER_GROUPING_BOND_ID", "").strip()
    leader_addr = src.get("JASPER_GROUPING_LEADER_ADDR", "").strip()
    buffer_ms = _parse_buffer_ms(src.get("JASPER_GROUPING_BUFFER_MS", ""))
    codec = src.get("JASPER_GROUPING_CODEC", "").strip() or DEFAULT_CODEC
    peer_addr = src.get("JASPER_GROUPING_PEER_ADDR", "").strip()
    peer_name = src.get("JASPER_GROUPING_PEER_NAME", "").strip()
    roster = _parse_roster(src.get("JASPER_GROUPING_ROSTER", ""))
    trim_raw = src.get("JASPER_GROUPING_TRIM_DB", "").strip()
    trim_parse_error: str | None = None
    trim_db = 0.0
    if trim_raw:
        try:
            trim_db = float(trim_raw)
        except ValueError:
            trim_parse_error = (
                f"JASPER_GROUPING_TRIM_DB={trim_raw!r} is not a number"
            )
    client_latency_ms, client_latency_parse_error = _parse_client_latency_ms(
        src.get("JASPER_GROUPING_CLIENT_LATENCY_MS", "")
    )
    left_delay_ms, left_delay_parse_error = _parse_channel_delay_ms(
        src.get("JASPER_GROUPING_LEFT_DELAY_MS", ""),
        key="JASPER_GROUPING_LEFT_DELAY_MS",
    )
    right_delay_ms, right_delay_parse_error = _parse_channel_delay_ms(
        src.get("JASPER_GROUPING_RIGHT_DELAY_MS", ""),
        key="JASPER_GROUPING_RIGHT_DELAY_MS",
    )

    error = (
        trim_parse_error
        or client_latency_parse_error
        or left_delay_parse_error
        or right_delay_parse_error
        or validate_grouping(
        role=role,
        channel=channel,
        bond_id=bond_id,
        leader_addr=leader_addr,
        codec=codec,
        trim_db=trim_db,
        client_latency_ms=client_latency_ms,
        left_delay_ms=left_delay_ms,
        right_delay_ms=right_delay_ms,
        peer_addr=peer_addr,
        peer_name=peer_name,
        roster=roster,
        )
    )

    return GroupingConfig(
        enabled=True,
        role=role,
        channel=channel,
        bond_id=bond_id,
        leader_addr=leader_addr,
        buffer_ms=buffer_ms,
        codec=codec,
        trim_db=trim_db,
        client_latency_ms=client_latency_ms,
        left_delay_ms=left_delay_ms,
        right_delay_ms=right_delay_ms,
        peer_addr=peer_addr,
        peer_name=peer_name,
        roster=roster,
        error=error,
    )


def is_active_member(cfg: GroupingConfig) -> bool:
    """Is this speaker an ACTIVE member of a running bond — enabled AND valid? PURE.

    Distinct from ``cfg.enabled``, which stays True for an invalid config, where nothing is
    streaming.
    """
    return cfg.enabled and cfg.error is None


def is_active_leader(cfg: GroupingConfig) -> bool:
    """Is this speaker the ACTIVE LEADER of a running bond? PURE.

    Shared by the WRITER of the bonded-leader AirPlay offset
    (:func:`jasper.multiroom.grouping_env.airplay_grouping_env`) and its OBSERVERS
    (:mod:`jasper.multiroom.airplay_latency`, the doctor), so they cannot disagree about
    whether the offset is armed."""
    return is_active_member(cfg) and cfg.role == "leader"


def follower_leader_addr(cfg: GroupingConfig) -> str | None:
    """The leader's handle when ``cfg`` is an ACTIVE bonded FOLLOWER, else None. PURE."""
    if is_active_member(cfg) and cfg.role == "follower" and cfg.leader_addr:
        return cfg.leader_addr
    return None


def is_bonded_follower(cfg: GroupingConfig) -> bool:
    """True when ``cfg`` describes an ACTIVE bonded FOLLOWER. PURE."""
    return follower_leader_addr(cfg) is not None


def local_sources_park_reason(cfg: GroupingConfig) -> str | None:
    """Why local music sources are parked for this config, else ``None``. The role policy
    only; ``effective_role`` adds what actually landed.
    """
    if is_bonded_follower(cfg):
        return LOCAL_SOURCES_PARK_REASON_BONDED_FOLLOWER
    return None


def local_sources_parked(cfg: GroupingConfig) -> bool:
    """True when local music sources must not run or advertise."""
    return local_sources_park_reason(cfg) is not None
