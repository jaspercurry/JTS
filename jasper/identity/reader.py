# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The single speaker-identity reader: display name, room, mDNS hostname and stable peer_id.

``read_identity()`` never raises: every field has a safe fallback.

This module reads the *intended* identity, :mod:`jasper.identity.identity_state` the
*observed* network identity. The two can disagree after an RFC 6762 collision rename.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass

from . import identity_state, speaker_name
from ..net.http_security import DEFAULT_MANAGEMENT_HOSTNAME

logger = logging.getLogger(__name__)

# Stable per-install peer identifier, never user-edited. The install generates it
# (deploy/lib/install/discovery.sh), or peering when peering is on and the file is missing.
PEER_ID_FILE = "/var/lib/jasper/peer_id"

# The name the management-host allowlist defaults to, so a bare speaker is reachable at the
# name identity prints.
DEFAULT_HOSTNAME = DEFAULT_MANAGEMENT_HOSTNAME


@dataclass(frozen=True)
class SpeakerIdentity:
    name: str
    room: str
    hostname: str
    peer_id: str


def _read_peer_id(path: str | None = None) -> str:
    """Stable peer_id contents, stripped; "" on any failure.

    Resolves ``PEER_ID_FILE`` at call time so tests can override the constant.
    """
    target = PEER_ID_FILE if path is None else path
    try:
        with open(target, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""
    except Exception:  # noqa: BLE001 — identity reads must never raise
        logger.debug("identity: unexpected error reading %s", target, exc_info=True)
        return ""


def _resolve_room() -> str:
    """The stored room, else the hostname-derived default. Never raises."""
    try:
        room = speaker_name.runtime_room()
        if room:
            return room
    except Exception:  # noqa: BLE001
        logger.debug("identity: runtime_room failed", exc_info=True)

    try:
        return speaker_name.default_room()
    except Exception:  # noqa: BLE001
        logger.debug("identity: default_room failed", exc_info=True)
        return ""


def resolve_hostname() -> str:
    """mDNS hostname with file-wins precedence (never raises): the reconciler's recorded
    CONFIGURED hostname, then JASPER_HOSTNAME in the environment, then DEFAULT_HOSTNAME.

    The recorded one is re-read per call, so a rename reaches every PER-CALL reader within
    one reconciler period instead of being frozen at unit start. A caller that resolves once
    and keeps the answer (``Config.from_env``) still needs a restart. The environment step
    covers a box that has never run the reconciler.
    """
    recorded = identity_state.configured_hostname()
    if recorded:
        return recorded
    return os.environ.get("JASPER_HOSTNAME", "").strip() or DEFAULT_HOSTNAME


#: Where a human goes to run or apply a crossover round.
CROSSOVER_PAGE_PATH = "/sound/speaker/crossover/"

#: Where a human DECLARES the speaker: drivers, their safety profile, the corner.
SPEAKER_SETUP_PAGE_PATH = "/sound/speaker/"


def speaker_url(path: str) -> str:
    """A handoff URL for THIS speaker. Never raises.

    Through :func:`resolve_hostname`, so ``jts3.local`` never prints as ``jts.local``, which
    usually resolves to a different box. Not ``Config.from_env``, which refuses outright when
    no voice provider is configured.
    """
    return f"http://{resolve_hostname()}{path}"


def read_identity() -> SpeakerIdentity:
    """Resolve this speaker's identity. Never raises."""
    try:
        name = speaker_name.runtime_name()
    except Exception:  # noqa: BLE001 — a bad name read must not break callers
        logger.debug("identity: runtime_name failed", exc_info=True)
        name = speaker_name.DEFAULT_SPEAKER_NAME

    room = _resolve_room()
    hostname = resolve_hostname()
    peer_id = _read_peer_id()

    return SpeakerIdentity(name=name, room=room, hostname=hostname, peer_id=peer_id)
