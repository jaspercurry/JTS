# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Peering configuration: the ``/var/lib/jasper/peering.env`` loader.

Mode 0644, no secrets. Wizard values override ``/etc/jasper/jasper.env``.
Two modes, off (the default: no Avahi advert, no multicast socket) and on.
There is no ``auto`` mode by design: a deliberate toggle, not autodetection
(ADR-0127).
"""
from __future__ import annotations

import logging
import os
import uuid
from dataclasses import dataclass
from enum import Enum
from typing import Mapping

from jasper.platform.atomic_io import atomic_write_text
from jasper.platform.env_load import (
    PEERING_ENV_PATH as PEERING_ENV_FILE,
    parse_bool_value,
    read_env_file_or_warn,
)
from jasper.identity.reader import PEER_ID_FILE
from jasper.identity.speaker_name import default_room

logger = logging.getLogger(__name__)


# RFC 2365 admin-local scope (239.192.0.0/14): stays on the LAN.
MULTICAST_GROUP = "239.192.0.1"
MULTICAST_PORT = 5354

# The packet dies at the first router hop: wake arbitration is a single-subnet
# concern.
MULTICAST_TTL = 1

# How long each peer collects reports after the first WAKE message. It absorbs
# detection-time jitter across the fleet (typically 30-150 ms on Pi 5); 150 ms is
# the usual value in the commercial multi-speaker literature.
DEFAULT_ARB_WINDOW_MS = 150

# A value outside this range is clamped, never rejected.
MIN_ARB_WINDOW_MS = 50
MAX_ARB_WINDOW_MS = 500

# Hard timeout for an ARBITRATE RPC, the one owner for both sides of the
# voice<->peering socket. On timeout the daemon fails open (WIN), so a wedged
# peering daemon can't silence the speaker (ADR-0128). It must sit strictly ABOVE
# MAX_ARB_WINDOW_MS: the state machine decides only when the window timer fires,
# so an equal timeout would race the real decision.
ARBITRATE_RPC_MARGIN_SEC = 0.15
ARBITRATE_RPC_TIMEOUT_SEC = MAX_ARB_WINDOW_MS / 1000.0 + ARBITRATE_RPC_MARGIN_SEC

# A local wake at or above this score breaks an in-flight foreign session. 0.85:
# a deliberate wake at this device clears it, a TV/music false fire doesn't.
DEFAULT_BREAK_THRESHOLD = 0.85

# After 2 s without a heartbeat, peers conclude the winner crashed and
# un-suppress.
DEFAULT_HEARTBEAT_INTERVAL_SEC = 1.0
DEFAULT_HEARTBEAT_TIMEOUT_SEC = 2.0


# jasper-control runs non-root and owns RuntimeDirectory=jasper-control, so its
# server socket cannot live in the voice-owned /run/jasper.
PEERING_UDS_PATH = "/run/jasper-control/peering.sock"


class PeeringMode(str, Enum):
    OFF = "off"
    ON = "on"


@dataclass(frozen=True)
class PeeringConfig:
    """Construct via `load_config()`, which owns the env-file precedence and
    validation."""

    mode: PeeringMode
    peer_id: str          # stable UUID, persists across reboots
    room: str             # human label, surfaced in /sound/pair/ UI and logs
    primary: bool         # wins ties inside the confidence band (rank.py tier 3)
    arb_window_ms: int    # arbitration collection window
    break_threshold: float  # local-wake confidence required to break a foreign session

    @property
    def enabled(self) -> bool:
        return self.mode is PeeringMode.ON


def read_state(path: str = PEERING_ENV_FILE) -> dict[str, str]:
    """The peering env file as a dict; {} when missing or unreadable. For web and
    doctor surfaces: unlike ``load_config`` it never creates a peer id."""
    return dict(read_env_file_or_warn(path, logger=logger))


def state_enabled(state: Mapping[str, str]) -> bool:
    """Saved keys win, including blank values; absent keys use process env."""
    raw = state.get("JASPER_PEERING", os.environ.get("JASPER_PEERING", ""))
    return _parse_mode(raw) is PeeringMode.ON


def state_primary(state: Mapping[str, str]) -> bool:
    raw = state.get("JASPER_PEER_PRIMARY", os.environ.get("JASPER_PEER_PRIMARY", ""))
    return parse_bool_value(raw) is True


def _ensure_peer_id(path: str = PEER_ID_FILE) -> str:
    """The stable peer_id, created on first use.

    A UUID, not the MAC address, so `rm /var/lib/jasper/peer_id` or a re-imaged
    SD card makes the fleet forget the old instance.
    """
    try:
        existing = open(path).read().strip()
        if existing:
            return existing
    except FileNotFoundError:
        pass
    except OSError as e:
        # An ephemeral id rather than a crash of the daemon at startup.
        logger.warning("could not read %s (%s); using ephemeral peer_id", path, e)
        return str(uuid.uuid4())

    new_id = str(uuid.uuid4())
    try:
        atomic_write_text(path, new_id + "\n")
    except OSError as e:
        logger.warning("could not write %s (%s); peer_id is ephemeral", path, e)
    return new_id


def _parse_mode(raw: str) -> PeeringMode:
    if parse_bool_value(raw) is True:
        return PeeringMode.ON
    # Anything else, a typo included, means off: a broken file must never leave
    # peering ON.
    return PeeringMode.OFF


def _parse_int(raw: str, *, default: int, lo: int, hi: int) -> int:
    try:
        val = int(raw.strip())
    except (ValueError, AttributeError):
        return default
    return max(lo, min(hi, val))


def _parse_float(raw: str, *, default: float, lo: float, hi: float) -> float:
    try:
        val = float(raw.strip())
    except (ValueError, AttributeError):
        return default
    return max(lo, min(hi, val))


def load_config(
    *,
    env_file: str = PEERING_ENV_FILE,
    peer_id_file: str = PEER_ID_FILE,
    overrides: Mapping[str, str] | None = None,
) -> PeeringConfig:
    """Precedence (highest wins): `overrides` (tests), the wizard-owned env_file
    (read fresh on each call), the process environment, compiled defaults.

    Malformed values fall back to defaults rather than crash the daemon; a broken
    JASPER_PEERING means off.
    """
    src = {k: v for k, v in os.environ.items() if k.startswith("JASPER_PEER")}
    src.update(read_state(env_file))
    if overrides:
        src.update(overrides)

    mode = _parse_mode(src.get("JASPER_PEERING", "off"))
    room = default_room()
    primary = parse_bool_value(src.get("JASPER_PEER_PRIMARY")) is True
    arb_window_ms = _parse_int(
        src.get("JASPER_PEER_ARB_WINDOW_MS", ""),
        default=DEFAULT_ARB_WINDOW_MS,
        lo=MIN_ARB_WINDOW_MS, hi=MAX_ARB_WINDOW_MS,
    )
    break_threshold = _parse_float(
        src.get("JASPER_PEER_BREAK_THRESHOLD", ""),
        default=DEFAULT_BREAK_THRESHOLD,
        lo=0.5, hi=0.99,
    )

    return PeeringConfig(
        mode=mode,
        peer_id=_ensure_peer_id(peer_id_file),
        room=room,
        primary=primary,
        arb_window_ms=arb_window_ms,
        break_threshold=break_threshold,
    )
