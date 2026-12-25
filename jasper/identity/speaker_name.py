# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Canonical speaker display-name state.

This is the user-facing name shown by renderer surfaces such as
Spotify Connect, AirPlay, Bluetooth, and USB Audio. It is intentionally
separate from ``JASPER_HOSTNAME``: the address stays ``jts.local`` while
the display name can be something like ``Kitchen``.
"""
from __future__ import annotations

import os
import re
import socket
from dataclasses import dataclass

from jasper.platform.atomic_io import atomic_write_text
from jasper.platform.env_load import SPEAKER_NAME_ENV_PATH, parse_env_file
from jasper.platform.env_file import quote_env_value as quote_env_value

DEFAULT_SPEAKER_NAME = "JTS"
ENV_VAR = "JASPER_SPEAKER_NAME"
# Empty means "unset": the readers then take default_room().
ENV_VAR_ROOM = "JASPER_SPEAKER_ROOM"

# AirPlay's documented ceiling is 50 characters. JTS uses a shorter
# cross-renderer limit so Bluetooth / USB / app pickers stay tidy.
MAX_SPEAKER_NAME_CHARS = 32

# Conservative printable-ASCII subset for names that travel through
# mDNS, BlueZ, ConfigFS USB descriptors, shell-sourced env files, and
# libconfig strings. Includes the punctuation people naturally use in
# room/device names without inviting quoting or path-like surprises.
ALLOWED_PUNCTUATION = " .,'&()+-_#"
_ALLOWED_RE = re.compile(rf"^[A-Za-z0-9{re.escape(ALLOWED_PUNCTUATION)}]+$")
_ROOM_FALLBACK_RE = re.compile(r"[^a-z0-9_-]+")


def default_room(hostname: str | None = None) -> str:
    """The hostname-derived room label, for a box whose room is unset.

    "jts-bedroom" -> "bedroom"; a bare "jts" or a non-conforming hostname ->
    "default". Non-mDNS-safe characters collapse to a single dash, so
    "Living Room" -> "living-room". Lives beside the room state it backstops
    so peering's ``load_config`` and :func:`jasper.identity.reader.read_identity`
    cannot drift apart.
    """
    raw = (hostname if hostname is not None else socket.gethostname()).lower()
    if raw.startswith("jts-"):
        raw = raw[4:]
    cleaned = _ROOM_FALLBACK_RE.sub("-", raw).strip("-")
    if not cleaned or cleaned == "jts":
        return "default"
    return cleaned[:32]


class SpeakerNameError(ValueError):
    """Raised when a submitted speaker name is not safe to persist."""


@dataclass(frozen=True)
class SpeakerNameState:
    # `name` stays first so positional construction (SpeakerNameState(name))
    # keeps working for any caller. `room` joins the identity home (this
    # state is now name + room); it defaults to "" (unset). `source` records
    # which layer the name came from ("state"/"default").
    name: str
    room: str = ""
    source: str = ""


def normalize_name(raw: str) -> str:
    """Trim and collapse whitespace before validation/persistence."""
    return " ".join((raw or "").strip().split())


def initial_name_from_hostname(raw: str) -> str:
    """Derive the one-time fresh-install display name from a hostname.

    The persisted ``speaker_name.env`` remains authoritative after creation;
    this helper owns only the installer seed.  Hostnames are reduced to their
    first DNS label, separators become spaces, and the common JTS-number shape
    keeps its acronym casing (``jts4.local`` -> ``JTS4``).  Unexpected input is
    reduced to the same conservative ASCII subset accepted by
    :func:`validate_name`, with the established ``JTS`` default as the final
    fallback.
    """

    hostname = (raw or "").strip().rstrip(".")
    label = hostname.split(".", 1)[0]
    words = re.findall(r"[A-Za-z0-9]+", label)
    if not words:
        return DEFAULT_SPEAKER_NAME

    compact = "".join(words)
    if re.fullmatch(r"jts\d*", compact, flags=re.IGNORECASE):
        candidate = compact.upper()
    else:
        candidate = " ".join(word[:1].upper() + word[1:].lower() for word in words)

    # Linux hostnames may be longer than the cross-renderer display-name cap.
    # Keep the readable prefix rather than making a valid host fall all the way
    # back to the generic name; trimming trailing punctuation preserves the
    # validator's start/end contract.
    candidate = candidate[:MAX_SPEAKER_NAME_CHARS].rstrip(ALLOWED_PUNCTUATION)
    try:
        return validate_name(candidate)
    except SpeakerNameError:
        return DEFAULT_SPEAKER_NAME


def validate_name(raw: str) -> str:
    """Return a normalized name or raise ``SpeakerNameError``."""
    name = normalize_name(raw)
    if not name:
        raise SpeakerNameError("Enter a speaker name.")
    if len(name) > MAX_SPEAKER_NAME_CHARS:
        raise SpeakerNameError(
            f"Use {MAX_SPEAKER_NAME_CHARS} characters or fewer.",
        )
    if not name[0].isalnum() or not name[-1].isalnum():
        raise SpeakerNameError("Start and end the name with a letter or number.")
    if not name.isascii() or not _ALLOWED_RE.fullmatch(name):
        raise SpeakerNameError(
            "Use letters, numbers, spaces, apostrophes, dashes, and simple punctuation.",
        )
    return name


def validate_room(raw: str) -> str:
    """Return a normalized room label, or "" for an unset room.

    A room is optional, so the empty string (after normalization) is a
    valid "unset" answer rather than an error. A non-empty room reuses the
    exact same normalize/validate rules as the display name — the name
    validator's allowed punctuation comment already anticipates room names
    like ``Living Room #2``, so there is no second character policy to keep
    in sync.
    """
    if not normalize_name(raw):
        return ""
    return validate_name(raw)


def read_state(path: str = SPEAKER_NAME_ENV_PATH) -> SpeakerNameState:
    """Read the persisted display name + room, defaulting to ``JTS``/no room.

    An invalid name falls back to the default and an invalid room to ""
    (unset), each on its own: one bad line never blanks the other field.
    """
    values = parse_env_file(path)
    try:
        room = validate_room(values.get(ENV_VAR_ROOM, ""))
    except SpeakerNameError:
        room = ""
    try:
        name = validate_name(values.get(ENV_VAR, ""))
    except SpeakerNameError:
        return SpeakerNameState(DEFAULT_SPEAKER_NAME, room, "default")
    return SpeakerNameState(name, room, "state")


def runtime_name(
    *, environ: dict[str, str] | None = None, path: str = SPEAKER_NAME_ENV_PATH
) -> str:
    """Resolve the name for runtime code.

    Systemd services source ``speaker_name.env`` into the environment on
    start. Dev/test processes may not, so fall back to reading the file.
    """
    env = os.environ if environ is None else environ
    if env.get(ENV_VAR):
        return validate_name(env[ENV_VAR])
    return read_state(path).name


def runtime_room(
    *, environ: dict[str, str] | None = None, path: str = SPEAKER_NAME_ENV_PATH
) -> str:
    """Resolve the room label for runtime code, or "" when unset.

    Same precedence shape as ``runtime_name``: the env var
    (``JASPER_SPEAKER_ROOM``, sourced by systemd) wins, then the state
    file, then "". An empty/whitespace env value is treated as unset and
    falls through to the file rather than masking it.
    """
    env = os.environ if environ is None else environ
    if env.get(ENV_VAR_ROOM, "").strip():
        return validate_room(env[ENV_VAR_ROOM])
    return read_state(path).room


# Sentinel so callers can pass room=None to mean "preserve whatever is on
# disk" without colliding with room="" which explicitly clears the room.
_PRESERVE_ROOM = object()


def write_state(
    name: str,
    room: object = _PRESERVE_ROOM,
    path: str = SPEAKER_NAME_ENV_PATH,
    *,
    mode: int = 0o644,
) -> str:
    """Validate and atomically write ``speaker_name.env`` (name + room).

    Without ``room`` the stored room is kept; ``room=""`` clears it.
    """
    cleaned = validate_name(name)
    if room is _PRESERVE_ROOM:
        cleaned_room = read_state(path).room
    else:
        cleaned_room = validate_room(room)  # type: ignore[arg-type]

    text = (
        f"{ENV_VAR}={quote_env_value(cleaned)}\n"
        f"{ENV_VAR_ROOM}={quote_env_value(cleaned_room)}\n"
    )
    atomic_write_text(path, text, mode=mode)
    return cleaned
