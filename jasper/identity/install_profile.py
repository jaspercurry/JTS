# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The two install profiles, ``full`` and ``streambox``, and what each one grants.

Stdlib-only, so lightweight surfaces can import it without the full speaker stack.

**Capabilities are a pure function of the tier — no I/O, ever.** install.sh bakes the map
into the static landing page and hubs once, so a capability that read hardware, the
environment or a file would freeze its install-time answer, and the page's
``initSettingsStatus`` fails closed: it would hide a section forever with no error. Pinned by
tests/identity/test_install_profile_capabilities.py.
"""
from __future__ import annotations

import os
from enum import Enum
from pathlib import Path
from typing import Mapping

DEFAULT_INSTALL_PROFILE = "full"
FULL_INSTALL_PROFILE = "full"
STREAMBOX_INSTALL_PROFILE = "streambox"
INSTALL_PROFILE_FILE = Path("/var/lib/jasper/install_profile")
#: The install writes this after every mutating step, so its mtime is the deploy time and its
#: JASPER_GIT_SHA the deployed build.
BUILD_MANIFEST_FILE = Path("/var/lib/jasper/build.txt")
VALID_INSTALL_PROFILES = frozenset({
    FULL_INSTALL_PROFILE,
    STREAMBOX_INSTALL_PROFILE,
})


class Capability(str, Enum):
    """What an install tier grants.

    The assistant is not on this axis: every tier offers it (ADR-0363). Nor is microphone
    presence: it is dynamic and owned by jasper-aec-reconcile, and a full-tier Pi 5 with no
    mic but a paired remote must work.

    ``WAKE_DETECTION``
        This *board* has the headroom to run always-on wake inference.
        ``WakeLoop._handle_wake_frame`` scores each frame synchronously on the asyncio loop,
        once per leg, forever. Where that inference eats most of a core, the watchdog
        heartbeat starves and ``WatchdogSec=30s`` in jasper-voice.service kills the daemon.
        The Zero 2 W measured over that line; the Pi 5 does not. The mic/AEC stack rides
        along, because always-on wake is its only always-on consumer.
    """

    WAKE_DETECTION = "wake_detection"


# tests/identity/test_install_profile_capabilities.py fails if the rows and VALID_INSTALL_PROFILES
# disagree, so a new tier cannot ship without stating its grants.
PROFILE_CAPABILITIES: Mapping[str, frozenset[Capability]] = {
    FULL_INSTALL_PROFILE: frozenset({Capability.WAKE_DETECTION}),
    # The Zero 2 W lacks the headroom, see Capability.
    STREAMBOX_INSTALL_PROFILE: frozenset(),
}


def normalize_install_profile(value: str | None) -> str:
    """Normalize an install-profile token. Empty/unset means ``full``; any other invalid value
    raises ``ValueError`` so callers can fail closed.
    """
    raw = (value or "").strip()
    if raw == "":
        return DEFAULT_INSTALL_PROFILE
    if raw in VALID_INSTALL_PROFILES:
        return raw
    raise ValueError(
        f"invalid install profile {raw!r}; expected full or streambox"
    )


def read_install_profile(
    *,
    path: str | os.PathLike[str] = INSTALL_PROFILE_FILE,
    env: Mapping[str, str] | None = None,
) -> str:
    """Read the active install profile. The persisted marker is authoritative once present;
    ``JASPER_INSTALL_PROFILE`` is a fallback for tests and for early install steps that run
    before the marker exists.
    """
    marker = Path(path)
    try:
        value = marker.read_text(encoding="utf-8").splitlines()[0]
    except (FileNotFoundError, IndexError):
        value = None
    except OSError:
        value = None

    if value:
        return normalize_install_profile(value)

    source = os.environ if env is None else env
    return normalize_install_profile(source.get("JASPER_INSTALL_PROFILE"))


def is_streambox_install_profile(profile: str | None) -> bool:
    return normalize_install_profile(profile) == STREAMBOX_INSTALL_PROFILE


def install_profile_has_capability(
    profile: str | None, capability: Capability,
) -> bool:
    """Whether an install profile grants ``capability``.

    An invalid token raises ``ValueError``, and a valid profile missing from
    ``PROFILE_CAPABILITIES`` raises ``KeyError``: a silent default would turn a forgotten
    grant into a permanent feature blackout.
    """
    return capability in PROFILE_CAPABILITIES[normalize_install_profile(profile)]


def install_profile_supports_wake_detection(profile: str | None) -> bool:
    """Whether this hardware class can run always-on wake inference: a headroom fact about the
    board, not a policy knob."""
    return install_profile_has_capability(profile, Capability.WAKE_DETECTION)


def system_capabilities_for_profile(profile: str | None) -> dict[str, bool]:
    """The management-UI capability map for an install profile, baked into the static landing
    page and hubs. One key per :class:`Capability`, which is what those pages'
    ``data-requires`` name.
    """
    return {c.value: install_profile_has_capability(profile, c) for c in Capability}
