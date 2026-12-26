# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Canonical speaker display-name state: the name the renderers show (Spotify Connect,
AirPlay, Bluetooth, USB Audio). Separate from ``JASPER_HOSTNAME``: the address stays
``jts.local`` while the display name can be ``Kitchen``."""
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
# Empty means "unset": read_identity() then takes default_room(), the network advert stays empty.
ENV_VAR_ROOM = "JASPER_SPEAKER_ROOM"

# AirPlay's documented ceiling is 50 characters; shorter keeps Bluetooth / USB / app pickers
# tidy.
MAX_SPEAKER_NAME_CHARS = 32

# Printable-ASCII subset that is safe in mDNS, BlueZ, ConfigFS USB descriptors, shell-sourced
# env files and libconfig strings.
ALLOWED_PUNCTUATION = " .,'&()+-_#"
_ALLOWED_RE = re.compile(rf"^[A-Za-z0-9{re.escape(ALLOWED_PUNCTUATION)}]+$")
_ROOM_FALLBACK_RE = re.compile(r"[^a-z0-9_-]+")


def default_room(hostname: str | None = None) -> str:
    """The hostname-derived room label, for a box whose room is unset.

    "jts-bedroom" -> "bedroom"; a bare "jts" or a non-conforming hostname -> "default".
    Non-mDNS-safe characters collapse to a single dash: "Living Room" -> "living-room".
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
    # `source` records which layer the name came from ("state"/"default").
    name: str
    room: str = ""
    source: str = ""


def normalize_name(raw: str) -> str:
    return " ".join((raw or "").strip().split())


def initial_name_from_hostname(raw: str) -> str:
    """Derive the one-time fresh-install display name from a hostname (``jts4.local`` ->
    ``JTS4``). ``speaker_name.env`` is authoritative once it exists."""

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

    # Linux hostnames may be longer than the display-name cap: keep the readable prefix, and
    # trim trailing punctuation for the validator's start/end contract.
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
    """Return a normalized room label, or "" for an unset room. A non-empty room follows the
    display name's rules."""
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
    """Resolve the name for runtime code. Systemd services source ``speaker_name.env`` into
    the environment; dev/test processes may not, so fall back to reading the file."""
    env = os.environ if environ is None else environ
    if env.get(ENV_VAR):
        return validate_name(env[ENV_VAR])
    return read_state(path).name


def runtime_room(
    *, environ: dict[str, str] | None = None, path: str = SPEAKER_NAME_ENV_PATH
) -> str:
    """Resolve the room label for runtime code, or "" when unset. Precedence as
    ``runtime_name``; an empty/whitespace env value falls through to the file."""
    env = os.environ if environ is None else environ
    if env.get(ENV_VAR_ROOM, "").strip():
        return validate_room(env[ENV_VAR_ROOM])
    return read_state(path).room


# room="" clears the room, so "keep what is on disk" needs a sentinel.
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
