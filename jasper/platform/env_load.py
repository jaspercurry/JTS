# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Load the systemd-equivalent env files into `os.environ`, so a CLI tool sees the
vars the daemons see without sourcing `/etc/jasper/jasper.env` first.

``ENV_FILES`` MUST be a SUPERSET of every ``deploy/systemd/*.service``'s persistent
``EnvironmentFile=`` directives, NOT one daemon's: ``jasper-doctor`` checks
subsystems owned by many daemons and must see the union.
``tests/test_env_load_mirrors_unit.py`` asserts it.

``jasper.env`` is first (operator base), then the wizard-owned
``/var/lib/jasper/*.env`` files; later wins on conflict. ``/run/*`` env files are
excluded: runtime IPC, absent at CLI time. Variables already set in the calling
shell take precedence over all of these.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import Literal, overload

from jasper.platform.env_file import parse_env_mapping, read_env_file_text


#: The operator-owned base layer every daemon unit loads first.
BASE_ENV_PATH = "/etc/jasper/jasper.env"
#: Single-writer env files, declared here for every reader and writer.
#: Deliberately NOT in ``ENV_FILES``: no unit sources this one; the shairport-sync
#: ExecStartPre (``deploy/bin/jasper-apply-airplay-mode``) layers it to derive the
#: AirPlay backend latency offset. Its one key is the bonded-leader-only Snapcast
#: round-trip delay in SECONDS; solo and follower clear the file. PERSISTENT
#: (never /run) so a bonded leader boots with the offset derived.
AIRPLAY_GROUPING_ENV_FILE = "/var/lib/jasper/grouping-airplay.env"
AIRPLAY_BONDED_EXTRA_DELAY_ENV = "JASPER_AIRPLAY_BONDED_EXTRA_DELAY_SEC"
ACCESSORY_MIC_ENV_FILE = "/var/lib/jasper/accessory-mics.env"
FANIN_ENV_PATH = "/var/lib/jasper/fanin.env"
GOOGLE_CREDENTIALS_ENV_PATH = "/var/lib/jasper-secrets/google_credentials.env"
GOOGLE_ROUTES_ENV_PATH = "/var/lib/jasper-secrets/google_routes.env"
HOME_ASSISTANT_ENV_PATH = "/var/lib/jasper-intsecrets/home_assistant.env"
VOICE_KEYS_ENV_PATH = "/var/lib/jasper-secrets/voice_keys.env"
GROUPING_ENV_FILE = "/var/lib/jasper/grouping.env"
OUTPUTD_ENV_PATH = "/var/lib/jasper/outputd.env"
#: PERSISTENT (never /run) so a bonded speaker boots with the content lane
#: already configured, without a second jasper-outputd restart.
OUTPUTD_GROUPING_ENV_FILE = "/var/lib/jasper/grouping-outputd.env"
PEERING_ENV_PATH = "/var/lib/jasper/peering.env"
SOURCE_INTENT_ENV = "/var/lib/jasper/source_intent.env"
SPEAKER_NAME_ENV_PATH = "/var/lib/jasper/speaker_name.env"
TOOL_STATE_ENV_PATH = "/var/lib/jasper/tool_state.env"
TRANSIT_ENV_PATH = "/var/lib/jasper/transit.env"
USB_MIC_ENV_FILE = "/var/lib/jasper/usb_mic.env"
#: Separate from ``jasper.env`` so jasper-web can write it without /etc being RW
#: (systemd ``ProtectSystem=strict``).
SPOTIFY_CREDENTIALS_ENV_PATH = "/var/lib/jasper-intsecrets/spotify_credentials.env"
#: The TTS socket key is OMITTED, never written empty: an empty value is
#: read as a real, invalid path.
VOICE_GROUPING_ENV_FILE = "/var/lib/jasper/grouping-voice.env"
VOICE_PROVIDER_ENV_PATH = "/var/lib/jasper/voice_provider.env"
WAKE_MODEL_ENV_PATH = "/var/lib/jasper/wake_model.env"
WEATHER_ENV_PATH = "/var/lib/jasper/weather.env"
CONVERSATION_HISTORY_ENV_PATH = "/var/lib/jasper/conversation_history.env"


def env_file_path() -> str:
    """``BASE_ENV_PATH``, overridable via ``JASPER_ENV_FILE`` (test/probe seam)."""
    return os.environ.get("JASPER_ENV_FILE") or BASE_ENV_PATH


# The UNION of every unit's persistent EnvironmentFile=.
ENV_FILES = (
    BASE_ENV_PATH,
    # jasper-voice.service order:
    SPEAKER_NAME_ENV_PATH,
    SPOTIFY_CREDENTIALS_ENV_PATH,
    VOICE_PROVIDER_ENV_PATH,
    # Compartment non-members load no values on EACCES; root doctor can read them.
    VOICE_KEYS_ENV_PATH,
    GOOGLE_CREDENTIALS_ENV_PATH,
    GOOGLE_ROUTES_ENV_PATH,
    WAKE_MODEL_ENV_PATH,
    WEATHER_ENV_PATH,
    TRANSIT_ENV_PATH,
    HOME_ASSISTANT_ENV_PATH,
    TOOL_STATE_ENV_PATH,
    CONVERSATION_HISTORY_ENV_PATH,
    # The rest; jasper-voice loads some of these too:
    FANIN_ENV_PATH,
    GROUPING_ENV_FILE,
    OUTPUTD_GROUPING_ENV_FILE,
    VOICE_GROUPING_ENV_FILE,
    OUTPUTD_ENV_PATH,
    PEERING_ENV_PATH,
    ACCESSORY_MIC_ENV_FILE,
    USB_MIC_ENV_FILE,
)

EnvFileReadStatus = Literal["loaded", "missing", "unreadable"]


@dataclass(frozen=True)
class EnvFileState:
    """Status-bearing read of an env file, for diagnostics that must not collapse
    missing and unreadable into the same empty mapping."""

    path: str
    values: dict[str, str]
    status: EnvFileReadStatus
    error: str = ""

    @property
    def loaded(self) -> bool:
        return self.status == "loaded"


# The words both Rust daemons take (``env_switch``, rust/jasper-env/src/lib.rs).
_TRUE_VALUES = frozenset({"1", "true", "yes", "on", "enabled"})
_FALSE_VALUES = frozenset({"0", "false", "no", "off", "disabled"})


@overload
def parse_bool_value(value: str | None, default: None = None) -> bool | None: ...


@overload
def parse_bool_value(value: str | None, default: bool) -> bool: ...


def parse_bool_value(value: str | None, default: bool | None = None) -> bool | None:
    """Parse the shared env vocabulary.

    Without a default, blank or unknown means None. A boolean default enables
    tolerant quote stripping; blank disables and missing/unknown use the default.
    """
    if value is None:
        return default
    token = value.strip().lower()
    if default is not None:
        token = token.strip("'\"")
    if token in _TRUE_VALUES:
        return True
    if token in _FALSE_VALUES or (not token and default is not None):
        return False
    return default


def bounded_env_int(
    name: str,
    default: int,
    *,
    lo: int,
    hi: int,
) -> int:
    """Read an inclusive-range integer knob, falling back on invalid input."""

    raw = os.environ.get(name, "").strip()
    if raw:
        try:
            value = int(raw)
        except ValueError:
            return default
        if lo <= value <= hi:
            return value
    return default


def read_env_file_state(path: str) -> EnvFileState:
    text, err = read_env_file_text(path)
    if text is None:
        if err is None:
            return EnvFileState(path, {}, "missing")
        return EnvFileState(
            path,
            {},
            "unreadable",
            error=f"{type(err).__name__}: {err}",
        )
    return EnvFileState(path, parse_env_mapping(text), "loaded")


def read_env_file_or_warn(path: str, *, logger: logging.Logger) -> dict[str, str]:
    """An unreadable file warns via ``logger``; a missing one is silent ``{}``."""
    state = read_env_file_state(path)
    if state.status == "unreadable":
        logger.warning("could not read %s: %s", path, state.error)
    return state.values


def parse_env_file(path: str) -> dict[str, str]:
    """Every assignment in the file; ``{}`` when it is missing or unreadable."""
    return read_env_file_state(path).values


def merged_env_files(
    paths: "tuple[str, ...] | None" = None, *, require_readable: bool = False,
) -> dict[str, str]:
    """The merged env-file mapping for ``paths``, read fresh; later files win.

    ``require_readable`` raises on unreadable files, so a diagnostic does not
    report partial settings as complete. Missing files remain optional. The base
    layer resolves through :func:`env_file_path`, so the ``JASPER_ENV_FILE`` seam
    reaches this function's readers."""
    files = paths if paths is not None else ENV_FILES
    merged: dict[str, str] = {}
    for path in files:
        if path == BASE_ENV_PATH:
            path = env_file_path()
        state = read_env_file_state(path)
        if require_readable and state.status == "unreadable":
            raise OSError(f"unreadable env file {path}: {state.error}")
        merged.update(state.values)
    return merged


def outputd_reconciled_env(
    outputd_env_path: str | None = None, *, require_readable: bool = False,
) -> dict[str, str]:
    """jasper-outputd's persistent env, read fresh through its own layering, for
    every surface that reports what outputd is RUNNING.

    The unit's own ``EnvironmentFile=`` order: ``jasper.env``, ``outputd.env``,
    ``grouping-outputd.env``, later wins. All three: outputd also loads what an
    operator pins in ``jasper.env``, the period above all.

    NOT ``ENV_FILES``, which lists ``grouping-outputd.env`` BEFORE ``outputd.env``
    and would silently invert every bonded pin.

    ``outputd_env_path`` overrides the outputd.env layer only (the
    ``JASPER_OUTPUTD_ENV_FILE`` operator seam).
    """
    return merged_env_files(
        (
            BASE_ENV_PATH,
            outputd_env_path or OUTPUTD_ENV_PATH,
            OUTPUTD_GROUPING_ENV_FILE,
        ),
        require_readable=require_readable,
    )


def load_env_files(paths: "tuple[str, ...] | None" = None) -> None:
    """Populate ``os.environ`` from ``paths`` (default ``ENV_FILES``) so
    ``Config.from_env()`` sees the merged set. A value already set in the calling
    shell is preserved."""
    merged = merged_env_files(paths)
    for key, value in merged.items():
        os.environ.setdefault(key, value)
